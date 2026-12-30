"""Realized risk, forecast risk, risk score, and portfolio analytics summary sub-router."""

import asyncio
import math
from datetime import timedelta, timezone
from typing import Any, Dict, Mapping, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    AnalyticsEngine,
    BenchmarkService,
    DataService,
    PortfolioPosition,
    ProviderError,
    get_analytics_engine,
    get_benchmark_service,
    get_data_service,
    get_db_session,
)

router = APIRouter()


async def _run_cpu(*args: Any, **kwargs: Any) -> Any:
    """Delegate to `app.api.analytics._run_cpu` while preserving patchability."""
    return await _core._run_cpu(*args, **kwargs)


def apply_annualization_gate(*args: Any, **kwargs: Any) -> Any:
    """Delegate to `app.api.analytics.apply_annualization_gate` while preserving AST/patch contracts."""
    return _core.apply_annualization_gate(*args, **kwargs)


@router.get("/realized-risk")
async def get_realized_risk(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or 'portfolio'"),
    start: Optional[_core.date] = None,
    end: Optional[_core.date] = None,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """
    Get realized risk metrics for portfolio or individual assets
    """
    try:
        # Validate the complete window before any vendor call.
        start, end = _core._date_window(start, end, default_days=252)

        # Resolve tickers + weights via resolve_allocation
        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            return {
                "portfolio": {
                    "annual_return": None,
                    "annual_volatility": None,
                    "sharpe_ratio": None,
                    "sortino_ratio": None,
                    "skewness": None,
                    "kurtosis": None,
                    "max_drawdown": None,
                    "var_95": None,
                    "cvar_95": None,
                    "hit_ratio": None
                },
                "positions": {},
                "error": "No portfolio positions found"
            }

        calculation_tickers = _core._active_weight_tickers(weights)
        if not calculation_tickers:
            return {
                "portfolio": {
                    "annual_return": None,
                    "annual_volatility": None,
                    "sharpe_ratio": None,
                    "sortino_ratio": None,
                    "skewness": None,
                    "kurtosis": None,
                    "max_drawdown": None,
                    "var_95": None,
                    "cvar_95": None,
                    "hit_ratio": None
                },
                "positions": {},
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No active portfolio weights available for realized risk",
            }

        # Fetch price data for active weights only; the full persisted roster
        # remains the requested coverage universe.
        price_data_dict = await _core._fetch_price_series_dict(data_service, calculation_tickers, start, end)

        if not price_data_dict:
            _core.logger.warning("No price data available for tickers")
            return {
                "portfolio": {
                    "annual_return": None,
                    "annual_volatility": None,
                    "sharpe_ratio": None,
                    "sortino_ratio": None,
                    "skewness": None,
                    "kurtosis": None,
                    "max_drawdown": None,
                    "var_95": None,
                    "cvar_95": None,
                    "hit_ratio": None
                },
                "positions": {},
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No price data available"
            }
        
        # Combine price data, restricted to actual holding history so
        # pre-purchase price action is never attributed to the portfolio.
        holdings = await _core.resolve_holdings(db, calculation_tickers)
        masked_dict, effectives, start_detail = _core.holding_window_detail(price_data_dict, holdings)
        wiped = sorted(set(price_data_dict) - set(masked_dict))
        price_data = pd.DataFrame(masked_dict)
        if price_data.empty:
            return {
                "portfolio": {
                    "annual_return": None,
                    "annual_volatility": None,
                    "sharpe_ratio": None,
                    "sortino_ratio": None,
                    "skewness": None,
                    "kurtosis": None,
                    "max_drawdown": None,
                    "var_95": None,
                    "cvar_95": None,
                    "hit_ratio": None
                },
                "positions": {},
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No price data within the current holding period",
            }
        covered_days = int(len(price_data))
        # Each ticker's OWN return observations, measured from its own masked
        # series. Seeding them before `holding_coverage` is what lets the
        # per-position `limited_history` flag derive from the position itself
        # instead of from a portfolio or global count.
        own_return_observations = _core._own_return_observations(price_data)
        per_ticker = {
            t: {
                "raw_days": int(len(s)) if s is not None else 0,
                "masked_days": int(len(masked_dict[t])) if t in masked_dict and masked_dict[t] is not None else 0,
                "limited_history": bool(getattr(s, "attrs", {}).get("limited_history", False)),
                "coverage_reason": getattr(s, "attrs", {}).get("coverage_reason"),
            }
            for t, s in price_data_dict.items()
        }
        for ticker, count in own_return_observations.items():
            per_ticker.setdefault(ticker, {})["return_observations"] = int(count)
        history_coverage = _core.holding_coverage(
            effectives, start, end, covered_days, per_ticker, provenance=start_detail
        )
        # This section is the REFERENCE window the four sibling holding-window
        # sections are defined against, so it declares the unit of its block
        # count and the unit of every per-ticker count, and publishes the terms
        # that relate the two per-ticker frames (held price rows vs the return
        # rows they produced) instead of leaving `masked_days` and
        # `return_observations` as two numbers no reader can reconcile.
        history_coverage["per_ticker_count_units"] = dict(_core.PRICE_FRAME_COUNT_UNITS)
        history_coverage["per_ticker_count_reconciliation"] = (
            _core._price_frame_count_reconciliation(per_ticker, own_return_observations)
        )

        # --- Instrument risk on FULL exchange history (DSP-10) --------------
        # Risk characteristics belong to the assets, not the ownership
        # tenure: the covariance/vol/Sharpe of NTPC.NS does not change with
        # when the user bought it. Realized P&L above stays holding-truthed;
        # this block measures the current book on the full fetched window
        # (~1Y), so a young portfolio no longer renders N/A risk metrics.
        full_df = pd.DataFrame({
            t: s for t, s in price_data_dict.items()
            if isinstance(s, pd.Series) and len(s) > 1
        })
        instrument_risk: Dict[str, Any] = {}
        full_days = int(len(full_df)) if not full_df.empty else 0
        if full_days >= 2:
            full_metrics = await analytics_engine.calculate_portfolio_metrics(full_df, weights)
            full_portfolio = {
                "annual_return": full_metrics.get("annual_return"),
                "annual_volatility": full_metrics.get("annual_volatility"),
                "sharpe_ratio": full_metrics.get("sharpe_ratio"),
                "sortino_ratio": full_metrics.get("sortino_ratio"),
                "max_drawdown": full_metrics.get("max_drawdown"),
                "var_95": full_metrics.get("var_95"),
                "days": full_days,
            }
            apply_annualization_gate(
                full_portfolio,
                ["annual_return", "annual_volatility", "sharpe_ratio", "sortino_ratio"],
                full_days,
            )
            full_positions: Dict[str, Any] = {}
            for tkr, pm in (full_metrics.get("positions") or {}).items():
                own_series = price_data_dict.get(tkr)
                own_days = int(len(own_series)) if own_series is not None else 0
                total_ret = None
                if own_series is not None and len(own_series) > 1:
                    s0 = float(pd.Series(own_series).iloc[0])
                    s1 = float(pd.Series(own_series).iloc[-1])
                    total_ret = round((s1 / s0) - 1.0, 6) if s0 else None
                row = {
                    "annual_return": pm.get("annual_return"),
                    "annual_volatility": pm.get("annual_volatility"),
                    "sharpe_ratio": pm.get("sharpe_ratio"),
                    "sortino_ratio": pm.get("sortino_ratio"),
                    "max_drawdown": pm.get("max_drawdown"),
                    "var_95": pm.get("var_95"),
                    "cvar_95": pm.get("cvar_95"),
                    "hit_ratio": pm.get("hit_ratio"),
                    "total_return": total_ret,
                    "data_points": own_days,
                }
                # Same measurement as `full_portfolio` beside it, so the same
                # annualization policy. `_calculate_basic_metrics` withholds
                # `annual_return`/`sortino_ratio` only below 10 return
                # observations, so a leg with 10-29 of them has real numbers
                # here that were never annualized by anyone -- publishing them
                # would put a 19-day mean x 252 on a chart labelled "annual".
                # `total_return` stays ungated: it is cumulative
                # first-to-last, not an annualized ratio.
                apply_annualization_gate(
                    row,
                    ["annual_return", "annual_volatility", "sharpe_ratio", "sortino_ratio"],
                    own_days,
                )
                full_positions[tkr] = row
            instrument_risk = {"portfolio": full_portfolio, "positions": full_positions}

        history_coverage["full_history_days"] = full_days
        if full_days:
            try:
                history_coverage["full_history_start"] = str(full_df.index.min().date())
            except Exception:
                history_coverage["full_history_start"] = None
        else:
            history_coverage["full_history_start"] = None

        # Calculate portfolio metrics using analytics engine
        metrics = await analytics_engine.calculate_portfolio_metrics(price_data, weights)
        # Coverage describes measured return observations, not merely the union
        # of price rows.  An interior gap contributes no return and must not
        # make a short active sample look fully covered.
        covered_days = int(metrics.get("active_observations") or metrics.get("observations") or 0)
        history_coverage["covered_days"] = covered_days
        # The unit of that count: the active return observations the engine
        # measured inside the holding window. Published here because this is the
        # section `factor_exposure`, `risk_contribution`, `tear_sheet` and
        # `regime` are all defined against - a reference count with no unit is
        # the one number a consumer cannot compare with its siblings'.
        history_coverage["covered_days_scope"] = _core.HOLDING_COVERED_DAYS_SCOPE
        history_coverage["annualized"] = covered_days >= _core.MIN_ANNUALIZE_DAYS
        
        # Format response — absent engine keys are None, never fabricated constants.
        portfolio_metrics = {
            "annual_return": metrics.get("annual_return"),
            "annual_volatility": metrics.get("annual_volatility"),
            "sharpe_ratio": metrics.get("sharpe_ratio"),
            "sortino_ratio": metrics.get("sortino_ratio"),
            "skewness": metrics.get("skewness"),
            "kurtosis": metrics.get("kurtosis"),
            "max_drawdown": metrics.get("max_drawdown"),
            "var_95": metrics.get("var_95"),
            "cvar_95": metrics.get("cvar_95"),
            "hit_ratio": metrics.get("hit_ratio"),
            # SI-5: the engine's precision block for exactly the ten fields
            # above, over exactly the series they were measured from. Forwarded
            # verbatim so the interval always names the same n the point
            # estimate did.
            "estimate_uncertainty": metrics.get("estimate_uncertainty"),
        }
        
        # Position-level metrics & data quality warnings
        positions = {}
        warnings_list = []
        for ticker, pos_metrics in metrics.get("positions", {}).items():
            engine_limited = bool(pos_metrics.get("is_limited_history", False))
            data_pts = pos_metrics.get("data_points", 0)
            own_observations = own_return_observations.get(ticker)
            # The gate reads this position's own sample; the engine's flag is
            # only the feed's own declaration.
            is_limited = _core.position_limited_history(own_observations, engine_limited)
            provenance = _core._position_provenance(start_detail, ticker)
            if is_limited:
                raw_s = price_data_dict.get(ticker)
                raw_len = int(len(raw_s)) if raw_s is not None else 0
                attrs = getattr(raw_s, "attrs", {})
                notice = _core.position_history_note(
                    ticker,
                    return_observations=own_observations,
                    analytics_start=provenance["analytics_start"],
                    analytics_start_source=provenance["analytics_start_source"],
                    stored_added_on=provenance["stored_added_on"],
                    buy_price_inferred=provenance["buy_price_inferred"],
                    coverage_reason=attrs.get("coverage_reason"),
                    full_history_days=full_days,
                    declared_limited=True if attrs.get("limited_history") else None,
                )
                # Every count in a per-ticker line is that ticker's own.
                if raw_len and raw_len < _core.MIN_ANNUALIZE_DAYS:
                    notice += (
                        f" Only {raw_len} trading days of data are available on "
                        "exchange feeds; historical risk ratios are constrained."
                    )
                elif own_observations is not None:
                    notice += (
                        f" Its {int(own_observations)} own return observations are fewer "
                        f"than the {_core.MIN_ANNUALIZE_DAYS} required to annualize, so its "
                        "annualized ratios are withheld."
                    )
                warnings_list.append({
                    "ticker": ticker,
                    "data_points": data_pts,
                    "return_observations": own_observations,
                    "message": notice,
                })
            positions[ticker] = {
                "annual_return": pos_metrics.get("annual_return"),
                "annual_volatility": pos_metrics.get("annual_volatility"),
                "sharpe_ratio": pos_metrics.get("sharpe_ratio"),
                "max_drawdown": pos_metrics.get("max_drawdown"),
                "var_95": pos_metrics.get("var_95"),
                "weight": pos_metrics.get("weight", 0),
                "data_points": data_pts,
                "return_observations": own_observations,
                "is_limited_history": is_limited,
                "history_warning": pos_metrics.get("history_warning"),
                # SI-5: this leg's own precision block, measured over this
                # leg's own return observations.
                "estimate_uncertainty": pos_metrics.get("estimate_uncertainty"),
                **provenance,
            }

        # Short holding history must not annualize into triple-digit artefacts.
        apply_annualization_gate(
            portfolio_metrics,
            ["annual_return", "annual_volatility", "sharpe_ratio", "sortino_ratio"],
            covered_days,
        )
        for ticker, pos_payload in positions.items():
            apply_annualization_gate(
                pos_payload,
                ["annual_return", "annual_volatility", "sharpe_ratio"],
                pos_payload.get("return_observations")
                if pos_payload.get("return_observations") is not None
                else int(pos_payload.get("data_points", 0) or 0),
            )
        for ticker in wiped:
            provenance = _core._position_provenance(start_detail, ticker)
            warnings_list.append({
                "ticker": ticker,
                "data_points": 0,
                "return_observations": 0,
                "message": (
                    f"{ticker}: no price data within the current holding period "
                    f"— {_core.analytics_start_claim(
                        provenance['analytics_start'],
                        provenance['analytics_start_source'],
                        provenance['stored_added_on'],
                    )}; excluded from realized metrics."
                ),
            })

        usable_tickers = [
            ticker
            for ticker, position in positions.items()
            if int(position.get("data_points", 0) or 0) >= 2
        ]
        coverage = _core._universe_coverage(
            ticker_list, usable_tickers, active=calculation_tickers
        )
        limited_history = any(
            bool(position.get("is_limited_history"))
            for position in positions.values()
            if isinstance(position, Mapping)
        )
        data_status = _core._data_status(coverage, partial=limited_history)
        return {
            "portfolio": portfolio_metrics,
            "positions": positions,
            "instrument_risk": instrument_risk,
            "universe_coverage": coverage,
            "data_status": data_status,
            "warnings": warnings_list,
            "data_range": {"start": start, "end": end},
            "latest_observation_date": _core._latest_observation_date(price_data),
            "as_of_semantics": "eod_close_series",
            "history_coverage": history_coverage,
            "methodology": "Real-time calculations using quantstats and statistical models"
        }
        
    except HTTPException:
        raise
    except Exception:
        _core.logger.error("Realized risk request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/forecast-risk")
