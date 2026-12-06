"""
Optional Rust compute acceleration wrappers for FinEngine.

Exposes clean Python wrappers around the `finengine_core` PyO3 extension with
automatic, mathematically identical pure-Python/NumPy/SciPy fallback whenever
the compiled extension is unavailable.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app.core.observability import record_kernel_call
from scipy import stats

try:
    import finengine_core as _rust_core  # type: ignore[import-not-found]

    HAS_RUST_CORE: bool = True
except ImportError:
    _rust_core = None
    HAS_RUST_CORE = False

TAIL_DEPENDENCE_NON_FINITE_LEG = "non_finite_leg"
TAIL_DEPENDENCE_ZERO_DISPERSION = "zero_dispersion_leg"
TAIL_DEPENDENCE_T_FIT_FAILED = "marginal_t_fit_failed"


def is_rust_available() -> bool:
    """Return True if the compiled `finengine_core` extension is loaded."""
    return HAS_RUST_CORE


# ---------------------------------------------------------------------------
# 1. GBM Monte Carlo checkpoint simulation
# ---------------------------------------------------------------------------

def _simulate_gbm_checkpoints_python(
    mu_annual: float,
    sigma_annual: float,
    initial_value: float,
    dt: float,
    steps: int,
    shocks_2d: np.ndarray,
    checkpoint_steps: Sequence[int],
) -> Tuple[np.ndarray, np.ndarray]:
    num_paths = shocks_2d.shape[0]
    n_cp = len(checkpoint_steps)
    if num_paths == 0:
        return np.empty(0, dtype=np.float64), np.empty((0, n_cp), dtype=np.float64)

    drift = (mu_annual - 0.5 * sigma_annual**2) * dt
    diffusion = sigma_annual * np.sqrt(dt)
    log_increments = drift + diffusion * shocks_2d
    log_paths = np.cumsum(log_increments, axis=1)
    paths = np.hstack(
        [
            np.full((num_paths, 1), initial_value, dtype=np.float64),
            initial_value * np.exp(log_paths),
        ]
    )
    terminal = paths[:, -1].astype(np.float64, copy=True)
    cp_matrix = np.empty((num_paths, n_cp), dtype=np.float64)
    for col, step in enumerate(checkpoint_steps):
        cp_matrix[:, col] = paths[:, int(step)]
    return terminal, cp_matrix


def simulate_gbm_checkpoints(
    mu_annual: float,
    sigma_annual: float,
    initial_value: float,
    dt: float,
    steps: int,
    shocks: np.ndarray | Sequence[float],
    num_paths: int,
    checkpoint_steps: Sequence[int],
    *,
    force_python: bool = False,
) -> Tuple[np.ndarray, np.ndarray]:
    """Simulate GBM paths and return `(terminal_values, checkpoint_matrix)`."""
    if not (
        np.isfinite(mu_annual)
        and np.isfinite(sigma_annual)
        and np.isfinite(initial_value)
        and np.isfinite(dt)
    ):
        raise ValueError("mu_annual, sigma_annual, initial_value, and dt must all be finite")
    if float(dt) < 0.0:
        raise ValueError(f"dt must be non-negative, got {dt}")
    shocks_arr = np.asarray(shocks, dtype=np.float64)
    if shocks_arr.ndim == 2:
        if shocks_arr.shape != (num_paths, steps):
            raise ValueError(
                f"shocks shape {shocks_arr.shape} does not match ({num_paths}, {steps})"
            )
        shocks_flat_arr = np.ascontiguousarray(shocks_arr).ravel()
        shocks_2d = shocks_arr
    elif shocks_arr.ndim == 1:
        if shocks_arr.size != num_paths * steps:
            raise ValueError(
                f"shocks length {shocks_arr.size} does not match {num_paths * steps}"
            )
        shocks_flat_arr = np.ascontiguousarray(shocks_arr)
        shocks_2d = shocks_flat_arr.reshape((num_paths, steps))
    else:
        raise ValueError(f"shocks must be 1D or 2D, got {shocks_arr.ndim}D")

    cp_list = [int(s) for s in checkpoint_steps]
    for cp in cp_list:
        if cp < 0 or cp > steps:
            raise ValueError(f"checkpoint step {cp} out of range [0, {steps}]")

    if HAS_RUST_CORE and _rust_core is not None and not force_python:
        record_kernel_call("simulate_gbm_checkpoints", "rust")
        if hasattr(_rust_core, "simulate_gbm_checkpoints_bytes"):
            term_b, cp_b = _rust_core.simulate_gbm_checkpoints_bytes(
                float(mu_annual),
                float(sigma_annual),
                float(initial_value),
                float(dt),
                int(steps),
                shocks_flat_arr.tobytes(),
                int(num_paths),
                cp_list,
            )
            return (
                np.frombuffer(term_b, dtype=np.float64).copy(),
                np.frombuffer(cp_b, dtype=np.float64).copy().reshape((num_paths, len(cp_list))),
            )
        term, cp_mat = _rust_core.simulate_gbm_checkpoints(
            float(mu_annual),
            float(sigma_annual),
            float(initial_value),
            float(dt),
            int(steps),
            shocks_flat_arr.tolist(),
            int(num_paths),
            cp_list,
        )
        return (
            np.asarray(term, dtype=np.float64),
            np.asarray(cp_mat, dtype=np.float64).reshape((num_paths, len(cp_list))),
        )

    record_kernel_call("simulate_gbm_checkpoints", "python")
    return _simulate_gbm_checkpoints_python(
        float(mu_annual),
        float(sigma_annual),
        float(initial_value),
        float(dt),
        int(steps),
        shocks_2d,
        cp_list,
    )


# ---------------------------------------------------------------------------
# 2. Pairwise-complete average correlation bootstrap
# ---------------------------------------------------------------------------

def _pairwise_avg_corr_bootstrap_python(
    values_2d: np.ndarray,
    indices_2d: np.ndarray,
) -> np.ndarray:
    n_draws, draw_len = indices_2d.shape
    n_cols = values_2d.shape[1]
    if n_draws == 0:
        return np.empty(0, dtype=np.float64)
    if n_cols < 2 or draw_len < 2:
        return np.full(n_draws, np.nan, dtype=np.float64)

    out = np.empty(n_draws, dtype=np.float64)
    for d in range(n_draws):
        sample = values_2d[indices_2d[d]]
        corr_sum = 0.0
        usable = 0
        for i in range(n_cols):
            xi_all = sample[:, i]
            for j in range(i + 1, n_cols):
                xj_all = sample[:, j]
                mask = np.isfinite(xi_all) & np.isfinite(xj_all)
                if int(mask.sum()) < 2:
                    continue
                x = xi_all[mask]
                y = xj_all[mask]
                if np.ptp(x) <= 0.0 or np.ptp(y) <= 0.0:
                    continue
                with np.errstate(divide="ignore", invalid="ignore"):
                    r = float(np.corrcoef(x, y)[0, 1])
                if np.isfinite(r):
                    corr_sum += float(np.clip(r, -1.0, 1.0))
                    usable += 1
        out[d] = corr_sum / usable if usable > 0 else np.nan
    return out


def pairwise_avg_corr_bootstrap(
    values: np.ndarray,
    indices: np.ndarray,
    *,
    force_python: bool = False,
) -> np.ndarray:
    """Compute pairwise-complete average upper-triangle correlation per bootstrap draw.

    Parameters
    ----------
    values : np.ndarray
        2D array of shape `(n_rows, n_cols)`.
    indices : np.ndarray
        2D integer array of shape `(n_draws, draw_len)` indexing rows of `values`.
    """
    vals_2d = np.ascontiguousarray(values, dtype=np.float64)
    idx_2d = np.ascontiguousarray(indices, dtype=np.int64)
    if vals_2d.ndim != 2:
        raise ValueError(f"values must be 2D, got {vals_2d.ndim}D")
    if idx_2d.ndim != 2:
        raise ValueError(f"indices must be 2D, got {idx_2d.ndim}D")

    n_rows, n_cols = vals_2d.shape
    n_draws = idx_2d.shape[0]
    if idx_2d.size > 0 and (int(idx_2d.min()) < 0 or int(idx_2d.max()) >= n_rows):
        raise ValueError(f"indices out of bounds for n_rows={n_rows}")

    if HAS_RUST_CORE and _rust_core is not None and not force_python:
        record_kernel_call("pairwise_avg_corr_bootstrap", "rust")
        if hasattr(_rust_core, "pairwise_avg_corr_bootstrap_bytes"):
            res_b = _rust_core.pairwise_avg_corr_bootstrap_bytes(
                vals_2d.tobytes(),
                int(n_rows),
                int(n_cols),
                np.ascontiguousarray(idx_2d, dtype=np.uint64).tobytes(),
                int(n_draws),
            )
            return np.frombuffer(res_b, dtype=np.float64).copy()
        res = _rust_core.pairwise_avg_corr_bootstrap(
            vals_2d.ravel().tolist(),
            int(n_rows),
            int(n_cols),
            idx_2d.ravel().tolist(),
            int(n_draws),
        )
        return np.asarray(res, dtype=np.float64)

    record_kernel_call("pairwise_avg_corr_bootstrap", "python")
    return _pairwise_avg_corr_bootstrap_python(vals_2d, idx_2d)


# ---------------------------------------------------------------------------
# 3. Bivariate Student-t copula lower-tail dependence matrix
# ---------------------------------------------------------------------------

def _bivariate_tail_dependence_matrix_python(
    returns_2d: np.ndarray,
    marginal_dfs: Sequence[Optional[float]],
) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
    n_rows, n_cols = returns_2d.shape
    if n_cols == 0:
        return np.empty((0, 0), dtype=np.float64), []
    if n_cols == 1:
        return np.ones((1, 1), dtype=np.float64), []

    matrix = np.eye(n_cols, dtype=np.float64)
    records: List[Dict[str, Any]] = []

    for i in range(n_cols):
        for j in range(i + 1, n_cols):
            col_a = returns_2d[:, i]
            col_b = returns_2d[:, j]
            keep = (~np.isnan(col_a)) & (~np.isnan(col_b))
            r_a = col_a[keep]
            r_b = col_b[keep]
            if len(r_a) < 10:
                raise ValueError(
                    "Insufficient overlapping observations for tail dependence "
                    f"(need >= 10, got {len(r_a)})"
                )

            rho: Optional[float] = None
            rho_withheld_reason: Optional[str] = None
            with np.errstate(invalid="ignore", over="ignore"):
                if not (np.isfinite(r_a).all() and np.isfinite(r_b).all()):
                    rho_withheld_reason = TAIL_DEPENDENCE_NON_FINITE_LEG
                elif np.ptp(r_a) > 0 and np.ptp(r_b) > 0:
                    measured = float(np.clip(np.corrcoef(r_a, r_b)[0, 1], -0.9999, 0.9999))
                    if np.isfinite(measured):
                        rho = measured
                    else:
                        rho_withheld_reason = TAIL_DEPENDENCE_NON_FINITE_LEG
                else:
                    rho_withheld_reason = TAIL_DEPENDENCE_ZERO_DISPERSION

            df_a = marginal_dfs[i]
            df_b = marginal_dfs[j]
            nu: Optional[float] = None
            if df_a is not None and df_b is not None:
                fa, fb = float(df_a), float(df_b)
                if np.isfinite(fa) and np.isfinite(fb):
                    avg = 0.5 * (float(np.clip(fa, 2.1, 30.0)) + float(np.clip(fb, 2.1, 30.0)))
                    if np.isfinite(avg):
                        nu = float(np.clip(avg, 2.1, 30.0))

            lambda_l: Optional[float]
            unmeasurable_reason: Optional[str]
            if rho is None:
                lambda_l = None
                unmeasurable_reason = rho_withheld_reason
            elif nu is None:
                lambda_l = None
                unmeasurable_reason = TAIL_DEPENDENCE_T_FIT_FAILED
            elif rho <= -1.0:
                lambda_l = 0.0
                unmeasurable_reason = None
            elif rho >= 1.0:
                lambda_l = 1.0
                unmeasurable_reason = None
            else:
                arg = -np.sqrt(((nu + 1.0) * (1.0 - rho)) / (1.0 + rho))
                lambda_l = float(np.clip(2.0 * stats.t.cdf(arg, df=nu + 1.0), 0.0, 1.0))
                unmeasurable_reason = None

            cell = np.nan if lambda_l is None else lambda_l
            matrix[i, j] = cell
            matrix[j, i] = cell
            records.append(
                {
                    "i": i,
                    "j": j,
                    "lower_tail_lambda": lambda_l,
                    "linear_correlation": rho,
                    "degrees_of_freedom": nu,
                    "unmeasurable_reason": unmeasurable_reason,
                }
            )

    return matrix, records


def bivariate_tail_dependence_matrix(
    returns: np.ndarray,
    marginal_dfs: Sequence[Optional[float]],
    *,
    force_python: bool = False,
) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
    """Compute the symmetric N x N lower-tail dependence matrix and pair records."""
    ret_2d = np.ascontiguousarray(returns, dtype=np.float64)
    if ret_2d.ndim != 2:
        raise ValueError(f"returns must be 2D, got {ret_2d.ndim}D")
    n_rows, n_cols = ret_2d.shape
    if len(marginal_dfs) != n_cols:
        raise ValueError(
            f"marginal_dfs length {len(marginal_dfs)} does not match n_cols={n_cols}"
        )

    dfs_opt: List[Optional[float]] = [
        None if v is None else float(v) for v in marginal_dfs
    ]

    if HAS_RUST_CORE and _rust_core is not None and not force_python:
        record_kernel_call("bivariate_tail_dependence_matrix", "rust")
        if hasattr(_rust_core, "bivariate_tail_dependence_matrix_bytes"):
            mat_b, raw_records = _rust_core.bivariate_tail_dependence_matrix_bytes(
                ret_2d.tobytes(),
                int(n_rows),
                int(n_cols),
                dfs_opt,
            )
            matrix = np.frombuffer(mat_b, dtype=np.float64).copy().reshape((n_cols, n_cols))
        else:
            mat_flat, raw_records = _rust_core.bivariate_tail_dependence_matrix(
                ret_2d.ravel().tolist(),
                int(n_rows),
                int(n_cols),
                dfs_opt,
            )
            matrix = np.asarray(mat_flat, dtype=np.float64).reshape((n_cols, n_cols))
        records = [
            {
                "i": int(i),
                "j": int(j),
                "lower_tail_lambda": lam,
                "linear_correlation": rho,
                "degrees_of_freedom": nu,
                "unmeasurable_reason": reason,
            }
            for (i, j, lam, rho, nu, reason) in raw_records
        ]
        return matrix, records

    record_kernel_call("bivariate_tail_dependence_matrix", "python")
    return _bivariate_tail_dependence_matrix_python(ret_2d, dfs_opt)


# ---------------------------------------------------------------------------
# 4. XIRR
# ---------------------------------------------------------------------------

def _compute_xirr_python(
    amounts: Sequence[float],
    day_offsets: Sequence[float],
) -> Optional[float]:
    if len(amounts) != len(day_offsets):
        raise ValueError(
            f"amounts length {len(amounts)} does not match day_offsets length {len(day_offsets)}"
        )
    if len(amounts) < 2:
        return None
    cfs = np.asarray(amounts, dtype=np.float64)
    days = np.asarray(day_offsets, dtype=np.float64)
    if not (np.isfinite(cfs).all() and np.isfinite(days).all()):
        return None

    by_day_net: Dict[float, float] = {}
    by_day_gross: Dict[float, float] = {}
    for cf_val, d_val in zip(cfs.tolist(), days.tolist()):
        if cf_val == 0.0:
            continue
        by_day_net[d_val] = by_day_net.get(d_val, 0.0) + cf_val
        by_day_gross[d_val] = by_day_gross.get(d_val, 0.0) + abs(cf_val)

    net_days_list: List[float] = []
    net_cfs_list: List[float] = []
    for d_val in sorted(by_day_net.keys()):
        net_val = by_day_net[d_val]
        gross_val = by_day_gross[d_val]
        if not (np.isfinite(net_val) and np.isfinite(gross_val)):
            return None
        if abs(net_val) > 1e-12 * max(gross_val, 1.0):
            net_days_list.append(d_val)
            net_cfs_list.append(net_val)

    cfs = np.asarray(net_cfs_list, dtype=np.float64)
    days = np.asarray(net_days_list, dtype=np.float64)
    if cfs.size < 2 or not (np.any(cfs > 0.0) and np.any(cfs < 0.0)):
        return None
    if float(np.ptp(days)) <= 0.0:
        return None

    max_abs = float(np.max(np.abs(cfs)))
    if not np.isfinite(max_abs) or max_abs <= 0.0:
        return None
    cfs = cfs / max_abs

    years = (days - float(days.min())) / 365.0
    scale = float(np.sum(np.abs(cfs)))
    if not np.isfinite(scale) or scale <= 0.0:
        return None
    tol_f = 1e-12 * max(scale, 1.0)
    verify_f = 1e-9 * max(scale, 1.0)

    def _npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0 or not np.isfinite(base):
            return float("nan")
        with np.errstate(over="ignore", invalid="ignore"):
            return float(np.sum(cfs * np.exp(-years * np.log(base))))

    def _npv_and_deriv(rate: float) -> Tuple[float, float]:
        base = 1.0 + rate
        if base <= 0.0 or not np.isfinite(base):
            return float("nan"), float("nan")
        with np.errstate(over="ignore", invalid="ignore"):
            terms = cfs * np.exp(-years * np.log(base))
            return float(np.sum(terms)), float(-np.sum(years * terms / base))

    for guess in (0.1, 0.0, -0.5, 0.5, 1.0, -0.9):
        r = guess
        for _ in range(100):
            f, df = _npv_and_deriv(r)
            if not (np.isfinite(f) and np.isfinite(df)):
                break
            if abs(f) <= tol_f:
                return float(r)
            if abs(df) < 1e-18:
                break
            step = f / df
            nxt = r - step
            if not np.isfinite(nxt) or nxt <= -0.9999999 or nxt >= 1e6:
                break
            r = nxt
            if abs(step) <= 1e-14 * (1.0 + abs(r)):
                f_chk = _npv(r)
                if np.isfinite(f_chk) and abs(f_chk) <= verify_f:
                    return float(r)
                break

    grid = (
        -0.999999, -0.9999, -0.999, -0.99, -0.9, -0.5, -0.25, -0.1, 0.0,
        0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 100.0, 1000.0,
    )
    best: Optional[Tuple[float, float, float]] = None
    best_dist = float("inf")
    for lo, hi in zip(grid[:-1], grid[1:]):
        f_lo = _npv(lo)
        f_hi = _npv(hi)
        if not (np.isfinite(f_lo) and np.isfinite(f_hi)):
            continue
        if abs(f_lo) <= tol_f:
            return float(lo)
        if abs(f_hi) <= tol_f:
            return float(hi)
        if (f_lo > 0.0) != (f_hi > 0.0):
            dist = abs(0.5 * (lo + hi))
            if dist < best_dist:
                best_dist = dist
                best = (lo, hi, f_lo)

    if best is not None:
        lo, hi, f_lo = best
        for _ in range(200):
            mid = 0.5 * (lo + hi)
            f_mid = _npv(mid)
            if not np.isfinite(f_mid):
                return None
            if abs(f_mid) <= tol_f or (hi - lo) <= 1e-14 * (1.0 + abs(mid)):
                return float(mid) if abs(f_mid) <= verify_f else None
            if (f_lo > 0.0) == (f_mid > 0.0):
                lo, f_lo = mid, f_mid
            else:
                hi = mid
        mid = 0.5 * (lo + hi)
        f_mid = _npv(mid)
        if np.isfinite(f_mid) and abs(f_mid) <= verify_f:
            return float(mid)

    return None


def compute_xirr(
    amounts: Sequence[float],
    day_offsets: Sequence[float],
    *,
    force_python: bool = False,
) -> Optional[float]:
    """Compute annualized XIRR (365-day year convention), or None if unmeasurable."""
    if len(amounts) != len(day_offsets):
        raise ValueError(
            f"amounts length {len(amounts)} does not match day_offsets length {len(day_offsets)}"
        )

    if HAS_RUST_CORE and _rust_core is not None and not force_python:
        record_kernel_call("compute_xirr", "rust")
        return _rust_core.compute_xirr(
            [float(a) for a in amounts],
            [float(d) for d in day_offsets],
        )

    record_kernel_call("compute_xirr", "python")
    return _compute_xirr_python(amounts, day_offsets)


# ---------------------------------------------------------------------------
# 5. Options & Derivatives Desk kernels
# ---------------------------------------------------------------------------

_INV_SQRT_2PI = 0.39894228040143267793994605993438
_FRAC_1_SQRT_2 = 0.70710678118654752440084436210485


def _norm_cdf_py(x: float) -> float:
    import math

    return 0.5 * math.erfc(-x * _FRAC_1_SQRT_2)


def _norm_pdf_py(x: float) -> float:
    import math

    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def _safe_exp(x: float) -> float:
    import math

    if not math.isfinite(x):
        return float("inf") if x > 0.0 else (0.0 if x < 0.0 else float("nan"))
    if x > 709.782712893384:
        return float("inf")
    if x < -745.0:
        return 0.0
    try:
        return math.exp(x)
    except OverflowError:
        return float("inf")


def _bs_price_greeks_python(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    div_yield: float,
    sigma: float,
    is_call: bool,
) -> Tuple[float, float, float, float, float, float]:
    import math

    if not (
        math.isfinite(spot)
        and math.isfinite(strike)
        and math.isfinite(t_years)
        and math.isfinite(rate)
        and math.isfinite(div_yield)
        and math.isfinite(sigma)
    ):
        raise ValueError("all BSM inputs must be finite")
    if spot <= 0.0 or strike <= 0.0:
        raise ValueError(f"spot ({spot}) and strike ({strike}) must be strictly positive")
    if sigma < 0.0:
        raise ValueError(f"sigma must be non-negative, got {sigma}")

    if t_years <= 0.0:
        if is_call:
            price = max(spot - strike, 0.0)
            delta = 1.0 if spot > strike else (0.0 if spot < strike else 0.5)
        else:
            price = max(strike - spot, 0.0)
            delta = -1.0 if spot < strike else (0.0 if spot > strike else -0.5)
        return (price, delta, 0.0, 0.0, 0.0, 0.0)

    df_q = _safe_exp(-div_yield * t_years)
    df_r = _safe_exp(-rate * t_years)
    if not (math.isfinite(df_q) and math.isfinite(df_r)):
        raise ValueError("discount factors overflowed to non-finite values")

    if sigma == 0.0:
        s_disc = spot * df_q
        k_disc = strike * df_r
        if is_call:
            if s_disc > k_disc:
                return (
                    s_disc - k_disc,
                    df_q,
                    0.0,
                    0.0,
                    div_yield * s_disc - rate * k_disc,
                    t_years * k_disc,
                )
            if s_disc < k_disc:
                return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            return (0.0, 0.5 * df_q, 0.0, 0.0, 0.0, 0.0)
        if k_disc > s_disc:
            return (
                k_disc - s_disc,
                -df_q,
                0.0,
                0.0,
                rate * k_disc - div_yield * s_disc,
                -t_years * k_disc,
            )
        if k_disc < s_disc:
            return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        return (0.0, -0.5 * df_q, 0.0, 0.0, 0.0, 0.0)

    sqrt_t = math.sqrt(t_years)
    vol_sqrt_t = sigma * sqrt_t
    d1 = (math.log(spot / strike) + (rate - div_yield + 0.5 * sigma * sigma) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    pdf_d1 = _norm_pdf_py(d1)
    gamma = (df_q * pdf_d1) / (spot * vol_sqrt_t)
    vega = spot * df_q * pdf_d1 * sqrt_t

    if is_call:
        nd1 = _norm_cdf_py(d1)
        nd2 = _norm_cdf_py(d2)
        price = max(spot * df_q * nd1 - strike * df_r * nd2, 0.0)
        delta = df_q * nd1
        theta = (
            -(spot * df_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
            - rate * strike * df_r * nd2
            + div_yield * spot * df_q * nd1
        )
        rho = strike * t_years * df_r * nd2
    else:
        n_neg_d1 = _norm_cdf_py(-d1)
        n_neg_d2 = _norm_cdf_py(-d2)
        price = max(strike * df_r * n_neg_d2 - spot * df_q * n_neg_d1, 0.0)
        delta = -df_q * n_neg_d1
        theta = (
            -(spot * df_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + rate * strike * df_r * n_neg_d2
            - div_yield * spot * df_q * n_neg_d1
        )
        rho = -strike * t_years * df_r * n_neg_d2

    if not all(math.isfinite(v) for v in (price, delta, gamma, vega, theta, rho)):
        raise ValueError("non-finite BSM output encountered")

    return (price, delta, gamma, vega, theta, rho)


def bs_price_greeks(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    div_yield: float,
    sigma: float,
    is_call: bool,
    *,
    force_python: bool = False,
) -> Tuple[float, float, float, float, float, float]:
    """Compute Black-Scholes-Merton `(price, delta, gamma, vega, theta, rho)`."""
    if HAS_RUST_CORE and _rust_core is not None and not force_python and hasattr(_rust_core, "bs_price_greeks"):
        record_kernel_call("bs_price_greeks", "rust")
        return tuple(
            _rust_core.bs_price_greeks(
                float(spot),
                float(strike),
                float(t_years),
                float(rate),
                float(div_yield),
                float(sigma),
                bool(is_call),
            )
        )
    record_kernel_call("bs_price_greeks", "python")
    return _bs_price_greeks_python(
        float(spot),
        float(strike),
        float(t_years),
        float(rate),
        float(div_yield),
        float(sigma),
        bool(is_call),
    )


def _implied_volatility_python(
    market_price: float,
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    div_yield: float,
    is_call: bool,
) -> Optional[float]:
    import math

    if not all(math.isfinite(v) for v in (market_price, spot, strike, t_years, rate, div_yield)):
        return None
    if market_price <= 0.0 or spot <= 0.0 or strike <= 0.0 or t_years <= 0.0:
        return None

    df_q = _safe_exp(-div_yield * t_years)
    df_r = _safe_exp(-rate * t_years)
    if not (math.isfinite(df_q) and math.isfinite(df_r)):
        return None

    if is_call:
        lower = max(spot * df_q - strike * df_r, 0.0)
        upper = spot * df_q
    else:
        lower = max(strike * df_r - spot * df_q, 0.0)
        upper = strike * df_r

    bound_eps = 1.0e-12 * max(upper, 1.0)
    if market_price <= lower + bound_eps or market_price >= upper - bound_eps:
        return None

    lo = 1.0e-6
    hi = 5.0
    tol = 1.0e-12 * max(market_price, 1.0)

    p_lo = _bs_price_greeks_python(spot, strike, t_years, rate, div_yield, lo, is_call)[0]
    p_hi = _bs_price_greeks_python(spot, strike, t_years, rate, div_yield, hi, is_call)[0]
    f_lo = p_lo - market_price
    f_hi = p_hi - market_price
    if abs(f_lo) <= tol:
        return lo
    if abs(f_hi) <= tol:
        return hi
    if f_lo > 0.0 or f_hi < 0.0:
        return None

    init = max(0.05, min(2.0, math.sqrt(2.0 * math.pi / t_years) * market_price / spot))
    sigma = init if lo < init < hi else 0.5 * (lo + hi)

    for _ in range(64):
        price, _, _, vega, _, _ = _bs_price_greeks_python(
            spot, strike, t_years, rate, div_yield, sigma, is_call
        )
        diff = price - market_price
        if abs(diff) <= tol:
            return sigma
        if diff < 0.0:
            lo = sigma
        else:
            hi = sigma
        if (hi - lo) <= 1.0e-13 * (1.0 + sigma):
            return 0.5 * (lo + hi)
        if vega > 1.0e-12 and math.isfinite(vega):
            raw_step = diff / vega
            max_step = 0.5 * (hi - lo)
            damped = max(-max_step, min(max_step, raw_step))
            cand = sigma - damped
            sigma = cand if (lo < cand < hi and math.isfinite(cand)) else 0.5 * (lo + hi)
        else:
            sigma = 0.5 * (lo + hi)

    for _ in range(128):
        mid = 0.5 * (lo + hi)
        p_mid = _bs_price_greeks_python(spot, strike, t_years, rate, div_yield, mid, is_call)[0]
        diff = p_mid - market_price
        if abs(diff) <= tol or (hi - lo) <= 1.0e-13 * (1.0 + mid):
            return mid
        if diff < 0.0:
            lo = mid
        else:
            hi = mid

    final_sigma = 0.5 * (lo + hi)
    p_final = _bs_price_greeks_python(spot, strike, t_years, rate, div_yield, final_sigma, is_call)[0]
    if abs(p_final - market_price) <= 1.0e-8 * max(market_price, 1.0):
        return final_sigma
    return None


def implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    div_yield: float,
    is_call: bool,
    *,
    force_python: bool = False,
) -> Optional[float]:
    """Solve Black-Scholes-Merton implied volatility or return None if invalid/out-of-bounds."""
    if HAS_RUST_CORE and _rust_core is not None and not force_python and hasattr(_rust_core, "implied_volatility"):
        record_kernel_call("implied_volatility", "rust")
        return _rust_core.implied_volatility(
            float(market_price),
            float(spot),
            float(strike),
            float(t_years),
            float(rate),
            float(div_yield),
            bool(is_call),
        )
    record_kernel_call("implied_volatility", "python")
    return _implied_volatility_python(
        float(market_price),
        float(spot),
        float(strike),
        float(t_years),
        float(rate),
        float(div_yield),
        bool(is_call),
    )


def option_chain_greeks_batch(
    spots: Sequence[float],
    strikes: Sequence[float],
    t_years: Sequence[float],
    rates: Sequence[float],
    div_yields: Sequence[float],
    sigmas: Sequence[float],
    is_calls: Sequence[bool],
    *,
    force_python: bool = False,
) -> List[Tuple[float, float, float, float, float, float]]:
    """Batch Black-Scholes-Merton pricing & Greeks for an option chain."""
    n = len(spots)
    if any(len(seq) != n for seq in (strikes, t_years, rates, div_yields, sigmas, is_calls)):
        raise ValueError("all option chain input vectors must have identical length")
    if n == 0:
        return []

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "option_chain_greeks_batch")
    ):
        record_kernel_call("option_chain_greeks_batch", "rust")
        return [
            tuple(row)
            for row in _rust_core.option_chain_greeks_batch(
                [float(v) for v in spots],
                [float(v) for v in strikes],
                [float(v) for v in t_years],
                [float(v) for v in rates],
                [float(v) for v in div_yields],
                [float(v) for v in sigmas],
                [bool(v) for v in is_calls],
            )
        ]

    record_kernel_call("option_chain_greeks_batch", "python")
    return [
        _bs_price_greeks_python(
            float(spots[i]),
            float(strikes[i]),
            float(t_years[i]),
            float(rates[i]),
            float(div_yields[i]),
            float(sigmas[i]),
            bool(is_calls[i]),
        )
        for i in range(n)
    ]


def _strategy_payoff_grid_python(
    spot_grid: Sequence[float],
    legs: Sequence[Tuple[float, float, float, bool, bool]],
) -> Tuple[List[float], float, float, List[float]]:
    import math

    grid = [float(s) for s in spot_grid]
    for s in grid:
        if not math.isfinite(s) or s < 0.0:
            raise ValueError(f"spot_grid values must be finite and >= 0, got {s}")

    norm_legs: List[Tuple[float, float, float, bool, bool]] = []
    for strike, premium, qty, is_call, is_long in legs:
        st, pr, q = float(strike), float(premium), float(qty)
        if not (math.isfinite(st) and math.isfinite(pr) and math.isfinite(q)):
            raise ValueError("leg strike, premium, and qty must be finite")
        if st < 0.0 or q < 0.0:
            raise ValueError("leg strike and qty must be non-negative")
        norm_legs.append((st, pr, q, bool(is_call), bool(is_long)))

    if not grid:
        return ([], 0.0, 0.0, [])

    payoffs: List[float] = []
    for s in grid:
        total = 0.0
        for strike, premium, qty, is_call, is_long in norm_legs:
            intrinsic = max(s - strike, 0.0) if is_call else max(strike - s, 0.0)
            sign = 1.0 if is_long else -1.0
            total += sign * (intrinsic - premium) * qty
        payoffs.append(total)

    max_profit = max(payoffs)
    max_loss = min(payoffs)
    breakevens: List[float] = []

    def _push_unique(val: float) -> None:
        if math.isfinite(val) and not any(abs(existing - val) <= 1.0e-9 for existing in breakevens):
            breakevens.append(val)

    for i in range(len(grid)):
        p0 = payoffs[i]
        if abs(p0) <= 1.0e-12:
            _push_unique(grid[i])
        if i + 1 < len(grid):
            p1 = payoffs[i + 1]
            if (p0 < 0.0 and p1 > 0.0) or (p0 > 0.0 and p1 < 0.0):
                t = -p0 / (p1 - p0)
                _push_unique(grid[i] + t * (grid[i + 1] - grid[i]))

    return (payoffs, max_profit, max_loss, breakevens)


def strategy_payoff_grid(
    spot_grid: Sequence[float],
    legs: Sequence[Tuple[float, float, float, bool, bool]],
    *,
    force_python: bool = False,
) -> Tuple[List[float], float, float, List[float]]:
    """Evaluate multi-leg option strategy expiry payoffs, max profit/loss, and breakevens."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "strategy_payoff_grid")
    ):
        record_kernel_call("strategy_payoff_grid", "rust")
        payoffs, max_p, max_l, bes = _rust_core.strategy_payoff_grid(
            [float(s) for s in spot_grid],
            [(float(st), float(pr), float(q), bool(ic), bool(il)) for st, pr, q, ic, il in legs],
        )
        return (list(payoffs), float(max_p), float(max_l), list(bes))
    record_kernel_call("strategy_payoff_grid", "python")
    return _strategy_payoff_grid_python(spot_grid, legs)


