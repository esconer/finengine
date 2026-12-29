//! Pure-Rust walk-forward portfolio backtest PnL simulation kernel.
//!
//! Computes daily net portfolio returns, cumulative equity curve, per-rebalance
//! one-way turnover, and total transaction cost drag with self-financing weight
//! drift and point-in-time NaN/delisting handling.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

const WEALTH_EPS: f64 = 1.0e-12;

/// Core walk-forward PnL simulation over row-major flat slices.
///
/// - `returns_flat`: row-major `(n_rows, n_cols)` daily asset returns.
///   Non-finite cells are treated as inactive PIT bars (zero return; held
///   weights on inactive assets are zeroed and renormalized over remaining
///   active holdings).
/// - `target_weights_flat`: row-major `(n_rebal, n_cols)` target weights.
/// - `rebalance_indices`: strictly increasing day indices `0 <= idx < n_rows`.
/// - `cost_bps`: one-way transaction cost rate in basis points applied to
///   two-way traded notional (`2.0 * turnover * cost_bps / 10000.0`).
/// - `initial_weights`: optional length-`n_cols` starting weights prior to
///   `rebalance_indices[0]`. When `None`, defaults to equal weight across
///   finite assets on day `rebalance_indices[0]`.
#[allow(clippy::type_complexity)]
pub(crate) fn backtest_walkforward_pnl_impl(
    returns_flat: &[f64],
    n_rows: usize,
    n_cols: usize,
    target_weights_flat: &[f64],
    n_rebal: usize,
    rebalance_indices: &[usize],
    cost_bps: f64,
    initial_weights: Option<&[f64]>,
) -> Result<(Vec<f64>, Vec<f64>, Vec<f64>, f64), String> {
    if !cost_bps.is_finite() || cost_bps < 0.0 {
        return Err(format!("cost_bps must be finite and >= 0, got {}", cost_bps));
    }
    if cost_bps >= 10_000.0 {
        return Err(format!(
            "cost_bps must be < 10000 (non-positive/non-finite simulated wealth), got {}",
            cost_bps
        ));
    }

    let expected_ret_len = n_rows
        .checked_mul(n_cols)
        .ok_or_else(|| "n_rows * n_cols overflowed usize".to_string())?;
    if returns_flat.len() != expected_ret_len {
        return Err(format!(
            "returns_flat length {} does not match n_rows * n_cols ({})",
            returns_flat.len(),
            expected_ret_len
        ));
    }

    let expected_w_len = n_rebal
        .checked_mul(n_cols)
        .ok_or_else(|| "n_rebal * n_cols overflowed usize".to_string())?;
    if target_weights_flat.len() != expected_w_len {
        return Err(format!(
            "target_weights_flat length {} does not match n_rebal * n_cols ({})",
            target_weights_flat.len(),
            expected_w_len
        ));
    }

    if rebalance_indices.len() != n_rebal {
        return Err(format!(
            "rebalance_indices length {} does not match target_weights rows ({})",
            rebalance_indices.len(),
            n_rebal
        ));
    }

    if target_weights_flat.iter().any(|w| !w.is_finite()) {
        return Err("target_weights must contain only finite values".to_string());
    }

    if let Some(init_w) = initial_weights {
        if init_w.len() != n_cols {
            return Err(format!(
                "initial_weights length {} does not match n_cols ({})",
                init_w.len(),
                n_cols
            ));
        }
        if init_w.iter().any(|w| !w.is_finite()) {
            return Err("initial_weights must contain only finite values".to_string());
        }
    }

    if n_rows == 0 || n_cols == 0 || n_rebal == 0 {
        return Ok((Vec::new(), Vec::new(), Vec::new(), 0.0));
    }

    for (idx, &t) in rebalance_indices.iter().enumerate() {
        if t >= n_rows {
            return Err(format!(
                "rebalance index {} out of bounds for n_rows {}",
                t, n_rows
            ));
        }
        if idx > 0 && t <= rebalance_indices[idx - 1] {
            return Err(format!(
                "rebalance_indices must be strictly increasing, got {} after {}",
                t,
                rebalance_indices[idx - 1]
            ));
        }
    }

    let first_t = rebalance_indices[0];
    let mut current_weights = vec![0.0_f64; n_cols];
    if let Some(init_w) = initial_weights {
        current_weights.copy_from_slice(init_w);
    } else {
        let first_row = &returns_flat[first_t * n_cols..(first_t + 1) * n_cols];
        let active_count = first_row.iter().filter(|v| v.is_finite()).count();
        if active_count > 0 {
            let w = 1.0 / (active_count as f64);
            for j in 0..n_cols {
                if first_row[j].is_finite() {
                    current_weights[j] = w;
                }
            }
        }
    }

    let cost_factor = cost_bps / 10000.0;
    let sim_days = n_rows - first_t;
    let mut daily_returns = Vec::with_capacity(sim_days);
    let mut equity_curve = Vec::with_capacity(sim_days);
    let mut turnovers = Vec::with_capacity(n_rebal);
    let mut total_cost_drag = 0.0_f64;
    let mut wealth = 1.0_f64;

    for r in 0..n_rebal {
        let t_start = rebalance_indices[r];
        let t_end = if r + 1 < n_rebal {
            rebalance_indices[r + 1]
        } else {
            n_rows
        };
        let target = &target_weights_flat[r * n_cols..(r + 1) * n_cols];

        let mut abs_diff_sum = 0.0_f64;
        for j in 0..n_cols {
            abs_diff_sum += (target[j] - current_weights[j]).abs();
        }
        let turnover = 0.5 * abs_diff_sum;
        let cost_penalty = 2.0 * turnover * cost_factor;
        turnovers.push(turnover);
        total_cost_drag += cost_penalty;

        current_weights.copy_from_slice(target);

        for t in t_start..t_end {
            let raw_row = &returns_flat[t * n_cols..(t + 1) * n_cols];

            // Handle PIT inactive (non-finite) cells cleanly: if any currently
            // held asset (long or short) is inactive on this bar, zero it and
            // renormalize remaining active holdings without flipping signs or
            // collapsing a valid short-only / market-neutral book.
            let mut needs_renorm = false;
            for j in 0..n_cols {
                if current_weights[j] != 0.0 && !raw_row[j].is_finite() {
                    needs_renorm = true;
                    break;
                }
            }
            if needs_renorm {
                let mut orig_gross = 0.0_f64;
                let mut rem_sum = 0.0_f64;
                let mut rem_gross = 0.0_f64;
                for j in 0..n_cols {
                    let w = current_weights[j];
                    orig_gross += w.abs();
                    if raw_row[j].is_finite() {
                        rem_sum += w;
                        rem_gross += w.abs();
                    } else {
                        current_weights[j] = 0.0;
                    }
                }
                if rem_sum.abs() > WEALTH_EPS && rem_sum.abs() >= 0.1 * rem_gross {
                    let scale = 1.0 / rem_sum.abs();
                    for w in &mut current_weights {
                        *w *= scale;
                    }
                } else if rem_gross > WEALTH_EPS {
                    let scale = orig_gross / rem_gross;
                    for w in &mut current_weights {
                        *w *= scale;
                    }
                } else {
                    for w in &mut current_weights {
                        *w = 0.0;
                    }
                }
            }

            let mut gross_ret = 0.0_f64;
            for j in 0..n_cols {
                let r_j = if raw_row[j].is_finite() {
                    raw_row[j]
                } else {
                    0.0
                };
                gross_ret += current_weights[j] * r_j;
            }

            let day_ret = if t == t_start {
                (1.0 - cost_penalty) * (1.0 + gross_ret) - 1.0
            } else {
                gross_ret
            };

            let denom = 1.0 + gross_ret;
            if !denom.is_finite() || denom <= WEALTH_EPS || !day_ret.is_finite() {
                return Err(
                    "backtest encountered non-positive/non-finite simulated wealth".to_string(),
                );
            }

            // Self-financing weight drift: w[t+1] = w[t] * (1 + r[t]) / (1 + w[t]^T r[t])
            let inv_denom = 1.0 / denom;
            for j in 0..n_cols {
                let r_j = if raw_row[j].is_finite() {
                    raw_row[j]
                } else {
                    0.0
                };
                current_weights[j] = current_weights[j] * (1.0 + r_j) * inv_denom;
            }

            wealth *= 1.0 + day_ret;
            if !wealth.is_finite() || wealth <= WEALTH_EPS {
                return Err(
                    "backtest encountered non-positive/non-finite simulated wealth".to_string(),
                );
            }
            daily_returns.push(day_ret);
            equity_curve.push(wealth);
        }
    }

    Ok((daily_returns, equity_curve, turnovers, total_cost_drag))
}

