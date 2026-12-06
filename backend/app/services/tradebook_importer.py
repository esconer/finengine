"""
Local-first CSV Tradebook Importer for Indian & Generic Portfolio Ledgers.

Supports zero-auth local CSV parsing and idempotent import for:
- Zerodha Kite tradebook CSV
- Groww tradebook CSV
- Generic FinEngine CSV (`date,ticker,side,quantity,price,fees,currency`)

Enforces finite positive quantities/prices, NSE/BSE symbol normalization
(e.g., `RELIANCE` -> `RELIANCE.NS`), in-batch + cross-import deduplication,
and chronological ordering before FIFO ledger replay.
"""

from __future__ import annotations

import csv
from datetime import datetime
import hashlib
import io
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ledger_service import LedgerValidationError, record_transaction

SUPPORTED_BROKER_FORMATS = ("zerodha", "groww", "generic")
_VALID_SYMBOL_RE = re.compile(r"^[A-Z0-9\-\&\.]{1,20}$")
_LEGAL_SUFFIX_RE = re.compile(r"(?:\s+(?:LIMITED|LTD\.?|PVT\.?|PRIVATE))+$", re.IGNORECASE)
_EXECUTED_STATUSES = {"", "executed", "completed", "complete", "success", "filled", "traded"}

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%d-%m-%Y %I:%M %p",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d-%m-%Y",
    "%d/%m/%Y %I:%M %p",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
    "%d-%b-%Y %H:%M:%S",
    "%d-%b-%Y",
    "%Y/%m/%d",
)


class TradebookImportError(ValueError):
    """Raised when a CSV tradebook cannot be parsed or format is unsupported."""


def _normalize_header(raw: str) -> str:
    cleaned = raw.lstrip("\ufeff").strip().lower()
    cleaned = re.sub(r"[\s\-/]+", "_", cleaned)
    return cleaned.strip("_")


def detect_csv_format(headers: Sequence[str]) -> str:
    """Auto-detect broker CSV format from header column names."""
    norm = {_normalize_header(h) for h in headers if h and h.strip()}
    if not norm:
        raise TradebookImportError("CSV header row is empty")

    # Zerodha Kite tradebook headers
    if "symbol" in norm and "trade_type" in norm and (
        {"trade_id", "order_execution_time", "segment", "isin", "trade_date"} & norm
    ):
        return "zerodha"

    # Groww tradebook headers
    if (
        "stock_name" in norm
        or "execution_date_and_time" in norm
        or "exchange_order_id" in norm
    ) and ({"symbol", "stock_name"} & norm):
        return "groww"

    # Generic FinEngine CSV headers
    if {"date", "ticker", "side", "quantity", "price"}.issubset(norm):
        return "generic"

    if "symbol" in norm and "trade_type" in norm:
        return "zerodha"

    raise TradebookImportError(
        f"Unable to auto-detect tradebook CSV format from headers: {sorted(norm)}"
    )


def normalize_tradebook_symbol(
    raw_symbol: str,
    *,
    exchange: Optional[str] = None,
    currency: Optional[str] = None,
    broker_format: str = "generic",
) -> str:
    """Normalize broker symbol to FinEngine canonical ticker (e.g. RELIANCE -> RELIANCE.NS)."""
    sym = str(raw_symbol or "").strip().upper()
    if not sym:
        raise TradebookImportError("Symbol/ticker is empty")

    # Strip common Indian broker series suffixes like -EQ, -BE, -BZ
    for suffix in ("-EQ", "-BE", "-BZ", "-SM", "-ST"):
        if sym.endswith(suffix) and len(sym) > len(suffix):
            sym = sym[: -len(suffix)]
            break

    exch = str(exchange or "").strip().upper()
    curr = str(currency or "").strip().upper()

    if not sym.endswith((".NS", ".BO")):
        if exch in ("BSE", "BOM"):
            sym = f"{sym}.BO"
        elif exch in ("NSE", "NSI", "NSE_EQ"):
            sym = f"{sym}.NS"
        elif broker_format in ("zerodha", "groww"):
            sym = f"{sym}.NS"
        elif curr != "USD" and "." not in sym:
            sym = f"{sym}.NS"

    if not _VALID_SYMBOL_RE.match(sym):
        raise TradebookImportError(f"Invalid normalized ticker {sym!r} from {raw_symbol!r}")
    return sym


def _parse_datetime(raw: str) -> datetime:
    text = str(raw or "").strip()
    if not text:
        raise TradebookImportError("Trade date is empty")
    if text.endswith("Z"):
        text = text[:-1]
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise TradebookImportError(f"Unrecognized trade date format: {raw!r}")


