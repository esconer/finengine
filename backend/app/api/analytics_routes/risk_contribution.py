"""Euler portfolio risk contribution (volatility & CVaR tail attribution) sub-router."""

from datetime import timedelta
from typing import Dict, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    DataService,
    PortfolioPosition,
    ProviderError,
    get_data_service,
    get_db_session,
)

router = APIRouter()


@router.get("/risk-contribution")
async def get_risk_contribution(
    tickers: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> Dict:
    """
    Euler decomposition of portfolio risk per position.

    volatility model : RC_i = w_i * (Sigma w)_i / sigma_p   (exact, analytic)
    cvar model       : mean asset loss on the portfolio's worst-5% days,
                       scaled by weight and normalized to 100%.
    """
    try:
        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")

        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        holdings = await _core.resolve_holdings(db, ticker_list)
        # Euler risk contribution is an asset-risk question: the covariance of
        # the CURRENT book comes from full exchange history (DSP-10). Masking
        # to the ~6-day holding window degenerated contributions and N/A'd the
        # portfolio vol. Holding-period truncation stays disclosed, but only as
        # clearly ancillary context: the model evidence carries its own window,
        # observation count and annualization flag.
        try:
            returns_df, port_ret, _ = await _core._build_wide_returns(
                ticker_list, weights, start, end, data_service,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="Insufficient common return history for risk contribution",
            ) from exc
        # The holding window is the SAME question every section answers, so it
        # is resolved by the same rule rather than from the stored import dates
        # alone - the buy-price inference needs price evidence, and answering
        # with stored stamps instead is what moved this section's window start a
        # day away from every other section. The read is issued after the leg
        # above and asks for a strict sub-window of it, so the cache-first
        # DataService serves it from what that leg just loaded: no extra vendor
        # request, and no inferred date is ever dropped for want of a frame.
        provenance = await _core.holding_provenance(
            data_service, holdings, _core._active_weight_tickers(weights), end=end,
        )
        start_detail = provenance["detail"]
        holding_days, holding_mask = _core.holding_window_observation_count(
            returns_df, provenance["start"],
        )
        return_frame_counts = {
            ticker: int(returns_df[ticker].notna().sum())
            for ticker in returns_df.columns
        }
        holding_context = _core.publish_holding_coverage(
            detail=start_detail,
            per_ticker={
                ticker: {
                    "raw_days": count,
                    "masked_days": int(returns_df[ticker][holding_mask].notna().sum())
                    if holding_mask is not None else count,
                    "return_observations": count,
                    "holding_window_return_observations": int(
                        returns_df[ticker][holding_mask].notna().sum()
                    ) if holding_mask is not None else count,
                }
                for ticker, count in return_frame_counts.items()
            },
            requested_start=start,
            requested_end=end,
            covered_days=holding_days,
            evidence_window=provenance["evidence_window"],
            per_ticker_count_units=_core.RETURN_FRAME_COUNT_UNITS,
            covered_days_scope=_core.HOLDING_WIDE_FRAME_COVERED_DAYS_SCOPE,
        )
        for ticker, row in holding_context.get("tickers", {}).items():
            if not isinstance(row, dict):
                continue
            row.setdefault(
                "holding_window_return_observations", row.get("masked_days")
            )
        full_history = _core._full_history_evidence(
            returns_df,
            requested_start=start,
            requested_end=end,
        )
        history_coverage = _core._model_history_coverage(
            holding_context,
            full_history,
            model_sample={
                "count": full_history.get("observation_count"),
                "scope": _core.MODEL_SAMPLE_COVARIANCE_FRAME_SCOPE,
                "status": "covariance_frame",
                "status_reason": None,
                "note": _core.MODEL_SAMPLE_COVARIANCE_FRAME_NOTE,
            },
        )
        history_coverage["calculation_observations"] = int(len(port_ret))
        assets = list(returns_df.columns)
        missing_assets = [ticker for ticker in ticker_list if ticker not in set(assets)]
        w = np.array([weights.get(a, 0.0) for a in assets])
        volatility_excluded_assets = set(missing_assets)
        cvar_excluded_assets = set(missing_assets)
        vol_assets = []
        for asset, weight in zip(assets, w):
            observations = int(returns_df[asset].notna().sum()) if asset in returns_df else 0
            finite_weight = bool(np.isfinite(weight) and weight > 0.0)
            finite_variance = False
            if asset in returns_df and observations > 1:
                finite_variance = bool(
                    np.isfinite(returns_df[asset].std(ddof=1))
                    and returns_df[asset].std(ddof=1) > 0.0
                )
            if finite_weight and observations >= 2 and finite_variance:
                vol_assets.append(asset)
            else:
                volatility_excluded_assets.add(asset)
                cvar_excluded_assets.add(asset)

        while len(vol_assets) > 1:
            candidate_cov = returns_df[vol_assets].cov(min_periods=2) * 252
            candidate_values = candidate_cov.to_numpy(dtype=float)
            if np.isfinite(candidate_values).all():
                break
            invalid_counts = np.sum(~np.isfinite(candidate_values), axis=1)
            remove_index = int(np.argmax(invalid_counts))
            removed = vol_assets.pop(remove_index)
            volatility_excluded_assets.add(removed)
        if not vol_assets:
            cov = pd.DataFrame()
            vol_w = np.array([], dtype=float)
            sigma_p = 0.0
            vol_rc = {}
        else:
            cov = returns_df[vol_assets].cov(min_periods=2) * 252
            vol_w = np.array([float(weights.get(asset, 0.0)) for asset in vol_assets], dtype=float)
            vol_w = vol_w / vol_w.sum() if vol_w.sum() > 0 else vol_w
            cov_values = cov.to_numpy(dtype=float)
            sigma_p = float(np.sqrt(max(0.0, vol_w @ cov_values @ vol_w)))
            vol_rc = {}
            if sigma_p > 0 and np.isfinite(sigma_p):
                mrc = cov_values @ vol_w
                contrib = vol_w * mrc / sigma_p
                if np.isfinite(contrib).all() and float(contrib.sum()) != 0.0:
                    contrib = contrib / contrib.sum()
                    vol_rc = {asset: round(float(value), 6) for asset, value in zip(vol_assets, contrib)}
                else:
                    volatility_excluded_assets.update(vol_assets)
                    vol_assets = []
                    sigma_p = 0.0

        var_95 = float(np.percentile(port_ret, 5))
        tail = port_ret <= var_95
        cvar_rc = {}
        if tail.any():
            tail_dates = port_ret.index[tail]
            tail_returns = returns_df.reindex(tail_dates)
            weight_frame = pd.Series({a: float(w[i]) for i, a in enumerate(assets)})
            weight_frame = weight_frame.where(np.isfinite(weight_frame) & (weight_frame > 0.0), 0.0)
            active_weight = tail_returns.notna().mul(weight_frame, axis=1).sum(axis=1)
            valid_tail_dates = active_weight.index[active_weight > 0.0]
            tail_returns = tail_returns.loc[valid_tail_dates]
            active_weight = active_weight.loc[valid_tail_dates]
            comp = []
            comp_assets = []
            for a in assets:
                if a in cvar_excluded_assets:
                    continue
                contribution = tail_returns[a].mul(float(weight_frame[a])).div(active_weight)
                clean_contribution = contribution.replace([np.inf, -np.inf], np.nan)
                if clean_contribution.dropna().empty:
                    cvar_excluded_assets.add(a)
                    continue
                # Average over the common aligned tail-day mask (missing days have 0 active contribution)
                # so per-asset Euler CVaR contributions sum cleanly to portfolio_cvar_95_daily.
                comp_es = float(clean_contribution.fillna(0.0).mean())
                if np.isfinite(comp_es):
                    comp.append(comp_es)
                    comp_assets.append(a)
                else:
                    cvar_excluded_assets.add(a)
            net_tail_loss = -sum(comp)
            cvar_rc = (
                {a: round(float(-c) / net_tail_loss, 6) for a, c in zip(comp_assets, comp)}
                if net_tail_loss > 0 else {}
            )

        sector_rollup: Dict[str, Dict[str, float]] = {
            name: {} for name in _core.CONTRIBUTION_SECTOR_ROLLUP_NAMES
        }
        result = await db.execute(select(PortfolioPosition))
        sector_map = {p.ticker: (p.sector or "Unknown") for p in result.scalars().all()}
        if sector_map:
            for model_name, contribs in zip(
                _core.CONTRIBUTION_SECTOR_ROLLUP_NAMES, (vol_rc, cvar_rc)
            ):
                roll: Dict[str, float] = {}
                for a, c in contribs.items():
                    roll[sector_map.get(a, "Unknown")] = round(
                        roll.get(sector_map.get(a, "Unknown"), 0.0) + c, 6
                    )
                sector_rollup[model_name] = roll

        coverage = _core._universe_coverage(
            ticker_list, assets, active=_core._active_weight_tickers(weights)
        )
        excluded_union = sorted(set(volatility_excluded_assets) | set(cvar_excluded_assets))
        if excluded_union:
            excluded_set = set(excluded_union)
            effective_available = [
                ticker for ticker in coverage["available_tickers"]
                if ticker not in excluded_set
            ]
            coverage["raw_available_tickers"] = coverage["available_tickers"]
            coverage["available_tickers"] = effective_available
            effective_available_set = set(effective_available)
            coverage["covered_tickers"] = [
                ticker for ticker in coverage["requested_tickers"]
                if ticker in effective_available_set
            ]
            coverage["missing_tickers"] = [
                ticker for ticker in coverage["requested_tickers"]
                if ticker not in effective_available_set
            ] + sorted(excluded_set - set(coverage["requested_tickers"]))
            coverage["available_count"] = len(coverage["covered_tickers"])
            coverage["coverage_ratio"] = round(
                len(coverage["covered_tickers"]) / len(coverage["requested_tickers"]), 6
            ) if coverage["requested_tickers"] else None
            coverage["complete"] = False
            coverage["status"] = "partial"
            if excluded_set & set(_core._active_weight_tickers(weights)):
                coverage["weight_basis"] = _core.ACTIVE_WEIGHT_BASIS
        coverage["model_used_tickers"] = {
            "volatility": sorted(vol_assets),
            "cvar_tail": sorted(cvar_rc),
        }
        published_tail = {
            "portfolio_var_95_daily": round(var_95, 6),
            "portfolio_cvar_95_daily": (
                round(float(port_ret[tail].mean()), 6) if tail.any() else None
            ),
        }
        result = {
            "window": {"start": start, "end": end},
            "positions": {
                "volatility": vol_rc,
                "cvar_tail": cvar_rc,
            },
            "sector_rollup": sector_rollup,
            "contribution_basis": _core._contribution_basis_block(
                {"volatility": vol_rc, "cvar_tail": cvar_rc}, sector_rollup
            ),
            "universe_coverage": coverage,
            "data_status": _core._data_status(coverage, partial=len(port_ret) < _core.MIN_ANNUALIZE_DAYS),
            "latest_observation_date": _core._latest_observation_date(port_ret),
            "as_of_semantics": "portfolio_return_series_end",
            "calculation_window": {"start": start, "end": end, "days": len(port_ret)},
            "excluded_assets": {
                "volatility": sorted(volatility_excluded_assets),
                "cvar_tail": sorted(cvar_excluded_assets),
            },
            "portfolio_volatility_annualized": round(sigma_p, 4),
            "portfolio_var_95_daily": published_tail["portfolio_var_95_daily"],
            "portfolio_cvar_95_daily": published_tail["portfolio_cvar_95_daily"],
            "estimate_uncertainty": await _core._run_cpu(
                _core._risk_contribution_tail_uncertainty,
                port_ret,
                var_95=var_95,
                tail_mask=tail,
                published=published_tail,
                scope=(
                    "risk_contribution: portfolio_var_95_daily and "
                    "portfolio_cvar_95_daily, measured on the same published "
                    "portfolio return series and its own tail"
                ),
            ),
            "full_history": full_history,
            "history_coverage": history_coverage,
            "methodology": "Euler decomposition (volatility) + historical tail attribution (CVaR)",
        }
        result = _core.apply_annualization_gate(result, ["portfolio_volatility_annualized"], len(port_ret))
        result["full_history"] = full_history
        return result
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except HTTPException:
        raise
    except Exception:
        _core.logger.error("Risk contribution request failed")
        raise HTTPException(status_code=500, detail="Internal server error")
