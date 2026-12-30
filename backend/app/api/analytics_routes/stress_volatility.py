"""Stress testing, volatility sizing, and volatility cone analytics sub-router."""

import copy
import math
import time
from datetime import timedelta
from typing import Any, Dict, List, Literal, Mapping, Optional

import pandas as pd
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    AnalyticsEngine,
    DataService,
    PortfolioPosition,
    ProviderError,
    StressTestRequest,
    get_analytics_engine,
    get_data_service,
    get_db_session,
)

router = APIRouter()


@router.post("/stress-test")
async def run_stress_test(
    request: StressTestRequest,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """
    Run stress test on portfolio
    """
    try:
        # Actual DB positions (request-level tickers override)
        if request.tickers is not None and len(request.tickers) > _core._MAX_TICKERS:
            raise HTTPException(status_code=422, detail=f"At most {_core._MAX_TICKERS} tickers are allowed")
        requested_csv = ",".join(request.tickers) if request.tickers else None
        try:
            ticker_list, weights = await _core.resolve_allocation(requested_csv, db)
        except ValueError:
            return {
                "scenario": request.scenario,
                "max_drawdown": None,
                "portfolio_impact": None,
                "position_impacts": {},
                "recovery_time": None,
                "error": "No portfolio positions found"
            }
        if not weights:
            return {
                "scenario": request.scenario,
                "max_drawdown": None,
                "portfolio_impact": None,
                "position_impacts": {},
                "recovery_time": None,
                "error": "No portfolio positions found for stress testing"
            }
        
        # Fetch price data for stress testing concurrently
        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=756)).strftime('%Y-%m-%d')  # 3 years for stress testing
        
        price_data_dict = await _core._fetch_price_series_dict(data_service, ticker_list, start, end)
        
        if not price_data_dict:
            return {
                "scenario": request.scenario,
                "max_drawdown": None,
                "portfolio_impact": None,
                "position_impacts": {},
                "recovery_time": None,
                "error": "No price data available for stress testing"
            }
        
        # Combine price data
        price_data = pd.DataFrame(price_data_dict)
        
        # Query position sectors from DB
        pos_res = await db.execute(select(PortfolioPosition))
        positions_db = pos_res.scalars().all()
        sectors = {p.ticker: (p.sector or "Exchange Traded Fund") for p in positions_db}
        
        # Run multi-factor sector-elastic stress test using analytics engine
        stress_result = await analytics_engine.stress_test(price_data, weights, request.scenario, sectors=sectors)
        stress_result = dict(stress_result)
        stress_result["universe_coverage"] = _core._universe_coverage(
            ticker_list, price_data_dict.keys(), active=_core._active_weight_tickers(weights)
        )
        stress_result["data_status"] = _core._data_status(stress_result["universe_coverage"])
        # The `volatility_adjustment.factor` every shock was scaled by is a
        # MEASURED annualized volatility over this frame, so a scenario loss
        # published without the window it was measured over cannot be aged by a
        # reader. The window is measured from the delivered frame, not from the
        # 756-day request: a short delivery says so instead of borrowing the
        # requested end as evidence.
        measured_window = _core._history_window(
            start, end, price_data.pct_change(fill_method=None).iloc[1:],
            price_frame=price_data,
        )
        adjustment = (
            (stress_result.get("shock_inputs") or {}).get("volatility_adjustment")
            if isinstance(stress_result.get("shock_inputs"), Mapping)
            else None
        )
        adjustment = adjustment if isinstance(adjustment, Mapping) else {}
        stress_result["measurement_window"] = measured_window
        stress_result["latest_observation_date"] = _core._latest_observation_date(price_data)
        stress_result["as_of_semantics"] = "eod_close_series"
        stress_result["volatility_adjustment_window"] = {
            "basis": "measured_annualized_volatility_over_this_frame",
            "min_observations": adjustment.get("min_observations"),
            "annualization_trading_days": adjustment.get("annualization_trading_days"),
            "window": measured_window,
            "note": (
                "The per-ticker factors in "
                "shock_inputs.volatility_adjustment.by_ticker were measured over "
                "this window, not over the requested one, so every scenario loss "
                "in this payload is only as old as the newest bar in it."
            ),
        }
        return stress_result
        
    except HTTPException:
        raise
    except Exception:
        _core.logger.error("Stress test request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/volatility-sizing")