# ---------------------------------------------------------------------------
# 6. Heavy Analytics Engine risk kernels
# ---------------------------------------------------------------------------

def _ewma_volatility_series_python(returns: Sequence[float], lambda_decay: float) -> List[float]:
    import math

    if not math.isfinite(lambda_decay) or lambda_decay <= 0.0 or lambda_decay >= 1.0:
        raise ValueError(f"lambda_decay must be finite and strictly in (0, 1), got {lambda_decay}")
    if len(returns) == 0:
        return []

    one_minus = 1.0 - lambda_decay
    out: List[float] = []
    variance: Optional[float] = None
    for raw in returns:
        r = float(raw)
        if math.isfinite(r):
            variance = r * r if variance is None else (lambda_decay * variance + one_minus * r * r)
            out.append(math.sqrt(max(variance, 0.0)))
        else:
            out.append(float("nan") if variance is None else math.sqrt(max(variance, 0.0)))
    return out


def ewma_volatility_series(
    returns: Sequence[float],
    lambda_decay: float = 0.94,
    *,
    force_python: bool = False,
) -> List[float]:
    """Compute RiskMetrics single-pass NaN-safe EWMA volatility series."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "ewma_volatility_series")
    ):
        record_kernel_call("ewma_volatility_series", "rust")
        return list(_rust_core.ewma_volatility_series([float(r) for r in returns], float(lambda_decay)))
    record_kernel_call("ewma_volatility_series", "python")
    return _ewma_volatility_series_python(returns, float(lambda_decay))


def _historical_var_cvar_python(returns: Sequence[float], confidence: float) -> Tuple[float, float]:
    import math

    if not math.isfinite(confidence) or confidence <= 0.0 or confidence >= 1.0:
        raise ValueError(f"confidence must be finite and strictly in (0, 1), got {confidence}")
    clean = sorted(float(r) for r in returns if math.isfinite(float(r)))
    if not clean:
        return (0.0, 0.0)

    n = len(clean)
    alpha = 1.0 - confidence
    pos = alpha * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    frac = pos - lo
    quantile = clean[lo] * (1.0 - frac) + clean[hi] * frac

    tail = [r for r in clean if r <= quantile]
    cvar_ret = (sum(tail) / len(tail)) if tail else quantile
    return (max(-quantile, 0.0), max(-cvar_ret, 0.0))


def historical_var_cvar(
    returns: Sequence[float],
    confidence: float = 0.95,
    *,
    force_python: bool = False,
) -> Tuple[float, float]:
    """Compute historical `(VaR, CVaR)` as positive loss fractions."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "historical_var_cvar")
    ):
        record_kernel_call("historical_var_cvar", "rust")
        var_val, cvar_val = _rust_core.historical_var_cvar([float(r) for r in returns], float(confidence))
        return (float(var_val), float(cvar_val))
    record_kernel_call("historical_var_cvar", "python")
    return _historical_var_cvar_python(returns, float(confidence))