/// Simulate walk-forward portfolio PnL in pure Rust.
///
/// Returns `(daily_returns, equity_curve, turnovers, total_cost_drag)`.
#[pyfunction]
#[pyo3(signature = (returns_matrix, target_weights, rebalance_indices, cost_bps, initial_weights=None))]
#[allow(clippy::type_complexity)]
pub fn backtest_walkforward_pnl(
    py: Python<'_>,
    returns_matrix: Vec<Vec<f64>>,
    target_weights: Vec<Vec<f64>>,
    rebalance_indices: Vec<usize>,
    cost_bps: f64,
    initial_weights: Option<Vec<f64>>,
) -> PyResult<(Vec<f64>, Vec<f64>, Vec<f64>, f64)> {
    let n_rows = returns_matrix.len();
    let n_cols = returns_matrix.first().map_or(0, Vec::len);
    for (r_idx, row) in returns_matrix.iter().enumerate() {
        if row.len() != n_cols {
            return Err(PyValueError::new_err(format!(
                "returns_matrix row {} has length {}, expected {}",
                r_idx,
                row.len(),
                n_cols
            )));
        }
    }
    let n_rebal = target_weights.len();
    for (r_idx, row) in target_weights.iter().enumerate() {
        if row.len() != n_cols {
            return Err(PyValueError::new_err(format!(
                "target_weights row {} has length {}, expected {}",
                r_idx,
                row.len(),
                n_cols
            )));
        }
    }

    let mut returns_flat = Vec::with_capacity(n_rows * n_cols);
    for row in &returns_matrix {
        returns_flat.extend_from_slice(row);
    }
    let mut target_weights_flat = Vec::with_capacity(n_rebal * n_cols);
    for row in &target_weights {
        target_weights_flat.extend_from_slice(row);
    }

    py.allow_threads(|| {
        backtest_walkforward_pnl_impl(
            &returns_flat,
            n_rows,
            n_cols,
            &target_weights_flat,
            n_rebal,
            &rebalance_indices,
            cost_bps,
            initial_weights.as_deref(),
        )
    })
    .map_err(PyValueError::new_err)
}

