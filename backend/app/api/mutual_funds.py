"""Mutual Funds API router backed by bfinance v3 LakeClient (AMFI NAVs & scheme metadata)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Query

from app.services.market_data_gateway import MarketDataGateway

router = APIRouter()


@router.get("/search")
async def search_mutual_funds(
    q: Optional[str] = Query(default=None, description="Substring query for scheme name or AMC"),
    category: Optional[str] = Query(default=None, description="Optional AMFI category filter"),
    amc: Optional[str] = Query(default=None, description="Optional AMC/fund-house filter"),
    limit: int = Query(default=50, ge=1, le=500),
):
    return await MarketDataGateway.search_mutual_funds(
        q=q, category=category, amc=amc, limit=limit
    )


@router.get("/{scheme_code}")
async def get_mutual_fund_detail(
    scheme_code: str,
    days: int = Query(default=365, ge=30, le=3650),
):
    return await MarketDataGateway.get_mutual_fund_detail(scheme_code, days=days)