def _cornish_fisher_var_python(returns: Sequence[float], confidence: float) -> float:
    import math

    if not math.isfinite(confidence) or confidence <= 0.0 or confidence >= 1.0:
        raise ValueError(f"confidence must be finite and strictly in (0, 1), got {confidence}")
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    n = len(clean)
    if n < 2:
        return 0.0

    mean = sum(clean) / n
    m2 = 0.0
    m3 = 0.0
    m4 = 0.0
    for r in clean:
        d = r - mean
        d2 = d * d
        m2 += d2
        m3 += d2 * d
        m4 += d2 * d2
    variance = m2 / (n - 1)
    if not math.isfinite(variance) or variance <= 0.0:
        return max(-mean, 0.0) if math.isfinite(mean) else 0.0
    std = math.sqrt(variance)
    pop_var = m2 / n
    pop_std = math.sqrt(pop_var)
    skew = (m3 / n) / (pop_std * pop_std * pop_std)
    excess_kurt = (m4 / n) / (pop_var * pop_var) - 3.0

    z = float(stats.norm.ppf(1.0 - confidence))
    if not math.isfinite(z):
        return 0.0
    z2 = z * z
    z3 = z2 * z
    z_cf = (
        z
        + (z2 - 1.0) * skew / 6.0
        + (z3 - 3.0 * z) * excess_kurt / 24.0
        - (2.0 * z3 - 5.0 * z) * skew * skew / 36.0
    )
    modified_var = -(mean + z_cf * std)
    return max(modified_var, 0.0) if math.isfinite(modified_var) else 0.0


def cornish_fisher_var(
    returns: Sequence[float],
    confidence: float = 0.95,
    *,
    force_python: bool = False,
) -> float:
    """Compute Cornish-Fisher modified VaR as a positive loss fraction."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "cornish_fisher_var")
    ):
        record_kernel_call("cornish_fisher_var", "rust")
        return float(_rust_core.cornish_fisher_var([float(r) for r in returns], float(confidence)))
    record_kernel_call("cornish_fisher_var", "python")
    return _cornish_fisher_var_python(returns, float(confidence))


def _drawdown_metrics_python(returns: Sequence[float]) -> Tuple[float, int, int, int, float]:
    import math

    if len(returns) == 0:
        return (0.0, 0, 0, 0, 0.0)

    equity = 1.0
    running_peak = 1.0
    running_peak_idx = 0
    max_dd = 0.0
    best_peak_idx = 0
    best_trough_idx = 0
    max_recovery_days = 0
    in_drawdown = False
    dd_start_idx = 0

    for i, raw in enumerate(returns):
        rf = float(raw)
        r = max(rf, -1.0) if math.isfinite(rf) else 0.0
        next_equity = equity * (1.0 + r)
        if math.isfinite(next_equity):
            equity = next_equity
        if equity >= running_peak:
            if in_drawdown:
                rec_days = max(0, i - dd_start_idx)
                if rec_days > max_recovery_days:
                    max_recovery_days = rec_days
                in_drawdown = False
            running_peak = equity
            running_peak_idx = i
        else:
            if not in_drawdown:
                in_drawdown = True
                dd_start_idx = running_peak_idx
            dd = (
                max(0.0, min(1.0, (running_peak - equity) / running_peak))
                if (running_peak > 0.0 and math.isfinite(running_peak) and math.isfinite(equity))
                else 0.0
            )
            if dd > max_dd:
                max_dd = dd
                best_peak_idx = running_peak_idx
                best_trough_idx = i

    current_dd = (
        max(0.0, min(1.0, (running_peak - equity) / running_peak))
        if (
            running_peak > 0.0
            and math.isfinite(running_peak)
            and math.isfinite(equity)
            and equity < running_peak
        )
        else 0.0
    )
    return (max_dd, best_peak_idx, best_trough_idx, max_recovery_days, current_dd)


def drawdown_metrics(
    returns: Sequence[float],
    *,
    force_python: bool = False,
) -> Tuple[float, int, int, int, float]:
    """Compute `(max_drawdown, peak_idx, trough_idx, max_recovery_days, current_drawdown)`."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "drawdown_metrics")
    ):
        record_kernel_call("drawdown_metrics", "rust")
        md, pk, tr, rec, cur = _rust_core.drawdown_metrics([float(r) for r in returns])
        return (float(md), int(pk), int(tr), int(rec), float(cur))
    record_kernel_call("drawdown_metrics", "python")
    return _drawdown_metrics_python(returns)


def _concentration_hhi_gini_python(weights: Sequence[float]) -> Tuple[float, float, float, float]:
    import math

    pos = [float(w) for w in weights if math.isfinite(float(w)) and float(w) > 0.0]
    if not pos:
        return (0.0, 0.0, 0.0, 0.0)
    total = sum(pos)
    if not math.isfinite(total) or total <= 0.0:
        return (0.0, 0.0, 0.0, 0.0)
    norm = [w / total for w in pos]
    hhi = sum(w * w for w in norm)
    effective_n = (1.0 / hhi) if hhi > 0.0 else 0.0
    norm.sort()
    n = len(norm)
    weighted_rank_sum = sum((idx + 1) * w for idx, w in enumerate(norm))
    gini = max(0.0, min(1.0, (2.0 * weighted_rank_sum / n) - (n + 1.0) / n))
    diversification_score = max(0.0, min(100.0, (1.0 - hhi) * 100.0))
    return (hhi, effective_n, gini, diversification_score)


def concentration_hhi_gini(
    weights: Sequence[float],
    *,
    force_python: bool = False,
) -> Tuple[float, float, float, float]:
    """Compute `(hhi, effective_n, gini, diversification_score)` from portfolio weights."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "concentration_hhi_gini")
    ):
        record_kernel_call("concentration_hhi_gini", "rust")
        hhi, eff, gini, div = _rust_core.concentration_hhi_gini([float(w) for w in weights])
        return (float(hhi), float(eff), float(gini), float(div))
    record_kernel_call("concentration_hhi_gini", "python")
    return _concentration_hhi_gini_python(weights)


def _stress_test_portfolio_python(
    weights: Sequence[float],
    market_shock: float,
    sector_multipliers: Sequence[float],
    vol_adjustments: Sequence[float],
) -> Tuple[float, List[float]]:
    import math

    if not math.isfinite(market_shock):
        raise ValueError(f"market_shock must be finite, got {market_shock}")
    n = len(weights)
    if len(sector_multipliers) != n or len(vol_adjustments) != n:
        raise ValueError(
            f"weights ({n}), sector_multipliers ({len(sector_multipliers)}), "
            f"and vol_adjustments ({len(vol_adjustments)}) must have identical length"
        )
    position_impacts: List[float] = []
    weighted_impact = 0.0
    for i in range(n):
        w = float(weights[i])
        sm = float(sector_multipliers[i])
        va = float(vol_adjustments[i])
        if not (math.isfinite(w) and math.isfinite(sm) and math.isfinite(va)):
            raise ValueError(f"non-finite input at position {i}")
        impact = market_shock * sm * va
        position_impacts.append(impact)
        weighted_impact += w * impact
    return (weighted_impact, position_impacts)


def stress_test_portfolio(
    weights: Sequence[float],
    market_shock: float,
    sector_multipliers: Sequence[float],
    vol_adjustments: Sequence[float],
    *,
    force_python: bool = False,
) -> Tuple[float, List[float]]:
    """Compute `(weighted_impact, position_impacts)` for a multi-position shock scenario."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "stress_test_portfolio")
    ):
        record_kernel_call("stress_test_portfolio", "rust")
        w_imp, pos_imps = _rust_core.stress_test_portfolio(
            [float(w) for w in weights],
            float(market_shock),
            [float(s) for s in sector_multipliers],
            [float(v) for v in vol_adjustments],
        )
        return (float(w_imp), list(pos_imps))
    record_kernel_call("stress_test_portfolio", "python")
    return _stress_test_portfolio_python(weights, float(market_shock), sector_multipliers, vol_adjustments)


# ---------------------------------------------------------------------------
# 7. Indian FIFO Tax-Lot & Section 112A Grandfathering kernel
# ---------------------------------------------------------------------------

