"""
Monte Carlo goal-probability engine.

Simulates portfolio value paths from historical return statistics and answers
one question: what is the probability of reaching a target value within a
horizon, and what does the distribution of outcomes look like?

Three engines:
- gbm       : Geometric Brownian Motion calibrated on historical mu/sigma.
              Smooth, fast, but assumes lognormal iid returns.
- student_t : GBM with Student-t innovations fitted to the historical daily
              returns (scipy.stats.t), then moment-matched back. Captures the
              fat tails Indian equity indices exhibit.
- bootstrap : Politis-Romano STATIONARY bootstrap via arch.bootstrap
              (already a dependency via GARCH forecasting). Preserves fat
              tails AND autocorrelation without parametric assumptions.
              Horizons longer than history chain consecutive resamples.

No new dependencies: numpy / scipy / arch only. Seeded for determinism in tests.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Dict, Any, Literal, Optional

import numpy as np
import pandas as pd
from arch.bootstrap import StationaryBootstrap
from scipy.stats import t as student_t

from app.services import rust_accel

TRADING_DAYS = 252
BLOCK_LENGTH = 21
DEFAULT_PATHS = 2000
MAX_PATHS = 20000
# Retained simulation-workload cap.  The public simulator still returns this
# many paths (subject to MAX_PATHS), but materialises them in bounded chunks.
MAX_PATH_ELEMENTS = 50_000_000
# Aggregate live-element budget for all path-sized intermediates.  A single
# path matrix is not a sufficient bound: GBM names several arrays and hstack
# briefly creates another one.
MAX_AGGREGATE_ELEMENTS = 50_000_000
# Keep each low-level path matrix small enough that the aggregate budget is
# useful in practice rather than merely theoretical.
MAX_CHUNK_ELEMENTS = 1_000_000
# Conservative upper bound used when sizing a chunk: shocks/increments/logs,
# the path matrix, and the transient hstack output.
PATH_LIVE_ARRAY_MULTIPLIER = 5
MIN_HIST_OBS = 60
METHODS = ("gbm", "student_t", "bootstrap")


def _steps(horizon_years: float) -> int:
    """Trading-day step count; int(round()) so float horizons don't TypeError."""
    return int(round(float(horizon_years) * TRADING_DAYS))


def _assert_bounded_low_level_chunk(num_paths: int, steps: int) -> None:
    """Prevent direct low-level helpers from recreating the old OOM path."""
    if num_paths <= 0 or steps <= 0:
        raise ValueError("simulation chunk must have positive paths and steps")
    if num_paths * (steps + 1) > MAX_CHUNK_ELEMENTS:
        raise ValueError(
            "low-level simulation chunk exceeds MAX_CHUNK_ELEMENTS; "
            "use simulate_goal for chunked execution"
        )


def _calibrate(portfolio_returns: pd.Series) -> tuple[float, float, np.ndarray]:
    """Annualized mu, sigma plus the raw daily returns array (dropna)."""
    r = pd.Series(portfolio_returns).replace([np.inf, -np.inf], np.nan).dropna()
    if len(r) < MIN_HIST_OBS:
        raise ValueError(
            f"Need at least {MIN_HIST_OBS} daily observations, got {len(r)}"
        )
    mu_annual = float(r.mean() * TRADING_DAYS)
    sigma_annual = float(r.std(ddof=1) * np.sqrt(TRADING_DAYS))
    return mu_annual, sigma_annual, r.to_numpy(dtype=float)


def _model_window(portfolio_returns: pd.Series) -> tuple[Optional[str], Optional[str]]:
    """(first, last) date-like labels of the USED calibration history.

    Only a DatetimeIndex (or an index whose labels are actual date objects)
    is accepted: a RangeIndex would otherwise be reinterpreted as
    nanoseconds since the epoch and publish a fabricated 1970 window. A
    non-date index is honestly reported as unavailable (None, None) rather
    than substituted with today's date. NaN rows are dropped first so the
    window matches the observations the model was actually calibrated on.
    """
    usable = pd.Series(portfolio_returns).replace([np.inf, -np.inf], np.nan).dropna()
    index = usable.index
    if len(index) == 0:
        return None, None
    labels = (index[0], index[-1])
    if not all(isinstance(label, (pd.Timestamp, np.datetime64, datetime, date)) for label in labels):
        return None, None
    try:
        parsed = [pd.Timestamp(label) for label in labels]
    except (TypeError, ValueError):
        return None, None
    if any(pd.isna(stamp) for stamp in parsed):
        return None, None
    return parsed[0].strftime("%Y-%m-%d"), parsed[1].strftime("%Y-%m-%d")