async def get_volatility_sizing(
    model: str = Query(default="EWMA", description="Volatility model"),
    target_volatility: float = Query(default=0.15, gt=0, lt=1, description="Target volatility"),
    portfolio_value: Optional[float] = Query(
        default=None,
        gt=0,
        description="Explicit INR portfolio value for sizing calculation",
    ),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """
    Get volatility-adjusted position sizing recommendations

    The response is one executable contract: the weights, the gross exposure
    and financing they require under the shared normalization rule, the
    base-currency price and date every share delta was derived from, and the
    history window that was actually measured. Nothing here is inferred: a
    price, currency, or window the data cannot supply stays `unavailable`.
    """
    try:
        base_currency = "INR"
        model = _core._validate_model_name(model, _core._VOLATILITY_MODELS)
        if not math.isfinite(float(target_volatility)) or not 0 < float(target_volatility) < 1:
            raise HTTPException(status_code=422, detail="target_volatility must be finite and between 0 and 1")
        if portfolio_value is not None and (
            not math.isfinite(float(portfolio_value)) or float(portfolio_value) <= 0
        ):
            raise HTTPException(status_code=422, detail="portfolio_value must be positive and finite")
        pos_result = await db.execute(select(PortfolioPosition))
        positions_list = pos_result.scalars().all()
        requested_tickers = [position.ticker for position in positions_list]
        if not positions_list:
            return {
                "current_weights": {},
                "recommended_weights": {},
                "trades": {},
                "target_volatility": target_volatility,
                "currency": base_currency,
                "base_currency": base_currency,
                "execution_normalization_rule": _core.WEIGHT_NORMALIZATION_RULE,
                "latest_observation_date": None,
                "currency_provenance": {
                    "base_currency": base_currency,
                    "aggregation": "empty",
                    "source_currencies": [],
                    "pairs": {},
                },
                "error": "No portfolio positions found for volatility sizing"
            }

        # Use one FX snapshot for both current weights and the base-currency
        # valuation budget.  Re-querying/re-converting could otherwise split the
        # trade sizing basis when live rates move between calls.
        converted_position_values, allocation_provenance = await _core._convert_analytics_positions(
            positions_list, target_currency=base_currency
        )
        converted_total = sum(
            value for value in converted_position_values.values()
            if math.isfinite(value) and value > 0
        )
        if converted_total > 0:
            weights = {
                ticker: value / converted_total
                for ticker, value in converted_position_values.items()
                if value > 0
            }
        else:
            stored_total = sum(float(position.weight or 0.0) for position in positions_list)
            if stored_total > 0:
                weights = {
                    position.ticker: float(position.weight or 0.0) / stored_total
                    for position in positions_list
                }
            else:
                equal_weight = 1.0 / len(positions_list)
                weights = {position.ticker: equal_weight for position in positions_list}

        # Calculate actual base-currency portfolio value from DB if not
        # explicitly passed.
        if portfolio_value is None:
            resolved_pv = converted_total
            currency_provenance = allocation_provenance
        else:
            resolved_pv = portfolio_value
            currency_provenance = {
                "base_currency": base_currency,
                "aggregation": "explicit_input",
                "source_currencies": [base_currency],
                "pairs": {
                    f"{base_currency}->{base_currency}": {
                        "rate": 1.0,
                        "provenance": "explicit_input",
                        "source": "caller",
                        "is_fallback": False,
                    }
                },
            }
        if resolved_pv is None or resolved_pv <= 0:
            return {
                "current_weights": weights,
                "recommended_weights": weights,
                "trades": {ticker: {"shares_delta": 0, "amount": 0.0} for ticker in weights.keys()},
                "target_volatility": target_volatility,
                "currency": base_currency,
                "base_currency": base_currency,
                "execution_normalization_rule": _core.WEIGHT_NORMALIZATION_RULE,
                "latest_observation_date": None,
                "currency_provenance": currency_provenance,
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "data_unavailable_tickers": list(requested_tickers),
                "error": "Portfolio market value unavailable; pass an explicit portfolio_value or refresh position prices"
            }
        
        # Fetch price data for volatility sizing concurrently
        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=252)).strftime('%Y-%m-%d')  # 1 year
        
        calculation_tickers = _core._active_weight_tickers(weights)
        price_data_dict = await _core._fetch_price_series_dict(data_service, calculation_tickers, start, end)
        
        if not price_data_dict:
            return {
                "current_weights": weights,
                "recommended_weights": weights,
                "trades": {ticker: {"shares_delta": 0, "amount": 0} for ticker in weights.keys()},
                "target_volatility": target_volatility,
                "currency": base_currency,
                "base_currency": base_currency,
                "execution_normalization_rule": _core.WEIGHT_NORMALIZATION_RULE,
                "latest_observation_date": None,
                "currency_provenance": currency_provenance,
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "data_unavailable_tickers": list(requested_tickers),
                "error": "No price data available for volatility sizing"
            }

        # Every notional below is struck in the base currency, and a share
        # delta is the notional divided by a price, so that price has to be in
        # the base currency too.  Re-expressing the delivered series with the
        # one FX snapshot already used to value the book leaves the measured
        # returns (and therefore every volatility) unchanged while making the
        # exported sizing price the same unit as the amounts it is divided into.
        # A leg with no verified rate has no truthful base-currency price, so it
        # leaves the sizing universe rather than being priced as if it were INR.
        fx_rates = _core._fx_rates_by_ticker(
            positions_list, base_currency=base_currency, provenance=allocation_provenance
        )
        unconvertible = sorted(
            ticker for ticker in price_data_dict if fx_rates.get(ticker) is None
        )
        if unconvertible:
            _core.logger.warning(
                "Volatility sizing dropped legs with no verified %s rate: %s",
                base_currency,
                ", ".join(unconvertible),
            )
        price_data_dict = _core._base_currency_price_series(price_data_dict, fx_rates)
        if not price_data_dict:
            return {
                "current_weights": weights,
                "recommended_weights": weights,
                "trades": {ticker: {"shares_delta": 0, "amount": 0} for ticker in weights.keys()},
                "target_volatility": target_volatility,
                "currency": base_currency,
                "base_currency": base_currency,
                "execution_normalization_rule": _core.WEIGHT_NORMALIZATION_RULE,
                "latest_observation_date": None,
                "currency_provenance": currency_provenance,
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "data_unavailable_tickers": list(requested_tickers),
                "error": "No base-currency price data available for volatility sizing",
            }
        
        # Combine price data and remove legs with no measured return.
        price_data = pd.DataFrame(price_data_dict)
        sizing_returns = price_data.pct_change(fill_method=None).iloc[1:]
        return_observations = {
            ticker: int(sizing_returns[ticker].notna().sum())
            for ticker in price_data.columns
        }
        usable_tickers = [ticker for ticker, count in return_observations.items() if count >= 2]
        if not usable_tickers:
            return {
                "current_weights": weights,
                "recommended_weights": weights,
                "trades": {ticker: {"shares_delta": 0, "amount": 0} for ticker in weights.keys()},
                "target_volatility": target_volatility,
                "currency": base_currency,
                "base_currency": base_currency,
                "execution_normalization_rule": _core.WEIGHT_NORMALIZATION_RULE,
                "latest_observation_date": _core._latest_observation_date(price_data),
                "history_window": _core._history_window(start, end, sizing_returns, price_frame=price_data),
                "currency_provenance": currency_provenance,
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "data_unavailable_tickers": list(requested_tickers),
                "error": "No finite return observations for volatility sizing",
            }
        price_data = price_data.loc[:, usable_tickers]
        # Returns measured over the delivered universe only; the history blocks
        # below report from this frame so a dropped leg cannot inflate the
        # evidence for the legs that stayed.
        delivered_returns = sizing_returns.loc[
            :, [ticker for ticker in usable_tickers if ticker in sizing_returns.columns]
        ]
        sizing_weights = {
            ticker: float(weights[ticker])
            for ticker in usable_tickers
            if ticker in weights
        }
        sizing_weight_total = sum(sizing_weights.values())
        if sizing_weight_total > 0:
            sizing_weights = {
                ticker: weight / sizing_weight_total
                for ticker, weight in sizing_weights.items()
            }
        
        # Calculate volatility sizing using analytics engine.  The base
        # currency is passed explicitly because the engine cannot infer it: it
        # is what makes `sizing_price_currency` and its provenance `measured`
        # instead of `unavailable`.
        sizing_result = await analytics_engine.volatility_sizing(
            price_data, 
            sizing_weights,
            model, 
            target_volatility, 
            portfolio_value=resolved_pv,
            price_currency=base_currency,
        )
        if not isinstance(sizing_result, dict):
            raise RuntimeError("Volatility sizing result unavailable")
        response = dict(sizing_result)
        recommended_tickers = list((sizing_result.get("recommended_weights") or {}).keys())
        available_tickers = [
            ticker for ticker in usable_tickers
            if not recommended_tickers or ticker in recommended_tickers
        ]
        if not available_tickers:
            available_tickers = [
                ticker for ticker in recommended_tickers if ticker in usable_tickers
            ]
        coverage = _core._universe_coverage(
            requested_tickers, available_tickers, active=_core._active_weight_tickers(weights)
        )
        limited_history = any(
            count < _core.MIN_ANNUALIZE_DAYS for count in return_observations.values()
        )
        sizing_status = _core._data_status(
            coverage,
            partial=limited_history or bool(sizing_result.get("error")),
        )
        published_pv = round(float(resolved_pv), 2)
        response.update({
            "portfolio_value": published_pv,
            "portfolio_value_currency": base_currency,
            # The exact budget and its published form are one number, so the
            # rounding that relates them is stated instead of leaving two
            # `portfolio_value` readings to reconcile by eye.
            "portfolio_value_decimals": 2,
            "portfolio_value_rounding_residual": round(
                float(resolved_pv) - published_pv, 12
            ),
            "portfolio_value_exact": float(resolved_pv),
            "currency": base_currency,
            "base_currency": base_currency,
            "currency_provenance": currency_provenance,
            "universe_coverage": coverage,
            "data_status": sizing_status,
            "data_unavailable_tickers": coverage["missing_tickers"],
        })
        if coverage["missing_tickers"]:
            # A leg without usable returns left the calculation universe, so the
            # surviving active weights were renormalized. Nothing was dropped in
            # the full-universe case, so no allocation basis is claimed.
            response["weight_basis"] = _core.ACTIVE_WEIGHT_BASIS

        # One rule string, cited by the export and the UI without reaching into
        # a nested block, and the same rule the rebalance workflow enforces.
        response["execution_normalization_rule"] = _core.WEIGHT_NORMALIZATION_RULE
        # Freshness is the newest delivered observation, never the requested end.
        response["latest_observation_date"] = _core._latest_observation_date(price_data)
        response["as_of_semantics"] = "eod_close_series"
        response["history_window"] = _core._history_window(
            start, end, delivered_returns, price_frame=price_data
        )
        # The engine's own measured sample, or the same block rebuilt from the
        # delivered frame when the engine published none: a window is never
        # claimed without the frame that produced it.
        response["sizing_history"] = (
            dict(sizing_result["sizing_history"])
            if isinstance(sizing_result.get("sizing_history"), Mapping)
            else _core.sizing_history_block(delivered_returns, price_frame=price_data, model=model)
        )
        response["sizing_basis"] = _core._sizing_basis_block(
            sizing_result, base_currency=base_currency, portfolio_value=resolved_pv
        )
        response["sizing_basis"]["price_freshness"] = _core._sizing_price_freshness(
            response["sizing_basis"].get("sizing_price_as_of"),
            response.get("latest_observation_date"),
        )
        response["sizing_basis"]["position_last_price_comparison"] = (
            _core._sizing_price_vs_position_last_price(
                response["sizing_basis"].get("sizing_price"), positions_list
            )
        )
        # The engine's summary understated the tolerance bound it certifies; the
        # published aggregates are recomputed from the delivered trades instead.
        reconciliation = _core._trade_reconciliation_disclosure(
            sizing_result.get("trade_reconciliation"),
            sizing_result.get("trades"),
        )
        if reconciliation:
            response["trade_reconciliation"] = reconciliation
        execution = sizing_result.get("execution")
        if not isinstance(execution, Mapping):
            # A degraded engine published no rule block, but the target it did
            # publish still has to be measured against the same rule. With no
            # target at all there is nothing to normalize, and the engine's
            # fail-closed result stands on its own.
            execution = (
                _core.normalization_block(
                    response.get("recommended_weights") or {},
                    portfolio_value=resolved_pv,
                    currency=base_currency,
                    weights_normalized=False,
                )
                if response.get("recommended_weights")
                else None
            )
        if execution is not None:
            execution = dict(execution)
            response["execution"] = execution
            response["exposure"] = _core._exposure_projection(execution, response)
            # The gate and the records it governs are published together. A
            # consumer that iterates `trades[]` - the natural way to read a
            # sizing section - must not be able to collect order instructions
            # from a target this response says is not a normal rebalance.
            response["trades"], gate_disclosure = _core._reconcile_trade_status_with_gate(
                response.get("trades"), execution
            )
            if gate_disclosure is not None:
                response["trade_gate_reconciliation"] = gate_disclosure
            gate_warning = _core._execution_gate_warning(execution)
            if gate_warning:
                response["warnings"] = [
                    *(response.get("warnings") or []),
                    gate_warning,
                ]
        return response
        
    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Volatility sizing request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/vol-cone")
