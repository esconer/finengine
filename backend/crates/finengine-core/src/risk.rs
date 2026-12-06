//! Heavy Analytics Engine quantitative risk kernels:
//! EWMA volatility, Historical VaR/CVaR, Cornish-Fisher VaR, Drawdown metrics,
//! Concentration (HHI / Effective N / Gini / Diversification), and Stress Testing.

use std::collections::HashMap;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

use crate::ln_gamma;
use crate::options::{norm_cdf, norm_pdf};

/// Inverse standard normal CDF Phi^{-1}(p) for p in (0, 1).
/// Uses Peter Acklam's rational approximation + 1 Halley refinement step (< 1e-15 error).
#[inline]
pub(crate) fn norm_ppf(p: f64) -> f64 {
    if !p.is_finite() || p <= 0.0 || p >= 1.0 {
        return f64::NAN;
    }

    const A: [f64; 6] = [
        -3.969683028665376e+01,
        2.209460984245205e+02,
        -2.759285104469687e+02,
        1.383577518672690e+02,
        -3.066479806614716e+01,
        2.506628277459239e+00,
    ];
    const B: [f64; 5] = [
        -5.447609879822406e+01,
        1.615858368580409e+02,
        -1.556989798598866e+02,
        6.680131188771972e+01,
        -1.328068155288572e+01,
    ];
    const C: [f64; 6] = [
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e+00,
        -2.549732539343734e+00,
        4.374664141464968e+00,
        2.938163982698783e+00,
    ];
    const D: [f64; 4] = [
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e+00,
        3.754408661907416e+00,
    ];

    const P_LOW: f64 = 0.02425;
    const P_HIGH: f64 = 1.0 - P_LOW;

    let mut x = if p < P_LOW {
        let q = (-2.0 * p.ln()).sqrt();
        (((((C[0] * q + C[1]) * q + C[2]) * q + C[3]) * q + C[4]) * q + C[5])
            / ((((D[0] * q + D[1]) * q + D[2]) * q + D[3]) * q + 1.0)
    } else if p <= P_HIGH {
        let q = p - 0.5;
        let r = q * q;
        (((((A[0] * r + A[1]) * r + A[2]) * r + A[3]) * r + A[4]) * r + A[5]) * q
            / (((((B[0] * r + B[1]) * r + B[2]) * r + B[3]) * r + B[4]) * r + 1.0)
    } else {
        let q = (-2.0 * (1.0 - p).ln()).sqrt();
        -(((((C[0] * q + C[1]) * q + C[2]) * q + C[3]) * q + C[4]) * q + C[5])
            / ((((D[0] * q + D[1]) * q + D[2]) * q + D[3]) * q + 1.0)
    };

    // Single Halley refinement step for full machine precision
    let err = norm_cdf(x) - p;
    let pdf = norm_pdf(x);
    if pdf > 0.0 && err.is_finite() {
        let u = err / pdf;
        x -= u / (1.0 + 0.5 * x * u);
    }
    x
}

// ---------------------------------------------------------------------------
// 1. EWMA Volatility Series (RiskMetrics single-pass recursion, NaN-safe)
// ---------------------------------------------------------------------------

pub(crate) fn ewma_volatility_series_impl(
    returns: &[f64],
    lambda_decay: f64,
) -> Result<Vec<f64>, String> {
    if !lambda_decay.is_finite() || lambda_decay <= 0.0 || lambda_decay >= 1.0 {
        return Err(format!(
            "lambda_decay must be finite and strictly in (0, 1), got {}",
            lambda_decay
        ));
    }
    if returns.is_empty() {
        return Ok(Vec::new());
    }

    let one_minus_lambda = 1.0 - lambda_decay;
    let mut out = Vec::with_capacity(returns.len());
    let mut variance: Option<f64> = None;

    for &r in returns {
        if r.is_finite() {
            let v = match variance {
                None => r * r,
                Some(prev) => lambda_decay * prev + one_minus_lambda * r * r,
            };
            variance = Some(v);
            out.push(v.max(0.0).sqrt());
        } else {
            match variance {
                None => out.push(f64::NAN),
                Some(prev) => out.push(prev.max(0.0).sqrt()),
            }
        }
    }

    Ok(out)
}

#[pyfunction]
pub fn ewma_volatility_series(returns: Vec<f64>, lambda_decay: f64) -> PyResult<Vec<f64>> {
    ewma_volatility_series_impl(&returns, lambda_decay).map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 2. Historical VaR / CVaR & Cornish-Fisher VaR
// ---------------------------------------------------------------------------

pub(crate) fn historical_var_cvar_impl(
    returns: &[f64],
    confidence: f64,
) -> Result<(f64, f64), String> {
    if !confidence.is_finite() || confidence <= 0.0 || confidence >= 1.0 {
        return Err(format!(
            "confidence must be finite and strictly in (0, 1), got {}",
            confidence
        ));
    }

    let mut clean: Vec<f64> = returns.iter().copied().filter(|v| v.is_finite()).collect();
    if clean.is_empty() {
        return Ok((0.0, 0.0));
    }
    clean.sort_by(|a, b| a.total_cmp(b));

    let n = clean.len();
    let alpha = 1.0 - confidence;
    let pos = alpha * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    let frac = pos - (lo as f64);
    let quantile = clean[lo] * (1.0 - frac) + clean[hi] * frac;

    let mut tail_sum = 0.0_f64;
    let mut tail_count = 0usize;
    for &r in &clean {
        if r <= quantile {
            tail_sum += r;
            tail_count += 1;
        } else {
            break;
        }
    }
    let cvar_ret = if tail_count > 0 {
        tail_sum / (tail_count as f64)
    } else {
        quantile
    };

    let var = (-quantile).max(0.0);
    let cvar = (-cvar_ret).max(0.0);
    Ok((var, cvar))
}

#[pyfunction]
pub fn historical_var_cvar(returns: Vec<f64>, confidence: f64) -> PyResult<(f64, f64)> {
    historical_var_cvar_impl(&returns, confidence).map_err(PyValueError::new_err)
}

pub(crate) fn cornish_fisher_var_impl(returns: &[f64], confidence: f64) -> Result<f64, String> {
    if !confidence.is_finite() || confidence <= 0.0 || confidence >= 1.0 {
        return Err(format!(
            "confidence must be finite and strictly in (0, 1), got {}",
            confidence
        ));
    }

    let clean: Vec<f64> = returns.iter().copied().filter(|v| v.is_finite()).collect();
    let n = clean.len();
    if n < 2 {
        return Ok(0.0);
    }

    let n_f = n as f64;
    let mean = clean.iter().sum::<f64>() / n_f;
    let mut m2 = 0.0_f64;
    let mut m3 = 0.0_f64;
    let mut m4 = 0.0_f64;
    for &r in &clean {
        let d = r - mean;
        let d2 = d * d;
        m2 += d2;
        m3 += d2 * d;
        m4 += d2 * d2;
    }

    let variance = m2 / (n_f - 1.0);
    if !variance.is_finite() || variance <= 0.0 {
        return Ok((-mean).max(0.0));
    }
    let std = variance.sqrt();
    // Population central moments for skewness and excess kurtosis (matching scipy.stats.skew / kurtosis bias=True)
    let pop_var = m2 / n_f;
    let pop_std = pop_var.sqrt();
    let skew = (m3 / n_f) / (pop_std * pop_std * pop_std);
    let excess_kurt = (m4 / n_f) / (pop_var * pop_var) - 3.0;

    let z = norm_ppf(1.0 - confidence);
    if !z.is_finite() {
        return Ok(0.0);
    }
    let z2 = z * z;
    let z3 = z2 * z;
    let z_cf = z
        + (z2 - 1.0) * skew / 6.0
        + (z3 - 3.0 * z) * excess_kurt / 24.0
        - (2.0 * z3 - 5.0 * z) * skew * skew / 36.0;

    let modified_var = -(mean + z_cf * std);
    if modified_var.is_finite() {
        Ok(modified_var.max(0.0))
    } else {
        Ok(0.0)
    }
}

#[pyfunction]
pub fn cornish_fisher_var(returns: Vec<f64>, confidence: f64) -> PyResult<f64> {
    cornish_fisher_var_impl(&returns, confidence).map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 3. Drawdown Metrics
// ---------------------------------------------------------------------------

pub type DrawdownTuple = (f64, usize, usize, usize, f64);

/// Compute `(max_drawdown, peak_idx, trough_idx, max_recovery_days, current_drawdown)`.
/// Drawdowns are positive fractions in `[0.0, 1.0]`. Non-finite returns are treated as 0.0.
pub(crate) fn drawdown_metrics_impl(returns: &[f64]) -> DrawdownTuple {
    if returns.is_empty() {
        return (0.0, 0, 0, 0, 0.0);
    }

    let mut equity = 1.0_f64;
    let mut running_peak = 1.0_f64;
    let mut running_peak_idx: usize = 0;

    let mut max_dd = 0.0_f64;
    let mut best_peak_idx: usize = 0;
    let mut best_trough_idx: usize = 0;
    let mut max_recovery_days: usize = 0;

    let mut in_drawdown = false;
    let mut dd_start_idx: usize = 0;

    for (i, &raw_r) in returns.iter().enumerate() {
        let r = if raw_r.is_finite() {
            raw_r.max(-1.0)
        } else {
            0.0
        };
        let next_equity = equity * (1.0 + r);
        if next_equity.is_finite() {
            equity = next_equity;
        }

        if equity >= running_peak {
            if in_drawdown {
                let rec_days = i.saturating_sub(dd_start_idx);
                if rec_days > max_recovery_days {
                    max_recovery_days = rec_days;
                }
                in_drawdown = false;
            }
            running_peak = equity;
            running_peak_idx = i;
        } else {
            if !in_drawdown {
                in_drawdown = true;
                dd_start_idx = running_peak_idx;
            }
            let dd = if running_peak > 0.0 && running_peak.is_finite() && equity.is_finite() {
                ((running_peak - equity) / running_peak).clamp(0.0, 1.0)
            } else {
                0.0
            };
            if dd > max_dd {
                max_dd = dd;
                best_peak_idx = running_peak_idx;
                best_trough_idx = i;
            }
        }
    }

    let current_dd =
        if running_peak > 0.0 && running_peak.is_finite() && equity.is_finite() && equity < running_peak {
            ((running_peak - equity) / running_peak).clamp(0.0, 1.0)
        } else {
            0.0
        };

    (
        max_dd,
        best_peak_idx,
        best_trough_idx,
        max_recovery_days,
        current_dd,
    )
}

#[pyfunction]
pub fn drawdown_metrics(returns: Vec<f64>) -> DrawdownTuple {
    drawdown_metrics_impl(&returns)
}

// ---------------------------------------------------------------------------
// 4. Concentration (HHI, Effective N, Gini, Diversification Score)
// ---------------------------------------------------------------------------

/// Compute `(hhi, effective_n, gini, diversification_score)` from portfolio weights.
/// Non-finite or non-positive weights are ignored; remaining weights are normalized to sum to 1.
/// - `hhi`: sum(w_i^2) in `(0, 1]`
/// - `effective_n`: `1 / hhi`
/// - `gini`: Gini inequality coefficient in `[0, 1]`
/// - `diversification_score`: `(1 - hhi) * 100.0` in `[0, 100]`
pub(crate) fn concentration_hhi_gini_impl(weights: &[f64]) -> (f64, f64, f64, f64) {
    let mut pos: Vec<f64> = weights
        .iter()
        .copied()
        .filter(|w| w.is_finite() && *w > 0.0)
        .collect();
    if pos.is_empty() {
        return (0.0, 0.0, 0.0, 0.0);
    }

    let total: f64 = pos.iter().sum();
    if !total.is_finite() || total <= 0.0 {
        return (0.0, 0.0, 0.0, 0.0);
    }

    for w in &mut pos {
        *w /= total;
    }

    let hhi: f64 = pos.iter().map(|w| w * w).sum();
    let effective_n = if hhi > 0.0 { 1.0 / hhi } else { 0.0 };

    pos.sort_by(|a, b| a.total_cmp(b));
    let n_f = pos.len() as f64;
    let weighted_rank_sum: f64 = pos
        .iter()
        .enumerate()
        .map(|(idx, &w)| ((idx + 1) as f64) * w)
        .sum();
    let gini = ((2.0 * weighted_rank_sum / n_f) - (n_f + 1.0) / n_f).clamp(0.0, 1.0);
    let diversification_score = ((1.0 - hhi) * 100.0).clamp(0.0, 100.0);

    (hhi, effective_n, gini, diversification_score)
}

#[pyfunction]
pub fn concentration_hhi_gini(weights: Vec<f64>) -> (f64, f64, f64, f64) {
    concentration_hhi_gini_impl(&weights)
}

// ---------------------------------------------------------------------------
// 5. Stress Test Portfolio
// ---------------------------------------------------------------------------

/// Compute `(weighted_impact, position_impacts)` for a multi-position shock scenario.
/// `position_impacts[i] = market_shock * sector_multipliers[i] * vol_adjustments[i]`
/// `weighted_impact = sum(weights[i] * position_impacts[i])`
pub(crate) fn stress_test_portfolio_impl(
    weights: &[f64],
    market_shock: f64,
    sector_multipliers: &[f64],
    vol_adjustments: &[f64],
) -> Result<(f64, Vec<f64>), String> {
    if !market_shock.is_finite() {
        return Err(format!("market_shock must be finite, got {}", market_shock));
    }
    let n = weights.len();
    if sector_multipliers.len() != n || vol_adjustments.len() != n {
        return Err(format!(
            "weights ({}), sector_multipliers ({}), and vol_adjustments ({}) must have identical length",
            n,
            sector_multipliers.len(),
            vol_adjustments.len()
        ));
    }

    let mut position_impacts = Vec::with_capacity(n);
    let mut weighted_impact = 0.0_f64;

    for i in 0..n {
        let w = weights[i];
        let sm = sector_multipliers[i];
        let va = vol_adjustments[i];
        if !w.is_finite() || !sm.is_finite() || !va.is_finite() {
            return Err(format!(
                "non-finite input at position {}: weight={}, sector_mult={}, vol_adj={}",
                i, w, sm, va
            ));
        }
        let impact = market_shock * sm * va;
        position_impacts.push(impact);
        weighted_impact += w * impact;
    }

    Ok((weighted_impact, position_impacts))
}

#[pyfunction]
pub fn stress_test_portfolio(
    weights: Vec<f64>,
    market_shock: f64,
    sector_multipliers: Vec<f64>,
    vol_adjustments: Vec<f64>,
) -> PyResult<(f64, Vec<f64>)> {
    stress_test_portfolio_impl(&weights, market_shock, &sector_multipliers, &vol_adjustments)
        .map_err(PyValueError::new_err)
}


// ---------------------------------------------------------------------------
// 6. Rayon-Parallel Batch Moving-Block Bootstrap Risk Kernel
// ---------------------------------------------------------------------------

/// Per-metric bootstrap summary: `(point, se, ci_low, ci_high, finite_count)`.
pub type BootstrapMetricStats = (f64, f64, f64, f64, usize);

#[derive(Clone, Copy)]
struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    #[inline]
    fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    #[inline]
    fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }
}

#[derive(Clone, Copy)]
struct Xoshiro256PlusPlus {
    s: [u64; 4],
}

impl Xoshiro256PlusPlus {
    #[inline]
    fn from_seed(seed: u64, stream_idx: u64) -> Self {
        let mixed = seed.wrapping_add(stream_idx.wrapping_mul(0x9E37_79B9_7F4A_7C15));
        let mut sm = SplitMix64::new(mixed);
        Self {
            s: [sm.next_u64(), sm.next_u64(), sm.next_u64(), sm.next_u64()],
        }
    }

    #[inline]
    fn next_u64(&mut self) -> u64 {
        let result = self.s[0]
            .wrapping_add(self.s[3])
            .rotate_left(23)
            .wrapping_add(self.s[0]);
        let t = self.s[1] << 17;
        self.s[2] ^= self.s[0];
        self.s[3] ^= self.s[1];
        self.s[1] ^= self.s[2];
        self.s[0] ^= self.s[3];
        self.s[2] ^= t;
        self.s[3] = self.s[3].rotate_left(45);
        result
    }
}

#[inline]
fn linear_percentile_sorted(sorted: &[f64], p: f64) -> f64 {
    let n = sorted.len();
    if n == 0 {
        return f64::NAN;
    }
    if n == 1 {
        return sorted[0];
    }
    let pos = p.clamp(0.0, 1.0) * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    let frac = pos - (lo as f64);
    sorted[lo] * (1.0 - frac) + sorted[hi] * frac
}

const BOOTSTRAP_METRIC_NAMES: [&str; 8] = [
    "annual_return",
    "annual_volatility",
    "sharpe_ratio",
    "sortino_ratio",
    "hit_ratio",
    "var_95",
    "cvar_95",
    "max_drawdown",
];

/// Evaluate all 8 `engine_risk_statistics` formulas on a finite return slice.
/// Order: [annual_return, annual_volatility, sharpe_ratio, sortino_ratio,
///         hit_ratio, var_95, cvar_95, max_drawdown].
fn eval_risk_metrics_single(
    sample: &[f64],
    risk_free_rate: f64,
    sort_buf: &mut Vec<f64>,
) -> [f64; 8] {
    let n = sample.len();
    if n == 0 {
        return [f64::NAN; 8];
    }
    const PERIODS: f64 = 252.0;
    let root_periods = PERIODS.sqrt();
    let daily_rf = risk_free_rate / PERIODS;
    let n_f = n as f64;

    let mut sum = 0.0_f64;
    let mut min_r = f64::INFINITY;
    let mut max_r = f64::NEG_INFINITY;
    let mut pos_count = 0usize;
    let mut downside_sq_sum = 0.0_f64;
    let mut wealth = 1.0_f64;
    let mut running_peak = 1.0_f64;
    let mut min_dd = 0.0_f64;
    let mut dd_valid = true;

    for &r in sample {
        if r < min_r {
            min_r = r;
        }
        if r > max_r {
            max_r = r;
        }
        sum += r;
        if r > 0.0 {
            pos_count += 1;
        }
        let sf = (r - daily_rf).min(0.0);
        downside_sq_sum += sf * sf;

        if dd_valid {
            wealth *= 1.0 + r;
            if !wealth.is_finite() {
                dd_valid = false;
                min_dd = f64::NAN;
            } else {
                if wealth > running_peak {
                    running_peak = wealth;
                }
                if running_peak > 0.0 {
                    let dd = (wealth - running_peak) / running_peak;
                    if dd < min_dd {
                        min_dd = dd;
                    }
                }
            }
        }
    }

    let mean = sum / n_f;
    let ann_ret = mean * PERIODS;

    let ann_vol = if n >= 2 {
        if !(max_r > min_r) {
            0.0
        } else {
            let mut ss = 0.0_f64;
            for &r in sample {
                let d = r - mean;
                ss += d * d;
            }
            let var = (ss / (n_f - 1.0)).max(0.0);
            var.sqrt() * root_periods
        }
    } else {
        f64::NAN
    };

    let sharpe = if ann_vol.is_finite() && ann_vol > 0.0 {
        let v = (ann_ret - risk_free_rate) / ann_vol;
        if v.is_finite() { v } else { f64::NAN }
    } else {
        f64::NAN
    };

    let downside = (downside_sq_sum / n_f).sqrt() * root_periods;
    let sortino = if downside.is_finite() && downside > 0.0 {
        let v = (ann_ret - risk_free_rate) / downside;
        if v.is_finite() { v } else { f64::NAN }
    } else {
        f64::NAN
    };

    let hit_ratio = (pos_count as f64) / n_f;

    sort_buf.clear();
    sort_buf.extend_from_slice(sample);
    sort_buf.sort_by(|a, b| a.total_cmp(b));
    let var_95 = linear_percentile_sorted(sort_buf, 0.05);

    let mut tail_sum = 0.0_f64;
    let mut tail_count = 0usize;
    for &r in sort_buf.iter() {
        if r <= var_95 {
            tail_sum += r;
            tail_count += 1;
        } else {
            break;
        }
    }
    let cvar_95 = if tail_count > 0 {
        tail_sum / (tail_count as f64)
    } else {
        f64::NAN
    };

    [
        ann_ret, ann_vol, sharpe, sortino, hit_ratio, var_95, cvar_95, min_dd,
    ]
}

fn summarize_bootstrap_draws(point: f64, draws: &[f64]) -> BootstrapMetricStats {
    let mut finite: Vec<f64> = draws.iter().copied().filter(|v| v.is_finite()).collect();
    let finite_count = finite.len();
    let se = if finite_count > 1 {
        let n_f = finite_count as f64;
        let mean = finite.iter().sum::<f64>() / n_f;
        let ss: f64 = finite.iter().map(|&v| (v - mean) * (v - mean)).sum();
        let s = (ss / (n_f - 1.0)).max(0.0).sqrt();
        if s.is_finite() { s } else { f64::NAN }
    } else {
        f64::NAN
    };
    let (ci_low, ci_high) = if finite_count >= 30 {
        finite.sort_by(|a, b| a.total_cmp(b));
        (
            linear_percentile_sorted(&finite, 0.025),
            linear_percentile_sorted(&finite, 0.975),
        )
    } else {
        (f64::NAN, f64::NAN)
    };
    (point, se, ci_low, ci_high, finite_count)
}

/// Rayon-parallel moving-block bootstrap across K return series.
///
/// - `block_size == 0` selects the Politis & White (2004) rule `max(1, round(n^(1/3)))` per series.
/// - Deterministic SplitMix64 + Xoshiro256++ per-series seeding (`seed`, `series_index`).
/// - Returns per-series map of metric name -> `(point, se, ci_low, ci_high, finite_count)`.
pub(crate) fn batch_block_bootstrap_risk_impl(
    series_list: &[Vec<f64>],
    block_size: usize,
    n_resamples: usize,
    risk_free_rate: f64,
    seed: u64,
) -> Result<Vec<HashMap<String, BootstrapMetricStats>>, String> {
    if !risk_free_rate.is_finite() {
        return Err(format!(
            "risk_free_rate must be finite, got {}",
            risk_free_rate
        ));
    }
    if series_list.is_empty() {
        return Ok(Vec::new());
    }

    let results: Vec<HashMap<String, BootstrapMetricStats>> = series_list
        .par_iter()
        .enumerate()
        .map(|(s_idx, raw_series)| {
            let clean: Vec<f64> = raw_series
                .iter()
                .copied()
                .filter(|v| v.is_finite())
                .collect();
            let n = clean.len();
            let mut sort_buf = Vec::with_capacity(n);
            let point_vals = eval_risk_metrics_single(&clean, risk_free_rate, &mut sort_buf);

            if n < 2 || n_resamples == 0 {
                let mut map = HashMap::with_capacity(8);
                for (m, &name) in BOOTSTRAP_METRIC_NAMES.iter().enumerate() {
                    map.insert(
                        name.to_string(),
                        (point_vals[m], f64::NAN, f64::NAN, f64::NAN, 0),
                    );
                }
                return map;
            }

            let eff_block = if block_size == 0 {
                let auto_b = ((n as f64).powf(1.0 / 3.0).round() as usize).max(1);
                auto_b.min(n)
            } else {
                block_size.clamp(1, n)
            };
            let starts_count = (n + eff_block - 1) / eff_block;

            let mut rng = Xoshiro256PlusPlus::from_seed(seed, s_idx as u64);
            let mut draw_buf = vec![0.0_f64; n];
            let mut metric_draws: [Vec<f64>; 8] = std::array::from_fn(|_| Vec::with_capacity(n_resamples));

            for _ in 0..n_resamples {
                let mut pos = 0usize;
                for _ in 0..starts_count {
                    let start = (rng.next_u64() % (n as u64)) as usize;
                    for off in 0..eff_block {
                        if pos >= n {
                            break;
                        }
                        draw_buf[pos] = clean[(start + off) % n];
                        pos += 1;
                    }
                }
                let vals = eval_risk_metrics_single(&draw_buf, risk_free_rate, &mut sort_buf);
                for m in 0..8 {
                    metric_draws[m].push(vals[m]);
                }
            }

            let mut map = HashMap::with_capacity(8);
            for (m, &name) in BOOTSTRAP_METRIC_NAMES.iter().enumerate() {
                map.insert(
                    name.to_string(),
                    summarize_bootstrap_draws(point_vals[m], &metric_draws[m]),
                );
            }
            map
        })
        .collect();

    Ok(results)
}