def _simulate_gbm(
    mu_annual: float,
    sigma_annual: float,
    initial_value: float,
    horizon_years: float,
    num_paths: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """(num_paths, horizon_years*252 + 1) value paths, column 0 = initial."""
    steps = _steps(horizon_years)
    _assert_bounded_low_level_chunk(num_paths, steps)
    dt = 1.0 / TRADING_DAYS
    drift = (mu_annual - 0.5 * sigma_annual**2) * dt
    diffusion = sigma_annual * np.sqrt(dt)
    shocks = rng.standard_normal((num_paths, steps))
    log_increments = drift + diffusion * shocks
    log_paths = np.cumsum(log_increments, axis=1)
    paths = initial_value * np.exp(log_paths)
    return np.hstack([np.full((num_paths, 1), initial_value), paths])


_DEFAULT_SIMULATE_GBM = _simulate_gbm


def _fit_student_t(
    daily_returns: np.ndarray,
) -> Optional[tuple[float, float, float]]:
    """Fit one Student-t innovation law for all simulation chunks.

    Returns ``None`` when the return series has zero dispersion (constant
    returns), where a Student-t MLE fit is degenerate.
    """
    if daily_returns.size == 0 or float(np.ptp(daily_returns)) <= 0.0:
        return None
    df_, loc_, scale_ = student_t.fit(daily_returns)
    df_f, loc_f, scale_f = float(df_), float(loc_), float(scale_)
    if not (np.isfinite(df_f) and np.isfinite(loc_f) and np.isfinite(scale_f) and scale_f > 0.0):
        return None
    return df_f, loc_f, scale_f


def _simulate_student_t(
    mu_annual: float,
    sigma_annual: float,
    daily_returns: np.ndarray,
    initial_value: float,
    horizon_years: float,
    num_paths: int,
    rng: np.random.Generator,
    fit_params: Optional[tuple[float, float, float]] = None,
) -> tuple[np.ndarray, Optional[float]]:
    """GBM with Student-t innovations fitted to history, moment-matched back.

    Moments use the ANALYTIC t formulas (not sample stats of the draws —
    a single extreme t draw would otherwise poison every z). Innovations are
    winsorized at +/-8 z and simple returns floored at -95% so log1p stays
    finite even when the fit lands near the Cauchy boundary.
    """
    steps = _steps(horizon_years)
    _assert_bounded_low_level_chunk(num_paths, steps)
    if float(np.ptp(daily_returns)) <= 0.0:
        const_ret = float(np.clip(daily_returns[0], -0.95, None))
        log_step = float(np.log1p(const_ret))
        step_idx = np.arange(1, steps + 1, dtype=float)
        row = initial_value * np.exp(log_step * step_idx)
        paths = np.empty((num_paths, steps + 1), dtype=float)
        paths[:, 0] = initial_value
        paths[:, 1:] = row
        return paths, None
    fitted = fit_params if fit_params is not None else _fit_student_t(daily_returns)
    if fitted is None:
        const_ret = float(np.clip(daily_returns.mean(), -0.95, None))
        log_step = float(np.log1p(const_ret))
        step_idx = np.arange(1, steps + 1, dtype=float)
        row = initial_value * np.exp(log_step * step_idx)
        paths = np.empty((num_paths, steps + 1), dtype=float)
        paths[:, 0] = initial_value
        paths[:, 1:] = row
        return paths, None
    df_, loc_, scale_ = fitted
    df_fit = float(max(df_, 2.1))  # variance undefined at df <= 2
    innov = student_t.rvs(df_fit, loc=loc_, scale=scale_,
                          size=(num_paths, steps), random_state=rng)
    from scipy import special as _sp_special

    analytic_std = scale_ * np.sqrt(df_fit / (df_fit - 2.0))
    clip_bound = 8.0
    z = np.clip((innov - loc_) / analytic_std, -clip_bound, clip_bound)
    # Exact analytical variance of winsorized standardized t_df variable so Var(z) == 1.0
    a_t = clip_bound * np.sqrt(df_fit / (df_fit - 2.0))
    win_var = (
        1.0
        - float(_sp_special.betainc(0.5 * (df_fit - 2.0), 1.5, df_fit / (df_fit + a_t * a_t)))
        + 2.0 * (clip_bound ** 2) * float(student_t.sf(a_t, df_fit))
    )
    if np.isfinite(win_var) and win_var > 0.0:
        z = z / np.sqrt(win_var)
    daily_sim = daily_returns.mean() + daily_returns.std(ddof=1) * z
    daily_sim = np.clip(daily_sim, -0.95, None)
    log_paths = np.cumsum(np.log1p(daily_sim), axis=1)
    paths = initial_value * np.exp(log_paths)
    return np.hstack([np.full((num_paths, 1), initial_value), paths]), float(df_)


def _simulate_bootstrap(
    daily_returns: np.ndarray,
    initial_value: float,
    horizon_years: float,
    num_paths: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Stationary bootstrap (arch.bootstrap); chains resamples for long horizons."""
    steps = _steps(horizon_years)
    _assert_bounded_low_level_chunk(num_paths, steps)
    data = np.asarray(daily_returns, dtype=float)
    draws_per_path = int(np.ceil(steps / data.size))
    # arch StationaryBootstrap takes an int seed on older versions — derive one
    # from the Generator instead of passing the Generator itself.
    bs = StationaryBootstrap(BLOCK_LENGTH, data, seed=int(rng.integers(0, 2**32 - 1)))
    gen = bs.bootstrap(num_paths * draws_per_path)
    paths = np.empty((num_paths, steps + 1))
    paths[:, 0] = initial_value
    for i in range(num_paths):
        chunks: list[np.ndarray] = []
        total = 0
        while total < steps:
            pos, _ = next(gen)
            arr = np.asarray(pos[0]).ravel()
            chunks.append(arr)
            total += arr.size
        seq = np.concatenate(chunks)[:steps]
        paths[i, 1:] = initial_value * np.cumprod(np.maximum(1.0 + seq, 0.0))
    return paths


def _checkpoint_steps(steps: int, checkpoints_per_year: int = 2) -> list[int]:
    """Return deterministic half-year (by default) checkpoint columns."""
    interval = max(1, TRADING_DAYS // max(1, checkpoints_per_year))
    checkpoints = list(range(0, steps + 1, interval))
    if not checkpoints or checkpoints[-1] != steps:
        checkpoints.append(steps)
    return checkpoints


def _chunk_path_count(num_paths: int, steps: int) -> int:
    """Choose a path count whose live intermediates fit both budgets."""
    path_cap = max(
        1,
        MAX_AGGREGATE_ELEMENTS
        // max(1, steps * PATH_LIVE_ARRAY_MULTIPLIER),
    )
    chunk_cap = max(1, MAX_CHUNK_ELEMENTS // max(1, steps + 1))
    return max(1, min(int(num_paths), path_cap, chunk_cap))


def _fan_from_checkpoints(
    checkpoint_values: np.ndarray,
    checkpoint_steps: list[int],
) -> list[Dict[str, float]]:
    """Build the percentile fan from retained checkpoint columns only."""
    fan: list[Dict[str, float]] = []
    for column, step in enumerate(checkpoint_steps):
        p = np.percentile(checkpoint_values[:, column], [5, 25, 50, 75, 95])
        fan.append(
            {
                "year": round(step / TRADING_DAYS, 2),
                "p5": round(float(p[0]), 2),
                "p25": round(float(p[1]), 2),
                "p50": round(float(p[2]), 2),
                "p75": round(float(p[3]), 2),
                "p95": round(float(p[4]), 2),
            }
        )
    return fan


def _simulate_bounded_checkpoints(
    mu_annual: float,
    sigma_annual: float,
    daily: np.ndarray,
    initial_value: float,
    horizon_years: float,
    num_paths: int,
    method: str,
    rng: np.random.Generator,
    student_fit: Optional[tuple[float, float, float]] = None,
) -> tuple[np.ndarray, np.ndarray, list[int], int]:
    """Run a method in bounded chunks and retain only fan/terminal columns."""
    steps = _steps(horizon_years)
    checkpoint_steps = _checkpoint_steps(steps)
    chunk_paths = _chunk_path_count(num_paths, steps)
    terminal = np.empty(num_paths, dtype=float)
    checkpoint_values = np.empty((num_paths, len(checkpoint_steps)), dtype=float)
    if method == "student_t" and student_fit is None:
        student_fit = _fit_student_t(daily)

    for start in range(0, num_paths, chunk_paths):
        count = min(chunk_paths, num_paths - start)
        if (
            method == "gbm"
            and _simulate_gbm is _DEFAULT_SIMULATE_GBM
            and rust_accel.is_rust_available()
        ):
            _assert_bounded_low_level_chunk(count, steps)
            shocks = rng.standard_normal((count, steps))
            chunk_terminal, chunk_cp = rust_accel.simulate_gbm_checkpoints(
                mu_annual,
                sigma_annual,
                initial_value,
                1.0 / TRADING_DAYS,
                steps,
                shocks,
                count,
                checkpoint_steps,
            )
            if not (np.isfinite(chunk_terminal).all() and np.isfinite(chunk_cp).all()):
                raise ValueError("gbm simulation returned non-finite path values")
            stop = start + count
            terminal[start:stop] = chunk_terminal
            checkpoint_values[start:stop, :] = chunk_cp
            del shocks, chunk_terminal, chunk_cp
            continue
        if method == "gbm":
            paths = _simulate_gbm(
                mu_annual, sigma_annual, initial_value, horizon_years, count, rng
            )
        elif method == "student_t":
            paths, _ = _simulate_student_t(
                mu_annual,
                sigma_annual,
                daily,
                initial_value,
                horizon_years,
                count,
                rng,
                fit_params=student_fit,
            )
        else:
            paths = _simulate_bootstrap(
                daily, initial_value, horizon_years, count, rng
            )

        expected_shape = (count, steps + 1)
        if paths.shape != expected_shape:
            # Keep deterministic test doubles and third-party adapters from
            # accidentally reintroducing an unbounded allocation: a one-row
            # result is broadcast only inside this bounded view.
            if paths.ndim == 2 and paths.shape[0] == 1:
                paths = np.broadcast_to(paths[0], expected_shape)
            else:
                raise ValueError(
                    f"{method} simulation returned {paths.shape}, expected {expected_shape}"
                )
        if not np.isfinite(paths).all():
            raise ValueError(f"{method} simulation returned non-finite path values")

        stop = start + count
        terminal[start:stop] = paths[:, -1]
        for column, step in enumerate(checkpoint_steps):
            checkpoint_values[start:stop, column] = paths[:, step]
        # Drop the reference before the next chunk is allocated.
        del paths

    return terminal, checkpoint_values, checkpoint_steps, chunk_paths


def _fan_from_paths(
    paths: np.ndarray, checkpoints_per_year: int = 2
) -> list[Dict[str, float]]:
    """Percentile fan at half-year checkpoints."""
    checkpoints = list(range(0, paths.shape[1], max(1, TRADING_DAYS // checkpoints_per_year)))
    if checkpoints[-1] != paths.shape[1] - 1:
        checkpoints.append(paths.shape[1] - 1)
    fan = []
    for step in checkpoints:
        p = np.percentile(paths[:, step], [5, 25, 50, 75, 95])
        fan.append(
            {
                "year": round(step / TRADING_DAYS, 2),
                "p5": round(float(p[0]), 2),
                "p25": round(float(p[1]), 2),
                "p50": round(float(p[2]), 2),
                "p75": round(float(p[3]), 2),
                "p95": round(float(p[4]), 2),
            }
        )
    return fan


def simulate_goal(
    portfolio_returns: pd.Series,
    initial_value: float,
    target_value: float,
    horizon_years: float,
    method: str = "gbm",
    num_paths: int = DEFAULT_PATHS,
    seed: Optional[int] = None,
) -> Dict[str, Any]:
    """Run a bounded, checkpointed goal simulation.

    The effective path count retains the historical per-workload cap, while
    path matrices are generated in chunks and discarded after their terminal
    and fan checkpoint columns are copied.  This keeps aggregate live memory
    bounded for long horizons without changing the seeded output contract.
    """
    try:
        initial_value = float(initial_value)
        target_value = float(target_value)
        horizon_years = float(horizon_years)
        requested_paths = int(num_paths)
    except (TypeError, ValueError) as exc:
        raise ValueError("simulation inputs must be finite numbers") from exc
    if not np.isfinite(initial_value) or initial_value <= 0:
        raise ValueError("initial_value must be positive")
    if not np.isfinite(target_value) or target_value <= 0:
        raise ValueError("target_value must be positive")
    if not np.isfinite(horizon_years) or horizon_years < 1 or horizon_years > 40:
        raise ValueError("horizon_years must be between 1 and 40")
    if method not in METHODS:
        raise ValueError(f"method must be one of {list(METHODS)}")
    if requested_paths < 1:
        raise ValueError("num_paths must be positive")

    steps = _steps(horizon_years)
    retained_cap = max(100, MAX_PATH_ELEMENTS // max(steps, 1))
    num_paths = max(100, min(requested_paths, MAX_PATHS, retained_cap))

    mu_annual, sigma_annual, daily = _calibrate(portfolio_returns)
    rng = np.random.default_rng(seed)
    student_fit = _fit_student_t(daily) if method == "student_t" else None
    terminal, checkpoint_values, checkpoint_steps, chunk_paths = _simulate_bounded_checkpoints(
        mu_annual,
        sigma_annual,
        daily,
        initial_value,
        horizon_years,
        num_paths,
        method,
        rng,
        student_fit=student_fit,
    )
    student_t_df = student_fit[0] if student_fit is not None else None

    prob_success = float(np.mean(terminal >= target_value))
    failing = terminal[terminal < target_value]
    expected_shortfall = (
        round(float(failing.mean() - target_value), 2) if len(failing) else 0.0
    )
    p5, p25, p50, p75, p95 = np.percentile(terminal, [5, 25, 50, 75, 95])
    model_window_start, model_window_end = _model_window(portfolio_returns)

    return {
        "method": method,
        "initial_value": round(float(initial_value), 2),
        "target_value": round(float(target_value), 2),
        "horizon_years": horizon_years,
        "num_paths": num_paths,
        "prob_success": round(prob_success, 4),
        # --- Success semantics (V3-11) ---------------------------------
        # `prob_success` is a TERMINAL statistic: the share of paths whose
        # last value clears the target. It is NOT the probability of touching
        # the target at any point along the path, which is a strictly larger
        # number for an unconstrained path set.
        "success_definition": "terminal_wealth_above_target",
        "success_definition_detail": (
            "prob_success is the fraction of simulated paths whose TERMINAL "
            f"value at the end of the {horizon_years}-year horizon is greater "
            "than or equal to target_value. It is NOT the probability of "
            "touching the target at any point along the path: a path that "
            "crosses the target mid-horizon and finishes below it is counted "
            "as a failure here, so this figure is a lower bound on any "
            "path-touch probability."
        ),
        "prob_success_units": "fraction_of_paths_0_to_1",
        # --- Terminal percentile basis -----------------------------------
        # `terminal_percentiles` and `prob_success` are two summaries of ONE
        # array: the terminal values of the same `num_paths` simulated paths,
        # from the same rng under the same seed, with no resample and no
        # re-draw between them.  The basis is declared because it is not
        # recoverable by inspection -- `method` reads like a parametric law,
        # and a reader has no way to tell a fitted quantile from an empirical
        # one without being told, which is how a correct pair of figures gets
        # read as a contradiction.
        "terminal_percentiles_basis": (
            "empirical_quantiles_of_simulated_terminal_paths"
        ),
        "terminal_percentiles_basis_detail": (
            "terminal_percentiles and prob_success are two summaries of ONE "
            f"array: the terminal values of the same {num_paths} simulated "
            "paths, drawn from one rng under one seed, with no resample, no "
            "re-draw and no filtered subset between them. `method` names the "
            "innovation law the PATHS were drawn from (for student_t, a "
            "Student-t fit to the daily returns, moment-matched back); it is "
            "NOT a parametric fit of these percentiles, so p95 here is the "
            "empirical upper tail of the simulated paths, not a fitted "
            "quantile. Each level is a numpy percentile of that same array "
            "under linear interpolation between neighbouring order "
            "statistics, so it sits within one path of the corresponding "
            "order statistic. A reader can therefore bracket the figure "
            "beside it rather than guess, and the strongest bracket this table "
            "supports is the one to use. A published level whose value is AT OR "
            "ABOVE target_value puts a FLOOR under prob_success: at most that "
            "level's percentage of the mass is strictly below it, so at least "
            "1 - level/100 of the mass is at or above it and therefore at or "
            "above the target; the SMALLEST such level gives the tightest "
            "floor. Symmetrically, a published level whose value is BELOW "
            "target_value puts a CEILING on prob_success: at least that level's "
            "percentage of the mass is at or below it and therefore falls short "
            "of the target, so at most 1 - level/100 of the mass clears it; the "
            "LARGEST such level gives the tightest ceiling. So prob_success "
            "lies in [1 - smallest_clearing_level/100, 1 - largest_short_level"
            "/100], each edge widened outward by one path of the mass "
            "(1/num_paths) for the interpolation above. Where no level falls "
            "short of the target the bracket has no ceiling, and where no level "
            "reaches it the bracket has no floor; those two are the only shapes "
            "in which either edge is absent."
        ),
        # `annualized` describes the calibrated inputs only; the simulated
        # wealth levels are nominal currency amounts, not annualized rates.
        "annualized": True,
        "annualization_basis": "trading_days_per_year_252",
        "annualized_fields": ["historical_mu_annual", "historical_sigma_annual"],
        # --- Model provenance -------------------------------------------
        "model_observations": int(len(daily)),
        "model_minimum_observations": MIN_HIST_OBS,
        "model_window_start": model_window_start,
        "model_as_of": model_window_end,
        "terminal_percentiles": {
            "p5": round(float(p5), 2),
            "p25": round(float(p25), 2),
            "p50": round(float(p50), 2),
            "p75": round(float(p75), 2),
            "p95": round(float(p95), 2),
        },
        "fan": _fan_from_checkpoints(checkpoint_values, checkpoint_steps),
        "expected_shortfall_vs_target": expected_shortfall,
        # The set the mean above was taken over. Without it the 0.0 is
        # indistinguishable from "missed by nothing": the conditioning set is
        # empty when every path clears the target, and its mean is undefined.
        "expected_shortfall_paths_failing": int(len(failing)),
        "historical_mu_annual": round(mu_annual, 4),
        "historical_sigma_annual": round(sigma_annual, 4),
        "student_t_df": round(student_t_df, 2) if student_t_df is not None else None,
        "memory_budget_elements": MAX_AGGREGATE_ELEMENTS,
        "chunk_size_paths": int(chunk_paths),
        "checkpoint_count": int(len(checkpoint_steps)),
        "disclaimer": "Probabilities are model estimates from historical data; not investment advice.",
    }


def _project_nearest_psd(cov_matrix: list[list[float]]) -> list[list[float]]:
    """Project a symmetric matrix to the nearest positive semi-definite matrix."""
    arr = np.asarray(cov_matrix, dtype=float)
    if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[0] != arr.shape[1]:
        return cov_matrix
    if not np.all(np.isfinite(arr)):
        return cov_matrix
    sym = 0.5 * (arr + arr.T)
    eigvals, eigvecs = np.linalg.eigh(sym)
    if float(np.min(eigvals)) >= 1e-12:
        return sym.tolist()
    clipped = np.maximum(eigvals, 1e-10)
    proj = (eigvecs * clipped) @ eigvecs.T
    proj = 0.5 * (proj + proj.T)
    return proj.tolist()


def simulate_correlated_portfolio_stress(
    weights: list[float],
    mean_returns: list[float],
    cov_matrix: list[list[float]],
    n_paths: int = 5000,
    horizon_days: int = 252,
    seed: int = 42,
) -> Dict[str, float]:
    """Rust rayon-parallel Cholesky-correlated multi-asset GBM stress distribution."""
    from app.services import rust_accel

    cov_psd = _project_nearest_psd(cov_matrix)

    p5, p25, p50, p75, p95, es95 = rust_accel.monte_carlo_stress_paths(
        weights,
        mean_returns,
        cov_psd,
        int(n_paths),
        int(horizon_days),
        int(seed),
    )
    return {
        "p5": float(p5),
        "p25": float(p25),
        "p50": float(p50),
        "p75": float(p75),
        "p95": float(p95),
        "expected_shortfall_95": float(es95),
    }


def _resolve_macro_assumptions(
    inflation_pct: float | None,
    lake: Any,
    warnings: list[str],
) -> tuple[float, str, float | None, str]:
    """Resolve India CPI inflation and 10Y G-Sec yield from bfinance LakeClient."""
    lake_client = lake
    if lake_client is None:
        try:
            from bfinance.lake.client import default_lake

            lake_client = default_lake()
        except Exception:
            lake_client = None

    # 1. CPI inflation
    if inflation_pct is not None:
        resolved_inflation = float(inflation_pct)
        inflation_source = "user_override"
    else:
        resolved_inflation = 6.0
        inflation_source = "default_6pct_fallback"
        found_cpi = False
        if lake_client is not None:
            try:
                cpi_df = lake_client.cpi_inflation()
                if (
                    isinstance(cpi_df, pd.DataFrame)
                    and not cpi_df.empty
                    and "yoy_inflation_pct" in cpi_df.columns
                ):
                    vals = pd.to_numeric(cpi_df["yoy_inflation_pct"], errors="coerce")
                    vals = vals[np.isfinite(vals)]
                    if not vals.empty:
                        resolved_inflation = float(vals.iloc[-1])
                        inflation_source = "mospi_cpi_lake"
                        found_cpi = True
            except Exception:
                found_cpi = False
        if not found_cpi:
            warnings.append(
                "MoSPI CPI inflation data unavailable in lake; defaulted to 6.0%."
            )

    # 2. 10Y G-Sec yield (FBIL sovereign yield curve)
    risk_free_rate_pct: float | None = None
    risk_free_source = "unavailable"
    if lake_client is not None:
        try:
            yc_df = lake_client.sovereign_yield_curve()
            if isinstance(yc_df, pd.DataFrame) and not yc_df.empty:
                sub = yc_df
                if "tenor" in sub.columns:
                    mask_10y = (
                        sub["tenor"].astype(str).str.strip().str.upper() == "10Y"
                    )
                    sub = sub.loc[mask_10y]
                elif "tenor_years" in sub.columns:
                    ty = pd.to_numeric(sub["tenor_years"], errors="coerce")
                    sub = sub.loc[np.isclose(ty, 10.0, atol=1e-6)]
                if not sub.empty:
                    if "date" in sub.columns:
                        sub = sub.assign(
                            _sort_dt=pd.to_datetime(sub["date"], errors="coerce")
                        ).sort_values("_sort_dt", kind="stable")
                    yield_col = (
                        "yield_pct"
                        if "yield_pct" in sub.columns
                        else ("yield" if "yield" in sub.columns else None)
                    )
                    if yield_col is not None:
                        y_vals = pd.to_numeric(sub[yield_col], errors="coerce")
                        y_vals = y_vals[np.isfinite(y_vals)]
                        if not y_vals.empty:
                            risk_free_rate_pct = round(float(y_vals.iloc[-1]), 4)
                            risk_free_source = "fbil_yield_curve_lake"
        except Exception:
            risk_free_rate_pct = None
            risk_free_source = "unavailable"

    return resolved_inflation, inflation_source, risk_free_rate_pct, risk_free_source


def simulate_real_post_tax_goal(
    initial_corpus_inr: float = 0.0,
    monthly_sip_inr: float = 25000.0,
    annual_step_up_pct: float = 0.0,
    horizon_years: int = 15,
    target_goal_today_inr: float = 10_000_000.0,
    expected_annual_return_pct: float = 12.0,
    annual_volatility_pct: float = 15.0,
    inflation_pct: float | None = None,
    apply_indian_ltcg_tax: bool = True,
    ltcg_rate_pct: float = 12.5,
    ltcg_annual_exemption_inr: float = 125_000.0,
    n_simulations: int = 2000,
    seed: int | None = None,
    lake: Any = None,
    innovation_dist: Literal["normal", "student_t"] = "normal",
) -> Dict[str, Any]:
    """Inflation-adjusted, post-Indian-LTCG Monte Carlo goal-planning simulator.

    Models monthly Geometric Brownian Motion with annual step-up SIP
    contributions, post-Budget 2024 Indian equity LTCG taxation (default 12.5%
    above Rs 1.25L annual exemption), real purchasing-power deflation using
    MoSPI CPI from bfinance LakeClient (or user override), and binary-search
    sizing for the starting monthly SIP needed to reach 80% success probability.
    """
    try:
        initial_corpus = float(initial_corpus_inr)
        monthly_sip = float(monthly_sip_inr)
        step_up_pct = float(annual_step_up_pct)
        horizon = int(horizon_years)
        target_today = float(target_goal_today_inr)
        exp_return_pct = float(expected_annual_return_pct)
        ann_vol_pct = float(annual_volatility_pct)
        ltcg_rate = float(ltcg_rate_pct)
        ltcg_exemption = float(ltcg_annual_exemption_inr)
        requested_sims = int(n_simulations)
    except (TypeError, ValueError) as exc:
        raise ValueError("goal planner inputs must be finite numbers") from exc

    if isinstance(horizon_years, bool) or horizon < 1 or horizon > 50:
        raise ValueError("horizon_years must be an integer between 1 and 50")
    if not np.isfinite(initial_corpus) or initial_corpus < 0.0:
        raise ValueError("initial_corpus_inr must be non-negative")
    if not np.isfinite(monthly_sip) or monthly_sip < 0.0:
        raise ValueError("monthly_sip_inr must be non-negative")
    if not np.isfinite(step_up_pct) or step_up_pct < 0.0:
        raise ValueError("annual_step_up_pct must be non-negative")
    if not np.isfinite(target_today) or target_today <= 0.0:
        raise ValueError("target_goal_today_inr must be positive")
    if not np.isfinite(exp_return_pct) or exp_return_pct <= -100.0:
        raise ValueError("expected_annual_return_pct must be finite and greater than -100.0")
    if innovation_dist not in ("normal", "student_t"):
        raise ValueError("innovation_dist must be 'normal' or 'student_t'")
    if not np.isfinite(ann_vol_pct) or ann_vol_pct < 0.0:
        raise ValueError("annual_volatility_pct must be non-negative")
    if not np.isfinite(ltcg_rate) or ltcg_rate < 0.0 or ltcg_rate > 100.0:
        raise ValueError("ltcg_rate_pct must be between 0 and 100")
    if not np.isfinite(ltcg_exemption) or ltcg_exemption < 0.0:
        raise ValueError("ltcg_annual_exemption_inr must be non-negative")
    if requested_sims < 1:
        raise ValueError("n_simulations must be positive")
    if inflation_pct is not None:
        try:
            infl_val = float(inflation_pct)
        except (TypeError, ValueError) as exc:
            raise ValueError("inflation_pct must be finite and greater than -100.0") from exc
        if not np.isfinite(infl_val) or infl_val <= -100.0:
            raise ValueError("inflation_pct must be finite and greater than -100.0")

    n_sims = min(requested_sims, 10_000)
    warnings: list[str] = []
    (
        resolved_inflation_pct,
        inflation_source,
        risk_free_rate_pct,
        risk_free_source,
    ) = _resolve_macro_assumptions(inflation_pct, lake, warnings)
    if not np.isfinite(resolved_inflation_pct) or resolved_inflation_pct <= -100.0:
        raise ValueError("inflation_pct must be finite and greater than -100.0")

    total_months = horizon * 12
    dt = 1.0 / 12.0
    # Convert effective annual expected return to continuous GBM drift: E[S_T/S_0] = exp(mu*T) = (1 + r)^T
    mu = math.log1p(exp_return_pct / 100.0)
    sigma = ann_vol_pct / 100.0
    inflation_rate = resolved_inflation_pct / 100.0
    ltcg_tax_frac = ltcg_rate / 100.0
    stcg_tax_frac = 0.20  # Sec 111A post-Budget 2024 Indian equity STCG rate

    rng = np.random.default_rng(seed)
    if innovation_dist == "student_t":
        df = 5.0
        # Standardize Student-t(df=5) draws to unit variance
        z = rng.standard_t(df, size=(n_sims, total_months)) * math.sqrt((df - 2.0) / df)
    else:
        z = rng.standard_normal((n_sims, total_months))
    monthly_factors = np.exp((mu - 0.5 * sigma * sigma) * dt + sigma * np.sqrt(dt) * z)

    # Step-up multiplier g_m for each month m = 0..total_months-1
    month_indices = np.arange(total_months, dtype=np.int64)
    year_indices = month_indices // 12
    step_multipliers = (1.0 + step_up_pct / 100.0) ** year_indices

    def _apply_post_tax(
        ltcg_nominal: np.ndarray,
        ltcg_invested: float,
        stcg_nominal: np.ndarray,
        stcg_invested: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        total_nominal = ltcg_nominal + stcg_nominal
        if not apply_indian_ltcg_tax:
            return total_nominal, np.zeros_like(total_nominal)
        stcg_gain = stcg_nominal - stcg_invested
        ltcg_gain = ltcg_nominal - ltcg_invested
        # Sec 70(2) IT Act: STCL offsets LTCG before applying LTCG exemption and tax rate
        stcl_offset = np.minimum(np.maximum(0.0, ltcg_gain), np.maximum(0.0, -stcg_gain))
        ltcg_after_setoff = ltcg_gain - stcl_offset
        taxable_stcg = np.maximum(0.0, stcg_gain)
        taxable_ltcg = np.maximum(0.0, ltcg_after_setoff - ltcg_exemption)
        tax = taxable_stcg * stcg_tax_frac + taxable_ltcg * ltcg_tax_frac
        return total_nominal - tax, tax

    # Track linear components separately for LTCG (>12 months) and STCG (<=12 months)
    # tranches so both yearly checkpoints and 80%-SIP binary search are exact.
    corpus_factor = np.ones(n_sims, dtype=np.float64)
    ltcg_unit_sip_wealth = np.zeros(n_sims, dtype=np.float64)
    ltcg_unit_sip_invested = 0.0
    stcg_unit_sip_wealth = np.zeros(n_sims, dtype=np.float64)
    stcg_unit_sip_invested = 0.0

    yearly_fan_chart: list[Dict[str, Any]] = []
    terminal_nominal_post_tax = np.zeros(n_sims, dtype=np.float64)
    terminal_real_post_tax = np.zeros(n_sims, dtype=np.float64)
    terminal_tax = np.zeros(n_sims, dtype=np.float64)
    total_invested_inr = initial_corpus

    for m in range(total_months):
        if m > 0 and m % 12 == 0:
            # Contributions from the prior year will be held >12 months by the next yearly checkpoint
            ltcg_unit_sip_wealth = ltcg_unit_sip_wealth + stcg_unit_sip_wealth
            ltcg_unit_sip_invested += stcg_unit_sip_invested
            stcg_unit_sip_wealth = np.zeros(n_sims, dtype=np.float64)
            stcg_unit_sip_invested = 0.0

        factor_m = monthly_factors[:, m]
        g_m = float(step_multipliers[m])
        corpus_factor = corpus_factor * factor_m
        ltcg_unit_sip_wealth = ltcg_unit_sip_wealth * factor_m
        stcg_unit_sip_wealth = (stcg_unit_sip_wealth + g_m) * factor_m
        stcg_unit_sip_invested += g_m

        if (m + 1) % 12 == 0:
            year_num = (m + 1) // 12
            if year_num == 1:
                # At end of Year 1, initial corpus & all 12 SIP installments are held <= 12 months (STCG)
                ltcg_nom_y = np.zeros(n_sims, dtype=np.float64)
                ltcg_inv_y = 0.0
                stcg_nom_y = initial_corpus * corpus_factor + monthly_sip * stcg_unit_sip_wealth
                stcg_inv_y = initial_corpus + monthly_sip * stcg_unit_sip_invested
            else:
                ltcg_nom_y = initial_corpus * corpus_factor + monthly_sip * ltcg_unit_sip_wealth
                ltcg_inv_y = initial_corpus + monthly_sip * ltcg_unit_sip_invested
                stcg_nom_y = monthly_sip * stcg_unit_sip_wealth
                stcg_inv_y = monthly_sip * stcg_unit_sip_invested

            invested_y = ltcg_inv_y + stcg_inv_y
            nominal_post_tax_y, tax_y = _apply_post_tax(ltcg_nom_y, ltcg_inv_y, stcg_nom_y, stcg_inv_y)
            deflator_y = (1.0 + inflation_rate) ** year_num
            real_post_tax_y = nominal_post_tax_y / deflator_y

            rp10, rp50, rp90 = np.percentile(real_post_tax_y, [10, 50, 90])
            np50 = float(np.percentile(nominal_post_tax_y, 50))
            yearly_fan_chart.append(
                {
                    "year": int(year_num),
                    "invested_inr": round(float(invested_y), 2),
                    "real_p10": round(float(rp10), 2),
                    "real_p50": round(float(rp50), 2),
                    "real_p90": round(float(rp90), 2),
                    "nominal_p50": round(np50, 2),
                }
            )
            if year_num == horizon:
                total_invested_inr = invested_y
                terminal_nominal_post_tax = nominal_post_tax_y
                terminal_real_post_tax = real_post_tax_y
                terminal_tax = tax_y

    terminal_deflator = (1.0 + inflation_rate) ** horizon
    inflation_adjusted_target_inr = target_today * terminal_deflator
    probability_of_success_pct = float(
        np.mean(terminal_real_post_tax >= target_today) * 100.0
    )

    real_pcts = np.percentile(terminal_real_post_tax, [10, 25, 50, 75, 90])
    nom_pcts = np.percentile(terminal_nominal_post_tax, [10, 25, 50, 75, 90])
    estimated_median_ltcg_tax_inr = float(np.median(terminal_tax))

    # Binary search for starting monthly SIP achieving >= 80% success probability
    def _success_prob_for_sip(candidate_sip: float) -> float:
        if horizon == 1:
            ltcg_nom = np.zeros(n_sims, dtype=np.float64)
            ltcg_inv = 0.0
            stcg_nom = initial_corpus * corpus_factor + candidate_sip * stcg_unit_sip_wealth
            stcg_inv = initial_corpus + candidate_sip * stcg_unit_sip_invested
        else:
            ltcg_nom = initial_corpus * corpus_factor + candidate_sip * ltcg_unit_sip_wealth
            ltcg_inv = initial_corpus + candidate_sip * ltcg_unit_sip_invested
            stcg_nom = candidate_sip * stcg_unit_sip_wealth
            stcg_inv = candidate_sip * stcg_unit_sip_invested
        nom_post, _ = _apply_post_tax(ltcg_nom, ltcg_inv, stcg_nom, stcg_inv)
        real_post = nom_post / terminal_deflator
        return float(np.mean(real_post >= target_today) * 100.0)

    if _success_prob_for_sip(0.0) >= 80.0:
        required_monthly_sip = 0.0
    else:
        lo = 0.0
        hi = max(monthly_sip, 1000.0, target_today / max(total_months, 1))
        while _success_prob_for_sip(hi) < 80.0 and hi < 1e15:
            hi *= 2.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if _success_prob_for_sip(mid) >= 80.0:
                hi = mid
            else:
                lo = mid
        required_monthly_sip = round(float(hi), 2)
        if _success_prob_for_sip(required_monthly_sip) < 80.0:
            required_monthly_sip = round(required_monthly_sip + 0.01, 2)

    return {
        "horizon_years": horizon,
        "innovation_dist": innovation_dist,
        "inflation_pct": round(float(resolved_inflation_pct), 4),
        "inflation_source": inflation_source,
        "risk_free_rate_pct": risk_free_rate_pct,
        "risk_free_source": risk_free_source,
        "total_invested_inr": round(float(total_invested_inr), 2),
        "target_goal_today_inr": round(float(target_today), 2),
        "inflation_adjusted_target_inr": round(float(inflation_adjusted_target_inr), 2),
        "probability_of_success_pct": round(probability_of_success_pct, 2),
        "real_post_tax_percentiles": {
            "p10": round(float(real_pcts[0]), 2),
            "p25": round(float(real_pcts[1]), 2),
            "p50": round(float(real_pcts[2]), 2),
            "p75": round(float(real_pcts[3]), 2),
            "p90": round(float(real_pcts[4]), 2),
        },
        "nominal_post_tax_percentiles": {
            "p10": round(float(nom_pcts[0]), 2),
            "p25": round(float(nom_pcts[1]), 2),
            "p50": round(float(nom_pcts[2]), 2),
            "p75": round(float(nom_pcts[3]), 2),
            "p90": round(float(nom_pcts[4]), 2),
        },
        "estimated_median_ltcg_tax_inr": round(estimated_median_ltcg_tax_inr, 2),
        "yearly_fan_chart": yearly_fan_chart,
        "required_monthly_sip_for_80pct_inr": required_monthly_sip,
        "warnings": warnings,
    }