async def get_volatility_cone(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    lookback_days: int = Query(default=756, ge=60, le=2520, description="Lookback window in days"),
    vol_model: Literal["garch", "gjr_garch", "egarch"] = Query(
        default="garch",
        description="GARCH volatility model: garch, gjr_garch, or egarch",
    ),
    dist: Literal["normal", "t"] = Query(
        default="normal",
        description="Innovation distribution: normal or t (Student-t)",
    ),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict[str, Any]:
    """
    Realized volatility term structure cone (10, 21, 63, 126, 252d quantile bands)
    and current GARCH / GJR-GARCH / EGARCH forward volatility forecast.
    """
    try:
        if not isinstance(vol_model, str):
            vol_model = getattr(vol_model, "default", "garch")
        if not isinstance(dist, str):
            dist = getattr(dist, "default", "normal")
        if vol_model not in ("garch", "gjr_garch", "egarch"):
            raise HTTPException(status_code=422, detail="vol_model must be 'garch', 'gjr_garch', or 'egarch'")
        if dist not in ("normal", "t"):
            raise HTTPException(status_code=422, detail="dist must be 'normal' or 't'")

        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        _, port_ret, history_coverage = await _core._build_wide_returns(
            ticker_list, weights, start, end, data_service
        )

        if len(port_ret) < 30:
            raise HTTPException(status_code=400, detail="Insufficient return history for volatility cone")

        from app.services.volatility_service import VolatilityService

        def _compute_cone_sync():
            cone = VolatilityService.calculate_volatility_cone(port_ret)
            garch_fc = VolatilityService.forecast_garch_volatility(
                port_ret, horizon=21, vol_model=vol_model, dist=dist
            )
            return cone, garch_fc

        cone_data, garch_forecast = await _core._run_cpu(_compute_cone_sync)
        coverage = _core._universe_coverage(
            ticker_list,
            history_coverage.get("model_used_tickers", []),
            active=_core._active_weight_tickers(weights),
        )
        if isinstance(cone_data, dict):
            cone_data["garch_forecast"] = garch_forecast
            current_fc = cone_data.get("current_forecast")
            if isinstance(current_fc, dict) and isinstance(garch_forecast, dict):
                current_fc["vol_model"] = garch_forecast.get("vol_model", vol_model)
                current_fc["innovation_dist"] = garch_forecast.get("innovation_dist", dist)
                if "parametric_tail_risk" in garch_forecast:
                    current_fc["parametric_tail_risk"] = garch_forecast["parametric_tail_risk"]
                if "leverage_gamma" in garch_forecast:
                    current_fc["leverage_gamma"] = garch_forecast["leverage_gamma"]
                if "student_t_df" in garch_forecast:
                    current_fc["student_t_df"] = garch_forecast["student_t_df"]
                if vol_model != "garch" or dist != "normal":
                    current_fc["model"] = garch_forecast.get("model", current_fc.get("model"))
                    adv_vol = garch_forecast.get("annualized_vol")
                    if adv_vol is not None and math.isfinite(float(adv_vol)):
                        current_fc["annualized_vol"] = round(float(adv_vol), 4)
            cone_data["universe_coverage"] = coverage
            cone_data["data_status"] = _core._data_status(
                coverage, partial=len(port_ret) < _core.MIN_ANNUALIZE_DAYS
            )
            cone_data["latest_observation_date"] = _core._latest_observation_date(port_ret)
            cone_data["as_of_semantics"] = "portfolio_return_series_end"
        return cone_data
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Volatility cone request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/tail-dependence")
@router.get("/tails")
async def get_tail_risk_and_copula(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    lookback_days: int = Query(default=756, ge=60, le=2520, description="Lookback window in days"),
    confidence_level: float = Query(default=0.99, ge=0.90, le=0.999, description="Confidence level for EVT VaR"),
    threshold_quantile: float = Query(default=0.95, ge=0.80, le=0.98, description="POT threshold quantile"),
    corr_method: Literal["pearson", "kendall"] = Query(
        default="pearson",
        description="Copula correlation estimator: pearson or kendall",
    ),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict[str, Any]:
    """
    Extreme Value Theory (EVT) Peaks-Over-Threshold 99% VaR/Expected Shortfall
    and pairwise Student-t Copula lower-tail dependence crash comovement matrix.
    """
    try:
        if not isinstance(corr_method, str):
            corr_method = getattr(corr_method, "default", "pearson")
        if corr_method not in ("pearson", "kendall"):
            raise HTTPException(status_code=422, detail="corr_method must be 'pearson' or 'kendall'")

        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        cache_key = (
            _core._TAILS_RESPONSE_CONTRACT_VERSION,
            tuple(ticker_list),
            start,
            end,
            confidence_level,
            threshold_quantile,
            corr_method,
            _core._normalised_weights_key(weights),
        )
        cache_generation = _core._TAILS_CACHE_GENERATION
        cached = _core._TAILS_RESPONSE_CACHE.get(cache_key)
        if cached is not None and (time.monotonic() - cached[0]) < _core._TAILS_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])
        wide_ret, port_ret, _ = await _core._build_wide_returns(ticker_list, weights, start, end, data_service)

        if len(port_ret) < 30:
            raise HTTPException(status_code=400, detail="Insufficient return history for tail risk modeling")

        from app.services.tail_risk_service import TailRiskService

        def _calculate_tail_sync():
            evt = TailRiskService.calculate_evt_pot_var_es(
                port_ret, confidence_level=confidence_level, threshold_quantile=threshold_quantile
            )
            matrix = TailRiskService.calculate_tail_dependence_matrix(
                wide_ret, corr_method=corr_method
            )
            return evt, matrix

        evt_stats, tail_copula_matrix = await _core._run_cpu(_calculate_tail_sync)

        matrix_tickers = list((tail_copula_matrix or {}).get("tickers", []))
        coverage = _core._universe_coverage(
            ticker_list, matrix_tickers, active=_core._active_weight_tickers(weights)
        )
        response = {
            **evt_stats,
            "corr_method": corr_method,
            "tail_dependence_matrix": tail_copula_matrix,
            # Keep the legacy top-level list aligned with the matrix it describes.
            "tickers": matrix_tickers,
            "requested_tickers": ticker_list,
            "universe_coverage": coverage,
            "data_status": _core._data_status(coverage),
            "observations": len(port_ret),
            **_core._pot_threshold_disclosure(
                evt_stats,
                confidence_level=confidence_level,
                threshold_quantile=threshold_quantile,
            ),
            **_core._gpd_shape_usage_disclosure(evt_stats),
        }
        if cache_generation == _core._TAILS_CACHE_GENERATION:
            _core._TAILS_RESPONSE_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(response))
            # Evict oldest entries beyond the cap (insertion order == age order).
            while len(_core._TAILS_RESPONSE_CACHE) > _core._TAILS_CACHE_MAX_ENTRIES:
                _core._TAILS_RESPONSE_CACHE.pop(next(iter(_core._TAILS_RESPONSE_CACHE)))
        return response
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Tail dependence request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


