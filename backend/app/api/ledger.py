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

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.models.database import PortfolioPosition
from app.services.ledger_service import (
    LedgerNotFoundError,
    LedgerValidationError,
    apply_corporate_action,
    compute_portfolio_xirr,
    delete_transaction,
    generate_indian_tax_report,
    get_realized_gains,
    get_tax_lots,
    get_transactions,
    record_transaction,
)
from app.services.tradebook_importer import TradebookImportError, import_tradebook_csv

router = APIRouter()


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


async def _default_market_value_from_positions(db: AsyncSession) -> float:
    result = await db.execute(select(PortfolioPosition))
    total = 0.0
    for pos in result.scalars().all():
        qty = float(pos.quantity or 0.0)
        price = float(pos.last_price or 0.0)
        mv = qty * price if qty > 0 and price > 0 else float(pos.market_value or 0.0)
        if math.isfinite(mv) and mv > 0:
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
        try:
            parsed = json.loads(grandfathering_fmv)
            if not isinstance(parsed, dict):
                raise ValueError("grandfathering_fmv must be a JSON object")
            fmv_map = parsed
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid grandfathering_fmv: {exc}") from exc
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
    content_type = (request.headers.get("content-type") or "").lower()
    csv_text: Optional[str] = None
    fmt = broker_format

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Multipart upload requires a 'file' field")
        raw_bytes = await upload.read()
        csv_text = raw_bytes.decode("utf-8", errors="replace")
        if not fmt and form.get("broker_format"):
            fmt = str(form.get("broker_format"))
    elif content_type.startswith("application/json"):
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        csv_text = body.get("csv_content") or body.get("csv_text") or body.get("content")
        if not fmt and body.get("broker_format"):
            fmt = str(body.get("broker_format"))
    else:
        raw_bytes = await request.body()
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
