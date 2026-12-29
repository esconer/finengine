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

    // Exact dispersion guard on x + scale tracking for scale-invariant OLS/ADF
    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut x_scale = 0.0_f64;
    let mut y_scale = 0.0_f64;
    let mut sum_x = 0.0_f64;
    let mut sum_y = 0.0_f64;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        if xi < min_x {
            min_x = xi;
        }
        if xi > max_x {
            max_x = xi;
        }
        x_scale = x_scale.max(xi.abs());
        y_scale = y_scale.max(yi.abs());
        sum_x += xi;
        sum_y += yi;
    }
    if !(max_x > min_x) || x_scale <= 0.0 || y_scale <= 0.0 || !x_scale.is_finite() || !y_scale.is_finite() {
        return Ok(None);
    }

    let n_f = n as f64;
    let mean_x = sum_x / n_f;
    let mean_y = sum_y / n_f;
    if !mean_x.is_finite() || !mean_y.is_finite() {
        return Ok(None);
    }

    let inv_x_scale = 1.0 / x_scale;
    let inv_y_scale = 1.0 / y_scale;
    let mean_xs = mean_x * inv_x_scale;
    let mean_ys = mean_y * inv_y_scale;

    let mut s_xx = 0.0_f64;
    let mut s_xy = 0.0_f64;
    let mut s_yy = 0.0_f64;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        let dx = xi * inv_x_scale - mean_xs;
        let dy = yi * inv_y_scale - mean_ys;
        s_xx += dx * dx;
        s_xy += dx * dy;
        s_yy += dy * dy;
    }
    if !s_xx.is_finite() || !s_xy.is_finite() || !s_yy.is_finite() || s_xx <= VAR_EPS {
        return Ok(None);
    }

    let beta_scaled = s_xy / s_xx;
    let beta = beta_scaled * (y_scale * inv_x_scale);
    let alpha = mean_y - beta * mean_x;
    if !beta.is_finite() || !alpha.is_finite() {
        return Ok(None);
    }

    let mut residuals = Vec::with_capacity(n);
    let mut res_scaled = Vec::with_capacity(n);
    let mut ss_res_s = 0.0_f64;
    let alpha_s = mean_ys - beta_scaled * mean_xs;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        let es = yi * inv_y_scale - (alpha_s + beta_scaled * (xi * inv_x_scale));
        let e = yi - (alpha + beta * xi);
        if !es.is_finite() || !e.is_finite() {
            return Ok(None);
        }
        ss_res_s += es * es;
        res_scaled.push(es);
        residuals.push(e);
    }

    // Collinear / zero-variance spread guard (scale-invariant via y_scale normalization)
    if !ss_res_s.is_finite() || ss_res_s <= SPREAD_EPS {
        return Ok(None);
    }
    if s_yy > 0.0 && ss_res_s <= SPREAD_EPS * s_yy {
        return Ok(None);
    }

    let r_squared = if s_yy > VAR_EPS {
        (1.0 - ss_res_s / s_yy).clamp(0.0, 1.0)
    } else {
        0.0
    };

    // Dickey-Fuller AR(1) regression on normalized residuals (no intercept, since OLS residuals are zero-mean):
    //   delta_e_t = gamma * e_{t-1} + u_t,  t = 1..n  (m = n - 1 observations, dof = n - 2)
    let m = n - 1;
    let dof = (m - 1) as f64; // >= 3 since n >= 5
    let mut sum_lag2 = 0.0_f64;
    let mut sum_lag_diff = 0.0_f64;
    for t in 1..n {
        let lag = res_scaled[t - 1];
        let diff = res_scaled[t] - lag;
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
        let lag = res_scaled[t - 1];
        let diff = res_scaled[t] - lag;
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
            let mut x_scale = 0.0_f64;
            let mut y_scale = 0.0_f64;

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
                x_scale = x_scale.max(xi.abs());
                y_scale = y_scale.max(yi.abs());
                sum_x += xi;
                sum_y += yi;
            }
            if !(max_x > min_x) || x_scale <= 0.0 || !x_scale.is_finite() || !y_scale.is_finite() {
                return (f64::NAN, f64::NAN, f64::NAN);
            }
            if y_scale == 0.0 {
                return (0.0, 0.0, 0.0);
            }

            let mean_x = sum_x / w_f;
            let mean_y = sum_y / w_f;
            let inv_x_scale = 1.0 / x_scale;
            let inv_y_scale = 1.0 / y_scale;
            let mean_xs = mean_x * inv_x_scale;
            let mean_ys = mean_y * inv_y_scale;
            let mut s_xx = 0.0_f64;
            let mut s_xy = 0.0_f64;
            let mut s_yy = 0.0_f64;

            for (&yi, &xi) in y_win.iter().zip(x_win.iter()) {
                let dx = xi * inv_x_scale - mean_xs;
                let dy = yi * inv_y_scale - mean_ys;
                s_xx += dx * dx;
                s_xy += dx * dy;
                s_yy += dy * dy;
            }

            if !s_xx.is_finite() || !s_xy.is_finite() || !s_yy.is_finite() || s_xx <= VAR_EPS {
                return (f64::NAN, f64::NAN, f64::NAN);
            }

            let beta_scaled = s_xy / s_xx;
            let beta = beta_scaled * (y_scale * inv_x_scale);
            let alpha = mean_y - beta * mean_x;
            if !beta.is_finite() || !alpha.is_finite() {
                return (f64::NAN, f64::NAN, f64::NAN);
            }

            let alpha_s = mean_ys - beta_scaled * mean_xs;
            let mut ss_res_s = 0.0_f64;
            for (&yi, &xi) in y_win.iter().zip(x_win.iter()) {
                let es = yi * inv_y_scale - (alpha_s + beta_scaled * (xi * inv_x_scale));
                ss_res_s += es * es;
            }
            let r_squared = if s_yy > VAR_EPS {
                (1.0 - ss_res_s / s_yy).clamp(0.0, 1.0)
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
// 3. Rayon-parallel Batch OU Half-Life + Dickey-Fuller (lag-0/lag-1) Screener
// ---------------------------------------------------------------------------

const MIN_SCREEN_OBS: usize = 10;
const OU_VAR_EPS: f64 = 1.0e-12;

/// Candidate pair returned by `batch_ou_adf_screen`:
/// `(i, j, beta, half_life, adf_t)`.
pub type ScreenCandidate = (usize, usize, f64, f64, f64);

#[inline]
fn screen_single_pair(
    y: &[f64],
    x: &[f64],
    max_half_life: f64,
    adf_t_threshold: f64,
    adf_lags: usize,
) -> Option<(f64, f64, f64)> {
    let n = y.len();
    if n < MIN_SCREEN_OBS || n < 5 + adf_lags {
        return None;
    }

    // 1. Exact dispersion guard on x + OLS hedge ratio (y = alpha + beta * x + spread)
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
        return None;
    }

    let n_f = n as f64;
    let mean_x = sum_x / n_f;
    let mean_y = sum_y / n_f;
    if !mean_x.is_finite() || !mean_y.is_finite() {
        return None;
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
        return None;
    }

    let beta = s_xy / s_xx;
    let alpha = mean_y - beta * mean_x;
    if !beta.is_finite() || !alpha.is_finite() {
        return None;
    }

    // Compute spread series & guard against collinear / zero-variance spreads
    let mut spread = Vec::with_capacity(n);
    let mut ss_res = 0.0_f64;
    for (&yi, &xi) in y.iter().zip(x.iter()) {
        let e = yi - (alpha + beta * xi);
        if !e.is_finite() {
            return None;
        }
        ss_res += e * e;
        spread.push(e);
    }
    if !ss_res.is_finite() || ss_res <= SPREAD_EPS {
        return None;
    }
    if s_yy > 0.0 && ss_res <= SPREAD_EPS * s_yy {
        return None;
    }

    // 2. AR(1) Ornstein-Uhlenbeck half-life:
    //    Delta s_t = a + gamma * s_{t-1} + u_t, phi = 1 + gamma, t_{1/2} = -ln(2) / ln(phi)
    let m = n - 1;
    let m_f = m as f64;
    let mut sum_lag = 0.0_f64;
    let mut sum_ds = 0.0_f64;
    for k in 0..m {
        sum_lag += spread[k];
        sum_ds += spread[k + 1] - spread[k];
    }
    let mean_lag = sum_lag / m_f;
    let mean_ds = sum_ds / m_f;

    let mut s_xx_lag = 0.0_f64;
    let mut s_xy_lag = 0.0_f64;
    for k in 0..m {
        let dl = spread[k] - mean_lag;
        let dd = (spread[k + 1] - spread[k]) - mean_ds;
        s_xx_lag += dl * dl;
        s_xy_lag += dl * dd;
    }
    if !s_xx_lag.is_finite() || !s_xy_lag.is_finite() || (s_xx_lag / m_f) < OU_VAR_EPS {
        return None;
    }

    let gamma_ou = s_xy_lag / s_xx_lag;
    if !gamma_ou.is_finite() {
        return None;
    }
    let phi = 1.0 + gamma_ou;
    if !(phi > 0.0 && phi < 1.0) {
        return None;
    }
    let ln_phi = phi.ln();
    if !ln_phi.is_finite() || (-ln_phi) <= 1.0e-8 {
        return None;
    }
    let half_life = -std::f64::consts::LN_2 / ln_phi;
    if !half_life.is_finite() || half_life <= 0.0 || half_life > max_half_life {
        return None;
    }

    // 3. Dickey-Fuller lag-0 or lag-1 t-statistic (with constant intercept)
    let adf_t = if adf_lags == 0 {
        if m <= 2 {
            return None;
        }
        let intercept = mean_ds - gamma_ou * mean_lag;
        let mut rss = 0.0_f64;
        for k in 0..m {
            let ds_k = spread[k + 1] - spread[k];
            let resid = ds_k - (intercept + gamma_ou * spread[k]);
            rss += resid * resid;
        }
        let sigma2 = rss / ((m - 2) as f64);
        if !sigma2.is_finite() || sigma2 <= 1.0e-30 {
            return None;
        }
        let se_gamma = (sigma2 / s_xx_lag).sqrt();
        if !se_gamma.is_finite() || se_gamma <= VAR_EPS {
            return None;
        }
        gamma_ou / se_gamma
    } else {
        // Lag-1 ADF: Delta s_t = a + gamma * s_{t-1} + delta_1 * Delta s_{t-1} + u_t, t = 2..n
        let m1 = n - 2;
        if m1 <= 3 {
            return None;
        }
        let m1_f = m1 as f64;
        let mut mean_y1 = 0.0_f64;
        let mut mean_x1 = 0.0_f64;
        let mut mean_x2 = 0.0_f64;
        for t in 2..n {
            mean_y1 += spread[t] - spread[t - 1];
            mean_x1 += spread[t - 1];
            mean_x2 += spread[t - 1] - spread[t - 2];
        }
        mean_y1 /= m1_f;
        mean_x1 /= m1_f;
        mean_x2 /= m1_f;

        let mut s11 = 0.0_f64;
        let mut s22 = 0.0_f64;
        let mut s12 = 0.0_f64;
        let mut s1y = 0.0_f64;
        let mut s2y = 0.0_f64;
        for t in 2..n {
            let cy = (spread[t] - spread[t - 1]) - mean_y1;
            let cx1 = spread[t - 1] - mean_x1;
            let cx2 = (spread[t - 1] - spread[t - 2]) - mean_x2;
            s11 += cx1 * cx1;
            s22 += cx2 * cx2;
            s12 += cx1 * cx2;
            s1y += cx1 * cy;
            s2y += cx2 * cy;
        }
        let det = s11 * s22 - s12 * s12;
        if !det.is_finite()
            || s11 <= VAR_EPS
            || s22 <= VAR_EPS
            || det <= 1.0e-18 * s11 * s22
            || det <= 1.0e-30
        {
            return None;
        }
        let gamma1 = (s22 * s1y - s12 * s2y) / det;
        let delta1 = (-s12 * s1y + s11 * s2y) / det;
        if !gamma1.is_finite() || !delta1.is_finite() {
            return None;
        }
        let mut rss = 0.0_f64;
        for t in 2..n {
            let cy = (spread[t] - spread[t - 1]) - mean_y1;
            let cx1 = spread[t - 1] - mean_x1;
            let cx2 = (spread[t - 1] - spread[t - 2]) - mean_x2;
            let resid = cy - gamma1 * cx1 - delta1 * cx2;
            rss += resid * resid;
        }
        let sigma2 = rss / ((m1 - 3) as f64);
        if !sigma2.is_finite() || sigma2 <= 1.0e-30 {
            return None;
        }
        let var_gamma = sigma2 * (s22 / det);
        if !var_gamma.is_finite() || var_gamma <= 1.0e-36 {
            return None;
        }
        let se_gamma = var_gamma.sqrt();
        if !se_gamma.is_finite() || se_gamma <= VAR_EPS {
            return None;
        }
        gamma1 / se_gamma
    };

    if !adf_t.is_finite() || adf_t > adf_t_threshold {
        return None;
    }

    Some((beta, half_life, adf_t))
}