def _is_long_term_calendar_py(buy_ordinal: int, sell_ordinal: int, months: int = 12) -> bool:
    if buy_ordinal < 1 or sell_ordinal < 1 or buy_ordinal > 3_652_059 or sell_ordinal > 3_652_059:
        return (sell_ordinal - buy_ordinal) > 365
    from datetime import date

    buy_d = date.fromordinal(buy_ordinal)
    sell_d = date.fromordinal(sell_ordinal)
    total_months = (buy_d.month - 1) + months
    ann_y = buy_d.year + (total_months // 12)
    ann_m = (total_months % 12) + 1
    try:
        anniversary = date(ann_y, ann_m, buy_d.day)
    except ValueError:
        # Clamp end-of-month (e.g. Feb 29 -> Feb 28 in non-leap year)
        import calendar

        last_day = calendar.monthrange(ann_y, ann_m)[1]
        anniversary = date(ann_y, ann_m, min(buy_d.day, last_day))
    return sell_d > anniversary


def _fifo_indian_tax_lots_python(
    trades: Sequence[Tuple[int, float, float, bool, Optional[float]]],
) -> Tuple[
    float,
    float,
    List[Tuple[int, int, float, float, float, float, int, bool]],
    List[Tuple[int, float, float, Optional[float]]],
]:
    import math
    from collections import deque

    norm_trades: List[Tuple[int, Tuple[int, float, float, bool, Optional[float]]]] = []
    for idx, (day, qty, price, is_buy, fmv_opt) in enumerate(trades):
        q = float(qty)
        p = float(price)
        if not math.isfinite(q) or q <= 0.0:
            raise ValueError(f"trade[{idx}] qty must be finite and strictly positive, got {q}")
        if not math.isfinite(p) or p < 0.0:
            raise ValueError(f"trade[{idx}] price must be finite and non-negative, got {p}")
        fmv: Optional[float] = None
        if fmv_opt is not None:
            fmv = float(fmv_opt)
            if not math.isfinite(fmv) or fmv < 0.0:
                raise ValueError(f"trade[{idx}] fmv_2018 must be finite and non-negative, got {fmv}")
        norm_trades.append((idx, (int(day), q, p, bool(is_buy), fmv)))

    if not norm_trades:
        return (0.0, 0.0, [], [])

    norm_trades.sort(key=lambda item: (item[1][0], not item[1][3], item[0]))

    queue: deque[List[Any]] = deque()
    matched_lots: List[Tuple[int, int, float, float, float, float, int, bool]] = []
    stcg = 0.0
    ltcg = 0.0
    qty_eps = 1.0e-12

    for _, (day, qty, price, is_buy, fmv_2018) in norm_trades:
        if is_buy:
            queue.append([day, qty, price, fmv_2018])
        else:
            remaining_sell = qty
            while remaining_sell > qty_eps and queue:
                front = queue[0]
                buy_day: int = front[0]
                lot_qty: float = front[1]
                buy_price: float = front[2]
                lot_fmv: Optional[float] = front[3]

                matched_qty = min(remaining_sell, lot_qty)
                holding_days = day - buy_day
                is_ltcg = _is_long_term_calendar_py(buy_day, day, 12)
                if is_ltcg and lot_fmv is not None:
                    effective_cost = max(buy_price, min(lot_fmv, price))
                else:
                    effective_cost = buy_price

                gain = (price - effective_cost) * matched_qty
                if is_ltcg:
                    ltcg += gain
                else:
                    stcg += gain

                matched_lots.append(
                    (buy_day, day, matched_qty, effective_cost, price, gain, holding_days, is_ltcg)
                )
                front[1] -= matched_qty
                remaining_sell -= matched_qty
                if front[1] <= qty_eps:
                    queue.popleft()

    open_lots = [(int(l[0]), float(l[1]), float(l[2]), l[3]) for l in queue]
    return (stcg, ltcg, matched_lots, open_lots)


def fifo_indian_tax_lots(
    trades: Sequence[Tuple[int, float, float, bool, Optional[float]]],
    *,
    force_python: bool = False,
) -> Tuple[
    float,
    float,
    List[Tuple[int, int, float, float, float, float, int, bool]],
    List[Tuple[int, float, float, Optional[float]]],
]:
    """Compute Indian Equity FIFO realized STCG/LTCG (with optional 31-Jan-2018 FMV) and open lots."""
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "fifo_indian_tax_lots")
    ):
        record_kernel_call("fifo_indian_tax_lots", "rust")
        payload = [
            (
                int(day),
                float(qty),
                float(price),
                bool(is_buy),
                None if fmv is None else float(fmv),
            )
            for day, qty, price, is_buy, fmv in trades
        ]
        stcg, ltcg, matched, open_lots = _rust_core.fifo_indian_tax_lots(payload)
        return (
            float(stcg),
            float(ltcg),
            [tuple(m) for m in matched],
            [tuple(o) for o in open_lots],
        )
    record_kernel_call("fifo_indian_tax_lots", "python")
    return _fifo_indian_tax_lots_python(trades)


# ---------------------------------------------------------------------------
# 8. Cointegration & Rolling Factor Regression kernels
# ---------------------------------------------------------------------------

_COINT_MIN_OBS = 5
_COINT_VAR_EPS = 1.0e-18
_COINT_SPREAD_EPS = 1.0e-24


def _ols_cointegration_spread_python(
    y: Sequence[float],
    x: Sequence[float],
) -> Optional[Tuple[float, float, List[float], float, float]]:
    import math

    if len(y) != len(x):
        raise ValueError(f"y length ({len(y)}) does not match x length ({len(x)})")
    n = len(y)
    if n < _COINT_MIN_OBS:
        return None

    yf = [float(v) for v in y]
    xf = [float(v) for v in x]
    if not (all(math.isfinite(v) for v in yf) and all(math.isfinite(v) for v in xf)):
        return None

    min_x = min(xf)
    max_x = max(xf)
    if not (max_x > min_x):
        return None

    mean_x = sum(xf) / n
    mean_y = sum(yf) / n
    if not (math.isfinite(mean_x) and math.isfinite(mean_y)):
        return None

    s_xx = 0.0
    s_xy = 0.0
    s_yy = 0.0
    for yi, xi in zip(yf, xf):
        dx = xi - mean_x
        dy = yi - mean_y
        s_xx += dx * dx
        s_xy += dx * dy
        s_yy += dy * dy
    if not (math.isfinite(s_xx) and math.isfinite(s_xy) and math.isfinite(s_yy)) or s_xx <= _COINT_VAR_EPS:
        return None

    beta = s_xy / s_xx
    alpha = mean_y - beta * mean_x
    if not (math.isfinite(beta) and math.isfinite(alpha)):
        return None

    residuals: List[float] = []
    ss_res = 0.0
    for yi, xi in zip(yf, xf):
        e = yi - (alpha + beta * xi)
        if not math.isfinite(e):
            return None
        ss_res += e * e
        residuals.append(e)

    if not math.isfinite(ss_res) or ss_res <= _COINT_SPREAD_EPS:
        return None
    if s_yy > 0.0 and ss_res <= _COINT_SPREAD_EPS * s_yy:
        return None

    r_squared = max(0.0, min(1.0, 1.0 - ss_res / s_yy)) if s_yy > _COINT_VAR_EPS else 0.0

    dof = float(n - 2)
    sum_lag2 = 0.0
    sum_lag_diff = 0.0
    for t in range(1, n):
        lag = residuals[t - 1]
        diff = residuals[t] - lag
        sum_lag2 += lag * lag
        sum_lag_diff += lag * diff
    if not (math.isfinite(sum_lag2) and math.isfinite(sum_lag_diff)) or sum_lag2 <= _COINT_SPREAD_EPS:
        return None

    gamma = sum_lag_diff / sum_lag2
    if not math.isfinite(gamma):
        return None

    rss = 0.0
    for t in range(1, n):
        lag = residuals[t - 1]
        u = (residuals[t] - lag) - gamma * lag
        rss += u * u
    sigma2 = rss / dof
    if not math.isfinite(sigma2) or sigma2 <= 1.0e-30:
        return None

    se_gamma = math.sqrt(sigma2 / sum_lag2)
    if not math.isfinite(se_gamma) or se_gamma <= _COINT_VAR_EPS:
        return None

    adf_t_stat = gamma / se_gamma
    if not math.isfinite(adf_t_stat):
        return None

    return (alpha, beta, residuals, r_squared, adf_t_stat)


def ols_cointegration_spread(
    y: Sequence[float],
    x: Sequence[float],
    *,
    force_python: bool = False,
) -> Optional[Tuple[float, float, List[float], float, float]]:
    """Compute OLS cointegration `(alpha, beta, residuals, r_squared, adf_t_stat)` or None."""
    if len(y) != len(x):
        raise ValueError(f"y length ({len(y)}) does not match x length ({len(x)})")
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "ols_cointegration_spread")
    ):
        record_kernel_call("ols_cointegration_spread", "rust")
        res = _rust_core.ols_cointegration_spread([float(v) for v in y], [float(v) for v in x])
        if res is None:
            return None
        alpha, beta, residuals, r2, adf_t = res
        return (float(alpha), float(beta), list(residuals), float(r2), float(adf_t))
    record_kernel_call("ols_cointegration_spread", "python")
    return _ols_cointegration_spread_python(y, x)


def _rolling_factor_regression_python(
    port_returns: Sequence[float],
    factor_returns: Sequence[float],
    window: int,
) -> Tuple[List[float], List[float], List[float]]:
    import math

    if len(port_returns) != len(factor_returns):
        raise ValueError(
            f"port_returns length ({len(port_returns)}) does not match factor_returns length ({len(factor_returns)})"
        )
    if window < 2:
        raise ValueError(f"window must be >= 2, got {window}")
    n = len(port_returns)
    if n == 0:
        return ([], [], [])

    yf = [float(v) for v in port_returns]
    xf = [float(v) for v in factor_returns]
    nan = float("nan")
    alphas: List[float] = []
    betas: List[float] = []
    r_squareds: List[float] = []

    for i in range(n):
        if i + 1 < window:
            alphas.append(nan)
            betas.append(nan)
            r_squareds.append(nan)
            continue
        start = i + 1 - window
        y_win = yf[start : i + 1]
        x_win = xf[start : i + 1]
        if not (all(math.isfinite(v) for v in y_win) and all(math.isfinite(v) for v in x_win)):
            alphas.append(nan)
            betas.append(nan)
            r_squareds.append(nan)
            continue
        if not (max(x_win) > min(x_win)):
            alphas.append(nan)
            betas.append(nan)
            r_squareds.append(nan)
            continue
        mean_x = sum(x_win) / window
        mean_y = sum(y_win) / window
        s_xx = 0.0
        s_xy = 0.0
        s_yy = 0.0
        for yi, xi in zip(y_win, x_win):
            dx = xi - mean_x
            dy = yi - mean_y
            s_xx += dx * dx
            s_xy += dx * dy
            s_yy += dy * dy
        if not (math.isfinite(s_xx) and math.isfinite(s_xy) and math.isfinite(s_yy)) or s_xx <= _COINT_VAR_EPS:
            alphas.append(nan)
            betas.append(nan)
            r_squareds.append(nan)
            continue
        beta = s_xy / s_xx
        alpha = mean_y - beta * mean_x
        if not (math.isfinite(beta) and math.isfinite(alpha)):
            alphas.append(nan)
            betas.append(nan)
            r_squareds.append(nan)
            continue
        ss_res = sum((yi - (alpha + beta * xi)) ** 2 for yi, xi in zip(y_win, x_win))
        r2 = max(0.0, min(1.0, 1.0 - ss_res / s_yy)) if s_yy > _COINT_VAR_EPS else 0.0
        alphas.append(alpha)
        betas.append(beta)
        r_squareds.append(r2)

    return (alphas, betas, r_squareds)


def rolling_factor_regression(
    port_returns: Sequence[float],
    factor_returns: Sequence[float],
    window: int,
    *,
    force_python: bool = False,
) -> Tuple[List[float], List[float], List[float]]:
    """Compute rolling OLS `(alphas, betas, r_squareds)` with NaN for warm-up/degenerate windows."""
    if len(port_returns) != len(factor_returns):
        raise ValueError(
            f"port_returns length ({len(port_returns)}) does not match factor_returns length ({len(factor_returns)})"
        )
    if int(window) < 2:
        raise ValueError(f"window must be >= 2, got {window}")
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "rolling_factor_regression")
    ):
        record_kernel_call("rolling_factor_regression", "rust")
        a, b, r2 = _rust_core.rolling_factor_regression(
            [float(v) for v in port_returns],
            [float(v) for v in factor_returns],
            int(window),
        )
        return (list(a), list(b), list(r2))
    record_kernel_call("rolling_factor_regression", "python")
    return _rolling_factor_regression_python(port_returns, factor_returns, int(window))


# ---------------------------------------------------------------------------
# 9. Portfolio Optimization & Correlated Monte Carlo Stress kernels
# ---------------------------------------------------------------------------

def _as_2d_float_lists(matrix: Any, name: str) -> List[List[float]]:
    if isinstance(matrix, np.ndarray):
        if matrix.ndim != 2:
            raise ValueError(f"{name} must be 2D, got {matrix.ndim}D")
        return [[float(v) for v in row] for row in matrix.tolist()]
    return [[float(v) for v in row] for row in matrix]


def _hrp_cluster_variance_py(cov: List[List[float]], items: List[int]) -> float:
    k = len(items)
    if k == 0:
        return 0.0
    if k == 1:
        return max(cov[items[0]][items[0]], 0.0)
    inv_var = [1.0 / max(cov[idx][idx], 1.0e-12) for idx in items]
    inv_sum = sum(inv_var)
    ivp = [v / inv_sum for v in inv_var] if inv_sum > 0.0 else [1.0 / k] * k
    quad = 0.0
    for a, ia in enumerate(items):
        wa = ivp[a]
        for b, ib in enumerate(items):
            quad += wa * cov[ia][ib] * ivp[b]
    return max(quad, 0.0)