def _parse_positive_finite(name: str, raw: Any) -> float:
    text = str(raw if raw is not None else "").strip().replace(",", "")
    if not text:
        raise TradebookImportError(f"{name} is missing")
    try:
        val = float(text)
    except ValueError as exc:
        raise TradebookImportError(f"{name} is not a valid number: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise TradebookImportError(f"{name} must be a finite number > 0, got {raw!r}")
    return val


def _parse_non_negative_finite(name: str, raw: Any, default: float = 0.0) -> float:
    text = str(raw if raw is not None else "").strip().replace(",", "")
    if not text:
        return default
    try:
        val = float(text)
    except ValueError as exc:
        raise TradebookImportError(f"{name} is not a valid number: {raw!r}") from exc
    if not math.isfinite(val) or val < 0.0:
        raise TradebookImportError(f"{name} must be a finite number >= 0, got {raw!r}")
    return 0.0 if val == 0.0 else val


def _normalize_side(raw: str, *, allow_extended: bool = False) -> str:
    token = str(raw or "").strip().upper()
    if token in ("BUY", "B"):
        return "BUY"
    if token in ("SELL", "S"):
        return "SELL"
    if allow_extended and token in ("OPENING_BALANCE", "DIVIDEND"):
        return token
    raise TradebookImportError(f"Unsupported trade side: {raw!r}")


def _build_dedup_key(
    portfolio_id: str,
    broker_format: str,
    trade_date: datetime,
    ticker: str,
    txn_type: str,
    quantity: float,
    price: float,
    fees: float,
    currency: str,
    external_id: Optional[str] = None,
    taxes: float = 0.0,
) -> str:
    parts = [
        str(portfolio_id),
        broker_format,
        external_id.strip() if external_id and external_id.strip() else "",
        trade_date.isoformat(),
        ticker,
        txn_type,
        f"{quantity:.8f}",
        f"{price:.8f}",
        f"{fees:.8f}",
        f"{taxes:.8f}",
        currency,
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:48]
    return f"imp_{digest}"


def _normalize_groww_fallback_symbol(raw_name: str) -> str:
    """Derive a valid exchange-symbol token from a Groww `Stock name` when Symbol is absent."""
    cleaned = str(raw_name or "").strip().upper()
    if not cleaned:
        return ""
    suffix = ""
    for exch_suffix in (".NS", ".BO"):
        if cleaned.endswith(exch_suffix):
            suffix = exch_suffix
            cleaned = cleaned[: -len(exch_suffix)].strip()
            break
    cleaned = _LEGAL_SUFFIX_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"[^A-Z0-9\-\&]+", "", cleaned)
    if not cleaned:
        return ""
    # Reserve 3 chars for .NS / .BO suffix within the 20-char _VALID_SYMBOL_RE limit
    return f"{cleaned[:17]}{suffix}"


