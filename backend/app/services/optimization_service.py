"""
Portfolio optimization service.

Why direct numpy/cvxpy instead of riskfolio-lib / PyPortfolioOpt:
- riskfolio-lib 7.0.1 crashes on the current scipy (1.16+) inside
  `scipy.linalg.sqrtm` (scalar branch on what should be a 3x3 matrix) and its
  upgrade path drags in vectorbt + a multi-minute dependency churn.
- PyPortfolioOpt 1.5.6 uses scipy's private `hierarchy._LINKAGE_METHODS`,
  removed in scipy 1.18.
Both are documented with repros in `.scratch/advanced-analytics/issues/08`.
The four strategies below use only stable public APIs (numpy / cvxpy /
scipy.cluster.hierarchy.linkage) and run in milliseconds at personal-portfolio
scale.

Strategies
----------
- hrp        : Hierarchical Risk Parity (Lopez de Prado recursive bisection)
- min_vol    : global minimum variance (long-only, fully invested)
- max_sharpe : tangency portfolio via the standard homogenization trick
- min_cvar   : Rockafellar-Uryasev scenario LP at 95%

The ordering invariant (PA-1)
-----------------------------
`mu`, `cov` and the weight vector are ALWAYS in `returns.columns` order.
`_as_matrices` establishes that order once, `_weight_vector` is the single
funnel that puts every solver's output into it, and `_moments` is the only
producer of the `expected_annual_*` triple. So the published moments are, by
construction, the moments of the published weights. HRP previously broke this:
it returned its Series in scipy-linkage leaf order, `optimize()` rebound only
`assets` to that order, and `mu @ w_vec` became a dot product of two
differently-ordered vectors - a Sharpe that could come out with the opposite
sign. Nothing downstream may reintroduce a positionally-aligned product.
"""

from typing import Any, Dict, Mapping, Optional

import cvxpy as cp
import numpy as np
import pandas as pd
from scipy.cluster import hierarchy as sch
from scipy.spatial.distance import squareform

from app.services.analytics_engine import (
    MIN_SHARED_ROWS_FOR_CORRELATION,
    UNCERTAINTY_CONFIDENCE_LEVEL,
    UNCERTAINTY_DECIMALS,
    UNCERTAINTY_MIN_OBSERVATIONS,
    UNMEASURABLE_CORRELATION_REASON,
    measure_estimate_uncertainty,
)
from app.services import rust_accel
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
_ORIG_CVXPY_PROBLEM_SOLVE = cp.Problem.solve

STRATEGIES = ("hrp", "min_vol", "max_sharpe", "min_cvar", "black_litterman", "erc", "risk_parity")
COV_ESTIMATORS = ("sample", "ledoit_wolf", "oas")
LP_SOLVERS = ("highs", "clarabel", "scs")
TRADING_DAYS = 252
WEIGHT_DECIMALS = 6
MOMENT_DECIMALS = 4

#: What each strategy actually optimises (PA-2). `hrp` clusters and allocates
#: by inverse cluster variance and never reads mu at all, so a Sharpe printed
#: beside its weights describes the solution - it is not the quantity the
#: solver maximised. Only `max_sharpe` may claim Sharpe, and the reason it is
#: the ONLY one is not that it is the only tangency solve: it is that it is the
#: only solve whose objective is read off the SAME mu_annual/cov_annual that
#: `_moments_basis_block` publishes beside the weights.
STRATEGY_OBJECTIVES = {
    "hrp": "hierarchical risk parity (recursive bisection on cluster variance; mu is not used by the allocation)",
    "min_vol": "minimum portfolio variance",
    "max_sharpe": "maximum Sharpe (tangency portfolio)",
    # The previous string read "minimum conditional value at risk at the
    # requested beta", promising a parameter no caller of the API can send:
    # `OptimizeRequest` (`app/api/analytics.py:135-172`) carries `strategy`,
    # `risk_free_rate`, `tickers`, `views` and `relative_views` and NO beta, and
    # neither caller of `optimize()` (`app/api/analytics.py:10564` and
    # `app/services/backtest_service.py:115`) passes one, so `optimize()`'s 0.95
    # default is the level every request gets. `optimize()` DOES take `beta` as
    # a real argument, so the level itself is published per record as
    # `objective.cvar_beta` rather than hardcoded here - a literal in this
    # string would be its own false claim on a `beta=0.90` call.
    "min_cvar": "minimum conditional value at risk at the confidence level published as objective.cvar_beta",
    "black_litterman": "maximum Sharpe of the Black-Litterman posterior, in excess-return space and on the posterior covariance",
    "erc": "exact convex equal risk contribution (Spinu 2013 risk parity; mu is not used by the allocation)",
    "risk_parity": "exact convex equal risk contribution (Spinu 2013 risk parity; mu is not used by the allocation)",
}
#: Only `max_sharpe`. `black_litterman` maximises a Sharpe too, but not the one
#: this service publishes: it maximises `(mu_bl @ w) / sqrt(w @ cov_bl @ w)` on
#: the Black-Litterman POSTERIOR, while `optimize()` scores the published
#: `expected_sharpe` from SAMPLE moments - `_as_matrices` establishes `mu`/`cov`
#: at `:1296` and nothing rebinds them to the posterior - and publishes
#: `expected_sharpe_was_the_optimised_objective: true` beside it anyway. On a
#: probe book the published figure was -1.7796 where the maximised objective
#: was +3.6743: not a rounding difference but a different number, and the two
#: are not constrained to agree in sign. `_objective_block` now says so
#: instead of claiming the identity.
SHARPE_OBJECTIVE_STRATEGIES = frozenset({"max_sharpe"})

#: What the published `expected_sharpe` was computed FROM. Published on every
#: record so a consumer never has to infer it from an absent key: four
#: strategies score the same mu_annual/cov_annual their solver read, and
#: `black_litterman` - the one strategy whose solved objective is a different
#: function of the same weights - does not.
EXPECTED_SHARPE_SCORED_ON_SAMPLE = "sample_mu_annual_and_cov_annual"
EXPECTED_SHARPE_SCORED_ON_BL_POSTERIOR = "black_litterman_posterior_mu_bl_and_cov_bl"

#: The published moment triple, in publication order.
MOMENT_KEYS = (
    "expected_annual_return",
    "expected_annual_volatility",
    "expected_sharpe",
)


def _nearest_psd(cov: np.ndarray) -> np.ndarray:
    """Project a finite symmetric matrix onto the PSD cone (nearest in Frobenius norm).

    Pairwise `returns.cov()` on frames with staggered NaN history can produce
    negative eigenvalues. Projecting to the nearest PSD matrix before
    `cp.psd_wrap` prevents Clarabel from exploiting negative-variance
    directions and prevents `w' cov w < 0` in `_moments`.
    """
    arr = np.asarray(cov, dtype=float)
    if arr.ndim != 2 or arr.shape[0] != arr.shape[1] or not np.isfinite(arr).all():
        return arr
    sym = 0.5 * (arr + arr.T)
    eigvals, eigvecs = np.linalg.eigh(sym)
    if float(eigvals[0]) >= 0.0:
        return sym
    clipped = np.maximum(eigvals, 0.0)
    proj = (eigvecs * clipped) @ eigvecs.T
    return 0.5 * (proj + proj.T)


def _estimate_covariance(
    returns: pd.DataFrame,
    cov_estimator: str = "sample",
) -> tuple[np.ndarray, Optional[float]]:
    """Estimate annualized PSD covariance and optional shrinkage intensity.

    Supports:
      - ``"sample"``: standard pairwise sample covariance (default, shrinkage=None)
      - ``"ledoit_wolf"``: Ledoit-Wolf shrinkage on complete finite return rows
      - ``"oas"``: Oracle Approximating Shrinkage on complete finite return rows
    """
    if cov_estimator not in COV_ESTIMATORS:
        raise ValueError(
            f"Unknown cov_estimator '{cov_estimator}'. Choose from {list(COV_ESTIMATORS)}"
        )
    if cov_estimator == "sample":
        return _nearest_psd(returns.cov().values * TRADING_DAYS), None

    clean = returns.replace([np.inf, -np.inf], np.nan).dropna(how="any")
    if len(clean) < 2:
        raise ValueError(
            f"cov_estimator '{cov_estimator}' requires at least 2 complete finite return rows"
        )
    from sklearn.covariance import OAS, LedoitWolf

    est_cls = LedoitWolf if cov_estimator == "ledoit_wolf" else OAS
    fitted = est_cls().fit(clean.to_numpy(dtype=float))
    cov_ann = _nearest_psd(np.asarray(fitted.covariance_, dtype=float) * TRADING_DAYS)
    shrinkage = float(np.clip(fitted.shrinkage_, 0.0, 1.0))
    return cov_ann, shrinkage


def _as_matrices(
    returns: pd.DataFrame,
    cov_estimator: str = "sample",
) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """(mu_annual, cov_annual, assets) aligned to returns.columns order.

    PA-1: this is the single place the order is established. Every weight
    vector that is ever dot-multiplied against `mu`/`cov` comes back through
    `_weight_vector` in exactly this order.
    """
    mu = returns.mean().values * TRADING_DAYS
    cov, _shrinkage = _estimate_covariance(returns, cov_estimator=cov_estimator)
    return mu, cov, list(returns.columns)


def _weight_vector(weights: pd.Series, assets: list[str]) -> np.ndarray:
    """Reindex a solver's weights into `assets` (= returns.columns) order.

    PA-1: the single funnel. `hrp` comes back keyed in scipy-linkage LEAF
    order, which is not the column order; every other solver returns a bare
    array already in column order. Funnelling once, here, with a universe
    check that fails loudly on a solver that returned somebody else's tickers,
    is what stops `mu @ w` from becoming a dot product of two orders.
    """
    if len(weights) != len(assets) or set(weights.index) != set(assets):
        raise ValueError(
            "solver returned weights for a different universe than the sample: "
            f"{len(weights)} legs vs {len(assets)} assets"
        )
    return weights.reindex(assets).to_numpy(dtype=float)


