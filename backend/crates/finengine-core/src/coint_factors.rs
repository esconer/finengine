//! Cointegration spread regression (Engle-Granger OLS + Dickey-Fuller AR(1) t-stat)
//! and rayon-parallel rolling factor regression kernels.
//!
//! Strictly guarded against short series, non-finite inputs, zero-variance regressors,
//! and collinear zero-variance spreads.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

/// Minimum number of observations required for OLS + DF AR(1) t-statistic.
const MIN_COINT_OBS: usize = 5;

/// Guard threshold for degenerate / zero variance.
const VAR_EPS: f64 = 1.0e-18;
const SPREAD_EPS: f64 = 1.0e-24;

// ---------------------------------------------------------------------------
// 1. OLS Cointegration Spread + Dickey-Fuller AR(1) t-statistic
// ---------------------------------------------------------------------------

pub(crate) fn ols_cointegration_spread_impl(
    y: &[f64],
    x: &[f64],
) -> Result<Option<(f64, f64, Vec<f64>, f64, f64)>, String> {
    if y.len() != x.len() {
        return Err(format!(
            "y length ({}) does not match x length ({})",
            y.len(),
            x.len()
        ));
    }
    let n = y.len();
    if n < MIN_COINT_OBS {
        return Ok(None);
    }
    if y.iter().any(|v| !v.is_finite()) || x.iter().any(|v| !v.is_finite()) {
        return Ok(None);
    }

    // Exact dispersion guard on x
    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut sum_x = 0.0_f64;
    let mut sum_y = 0.0_f64;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        if xi < min_x {
            min_x = xi;
        }
        if xi > max_x {
            max_x = xi;
        }
        sum_x += xi;
        sum_y += yi;
    }
    if !(max_x > min_x) {
        return Ok(None);
    }

    let n_f = n as f64;
    let mean_x = sum_x / n_f;
    let mean_y = sum_y / n_f;
    if !mean_x.is_finite() || !mean_y.is_finite() {
        return Ok(None);
    }

    let mut s_xx = 0.0_f64;
    let mut s_xy = 0.0_f64;
    let mut s_yy = 0.0_f64;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        let dx = xi - mean_x;
        let dy = yi - mean_y;
        s_xx += dx * dx;
        s_xy += dx * dy;
        s_yy += dy * dy;
    }
    if !s_xx.is_finite() || !s_xy.is_finite() || !s_yy.is_finite() || s_xx <= VAR_EPS {
        return Ok(None);
    }

    let beta = s_xy / s_xx;
    let alpha = mean_y - beta * mean_x;
    if !beta.is_finite() || !alpha.is_finite() {
        return Ok(None);
    }

    let mut residuals = Vec::with_capacity(n);
    let mut ss_res = 0.0_f64;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        let e = yi - (alpha + beta * xi);
        if !e.is_finite() {
            return Ok(None);
        }
        ss_res += e * e;
        residuals.push(e);
    }

    // Collinear / zero-variance spread guard (absolute & relative to y variance)
    if !ss_res.is_finite() || ss_res <= SPREAD_EPS {
        return Ok(None);
    }
    if s_yy > 0.0 && ss_res <= SPREAD_EPS * s_yy {
        return Ok(None);
    }

    let r_squared = if s_yy > VAR_EPS {
        (1.0 - ss_res / s_yy).clamp(0.0, 1.0)
    } else {
        0.0
    };

    // Dickey-Fuller AR(1) regression on residuals (no intercept, since OLS residuals are zero-mean):
    //   delta_e_t = gamma * e_{t-1} + u_t,  t = 1..n  (m = n - 1 observations, dof = n - 2)
    let m = n - 1;
    let dof = (m - 1) as f64; // >= 3 since n >= 5
    let mut sum_lag2 = 0.0_f64;
    let mut sum_lag_diff = 0.0_f64;
    for t in 1..n {
        let lag = residuals[t - 1];
        let diff = residuals[t] - lag;
        sum_lag2 += lag * lag;
        sum_lag_diff += lag * diff;
    }
    if !sum_lag2.is_finite() || !sum_lag_diff.is_finite() || sum_lag2 <= SPREAD_EPS {
        return Ok(None);
    }

    let gamma = sum_lag_diff / sum_lag2;
    if !gamma.is_finite() {
        return Ok(None);
    }

    let mut rss = 0.0_f64;
    for t in 1..n {
        let lag = residuals[t - 1];
        let diff = residuals[t] - lag;
        let u = diff - gamma * lag;
        rss += u * u;
    }
    let sigma2 = rss / dof;
    if !sigma2.is_finite() || sigma2 <= 1.0e-30 {
        return Ok(None);
    }

    let se_gamma = (sigma2 / sum_lag2).sqrt();
    if !se_gamma.is_finite() || se_gamma <= VAR_EPS {
        return Ok(None);
    }

    let adf_t_stat = gamma / se_gamma;
    if !adf_t_stat.is_finite() {
        return Ok(None);
    }

    Ok(Some((alpha, beta, residuals, r_squared, adf_t_stat)))
}

