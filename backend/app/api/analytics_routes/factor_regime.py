"""Factor exposure, regime detection, Monte Carlo, correlation stability, and tail dependence sub-router."""

import copy
import math
import time
from datetime import timedelta
from typing import Any, Dict, List, Mapping, Optional

import pandas as pd
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import CORRELATION_NO_PAIR_UNIVERSE_AS_OF_SEMANTICS
from app.api.analytics import (
    AnalyticsEngine,
    BenchmarkService,
    CorrelationStabilityResponse,
    DataService,
    MonteCarloRequest,
    PortfolioPosition,
    ProviderError,
    get_analytics_engine,
    get_benchmark_service,
    get_data_service,
    get_db_session,
)

router = APIRouter()


@router.get("/factor-exposure")
async def get_factor_exposure(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers"),
    lookback_days: int = Query(default=252, ge=30, le=756, description="Lookback period in days"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    benchmark_service: BenchmarkService = Depends(get_benchmark_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """
    Get factor exposure analysis
    """
    try:
        # Resolve tickers & allocation via resolve_allocation
        try:
            ticker_list, allocation = await _core.resolve_allocation(tickers, db)
        except ValueError:
            return {
                "portfolio": {
                    "alpha": None,
                    "market": None
                },
                "positions": {},
                "r_squared": None,
                "adjusted_r_squared": None,
                # No book means no regression, so there is no benchmark leg to
                # describe. Published as an explicit null rather than omitted,
                # so a consumer reading this key cannot mistake a section that
                # declined to measure for one that forgot to say.
                "benchmark": None,
                "universe_coverage": _core._universe_coverage([], []),
                "data_status": "unavailable",
                "error": "No portfolio positions found"
            }
        
        calculation_tickers = _core._active_weight_tickers(allocation)
        if not calculation_tickers:
            return {
                "portfolio": {"alpha": None, "market": None},
                "positions": {},
                "r_squared": None,
                "adjusted_r_squared": None,
                "benchmark": None,
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No active portfolio weights available for factor analysis",
            }

        # Calculate date range
        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime('%Y-%m-%d')
        
        # Fetch price data for active weights only; the full persisted roster
        # remains the requested coverage universe.
        price_data_dict = await _core._fetch_price_series_dict(data_service, calculation_tickers, start, end)
        
        if not price_data_dict:
            return {
                "portfolio": {
                    "alpha": None,
                    "market": None
                },
                "positions": {},
                "r_squared": None,
                "adjusted_r_squared": None,
                "benchmark": None,
                "universe_coverage": _core._universe_coverage(ticker_list, []),
                "data_status": "unavailable",
                "error": "No price data available for factor analysis"
            }
        
        # Factor exposure is an instrument-characteristic question: beta and
        # R² describe how the ASSETS co-move with the market, independent of
        # when the user bought them (DSP-10). Regressing on the holding-window
        # mask left ~6 observations, which collapsed into the engine's
        # degenerate fallback (beta exactly 1.0, R² 0.0) rendered as
        # "Market-Like" for every position. Compute on full history; the
        # holding window stays disclosed via history_coverage.
        holdings = await _core.resolve_holdings(db, calculation_tickers)
        # The mask is measured only to describe the holding tenure; the model
        # below still runs on the unmasked frame. The window is resolved by the
        # canonical rule - the same `holding_provenance` read every other section
        # makes - and the masked leg is handed the canonical start with the buy
        # price withheld, so this section can no longer infer a different date
        # from its own price window. It then counts the window in the unit every
        # other section uses (aligned return rows), not in held price rows, which
        # is what made this the one section that reported a holding window one
        # row longer than its three siblings.
        provenance = await _core.holding_provenance(
            data_service, holdings, calculation_tickers, end=end,
        )
        holding_dict, _effectives, _local_detail = _core.holding_window_detail(
            price_data_dict, _core.canonical_holding_window_input(provenance["detail"])
        )
        price_data = pd.DataFrame(price_data_dict)
        factor_weights = {
            ticker: float(weight)
            for ticker, weight in allocation.items()
            if ticker in price_data.columns
        }
        factor_weight_total = sum(factor_weights.values())
        if factor_weight_total > 0:
            factor_weights = {
                ticker: weight / factor_weight_total
                for ticker, weight in factor_weights.items()
            }
        holding_frame = pd.DataFrame(holding_dict)
        holding_days, _holding_mask = _core.holding_window_observation_count(
            holding_frame if not holding_frame.empty else None,
            provenance["start"],
        )
        own_return_observations = _core._own_return_observations(price_data)
        per_ticker = {
            ticker: {
                "raw_days": int(len(series)) if series is not None else 0,
                "masked_days": int(len(holding_dict.get(ticker))) if ticker in holding_dict and holding_dict[ticker] is not None else 0,
                "return_observations": int(own_return_observations.get(ticker, 0)),
                "limited_history": bool(getattr(series, "attrs", {}).get("limited_history", False)),
                "coverage_reason": getattr(series, "attrs", {}).get("coverage_reason"),
            }
            for ticker, series in price_data_dict.items()
        }
        holding_context = _core.publish_holding_coverage(
            detail=provenance["detail"],
            per_ticker=per_ticker,
            requested_start=start,
            requested_end=end,
            covered_days=holding_days,
            evidence_window=provenance["evidence_window"],
            # XS-001: `port_ret` is the wide per-leg frame and keeps dates on
            # which some leg was unpriced, so `holding_days` counts a different
            # population from the 12 sections that publish a whole-book complete
            # count. Naming it accurately is what keeps 39 and 20 from reading
            # as a contradiction. The count itself is NOT changed - narrowing the
            # frame to make it match would discard the per-leg truth.
            covered_days_scope=_core.HOLDING_WIDE_FRAME_COVERED_DAYS_SCOPE,
        )
        # The held PRICE-row count is kept beside the canonical count so nothing
        # is lost: it is one larger, because the bar on the start date is the
        # first held price and has no held predecessor to produce a return.
        holding_context["holding_window_price_rows"] = (
            int(len(holding_frame)) if not holding_frame.empty else 0
        )
        holding_context["holding_window_price_rows_scope"] = "held_price_rows_incl_start_bar"
        # Model evidence lives in its own object: a full-history regression is
        # not truncated to the holding window, so it publishes its own window,
        # observation count, latest observation and annualization flag. The
        # FRAME the regression was handed is described by `full_history`; the
        # SAMPLE it actually fitted on is a subset of that frame and is only
        # knowable once the fit has run, so `history_coverage` is built below
        # the fit rather than above it. Building it above the fit is what made
        # `model_observation_count` a copy of the frame's 175 rows while the
        # regression used 101 - the comment here used to assert that the counts
        # "are the observations the model used", and they were not.
        model_returns = price_data.pct_change(fill_method=None).iloc[1:]
        full_history = _core._full_history_evidence(
            model_returns,
            requested_start=start,
            requested_end=end,
            declared_limited={
                ticker: bool(getattr(series, "attrs", {}).get("limited_history", False))
                for ticker, series in price_data_dict.items()
            },
            coverage_reasons={
                ticker: getattr(series, "attrs", {}).get("coverage_reason")
                for ticker, series in price_data_dict.items()
            },
        )

        # Fetch benchmark returns via BenchmarkService (^NSEI)
        benchmark_returns = None
        try:
            benchmark_returns = await benchmark_service.get_returns(start=start, end=end)
        except Exception:
            _core.logger.warning("Benchmark data unavailable")

        # Perform factor exposure analysis using analytics engine
        factor_result = await analytics_engine.factor_exposure_analysis(
            price_data, 
            benchmark_data=benchmark_returns,
            weights=factor_weights
        )

        # AFTER the fit, so the count is the fit's own sample rather than the
        # frame handed to it.
        history_coverage = _core._model_history_coverage(
            holding_context,
            full_history,
            model_sample=_core._factor_fit_sample(factor_result, full_history),
        )
        history_coverage["calculation_basis"] = _core.FULL_HISTORY_BASIS
        if benchmark_returns is not None:
            benchmark_series = benchmark_returns
            if isinstance(benchmark_series, pd.DataFrame):
                benchmark_series = benchmark_series.iloc[:, 0]
            if isinstance(benchmark_series, pd.Series):
                if benchmark_series.abs().gt(1.0).any():
                    benchmark_series = benchmark_series.pct_change(fill_method=None).dropna()
                history_coverage["benchmark_overlap_observations"] = int(
                    len(model_returns.index.intersection(benchmark_series.index))
                )

        # Collect warnings for assets with limited history. `data_points` is the
        # benchmark-overlap sample the regression actually used; the full
        # exchange-history return count is published beside it so a late-listed
        # leg reads as sparse rather than as a short book.
        warnings_list = [
            {
                "ticker": t,
                "data_points": p.get("data_points", 0),
                "return_observations": own_return_observations.get(t),
                "usable_observations": p.get("data_points", 0),
                "limited_history": _core.position_limited_history(
                    own_return_observations.get(t), bool(p.get("is_limited_history"))
                ),
                "message": (
                    f"{t} has {own_return_observations.get(t)} own return observations "
                    f"over the full exchange window, of which {p.get('data_points', 0)} "
                    "overlap the benchmark. Factor regression beta and alpha may be "
                    "constrained."
                ),
            }
            for t, p in factor_result.get("positions", {}).items()
            if p.get("is_limited_history")
        ]
        
        factor_positions = factor_result.get("positions", {}) or {}
        usable_positions = {
            ticker: position
            for ticker, position in factor_positions.items()
            if isinstance(position, Mapping)
            and int(position.get("data_points", 0) or 0) > 0
            and not position.get("error")
            and any(
                position.get(field) is not None
                for field in ("alpha", "beta", "market", "r_squared")
            )
        }
        coverage = _core._universe_coverage(
            ticker_list, usable_positions.keys(), active=calculation_tickers
        )
        limited_history = any(
            bool(position.get("is_limited_history"))
            for position in factor_positions.values()
            if isinstance(position, Mapping)
        )
        portfolio_factor = factor_result.get("portfolio", {})
        portfolio_factor_usable = isinstance(portfolio_factor, Mapping) and any(
            portfolio_factor.get(field) is not None
            for field in ("alpha", "market", "beta", "r_squared")
        )
        data_status = _core._data_status(
            coverage,
            partial=limited_history
            or not portfolio_factor_usable
            or bool(factor_result.get("error")),
        )
        return {
            "portfolio": factor_result.get("portfolio", {}),
            "positions": factor_result.get("positions", {}),
            # Which index every alpha and beta above was fitted against, and on
            # which price leg. Read off the leg the benchmark service stamped, so
            # the payload cannot name a basis the service did not serve.
            "benchmark": _core._benchmark_basis_block(benchmark_returns),
            "universe_coverage": coverage,
            "data_status": data_status,
            "warnings": warnings_list,
            # No fabrication default. `factor_exposure_analysis` publishes
            # BOTH keys on every exit path it can take - the fitted dict
            # (analytics_engine 6271/6272) and the three not-fitted dicts
            # (6279, 6294, 6301), plus `_empty_factor_exposure` (6357/6358)
            # which the empty-input and exception arms both return - so the
            # old `0.0` was unreachable. An unreachable default is still the
            # wrong shape: it is what a future edit that drops a key would
            # silently publish as a measured zero. Without one, a missing key
            # reads None ("not measured") and a measured zero stays 0.0.
            "r_squared": factor_result.get("r_squared"),
            "adjusted_r_squared": factor_result.get("adjusted_r_squared"),
            "data_range": {"start": start, "end": end},
            "latest_observation_date": _core._latest_observation_date(price_data),
            "model_window": full_history.get("window"),
            "full_history": full_history,
            "history_coverage": history_coverage,
            "lookback_days": lookback_days,
            "methodology": "Statistical factor model with market benchmark regression"
        }
        
    except HTTPException:
        raise
    except Exception:
        _core.logger.error("Factor exposure request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/regime")
async def get_regime(
    lookback_days: int = Query(default=1100, ge=300, le=3000),
    with_portfolio: bool = Query(default=True, description="Include conditional portfolio stats"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    benchmark: BenchmarkService = Depends(get_benchmark_service),
) -> Dict:
    """
    HMM market-regime classification (calm/volatile/crisis) over NIFTY returns,
    plus the portfolio's historical behavior inside the CURRENT regime.
    """
    try:
        port_ret: Optional[pd.Series] = None
        history_coverage: Optional[Dict[str, Any]] = None
        portfolio_tickers: List[str] = []
        calculation_tickers: List[str] = []
        if with_portfolio:
            try:
                portfolio_tickers, weights = await _core.resolve_allocation(None, db)
                calculation_tickers = _core._active_weight_tickers(weights)
                if calculation_tickers:
                    end = _core.datetime.now().strftime("%Y-%m-%d")
                    start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
                    holdings = await _core.resolve_holdings(db, calculation_tickers)
                    # The HMM window below is 1100 days wide; the holding window
                    # is a question about the PORTFOLIO, not about that model
                    # window. Its start therefore comes from the canonical rule
                    # (one evidence window for every section) and the model leg
                    # is masked to it, so a wider regime window can no longer
                    # resolve an earlier buy-price date than realized risk does
                    # for the same stored `added_on`.
                    provenance = await _core.holding_provenance(
                        data_service, holdings, calculation_tickers, end=end,
                    )
                    _, port_ret, leg_coverage = await _core._build_wide_returns(
                        calculation_tickers, weights, start, end, data_service,
                        holdings=_core.canonical_holding_window_input(provenance["detail"]),
                    )
                    covered_days, mask = _core.holding_window_observation_count(
                        port_ret,
                        provenance["start"],
                        measured_count=leg_coverage.get("covered_days"),
                        measured_start=leg_coverage.get("intersection_start"),
                    )
                    if mask is not None and leg_coverage.get("intersection_start") != provenance["start"]:
                        # Defensive: the leg was masked to a start this section
                        # no longer publishes, so its rows are re-cut here and
                        # the published count keeps describing the frame.
                        port_ret = port_ret[mask]
                    history_coverage = _core.publish_holding_coverage(
                        detail=provenance["detail"],
                        per_ticker=_core._coverage_per_ticker(leg_coverage),
                        requested_start=start,
                        requested_end=end,
                        covered_days=covered_days,
                        evidence_window=provenance["evidence_window"],
                    )
                    history_coverage["model_used_tickers"] = list(
                        leg_coverage.get("model_used_tickers") or []
                    )
            except (ValueError, HTTPException):
                _core.logger.debug("Regime portfolio leg unavailable")
                port_ret = None

        result = await _core.detect_regime(db, lookback_days=lookback_days, portfolio_returns=port_ret)
        result.update(_core._regime_percentage_residuals(result))
        result.update(_core._regime_stability_disclosure(result))
        if history_coverage is not None and "portfolio_in_current_regime" in result:
            # The conditional block measured the days the classifier assigned
            # to the CURRENT regime, so it gets a coverage object describing
            # that sample - not the holding window it was drawn from.
            result["portfolio_in_current_regime"]["history_coverage"] = (
                _core._conditional_regime_coverage(
                    result["portfolio_in_current_regime"], history_coverage
                )
            )
        if history_coverage is not None:
            # Top-level copy lets the UI distinguish "no overlap" from
            # "no positions / no price data" (both omit the regime block). It
            # is the holding-window POOL the conditional sample is drawn from.
            result.setdefault("history_coverage", history_coverage)
            result.setdefault("holding_context", history_coverage)
            result["universe_coverage"] = _core._universe_coverage(
                portfolio_tickers,
                history_coverage.get("model_used_tickers", []),
                active=calculation_tickers,
            )
            result["data_status"] = _core._data_status(
                result["universe_coverage"],
                partial=(0 if port_ret is None else len(port_ret)) < _core.MIN_ANNUALIZE_DAYS,
            )
        elif with_portfolio:
            result["universe_coverage"] = _core._universe_coverage(portfolio_tickers, [])
            result["portfolio_data_status"] = "unavailable"
            result["data_status"] = "unavailable"
        return result
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except ValueError:
        raise HTTPException(status_code=409, detail="Analytics request could not be completed")
    except HTTPException:
        raise
    except Exception:
        _core.logger.error("Regime request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/monte-carlo")
async def run_monte_carlo(
    body: MonteCarloRequest = Body(...),
    tickers: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict:
    """
    Goal-probability simulation over the user's portfolio return history.

    body: {
      target_value: float (required),
      horizon_years: int (required, 1-40),
      initial_value: float (optional; defaults to current DB market value),
      method: "gbm" | "student_t" | "bootstrap" (default gbm),
      num_paths: int (default 2000, cap 20000),
      seed: int (optional, for reproducibility)
    }
    """
    try:
        request = _core._coerce_request(MonteCarloRequest, body)
        if request.method not in _core._MONTE_CARLO_METHODS:
            raise HTTPException(status_code=400, detail="Invalid Monte Carlo method")
        target_value = request.target_value
        horizon_years = request.horizon_years
        initial_value = request.initial_value
        if initial_value is None:
            result = await db.execute(select(PortfolioPosition))
            positions = result.scalars().all()
            initial_value = sum(_core._native_position_value(p) for p in positions)
        if not math.isfinite(float(initial_value)) or initial_value <= 0:
            raise HTTPException(
                status_code=404,
                detail="Portfolio has no market value yet; pass initial_value explicitly",
            )

        requested = request.tickers or tickers
        requested_csv = ",".join(requested) if isinstance(requested, list) else _core._parse_tickers(requested)
        try:
            ticker_list, weights = await _core.resolve_allocation(requested_csv, db)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="No portfolio positions found") from exc

        position_rows = await db.execute(select(PortfolioPosition))
        all_positions = position_rows.scalars().all()
        if requested_csv:
            pos_by_ticker = {
                str(getattr(position, "ticker", "") or "").strip().upper(): position
                for position in all_positions
            }
            active_currencies = set()
            for ticker in ticker_list:
                norm_ticker = str(ticker).strip().upper()
                matched_pos = pos_by_ticker.get(norm_ticker)
                if matched_pos is not None:
                    active_currencies.add(_core._analytics_position_currency(matched_pos))
                else:
                    active_currencies.add(
                        "INR" if norm_ticker.endswith((".NS", ".BO")) else "USD"
                    )
        else:
            active_currencies = {
                _core._analytics_position_currency(position)
                for position in all_positions
                if _core._position_has_positive_value(position)
            }
        if len(active_currencies) > 1:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Mixed-currency Monte Carlo is unavailable until base-currency "
                    "total-return history is available"
                ),
            )

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
        _, port_ret, history_coverage = await _core._build_wide_returns(
            ticker_list, weights, start, end, data_service
        )
        if len(port_ret) < _core.MIN_ANNUALIZE_DAYS:
            raise HTTPException(
                status_code=422,
                detail="Insufficient common return history for Monte Carlo simulation",
            )

        result = await _core._run_cpu(
            _core.simulate_goal,
            portfolio_returns=port_ret,
            initial_value=initial_value,
            target_value=target_value,
            horizon_years=horizon_years,
            method=request.method,
            # The service owns the 100..20000 compatibility clamp; values above
            # the API's hard bound have already been rejected above.
            num_paths=min(max(int(request.num_paths), 100), 20000),
            seed=request.seed,
        )
        if isinstance(result, dict):
            coverage = _core._universe_coverage(
                ticker_list,
                history_coverage.get("model_used_tickers", []),
                active=_core._active_weight_tickers(weights),
            )
            result["universe_coverage"] = coverage
            # `active_currencies` is a single-element set here (mixed-currency
            # books were rejected above), so this is the unit the wealth levels
            # are denominated in. The returns are a ratio, so the FX level
            # cancels; the value unit and the return unit are published apart.
            result["currency"] = next(iter(active_currencies), None)
            result["returns_currency"] = next(iter(active_currencies), None)
            result["value_currency_basis"] = (
                "explicit_initial_value" if request.initial_value is not None else "db_native_market_value"
            )
            result["latest_observation_date"] = _core._latest_observation_date(port_ret)
            result["data_status"] = _core._data_status(
                coverage, partial=len(port_ret) < _core.MIN_ANNUALIZE_DAYS
            )
        return result
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Monte Carlo request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/correlation-stability", response_model=CorrelationStabilityResponse)
async def get_correlation_stability(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    lookback_days: int = Query(default=756, ge=60, le=2520, description="Historical lookback window in days"),
    window_days: int = Query(default=60, ge=10, le=252, description="Rolling pairwise correlation window size"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> CorrelationStabilityResponse:
    """
    Rolling 60-day average pairwise correlation monitor with 2-year 90th-percentile
    regime break alerts and diversification breakdown detection.
    """
    try:
        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        datetime = _core.datetime
        if len(ticker_list) < 2:
            coverage = _core._universe_coverage(ticker_list, [])
            # `as_of` is the REQUEST end, the same `datetime.now()` the fitted
            # branch below derives `end` from, so the DATE does not move. What
            # moves is the claim about what it means: this branch measured no
            # observation - the null correlation and empty series say so - so
            # the date now says so in words too, instead of leaving a reader to
            # assume a stamp this fresh came from a bar.
            return CorrelationStabilityResponse(
                as_of=datetime.now().strftime("%Y-%m-%d"),
                as_of_semantics=CORRELATION_NO_PAIR_UNIVERSE_AS_OF_SEMANTICS,
                current_avg_correlation=None,
                historical_threshold_90th=None,
                historical_threshold_75th=None,
                historical_median=None,
                is_regime_break=False,
                alert_level="NORMAL",
                message="Single holding portfolio: pairwise correlation is undefined.",
                series=[],
                requested_tickers=coverage["requested_tickers"],
                available_tickers=coverage["available_tickers"],
                missing_tickers=coverage["missing_tickers"],
                data_status="unavailable",
                universe_coverage=coverage,
            )

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

        try:
            returns_df, _, history_coverage = await _core._build_wide_returns(
                ticker_list, weights, start, end, data_service
            )
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        if len(returns_df.columns) < 2:
            raise HTTPException(
                status_code=400,
                detail="At least 2 assets with valid price history are required",
            )

        # The service REFUSES a book whose newest measurable date is short of
        # all C = N(N-1)/2 pairs, and it says exactly what is missing: the date,
        # the measured shortfall, the floor and the window. That message is the
        # only thing a caller learns about a floor that is otherwise invisible,
        # and this used to discard every character of it in favour of
        # "Invalid analytics request" - which is not a softer message but a
        # FALSE one. Nothing about the request was invalid; the service declined
        # to publish a number it could not compute.
        #
        # It is not a rare shape either: the floor is `min(window_days, 30)`
        # pairwise-complete observations per pair, so any book holding a name
        # listed within roughly the last 30 trading days fails it. One newly
        # added position was enough to answer a live book with a client-bug
        # message.
        #
        # Scoped to THIS call rather than to the route's blanket `except
        # ValueError` on purpose. `str(exc)` on an arbitrary ValueError is not
        # provably safe to return: this body also builds frames, intersects
        # indexes and copies response models, and a third-party ValueError from
        # pandas or numpy can carry a repr, a column name or a path. The five
        # messages reachable from here have all been read in
        # `services/correlation_service.py` - a date label, integer counts,
        # `min_periods`, `window_days`, nothing else - so this is the narrow
        # surface, and the blanket arm below keeps its generic text for
        # everything that is not the service declining to publish.
        try:
            result = await _core._run_cpu(
                _core.analyze_correlation_stability,
                returns_df=returns_df,
                window_days=window_days,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        coverage = _core._universe_coverage(
            ticker_list,
            history_coverage.get("model_used_tickers", returns_df.columns),
            active=_core._active_weight_tickers(weights),
        )
        return result.model_copy(
            update={
                "requested_tickers": coverage["requested_tickers"],
                "available_tickers": coverage["available_tickers"],
                "missing_tickers": coverage["missing_tickers"],
                "data_status": _core._data_status(
                    coverage, partial=len(returns_df) < _core.MIN_ANNUALIZE_DAYS
                ),
                "universe_coverage": coverage,
            }
        )
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Correlation stability request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/tail-dependence")
@router.get("/tails")
async def get_tail_risk_and_copula(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    lookback_days: int = Query(default=756, ge=60, le=2520, description="Lookback window in days"),
    confidence_level: float = Query(default=0.99, ge=0.90, le=0.999, description="Confidence level for EVT VaR"),
    threshold_quantile: float = Query(default=0.95, ge=0.80, le=0.98, description="POT threshold quantile"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict[str, Any]:
    """
    Extreme Value Theory (EVT) Peaks-Over-Threshold 99% VaR/Expected Shortfall
    and pairwise Student-t Copula lower-tail dependence crash comovement matrix.
    """
    try:
        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        cache_key = (
            _core._TAILS_RESPONSE_CONTRACT_VERSION,
            tuple(ticker_list), start, end, confidence_level,
            threshold_quantile, _core._normalised_weights_key(weights),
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
            matrix = TailRiskService.calculate_tail_dependence_matrix(wide_ret)
            return evt, matrix

        evt_stats, tail_copula_matrix = await _core._run_cpu(_calculate_tail_sync)

        matrix_tickers = list((tail_copula_matrix or {}).get("tickers", []))
        coverage = _core._universe_coverage(
            ticker_list, matrix_tickers, active=_core._active_weight_tickers(weights)
        )
        response = {
            **evt_stats,
            "tail_dependence_matrix": tail_copula_matrix,
            # Keep the legacy top-level list aligned with the matrix it describes.
            "tickers": matrix_tickers,
            "requested_tickers": ticker_list,
            "universe_coverage": coverage,
            "data_status": _core._data_status(coverage),
            "observations": len(port_ret),
            **_core._pot_threshold_disclosure(
                evt_stats, confidence_level=confidence_level,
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


class FastPairInput(BaseModel):
    """Single pair series input for Rust-accelerated OLS/ADF cointegration screening."""

    symbol_a: str = Field(..., min_length=1, max_length=64)
    symbol_b: str = Field(..., min_length=1, max_length=64)
    series_a: List[float] = Field(..., min_length=2, max_length=20000)
    series_b: List[float] = Field(..., min_length=2, max_length=20000)

    @model_validator(mode="after")
    def validate_pair(self) -> "FastPairInput":
        self.symbol_a = self.symbol_a.strip()
        self.symbol_b = self.symbol_b.strip()
        if not self.symbol_a or not self.symbol_b:
            raise ValueError("symbol_a and symbol_b must be non-empty")
        if len(self.series_a) != len(self.series_b):
            raise ValueError(
                f"series_a length ({len(self.series_a)}) must match series_b length ({len(self.series_b)})"
            )
        clean_a: List[float] = []
        for idx, val in enumerate(self.series_a):
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"series_a[{idx}] must be a finite number")
            clean_a.append(float(val))
        clean_b: List[float] = []
        for idx, val in enumerate(self.series_b):
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"series_b[{idx}] must be a finite number")
            clean_b.append(float(val))
        self.series_a = clean_a
        self.series_b = clean_b
        return self


class FastPairScreenRequest(BaseModel):
    """Batch request for Rust-accelerated OLS/ADF pair cointegration screening."""

    pairs: List[FastPairInput] = Field(..., min_length=1, max_length=500)


@router.post("/pairs/fast-screen")
async def screen_pairs_fast(
    body: FastPairScreenRequest = Body(...),
) -> Dict[str, Any]:
    """Batch-screen pairs with Rust-accelerated OLS spread & Dickey-Fuller t-statistic."""
    try:
        from app.services import cointegration_service

        def _screen_batch() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for pair in body.pairs:
                res = cointegration_service.compute_fast_cointegration_spread(
                    pair.series_a, pair.series_b
                )
                if res is None:
                    out.append(
                        {
                            "symbol_a": pair.symbol_a,
                            "symbol_b": pair.symbol_b,
                            "collinear_or_degenerate": True,
                            "alpha": None,
                            "beta": None,
                            "r_squared": None,
                            "adf_t_stat": None,
                            "residuals": [],
                            "observations": len(pair.series_a),
                        }
                    )
                    continue
                scalars = {
                    k: float(res[k])
                    for k in ("alpha", "beta", "r_squared", "adf_t_stat")
                }
                residuals = [float(r) for r in (res.get("residuals") or [])]
                if not all(math.isfinite(v) for v in scalars.values()) or not all(
                    math.isfinite(r) for r in residuals
                ):
                    out.append(
                        {
                            "symbol_a": pair.symbol_a,
                            "symbol_b": pair.symbol_b,
                            "collinear_or_degenerate": True,
                            "alpha": None,
                            "beta": None,
                            "r_squared": None,
                            "adf_t_stat": None,
                            "residuals": [],
                            "observations": len(pair.series_a),
                        }
                    )
                    continue
                out.append(
                    {
                        "symbol_a": pair.symbol_a,
                        "symbol_b": pair.symbol_b,
                        "collinear_or_degenerate": False,
                        **scalars,
                        "residuals": residuals,
                        "observations": len(pair.series_a),
                    }
                )
            return out

        results = await _core._run_cpu(_screen_batch)
        valid_count = sum(1 for item in results if not item["collinear_or_degenerate"])
        return {
            "results": results,
            "pair_count": len(results),
            "valid_count": valid_count,
            "degenerate_count": len(results) - valid_count,
            "engine": "rust_accel",
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        _core.logger.error("Fast pair screen request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


class GoalPlannerRequest(BaseModel):
    """Request payload for real (inflation-adjusted), post-LTCG goal planning simulation."""

    initial_corpus_inr: float = Field(default=0.0, ge=0.0)
    monthly_sip_inr: float = Field(default=25000.0, ge=0.0)
    annual_step_up_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    horizon_years: int = Field(default=15, ge=1, le=50)
    target_goal_today_inr: float = Field(default=10_000_000.0, gt=0.0)
    expected_annual_return_pct: float = Field(default=12.0, ge=-50.0, le=100.0)
    annual_volatility_pct: float = Field(default=15.0, ge=0.0, le=200.0)
    inflation_pct: Optional[float] = Field(default=None, ge=-20.0, le=100.0)
    apply_indian_ltcg_tax: bool = Field(default=True)
    ltcg_rate_pct: float = Field(default=12.5, ge=0.0, le=100.0)
    ltcg_annual_exemption_inr: float = Field(default=125_000.0, ge=0.0)
    n_simulations: int = Field(default=2000, ge=1, le=10000)
    seed: Optional[int] = Field(default=None)

    @model_validator(mode="after")
    def validate_finite_inputs(self) -> "GoalPlannerRequest":
        numeric_fields = (
            "initial_corpus_inr",
            "monthly_sip_inr",
            "annual_step_up_pct",
            "target_goal_today_inr",
            "expected_annual_return_pct",
            "annual_volatility_pct",
            "ltcg_rate_pct",
            "ltcg_annual_exemption_inr",
        )
        for field_name in numeric_fields:
            val = getattr(self, field_name)
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"{field_name} must be a finite number")
        if self.inflation_pct is not None and (
            isinstance(self.inflation_pct, bool)
            or not math.isfinite(float(self.inflation_pct))
        ):
            raise ValueError("inflation_pct must be a finite number")
        return self


@router.post("/goal-planner")
async def run_goal_planner(
    body: GoalPlannerRequest = Body(...),
) -> Dict[str, Any]:
    """Run an inflation-adjusted, post-LTCG Indian Monte Carlo goal-planning simulation."""
    try:
        from app.services import monte_carlo_service

        return await _core._run_cpu(
            monte_carlo_service.simulate_real_post_tax_goal,
            initial_corpus_inr=body.initial_corpus_inr,
            monthly_sip_inr=body.monthly_sip_inr,
            annual_step_up_pct=body.annual_step_up_pct,
            horizon_years=body.horizon_years,
            target_goal_today_inr=body.target_goal_today_inr,
            expected_annual_return_pct=body.expected_annual_return_pct,
            annual_volatility_pct=body.annual_volatility_pct,
            inflation_pct=body.inflation_pct,
            apply_indian_ltcg_tax=body.apply_indian_ltcg_tax,
            ltcg_rate_pct=body.ltcg_rate_pct,
            ltcg_annual_exemption_inr=body.ltcg_annual_exemption_inr,
            n_simulations=body.n_simulations,
            seed=body.seed,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        _core.logger.error("Goal planner request failed")
        raise HTTPException(status_code=500, detail="Internal server error")
