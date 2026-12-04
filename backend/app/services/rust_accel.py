"""
Optional Rust compute acceleration wrappers for FinEngine.

Exposes clean Python wrappers around the `finengine_core` PyO3 extension with
automatic, mathematically identical pure-Python/NumPy/SciPy fallback whenever
the compiled extension is unavailable.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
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
        return _rust_core.compute_xirr(
            [float(a) for a in amounts],
            [float(d) for d in day_offsets],
        )

    return _compute_xirr_python(amounts, day_offsets)