def _parse_zerodha_row(
    row: Dict[str, str], portfolio_id: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    raw_sym = row.get("symbol", "")
    exchange = row.get("exchange", "NSE")
    ticker = normalize_tradebook_symbol(raw_sym, exchange=exchange, broker_format="zerodha")
    txn_type = _normalize_side(row.get("trade_type", ""))
    dt_raw = row.get("order_execution_time") or row.get("trade_date") or ""
    trade_dt = _parse_datetime(dt_raw)
    qty = _parse_positive_finite("quantity", row.get("quantity"))
    price = _parse_positive_finite("price", row.get("price"))
    fees = _parse_non_negative_finite("fees", row.get("fees") or row.get("brokerage"), default=0.0)
    trade_id = row.get("trade_id") or row.get("order_id") or None
    currency = "INR"
    idem_key = _build_dedup_key(
        portfolio_id, "zerodha", trade_dt, ticker, txn_type, qty, price, fees, currency, trade_id
    )
    return (
        {
            "ticker": ticker,
            "txn_type": txn_type,
            "trade_date": trade_dt,
            "quantity": qty,
            "price": price,
            "fees": fees,
            "taxes": 0.0,
            "currency": currency,
            "source": "import_zerodha",
            "idempotency_key": idem_key,
            "notes": f"Zerodha import trade_id={trade_id}" if trade_id else "Zerodha CSV import",
        },
        None,
    )


def _parse_groww_row(
    row: Dict[str, str], portfolio_id: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    status = str(row.get("order_status") or row.get("status") or "").strip().lower()
    if status and status not in _EXECUTED_STATUSES:
        return None, f"skipped_status:{status}"

    raw_sym = (row.get("symbol") or row.get("stock_symbol") or "").strip()
    if not raw_sym:
        raw_sym = _normalize_groww_fallback_symbol(row.get("stock_name") or "")
    exchange = row.get("exchange", "NSE")
    ticker = normalize_tradebook_symbol(raw_sym, exchange=exchange, broker_format="groww")
    txn_type = _normalize_side(row.get("type") or row.get("order_type") or row.get("side") or "")
    dt_raw = (
        row.get("execution_date_and_time")
        or row.get("execution_date")
        or row.get("date")
        or ""
    )
    trade_dt = _parse_datetime(dt_raw)
    qty = _parse_positive_finite("quantity", row.get("quantity"))

    price_raw = row.get("price") or row.get("avg_price")
    if price_raw is not None and str(price_raw).strip():
        price = _parse_positive_finite("price", price_raw)
    else:
        total_value = _parse_positive_finite("value", row.get("value"))
        price = total_value / qty
        if not math.isfinite(price) or price <= 0.0:
            raise TradebookImportError("Computed unit price from Groww Value/Quantity is invalid")

    fees = _parse_non_negative_finite("fees", row.get("fees") or row.get("charges"), default=0.0)
    order_id = row.get("exchange_order_id") or row.get("order_id") or None
    currency = "INR"
    idem_key = _build_dedup_key(
        portfolio_id, "groww", trade_dt, ticker, txn_type, qty, price, fees, currency, order_id
    )
    return (
        {
            "ticker": ticker,
            "txn_type": txn_type,
            "trade_date": trade_dt,
            "quantity": qty,
            "price": price,
            "fees": fees,
            "taxes": 0.0,
            "currency": currency,
            "source": "import_groww",
            "idempotency_key": idem_key,
            "notes": f"Groww import order_id={order_id}" if order_id else "Groww CSV import",
        },
        None,
    )


def _parse_generic_row(
    row: Dict[str, str], portfolio_id: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    curr_raw = str(row.get("currency") or "").strip().upper()
    raw_ticker = row.get("ticker") or ""
    exchange = row.get("exchange")
    ticker = normalize_tradebook_symbol(
        raw_ticker, exchange=exchange, currency=curr_raw, broker_format="generic"
    )
    currency = curr_raw if curr_raw in ("INR", "USD") else ("INR" if ticker.endswith((".NS", ".BO")) else "USD")
    txn_type = _normalize_side(row.get("side") or "", allow_extended=True)
    trade_dt = _parse_datetime(row.get("date") or "")
    qty = _parse_positive_finite("quantity", row.get("quantity"))
    price = _parse_positive_finite("price", row.get("price"))
    fees = _parse_non_negative_finite("fees", row.get("fees"), default=0.0)
    taxes = _parse_non_negative_finite("taxes", row.get("taxes"), default=0.0)
    ext_id = row.get("idempotency_key") or row.get("trade_id") or None
    idem_key = _build_dedup_key(
        portfolio_id,
        "generic",
        trade_dt,
        ticker,
        txn_type,
        qty,
        price,
        fees,
        currency,
        ext_id,
        taxes=taxes,
    )
    return (
        {
            "ticker": ticker,
            "txn_type": txn_type,
            "trade_date": trade_dt,
            "quantity": qty,
            "price": price,
            "fees": fees,
            "taxes": taxes,
            "currency": currency,
            "source": "import_csv",
            "idempotency_key": idem_key,
            "notes": row.get("notes") or "Generic CSV import",
        },
        None,
    )


def parse_tradebook_csv(
    csv_text: str,
    *,
    broker_format: Optional[str] = None,
    portfolio_id: str = "default",
) -> Dict[str, Any]:
    """Parse a local tradebook CSV string into normalized, deduplicated ledger payloads."""
    if not isinstance(csv_text, str) or not csv_text.strip():
        raise TradebookImportError("CSV content must not be empty")

    reader = csv.DictReader(io.StringIO(csv_text.strip()), strict=True)
    try:
        fieldnames = reader.fieldnames
    except csv.Error as exc:
        fallback_fmt = (
            broker_format.strip().lower()
            if broker_format and broker_format.strip()
            else "unknown"
        )
        return {
            "format": fallback_fmt,
            "rows": [],
            "parsed_count": 0,
            "skipped_duplicates": 0,
            "skipped_non_executed": 0,
            "errors": [{"row": 1, "error": f"CSV parse error: {exc}"}],
        }

    if not fieldnames:
        raise TradebookImportError("CSV header row is missing")
    if any(h and "\x00" in h for h in fieldnames):
        fallback_fmt = (
            broker_format.strip().lower()
            if broker_format and broker_format.strip()
            else "unknown"
        )
        return {
            "format": fallback_fmt,
            "rows": [],
            "parsed_count": 0,
            "skipped_duplicates": 0,
            "skipped_non_executed": 0,
            "errors": [{"row": 1, "error": "CSV parse error: line contains NUL byte"}],
        }

    detected = (
        broker_format.strip().lower()
        if broker_format and broker_format.strip()
        else detect_csv_format(fieldnames)
    )
    if detected not in SUPPORTED_BROKER_FORMATS:
        raise TradebookImportError(
            f"Unsupported broker_format {broker_format!r}; expected one of {', '.join(SUPPORTED_BROKER_FORMATS)}"
        )

    parser_map = {
        "zerodha": _parse_zerodha_row,
        "groww": _parse_groww_row,
        "generic": _parse_generic_row,
    }
    row_parser = parser_map[detected]

    parsed_rows: List[Tuple[int, Dict[str, Any]]] = []
    seen_keys: set[str] = set()
    skipped_duplicates = 0
    skipped_non_executed = 0
    errors: List[Dict[str, Any]] = []

    row_num = 1
    while True:
        row_num += 1
        try:
            raw_row = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            errors.append({"row": row_num, "error": f"CSV parse error: {exc}"})
            break

        if any(v is not None and "\x00" in str(v) for v in raw_row.values()):
            errors.append({"row": row_num, "error": "CSV parse error: line contains NUL byte"})
            continue

        # Skip completely blank lines
        if not any(v and str(v).strip() for v in raw_row.values()):
            continue
        norm_row = {
            _normalize_header(k): (str(v).strip() if v is not None else "")
            for k, v in raw_row.items()
            if k is not None
        }
        try:
            payload, skip_reason = row_parser(norm_row, str(portfolio_id))
            if payload is None:
                if skip_reason and skip_reason.startswith("skipped_status"):
                    skipped_non_executed += 1
                continue
            key = payload["idempotency_key"]
            if key in seen_keys:
                skipped_duplicates += 1
                continue
            seen_keys.add(key)
            parsed_rows.append((row_num, payload))
        except TradebookImportError as exc:
            errors.append({"row": row_num, "error": str(exc)})

    # Sort chronologically (OPENING_BALANCE / BUY before SELL on identical timestamps)
    order_rank = {"OPENING_BALANCE": 0, "BUY": 1, "DIVIDEND": 2, "SELL": 3}
    parsed_rows.sort(
        key=lambda item: (
            item[1]["trade_date"],
            order_rank.get(item[1]["txn_type"], 4),
            item[0],
        )
    )

    return {
        "format": detected,
        "rows": [item[1] for item in parsed_rows],
        "parsed_count": len(parsed_rows),
        "skipped_duplicates": skipped_duplicates,
        "skipped_non_executed": skipped_non_executed,
        "errors": errors,
    }


async def import_tradebook_csv(
    db: AsyncSession,
    portfolio_id: str,
    csv_text: str,
    *,
    broker_format: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse and idempotently import a local broker/generic CSV into the FIFO ledger."""
    parsed = parse_tradebook_csv(
        csv_text,
        broker_format=broker_format,
        portfolio_id=str(portfolio_id),
    )

    imported_count = 0
    skipped_duplicates = int(parsed["skipped_duplicates"])
    errors: List[Dict[str, Any]] = list(parsed["errors"])
    imported_transactions: List[Dict[str, Any]] = []

    for idx, payload in enumerate(parsed["rows"]):
        try:
            res = await record_transaction(db, payload)
            if res.get("idempotent_replay"):
                skipped_duplicates += 1
            else:
                imported_count += 1
                imported_transactions.append(res["transaction"])
        except LedgerValidationError as exc:
            errors.append(
                {
                    "row": idx + 2,
                    "ticker": payload.get("ticker"),
                    "error": str(exc),
                }
            )

    return {
        "portfolio_id": str(portfolio_id),
        "format": parsed["format"],
        "imported_count": imported_count,
        "skipped_duplicates": skipped_duplicates,
        "skipped_non_executed": parsed["skipped_non_executed"],
        "error_count": len(errors),
        "errors": errors,
        "transactions": imported_transactions,
    }