pub(crate) fn batch_ou_adf_screen_impl(
    log_prices_flat: &[f64],
    n_rows: usize,
    n_cols: usize,
    max_half_life: f64,
    adf_t_threshold: f64,
    adf_lags: usize,
) -> Result<Vec<ScreenCandidate>, String> {
    if !max_half_life.is_finite() || max_half_life <= 0.0 {
        return Err(format!(
            "max_half_life must be finite and > 0, got {}",
            max_half_life
        ));
    }
    if !adf_t_threshold.is_finite() {
        return Err(format!(
            "adf_t_threshold must be finite, got {}",
            adf_t_threshold
        ));
    }
    if adf_lags > 1 {
        return Err(format!("adf_lags must be 0 or 1, got {}", adf_lags));
    }
    let expected_len = n_rows
        .checked_mul(n_cols)
        .ok_or_else(|| "n_rows * n_cols overflowed usize".to_string())?;
    if log_prices_flat.len() != expected_len {
        return Err(format!(
            "log_prices_flat length {} does not match n_rows * n_cols ({})",
            log_prices_flat.len(),
            expected_len
        ));
    }
    if n_cols < 2 || n_rows < MIN_SCREEN_OBS {
        return Ok(Vec::new());
    }

    // Transpose once to column-major for L1-cache-friendly rayon pair evaluation
    let mut cols: Vec<Vec<f64>> = (0..n_cols).map(|_| Vec::with_capacity(n_rows)).collect();
    let mut col_all_finite = vec![true; n_cols];
    for row in 0..n_rows {
        let base = row * n_cols;
        for col in 0..n_cols {
            let v = log_prices_flat[base + col];
            if !v.is_finite() {
                col_all_finite[col] = false;
            }
            cols[col].push(v);
        }
    }

    let n_pairs = n_cols
        .checked_mul(n_cols - 1)
        .ok_or_else(|| "n_cols * (n_cols - 1) overflowed usize".to_string())?
        / 2;
    let mut pairs = Vec::with_capacity(n_pairs);
    for i in 0..n_cols {
        for j in (i + 1)..n_cols {
            pairs.push((i, j));
        }
    }

    let candidates: Vec<ScreenCandidate> = pairs
        .par_iter()
        .filter_map(|&(i, j)| {
            if col_all_finite[i] && col_all_finite[j] {
                screen_single_pair(&cols[i], &cols[j], max_half_life, adf_t_threshold, adf_lags)
                    .map(|(beta, hl, adf_t)| (i, j, beta, hl, adf_t))
            } else {
                let mut y_clean = Vec::with_capacity(n_rows);
                let mut x_clean = Vec::with_capacity(n_rows);
                for (&yi, &xi) in cols[i].iter().zip(cols[j].iter()) {
                    if yi.is_finite() && xi.is_finite() {
                        y_clean.push(yi);
                        x_clean.push(xi);
                    }
                }
                screen_single_pair(&y_clean, &x_clean, max_half_life, adf_t_threshold, adf_lags)
                    .map(|(beta, hl, adf_t)| (i, j, beta, hl, adf_t))
            }
        })
        .collect();

    Ok(candidates)
}