def _hrp_weights_python(cov_matrix: List[List[float]]) -> List[float]:
    import math

    n = len(cov_matrix)
    if n == 0:
        return []
    for i, row in enumerate(cov_matrix):
        if len(row) != n:
            raise ValueError(f"cov_matrix must be square ({n}x{n}), row {i} has length {len(row)}")
        for j, v in enumerate(row):
            if not math.isfinite(v):
                raise ValueError(f"cov_matrix[{i}][{j}] is non-finite")

    cov = [[0.0] * n for _ in range(n)]
    for i in range(n):
        if cov_matrix[i][i] < -1.0e-12:
            raise ValueError(f"cov_matrix diagonal [{i}][{i}] must be non-negative, got {cov_matrix[i][i]}")
        cov[i][i] = max(cov_matrix[i][i], 0.0)
        for j in range(i + 1, n):
            sym = 0.5 * (cov_matrix[i][j] + cov_matrix[j][i])
            cov[i][j] = sym
            cov[j][i] = sym

    if n == 1:
        return [1.0]

    stds = [math.sqrt(cov[i][i]) for i in range(n)]
    total_clusters = 2 * n - 1
    dist = [[0.0] * total_clusters for _ in range(total_clusters)]
    for i in range(n):
        for j in range(i + 1, n):
            if stds[i] > 1.0e-15 and stds[j] > 1.0e-15:
                corr = max(-1.0, min(1.0, cov[i][j] / (stds[i] * stds[j])))
            else:
                corr = 0.0
            d = math.sqrt(max(0.5 * (1.0 - corr), 0.0))
            dist[i][j] = d
            dist[j][i] = d

    active = [i < n for i in range(total_clusters)]
    children: List[Optional[Tuple[int, int]]] = [None] * total_clusters
    for step in range(n - 1):
        best_d = float("inf")
        best_a = 0
        best_b = 0
        limit = n + step
        for a in range(limit):
            if not active[a]:
                continue
            for b in range(a + 1, limit):
                if not active[b]:
                    continue
                if dist[a][b] < best_d:
                    best_d = dist[a][b]
                    best_a = a
                    best_b = b
        new_id = n + step
        children[new_id] = (best_a, best_b)
        active[best_a] = False
        active[best_b] = False
        active[new_id] = True
        for k in range(new_id):
            if active[k]:
                d = min(dist[best_a][k], dist[best_b][k])
                dist[new_id][k] = d
                dist[k][new_id] = d

    order: List[int] = []
    stack = [total_clusters - 1]
    while stack:
        node = stack.pop()
        ch = children[node]
        if ch is not None:
            stack.append(ch[1])
            stack.append(ch[0])
        else:
            order.append(node)

    weights = [1.0] * n
    clusters: List[List[int]] = [order]
    while clusters:
        next_clusters: List[List[int]] = []
        for cluster in clusters:
            if len(cluster) <= 1:
                continue
            mid = len(cluster) // 2
            left = cluster[:mid]
            right = cluster[mid:]
            v_left = _hrp_cluster_variance_py(cov, left)
            v_right = _hrp_cluster_variance_py(cov, right)
            denom = v_left + v_right
            alpha = max(0.0, min(1.0, 1.0 - v_left / denom)) if (denom > 1.0e-18 and math.isfinite(denom)) else 0.5
            for idx in left:
                weights[idx] *= alpha
            for idx in right:
                weights[idx] *= 1.0 - alpha
            if len(left) > 1:
                next_clusters.append(left)
            if len(right) > 1:
                next_clusters.append(right)
        clusters = next_clusters

    sum_w = sum(max(w, 0.0) for w in weights)
    if sum_w > 0.0 and math.isfinite(sum_w):
        return [max(w, 0.0) / sum_w for w in weights]
    return [1.0 / n] * n


def hrp_weights(
    cov_matrix: np.ndarray | Sequence[Sequence[float]],
    *,
    force_python: bool = False,
) -> List[float]:
    """Compute Hierarchical Risk Parity (HRP) weights summing to 1.0."""
    mat = _as_2d_float_lists(cov_matrix, "cov_matrix")
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "hrp_weights")
    ):
        record_kernel_call("hrp_weights", "rust")
        return list(_rust_core.hrp_weights(mat))
    record_kernel_call("hrp_weights", "python")
    return _hrp_weights_python(mat)


def _project_capped_simplex_py(v: List[float], cap: float) -> List[float]:
    n = len(v)
    if n == 0:
        return []
    if n == 1:
        return [1.0]
    lo = min(v) - cap - 1.0
    hi = max(v) + 1.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        s = sum(max(0.0, min(cap, x - mid)) for x in v)
        if s > 1.0:
            lo = mid
        else:
            hi = mid
        if (hi - lo) <= 1.0e-15 * (1.0 + abs(lo) + abs(hi)):
            break
    tau = 0.5 * (lo + hi)
    w = [max(0.0, min(cap, x - tau)) for x in v]
    s = sum(w)
    if abs(s - 1.0) > 1.0e-12 and s > 0.0:
        w = [wi / s for wi in w]
    return w


def _cvar_and_subgrad_py(
    returns_matrix: List[List[float]],
    w: List[float],
    confidence: float,
) -> Tuple[float, List[float]]:
    import math

    t_len = len(returns_matrix)
    n = len(w)
    losses = [(-sum(row[j] * w[j] for j in range(n)), t) for t, row in enumerate(returns_matrix)]
    losses.sort(key=lambda item: (-item[0], item[1]))
    q = (1.0 - confidence) * t_len
    grad = [0.0] * n
    if q <= 1.0:
        worst_loss, idx = losses[0]
        return (worst_loss, [-returns_matrix[idx][j] for j in range(n)])
    m = min(int(math.floor(q)), t_len)
    frac = max(q - m, 0.0)
    cvar_sum = 0.0
    for k in range(m):
        loss, idx = losses[k]
        cvar_sum += loss
        row = returns_matrix[idx]
        for j in range(n):
            grad[j] -= row[j]
    if m < t_len and frac > 0.0:
        loss, idx = losses[m]
        cvar_sum += frac * loss
        row = returns_matrix[idx]
        for j in range(n):
            grad[j] -= frac * row[j]
    inv_q = 1.0 / q
    return (cvar_sum * inv_q, [g * inv_q for g in grad])


def _min_cvar_weights_python(
    returns_matrix: List[List[float]],
    confidence: float,
    max_weight: float,
    n_iters: int,
) -> List[float]:
    import math

    if not returns_matrix:
        raise ValueError("returns_matrix must be non-empty")
    n = len(returns_matrix[0])
    if n == 0:
        raise ValueError("returns_matrix must have at least 1 asset column")
    for t, row in enumerate(returns_matrix):
        if len(row) != n:
            raise ValueError(f"returns_matrix row {t} has length {len(row)}, expected {n}")
        for j, v in enumerate(row):
            if not math.isfinite(v):
                raise ValueError(f"returns_matrix[{t}][{j}] is non-finite")
    if not math.isfinite(confidence) or confidence <= 0.0 or confidence >= 1.0:
        raise ValueError(f"confidence must be finite and strictly in (0, 1), got {confidence}")
    if not math.isfinite(max_weight) or max_weight <= 0.0:
        raise ValueError(f"max_weight must be finite and > 0, got {max_weight}")
    cap = min(max_weight, 1.0)
    if cap * n < 1.0 - 1.0e-12:
        raise ValueError(f"infeasible capped simplex: n_assets ({n}) * max_weight ({cap}) < 1.0")
    if n == 1:
        return [1.0]

    w = [1.0 / n] * n
    if n_iters == 0:
        return w

    best_cvar, grad = _cvar_and_subgrad_py(returns_matrix, w, confidence)
    best_w = list(w)
    for it in range(n_iters):
        g_norm = math.sqrt(sum(g * g for g in grad))
        if g_norm > 1.0e-15 and math.isfinite(g_norm):
            step = 0.5 / math.sqrt(it + 1.0)
            scale = step / g_norm
            cand = [wi - scale * gi for wi, gi in zip(w, grad)]
            w = _project_capped_simplex_py(cand, cap)
        cvar_val, next_grad = _cvar_and_subgrad_py(returns_matrix, w, confidence)
        if math.isfinite(cvar_val) and cvar_val < best_cvar:
            best_cvar = cvar_val
            best_w = list(w)
        grad = next_grad
    return best_w


def min_cvar_weights(
    returns_matrix: np.ndarray | Sequence[Sequence[float]],
    confidence: float = 0.95,
    max_weight: float = 1.0,
    n_iters: int = 200,
    *,
    force_python: bool = False,
) -> List[float]:
    """Optimize Rockafellar-Uryasev Min-CVaR weights on the capped simplex."""
    mat = _as_2d_float_lists(returns_matrix, "returns_matrix")
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "min_cvar_weights")
    ):
        record_kernel_call("min_cvar_weights", "rust")
        return list(_rust_core.min_cvar_weights(mat, float(confidence), float(max_weight), int(n_iters)))
    record_kernel_call("min_cvar_weights", "python")
    return _min_cvar_weights_python(mat, float(confidence), float(max_weight), int(n_iters))


_MASK64 = 0xFFFFFFFFFFFFFFFF


def _splitmix64_next_py(state: int) -> Tuple[int, int]:
    state = (state + 0x9E3779B97F4A7C15) & _MASK64
    z = state
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    return state, (z ^ (z >> 31)) & _MASK64


def _path_rng_seed_py(seed_u64: int, path_idx: int) -> int:
    state = (seed_u64 ^ ((path_idx * 0xD1B54A32D192ED03) & _MASK64)) & _MASK64
    _, mixed = _splitmix64_next_py(state)
    return mixed


def _cholesky_psd_safe_py(cov: List[List[float]]) -> List[List[float]]:
    import math

    n = len(cov)
    max_diag = max([1.0] + [abs(cov[i][i]) for i in range(n)])
    for jit_rel in (0.0, 1.0e-12, 1.0e-10, 1.0e-8, 1.0e-6, 1.0e-5, 1.0e-4, 1.0e-3):
        jitter = jit_rel * max_diag
        chol = [[0.0] * n for _ in range(n)]
        ok = True
        for i in range(n):
            for j in range(i + 1):
                s = cov[i][j] + (jitter if i == j else 0.0)
                for k in range(j):
                    s -= chol[i][k] * chol[j][k]
                if i == j:
                    if s > 0.0 and math.isfinite(s):
                        chol[i][j] = math.sqrt(s)
                    elif s >= -1.0e-15 * max_diag and jit_rel > 0.0:
                        chol[i][j] = 0.0
                    else:
                        ok = False
                        break
                elif chol[j][j] > 0.0:
                    chol[i][j] = s / chol[j][j]
                else:
                    chol[i][j] = 0.0
            if not ok:
                break
        if ok:
            return chol
    raise ValueError("cov_matrix is not positive semi-definite")


def _linear_quantile_py(sorted_vals: List[float], q: float) -> float:
    import math

    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _monte_carlo_stress_paths_python(
    weights: Sequence[float],
    mean_returns: Sequence[float],
    cov_matrix: List[List[float]],
    n_paths: int,
    horizon_days: int,
    seed: int,
) -> Tuple[float, float, float, float, float, float]:
    import math

    wf = [float(v) for v in weights]
    mf = [float(v) for v in mean_returns]
    n = len(wf)
    if n == 0:
        raise ValueError("weights must be non-empty")
    if len(mf) != n:
        raise ValueError(f"mean_returns length ({len(mf)}) does not match weights length ({n})")
    if len(cov_matrix) != n or any(len(r) != n for r in cov_matrix):
        raise ValueError(f"cov_matrix must be square ({n}x{n})")
    if not (
        all(math.isfinite(v) for v in wf)
        and all(math.isfinite(v) for v in mf)
        and all(math.isfinite(v) for row in cov_matrix for v in row)
    ):
        raise ValueError("weights, mean_returns, and cov_matrix must all be finite")
    if n_paths <= 0:
        raise ValueError("n_paths must be >= 1")
    if horizon_days == 0:
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    cov = [[0.0] * n for _ in range(n)]
    for i in range(n):
        if cov_matrix[i][i] < -1.0e-12:
            raise ValueError(f"cov_matrix diagonal [{i}][{i}] must be non-negative, got {cov_matrix[i][i]}")
        cov[i][i] = max(cov_matrix[i][i], 0.0)
        for j in range(i + 1, n):
            sym = 0.5 * (cov_matrix[i][j] + cov_matrix[j][i])
            cov[i][j] = sym
            cov[j][i] = sym

    chol = _cholesky_psd_safe_py(cov)
    h_f = float(horizon_days)
    sqrt_h = math.sqrt(h_f)
    drifts = [(mf[i] - 0.5 * cov[i][i]) * h_f for i in range(n)]
    if any(not math.isfinite(d) for d in drifts):
        raise ValueError("drifts overflowed to non-finite values")
    inv_2_53 = 1.0 / float(1 << 53)
    two_pi = 2.0 * math.pi
    seed_u64 = int(seed) & _MASK64

    terminal_returns: List[float] = []
    for p in range(n_paths):
        rng = _path_rng_seed_py(seed_u64, p)
        z = [0.0] * n
        k = 0
        while k < n:
            rng, b1 = _splitmix64_next_py(rng)
            rng, b2 = _splitmix64_next_py(rng)
            u1 = ((b1 >> 11) + 0.5) * inv_2_53
            u2 = ((b2 >> 11) + 0.5) * inv_2_53
            r = math.sqrt(-2.0 * math.log(u1))
            theta = two_pi * u2
            z[k] = r * math.cos(theta)
            if k + 1 < n:
                z[k + 1] = r * math.sin(theta)
            k += 2

        port_ret = 0.0
        for i in range(n):
            shock = sum(chol[i][j] * z[j] for j in range(i + 1))
            log_ret = drifts[i] + sqrt_h * shock
            if not math.isfinite(log_ret) or log_ret > 709.0:
                raise ValueError("simulated terminal returns overflowed to non-finite values")
            asset_ret = _safe_exp(log_ret) - 1.0
            port_ret += wf[i] * asset_ret
            if not math.isfinite(port_ret):
                raise ValueError("simulated terminal returns overflowed to non-finite values")
        terminal_returns.append(port_ret)

    terminal_returns.sort()
    p5 = _linear_quantile_py(terminal_returns, 0.05)
    p25 = _linear_quantile_py(terminal_returns, 0.25)
    p50 = _linear_quantile_py(terminal_returns, 0.50)
    p75 = _linear_quantile_py(terminal_returns, 0.75)
    p95 = _linear_quantile_py(terminal_returns, 0.95)

    tail = [r for r in terminal_returns if r <= p5]
    es95 = (sum(tail) / len(tail)) if tail else p5
    if not all(math.isfinite(v) for v in (p5, p25, p50, p75, p95, es95)):
        raise ValueError("simulated quantile outputs overflowed to non-finite values")
    return (p5, p25, p50, p75, p95, es95)


def monte_carlo_stress_paths(
    weights: Sequence[float],
    mean_returns: Sequence[float],
    cov_matrix: np.ndarray | Sequence[Sequence[float]],
    n_paths: int = 5000,
    horizon_days: int = 21,
    seed: int = 42,
    *,
    force_python: bool = False,
) -> Tuple[float, float, float, float, float, float]:
    """Simulate correlated multi-asset GBM terminal return `(p5, p25, p50, p75, p95, es95)`."""
    mat = _as_2d_float_lists(cov_matrix, "cov_matrix")
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "monte_carlo_stress_paths")
    ):
        record_kernel_call("monte_carlo_stress_paths", "rust")
        res = _rust_core.monte_carlo_stress_paths(
            [float(v) for v in weights],
            [float(v) for v in mean_returns],
            mat,
            int(n_paths),
            int(horizon_days),
            int(seed) & _MASK64,
        )
        return tuple(float(v) for v in res)  # type: ignore[return-value]
    record_kernel_call("monte_carlo_stress_paths", "python")
    return _monte_carlo_stress_paths_python(weights, mean_returns, mat, int(n_paths), int(horizon_days), int(seed))


# ---------------------------------------------------------------------------
# 10. Portfolio Performance & Tear-Sheet Primitives (performance.rs)
# ---------------------------------------------------------------------------