async def get_forecast_risk(
    model: str = Query(default="GARCH", description="Risk model: EWMA, GARCH, or EGARCH"),
    horizon: int = Query(default=1, ge=1, le=30, description="Forecast horizon in days"),
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers"),
    start: Optional[_core.date] = None,
    end: Optional[_core.date] = None,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """Get forecast risk metrics using a validated model name."""
    try:
        model = _core._validate_model_name(model, _core._VOLATILITY_MODELS)
        start, end = _core._date_window(start, end, default_days=252)
        # Resolve tickers & allocation via resolve_allocation
        try:
            ticker_list, allocation = await _core.resolve_allocation(tickers, db)
        except ValueError:
            return {
                "model": model,
                "horizon": horizon,
                "portfolio": {
                    "volatility_forecast": None,
                    "var_forecast": None,
                    "cvar_forecast": None,
                    "confidence_interval": None,
                    "observations": 0,
                    "annualized": False,
                    "minimum_observations_required": _core.MIN_ANNUALIZE_DAYS,
                },
                "positions": {},
                "portfolio_observations": 0,
                "model_params": {"p": 1, "q": 1, "type": model},
                "error": "No portfolio positions found"
            }
        
        calculation_tickers = _core._active_weight_tickers(allocation)
        if not calculation_tickers:
            return {
                "model": model,
                "horizon": horizon,
                "portfolio": {
                    "volatility_forecast": None,
                    "var_forecast": None,
                    "cvar_forecast": None,
                    "confidence_interval": None,
                    "observations": 0,
                    "annualized": False,
                    "minimum_observations_required": _core.MIN_ANNUALIZE_DAYS,
                },
                "positions": {},
                "portfolio_observations": 0,
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No active portfolio weights available for forecast",
            }

        # Fetch price data for active weights only; the full persisted roster
        # remains the requested coverage universe.
        price_data_dict = await _core._fetch_price_series_dict(data_service, calculation_tickers, start, end)
        
        if not price_data_dict:
            return {
                "model": model,
                "horizon": horizon,
                "portfolio": {
                    "volatility_forecast": None,
                    "var_forecast": None,
                    "cvar_forecast": None,
                    "confidence_interval": None,
                    "observations": 0,
                    "annualized": False,
                    "minimum_observations_required": _core.MIN_ANNUALIZE_DAYS,
                },
                "positions": {},
                "portfolio_observations": 0,
                "model_params": {"p": 1, "q": 1, "type": model},
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No price data available for forecast"
            }
        
        # Combine price data
        price_data = pd.DataFrame(price_data_dict)

        # Preserve the active-price mask for the forecast leg as well.  A
        # pre-listing or interior missing price is not an economic 0% return.
        cleaned_prices = price_data.sort_index().replace([np.inf, -np.inf], np.nan)
        returns = cleaned_prices.pct_change(fill_method=None).iloc[1:]
        portfolio_returns = _core.aggregate_active_returns(returns, allocation or {})

        # Calculate portfolio volatility forecast using analytics engine
        forecast_result = await analytics_engine.forecast_volatility(portfolio_returns, model, horizon)
        
        # Position-level forecasts using active price history.  The gate reads
        # the position's OWN measured return observations: 30 price rows are 29
        # returns, and a model fitted to 29 observations is the same thin
        # sample the annualization gate exists to refuse.
        positions = {}
        warnings_list = []
        #: The series each leg's forecast was actually computed from, kept beside
        #: the published leg so the precision disclosure measures each leg on its
        #: OWN observations.  Not published: it is an input the disclosure
        #: consumes, and the leg already publishes its row counts.
        leg_returns: Dict[str, Any] = {}
        #: The PRE-CLIP terminal annualized volatility the engine computed for
        #: each fitted leg, kept for the same reason as `leg_returns` above: the
        #: precision disclosure has to say how far the clip moved a published
        #: value, and the route used to drop this number entirely, so a leg
        #: reading exactly `FORECAST_VOL_CLIP_HIGH` was indistinguishable from a
        #: leg that genuinely forecast 120 % annualized volatility.  A limited leg
        #: has no entry because its forecast is computed without the fitted
        #: models' clip bounds, so there is no pre-clip value to keep.
        leg_raw_volatility: Dict[str, Any] = {}
        own_return_observations = _core._own_return_observations(price_data)
        for ticker in price_data.columns:
            try:
                raw_s = price_data[ticker].replace([np.inf, -np.inf], np.nan)
                data_pts = int(raw_s.notna().sum())
                own_observations = own_return_observations.get(ticker)
                is_limited = _core.position_limited_history(own_observations, False)
                if not is_limited:
                    # Keep the original union index so an interior gap does
                    # not become a synthetic multi-day return.
                    ticker_rets = raw_s.pct_change(fill_method=None).dropna()
                    ticker_forecast = await analytics_engine.forecast_volatility(ticker_rets, model, horizon)
                    vol_fc = ticker_forecast.get("volatility_forecast")
                    var_fc = ticker_forecast.get("var_forecast")
                    warning = None
                else:
                    ticker_rets = raw_s.pct_change(fill_method=None).dropna()
                    h_factor = np.sqrt(max(1, horizon) / 252.0)
                    vol_fc = float(ticker_rets.std() * np.sqrt(252)) if len(ticker_rets) > 1 else None
                    var_fc = float(-vol_fc * 1.645 * h_factor) if vol_fc is not None else None
                    warning = (
                        f"Only {own_observations} own return observations available "
                        f"from {data_pts} exchange-feed price rows"
                    )
                    warnings_list.append({
                        "ticker": ticker,
                        "data_points": data_pts,
                        "return_observations": own_observations,
                        "message": (
                            f"{ticker} has {own_observations} own return observations "
                            f"from {data_pts} exchange-feed price rows. Forecast "
                            "volatility uses sample volatility."
                        )
                    })
                leg_returns[ticker] = ticker_rets
                if not is_limited:
                    leg_raw_volatility[ticker] = ticker_forecast.get(
                        "raw_volatility_forecast"
                    )

                positions[ticker] = {
                    "volatility_forecast": vol_fc,
                    "var_forecast": var_fc,
                    "is_limited_history": is_limited,
                    "history_warning": warning,
                    "data_points": data_pts,
                    "return_observations": own_observations,
                }
            except Exception:
                _core.logger.error("Volatility forecast leg failed")
                leg_returns.pop(ticker, None)
                leg_raw_volatility.pop(ticker, None)
                positions[ticker] = {
                    "volatility_forecast": None,
                    "var_forecast": None,
                    "is_limited_history": True,
                    "history_warning": "Forecast unavailable",
                    "data_points": 0,
                    "return_observations": own_return_observations.get(ticker),
                }
        
        usable_positions = [
            ticker for ticker, position in positions.items()
            if int(position.get("data_points", 0) or 0) >= 2
            and (
                position.get("volatility_forecast") is not None
                or position.get("var_forecast") is not None
            )
        ]
        coverage = _core._universe_coverage(
            ticker_list, usable_positions, active=calculation_tickers
        )
        limited_history = any(
            bool(position.get("is_limited_history"))
            for position in positions.values()
            if isinstance(position, Mapping)
        )
        portfolio_forecast_usable = any(
            forecast_result.get(field) is not None
            for field in ("volatility_forecast", "var_forecast", "cvar_forecast")
        )
        # The portfolio forecast is fitted to the aggregated portfolio return
        # series, so its sample is that series' length - never a position count
        # and never the number of tickers that happened to clear a per-leg gate.
        portfolio_observations = int(portfolio_returns.notna().sum())
        # The precision disclosure (ENV-020).  Every estimated quantity this
        # section publishes is one of three kinds of thing and admits a different
        # disclosure; see FORECAST_PRECISION_BASIS.  Built AFTER the response
        # skeleton so it can only read published values, never influence them,
        # and each measured block is offloaded because a re-fit bootstrap is
        # CPU-bound and would otherwise hold the event loop for the better part
        # of a minute: the portfolio block is FORECAST_PORTFOLIO_REFIT_RESAMPLES
        # (1000) GARCH/EGARCH re-fits, measured at 17.3 s for 1001 of them on the
        # real 14-position book (analytics_engine.py:6863).
        #
        # `_run_cpu`, not a bare `asyncio.to_thread`, and the difference is the
        # whole point of this line.  A bare offload is off the loop but
        # UNBOUNDED: it takes no permit, so N concurrent forecast-risk requests
        # each started their own thousand-refit storm, and they competed with
        # `/optimize` and `/backtest` for the same cores instead of queueing
        # behind the per-loop `asyncio.Semaphore(2)` those routes already
        # respect.  This was the last heavy quant section in the module holding
        # its CPU work outside that budget.
        #
        # Offloading is safe here for the same reason it is safe on the tear
        # sheet, and the seed is the reason: `measure_estimate_uncertainty`
        # draws its indices from a FRESH `np.random.default_rng(seed)`, there is
        # no global RNG anywhere on this path, and the one stochastic branch -
        # the multi-step EGARCH simulation - rebuilds its distribution at
        # EGARCH_SIMULATION_SEED on every call rather than advancing a stream.
        # So the worker thread computes the same numbers the loop did;
        # `tests/test_forecast_risk_cpu_offload.py` proves it by hashing the
        # block off the loop against the same block computed inline.
        estimated_statistics: Dict[str, Any] = {}
        estimated_statistics["portfolio"] = await _run_cpu(
            _core._forecast_portfolio_uncertainty,
            portfolio_returns, model, horizon, forecast_result,
        )
        estimated_statistics["positions"] = {}
        for ticker, leg in positions.items():
            leg_block = await _run_cpu(
                _core._forecast_leg_uncertainty,
                leg, leg_returns.get(ticker), model, horizon,
            )
            if leg_block is not None:
                estimated_statistics["positions"][ticker] = leg_block
        # ENV-016: a section that withholds something must name it, whatever its
        # own status says.  The per-leg refit is declined deliberately and
        # declared inside the precision block, but a reader who looks only at
        # `status` and `warnings` - which is what a consumer deciding whether to
        # trust a number does - would see `available` beside an empty list and
        # conclude every leg was measured.  On this book 14 of 15 were not.  The
        # declaration was reachable only by knowing to go looking for
        # `estimator_withheld` under a ticker key, which is not a disclosure a
        # consumer can rely on finding.  Name it where the rest of this section's
        # degradations are named.
        leg_blocks = estimated_statistics["positions"]
        withheld_legs = sorted(
            ticker
            for ticker, block in leg_blocks.items()
            if isinstance(block, dict) and block.get("estimator_withheld")
        )
        if withheld_legs:
            warnings_list.append(
                {
                    "code": "forecast_precision_leg_refit_declined",
                    "legs_published": len(leg_blocks),
                    # Deliberately NOT named `..._interval` or anything else
                    # carrying an uncertainty token.  ENV-020 accepts a finite
                    # value on a token-matching key as a precision figure, and
                    # this is a COUNT of legs that declined one - so a name like
                    # `legs_without_a_measured_interval` satisfied the precision
                    # rule with a count, which is precisely the hollow pass that
                    # rule was just tightened to stop.  Caught by this section's
                    # own control test, which could no longer turn red.
                    "legs_with_declined_measurement": len(withheld_legs),
                    "tickers": withheld_legs,
                    "message": (
                        f"{len(withheld_legs)} of {len(leg_blocks)} leg "
                        "volatility forecasts publish no standard error and no "
                        "interval. Measuring one means re-fitting that leg's ARCH "
                        "model on every resample - a full optimiser run per draw - "
                        "and this export cannot afford one per leg: at the module's "
                        "own floor for a percentile interval to mean anything, the "
                        "14-position book spent ~51 s of extra refit time and the "
                        "section overran the 180 s budget it is assembled under, "
                        "which left three later sections published unavailable. "
                        "Each such leg publishes its own observation count, AR(1) "
                        "and effective sample size, and the declined measurement is "
                        "declared once at data.precision.measurements_withheld and "
                        "per leg at data.precision.estimated_statistics.positions."
                        "<ticker>.estimator_withheld. The PORTFOLIO leg is measured, "
                        "with a standard error, a 95% interval and an effective "
                        "sample size."
                    ),
                }
            )
        response = {
            "model": model,
            "horizon": horizon,
            "portfolio": {
                "volatility_forecast": forecast_result.get("volatility_forecast"),
                "var_forecast": forecast_result.get("var_forecast"),
                "cvar_forecast": forecast_result.get("cvar_forecast"),
                "confidence_interval": forecast_result.get("confidence_interval"),
                # WHY there is no interval. A `confidence_interval: null` with no
                # stated reason is indistinguishable from a bug, and a reader who
                # has been burned before assumes the worse one. The engine
                # computed no sampling distribution for a conditional-volatility
                # point estimate, and says so rather than inventing one.
                "confidence_interval_status": forecast_result.get(
                    "confidence_interval_status"
                ),
                "confidence_interval_reason": forecast_result.get(
                    "confidence_interval_reason"
                ),
                # Declares the level, units, horizon, sign convention and both
                # z-multipliers behind var_forecast/cvar_forecast, so the ratio
                # between them is explicable rather than a surprise.
                "tail_measure": forecast_result.get("tail_measure"),
                "term_structure": forecast_result.get("term_structure", []),
                "observations": portfolio_observations,
                "annualized": _core.annualizable(portfolio_observations),
                "minimum_observations_required": _core.MIN_ANNUALIZE_DAYS,
            },
            "positions": positions,
            "portfolio_observations": portfolio_observations,
            "universe_coverage": coverage,
            "data_status": _core._data_status(
                coverage,
                partial=limited_history
                or bool(forecast_result.get("error"))
                or not portfolio_forecast_usable,
            ),
            "warnings": warnings_list,
            "model_params": forecast_result.get("model_params", {"p": 1, "q": 1, "type": model}),
            "data_range": {"start": start, "end": end},
            "latest_observation_date": _core._latest_observation_date(price_data),
            "as_of_semantics": "eod_close_series",
            "methodology": f"Volatility forecasting using {model} model with {horizon}-day horizon",
            "precision": _core._forecast_precision_block(
                model=model,
                horizon=horizon,
                forecast_result=forecast_result,
                positions=positions,
                estimated=estimated_statistics,
                raw_volatility=leg_raw_volatility,
            ),
        }
        if forecast_result.get("error"):
            response["error"] = forecast_result["error"]
        return response
        
    except HTTPException:
        raise
    except Exception:
        _core.logger.error("Forecast risk request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/risk-score")
async def get_risk_score(
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine),
    benchmark_service: BenchmarkService = Depends(get_benchmark_service)
) -> Dict:
    """
    Get overall portfolio risk score
    """
    try:
        # Actual DB positions
        weights = await _core._load_portfolio_allocation(db)
        requested_tickers = await _core._load_portfolio_tickers(db)
        if not weights:
            return {
                "overall_score": None,
                "risk_level": None,
                **_core.RISK_SCORE_CHANGE_UNAVAILABLE,
                "components": {},
                "alerts": ["No portfolio positions found for risk scoring"],
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No portfolio positions found"
            }
        if not await _core._has_positive_portfolio_value(db):
            return {
                "overall_score": None,
                "risk_level": None,
                **_core.RISK_SCORE_CHANGE_UNAVAILABLE,
                "components": {},
                "alerts": ["No positive portfolio market value available for risk scoring"],
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No positive portfolio market value available for risk scoring",
            }
        
        # Fetch price data for risk scoring
        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=252)).strftime('%Y-%m-%d')  # 1 year
        
        price_data_dict = {}
        calculation_tickers = _core._active_weight_tickers(weights)
        rs_sem = asyncio.Semaphore(5)

        async def _fetch_risk_score_leg(ticker: str):
            async with rs_sem:
                try:
                    df = await data_service.fetch_historical_data(ticker, start, end)
                    return ticker, df
                except Exception:
                    _core.logger.warning("Risk-score history unavailable for %s", ticker)
                    return ticker, None

        for ticker, df in await asyncio.gather(*(_fetch_risk_score_leg(t) for t in calculation_tickers)):
            if df is not None and not df.empty:
                _core._assign_price(price_data_dict, ticker, df)
        
        if not price_data_dict:
            return {
                "overall_score": None,
                "risk_level": None,
                **_core.RISK_SCORE_CHANGE_UNAVAILABLE,
                "components": {},
                "alerts": ["Insufficient data for comprehensive risk analysis"],
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No price data available for risk scoring"
            }
        
        # Combine price data, restricted to actual holding history.
        raw_price_data_dict = dict(price_data_dict)
        holdings = await _core.resolve_holdings(db, calculation_tickers)
        price_data_dict, effectives, start_detail = _core.holding_window_detail(price_data_dict, holdings)
        price_data = pd.DataFrame(price_data_dict)
        if price_data.empty:
            return {
                "overall_score": None,
                "risk_level": None,
                **_core.RISK_SCORE_CHANGE_UNAVAILABLE,
                "components": {},
                "alerts": ["Insufficient data for comprehensive risk analysis"],
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No usable price data within the holding window for risk scoring",
            }
        per_ticker = {
            ticker: {
                "raw_days": int(len(raw_price_data_dict.get(ticker))) if ticker in raw_price_data_dict and raw_price_data_dict.get(ticker) is not None else 0,
                "masked_days": int(len(price_data_dict.get(ticker))) if ticker in price_data_dict and price_data_dict.get(ticker) is not None else 0,
                "limited_history": bool(getattr(raw_price_data_dict.get(ticker), "attrs", {}).get("limited_history", False)),
                "coverage_reason": getattr(raw_price_data_dict.get(ticker), "attrs", {}).get("coverage_reason"),
            }
            for ticker in requested_tickers
        }
        risk_returns = price_data.pct_change(fill_method=None).iloc[1:]
        return_observations = {
            ticker: int(risk_returns[ticker].notna().sum())
            for ticker in requested_tickers
            if ticker in risk_returns.columns
        }
        usable_tickers = [ticker for ticker, count in return_observations.items() if count >= 2]
        if not usable_tickers:
            return {
                "overall_score": None,
                "risk_level": None,
                **_core.RISK_SCORE_CHANGE_UNAVAILABLE,
                "components": {},
                "alerts": ["Insufficient data for comprehensive risk analysis"],
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No finite return observations for risk scoring",
            }
        price_data = price_data.loc[:, usable_tickers]
        for ticker, count in return_observations.items():
            per_ticker.setdefault(ticker, {})["return_observations"] = count
        history_coverage = _core.holding_coverage(
            effectives, start, end, int(len(price_data)), per_ticker,
            provenance=start_detail,
        )
        history_coverage["position_observations"] = {
            ticker: {
                **_core._position_provenance(start_detail, ticker),
                "return_observations": int(count),
                "limited_history": _core.position_limited_history(
                    int(count),
                    bool(per_ticker.get(ticker, {}).get("limited_history", False)),
                ),
            }
            for ticker, count in return_observations.items()
        }
        # This block measures a PRICE frame, so it declares the unit of every
        # per-ticker count and publishes the terms that relate the two frames
        # `masked_days` and `return_observations` are drawn from.
        history_coverage["per_ticker_count_units"] = dict(_core.PRICE_FRAME_COUNT_UNITS)
        history_coverage["per_ticker_count_reconciliation"] = (
            _core._price_frame_count_reconciliation(per_ticker, return_observations)
        )

        # Benchmark returns for the factor leg (best-effort: without them the
        # engine excludes + renormalizes instead of scoring a silent R²=0).
        benchmark_returns = None
        try:
            benchmark_returns = await benchmark_service.get_returns(start=start, end=end)
        except Exception:
            _core.logger.warning("Benchmark data unavailable")

        # Calculate risk score using analytics engine
        risk_weights = {
            ticker: float(weight)
            for ticker, weight in weights.items()
            if ticker in usable_tickers
        }
        risk_weight_total = sum(risk_weights.values())
        if risk_weight_total > 0:
            risk_weights = {
                ticker: weight / risk_weight_total
                for ticker, weight in risk_weights.items()
            }
        risk_result = await analytics_engine.risk_scoring(price_data, risk_weights, benchmark_data=benchmark_returns)
        # The score is driven by the aggregated portfolio return series, so its
        # sample is that series' length - published next to the per-position
        # counts so neither can be read as the other.
        portfolio_observations = int(
            _core.aggregate_active_returns(
                risk_returns.loc[:, [t for t in usable_tickers if t in risk_returns.columns]],
                risk_weights,
            ).notna().sum()
        )
        history_coverage["portfolio_return_observations"] = portfolio_observations
        history_coverage["covered_days"] = portfolio_observations
        history_coverage["covered_days_scope"] = "portfolio_return_observations"
        history_coverage["annualized"] = _core.annualizable(portfolio_observations)
        if not isinstance(risk_result, Mapping) or risk_result.get("overall_score") is None:
            return {
                "overall_score": None,
                "risk_level": None,
                **_core.RISK_SCORE_CHANGE_UNAVAILABLE,
                "components": {},
                "alerts": ["Insufficient data for comprehensive risk analysis"],
                "universe_coverage": _core._universe_coverage(
                    requested_tickers, usable_tickers, active=_core._active_weight_tickers(weights)
                ),
                "data_status": "partial" if usable_tickers else "unavailable",
                "error": "Risk score unavailable for the measured return sample",
            }
        risk_result["history_coverage"] = history_coverage
        # D-06: the factor leg's window, sample and basis travel WITH the fit
        # statistic they explain. The engine's alert
        # ("High unexplained risk (low R-squared: ...)") is driven by this
        # number, so a reader has to be able to see it is a 39-observation
        # holding-window fit and not the 174-observation full-history fit
        # `factor_exposure` publishes beside it.
        factor_leg = _core._factor_leg_evidence(
            price_data, benchmark_returns,
            r_squared=risk_result.get("factor_r_squared"),
        )
        risk_result["factor_model"] = factor_leg
        risk_result["model_window"] = factor_leg.get("model_window")
        risk_result["model_observation_count"] = factor_leg.get("model_observation_count")
        risk_result["model_observation_count_scope"] = factor_leg.get(
            "model_observation_count_scope"
        )
        coverage = _core._universe_coverage(
            requested_tickers, usable_tickers, active=_core._active_weight_tickers(weights)
        )
        limited_history = any(
            count < _core.MIN_ANNUALIZE_DAYS for count in return_observations.values()
        )
        risk_result["universe_coverage"] = coverage
        risk_result["data_status"] = _core._data_status(
            coverage,
            partial=limited_history or bool(risk_result.get("error")),
        )

        return risk_result
        
    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Risk score request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/summary")