/// Parallel batch cointegration pre-screener across all N*(N-1)/2 pairs.
///
/// Accepts `(T x N)` log-price matrix, `max_half_life`, `adf_t_threshold`, and
/// optional `adf_lags` (0 or 1, default 0). Returns candidate
/// `(i, j, beta, half_life, adf_t)` tuples passing both thresholds, skipping
/// collinear/zero-variance/non-finite spreads with zero NaN leakage.
#[pyfunction]
#[pyo3(signature = (log_prices, max_half_life, adf_t_threshold, adf_lags=0))]
pub fn batch_ou_adf_screen(
    py: Python<'_>,
    log_prices: Vec<Vec<f64>>,
    max_half_life: f64,
    adf_t_threshold: f64,
    adf_lags: usize,
) -> PyResult<Vec<ScreenCandidate>> {
    let n_rows = log_prices.len();
    let n_cols = log_prices.first().map_or(0, Vec::len);
    for (r_idx, row) in log_prices.iter().enumerate() {
        if row.len() != n_cols {
            return Err(PyValueError::new_err(format!(
                "log_prices row {} has length {}, expected {}",
                r_idx,
                row.len(),
                n_cols
            )));
        }
    }
    let mut flat = Vec::with_capacity(n_rows * n_cols);
    for row in &log_prices {
        flat.extend_from_slice(row);
    }
    py.allow_threads(|| {
        batch_ou_adf_screen_impl(
            &flat,
            n_rows,
            n_cols,
            max_half_life,
            adf_t_threshold,
            adf_lags,
        )
    })
    .map_err(PyValueError::new_err)
}