def _compute_drawdown_series_python(
    returns: Sequence[float],
) -> Tuple[List[float], float, int, int, int]:
    import math

    n = len(returns)
    if n == 0:
        return ([], 0.0, 0, 0, 0)

    series: List[float] = []
    equity = 1.0
    running_peak = 1.0
    running_peak_idx = 0
    max_dd = 0.0
    best_peak_idx = 0
    best_trough_idx = 0
    cur_duration = 0
    max_duration = 0

    for i, raw_r in enumerate(returns):
        rf = float(raw_r)
        r = max(rf, -1.0) if math.isfinite(rf) else 0.0
        next_equity = equity * (1.0 + r)
        if math.isfinite(next_equity):
            equity = next_equity

        if equity >= running_peak:
            running_peak = equity
            running_peak_idx = i
            cur_duration = 0
            series.append(0.0)
        else:
            if running_peak > 0.0 and math.isfinite(running_peak):
                dd = max(-1.0, min(0.0, (equity / running_peak) - 1.0))
            else:
                dd = 0.0
            cur_duration += 1
            if cur_duration > max_duration:
                max_duration = cur_duration
            if dd < max_dd:
                max_dd = dd
                best_peak_idx = running_peak_idx
                best_trough_idx = i
            series.append(dd)

    return (series, max_dd, best_peak_idx, best_trough_idx, max_duration)


def compute_drawdown_series(
    returns: Sequence[float] | np.ndarray,
    *,
    force_python: bool = False,
) -> Tuple[List[float], float, int, int, int]:
    """Compute `(drawdown_series, max_drawdown, peak_index, trough_index, max_drawdown_duration_bars)`."""
    ret_list = [float(v) for v in returns]
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "compute_drawdown_series")
    ):
        record_kernel_call("compute_drawdown_series", "rust")
        series, max_dd, peak_i, trough_i, max_dur = _rust_core.compute_drawdown_series(ret_list)
        return (list(series), float(max_dd), int(peak_i), int(trough_i), int(max_dur))
    record_kernel_call("compute_drawdown_series", "python")
    return _compute_drawdown_series_python(ret_list)


def _compute_rolling_sharpe_vol_python(
    returns: Sequence[float],
    window: int,
    rf_daily: float,
    annualization: float,
) -> Tuple[List[float], List[float]]:
    import math

    n = len(returns)
    if n == 0:
        return ([], [])
    if (
        window < 2
        or window > n
        or not math.isfinite(rf_daily)
        or not math.isfinite(annualization)
        or annualization <= 0.0
    ):
        return ([float("nan")] * n, [float("nan")] * n)

    roll_vol = [float("nan")] * n
    roll_sharpe = [float("nan")] * n

    w_f = float(window)
    inv_w = 1.0 / w_f
    inv_wm1 = 1.0 / (w_f - 1.0)
    sqrt_ann = math.sqrt(annualization)

    s = 0.0
    s2 = 0.0
    peak_sq = 0.0
    invalid_count = 0

    for i in range(n):
        r_in = float(returns[i])
        if math.isfinite(r_in):
            r_sq = r_in * r_in
            s += r_in
            s2 += r_sq
            if r_sq > peak_sq:
                peak_sq = r_sq
        else:
            invalid_count += 1

        if i >= window:
            r_out = float(returns[i - window])
            if math.isfinite(r_out):
                s -= r_out
                s2 -= r_out * r_out
            else:
                invalid_count -= 1

        if i + 1 < window or invalid_count > 0:
            continue

        sl = returns[i + 1 - window : i + 1]
        if not math.isfinite(s) or not math.isfinite(s2):
            s = sum(sl)
            s2 = sum(v * v for v in sl)
            peak_sq = max((v * v for v in sl), default=0.0)

        mean = s * inv_w
        var = (s2 - s * mean) * inv_wm1
        if (
            not math.isfinite(var)
            or var <= 1.0e-9 * (peak_sq + s2 * inv_w + 1.0e-30)
            or s2 <= 1.0e-6 * peak_sq
        ):
            exact_sum = sum(sl)
            exact_mean = exact_sum * inv_w
            mean = exact_mean
            if math.isfinite(exact_mean):
                var = sum((v - exact_mean) * (v - exact_mean) for v in sl) * inv_wm1
                s = exact_sum
                s2 = sum(v * v for v in sl)
                peak_sq = max((v * v for v in sl), default=0.0)
            else:
                var = float("nan")

        if not math.isfinite(var):
            roll_vol[i] = float("nan")
            roll_sharpe[i] = float("nan")
            continue

        if var <= 1.0e-30 * (mean * mean + 1.0):
            roll_vol[i] = 0.0
            roll_sharpe[i] = float("nan")
            continue

        std_daily = math.sqrt(var)
        ann_vol = std_daily * sqrt_ann
        roll_vol[i] = ann_vol if math.isfinite(ann_vol) else float("nan")
        if std_daily > 1.0e-15 and math.isfinite(ann_vol):
            sr = ((mean - rf_daily) / std_daily) * sqrt_ann
            roll_sharpe[i] = sr if math.isfinite(sr) else float("nan")
        else:
            roll_sharpe[i] = float("nan")

    return (roll_vol, roll_sharpe)


def compute_rolling_sharpe_vol(
    returns: Sequence[float] | np.ndarray,
    window: int,
    rf_daily: float = 0.0,
    annualization: float = 252.0,
    *,
    force_python: bool = False,
) -> Tuple[List[float], List[float]]:
    """Compute O(N) `(rolling_annualized_vol, rolling_annualized_sharpe)`."""
    ret_list = [float(v) for v in returns]
    w = int(window)
    rf = float(rf_daily)
    ann = float(annualization)
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "compute_rolling_sharpe_vol")
    ):
        record_kernel_call("compute_rolling_sharpe_vol", "rust")
        vol, sr = _rust_core.compute_rolling_sharpe_vol(ret_list, w, rf, ann)
        return (list(vol), list(sr))
    record_kernel_call("compute_rolling_sharpe_vol", "python")
    return _compute_rolling_sharpe_vol_python(ret_list, w, rf, ann)


def _compute_tear_sheet_metrics_python(
    returns: Sequence[float],
    benchmark_returns: Optional[Sequence[float]],
    rf_annual: float,
    annualization: float,
) -> Dict[str, float]:
    import math

    base_keys = (
        "cagr",
        "annualized_vol",
        "sharpe",
        "sortino",
        "calmar",
        "max_drawdown",
        "var_95",
        "cvar_95",
        "var_99",
        "cvar_99",
        "win_rate",
        "profit_factor",
    )
    bm_keys = (
        "beta",
        "alpha",
        "tracking_error",
        "information_ratio",
        "upside_capture",
        "downside_capture",
    )
    has_matching_bm = benchmark_returns is not None and len(benchmark_returns) == len(returns)

    def _all_nan() -> Dict[str, float]:
        res = {k: float("nan") for k in base_keys}
        if has_matching_bm:
            for k in bm_keys:
                res[k] = float("nan")
        return res

    if not math.isfinite(annualization) or annualization <= 0.0 or not math.isfinite(rf_annual):
        return _all_nan()

    clean = [float(v) for v in returns if math.isfinite(float(v))]
    n = len(clean)
    if n == 0:
        return _all_nan()

    n_f = float(n)
    rf_daily = rf_annual / annualization
    sqrt_ann = math.sqrt(annualization)

    sum_r = 0.0
    wins = 0
    gross_profit = 0.0
    gross_loss = 0.0
    total_growth = 1.0
    wiped_out = False

    for r in clean:
        sum_r += r
        if r > 0.0:
            wins += 1
            gross_profit += r
        elif r < 0.0:
            gross_loss += -r
        step = 1.0 + max(r, -1.0)
        if step <= 0.0:
            wiped_out = True
            total_growth = 0.0
        elif not wiped_out:
            total_growth *= step

    mean_daily = sum_r / n_f
    years = n_f / annualization
    if wiped_out or total_growth <= 0.0:
        cagr = -1.0
    elif years > 0.0 and math.isfinite(total_growth):
        try:
            v = (total_growth ** (1.0 / years)) - 1.0
            cagr = v if math.isfinite(v) else float("nan")
        except OverflowError:
            cagr = float("nan")
    else:
        cagr = float("nan")

    if n >= 2:
        ss = sum((r - mean_daily) ** 2 for r in clean)
        var = max(0.0, ss / (n_f - 1.0))
        v = math.sqrt(var) * sqrt_ann
        annualized_vol = v if math.isfinite(v) else float("nan")
    else:
        annualized_vol = float("nan")

    if math.isfinite(annualized_vol) and annualized_vol > 1.0e-15:
        sr = ((mean_daily - rf_daily) * annualization) / annualized_vol
        sharpe = sr if math.isfinite(sr) else float("nan")
    else:
        sharpe = float("nan")

    downside_sq = sum(min(r - rf_daily, 0.0) ** 2 for r in clean)
    downside_dev_ann = math.sqrt(downside_sq / n_f) * sqrt_ann
    if math.isfinite(downside_dev_ann) and downside_dev_ann > 1.0e-15:
        so = ((mean_daily - rf_daily) * annualization) / downside_dev_ann
        sortino = so if math.isfinite(so) else float("nan")
    else:
        sortino = float("nan")

    _, max_drawdown, _, _, _ = _compute_drawdown_series_python(clean)
    if math.isfinite(cagr) and max_drawdown < -1.0e-15:
        c_val = cagr / abs(max_drawdown)
        calmar = c_val if math.isfinite(c_val) else float("nan")
    else:
        calmar = float("nan")

    sorted_r = sorted(clean)

    def _q_cvar(alpha: float) -> Tuple[float, float]:
        q = _linear_quantile_py(sorted_r, alpha)
        tail = [v for v in sorted_r if v <= q]
        cvar = (sum(tail) / len(tail)) if tail else q
        return (q, cvar)

    var_95, cvar_95 = _q_cvar(0.05)
    var_99, cvar_99 = _q_cvar(0.01)

    win_rate = float(wins) / n_f
    if gross_loss > 1.0e-15:
        pf = gross_profit / gross_loss
        profit_factor = pf if math.isfinite(pf) else float("nan")
    else:
        profit_factor = float("nan")

    out: Dict[str, float] = {
        "cagr": cagr,
        "annualized_vol": annualized_vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown": max_drawdown,
        "var_95": var_95,
        "cvar_95": cvar_95,
        "var_99": var_99,
        "cvar_99": cvar_99,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
    }

    if has_matching_bm and benchmark_returns is not None:
        pairs = [
            (float(p), float(b))
            for p, b in zip(returns, benchmark_returns)
            if math.isfinite(float(p)) and math.isfinite(float(b))
        ]
        m = len(pairs)
        if m >= 2:
            m_f = float(m)
            mean_p = sum(p for p, _ in pairs) / m_f
            mean_b = sum(b for _, b in pairs) / m_f
            cov_pb = sum((p - mean_p) * (b - mean_b) for p, b in pairs)
            var_b = sum((b - mean_b) ** 2 for _, b in pairs)

            if var_b > 1.0e-30:
                b_val = cov_pb / var_b
                beta = b_val if math.isfinite(b_val) else float("nan")
            else:
                beta = float("nan")

            if math.isfinite(beta):
                a_val = ((mean_p - rf_daily) - beta * (mean_b - rf_daily)) * annualization
                alpha = a_val if math.isfinite(a_val) else float("nan")
            else:
                alpha = float("nan")

            active = [p - b for p, b in pairs]
            mean_active = sum(active) / m_f
            active_ss = sum((a - mean_active) ** 2 for a in active)
            tracking_error = math.sqrt(max(0.0, active_ss / (m_f - 1.0))) * sqrt_ann
            if math.isfinite(tracking_error) and tracking_error > 1.0e-15:
                ir = (mean_active * annualization) / tracking_error
                information_ratio = ir if math.isfinite(ir) else float("nan")
            else:
                information_ratio = float("nan")

            up_pairs = [(p, b) for p, b in pairs if b > 0.0]
            dn_pairs = [(p, b) for p, b in pairs if b < 0.0]
            up_b_sum = sum(b for _, b in up_pairs)
            dn_b_sum = sum(b for _, b in dn_pairs)

            if up_pairs and abs(up_b_sum) > 1.0e-15:
                uc = sum(p for p, _ in up_pairs) / up_b_sum
                upside_capture = uc if math.isfinite(uc) else float("nan")
            else:
                upside_capture = float("nan")

            if dn_pairs and abs(dn_b_sum) > 1.0e-15:
                dc = sum(p for p, _ in dn_pairs) / dn_b_sum
                downside_capture = dc if math.isfinite(dc) else float("nan")
            else:
                downside_capture = float("nan")

            out["beta"] = beta
            out["alpha"] = alpha
            out["tracking_error"] = tracking_error
            out["information_ratio"] = information_ratio
            out["upside_capture"] = upside_capture
            out["downside_capture"] = downside_capture
        else:
            for k in bm_keys:
                out[k] = float("nan")

    return out


def compute_tear_sheet_metrics(
    returns: Sequence[float] | np.ndarray,
    benchmark_returns: Optional[Sequence[float] | np.ndarray] = None,
    rf_annual: float = 0.0,
    annualization: float = 252.0,
    *,
    force_python: bool = False,
) -> Dict[str, float]:
    """Compute tear-sheet performance, tail-risk, and optional benchmark metrics."""
    ret_list = [float(v) for v in returns]
    bm_list = [float(v) for v in benchmark_returns] if benchmark_returns is not None else None
    rf = float(rf_annual)
    ann = float(annualization)
    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "compute_tear_sheet_metrics")
    ):
        record_kernel_call("compute_tear_sheet_metrics", "rust")
        res = _rust_core.compute_tear_sheet_metrics(ret_list, bm_list, rf, ann)
        return {str(k): float(v) for k, v in res.items()}
    record_kernel_call("compute_tear_sheet_metrics", "python")
    return _compute_tear_sheet_metrics_python(ret_list, bm_list, rf, ann)


# ---------------------------------------------------------------------------
# 10. Rayon-parallel Batch Moving-Block Bootstrap & Student-t Marginal MLE
# ---------------------------------------------------------------------------

_BOOTSTRAP_METRIC_NAMES: Tuple[str, ...] = (
    "annual_return",
    "annual_volatility",
    "sharpe_ratio",
    "sortino_ratio",
    "hit_ratio",
    "var_95",
    "cvar_95",
    "max_drawdown",
)

_MASK64 = 0xFFFFFFFFFFFFFFFF
_STUDENT_T_DF_MIN = 2.05
_STUDENT_T_DF_MAX = 200.0
_STUDENT_T_MIN_OBS = 10


def _rotl64(x: int, k: int) -> int:
    return ((x << k) | (x >> (64 - k))) & _MASK64