/// Compute OLS cointegration regression `y = alpha + beta * x + e` and Dickey-Fuller
/// AR(1) t-statistic on the residuals `e`.
///
/// Returns `None` when `len < 5`, any input is non-finite, `Var(x) == 0`, or the
/// residual spread is collinear / zero-variance.
#[pyfunction]
pub fn ols_cointegration_spread(
    y: Vec<f64>,
    x: Vec<f64>,
) -> PyResult<Option<(f64, f64, Vec<f64>, f64, f64)>> {
    ols_cointegration_spread_impl(&y, &x).map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 2. Rayon-parallel Rolling Factor Regression
// ---------------------------------------------------------------------------

pub(crate) fn rolling_factor_regression_impl(
    port_returns: &[f64],
    factor_returns: &[f64],
    window: usize,
) -> Result<(Vec<f64>, Vec<f64>, Vec<f64>), String> {
    if port_returns.len() != factor_returns.len() {
        return Err(format!(
            "port_returns length ({}) does not match factor_returns length ({})",
            port_returns.len(),
            factor_returns.len()
        ));
    }
    if window < 2 {
        return Err(format!("window must be >= 2, got {}", window));
    }
    let n = port_returns.len();
    if n == 0 {
        return Ok((Vec::new(), Vec::new(), Vec::new()));
    }

    let w_f = window as f64;

    let rows: Vec<(f64, f64, f64)> = (0..n)
        .into_par_iter()
        .map(|i| {
            if i + 1 < window {
                return (f64::NAN, f64::NAN, f64::NAN);
            }
            let start = i + 1 - window;
            let y_win = &port_returns[start..=i];
            let x_win = &factor_returns[start..=i];

            let mut sum_x = 0.0_f64;
            let mut sum_y = 0.0_f64;
            let mut min_x = f64::INFINITY;
            let mut max_x = f64::NEG_INFINITY;

            for (&yi, &xi) in y_win.iter().zip(x_win.iter()) {
                if !yi.is_finite() || !xi.is_finite() {
                    return (f64::NAN, f64::NAN, f64::NAN);
                }
                if xi < min_x {
                    min_x = xi;
                }
                if xi > max_x {
                    max_x = xi;
                }
                sum_x += xi;
                sum_y += yi;
            }
            if !(max_x > min_x) {
                return (f64::NAN, f64::NAN, f64::NAN);
            }

            let mean_x = sum_x / w_f;
            let mean_y = sum_y / w_f;
            let mut s_xx = 0.0_f64;
            let mut s_xy = 0.0_f64;
            let mut s_yy = 0.0_f64;

            for (&yi, &xi) in y_win.iter().zip(x_win.iter()) {
                let dx = xi - mean_x;
                let dy = yi - mean_y;
                s_xx += dx * dx;
                s_xy += dx * dy;
                s_yy += dy * dy;
            }

            if !s_xx.is_finite() || !s_xy.is_finite() || !s_yy.is_finite() || s_xx <= VAR_EPS {
                return (f64::NAN, f64::NAN, f64::NAN);
            }

            let beta = s_xy / s_xx;
            let alpha = mean_y - beta * mean_x;
            if !beta.is_finite() || !alpha.is_finite() {
                return (f64::NAN, f64::NAN, f64::NAN);
            }

            let mut ss_res = 0.0_f64;
            for (&yi, &xi) in y_win.iter().zip(x_win.iter()) {
                let e = yi - (alpha + beta * xi);
                ss_res += e * e;
            }
            let r_squared = if s_yy > VAR_EPS {
                (1.0 - ss_res / s_yy).clamp(0.0, 1.0)
            } else {
                0.0
            };
            (alpha, beta, r_squared)
        })
        .collect();

    let mut alphas = Vec::with_capacity(n);
    let mut betas = Vec::with_capacity(n);
    let mut r_squareds = Vec::with_capacity(n);
    for (a, b, r2) in rows {
        alphas.push(a);
        betas.push(b);
        r_squareds.push(r2);
    }
    Ok((alphas, betas, r_squareds))
}

/// Compute rayon-parallel rolling OLS factor regression returning `(alphas, betas, r_squareds)`.
///
/// Emits `NaN` for warm-up indices (`i < window - 1`) and any window containing
/// non-finite values or zero-variance factor returns.
#[pyfunction]
pub fn rolling_factor_regression(
    py: Python<'_>,
    port_returns: Vec<f64>,
    factor_returns: Vec<f64>,
    window: usize,
) -> PyResult<(Vec<f64>, Vec<f64>, Vec<f64>)> {
    py.allow_threads(|| rolling_factor_regression_impl(&port_returns, &factor_returns, window))
        .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// Native Rust unit tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ols_cointegration_mean_reverting_spread() {
        // Construct x and y = 1.5 + 2.0 * x + mean-reverting alternating spread
        let n = 60;
        let x: Vec<f64> = (0..n).map(|i| 100.0 + (i as f64) * 0.5).collect();
        let spread: Vec<f64> = (0..n)
            .map(|i| {
                let sign = if i % 2 == 0 { 1.0 } else { -1.0 };
                sign * (0.4 + 0.1 * ((i % 5) as f64))
            })
            .collect();
        let y: Vec<f64> = x
            .iter()
            .zip(spread.iter())
            .map(|(&xi, &ei)| 1.5 + 2.0 * xi + ei)
            .collect();

        let (alpha, beta, residuals, r2, adf_t) = ols_cointegration_spread_impl(&y, &x)
            .unwrap()
            .expect("expected valid cointegration result");
        assert_eq!(residuals.len(), n);
        assert!((alpha - 1.5).abs() < 0.5, "alpha={}", alpha);
        assert!((beta - 2.0).abs() < 0.01, "beta={}", beta);
        assert!(r2 > 0.99, "r2={}", r2);
        assert!(
            adf_t < -4.0,
            "strongly mean-reverting spread should have negative ADF t-stat, got {}",
            adf_t
        );
    }

    #[test]
    fn test_ols_cointegration_guards() {
        // Too short (< 5)
        assert!(ols_cointegration_spread_impl(&[1.0, 2.0, 3.0, 4.0], &[1.0, 2.0, 3.0, 4.0])
            .unwrap()
            .is_none());
        // Non-finite
        assert!(ols_cointegration_spread_impl(
            &[1.0, 2.0, f64::NAN, 4.0, 5.0],
            &[1.0, 2.0, 3.0, 4.0, 5.0]
        )
        .unwrap()
        .is_none());
        assert!(ols_cointegration_spread_impl(
            &[1.0, 2.0, 3.0, 4.0, 5.0],
            &[1.0, f64::INFINITY, 3.0, 4.0, 5.0]
        )
        .unwrap()
        .is_none());
        // Var(x) == 0
        assert!(ols_cointegration_spread_impl(
            &[1.0, 2.0, 3.0, 4.0, 5.0],
            &[5.0, 5.0, 5.0, 5.0, 5.0]
        )
        .unwrap()
        .is_none());
        // Exact collinearity -> zero-variance spread
        assert!(ols_cointegration_spread_impl(
            &[3.0, 5.0, 7.0, 9.0, 11.0, 13.0],
            &[1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        )
        .unwrap()
        .is_none());
        // Length mismatch -> Err
        assert!(ols_cointegration_spread_impl(&[1.0, 2.0], &[1.0]).is_err());
    }

    #[test]
    fn test_rolling_factor_regression_basic_and_guards() {
        let x = vec![0.01, -0.02, 0.03, -0.01, 0.02, 0.04, -0.03, 0.01];
        let y: Vec<f64> = x.iter().map(|&xi| 0.002 + 1.25 * xi).collect();

        let (alphas, betas, r2s) = rolling_factor_regression_impl(&y, &x, 4).unwrap();
        assert_eq!(alphas.len(), x.len());
        for i in 0..3 {
            assert!(alphas[i].is_nan());
            assert!(betas[i].is_nan());
            assert!(r2s[i].is_nan());
        }
        for i in 3..x.len() {
            assert!((alphas[i] - 0.002).abs() < 1.0e-12);
            assert!((betas[i] - 1.25).abs() < 1.0e-12);
            assert!((r2s[i] - 1.0).abs() < 1.0e-12);
        }

        // Degenerate window (constant factor) and NaN window
        let x_deg = vec![0.01, 0.01, 0.01, 0.02, f64::NAN, 0.03];
        let y_deg = vec![0.01, 0.02, 0.03, 0.04, 0.05, 0.06];
        let (a_d, b_d, r_d) = rolling_factor_regression_impl(&y_deg, &x_deg, 3).unwrap();
        assert!(a_d[2].is_nan() && b_d[2].is_nan() && r_d[2].is_nan()); // constant x window
        assert!(a_d[3].is_finite() && b_d[3].is_finite()); // [0.01, 0.01, 0.02] has variance
        assert!(a_d[4].is_nan() && a_d[5].is_nan()); // NaN contaminates windows 4 and 5

        // Invalid window
        assert!(rolling_factor_regression_impl(&y, &x, 1).is_err());
        assert!(rolling_factor_regression_impl(&[0.1], &[0.1, 0.2], 2).is_err());
    }
}