def _moments(
    mu: np.ndarray,
    cov: np.ndarray,
    w: np.ndarray,
    risk_free_rate: float,
) -> Dict[str, Optional[float]]:
    """mu'w, sqrt(w' Sigma w) and their Sharpe, in ONE order (PA-1).

    The only producer of the `expected_annual_*` triple. `w` must already be
    in `mu`/`cov` order (see `_weight_vector`); the shape guard below is the
    cheap check against a transposed covariance. A quantity that cannot be
    computed is None with a reason - never a substitute number.
    """
    if w.shape != (mu.shape[0],) or cov.shape != (mu.shape[0], mu.shape[0]):
        raise ValueError(
            "moment inputs disagree in shape: "
            f"mu={mu.shape}, cov={cov.shape}, w={w.shape}"
        )
    exp_ret = float(mu @ w)
    variance = float(w @ cov @ w)
    if not np.isfinite(exp_ret) or not np.isfinite(variance):
        return {
            "expected_annual_return": None,
            "expected_annual_volatility": None,
            "expected_sharpe": None,
            "unavailable_reason": "mu or covariance contains non-finite values",
        }
    if variance < 0.0:
        # Reachable only from a non-PSD covariance estimate. A negative
        # variance has no square root; it is not reported as zero volatility.
        return {
            "expected_annual_return": exp_ret,
            "expected_annual_volatility": None,
            "expected_sharpe": None,
            "unavailable_reason": (
                f"portfolio variance is negative ({variance:.6e}); the covariance "
                "estimate is not positive semi-definite"
            ),
        }
    exp_vol = float(np.sqrt(variance))
    return {
        "expected_annual_return": exp_ret,
        "expected_annual_volatility": exp_vol,
        "expected_sharpe": (exp_ret - risk_free_rate) / exp_vol if exp_vol > 0.0 else None,
        "unavailable_reason": None if exp_vol > 0.0 else "portfolio volatility is zero, so Sharpe is undefined",
    }


def _round_or_none(value: Optional[float], decimals: int) -> Optional[float]:
    return None if value is None else round(float(value), decimals)


# ---------------------------------------------------------------------------
# SI-5 -- estimation error on the moment triple
# ---------------------------------------------------------------------------
# `expected_annual_return`, `expected_annual_volatility` and `expected_sharpe`
# are FORWARD-LOOKING ESTIMATES FROM A FITTED MODEL, not measurements: mu and
# cov are estimated from the sample, and the weights are solved rather than
# observed. The uncertainty that matters is therefore the estimation error on
# mu and cov, and the sample they came from has to be published beside them.
#
# The method is the same circular moving-block bootstrap the rest of the export
# uses, applied to what is actually uncertain here: the sample ROWS. Whole
# trading days are resampled across every leg at once, mu and cov are refitted
# from scratch on each resample exactly as `_as_matrices` fits them on the full
# sample, and the moment triple is re-scored on the SAME published weights. A
# resample that moved the weights would measure solver noise, not estimation
# error.
#
# `expected_annual_return` additionally carries the closed-form normal-theory
# standard error, so the two methods can be compared instead of one standing in
# for the other.
OPTIMIZER_POINT_TOLERANCE = 1e-4


def _moment_statistic_closure(
    w: np.ndarray, risk_free_rate: float
) -> Any:
    """`evaluate(block) -> {moment: array}` for one weight vector.

    `block` is ``(n, draws, k)``: the resampled daily return rows, time axis
    first. mu and cov are refitted on it, then the triple is scored on `w`.
    """
    weights = np.asarray(w, dtype=float)

    rfr = float(risk_free_rate)

    def evaluate(block: Any) -> Dict[str, np.ndarray]:
        rows = int(block.shape[0])
        # Project portfolio returns first: (n, draws, k) @ (k,) -> (draws, n).
        # Algebraically identical to forming the (draws, k, k) covariance tensor
        # and contracting w^T cov w, reducing O(T*D*N^2) to O(T*D*N).
        # `measure_estimate_uncertainty` passes `np.swapaxes(sample, 0, 1)` where
        # `sample` is C-contiguous (draws, n, k), so swapping back avoids a
        # strided 120MB copy and executes a single contiguous BLAS dgemv.
        b_swapped = block.swapaxes(0, 1)
        if b_swapped.flags.c_contiguous:
            port_dt = (
                b_swapped.reshape(-1, b_swapped.shape[2]) @ weights
            ).reshape(b_swapped.shape[0], rows)
        else:
            port_dt = np.matmul(block, weights).T
        expected = (port_dt.sum(axis=1) / rows) * TRADING_DAYS
        centred = port_dt - port_dt.mean(axis=1, keepdims=True)
        variance = (
            np.einsum("dn,dn->d", centred, centred) / max(1, rows - 1)
        ) * TRADING_DAYS
        with np.errstate(divide="ignore", invalid="ignore"):
            volatility = np.sqrt(np.where(variance > 0.0, variance, np.nan))
            return {
                "expected_annual_return": expected,
                "expected_annual_volatility": volatility,
                "expected_sharpe": (expected - rfr) / volatility,
            }

    return evaluate


def optimizer_estimate_uncertainty(
    returns: pd.DataFrame,
    w: np.ndarray,
    moments: Mapping[str, Optional[float]],
    risk_free_rate: float,
    *,
    scope: str,
) -> Dict[str, Any]:
    """Precision disclosure for one optimizer moment triple (SI-5).

    `moments` is the UNROUNDED triple from `_moments`, because the identity
    check below compares it against the published 4-decimal level; passing the
    rounded values would make every block fail its own reproduction test.
    """
    published = {
        key: _round_or_none(moments.get(key), MOMENT_DECIMALS) for key in MOMENT_KEYS
    }
    observations = len(returns)
    block = measure_estimate_uncertainty(
        returns.to_numpy(dtype=float),
        _moment_statistic_closure(w, risk_free_rate),
        published,
        scope=scope,
        point_tolerance=OPTIMIZER_POINT_TOLERANCE,
        notes={
            "estimator": (
                "the moment triple re-scored on the SAME published weights "
                "after mu_annual and cov_annual are refitted on each resampled "
                "set of trading days; the weights are solved, not measured, so "
                "the uncertainty being measured is the estimation error on mu "
                "and cov, not solver noise"
            ),
            "resampling_basis": (
                "whole trading days are resampled across every leg together, so "
                "the cross-sectional dependence between legs on one day - which "
                "is what the covariance estimate is made of - survives the "
                "resampling"
            ),
            "annualization_factor": TRADING_DAYS,
            "risk_free_rate": risk_free_rate,
            "forward_looking": (
                "these are ex-ante estimates of the moments of the PUBLISHED "
                "weights, not realised outcomes; the interval is the sampling "
                "error of that estimate, not a forecast error"
            ),
        },
    )
    entry = block["estimates"].get("expected_annual_return")
    volatility = moments.get("expected_annual_volatility")
    if entry is not None and volatility and observations > 1:
        # Normal theory for the ANNUALIZED sample mean:
        #   SE(252 * r_bar) = 252 * sigma_daily / sqrt(n)
        #                  = 252 * (sigma_p / sqrt(252)) / sqrt(n)
        #                  = sigma_p * sqrt(252 / n)
        # The annualization factor does not cancel: `sigma_p` is already scaled
        # by sqrt(252), so the SE carries sqrt(252) back out. Dropping it (the
        # `sigma_p / sqrt(n)` form) understates the interval by a factor of
        # sqrt(252 / n) - about 1.2x at n = 170 and 15.9x at n = 1.
        analytic = float(volatility) * float(
            np.sqrt(float(TRADING_DAYS) / float(observations))
        )
        entry["normal_theory_standard_error"] = round(analytic, UNCERTAINTY_DECIMALS)
        entry["normal_theory_basis"] = (
            "closed-form normal-theory standard error of the same estimate, "
            "sqrt(252 / n) * expected_annual_volatility, which is "
            "252 * (sigma_p / sqrt(252)) / sqrt(n) for the annualized sample "
            "mean; valid under an independence assumption the measured AR(1) "
            "may not support. Compare with the bootstrap standard error rather "
            "than substituting one for the other."
        )
    return block


def no_estimate_uncertainty(
    reason: str, fields: tuple[str, ...] = MOMENT_KEYS
) -> Dict[str, Any]:
    """The declared-absence block for a record that never produced a moment.

    The `conf_int` key is present and null for every field, so a consumer can
    tell "no interval was computed, and here is why" from "this field has no
    uncertainty", which is the ambiguity the whole block exists to remove.
    """
    entries = {
        field: {
            "point": None,
            "standard_error": None,
            "conf_int": None,
            "conf_int_level": None,
            "conf_int_method": None,
            "conf_int_basis": None,
            "point_within_conf_int": None,
            "point_within_conf_int_note": None,
            "observations": None,
            "effective_n": None,
            "status": "not_computed",
            "reason": reason,
        }
        for field in fields
    }
    return {
        "scope": "optimizer moment triple",
        "status": "not_computed",
        "reason": reason,
        "method": None,
        "method_basis": None,
        "confidence_level": UNCERTAINTY_CONFIDENCE_LEVEL,
        "observations": None,
        "observation_columns": None,
        "autocorrelation": {
            "ar1": None,
            "ar1_basis": "OLS slope of r_t on r_(t-1) over the measured window",
            "effective_n": None,
            "effective_n_formula": "n * (1 - ar1) / (1 + ar1)",
            "effective_n_basis": None,
            "observations": None,
            "status": "not_computed",
            "reason": reason,
        },
        "estimates": entries,
    }


def optimizer_no_sample_reason(what: str) -> str:
    """The reason a record with no usable sample publishes no interval."""
    return (
        f"not computed: {what}, so no mu_annual or cov_annual was ever "
        f"estimated and there is no sample to resample. A moment triple needs "
        f"at least {UNCERTAINTY_MIN_OBSERVATIONS} return rows before a "
        "percentile interval over a refitted mu/cov has any meaning; the point "
        "estimate is null for the same reason and is not replaced by a "
        "plausible-looking band."
    )