class CorrelatedMonteCarloStressRequest(BaseModel):
    """Request schema for Rust-accelerated correlated multi-asset GBM stress distribution."""

    weights: List[float] = Field(..., min_length=1, max_length=500)
    mean_returns: List[float] = Field(..., min_length=1, max_length=500)
    cov_matrix: List[List[float]] = Field(..., min_length=1, max_length=500)
    n_paths: int = Field(default=5000, ge=100, le=100000)
    horizon_days: int = Field(default=252, ge=1, le=2520)
    seed: int = Field(default=42, ge=0)

    @model_validator(mode="after")
    def validate_inputs(self) -> "CorrelatedMonteCarloStressRequest":
        n = len(self.weights)
        if len(self.mean_returns) != n:
            raise ValueError(
                f"mean_returns length ({len(self.mean_returns)}) must match weights length ({n})"
            )
        if len(self.cov_matrix) != n:
            raise ValueError(
                f"cov_matrix must be square {n}x{n}, got {len(self.cov_matrix)} rows"
            )

        clean_weights: List[float] = []
        for idx, val in enumerate(self.weights):
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"weights[{idx}] must be a finite number")
            clean_weights.append(float(val))
        self.weights = clean_weights

        clean_means: List[float] = []
        for idx, val in enumerate(self.mean_returns):
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"mean_returns[{idx}] must be a finite number")
            clean_means.append(float(val))
        self.mean_returns = clean_means

        clean_cov: List[List[float]] = []
        for r_idx, row in enumerate(self.cov_matrix):
            if len(row) != n:
                raise ValueError(
                    f"cov_matrix row {r_idx} length ({len(row)}) must match weights length ({n})"
                )
            clean_row: List[float] = []
            for c_idx, val in enumerate(row):
                if isinstance(val, bool) or not math.isfinite(float(val)):
                    raise ValueError(f"cov_matrix[{r_idx}][{c_idx}] must be a finite number")
                fval = float(val)
                if r_idx == c_idx and fval < 0.0:
                    raise ValueError(f"cov_matrix diagonal [{r_idx}][{r_idx}] must be >= 0")
                clean_row.append(fval)
            clean_cov.append(clean_row)
        self.cov_matrix = clean_cov
        return self


