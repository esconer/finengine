"""
FastAPI router for the FIFO Transaction & Tax-Lot Ledger + XIRR subsystem.

Routes:
- GET    /transactions
- POST   /transactions
- DELETE /transactions/{txn_id}
- GET    /tax-lots
- GET    /realized-gains
- GET    /xirr
- POST   /portfolios/{portfolio_id}/corporate-action
- GET    /portfolios/{portfolio_id}/tax-report
- POST   /portfolios/{portfolio_id}/import-csv
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from typing import Any, Dict, Literal, Optional, Union

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.models.database import PortfolioPosition
from app.services.currency_service import get_currency_service
from app.services.ledger_service import (
    LedgerNotFoundError,
    LedgerValidationError,
    analyze_tax_harvest,
    apply_corporate_action,
    compute_portfolio_xirr,
    delete_transaction,
    generate_indian_tax_report,
    get_realized_gains,
    get_tax_lots,
    get_transactions,
    record_transaction,
)
from app.services.cas_importer import import_cas_pdf
from app.services.tax_report_service import (
    compute_dividend_tds_summary,
    format_schedule_112a_csv,
    generate_itr2_schedule_cg,
)
from app.services.tradebook_importer import TradebookImportError, import_tradebook_csv

router = APIRouter()
_MAX_CSV_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
_MAX_CAS_PDF_BYTES = 20 * 1024 * 1024  # 20 MB


class TransactionCreate(BaseModel):
    """Payload to record a portfolio ledger transaction."""

    ticker: str = Field(..., min_length=1, max_length=20)
    position_id: Optional[int] = None
    txn_type: Literal[
        "BUY",
        "SELL",
        "DIVIDEND",
        "SPLIT",
        "BONUS",
        "FEE",
        "TAX",
        "OPENING_BALANCE",
    ]
    trade_date: Union[datetime, date, str]
    trade_sequence: int = Field(default=0, ge=0, le=1_000_000)
    quantity: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    price: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    fees: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    taxes: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    currency: Optional[Literal["INR", "USD"]] = None
    fx_rate_to_base: Optional[float] = Field(default=None, gt=0.0, allow_inf_nan=False)
    split_ratio: Optional[float] = Field(default=None, gt=0.0, allow_inf_nan=False)
    source: str = Field(default="manual", max_length=32)
    idempotency_key: Optional[str] = Field(default=None, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=250)


class CorporateActionRequest(BaseModel):
    """Payload to apply SPLIT, BONUS, or DEMERGER corporate action."""

    ticker: str = Field(..., min_length=1, max_length=20)
    action_type: Literal["SPLIT", "BONUS", "DEMERGER"]
    ratio: float = Field(..., gt=0.0, allow_inf_nan=False)
    effective_date: Union[datetime, date, str]
    cost_allocation_pct: Optional[float] = Field(
        default=None, gt=0.0, lt=100.0, allow_inf_nan=False
    )
    demerged_ticker: Optional[str] = Field(default=None, min_length=1, max_length=20)


@router.get("/transactions")
async def list_transactions(
    ticker: Optional[str] = Query(default=None, max_length=20, description="Optional ticker filter"),
    limit: int = Query(default=200, ge=1, le=2000),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        items = await get_transactions(db, ticker=ticker, limit=limit)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"transactions": items, "count": len(items)}


@router.post("/transactions", status_code=201)
async def create_transaction(
    payload: TransactionCreate,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        result = await record_transaction(db, payload)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result.get("idempotent_replay"):
        response.status_code = 200
    return result


@router.delete("/transactions/{txn_id}")
async def remove_transaction(
    txn_id: int,
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        return await delete_transaction(db, txn_id)
    except LedgerNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tax-lots")
async def list_tax_lots(
    ticker: Optional[str] = Query(default=None, max_length=20, description="Optional ticker filter"),
    include_closed: bool = Query(default=False, description="Include closed tax lots"),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        lots = await get_tax_lots(db, ticker=ticker, include_closed=include_closed)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"tax_lots": lots, "count": len(lots)}


@router.get("/realized-gains")
async def list_realized_gains(
    ticker: Optional[str] = Query(default=None, max_length=20, description="Optional ticker filter"),
    fy: Optional[str] = Query(
        default=None,
        max_length=16,
        description="Optional Indian Financial Year (April 1 - March 31), e.g. FY2024-25",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        return await get_realized_gains(db, ticker=ticker, fy=fy)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _position_currency(pos: Any) -> str:
    for attr in ("currency", "position_currency", "quote_currency"):
        val = getattr(pos, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip().upper()
    ticker = str(getattr(pos, "ticker", "") or "").strip().upper()
    region = str(getattr(pos, "region", "") or "").strip().upper()
    if ticker.endswith((".NS", ".BO")) or region in {"IN", "IND", "INDIA", "INR"}:
        return "INR"
    return "USD"


async def _default_market_value_from_positions(db: AsyncSession) -> float:
    result = await db.execute(select(PortfolioPosition))
    positions = result.scalars().all()
    if not positions:
        return 0.0

    fx_service = get_currency_service(db)
    fx_rates: Dict[str, float] = {"INR": 1.0}
    total = 0.0
    for pos in positions:
        qty = float(pos.quantity or 0.0)
        price = float(pos.last_price or 0.0)
        mv = qty * price if qty > 0 and price > 0 else float(pos.market_value or 0.0)
        if not (math.isfinite(mv) and mv > 0):
            continue
        pos_currency = _position_currency(pos)
        if pos_currency != "INR":
            rate = fx_rates.get(pos_currency)
            if rate is None:
                fx_val = await fx_service.get_exchange_rate(pos_currency, "INR")
                rate = float(fx_val)
                if not math.isfinite(rate) or rate <= 0:
                    raise HTTPException(
                        status_code=503,
                        detail=f"Unable to resolve FX rate for {pos_currency}/INR",
                    )
                fx_rates[pos_currency] = rate
            mv *= rate
        total += mv
    return total


@router.get("/xirr")
async def get_portfolio_xirr(
    current_market_value: Optional[float] = Query(
        default=None,
        description="Terminal portfolio market value; defaults to sum of PortfolioPosition marks",
    ),
    as_of: Optional[str] = Query(
        default=None,
        max_length=32,
        description="Optional valuation date (ISO YYYY-MM-DD); defaults to today UTC",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    if current_market_value is not None and (
        not math.isfinite(current_market_value) or current_market_value < 0
    ):
        raise HTTPException(status_code=400, detail="current_market_value must be finite and non-negative")
    try:
        cmv = (
            current_market_value
            if current_market_value is not None
            else await _default_market_value_from_positions(db)
        )
        return await compute_portfolio_xirr(db, current_market_value=cmv, as_of=as_of)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/portfolios/{portfolio_id}/corporate-action", status_code=201)
async def post_corporate_action(
    portfolio_id: str,
    payload: CorporateActionRequest,
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        return await apply_corporate_action(
            db=db,
            portfolio_id=portfolio_id,
            ticker=payload.ticker,
            action_type=payload.action_type,
            ratio=payload.ratio,
            effective_date=payload.effective_date,
            cost_allocation_pct=payload.cost_allocation_pct,
            demerged_ticker=payload.demerged_ticker,
        )
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/portfolios/{portfolio_id}/tax-report")
async def get_indian_tax_report(
    portfolio_id: str,
    financial_year: Optional[str] = Query(
        default=None,
        max_length=16,
        description="Optional Indian Financial Year (Apr 1 - Mar 31), e.g. FY2024-25",
    ),
    grandfathering_fmv: Optional[str] = Query(
        default=None,
        max_length=4096,
        description="Optional JSON object mapping ticker to 31-Jan-2018 FMV, e.g. '{\"RELIANCE.NS\": 960.0}'",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    fmv_map: Optional[Dict[str, float]] = None
    if grandfathering_fmv is not None and grandfathering_fmv.strip():
        def _reject_non_finite_constant(token: str) -> Any:
            raise ValueError(f"non-finite JSON constant '{token}' is not allowed")

        try:
            parsed = json.loads(grandfathering_fmv, parse_constant=_reject_non_finite_constant)
        except ValueError as exc:
            msg = str(exc)
            if "non-finite" in msg:
                raise HTTPException(status_code=422, detail=f"Invalid grandfathering_fmv: {msg}") from exc
            raise HTTPException(status_code=400, detail=f"Invalid grandfathering_fmv: {exc}") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(
                status_code=400,
                detail="Invalid grandfathering_fmv: grandfathering_fmv must be a JSON object",
            )
        validated_fmv: Dict[str, float] = {}
        for raw_ticker, raw_val in parsed.items():
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid grandfathering_fmv value for '{raw_ticker}': must be a finite number",
                )
            numeric_val = float(raw_val)
            if not math.isfinite(numeric_val) or numeric_val < 0:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid grandfathering_fmv value for '{raw_ticker}': must be finite and non-negative",
                )
            validated_fmv[str(raw_ticker)] = numeric_val
        fmv_map = validated_fmv
    try:
        return await generate_indian_tax_report(
            db=db,
            portfolio_id=portfolio_id,
            financial_year=financial_year,
            grandfathering_fmv=fmv_map,
        )
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/portfolios/{portfolio_id}/import-csv")
async def import_portfolio_csv(
    portfolio_id: str,
    request: Request,
    broker_format: Optional[str] = Query(
        default=None,
        max_length=32,
        description="Optional explicit format: zerodha, groww, or generic (auto-detected if omitted)",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Import trades from a local Zerodha, Groww, or Generic CSV (JSON body, multipart upload, or raw CSV)."""
    content_length_hdr = request.headers.get("content-length")
    if content_length_hdr is not None:
        try:
            if int(content_length_hdr) > _MAX_CSV_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"CSV upload exceeds maximum allowed size of {_MAX_CSV_UPLOAD_BYTES // (1024 * 1024)} MB",
                )
        except ValueError:
            pass

    content_type = (request.headers.get("content-type") or "").lower()
    csv_text: Optional[str] = None
    fmt = broker_format

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Multipart upload requires a 'file' field")
        raw_bytes = await upload.read(_MAX_CSV_UPLOAD_BYTES + 1)
        if len(raw_bytes) > _MAX_CSV_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"CSV upload exceeds maximum allowed size of {_MAX_CSV_UPLOAD_BYTES // (1024 * 1024)} MB",
            )
        csv_text = raw_bytes.decode("utf-8", errors="replace")
        if not fmt and form.get("broker_format"):
            fmt = str(form.get("broker_format"))
    elif content_type.startswith("application/json"):
        raw_bytes = await request.body()
        if len(raw_bytes) > _MAX_CSV_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"CSV upload exceeds maximum allowed size of {_MAX_CSV_UPLOAD_BYTES // (1024 * 1024)} MB",
            )
        try:
            body = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        csv_text = body.get("csv_content") or body.get("csv_text") or body.get("content")
        if not fmt and body.get("broker_format"):
            fmt = str(body.get("broker_format"))
    else:
        raw_bytes = await request.body()
        if len(raw_bytes) > _MAX_CSV_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"CSV upload exceeds maximum allowed size of {_MAX_CSV_UPLOAD_BYTES // (1024 * 1024)} MB",
            )
        csv_text = raw_bytes.decode("utf-8", errors="replace")

    if not csv_text or not str(csv_text).strip():
        raise HTTPException(status_code=400, detail="CSV content must not be empty")

    try:
        return await import_tradebook_csv(
            db=db,
            portfolio_id=portfolio_id,
            csv_text=str(csv_text),
            broker_format=fmt,
        )
    except (TradebookImportError, LedgerValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/portfolios/{portfolio_id}/tax-harvest")
async def get_tax_harvest_plan(
    portfolio_id: int,
    as_of_date: Optional[date] = Query(
        default=None,
        description="Valuation date (ISO YYYY-MM-DD); defaults to today",
    ),
    fy_realized_ltcg_inr: float = Query(
        default=0.0,
        description="Already realized FY LTCG in INR to compute remaining Rs 1.25L exemption",
    ),
    fy_realized_stcg_inr: float = Query(
        default=0.0,
        description="Already realized FY STCG in INR",
    ),
    brokerage_pct: float = Query(
        default=0.0,
        ge=0.0,
        le=5.0,
        description="Optional contractual brokerage percent per side (0.0 to 5.0)",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Analyze open FIFO tax lots for LTCG cliff alerts, Rs 1.25L LTCG harvest, and STCL/LTCL candidates."""
    try:
        return await analyze_tax_harvest(
            db=db,
            portfolio_id=portfolio_id,
            as_of_date=as_of_date,
            fy_realized_ltcg_inr=fy_realized_ltcg_inr,
            fy_realized_stcg_inr=fy_realized_stcg_inr,
            brokerage_pct=brokerage_pct,
        )
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/portfolios/{portfolio_id}/import-cas")
async def import_portfolio_cas(
    portfolio_id: str,
    file: UploadFile = File(..., description="Local CAMS / KFintech / NSDL CAS PDF file"),
    password: Optional[str] = Form(default=None, description="Optional CAS PDF password (never logged or persisted)"),
    dry_run: bool = Form(default=False, description="Preview parsed transactions without writing to ledger"),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Import mutual fund / equity transactions from a local CAS PDF (100% in-memory)."""
    cleaned_pid = str(portfolio_id or "").strip()
    if not cleaned_pid or cleaned_pid.lower() in {"none", "null"}:
        raise HTTPException(status_code=404, detail=f"Portfolio {portfolio_id!r} not found")

    pdf_bytes = await file.read(_MAX_CAS_PDF_BYTES + 1)
    if len(pdf_bytes) > _MAX_CAS_PDF_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"CAS PDF upload exceeds maximum allowed size of {_MAX_CAS_PDF_BYTES // (1024 * 1024)} MB",
        )
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="CAS PDF file must not be empty")

    try:
        return await import_cas_pdf(
            db=db,
            portfolio_id=cleaned_pid,
            pdf_bytes=pdf_bytes,
            password=password,
            dry_run=dry_run,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
@router.get("/portfolios/{portfolio_id}/tax-report/export")
async def export_itr2_tax_report(
    portfolio_id: int,
    fy: str = Query(
        default="2025-26",
        max_length=16,
        description="Indian Financial Year (April 1 - March 31), e.g. 2025-26",
    ),
    format: Literal["itr2_json", "itr2_csv"] = Query(
        default="itr2_json",
        description="Export format: itr2_json or itr2_csv",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Any:
    """Export Indian ITR-2 Schedule CG & Schedule 112A report as JSON or RFC-4180 CSV."""
    try:
        report = await generate_itr2_schedule_cg(db=db, portfolio_id=portfolio_id, fy=fy)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if format == "itr2_csv":
        csv_body = format_schedule_112a_csv(report)
        filename = f"itr2_schedule_112a_FY{report['fy']}.csv"
        return Response(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return report


@router.get("/portfolios/{portfolio_id}/dividends/tds-summary")
async def get_dividend_tds_summary(
    portfolio_id: int,
    fy: str = Query(
        default="2025-26",
        max_length=16,
        description="Indian Financial Year (April 1 - March 31), e.g. 2025-26",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Return Indian Section 194 dividend TDS roll-up for a Financial Year."""
    try:
        return await compute_dividend_tds_summary(db=db, portfolio_id=portfolio_id, fy=fy)
    except LedgerValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