def _objective_block(strategy: str, *, cvar_beta: Optional[float] = None) -> Dict[str, Any]:
    """State what the strategy optimised, so `expected_sharpe` cannot read as
    'this Sharpe was maximised' when it was not (PA-2).

    `black_litterman` gets its own wording instead of the shared one because it
    is the only strategy where the maximised quantity and the published
    `expected_sharpe` are not two readings of the same inputs. It maximises
    `(mu_bl @ w) / sqrt(w @ cov_bl @ w)` on the posterior; this service publishes
    `(mu_annual @ w - rf) / sqrt(w @ cov_annual @ w)` on the sample. The shared
    sentence - "expected_sharpe is descriptive of these weights" - would leave a
    reader believing those are one objective computed twice, which is the false
    claim this branch exists to remove.

    `expected_sharpe_was_the_optimised_objective` is False for it on EVERY
    solution path, including the three `min_vol_fallback_*` branches in
    `_black_litterman_solved`, where the solved objective was not a Sharpe at
    all. The basis text points at `long_only_clip.solution_path` for which
    objective actually ran rather than restating it here, so the key cannot go
    stale against a path it does not know about.

    `cvar_beta` is the level `optimize()` actually solved `min_cvar` at, and it
    is published rather than asserted in prose: `optimize()` takes `beta` as a
    real argument (`tests/test_quant_math_p1_batch.py:217` passes 0.90), so a
    hardcoded level in the objective string would itself be a false claim on
    that path. The API cannot reach it - `OptimizeRequest` has no beta field and
    neither caller passes one - and the block says so.
    """
    is_sharpe_objective = strategy in SHARPE_OBJECTIVE_STRATEGIES
    scored_on = (
        EXPECTED_SHARPE_SCORED_ON_BL_POSTERIOR
        if strategy == "black_litterman"
        else EXPECTED_SHARPE_SCORED_ON_SAMPLE
    )
    if strategy == "black_litterman":
        basis = (
            f"black_litterman optimises {STRATEGY_OBJECTIVES[strategy]}, and "
            "that is NOT the number published as expected_sharpe. The solved "
            "objective is (mu_bl @ w) / sqrt(w @ cov_bl @ w) on the "
            "Black-Litterman POSTERIOR mean and covariance, in excess-return "
            "space. The expected_sharpe in this record is the SAMPLE-moment "
            "Sharpe (mu_annual @ w - risk_free_rate) / sqrt(w @ cov_annual @ "
            "w), fitted on the return rows published in moments_basis - not the "
            "posterior, which is never published here. The predictive "
            "posterior covariance is Sigma + M (sample covariance plus "
            "posterior mean uncertainty, tau = 0.05 by default) and the "
            "posterior mean is an equilibrium "
            "estimate rather than a sample mean, so the two figures are "
            "different functions of the same weights: they can differ in sign "
            "and by several Sharpe units. Treat expected_sharpe as DESCRIPTIVE "
            "of the published weights - it is not the quantity that was "
            "maximised, and a higher expected_sharpe does not make this "
            "allocation better. Read long_only_clip.solution_path first: on a "
            "min_vol_fallback_* path the objective that actually ran was not a "
            "Sharpe at all. Compare expected_sharpe against "
            "current_portfolio.expected_sharpe, which is scored on the same "
            "sample mu, cov and risk-free rate."
        )
    elif strategy == "min_cvar":
        basis = (
            f"min_cvar optimises {STRATEGY_OBJECTIVES[strategy]}, and this run "
            f"solved it at cvar_beta = {_round_or_none(cvar_beta, 6):g}. That "
            "level is CHOSEN by this service, not REQUESTED by the caller: the "
            "/optimize/run request body (`OptimizeRequest`, "
            "app/api/analytics.py:135-172) carries strategy, risk_free_rate, "
            "tickers, views and relative_views and no beta, so cvar_beta is the "
            "0.95 default on every API request and no user can move it - only a "
            "direct Python caller of optimize(beta=...) can. "
            f"expected_sharpe is DESCRIPTIVE of the published weights here - it "
            "is not the quantity that was maximised (this strategy MINIMISES a "
            "tail risk, so a lower one is the better answer), and a higher "
            "expected_sharpe alone would not make this solution better. "
            "Compare it against current_portfolio.expected_sharpe, which is "
            "scored on the same mu, cov and sample."
        )
    elif is_sharpe_objective:
        basis = (
            "expected_sharpe is the objective this strategy maximised, subject to "
            "the long-only fully-invested constraint."
        )
    else:
        basis = (
            f"{strategy} optimises {STRATEGY_OBJECTIVES[strategy]}, so "
            "expected_sharpe is DESCRIPTIVE of the weights this record "
            "publishes - it is not the quantity that was maximised, and a "
            "higher expected_sharpe alone would not make this solution "
            "better. Compare it against current_portfolio.expected_sharpe, "
            "which is scored on the same mu, cov and sample."
        )
    return {
        "what_was_optimised": STRATEGY_OBJECTIVES[strategy],
        "expected_sharpe_was_the_optimised_objective": is_sharpe_objective,
        "expected_sharpe_scored_on": scored_on,
        # `None` means "this objective has no such level", not "unset". Published
        # on every record so absence never has to be interpreted, the way
        # `w_mkt_basis` and `long_only_clip.solution_path` are.
        "cvar_beta": _round_or_none(cvar_beta, 6) if strategy == "min_cvar" else None,
        "expected_sharpe_basis": basis,
    }


def _moments_basis_block(
    returns: pd.DataFrame,
    risk_free_rate: float,
    moments: Dict[str, Optional[float]],
) -> Dict[str, Any]:
    """Publish the recipe behind `expected_annual_*` (PA-1)."""
    return {
        "order": "returns_column_order",
        "order_invariant": (
            "mu, cov and the weight vector share returns.columns order by "
            "construction, so expected_annual_return == mu_annual @ w and "
            "expected_annual_volatility == sqrt(w @ cov_annual @ w) for the "
            "exact weights published in this record."
        ),
        "formulas": {
            "expected_annual_return": "mu_annual @ w, mu_annual = mean(daily return) * 252",
            "expected_annual_volatility": "sqrt(w @ cov_annual @ w), cov_annual = cov(daily return) * 252",
            "expected_sharpe": "(expected_annual_return - risk_free_rate) / expected_annual_volatility",
        },
        "annualization_factor": TRADING_DAYS,
        "risk_free_rate": risk_free_rate,
        "return_observations": int(len(returns)),
        "display_rounding": {
            "weights_decimals": WEIGHT_DECIMALS,
            "moment_decimals": MOMENT_DECIMALS,
            "note": (
                "A reader recomputing from the published 6-decimal weights lands "
                "within 5e-7 * len(universe) of the internally computed moment, "
                "which is orders of magnitude below the 4-decimal display step "
                "except within one display step of a rounding boundary."
            ),
        },
        "unavailable_reason": moments["unavailable_reason"],
    }


#: The Black-Litterman equilibrium prior is built from this constant, not from
#: market data. EL-1 publishes the string in the payload (see
#: `_w_mkt_basis_block`) so the assumption is a number the reader can see.
W_MKT_BASIS_EQUAL_WEIGHT = "equal_weight_synthetic"

#: Path names for the `long_only_clip.solution_path` field. The four
#: `min_vol_fallback_*` branches exist because the tangency QP could not be
#: solved as posed; they publish a DIFFERENT portfolio's weights, so the clip
#: field has to say which of them produced the record or it would be asserting
#: something about a solver answer that does not exist.
BL_PATH_TANGENCY = "black_litterman_tangency"
BL_PATH_NO_POSITIVE_EXCESS = "min_vol_fallback_no_positive_excess"
BL_PATH_SOLVER_FAILURE = "min_vol_fallback_solver_failure"
BL_PATH_NONPOSITIVE_GROSS = "min_vol_fallback_nonpositive_gross"
BL_PATH_NOT_APPLICABLE = "not_applicable"


def _w_mkt_basis_block(strategy: str) -> Dict[str, Any]:
    """Name the market portfolio behind the equilibrium prior (EL-1).

    `black_litterman` is the only strategy here that reverses
    `pi = delta * Sigma @ w_mkt` out of a covariance matrix, and the `w_mkt` it
    uses is `np.ones(n) / n` -- an equal-weight vector over whatever legs were
    supplied, built inside `_black_litterman`. There is no `market_caps`
    parameter on `_black_litterman` or `optimize()` and no caller supplies one
    (`OptimizeRequest` carries `strategy`, `risk_free_rate`, `tickers`,
    `views`, `relative_views` -- nothing else), so the equal-weight vector is
    not a fallback that a better input would displace: it is the only prior this
    service can compute.

    The prior is a real number that reaches a reader, and it was not disclosed
    anywhere in the payload. Sourcing a genuine cap-weighted market portfolio is
    a DATA dependency (market caps per ticker, with their own provenance
    question), not a defect that can be repaired inside this function, so the
    honest scope here is to publish what the prior is. A cap-weighted prior must
    not be synthesised to make the disclosure go away: a fabricated weight is
    exactly the defect being disclosed.

    With no views the tangency of this prior is equal weight exactly
    (`Sigma^-1 pi = delta * 1/n`), so every published weight is "what equal
    weight would have held, tilted by the supplied views".
    """
    if strategy == "black_litterman":
        return {
            "w_mkt_basis": W_MKT_BASIS_EQUAL_WEIGHT,
            "w_mkt_basis_reason": (
                "pi = delta * (cov_annual @ w_mkt) is the equilibrium "
                "excess-return prior these weights are built on, and w_mkt is "
                "NOT a market portfolio: it is 1/n over the legs supplied to "
                "this call, synthesised inside the optimizer. The prior "
                "therefore embeds an equal-weight assumption presented as a "
                "market equilibrium, and the published weights inherit it -- "
                "with no views at all the tangency of this prior is equal "
                "weight exactly, so this record is 'what equal weight would "
                "have held, tilted by the supplied views', not 'what the "
                "market is expected to hold'. A genuine cap-weighted prior "
                "needs market-cap data this optimizer does not receive and "
                "does not fabricate. Published so a reader never has to infer "
                "the assumption from its absence."
            ),
        }
    return {
        "w_mkt_basis": BL_PATH_NOT_APPLICABLE,
        "w_mkt_basis_reason": (
            f"{strategy} does not reverse an equilibrium prior out of a "
            "covariance matrix, so no w_mkt was constructed and none entered "
            "these weights. Published so a consumer never has to infer 'no "
            "market prior was used' from an absent key."
        ),
    }


