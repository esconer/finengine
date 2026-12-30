"""Mutual Funds API router backed by bfinance v3 LakeClient (AMFI NAVs, AUM, scheme metadata & X-Ray)."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.services.market_data_gateway import MarketDataGateway
from app.services.mf_xray_service import (
    PortfolioNotFoundError,
    compute_portfolio_id_xray,
    compute_portfolio_xray,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter()


class MfXrayRequest(BaseModel):
    """Request payload for ad-hoc Mutual Fund + Direct Equity X-Ray analysis."""

    direct_equities: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Direct equity holdings (isin/symbol/name/sector/value_inr)",
    )
    mutual_funds: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Mutual fund holdings (scheme_code/isin/name/value_inr)",
    )
    expected_cagr_pct: float = Field(
        default=12.0,
        ge=-50.0,
        le=100.0,
        description="Expected pre-TER annual return (%) for 10-year compounded savings",
    )


@router.get("/search")
async def search_mutual_funds(
    q: Optional[str] = Query(default=None, max_length=120, description="Substring query for scheme name or AMC"),
    category: Optional[str] = Query(default=None, max_length=120, description="Optional AMFI category filter"),
    amc: Optional[str] = Query(default=None, max_length=120, description="Optional AMC/fund-house filter"),
    limit: int = Query(default=50, ge=1, le=500),
):
    try:
        return await MarketDataGateway.search_mutual_funds(
            q=q.strip() if isinstance(q, str) and q.strip() else None,
            category=category.strip() if isinstance(category, str) and category.strip() else None,
            amc=amc.strip() if isinstance(amc, str) and amc.strip() else None,
            limit=limit,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Mutual fund search failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.get("/aum")
async def get_mutual_fund_aum(
    start: Optional[date] = Query(default=None, description="Inclusive start date (YYYY-MM-DD)"),
    end: Optional[date] = Query(default=None, description="Inclusive end date (YYYY-MM-DD)"),
    category: Optional[str] = Query(default=None, max_length=120, description="Optional AMFI category filter"),
) -> Dict[str, Any]:
    """Return monthly AMFI mutual fund AUM & net flows from bfinance v3."""
    if start is not None and end is not None and start > end:
        raise HTTPException(
            status_code=400,
            detail="Invalid date range: 'start' must be on or before 'end'",
        )
    try:
        cleaned_cat = category.strip() if isinstance(category, str) and category.strip() else None
        records = await MarketDataGateway.get_amfi_monthly_aum(
            start=start,
            end=end,
            category=cleaned_cat,
        )
        latest = records[-1] if records else None
        as_of: Optional[str] = None
        if isinstance(latest, dict):
            for key in ("date", "month", "Date", "Month"):
                val = latest.get(key)
                if val is not None and str(val).strip():
                    as_of = str(val).strip()
                    break
        return {
            "count": len(records),
            "as_of": as_of,
            "data_status": "available" if records else "empty",
            "latest": latest,
            "records": records,
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Mutual fund AUM request failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/xray")
async def post_mutual_fund_xray(payload: MfXrayRequest) -> Dict[str, Any]:
    """Compute unified look-through holdings, overlap matrix, and TER audit."""
    try:
        return await asyncio.to_thread(
            compute_portfolio_xray,
            payload.direct_equities,
            payload.mutual_funds,
            expected_cagr_pct=payload.expected_cagr_pct,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Mutual fund X-Ray failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.get("/portfolios/{portfolio_id}/xray")
async def get_portfolio_mutual_fund_xray(
    portfolio_id: str,
    expected_cagr_pct: float = Query(
        default=12.0,
        ge=-50.0,
        le=100.0,
        description="Expected pre-TER annual return (%) for 10-year compounded savings",
    ),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Compute Mutual Fund X-Ray for a saved SQLite portfolio."""
    try:
        return await compute_portfolio_id_xray(
            db,
            portfolio_id,
            expected_cagr_pct=expected_cagr_pct,
        )
    except HTTPException:
        raise
    except PortfolioNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Portfolio mutual fund X-Ray failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.get("/{scheme_code}")
async def get_mutual_fund_detail(
    scheme_code: str,
    days: int = Query(default=365, ge=30, le=3650),
):
    cleaned = scheme_code.strip()
    if not cleaned or len(cleaned) > 32:
        raise HTTPException(status_code=400, detail="Invalid mutual fund scheme code")
    try:
        return await MarketDataGateway.get_mutual_fund_detail(cleaned, days=days)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Mutual fund detail request failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc
