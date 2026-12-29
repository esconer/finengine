//! Pure-math, zero-I/O, rayon-parallel compute kernels for FinEngine.

pub mod backtest;
pub mod coint_factors;
pub mod options;
pub mod performance;
pub mod portfolio_opt;
pub mod risk;
pub mod tax;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

const TAIL_DEPENDENCE_NON_FINITE_LEG: &str = "non_finite_leg";
const TAIL_DEPENDENCE_ZERO_DISPERSION: &str = "zero_dispersion_leg";
const TAIL_DEPENDENCE_T_FIT_FAILED: &str = "marginal_t_fit_failed";

// ---------------------------------------------------------------------------
// Special functions: Lanczos ln_gamma, regularized incomplete beta I_x(a, b),
// and exact Student-t CDF for double-precision parity (< 1e-14 vs SciPy).
// ---------------------------------------------------------------------------

/// Lanczos approximation to ln(Gamma(z)) for z > 0 (g = 7, n = 9).
#[inline]
pub(crate) fn ln_gamma(z: f64) -> f64 {
    const COEFFS: [f64; 9] = [
        0.99999999999980993227684700473478,
        676.520368121885098567009190444019,
        -1259.13921672240287047156078755283,
        771.3234287776530788486528258894,
        -176.61502916214059906584551354,
        12.507343278686904814458936853,
        -0.13857109526572011689554707,
        9.984369578019570859563e-6,
        1.50563273514931155834e-7,
    ];
    let z_minus_1 = z - 1.0;
    let mut x = COEFFS[0];
    for (i, &c) in COEFFS.iter().enumerate().skip(1) {
        x += c / (z_minus_1 + i as f64);
    }
    let t = z_minus_1 + 7.5;
    0.5 * (2.0 * std::f64::consts::PI).ln() + (z_minus_1 + 0.5) * t.ln() - t + x.ln()
}

/// Modified Lentz continued fraction for the incomplete beta function.
fn betacf(a: f64, b: f64, x: f64) -> f64 {
    const MAX_IT: usize = 300;
    const EPS: f64 = 3.0e-15;
    const FPMIN: f64 = 1.0e-300;

    let qab = a + b;
    let qap = a + 1.0;
    let qam = a - 1.0;

    let mut c = 1.0_f64;
    let mut d = 1.0 - qab * x / qap;
    if d.abs() < FPMIN {
        d = FPMIN;
    }
    d = 1.0 / d;
    let mut h = d;

    for m in 1..=MAX_IT {
        let mf = m as f64;
        let m2 = 2.0 * mf;

        // Even step
        let aa = mf * (b - mf) * x / ((qam + m2) * (a + m2));
        d = 1.0 + aa * d;
        if d.abs() < FPMIN {
            d = FPMIN;
        }
        c = 1.0 + aa / c;
        if c.abs() < FPMIN {
            c = FPMIN;
        }
        d = 1.0 / d;
        h *= d * c;

        // Odd step
        let aa = -(a + mf) * (qab + mf) * x / ((a + m2) * (qap + m2));
        d = 1.0 + aa * d;
        if d.abs() < FPMIN {
            d = FPMIN;
        }
        c = 1.0 + aa / c;
        if c.abs() < FPMIN {
            c = FPMIN;
        }
        d = 1.0 / d;
        let del = d * c;
        h *= del;

        if (del - 1.0).abs() < EPS {
            break;
        }
    }
    h
}

/// Regularized incomplete beta function I_x(a, b) for 0 <= x <= 1, a > 0, b > 0.
fn betainc(a: f64, b: f64, x: f64) -> f64 {
    if x <= 0.0 {
        return 0.0;
    }
    if x >= 1.0 {
        return 1.0;
    }
    let ln_bt = ln_gamma(a + b) - ln_gamma(a) - ln_gamma(b) + a * x.ln() + b * (1.0 - x).ln();
    let bt = ln_bt.exp();
    if x < (a + 1.0) / (a + b + 2.0) {
        bt * betacf(a, b, x) / a
    } else {
        1.0 - bt * betacf(b, a, 1.0 - x) / b
    }
}

/// Exact Student-t cumulative distribution function P(T_df <= x).
#[inline]
fn student_t_cdf(x: f64, df: f64) -> f64 {
    if x == 0.0 {
        return 0.5;
    }
    let z = df / (df + x * x);
    let ib = betainc(0.5 * df, 0.5, z);
    if x < 0.0 {
        0.5 * ib
    } else {
        1.0 - 0.5 * ib
    }
}

// ---------------------------------------------------------------------------
// 1. simulate_gbm_checkpoints
// ---------------------------------------------------------------------------

#[allow(clippy::too_many_arguments)]
fn simulate_gbm_checkpoints_impl(
    mu_annual: f64,
    sigma_annual: f64,
    initial_value: f64,
    dt: f64,
    steps: usize,
    shocks_flat: &[f64],
    num_paths: usize,
    checkpoint_steps: &[usize],
) -> Result<(Vec<f64>, Vec<Vec<f64>>), String> {
    if !mu_annual.is_finite()
        || !sigma_annual.is_finite()
        || !initial_value.is_finite()
        || !dt.is_finite()
    {
        return Err(
            "mu_annual, sigma_annual, initial_value, and dt must all be finite".to_string(),
        );
    }
    if dt < 0.0 {
        return Err(format!("dt must be non-negative, got {}", dt));
    }
    if sigma_annual < 0.0 {
        return Err(format!(
            "sigma_annual must be non-negative, got {}",
            sigma_annual
        ));
    }
    if initial_value <= 0.0 {
        return Err(format!(
            "initial_value must be positive, got {}",
            initial_value
        ));
    }
    let expected_len = num_paths
        .checked_mul(steps)
        .ok_or_else(|| "num_paths * steps overflowed usize".to_string())?;
    if shocks_flat.len() != expected_len {
        return Err(format!(
            "shocks_flat length {} does not match num_paths * steps ({})",
            shocks_flat.len(),
            expected_len
        ));
    }
    if shocks_flat.iter().any(|z| !z.is_finite()) {
        return Err("shocks must contain only finite values".to_string());
    }
    for &cp in checkpoint_steps {
        if cp > steps {
            return Err(format!("checkpoint step {} exceeds steps {}", cp, steps));
        }
    }
    if num_paths == 0 {
        return Ok((Vec::new(), Vec::new()));
    }

    let n_cp = checkpoint_steps.len();
    let mut sorted_cps: Vec<(usize, usize)> = checkpoint_steps
        .iter()
        .enumerate()
        .map(|(col, &step)| (step, col))
        .collect();
    sorted_cps.sort_unstable_by_key(|&(step, col)| (step, col));

    let drift = (mu_annual - 0.5 * sigma_annual * sigma_annual) * dt;
    let diffusion = sigma_annual * dt.sqrt();
    if !drift.is_finite() || !diffusion.is_finite() {
        return Err("GBM drift or diffusion overflowed to non-finite value".to_string());
    }

    let results: Vec<(f64, Vec<f64>)> = (0..num_paths)
        .into_par_iter()
        .map(|p| -> Result<(f64, Vec<f64>), String> {
            let row = &shocks_flat[p * steps..(p + 1) * steps];
            let mut cps = vec![0.0_f64; n_cp];
            let mut cp_ptr = 0usize;

            while cp_ptr < n_cp && sorted_cps[cp_ptr].0 == 0 {
                cps[sorted_cps[cp_ptr].1] = initial_value;
                cp_ptr += 1;
            }

            let mut log_acc = 0.0_f64;
            for (k, &shock) in row.iter().enumerate() {
                log_acc += drift + diffusion * shock;
                if !log_acc.is_finite() {
                    return Err("GBM log wealth overflowed to non-finite value".to_string());
                }
                let step_num = k + 1;
                if cp_ptr < n_cp && sorted_cps[cp_ptr].0 == step_num {
                    let val = initial_value * log_acc.exp();
                    if !val.is_finite() {
                        return Err("GBM wealth overflowed to non-finite value".to_string());
                    }
                    while cp_ptr < n_cp && sorted_cps[cp_ptr].0 == step_num {
                        cps[sorted_cps[cp_ptr].1] = val;
                        cp_ptr += 1;
                    }
                }
            }

            let terminal = initial_value * log_acc.exp();
            if !terminal.is_finite() {
                return Err("GBM terminal wealth overflowed to non-finite value".to_string());
            }
            Ok((terminal, cps))
        })
        .collect::<Result<Vec<_>, String>>()?;

    let mut terminals = Vec::with_capacity(num_paths);
    let mut matrix = Vec::with_capacity(num_paths);
    for (term, row_cps) in results {
        terminals.push(term);
        matrix.push(row_cps);
    }

    Ok((terminals, matrix))
}

/// Simulate Geometric Brownian Motion paths in parallel and return
/// `(terminal_values, checkpoint_matrix)` where `checkpoint_matrix` has shape
/// `(num_paths, checkpoint_steps.len())`.
///
/// Matches `monte_carlo_service._simulate_gbm` + checkpoint extraction:
///   drift = (mu_annual - 0.5 * sigma_annual^2) * dt
///   diffusion = sigma_annual * sqrt(dt)
///   path[0] = initial_value
///   path[s] = initial_value * exp(sum_{k=0..s} (drift + diffusion * shocks[p, k]))
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn simulate_gbm_checkpoints(
    py: Python<'_>,
    mu_annual: f64,
    sigma_annual: f64,
    initial_value: f64,
    dt: f64,
    steps: usize,
    shocks_flat: Vec<f64>,
    num_paths: usize,
    checkpoint_steps: Vec<usize>,
) -> PyResult<(Vec<f64>, Vec<Vec<f64>>)> {
    py.allow_threads(|| {
        simulate_gbm_checkpoints_impl(
            mu_annual,
            sigma_annual,
            initial_value,
            dt,
            steps,
            &shocks_flat,
            num_paths,
            &checkpoint_steps,
        )
    })
    .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 2. pairwise_avg_corr_bootstrap
// ---------------------------------------------------------------------------

fn pairwise_avg_corr_bootstrap_impl(
    values_flat: &[f64],
    n_rows: usize,
    n_cols: usize,
    indices_flat: &[usize],
    n_draws: usize,
) -> Result<Vec<f64>, String> {
    let expected_vals = n_rows
        .checked_mul(n_cols)
        .ok_or_else(|| "n_rows * n_cols overflowed usize".to_string())?;
    if values_flat.len() != expected_vals {
        return Err(format!(
            "values_flat length {} does not match n_rows * n_cols ({})",
            values_flat.len(),
            expected_vals
        ));
    }
    if n_draws == 0 {
        return Ok(Vec::new());
    }
    if indices_flat.len() % n_draws != 0 {
        return Err(format!(
            "indices_flat length {} is not divisible by n_draws {}",
            indices_flat.len(),
            n_draws
        ));
    }
    let draw_len = indices_flat.len() / n_draws;
    if draw_len > 0 {
        if let Some(&bad_idx) = indices_flat.iter().find(|&&idx| idx >= n_rows) {
            return Err(format!(
                "bootstrap index {} out of bounds for n_rows {}",
                bad_idx, n_rows
            ));
        }
    }

    if n_cols < 2 || draw_len < 2 {
        return Ok(vec![f64::NAN; n_draws]);
    }

    let out = (0..n_draws)
        .into_par_iter()
        .map(|d| {
            let draw_rows = &indices_flat[d * draw_len..(d + 1) * draw_len];
            let mut corr_sum = 0.0_f64;
            let mut usable_pairs = 0usize;

            for i in 0..n_cols {
                for j in (i + 1)..n_cols {
                    // Single-pass Welford covariance + exact min/max dispersion guard
                    let mut count = 0usize;
                    let mut mean_x = 0.0_f64;
                    let mut mean_y = 0.0_f64;
                    let mut m2_x = 0.0_f64;
                    let mut m2_y = 0.0_f64;
                    let mut c_xy = 0.0_f64;
                    let mut min_x = f64::INFINITY;
                    let mut max_x = f64::NEG_INFINITY;
                    let mut min_y = f64::INFINITY;
                    let mut max_y = f64::NEG_INFINITY;

                    for &r in draw_rows {
                        let base = r * n_cols;
                        let x = values_flat[base + i];
                        let y = values_flat[base + j];
                        if x.is_finite() && y.is_finite() {
                            count += 1;
                            if x < min_x {
                                min_x = x;
                            }
                            if x > max_x {
                                max_x = x;
                            }
                            if y < min_y {
                                min_y = y;
                            }
                            if y > max_y {
                                max_y = y;
                            }
                            let inv_n = 1.0 / (count as f64);
                            let dx = x - mean_x;
                            mean_x += dx * inv_n;
                            let dx2 = x - mean_x;
                            let dy = y - mean_y;
                            mean_y += dy * inv_n;
                            let dy2 = y - mean_y;
                            m2_x += dx * dx2;
                            m2_y += dy * dy2;
                            c_xy += dx * dy2;
                        }
                    }

                    if count >= 2
                        && (max_x - min_x) > 0.0
                        && (max_y - min_y) > 0.0
                        && m2_x > 0.0
                        && m2_y > 0.0
                    {
                        let denom = m2_x.sqrt() * m2_y.sqrt();
                        if denom > 0.0 && denom.is_finite() {
                            let raw_r = c_xy / denom;
                            if raw_r.is_finite() {
                                corr_sum += raw_r.clamp(-1.0, 1.0);
                                usable_pairs += 1;
                            }
                        }
                    }
                }
            }

            if usable_pairs > 0 {
                corr_sum / (usable_pairs as f64)
            } else {
                f64::NAN
            }
        })
        .collect();

    Ok(out)
}

/// Compute exact pairwise-complete average upper-triangle Pearson correlation
/// across `n_draws` bootstrap draws in parallel using rayon.
///
/// - `values_flat`: row-major `(n_rows, n_cols)` matrix of returns.
/// - `indices_flat`: row-major `(n_draws, draw_len)` matrix of row indices into `values_flat`.
/// - For each draw and each pair `(i, j)` with `i < j`, computes Pearson correlation
///   strictly over rows where both `x` and `y` are finite, requiring overlap >= 2
///   and strictly positive variance in both legs. Returns `NaN` for a draw if 0 usable pairs.
#[pyfunction]
fn pairwise_avg_corr_bootstrap(
    py: Python<'_>,
    values_flat: Vec<f64>,
    n_rows: usize,
    n_cols: usize,
    indices_flat: Vec<usize>,
    n_draws: usize,
) -> PyResult<Vec<f64>> {
    py.allow_threads(|| {
        pairwise_avg_corr_bootstrap_impl(&values_flat, n_rows, n_cols, &indices_flat, n_draws)
    })
    .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 3. bivariate_tail_dependence_matrix
// ---------------------------------------------------------------------------

type TailPairRecord = (
    usize,
    usize,
    Option<f64>,
    Option<f64>,
    Option<f64>,
    Option<String>,
);

fn bivariate_tail_dependence_matrix_impl(
    returns_flat: &[f64],
    n_rows: usize,
    n_cols: usize,
    marginal_dfs: &[Option<f64>],
) -> Result<(Vec<f64>, Vec<TailPairRecord>), String> {
    let expected_len = n_rows
        .checked_mul(n_cols)
        .ok_or_else(|| "n_rows * n_cols overflowed usize".to_string())?;
    if returns_flat.len() != expected_len {
        return Err(format!(
            "returns_flat length {} does not match n_rows * n_cols ({})",
            returns_flat.len(),
            expected_len
        ));
    }
    if marginal_dfs.len() != n_cols {
        return Err(format!(
            "marginal_dfs length {} does not match n_cols {}",
            marginal_dfs.len(),
            n_cols
        ));
    }
    if n_cols == 0 {
        return Ok((Vec::new(), Vec::new()));
    }
    if n_cols == 1 {
        return Ok((vec![1.0], Vec::new()));
    }

    let matrix_len = n_cols
        .checked_mul(n_cols)
        .ok_or_else(|| "n_cols * n_cols overflowed usize".to_string())?;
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

    let records: Vec<TailPairRecord> = pairs
        .par_iter()
        .map(|&(i, j)| {
            // Match `pd.DataFrame({"a": a, "b": b}).dropna()`: drop NaN pairs, KEEP +/-inf.
            let mut r_a = Vec::with_capacity(n_rows);
            let mut r_b = Vec::with_capacity(n_rows);
            for row in 0..n_rows {
                let base = row * n_cols;
                let a = returns_flat[base + i];
                let b = returns_flat[base + j];
                if !a.is_nan() && !b.is_nan() {
                    r_a.push(a);
                    r_b.push(b);
                }
            }

            if r_a.len() < 10 {
                return Err(format!(
                    "Insufficient overlapping observations for tail dependence (need >= 10, got {})",
                    r_a.len()
                ));
            }

            // 1. Finiteness check (highest priority: `non_finite_leg`)
            let mut rho: Option<f64> = None;
            let mut rho_withheld_reason: Option<&'static str> = None;

            let all_finite =
                r_a.iter().all(|v| v.is_finite()) && r_b.iter().all(|v| v.is_finite());

            if !all_finite {
                rho_withheld_reason = Some(TAIL_DEPENDENCE_NON_FINITE_LEG);
            } else {
                // 2. Exact peak-to-peak dispersion guard (`max - min > 0`, NOT `std > 0`)
                let mut min_a = f64::INFINITY;
                let mut max_a = f64::NEG_INFINITY;
                let mut min_b = f64::INFINITY;
                let mut max_b = f64::NEG_INFINITY;
                for (&a, &b) in r_a.iter().zip(r_b.iter()) {
                    if a < min_a {
                        min_a = a;
                    }
                    if a > max_a {
                        max_a = a;
                    }
                    if b < min_b {
                        min_b = b;
                    }
                    if b > max_b {
                        max_b = b;
                    }
                }

                if (max_a - min_a) > 0.0 && (max_b - min_b) > 0.0 {
                    let n_f = r_a.len() as f64;
                    let mean_a = r_a.iter().sum::<f64>() / n_f;
                    let mean_b = r_b.iter().sum::<f64>() / n_f;
                    let mut s_xx = 0.0_f64;
                    let mut s_yy = 0.0_f64;
                    let mut s_xy = 0.0_f64;
                    for (&a, &b) in r_a.iter().zip(r_b.iter()) {
                        let da = a - mean_a;
                        let db = b - mean_b;
                        s_xx += da * da;
                        s_yy += db * db;
                        s_xy += da * db;
                    }
                    let denom = s_xx.sqrt() * s_yy.sqrt();
                    let raw_r = if denom > 0.0 && denom.is_finite() {
                        s_xy / denom
                    } else {
                        f64::NAN
                    };
                    if raw_r.is_finite() {
                        rho = Some(raw_r.clamp(-1.0, 1.0).clamp(-0.9999, 0.9999));
                    } else {
                        // Finite legs whose correlation arithmetic overflowed
                        rho_withheld_reason = Some(TAIL_DEPENDENCE_NON_FINITE_LEG);
                    }
                } else {
                    rho_withheld_reason = Some(TAIL_DEPENDENCE_ZERO_DISPERSION);
                }
            }

            // 3. Marginal Student-t degrees of freedom (clip each marginal to [2.1, 30.0] before averaging)
            let nu: Option<f64> = match (marginal_dfs[i], marginal_dfs[j]) {
                (Some(df_a), Some(df_b)) if df_a.is_finite() && df_b.is_finite() => {
                    let ca = df_a.clamp(2.1, 30.0);
                    let cb = df_b.clamp(2.1, 30.0);
                    let avg = 0.5 * (ca + cb);
                    if avg.is_finite() {
                        Some(avg.clamp(2.1, 30.0))
                    } else {
                        None
                    }
                }
                _ => None,
            };

            // Combine with exact 3-token refusal priority:
            // non_finite_leg > zero_dispersion_leg > marginal_t_fit_failed
            let (lambda_l, unmeasurable_reason): (Option<f64>, Option<String>) =
                if let Some(r) = rho {
                    if let Some(df) = nu {
                        let lam = if r <= -1.0 {
                            0.0
                        } else if r >= 1.0 {
                            1.0
                        } else {
                            let v = df + 1.0;
                            let arg = -((v * (1.0 - r)) / (1.0 + r)).sqrt();
                            (2.0 * student_t_cdf(arg, v)).clamp(0.0, 1.0)
                        };
                        (Some(lam), None)
                    } else {
                        (None, Some(TAIL_DEPENDENCE_T_FIT_FAILED.to_string()))
                    }
                } else {
                    (
                        None,
                        rho_withheld_reason.map(|token| token.to_string()),
                    )
                };

            Ok((i, j, lambda_l, rho, nu, unmeasurable_reason))
        })
        .collect::<Result<Vec<TailPairRecord>, String>>()?;

    let mut matrix_flat = vec![0.0_f64; matrix_len];
    for i in 0..n_cols {
        matrix_flat[i * n_cols + i] = 1.0;
    }
    for &(i, j, lambda_l, _, _, _) in &records {
        let cell = lambda_l.unwrap_or(f64::NAN);
        matrix_flat[i * n_cols + j] = cell;
        matrix_flat[j * n_cols + i] = cell;
    }

    Ok((matrix_flat, records))
}

/// Compute the symmetric `n_cols x n_cols` Student-t copula lower-tail dependence
/// matrix and per-pair measurement/refusal records in parallel.
///
/// Exact 3-token refusal priority:
///   1. `non_finite_leg` (any +/-inf in paired non-NaN rows, or non-finite Pearson arithmetic)
///   2. `zero_dispersion_leg` (exact peak-to-peak `max - min == 0`, NOT `std > 0`)
///   3. `marginal_t_fit_failed` (either marginal df is None or non-finite)
///
/// Clips `rho` to `[-0.9999, 0.9999]` and `nu` to `[2.1, 30.0]`, and computes
/// exact `lambda_L = 2 * t_{nu+1}(-sqrt((nu+1)*(1-rho)/(1+rho)))`.
#[pyfunction]
fn bivariate_tail_dependence_matrix(
    py: Python<'_>,
    returns_flat: Vec<f64>,
    n_rows: usize,
    n_cols: usize,
    marginal_dfs: Vec<Option<f64>>,
) -> PyResult<(Vec<f64>, Vec<TailPairRecord>)> {
    py.allow_threads(|| {
        bivariate_tail_dependence_matrix_impl(&returns_flat, n_rows, n_cols, &marginal_dfs)
    })
    .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 4. compute_xirr
// ---------------------------------------------------------------------------

#[inline]
fn xirr_npv_and_deriv(amounts: &[f64], years: &[f64], rate: f64) -> (f64, f64) {
    let base = 1.0 + rate;
    if base <= 0.0 || !base.is_finite() {
        return (f64::NAN, f64::NAN);
    }
    let ln_base = base.ln();
    let mut npv = 0.0_f64;
    let mut dnpv = 0.0_f64;
    for (&cf, &t) in amounts.iter().zip(years.iter()) {
        let disc = (-t * ln_base).exp();
        let term = cf * disc;
        npv += term;
        dnpv -= t * term / base;
    }
    (npv, dnpv)
}

#[inline]
fn xirr_npv(amounts: &[f64], years: &[f64], rate: f64) -> f64 {
    let base = 1.0 + rate;
    if base <= 0.0 || !base.is_finite() {
        return f64::NAN;
    }
    let ln_base = base.ln();
    let mut npv = 0.0_f64;
    for (&cf, &t) in amounts.iter().zip(years.iter()) {
        npv += cf * (-t * ln_base).exp();
    }
    npv
}

fn compute_xirr_impl(amounts: &[f64], day_offsets: &[f64]) -> Result<Option<f64>, String> {
    if amounts.len() != day_offsets.len() {
        return Err(format!(
            "amounts length {} does not match day_offsets length {}",
            amounts.len(),
            day_offsets.len()
        ));
    }
    if amounts.len() < 2 {
        return Ok(None);
    }
    if amounts.iter().any(|v| !v.is_finite()) || day_offsets.iter().any(|v| !v.is_finite()) {
        return Ok(None);
    }

    // Aggregate cash flows sharing the exact same day_offset before sign/date/scale checks
    // so offsetting same-day flows cannot produce fabricated XIRR on zero-net or sign-invariant schedules.
    let mut pairs: Vec<(f64, f64)> = amounts
        .iter()
        .zip(day_offsets.iter())
        .filter(|(&cf, _)| cf != 0.0)
        .map(|(&cf, &day)| (day, cf))
        .collect();
    if pairs.len() < 2 {
        return Ok(None);
    }
    pairs.sort_by(|a, b| a.0.total_cmp(&b.0));

    let mut nz_amounts = Vec::with_capacity(pairs.len());
    let mut nz_days = Vec::with_capacity(pairs.len());
    let mut idx = 0usize;
    while idx < pairs.len() {
        let day = pairs[idx].0;
        let mut net_cf = 0.0_f64;
        let mut gross_abs = 0.0_f64;
        while idx < pairs.len() && pairs[idx].0 == day {
            net_cf += pairs[idx].1;
            gross_abs += pairs[idx].1.abs();
            idx += 1;
        }
        if !net_cf.is_finite() || !gross_abs.is_finite() {
            return Ok(None);
        }
        if gross_abs > 0.0 && net_cf.abs() > 1.0e-12 * gross_abs {
            nz_days.push(day);
            nz_amounts.push(net_cf);
        }
    }

    // Normalize by max(|cf|) so extreme cash flow magnitudes (e.g. 1e308) cannot overflow
    // `scale` to +Inf and fabricate convergence at the first Newton guess.
    let max_abs = nz_amounts
        .iter()
        .map(|v| v.abs())
        .fold(0.0_f64, f64::max);
    if !max_abs.is_finite() || max_abs <= 0.0 {
        return Ok(None);
    }
    for cf in &mut nz_amounts {
        *cf /= max_abs;
    }

    let mut has_pos = false;
    let mut has_neg = false;
    let mut min_day = f64::INFINITY;
    let mut max_day = f64::NEG_INFINITY;
    let mut scale = 0.0_f64;

    for (&cf, &day) in nz_amounts.iter().zip(nz_days.iter()) {
        if cf > 0.0 {
            has_pos = true;
        } else {
            has_neg = true;
        }
        if day < min_day {
            min_day = day;
        }
        if day > max_day {
            max_day = day;
        }
        scale += cf.abs();
    }

    // Honest refusal: same-sign net cash flows, < 2 distinct netted dates, or non-finite scale
    if nz_amounts.len() < 2
        || !has_pos
        || !has_neg
        || !(max_day > min_day)
        || !scale.is_finite()
        || scale <= 0.0
    {
        return Ok(None);
    }

    let years: Vec<f64> = nz_days.iter().map(|&d| (d - min_day) / 365.0).collect();

    const MIN_RATE: f64 = -0.9999999;
    const MAX_RATE: f64 = 1.0e6;
    let tol_f = 1.0e-12 * scale.max(1.0);
    let verify_f = 1.0e-9 * scale.max(1.0);

    // Phase 1: Newton-Raphson from multiple initial guesses
    const GUESSES: [f64; 6] = [0.1, 0.0, -0.5, 0.5, 1.0, -0.9];
    for &guess in &GUESSES {
        let mut r = guess;
        for _ in 0..100 {
            let (f, df) = xirr_npv_and_deriv(&nz_amounts, &years, r);
            if !f.is_finite() || !df.is_finite() {
                break;
            }
            if f.abs() <= tol_f {
                return Ok(Some(r));
            }
            if df.abs() < 1.0e-18 {
                break;
            }
            let step = f / df;
            let next = r - step;
            if !next.is_finite() || next <= MIN_RATE || next >= MAX_RATE {
                break;
            }
            r = next;
            if step.abs() <= 1.0e-14 * (1.0 + r.abs()) {
                let f_check = xirr_npv(&nz_amounts, &years, r);
                if f_check.is_finite() && f_check.abs() <= verify_f {
                    return Ok(Some(r));
                }
                break;
            }
        }
    }

    // Phase 2: Safeguarded bracketed bisection across a wide rate grid
    const GRID: [f64; 18] = [
        -0.999999, -0.9999, -0.999, -0.99, -0.9, -0.5, -0.25, -0.1, 0.0, 0.1, 0.25, 0.5, 1.0,
        2.0, 5.0, 10.0, 100.0, 1000.0,
    ];

    let mut best_bracket: Option<(f64, f64, f64, f64)> = None;
    let mut best_dist = f64::INFINITY;

    for win in GRID.windows(2) {
        let lo = win[0];
        let hi = win[1];
        let f_lo = xirr_npv(&nz_amounts, &years, lo);
        let f_hi = xirr_npv(&nz_amounts, &years, hi);
        if !f_lo.is_finite() || !f_hi.is_finite() {
            continue;
        }
        if f_lo.abs() <= tol_f {
            return Ok(Some(lo));
        }
        if f_hi.abs() <= tol_f {
            return Ok(Some(hi));
        }
        if (f_lo > 0.0 && f_hi < 0.0) || (f_lo < 0.0 && f_hi > 0.0) {
            let mid_dist = (0.5 * (lo + hi)).abs();
            if mid_dist < best_dist {
                best_dist = mid_dist;
                best_bracket = Some((lo, hi, f_lo, f_hi));
            }
        }
    }

    if let Some((mut lo, mut hi, mut f_lo, _f_hi)) = best_bracket {
        for _ in 0..200 {
            let mid = 0.5 * (lo + hi);
            let f_mid = xirr_npv(&nz_amounts, &years, mid);
            if !f_mid.is_finite() {
                return Ok(None);
            }
            if f_mid.abs() <= tol_f || (hi - lo) <= 1.0e-14 * (1.0 + mid.abs()) {
                if f_mid.abs() <= verify_f {
                    return Ok(Some(mid));
                }
                return Ok(None);
            }
            if (f_lo > 0.0 && f_mid > 0.0) || (f_lo < 0.0 && f_mid < 0.0) {
                lo = mid;
                f_lo = f_mid;
            } else {
                hi = mid;
            }
        }
        let mid = 0.5 * (lo + hi);
        let f_mid = xirr_npv(&nz_amounts, &years, mid);
        if f_mid.is_finite() && f_mid.abs() <= verify_f {
            return Ok(Some(mid));
        }
    }

    Ok(None)
}

/// Compute exact annualized XIRR (365-day year convention).
///
/// Honest refusal returning `None` if:
/// - fewer than 2 cash flows, or any non-finite amount/day_offset
/// - all non-zero cash flows have the same sign (no sign change)
/// - fewer than 2 distinct dates among non-zero cash flows
/// - Newton-Raphson and bracketed bisection both fail to converge within bounds
#[pyfunction]
fn compute_xirr(amounts: Vec<f64>, day_offsets: Vec<f64>) -> PyResult<Option<f64>> {
    compute_xirr_impl(&amounts, &day_offsets).map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// Zero-boxing byte-buffer fast paths (avoids Python list[float] boxing)
// ---------------------------------------------------------------------------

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

#[inline]
fn decode_u64_as_usize_ne(bytes: &[u8]) -> PyResult<Vec<usize>> {
    if bytes.len() % 8 != 0 {
        return Err(PyValueError::new_err(
            "u64 byte buffer length must be a multiple of 8",
        ));
    }
    Ok(bytes
        .chunks_exact(8)
        .map(|c| u64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]) as usize)
        .collect())
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn simulate_gbm_checkpoints_bytes<'py>(
    py: Python<'py>,
    mu_annual: f64,
    sigma_annual: f64,
    initial_value: f64,
    dt: f64,
    steps: usize,
    shocks_bytes: &[u8],
    num_paths: usize,
    checkpoint_steps: Vec<usize>,
) -> PyResult<(
    pyo3::Bound<'py, pyo3::types::PyBytes>,
    pyo3::Bound<'py, pyo3::types::PyBytes>,
)> {
    let shocks_flat = decode_f64_ne(shocks_bytes)?;
    let (terminals, matrix) = py
        .allow_threads(|| {
            simulate_gbm_checkpoints_impl(
                mu_annual,
                sigma_annual,
                initial_value,
                dt,
                steps,
                &shocks_flat,
                num_paths,
                &checkpoint_steps,
            )
        })
        .map_err(PyValueError::new_err)?;
    let term_cap = terminals
        .len()
        .checked_mul(8)
        .ok_or_else(|| PyValueError::new_err("terminal byte buffer size overflowed usize"))?;
    let mut term_bytes = Vec::with_capacity(term_cap);
    for v in terminals {
        term_bytes.extend_from_slice(&v.to_ne_bytes());
    }
    let n_cp = matrix.first().map_or(0, |r| r.len());
    let mat_cap = num_paths
        .checked_mul(n_cp)
        .and_then(|n| n.checked_mul(8))
        .ok_or_else(|| PyValueError::new_err("checkpoint byte buffer size overflowed usize"))?;
    let mut mat_bytes = Vec::with_capacity(mat_cap);
    for row in matrix {
        for v in row {
            mat_bytes.extend_from_slice(&v.to_ne_bytes());
        }
    }
    Ok((
        pyo3::types::PyBytes::new(py, &term_bytes),
        pyo3::types::PyBytes::new(py, &mat_bytes),
    ))
}

#[pyfunction]
fn pairwise_avg_corr_bootstrap_bytes<'py>(
    py: Python<'py>,
    values_bytes: &[u8],
    n_rows: usize,
    n_cols: usize,
    indices_bytes: &[u8],
    n_draws: usize,
) -> PyResult<pyo3::Bound<'py, pyo3::types::PyBytes>> {
    let values_flat = decode_f64_ne(values_bytes)?;
    let indices_flat = decode_u64_as_usize_ne(indices_bytes)?;
    let res = py
        .allow_threads(|| {
            pairwise_avg_corr_bootstrap_impl(&values_flat, n_rows, n_cols, &indices_flat, n_draws)
        })
        .map_err(PyValueError::new_err)?;
    let out_cap = res
        .len()
        .checked_mul(8)
        .ok_or_else(|| PyValueError::new_err("output byte buffer size overflowed usize"))?;
    let mut out_bytes = Vec::with_capacity(out_cap);
    for v in res {
        out_bytes.extend_from_slice(&v.to_ne_bytes());
    }
    Ok(pyo3::types::PyBytes::new(py, &out_bytes))
}

#[pyfunction]
fn bivariate_tail_dependence_matrix_bytes<'py>(
    py: Python<'py>,
    returns_bytes: &[u8],
    n_rows: usize,
    n_cols: usize,
    marginal_dfs: Vec<Option<f64>>,
) -> PyResult<(
    pyo3::Bound<'py, pyo3::types::PyBytes>,
    Vec<TailPairRecord>,
)> {
    let returns_flat = decode_f64_ne(returns_bytes)?;
    let (mat_flat, records) = py
        .allow_threads(|| {
            bivariate_tail_dependence_matrix_impl(&returns_flat, n_rows, n_cols, &marginal_dfs)
        })
        .map_err(PyValueError::new_err)?;
    let mat_cap = mat_flat
        .len()
        .checked_mul(8)
        .ok_or_else(|| PyValueError::new_err("matrix byte buffer size overflowed usize"))?;
    let mut mat_bytes = Vec::with_capacity(mat_cap);
    for v in mat_flat {
        mat_bytes.extend_from_slice(&v.to_ne_bytes());
    }
    Ok((pyo3::types::PyBytes::new(py, &mat_bytes), records))
}

// ---------------------------------------------------------------------------
// PyO3 module registration
// ---------------------------------------------------------------------------

#[pymodule]
fn finengine_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(simulate_gbm_checkpoints, m)?)?;
    m.add_function(wrap_pyfunction!(simulate_gbm_checkpoints_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(pairwise_avg_corr_bootstrap, m)?)?;
    m.add_function(wrap_pyfunction!(pairwise_avg_corr_bootstrap_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(bivariate_tail_dependence_matrix, m)?)?;
    m.add_function(wrap_pyfunction!(bivariate_tail_dependence_matrix_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(compute_xirr, m)?)?;
    // Options & Derivatives Desk kernels
    m.add_function(wrap_pyfunction!(options::bs_price_greeks, m)?)?;
    m.add_function(wrap_pyfunction!(options::implied_volatility, m)?)?;
    m.add_function(wrap_pyfunction!(options::option_chain_greeks_batch, m)?)?;
    m.add_function(wrap_pyfunction!(options::strategy_payoff_grid, m)?)?;
    // Heavy Analytics Engine risk kernels
    m.add_function(wrap_pyfunction!(risk::ewma_volatility_series, m)?)?;
    m.add_function(wrap_pyfunction!(risk::historical_var_cvar, m)?)?;
    m.add_function(wrap_pyfunction!(risk::cornish_fisher_var, m)?)?;
    m.add_function(wrap_pyfunction!(risk::drawdown_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(risk::concentration_hhi_gini, m)?)?;
    m.add_function(wrap_pyfunction!(risk::stress_test_portfolio, m)?)?;
    m.add_function(wrap_pyfunction!(risk::batch_block_bootstrap_risk, m)?)?;
    m.add_function(wrap_pyfunction!(risk::fit_student_t_df_batch, m)?)?;
    m.add_function(wrap_pyfunction!(risk::kendall_tau_corr_matrix, m)?)?;
    m.add_function(wrap_pyfunction!(risk::fit_gpd_mle, m)?)?;
    // Indian FIFO Tax-Lot & Section 112A kernel
    m.add_function(wrap_pyfunction!(tax::fifo_indian_tax_lots, m)?)?;
    // Cointegration & rolling factor kernels
    m.add_function(wrap_pyfunction!(coint_factors::ols_cointegration_spread, m)?)?;
    m.add_function(wrap_pyfunction!(coint_factors::rolling_factor_regression, m)?)?;
    m.add_function(wrap_pyfunction!(coint_factors::batch_ou_adf_screen, m)?)?;
    m.add_function(wrap_pyfunction!(coint_factors::batch_ou_adf_screen_bytes, m)?)?;
    // Walk-forward backtest PnL simulation kernels
    m.add_function(wrap_pyfunction!(backtest::backtest_walkforward_pnl, m)?)?;
    m.add_function(wrap_pyfunction!(backtest::backtest_walkforward_pnl_bytes, m)?)?;
    // Portfolio optimization & correlated Monte Carlo stress kernels
    m.add_function(wrap_pyfunction!(portfolio_opt::hrp_weights, m)?)?;
    m.add_function(wrap_pyfunction!(portfolio_opt::min_cvar_weights, m)?)?;
    m.add_function(wrap_pyfunction!(portfolio_opt::monte_carlo_stress_paths, m)?)?;
    // Portfolio performance & tear-sheet analytics kernels
    m.add_function(wrap_pyfunction!(performance::compute_drawdown_series, m)?)?;
    m.add_function(wrap_pyfunction!(performance::compute_rolling_sharpe_vol, m)?)?;
    m.add_function(wrap_pyfunction!(performance::compute_tear_sheet_metrics, m)?)?;
    Ok(())
}

// ---------------------------------------------------------------------------
// Native Rust unit tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_pairwise_corr_extreme_scale_1e80() {
        let scale = 1.0e80_f64;
        // Perfect positive correlation at 1e80 scale (previously overflowed m2_x * m2_y to +Inf -> 0.0)
        let values = vec![
            1.0 * scale,
            2.0 * scale,
            2.0 * scale,
            4.0 * scale,
            3.0 * scale,
            6.0 * scale,
            5.0 * scale,
            10.0 * scale,
        ];
        let indices = vec![0, 1, 2, 3];
        let res = pairwise_avg_corr_bootstrap_impl(&values, 4, 2, &indices, 1).unwrap();
        assert_eq!(res.len(), 1);
        assert!(res[0].is_finite(), "expected finite correlation, got {}", res[0]);
        assert!((res[0] - 1.0).abs() < 1.0e-12, "expected 1.0, got {}", res[0]);
    }

    #[test]
    fn test_pairwise_corr_extreme_scale_1e_neg100() {
        let scale = 1.0e-100_f64;
        // Perfect negative correlation at 1e-100 scale (previously underflowed m2_x * m2_y to 0.0 -> NaN)
        let values = vec![
            1.0 * scale,
            -3.0 * scale,
            2.0 * scale,
            -6.0 * scale,
            4.0 * scale,
            -12.0 * scale,
            7.0 * scale,
            -21.0 * scale,
        ];
        let indices = vec![0, 1, 2, 3];
        let res = pairwise_avg_corr_bootstrap_impl(&values, 4, 2, &indices, 1).unwrap();
        assert_eq!(res.len(), 1);
        assert!(res[0].is_finite(), "expected finite correlation, got {}", res[0]);
        assert!(
            (res[0] + 1.0).abs() < 1.0e-12,
            "expected -1.0, got {}",
            res[0]
        );
    }

    #[test]
    fn test_tail_dependence_extreme_scale_1e80_and_1e_neg100() {
        let base_x: [f64; 12] = [
            -2.0, -1.5, -1.0, -0.5, 0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5,
        ];
        let base_y: [f64; 12] = [
            -1.8, -1.6, -0.7, -0.6, 0.1, 0.2, 0.6, 0.5, 1.1, 1.3, 2.2, 2.1,
        ];

        let mut base_flat = Vec::with_capacity(24);
        for (&x, &y) in base_x.iter().zip(base_y.iter()) {
            base_flat.push(x);
            base_flat.push(y);
        }
        let (_, base_recs) =
            bivariate_tail_dependence_matrix_impl(&base_flat, 12, 2, &[Some(5.0), Some(5.0)])
                .unwrap();
        let base_rho = base_recs[0].3.unwrap();
        let base_lam = base_recs[0].2.unwrap();

        for &scale in &[1.0e80_f64, 1.0e-100_f64] {
            let scaled_flat: Vec<f64> = base_flat.iter().map(|&v| v * scale).collect();
            let (_, recs) = bivariate_tail_dependence_matrix_impl(
                &scaled_flat,
                12,
                2,
                &[Some(5.0), Some(5.0)],
            )
            .unwrap();
            assert!(recs[0].5.is_none(), "unexpected refusal at scale {}", scale);
            let rho = recs[0].3.expect("rho must be Some");
            let lam = recs[0].2.expect("lambda_l must be Some");
            assert!(
                (rho - base_rho).abs() < 1.0e-12,
                "rho mismatch at scale {}: {} vs {}",
                scale,
                rho,
                base_rho
            );
            assert!(
                (lam - base_lam).abs() < 1.0e-12,
                "lambda mismatch at scale {}: {} vs {}",
                scale,
                lam,
                base_lam
            );
        }
    }

    #[test]
    fn test_xirr_extreme_scale_1e308_and_zero_net() {
        // Extreme scale: [-1e308, 1.5e308] over 1 year -> exact 0.5 (must NOT fabricate 0.1)
        let rate = compute_xirr_impl(&[-1.0e308, 1.5e308], &[0.0, 365.0])
            .unwrap()
            .expect("expected valid XIRR for [-1e308, 1.5e308]");
        assert!(
            (rate - 0.5).abs() < 1.0e-12,
            "expected 0.5, got {}",
            rate
        );

        // Zero-net offsetting same-day cash flows must be refused
        assert!(
            compute_xirr_impl(&[100.0, -100.0, 50.0, -50.0], &[0.0, 0.0, 365.0, 365.0])
                .unwrap()
                .is_none()
        );
        assert!(
            compute_xirr_impl(&[-1.0e12, 1.0e12, 1.0], &[0.0, 0.0, 365.0])
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn test_gbm_guards_negative_dt_non_finite_and_overflow() {
        // Negative dt rejected
        assert!(
            simulate_gbm_checkpoints_impl(0.08, 0.2, 100.0, -0.01, 2, &[0.0, 0.0], 1, &[0, 2])
                .is_err()
        );
        // Non-finite scalars rejected
        assert!(
            simulate_gbm_checkpoints_impl(f64::NAN, 0.2, 100.0, 0.01, 2, &[0.0, 0.0], 1, &[0, 2])
                .is_err()
        );
        assert!(simulate_gbm_checkpoints_impl(
            0.08,
            f64::INFINITY,
            100.0,
            0.01,
            2,
            &[0.0, 0.0],
            1,
            &[0, 2]
        )
        .is_err());
        assert!(simulate_gbm_checkpoints_impl(
            0.08,
            0.2,
            f64::NEG_INFINITY,
            0.01,
            2,
            &[0.0, 0.0],
            1,
            &[0, 2]
        )
        .is_err());
        assert!(simulate_gbm_checkpoints_impl(
            0.08,
            0.2,
            100.0,
            f64::NAN,
            2,
            &[0.0, 0.0],
            1,
            &[0, 2]
        )
        .is_err());
        // Checked usize multiplication overflow rejected
        assert!(
            simulate_gbm_checkpoints_impl(0.08, 0.2, 100.0, 0.01, 2, &[], usize::MAX, &[0])
                .is_err()
        );
        // Zero dt is valid and produces constant initial_value
        let (terms, cps) =
            simulate_gbm_checkpoints_impl(0.08, 0.2, 100.0, 0.0, 2, &[1.5, -0.5], 1, &[0, 1, 2])
                .unwrap();
        assert_eq!(terms, vec![100.0]);
        assert_eq!(cps, vec![vec![100.0, 100.0, 100.0]]);
    }

    #[test]
    fn test_xirr_tiny_scale_1e_neg100() {
        let rate = compute_xirr_impl(&[-1.0e-100, 1.5e-100], &[0.0, 365.0])
            .unwrap()
            .expect("expected valid XIRR for [-1e-100, 1.5e-100]");
        assert!((rate - 0.5).abs() < 1.0e-12, "expected 0.5, got {}", rate);
    }

    #[test]
    fn test_gbm_guards_sigma_initial_shocks_and_exp_overflow() {
        // Negative sigma rejected
        assert!(
            simulate_gbm_checkpoints_impl(0.08, -0.2, 100.0, 0.01, 2, &[0.0, 0.0], 1, &[0, 2])
                .is_err()
        );
        // Non-positive initial_value rejected
        assert!(
            simulate_gbm_checkpoints_impl(0.08, 0.2, 0.0, 0.01, 2, &[0.0, 0.0], 1, &[0, 2])
                .is_err()
        );
        assert!(
            simulate_gbm_checkpoints_impl(0.08, 0.2, -10.0, 0.01, 2, &[0.0, 0.0], 1, &[0, 2])
                .is_err()
        );
        // Non-finite shocks rejected (including when dt == 0.0)
        assert!(
            simulate_gbm_checkpoints_impl(0.08, 0.2, 100.0, 0.01, 2, &[0.0, f64::NAN], 1, &[0, 2])
                .is_err()
        );
        assert!(
            simulate_gbm_checkpoints_impl(
                0.08,
                0.2,
                100.0,
                0.0,
                2,
                &[f64::INFINITY, 0.0],
                1,
                &[0, 2]
            )
            .is_err()
        );
        // exp() / wealth overflow rejected
        assert!(
            simulate_gbm_checkpoints_impl(0.08, 0.2, 100.0, 1.0, 1, &[10_000.0], 1, &[1])
                .is_err()
        );
    }
}
