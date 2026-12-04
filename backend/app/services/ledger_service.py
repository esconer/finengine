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

import math
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ledger import (
    PortfolioTransaction,
    RealizedLotDisposal,
    SUPPORTED_LEDGER_CURRENCIES,
    TXN_TYPES,
    TaxLot,
)
from app.services.data_service import canonical_ticker

_QTY_EPS = 1e-9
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
            open_lots = [lot for lot in all_lots if lot.remaining_quantity > _QTY_EPS]
            if txn.split_ratio is not None and txn.split_ratio > 0:
                multiplier = float(txn.split_ratio)
                for lot in open_lots:
                    lot.original_quantity = float(lot.original_quantity) * multiplier
                    lot.remaining_quantity = float(lot.remaining_quantity) * multiplier
                    lot.unit_cost = float(lot.unit_cost) / multiplier
                    lot.unit_cost_net = float(lot.unit_cost_net) / multiplier
            elif txn.quantity > 0:
                total_open = sum(float(lot.remaining_quantity) for lot in open_lots)
                if total_open > _QTY_EPS:
                    multiplier = (total_open + float(txn.quantity)) / total_open
                    for lot in open_lots:
                        lot.original_quantity = float(lot.original_quantity) * multiplier
                        lot.remaining_quantity = float(lot.remaining_quantity) * multiplier
                        lot.unit_cost = float(lot.unit_cost) / multiplier
                        lot.unit_cost_net = float(lot.unit_cost_net) / multiplier
                else:
                    lot = TaxLot(
                        ticker=canonical,
                        buy_transaction_id=txn.id,
                        acquired_date=txn.trade_date,
                        original_quantity=float(txn.quantity),
                        remaining_quantity=float(txn.quantity),
                        unit_cost=0.0,
                        unit_cost_net=0.0,
                        currency=txn.currency,
                        status="OPEN",
                    )
                    db.add(lot)
                    await db.flush()
                    all_lots.append(lot)
            else:
                raise LedgerValidationError(
                    f"BONUS transaction for {canonical} requires split_ratio > 0 or quantity > 0"
                )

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
                try:
                    anniversary = acq_d.replace(year=acq_d.year + 1)
                except ValueError:
                    # Feb 29 -> Feb 28 in non-leap year
                    anniversary = date(acq_d.year + 1, 2, 28)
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

    if rust_accel.is_rust_available():
        amounts = [float(cf) for _, cf in dated_flows]
        day_offsets = [float((d - d0).days) for d, _ in dated_flows]
        return rust_accel.compute_xirr(amounts, day_offsets)

    flows = [((d - d0).days / 365.0, cf) for d, cf in dated_flows]
    scale = max(1.0, sum(abs(cf) for _, cf in flows))

    # 1. Newton-Raphson from several well-behaved starting guesses
    for guess in (0.1, 0.0, 0.25, -0.25, 0.5, -0.5, 1.0):
        r = guess
        for _ in range(_XIRR_MAX_ITER):
            npv, d_npv = _xnpv_and_deriv(r, flows)
            if not (math.isfinite(npv) and math.isfinite(d_npv)):
                break
            if abs(npv) <= _XIRR_TOL * scale:
                if r > -1.0 and math.isfinite(r):
                    return r
                break
            if abs(d_npv) < 1e-18:
                break
            step = npv / d_npv
            r_next = r - step
            if not math.isfinite(r_next) or r_next <= -0.999999999 or r_next > 1e6:
                break
            r = r_next
            if abs(step) <= _XIRR_TOL:
                check_npv = _xnpv(r, flows)
                if math.isfinite(check_npv) and abs(check_npv) <= 1e-8 * scale and r > -1.0:
                    return r
                break

    # 2. Guaranteed bracketed bisection fallback over (-0.999999, 1000.0)
    grid = [
        -0.999999,
        -0.9999,
        -0.99,
        -0.95,
        -0.9,
        -0.75,
        -0.5,
        -0.25,
        -0.1,
        0.0,
        0.1,
        0.25,
        0.5,
        1.0,
        2.0,
        5.0,
        10.0,
        25.0,
        50.0,
        100.0,
        500.0,
        1000.0,
    ]
    bracket: Optional[Tuple[float, float, float, float]] = None
    best_dist = float("inf")
    prev_r = grid[0]
    prev_f = _xnpv(prev_r, flows)
    for curr_r in grid[1:]:
        curr_f = _xnpv(curr_r, flows)
        if math.isfinite(prev_f) and math.isfinite(curr_f):
            if abs(prev_f) <= _XIRR_TOL * scale:
                return prev_r
            if abs(curr_f) <= _XIRR_TOL * scale:
                return curr_r
            if (prev_f > 0.0) != (curr_f > 0.0):
                dist = abs(0.5 * (prev_r + curr_r))
                if dist < best_dist:
                    best_dist = dist
                    bracket = (prev_r, curr_r, prev_f, curr_f)
        prev_r, prev_f = curr_r, curr_f

    if bracket is None:
        return None

    lo, hi, f_lo, _ = bracket
    for _ in range(250):
        mid = 0.5 * (lo + hi)
        f_mid = _xnpv(mid, flows)
        if not math.isfinite(f_mid):
            return None
        if abs(f_mid) <= _XIRR_TOL * scale or abs(hi - lo) <= _XIRR_TOL:
            return mid
        if f_lo * f_mid <= 0.0:
            hi = mid
        else:
            lo = mid
            f_lo = f_mid

    mid = 0.5 * (lo + hi)
    final_npv = _xnpv(mid, flows)
    if math.isfinite(final_npv) and abs(final_npv) <= 1e-8 * scale:
        return mid
    return None


def _transaction_cash_flow(txn: PortfolioTransaction) -> float:
    """Convert a ledger transaction into a signed investor cash flow (outflow < 0, inflow > 0)."""
    fx = float(txn.fx_rate_to_base) if txn.fx_rate_to_base is not None else 1.0
    ttype = txn.txn_type
    qty = float(txn.quantity)
    price = float(txn.price)
    fees = float(txn.fees)
    taxes = float(txn.taxes)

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
