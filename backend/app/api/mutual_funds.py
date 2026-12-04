"""Mutual Funds API router backed by bfinance v3 LakeClient (AMFI NAVs & scheme metadata)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from app.services.market_data_gateway import MarketDataGateway
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter()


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
