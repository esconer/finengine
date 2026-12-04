"""Derivatives & F&O API router backed by bfinance v3 LakeClient and DerivativesService."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services.derivatives_service import DerivativesService
from app.services.market_data_gateway import MarketDataGateway
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter()


class GreeksRequestItem(BaseModel):
    """Single option pricing / Greeks / IV request."""

    spot: float = Field(..., gt=0.0, allow_inf_nan=False)
    strike: float = Field(..., gt=0.0, allow_inf_nan=False)
    time_to_expiry: float = Field(..., ge=0.0, allow_inf_nan=False)
    risk_free_rate: float = Field(default=0.065, ge=-0.2, le=1.0, allow_inf_nan=False)
    dividend_yield: float = Field(default=0.0, ge=0.0, le=1.0, allow_inf_nan=False)
    volatility: Optional[float] = Field(default=None, ge=0.0, le=10.0, allow_inf_nan=False)
    market_price: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)
    option_type: Literal["call", "put", "CE", "PE", "C", "P", "CALL", "PUT"] = "call"


class GreeksBatchRequest(BaseModel):
    """Batch option Greeks / IV request."""

    items: List[GreeksRequestItem] = Field(..., min_length=1, max_length=500)


class PayoffLegRequest(BaseModel):
    """Single leg of a multi-leg derivatives strategy."""

    option_type: Literal[
        "call", "put", "CE", "PE", "C", "P", "CALL", "PUT", "stock", "equity", "future", "futures", "underlying"
    ]
    side: Literal["long", "short", "buy", "sell", "LONG", "SHORT", "BUY", "SELL"] = "long"
    strike: float = Field(..., gt=0.0, allow_inf_nan=False)
    premium: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    quantity: float = Field(default=1.0, gt=0.0, allow_inf_nan=False)
    lot_size: float = Field(default=1.0, gt=0.0, allow_inf_nan=False)


class PayoffRequest(BaseModel):
    """Multi-leg options strategy payoff request."""

    spot: float = Field(..., gt=0.0, allow_inf_nan=False)
    legs: List[PayoffLegRequest] = Field(..., min_length=1, max_length=32)
    spot_range_pct: float = Field(default=0.25, gt=0.0, le=2.0, allow_inf_nan=False)
    points: int = Field(default=81, ge=3, le=2001)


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


@router.get("/chain/{symbol}")
async def get_option_chain(
    symbol: str,
    expiry: Optional[str] = Query(default=None, max_length=32, description="Optional expiry date (YYYY-MM-DD)"),
    risk_free_rate: float = Query(
        default=0.065,
        ge=-0.2,
        le=1.0,
        allow_inf_nan=False,
        description="Annual risk-free rate (decimal, e.g. 0.065 for 6.5%)",
    ),
) -> Dict[str, Any]:
    cleaned = symbol.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Symbol must not be empty")
    try:
        return await DerivativesService.get_option_chain(
            symbol=cleaned,
            expiry=expiry,
            risk_free_rate=risk_free_rate,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Option chain request failed for %s", cleaned)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/greeks")
async def calculate_greeks(
    payload: Union[GreeksBatchRequest, GreeksRequestItem],
) -> Dict[str, Any]:
    try:
        if isinstance(payload, GreeksBatchRequest):
            results = [
                DerivativesService.calculate_greeks(
                    spot=item.spot,
                    strike=item.strike,
                    time_to_expiry=item.time_to_expiry,
                    risk_free_rate=item.risk_free_rate,
                    option_type=item.option_type,
                    volatility=item.volatility,
                    market_price=item.market_price,
                    dividend_yield=item.dividend_yield,
                )
                for item in payload.items
            ]
            return {"results": results, "count": len(results)}

        return DerivativesService.calculate_greeks(
            spot=payload.spot,
            strike=payload.strike,
            time_to_expiry=payload.time_to_expiry,
            risk_free_rate=payload.risk_free_rate,
            option_type=payload.option_type,
            volatility=payload.volatility,
            market_price=payload.market_price,
            dividend_yield=payload.dividend_yield,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Greeks calculation failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/payoff")
async def calculate_strategy_payoff(payload: PayoffRequest) -> Dict[str, Any]:
    try:
        return DerivativesService.calculate_strategy_payoff(
            spot=payload.spot,
            legs=[leg.model_dump() for leg in payload.legs],
            spot_range_pct=payload.spot_range_pct,
            points=payload.points,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Strategy payoff calculation failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc
