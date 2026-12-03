"""Derivatives & F&O API router backed by bfinance v3 LakeClient."""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.services.market_data_gateway import MarketDataGateway

router = APIRouter()


@router.get("/summary")
async def get_derivatives_summary(
    symbol: str = Query(default="NIFTY", description="Underlying NSE F&O symbol (e.g. NIFTY, BANKNIFTY, RELIANCE)"),
):
    return await MarketDataGateway.get_derivatives_summary(symbol=symbol)