def _xoshiro256pp_starts(
    seed: int,
    stream_idx: int,
    n_resamples: int,
    starts_count: int,
    n_obs: int,
) -> np.ndarray:
    """Deterministic SplitMix64 + Xoshiro256++ block start indices matching Rust bit-for-bit."""
    state = (int(seed) + int(stream_idx) * 0x9E3779B97F4A7C15) & _MASK64
    s = [0, 0, 0, 0]
    for i in range(4):
        state = (state + 0x9E3779B97F4A7C15) & _MASK64
        z = state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
        s[i] = (z ^ (z >> 31)) & _MASK64

    s0, s1, s2, s3 = s
    total = n_resamples * starts_count
    starts = np.empty(total, dtype=np.int64)
    for idx in range(total):
        res = (_rotl64((s0 + s3) & _MASK64, 23) + s0) & _MASK64
        t = (s1 << 17) & _MASK64
        s2 ^= s0
        s3 ^= s1
        s1 ^= s2
        s0 ^= s3
        s2 ^= t
        s3 = _rotl64(s3, 45)
        starts[idx] = res % n_obs
    return starts.reshape((n_resamples, starts_count))


def _eval_risk_metrics_matrix_py(
    matrix_2d: np.ndarray,
    risk_free_rate: float,
) -> Dict[str, np.ndarray]:
    """Evaluate all 8 realized-risk formulas on `(n_obs, n_cols)` float64 matrix."""
    n_obs = matrix_2d.shape[0]
    n_cols = matrix_2d.shape[1]
    if n_obs == 0:
        return {name: np.full(n_cols, np.nan, dtype=np.float64) for name in _BOOTSTRAP_METRIC_NAMES}

    periods = 252.0
    root_periods = float(np.sqrt(periods))
    daily_rf = float(risk_free_rate) / periods

    mean = matrix_2d.mean(axis=0)
    ann_ret = mean * periods

    if n_obs >= 2:
        ptp = np.ptp(matrix_2d, axis=0)
        std_ddof1 = matrix_2d.std(axis=0, ddof=1)
        ann_vol = np.where(ptp > 0.0, std_ddof1 * root_periods, 0.0)
    else:
        ann_vol = np.full(n_cols, np.nan, dtype=np.float64)

    with np.errstate(divide="ignore", invalid="ignore"):
        sharpe = np.where(
            np.isfinite(ann_vol) & (ann_vol > 0.0),
            (ann_ret - risk_free_rate) / ann_vol,
            np.nan,
        )
        shortfall = np.minimum(0.0, matrix_2d - daily_rf)
        downside = np.sqrt((shortfall * shortfall).mean(axis=0)) * root_periods
        sortino = np.where(
            np.isfinite(downside) & (downside > 0.0),
            (ann_ret - risk_free_rate) / downside,
            np.nan,
        )

    hit_ratio = (matrix_2d > 0.0).mean(axis=0)
    var_95 = np.percentile(matrix_2d, 5, axis=0)
    mask = matrix_2d <= var_95[None, :]
    support = mask.sum(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        cvar_95 = np.where(
            support > 0,
            np.where(mask, matrix_2d, 0.0).sum(axis=0) / support,
            np.nan,
        )

    wealth = np.cumprod(1.0 + matrix_2d, axis=0)
    extended = np.vstack([np.ones((1, n_cols), dtype=np.float64), wealth])
    running_peak = np.maximum.accumulate(extended, axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        max_drawdown = ((extended - running_peak) / running_peak).min(axis=0)

    return {
        "annual_return": ann_ret,
        "annual_volatility": ann_vol,
        "sharpe_ratio": sharpe,
        "sortino_ratio": sortino,
        "hit_ratio": hit_ratio,
        "var_95": var_95,
        "cvar_95": cvar_95,
        "max_drawdown": max_drawdown,
    }


def _summarize_bootstrap_tuple(
    point: float,
    se: float,
    ci_low: float,
    ci_high: float,
    finite_count: int,
) -> Dict[str, Any]:
    import math

    return {
        "point": float(point) if math.isfinite(point) else None,
        "se": float(se) if math.isfinite(se) else None,
        "ci_low": float(ci_low) if math.isfinite(ci_low) else None,
        "ci_high": float(ci_high) if math.isfinite(ci_high) else None,
        "finite_count": int(finite_count),
    }


def _batch_block_bootstrap_risk_python(
    series_list: Sequence[Sequence[float] | np.ndarray],
    block_size: int,
    n_resamples: int,
    risk_free_rate: float,
    seed: int,
) -> List[Dict[str, Dict[str, Any]]]:
    results: List[Dict[str, Dict[str, Any]]] = []
    for s_idx, raw in enumerate(series_list):
        arr = np.asarray(raw, dtype=np.float64).ravel()
        clean = arr[np.isfinite(arr)]
        n = int(clean.size)

        pt_map = _eval_risk_metrics_matrix_py(clean.reshape((-1, 1)), risk_free_rate)
        if n < 2 or n_resamples <= 0:
            results.append(
                {
                    name: _summarize_bootstrap_tuple(
                        float(pt_map[name][0]), float("nan"), float("nan"), float("nan"), 0
                    )
                    for name in _BOOTSTRAP_METRIC_NAMES
                }
            )
            continue

        if block_size <= 0:
            eff_block = max(1, min(n, int(round(float(n) ** (1.0 / 3.0)))))
        else:
            eff_block = max(1, min(n, int(block_size)))

        starts_count = (n + eff_block - 1) // eff_block
        starts = _xoshiro256pp_starts(seed, s_idx, n_resamples, starts_count, n)
        offsets = np.arange(eff_block, dtype=np.int64)
        indices = ((starts[:, :, None] + offsets[None, None, :]) % n).reshape(
            (n_resamples, starts_count * eff_block)
        )[:, :n]
        # Shape (n, n_resamples)
        samples = clean[indices].T
        draw_map = _eval_risk_metrics_matrix_py(samples, risk_free_rate)

        entry: Dict[str, Dict[str, Any]] = {}
        for name in _BOOTSTRAP_METRIC_NAMES:
            pt = float(pt_map[name][0])
            draws = draw_map[name]
            finite = draws[np.isfinite(draws)]
            cnt = int(finite.size)
            se = float(finite.std(ddof=1)) if cnt > 1 else float("nan")
            if cnt >= 30:
                lo, hi = np.percentile(finite, [2.5, 97.5])
                ci_low, ci_high = float(lo), float(hi)
            else:
                ci_low, ci_high = float("nan"), float("nan")
            entry[name] = _summarize_bootstrap_tuple(pt, se, ci_low, ci_high, cnt)
        results.append(entry)
    return results


def batch_block_bootstrap_risk(
    series_list: Sequence[Sequence[float] | np.ndarray],
    block_size: int = 0,
    n_resamples: int = 1000,
    risk_free_rate: float = 0.0,
    seed: int = 20260925,
    *,
    force_python: bool = False,
) -> List[Dict[str, Dict[str, Any]]]:
    """Compute moving-block bootstrap distributions across K return series in parallel.

    - `block_size == 0` uses Politis & White (2004) `max(1, round(n^(1/3)))` per series.
    - Returns a list of dicts keyed by metric name with `{point, se, ci_low, ci_high, finite_count}`.
    """
    rf = float(risk_free_rate)
    if not np.isfinite(rf):
        raise ValueError(f"risk_free_rate must be finite, got {risk_free_rate}")
    b_size = max(0, int(block_size))
    n_res = max(0, int(n_resamples))
    seed_u64 = int(seed) & _MASK64

    if not series_list:
        return []

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "batch_block_bootstrap_risk")
    ):
        record_kernel_call("batch_block_bootstrap_risk", "rust")
        py_series = [np.asarray(s, dtype=np.float64).ravel().tolist() for s in series_list]
        raw_out = _rust_core.batch_block_bootstrap_risk(
            py_series, b_size, n_res, rf, seed_u64
        )
        return [
            {
                str(k): _summarize_bootstrap_tuple(
                    float(v[0]), float(v[1]), float(v[2]), float(v[3]), int(v[4])
                )
                for k, v in item.items()
            }
            for item in raw_out
        ]

    record_kernel_call("batch_block_bootstrap_risk", "python")
    return _batch_block_bootstrap_risk_python(series_list, b_size, n_res, rf, seed_u64)


def _fit_student_t_df_batch_python(
    series_list: Sequence[Sequence[float] | np.ndarray],
) -> List[Optional[float]]:
    out: List[Optional[float]] = []
    for raw in series_list:
        arr = np.asarray(raw, dtype=np.float64).ravel()
        if arr.size < _STUDENT_T_MIN_OBS or not np.isfinite(arr).all():
            out.append(None)
            continue
        if float(np.ptp(arr)) <= 0.0:
            out.append(None)
            continue
        try:
            df_fit = float(stats.t.fit(arr)[0])
            if np.isfinite(df_fit):
                out.append(float(np.clip(df_fit, _STUDENT_T_DF_MIN, _STUDENT_T_DF_MAX)))
            else:
                out.append(None)
        except Exception:  # noqa: BLE001
            out.append(None)
    return out


def fit_student_t_df_batch(
    series_list: Sequence[Sequence[float] | np.ndarray],
    *,
    force_python: bool = False,
) -> List[Optional[float]]:
    """Fit marginal Student-t degrees of freedom in `[2.05, 200.0]` across K series in parallel.

    Returns `None` for constant, non-finite, or short (`< 10`) series.
    """
    if not series_list:
        return []

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "fit_student_t_df_batch")
    ):
        record_kernel_call("fit_student_t_df_batch", "rust")
        py_series = [np.asarray(s, dtype=np.float64).ravel().tolist() for s in series_list]
        raw = _rust_core.fit_student_t_df_batch(py_series)
        return [
            float(v) if (v is not None and np.isfinite(float(v))) else None
            for v in raw
        ]

    record_kernel_call("fit_student_t_df_batch", "python")
    return _fit_student_t_df_batch_python(series_list)


def _kendall_tau_corr_matrix_python(matrix_2d: np.ndarray) -> np.ndarray:
    n_rows, n_cols = matrix_2d.shape
    if n_cols == 0:
        return np.empty((0, 0), dtype=np.float64)

    out = np.full((n_cols, n_cols), np.nan, dtype=np.float64)
    for c in range(n_cols):
        col = matrix_2d[:, c]
        fin = col[np.isfinite(col)]
        if fin.size >= 2 and float(np.ptp(fin)) > 0.0:
            out[c, c] = 1.0

    if n_cols == 1 or n_rows < 2:
        return out

    for i in range(n_cols):
        col_i = matrix_2d[:, i]
        for j in range(i + 1, n_cols):
            col_j = matrix_2d[:, j]
            mask = np.isfinite(col_i) & np.isfinite(col_j)
            if int(mask.sum()) < 2:
                continue
            x = col_i[mask]
            y = col_j[mask]
            if float(np.ptp(x)) <= 0.0 or float(np.ptp(y)) <= 0.0:
                continue
            tau = float(stats.kendalltau(x, y, variant="b").statistic)
            if np.isfinite(tau):
                rho = float(np.clip(np.sin(0.5 * np.pi * tau), -1.0, 1.0))
                out[i, j] = rho
                out[j, i] = rho
    return out


def kendall_tau_corr_matrix(
    matrix: np.ndarray | Sequence[Sequence[float]],
    *,
    force_python: bool = False,
) -> np.ndarray:
    """Compute symmetric N x N rank-invariant Student-t copula correlation matrix
    `rho_t = sin((pi / 2) * tau_b)` clamped to `[-1, 1]`.

    Accepts a 2D `(T, N)` array-like of observations. Handles ties, constant
    columns (`NaN`), and non-finite entries (pairwise-complete finite filter).
    """
    mat_2d = np.asarray(matrix, dtype=np.float64)
    if mat_2d.ndim != 2:
        raise ValueError(f"matrix must be 2D, got {mat_2d.ndim}D")
    n_rows, n_cols = mat_2d.shape
    if n_cols == 0:
        return np.empty((0, 0), dtype=np.float64)
    if n_rows == 0:
        return np.full((n_cols, n_cols), np.nan, dtype=np.float64)

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "kendall_tau_corr_matrix")
    ):
        record_kernel_call("kendall_tau_corr_matrix", "rust")
        raw = _rust_core.kendall_tau_corr_matrix(mat_2d.tolist())
        return np.asarray(raw, dtype=np.float64).reshape((n_cols, n_cols))

    record_kernel_call("kendall_tau_corr_matrix", "python")
    return _kendall_tau_corr_matrix_python(mat_2d)


# ---------------------------------------------------------------------------
# 16. Walk-Forward Backtest PnL Simulation & Parallel Batch OU/ADF Screener
# ---------------------------------------------------------------------------


_WEALTH_EPS = 1.0e-12


