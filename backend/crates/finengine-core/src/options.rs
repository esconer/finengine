//! Options & Derivatives Desk compute kernels (Black-Scholes-Merton, IV, batch Greeks, payoffs).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::f64::consts::{FRAC_1_SQRT_2, PI};

/// 1 / sqrt(2 * pi)
const INV_SQRT_2PI: f64 = 0.39894228040143267793994605993438;
/// Minimum `sigma * sqrt(T)` before switching to the deterministic forward limit
/// (matches Python `derivatives_service._SIGMA_SQRT_T_MIN`).
const SIGMA_SQRT_T_MIN: f64 = 1.0e-15;

/// Cody's rational Chebyshev approximation for complementary error function `erfc(x)`.
/// Accurate to full IEEE-754 double precision (< 1.5e-16 relative error).
#[inline]
pub(crate) fn erfc_exact(x: f64) -> f64 {
    if !x.is_finite() {
        return if x.is_nan() {
            f64::NAN
        } else if x > 0.0 {
            0.0
        } else {
            2.0
        };
    }

    let z = x.abs();
    if z <= 0.46875 {
        const A: [f64; 5] = [
            3.16112374387056560e00,
            1.13864154151050156e02,
            3.77485237685302021e02,
            3.20937758913846947e03,
            1.85777706184603153e-1,
        ];
        const B: [f64; 4] = [
            2.36012909523441209e01,
            2.44024637934444173e02,
            1.28261652607737228e03,
            2.84423683343917062e03,
        ];
        let ysq = z * z;
        let mut xnum = A[4] * ysq;
        let mut xden = ysq;
        for i in 0..3 {
            xnum = (xnum + A[i]) * ysq;
            xden = (xden + B[i]) * ysq;
        }
        let erf_val = x * (xnum + A[3]) / (xden + B[3]);
        return 1.0 - erf_val;
    }

    let res = if z <= 4.0 {
        const C: [f64; 9] = [
            5.64188496988670089e-1,
            8.88314979438837594e00,
            6.61191906371416295e01,
            2.98635138197400131e02,
            8.81952221241769090e02,
            1.71204761263407058e03,
            2.05107837782607147e03,
            1.23033935479799725e03,
            2.15311535474403846e-8,
        ];
        const D: [f64; 8] = [
            1.57449261107098347e01,
            1.17693950891312499e02,
            5.37181101862009858e02,
            1.62138957456669019e03,
            3.29079923573345963e03,
            4.36261909014324716e03,
            3.43936767414372164e03,
            1.23033935480374942e03,
        ];
        let mut xnum = C[8] * z;
        let mut xden = z;
        for i in 0..7 {
            xnum = (xnum + C[i]) * z;
            xden = (xden + D[i]) * z;
        }
        let r = (xnum + C[7]) / (xden + D[7]);
        let ysq = (z * 16.0).floor() / 16.0;
        let del = (z - ysq) * (z + ysq);
        (-ysq * ysq).exp() * (-del).exp() * r
    } else if z >= 26.543 {
        0.0
    } else {
        const P: [f64; 6] = [
            3.05326634961232344e-1,
            3.60344899949804439e-1,
            1.25781726111229246e-1,
            1.60837851487422766e-2,
            6.58749161529837803e-4,
            1.63153871373020978e-2,
        ];
        const Q: [f64; 5] = [
            2.56852019228982242e00,
            1.87295284992346047e00,
            5.27905102951428412e-1,
            6.05183413124413191e-2,
            2.33520497626869185e-3,
        ];
        let ysq = 1.0 / (z * z);
        let mut xnum = P[5] * ysq;
        let mut xden = ysq;
        for i in 0..4 {
            xnum = (xnum + P[i]) * ysq;
            xden = (xden + Q[i]) * ysq;
        }
        let r = ysq * (xnum + P[4]) / (xden + Q[4]);
        let r = (0.56418958354775628695 - r) / z;
        let ysq_i = (z * 16.0).floor() / 16.0;
        let del = (z - ysq_i) * (z + ysq_i);
        (-ysq_i * ysq_i).exp() * (-del).exp() * r
    };

    if x < 0.0 {
        2.0 - res
    } else {
        res
    }
}

/// Standard normal cumulative distribution function Phi(x).
#[inline]
pub(crate) fn norm_cdf(x: f64) -> f64 {
    0.5 * erfc_exact(-x * FRAC_1_SQRT_2)
}

