//! Heavy Analytics Engine quantitative risk kernels:
//! EWMA volatility, Historical VaR/CVaR, Cornish-Fisher VaR, Drawdown metrics,
//! Concentration (HHI / Effective N / Gini / Diversification), and Stress Testing.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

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
}
