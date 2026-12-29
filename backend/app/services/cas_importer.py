"""
Local-first Consolidated Account Statement (CAS) PDF Importer.

Supports 100% local in-memory parsing of CAMS, KFintech, and NSDL CAS PDFs using ``pypdf``:
- Never writes PDF bytes or passwords to disk or logs.
- Never includes passwords in error messages.
- Never makes network calls.
- Extracts folios, schemes/ISINs, transactions, and holdings summary.
- Normalizes transactions to FinEngine ledger types (BUY / SELL) with positive quantity & price.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import io
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ledger import PortfolioTransaction
from app.services.ledger_service import LedgerValidationError, record_transaction

_ISIN_RE = re.compile(r"\b(IN[EF][A-Z0-9]{9})\b")
_FOLIO_RE = re.compile(
    r"Folio\s*(?:No\.?|Number)?\s*[:#\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-]{1,32})",
    re.IGNORECASE,
)
_DATE_PREFIX_RE = re.compile(
    r"^\s*(\d{1,2}[-/][A-Za-z]{3}[-/]\d{4}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{4}-\d{2}-\d{2})\s+(.*)$"
)
_NUM_TOKEN_RE = re.compile(r"\(?-?\d{1,3}(?:,\d{2,3})*(?:\.\d+)?\)?|\(?-?\d+(?:\.\d+)?\)?")
_CLOSING_BAL_RE = re.compile(
    r"Closing\s+Unit\s+Balance\s*[:\-]?\s*([\d,]+(?:\.\d+)?)",
    re.IGNORECASE,
)
_CLOSING_NAV_RE = re.compile(
    r"(?:NAV\s+on\s+[\dA-Za-z\-/]+\s*[:\-]?|Closing\s+NAV\s*[:\-]?)\s*(?:INR|Rs\.?)?\s*([\d,]+(?:\.\d+)?)",
    re.IGNORECASE,
)
_VALID_LEDGER_TICKER_RE = re.compile(r"^[A-Z0-9\-\&\.]{1,20}$")

_DATE_FORMATS = (
    "%d-%b-%Y",
    "%d/%b/%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y-%m-%d",
)

_BUY_KEYWORDS = (
    "systematic investment",
    "sip",
    "switch in",
    "switch-in",
    "stp in",
    "stp-in",
    "lateral shift in",
    "dividend reinvestment",
    "idcw reinvestment",
    "additional purchase",
    "nfo purchase",
    "purchase",
    "buy",
    "allotment",
)

_SELL_KEYWORDS = (
    "switch out",
    "switch-out",
    "stp out",
    "stp-out",
    "lateral shift out",
    "systematic withdrawal",
    "swp",
    "redemption",
    "redeem",
    "sell",
)

_IGNORE_KEYWORDS = (
    "stamp duty",
    "stt",
    "opening unit balance",
    "closing unit balance",
    "valuation on",
    "total cost value",
    "advisory fee",
    "exit load",
    "address",
    "nominee",
)


def _detect_provider(full_text: str) -> str:
    upper = full_text.upper()
    if any(
        marker in upper
        for marker in (
            "CAMS",
            "KFINTECH",
            "KARVY",
            "COMPUTER AGE MANAGEMENT",
            "MFCENTRAL",
        )
    ):
        return "CAMS_KFINTECH"
    if any(
        marker in upper
        for marker in (
            "NSDL",
            "NATIONAL SECURITIES DEPOSITORY",
            "CDSL",
        )
    ):
        return "NSDL_CAS"
    return "GENERIC_CAS"


def _parse_cas_date(raw: str) -> Optional[date]:
    text = raw.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_number_token(token: str) -> Optional[float]:
    cleaned = token.strip()
    if not cleaned:
        return None
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    cleaned = cleaned.replace(",", "")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    if negative:
        val = -abs(val)
    return val


def _classify_txn_description(description: str) -> Optional[str]:
    low = " ".join(description.lower().split())
    if not low:
        return None
    for ign in _IGNORE_KEYWORDS:
        if ign in low:
            return None
    # Check SELL keywords before BUY so "Switch Out" never matches a generic substring
    for kw in _SELL_KEYWORDS:
        if kw in low:
            return "SELL"
    for kw in _BUY_KEYWORDS:
        if kw in low:
            return "BUY"
    return None


def _clean_scheme_name(raw_line: str) -> str:
    # Remove ISIN / Registrar / Advisor / Folio fragments from scheme title
    cleaned = re.sub(r"\(?\s*ISIN\s*[:\-]?\s*IN[EF][A-Z0-9]{9}\s*\)?", "", raw_line, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bIN[EF][A-Z0-9]{9}\b", "", cleaned)
    cleaned = re.sub(r"Registrar\s*[:\-].*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"Advisor\s*[:\-].*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"Folio\s*(?:No\.?|Number)?\s*[:#\-]?\s*[A-Za-z0-9/\-]+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[\-\s:|]+|[\-\s:|]+$", "", cleaned)
    return " ".join(cleaned.split())


def _derive_symbol(isin: Optional[str], scheme_name: Optional[str]) -> str:
    if isin and _VALID_LEDGER_TICKER_RE.match(isin):
        return isin
    raw = re.sub(r"[^A-Za-z0-9]", "", (scheme_name or "").upper())
    if raw:
        return raw[:20]
    return "CASUNKNOWN"


def _extract_trailing_numbers(rest: str) -> Tuple[str, List[float]]:
    """Split a transaction line after the date into (description, trailing_numeric_columns)."""
    tokens = rest.split()
    num_tokens: List[float] = []
    idx = len(tokens) - 1
    while idx >= 0 and len(num_tokens) < 4:
        tok = tokens[idx]
        if _NUM_TOKEN_RE.fullmatch(tok):
            parsed = _parse_number_token(tok)
            if parsed is not None:
                num_tokens.append(parsed)
                idx -= 1
                continue
        break
    num_tokens.reverse()
    description = " ".join(tokens[: idx + 1]).strip()
    return description, num_tokens


def parse_cas_pdf_bytes(pdf_bytes: bytes, *, password: str | None = None) -> Dict[str, Any]:
    """Parse a CAMS / KFintech / NSDL CAS PDF locally in memory.

    Never writes PDF bytes or passwords to disk or logs, and never includes
    the password value in raised exceptions.
    """
    if not pdf_bytes:
        raise ValueError("CAS PDF file is empty.")

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        raise ValueError("Invalid or corrupted CAS PDF file.") from exc

    if reader.is_encrypted:
        if password is None or password == "":
            # Some PDFs carry an empty user password (owner-only restrictions).
            try:
                unlocked = bool(reader.decrypt(""))
            except Exception:
                unlocked = False
            if not unlocked:
                raise ValueError("CAS PDF is password-protected; provide the PDF password.")
        else:
            try:
                unlocked = bool(reader.decrypt(password))
            except Exception as exc:
                raise ValueError("Invalid CAS PDF password.") from exc
            if not unlocked:
                raise ValueError("Invalid CAS PDF password.")

    page_texts: List[str] = []
    for page in reader.pages:
        try:
            page_texts.append(page.extract_text() or "")
        except Exception:
            page_texts.append("")

    full_text = "\n".join(page_texts)
    provider = _detect_provider(full_text)

    folios_seen: set[str] = set()
    current_folio: Optional[str] = None
    current_isin: Optional[str] = None
    current_scheme: Optional[str] = None
    prev_nonempty_line: str = ""

    transactions: List[Dict[str, Any]] = []
    warnings: List[str] = []
    closing_balances: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for raw_line in full_text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue

        # 1. Detect folio header
        folio_match = _FOLIO_RE.search(line)
        if folio_match:
            current_folio = folio_match.group(1).strip().rstrip(".,;")
            folios_seen.add(current_folio)

        # 2. Detect ISIN & scheme header
        isin_match = _ISIN_RE.search(line)
        if isin_match:
            current_isin = isin_match.group(1).upper()
            cleaned_here = _clean_scheme_name(line)
            if len(cleaned_here) >= 4:
                current_scheme = cleaned_here
            elif prev_nonempty_line and not _DATE_PREFIX_RE.match(prev_nonempty_line):
                cleaned_prev = _clean_scheme_name(prev_nonempty_line)
                if len(cleaned_prev) >= 4:
                    current_scheme = cleaned_prev

        # 3. Detect closing balance / NAV summary lines
        cb_match = _CLOSING_BAL_RE.search(line)
        if cb_match and (current_isin or current_scheme):
            cb_val = _parse_number_token(cb_match.group(1))
            nav_match = _CLOSING_NAV_RE.search(line)
            nav_val = _parse_number_token(nav_match.group(1)) if nav_match else None
            key = (current_folio or "DEFAULT", _derive_symbol(current_isin, current_scheme))
            entry = closing_balances.setdefault(
                key,
                {
                    "folio": current_folio or "DEFAULT",
                    "isin": current_isin,
                    "symbol": _derive_symbol(current_isin, current_scheme),
                    "scheme_name": current_scheme or current_isin or "Unknown Scheme",
                    "closing_units": None,
                    "closing_nav": None,
                },
            )
            if cb_val is not None:
                entry["closing_units"] = cb_val
            if nav_val is not None and nav_val > 0:
                entry["closing_nav"] = nav_val

        # 4. Detect transaction rows
        date_match = _DATE_PREFIX_RE.match(line)
        if date_match:
            raw_date, rest = date_match.group(1), date_match.group(2)
            txn_date = _parse_cas_date(raw_date)
            if txn_date is not None:
                description, nums = _extract_trailing_numbers(rest)
                txn_type = _classify_txn_description(description)
                if txn_type is not None and len(nums) >= 3:
                    amount_raw = nums[0]
                    units_raw = nums[1]
                    nav_raw = nums[2]
                    balance_raw = nums[3] if len(nums) >= 4 else None

                    qty = abs(units_raw)
                    nav = abs(nav_raw)
                    amount = abs(amount_raw)

                    if qty > 0.0 and nav > 0.0:
                        symbol = _derive_symbol(current_isin, current_scheme)
                        if not current_isin:
                            warnings.append(
                                f"Missing ISIN for transaction on {txn_date.isoformat()} ({description[:40]}); using derived symbol {symbol}."
                            )
                        transactions.append(
                            {
                                "date": txn_date.isoformat(),
                                "trade_date": txn_date.isoformat(),
                                "txn_type": txn_type,
                                "description": description,
                                "folio": current_folio or "DEFAULT",
                                "isin": current_isin,
                                "symbol": symbol,
                                "scheme_name": current_scheme or current_isin or symbol,
                                "amount": round(amount, 4),
                                "quantity": round(qty, 6),
                                "price": round(nav, 6),
                                "balance_units": round(balance_raw, 6) if balance_raw is not None else None,
                                "currency": "INR",
                            }
                        )
                    else:
                        warnings.append(
                            f"Skipped zero-unit or zero-NAV row on {txn_date.isoformat()}: {description[:50]}"
                        )
                elif txn_type is not None:
                    warnings.append(
                        f"Could not extract amount/units/NAV for row on {txn_date.isoformat()}: {description[:50]}"
                    )

        prev_nonempty_line = line

    # Build holdings summary per (folio, symbol)
    holdings_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for txn in transactions:
        key = (txn["folio"], txn["symbol"])
        agg = holdings_agg.get(key)
        if agg is None:
            agg = {
                "folio": txn["folio"],
                "isin": txn["isin"],
                "symbol": txn["symbol"],
                "scheme_name": txn["scheme_name"],
                "net_units": 0.0,
                "last_balance_units": None,
                "last_nav": None,
                "transactions_count": 0,
            }
            holdings_agg[key] = agg
        if txn["txn_type"] == "BUY":
            agg["net_units"] += float(txn["quantity"])
        else:
            agg["net_units"] -= float(txn["quantity"])
        if txn["balance_units"] is not None:
            agg["last_balance_units"] = float(txn["balance_units"])
        agg["last_nav"] = float(txn["price"])
        agg["transactions_count"] += 1

    holdings_summary: List[Dict[str, Any]] = []
    for key, agg in holdings_agg.items():
        cb_info = closing_balances.get(key)
        units = (
            cb_info["closing_units"]
            if cb_info and cb_info.get("closing_units") is not None
            else (
                agg["last_balance_units"]
                if agg["last_balance_units"] is not None
                else max(0.0, agg["net_units"])
            )
        )
        nav = (
            cb_info["closing_nav"]
            if cb_info and cb_info.get("closing_nav") is not None
            else agg["last_nav"]
        )
        mv = round(units * nav, 2) if (units is not None and nav is not None) else None
        holdings_summary.append(
            {
                "folio": agg["folio"],
                "isin": agg["isin"],
                "symbol": agg["symbol"],
                "scheme_name": agg["scheme_name"],
                "units": round(float(units), 6),
                "last_nav": round(float(nav), 6) if nav is not None else None,
                "market_value": mv,
                "transactions_count": agg["transactions_count"],
            }
        )

    if not transactions:
        warnings.append("No parseable mutual fund or equity transactions found in CAS PDF.")

    return {
        "provider": provider,
        "folios_parsed": len(folios_seen),
        "transactions": transactions,
        "holdings_summary": holdings_summary,
        "warnings": warnings,
    }


_FOLIO_NOTE_RE = re.compile(r"(?:^|\|)\s*folio=([^|]+)", re.IGNORECASE)


def _extract_folio_from_notes(notes: Optional[str]) -> str:
    """Extract normalized folio identifier from persisted CAS transaction notes."""
    if not notes:
        return ""
    match = _FOLIO_NOTE_RE.search(notes)
    return match.group(1).strip().upper() if match else ""


def _cas_dedup_signature(
    symbol: str,
    trade_date_iso: str,
    txn_type: str,
    quantity: float,
    price: float,
    folio: str = "",
) -> Tuple[str, str, str, str, str, str]:
    return (
        folio.strip().upper(),
        symbol.strip().upper(),
        trade_date_iso[:10],
        txn_type.strip().upper(),
        f"{float(quantity):.6f}",
        f"{float(price):.6f}",
    )


def _cas_idempotency_key(
    portfolio_id: str,
    folio: str,
    symbol: str,
    trade_date_iso: str,
    txn_type: str,
    quantity: float,
    price: float,
) -> str:
    raw = "|".join(
        [
            str(portfolio_id).strip(),
            folio.strip().upper(),
            symbol.strip().upper(),
            trade_date_iso[:10],
            txn_type.strip().upper(),
            f"{float(quantity):.6f}",
            f"{float(price):.6f}",
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]
    return f"cas_{digest}"


async def import_cas_pdf(
    db: AsyncSession,
    portfolio_id: str,
    pdf_bytes: bytes,
    *,
    password: str | None = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Parse a CAS PDF locally, deduplicate against existing ledger rows, and optionally insert."""
    parsed = parse_cas_pdf_bytes(pdf_bytes, password=password)
    txns: Sequence[Dict[str, Any]] = parsed["transactions"]
    warnings: List[str] = list(parsed["warnings"])

    existing_res = await db.execute(select(PortfolioTransaction))
    existing_sigs: set[Tuple[str, str, str, str, str, str]] = set()
    existing_keys: set[str] = set()
    for row in existing_res.scalars().all():
        if row.idempotency_key:
            existing_keys.add(row.idempotency_key)
        if row.trade_date is not None:
            existing_sigs.add(
                _cas_dedup_signature(
                    row.ticker,
                    row.trade_date.date().isoformat(),
                    row.txn_type,
                    float(row.quantity),
                    float(row.price),
                    folio=_extract_folio_from_notes(row.notes),
                )
            )

    # Sort chronologically; on the same day process BUY before SELL to prevent false oversells
    ordered_txns = sorted(
        txns,
        key=lambda item: (item["trade_date"], 0 if item["txn_type"] == "BUY" else 1),
    )

    duplicates_skipped = 0
    to_insert: List[Tuple[Dict[str, Any], str]] = []
    seen_in_batch: set[Tuple[str, str, str, str, str, str]] = set()

    for item in ordered_txns:
        sig = _cas_dedup_signature(
            item["symbol"],
            item["trade_date"],
            item["txn_type"],
            item["quantity"],
            item["price"],
            folio=item["folio"],
        )
        idem_key = _cas_idempotency_key(
            portfolio_id,
            item["folio"],
            item["symbol"],
            item["trade_date"],
            item["txn_type"],
            item["quantity"],
            item["price"],
        )
        if sig in existing_sigs or sig in seen_in_batch or idem_key in existing_keys:
            duplicates_skipped += 1
            continue
        seen_in_batch.add(sig)
        to_insert.append((item, idem_key))

    transactions_imported = 0
    if not dry_run:
        for seq_idx, (item, idem_key) in enumerate(to_insert):
            note_parts = [f"CAS {parsed['provider']}", f"folio={item['folio']}"]
            if item.get("scheme_name"):
                note_parts.append(str(item["scheme_name"]))
            payload = {
                "ticker": item["symbol"],
                "txn_type": item["txn_type"],
                "trade_date": item["trade_date"],
                "trade_sequence": seq_idx,
                "quantity": float(item["quantity"]),
                "price": float(item["price"]),
                "fees": 0.0,
                "taxes": 0.0,
                "currency": "INR",
                "source": "cas_pdf",
                "idempotency_key": idem_key,
                "notes": " | ".join(note_parts)[:250],
            }
            try:
                res = await record_transaction(db, payload)
                if res.get("idempotent_replay"):
                    duplicates_skipped += 1
                else:
                    transactions_imported += 1
            except LedgerValidationError as exc:
                warnings.append(
                    f"Skipped {item['symbol']} {item['txn_type']} on {item['trade_date']}: {exc}"
                )

    return {
        "status": "preview" if dry_run else "imported",
        "dry_run": bool(dry_run),
        "portfolio_id": str(portfolio_id),
        "provider": parsed["provider"],
        "folios_parsed": parsed["folios_parsed"],
        "transactions_parsed": len(txns),
        "transactions_imported": transactions_imported,
        "duplicates_skipped": duplicates_skipped,
        "holdings_summary": parsed["holdings_summary"],
        "warnings": warnings,
    }