@router.post("/stress-test/correlated-mc")
async def run_correlated_monte_carlo_stress(
    body: CorrelatedMonteCarloStressRequest = Body(...),
) -> Dict[str, Any]:
    """Run Rust-accelerated Cholesky-correlated multi-asset GBM portfolio stress simulation."""
    try:
        from app.services import monte_carlo_service

        res = await _core._run_cpu(
            monte_carlo_service.simulate_correlated_portfolio_stress,
            weights=body.weights,
            mean_returns=body.mean_returns,
            cov_matrix=body.cov_matrix,
            n_paths=body.n_paths,
            horizon_days=body.horizon_days,
            seed=body.seed,
        )
        metrics: Dict[str, float] = {}
        for key in ("p5", "p25", "p50", "p75", "p95", "expected_shortfall_95"):
            val = float(res[key])
            if not math.isfinite(val):
                raise HTTPException(
                    status_code=422,
                    detail=f"Monte Carlo stress simulation produced non-finite value for {key}",
                )
            metrics[key] = val
        return {
            **metrics,
            "n_paths": body.n_paths,
            "horizon_days": body.horizon_days,
            "seed": body.seed,
            "n_assets": len(body.weights),
            "engine": "rust_accel",
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        _core.logger.error("Correlated Monte Carlo stress test failed")
        raise HTTPException(status_code=500, detail="Internal server error")