#[pyfunction]
pub fn batch_block_bootstrap_risk(
    py: Python<'_>,
    series_list: Vec<Vec<f64>>,
    block_size: usize,
    n_resamples: usize,
    risk_free_rate: f64,
    seed: u64,
) -> PyResult<Vec<HashMap<String, BootstrapMetricStats>>> {
    py.allow_threads(|| {
        batch_block_bootstrap_risk_impl(
            &series_list,
            block_size,
            n_resamples,
            risk_free_rate,
            seed,
        )
    })
    .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 7. Rayon-Parallel Batch Student-t Marginal MLE (Profile Likelihood + Brent)
// ---------------------------------------------------------------------------

const STUDENT_T_DF_MIN: f64 = 2.05;
const STUDENT_T_DF_MAX: f64 = 200.0;
const STUDENT_T_MIN_OBS: usize = 10;

/// Profile log-likelihood max_{mu, sigma} ell(nu, mu, sigma | z) via PX-EM.
fn student_t_profile_ll(z: &[f64], nu: f64) -> f64 {
    let n = z.len();
    let n_f = n as f64;
    let mut mu = 0.0_f64;
    let mut var = ((nu - 2.0) / nu).clamp(0.1, 1.0);

    for _ in 0..50 {
        let inv_var = 1.0 / var;
        let mut sum_w = 0.0_f64;
        let mut sum_wx = 0.0_f64;
        for &x in z {
            let d = x - mu;
            let w = (nu + 1.0) / (nu + d * d * inv_var);
            sum_w += w;
            sum_wx += w * x;
        }
        if !sum_w.is_finite() || sum_w <= 0.0 {
            return f64::NEG_INFINITY;
        }
        let mu_new = sum_wx / sum_w;

        let mut sum_wd2 = 0.0_f64;
        for &x in z {
            let d_old = x - mu;
            let w = (nu + 1.0) / (nu + d_old * d_old * inv_var);
            let d_new = x - mu_new;
            sum_wd2 += w * d_new * d_new;
        }
        // PX-EM update: shares exact stationary point with standard EM (sum_w == n)
        let var_new = (sum_wd2 / sum_w).max(1.0e-12);
        if !mu_new.is_finite() || !var_new.is_finite() {
            return f64::NEG_INFINITY;
        }
        let dm = (mu_new - mu).abs();
        let dv = (var_new - var).abs() / var.max(1.0e-12);
        mu = mu_new;
        var = var_new;
        if dm < 1.0e-10 && dv < 1.0e-10 {
            break;
        }
    }

    let c = ln_gamma(0.5 * (nu + 1.0))
        - ln_gamma(0.5 * nu)
        - 0.5 * (nu * std::f64::consts::PI).ln()
        - 0.5 * var.ln();
    let inv_nu_var = 1.0 / (nu * var);
    let mut sum_log = 0.0_f64;
    for &x in z {
        let d = x - mu;
        sum_log += (1.0 + d * d * inv_nu_var).ln();
    }
    let ll = n_f * c - 0.5 * (nu + 1.0) * sum_log;
    if ll.is_finite() {
        ll
    } else {
        f64::NEG_INFINITY
    }
}

/// Brent's 1D minimization on `[ax, bx]` returning `(x_min, f_min)`.
fn brent_minimize<F: Fn(f64) -> f64>(ax: f64, bx: f64, f: F, tol: f64, max_iter: usize) -> (f64, f64) {
    const CGOLD: f64 = 0.3819660112501051;
    const ZEPS: f64 = 1.0e-11;

    let mut a = ax.min(bx);
    let mut b = ax.max(bx);
    let mut x = a + CGOLD * (b - a);
    let mut w = x;
    let mut v = x;
    let mut fx = f(x);
    let mut fw = fx;
    let mut fv = fx;
    let mut d = 0.0_f64;
    let mut e = 0.0_f64;

    for _ in 0..max_iter {
        let xm = 0.5 * (a + b);
        let tol1 = tol * x.abs() + ZEPS;
        let tol2 = 2.0 * tol1;
        if (x - xm).abs() <= (tol2 - 0.5 * (b - a)) {
            break;
        }

        let mut use_golden = true;
        if e.abs() > tol1 {
            let r = (x - w) * (fx - fv);
            let mut q = (x - v) * (fx - fw);
            let mut p = (x - v) * q - (x - w) * r;
            q = 2.0 * (q - r);
            if q > 0.0 {
                p = -p;
            }
            q = q.abs();
            let etemp = e;
            e = d;
            if p.abs() < (0.5 * q * etemp).abs() && p > q * (a - x) && p < q * (b - x) {
                d = p / q;
                let u = x + d;
                if (u - a) < tol2 || (b - u) < tol2 {
                    d = if xm - x >= 0.0 { tol1 } else { -tol1 };
                }
                use_golden = false;
            }
        }

        if use_golden {
            e = if x >= xm { a - x } else { b - x };
            d = CGOLD * e;
        }

        let u = if d.abs() >= tol1 {
            x + d
        } else if d >= 0.0 {
            x + tol1
        } else {
            x - tol1
        };
        let fu = f(u);

        if fu <= fx {
            if u >= x {
                a = x;
            } else {
                b = x;
            }
            v = w;
            fv = fw;
            w = x;
            fw = fx;
            x = u;
            fx = fu;
        } else {
            if u < x {
                a = u;
            } else {
                b = u;
            }
            if fu <= fw || w == x {
                v = w;
                fv = fw;
                w = u;
                fw = fu;
            } else if fu <= fv || v == x || v == w {
                v = u;
                fv = fu;
            }
        }
    }

    (x, fx)
}

fn fit_single_student_t_df(series: &[f64]) -> Option<f64> {
    let n = series.len();
    if n < STUDENT_T_MIN_OBS {
        return None;
    }

    let mut min_v = f64::INFINITY;
    let mut max_v = f64::NEG_INFINITY;
    let mut sum = 0.0_f64;
    for &v in series {
        if !v.is_finite() {
            return None;
        }
        if v < min_v {
            min_v = v;
        }
        if v > max_v {
            max_v = v;
        }
        sum += v;
    }
    if !(max_v > min_v) {
        return None;
    }

    let n_f = n as f64;
    let mean = sum / n_f;
    let mut ss = 0.0_f64;
    for &v in series {
        let d = v - mean;
        ss += d * d;
    }
    let std = (ss / (n_f - 1.0)).sqrt();
    if !std.is_finite() || std <= 0.0 {
        return None;
    }

    let mut z = Vec::with_capacity(n);
    for &v in series {
        let zv = (v - mean) / std;
        if !zv.is_finite() {
            return None;
        }
        z.push(zv);
    }

    let u_min = STUDENT_T_DF_MIN.ln();
    let u_max = STUDENT_T_DF_MAX.ln();
    const GRID_N: usize = 17;
    let mut grid_u = [0.0_f64; GRID_N];
    let mut grid_ll = [f64::NEG_INFINITY; GRID_N];
    let mut best_k = 0usize;
    let mut best_ll = f64::NEG_INFINITY;

    for k in 0..GRID_N {
        let u = u_min + (u_max - u_min) * (k as f64) / ((GRID_N - 1) as f64);
        let ll = student_t_profile_ll(&z, u.exp());
        grid_u[k] = u;
        grid_ll[k] = ll;
        if ll > best_ll {
            best_ll = ll;
            best_k = k;
        }
    }

    if !best_ll.is_finite() {
        return None;
    }

    let a = if best_k == 0 { u_min } else { grid_u[best_k - 1] };
    let b = if best_k == GRID_N - 1 {
        u_max
    } else {
        grid_u[best_k + 1]
    };

    let (u_opt, neg_ll_opt) = brent_minimize(a, b, |u| -student_t_profile_ll(&z, u.exp()), 1.0e-6, 40);
    let mut final_u = grid_u[best_k];
    let mut final_ll = best_ll;

    let ll_opt = -neg_ll_opt;
    if ll_opt.is_finite() && ll_opt > final_ll {
        final_u = u_opt;
        final_ll = ll_opt;
    }
    if grid_ll[0] > final_ll {
        final_u = u_min;
        final_ll = grid_ll[0];
    }
    if grid_ll[GRID_N - 1] > final_ll {
        final_u = u_max;
    }

    let df = final_u.exp().clamp(STUDENT_T_DF_MIN, STUDENT_T_DF_MAX);
    if df.is_finite() {
        Some(df)
    } else {
        None
    }
}

/// Rayon-parallel batch Student-t marginal degrees-of-freedom MLE in `[2.05, 200.0]`.
/// Returns `None` for constant, non-finite, or short (`< 10`) series.
pub(crate) fn fit_student_t_df_batch_impl(series_list: &[Vec<f64>]) -> Vec<Option<f64>> {
    series_list
        .par_iter()
        .map(|s| fit_single_student_t_df(s))
        .collect()
}

#[pyfunction]
pub fn fit_student_t_df_batch(
    py: Python<'_>,
    series_list: Vec<Vec<f64>>,
) -> PyResult<Vec<Option<f64>>> {
    Ok(py.allow_threads(|| fit_student_t_df_batch_impl(&series_list)))
}

// ---------------------------------------------------------------------------
// 8. Rayon-Parallel O(T log T) Knight Kendall-tau_b Copula Correlation Matrix
// ---------------------------------------------------------------------------

/// Merge-sort `arr` in ascending order using `buf` as scratch space, returning
/// the exact count of strict inversions (`a < b` with `arr[a] > arr[b]`).
fn merge_sort_count_inversions(arr: &mut [f64], buf: &mut [f64]) -> u128 {
    let n = arr.len();
    if n <= 1 {
        return 0;
    }
    let mid = n / 2;
    let left_inv = merge_sort_count_inversions(&mut arr[..mid], &mut buf[..mid]);
    let right_inv = merge_sort_count_inversions(&mut arr[mid..], &mut buf[mid..]);
    let mut inv = left_inv + right_inv;

    let mut i = 0usize;
    let mut j = mid;
    let mut k = 0usize;
    while i < mid && j < n {
        if arr[i] <= arr[j] {
            buf[k] = arr[i];
            i += 1;
        } else {
            buf[k] = arr[j];
            j += 1;
            inv += (mid - i) as u128;
        }
        k += 1;
    }
    while i < mid {
        buf[k] = arr[i];
        i += 1;
        k += 1;
    }
    while j < n {
        buf[k] = arr[j];
        j += 1;
        k += 1;
    }
    arr.copy_from_slice(&buf[..n]);
    inv
}

/// Exact O(T log T) Knight (1966) Kendall's tau_b on paired finite slices `pairs`.
/// Returns `f64::NAN` if `pairs.len() < 2` or either leg is constant.
fn kendall_tau_b_pairs(pairs: &mut [(f64, f64)]) -> f64 {
    let n = pairs.len();
    if n < 2 {
        return f64::NAN;
    }

    // 0. Canonicalize -0.0 -> +0.0 so f64::total_cmp ordering agrees with IEEE ==
    //    (preventing signed-zero splits inside x-tie or joint (x, y)-tie groups).
    for (x, y) in pairs.iter_mut() {
        if *x == 0.0 {
            *x = 0.0;
        }
        if *y == 0.0 {
            *y = 0.0;
        }
    }

    // 1. Sort lexicographically by (x, y) so equal-x groups are contiguous and
    //    ordered ascending by y (guaranteeing 0 inversions within any x-tie group).
    pairs.sort_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)));

    let n_u128 = n as u128;
    let n0: u128 = n_u128 * (n_u128 - 1) / 2;

    // 2. Single linear scan for x-ties (n1) and joint (x, y)-ties (n3).
    let mut n1: u128 = 0;
    let mut n3: u128 = 0;
    let mut i = 0usize;
    while i < n {
        let x_val = pairs[i].0;
        let x_start = i;
        while i < n && pairs[i].0 == x_val {
            let y_val = pairs[i].1;
            let xy_start = i;
            while i < n && pairs[i].0 == x_val && pairs[i].1 == y_val {
                i += 1;
            }
            let xy_run = (i - xy_start) as u128;
            if xy_run > 1 {
                n3 += xy_run * (xy_run - 1) / 2;
            }
        }
        let x_run = (i - x_start) as u128;
        if x_run > 1 {
            n1 += x_run * (x_run - 1) / 2;
        }
    }

    if n1 == n0 {
        return f64::NAN;
    }

    // 3. Extract y in (x, y)-sorted order and count exact discordant pairs via merge sort.
    let mut y_vals: Vec<f64> = pairs.iter().map(|p| p.1).collect();
    let mut buf = vec![0.0_f64; n];
    let swaps = merge_sort_count_inversions(&mut y_vals, &mut buf);

    // 4. y_vals is now sorted ascending; scan once for y-ties (n2).
    let mut n2: u128 = 0;
    let mut k = 0usize;
    while k < n {
        let y_val = y_vals[k];
        let y_start = k;
        while k < n && y_vals[k] == y_val {
            k += 1;
        }
        let y_run = (k - y_start) as u128;
        if y_run > 1 {
            n2 += y_run * (y_run - 1) / 2;
        }
    }

    if n2 == n0 {
        return f64::NAN;
    }

    let num: i128 = (n0 as i128) - (n1 as i128) - (n2 as i128) + (n3 as i128) - 2 * (swaps as i128);
    let denom = ((n0 - n1) as f64).sqrt() * ((n0 - n2) as f64).sqrt();
    if !denom.is_finite() || denom <= 0.0 {
        return f64::NAN;
    }
    ((num as f64) / denom).clamp(-1.0, 1.0)
}

/// Compute the symmetric `N x N` Student-t copula correlation matrix
/// `rho_t = sin((pi / 2) * tau_b)` clamped to `[-1, 1]` across all `N*(N-1)/2` pairs
/// in parallel using `rayon` and Knight's O(T log T) algorithm.
///
/// - `matrix`: row-major `(T rows x N cols)` observations.
/// - Non-finite entries are filtered pairwise-complete per `(i, j)` pair.
/// - Constant columns or pairs with `< 2` finite overlapping observations produce `NaN`.
pub(crate) fn kendall_tau_corr_matrix_impl(matrix: &[Vec<f64>]) -> Result<Vec<Vec<f64>>, String> {
    if matrix.is_empty() {
        return Ok(Vec::new());
    }
    let n_cols = matrix[0].len();
    for (r_idx, row) in matrix.iter().enumerate() {
        if row.len() != n_cols {
            return Err(format!(
                "ragged matrix: row {} has length {}, expected {}",
                r_idx,
                row.len(),
                n_cols
            ));
        }
    }
    if n_cols == 0 {
        return Ok(Vec::new());
    }

    let n_rows = matrix.len();
    let mut out = vec![vec![f64::NAN; n_cols]; n_cols];

    // Diagonal: 1.0 iff column has >= 2 finite observations and non-zero dispersion.
    for c in 0..n_cols {
        let mut count = 0usize;
        let mut min_v = f64::INFINITY;
        let mut max_v = f64::NEG_INFINITY;
        for row in matrix {
            let v = row[c];
            if v.is_finite() {
                count += 1;
                if v < min_v {
                    min_v = v;
                }
                if v > max_v {
                    max_v = v;
                }
            }
        }
        if count >= 2 && max_v > min_v {
            out[c][c] = 1.0;
        }
    }

    if n_cols == 1 || n_rows < 2 {
        return Ok(out);
    }

    let n_pairs = n_cols * (n_cols - 1) / 2;
    let mut pair_indices = Vec::with_capacity(n_pairs);
    for i in 0..n_cols {
        for j in (i + 1)..n_cols {
            pair_indices.push((i, j));
        }
    }

    let pair_rhos: Vec<(usize, usize, f64)> = pair_indices
        .par_iter()
        .map(|&(i, j)| {
            let mut pairs = Vec::with_capacity(n_rows);
            for row in matrix {
                let x = row[i];
                let y = row[j];
                if x.is_finite() && y.is_finite() {
                    pairs.push((x, y));
                }
            }
            let tau = kendall_tau_b_pairs(&mut pairs);
            let rho = if tau.is_finite() {
                (std::f64::consts::FRAC_PI_2 * tau).sin().clamp(-1.0, 1.0)
            } else {
                f64::NAN
            };
            (i, j, rho)
        })
        .collect();

    for (i, j, rho) in pair_rhos {
        out[i][j] = rho;
        out[j][i] = rho;
    }

    Ok(out)
}

#[pyfunction]
pub fn kendall_tau_corr_matrix(
    py: Python<'_>,
    matrix: Vec<Vec<f64>>,
) -> PyResult<Vec<Vec<f64>>> {
    py.allow_threads(|| kendall_tau_corr_matrix_impl(&matrix))
        .map_err(PyValueError::new_err)
}


// ---------------------------------------------------------------------------
// 9. Generalized Pareto Distribution (GPD) MLE via Grimshaw (1993) 1D Profile
// ---------------------------------------------------------------------------

/// Evaluate Grimshaw's 1D profile-likelihood equation on normalized exceedances `y`
/// (`y_i = x_i / x_max` in `[0, 1]` with `max(y) == 1.0`).
///
/// Convention matches `scipy.stats.genpareto` with `floc=0`:
///   `f(x; xi, beta) = (1 / beta) * (1 + xi * x / beta)^(-1 - 1/xi)`
///   where `theta = xi / beta_y > -1`.
///
/// Returns `Some((H(theta), xi, beta_y, ll_y))` where `H(theta) = 0` is Grimshaw's
/// stationary condition and `ll_y = -n * (1 + ln(beta_y) + xi)` is the profile
/// log-likelihood (up to the constant `-n * ln(x_max)`).
#[inline]
fn gpd_grimshaw_eval(
    y: &[f64],
    theta: f64,
    mean_y: f64,
    m2_y: f64,
    m3_y: f64,
) -> Option<(f64, f64, f64, f64)> {
    if !theta.is_finite() || 1.0 + theta <= 0.0 {
        return None;
    }
    let n_f = y.len() as f64;
    let mut sum_inv = 0.0_f64;
    let mut sum_log = 0.0_f64;
    for &yi in y {
        let ty = theta * yi;
        let denom = 1.0 + ty;
        if !denom.is_finite() || denom <= 0.0 {
            return None;
        }
        sum_inv += 1.0 / denom;
        sum_log += ty.ln_1p();
    }
    let h1 = sum_inv / n_f;
    let g = sum_log / n_f;
    if !h1.is_finite() || !g.is_finite() {
        return None;
    }
    let h_val = h1 * (1.0 + g) - 1.0;
    let (xi, beta_y) = if theta.abs() < 1.0e-8 {
        let t2 = theta * theta;
        let xi_t = theta * mean_y - 0.5 * t2 * m2_y + (1.0 / 3.0) * t2 * theta * m3_y;
        let beta_t = mean_y - 0.5 * theta * m2_y + (1.0 / 3.0) * t2 * m3_y;
        (xi_t, beta_t)
    } else {
        (g, g / theta)
    };
    if !xi.is_finite() || !beta_y.is_finite() || beta_y <= 0.0 {
        return None;
    }
    let ll_y = -n_f * (1.0 + beta_y.ln() + xi);
    if !ll_y.is_finite() {
        return None;
    }
    Some((h_val, xi, beta_y, ll_y))
}

/// Brent's 1D root finder on `[a, b]` where `fa * fb <= 0`.
fn brent_root<F: Fn(f64) -> Option<f64>>(
    mut a: f64,
    mut b: f64,
    mut fa: f64,
    mut fb: f64,
    f: F,
    tol: f64,
    max_iter: usize,
) -> Option<f64> {
    if fa == 0.0 {
        return Some(a);
    }
    if fb == 0.0 {
        return Some(b);
    }
    if (fa > 0.0 && fb > 0.0) || (fa < 0.0 && fb < 0.0) {
        return None;
    }

    let mut c = a;
    let mut fc = fa;
    let mut d = b - a;
    let mut e = d;

    for _ in 0..max_iter {
        if (fb > 0.0 && fc > 0.0) || (fb < 0.0 && fc < 0.0) {
            c = a;
            fc = fa;
            d = b - a;
            e = d;
        }
        if fc.abs() < fb.abs() {
            a = b;
            b = c;
            c = a;
            fa = fb;
            fb = fc;
            fc = fa;
        }

        let tol1 = 2.0 * f64::EPSILON * b.abs() + 0.5 * tol;
        let xm = 0.5 * (c - b);
        if xm.abs() <= tol1 || fb == 0.0 {
            return Some(b);
        }

        if e.abs() >= tol1 && fa.abs() > fb.abs() {
            let s = fb / fa;
            let (mut p, mut q) = if (a - c).abs() <= f64::EPSILON {
                (2.0 * xm * s, 1.0 - s)
            } else {
                let q0 = fa / fc;
                let r = fb / fc;
                (
                    s * (2.0 * xm * q0 * (q0 - r) - (b - a) * (r - 1.0)),
                    (q0 - 1.0) * (r - 1.0) * (s - 1.0),
                )
            };
            if p > 0.0 {
                q = -q;
            }
            p = p.abs();
            let cond1 = 2.0 * p < (3.0 * xm * q - (tol1 * q).abs());
            let cond2 = p < (0.5 * e * q).abs();
            if cond1 && cond2 && q != 0.0 {
                e = d;
                d = p / q;
            } else {
                d = xm;
                e = d;
            }
        } else {
            d = xm;
            e = d;
        }

        a = b;
        fa = fb;
        if d.abs() > tol1 {
            b += d;
        } else if xm >= 0.0 {
            b += tol1;
        } else {
            b -= tol1;
        }
        fb = f(b)?;
    }

    Some(b)
}

/// Fit a Generalized Pareto Distribution (location = 0) via exact Grimshaw (1993)
/// 1D profile-likelihood reduction with Brent root-finding.
///
/// Sign convention matches `scipy.stats.genpareto.fit(exceedances, floc=0.0)`:
/// `f(x; xi, beta) = (1/beta) * (1 + xi * x / beta)^(-1 - 1/xi)` for `x >= 0`
/// (and `x <= -beta / xi` when `xi < 0`).
///
/// Returns `(xi, beta, converged)`. Safely returns `(NaN, NaN, false)` for empty,
/// short (`< 2`), non-finite, negative, or zero-variance inputs without panicking.
pub(crate) fn fit_gpd_mle_impl(exceedances: &[f64]) -> (f64, f64, bool) {
    let n = exceedances.len();
    if n < 2 {
        return (f64::NAN, f64::NAN, false);
    }

    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    for &x in exceedances {
        if !x.is_finite() || x < 0.0 {
            return (f64::NAN, f64::NAN, false);
        }
        if x < min_x {
            min_x = x;
        }
        if x > max_x {
            max_x = x;
        }
    }
    if !(max_x > 0.0) || !(max_x > min_x) {
        return (f64::NAN, f64::NAN, false);
    }

    let n_f = n as f64;
    let mut y = Vec::with_capacity(n);
    let mut sum_y = 0.0_f64;
    let mut sum_y2 = 0.0_f64;
    let mut sum_y3 = 0.0_f64;
    for &x in exceedances {
        let yi = x / max_x;
        y.push(yi);
        sum_y += yi;
        let y2 = yi * yi;
        sum_y2 += y2;
        sum_y3 += y2 * yi;
    }
    let mean_y = sum_y / n_f;
    let m2_y = sum_y2 / n_f;
    let m3_y = sum_y3 / n_f;
    if !mean_y.is_finite() || mean_y <= 0.0 {
        return (f64::NAN, f64::NAN, false);
    }

    // Method-of-moments initial guess for theta = xi / beta_y
    let var_y = (m2_y - mean_y * mean_y).max(0.0);
    let u_mom = if var_y > 0.0 && var_y.is_finite() {
        let ratio = (mean_y * mean_y) / var_y;
        let xi_mom = 0.5 * (1.0 - ratio);
        let beta_mom = 0.5 * mean_y * (1.0 + ratio);
        if beta_mom > 0.0 {
            let theta_mom = xi_mom / beta_mom;
            if theta_mom.is_finite() && theta_mom > -0.9999999 && theta_mom < 1.0e8 {
                let u = theta_mom.ln_1p();
                if u.is_finite() && u.abs() > 1.0e-7 {
                    Some(u)
                } else {
                    None
                }
            } else {
                None
            }
        } else {
            None
        }
    } else {
        None
    };

    // Exponential baseline (theta = 0 -> xi = 0, beta_y = mean_y)
    let mut best_xi = 0.0_f64;
    let mut best_beta_y = mean_y;
    let mut best_ll = -n_f * (1.0 + mean_y.ln());
    let mut found_interior_root = false;

    let mut neg_grid: Vec<f64> = vec![
        -18.0, -16.0, -14.0, -12.0, -10.0, -8.0, -6.0, -5.0, -4.0, -3.0, -2.5, -2.0, -1.5, -1.0,
        -0.7, -0.5, -0.3, -0.2, -0.1, -0.05, -0.02, -0.01, -0.005, -0.002, -0.001, -1.0e-4,
        -1.0e-5, -1.0e-6, -1.0e-7,
    ];
    let mut pos_grid: Vec<f64> = vec![
        1.0e-7, 1.0e-6, 1.0e-5, 1.0e-4, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5,
        0.7, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0,
    ];

    if let Some(um) = u_mom {
        if um < 0.0 && um > -18.0 {
            neg_grid.push(um);
            neg_grid.sort_by(|a, b| a.total_cmp(b));
        } else if um > 0.0 && um < 20.0 {
            pos_grid.push(um);
            pos_grid.sort_by(|a, b| a.total_cmp(b));
        }
    }

    let eval_u = |u: f64| -> Option<(f64, f64, f64, f64)> {
        gpd_grimshaw_eval(&y, u.exp_m1(), mean_y, m2_y, m3_y)
    };

    for grid in [&neg_grid, &pos_grid] {
        let mut prev: Option<(f64, f64)> = None;
        for &u in grid {
            let Some((h_curr, _, _, _)) = eval_u(u) else {
                prev = None;
                continue;
            };
            if let Some((u_prev, h_prev)) = prev {
                if h_prev == 0.0 || h_curr == 0.0 || (h_prev > 0.0) != (h_curr > 0.0) {
                    if let Some(u_root) = brent_root(
                        u_prev,
                        u,
                        h_prev,
                        h_curr,
                        |uu| eval_u(uu).map(|t| t.0),
                        1.0e-13,
                        100,
                    ) {
                        if let Some((h_res, xi_cand, beta_y_cand, ll_cand)) = eval_u(u_root) {
                            if h_res.abs() < 1.0e-6 && xi_cand > -1.0 {
                                found_interior_root = true;
                                if ll_cand > best_ll {
                                    best_ll = ll_cand;
                                    best_xi = xi_cand;
                                    best_beta_y = beta_y_cand;
                                }
                            }
                        }
                    }
                }
            }
            prev = Some((u, h_curr));
        }
    }

    // If no interior root was found and the likelihood is strictly higher at the
    // left boundary (degenerate xi <= -1 regime), report non-convergence so the
    // caller can fall back cleanly.
    if !found_interior_root {
        if let Some((_, _, _, ll_edge)) = eval_u(-18.0) {
            if ll_edge > best_ll + 1.0e-6 {
                return (f64::NAN, f64::NAN, false);
            }
        }
    }

    let beta = best_beta_y * max_x;
    let domain_val = 1.0 + best_xi * max_x / beta;
    if !best_xi.is_finite()
        || !beta.is_finite()
        || beta <= 0.0
        || !domain_val.is_finite()
        || domain_val <= 0.0
    {
        return (f64::NAN, f64::NAN, false);
    }

    (best_xi, beta, true)
}

#[pyfunction]
pub fn fit_gpd_mle(py: Python<'_>, exceedances: Vec<f64>) -> (f64, f64, bool) {
    py.allow_threads(|| fit_gpd_mle_impl(&exceedances))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ewma_nan_safe_recursion() {
        let rets = vec![f64::NAN, 0.02, f64::INFINITY, -0.03, 0.01];
        let out = ewma_volatility_series_impl(&rets, 0.94).unwrap();
        assert_eq!(out.len(), 5);
        assert!(out[0].is_nan());
        assert!((out[1] - 0.02).abs() < 1.0e-12);
        // Inf carries forward previous vol
        assert!((out[2] - 0.02).abs() < 1.0e-12);
        let expected_v3: f64 = 0.94 * 0.0004 + 0.06 * 0.0009;
        assert!((out[3] - expected_v3.sqrt()).abs() < 1.0e-12);
        assert!(ewma_volatility_series_impl(&rets, 1.0).is_err());
        assert!(ewma_volatility_series_impl(&rets, 0.0).is_err());
    }

    #[test]
    fn test_var_cvar_and_cornish_fisher() {
        let rets: Vec<f64> = (-50..=49).map(|x| (x as f64) * 0.001).collect();
        let (var, cvar) = historical_var_cvar_impl(&rets, 0.95).unwrap();
        assert!(var > 0.0 && cvar >= var);
        let cf_var = cornish_fisher_var_impl(&rets, 0.95).unwrap();
        assert!(cf_var.is_finite() && cf_var > 0.0);
        assert!(historical_var_cvar_impl(&rets, 1.0).is_err());
    }

    #[test]
    fn test_drawdown_metrics() {
        // Equity: 1.0 -> 1.1 -> 1.21 -> 0.968 (-20%) -> 1.0648 -> 1.27776 (recovered at idx 4) -> 1.15 (-10%)
        let rets = vec![0.10, 0.10, -0.20, 0.10, 0.20, -0.10];
        let (max_dd, peak_i, trough_i, max_rec, curr_dd) = drawdown_metrics_impl(&rets);
        assert!((max_dd - 0.20).abs() < 1.0e-12);
        assert_eq!(peak_i, 1);
        assert_eq!(trough_i, 2);
        assert_eq!(max_rec, 3); // idx 4 - idx 1
        assert!((curr_dd - 0.10).abs() < 1.0e-12);

        // Equity overflow followed by -1.0 must remain finite in [0, 1] (never NaN via +Inf * 0.0)
        let (ov_max, _, _, _, ov_cur) = drawdown_metrics_impl(&[1.0e308, 1.0, -1.0]);
        assert!(ov_max.is_finite() && (0.0..=1.0).contains(&ov_max));
        assert!(ov_cur.is_finite() && (0.0..=1.0).contains(&ov_cur));
    }

    #[test]
    fn test_concentration_hhi_gini() {
        let (hhi, eff_n, gini, div) = concentration_hhi_gini_impl(&[0.25, 0.25, 0.25, 0.25]);
        assert!((hhi - 0.25).abs() < 1.0e-12);
        assert!((eff_n - 4.0).abs() < 1.0e-12);
        assert!(gini.abs() < 1.0e-12);
        assert!((div - 75.0).abs() < 1.0e-12);

        let (hhi1, eff1, gini1, div1) = concentration_hhi_gini_impl(&[1.0]);
        assert!((hhi1 - 1.0).abs() < 1.0e-12);
        assert!((eff1 - 1.0).abs() < 1.0e-12);
        assert!(gini1.abs() < 1.0e-12);
        assert!(div1.abs() < 1.0e-12);
    }

    #[test]
    fn test_stress_test_portfolio() {
        let (w_imp, pos_imps) =
            stress_test_portfolio_impl(&[0.6, 0.4], -0.20, &[1.2, 0.8], &[1.0, 1.5]).unwrap();
        assert!((pos_imps[0] + 0.24).abs() < 1.0e-12);
        assert!((pos_imps[1] + 0.24).abs() < 1.0e-12);
        assert!((w_imp + 0.24).abs() < 1.0e-12);
        assert!(stress_test_portfolio_impl(&[0.6], -0.20, &[1.0, 1.0], &[1.0]).is_err());
    }

    #[test]
    fn test_batch_block_bootstrap_risk_determinism_and_guards() {
        let s1: Vec<f64> = (0..80)
            .map(|i| 0.0008 + ((i % 7) as f64 - 3.0) * 0.004)
            .collect();
        let s2: Vec<f64> = (0..80)
            .map(|i| -0.0004 + ((i % 5) as f64 - 2.0) * 0.006)
            .collect();

        let run1 =
            batch_block_bootstrap_risk_impl(&[s1.clone(), s2.clone()], 0, 200, 0.06, 20260925)
                .unwrap();
        let run2 =
            batch_block_bootstrap_risk_impl(&[s1.clone(), s2.clone()], 0, 200, 0.06, 20260925)
                .unwrap();
        assert_eq!(run1.len(), 2);
        for idx in 0..2 {
            for &name in &BOOTSTRAP_METRIC_NAMES {
                let (p1, se1, lo1, hi1, c1) = run1[idx][name];
                let (p2, se2, lo2, hi2, c2) = run2[idx][name];
                assert_eq!(c1, 200);
                assert_eq!(c1, c2);
                assert!((p1 - p2).abs() < 1.0e-15);
                assert!((se1 - se2).abs() < 1.0e-15);
                assert!((lo1 - lo2).abs() < 1.0e-15);
                assert!((hi1 - hi2).abs() < 1.0e-15);
                assert!(lo1 <= hi1, "CI inverted for {}: {} > {}", name, lo1, hi1);
                assert!(se1 >= 0.0 && se1.is_finite());
            }
        }

        // Non-finite risk_free_rate rejected
        assert!(batch_block_bootstrap_risk_impl(&[s1], 4, 100, f64::NAN, 42).is_err());

        // Short / constant series handled without panicking or NaN-crashing
        let short_res =
            batch_block_bootstrap_risk_impl(&[vec![0.01], vec![0.005; 40]], 4, 100, 0.05, 42)
                .unwrap();
        assert_eq!(short_res.len(), 2);
        assert_eq!(short_res[0]["annual_return"].4, 0);
        assert!(short_res[1]["sharpe_ratio"].1.is_nan());
    }

    #[test]
    fn test_fit_student_t_df_batch_accuracy_and_refusals() {
        // Generate deterministic Student-t draws via Box-Muller Normal / sqrt(Chi2(df) / df)
        let mut rng = Xoshiro256PlusPlus::from_seed(123456789, 0);
        let mut next_u01 = || -> f64 {
            let u = ((rng.next_u64() >> 11) as f64) * (1.0 / ((1u64 << 53) as f64));
            u.clamp(1.0e-12, 1.0 - 1.0e-12)
        };
        let mut next_norm = || -> f64 {
            let u1 = next_u01();
            let u2 = next_u01();
            (-2.0 * u1.ln()).sqrt() * (2.0 * std::f64::consts::PI * u2).cos()
        };
        let mut gen_student_t = |df_int: usize, n: usize, loc: f64, scale: f64| -> Vec<f64> {
            let mut out = Vec::with_capacity(n);
            for _ in 0..n {
                let z = next_norm();
                let mut chi2 = 0.0_f64;
                for _ in 0..df_int {
                    let g = next_norm();
                    chi2 += g * g;
                }
                let t = z / (chi2 / (df_int as f64)).sqrt();
                out.push(loc + scale * t);
            }
            out
        };

        let s_df4 = gen_student_t(4, 2500, 0.0005, 0.015);
        let s_df10 = gen_student_t(10, 2500, -0.0002, 0.02);
        let s_const = vec![0.001; 50];
        let s_short = vec![0.01, -0.02, 0.03, -0.01, 0.02];
        let s_nan = vec![0.01, -0.02, f64::NAN, 0.03, -0.01, 0.02, 0.01, -0.01, 0.02, -0.02, 0.01, 0.0];
        let s_inf = vec![0.01, -0.02, f64::INFINITY, 0.03, -0.01, 0.02, 0.01, -0.01, 0.02, -0.02, 0.01, 0.0];

        let res = fit_student_t_df_batch_impl(&[
            s_df4, s_df10, s_const, s_short, s_nan, s_inf,
        ]);
        assert_eq!(res.len(), 6);

        let df4 = res[0].expect("df=4 draw must fit");
        let df10 = res[1].expect("df=10 draw must fit");
        // Exact reference values from scipy.stats.t.fit on the identical Xoshiro256++ draws
        let scipy_ref_df4 = 4.134961842083916_f64;
        let scipy_ref_df10 = 9.13355244287958_f64;
        assert!(
            (df4 - scipy_ref_df4).abs() / scipy_ref_df4 < 0.01,
            "df4={} diverged from scipy ref {} by >1%",
            df4,
            scipy_ref_df4
        );
        assert!(
            (df10 - scipy_ref_df10).abs() / scipy_ref_df10 < 0.01,
            "df10={} diverged from scipy ref {} by >1%",
            df10,
            scipy_ref_df10
        );
        assert!(df4 < df10, "heavier tail df4={} should be < df10={}", df4, df10);

        // Honest refusals
        assert!(res[2].is_none(), "constant series must return None");
        assert!(res[3].is_none(), "short series must return None");
        assert!(res[4].is_none(), "NaN series must return None");
        assert!(res[5].is_none(), "Inf series must return None");
    }

    #[test]
    fn test_kendall_tau_corr_matrix_exact_scipy_parity_with_ties_and_guards() {
        // Exact reference dataset with ties in x, y, z, and joint (x, y) ties
        let x = [1.0, 2.0, 2.0, 3.0, 4.0, 4.0, 4.0, 5.0, 6.0, 7.0];
        let y = [2.0, 1.0, 3.0, 3.0, 2.0, 2.0, 5.0, 4.0, 6.0, 5.0];
        let z = [10.0, 8.0, 8.0, 7.0, 5.0, 6.0, 4.0, 4.0, 2.0, 1.0];
        let c = [0.004; 10]; // constant column

        let mut mat = Vec::with_capacity(10);
        for t in 0..10 {
            mat.push(vec![x[t], y[t], z[t], c[t]]);
        }
        // Add a row with NaN and Inf that must be skipped pairwise-complete
        mat.push(vec![f64::NAN, 9.0, f64::INFINITY, 0.004]);

        let corr = kendall_tau_corr_matrix_impl(&mat).unwrap();
        assert_eq!(corr.len(), 4);

        // Exact scipy.stats.kendalltau(variant="b") -> sin(pi/2 * tau) references
        let ref_xy = 0.77840759480251831_f64;
        let ref_xz = -0.99723540912848407_f64;
        let ref_yz = -0.83313762595372487_f64;

        assert!((corr[0][0] - 1.0).abs() < 1.0e-15);
        assert!((corr[1][1] - 1.0).abs() < 1.0e-15);
        assert!((corr[2][2] - 1.0).abs() < 1.0e-15);
        assert!(corr[3][3].is_nan(), "constant column diagonal must be NaN");

        assert!((corr[0][1] - ref_xy).abs() < 1.0e-12, "xy={} vs {}", corr[0][1], ref_xy);
        assert!((corr[1][0] - ref_xy).abs() < 1.0e-12);
        assert!((corr[0][2] - ref_xz).abs() < 1.0e-12, "xz={} vs {}", corr[0][2], ref_xz);
        assert!((corr[2][0] - ref_xz).abs() < 1.0e-12);
        assert!((corr[1][2] - ref_yz).abs() < 1.0e-12, "yz={} vs {}", corr[1][2], ref_yz);
        assert!((corr[2][1] - ref_yz).abs() < 1.0e-12);

        for k in 0..4 {
            assert!(corr[3][k].is_nan());
            assert!(corr[k][3].is_nan());
        }

        // Strict monotonic transform invariance
        let mono: Vec<Vec<f64>> = (0..40)
            .map(|i| {
                let v = (i as f64) * 0.1 - 2.0;
                vec![v, v.exp(), -(v * v * v) - v]
            })
            .collect();
        let m_corr = kendall_tau_corr_matrix_impl(&mono).unwrap();
        assert!((m_corr[0][1] - 1.0).abs() < 1.0e-12);
        assert!((m_corr[0][2] + 1.0).abs() < 1.0e-12);
        assert!((m_corr[1][2] + 1.0).abs() < 1.0e-12);

        // Ragged matrix rejected
        assert!(kendall_tau_corr_matrix_impl(&[vec![1.0, 2.0], vec![3.0]]).is_err());
    }

    #[test]
    fn test_kendall_tau_signed_zero_canonicalization() {
        // Exact verifier repro: x = [-0.0, 0.0, 1.0], y = [5.0, 1.0, 3.0] -> tau_b == 0.0
        let mut repro_pairs = vec![(-0.0_f64, 5.0), (0.0_f64, 1.0), (1.0, 3.0)];
        let tau_repro = kendall_tau_b_pairs(&mut repro_pairs);
        assert!(
            tau_repro.abs() < 1.0e-15,
            "expected tau_b == 0.0 for signed-zero repro, got {}",
            tau_repro
        );

        let mat_repro = vec![vec![-0.0_f64, 5.0], vec![0.0_f64, 1.0], vec![1.0, 3.0]];
        let corr_repro = kendall_tau_corr_matrix_impl(&mat_repro).unwrap();
        assert!(
            corr_repro[0][1].abs() < 1.0e-15 && corr_repro[1][0].abs() < 1.0e-15,
            "expected rho_t == 0.0 for signed-zero repro, got {}",
            corr_repro[0][1]
        );

        // Joint (-0.0, -0.0) / (+0.0, +0.0) / (-0.0, +0.0) / (+0.0, -0.0) ties:
        // Must match identical dataset with all +0.0 identically.
        let mut joint_signed = vec![
            (-0.0_f64, -0.0_f64),
            (0.0_f64, 0.0_f64),
            (-0.0_f64, 0.0_f64),
            (0.0_f64, -0.0_f64),
            (-0.0_f64, 2.0),
            (0.0_f64, -1.0),
            (1.0, 3.0),
            (2.0, 2.0),
        ];
        let mut joint_pos = vec![
            (0.0_f64, 0.0_f64),
            (0.0_f64, 0.0_f64),
            (0.0_f64, 0.0_f64),
            (0.0_f64, 0.0_f64),
            (0.0_f64, 2.0),
            (0.0_f64, -1.0),
            (1.0, 3.0),
            (2.0, 2.0),
        ];
        let tau_signed = kendall_tau_b_pairs(&mut joint_signed);
        let tau_pos = kendall_tau_b_pairs(&mut joint_pos);
        assert!(
            (tau_signed - tau_pos).abs() < 1.0e-15,
            "signed-zero joint ties {} != +0.0 reference {}",
            tau_signed,
            tau_pos
        );

        // Purely monotonic with joint (-0.0, -0.0) and (+0.0, +0.0) ties -> tau_b == 1.0
        let mut mono_joint = vec![(-0.0_f64, -0.0_f64), (0.0_f64, 0.0_f64), (1.0, 1.0), (2.0, 2.0)];
        let tau_mono = kendall_tau_b_pairs(&mut mono_joint);
        assert!(
            (tau_mono - 1.0).abs() < 1.0e-15,
            "expected tau_b == 1.0 for monotonic joint signed-zero ties, got {}",
            tau_mono
        );
    }


    #[test]
    fn test_fit_gpd_mle_regimes_and_guards() {
        // Deterministic inverse-CDF GPD draws: x = (beta / xi) * (u^(-xi) - 1) for xi != 0,
        // and x = -beta * ln(u) for xi == 0.
        let mut rng = Xoshiro256PlusPlus::from_seed(20261205, 7);
        let mut next_u01 = || -> f64 {
            let u = ((rng.next_u64() >> 11) as f64) * (1.0 / ((1u64 << 53) as f64));
            u.clamp(1.0e-12, 1.0 - 1.0e-12)
        };
        let mut gen_gpd = |xi: f64, beta: f64, n: usize| -> Vec<f64> {
            (0..n)
                .map(|_| {
                    let u = next_u01();
                    if xi.abs() < 1.0e-12 {
                        -beta * u.ln()
                    } else {
                        (beta / xi) * (u.powf(-xi) - 1.0)
                    }
                })
                .collect()
        };

        // 1. Heavy tail (xi > 0)
        let heavy = gen_gpd(0.35, 0.02, 500);
        let (xi_h, beta_h, conv_h) = fit_gpd_mle_impl(&heavy);
        assert!(conv_h, "heavy-tail GPD must converge");
        assert!(xi_h > 0.15 && xi_h < 0.60, "unexpected heavy xi={}", xi_h);
        assert!(beta_h > 0.01 && beta_h < 0.035, "unexpected heavy beta={}", beta_h);

        // 2. Exponential tail (xi == 0)
        let exp_s = gen_gpd(0.0, 0.015, 500);
        let (xi_e, beta_e, conv_e) = fit_gpd_mle_impl(&exp_s);
        assert!(conv_e, "exponential GPD must converge");
        assert!(xi_e.abs() < 0.15, "unexpected exp xi={}", xi_e);
        assert!((beta_e - 0.015).abs() < 0.005, "unexpected exp beta={}", beta_e);

        // 3. Bounded tail (xi < 0) with domain guard 1 + xi * x_max / beta > 0
        let bounded = gen_gpd(-0.30, 0.025, 500);
        let x_max_b = bounded.iter().copied().fold(0.0_f64, f64::max);
        let (xi_b, beta_b, conv_b) = fit_gpd_mle_impl(&bounded);
        assert!(conv_b, "bounded GPD must converge");
        assert!(xi_b < -0.10 && xi_b > -0.60, "unexpected bounded xi={}", xi_b);
        assert!(1.0 + xi_b * x_max_b / beta_b > 0.0, "domain constraint violated");

        // 4. Edge-case / guard tests (no panics)
        assert!(!fit_gpd_mle_impl(&[]).2);
        assert!(!fit_gpd_mle_impl(&[0.01]).2);
        assert!(!fit_gpd_mle_impl(&[0.01, 0.01, 0.01, 0.01]).2);
        assert!(!fit_gpd_mle_impl(&[0.0, 0.0, 0.0]).2);
        assert!(!fit_gpd_mle_impl(&[0.01, f64::NAN, 0.02, 0.03]).2);
        assert!(!fit_gpd_mle_impl(&[0.01, f64::INFINITY, 0.02, 0.03]).2);
        assert!(!fit_gpd_mle_impl(&[-0.01, 0.02, 0.03, 0.04]).2);
    }

}