def _backtest_walkforward_pnl_python(
    returns_2d: np.ndarray,
    weights_2d: np.ndarray,
    rebalance_indices: Sequence[int],
    cost_bps: float,
    initial_weights: Optional[np.ndarray],
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    n_rows, n_cols = returns_2d.shape
    n_rebal = weights_2d.shape[0]
    if n_rows == 0 or n_cols == 0 or n_rebal == 0:
        return (
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            0.0,
        )

    first_t = int(rebalance_indices[0])
    if initial_weights is not None:
        current_weights = initial_weights.astype(np.float64, copy=True)
    else:
        first_row = returns_2d[first_t]
        first_active = np.isfinite(first_row)
        if first_active.any():
            current_weights = np.where(first_active, 1.0 / float(first_active.sum()), 0.0)
        else:
            current_weights = np.zeros(n_cols, dtype=np.float64)

    cost_factor = float(cost_bps) / 10000.0
    sim_days = n_rows - first_t
    daily_returns = np.empty(sim_days, dtype=np.float64)
    equity_curve = np.empty(sim_days, dtype=np.float64)
    turnovers = np.empty(n_rebal, dtype=np.float64)
    total_cost_drag = 0.0
    wealth = 1.0
    out_idx = 0

    for r in range(n_rebal):
        t_start = int(rebalance_indices[r])
        t_end = int(rebalance_indices[r + 1]) if r + 1 < n_rebal else n_rows
        target = weights_2d[r]

        turnover = float(0.5 * np.sum(np.abs(target - current_weights)))
        cost_penalty = 2.0 * turnover * cost_factor
        turnovers[r] = turnover
        total_cost_drag += cost_penalty
        current_weights = target.copy()

        for t in range(t_start, t_end):
            raw_row = returns_2d[t]
            bar_active = np.isfinite(raw_row)
            if not bar_active.all():
                if (current_weights > 0.0).any() and not bar_active[current_weights > 0.0].all():
                    rem = np.where(bar_active, current_weights, 0.0)
                    rem_sum = float(rem.sum())
                    current_weights = rem / rem_sum if rem_sum > 0.0 else np.zeros_like(current_weights)
                row = np.where(bar_active, raw_row, 0.0)
            else:
                row = raw_row

            gross_ret = float(current_weights @ row)
            day_ret = (1.0 - cost_penalty) * (1.0 + gross_ret) - 1.0 if t == t_start else gross_ret
            denom = 1.0 + gross_ret
            if not np.isfinite(denom) or denom <= _WEALTH_EPS or not np.isfinite(day_ret):
                raise ValueError("backtest encountered non-positive/non-finite simulated wealth")

            current_weights = current_weights * (1.0 + row) / denom
            wealth *= 1.0 + day_ret
            if not np.isfinite(wealth) or wealth <= _WEALTH_EPS:
                raise ValueError("backtest encountered non-positive/non-finite simulated wealth")
            daily_returns[out_idx] = day_ret
            equity_curve[out_idx] = wealth
            out_idx += 1

    return daily_returns, equity_curve, turnovers, float(total_cost_drag)


def backtest_walkforward_pnl(
    returns_matrix: np.ndarray | Sequence[Sequence[float]],
    target_weights: np.ndarray | Sequence[Sequence[float]],
    rebalance_indices: Sequence[int],
    cost_bps: float = 0.0,
    initial_weights: Optional[np.ndarray | Sequence[float]] = None,
    *,
    force_python: bool = False,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """Compute walk-forward daily net returns, equity curve, per-rebalance turnovers,
    and total transaction cost drag.

    Parameters
    ----------
    returns_matrix : array-like of shape (T, N)
        Daily asset returns. Non-finite cells are treated as inactive PIT bars.
    target_weights : array-like of shape (R, N)
        Target portfolio weights applied at each rebalance index.
    rebalance_indices : Sequence[int] of length R
        Strictly increasing integer row indices in `[0, T)`.
    cost_bps : float
        One-way transaction cost rate in bps applied to two-way traded notional
        (`2.0 * turnover * cost_bps / 10000.0`).
    initial_weights : Optional[array-like of length N]
        Starting portfolio weights prior to `rebalance_indices[0]`.
    """
    cost_val = float(cost_bps)
    if not np.isfinite(cost_val) or cost_val < 0.0:
        raise ValueError(f"cost_bps must be finite and >= 0, got {cost_bps}")

    ret_2d = np.ascontiguousarray(returns_matrix, dtype=np.float64)
    w_2d = np.ascontiguousarray(target_weights, dtype=np.float64)
    if ret_2d.ndim != 2:
        raise ValueError(f"returns_matrix must be 2D, got {ret_2d.ndim}D")
    if w_2d.ndim != 2:
        raise ValueError(f"target_weights must be 2D, got {w_2d.ndim}D")

    n_rows, n_cols = ret_2d.shape
    n_rebal, w_cols = w_2d.shape
    if n_rebal > 0 and w_cols != n_cols:
        raise ValueError(f"target_weights columns ({w_cols}) != returns_matrix columns ({n_cols})")

    rebal_list = [int(idx) for idx in rebalance_indices]
    if len(rebal_list) != n_rebal:
        raise ValueError(
            f"rebalance_indices length ({len(rebal_list)}) != target_weights rows ({n_rebal})"
        )
    if not np.isfinite(w_2d).all():
        raise ValueError("target_weights must contain only finite values")

    init_arr: Optional[np.ndarray] = None
    init_list: Optional[List[float]] = None
    if initial_weights is not None:
        init_arr = np.ascontiguousarray(initial_weights, dtype=np.float64).ravel()
        if init_arr.size != n_cols:
            raise ValueError(f"initial_weights length ({init_arr.size}) != n_cols ({n_cols})")
        if not np.isfinite(init_arr).all():
            raise ValueError("initial_weights must contain only finite values")
        init_list = init_arr.tolist()

    for idx, t in enumerate(rebal_list):
        if t < 0 or t >= n_rows:
            raise ValueError(f"rebalance index {t} out of bounds for n_rows={n_rows}")
        if idx > 0 and t <= rebal_list[idx - 1]:
            raise ValueError(
                f"rebalance_indices must be strictly increasing, got {t} after {rebal_list[idx - 1]}"
            )

    if n_rows == 0 or n_cols == 0 or n_rebal == 0:
        return (
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            np.empty(0, dtype=np.float64),
            0.0,
        )

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and (
            hasattr(_rust_core, "backtest_walkforward_pnl_bytes")
            or hasattr(_rust_core, "backtest_walkforward_pnl")
        )
    ):
        record_kernel_call("backtest_walkforward_pnl", "rust")
        if hasattr(_rust_core, "backtest_walkforward_pnl_bytes"):
            ret_b, eq_b, to_b, drag = _rust_core.backtest_walkforward_pnl_bytes(
                ret_2d.tobytes(),
                int(n_rows),
                int(n_cols),
                w_2d.tobytes(),
                int(n_rebal),
                rebal_list,
                cost_val,
                init_list,
            )
            return (
                np.frombuffer(ret_b, dtype=np.float64).copy(),
                np.frombuffer(eq_b, dtype=np.float64).copy(),
                np.frombuffer(to_b, dtype=np.float64).copy(),
                float(drag),
            )
        rets, eq, tos, drag = _rust_core.backtest_walkforward_pnl(
            ret_2d.tolist(),
            w_2d.tolist(),
            rebal_list,
            cost_val,
            init_list,
        )
        return (
            np.asarray(rets, dtype=np.float64),
            np.asarray(eq, dtype=np.float64),
            np.asarray(tos, dtype=np.float64),
            float(drag),
        )

    record_kernel_call("backtest_walkforward_pnl", "python")
    return _backtest_walkforward_pnl_python(ret_2d, w_2d, rebal_list, cost_val, init_arr)


def _batch_ou_adf_screen_python(
    log_prices_2d: np.ndarray,
    max_half_life: float,
    adf_t_threshold: float,
    adf_lags: int = 0,
) -> List[Tuple[int, int, float, float, float]]:
    n_rows, n_cols = log_prices_2d.shape
    if n_cols < 2 or n_rows < 10:
        return []

    var_eps = 1.0e-18
    spread_eps = 1.0e-24
    ou_var_eps = 1.0e-12
    results: List[Tuple[int, int, float, float, float]] = []

    for i in range(n_cols):
        col_i = log_prices_2d[:, i]
        for j in range(i + 1, n_cols):
            col_j = log_prices_2d[:, j]
            mask = np.isfinite(col_i) & np.isfinite(col_j)
            y = col_i[mask]
            x = col_j[mask]
            n = int(y.size)
            if n < 10 or n < 5 + adf_lags:
                continue
            if float(np.ptp(x)) <= 0.0:
                continue

            mean_x = float(x.mean())
            mean_y = float(y.mean())
            dx = x - mean_x
            dy = y - mean_y
            s_xx = float(dx @ dx)
            s_xy = float(dx @ dy)
            s_yy = float(dy @ dy)
            if not (np.isfinite(s_xx) and np.isfinite(s_xy) and np.isfinite(s_yy)) or s_xx <= var_eps:
                continue

            beta = s_xy / s_xx
            alpha = mean_y - beta * mean_x
            if not (np.isfinite(beta) and np.isfinite(alpha)):
                continue

            spread = y - (alpha + beta * x)
            ss_res = float(spread @ spread)
            if not np.isfinite(ss_res) or ss_res <= spread_eps:
                continue
            if s_yy > 0.0 and ss_res <= spread_eps * s_yy:
                continue

            # AR(1) OU half-life
            s_lag = spread[:-1]
            ds = spread[1:] - s_lag
            m = int(s_lag.size)
            mean_lag = float(s_lag.mean())
            mean_ds = float(ds.mean())
            dl = s_lag - mean_lag
            dd = ds - mean_ds
            s_xx_lag = float(dl @ dl)
            s_xy_lag = float(dl @ dd)
            if not (np.isfinite(s_xx_lag) and np.isfinite(s_xy_lag)) or (s_xx_lag / m) < ou_var_eps:
                continue

            gamma_ou = s_xy_lag / s_xx_lag
            phi = 1.0 + gamma_ou
            if not (0.0 < phi < 1.0):
                continue
            ln_phi = float(np.log(phi))
            if not np.isfinite(ln_phi) or (-ln_phi) <= 1.0e-8:
                continue
            half_life = float(-np.log(2.0) / ln_phi)
            if not np.isfinite(half_life) or half_life <= 0.0 or half_life > max_half_life:
                continue

            if adf_lags == 0:
                if m <= 2:
                    continue
                intercept = mean_ds - gamma_ou * mean_lag
                resid = ds - (intercept + gamma_ou * s_lag)
                sigma2 = float(resid @ resid) / float(m - 2)
                if not np.isfinite(sigma2) or sigma2 <= 1.0e-30:
                    continue
                se_gamma = float(np.sqrt(sigma2 / s_xx_lag))
                if not np.isfinite(se_gamma) or se_gamma <= var_eps:
                    continue
                adf_t = gamma_ou / se_gamma
            else:
                m1 = n - 2
                if m1 <= 3:
                    continue
                y1 = spread[2:] - spread[1:-1]
                x1 = spread[1:-1]
                x2 = spread[1:-1] - spread[:-2]
                cy = y1 - float(y1.mean())
                cx1 = x1 - float(x1.mean())
                cx2 = x2 - float(x2.mean())
                s11 = float(cx1 @ cx1)
                s22 = float(cx2 @ cx2)
                s12 = float(cx1 @ cx2)
                s1y = float(cx1 @ cy)
                s2y = float(cx2 @ cy)
                det = s11 * s22 - s12 * s12
                if (
                    not np.isfinite(det)
                    or s11 <= var_eps
                    or s22 <= var_eps
                    or det <= 1.0e-18 * s11 * s22
                    or det <= 1.0e-30
                ):
                    continue
                gamma1 = (s22 * s1y - s12 * s2y) / det
                delta1 = (-s12 * s1y + s11 * s2y) / det
                resid = cy - gamma1 * cx1 - delta1 * cx2
                sigma2 = float(resid @ resid) / float(m1 - 3)
                if not np.isfinite(sigma2) or sigma2 <= 1.0e-30:
                    continue
                var_gamma = sigma2 * (s22 / det)
                if not np.isfinite(var_gamma) or var_gamma <= 1.0e-36:
                    continue
                se_gamma = float(np.sqrt(var_gamma))
                if not np.isfinite(se_gamma) or se_gamma <= var_eps:
                    continue
                adf_t = gamma1 / se_gamma

            if np.isfinite(adf_t) and adf_t <= adf_t_threshold:
                results.append((i, j, float(beta), float(half_life), float(adf_t)))

    return results


def batch_ou_adf_screen(
    log_prices: np.ndarray | Sequence[Sequence[float]],
    max_half_life: float = 60.0,
    adf_t_threshold: float = -2.86,
    adf_lags: int = 0,
    *,
    force_python: bool = False,
) -> List[Tuple[int, int, float, float, float]]:
    """Parallel batch OLS + OU half-life + Dickey-Fuller (lag-0/lag-1) pair screener.

    Accepts a `(T, N)` log-price matrix and returns candidate
    `(i, j, beta, half_life, adf_t)` tuples passing both `half_life <= max_half_life`
    and `adf_t <= adf_t_threshold`. Skips collinear / zero-variance spreads cleanly
    with zero NaN leakage.
    """
    hl_max = float(max_half_life)
    t_thresh = float(adf_t_threshold)
    lags = int(adf_lags)
    if not np.isfinite(hl_max) or hl_max <= 0.0:
        raise ValueError(f"max_half_life must be finite and > 0, got {max_half_life}")
    if not np.isfinite(t_thresh):
        raise ValueError(f"adf_t_threshold must be finite, got {adf_t_threshold}")
    if lags not in (0, 1):
        raise ValueError(f"adf_lags must be 0 or 1, got {adf_lags}")

    mat_2d = np.ascontiguousarray(log_prices, dtype=np.float64)
    if mat_2d.ndim != 2:
        raise ValueError(f"log_prices must be 2D, got {mat_2d.ndim}D")
    n_rows, n_cols = mat_2d.shape
    if n_cols < 2 or n_rows < 10:
        return []

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and (
            hasattr(_rust_core, "batch_ou_adf_screen_bytes")
            or hasattr(_rust_core, "batch_ou_adf_screen")
        )
    ):
        record_kernel_call("batch_ou_adf_screen", "rust")
        if hasattr(_rust_core, "batch_ou_adf_screen_bytes"):
            raw = _rust_core.batch_ou_adf_screen_bytes(
                mat_2d.tobytes(),
                int(n_rows),
                int(n_cols),
                hl_max,
                t_thresh,
                lags,
            )
        else:
            raw = _rust_core.batch_ou_adf_screen(
                mat_2d.tolist(),
                hl_max,
                t_thresh,
                lags,
            )
        return [(int(i), int(j), float(b), float(hl), float(t)) for (i, j, b, hl, t) in raw]

    record_kernel_call("batch_ou_adf_screen", "python")
    return _batch_ou_adf_screen_python(mat_2d, hl_max, t_thresh, lags)


# ---------------------------------------------------------------------------
# 16. Generalized Pareto Distribution (GPD) MLE (Grimshaw 1D Profile)
# ---------------------------------------------------------------------------

def _fit_gpd_mle_python(exceedances: np.ndarray) -> Tuple[float, float, bool]:
    if exceedances.size < 2 or not np.isfinite(exceedances).all():
        return float("nan"), float("nan"), False
    if float(np.min(exceedances)) < 0.0:
        return float("nan"), float("nan"), False
    max_x = float(np.max(exceedances))
    if max_x <= 0.0 or float(np.ptp(exceedances)) <= 0.0:
        return float("nan"), float("nan"), False
    try:
        c_est, _loc_est, scale_est = stats.genpareto.fit(exceedances, floc=0.0)
        xi = float(c_est)
        beta = float(scale_est)
        if not (np.isfinite(xi) and np.isfinite(beta) and beta > 0.0):
            return float("nan"), float("nan"), False
        if not np.isfinite(1.0 + xi * max_x / beta) or (1.0 + xi * max_x / beta) <= 0.0:
            return float("nan"), float("nan"), False
        return xi, beta, True
    except Exception:  # noqa: BLE001
        return float("nan"), float("nan"), False


def fit_gpd_mle(
    exceedances: np.ndarray | Sequence[float],
    *,
    force_python: bool = False,
) -> Tuple[float, float, bool]:
    """Fit a zero-location Generalized Pareto Distribution `(xi, beta, converged)`.

    Matches `scipy.stats.genpareto.fit(exceedances, floc=0.0)` sign convention:
    `f(x; xi, beta) = (1/beta) * (1 + xi * x / beta)^(-1 - 1/xi)`.
    Returns `(nan, nan, False)` safely on empty, short (< 2), non-finite,
    negative, or zero-variance inputs.
    """
    arr = np.asarray(exceedances, dtype=np.float64).ravel()
    if arr.size < 2 or not np.isfinite(arr).all():
        return float("nan"), float("nan"), False
    if float(np.min(arr)) < 0.0 or float(np.max(arr)) <= 0.0 or float(np.ptp(arr)) <= 0.0:
        return float("nan"), float("nan"), False

    if (
        HAS_RUST_CORE
        and _rust_core is not None
        and not force_python
        and hasattr(_rust_core, "fit_gpd_mle")
    ):
        record_kernel_call("fit_gpd_mle", "rust")
        xi, beta, converged = _rust_core.fit_gpd_mle(arr.tolist())
        return float(xi), float(beta), bool(converged)

    record_kernel_call("fit_gpd_mle", "python")
    return _fit_gpd_mle_python(arr)