#[inline]
fn decode_f64_ne(bytes: &[u8]) -> PyResult<Vec<f64>> {
    if bytes.len() % 8 != 0 {
        return Err(PyValueError::new_err(
            "f64 byte buffer length must be a multiple of 8",
        ));
    }
    Ok(bytes
        .chunks_exact(8)
        .map(|c| f64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
        .collect())
}

/// Zero-boxing byte-buffer fast path for `backtest_walkforward_pnl`.
#[pyfunction]
#[pyo3(signature = (returns_bytes, n_rows, n_cols, target_weights_bytes, n_rebal, rebalance_indices, cost_bps, initial_weights=None))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub fn backtest_walkforward_pnl_bytes<'py>(
    py: Python<'py>,
    returns_bytes: &[u8],
    n_rows: usize,
    n_cols: usize,
    target_weights_bytes: &[u8],
    n_rebal: usize,
    rebalance_indices: Vec<usize>,
    cost_bps: f64,
    initial_weights: Option<Vec<f64>>,
) -> PyResult<(
    pyo3::Bound<'py, pyo3::types::PyBytes>,
    pyo3::Bound<'py, pyo3::types::PyBytes>,
    pyo3::Bound<'py, pyo3::types::PyBytes>,
    f64,
)> {
    let returns_flat = decode_f64_ne(returns_bytes)?;
    let target_weights_flat = decode_f64_ne(target_weights_bytes)?;

    let (daily_returns, equity_curve, turnovers, total_cost_drag) = py
        .allow_threads(|| {
            backtest_walkforward_pnl_impl(
                &returns_flat,
                n_rows,
                n_cols,
                &target_weights_flat,
                n_rebal,
                &rebalance_indices,
                cost_bps,
                initial_weights.as_deref(),
            )
        })
        .map_err(PyValueError::new_err)?;

    let mut ret_bytes = Vec::with_capacity(daily_returns.len() * 8);
    for v in daily_returns {
        ret_bytes.extend_from_slice(&v.to_ne_bytes());
    }
    let mut eq_bytes = Vec::with_capacity(equity_curve.len() * 8);
    for v in equity_curve {
        eq_bytes.extend_from_slice(&v.to_ne_bytes());
    }
    let mut to_bytes = Vec::with_capacity(turnovers.len() * 8);
    for v in turnovers {
        to_bytes.extend_from_slice(&v.to_ne_bytes());
    }

    Ok((
        pyo3::types::PyBytes::new(py, &ret_bytes),
        pyo3::types::PyBytes::new(py, &eq_bytes),
        pyo3::types::PyBytes::new(py, &to_bytes),
        total_cost_drag,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_walkforward_pnl_basic_and_cost_drag() {
        // 4 days, 2 assets, rebalance at day 0 and day 2
        let returns = vec![
            0.01, -0.01, // day 0
            0.02, 0.00, // day 1
            -0.01, 0.03, // day 2
            0.00, 0.02, // day 3
        ];
        // Rebal 0: [1.0, 0.0] from default [0.5, 0.5] -> turnover = 0.5
        // Rebal 1: [0.0, 1.0] from drifted [1.0, 0.0] -> turnover = 1.0
        let weights = vec![1.0, 0.0, 0.0, 1.0];
        let rebal_idx = vec![0, 2];
        let cost_bps = 10.0; // cost_factor = 0.001

        let (rets, eq, tos, drag) =
            backtest_walkforward_pnl_impl(&returns, 4, 2, &weights, 2, &rebal_idx, cost_bps, None)
                .unwrap();

        assert_eq!(rets.len(), 4);
        assert_eq!(eq.len(), 4);
        assert_eq!(tos.len(), 2);
        assert!((tos[0] - 0.5).abs() < 1e-12);
        assert!((tos[1] - 1.0).abs() < 1e-12);
        // cost_penalty_0 = 2 * 0.5 * 0.001 = 0.001
        // cost_penalty_1 = 2 * 1.0 * 0.001 = 0.002
        assert!((drag - 0.003).abs() < 1e-12);

        let expected_r0 = (1.0 - 0.001) * (1.0 + 0.01) - 1.0;
        let expected_r1 = 0.02;
        let expected_r2 = (1.0 - 0.002) * (1.0 + 0.03) - 1.0;
        let expected_r3 = 0.02;
        assert!((rets[0] - expected_r0).abs() < 1e-12);
        assert!((rets[1] - expected_r1).abs() < 1e-12);
        assert!((rets[2] - expected_r2).abs() < 1e-12);
        assert!((rets[3] - expected_r3).abs() < 1e-12);

        let expected_eq =
            (1.0 + expected_r0) * (1.0 + expected_r1) * (1.0 + expected_r2) * (1.0 + expected_r3);
        assert!((eq[3] - expected_eq).abs() < 1e-12);
    }

    #[test]
    fn test_walkforward_pnl_pit_nan_renormalization() {
        // Asset 1 delists on day 1 (NaN); holding [0.5, 0.5] should renormalize to [1.0, 0.0]
        let returns = vec![0.02, 0.02, 0.05, f64::NAN];
        let weights = vec![0.5, 0.5];
        let (rets, eq, tos, drag) =
            backtest_walkforward_pnl_impl(&returns, 2, 2, &weights, 1, &[0], 0.0, None).unwrap();
        assert!((tos[0]).abs() < 1e-12);
        assert!((drag).abs() < 1e-12);
        assert!((rets[0] - 0.02).abs() < 1e-12);
        assert!((rets[1] - 0.05).abs() < 1e-12);
        assert!((eq[1] - 1.02 * 1.05).abs() < 1e-12);
    }

    #[test]
    fn test_walkforward_pnl_guards() {
        assert!(backtest_walkforward_pnl_impl(&[0.01], 1, 1, &[1.0], 1, &[0], -1.0, None).is_err());
        assert!(
            backtest_walkforward_pnl_impl(&[0.01], 1, 1, &[f64::NAN], 1, &[0], 0.0, None).is_err()
        );
        assert!(
            backtest_walkforward_pnl_impl(&[0.01, 0.02], 2, 1, &[1.0, 1.0], 2, &[1, 1], 0.0, None)
                .is_err()
        );
        // -100% wipeout triggers non-positive wealth guard
        assert!(backtest_walkforward_pnl_impl(&[-1.0], 1, 1, &[1.0], 1, &[0], 0.0, None).is_err());
    }

    #[test]
    fn test_walkforward_pnl_excessive_cost_penalty_guard() {
        // turnover = 0.5 * |1.0 - 0.0| = 0.5 => cost_penalty = cost_bps / 10000.0
        // At cost_bps = 10000.0 (cost_penalty == 1.0) and 15000.0 (cost_penalty == 1.5),
        // post-cost wealth drops to <= 0.0 and must error cleanly.
        for cost_bps in [10_000.0, 15_000.0] {
            let err = backtest_walkforward_pnl_impl(
                &[0.02],
                1,
                1,
                &[1.0],
                1,
                &[0],
                cost_bps,
                Some(&[0.0]),
            )
            .expect_err("cost_penalty >= 1.0 must fail non-positive wealth guard");
            assert!(
                err.contains("non-positive/non-finite simulated wealth"),
                "unexpected error: {err}"
            );
        }
    }

    #[test]
    fn test_walkforward_pnl_short_nan_renorm_ce1() {
        // CE1: short leg on NaN bar must be zeroed and active long leg renormalized to [0.0, 1.0]
        let returns = vec![f64::NAN, 0.10, 0.05, 0.02];
        let weights = vec![-0.5, 1.5];
        let (rets, eq, _tos, _drag) =
            backtest_walkforward_pnl_impl(&returns, 2, 2, &weights, 1, &[0], 0.0, None).unwrap();
        assert!(
            (rets[0] - 0.10).abs() < 1e-12,
            "CE1 day 0 return expected 0.10, got {}",
            rets[0]
        );
        assert!(
            (rets[1] - 0.02).abs() < 1e-12,
            "CE1 day 1 return expected 0.02, got {}",
            rets[1]
        );
        assert!(
            (eq[1] - 1.10 * 1.02).abs() < 1e-12,
            "CE1 eq[1] expected {}, got {}",
            1.10 * 1.02,
            eq[1]
        );
    }

    #[test]
    fn test_walkforward_pnl_long_nan_preserves_short_ce2() {
        // CE2: long leg on NaN bar alongside short leg must NOT zero entire portfolio
        // or flip short leg to long; remaining [-0.5, 0.0] scales to [-1.0, 0.0].
        let returns = vec![0.10, f64::NAN, 0.05, 0.02];
        let weights = vec![-0.5, 1.5];
        let (rets, eq, _tos, _drag) =
            backtest_walkforward_pnl_impl(&returns, 2, 2, &weights, 1, &[0], 0.0, None).unwrap();
        assert!(
            (rets[0] + 0.10).abs() < 1e-12,
            "CE2 day 0 return expected -0.10, got {}",
            rets[0]
        );
        assert!(
            (eq[0] - 0.90).abs() < 1e-12,
            "CE2 eq[0] expected 0.90, got {}",
            eq[0]
        );
        // After day 0 drift: w[0] = -1.0 * 1.10 / 0.90; day 1 ret = w[0] * 0.05; eq[1] = 0.845
        assert!(
            (eq[1] - 0.845).abs() < 1e-12,
            "CE2 eq[1] expected 0.845, got {}",
            eq[1]
        );
    }

    #[test]
    fn test_walkforward_pnl_neutral_remaining_nan_preserves_gross() {
        // Market-neutral remaining legs [-0.5, 0.5] after leg 2 NaN preserve gross exposure 1.5
        let returns = vec![0.10, 0.02, f64::NAN];
        let weights = vec![-0.5, 0.5, 0.5];
        let (rets, eq, _tos, _drag) =
            backtest_walkforward_pnl_impl(&returns, 1, 3, &weights, 1, &[0], 0.0, None).unwrap();
        // Scaled weights: [-0.75, 0.75, 0.0] -> ret = -0.075 + 0.015 = -0.06
        assert!((rets[0] + 0.06).abs() < 1e-12, "got {}", rets[0]);
        assert!((eq[0] - 0.94).abs() < 1e-12, "got {}", eq[0]);
    }

    #[test]
    fn test_walkforward_pnl_cost_bps_upper_bound_zero_turnover_ce3() {
        // CE3: cost_bps >= 10000.0 must be rejected upfront even when turnover == 0.0
        for bad_cost in [10_000.0, 15_000.0, f64::INFINITY, f64::NAN, -1.0] {
            assert!(
                backtest_walkforward_pnl_impl(
                    &[0.01],
                    1,
                    1,
                    &[1.0],
                    1,
                    &[0],
                    bad_cost,
                    Some(&[1.0]),
                )
                .is_err(),
                "CE3 expected Err for cost_bps={bad_cost} with zero turnover"
            );
        }
    }

    #[test]
    fn test_walkforward_pnl_near_zero_net_sum_nan_avoids_leverage_explosion() {
        // Weights [-0.5, 0.51, 0.5], leg 2 NaN -> rem = [-0.5, 0.51, 0.0]
        // rem_sum = 0.01, rem_gross = 1.01, orig_gross = 1.51.
        // |rem_sum| = 0.01 < 0.1 * 1.01 -> must scale by orig_gross / rem_gross, NOT 1 / 0.01 = 100x.
        let returns = vec![0.02, -0.02, f64::NAN];
        let weights = vec![-0.5, 0.51, 0.5];
        let (rets, _eq, _tos, _drag) =
            backtest_walkforward_pnl_impl(&returns, 1, 3, &weights, 1, &[0], 0.0, None).unwrap();
        let scale = 1.51_f64 / 1.01_f64;
        let expected_ret = (-0.5 * scale) * 0.02 + (0.51 * scale) * (-0.02);
        assert!(
            (rets[0] - expected_ret).abs() < 1.0e-12,
            "expected gross-preserving return {}, got {}",
            expected_ret,
            rets[0]
        );
    }
}