/// Zero-boxing byte-buffer fast path for `batch_ou_adf_screen`.
#[pyfunction]
#[pyo3(signature = (log_prices_bytes, n_rows, n_cols, max_half_life, adf_t_threshold, adf_lags=0))]
pub fn batch_ou_adf_screen_bytes(
    py: Python<'_>,
    log_prices_bytes: &[u8],
    n_rows: usize,
    n_cols: usize,
    max_half_life: f64,
    adf_t_threshold: f64,
    adf_lags: usize,
) -> PyResult<Vec<ScreenCandidate>> {
    if log_prices_bytes.len() % 8 != 0 {
        return Err(PyValueError::new_err(
            "f64 byte buffer length must be a multiple of 8",
        ));
    }
    let flat: Vec<f64> = log_prices_bytes
        .chunks_exact(8)
        .map(|c| f64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
        .collect();
    py.allow_threads(|| {
        batch_ou_adf_screen_impl(
            &flat,
            n_rows,
            n_cols,
            max_half_life,
            adf_t_threshold,
            adf_lags,
        )
    })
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

    #[test]
    fn test_batch_ou_adf_screen_finds_cointegrated_and_skips_collinear() {
        // 4 series of length 120:
        // col 0: trend + slow drift
        // col 1: 1.8 * col 0 + stationary AR(1) phi=0.75 spread -> MUST pass
        // col 2: exact collinear 2.0 * col 0 + 3.0 -> MUST be skipped (zero-variance spread)
        // col 3: constant 5.0 -> MUST be skipped (zero-variance leg)
        let n = 120;
        let mut flat = Vec::with_capacity(n * 4);
        let mut spread = 0.0_f64;
        for t in 0..n {
            let x = 4.0 + 0.01 * (t as f64) + 0.05 * ((t as f64) * 0.13).sin();
            // Deterministic pseudo-innovation
            let eps = 0.08 * (((t * 17 + 3) % 23) as f64 - 11.0) / 11.0;
            spread = 0.75 * spread + eps;
            let y = 0.5 + 1.8 * x + spread;
            let col2 = 3.0 + 2.0 * x;
            let col3 = 5.0;
            flat.push(y);
            flat.push(x);
            flat.push(col2);
            flat.push(col3);
        }

        // Pair (1, 2) is exact collinear -> MUST be skipped; all pairs with col 3 (constant) -> MUST be skipped.
        // Pairs (0, 1) (beta ~ 1.8) and (0, 2) (beta ~ 0.9) share the same stationary spread -> both pass.
        let res0 = batch_ou_adf_screen_impl(&flat, n, 4, 25.0, -2.5, 0).unwrap();
        assert_eq!(res0.len(), 2, "expected pairs (0, 1) and (0, 2), got {:?}", res0);
        let (i, j, beta, hl, adf_t) = res0[0];
        assert_eq!((i, j), (0, 1));
        assert!((beta - 1.8).abs() < 0.1, "beta={}", beta);
        assert!(hl > 0.0 && hl <= 25.0, "hl={}", hl);
        assert!(adf_t <= -2.5, "adf_t={}", adf_t);
        assert_eq!((res0[1].0, res0[1].1), (0, 2));
        assert!((res0[1].2 - 0.9).abs() < 0.1, "beta={}", res0[1].2);

        // Also test lag-1 ADF
        let res1 = batch_ou_adf_screen_impl(&flat, n, 4, 25.0, -2.0, 1).unwrap();
        assert_eq!(res1.len(), 2);
        assert_eq!((res1[0].0, res1[0].1), (0, 1));
        assert!(res1[0].2.is_finite() && res1[0].3.is_finite() && res1[0].4.is_finite());

        // Guards
        assert!(batch_ou_adf_screen_impl(&flat, n, 4, -1.0, -2.5, 0).is_err());
        assert!(batch_ou_adf_screen_impl(&flat, n, 4, 25.0, f64::NAN, 0).is_err());
        assert!(batch_ou_adf_screen_impl(&flat, n, 4, 25.0, -2.5, 2).is_err());
    }

    #[test]
    fn test_ols_and_rolling_factor_scale_invariance_1e_neg11() {
        let n = 60;
        let x_base: Vec<f64> = (0..n).map(|i| 100.0 + (i as f64) * 0.5).collect();
        let spread: Vec<f64> = (0..n)
            .map(|i| {
                let sign = if i % 2 == 0 { 1.0 } else { -1.0 };
                sign * (0.4 + 0.1 * ((i % 5) as f64))
            })
            .collect();
        let y_base: Vec<f64> = x_base
            .iter()
            .zip(spread.iter())
            .map(|(&xi, &ei)| 1.5 + 2.0 * xi + ei)
            .collect();

        let (a0, b0, r0, r2_0, t0) = ols_cointegration_spread_impl(&y_base, &x_base)
            .unwrap()
            .expect("base OLS should succeed");

        let scale = 1.0e-11_f64;
        let x_s: Vec<f64> = x_base.iter().map(|&v| v * scale).collect();
        let y_s: Vec<f64> = y_base.iter().map(|&v| v * scale).collect();
        let (as_, bs, rs, r2_s, ts) = ols_cointegration_spread_impl(&y_s, &x_s)
            .unwrap()
            .expect("scaled OLS should not be dropped");
        assert!((bs - b0).abs() < 1.0e-10, "beta mismatch: {} vs {}", bs, b0);
        assert!(
            (as_ / scale - a0).abs() < 1.0e-6,
            "alpha mismatch: {} vs {}",
            as_ / scale,
            a0
        );
        assert!((r2_s - r2_0).abs() < 1.0e-10, "r2 mismatch: {} vs {}", r2_s, r2_0);
        assert!((ts - t0).abs() < 1.0e-9, "adf_t mismatch: {} vs {}", ts, t0);
        assert!((rs[0] / scale - r0[0]).abs() < 1.0e-9);

        // Rolling factor regression at 1e-11 scale
        let rf_x: Vec<f64> = [0.01, -0.02, 0.03, -0.01, 0.02, 0.04, -0.03, 0.01]
            .iter()
            .map(|&v| v * scale)
            .collect();
        let rf_y: Vec<f64> = rf_x.iter().map(|&xi| 0.002 * scale + 1.25 * xi).collect();
        let (alphas, betas, r2s) = rolling_factor_regression_impl(&rf_y, &rf_x, 4).unwrap();
        for i in 3..rf_x.len() {
            assert!(
                betas[i].is_finite() && (betas[i] - 1.25).abs() < 1.0e-10,
                "rolling beta[{i}]={}",
                betas[i]
            );
            assert!(
                alphas[i].is_finite() && (alphas[i] / scale - 0.002).abs() < 1.0e-10,
                "rolling alpha[{i}]={}",
                alphas[i]
            );
            assert!(
                r2s[i].is_finite() && (r2s[i] - 1.0).abs() < 1.0e-10,
                "rolling r2[{i}]={}",
                r2s[i]
            );
        }
    }
}
