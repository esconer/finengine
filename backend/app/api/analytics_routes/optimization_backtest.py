"""Portfolio optimization, walk-forward backtesting, and marginal trade impact sub-router."""

import math
from datetime import timedelta
from typing import Any, Dict, List, Optional

import numpy as np
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    AnalyticsEngine,
    BacktestRequest,
    DataService,
    MarginalTradeImpactRequest,
    MarginalTradeImpactResponse,
    OptimizeRequest,
    ProviderError,
    get_analytics_engine,
    get_data_service,
    get_db_session,
)

router = APIRouter()


@router.post("/optimize/run")
async def run_optimization(
    body: OptimizeRequest = Body(default_factory=OptimizeRequest),
    tickers: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict:
    """
    Optimize allocations across the user's universe (default: current holdings).

    Strategies: hrp | min_vol | max_sharpe | min_cvar
    (numpy/cvxpy implementations - see services/optimization_service.py header
    for why riskfolio/pypfopt are bypassed on this dependency stack).

    The solved target is reported next to the shared weight-normalization block,
    the risk-free rate actually used, and the history window that was measured,
    so a reader can check that the weights are fundable from the book's own cash
    and that the Sharpe numerator is the one they think it is.
    """
    try:
        request = _core._coerce_request(OptimizeRequest, body)
        effective_strategy = request.method or request.strategy
        if effective_strategy not in _core._OPTIMIZATION_STRATEGIES:
            raise HTTPException(status_code=400, detail=f"Invalid optimization strategy: {effective_strategy}")
        strategy = effective_strategy
        rf = request.risk_free_rate
        views = request.views
        relative_views = request.relative_views

        requested = request.tickers or tickers
        requested_csv = ",".join(requested) if isinstance(requested, list) else _core._parse_tickers(requested)
        try:
            ticker_list, current_weights = await _core.resolve_allocation(requested_csv, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        if len(ticker_list) == 1:
            single_t = ticker_list[0]
            end = _core.datetime.now().strftime("%Y-%m-%d")
            start = (_core.datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
            prices = (await _core._fetch_price_series_dict(data_service, [single_t], start, end)).get(single_t)
            ann_ret = ann_vol = sharpe = None
            measured_returns = None
            if prices is not None and len(prices) > 1:
                rets = prices.replace([np.inf, -np.inf], np.nan).pct_change(fill_method=None).dropna()
                measured_returns = rets
                if len(rets) > 0:
                    raw_ret = float(rets.mean() * 252)
                    ann_ret = raw_ret if math.isfinite(raw_ret) else None
                    raw_vol = float(rets.std(ddof=1) * np.sqrt(252)) if len(rets) > 1 else None
                    ann_vol = raw_vol if (raw_vol is not None and math.isfinite(raw_vol)) else None
                    if ann_ret is not None and ann_vol and ann_vol > 0:
                        raw_sharpe = float((ann_ret - rf) / ann_vol)
                        sharpe = raw_sharpe if math.isfinite(raw_sharpe) else None
            single_usable = prices is not None and len(prices) > 1 and len(rets) >= _core.MIN_ANNUALIZE_DAYS
            coverage = _core._universe_coverage(ticker_list, [single_t] if single_usable else [])
            if single_usable:
                single_status = "available"
                single_error = None
            else:
                ann_ret = ann_vol = sharpe = None
                single_status = "unavailable" if coverage["status"] == "unavailable" else "partial"
                single_error = "Insufficient return history for optimization"
            return {
                "strategy": strategy,
                "weights": {single_t: 1.0},
                "expected_annual_return": ann_ret,
                "expected_annual_volatility": ann_vol,
                "expected_sharpe": sharpe,
                # SI-5: a single-holding record's triple is a one-asset sample
                # mean and standard deviation, so the block is built when one
                # exists and declared absent - never omitted - when it does not.
                "estimate_uncertainty": (
                    await _core._run_cpu(
                        _core.optimizer_estimate_uncertainty,
                        measured_returns.to_frame("A"),
                        np.array([1.0]),
                        {
                            "expected_annual_return": ann_ret,
                            "expected_annual_volatility": ann_vol,
                            "expected_sharpe": sharpe,
                        },
                        rf,
                        scope=(
                            "optimizer single-holding moment triple: one leg at "
                            "weight 1.0, moments are the sample mean and sample "
                            "standard deviation of that leg's own returns"
                        ),
                    )
                    if single_usable and measured_returns is not None
                    else _core.no_estimate_uncertainty(
                        _core.optimizer_no_sample_reason(
                            "this single-holding record has no usable return "
                            f"history ({len(rets) if prices is not None and len(prices) > 1 else 0} "
                            f"return rows, below the {_core.MIN_ANNUALIZE_DAYS} required "
                            "to annualize)"
                        )
                    )
                ),
                "solver": "single-holding",
                "universe": ticker_list,
                "current_weights": {single_t: 1.0},
                "trades_required": {},
                "universe_coverage": coverage,
                "data_status": single_status,
                # The same rule the rebalance workflow enforces, applied to the
                # published target, plus the rate and window behind the numbers.
                "weight_normalization": _core._weight_normalization_block({single_t: 1.0}),
                "risk_free_rate": rf,
                "latest_observation_date": _core._latest_observation_date(prices),
                "as_of_semantics": "eod_close_series",
                "history_window": _core._history_window(
                    start, end, measured_returns, price_frame=prices
                ),
                "error": single_error,
                "disclaimer": "Single holding portfolio: weight is 100.00%.",
            }

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
        returns_df, _, _ = await _core._build_wide_returns(ticker_list, current_weights, start, end, data_service)
        # Optimizers require a finite common sample.  Dropping incomplete
        # observations is explicit; never impute a pre-listing return.
        returns_df = returns_df.dropna(how="any")
        if returns_df.empty or len(returns_df) < _core.MIN_ANNUALIZE_DAYS:
            coverage = _core._universe_coverage(ticker_list, [])
            return {
                "strategy": strategy,
                "weights": {},
                "expected_annual_return": None,
                "expected_annual_volatility": None,
                "expected_sharpe": None,
                # SI-5: no sample means no mu/cov, so every moment is null and
                # says so rather than leaving the interval question open.
                "estimate_uncertainty": _core.no_estimate_uncertainty(
                    _core.optimizer_no_sample_reason(
                        f"the common return frame holds {len(returns_df)} rows, "
                        f"below the {_core.MIN_ANNUALIZE_DAYS} this route requires"
                    )
                ),
                "solver": None,
                "universe": ticker_list,
                "calculation_universe": [],
                "current_weights": {t: round(float(current_weights.get(t, 0.0)), _core.TRADE_WEIGHT_DECIMALS) for t in ticker_list},
                "trades_required": {},
                "universe_coverage": coverage,
                "data_status": _core._data_status(coverage, unavailable=not coverage["covered_tickers"]),
                "data_unavailable_tickers": coverage["missing_tickers"],
                "weight_normalization": _core._weight_normalization_block({}),
                "risk_free_rate": rf,
                "latest_observation_date": _core._latest_observation_date(returns_df),
                "as_of_semantics": "portfolio_return_series_end",
                "history_window": _core._history_window(start, end, returns_df),
                "error": "Insufficient common return history for optimization",
            }

        result = await _core._run_cpu(
            _core.optimize,
            returns_df,
            strategy=strategy,
            risk_free_rate=rf,
            views=views,
            relative_views=relative_views,
            # The incumbent book, scored on the SAME mu, cov, order, sample and
            # risk-free rate the recommendation is built from. Without this the
            # payload cannot answer the only question a reader has -- is this
            # better than what I already hold? -- because the recommended Sharpe
            # and the portfolio's own Sharpe were never on a common basis.
            current_weights=current_weights,
            cov_estimator=request.cov_estimator,
            view_confidences=request.view_confidences,
        )

        recommended = result["weights"]
        calculation_universe = list(returns_df.columns)
        coverage = _core._universe_coverage(
            ticker_list, calculation_universe, active=_core._active_weight_tickers(current_weights)
        )
        missing_tickers = set(coverage["missing_tickers"])
        reported_recommended = {
            ticker: float(recommended.get(ticker, 0.0))
            for ticker in calculation_universe
        }
        published_current = {
            t: round(float(current_weights.get(t, 0.0)), _core.TRADE_WEIGHT_DECIMALS)
            for t in calculation_universe
        }
        trades = {}
        for t in calculation_universe:
            cur = float(current_weights.get(t, 0.0))
            rec = reported_recommended[t]
            if abs(rec - cur) > 1e-6:
                # The delta is the difference of the two legs this record
                # PUBLISHES, not of the unrounded weights behind them: a trade
                # list exists to be executed and audited, so
                # `recommended_weight - current_weight == weight_delta` has to
                # hold in the numbers a reader can see. Deriving the delta from
                # the unrounded legs and then rounding it left 2 of 14 records
                # off by 1e-4 in exactly the fields an auditor adds up.
                trades[t] = {
                    "current_weight": published_current[t],
                    "recommended_weight": round(rec, _core.TRADE_WEIGHT_DECIMALS),
                    "weight_delta": round(
                        round(rec, _core.TRADE_WEIGHT_DECIMALS) - published_current[t],
                        _core.TRADE_WEIGHT_DECIMALS,
                    ),
                }
        recommended_sum = round(
            sum(round(value, _core.TRADE_WEIGHT_DECIMALS) for value in reported_recommended.values()),
            12,
        )
        current_sum = round(
            sum(published_current[t] for t in calculation_universe), 12
        )

        response = {
            **result,
            "weights": reported_recommended,
            "universe": ticker_list,
            "calculation_universe": calculation_universe,
            "current_weights": {
                t: round(float(current_weights.get(t, 0.0)), _core.TRADE_WEIGHT_DECIMALS)
                for t in ticker_list
            },
            "trades_required": dict(sorted(trades.items(), key=lambda kv: abs(kv[1]["weight_delta"]), reverse=True)),
            "trades_required_basis": {
                "weight_decimals": _core.TRADE_WEIGHT_DECIMALS,
                "weight_delta_rule": (
                    "weight_delta == round(recommended_weight - current_weight, 4) "
                    "over the PUBLISHED legs of the same record, so every trade "
                    "closes against the two weights printed beside it."
                ),
                "trade_count": len(trades),
                "current_weights_published_total": current_sum,
                "current_weights_rounding_residual": round(1.0 - current_sum, 12),
                "recommended_weights_published_total": recommended_sum,
                "recommended_weights_rounding_residual": round(1.0 - recommended_sum, 12),
                "totals_note": (
                    "Totals are sums of the published 4-decimal legs; the residual "
                    "is what that display rounding costs. They are a SECOND "
                    "rounding of the same vector as weight_normalization's "
                    "submitted_gross_exposure_measured, and the two differ by up to "
                    "n/2e4, so both are published rather than one standing in for "
                    "the other. The financing decision is made on the unrounded "
                    "figure and is published in weight_normalization."
                ),
            },
            "universe_coverage": coverage,
            "data_status": _core._data_status(
                coverage, partial=bool(missing_tickers) or bool(result.get("error"))
            ),
            "data_unavailable_tickers": sorted(missing_tickers),
            # The solved target is measured against the same rule the rebalance
            # workflow enforces, so a reader can tell a normal rebalance from a
            # target the book cannot fund. The published weights are the
            # solver's answer and are never rewritten by the check.
            "weight_normalization": _core._weight_normalization_block(reported_recommended),
            "risk_free_rate": rf,
            "latest_observation_date": _core._latest_observation_date(returns_df),
            "as_of_semantics": "portfolio_return_series_end",
            "history_window": _core._history_window(start, end, returns_df),
            "disclaimer": "Educational optimization output; not investment advice.",
        }
        if missing_tickers:
            # Target weights are solved over the delivered universe only; the
            # dropped active leg means the allocation basis is not the full book.
            response["weight_basis"] = _core.ACTIVE_WEIGHT_BASIS
        return response
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Optimization request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/backtest")
async def run_backtest(
    body: BacktestRequest = Body(default_factory=BacktestRequest),
    tickers: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict[str, Any]:
    """
    Run walk-forward out-of-sample backtest with rolling rebalances and transaction friction.
    """
    try:
        request = _core._coerce_request(BacktestRequest, body)
        if request.strategy not in _core._BACKTEST_STRATEGIES:
            raise HTTPException(status_code=400, detail="Invalid backtest strategy")
        strategy = request.strategy
        rebalance_freq = request.rebalance_freq_days
        lookback = request.lookback_days
        cost_bps = request.transaction_cost_bps
        rf = request.risk_free_rate

        requested = request.tickers or tickers
        requested_csv = ",".join(requested) if isinstance(requested, list) else _core._parse_tickers(requested)
        try:
            ticker_list, current_weights = await _core.resolve_allocation(requested_csv, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        # Fetch 3 years (1100 days) for deep walk-forward history
        total_history_days = min(
            _core._MAX_HISTORY_DAYS,
            max(lookback + rebalance_freq + 60, request.history_days),
        )
        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=total_history_days)).strftime("%Y-%m-%d")
        returns_df, _, _ = await _core._build_wide_returns(ticker_list, current_weights, start, end, data_service)
        returns_df = returns_df.dropna(how="any")
        if returns_df.empty or len(returns_df) < _core.MIN_ANNUALIZE_DAYS:
            raise HTTPException(status_code=422, detail="Insufficient common return history for backtest")

        res = await _core._run_cpu(
            _core.run_walk_forward_backtest,
            returns=returns_df,
            strategy=strategy,
            rebalance_freq_days=rebalance_freq,
            lookback_days=lookback,
            transaction_cost_bps=cost_bps,
            risk_free_rate=rf,
            pit_constituents=request.pit_constituents,
            filing_lag_days=request.filing_lag_days,
        )

        response: Dict[str, Any] = {
            **res,
            "universe": ticker_list,
            "history_days_analyzed": len(returns_df),
        }
        if "pit_integrity" in res:
            response["pit_integrity"] = res["pit_integrity"]
        return response
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Backtest request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/marginal-trade-impact",
    response_model=MarginalTradeImpactResponse,
)
async def post_marginal_trade_impact(
    request: MarginalTradeImpactRequest,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine),
) -> Dict[str, Any]:
    """What a PROPOSED change does to the portfolio's concentration and risk.

    Publishes before, after and DELTA for the concentration indices and for
    annualised volatility, VaR, CVaR and Sharpe. Every figure carries an
    explicit state; an unmeasurable one is `null` plus a reason and is never a
    zero, and the risk half refuses outright when the shared sample is too
    short to support a delta.

    The proposed book is arithmetic on the caller's own persisted weights. It
    is not persisted: a hypothetical position is not a holding, and an
    `added_on` written for one would move the effective start of every real
    holding through `effective_start`'s intersection semantics.
    """
    legs = {leg.ticker: float(leg.target_weight) for leg in request.legs}
    proposed_tickers = sorted(legs)
    funding = request.funding

    def _refusal(reason: str, current: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        # `current_weights` is a MEASUREMENT of the persisted book, not part of
        # the proposal, so it is published even on a refusal: a reader told
        # "your proposal names every holding" needs to see which holdings.
        return {
            "proposal_provenance": _core.MARGINAL_PROPOSAL_PROVENANCE,
            "funding_rule": _core.MARGINAL_FUNDING_RULE[funding],
            "current_weights": dict(sorted((current or {}).items())),
            "proposed_weights": {},
            "cash_weight": None,
            "funding_residual": None,
            "concentration": {
                "state": _core.MARGINAL_STATE_NOT_ATTEMPTED,
                "reason": reason,
                "metrics": {},
                "by_leg": {},
                "before": {},
                "after": {},
                "proposed_tickers": proposed_tickers,
                "weight_provenance_vocabulary": _core.MARGINAL_WEIGHT_PROVENANCE_VOCABULARY,
                "basis": (
                    "concentration_analysis(weights) needs only a weights dict, "
                    "but with no current book there is no before-state and no "
                    "delta could be stated."
                ),
            },
            "risk": {
                "state": _core.MARGINAL_STATE_NOT_ATTEMPTED,
                "reason": reason,
                "shared_sessions": None,
                "minimum_shared_sessions_required": _core.MARGINAL_MIN_SHARED_SESSIONS,
                "metrics": {},
                "per_ticker_return_observations": {},
                "thresholds": _core.MARGINAL_THRESHOLDS,
            },
            "disclosure": {
                "proposal_provenance": _core.MARGINAL_PROPOSAL_PROVENANCE,
                "persisted": False,
                "weight_provenance_vocabulary": _core.MARGINAL_WEIGHT_PROVENANCE_VOCABULARY,
                "thresholds": _core.MARGINAL_THRESHOLDS,
                "states": (
                    _core.MARGINAL_STATE_MEASURED,
                    _core.MARGINAL_STATE_UNMEASURABLE,
                    _core.MARGINAL_STATE_NOT_ATTEMPTED,
                ),
                "minimum_shared_sessions_required": _core.MARGINAL_MIN_SHARED_SESSIONS,
                "resolved_from": (
                    "the persisted book via _load_portfolio_allocation"
                ),
                "resolved_via_resolve_allocation": False,
            },
            "universe_coverage": _core._universe_coverage([], []),
            "data_status": _core.DATA_STATUS_UNAVAILABLE,
            "error": reason,
        }

    # The user's OWN weights. `resolve_allocation` is deliberately not used: it
    # assigns 1/N to any ticker absent from the positions table, which would
    # turn "buy X at 5%" into a different portfolio rather than a perturbation
    # of this one.
    try:
        raw_weights = await _core._load_portfolio_allocation(db)
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    current = {
        str(ticker).upper(): float(weight)
        for ticker, weight in (raw_weights or {}).items()
        if math.isfinite(float(weight)) and float(weight) > 0.0
    }
    if not current:
        return _refusal(
            "No portfolio positions found: a marginal impact is a difference "
            "between the book as it is and the book as proposed, and there is "
            "no book to differ from"
        )

    proposed, cash_weight, funding_refusal = _core._marginal_apply_funding(
        current, legs, funding,
    )
    if funding_refusal:
        return _refusal(funding_refusal, current)

    proposed_tickers_all = sorted(set(current) | set(proposed))
    coverage = _core._universe_coverage(
        proposed_tickers_all, proposed_tickers_all,
        active=_core._active_weight_tickers(proposed),
    )

    concentration_before = await analytics_engine.concentration_analysis(current)
    concentration_after = await analytics_engine.concentration_analysis(proposed)
    concentration = _core._marginal_concentration_block(
        concentration_before, concentration_after,
        proposed_tickers=proposed_tickers,
    )

    # Anchored to the clock, never to a fixture date: the window is a request
    # and the delivered frame is the evidence that answers it.
    end = _core.datetime.now().strftime("%Y-%m-%d")
    start = (
        _core.datetime.now() - timedelta(days=int(request.history_days))
    ).strftime("%Y-%m-%d")
    risk = await _core._marginal_risk_block(
        current, proposed, proposed_tickers_all,
        start=start, end=end,
        data_service=data_service, analytics_engine=analytics_engine,
    )

    weights_block = _core._marginal_weights_block(
        current, proposed,
        funding=funding,
        cash_weight=cash_weight,
        proposed_tickers=proposed_tickers,
    )

    status = (
        _core._data_status(coverage)
        if risk["state"] == _core.MARGINAL_STATE_MEASURED
        else _core.DATA_STATUS_PARTIAL
    )

    return {
        "proposal_provenance": _core.MARGINAL_PROPOSAL_PROVENANCE,
        "funding_rule": _core.MARGINAL_FUNDING_RULE[funding],
        "current_weights": weights_block["current_weights"],
        "proposed_weights": weights_block["proposed_weights"],
        "cash_weight": weights_block["cash_weight"],
        "funding_residual": weights_block["funding_residual"],
        "concentration": concentration,
        "risk": risk,
        "disclosure": {
            "proposal_provenance": _core.MARGINAL_PROPOSAL_PROVENANCE,
            "persisted": False,
            "persistence_note": (
                "no PortfolioPosition row is created, updated or deleted by this "
                "route, and no `added_on` is written for a proposed leg. A "
                "hypothetical is not a holding: an `added_on` would enter "
                "`effective_start`'s intersection and mask every real holding "
                "to a window that never existed."
            ),
            "funding_rule": _core.MARGINAL_FUNDING_RULE[funding],
            "weight_derivation": weights_block,
            "weight_provenance_vocabulary": _core.MARGINAL_WEIGHT_PROVENANCE_VOCABULARY,
            "thresholds": _core.MARGINAL_THRESHOLDS,
            "states": (
                _core.MARGINAL_STATE_MEASURED,
                _core.MARGINAL_STATE_UNMEASURABLE,
                _core.MARGINAL_STATE_NOT_ATTEMPTED,
            ),
            "minimum_shared_sessions_required": _core.MARGINAL_MIN_SHARED_SESSIONS,
            "history_window": risk.get("history_window"),
            "resolved_from": (
                "the persisted book via _load_portfolio_allocation (market-value "
                "weights off PortfolioPosition)"
            ),
            "resolved_via_resolve_allocation": False,
        },
        "universe_coverage": coverage,
        "data_status": status,
        "error": None,
    }


class HrpFastRequest(BaseModel):
    """Request schema for Rust-accelerated Hierarchical Risk Parity optimization."""

    cov_matrix: List[List[float]] = Field(..., min_length=1, max_length=500)
    labels: List[str] = Field(..., min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_matrix_and_labels(self) -> "HrpFastRequest":
        n = len(self.labels)
        cleaned_labels: List[str] = []
        seen: set[str] = set()
        for raw_label in self.labels:
            label = str(raw_label).strip()
            if not label:
                raise ValueError("labels must contain non-empty strings")
            if label in seen:
                raise ValueError(f"Duplicate label '{label}' in labels")
            seen.add(label)
            cleaned_labels.append(label)
        self.labels = cleaned_labels

        if len(self.cov_matrix) != n:
            raise ValueError(
                f"cov_matrix must be square {n}x{n} matching labels length, got {len(self.cov_matrix)} rows"
            )
        clean_cov: List[List[float]] = []
        for row_idx, row in enumerate(self.cov_matrix):
            if len(row) != n:
                raise ValueError(
                    f"cov_matrix row {row_idx} length {len(row)} does not match labels length {n}"
                )
            clean_row: List[float] = []
            for col_idx, val in enumerate(row):
                if isinstance(val, bool):
                    raise ValueError("cov_matrix entries must be finite numbers, not booleans")
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(f"cov_matrix[{row_idx}][{col_idx}] must be finite")
                if row_idx == col_idx and fval < 0.0:
                    raise ValueError(f"cov_matrix diagonal [{row_idx}][{row_idx}] must be >= 0")
                clean_row.append(fval)
            clean_cov.append(clean_row)
        self.cov_matrix = clean_cov
        return self


@router.post("/optimize/hrp-fast")
async def run_hrp_fast(
    body: HrpFastRequest = Body(...),
) -> Dict[str, Any]:
    """Compute Rust-accelerated Hierarchical Risk Parity (HRP) weights summing to 1.0."""
    try:
        from app.services import optimization_service

        series = await _core._run_cpu(
            optimization_service.hrp_weights_fast,
            body.cov_matrix,
            body.labels,
        )
        raw_weights = {
            str(label): float(series.loc[label])
            for label in body.labels
        }
        if not raw_weights or any(
            not math.isfinite(w) or w < -1e-12 for w in raw_weights.values()
        ):
            raise HTTPException(
                status_code=422,
                detail="HRP solver produced non-finite or invalid weights for the supplied covariance matrix",
            )
        clipped = {label: max(0.0, w) for label, w in raw_weights.items()}
        total = sum(clipped.values())
        if not math.isfinite(total) or total <= 0.0:
            raise HTTPException(
                status_code=422,
                detail="HRP solver produced zero total weight",
            )
        normalized = {label: float(w / total) for label, w in clipped.items()}
        return {
            "weights": normalized,
            "labels": list(body.labels),
            "weight_sum": round(sum(normalized.values()), 12),
            "solver": "rust_hrp",
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        _core.logger.error("Fast HRP optimization request failed")
        raise HTTPException(status_code=500, detail="Internal server error")