/// Standard normal probability density function phi(x).
#[inline]
pub(crate) fn norm_pdf(x: f64) -> f64 {
    INV_SQRT_2PI * (-0.5 * x * x).exp()
}

pub type GreeksTuple = (f64, f64, f64, f64, f64, f64);

/// Exact Black-Scholes-Merton price and Greeks:
/// `(price, delta, gamma, vega, theta, rho)`.
///
/// - `vega` is dV/dsigma (per 1.00 = 100% volatility move).
/// - `theta` is annualized dV/dt (per year).
/// - `rho` is dV/dr (per 1.00 = 100% rate move).
/// - When `t_years <= 0.0`, returns exact intrinsic value and expiry delta with zero higher Greeks.
/// - When `sigma == 0.0` and `t_years > 0.0`, returns deterministic discounted forward limit.
pub(crate) fn bs_price_greeks_impl(
    spot: f64,
    strike: f64,
    t_years: f64,
    rate: f64,
    div_yield: f64,
    sigma: f64,
    is_call: bool,
) -> Result<GreeksTuple, String> {
    if !spot.is_finite()
        || !strike.is_finite()
        || !t_years.is_finite()
        || !rate.is_finite()
        || !div_yield.is_finite()
        || !sigma.is_finite()
    {
        return Err("all BSM inputs must be finite".to_string());
    }
    if spot <= 0.0 || strike <= 0.0 {
        return Err(format!(
            "spot ({}) and strike ({}) must be strictly positive",
            spot, strike
        ));
    }
    if sigma < 0.0 {
        return Err(format!("sigma must be non-negative, got {}", sigma));
    }

    // Expiry / negative time -> intrinsic value
    if t_years <= 0.0 {
        if is_call {
            let price = (spot - strike).max(0.0);
            let delta = if spot > strike {
                1.0
            } else if spot < strike {
                0.0
            } else {
                0.5
            };
            return Ok((price, delta, 0.0, 0.0, 0.0, 0.0));
        } else {
            let price = (strike - spot).max(0.0);
            let delta = if spot < strike {
                -1.0
            } else if spot > strike {
                0.0
            } else {
                -0.5
            };
            return Ok((price, delta, 0.0, 0.0, 0.0, 0.0));
        }
    }

    let df_q = (-div_yield * t_years).exp();
    let df_r = (-rate * t_years).exp();
    if !df_q.is_finite() || !df_r.is_finite() {
        return Err("discount factors overflowed to non-finite values".to_string());
    }

    // Zero / near-zero volatility deterministic limit
    let sqrt_t = t_years.sqrt();
    let vol_sqrt_t = sigma * sqrt_t;
    let denom_gamma = spot * vol_sqrt_t;
    if sigma == 0.0
        || !vol_sqrt_t.is_finite()
        || vol_sqrt_t <= SIGMA_SQRT_T_MIN
        || !denom_gamma.is_finite()
        || denom_gamma <= 0.0
    {
        let s_disc = spot * df_q;
        let k_disc = strike * df_r;
        if is_call {
            if s_disc > k_disc {
                let price = s_disc - k_disc;
                let theta = div_yield * s_disc - rate * k_disc;
                let rho = t_years * k_disc;
                return Ok((price, df_q, 0.0, 0.0, theta, rho));
            } else if s_disc < k_disc {
                return Ok((0.0, 0.0, 0.0, 0.0, 0.0, 0.0));
            } else {
                return Ok((0.0, 0.5 * df_q, 0.0, 0.0, 0.0, 0.0));
            }
        } else if k_disc > s_disc {
            let price = k_disc - s_disc;
            let theta = rate * k_disc - div_yield * s_disc;
            let rho = -t_years * k_disc;
            return Ok((price, -df_q, 0.0, 0.0, theta, rho));
        } else if k_disc < s_disc {
            return Ok((0.0, 0.0, 0.0, 0.0, 0.0, 0.0));
        } else {
            return Ok((0.0, -0.5 * df_q, 0.0, 0.0, 0.0, 0.0));
        }
    }

    let d1 = ((spot / strike).ln() + (rate - div_yield + 0.5 * sigma * sigma) * t_years)
        / vol_sqrt_t;
    let d2 = d1 - vol_sqrt_t;

    let pdf_d1 = norm_pdf(d1);
    let gamma = (df_q * pdf_d1) / denom_gamma;
    let vega = spot * df_q * pdf_d1 * sqrt_t;

    let (price, delta, theta, rho) = if is_call {
        let nd1 = norm_cdf(d1);
        let nd2 = norm_cdf(d2);
        let p = (spot * df_q * nd1 - strike * df_r * nd2).max(0.0);
        let d = df_q * nd1;
        let th = -(spot * df_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
            - rate * strike * df_r * nd2
            + div_yield * spot * df_q * nd1;
        let rh = strike * t_years * df_r * nd2;
        (p, d, th, rh)
    } else {
        let n_neg_d1 = norm_cdf(-d1);
        let n_neg_d2 = norm_cdf(-d2);
        let p = (strike * df_r * n_neg_d2 - spot * df_q * n_neg_d1).max(0.0);
        let d = -df_q * n_neg_d1;
        let th = -(spot * df_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + rate * strike * df_r * n_neg_d2
            - div_yield * spot * df_q * n_neg_d1;
        let rh = -strike * t_years * df_r * n_neg_d2;
        (p, d, th, rh)
    };

    if !price.is_finite()
        || !delta.is_finite()
        || !gamma.is_finite()
        || !vega.is_finite()
        || !theta.is_finite()
        || !rho.is_finite()
    {
        return Err("non-finite BSM output encountered".to_string());
    }

    Ok((price, delta, gamma, vega, theta, rho))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn bs_price_greeks(
    spot: f64,
    strike: f64,
    t_years: f64,
    rate: f64,
    div_yield: f64,
    sigma: f64,
    is_call: bool,
) -> PyResult<GreeksTuple> {
    bs_price_greeks_impl(spot, strike, t_years, rate, div_yield, sigma, is_call)
        .map_err(PyValueError::new_err)
}

/// Implied volatility solver using damped Newton-Raphson with safeguarded Brent/bisection
/// fallback on bracket `[1e-6, 5.0]`. Returns `None` if inputs are non-finite or violate
/// strict no-arbitrage bounds.
pub(crate) fn implied_volatility_impl(
    market_price: f64,
    spot: f64,
    strike: f64,
    t_years: f64,
    rate: f64,
    div_yield: f64,
    is_call: bool,
) -> Option<f64> {
    if !market_price.is_finite()
        || !spot.is_finite()
        || !strike.is_finite()
        || !t_years.is_finite()
        || !rate.is_finite()
        || !div_yield.is_finite()
    {
        return None;
    }
    if market_price <= 0.0 || spot <= 0.0 || strike <= 0.0 || t_years <= 0.0 {
        return None;
    }

    let df_q = (-div_yield * t_years).exp();
    let df_r = (-rate * t_years).exp();
    if !df_q.is_finite() || !df_r.is_finite() {
        return None;
    }

    let (lower, upper) = if is_call {
        ((spot * df_q - strike * df_r).max(0.0), spot * df_q)
    } else {
        ((strike * df_r - spot * df_q).max(0.0), strike * df_r)
    };

    let bound_eps = 1.0e-12 * upper.max(1.0);
    if market_price <= lower + bound_eps || market_price >= upper - bound_eps {
        return None;
    }

    let mut lo = 1.0e-6_f64;
    let mut hi = 5.0_f64;
    let tol = 1.0e-12 * market_price.max(1.0);

    let p_lo = bs_price_greeks_impl(spot, strike, t_years, rate, div_yield, lo, is_call).ok()?.0;
    let p_hi = bs_price_greeks_impl(spot, strike, t_years, rate, div_yield, hi, is_call).ok()?.0;
    let f_lo = p_lo - market_price;
    let f_hi = p_hi - market_price;

    if f_lo.abs() <= tol {
        return Some(lo);
    }
    if f_hi.abs() <= tol {
        return Some(hi);
    }
    // Price outside achievable range on [1e-6, 5.0]
    if f_lo > 0.0 || f_hi < 0.0 {
        return None;
    }

    // Brenner-Subrahmanyam initial guess clamped inside (lo, hi)
    let init = ((2.0 * PI / t_years).sqrt() * market_price / spot).clamp(0.05, 2.0);
    let mut sigma = if init > lo && init < hi {
        init
    } else {
        0.5 * (lo + hi)
    };

    // Phase 1: Safeguarded damped Newton-Raphson with bracket narrowing
    for _ in 0..64 {
        let (price, _, _, vega, _, _) =
            bs_price_greeks_impl(spot, strike, t_years, rate, div_yield, sigma, is_call).ok()?;
        let diff = price - market_price;
        if diff.abs() <= tol {
            return Some(sigma);
        }
        if diff < 0.0 {
            lo = sigma;
        } else {
            hi = sigma;
        }
        if (hi - lo) <= 1.0e-13 * (1.0 + sigma) {
            return Some(0.5 * (lo + hi));
        }

        if vega > 1.0e-12 && vega.is_finite() {
            let raw_step = diff / vega;
            let max_step = 0.5 * (hi - lo);
            let damped = raw_step.clamp(-max_step, max_step);
            let candidate = sigma - damped;
            if candidate > lo && candidate < hi && candidate.is_finite() {
                sigma = candidate;
            } else {
                sigma = 0.5 * (lo + hi);
            }
        } else {
            sigma = 0.5 * (lo + hi);
        }
    }

    // Phase 2: Pure bisection fallback on narrowed [lo, hi]
    for _ in 0..128 {
        let mid = 0.5 * (lo + hi);
        let p_mid =
            bs_price_greeks_impl(spot, strike, t_years, rate, div_yield, mid, is_call).ok()?.0;
        let diff = p_mid - market_price;
        if diff.abs() <= tol || (hi - lo) <= 1.0e-13 * (1.0 + mid) {
            return Some(mid);
        }
        if diff < 0.0 {
            lo = mid;
        } else {
            hi = mid;
        }
    }

    let final_sigma = 0.5 * (lo + hi);
    let p_final =
        bs_price_greeks_impl(spot, strike, t_years, rate, div_yield, final_sigma, is_call).ok()?.0;
    if (p_final - market_price).abs() <= 1.0e-8 * market_price.max(1.0) {
        Some(final_sigma)
    } else {
        None
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn implied_volatility(
    market_price: f64,
    spot: f64,
    strike: f64,
    t_years: f64,
    rate: f64,
    div_yield: f64,
    is_call: bool,
) -> Option<f64> {
    implied_volatility_impl(market_price, spot, strike, t_years, rate, div_yield, is_call)
}

/// Rayon-parallel batch Black-Scholes-Merton pricing & Greeks for an option chain.
#[allow(clippy::too_many_arguments)]
pub(crate) fn option_chain_greeks_batch_impl(
    spots: &[f64],
    strikes: &[f64],
    t_years: &[f64],
    rates: &[f64],
    div_yields: &[f64],
    sigmas: &[f64],
    is_calls: &[bool],
) -> Result<Vec<GreeksTuple>, String> {
    let n = spots.len();
    if strikes.len() != n
        || t_years.len() != n
        || rates.len() != n
        || div_yields.len() != n
        || sigmas.len() != n
        || is_calls.len() != n
    {
        return Err("all option chain input vectors must have identical length".to_string());
    }
    if n == 0 {
        return Ok(Vec::new());
    }

    (0..n)
        .into_par_iter()
        .map(|i| {
            bs_price_greeks_impl(
                spots[i],
                strikes[i],
                t_years[i],
                rates[i],
                div_yields[i],
                sigmas[i],
                is_calls[i],
            )
        })
        .collect()
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn option_chain_greeks_batch(
    py: Python<'_>,
    spots: Vec<f64>,
    strikes: Vec<f64>,
    t_years: Vec<f64>,
    rates: Vec<f64>,
    div_yields: Vec<f64>,
    sigmas: Vec<f64>,
    is_calls: Vec<bool>,
) -> PyResult<Vec<GreeksTuple>> {
    py.allow_threads(|| {
        option_chain_greeks_batch_impl(
            &spots,
            &strikes,
            &t_years,
            &rates,
            &div_yields,
            &sigmas,
            &is_calls,
        )
    })
    .map_err(PyValueError::new_err)
}

/// Strategy payoff leg: `(strike, premium, qty, is_call, is_long)`.
pub type StrategyLeg = (f64, f64, f64, bool, bool);
pub type PayoffGridResult = (Vec<f64>, f64, f64, Vec<f64>);

/// Evaluate expiry PnL across `spot_grid` for a multi-leg options strategy.
/// Returns `(payoffs, max_profit, max_loss, breakevens)`.
pub(crate) fn strategy_payoff_grid_impl(
    spot_grid: &[f64],
    legs: &[StrategyLeg],
) -> Result<PayoffGridResult, String> {
    for &s in spot_grid {
        if !s.is_finite() || s < 0.0 {
            return Err(format!("spot_grid values must be finite and >= 0, got {}", s));
        }
    }
    for &(strike, premium, qty, _, _) in legs {
        if !strike.is_finite() || !premium.is_finite() || !qty.is_finite() {
            return Err("leg strike, premium, and qty must be finite".to_string());
        }
        if strike < 0.0 || qty < 0.0 {
            return Err("leg strike and qty must be non-negative".to_string());
        }
    }
    if spot_grid.is_empty() {
        return Ok((Vec::new(), 0.0, 0.0, Vec::new()));
    }

    let payoffs: Vec<f64> = spot_grid
        .iter()
        .map(|&s| {
            let mut total = 0.0_f64;
            for &(strike, premium, qty, is_call, is_long) in legs {
                let intrinsic = if is_call {
                    (s - strike).max(0.0)
                } else {
                    (strike - s).max(0.0)
                };
                let sign = if is_long { 1.0 } else { -1.0 };
                total += sign * (intrinsic - premium) * qty;
            }
            total
        })
        .collect();

    let mut max_profit = f64::NEG_INFINITY;
    let mut max_loss = f64::INFINITY;
    for &p in &payoffs {
        if p > max_profit {
            max_profit = p;
        }
        if p < max_loss {
            max_loss = p;
        }
    }

    let mut breakevens: Vec<f64> = Vec::new();
    let push_unique = |vec: &mut Vec<f64>, val: f64| {
        if val.is_finite() && !vec.iter().any(|&existing| (existing - val).abs() <= 1.0e-9) {
            vec.push(val);
        }
    };

    for i in 0..spot_grid.len() {
        let p0 = payoffs[i];
        if p0.abs() <= 1.0e-12 {
            push_unique(&mut breakevens, spot_grid[i]);
        }
        if i + 1 < spot_grid.len() {
            let p1 = payoffs[i + 1];
            if (p0 < 0.0 && p1 > 0.0) || (p0 > 0.0 && p1 < 0.0) {
                let t = -p0 / (p1 - p0);
                let be = spot_grid[i] + t * (spot_grid[i + 1] - spot_grid[i]);
                push_unique(&mut breakevens, be);
            }
        }
    }

    Ok((payoffs, max_profit, max_loss, breakevens))
}

#[pyfunction]
pub fn strategy_payoff_grid(
    spot_grid: Vec<f64>,
    legs: Vec<StrategyLeg>,
) -> PyResult<PayoffGridResult> {
    strategy_payoff_grid_impl(&spot_grid, &legs).map_err(PyValueError::new_err)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_put_call_parity_and_greeks_sign() {
        let (s, k, t, r, q, sigma) = (100.0, 105.0, 0.5, 0.06, 0.02, 0.25);
        let (c, c_delta, c_gamma, c_vega, _c_theta, c_rho) =
            bs_price_greeks_impl(s, k, t, r, q, sigma, true).unwrap();
        let (p, p_delta, p_gamma, p_vega, _p_theta, p_rho) =
            bs_price_greeks_impl(s, k, t, r, q, sigma, false).unwrap();

        let parity_rhs = s * (-q * t).exp() - k * (-r * t).exp();
        assert!(((c - p) - parity_rhs).abs() < 1.0e-12);
        assert!((c_delta - p_delta - (-q * t).exp()).abs() < 1.0e-12);
        assert!((c_gamma - p_gamma).abs() < 1.0e-12);
        assert!((c_vega - p_vega).abs() < 1.0e-12);
        assert!(c_rho > 0.0 && p_rho < 0.0);
    }

    #[test]
    fn test_bs_expiry_and_guards() {
        let (p, d, g, v, th, rh) =
            bs_price_greeks_impl(110.0, 100.0, 0.0, 0.05, 0.0, 0.2, true).unwrap();
        assert_eq!((p, d, g, v, th, rh), (10.0, 1.0, 0.0, 0.0, 0.0, 0.0));

        let (p_put, d_put, _, _, _, _) =
            bs_price_greeks_impl(90.0, 100.0, -0.1, 0.05, 0.0, 0.2, false).unwrap();
        assert_eq!((p_put, d_put), (10.0, -1.0));

        assert!(bs_price_greeks_impl(f64::NAN, 100.0, 0.5, 0.05, 0.0, 0.2, true).is_err());
        assert!(bs_price_greeks_impl(100.0, 0.0, 0.5, 0.05, 0.0, 0.2, true).is_err());
        assert!(bs_price_greeks_impl(100.0, 100.0, 0.5, 0.05, 0.0, -0.1, true).is_err());
    }

    #[test]
    fn test_implied_volatility_roundtrip_and_arbitrage_bounds() {
        for &is_call in &[true, false] {
            for &sigma in &[0.05, 0.22, 0.85, 2.5] {
                let (price, _, _, _, _, _) =
                    bs_price_greeks_impl(24000.0, 24500.0, 0.25, 0.065, 0.012, sigma, is_call)
                        .unwrap();
                let iv = implied_volatility_impl(price, 24000.0, 24500.0, 0.25, 0.065, 0.012, is_call)
                    .expect("IV must converge");
                assert!(
                    (iv - sigma).abs() < 1.0e-10,
                    "is_call={} sigma={} got iv={}",
                    is_call,
                    sigma,
                    iv
                );
            }
        }
        // Violates lower arbitrage bound (deep ITM call priced below intrinsic)
        assert!(implied_volatility_impl(5.0, 120.0, 100.0, 0.5, 0.05, 0.0, true).is_none());
        // Violates upper arbitrage bound (call priced above spot)
        assert!(implied_volatility_impl(125.0, 120.0, 100.0, 0.5, 0.05, 0.0, true).is_none());
        // Non-finite inputs
        assert!(implied_volatility_impl(f64::NAN, 100.0, 100.0, 0.5, 0.05, 0.0, true).is_none());
    }

    #[test]
    fn test_option_chain_batch_and_strategy_payoff() {
        let batch = option_chain_greeks_batch_impl(
            &[100.0, 100.0],
            &[95.0, 105.0],
            &[0.5, 0.5],
            &[0.05, 0.05],
            &[0.0, 0.0],
            &[0.2, 0.2],
            &[true, false],
        )
        .unwrap();
        assert_eq!(batch.len(), 2);
        assert!(batch[0].0 > 0.0 && batch[1].0 > 0.0);

        // Long straddle at strike 100, premium 5 each -> breakevens at 90 and 110, max loss -10
        let grid: Vec<f64> = (80..=120).map(|v| v as f64).collect();
        let legs = vec![(100.0, 5.0, 1.0, true, true), (100.0, 5.0, 1.0, false, true)];
        let (payoffs, max_p, max_l, bes) = strategy_payoff_grid_impl(&grid, &legs).unwrap();
        assert_eq!(payoffs.len(), 41);
        assert!((max_p - 10.0).abs() < 1.0e-12);
        assert!((max_l + 10.0).abs() < 1.0e-12);
        assert_eq!(bes.len(), 2);
        assert!((bes[0] - 90.0).abs() < 1.0e-9);
        assert!((bes[1] - 110.0).abs() < 1.0e-9);
    }

    #[test]
    fn test_bs_near_zero_volatility_ce4_ce5() {
        // CE4: S=1, K=1, T=1, sigma=3.118e-153, r=0, q=3.118e-153 -> delta=0.5, gamma=0.0
        let (_p4, d4, g4, v4, th4, rh4) =
            bs_price_greeks_impl(1.0, 1.0, 1.0, 0.0, 3.118e-153, 3.118e-153, true).unwrap();
        assert!((d4 - 0.5).abs() < 1.0e-12, "CE4 delta expected 0.5, got {d4}");
        assert_eq!(g4, 0.0, "CE4 gamma expected 0.0, got {g4}");
        assert_eq!(v4, 0.0);
        assert_eq!(th4, 0.0);
        assert_eq!(rh4, 0.0);

        // CE5: S=1, K=1, T=1, sigma=3.118e-153, r=0, q=0 -> gamma=0.0
        let (_p5, d5, g5, v5, th5, rh5) =
            bs_price_greeks_impl(1.0, 1.0, 1.0, 0.0, 0.0, 3.118e-153, true).unwrap();
        assert!((d5 - 0.5).abs() < 1.0e-12, "CE5 delta expected 0.5, got {d5}");
        assert_eq!(g5, 0.0, "CE5 gamma expected 0.0, got {g5}");
        assert_eq!(v5, 0.0);
        assert_eq!(th5, 0.0);
        assert_eq!(rh5, 0.0);

        // Put parity at the boundary
        let (_pp, dp, gp, _, _, _) =
            bs_price_greeks_impl(1.0, 1.0, 1.0, 0.0, 0.0, 1.0e-15, false).unwrap();
        assert!((dp + 0.5).abs() < 1.0e-12, "put delta expected -0.5, got {dp}");
        assert_eq!(gp, 0.0);
    }
}