def _long_only_clip_block(
    strategy: str, clip: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Say whether the solver's answer was clipped before publication (EL-2).

    `_black_litterman` clipped `raw = np.clip(raw, 0.0, None)` and then
    renormalised, with no marker. A long-only constraint the solver FAILED to
    satisfy and a clip that silently repaired it are different claims about the
    same number, and the payload let a reader assume the first whenever the
    clip fired. Note what the clip is NOT: `y >= 0` is already a constraint of
    the QP, so a negative weight in the solver's answer is its own residual
    tolerance, not a short position being converted into a long one.

    The renormalisation that follows is a SCALE change and nothing else. The QP
    pins `excess @ y == 1`, which fixes the scale of y arbitrarily, so
    `y / sum(y)` is the scale-free published weight and equals the solver's own
    direction. It would only hide an infeasibility if some leg were still
    negative going in, which `solution_path` plus `applied` now report instead
    of concealing.

    `clip is None` means the strategy has no post-solve clip at all: the other
    four solvers carry `w >= 0` inside their own constraint sets and never
    rewrite the answer afterwards.
    """
    if strategy != "black_litterman":
        return {
            "solution_path": BL_PATH_NOT_APPLICABLE,
            "applied": False,
            "clipped_legs": [],
            "max_clipped_weight": None,
            "max_effect_on_published_weight": None,
            "basis": (
                f"{strategy} carries its own long-only constraint inside the "
                "solver and does not clip the answer afterwards, so no solver "
                "weight was rewritten before publication. Published so a "
                "consumer never has to infer that from an absent key."
            ),
        }

    applied = bool(clip and clip["applied"])
    path = clip["solution_path"] if clip else BL_PATH_TANGENCY
    if applied:
        detail = (
            f"{len(clip['clipped_legs'])} leg(s) came back from the solver with "
            f"a negative weight and were clipped to 0 before publication: "
            f"{', '.join(clip['clipped_legs'])}, largest magnitude "
            f"{clip['max_clipped_weight']:.3e}. `y >= 0` is a constraint of the "
            "QP, so this is the solver's residual tolerance rather than a short "
            "position repaired into a long one; the largest effect on any "
            f"published weight was {clip['max_effect_on_published_weight']:.3e}. "
            "This record's weights are NOT the solver's unmodified answer."
        )
    elif path != BL_PATH_TANGENCY:
        # These weights did not come from the tangency solve at all, so "the
        # solver's answer was clean" would be a claim about an answer that
        # does not exist. `_min_vol` carries its own `w >= 0` constraint and
        # never rewrites the answer afterwards, which is the true statement.
        detail = (
            f"No clip was applied, and none was possible: the tangency solve "
            f"did not produce this record ({path}), so the weights published "
            "here are the _min_vol solution on the same posterior covariance, "
            "which carries its own long-only constraint and is not rewritten "
            "afterwards. Read solution_path before comparing these weights to "
            "a Black-Litterman tangency."
        )
    else:
        detail = (
            "No clip was applied: every leg of the solver's answer was already "
            "non-negative, so these weights are the solver's own solution."
        )
    return {
        "solution_path": path,
        "applied": applied,
        "clipped_legs": list(clip["clipped_legs"]) if clip else [],
        "max_clipped_weight": clip["max_clipped_weight"] if clip else None,
        "max_effect_on_published_weight": (
            clip["max_effect_on_published_weight"] if clip else None
        ),
        "basis": (
            f"{detail} The division by the weight sum is a SCALE "
            "normalisation only: the QP's `excess @ y == 1` fixes the scale of "
            "y arbitrarily, so y/sum(y) is the scale-free published weight and "
            "leaves the solver's direction intact. Every published leg is "
            "non-negative and the published weights sum to 1."
        ),
    }


def _current_uncertainty(
    returns_frame: Optional[pd.DataFrame],
    w: pd.Series,
    current: Mapping[str, Optional[float]],
    risk_free_rate: float,
) -> Dict[str, Any]:
    """Precision block for the incumbent, or the declared absence of one."""
    if returns_frame is None or returns_frame.empty:
        return no_estimate_uncertainty(
            optimizer_no_sample_reason(
                "the optimizer run carries no sampled return frame, so the "
                "incumbent book was scored without one"
            )
        )
    return optimizer_estimate_uncertainty(
        returns_frame,
        w.to_numpy(dtype=float),
        current,
        risk_free_rate,
        scope=(
            "optimizer current_portfolio: the incumbent book's moments on the "
            "SAME mu_annual, cov_annual, column order, risk-free rate and return "
            "observations as the recommended triple in this record"
        ),
    )


def _current_portfolio_block(
    mu: np.ndarray,
    cov: np.ndarray,
    assets: list[str],
    recommended: Dict[str, Optional[float]],
    current_weights: Optional[Mapping[str, float]],
    risk_free_rate: float,
    returns_frame: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Score the incumbent book on the SAME mu, cov, order and sample (PA-2).

    Without this, "is the recommendation better than what I hold?" cannot be
    answered from the payload - every other Sharpe in the export sits on a
    different window. `current_weights` is the published book; it is used as
    given and never renormalised, so a cash or off-universe leg shows up in
    `tickers_without_sample` and in `published_weight_total` rather than
    being silently absorbed into the scored vector.
    """
    if current_weights is None:
        return {
            "available": False,
            "unavailable_reason": (
                "no current weights were supplied to the optimizer, so the "
                "incumbent book cannot be scored on this sample"
            ),
        }
    try:
        w = pd.Series(
            {a: float(current_weights.get(a, 0.0)) for a in assets}, dtype=float
        )
    except (TypeError, ValueError):
        return {
            "available": False,
            "unavailable_reason": "current weights are not numeric",
        }
    if not bool(np.isfinite(w.to_numpy()).all()) or float(w.sum()) <= 0.0:
        return {
            "available": False,
            "unavailable_reason": (
                "current weights contain non-finite values or carry no positive "
                "gross exposure, so their moments are undefined"
            ),
        }

    current = _moments(mu, cov, w.to_numpy(), risk_free_rate)
    return {
        "available": True,
        "expected_annual_return": _round_or_none(current["expected_annual_return"], MOMENT_DECIMALS),
        "expected_annual_volatility": _round_or_none(current["expected_annual_volatility"], MOMENT_DECIMALS),
        "expected_sharpe": _round_or_none(current["expected_sharpe"], MOMENT_DECIMALS),
        # SI-5: the incumbent is an estimate on the same footing as the
        # recommendation, so it carries its own interval rather than being
        # read off the recommendation's. Same seed, same n, same block length,
        # so the two bands come from identical resample draws and their
        # difference is a difference of like with like.
        "estimate_uncertainty": _current_uncertainty(
            returns_frame, w, current, risk_free_rate
        ),
        # The comparison PA-2 exists for. Both levels are computed from the same
        # mu, cov, order, sample and risk-free rate, so the difference is a
        # difference of like with like rather than two unrelated windows.
        "recommended_minus_current": {
            key: (
                None
                if recommended[key] is None or current[key] is None
                else round(float(recommended[key] - current[key]), MOMENT_DECIMALS)
            )
            for key in MOMENT_KEYS
        },
        "published_weight_total": round(float(w.sum()), WEIGHT_DECIMALS),
        "tickers_without_sample": sorted(set(current_weights) - set(assets)),
        "same_sample": True,
        "basis": (
            "identical mu_annual, cov_annual, column order, annualization factor "
            "and risk_free_rate as the recommended moments in this record, over "
            "the same return observations; the weights are the published current "
            "weights, used as given and NOT renormalised"
        ),
        "note": (
            "Cash and legs outside the sampled universe are not credited: they "
            "appear in published_weight_total and tickers_without_sample instead. "
            "Compare recommended_minus_current, not the two levels in isolation."
        ),
    }


#: The ONLY cvxpy status this service will publish weights from.
#:
#: This is a tolerance policy, not a formula, and it was decided on measurement
#: rather than on the audit's recommendation alone.
#:
#: `optimal_inaccurate` is REFUSED rather than published with a caveat. The
#: reason it is not "publish and label": `optimal_inaccurate` is the solver
#: saying it could not satisfy its OWN convergence check. Labelling that answer
#: and shipping it as a recommended allocation repeats this module's recurring
#: defect - a stand-in published where a measurement was not secured - only with
#: an extra string attached. A refusal is a valid answer here, and the refusal
#: carries the status in its message.
#:
#: What that costs was measured before deciding: across 52 solves on this
#: module's own problem class - well-posed books of 2..20 legs and 60..500
#: days, plus deliberately ill-posed probes (duplicate return streams,
#: variance scales of 1e-8 and 1e6, near-degenerate 40-leg covariances, CVaR LPs
#: with -90% shock days) - the census was 51 `optimal`, 1 `infeasible`, and
#: ZERO `optimal_inaccurate`. So the policy refuses a status this service was
#: never observed to produce, and the one it does hit in production is caught
#: (the `infeasible` probe previously reached the Black-Litterman path and was
#: caught only by accident, by its `y.value is None` guard).
#:
#: THE IMPLICIT TOLERANCE, stated because it is the whole content of the policy:
#: nothing here tightens or overrides Clarabel's defaults, so "optimal" means
#: "optimal to Clarabel's default tolerances" and this service accepts whatever
#: accuracy those certify and nothing more. A problem needing a tighter solve is
#: refused rather than served at the default. The default residuals are
#: themselves BLAS-thread sensitive - the same tangency QP reports a clipped
#: magnitude of 3.9e-11 at default threads and 2.4e-12 at
#: `OPENBLAS_NUM_THREADS=1` - so no test here asserts an exact magnitude across
#: thread settings; the tests assert the DECISION (refuse vs. publish), which is
#: thread-stable.
SOLVER_STATUS_ACCEPTED = (cp.OPTIMAL,)


def _solve(prob: cp.Problem, log: Optional[list[str]] = None, *, solver: Any = cp.CLARABEL) -> str:
    """Solve in place and CHECK the outcome; return the status cvxpy reported.

    Two failures used to leave this function unnoticed. `cp.error.SolverError`
    is not a `ValueError`, so it escaped to the API as a 500 while every other
    solver failure mapped to 400. And nothing read `prob.status`, so a problem
    cvxpy could not solve - `infeasible`, `unbounded`, `optimal_inaccurate` -
    published whatever `var.value` happened to hold, under a `solver` key that
    claimed `cvxpy/clarabel` as though the solve had succeeded. A status check
    is the only thing that distinguishes those: a diverged or infeasible answer
    can still be finite, so `w.value is None` (the guard at each call site) is
    not a substitute.

    `log`, when given, receives every status in the order the solves were run,
    INCLUDING one that is about to be refused, so a caller can publish which
    solve produced the weights it went on to publish. Every fallback in this
    module solves AFTER the answer it replaces, so the LAST entry is the one
    whose answer was published.

    Raises:
        ValueError: on a `SolverError` (so API routes map it to 400, not 500),
            or on any status outside `SOLVER_STATUS_ACCEPTED`.
    """
    try:
        prob.solve(solver=solver)
    except cp.error.SolverError as e:
        raise ValueError(f"Optimization solver failed: {e}") from e

    status = prob.status
    if log is not None:
        log.append(status)
    if status not in SOLVER_STATUS_ACCEPTED:
        raise ValueError(
            f"Optimization solver returned status {status!r}, which is not one "
            f"of {list(SOLVER_STATUS_ACCEPTED)}. No weights are published from "
            f"it: the solver did not certify this problem to its own "
            f"tolerances, so the vector it returned is not a solution this "
            f"service will stand behind. This service does not loosen the "
            f"solver's tolerances to avoid the refusal."
        )
    return status


def _cluster_var(cov_ord: np.ndarray, items: list[int]) -> float:
    """Inverse-variance-weighted cluster variance for HRP bisection.

    Lopez de Prado (2016): allocate between sibling clusters in inverse
    proportion to their aggregated variances, where each cluster's variance
    is computed under its own inverse-variance (IVP) allocation.
    """
    sub = cov_ord[np.ix_(items, items)]
    diag = np.diag(sub)
    with np.errstate(divide="ignore", invalid="ignore"):
        ivp = 1.0 / diag
    ivp = np.where(np.isfinite(ivp) & (ivp > 0), ivp, np.nan)
    if np.isnan(ivp).all():
        ivp = np.ones(len(items)) / len(items)
    else:
        ivp = np.where(np.isnan(ivp), 0.0, ivp)
        total = ivp.sum()
        ivp = ivp / total if total > 0 else np.ones(len(items)) / len(items)
    return float(ivp @ sub @ ivp)


def unmeasurable_correlation_pairs(returns: pd.DataFrame) -> list[str]:
    """Upper-triangle pairs whose correlation pandas could not measure.

    Returns `"A/B"` labels in column order, i.e. the pairs for which
    `returns.corr()` is NaN - either fewer than
    `MIN_SHARED_ROWS_FOR_CORRELATION` shared finite rows, or no variation in
    one of the two legs. A NaN here is UNKNOWN. It is the absence of a
    measurement, and it is emphatically not the number 0.0.
    """
    if not isinstance(returns, pd.DataFrame) or returns.shape[1] < 2:
        return []
    corr = returns.corr()
    columns = list(corr.columns)
    return [
        f"{columns[i]}/{columns[j]}"
        for i in range(len(columns))
        for j in range(i + 1, len(columns))
        if not np.isfinite(corr.iat[i, j])
    ]


def measurable_clustering_universe(returns: pd.DataFrame) -> tuple[list[str], list[str]]:
    """The largest subset of legs in which EVERY pair has a correlation.

    HRP needs a distance matrix to build a linkage tree, and
    `sqrt(0.5 * (1 - r))` over a NaN pair is not a distance. The old code
    filled those NaNs with `0.0`, which asserted the strongest claim a
    correlation matrix can make - no relationship whatsoever - and handed the
    linker `sqrt(0.5)`, the LARGEST distance in the matrix. Single-linkage then
    pushed the unmeasurable name as far from every other name as it could go,
    so a leg that was merely unobserved was allocated as though it were a
    diversifier.

    A distance cannot be invented, so the legs involved are left out of the
    clustering instead. Which leg goes is decided by how little is measurable
    about it: repeatedly drop the leg stuck in the most unmeasurable pairs,
    breaking ties on the thinner history and then on the name so the choice is
    deterministic. The dropped names are returned so the caller can publish
    them - a holding may not leave the user's book silently.
    """
    columns = [str(c) for c in returns.columns]
    kept = list(columns)
    dropped: list[str] = []
    if len(kept) < 2:
        # One leg has no pair at all; nothing to drop.
        return kept, dropped
    finite_counts = {
        c: int(np.isfinite(returns[c].to_numpy(dtype=float)).sum()) for c in kept
    }
    while len(kept) >= 2:
        frame = returns[kept]
        corr = frame.corr()
        offending = [
            (kept[i], kept[j])
            for i in range(len(kept))
            for j in range(i + 1, len(kept))
            if not np.isfinite(corr.iat[i, j])
        ]
        if not offending:
            return kept, dropped
        # Drop the leg that is LEAST measurable, which is not the same as the
        # leg with the fewest rows: a leg that never moves has a full column of
        # finite returns and no correlation to any of them, and dropping a
        # healthy neighbour instead of it would fix nothing. Include diagonal
        # NaNs (zero-variance legs) in blame so a flat leg in a 2-asset book is
        # dropped ahead of its healthy neighbour.
        blame: Dict[str, int] = {}
        for left, right in offending:
            blame[left] = blame.get(left, 0) + 1
            blame[right] = blame.get(right, 0) + 1
        for i, col in enumerate(kept):
            if col in blame and not np.isfinite(corr.iat[i, i]):
                blame[col] += 1
        victim = min(blame, key=lambda c: (-blame[c], finite_counts[c], c))
        kept.remove(victim)
        dropped.append(victim)
    return kept, dropped


def _hrp_weights(returns: pd.DataFrame) -> pd.Series:
    """Lopez de Prado HRP via public scipy APIs only.

    Only legs whose pairwise correlations are all measurable are clustered; see
    `measurable_clustering_universe` for why the old `corr().fillna(0.0)` was
    the worst available fill rather than a safe one. A dropped leg is absent
    from the returned Series, and `optimize` re-publishes it at weight zero
    with its reason.
    """
    kept, _dropped = measurable_clustering_universe(returns)
    if len(kept) == 1:
        return pd.Series([1.0], index=kept, dtype=float)
    corr = returns[kept].corr()
    if not np.isfinite(corr.to_numpy(dtype=float)).all():  # pragma: no cover
        # `measurable_clustering_universe` guarantees a fully finite matrix, so
        # this is unreachable. It stays because a NaN reaching `squareform`
        # would surface as an opaque scipy error rather than a stated refusal.
        raise ValueError(
            "hrp: the correlation matrix is still not fully measurable after "
            "restricting to the legs that share at least "
            f"{MIN_SHARED_ROWS_FOR_CORRELATION} return rows"
        )
    # pandas CoW: .values is read-only — take a writable copy before mutating
    corr_np = corr.to_numpy(copy=True)
    np.fill_diagonal(corr_np, 1.0)
    # distance matrix for linkage: sqrt(0.5 * (1 - r))
    dist = np.sqrt(np.clip(0.5 * (1.0 - corr_np), 0.0, 1.0))
    condensed = squareform(dist, checks=False)
    link = sch.linkage(condensed, method="single")

    def _quasi_diag(link_matrix: np.ndarray) -> list[int]:
        """Expand linkage tree into leaf order (canonical iterative form).

        Leaf indices are 0..N-1; each cluster node k references children
        link[k-N] -> repeatedly replace nodes >= N until only leaves remain.
        """
        link_int = link_matrix[:, :2].astype(int)
        num_leaves = len(link_matrix) + 1
        order = [int(link_int[-1][0]), int(link_int[-1][1])]
        while max(order) >= num_leaves:
            expanded = []
            for item in order:
                if item < num_leaves:
                    expanded.append(item)
                else:
                    row = link_int[item - num_leaves]
                    expanded.extend([int(row[0]), int(row[1])])
            order = expanded
        return order

    ordered = _quasi_diag(link)
    labels = corr.index[ordered].tolist()

    # Restricted to the clustered legs: the dropped names carry no measurable
    # correlation, so their covariance belongs to no cluster here.
    cov_ord = np.asarray(returns[kept].cov().loc[labels, labels].values, dtype=float)
    cov_ord = np.where(np.isfinite(cov_ord), cov_ord, 0.0)
    variances = np.diag(cov_ord)
    valid = variances[np.isfinite(variances) & (variances > 1e-12)]
    fill = float(np.mean(valid)) if valid.size else 1.0
    variances = np.where(np.isfinite(variances) & (variances > 1e-12), variances, fill)
    np.fill_diagonal(cov_ord, variances)

    weights = pd.Series(1.0, index=labels)

    clusters: list[list[int]] = [list(range(len(labels)))]
    while clusters:
        nxt: list[list[int]] = []
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            mid = len(cluster) // 2
            left, right = cluster[:mid], cluster[mid:]
            var_left = _cluster_var(cov_ord, left)
            var_right = _cluster_var(cov_ord, right)
            denom = var_left + var_right
            if not np.isfinite(denom) or denom <= 0:
                alpha = 0.5
            else:
                alpha = 1.0 - var_left / denom
            weights.iloc[left] *= alpha
            weights.iloc[right] *= (1.0 - alpha)
            if len(left) > 1:
                nxt.append(left)
            if len(right) > 1:
                nxt.append(right)
        clusters = nxt

    return weights / weights.sum()


def _min_vol(
    cov: np.ndarray,
    *,
    log: Optional[list[str]] = None,
    current_weights_vec: Optional[np.ndarray] = None,
    max_turnover: Optional[float] = None,
    turnover_penalty_bps: Optional[float] = None,
) -> np.ndarray:
    cov_psd = _nearest_psd(cov)
    n = cov_psd.shape[0]
    w = cp.Variable(n)
    objective_expr: Any = cp.quad_form(w, cp.psd_wrap(cov_psd))
    constraints: list[Any] = [cp.sum(w) == 1, w >= 0]
    if current_weights_vec is not None:
        if max_turnover is not None:
            constraints.append(cp.norm1(w - current_weights_vec) <= 2.0 * float(max_turnover))
        if turnover_penalty_bps is not None and float(turnover_penalty_bps) > 0.0:
            objective_expr = objective_expr + (float(turnover_penalty_bps) / 10_000.0) * 0.5 * cp.norm1(
                w - current_weights_vec
            )
    prob = cp.Problem(cp.Minimize(objective_expr), constraints)
    _solve(prob, log)
    if w.value is None:
        raise ValueError("min_vol optimization failed to converge")
    return np.asarray(w.value).flatten()


def _erc_weights(cov: np.ndarray, *, log: Optional[list[str]] = None) -> np.ndarray:
    """Exact convex Equal Risk Contribution (Risk Parity) via Spinu (2013).

    Solves the strictly convex problem:
        min_{y > 0}  0.5 * y^T Sigma y - (1/n) * sum_i log(y_i)
    and normalizes w = y / sum(y), guaranteeing equal marginal risk
    contributions w_i (Sigma w)_i / (w^T Sigma w) = 1/n globally.
    """
    cov_psd = _nearest_psd(cov)
    n = cov_psd.shape[0]
    if n == 1:
        return np.array([1.0], dtype=float)
    diag_scale = max(float(np.max(np.diag(cov_psd))), 1e-12)
    cov_pd = cov_psd + np.eye(n) * (1e-10 * diag_scale)
    y = cp.Variable(n, pos=True)
    prob = cp.Problem(
        cp.Minimize(0.5 * cp.quad_form(y, cp.psd_wrap(cov_pd)) - (1.0 / n) * cp.sum(cp.log(y)))
    )
    _solve(prob, log)
    if y.value is None:
        raise ValueError("erc optimization failed to converge")
    raw = np.asarray(y.value, dtype=float).flatten()
    if raw.sum() <= 0.0 or not np.all(np.isfinite(raw)):
        raise ValueError("erc optimization produced non-positive weights")
    return raw / raw.sum()


def _max_sharpe(
    mu: np.ndarray,
    cov: np.ndarray,
    rf: float,
    *,
    log: Optional[list[str]] = None,
) -> np.ndarray:
    """Tangency portfolio: min y'Σy s.t. (mu-rf)'y = 1, y>=0; then normalize."""
    n = len(mu)
    excess = mu - rf
    if (excess <= 0).all():
        raise ValueError("max_sharpe undefined when all expected returns <= risk-free rate")
    cov_psd = _nearest_psd(cov)
    y = cp.Variable(n)
    prob = cp.Problem(
        cp.Minimize(cp.quad_form(y, cp.psd_wrap(cov_psd))),
        [excess @ y == 1, y >= 0],
    )
    _solve(prob, log)
    if y.value is None:
        raise ValueError("max_sharpe optimization failed to converge")
    raw = np.asarray(y.value).flatten()
    if raw.sum() <= 0 or not np.all(np.isfinite(raw)):
        raise ValueError("max_sharpe undefined: tangency weights sum to non-positive")
    return raw / raw.sum()


def _min_cvar(
    returns: pd.DataFrame,
    beta: float = 0.95,
    *,
    log: Optional[list[str]] = None,
    use_rust: bool = True,
    solver_used: Optional[list[str]] = None,
    lp_solver: str = "highs",
    current_weights_vec: Optional[np.ndarray] = None,
    max_turnover: Optional[float] = None,
    turnover_penalty_bps: Optional[float] = None,
) -> np.ndarray:
    """Rockafellar-Uryasev Minimum-CVaR optimization.

    When `use_rust=True`, tries the fast approximate Rust subgradient solver
    first (recording `solver_used="rust/finengine_core"` without spoofing
    `cp.OPTIMAL` in `log`). `optimize()` passes `use_rust=False` so published
    allocations solve the exact CVXPY/Clarabel LP with truthful solver and
    `problem_status` attribution.
    """
    clean = returns.replace([np.inf, -np.inf], np.nan).dropna(how="any")
    if len(clean) < 2:
        raise ValueError(
            "min_cvar requires at least 2 complete finite return rows across all assets"
        )
    scenarios = clean.to_numpy(dtype=float)  # (T, N)
    t_len, n = scenarios.shape

    has_turnover = current_weights_vec is not None and (
        max_turnover is not None
        or (turnover_penalty_bps is not None and float(turnover_penalty_bps) > 0.0)
    )

    # Rust-first path (skipped when caller disables it, turnover constraints apply, or tests monkeypatch cp.Problem.solve)
    if (
        use_rust
        and not has_turnover
        and cp.Problem.solve is _ORIG_CVXPY_PROBLEM_SOLVE
        and rust_accel.is_rust_available()
        and 0.0 < float(beta) < 1.0
    ):
        try:
            rust_raw = rust_accel.min_cvar_weights(
                scenarios,
                confidence=float(beta),
                max_weight=1.0,
                n_iters=200,
            )
            w_rust = np.asarray(rust_raw, dtype=float).flatten()
            if (
                w_rust.shape == (n,)
                and bool(np.isfinite(w_rust).all())
                and bool((w_rust >= -1e-9).all())
                and bool((w_rust <= 1.0 + 1e-9).all())
            ):
                w_rust = np.clip(w_rust, 0.0, 1.0)
                total = float(w_rust.sum())
                if np.isfinite(total) and abs(total - 1.0) <= 1e-6 and total > 0.0:
                    w_rust = w_rust / total
                    if solver_used is not None:
                        solver_used.append("rust/finengine_core")
                    return w_rust
        except Exception as exc:
            logger.debug("Rust min_cvar_weights fallback to cvxpy: %s", exc)

    w = cp.Variable(n)
    alpha = cp.Variable()  # VaR of loss is free (can be > 0); neg=True cuts off positive-loss VaR
    z = cp.Variable(t_len, nonneg=True)
    loss = -(scenarios @ w)             # daily portfolio losses (positive = loss)
    cvar_obj: Any = alpha + (1.0 / ((1 - beta) * t_len)) * cp.sum(z)
    cvar_constraints: list[Any] = [z >= loss - alpha, cp.sum(w) == 1, w >= 0]
    if current_weights_vec is not None:
        if max_turnover is not None:
            cvar_constraints.append(cp.norm1(w - current_weights_vec) <= 2.0 * float(max_turnover))
        if turnover_penalty_bps is not None and float(turnover_penalty_bps) > 0.0:
            cvar_obj = cvar_obj + (float(turnover_penalty_bps) / 10_000.0) * 0.5 * cp.norm1(
                w - current_weights_vec
            )
    prob = cp.Problem(cp.Minimize(cvar_obj), cvar_constraints)
    if lp_solver not in LP_SOLVERS:
        raise ValueError(
            f"Unknown lp_solver '{lp_solver}'. Choose from {list(LP_SOLVERS)}"
        )
    if lp_solver == "highs":
        candidates = (
            ("cvxpy/highs", cp.HIGHS),
            ("cvxpy/clarabel", cp.CLARABEL),
            ("cvxpy/scs", cp.SCS),
        )
    elif lp_solver == "clarabel":
        candidates = (("cvxpy/clarabel", cp.CLARABEL),)
    else:
        candidates = (("cvxpy/scs", cp.SCS),)

    installed = (
        set(cp.installed_solvers())
        if (len(candidates) > 1 and cp.Problem.solve is _ORIG_CVXPY_PROBLEM_SOLVE)
        else None
    )
    last_err: Optional[ValueError] = None
    for label, solver_const in candidates:
        if installed is not None and solver_const not in installed:
            continue
        try:
            _solve(prob, log, solver=solver_const)
            if w.value is None:
                last_err = ValueError("min_cvar optimization failed to converge")
                continue
            if solver_used is not None:
                solver_used.append(label)
            return np.asarray(w.value).flatten()
        except ValueError as exc:
            last_err = exc
            if len(candidates) == 1:
                raise
            logger.debug("min_cvar solver %s fallback: %s", label, exc)

    raise last_err or ValueError("min_cvar optimization failed to converge")


def _validate_view_confidence(value: Any, label: str = "view") -> float:
    """Validate an Idzorek (2005) per-view confidence in (0, 1]."""
    try:
        conf = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid {label} confidence {value!r}: must be a finite float in (0, 1]"
        ) from exc
    if not np.isfinite(conf) or conf <= 0.0 or conf > 1.0:
        raise ValueError(
            f"Invalid {label} confidence {value!r}: must be in (0, 1]"
        )
    return conf


