"""India institutional flows and delivery anomalies analytics sub-router."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    ProviderError,
    get_db_session,
)

router = APIRouter()


@router.get("/india-flows")
async def get_india_institutional_flows(
    lookback_days: int = Query(default=30, ge=5, le=365, description="Lookback window for FII/DII flows"),
    db: AsyncSession = Depends(get_db_session)
) -> Dict[str, Any]:
    """
    Retrieve daily FII / DII institutional net cash flows across the last N trading sessions.
    """
    try:
        from app.services.india_data_service import IndiaDataService
        india_svc = IndiaDataService(db=db)
        flow_result = await india_svc.get_institutional_flows(
            lookback_days=lookback_days, return_metadata=True
        )
        if isinstance(flow_result, list):
            # Compatibility with older injected service doubles.
            flows = flow_result
            flow_result = {
                "flows": flows,
                "count": len(flows),
                "as_of": flows[-1].get("date") if flows else None,
                "available_categories": [],
                "missing_categories": ["FII", "DII"],
                "incomplete_dates": [flow.get("date") for flow in flows],
                "data_status": "partial" if flows else "unavailable",
            }
        flow_result.setdefault(
            "as_of_semantics",
            "latest_flow_session_date" if flow_result.get("as_of") else None,
        )
        return {
            "lookback_days": lookback_days,
            **flow_result,
        }
    except Exception:
        _core.logger.error("Institutional flows request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/delivery-anomalies")
async def get_delivery_anomalies(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    lookback_days: int = Query(default=20, ge=5, le=60, description="Rolling baseline window"),
    sigma_threshold: float = Query(default=2.0, ge=1.0, le=5.0, description="Z-score threshold for anomaly flag"),
    db: AsyncSession = Depends(get_db_session)
) -> Dict[str, Any]:
    """
    Detect delivery percentage spikes (> N sigma over 20-day mean) across portfolio holdings.
    """
    try:
        if isinstance(tickers, str) and tickers.strip():
            parsed = _core._parse_tickers(tickers)
            symbol_list = [t for t in (parsed or "").split(",") if t]
        else:
            symbol_list = await _core._load_portfolio_tickers(db)

        if not symbol_list:
            return {
                "anomalies": [],
                "count": 0,
                "message": "No tickers found",
                "data_status": "unavailable",
                "as_of": None,
                "as_of_semantics": None,
            }

        from app.services.india_data_service import IndiaDataService
        india_svc = IndiaDataService(db=db)
        delivery_result = await india_svc.get_delivery_anomalies(
            symbols=symbol_list,
            lookback_days=lookback_days,
            sigma_threshold=sigma_threshold,
            return_metadata=True,
        )
        if isinstance(delivery_result, list):
            # Preserve compatibility with older injected service doubles while
            # still exposing an explicit status to the exporter.
            delivery_result = {
                "anomalies": delivery_result,
                "count": len(delivery_result),
                "data_status": "available" if delivery_result else "unavailable",
                "as_of": None,
            }
        delivery_result.setdefault(
            "as_of_semantics",
            "latest_delivery_session_date" if delivery_result.get("as_of") else None,
        )
        return {
            "lookback_days": lookback_days,
            "sigma_threshold": sigma_threshold,
            **delivery_result,
        }
    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Delivery anomalies request failed")
        raise HTTPException(status_code=500, detail="Internal server error")
