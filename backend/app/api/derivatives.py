"""Derivatives & F&O API router backed by bfinance v3 LakeClient."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.services.market_data_gateway import MarketDataGateway
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter()


@router.get("/summary")
async def get_derivatives_summary(
    symbol: str = Query(
        default="NIFTY",
        min_length=1,
        max_length=32,
        description="Underlying NSE F&O symbol (e.g. NIFTY, BANKNIFTY, RELIANCE)",
    ),
):
    cleaned = symbol.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Symbol must not be empty")
    try:
        return await MarketDataGateway.get_derivatives_summary(symbol=cleaned)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Derivatives summary request failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc
