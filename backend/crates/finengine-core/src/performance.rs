//! High-throughput, NaN/Inf-safe portfolio performance & risk primitives
//! for realized-risk, performance-history, and tear-sheet analytics.

use std::collections::HashMap;

use pyo3::prelude::*;

/// Return type for `compute_drawdown_series`:
/// `(drawdown_series, max_drawdown, peak_index, trough_index, max_drawdown_duration_bars)`.
pub type DrawdownSeriesResult = (Vec<f64>, f64, usize, usize, usize);

// ---------------------------------------------------------------------------
// 1. Cumulative Drawdown Series
// ---------------------------------------------------------------------------

/// Compute cumulative drawdown series (`<= 0.0`), maximum drawdown (`<= 0.0`),
/// peak index, trough index, and maximum drawdown duration in bars.
///
/// - Empty input returns `(vec![], 0.0, 0, 0, 0)`.
/// - Non-finite returns (`NaN`, `+/-Inf`) are treated as `0.0` without panicking.
/// - Finite returns below `-1.0` are clamped to `-1.0` so equity remains `>= 0.0`.
pub(crate) fn compute_drawdown_series_impl(returns: &[f64]) -> DrawdownSeriesResult {
    if returns.is_empty() {
        return (Vec::new(), 0.0, 0, 0, 0);
    }

    let n = returns.len();
    let mut series = Vec::with_capacity(n);

    let mut log_eq = 0.0_f64;
    let mut log_peak = 0.0_f64;
    let mut bankrupt = false;
    let mut running_peak_idx: usize = 0;

    let mut max_dd = 0.0_f64;
    let mut best_peak_idx: usize = 0;
    let mut best_trough_idx: usize = 0;

    let mut cur_duration: usize = 0;
    let mut max_duration: usize = 0;

    for (i, &raw_r) in returns.iter().enumerate() {
        let r = if raw_r.is_finite() {
            raw_r.max(-1.0)
        } else {
            0.0
        };
        let step = 1.0 + r;
        if bankrupt || step <= 0.0 {
            bankrupt = true;
            cur_duration += 1;
            if cur_duration > max_duration {
                max_duration = cur_duration;
            }
            if -1.0 < max_dd {
                max_dd = -1.0;
                best_peak_idx = running_peak_idx;
                best_trough_idx = i;
            }
            series.push(-1.0);
            continue;
        }

        log_eq += r.ln_1p();
        if log_eq >= log_peak {
            log_peak = log_eq;
            running_peak_idx = i;
            cur_duration = 0;
            series.push(0.0);
        } else {
            let dd = (log_eq - log_peak).exp_m1().clamp(-1.0, 0.0);
            cur_duration += 1;
            if cur_duration > max_duration {
                max_duration = cur_duration;
            }
            if dd < max_dd {
                max_dd = dd;
                best_peak_idx = running_peak_idx;
                best_trough_idx = i;
            }
            series.push(dd);
        }
    }

    (series, max_dd, best_peak_idx, best_trough_idx, max_duration)
}

#[pyfunction]
pub fn compute_drawdown_series(py: Python<'_>, returns: Vec<f64>) -> DrawdownSeriesResult {
    py.allow_threads(|| compute_drawdown_series_impl(&returns))
}

// ---------------------------------------------------------------------------
// 2. O(N) Rolling Annualized Volatility & Rolling Annualized Sharpe Ratio
// ---------------------------------------------------------------------------

/// Compute O(N) sliding-window rolling annualized volatility and rolling
/// annualized Sharpe ratio (sample std with `ddof = 1`).
///
/// - Indices `< window - 1` (warm-up) are `NaN`.
/// - Windows containing any non-finite value (`NaN`/`Inf`) produce `(NaN, NaN)`.
/// - Zero-volatility windows produce `vol = 0.0` and `sharpe = NaN`.
/// - Invalid parameters (`window < 2`, non-finite `rf_daily`, non-finite or
///   non-positive `annualization`) safely return all-`NaN` vectors without panicking.
pub(crate) fn compute_rolling_sharpe_vol_impl(
    returns: &[f64],
    window: usize,
    rf_daily: f64,
    annualization: f64,
) -> (Vec<f64>, Vec<f64>) {
    let n = returns.len();
    if n == 0 {
        return (Vec::new(), Vec::new());
    }
    if window < 2
        || window > n
        || !rf_daily.is_finite()
        || !annualization.is_finite()
        || annualization <= 0.0
    {
        return (vec![f64::NAN; n], vec![f64::NAN; n]);
    }

    let mut roll_vol = vec![f64::NAN; n];
    let mut roll_sharpe = vec![f64::NAN; n];

    let w_f = window as f64;
    let inv_w = 1.0 / w_f;
    let inv_wm1 = 1.0 / (w_f - 1.0);
    let sqrt_ann = annualization.sqrt();

    let mut sum = 0.0_f64;
    let mut sum_sq = 0.0_f64;
    let mut peak_sq = 0.0_f64;
    let mut invalid_count: usize = 0;

    for i in 0..n {
        let r_in = returns[i];
        if r_in.is_finite() {
            let r_sq = r_in * r_in;
            sum += r_in;
            sum_sq += r_sq;
            if r_sq > peak_sq {
                peak_sq = r_sq;
            }
        } else {
            invalid_count += 1;
        }

        if i >= window {
            let r_out = returns[i - window];
            if r_out.is_finite() {
                sum -= r_out;
                sum_sq -= r_out * r_out;
            } else {
                invalid_count -= 1;
            }
        }

        if i + 1 < window || invalid_count > 0 {
            continue;
        }

        let start = i + 1 - window;
        let slice = &returns[start..=i];
        if !sum.is_finite() || !sum_sq.is_finite() {
            sum = slice.iter().sum::<f64>();
            sum_sq = slice.iter().map(|&v| v * v).sum::<f64>();
            peak_sq = slice.iter().fold(0.0_f64, |acc, &v| acc.max(v * v));
        }

        let mut mean = sum * inv_w;
        let mut var = (sum_sq - sum * mean) * inv_wm1;

        // Guard against floating-point cancellation after large values leave the window
        // or when the window mean dominates variance.
        if !var.is_finite()
            || var <= 1.0e-9 * (peak_sq + sum_sq * inv_w + 1.0e-30)
            || sum_sq <= 1.0e-6 * peak_sq
        {
            let exact_sum = slice.iter().sum::<f64>();
            let exact_mean = exact_sum * inv_w;
            mean = exact_mean;
            if exact_mean.is_finite() {
                let exact_ss: f64 = slice
                    .iter()
                    .map(|&v| {
                        let d = v - exact_mean;
                        d * d
                    })
                    .sum();
                var = exact_ss * inv_wm1;
                sum = exact_sum;
                sum_sq = slice.iter().map(|&v| v * v).sum::<f64>();
                peak_sq = slice.iter().fold(0.0_f64, |acc, &v| acc.max(v * v));
            } else {
                var = f64::NAN;
            }
        }

        if !var.is_finite() {
            roll_vol[i] = f64::NAN;
            roll_sharpe[i] = f64::NAN;
            continue;
        }

        let all_equal = slice.iter().all(|&v| v == slice[0]);
        if all_equal || var <= 0.0 || var <= 1.0e-30 * mean * mean {
            roll_vol[i] = 0.0;
            roll_sharpe[i] = f64::NAN;
            continue;
        }

        let std_daily = var.sqrt();
        let ann_vol = std_daily * sqrt_ann;
        roll_vol[i] = if ann_vol.is_finite() { ann_vol } else { f64::NAN };

        if std_daily > 0.0 && ann_vol.is_finite() {
            let sr = ((mean - rf_daily) / std_daily) * sqrt_ann;
            roll_sharpe[i] = if sr.is_finite() { sr } else { f64::NAN };
        } else {
            roll_sharpe[i] = f64::NAN;
        }
    }

    (roll_vol, roll_sharpe)
}

#[pyfunction]
pub fn compute_rolling_sharpe_vol(
    py: Python<'_>,
    returns: Vec<f64>,
    window: usize,
    rf_daily: f64,
    annualization: f64,
) -> (Vec<f64>, Vec<f64>) {
    py.allow_threads(|| compute_rolling_sharpe_vol_impl(&returns, window, rf_daily, annualization))
}

// ---------------------------------------------------------------------------
// 3. Tear-Sheet Performance & Benchmark Metrics
// ---------------------------------------------------------------------------

#[inline]
fn linear_quantile_sorted(sorted: &[f64], alpha: f64) -> f64 {
    let n = sorted.len();
    if n == 0 {
        return f64::NAN;
    }
    if n == 1 {
        return sorted[0];
    }
    let pos = alpha.clamp(0.0, 1.0) * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    let frac = pos - (lo as f64);
    sorted[lo] * (1.0 - frac) + sorted[hi] * frac
}

#[inline]
fn quantile_and_cvar_sorted(sorted: &[f64], alpha: f64) -> (f64, f64) {
    if sorted.is_empty() {
        return (f64::NAN, f64::NAN);
    }
    let q = linear_quantile_sorted(sorted, alpha);
    let mut sum = 0.0_f64;
    let mut count = 0usize;
    for &v in sorted {
        if v <= q {
            sum += v;
            count += 1;
        } else {
            break;
        }
    }
    let cvar = if count > 0 { sum / (count as f64) } else { q };
    (q, cvar)
}

/// Compute comprehensive tear-sheet performance and risk metrics.
///
/// Always includes:
/// `cagr`, `annualized_vol`, `sharpe`, `sortino`, `calmar`, `max_drawdown`,
/// `var_95`, `cvar_95`, `var_99`, `cvar_99`, `win_rate`, `profit_factor`.
///
/// When `benchmark_returns` is `Some` and matches `returns.len()`, also includes:
/// `beta`, `alpha`, `tracking_error`, `information_ratio`, `upside_capture`, `downside_capture`.
pub(crate) fn compute_tear_sheet_metrics_impl(
    returns: &[f64],
    benchmark_returns: Option<&[f64]>,
    rf_annual: f64,
    annualization: f64,
) -> HashMap<String, f64> {
    let mut out = HashMap::with_capacity(20);
    let has_matching_bm = benchmark_returns
        .map(|bm| bm.len() == returns.len())
        .unwrap_or(false);

    let set_all_nan = |map: &mut HashMap<String, f64>, include_bm: bool| {
        for key in [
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
        ] {
            map.insert(key.to_string(), f64::NAN);
        }
        if include_bm {
            for key in [
                "beta",
                "alpha",
                "tracking_error",
                "information_ratio",
                "upside_capture",
                "downside_capture",
            ] {
                map.insert(key.to_string(), f64::NAN);
            }
        }
    };

    if !annualization.is_finite() || annualization <= 0.0 || !rf_annual.is_finite() {
        set_all_nan(&mut out, has_matching_bm);
        return out;
    }

    let clean: Vec<f64> = returns.iter().copied().filter(|v| v.is_finite()).collect();
    let n = clean.len();
    if n == 0 {
        set_all_nan(&mut out, has_matching_bm);
        return out;
    }

    let n_f = n as f64;
    let rf_daily = rf_annual / annualization;
    let sqrt_ann = annualization.sqrt();

    // Mean, win_rate, profit_factor, cumulative growth
    let mut sum_r = 0.0_f64;
    let mut wins: usize = 0;
    let mut gross_profit = 0.0_f64;
    let mut gross_loss = 0.0_f64;
    let mut sum_log_growth = 0.0_f64;
    let mut wiped_out = false;

    for &r in &clean {
        sum_r += r;
        if r > 0.0 {
            wins += 1;
            gross_profit += r;
        } else if r < 0.0 {
            gross_loss += -r;
        }
        let r_clamped = r.max(-1.0);
        if 1.0 + r_clamped <= 0.0 {
            wiped_out = true;
        } else if !wiped_out {
            sum_log_growth += r_clamped.ln_1p();
        }
    }

    let mean_daily = sum_r / n_f;
    let years = n_f / annualization;
    let cagr = if wiped_out {
        -1.0
    } else if years > 0.0 && sum_log_growth.is_finite() {
        let v = (sum_log_growth / years).exp_m1();
        if v.is_finite() { v } else { f64::NAN }
    } else {
        f64::NAN
    };

    // Sample volatility (ddof = 1) & Sharpe
    let annualized_vol = if n >= 2 {
        if clean.iter().all(|&r| r == clean[0]) {
            0.0
        } else {
            let ss: f64 = clean
                .iter()
                .map(|&r| {
                    let d = r - mean_daily;
                    d * d
                })
                .sum();
            let var = (ss / (n_f - 1.0)).max(0.0);
            if var <= 1.0e-30 * mean_daily * mean_daily {
                0.0
            } else {
                let v = var.sqrt() * sqrt_ann;
                if v.is_finite() { v } else { f64::NAN }
            }
        }
    } else {
        f64::NAN
    };

    let sharpe = if annualized_vol.is_finite() && annualized_vol > 1.0e-15 {
        let sr = ((mean_daily - rf_daily) * annualization) / annualized_vol;
        if sr.is_finite() { sr } else { f64::NAN }
    } else {
        f64::NAN
    };

    // Sortino (RMS downside deviation relative to rf_daily)
    let downside_sq: f64 = clean
        .iter()
        .map(|&r| {
            let d = (r - rf_daily).min(0.0);
            d * d
        })
        .sum();
    let downside_dev_ann = (downside_sq / n_f).sqrt() * sqrt_ann;
    let sortino = if downside_dev_ann.is_finite() && downside_dev_ann > 1.0e-15 {
        let s = ((mean_daily - rf_daily) * annualization) / downside_dev_ann;
        if s.is_finite() { s } else { f64::NAN }
    } else {
        f64::NAN
    };

    // Max drawdown & Calmar
    let (_, max_drawdown, _, _, _) = compute_drawdown_series_impl(&clean);
    let calmar = if cagr.is_finite() && max_drawdown < -1.0e-15 {
        let c = cagr / max_drawdown.abs();
        if c.is_finite() { c } else { f64::NAN }
    } else {
        f64::NAN
    };

    // Historical VaR & CVaR at 95% and 99% (return-space quantiles, negative for losses)
    let mut sorted = clean;
    sorted.sort_by(|a, b| a.total_cmp(b));
    let (var_95, cvar_95) = quantile_and_cvar_sorted(&sorted, 0.05);
    let (var_99, cvar_99) = quantile_and_cvar_sorted(&sorted, 0.01);

    let win_rate = (wins as f64) / n_f;
    let profit_factor = if gross_loss > 1.0e-15 {
        let pf = gross_profit / gross_loss;
        if pf.is_finite() { pf } else { f64::NAN }
    } else {
        f64::NAN
    };

    out.insert("cagr".to_string(), cagr);
    out.insert("annualized_vol".to_string(), annualized_vol);
    out.insert("sharpe".to_string(), sharpe);
    out.insert("sortino".to_string(), sortino);
    out.insert("calmar".to_string(), calmar);
    out.insert("max_drawdown".to_string(), max_drawdown);
    out.insert("var_95".to_string(), var_95);
    out.insert("cvar_95".to_string(), cvar_95);
    out.insert("var_99".to_string(), var_99);
    out.insert("cvar_99".to_string(), cvar_99);
    out.insert("win_rate".to_string(), win_rate);
    out.insert("profit_factor".to_string(), profit_factor);

    // Optional benchmark-relative metrics
    if let Some(bm) = benchmark_returns {
        if bm.len() == returns.len() {
            let mut p_pair = Vec::with_capacity(returns.len());
            let mut b_pair = Vec::with_capacity(returns.len());
            for (&p, &b) in returns.iter().zip(bm.iter()) {
                if p.is_finite() && b.is_finite() {
                    p_pair.push(p);
                    b_pair.push(b);
                }
            }
            let m = p_pair.len();
            if m >= 2 {
                let m_f = m as f64;
                let mean_p = p_pair.iter().sum::<f64>() / m_f;
                let mean_b = b_pair.iter().sum::<f64>() / m_f;

                let mut cov_pb = 0.0_f64;
                let mut var_b = 0.0_f64;
                let mut active_sum = 0.0_f64;
                let mut up_p_sum = 0.0_f64;
                let mut up_b_sum = 0.0_f64;
                let mut up_cnt = 0usize;
                let mut dn_p_sum = 0.0_f64;
                let mut dn_b_sum = 0.0_f64;
                let mut dn_cnt = 0usize;

                for (&p, &b) in p_pair.iter().zip(b_pair.iter()) {
                    let dp = p - mean_p;
                    let db = b - mean_b;
                    cov_pb += dp * db;
                    var_b += db * db;
                    active_sum += p - b;
                    if b > 0.0 {
                        up_p_sum += p;
                        up_b_sum += b;
                        up_cnt += 1;
                    } else if b < 0.0 {
                        dn_p_sum += p;
                        dn_b_sum += b;
                        dn_cnt += 1;
                    }
                }

                let beta = if var_b > 1.0e-30 {
                    let b_val = cov_pb / var_b;
                    if b_val.is_finite() { b_val } else { f64::NAN }
                } else {
                    f64::NAN
                };

                let alpha = if beta.is_finite() {
                    let a_val = ((mean_p - rf_daily) - beta * (mean_b - rf_daily)) * annualization;
                    if a_val.is_finite() { a_val } else { f64::NAN }
                } else {
                    f64::NAN
                };

                let mean_active = active_sum / m_f;
                let active_ss: f64 = p_pair
                    .iter()
                    .zip(b_pair.iter())
                    .map(|(&p, &b)| {
                        let d = (p - b) - mean_active;
                        d * d
                    })
                    .sum();
                let tracking_error = ((active_ss / (m_f - 1.0)).max(0.0)).sqrt() * sqrt_ann;
                let information_ratio = if tracking_error.is_finite() && tracking_error > 1.0e-15 {
                    let ir = (mean_active * annualization) / tracking_error;
                    if ir.is_finite() { ir } else { f64::NAN }
                } else {
                    f64::NAN
                };

                let upside_capture = if up_cnt > 0 && up_b_sum.abs() > 1.0e-15 {
                    let uc = up_p_sum / up_b_sum;
                    if uc.is_finite() { uc } else { f64::NAN }
                } else {
                    f64::NAN
                };

                let downside_capture = if dn_cnt > 0 && dn_b_sum.abs() > 1.0e-15 {
                    let dc = dn_p_sum / dn_b_sum;
                    if dc.is_finite() { dc } else { f64::NAN }
                } else {
                    f64::NAN
                };

                out.insert("beta".to_string(), beta);
                out.insert("alpha".to_string(), alpha);
                out.insert("tracking_error".to_string(), tracking_error);
                out.insert("information_ratio".to_string(), information_ratio);
                out.insert("upside_capture".to_string(), upside_capture);
                out.insert("downside_capture".to_string(), downside_capture);
            } else {
                for key in [
                    "beta",
                    "alpha",
                    "tracking_error",
                    "information_ratio",
                    "upside_capture",
                    "downside_capture",
                ] {
                    out.insert(key.to_string(), f64::NAN);
                }
            }
        }
    }

    out
}

#[pyfunction]
#[pyo3(signature = (returns, benchmark_returns=None, rf_annual=0.0, annualization=252.0))]
pub fn compute_tear_sheet_metrics(
    py: Python<'_>,
    returns: Vec<f64>,
    benchmark_returns: Option<Vec<f64>>,
    rf_annual: f64,
    annualization: f64,
) -> HashMap<String, f64> {
    py.allow_threads(|| {
        compute_tear_sheet_metrics_impl(
            &returns,
            benchmark_returns.as_deref(),
            rf_annual,
            annualization,
        )
    })
}

// ---------------------------------------------------------------------------
// Native Rust Unit Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_drawdown_series_standard_and_recovery() {
        // Equity: 1.0 -> 1.10 -> 1.21 (peak=1) -> 0.968 (-20%, trough=2) -> 1.0648 (-12%) -> 1.27776 (recov=4) -> 1.15 (-10%)
        let rets = vec![0.10, 0.10, -0.20, 0.10, 0.20, -0.10];
        let (series, max_dd, peak_i, trough_i, max_dur) = compute_drawdown_series_impl(&rets);
        assert_eq!(series.len(), rets.len());
        assert!(series.iter().all(|&d| d.is_finite() && d <= 0.0));
        assert!((series[0] - 0.0).abs() < 1.0e-12);
        assert!((series[1] - 0.0).abs() < 1.0e-12);
        assert!((series[2] + 0.20).abs() < 1.0e-12);
        assert!((series[3] + 0.12).abs() < 1.0e-12);
        assert!((series[4] - 0.0).abs() < 1.0e-12);
        assert!((series[5] + 0.10).abs() < 1.0e-12);
        assert!((max_dd + 0.20).abs() < 1.0e-12);
        assert_eq!(peak_i, 1);
        assert_eq!(trough_i, 2);
        assert_eq!(max_dur, 2); // bars 2 and 3 underwater
    }

    #[test]
    fn test_drawdown_series_empty_single_and_non_finite() {
        let (s, m, p, t, d) = compute_drawdown_series_impl(&[]);
        assert!(s.is_empty());
        assert_eq!((m, p, t, d), (0.0, 0, 0, 0));

        let (s1, m1, p1, t1, d1) = compute_drawdown_series_impl(&[-0.15]);
        assert_eq!(s1.len(), 1);
        assert!((s1[0] + 0.15).abs() < 1.0e-12);
        assert!((m1 + 0.15).abs() < 1.0e-12);
        assert_eq!((p1, t1, d1), (0, 0, 1));

        let (sn, mn, _, _, dn) =
            compute_drawdown_series_impl(&[f64::NAN, 0.10, f64::INFINITY, -0.10, f64::NEG_INFINITY]);
        assert_eq!(sn.len(), 5);
        assert!(sn.iter().all(|&v| v.is_finite() && v <= 0.0));
        assert!((mn + 0.10).abs() < 1.0e-12);
        assert_eq!(dn, 2); // bar 3 (-10%) and bar 4 (0% still underwater)
    }

    #[test]
    fn test_rolling_sharpe_vol_matches_naive_and_edge_cases() {
        let rets = vec![0.01, -0.02, 0.03, 0.01, -0.01, 0.02, 0.005, -0.005];
        let w = 4usize;
        let rf = 0.0001;
        let ann = 252.0;
        let (vol, sharpe) = compute_rolling_sharpe_vol_impl(&rets, w, rf, ann);
        assert_eq!(vol.len(), rets.len());
        assert_eq!(sharpe.len(), rets.len());

        for i in 0..(w - 1) {
            assert!(vol[i].is_nan());
            assert!(sharpe[i].is_nan());
        }
        for i in (w - 1)..rets.len() {
            let sl = &rets[(i + 1 - w)..=i];
            let mean = sl.iter().sum::<f64>() / (w as f64);
            let var = sl.iter().map(|&x| (x - mean).powi(2)).sum::<f64>() / ((w - 1) as f64);
            let exp_vol = var.sqrt() * ann.sqrt();
            let exp_sr = ((mean - rf) / var.sqrt()) * ann.sqrt();
            assert!((vol[i] - exp_vol).abs() < 1.0e-12);
            assert!((sharpe[i] - exp_sr).abs() < 1.0e-12);
        }

        // Zero-vol window -> vol == 0.0, sharpe == NaN
        let flat = vec![0.01; 6];
        let (fv, fs) = compute_rolling_sharpe_vol_impl(&flat, 3, 0.0, 252.0);
        assert!(fv[2].abs() < 1.0e-15);
        assert!(fs[2].is_nan());

        // NaN inside window -> (NaN, NaN) only for windows overlapping the NaN
        let with_nan = vec![0.01, 0.02, f64::NAN, 0.01, -0.01, 0.02];
        let (nv, ns) = compute_rolling_sharpe_vol_impl(&with_nan, 3, 0.0, 252.0);
        assert!(nv[2].is_nan() && ns[2].is_nan());
        assert!(nv[3].is_nan() && ns[3].is_nan());
        assert!(nv[4].is_nan() && ns[4].is_nan());
        assert!(nv[5].is_finite() && ns[5].is_finite());

        // Empty / invalid window
        let (ev, es) = compute_rolling_sharpe_vol_impl(&[], 5, 0.0, 252.0);
        assert!(ev.is_empty() && es.is_empty());
        let (iv, is) = compute_rolling_sharpe_vol_impl(&rets, 1, 0.0, 252.0);
        assert!(iv.iter().all(|v| v.is_nan()) && is.iter().all(|v| v.is_nan()));
    }

    #[test]
    fn test_tear_sheet_metrics_with_and_without_benchmark() {
        let rets = vec![
            0.01, -0.005, 0.02, -0.01, 0.015, 0.008, -0.012, 0.011, 0.004, -0.003,
        ];
        let bm = vec![
            0.008, -0.004, 0.015, -0.008, 0.010, 0.006, -0.010, 0.009, 0.003, -0.002,
        ];

        let m_no_bm = compute_tear_sheet_metrics_impl(&rets, None, 0.02, 252.0);
        assert_eq!(m_no_bm.len(), 12);
        assert!(m_no_bm["cagr"].is_finite());
        assert!(m_no_bm["annualized_vol"] > 0.0);
        assert!(m_no_bm["sharpe"].is_finite());
        assert!(m_no_bm["sortino"].is_finite());
        assert!(m_no_bm["max_drawdown"] <= 0.0);
        assert!(m_no_bm["calmar"].is_finite());
        assert!(m_no_bm["cvar_95"] <= m_no_bm["var_95"]);
        assert!(m_no_bm["cvar_99"] <= m_no_bm["var_99"]);
        assert!((m_no_bm["win_rate"] - 0.6).abs() < 1.0e-12);
        assert!(m_no_bm["profit_factor"] > 1.0);
        assert!(!m_no_bm.contains_key("beta"));

        let m_bm = compute_tear_sheet_metrics_impl(&rets, Some(&bm), 0.02, 252.0);
        assert_eq!(m_bm.len(), 18);
        assert!(m_bm["beta"] > 1.0 && m_bm["beta"].is_finite());
        assert!(m_bm["alpha"].is_finite());
        assert!(m_bm["tracking_error"] > 0.0);
        assert!(m_bm["information_ratio"].is_finite());
        assert!(m_bm["upside_capture"] > 1.0);
        assert!(m_bm["downside_capture"] > 1.0);

        // Mismatched benchmark length -> benchmark keys omitted
        let m_mismatch = compute_tear_sheet_metrics_impl(&rets, Some(&bm[..5]), 0.02, 252.0);
        assert_eq!(m_mismatch.len(), 12);
        assert!(!m_mismatch.contains_key("beta"));

        // Empty / all-NaN returns -> all NaN without panicking
        let m_empty = compute_tear_sheet_metrics_impl(&[], None, 0.02, 252.0);
        assert_eq!(m_empty.len(), 12);
        assert!(m_empty.values().all(|v| v.is_nan()));
    }

    #[test]
    fn test_rolling_sharpe_vol_overflow_refuses_nan_and_recovers() {
        // Extreme finite return overflows variance -> must return NaN (never 0.0 vol)
        // and recover finite rolling stats once the extreme value exits the window.
        let rets = vec![1.0e200, 0.01, -0.02, 0.03, -0.01, 0.02];
        let (vol, sr) = compute_rolling_sharpe_vol_impl(&rets, 3, 0.0, 252.0);
        assert!(vol[2].is_nan(), "expected NaN on variance overflow, got {}", vol[2]);
        assert!(sr[2].is_nan());
        for idx in 3..rets.len() {
            assert!(vol[idx].is_finite() && vol[idx] > 0.0, "expected recovery at {}, got {}", idx, vol[idx]);
            assert!(sr[idx].is_finite(), "expected finite sharpe at {}, got {}", idx, sr[idx]);
        }
    }

    #[test]
    fn test_rolling_sharpe_vol_catastrophic_cancellation_recovery() {
        let rets = vec![1.0e10, 1.0e10 + 1.0, 0.01, -0.02, 0.03, -0.01, 0.02];
        let (vol, sr) = compute_rolling_sharpe_vol_impl(&rets, 3, 0.0, 252.0);
        // Window [0.03, -0.01, 0.02]: mean=0.04/3, var=39/90000, ann_vol=sqrt(39/90000)*sqrt(252) ~= 0.33045423
        let expected_vol_6 = (39.0_f64 / 90000.0).sqrt() * 252.0_f64.sqrt();
        assert!(
            (vol[6] - expected_vol_6).abs() < 1.0e-12,
            "expected {}, got {}",
            expected_vol_6,
            vol[6]
        );
        assert!((vol[6] - 0.3305).abs() < 1.0e-4);
        assert!(sr[6].is_finite());

        // Window [0.01, -0.02, 0.03] at idx 4: mean=0.02/3, var=57/90000
        let expected_vol_4 = (57.0_f64 / 90000.0).sqrt() * 252.0_f64.sqrt();
        assert!(
            (vol[4] - expected_vol_4).abs() < 1.0e-12,
            "expected {}, got {}",
            expected_vol_4,
            vol[4]
        );
    }

    #[test]
    fn test_drawdown_series_overflow_and_bankruptcy() {
        let (series, max_dd, peak_i, trough_i, max_dur) =
            compute_drawdown_series_impl(&[1.0e308, 1.0e10, -0.5]);
        assert_eq!(series.len(), 3);
        assert!(series.iter().all(|&d| d.is_finite()));
        assert!((series[0] - 0.0).abs() < 1.0e-12);
        assert!((series[1] - 0.0).abs() < 1.0e-12);
        assert!((series[2] + 0.5).abs() < 1.0e-12, "got {}", series[2]);
        assert!((max_dd + 0.5).abs() < 1.0e-12);
        assert_eq!((peak_i, trough_i, max_dur), (1, 2, 1));

        // Bankruptcy preserved
        let (sb, mdb, _, _, _) = compute_drawdown_series_impl(&[-0.2, -1.0, 0.5]);
        assert!((sb[0] + 0.2).abs() < 1.0e-12);
        assert!((sb[1] + 1.0).abs() < 1.0e-12);
        assert!((sb[2] + 1.0).abs() < 1.0e-12);
        assert!((mdb + 1.0).abs() < 1.0e-12);
    }

    #[test]
    fn test_rolling_sharpe_vol_tiny_scale_1e_neg16() {
        let rets = vec![1.0e-16, -1.0e-16, 1.0e-16, -1.0e-16];
        let (vol, sr) = compute_rolling_sharpe_vol_impl(&rets, 3, 0.0, 252.0);
        assert!(vol[2].is_finite() && vol[2] > 0.0, "got vol[2]={}", vol[2]);
        assert!(vol[3].is_finite() && vol[3] > 0.0, "got vol[3]={}", vol[3]);
        assert!(sr[2].is_finite(), "got sr[2]={}", sr[2]);
        assert!(sr[3].is_finite(), "got sr[3]={}", sr[3]);
    }

    #[test]
    fn test_tear_sheet_constant_vol_and_cagr_overflow() {
        let constant = vec![0.01; 20];
        let m_const = compute_tear_sheet_metrics_impl(&constant, None, 0.0, 252.0);
        assert_eq!(
            m_const["annualized_vol"], 0.0,
            "expected exact 0.0 vol for constant returns, got {}",
            m_const["annualized_vol"]
        );
        assert!(m_const["sharpe"].is_nan());

        let long_gain = vec![0.10; 10_000];
        let m_gain = compute_tear_sheet_metrics_impl(&long_gain, None, 0.0, 252.0);
        let expected_cagr = 1.1_f64.powf(252.0) - 1.0;
        assert!(
            m_gain["cagr"].is_finite(),
            "expected finite CAGR, got {}",
            m_gain["cagr"]
        );
        assert!(
            (m_gain["cagr"] - expected_cagr).abs() / expected_cagr < 1.0e-10,
            "expected {}, got {}",
            expected_cagr,
            m_gain["cagr"]
        );
    }
}