def _black_litterman_posterior(
    cov_ann: np.ndarray,
    pi: np.ndarray,
    P: np.ndarray,
    Q: np.ndarray,
    tau: float,
    confidences: Optional[np.ndarray] = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Blended posterior (mu_bl, cov_bl) from a prior and a set of views.

    He-Litterman predictive return covariance:
        M = [(tau * Sigma)^-1 + P' Omega^-1 P]^-1
          = tau * Sigma - tau * Sigma P' (P tau Sigma P' + Omega)^-1 P tau * Sigma
        cov_bl = Sigma + M
               = (1 + tau) * Sigma - tau^2 * Sigma P' (P tau Sigma P' + Omega)^-1 P Sigma

    When ``confidences`` is provided (Idzorek 2005), each view ``k`` with
    confidence ``c_k in (0, 1]`` calibrates
    ``Omega_kk = ((1 - c_k) / c_k) * (P tau Sigma P^T)_kk`` (clamped at
    ``1e-10`` when ``c_k == 1.0`` for numerical stability).
    """
    if not np.isfinite(tau) or tau < 0.0:
        raise ValueError(f"tau must be finite and non-negative, got {tau!r}")
    tau_sigma = tau * cov_ann
    base_diag = np.diag(P @ tau_sigma @ P.T)
    if confidences is None:
        omega_diag = np.clip(base_diag, 1e-6, None)
    else:
        conf_arr = np.asarray(confidences, dtype=float).reshape(-1)
        if conf_arr.shape != (len(Q),):
            raise ValueError(
                f"confidences length ({conf_arr.shape[0]}) must match number of views ({len(Q)})"
            )
        omega_vals = np.empty(len(Q), dtype=float)
        for idx, c_val in enumerate(conf_arr):
            c_k = _validate_view_confidence(c_val, label=f"view[{idx}]")
            raw_omega = ((1.0 - c_k) / c_k) * float(base_diag[idx])
            omega_vals[idx] = max(raw_omega, 1e-10)
        omega_diag = omega_vals
    Omega = np.diag(omega_diag)

    inner = P @ tau_sigma @ P.T + Omega
    inv_inner = np.linalg.pinv(inner)
    mu_bl = pi + (tau_sigma @ P.T @ inv_inner @ (Q - P @ pi))
    posterior_mean_cov = tau_sigma - (tau_sigma @ P.T @ inv_inner @ P @ tau_sigma)
    cov_bl = cov_ann + posterior_mean_cov
    return mu_bl, cov_bl


def _black_litterman_solved(
    returns: pd.DataFrame,
    views: Optional[Dict[str, float]] = None,
    relative_views: Optional[list[dict[str, Any]]] = None,
    risk_free_rate: float = 0.065,
    tau: float = 0.05,
    delta: float = 2.5,
    *,
    view_confidences: Optional[Dict[str, float]] = None,
    cov_estimator: str = "sample",
    log: Optional[list[str]] = None,
) -> tuple[np.ndarray, Dict[str, Any]]:
    """Black-Litterman Bayesian Portfolio Optimization.

    Returns `(weights, clip)` where `clip` is the evidence `_long_only_clip_block`
    publishes: whether the solver's own answer was modified before it became a
    published number, on which legs, by how much, and which branch produced it.

    THE POSTERIOR DOES NOT LEAVE THIS FUNCTION. The weights maximise the
    posterior Sharpe `(mu_bl @ w) / sqrt(w @ cov_bl @ w)`, and that is the
    only place `mu_bl` and `cov_bl` exist. `optimize()` does not rebind its
    `mu`/`cov` to them, so the `expected_sharpe` it publishes is a SAMPLE
    Sharpe, not this objective - which is why `black_litterman` is not in
    `SHARPE_OBJECTIVE_STRATEGIES` and `_objective_block` gives it its own
    wording. Do not "fix" that by re-deriving the posterior inside
    `optimize()`: a second derivation is a second code path for a published
    number, and it would go stale the moment a default moved. Plumbing the
    pair out of here is the only correct repair, and it changes the record's
    published return, volatility and Sharpe by more than the display step.

    - Implied equilibrium excess returns: Pi = delta * Sigma * w_mkt, where
      `w_mkt` is the synthetic equal-weight vector. EL-1: that vector is not a
      market portfolio and no caller can replace it -- `_black_litterman` and
      `optimize()` take no market caps, and `OptimizeRequest` sends none. It is
      disclosed in the payload via `_w_mkt_basis_block` rather than dressed up
      as an equilibrium.
    - EVERYTHING here is in EXCESS-return space. `Pi = delta * Sigma * w_mkt`
      is the Black-Litterman risk premium `E[R] - rf*1`, so no `rf` term
      appears in its construction and none is added afterwards; `mu_bl` is
      `Pi` plus a linear combination of `Q - P Pi`, hence also excess. QM-5:
      this function used to compute `mu_bl - risk_free_rate`, de-risking a
      second time and shifting the tangency direction by
      `Sigma^-1 (mu_bl - rf 1)`. `risk_free_rate` is consequently accepted for
      signature stability with `optimize()` but does NOT enter the tangency.
    - Views are read on the SAME convention. Express absolute-return views as
      view minus risk-free rate, e.g. an expected 15% return with rf=6% is
      passed as 0.09. Relative (long-short) view diffs are rf-invariant and
      need no adjustment. That conversion happens once, at the edge, when the
      view is written down - not again inside the posterior.
    - View uncertainty Omega = diag(P * (tau * Sigma) * P^T) (He-Litterman method)
    - Blended posterior parameters mu_bl and cov_bl (see
      `_black_litterman_posterior` for the covariance form)
    - Long-only tangency solution

    EL-2: the clip is measured, not assumed. `raw` is inspected BEFORE
    `np.clip` rewrites it, so the disclosure reports the solver's actual answer
    rather than the repaired one. QM-1 made this matter more: the corrected
    `cov_bl` is ~30x smaller than the inflated one it replaced, so `y` is
    larger in magnitude and the long-only constraint binds on books where it
    previously did not -- a bound leg is exactly where a solver can return a
    few 1e-11 of tolerance dust, which the clip then removed with no marker.

    The tangency solve goes through `_solve`, like every other one in this
    module. It used to call `prob.solve` directly, which meant it checked NEITHER
    `SolverError` (so this one strategy's solver crash escaped as a 500 while
    the other three returned 400) NOR `Problem.status`. A refused status is not
    an exception here: this function already owns a labelled fallback for a
    tangency answer it cannot use, and refusing the weights of the tangency
    portfolio and publishing the `_min_vol` answer under
    `min_vol_fallback_solver_failure` is the same refusal this module already
    speaks, rather than a new one invented for a new failure mode.
    """
    validated_confidences: Optional[Dict[str, float]] = None
    if view_confidences is not None:
        validated_confidences = {
            ticker: _validate_view_confidence(conf, label=f"view '{ticker}'")
            for ticker, conf in view_confidences.items()
        }

    mu_ann, cov_ann, assets = _as_matrices(returns, cov_estimator=cov_estimator)
    n = len(assets)
    asset_to_idx = {a: i for i, a in enumerate(assets)}

    # EL-1: prior market portfolio. This is an equal-weight SYNTHESIS over the
    # supplied legs, not a market portfolio, and nothing can override it here.
    # Published as `w_mkt_basis` by `optimize()`.
    w_mkt = np.ones(n) / n
    # Implied equilibrium excess returns
    pi = delta * (cov_ann @ w_mkt)

    p_rows = []
    q_vals = []
    conf_vals: list[float] = []
    has_custom_conf = False

    if views:
        for ticker, ret in views.items():
            if ticker in asset_to_idx:
                row = np.zeros(n)
                row[asset_to_idx[ticker]] = 1.0
                p_rows.append(row)
                q_vals.append(float(ret))
                if validated_confidences is not None and ticker in validated_confidences:
                    conf_vals.append(validated_confidences[ticker])
                    has_custom_conf = True
                else:
                    conf_vals.append(0.5)

    if relative_views:
        for idx, rview in enumerate(relative_views):
            long_t = rview.get("long")
            short_t = rview.get("short")
            diff = float(rview.get("diff", 0.0))
            if long_t in asset_to_idx and short_t in asset_to_idx:
                row = np.zeros(n)
                row[asset_to_idx[long_t]] = 1.0
                row[asset_to_idx[short_t]] = -1.0
                p_rows.append(row)
                q_vals.append(diff)
                if "confidence" in rview and rview["confidence"] is not None:
                    conf_vals.append(
                        _validate_view_confidence(
                            rview["confidence"], label=f"relative_views[{idx}]"
                        )
                    )
                    has_custom_conf = True
                else:
                    conf_vals.append(0.5)

    if p_rows:
        P = np.array(p_rows)
        Q = np.array(q_vals)
        conf_arg = np.array(conf_vals, dtype=float) if has_custom_conf else None
        mu_bl, cov_bl = _black_litterman_posterior(
            cov_ann, pi, P, Q, tau, confidences=conf_arg
        )
    else:
        mu_bl = pi
        cov_bl = cov_ann

    # QM-5: `mu_bl` is ALREADY excess, so `rf` is not subtracted here. The
    # normalisation `excess @ y == 1` only fixes the scale of y, and the
    # published weights are y/sum(y), so the scale never reaches the output.
    excess = mu_bl
    if (excess <= 0).all():
        return _min_vol(cov_bl, log=log), _clip_record(
            BL_PATH_NO_POSITIVE_EXCESS, None, assets
        )

    cov_bl_psd = _nearest_psd(cov_bl)
    y = cp.Variable(n)
    prob = cp.Problem(
        cp.Minimize(cp.quad_form(y, cp.psd_wrap(cov_bl_psd))),
        [excess @ y == 1, y >= 0],
    )
    # The checked helper, not `prob.solve`. A status it refuses - including
    # `optimal_inaccurate`, see `SOLVER_STATUS_ACCEPTED` - is a tangency answer
    # this service will not publish, and the labelled `_min_vol` fallback is how
    # it says so.
    try:
        _solve(prob, log)
    except ValueError:
        # The refused status itself stays in `log`; what the record publishes
        # about it is `solution_path` below plus `problem_status` from the
        # fallback solve that produced these weights.
        return _min_vol(cov_bl, log=log), _clip_record(
            BL_PATH_SOLVER_FAILURE, None, assets
        )
    # `np.isnan` alone let a `-inf` through, and `np.clip(-inf, 0, None)` is
    # 0.0 -- so a diverged solver would have had its answer quietly turned into
    # a zero weight here. `isfinite` keeps the NaN behaviour identical and adds
    # the infinities, which fall back to `_min_vol` and are reported as such.
    if y.value is None or not np.isfinite(y.value).all():
        return _min_vol(cov_bl, log=log), _clip_record(
            BL_PATH_SOLVER_FAILURE, None, assets
        )

    raw = np.asarray(y.value).flatten()
    # EL-2: measure the solver's answer BEFORE repairing it. `raw < 0` is the
    # test that a leg was actually negative -- not a tolerance guess -- so
    # `applied` cannot claim a clip that did nothing, nor miss one that did.
    clip = _clip_record(BL_PATH_TANGENCY, raw, assets)
    total_raw = float(np.clip(raw, 0.0, None).sum())
    if total_raw <= 0:
        return _min_vol(cov_bl, log=log), _clip_record(
            BL_PATH_NONPOSITIVE_GROSS, raw, assets
        )
    # Unchanged arithmetic: the long-only bound is already a constraint of the
    # QP, so this only erases the solver's own tolerance dust. It stays because
    # the published contract is long-only -- but it is now reported.
    raw = np.clip(raw, 0.0, None)
    return raw / total_raw, clip


def _clip_record(
    solution_path: str,
    measured: Optional[np.ndarray],
    assets: list[str],
) -> Dict[str, Any]:
    """Evidence for `_long_only_clip_block`, read off the PRE-clip answer.

    `measured` is the vector the tangency solver actually returned, or `None`
    when no tangency answer exists (every `_min_vol` fallback branch). Passing
    `None` is what stops a fallback from being reported as though a solver had
    returned a negative weight and had it quietly clipped.
    """
    record = {
        "solution_path": solution_path,
        "applied": False,
        "clipped_legs": [],
        "max_clipped_weight": None,
        "max_effect_on_published_weight": None,
    }
    if measured is None:
        return record
    negatives = measured[measured < 0.0]
    gross = float(np.clip(measured, 0.0, None).sum())
    if negatives.size == 0 or not np.isfinite(gross) or gross <= 0:
        # Nothing was clipped into the published number. On the
        # nonpositive-gross branch the tangency answer WAS discarded, which
        # `solution_path` reports in its own right.
        return record
    record["applied"] = True
    # The WORST negative is `min`, not `max`: `negatives` holds negative
    # numbers, so its largest element is the one closest to zero and negating
    # it under-reports the repair by the ratio of the two magnitudes.
    worst = -float(negatives.min())
    record["max_clipped_weight"] = worst
    # The clipped magnitude was divided by the gross, so this is the most the
    # repair could move any single published weight.
    record["max_effect_on_published_weight"] = worst / gross
    record["clipped_legs"] = [
        assets[i] for i in np.flatnonzero(measured < 0.0)
    ]
    return record


def _black_litterman(
    returns: pd.DataFrame,
    views: Optional[Dict[str, float]] = None,
    relative_views: Optional[list[dict[str, Any]]] = None,
    risk_free_rate: float = 0.065,
    tau: float = 0.05,
    delta: float = 2.5,
    *,
    view_confidences: Optional[Dict[str, float]] = None,
    cov_estimator: str = "sample",
) -> np.ndarray:
    """The published weight vector alone; see `_black_litterman_solved`.

    Kept as the array-returning entry point so the quantitative gate in
    `tests/test_black_litterman_quant.py` pins the numbers through one contract.
    """
    weights, _clip = _black_litterman_solved(
        returns,
        views=views,
        relative_views=relative_views,
        risk_free_rate=risk_free_rate,
        tau=tau,
        delta=delta,
        view_confidences=view_confidences,
        cov_estimator=cov_estimator,
    )
    return weights


def optimize(
    returns: pd.DataFrame,
    strategy: str,
    risk_free_rate: float = 0.065,
    views: Optional[Dict[str, float]] = None,
    relative_views: Optional[list[dict[str, Any]]] = None,
    beta: float = 0.95,
    current_weights: Optional[Mapping[str, float]] = None,
    *,
    include_uncertainty: bool = True,
    cov_estimator: str = "sample",
    view_confidences: Optional[Dict[str, float]] = None,
    lp_solver: str = "highs",
    max_turnover: Optional[float] = None,
    turnover_penalty_bps: Optional[float] = None,
) -> Dict[str, Any]:
    """Run one strategy over a wide returns frame.

    Returns weights (normalized, long-only) plus ex-post diagnostics.
    Raises ValueError for unknown strategies or solver failures.

    PA-1: `assets` is never rebound. Every solver's output is funnelled through
    `_weight_vector` into `returns.columns` order, and the moments are then
    computed from that one vector, so the published moments are the moments of
    the published weights.

    PA-2: pass `current_weights` (the published book) to also score the
    incumbent on the SAME mu, cov and sample. Without it `current_portfolio` is
    `available: false` with a reason, because a Sharpe printed beside a
    recommendation with nothing to compare it against is not actionable.

    `excluded` / `excluded_reasons`: `hrp` cannot measure the distance between
    two legs that share fewer than two return rows, so rather than invent one
    it declines to cluster them. The declined legs are published here, at a
    weight of zero, because a holding may not leave the user's book silently.

    `beta` reaches only `min_cvar`, and `objective.cvar_beta` publishes the
    level actually solved at. No API caller can set it: `OptimizeRequest` has no
    beta field, so every `/optimize/run` request gets the 0.95 default below.

    `problem_status`: the cvxpy status of the solve whose answer these weights
    ARE. Every solve this call performs is appended to one local log by the
    checked `_solve`, and every fallback here solves after the answer it
    replaces, so the last entry is the one that was published. It is `None` for
    `hrp`, which runs no cvxpy solve - so `None` means "no solver ran", never
    "the solver did fine".
    """
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{strategy}'. Choose from {list(STRATEGIES)}")

    if cov_estimator == "sample":
        mu, cov, assets = _as_matrices(returns)
        cov_shrinkage: Optional[float] = None
    else:
        mu = returns.mean().values * TRADING_DAYS
        cov, cov_shrinkage = _estimate_covariance(returns, cov_estimator=cov_estimator)
        assets = list(returns.columns)
    excluded: list[str] = []
    excluded_reasons: Dict[str, str] = {}
    # Per-call, not module state: `optimize` runs in a threadpool, so a
    # module-level log would interleave statuses between concurrent books.
    solve_log: list[str] = []
    solver_used: list[str] = []
    # EL-2: only `black_litterman` rewrites a solver answer after the solve, so
    # only it produces clip evidence. `None` means "this strategy has no
    # post-solve clip", which `_long_only_clip_block` states rather than hides.
    bl_clip: Optional[Dict[str, Any]] = None
    if strategy == "hrp":
        # Keyed in scipy-linkage leaf order - deliberately NOT assumed to be
        # the column order. `_weight_vector` is what aligns it.
        solved: pd.Series = _hrp_weights(returns)
        _kept, excluded = measurable_clustering_universe(returns)
        if excluded:
            unmeasurable = unmeasurable_correlation_pairs(returns[assets])
            for ticker in excluded:
                bad = [p for p in unmeasurable if ticker in p.split("/")]
                excluded_reasons[ticker] = (
                    f"{UNMEASURABLE_CORRELATION_REASON}; left out of the HRP "
                    f"clustering with {', '.join(bad) if bad else 'the book'}"
                )
            # `_weight_vector` refuses a universe mismatch by design, so the
            # declined legs are put back HERE, at an explicit zero, rather than
            # by loosening that guard.
            solved = solved.reindex(assets).fillna(0.0)
    else:
        w_curr_vec: Optional[np.ndarray] = None
        if max_turnover is not None:
            if not np.isfinite(float(max_turnover)) or float(max_turnover) < 0.0 or float(max_turnover) > 1.0:
                raise ValueError("max_turnover must be a finite float in [0.0, 1.0]")
        if turnover_penalty_bps is not None:
            if not np.isfinite(float(turnover_penalty_bps)) or float(turnover_penalty_bps) < 0.0:
                raise ValueError("turnover_penalty_bps must be a finite non-negative float")
        if current_weights is not None and (max_turnover is not None or turnover_penalty_bps is not None):
            raw_curr = np.array([float(current_weights.get(a, 0.0)) for a in assets], dtype=float)
            if np.all(np.isfinite(raw_curr)) and float(raw_curr.sum()) > 0.0:
                w_curr_vec = np.clip(raw_curr, 0.0, None)
                w_curr_vec = w_curr_vec / float(w_curr_vec.sum())

        if strategy == "min_vol":
            solved = pd.Series(
                _min_vol(
                    cov,
                    log=solve_log,
                    current_weights_vec=w_curr_vec,
                    max_turnover=max_turnover,
                    turnover_penalty_bps=turnover_penalty_bps,
                ),
                index=assets,
            )
        elif strategy in ("erc", "risk_parity"):
            solved = pd.Series(_erc_weights(cov, log=solve_log), index=assets)
        elif strategy == "max_sharpe":
            solved = pd.Series(
                _max_sharpe(mu, cov, risk_free_rate, log=solve_log), index=assets
            )
        elif strategy == "black_litterman":
            # `_black_litterman_solved` also hands back the pre-clip solver
            # evidence, so the payload below can say whether these weights are
            # the solver's own answer. `_black_litterman` returns the array
            # alone and is kept for the quantitative gate.
            bl_weights, bl_clip = _black_litterman_solved(
                returns,
                views=views,
                relative_views=relative_views,
                risk_free_rate=risk_free_rate,
                view_confidences=view_confidences,
                cov_estimator=cov_estimator,
                log=solve_log,
            )
            solved = pd.Series(bl_weights, index=assets)
        else:
            solved = pd.Series(
                _min_cvar(
                    returns,
                    beta=beta,
                    log=solve_log,
                    use_rust=False,
                    solver_used=solver_used,
                    lp_solver=lp_solver,
                    current_weights_vec=w_curr_vec,
                    max_turnover=max_turnover,
                    turnover_penalty_bps=turnover_penalty_bps,
                ),
                index=assets,
            )

    w_vec = _weight_vector(solved, assets)
    w_vec = np.clip(w_vec, 0.0, None)
    gross = float(w_vec.sum())
    if not np.isfinite(gross) or gross <= 0.0:
        raise ValueError(f"{strategy} produced no positive gross exposure to normalize")
    w_vec = w_vec / gross

    moments = _moments(mu, cov, w_vec, risk_free_rate)

    return {
        "strategy": strategy,
        "cov_estimator": cov_estimator,
        "cov_shrinkage": cov_shrinkage,
        "weights": {a: round(float(x), WEIGHT_DECIMALS) for a, x in zip(assets, w_vec)},
        "expected_annual_return": _round_or_none(moments["expected_annual_return"], MOMENT_DECIMALS),
        "expected_annual_volatility": _round_or_none(moments["expected_annual_volatility"], MOMENT_DECIMALS),
        "expected_sharpe": _round_or_none(moments["expected_sharpe"], MOMENT_DECIMALS),
        "solver": (
            "hierarchical-bisection"
            if strategy == "hrp"
            else (solver_used[-1] if solver_used else "cvxpy/clarabel")
        ),
        # The cvxpy status of the solve these weights ARE, so a reader can see
        # which it was instead of inferring it from `solver`. `None` means no
        # cvxpy solve ran at all (`hrp`), never "the solve went well" - and the
        # only status that can appear here is one `_solve` accepted, so a
        # refused `optimal_inaccurate` can never be reported under this key.
        # Published on EVERY record, including `hrp`, so a consumer never has to
        # infer "no solver ran" from an absent key.
        "problem_status": solve_log[-1] if solve_log else None,
        "objective": _objective_block(strategy, cvar_beta=beta),
        # Which legs this strategy declined to reason about, and why. Empty for
        # every strategy but `hrp` today; published unconditionally so a
        # consumer never has to infer "nothing was dropped" from an absent key.
        "excluded": excluded,
        "excluded_reasons": excluded_reasons,
        # EL-1: the equilibrium prior behind `black_litterman` is a synthetic
        # equal-weight vector, not a market portfolio. Published for every
        # strategy so a consumer never has to infer "no market prior was used"
        # from an absent key.
        **_w_mkt_basis_block(strategy),
        # EL-2: whether the solver's answer was clipped before publication, on
        # which legs, and which branch produced these weights.
        "long_only_clip": _long_only_clip_block(strategy, bl_clip),
        "moments_basis": _moments_basis_block(returns, risk_free_rate, moments),
        # SI-5: the triple above is an ex-ante estimate from a fitted mu/cov,
        # not a measurement, so it carries the estimation error on that fit and
        # the sample it was fitted on. 170 rows is the number a reader needs in
        # order to judge an `expected_annual_return` of 0.16.
        "estimate_uncertainty": (
            optimizer_estimate_uncertainty(
                returns, w_vec, moments, risk_free_rate,
                scope=(
                    "optimizer moment triple: mu_annual and cov_annual estimated "
                    "from this record's return observations, re-scored on the "
                    "published weights on every resample"
                ),
            )
            if include_uncertainty
            else no_estimate_uncertainty("skipped_by_caller")
        ),
        "current_portfolio": (
            _current_portfolio_block(
                mu, cov, assets, moments, current_weights, risk_free_rate,
                returns_frame=returns,
            )
            if include_uncertainty
            else {"available": False, "reason": "skipped_by_caller"}
        ),
    }


def hrp_weights_fast(cov_matrix: list[list[float]], labels: list[str]) -> pd.Series:
    """Rust-accelerated Hierarchical Risk Parity weights from a finite covariance matrix."""
    from app.services import rust_accel

    weights = rust_accel.hrp_weights(cov_matrix)
    return pd.Series([float(w) for w in weights], index=labels, dtype=float)
