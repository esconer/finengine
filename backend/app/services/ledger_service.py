"""
Async FIFO Transaction & Tax-Lot Ledger + XIRR service.

Implements:
- Idempotent transaction recording with full per-ticker FIFO lot replay.
- Split and bonus corporate-action lot adjustments preserving cost basis.
- Explicit oversell refusal (400-mapped LedgerValidationError) with atomic rollback.
- Indian Financial Year (April 1 - March 31) realized gains filtering and STCG/LTCG totals.
- Quant-honest portfolio XIRR solver converging to < 1e-10 or explicitly refusing.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from sqlalchemy import delete, false, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import PortfolioPosition
from app.models.ledger import (
    PortfolioTransaction,
    RealizedLotDisposal,
    SUPPORTED_LEDGER_CURRENCIES,
    TXN_TYPES,
    TaxLot,
)
from app.services import rust_accel
from app.services.data_service import canonical_ticker

_QTY_EPS = 1e-9


def _calendar_anniversary(acq_d: date) -> date:
    """Return the 12-calendar-month anniversary date per IT Act Sec 2(42A).

    Handles Feb 29 -> Feb 28 in non-leap years, matching Rust
    ``is_long_term_calendar``. Listed equity is LTCG strictly when the
    disposal/evaluation date is greater than this anniversary date.
    """
    try:
        return acq_d.replace(year=acq_d.year + 1)
    except ValueError:
        return date(acq_d.year + 1, 2, 28)
_XIRR_TOL = 1e-12
_XIRR_MAX_ITER = 200
_TICKER_RE = re.compile(r"^[A-Z0-9\-\&\.]{1,20}$")


class LedgerError(Exception):
    """Base error for ledger domain operations."""


class LedgerValidationError(LedgerError):
    """Raised on invalid payload, oversell, or invalid filter (maps to HTTP 400)."""


class LedgerNotFoundError(LedgerError):
    """Raised when a requested ledger record does not exist (maps to HTTP 404)."""


# ---------------------------------------------------------------------------
# Normalization & serialization helpers
# ---------------------------------------------------------------------------


def _normalize_ticker(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise LedgerValidationError("Ticker is required")
    ticker = canonical_ticker(raw)
    if not _TICKER_RE.match(ticker):
        raise LedgerValidationError(f"Invalid ticker format: {raw!r}")
    return ticker


def _normalize_trade_date(value: Union[datetime, date, str]) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise LedgerValidationError("trade_date cannot be empty")
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            try:
                parsed_date = date.fromisoformat(text)
                return datetime(parsed_date.year, parsed_date.month, parsed_date.day)
            except ValueError as exc:
                raise LedgerValidationError(f"Invalid trade_date: {value!r}") from exc
    raise LedgerValidationError(f"Unsupported trade_date type: {type(value).__name__}")


def _validate_non_negative_finite(name: str, value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise LedgerValidationError(f"{name} must be a valid number") from exc
    if not math.isfinite(num) or num < 0.0:
        raise LedgerValidationError(f"{name} must be a finite number >= 0")
    return num


def _validate_optional_positive_finite(name: str, value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise LedgerValidationError(f"{name} must be a valid number") from exc
    if not math.isfinite(num) or num <= 0.0:
        raise LedgerValidationError(f"{name} must be a finite number > 0")
    return num


def _parse_indian_fy(fy: str) -> Tuple[str, datetime, datetime]:
    """Parse an Indian Financial Year label into (normalized_label, start_dt, end_dt).

    Indian FY runs from April 1 (YYYY) 00:00:00 through March 31 (YYYY+1) 23:59:59.999999.
    Accepts formats such as:
    - '2024-25', 'FY2024-25', 'FY 2024-25'
    - '2024-2025', 'FY2024-2025'
    - 'FY25', 'FY2025' (meaning FY ending March 2025, i.e., 2024-04-01 .. 2025-03-31)
    """
    raw = str(fy).strip().upper().replace(" ", "")
    if raw.startswith("FY"):
        raw = raw[2:]

    m_range = re.fullmatch(r"(\d{4})-(\d{2}|\d{4})", raw)
    if m_range:
        start_year = int(m_range.group(1))
        end_part = m_range.group(2)
        end_year = int(end_part) if len(end_part) == 4 else (start_year // 100) * 100 + int(end_part)
        if end_year != start_year + 1:
            raise LedgerValidationError(
                f"Invalid Indian FY {fy!r}: end year must be start year + 1"
            )
    else:
        m_single = re.fullmatch(r"(\d{2}|\d{4})", raw)
        if not m_single:
            raise LedgerValidationError(
                f"Invalid Indian FY format {fy!r}; expected e.g. 'FY2024-25' or '2024-25'"
            )
        token = m_single.group(1)
        end_year = int(token) if len(token) == 4 else 2000 + int(token)
        start_year = end_year - 1

    normalized = f"FY{start_year}-{str(end_year)[-2:]}"
    start_dt = datetime(start_year, 4, 1, 0, 0, 0)
    end_dt = datetime(end_year, 3, 31, 23, 59, 59, 999999)
    return normalized, start_dt, end_dt


def serialize_transaction(txn: PortfolioTransaction) -> Dict[str, Any]:
    return {
        "id": txn.id,
        "ticker": txn.ticker,
        "position_id": txn.position_id,
        "txn_type": txn.txn_type,
        "trade_date": txn.trade_date.isoformat() if txn.trade_date else None,
        "trade_sequence": txn.trade_sequence,
        "quantity": txn.quantity,
        "price": txn.price,
        "fees": txn.fees,
        "taxes": txn.taxes,
        "currency": txn.currency,
        "fx_rate_to_base": txn.fx_rate_to_base,
        "split_ratio": txn.split_ratio,
        "source": txn.source,
        "idempotency_key": txn.idempotency_key,
        "notes": txn.notes,
        "created_at": txn.created_at.isoformat() if txn.created_at else None,
    }


def serialize_tax_lot(lot: TaxLot) -> Dict[str, Any]:
    return {
        "id": lot.id,
        "ticker": lot.ticker,
        "buy_transaction_id": lot.buy_transaction_id,
        "acquired_date": lot.acquired_date.isoformat() if lot.acquired_date else None,
        "original_quantity": lot.original_quantity,
        "remaining_quantity": lot.remaining_quantity,
        "unit_cost": lot.unit_cost,
        "unit_cost_net": lot.unit_cost_net,
        "currency": lot.currency,
        "status": lot.status,
    }


def serialize_disposal(disposal: RealizedLotDisposal) -> Dict[str, Any]:
    return {
        "id": disposal.id,
        "sell_transaction_id": disposal.sell_transaction_id,
        "tax_lot_id": disposal.tax_lot_id,
        "ticker": disposal.ticker,
        "disposal_date": disposal.disposal_date.isoformat() if disposal.disposal_date else None,
        "quantity_disposed": disposal.quantity_disposed,
        "cost_basis_unit": disposal.cost_basis_unit,
        "proceeds_unit": disposal.proceeds_unit,
        "allocated_fees": disposal.allocated_fees,
        "realized_pnl_gross": disposal.realized_pnl_gross,
        "realized_pnl_net": disposal.realized_pnl_net,
        "holding_period_days": disposal.holding_period_days,
        "term_class": disposal.term_class,
        "currency": disposal.currency,
    }


# ---------------------------------------------------------------------------
# Core FIFO replay engine
# ---------------------------------------------------------------------------


async def replay_fifo_for_ticker(db: AsyncSession, ticker: str) -> List[TaxLot]:
    """Deterministically rebuild all TaxLots and RealizedLotDisposals for ``ticker``.

    Must be called inside an active transaction or savepoint so that any
    ``LedgerValidationError`` (e.g., oversell) rolls back cleanly.
    """
    canonical = _normalize_ticker(ticker)

    # Clear derived lot state for this ticker (disposals first to satisfy FK constraints).
    await db.execute(
        delete(RealizedLotDisposal).where(RealizedLotDisposal.ticker == canonical)
    )
    await db.execute(delete(TaxLot).where(TaxLot.ticker == canonical))
    await db.flush()

    result = await db.execute(
        select(PortfolioTransaction)
        .where(PortfolioTransaction.ticker == canonical)
        .order_by(
            PortfolioTransaction.trade_date.asc(),
            PortfolioTransaction.trade_sequence.asc(),
            PortfolioTransaction.id.asc(),
        )
    )
    txns: Sequence[PortfolioTransaction] = result.scalars().all()

    all_lots: List[TaxLot] = []

    for txn in txns:
        ttype = txn.txn_type

        if ttype in ("BUY", "OPENING_BALANCE"):
            if txn.quantity <= 0:
                raise LedgerValidationError(
                    f"{ttype} transaction for {canonical} requires quantity > 0"
                )
            unit_cost = float(txn.price)
            unit_cost_net = unit_cost + (float(txn.fees) + float(txn.taxes)) / float(txn.quantity)
            lot = TaxLot(
                ticker=canonical,
                buy_transaction_id=txn.id,
                acquired_date=txn.trade_date,
                original_quantity=float(txn.quantity),
                remaining_quantity=float(txn.quantity),
                unit_cost=unit_cost,
                unit_cost_net=unit_cost_net,
                currency=txn.currency,
                status="OPEN",
            )
            db.add(lot)
            await db.flush()
            all_lots.append(lot)

        elif ttype == "SPLIT":
            if txn.source == "corporate_action_demerger" and txn.notes:
                try:
                    meta = json.loads(txn.notes)
                except (TypeError, ValueError):
                    meta = {}
                cost_factor = float(meta.get("parent_cost_factor", 1.0))
                if not math.isfinite(cost_factor) or cost_factor <= 0.0 or cost_factor > 1.0:
                    raise LedgerValidationError(
                        f"Invalid DEMERGER parent_cost_factor for {canonical}: {cost_factor!r}"
                    )
                for lot in all_lots:
                    if lot.remaining_quantity > _QTY_EPS:
                        lot.unit_cost = float(lot.unit_cost) * cost_factor
                        lot.unit_cost_net = float(lot.unit_cost_net) * cost_factor
                continue

            ratio = txn.split_ratio
            if ratio is None or ratio <= 0:
                raise LedgerValidationError(
                    f"SPLIT transaction for {canonical} requires split_ratio > 0"
                )
            for lot in all_lots:
                if lot.remaining_quantity > _QTY_EPS:
                    lot.original_quantity = float(lot.original_quantity) * ratio
                    lot.remaining_quantity = float(lot.remaining_quantity) * ratio
                    lot.unit_cost = float(lot.unit_cost) / ratio
                    lot.unit_cost_net = float(lot.unit_cost_net) / ratio

        elif ttype == "BONUS":
            # Indian Income-tax Act Sec 55(2)(aa)(iiia) & Sec 2(42A):
            # Bonus shares do NOT dilute the original lot's cost basis or inherit
            # its acquisition date; they create a separate zero-cost lot acquired
            # on the bonus allotment/effective date.
            open_lots = [lot for lot in all_lots if lot.remaining_quantity > _QTY_EPS]
            bonus_qty = 0.0
            if txn.split_ratio is not None and txn.split_ratio > 0:
                multiplier = float(txn.split_ratio)
                if multiplier <= 1.0:
                    raise LedgerValidationError(
                        f"BONUS transaction for {canonical} requires split_ratio > 1.0"
                    )
                bonus_ratio = multiplier - 1.0
                total_open = sum(float(lot.remaining_quantity) for lot in open_lots)
                bonus_qty = total_open * bonus_ratio
            elif txn.quantity > 0:
                bonus_qty = float(txn.quantity)
            else:
                raise LedgerValidationError(
                    f"BONUS transaction for {canonical} requires split_ratio > 1.0 or quantity > 0"
                )

            if bonus_qty > _QTY_EPS:
                lot = TaxLot(
                    ticker=canonical,
                    buy_transaction_id=txn.id,
                    acquired_date=txn.trade_date,
                    original_quantity=bonus_qty,
                    remaining_quantity=bonus_qty,
                    unit_cost=0.0,
                    unit_cost_net=0.0,
                    currency=txn.currency,
                    status="OPEN",
                )
                db.add(lot)
                await db.flush()
                all_lots.append(lot)

        elif ttype == "SELL":
            sell_qty = float(txn.quantity)
            if sell_qty <= 0:
                raise LedgerValidationError(
                    f"SELL transaction for {canonical} requires quantity > 0"
                )
            open_lots = [lot for lot in all_lots if lot.remaining_quantity > _QTY_EPS]
            available_qty = sum(float(lot.remaining_quantity) for lot in open_lots)
            if sell_qty > available_qty + _QTY_EPS:
                raise LedgerValidationError(
                    f"Oversell rejected for {canonical} on {txn.trade_date.date().isoformat()}: "
                    f"requested sell quantity {sell_qty:.6g} exceeds available open lots {available_qty:.6g}"
                )

            remaining_to_sell = sell_qty
            total_sell_costs = float(txn.fees) + float(txn.taxes)

            for lot in open_lots:
                if remaining_to_sell <= _QTY_EPS:
                    break
                qty_taken = min(float(lot.remaining_quantity), remaining_to_sell)
                if qty_taken <= _QTY_EPS:
                    continue

                sell_fee_alloc = total_sell_costs * (qty_taken / sell_qty)
                buy_fee_alloc = max(0.0, (float(lot.unit_cost_net) - float(lot.unit_cost)) * qty_taken)
                allocated_fees = sell_fee_alloc + buy_fee_alloc

                realized_gross = (float(txn.price) - float(lot.unit_cost)) * qty_taken
                realized_net = realized_gross - allocated_fees

                acq_d = lot.acquired_date.date()
                disp_d = txn.trade_date.date()
                holding_days = max(0, (disp_d - acq_d).days)
                # Indian Income-tax Act Sec 2(42A): listed equity is LTCG only if held
                # strictly MORE than 12 calendar months (handles leap years accurately).
                anniversary = _calendar_anniversary(acq_d)
                term_class = "LTCG" if disp_d > anniversary else "STCG"

                disposal = RealizedLotDisposal(
                    sell_transaction_id=txn.id,
                    tax_lot_id=lot.id,
                    ticker=canonical,
                    disposal_date=txn.trade_date,
                    quantity_disposed=qty_taken,
                    cost_basis_unit=float(lot.unit_cost),
                    proceeds_unit=float(txn.price),
                    allocated_fees=allocated_fees,
                    realized_pnl_gross=realized_gross,
                    realized_pnl_net=realized_net,
                    holding_period_days=holding_days,
                    term_class=term_class,
                    currency=txn.currency,
                )
                db.add(disposal)

                new_rem = float(lot.remaining_quantity) - qty_taken
                if new_rem <= _QTY_EPS:
                    lot.remaining_quantity = 0.0
                    lot.status = "CLOSED"
                else:
                    lot.remaining_quantity = new_rem
                    lot.status = "PARTIAL"

                remaining_to_sell -= qty_taken

        elif ttype in ("DIVIDEND", "FEE", "TAX"):
            # Cash-flow events do not modify share lots.
            continue

    await db.flush()
    return all_lots


# ---------------------------------------------------------------------------
# Public CRUD & query service functions
# ---------------------------------------------------------------------------


def _extract_payload_dict(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, dict):
        return dict(payload)
    if hasattr(payload, "model_dump"):
        return payload.model_dump()
    if hasattr(payload, "dict"):
        return payload.dict()
    raise LedgerValidationError("Unsupported transaction payload type")


async def record_transaction(db: AsyncSession, payload: Any) -> Dict[str, Any]:
    """Record a ledger transaction idempotently and replay FIFO lots for the ticker."""
    data = _extract_payload_dict(payload)

    idem_key_raw = data.get("idempotency_key")
    idem_key: Optional[str] = None
    if idem_key_raw is not None:
        idem_key = str(idem_key_raw).strip() or None
        if idem_key and len(idem_key) > 64:
            raise LedgerValidationError("idempotency_key must be at most 64 characters")

    # Idempotency check before validation/mutation
    if idem_key is not None:
        existing_res = await db.execute(
            select(PortfolioTransaction).where(PortfolioTransaction.idempotency_key == idem_key)
        )
        existing = existing_res.scalar_one_or_none()
        if existing is not None:
            lots_res = await db.execute(
                select(TaxLot)
                .where(TaxLot.ticker == existing.ticker)
                .order_by(TaxLot.acquired_date.asc(), TaxLot.id.asc())
            )
            lots = lots_res.scalars().all()
            return {
                "transaction": serialize_transaction(existing),
                "lots": [serialize_tax_lot(lot) for lot in lots],
                "idempotent_replay": True,
            }

    ticker = _normalize_ticker(data.get("ticker", ""))

    txn_type = str(data.get("txn_type", "")).strip().upper()
    if txn_type not in TXN_TYPES:
        raise LedgerValidationError(
            f"Unsupported txn_type {txn_type!r}; must be one of {', '.join(TXN_TYPES)}"
        )

    trade_date = _normalize_trade_date(data.get("trade_date"))
    trade_sequence = int(data.get("trade_sequence") or 0)
    quantity = _validate_non_negative_finite("quantity", data.get("quantity"), default=0.0)
    price = _validate_non_negative_finite("price", data.get("price"), default=0.0)
    fees = _validate_non_negative_finite("fees", data.get("fees"), default=0.0)
    taxes = _validate_non_negative_finite("taxes", data.get("taxes"), default=0.0)
    fx_rate_to_base = _validate_optional_positive_finite(
        "fx_rate_to_base", data.get("fx_rate_to_base")
    )
    split_ratio = _validate_optional_positive_finite("split_ratio", data.get("split_ratio"))

    currency_raw = data.get("currency")
    if currency_raw is None or not str(currency_raw).strip():
        currency = "INR" if ticker.endswith((".NS", ".BO")) else "USD"
    else:
        currency = str(currency_raw).strip().upper()
    if currency not in SUPPORTED_LEDGER_CURRENCIES:
        raise LedgerValidationError(
            f"Unsupported currency {currency!r}; must be one of {', '.join(SUPPORTED_LEDGER_CURRENCIES)}"
        )

    if txn_type in ("BUY", "OPENING_BALANCE", "SELL") and quantity <= 0:
        raise LedgerValidationError(f"{txn_type} requires quantity > 0")
    if txn_type == "SPLIT" and (split_ratio is None or split_ratio <= 0):
        raise LedgerValidationError("SPLIT requires split_ratio > 0")
    if txn_type == "BONUS" and (split_ratio is None or split_ratio <= 0) and quantity <= 0:
        raise LedgerValidationError("BONUS requires split_ratio > 0 or quantity > 0")

    source = str(data.get("source") or "manual").strip()[:32] or "manual"
    notes_raw = data.get("notes")
    notes = str(notes_raw).strip()[:250] if notes_raw is not None else None
    position_id = data.get("position_id")

    txn = PortfolioTransaction(
        ticker=ticker,
        position_id=position_id,
        txn_type=txn_type,
        trade_date=trade_date,
        trade_sequence=trade_sequence,
        quantity=quantity,
        price=price,
        fees=fees,
        taxes=taxes,
        currency=currency,
        fx_rate_to_base=fx_rate_to_base,
        split_ratio=split_ratio,
        source=source,
        idempotency_key=idem_key,
        notes=notes,
    )

    try:
        async with db.begin_nested():
            db.add(txn)
            await db.flush()
            lots = await replay_fifo_for_ticker(db, ticker)
        await db.commit()
        await db.refresh(txn)
    except LedgerError:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise

    return {
        "transaction": serialize_transaction(txn),
        "lots": [serialize_tax_lot(lot) for lot in lots],
        "idempotent_replay": False,
    }


async def get_transactions(
    db: AsyncSession,
    ticker: Optional[str] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """List ledger transactions ordered newest-first (with optional ticker filter)."""
    stmt = select(PortfolioTransaction)
    if ticker is not None and str(ticker).strip():
        stmt = stmt.where(PortfolioTransaction.ticker == _normalize_ticker(ticker))
    stmt = stmt.order_by(
        PortfolioTransaction.trade_date.desc(),
        PortfolioTransaction.trade_sequence.desc(),
        PortfolioTransaction.id.desc(),
    ).limit(max(1, int(limit)))

    result = await db.execute(stmt)
    return [serialize_transaction(row) for row in result.scalars().all()]


async def delete_transaction(db: AsyncSession, txn_id: int) -> Dict[str, Any]:
    """Delete a transaction by ID and deterministically re-replay FIFO for its ticker."""
    result = await db.execute(
        select(PortfolioTransaction).where(PortfolioTransaction.id == txn_id)
    )
    txn = result.scalar_one_or_none()
    if txn is None:
        raise LedgerNotFoundError(f"Transaction {txn_id} not found")

    ticker = txn.ticker
    try:
        async with db.begin_nested():
            # Remove derived rows first to satisfy foreign key constraints before deleting txn.
            await db.execute(
                delete(RealizedLotDisposal).where(RealizedLotDisposal.ticker == ticker)
            )
            await db.execute(delete(TaxLot).where(TaxLot.ticker == ticker))
            await db.flush()

            await db.delete(txn)
            await db.flush()

            lots = await replay_fifo_for_ticker(db, ticker)
        await db.commit()
    except LedgerError:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise

    return {
        "deleted_id": txn_id,
        "ticker": ticker,
        "lots": [serialize_tax_lot(lot) for lot in lots],
    }


async def get_tax_lots(
    db: AsyncSession,
    ticker: Optional[str] = None,
    include_closed: bool = False,
) -> List[Dict[str, Any]]:
    """Return FIFO tax lots (open/partial by default, or all when include_closed=True)."""
    stmt = select(TaxLot)
    if ticker is not None and str(ticker).strip():
        stmt = stmt.where(TaxLot.ticker == _normalize_ticker(ticker))
    if not include_closed:
        stmt = stmt.where(TaxLot.status != "CLOSED")
    stmt = stmt.order_by(TaxLot.ticker.asc(), TaxLot.acquired_date.asc(), TaxLot.id.asc())

    result = await db.execute(stmt)
    return [serialize_tax_lot(lot) for lot in result.scalars().all()]


async def get_realized_gains(
    db: AsyncSession,
    ticker: Optional[str] = None,
    fy: Optional[str] = None,
) -> Dict[str, Any]:
    """Return FIFO realized lot disposals and STCG/LTCG totals with optional Indian FY filter."""
    stmt = select(RealizedLotDisposal)
    normalized_ticker: Optional[str] = None
    if ticker is not None and str(ticker).strip():
        normalized_ticker = _normalize_ticker(ticker)
        stmt = stmt.where(RealizedLotDisposal.ticker == normalized_ticker)

    normalized_fy: Optional[str] = None
    if fy is not None and str(fy).strip():
        normalized_fy, start_dt, end_dt = _parse_indian_fy(fy)
        stmt = stmt.where(
            RealizedLotDisposal.disposal_date >= start_dt,
            RealizedLotDisposal.disposal_date <= end_dt,
        )

    stmt = stmt.order_by(
        RealizedLotDisposal.disposal_date.asc(),
        RealizedLotDisposal.id.asc(),
    )
    result = await db.execute(stmt)
    rows = result.scalars().all()

    stcg_gross = 0.0
    stcg_net = 0.0
    ltcg_gross = 0.0
    ltcg_net = 0.0
    total_fees = 0.0
    stcg_count = 0
    ltcg_count = 0

    for row in rows:
        total_fees += float(row.allocated_fees)
        if row.term_class == "STCG":
            stcg_gross += float(row.realized_pnl_gross)
            stcg_net += float(row.realized_pnl_net)
            stcg_count += 1
        else:
            ltcg_gross += float(row.realized_pnl_gross)
            ltcg_net += float(row.realized_pnl_net)
            ltcg_count += 1

    return {
        "disposals": [serialize_disposal(row) for row in rows],
        "summary": {
            "ticker": normalized_ticker,
            "fy": normalized_fy,
            "stcg_gross": stcg_gross,
            "stcg_net": stcg_net,
            "ltcg_gross": ltcg_gross,
            "ltcg_net": ltcg_net,
            "total_realized_pnl_gross": stcg_gross + ltcg_gross,
            "total_realized_pnl_net": stcg_net + ltcg_net,
            "total_allocated_fees": total_fees,
            "stcg_count": stcg_count,
            "ltcg_count": ltcg_count,
            "total_count": stcg_count + ltcg_count,
        },
    }


# ---------------------------------------------------------------------------
# Quant-honest XIRR solver
# ---------------------------------------------------------------------------


def _xnpv_and_deriv(rate: float, flows: Sequence[Tuple[float, float]]) -> Tuple[float, float]:
    """Compute XNPV(r) and d(XNPV)/dr for (year_fraction, amount) pairs."""
    one_plus_r = 1.0 + rate
    if one_plus_r <= 0.0:
        return math.nan, math.nan
    npv = 0.0
    d_npv = 0.0
    for t, cf in flows:
        if t == 0.0:
            npv += cf
            continue
        try:
            discount = one_plus_r ** t
        except OverflowError:
            return math.nan, math.nan
        if discount == 0.0 or not math.isfinite(discount):
            return math.nan, math.nan
        term = cf / discount
        npv += term
        d_npv -= t * term / one_plus_r
    return npv, d_npv


def _xnpv(rate: float, flows: Sequence[Tuple[float, float]]) -> float:
    npv, _ = _xnpv_and_deriv(rate, flows)
    return npv


def _solve_xirr_rate(dated_flows: Sequence[Tuple[date, float]]) -> Optional[float]:
    """Solve for annualized XIRR rate converging to < 1e-10, or return None on non-convergence."""
    if len(dated_flows) < 2:
        return None
    d0 = min(d for d, _ in dated_flows)
    from app.services import rust_accel

    amounts = [float(cf) for _, cf in dated_flows]
    day_offsets = [float((d - d0).days) for d, _ in dated_flows]
    return rust_accel.compute_xirr(amounts, day_offsets)


def _transaction_cash_flow(txn: PortfolioTransaction) -> float:
    """Convert a ledger transaction into a signed investor cash flow (outflow < 0, inflow > 0)."""
    fx = float(txn.fx_rate_to_base) if txn.fx_rate_to_base is not None else 1.0
    ttype = txn.txn_type
    qty = float(txn.quantity)
    price = float(txn.price)
    fees = float(txn.fees)
    taxes = float(txn.taxes)

    if txn.source == "corporate_action_demerger":
        return 0.0

    if ttype in ("BUY", "OPENING_BALANCE"):
        raw = -(qty * price + fees + taxes)
    elif ttype == "SELL":
        raw = qty * price - fees - taxes
    elif ttype == "DIVIDEND":
        gross = qty * price if qty > 0 else price
        raw = gross - fees - taxes
    elif ttype == "FEE":
        cost = fees + taxes if (fees + taxes) > 0 else (qty * price if qty > 0 else price)
        raw = -cost
    elif ttype == "TAX":
        cost = taxes + fees if (taxes + fees) > 0 else (qty * price if qty > 0 else price)
        raw = -cost
    else:
        # SPLIT / BONUS are non-cash corporate actions
        return 0.0

    return raw * fx


async def compute_portfolio_xirr(
    db: AsyncSession,
    current_market_value: float,
    as_of: Optional[Union[datetime, date, str]] = None,
) -> Dict[str, Any]:
    """Compute annualized portfolio XIRR from ledger cash flows + terminal market value.

    Strict quant honesty: returns ``{"xirr": None, "status": "unavailable", "reason": ...}``
    whenever inputs are non-finite/negative, fewer than 2 distinct dated cash flows exist,
    all cash flows share a single sign, or root-finding fails to converge.
    """
    if as_of is None:
        as_of_dt = datetime.now(timezone.utc).replace(tzinfo=None)
    elif isinstance(as_of, date) and not isinstance(as_of, datetime):
        as_of_dt = datetime(as_of.year, as_of.month, as_of.day, 23, 59, 59, 999999)
    elif isinstance(as_of, str) and "T" not in as_of and " " not in as_of.strip():
        parsed_d = _normalize_trade_date(as_of).date()
        as_of_dt = datetime(parsed_d.year, parsed_d.month, parsed_d.day, 23, 59, 59, 999999)
    else:
        as_of_dt = _normalize_trade_date(as_of)
    as_of_date = as_of_dt.date()

    try:
        cmv = float(current_market_value)
    except (TypeError, ValueError):
        return {
            "xirr": None,
            "status": "unavailable",
            "reason": "current_market_value must be a finite non-negative number",
            "as_of": as_of_date.isoformat(),
        }
    if not math.isfinite(cmv) or cmv < 0.0:
        return {
            "xirr": None,
            "status": "unavailable",
            "reason": "current_market_value must be a finite non-negative number",
            "as_of": as_of_date.isoformat(),
        }

    result = await db.execute(
        select(PortfolioTransaction)
        .where(PortfolioTransaction.trade_date <= as_of_dt)
        .order_by(
            PortfolioTransaction.trade_date.asc(),
            PortfolioTransaction.trade_sequence.asc(),
            PortfolioTransaction.id.asc(),
        )
    )
    txns = result.scalars().all()

    by_date: Dict[date, float] = defaultdict(float)
    total_invested = 0.0
    total_returned = 0.0

    currencies_seen = {str(t.currency or "INR").upper() for t in txns}
    if len(currencies_seen) > 1:
        missing_fx = [
            t.ticker for t in txns
            if str(t.currency or "INR").upper() != "INR" and t.fx_rate_to_base is None
        ]
        if missing_fx:
            return {
                "xirr": None,
                "status": "unavailable",
                "reason": "Mixed-currency transactions require explicit fx_rate_to_base for non-INR legs",
                "as_of": as_of_date.isoformat(),
            }

    for txn in txns:
        cf = _transaction_cash_flow(txn)
        if abs(cf) <= 1e-12:
            continue
        by_date[txn.trade_date.date()] += cf
        if cf < 0:
            total_invested += -cf
        else:
            total_returned += cf

    if cmv > 0.0:
        by_date[as_of_date] += cmv

    dated_flows: List[Tuple[date, float]] = sorted(
        ((d, amt) for d, amt in by_date.items() if abs(amt) > 1e-12),
        key=lambda item: item[0],
    )

    if len(dated_flows) < 2:
        return {
            "xirr": None,
            "status": "unavailable",
            "reason": "At least 2 distinct cash flow dates are required to compute XIRR",
            "as_of": as_of_date.isoformat(),
            "current_market_value": cmv,
            "distinct_dates": len(dated_flows),
        }

    has_positive = any(amt > 0.0 for _, amt in dated_flows)
    has_negative = any(amt < 0.0 for _, amt in dated_flows)
    if not (has_positive and has_negative):
        return {
            "xirr": None,
            "status": "unavailable",
            "reason": "All cash flows share the same sign; XIRR requires both outflows and inflows",
            "as_of": as_of_date.isoformat(),
            "current_market_value": cmv,
            "distinct_dates": len(dated_flows),
        }

    rate = _solve_xirr_rate(dated_flows)
    if rate is None or not math.isfinite(rate):
        return {
            "xirr": None,
            "status": "unavailable",
            "reason": "XIRR root-finding failed to converge for the cash flow schedule",
            "as_of": as_of_date.isoformat(),
            "current_market_value": cmv,
            "distinct_dates": len(dated_flows),
        }

    return {
        "xirr": rate,
        "xirr_pct": round(rate * 100.0, 6),
        "status": "ok",
        "reason": None,
        "as_of": as_of_date.isoformat(),
        "current_market_value": cmv,
        "distinct_dates": len(dated_flows),
        "cash_flow_count": len(dated_flows),
        "total_invested": total_invested,
        "total_returned": total_returned,
    }


# ---------------------------------------------------------------------------
# Corporate Actions (SPLIT, BONUS, DEMERGER) & Indian Tax Schedule (Sec 112A)
# ---------------------------------------------------------------------------

_GRANDFATHERING_CUTOFF = date(2018, 1, 31)
_BUDGET_2024_RATE_CHANGE_DATE = date(2024, 7, 23)
_INDIAN_LTCG_EXEMPTION_PRE_BUDGET2024_INR = 100_000.0
_INDIAN_STCG_TAX_RATE_PRE_BUDGET2024 = 0.15
_INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024 = 0.10
_INDIAN_LTCG_EXEMPTION_INR = 125_000.0
_INDIAN_STCG_TAX_RATE = 0.20
_INDIAN_LTCG_TAX_RATE = 0.125


def _indian_cg_rates_for_date(d: date) -> Tuple[float, float, float]:
    """Return (stcg_rate, ltcg_rate, ltcg_exemption_inr) for Indian listed equity on date ``d``.

    Finance (No. 2) Act, 2024 effective 23-Jul-2024:
    - Before 2024-07-23: 15% STCG (Sec 111A), 10% LTCG (Sec 112A), Rs 1,00,000 exemption.
    - On/after 2024-07-23: 20% STCG (Sec 111A), 12.5% LTCG (Sec 112A), Rs 1,25,000 exemption.
    """
    if d < _BUDGET_2024_RATE_CHANGE_DATE:
        return (
            _INDIAN_STCG_TAX_RATE_PRE_BUDGET2024,
            _INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024,
            _INDIAN_LTCG_EXEMPTION_PRE_BUDGET2024_INR,
        )
    return (
        _INDIAN_STCG_TAX_RATE,
        _INDIAN_LTCG_TAX_RATE,
        _INDIAN_LTCG_EXEMPTION_INR,
    )


def _simulate_open_lots_as_of(
    txns: Sequence[PortfolioTransaction],
    eff_dt: datetime,
    eff_seq: int = 0,
) -> List[Dict[str, Any]]:
    """Simulate FIFO lots in memory up to (eff_dt, eff_seq) matching replay_fifo_for_ticker."""
    lots: List[Dict[str, Any]] = []
    for txn in txns:
        if txn.trade_date > eff_dt or (txn.trade_date == eff_dt and txn.trade_sequence > eff_seq):
            break
        ttype = txn.txn_type
        if ttype in ("BUY", "OPENING_BALANCE"):
            qty = float(txn.quantity)
            if qty <= 0.0:
                continue
            unit_cost = float(txn.price)
            unit_cost_net = unit_cost + (float(txn.fees) + float(txn.taxes)) / qty
            lots.append(
                {
                    "acquired_date": txn.trade_date,
                    "remaining_quantity": qty,
                    "unit_cost": unit_cost,
                    "unit_cost_net": unit_cost_net,
                    "currency": txn.currency,
                }
            )
        elif ttype == "SPLIT":
            if txn.source == "corporate_action_demerger" and txn.notes:
                try:
                    meta = json.loads(txn.notes)
                except (TypeError, ValueError):
                    meta = {}
                cost_factor = float(meta.get("parent_cost_factor", 1.0))
                if math.isfinite(cost_factor) and 0.0 < cost_factor <= 1.0:
                    for lot in lots:
                        if lot["remaining_quantity"] > _QTY_EPS:
                            lot["unit_cost"] *= cost_factor
                            lot["unit_cost_net"] *= cost_factor
                continue
            ratio = txn.split_ratio
            if ratio is not None and ratio > 0.0:
                for lot in lots:
                    if lot["remaining_quantity"] > _QTY_EPS:
                        lot["remaining_quantity"] *= float(ratio)
                        lot["unit_cost"] /= float(ratio)
                        lot["unit_cost_net"] /= float(ratio)
        elif ttype == "BONUS":
            # Indian Income-tax Act Sec 55(2)(aa)(iiia) & Sec 2(42A):
            # Bonus shares form a separate zero-cost lot acquired on txn.trade_date.
            open_lots = [lot for lot in lots if lot["remaining_quantity"] > _QTY_EPS]
            bonus_qty = 0.0
            if txn.split_ratio is not None and txn.split_ratio > 1.0:
                bonus_ratio = float(txn.split_ratio) - 1.0
                total_open = sum(lot["remaining_quantity"] for lot in open_lots)
                bonus_qty = total_open * bonus_ratio
            elif txn.quantity > 0.0:
                bonus_qty = float(txn.quantity)
            if bonus_qty > _QTY_EPS:
                lots.append(
                    {
                        "acquired_date": txn.trade_date,
                        "remaining_quantity": bonus_qty,
                        "unit_cost": 0.0,
                        "unit_cost_net": 0.0,
                        "currency": txn.currency,
                    }
                )
        elif ttype == "SELL":
            rem_to_sell = float(txn.quantity)
            for lot in lots:
                if rem_to_sell <= _QTY_EPS:
                    break
                if lot["remaining_quantity"] <= _QTY_EPS:
                    continue
                taken = min(lot["remaining_quantity"], rem_to_sell)
                new_rem = lot["remaining_quantity"] - taken
                lot["remaining_quantity"] = 0.0 if new_rem <= _QTY_EPS else new_rem
                rem_to_sell -= taken
    return [lot for lot in lots if lot["remaining_quantity"] > _QTY_EPS]


def _indian_fy_for_date(dt: date) -> str:
    """Return normalized Indian Financial Year label (Apr 1 - Mar 31), e.g. 'FY2024-25'."""
    start_year = dt.year if dt.month >= 4 else dt.year - 1
    end_year = start_year + 1
    return f"FY{start_year}-{str(end_year)[-2:]}"


async def apply_corporate_action(
    db: AsyncSession,
    portfolio_id: str,
    ticker: str,
    action_type: str,
    ratio: float,
    effective_date: Union[datetime, date, str],
    cost_allocation_pct: Optional[float] = None,
    demerged_ticker: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply SPLIT, BONUS, or DEMERGER corporate action without corrupting historical cashflows.

    Conventions:
    - ``SPLIT``: ``ratio`` is the split factor (e.g., ``5.0`` for a 5:1 split -> qty * 5, unit_cost / 5).
    - ``BONUS``: ``ratio`` is bonus shares per existing share (e.g., ``1.0`` for a 1:1 bonus ->
      appends a separate zero-cost tax lot of ``existing_qty * ratio`` acquired on ``effective_date``
      per Indian Income-tax Act Sec 55(2)(aa)(iiia) & Sec 2(42A), leaving original lots unchanged).
    - ``DEMERGER``: ``ratio`` is demerged shares received per parent share; ``cost_allocation_pct``
      (in ``(0, 100)``) specifies the percentage of parent cost basis transferred to ``demerged_ticker``.
      Demerged tax lots inherit the parent lot's ``acquired_date`` (Indian Income-tax Act Sec 2(42A) & 49(2C)).
    """
    canonical = _normalize_ticker(ticker)
    action = str(action_type or "").strip().upper()
    if action not in ("SPLIT", "BONUS", "DEMERGER"):
        raise LedgerValidationError(
            f"Unsupported action_type {action_type!r}; expected SPLIT, BONUS, or DEMERGER"
        )

    eff_dt = _normalize_trade_date(effective_date)
    ratio_val = _validate_optional_positive_finite("ratio", ratio)
    if ratio_val is None:
        raise LedgerValidationError("ratio must be a finite number > 0")

    if action in ("SPLIT", "BONUS"):
        multiplier = ratio_val if action == "SPLIT" else (1.0 + ratio_val)
        if not math.isfinite(multiplier) or multiplier <= 0.0:
            raise LedgerValidationError("Computed share multiplier must be finite and > 0")

        txn = PortfolioTransaction(
            ticker=canonical,
            txn_type=action,
            trade_date=eff_dt,
            trade_sequence=0,
            quantity=0.0,
            price=0.0,
            fees=0.0,
            taxes=0.0,
            currency="INR" if canonical.endswith((".NS", ".BO")) else "USD",
            split_ratio=multiplier,
            source="corporate_action",
            notes=f"{action} ratio={ratio_val:g} multiplier={multiplier:g}",
        )
        try:
            async with db.begin_nested():
                db.add(txn)
                await db.flush()
                lots = await replay_fifo_for_ticker(db, canonical)
            await db.commit()
            await db.refresh(txn)
        except LedgerError:
            await db.rollback()
            raise
        except Exception:
            await db.rollback()
            raise

        return {
            "portfolio_id": str(portfolio_id),
            "action_type": action,
            "ticker": canonical,
            "ratio": ratio_val,
            "multiplier": multiplier,
            "effective_date": eff_dt.date().isoformat(),
            "transaction": serialize_transaction(txn),
            "lots": [serialize_tax_lot(lot) for lot in lots],
        }

    # DEMERGER
    if not demerged_ticker or not str(demerged_ticker).strip():
        raise LedgerValidationError("demerged_ticker is required for DEMERGER")
    demerged_canonical = _normalize_ticker(demerged_ticker)
    if demerged_canonical == canonical:
        raise LedgerValidationError("demerged_ticker must differ from parent ticker")

    alloc_pct = _validate_optional_positive_finite("cost_allocation_pct", cost_allocation_pct)
    if alloc_pct is None or alloc_pct >= 100.0:
        raise LedgerValidationError("cost_allocation_pct must be strictly between 0 and 100")

    alloc_frac = alloc_pct / 100.0
    parent_cost_factor = 1.0 - alloc_frac

    # Reconstruct exact open parent lots as of effective_date via in-memory FIFO replay
    # so post-effective_date sells/splits/bonuses do not distort demerger entitlements.
    parent_txns_res = await db.execute(
        select(PortfolioTransaction)
        .where(PortfolioTransaction.ticker == canonical)
        .order_by(
            PortfolioTransaction.trade_date.asc(),
            PortfolioTransaction.trade_sequence.asc(),
            PortfolioTransaction.id.asc(),
        )
    )
    open_parent_lots = _simulate_open_lots_as_of(
        parent_txns_res.scalars().all(),
        eff_dt,
        eff_seq=0,
    )
    if not open_parent_lots:
        raise LedgerValidationError(
            f"No open tax lots found for {canonical} on or before {eff_dt.date().isoformat()}"
        )

    parent_meta_obj = {
        "action": "DEMERGER",
        "demerged_ticker": demerged_canonical,
        "ratio": ratio_val,
        "cost_allocation_pct": alloc_pct,
        "parent_cost_factor": parent_cost_factor,
    }
    parent_meta = json.dumps(parent_meta_obj, separators=(",", ":"))
    if len(parent_meta) > 250:
        parent_meta = json.dumps(
            {
                "action": "DEMERGER",
                "demerged_ticker": demerged_canonical,
                "parent_cost_factor": parent_cost_factor,
            },
            separators=(",", ":"),
        )

    parent_txn = PortfolioTransaction(
        ticker=canonical,
        txn_type="SPLIT",
        trade_date=eff_dt,
        trade_sequence=0,
        quantity=0.0,
        price=0.0,
        fees=0.0,
        taxes=0.0,
        currency=open_parent_lots[0]["currency"],
        split_ratio=1.0,
        source="corporate_action_demerger",
        notes=parent_meta,
    )

    demerged_txns: List[PortfolioTransaction] = []
    for idx, p_lot in enumerate(open_parent_lots):
        parent_qty = float(p_lot["remaining_quantity"])
        orig_unit_cost = float(p_lot["unit_cost"])
        orig_unit_cost_net = float(p_lot["unit_cost_net"])
        demerged_qty = parent_qty * ratio_val

        # Derive demerged cost as the exact complement of retained parent cost to prevent rounding drift
        retained_unit_cost = orig_unit_cost * parent_cost_factor
        retained_unit_cost_net = orig_unit_cost_net * parent_cost_factor
        demerged_unit_cost = (orig_unit_cost - retained_unit_cost) / ratio_val
        transferred_total_net = (orig_unit_cost_net - retained_unit_cost_net) * parent_qty
        demerged_total_fees = max(0.0, transferred_total_net - demerged_qty * demerged_unit_cost)

        demerged_txns.append(
            PortfolioTransaction(
                ticker=demerged_canonical,
                txn_type="OPENING_BALANCE",
                trade_date=p_lot["acquired_date"],
                trade_sequence=idx,
                quantity=demerged_qty,
                price=demerged_unit_cost,
                fees=demerged_total_fees,
                taxes=0.0,
                currency=p_lot["currency"],
                source="corporate_action_demerger",
                notes=f"DEMERGER from {canonical} eff={eff_dt.date().isoformat()} alloc={alloc_pct:g}%",
            )
        )

    try:
        async with db.begin_nested():
            db.add(parent_txn)
            for d_txn in demerged_txns:
                db.add(d_txn)
            await db.flush()
            parent_lots = await replay_fifo_for_ticker(db, canonical)
            demerged_lots = await replay_fifo_for_ticker(db, demerged_canonical)
        await db.commit()
        await db.refresh(parent_txn)
    except LedgerError:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise

    return {
        "portfolio_id": str(portfolio_id),
        "action_type": "DEMERGER",
        "ticker": canonical,
        "demerged_ticker": demerged_canonical,
        "ratio": ratio_val,
        "cost_allocation_pct": alloc_pct,
        "parent_cost_retention_pct": round(100.0 - alloc_pct, 6),
        "effective_date": eff_dt.date().isoformat(),
        "transaction": serialize_transaction(parent_txn),
        "parent_lots": [serialize_tax_lot(lot) for lot in parent_lots],
        "demerged_lots": [serialize_tax_lot(lot) for lot in demerged_lots],
    }


