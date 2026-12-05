"""Macroeconomic, INR FX, and FPI Monthly Flows API router backed by bfinance v3."""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query

from app.services.market_data_gateway import MarketDataGateway
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter()


def _validate_date_range(start: Optional[date], end: Optional[date]) -> None:
    if start is not None and end is not None and start > end:
        raise HTTPException(
            status_code=400,
            detail="Invalid date range: 'start' must be on or before 'end'",
        )


@router.get("/fx")
async def get_macro_fx(
    start: Optional[date] = Query(default=None, description="Inclusive start date (YYYY-MM-DD)"),
    end: Optional[date] = Query(default=None, description="Inclusive end date (YYYY-MM-DD)"),
) -> Dict[str, Any]:
    """Return daily INR FX cross-rates (USD/EUR/GBP/JPY) from bfinance v3."""
    _validate_date_range(start, end)
    try:
        records = await MarketDataGateway.get_fx_rates(start=start, end=end)
        return {
            "count": len(records),
            "latest": records[-1] if records else None,
            "records": records,
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Macro FX request failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.get("/rates")
async def get_macro_rates(
    start: Optional[date] = Query(default=None, description="Inclusive start date (YYYY-MM-DD)"),
    end: Optional[date] = Query(default=None, description="Inclusive end date (YYYY-MM-DD)"),
) -> Dict[str, Any]:
    """Return Indian macro interest rates & CPI series from bfinance v3."""
    _validate_date_range(start, end)
    try:
        records = await MarketDataGateway.get_macro_rates(start=start, end=end)
        return {
            "count": len(records),
            "latest": records[-1] if records else None,
            "records": records,
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Macro rates request failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.get("/fpi-monthly")
async def get_fpi_monthly_flows(
    start: Optional[date] = Query(default=None, description="Inclusive start date (YYYY-MM-DD)"),
    end: Optional[date] = Query(default=None, description="Inclusive end date (YYYY-MM-DD)"),
) -> Dict[str, Any]:
    """Return monthly NSDL FPI net investment flows from bfinance v3 Lake."""
    _validate_date_range(start, end)
    try:
        records = await MarketDataGateway.get_fpi_monthly_flows(start=start, end=end)
        return {
            "count": len(records),
            "latest": records[-1] if records else None,
            "records": records,
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("FPI monthly flows request failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from exc