async def get_analytics_summary(
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine),
    benchmark_service: BenchmarkService = Depends(get_benchmark_service),
) -> Dict:
    """
    Get analytics summary for dashboard
    """
    try:
        # Actual DB positions
        weights = await _core._load_portfolio_allocation(db)
        requested_tickers = await _core._load_portfolio_tickers(db)
        if not weights:
            return {
                "portfolio_value": 0.0,
                "portfolio_value_currency": "INR",
                "currency": "INR",
                "base_currency": "INR",
                "currency_provenance": {
                    "base_currency": "INR",
                    "aggregation": "empty",
                    "source_currencies": [],
                    "pairs": {},
                },
                "total_positions": 0,
                "realized_volatility": None,
                "forecast_volatility": None,
                "sharpe_ratio": None,
                "max_drawdown": None,
                "risk_score": None,
                "risk_level": None,
                "liquidity_score": None,
                "concentration_score": None,
                "last_updated": _core.datetime.now(timezone.utc).isoformat(),
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No portfolio positions found for summary"
            }
        
        # Fetch price data for summary concurrently
        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=252)).strftime('%Y-%m-%d')  # 1 year
        
        calculation_tickers = _core._active_weight_tickers(weights)
        price_data_dict = await _core._fetch_price_series_dict(data_service, calculation_tickers, start, end)
        
        # Compute real portfolio value from DB positions
        pos_result = await db.execute(select(PortfolioPosition))
        positions_list = pos_result.scalars().all()
        converted_values, currency_provenance = await _core._convert_analytics_positions(
            positions_list, target_currency="INR"
        )
        portfolio_value = sum(converted_values.values())
        if not math.isfinite(float(portfolio_value)) or portfolio_value <= 0:
            return {
                "portfolio_value": 0.0,
                "portfolio_value_currency": "INR",
                "currency": "INR",
                "base_currency": "INR",
                "currency_provenance": currency_provenance,
                "total_positions": len(weights),
                "realized_volatility": None,
                "instrument_volatility": None,
                "forecast_volatility": None,
                "sharpe_ratio": None,
                "max_drawdown": None,
                "risk_score": None,
                "risk_level": None,
                "liquidity_score": None,
                "concentration_score": None,
                "last_updated": _core.datetime.now(timezone.utc).isoformat(),
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No positive portfolio market value available for summary",
            }
        
        if not price_data_dict:
            return {
                "portfolio_value": round(portfolio_value, 2),
                "portfolio_value_currency": "INR",
                "currency": "INR",
                "base_currency": "INR",
                "currency_provenance": currency_provenance,
                "total_positions": len(weights),
                "realized_volatility": None,
                "forecast_volatility": None,
                "sharpe_ratio": None,
                "max_drawdown": None,
                "risk_score": None,
                "risk_level": None,
                "liquidity_score": None,
                "concentration_score": None,
                "last_updated": _core.datetime.now(timezone.utc).isoformat(),
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No price data available for summary"
            }
        
        # Combine price data, restricted to actual holding history. The
        # unmasked dict is kept for instrument (asset) volatility below.
        holdings = await _core.resolve_holdings(db, calculation_tickers)
        unmasked_dict = price_data_dict
        price_data_dict, effectives, start_detail = _core.holding_window_detail(price_data_dict, holdings)
        price_data = pd.DataFrame(price_data_dict)
        if price_data.empty:
            return {
                "portfolio_value": round(portfolio_value, 2),
                "portfolio_value_currency": "INR",
                "currency": "INR",
                "base_currency": "INR",
                "currency_provenance": currency_provenance,
                "total_positions": len(weights),
                "realized_volatility": None,
                "instrument_volatility": None,
                "forecast_volatility": None,
                "sharpe_ratio": None,
                "max_drawdown": None,
                "risk_score": None,
                "risk_level": None,
                "liquidity_score": None,
                "concentration_score": None,
                "last_updated": _core.datetime.now(timezone.utc).isoformat(),
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "data_status": "unavailable",
                "error": "No usable price data within the holding window for summary",
            }
        covered_days = int(len(price_data))
        # Measured BEFORE the coverage call so the per-position gate can read
        # each ticker's own return observations; patching them on afterwards
        # (as this route used to) left `limited_history` on the feed's generic
        # declaration instead of the position's own sample.
        return_frame = price_data.pct_change(fill_method=None).iloc[1:]
        return_observations = {
            ticker: int(return_frame[ticker].notna().sum())
            for ticker in requested_tickers
            if ticker in return_frame.columns
        }
        per_ticker = {
            ticker: {
                "raw_days": int(len(unmasked_dict.get(ticker))) if ticker in unmasked_dict and unmasked_dict[ticker] is not None else 0,
                "masked_days": int(len(price_data_dict.get(ticker))) if ticker in price_data_dict and price_data_dict[ticker] is not None else 0,
                "return_observations": int(return_observations.get(ticker, 0)),
                "limited_history": bool(getattr(unmasked_dict.get(ticker), "attrs", {}).get("limited_history", False)),
                "coverage_reason": getattr(unmasked_dict.get(ticker), "attrs", {}).get("coverage_reason"),
            }
            for ticker in requested_tickers
        }
        # This section measures a PRICE frame, so it publishes the same
        # per-ticker count units and reconciliation the other holding-window
        # sections do. Calling `holding_coverage` directly left its per-ticker
        # counts in undeclared units — the same ambiguity D-02 fixed everywhere
        # else, because the summary had no owner in that wave.
        history_coverage = _core.publish_holding_coverage(
            detail=start_detail,
            per_ticker=per_ticker,
            requested_start=start,
            requested_end=end,
            covered_days=covered_days,
            evidence_window=_core.holding_evidence_window(end),
        )

        # Calculate portfolio metrics for summary
        metrics = await analytics_engine.calculate_portfolio_metrics(price_data, weights)
        # Report measured return coverage rather than the union length of the
        # price frame; missing/interior bars are not covered observations.
        covered_days = int(metrics.get("active_observations") or metrics.get("observations") or 0)
        history_coverage["covered_days"] = covered_days
        history_coverage["covered_days_scope"] = "portfolio_return_observations"
        history_coverage["portfolio_return_observations"] = covered_days
        history_coverage["annualized"] = covered_days >= _core.MIN_ANNUALIZE_DAYS
        concentration_result = await analytics_engine.concentration_analysis(weights)
        # Same best-effort benchmark leg as /risk-score so scores agree.
        benchmark_returns = None
        try:
            benchmark_returns = await benchmark_service.get_returns(start=start, end=end)
        except Exception:
            _core.logger.warning("Benchmark data unavailable")
        summary_return_counts = price_data.pct_change(fill_method=None).iloc[1:].notna().sum()
        summary_usable_tickers = [
            ticker for ticker in weights
            if ticker in summary_return_counts.index and int(summary_return_counts[ticker]) > 0
        ]
        summary_weights = {
            ticker: float(weights[ticker])
            for ticker in summary_usable_tickers
        }
        summary_weight_total = sum(summary_weights.values())
        if summary_weight_total > 0:
            summary_weights = {
                ticker: weight / summary_weight_total
                for ticker, weight in summary_weights.items()
            }
        risk_result = await analytics_engine.risk_scoring(price_data, summary_weights, benchmark_data=benchmark_returns)

        # Instrument volatility on the UNMASKED window (same asset-risk logic
        # as realized-risk): never N/A-gated by intersection length.
        full_iv_df = pd.DataFrame({
            t: s for t, s in unmasked_dict.items()
            if isinstance(s, pd.Series) and len(s) > 1
        })
        instrument_volatility = None
        instrument_volatility_days = int(len(full_iv_df)) if not full_iv_df.empty else 0
        if instrument_volatility_days >= 2:
            iv_metrics = await analytics_engine.calculate_portfolio_metrics(full_iv_df, weights)
            iv_payload = {"instrument_volatility": iv_metrics.get("annual_volatility")}
            apply_annualization_gate(iv_payload, ["instrument_volatility"], instrument_volatility_days)
            instrument_volatility = iv_payload["instrument_volatility"]

        # Generate summary (annualized ratios suppressed on short history).
        # `return_observations` was measured before the coverage call above, so
        # the per-ticker gate below and the published per-ticker
        # `limited_history` flags read the same own-sample numbers.
        history_coverage["position_observations"] = {
            ticker: {
                **_core._position_provenance(start_detail, ticker),
                "return_observations": int(count),
                "limited_history": _core.position_limited_history(
                    int(count),
                    bool(per_ticker.get(ticker, {}).get("limited_history", False)),
                ),
            }
            for ticker, count in return_observations.items()
        }
        available_tickers = [
            ticker for ticker, count in return_observations.items() if count >= 2
        ]
        limited_history = any(
            _core.position_limited_history(count, False)
            for count in return_observations.values()
        )
        coverage = _core._universe_coverage(
            requested_tickers, available_tickers, active=_core._active_weight_tickers(weights)
        )
        summary_status = _core._data_status(
            coverage,
            partial=limited_history
            or bool(risk_result.get("error"))
            or risk_result.get("overall_score") is None,
        )
        summary = {
            "portfolio_value": round(portfolio_value, 2),
            "portfolio_value_currency": "INR",
            "currency": "INR",
            "base_currency": "INR",
            "currency_provenance": currency_provenance,
            "total_positions": len(weights),
            "realized_volatility": metrics.get("annual_volatility"),
            "instrument_volatility": instrument_volatility,
            "instrument_volatility_days": instrument_volatility_days,
            "forecast_volatility": None,
            "sharpe_ratio": metrics.get("sharpe_ratio"),
            "max_drawdown": metrics.get("max_drawdown"),
            "risk_score": risk_result.get("overall_score"),
            "risk_level": risk_result.get("risk_level"),
            "liquidity_score": None,
            "concentration_score": (
                concentration_result.get("herfindahl_index") * 100
                if concentration_result.get("herfindahl_index") is not None else None
            ),
            "last_updated": _core.datetime.now(timezone.utc).isoformat(),
            "latest_observation_date": _core._latest_observation_date(price_data),
            "as_of_semantics": "eod_close_series",
            "portfolio_return_observations": covered_days,
            "instrument_risk": {
                "basis": _core.FULL_HISTORY_BASIS,
                "observations": instrument_volatility_days,
                "window": {
                    "start": _core._observation_bounds(full_iv_df)[0],
                    "end": _core._observation_bounds(full_iv_df)[1],
                    "days": instrument_volatility_days,
                },
                "holding_context_note": _core.FULL_HISTORY_RELATION,
            },
            "history_coverage": history_coverage,
            "universe_coverage": coverage,
            "data_status": summary_status,
            "methodology": "Real-time portfolio analytics summary with multi-factor risk assessment"
        }
        apply_annualization_gate(summary, ["realized_volatility", "sharpe_ratio"], covered_days)

        return summary
        
    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Analytics summary request failed")
        raise HTTPException(status_code=500, detail="Internal server error")