def _resolve_lake_fmv_2018(
    symbol_or_isin: str,
    *,
    lake: Any = None,
) -> Optional[float]:
    """Look up statutory 31-Jan-2018 Section 112A FMV via bfinance LakeClient.fmv_2018.

    Gracefully returns ``None`` if the data lake is unavailable or the security is missing.
    """
    token = str(symbol_or_isin or "").strip()
    if not token:
        return None
    client = lake
    if client is None:
        try:
            from bfinance.lake.client import default_lake

            client = default_lake()
        except Exception:
            return None
    fmv_fn = getattr(client, "fmv_2018", None)
    if not callable(fmv_fn):
        return None
    try:
        mapping = fmv_fn([token])
    except Exception:
        return None
    if not isinstance(mapping, dict) or not mapping:
        return None
    raw_val = mapping.get(token)
    if raw_val is None:
        raw_val = mapping.get(token.upper())
    if raw_val is None and len(mapping) == 1:
        raw_val = next(iter(mapping.values()))
    try:
        val = float(raw_val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return val if (math.isfinite(val) and val > 0.0) else None


async def resolve_portfolio_ticker_scope(
    db: AsyncSession,
    portfolio_id: Union[int, str, None],
) -> Optional[set[str]]:
    """Resolve the set of ticker strings scoped to ``portfolio_id``.

    Returns:
    - ``None`` for the default single-ledger portfolio (``None``, ``""``,
      ``"default"``, ``0``, ``"0"``, or legacy ``1`` when no ``FamilyPortfolio``
      row with ``id == 1`` exists).
    - A set of uppercase raw + canonical ticker strings for an existing
      ``FamilyPortfolio`` row.
    - An empty ``set()`` for any non-default or unknown portfolio id so callers
      fail closed instead of leaking rows from another portfolio.
    """
    if portfolio_id is None:
        return None
    raw = str(portfolio_id).strip()
    if not raw or raw.lower() in ("default", "p1"):
        return None
    try:
        pid = int(raw)
    except ValueError:
        return set()
    if pid == 0:
        return None

    from app.services.family_portfolio_service import (
        FamilyPortfolio,
        FamilyPosition,
        ensure_family_portfolio_tables,
    )

    await ensure_family_portfolio_tables(db)
    pf_row = (
        await db.execute(select(FamilyPortfolio).where(FamilyPortfolio.id == pid))
    ).scalar_one_or_none()
    if pf_row is None:
        return None if pid == 1 else set()

    pos_res = await db.execute(
        select(FamilyPosition.ticker).where(FamilyPosition.portfolio_id == pid)
    )
    tickers: set[str] = set()
    for tk_raw in pos_res.scalars().all():
        if not tk_raw:
            continue
        norm = str(tk_raw).strip().upper()
        if norm:
            tickers.add(norm)
            tickers.add(canonical_ticker(norm))
    return tickers


async def generate_indian_tax_report(
    db: AsyncSession,
    portfolio_id: str,
    financial_year: Optional[str] = None,
    grandfathering_fmv: Optional[Dict[str, float]] = None,
    *,
    lake: Any = None,
) -> Dict[str, Any]:
    """Generate Indian Income-tax capital gains schedule (FIFO STCG vs LTCG).

    Implements:
    - Indian Financial Year windowing (April 1 - March 31)
    - FIFO realized STCG (<= 12 months / 365 days) vs LTCG (> 12 months)
    - Section 112A / 55(2)(ac) 31-Jan-2018 grandfathering for pre-Feb-2018 LTCG lots:
      ``deemed_cost = max(actual_cost, min(fmv_31jan2018, sale_price))``
    - Annual Rs 1,25,000 (Rs 1.25L) LTCG exemption per financial year
    """
    normalized_fmv: Dict[str, float] = {}
    if grandfathering_fmv:
        for raw_tk, raw_val in grandfathering_fmv.items():
            val = _validate_optional_positive_finite(f"grandfathering_fmv[{raw_tk}]", raw_val)
            if val is not None:
                norm_tk = _normalize_ticker(raw_tk)
                normalized_fmv[norm_tk] = val
                # Also index without exchange suffix for fallback matching
                base_tk = norm_tk.split(".")[0]
                normalized_fmv.setdefault(base_tk, val)

    ticker_scope = await resolve_portfolio_ticker_scope(db, portfolio_id)

    buy_txn = aliased(PortfolioTransaction)
    sell_txn = aliased(PortfolioTransaction)
    stmt = (
        select(
            RealizedLotDisposal,
            TaxLot.acquired_date,
            TaxLot.unit_cost,
            TaxLot.unit_cost_net,
            TaxLot.original_quantity,
            buy_txn.taxes,
            sell_txn.taxes,
            sell_txn.quantity,
        )
        .join(TaxLot, RealizedLotDisposal.tax_lot_id == TaxLot.id)
        .outerjoin(buy_txn, TaxLot.buy_transaction_id == buy_txn.id)
        .outerjoin(sell_txn, RealizedLotDisposal.sell_transaction_id == sell_txn.id)
    )
    if ticker_scope is not None:
        if ticker_scope:
            stmt = stmt.where(RealizedLotDisposal.ticker.in_(ticker_scope))
        else:
            stmt = stmt.where(false())

    normalized_fy: Optional[str] = None
    fy_start_dt: Optional[datetime] = None
    if financial_year is not None and str(financial_year).strip():
        normalized_fy, fy_start_dt, end_dt = _parse_indian_fy(financial_year)
        stmt = stmt.where(
            RealizedLotDisposal.disposal_date >= fy_start_dt,
            RealizedLotDisposal.disposal_date <= end_dt,
        )

    stmt = stmt.order_by(
        RealizedLotDisposal.disposal_date.asc(),
        RealizedLotDisposal.id.asc(),
    )
    result = await db.execute(stmt)
    rows = result.all()

    fy_buckets: Dict[str, Dict[str, Any]] = {}
    disposal_items: List[Dict[str, Any]] = []
    lake_fmv_cache: Dict[str, Optional[float]] = {}

    for (
        disposal,
        acquired_dt,
        lot_unit_cost,
        lot_unit_cost_net,
        lot_orig_qty,
        buy_txn_taxes,
        sell_txn_taxes,
        sell_txn_qty,
    ) in rows:
        disp_date = disposal.disposal_date.date()
        acq_date = acquired_dt.date() if acquired_dt else disp_date
        fy_label = _indian_fy_for_date(disp_date)
        is_post_budget2024 = disp_date >= _BUDGET_2024_RATE_CHANGE_DATE

        qty = float(disposal.quantity_disposed)
        actual_cost = float(disposal.cost_basis_unit)
        sale_price = float(disposal.proceeds_unit)
        alloc_fees = float(disposal.allocated_fees)
        term_class = disposal.term_class

        buy_fee_alloc = min(
            alloc_fees,
            max(0.0, (float(lot_unit_cost_net) - float(lot_unit_cost)) * qty),
        )
        sell_fee_alloc = max(0.0, alloc_fees - buy_fee_alloc)

        # Sec 48 (7th proviso): Securities Transaction Tax (STT, stored in txn.taxes)
        # is NOT deductible in computing statutory capital gains, while brokerage,
        # exchange charges, stamp duty, and GST (txn.fees) remain deductible.
        buy_stt_alloc = (
            float(buy_txn_taxes) * (qty / float(lot_orig_qty))
            if buy_txn_taxes is not None and lot_orig_qty is not None and float(lot_orig_qty) > 0.0
            else 0.0
        )
        sell_stt_alloc = (
            float(sell_txn_taxes) * (qty / float(sell_txn_qty))
            if sell_txn_taxes is not None and sell_txn_qty is not None and float(sell_txn_qty) > 0.0
            else 0.0
        )

        deemed_cost = actual_cost
        effective_fees = alloc_fees
        effective_stt = min(effective_fees, max(0.0, buy_stt_alloc + sell_stt_alloc))
        grandfathered = False
        fmv_used: Optional[float] = None
        fmv_source: Optional[str] = None

        if term_class == "LTCG" and acq_date <= _GRANDFATHERING_CUTOFF:
            fmv = normalized_fmv.get(disposal.ticker) or normalized_fmv.get(disposal.ticker.split(".")[0])
            if fmv is not None:
                fmv_source = "manual"
            else:
                if disposal.ticker not in lake_fmv_cache:
                    lake_fmv_cache[disposal.ticker] = _resolve_lake_fmv_2018(
                        disposal.ticker, lake=lake
                    )
                fmv = lake_fmv_cache[disposal.ticker]
                if fmv is not None:
                    fmv_source = "lake_sec112a_2018"

            if fmv is not None and math.isfinite(fmv) and fmv > 0.0:
                fmv_used = fmv
                actual_cost_with_buy_fees = actual_cost + (buy_fee_alloc / qty if qty > 0.0 else 0.0)
                fmv_capped = min(fmv, sale_price)
                if fmv_capped > actual_cost_with_buy_fees + 1e-12:
                    deemed_cost = fmv_capped
                    grandfathered = True
                    # Sec 112A / 55(2)(ac): 31-Jan-2018 FMV substitutes original acquisition cost
                    # (including pre-2018 buy fees), so only transfer (sell) fees remain deductible.
                    effective_fees = sell_fee_alloc
                    effective_stt = min(effective_fees, max(0.0, sell_stt_alloc))

        deductible_fees = max(0.0, effective_fees - effective_stt)
        pnl_gross = (sale_price - deemed_cost) * qty
        pnl_net = pnl_gross - effective_fees
        taxable_capital_gain = pnl_gross - deductible_fees

        if fy_label not in fy_buckets:
            fy_buckets[fy_label] = {
                "financial_year": fy_label,
                "stcg_gross": 0.0,
                "stcg_net": 0.0,
                "stcg_taxable_pre": 0.0,
                "stcg_taxable_post": 0.0,
                "ltcg_gross": 0.0,
                "ltcg_net": 0.0,
                "ltcg_taxable_pre": 0.0,
                "ltcg_taxable_post": 0.0,
                "has_pre_budget2024": False,
                "has_post_budget2024": False,
                "stcg_count": 0,
                "ltcg_count": 0,
                "grandfathered_count": 0,
                "total_allocated_fees": 0.0,
                "total_non_deductible_stt": 0.0,
            }

        bucket = fy_buckets[fy_label]
        bucket["total_allocated_fees"] += effective_fees
        bucket["total_non_deductible_stt"] += effective_stt
        if is_post_budget2024:
            bucket["has_post_budget2024"] = True
        else:
            bucket["has_pre_budget2024"] = True

        if term_class == "STCG":
            bucket["stcg_gross"] += pnl_gross
            bucket["stcg_net"] += pnl_net
            if is_post_budget2024:
                bucket["stcg_taxable_post"] += taxable_capital_gain
            else:
                bucket["stcg_taxable_pre"] += taxable_capital_gain
            bucket["stcg_count"] += 1
        else:
            bucket["ltcg_gross"] += pnl_gross
            bucket["ltcg_net"] += pnl_net
            if is_post_budget2024:
                bucket["ltcg_taxable_post"] += taxable_capital_gain
            else:
                bucket["ltcg_taxable_pre"] += taxable_capital_gain
            bucket["ltcg_count"] += 1
            if grandfathered:
                bucket["grandfathered_count"] += 1

        disposal_items.append(
            {
                "disposal_id": disposal.id,
                "ticker": disposal.ticker,
                "financial_year": fy_label,
                "acquired_date": acq_date.isoformat(),
                "disposal_date": disp_date.isoformat(),
                "holding_period_days": disposal.holding_period_days,
                "term_class": term_class,
                "quantity_disposed": qty,
                "actual_cost_unit": round(actual_cost, 6),
                "grandfathering_fmv_unit": round(fmv_used, 6) if fmv_used is not None else None,
                "grandfathering_fmv_source": fmv_source,
                "deemed_cost_unit": round(deemed_cost, 6),
                "grandfathered": grandfathered,
                "proceeds_unit": round(sale_price, 6),
                "allocated_fees": round(effective_fees, 6),
                "allocated_stt": round(effective_stt, 6),
                "deductible_fees": round(deductible_fees, 6),
                "realized_pnl_gross": round(pnl_gross, 6),
                "realized_pnl_net": round(pnl_net, 6),
                "taxable_capital_gain": round(taxable_capital_gain, 6),
                "currency": disposal.currency,
            }
        )

    by_fy: List[Dict[str, Any]] = []
    tot_stcg_gross = 0.0
    tot_stcg_net = 0.0
    tot_ltcg_gross = 0.0
    tot_ltcg_net = 0.0
    tot_stcl_offset = 0.0
    tot_exemption_used = 0.0
    tot_taxable_ltcg = 0.0
    tot_taxable_stcg = 0.0
    tot_est_stcg_tax = 0.0
    tot_est_ltcg_tax = 0.0
    tot_grandfathered = 0
    tot_fees = 0.0
    tot_stt = 0.0

    for fy_label in sorted(fy_buckets.keys()):
        b = fy_buckets[fy_label]
        stcg_pre = b["stcg_taxable_pre"]
        stcg_post = b["stcg_taxable_post"]
        ltcg_pre = b["ltcg_taxable_pre"]
        ltcg_post = b["ltcg_taxable_post"]
        stcg_stat_net = stcg_pre + stcg_post
        ltcg_stat_net = ltcg_pre + ltcg_post

        # Date-keyed exemption limit: Rs 1,00,000 if all disposals are pre-2024-07-23,
        # Rs 1,25,000 once any disposal is on/after 2024-07-23.
        fy_exemption_limit = (
            _INDIAN_LTCG_EXEMPTION_PRE_BUDGET2024_INR
            if (b["has_pre_budget2024"] and not b["has_post_budget2024"])
            else _INDIAN_LTCG_EXEMPTION_INR
        )

        # Sec 70(2) intra-head set-off: STCL can offset LTCG before LTCG exemption & tax
        stcl_offset = min(max(0.0, ltcg_stat_net), max(0.0, -stcg_stat_net))
        ltcg_after_setoff = ltcg_stat_net - stcl_offset

        exemption_used = min(max(0.0, ltcg_after_setoff), fy_exemption_limit)
        taxable_ltcg = max(0.0, ltcg_after_setoff - fy_exemption_limit)
        taxable_stcg = max(0.0, stcg_stat_net)

        # Split-rate STCG tax (offset any intra-FY STCL against 20% post bucket first, then 15% pre)
        stcg_loss_intra = max(0.0, -stcg_pre) + max(0.0, -stcg_post)
        stcg_pos_post = max(0.0, stcg_post)
        stcg_pos_pre = max(0.0, stcg_pre)
        taxable_stcg_post = max(0.0, stcg_pos_post - stcg_loss_intra)
        stcg_loss_rem = max(0.0, stcg_loss_intra - stcg_pos_post)
        taxable_stcg_pre = max(0.0, stcg_pos_pre - stcg_loss_rem)
        est_stcg_tax = (
            taxable_stcg_pre * _INDIAN_STCG_TAX_RATE_PRE_BUDGET2024
            + taxable_stcg_post * _INDIAN_STCG_TAX_RATE
        )

        # Split-rate LTCG tax (apply LTCL, Sec 70(2) STCL offset, and exemption against 12.5% post first, then 10% pre)
        ltcg_deductions = max(0.0, -ltcg_pre) + max(0.0, -ltcg_post) + stcl_offset + exemption_used
        ltcg_pos_post = max(0.0, ltcg_post)
        ltcg_pos_pre = max(0.0, ltcg_pre)
        taxable_ltcg_post = max(0.0, ltcg_pos_post - ltcg_deductions)
        ltcg_ded_rem = max(0.0, ltcg_deductions - ltcg_pos_post)
        taxable_ltcg_pre = max(0.0, ltcg_pos_pre - ltcg_ded_rem)
        est_ltcg_tax = (
            taxable_ltcg_pre * _INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024
            + taxable_ltcg_post * _INDIAN_LTCG_TAX_RATE
        )

        fy_summary = {
            "financial_year": fy_label,
            "stcg_gross": round(b["stcg_gross"], 6),
            "stcg_net": round(b["stcg_net"], 6),
            "ltcg_gross": round(b["ltcg_gross"], 6),
            "ltcg_net": round(b["ltcg_net"], 6),
            "stcl_setoff_against_ltcg_inr": round(stcl_offset, 6),
            "ltcg_exemption_limit": fy_exemption_limit,
            "ltcg_exemption_used": round(exemption_used, 6),
            "taxable_ltcg": round(taxable_ltcg, 6),
            "taxable_stcg": round(taxable_stcg, 6),
            "estimated_stcg_tax": round(est_stcg_tax, 6),
            "estimated_ltcg_tax": round(est_ltcg_tax, 6),
            "estimated_total_tax": round(est_stcg_tax + est_ltcg_tax, 6),
            "stcg_count": b["stcg_count"],
            "ltcg_count": b["ltcg_count"],
            "grandfathered_count": b["grandfathered_count"],
            "total_allocated_fees": round(b["total_allocated_fees"], 6),
            "total_non_deductible_stt": round(b["total_non_deductible_stt"], 6),
        }
        by_fy.append(fy_summary)

        tot_stcg_gross += b["stcg_gross"]
        tot_stcg_net += b["stcg_net"]
        tot_ltcg_gross += b["ltcg_gross"]
        tot_ltcg_net += b["ltcg_net"]
        tot_stcl_offset += stcl_offset
        tot_exemption_used += exemption_used
        tot_taxable_ltcg += taxable_ltcg
        tot_taxable_stcg += taxable_stcg
        tot_est_stcg_tax += est_stcg_tax
        tot_est_ltcg_tax += est_ltcg_tax
        tot_grandfathered += b["grandfathered_count"]
        tot_fees += b["total_allocated_fees"]
        tot_stt += b["total_non_deductible_stt"]

    # Determine top-level headline rates/exemption based on requested FY (if historical)
    if fy_start_dt is not None and fy_start_dt.year < 2024:
        headline_stcg_rate = _INDIAN_STCG_TAX_RATE_PRE_BUDGET2024
        headline_ltcg_rate = _INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024
        headline_exemption = _INDIAN_LTCG_EXEMPTION_PRE_BUDGET2024_INR
    else:
        headline_stcg_rate = _INDIAN_STCG_TAX_RATE
        headline_ltcg_rate = _INDIAN_LTCG_TAX_RATE
        headline_exemption = _INDIAN_LTCG_EXEMPTION_INR

    return {
        "portfolio_id": str(portfolio_id),
        "financial_year": normalized_fy or "ALL",
        "ltcg_exemption_limit": headline_exemption,
        "tax_rates": {
            "stcg_rate": headline_stcg_rate,
            "ltcg_rate": headline_ltcg_rate,
            "pre_budget_2024_stcg_rate": _INDIAN_STCG_TAX_RATE_PRE_BUDGET2024,
            "pre_budget_2024_ltcg_rate": _INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024,
            "rate_change_date": _BUDGET_2024_RATE_CHANGE_DATE.isoformat(),
            "grandfathering_cutoff": _GRANDFATHERING_CUTOFF.isoformat(),
        },
        "summary": {
            "stcg_gross": round(tot_stcg_gross, 6),
            "stcg_net": round(tot_stcg_net, 6),
            "ltcg_gross": round(tot_ltcg_gross, 6),
            "ltcg_net": round(tot_ltcg_net, 6),
            "stcl_setoff_against_ltcg_inr": round(tot_stcl_offset, 6),
            "ltcg_exemption_used": round(tot_exemption_used, 6),
            "taxable_ltcg": round(tot_taxable_ltcg, 6),
            "taxable_stcg": round(tot_taxable_stcg, 6),
            "estimated_stcg_tax": round(tot_est_stcg_tax, 6),
            "estimated_ltcg_tax": round(tot_est_ltcg_tax, 6),
            "estimated_total_tax": round(tot_est_stcg_tax + tot_est_ltcg_tax, 6),
            "total_allocated_fees": round(tot_fees, 6),
            "total_non_deductible_stt": round(tot_stt, 6),
            "grandfathered_disposals_count": tot_grandfathered,
            "total_disposals": len(disposal_items),
        },
        "by_financial_year": by_fy,
        "disposals": disposal_items,
    }
def simulate_fifo_indian_tax_lots(
    trades: Sequence[Tuple[int, float, float, bool, Optional[float]]],
) -> Dict[str, Any]:
    """Compute Indian Equity FIFO realized STCG/LTCG (with optional Sec 112A FMV) via Rust kernel.

    Each trade tuple is ``(epoch_day, quantity, price, is_buy, fmv_jan31_2018_or_none)``.
    """
    stcg, ltcg, matched, open_lots = rust_accel.fifo_indian_tax_lots(trades)
    return {
        "stcg": float(stcg),
        "ltcg": float(ltcg),
        "total_realized_gain": float(stcg + ltcg),
        "matched_lots": [
            {
                "buy_day": int(m[0]),
                "sell_day": int(m[1]),
                "quantity": float(m[2]),
                "effective_cost": float(m[3]),
                "sell_price": float(m[4]),
                "gain": float(m[5]),
                "holding_days": int(m[6]),
                "term_class": "LTCG" if bool(m[7]) else "STCG",
            }
            for m in matched
        ],
        "open_lots": [
            {
                "buy_day": int(o[0]),
                "remaining_quantity": float(o[1]),
                "unit_cost": float(o[2]),
                "fmv_2018": o[3],
            }
            for o in open_lots
        ],
    }


# ---------------------------------------------------------------------------
# Unrealized Tax-Loss & Rs 1.25L LTCG Harvest Planner
# ---------------------------------------------------------------------------

_STCL_SET_OFF_RULE = (
    "Section 70/74 IT Act: Short-Term Capital Loss (STCL) can be set off against both "
    "STCG and LTCG; unabsorbed loss can be carried forward for up to 8 assessment years."
)
_LTCL_SET_OFF_RULE = (
    "Section 70/74 IT Act: Long-Term Capital Loss (LTCL) can be set off ONLY against "
    "LTCG (not STCG); unabsorbed loss can be carried forward for up to 8 assessment years."
)


def _resolve_harvest_cost_schedule_date(target_date: date) -> Tuple[date, Optional[str]]:
    """Resolve a date covered by bfinance.costs.bundled_schedule() with explicit fallback reason."""
    import bfinance.costs as bf_costs

    sched = bf_costs.bundled_schedule()
    if sched.covers(target_date):
        return target_date, None
    if sched.ceiling is not None and target_date > sched.ceiling:
        return sched.ceiling, "requested_date_after_schedule_ceiling"
    if sched.floor is not None and target_date < sched.floor:
        return sched.floor, "requested_date_before_schedule_floor"
    fallback = sched.ceiling or sched.stt_circular.effective_from or sched.floor or target_date
    return fallback, "requested_date_outside_schedule_window"


def _quote_round_trip_statutory_cost_inr(
    trade_value_inr: float,
    trade_date: date,
    brokerage_pct: float,
) -> Tuple[float, date, Optional[str]]:
    """Quote delivery round-trip statutory cost via bfinance.costs.quote."""
    if trade_value_inr <= 0.0:
        return 0.0, trade_date, None
    import bfinance.costs as bf_costs

    sched = bf_costs.bundled_schedule()
    sched_date, fallback_reason = _resolve_harvest_cost_schedule_date(trade_date)
    try:
        q = bf_costs.quote(
            "delivery_buy",
            "delivery_sell",
            trade_date=sched_date,
            buy_amount=trade_value_inr,
            sell_amount=trade_value_inr,
            brokerage_pct=brokerage_pct,
            schedule=sched,
        )
    except bf_costs.CostScheduleCoverageError:
        sched_date = sched.ceiling or sched.stt_circular.effective_from or sched.floor
        fallback_reason = "cost_schedule_coverage_fallback"
        q = bf_costs.quote(
            "delivery_buy",
            "delivery_sell",
            trade_date=sched_date,
            buy_amount=trade_value_inr,
            sell_amount=trade_value_inr,
            brokerage_pct=brokerage_pct,
            schedule=sched,
        )
    return round(float(q.round_trip_rupees), 2), sched_date, fallback_reason


async def analyze_tax_harvest(
    db: AsyncSession,
    portfolio_id: int,
    as_of_date: Optional[date] = None,
    fy_realized_ltcg_inr: float = 0.0,
    fy_realized_stcg_inr: float = 0.0,
    brokerage_pct: float = 0.0,
) -> Dict[str, Any]:
    """Analyze open FIFO TaxLots for LTCG cliff alerts, Rs 1.25L LTCG harvest, and STCL/LTCL loss harvesting."""
    if not math.isfinite(brokerage_pct) or brokerage_pct < 0.0 or brokerage_pct > 5.0:
        raise LedgerValidationError("brokerage_pct must be a finite number between 0.0 and 5.0")
    if not math.isfinite(fy_realized_ltcg_inr):
        raise LedgerValidationError("fy_realized_ltcg_inr must be a finite number")
    if not math.isfinite(fy_realized_stcg_inr):
        raise LedgerValidationError("fy_realized_stcg_inr must be a finite number")

    as_of = as_of_date if as_of_date is not None else date.today()
    financial_year = _indian_fy_for_date(as_of)

    stcg_tax_rate, ltcg_tax_rate, ltcg_exemption_limit_inr = _indian_cg_rates_for_date(as_of)
    ltcg_exemption_used_inr = round(min(ltcg_exemption_limit_inr, max(0.0, float(fy_realized_ltcg_inr))), 2)
    ltcg_exemption_remaining_inr = round(
        max(0.0, ltcg_exemption_limit_inr - max(0.0, float(fy_realized_ltcg_inr))), 2
    )

    price_by_ticker: Dict[str, float] = {}
    held_qty_by_ticker: Optional[Dict[str, float]] = None
    use_default_positions = portfolio_id in (None, 0)
    if not use_default_positions:
        from app.services.family_portfolio_service import (
            FamilyPortfolio,
            FamilyPosition,
            ensure_family_portfolio_tables,
        )

        await ensure_family_portfolio_tables(db)
        pf_row = (
            await db.execute(
                select(FamilyPortfolio).where(FamilyPortfolio.id == portfolio_id)
            )
        ).scalar_one_or_none()
        if pf_row is None:
            if portfolio_id == 1:
                use_default_positions = True
            else:
                raise LedgerValidationError(f"Unknown family portfolio_id: {portfolio_id}")
        else:
            pos_res = await db.execute(
                select(FamilyPosition).where(FamilyPosition.portfolio_id == portfolio_id)
            )
            held_qty_by_ticker = {}
            for pos in pos_res.scalars().all():
                tk = canonical_ticker(pos.ticker)
                qty_pos = float(pos.quantity or 0.0)
                lp = float(pos.last_price or 0.0)
                if math.isfinite(qty_pos) and qty_pos > _QTY_EPS:
                    held_qty_by_ticker[tk] = held_qty_by_ticker.get(tk, 0.0) + qty_pos
                if math.isfinite(lp) and lp > 0.0:
                    price_by_ticker[tk] = lp

    if use_default_positions:
        pos_res = await db.execute(select(PortfolioPosition))
        for pos in pos_res.scalars().all():
            lp = float(pos.last_price or 0.0)
            if math.isfinite(lp) and lp > 0.0:
                price_by_ticker[canonical_ticker(pos.ticker)] = lp

    lot_res = await db.execute(
        select(TaxLot)
        .where(TaxLot.remaining_quantity > _QTY_EPS, TaxLot.status != "CLOSED")
        .order_by(TaxLot.acquired_date.asc(), TaxLot.id.asc())
    )
    open_lots = lot_res.scalars().all()
    if held_qty_by_ticker is not None:
        open_lots = [
            lot
            for lot in open_lots
            if held_qty_by_ticker.get(canonical_ticker(lot.ticker), 0.0) > _QTY_EPS
        ]

    ltcg_cliff_alerts: List[Dict[str, Any]] = []
    ltcg_125k_harvest_plan: List[Dict[str, Any]] = []
    tax_loss_harvest_candidates: List[Dict[str, Any]] = []

    cost_schedule_date, _ = _resolve_harvest_cost_schedule_date(as_of)
    remaining_exemption = ltcg_exemption_remaining_inr

    for lot in open_lots:
        tk = canonical_ticker(lot.ticker)
        current_price = price_by_ticker.get(tk)
        if current_price is None or current_price <= 0.0:
            continue

        qty = float(lot.remaining_quantity)
        if held_qty_by_ticker is not None:
            rem_held = held_qty_by_ticker.get(tk, 0.0)
            if rem_held <= _QTY_EPS:
                continue
            qty = min(qty, rem_held)
            held_qty_by_ticker[tk] = max(0.0, rem_held - qty)
        unit_cost = float(lot.unit_cost)
        buy_date = (
            lot.acquired_date.date()
            if isinstance(lot.acquired_date, datetime)
            else lot.acquired_date
        )
        holding_days = max(0, (as_of - buy_date).days)
        anniversary = _calendar_anniversary(buy_date)
        is_ltcg = as_of > anniversary
        days_to_ltcg = (anniversary - as_of).days + 1
        gain_per_share = current_price - unit_cost
        unrealized_pnl = gain_per_share * qty

        # 1. LTCG Cliff Alerts: profitable STCG lots within 30 calendar days of crossing >12m anniversary
        if unrealized_pnl > 0.0 and not is_ltcg and 1 <= days_to_ltcg <= 30:
            tax_saved_by_waiting = unrealized_pnl * (stcg_tax_rate - ltcg_tax_rate)
            ltcg_cliff_alerts.append(
                {
                    "ticker": tk,
                    "lot_id": lot.id,
                    "buy_date": buy_date.isoformat(),
                    "holding_days": holding_days,
                    "days_to_ltcg": days_to_ltcg,
                    "quantity": round(qty, 4),
                    "unit_cost_inr": round(unit_cost, 2),
                    "current_price_inr": round(current_price, 2),
                    "unrealized_gain_inr": round(unrealized_pnl, 2),
                    "tax_saved_by_waiting_inr": round(tax_saved_by_waiting, 2),
                }
            )

        # 2. Rs 1.25L LTCG Harvest Plan: profitable LTCG lots (as_of > 12-month anniversary) in FIFO order
        if unrealized_pnl > 0.0 and is_ltcg and remaining_exemption > 1e-6:
            max_shares_for_exemption = remaining_exemption / gain_per_share
            qty_to_harvest = round(min(qty, max_shares_for_exemption), 4)
            if qty_to_harvest > _QTY_EPS:
                harvested_gain = round(qty_to_harvest * gain_per_share, 2)
                trade_value = round(qty_to_harvest * current_price, 2)
                est_tax_saved = round(harvested_gain * ltcg_tax_rate, 2)
                rt_cost, used_sched_date, _ = _quote_round_trip_statutory_cost_inr(
                    trade_value_inr=trade_value,
                    trade_date=as_of,
                    brokerage_pct=float(brokerage_pct),
                )
                cost_schedule_date = used_sched_date
                net_benefit = round(est_tax_saved - rt_cost, 2)
                if est_tax_saved > rt_cost and net_benefit > 0.0:
                    ltcg_125k_harvest_plan.append(
                        {
                            "ticker": tk,
                            "lot_id": lot.id,
                            "buy_date": buy_date.isoformat(),
                            "holding_days": holding_days,
                            "available_quantity": round(qty, 4),
                            "quantity_to_harvest": qty_to_harvest,
                            "unit_cost_inr": round(unit_cost, 2),
                            "current_price_inr": round(current_price, 2),
                            "trade_value_inr": trade_value,
                            "harvested_gain_inr": harvested_gain,
                            "estimated_tax_saved_inr": est_tax_saved,
                            "round_trip_statutory_cost_inr": rt_cost,
                            "net_benefit_inr": net_benefit,
                        }
                    )
                    remaining_exemption = max(0.0, remaining_exemption - harvested_gain)

        # 3. Tax-Loss Harvest Candidates: open lots with unrealized_loss_inr < 0
        if unrealized_pnl < 0.0:
            loss_class = "LTCL" if is_ltcg else "STCL"
            set_off_rule = _LTCL_SET_OFF_RULE if loss_class == "LTCL" else _STCL_SET_OFF_RULE
            offset_rate = ltcg_tax_rate if loss_class == "LTCL" else stcg_tax_rate
            est_loss_tax_saved = round(abs(unrealized_pnl) * offset_rate, 2)
            tax_loss_harvest_candidates.append(
                {
                    "ticker": tk,
                    "lot_id": lot.id,
                    "buy_date": buy_date.isoformat(),
                    "holding_days": holding_days,
                    "quantity": round(qty, 4),
                    "unit_cost_inr": round(unit_cost, 2),
                    "current_price_inr": round(current_price, 2),
                    "unrealized_loss_inr": round(unrealized_pnl, 2),
                    "loss_class": loss_class,
                    "set_off_rule": set_off_rule,
                    "estimated_tax_saved_inr": est_loss_tax_saved,
                }
            )

    total_potential_tax_saved_inr = round(
        sum(item["tax_saved_by_waiting_inr"] for item in ltcg_cliff_alerts)
        + sum(item["net_benefit_inr"] for item in ltcg_125k_harvest_plan)
        + sum(item["estimated_tax_saved_inr"] for item in tax_loss_harvest_candidates),
        2,
    )

    return {
        "portfolio_id": portfolio_id,
        "as_of_date": as_of.isoformat(),
        "financial_year": financial_year,
        "cost_schedule_date": cost_schedule_date.isoformat(),
        "ltcg_exemption_limit_inr": ltcg_exemption_limit_inr,
        "ltcg_exemption_used_inr": ltcg_exemption_used_inr,
        "ltcg_exemption_remaining_inr": ltcg_exemption_remaining_inr,
        "total_potential_tax_saved_inr": total_potential_tax_saved_inr,
        "ltcg_cliff_alerts": ltcg_cliff_alerts,
        "ltcg_125k_harvest_plan": ltcg_125k_harvest_plan,
        "tax_loss_harvest_candidates": tax_loss_harvest_candidates,
    }
