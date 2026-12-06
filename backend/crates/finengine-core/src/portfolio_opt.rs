//! Portfolio optimization & correlated Monte Carlo stress kernels:
//! - Hierarchical Risk Parity (`hrp_weights`)
//! - Rockafellar-Uryasev Min-CVaR via projected subgradient (`min_cvar_weights`)
//! - Rayon-parallel Cholesky-correlated multi-asset GBM stress paths (`monte_carlo_stress_paths`)

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

// ---------------------------------------------------------------------------
// 1. Hierarchical Risk Parity (López de Prado 2016)
// ---------------------------------------------------------------------------

fn cluster_variance(cov: &[Vec<f64>], items: &[usize]) -> f64 {
    let k = items.len();
    if k == 0 {
        return 0.0;
    }
    if k == 1 {
        return cov[items[0]][items[0]].max(0.0);
    }

    // Inverse-variance portfolio weights within the cluster (zero-variance safe)
    let mut inv_var = Vec::with_capacity(k);
    let mut inv_sum = 0.0_f64;
    for &idx in items {
        let v = cov[idx][idx].max(1.0e-12);
        let iv = 1.0 / v;
        inv_var.push(iv);
        inv_sum += iv;
    }
    let ivp: Vec<f64> = if inv_sum > 0.0 && inv_sum.is_finite() {
        inv_var.into_iter().map(|v| v / inv_sum).collect()
    } else {
        vec![1.0 / (k as f64); k]
    };

    let mut quad = 0.0_f64;
    for a in 0..k {
        let ia = items[a];
        let wa = ivp[a];
        for b in 0..k {
            quad += wa * cov[ia][items[b]] * ivp[b];
        }
    }
    quad.max(0.0)
}

pub(crate) fn hrp_weights_impl(cov_matrix: &[Vec<f64>]) -> Result<Vec<f64>, String> {
    let n = cov_matrix.len();
    if n == 0 {
        return Ok(Vec::new());
    }
    for (i, row) in cov_matrix.iter().enumerate() {
        if row.len() != n {
            return Err(format!(
                "cov_matrix must be square ({}x{}), row {} has length {}",
                n,
                n,
                i,
                row.len()
            ));
        }
        for (j, &v) in row.iter().enumerate() {
            if !v.is_finite() {
                return Err(format!("cov_matrix[{}][{}] is non-finite", i, j));
            }
        }
    }

    // Symmetrize and verify non-negative diagonal variances
    let mut cov = vec![vec![0.0_f64; n]; n];
    for i in 0..n {
        if cov_matrix[i][i] < -1.0e-12 {
            return Err(format!(
                "cov_matrix diagonal [{}][{}] must be non-negative, got {}",
                i, i, cov_matrix[i][i]
            ));
        }
        cov[i][i] = cov_matrix[i][i].max(0.0);
        for j in (i + 1)..n {
            let sym = 0.5 * (cov_matrix[i][j] + cov_matrix[j][i]);
            cov[i][j] = sym;
            cov[j][i] = sym;
        }
    }

    if n == 1 {
        return Ok(vec![1.0]);
    }

    // Step 1: Correlation & correlation-distance matrix d(i, j) = sqrt(0.5 * (1 - corr(i, j)))
    let stds: Vec<f64> = (0..n).map(|i| cov[i][i].sqrt()).collect();
    let total_clusters = 2 * n - 1;
    let mut dist = vec![vec![0.0_f64; total_clusters]; total_clusters];
    for i in 0..n {
        for j in (i + 1)..n {
            let corr = if stds[i] > 1.0e-15 && stds[j] > 1.0e-15 {
                (cov[i][j] / (stds[i] * stds[j])).clamp(-1.0, 1.0)
            } else {
                0.0
            };
            let d = (0.5 * (1.0 - corr)).max(0.0).sqrt();
            dist[i][j] = d;
            dist[j][i] = d;
        }
    }

    // Step 2: Agglomerative single-linkage clustering
    let mut active = vec![false; total_clusters];
    for a in active.iter_mut().take(n) {
        *a = true;
    }
    let mut children: Vec<Option<(usize, usize)>> = vec![None; total_clusters];

    for step in 0..(n - 1) {
        let mut best_d = f64::INFINITY;
        let mut best_a = 0usize;
        let mut best_b = 0usize;
        let limit = n + step;
        for a in 0..limit {
            if !active[a] {
                continue;
            }
            for b in (a + 1)..limit {
                if !active[b] {
                    continue;
                }
                let d = dist[a][b];
                if d < best_d {
                    best_d = d;
                    best_a = a;
                    best_b = b;
                }
            }
        }

        let new_id = n + step;
        children[new_id] = Some((best_a, best_b));
        active[best_a] = false;
        active[best_b] = false;
        active[new_id] = true;

        for k in 0..new_id {
            if active[k] {
                let d = dist[best_a][k].min(dist[best_b][k]);
                dist[new_id][k] = d;
                dist[k][new_id] = d;
            }
        }
    }

    // Step 3: Quasi-diagonalization via deterministic pre-order DFS
    let mut order = Vec::with_capacity(n);
    let mut stack = vec![total_clusters - 1];
    while let Some(node) = stack.pop() {
        if let Some((left, right)) = children[node] {
            stack.push(right);
            stack.push(left);
        } else {
            order.push(node);
        }
    }

    // Step 4: Recursive inverse-variance bisection
    let mut weights = vec![1.0_f64; n];
    let mut clusters: Vec<Vec<usize>> = vec![order];
    while !clusters.is_empty() {
        let mut next_clusters = Vec::new();
        for cluster in clusters {
            if cluster.len() <= 1 {
                continue;
            }
            let mid = cluster.len() / 2;
            let left = &cluster[..mid];
            let right = &cluster[mid..];
            let v_left = cluster_variance(&cov, left);
            let v_right = cluster_variance(&cov, right);
            let denom = v_left + v_right;
            let alpha = if denom > 1.0e-18 && denom.is_finite() {
                (1.0 - v_left / denom).clamp(0.0, 1.0)
            } else {
                0.5
            };
            for &idx in left {
                weights[idx] *= alpha;
            }
            for &idx in right {
                weights[idx] *= 1.0 - alpha;
            }
            if left.len() > 1 {
                next_clusters.push(left.to_vec());
            }
            if right.len() > 1 {
                next_clusters.push(right.to_vec());
            }
        }
        clusters = next_clusters;
    }

    // Final non-negativity + exact sum-to-1 normalization
    let sum_w: f64 = weights.iter().map(|&w| w.max(0.0)).sum();
    if sum_w > 0.0 && sum_w.is_finite() {
        for w in &mut weights {
            *w = w.max(0.0) / sum_w;
        }
    } else {
        let uni = 1.0 / (n as f64);
        for w in &mut weights {
            *w = uni;
        }
    }

    Ok(weights)
}

/// Compute Hierarchical Risk Parity (HRP) portfolio weights from a covariance matrix.
///
/// Uses correlation distance, single-linkage clustering, quasi-diagonalization, and
/// recursive inverse-variance bisection. Returns non-negative weights summing to 1.0.
#[pyfunction]
pub fn hrp_weights(py: Python<'_>, cov_matrix: Vec<Vec<f64>>) -> PyResult<Vec<f64>> {
    py.allow_threads(|| hrp_weights_impl(&cov_matrix))
        .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 2. Rockafellar-Uryasev Min-CVaR via Projected Subgradient onto Capped Simplex
// ---------------------------------------------------------------------------

/// Euclidean projection onto the capped simplex `{w : 0 <= w_i <= cap, sum(w) = 1}`.
fn project_capped_simplex(v: &[f64], cap: f64) -> Vec<f64> {
    let n = v.len();
    if n == 0 {
        return Vec::new();
    }
    if n == 1 {
        return vec![1.0];
    }

    let mut min_v = f64::INFINITY;
    let mut max_v = f64::NEG_INFINITY;
    for &x in v {
        if x < min_v {
            min_v = x;
        }
        if x > max_v {
            max_v = x;
        }
    }

    let mut lo = min_v - cap - 1.0;
    let mut hi = max_v + 1.0;
    for _ in 0..80 {
        let mid = 0.5 * (lo + hi);
        let mut s = 0.0_f64;
        for &x in v {
            s += (x - mid).clamp(0.0, cap);
        }
        if s > 1.0 {
            lo = mid;
        } else {
            hi = mid;
        }
        if (hi - lo) <= 1.0e-15 * (1.0 + lo.abs() + hi.abs()) {
            break;
        }
    }

    let tau = 0.5 * (lo + hi);
    let mut w: Vec<f64> = v.iter().map(|&x| (x - tau).clamp(0.0, cap)).collect();
    let s: f64 = w.iter().sum();
    if (s - 1.0).abs() > 1.0e-12 && s > 0.0 {
        for wi in &mut w {
            *wi /= s;
        }
    }
    w
}

/// Evaluate exact Rockafellar-Uryasev discrete CVaR objective and subgradient at `w`.
fn cvar_and_subgrad(returns_matrix: &[Vec<f64>], w: &[f64], confidence: f64) -> (f64, Vec<f64>) {
    let t_len = returns_matrix.len();
    let n = w.len();

    let mut losses: Vec<(f64, usize)> = Vec::with_capacity(t_len);
    for (t, row) in returns_matrix.iter().enumerate() {
        let mut port_ret = 0.0_f64;
        for j in 0..n {
            port_ret += row[j] * w[j];
        }
        losses.push((-port_ret, t));
    }
    // Sort descending by loss (largest losses first), deterministic tie-break by index
    losses.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)));

    let q = (1.0 - confidence) * (t_len as f64);
    let mut grad = vec![0.0_f64; n];

    if q <= 1.0 {
        let (worst_loss, idx) = losses[0];
        for j in 0..n {
            grad[j] = -returns_matrix[idx][j];
        }
        return (worst_loss, grad);
    }

    let m = (q.floor() as usize).min(t_len);
    let frac = (q - (m as f64)).max(0.0);

    let mut cvar_sum = 0.0_f64;
    for &(loss, idx) in losses.iter().take(m) {
        cvar_sum += loss;
        let row = &returns_matrix[idx];
        for j in 0..n {
            grad[j] -= row[j];
        }
    }
    if m < t_len && frac > 0.0 {
        let (loss, idx) = losses[m];
        cvar_sum += frac * loss;
        let row = &returns_matrix[idx];
        for j in 0..n {
            grad[j] -= frac * row[j];
        }
    }

    let inv_q = 1.0 / q;
    for g in &mut grad {
        *g *= inv_q;
    }
    (cvar_sum * inv_q, grad)
}

pub(crate) fn min_cvar_weights_impl(
    returns_matrix: &[Vec<f64>],
    confidence: f64,
    max_weight: f64,
    n_iters: usize,
) -> Result<Vec<f64>, String> {
    if returns_matrix.is_empty() {
        return Err("returns_matrix must be non-empty".to_string());
    }
    let n = returns_matrix[0].len();
    if n == 0 {
        return Err("returns_matrix must have at least 1 asset column".to_string());
    }
    for (t, row) in returns_matrix.iter().enumerate() {
        if row.len() != n {
            return Err(format!(
                "returns_matrix row {} has length {}, expected {}",
                t,
                row.len(),
                n
            ));
        }
        for (j, &v) in row.iter().enumerate() {
            if !v.is_finite() {
                return Err(format!("returns_matrix[{}][{}] is non-finite", t, j));
            }
        }
    }
    if !confidence.is_finite() || confidence <= 0.0 || confidence >= 1.0 {
        return Err(format!(
            "confidence must be finite and strictly in (0, 1), got {}",
            confidence
        ));
    }
    if !max_weight.is_finite() || max_weight <= 0.0 {
        return Err(format!(
            "max_weight must be finite and > 0, got {}",
            max_weight
        ));
    }
    let cap = max_weight.min(1.0);
    if cap * (n as f64) < 1.0 - 1.0e-12 {
        return Err(format!(
            "infeasible capped simplex: n_assets ({}) * max_weight ({}) < 1.0",
            n, cap
        ));
    }
    if n == 1 {
        return Ok(vec![1.0]);
    }

    let mut w = vec![1.0 / (n as f64); n];
    if n_iters == 0 {
        return Ok(w);
    }

    let (mut best_cvar, mut grad) = cvar_and_subgrad(returns_matrix, &w, confidence);
    let mut best_w = w.clone();

    for iter in 0..n_iters {
        let g_norm = grad.iter().map(|&g| g * g).sum::<f64>().sqrt();
        if g_norm > 1.0e-15 && g_norm.is_finite() {
            let step = 0.5 / ((iter as f64) + 1.0).sqrt();
            let scale = step / g_norm;
            let cand: Vec<f64> = w
                .iter()
                .zip(grad.iter())
                .map(|(&wi, &gi)| wi - scale * gi)
                .collect();
            w = project_capped_simplex(&cand, cap);
        }
        let (cvar_val, next_grad) = cvar_and_subgrad(returns_matrix, &w, confidence);
        if cvar_val.is_finite() && cvar_val < best_cvar {
            best_cvar = cvar_val;
            best_w = w.clone();
        }
        grad = next_grad;
    }

    Ok(best_w)
}

/// Optimize Rockafellar-Uryasev Minimum-CVaR portfolio weights via projected subgradient
/// descent onto the capped simplex `{0 <= w_i <= max_weight, sum(w) == 1}`.
#[pyfunction]
pub fn min_cvar_weights(
    py: Python<'_>,
    returns_matrix: Vec<Vec<f64>>,
    confidence: f64,
    max_weight: f64,
    n_iters: usize,
) -> PyResult<Vec<f64>> {
    py.allow_threads(|| min_cvar_weights_impl(&returns_matrix, confidence, max_weight, n_iters))
        .map_err(PyValueError::new_err)
}

// ---------------------------------------------------------------------------
// 3. Rayon-parallel Correlated Multi-Asset GBM Monte Carlo Stress Paths
// ---------------------------------------------------------------------------

/// Deterministic SplitMix64 PRNG step.
#[inline]
fn splitmix64_next(state: &mut u64) -> u64 {
    *state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = *state;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

/// Derive an independent per-path SplitMix64 seed using a mixing multiplier
/// distinct from the SplitMix64 Weyl increment (`0x9E37_79B9_7F4A_7C15`) so
/// consecutive paths never step onto overlapping subsequences.
#[inline]
fn path_rng_seed(seed: u64, path_idx: usize) -> u64 {
    let mut state = seed ^ (path_idx as u64).wrapping_mul(0xD1B5_4A32_D192_ED03);
    splitmix64_next(&mut state)
}

/// Uniform f64 strictly in (0, 1) from SplitMix64.
#[inline]
fn splitmix64_uniform01(state: &mut u64) -> f64 {
    let bits = splitmix64_next(state) >> 11;
    ((bits as f64) + 0.5) * (1.0 / ((1u64 << 53) as f64))
}

/// PSD-safe lower-triangular Cholesky factor `L` such that `L L^T ≈ cov` (with
/// progressive diagonal jitter if `cov` is singular / near-PSD).
fn cholesky_psd_safe(cov: &[Vec<f64>]) -> Result<Vec<Vec<f64>>, String> {
    let n = cov.len();
    let mut max_diag = 1.0_f64;
    for (i, row) in cov.iter().enumerate() {
        if row[i].abs() > max_diag {
            max_diag = row[i].abs();
        }
    }

    const JITTERS: [f64; 8] = [0.0, 1.0e-12, 1.0e-10, 1.0e-8, 1.0e-6, 1.0e-5, 1.0e-4, 1.0e-3];
    for &jit_rel in &JITTERS {
        let jitter = jit_rel * max_diag;
        let mut l = vec![vec![0.0_f64; n]; n];
        let mut ok = true;
        for i in 0..n {
            for j in 0..=i {
                let mut sum = cov[i][j];
                if i == j {
                    sum += jitter;
                }
                for k in 0..j {
                    sum -= l[i][k] * l[j][k];
                }
                if i == j {
                    if sum > 0.0 && sum.is_finite() {
                        l[i][j] = sum.sqrt();
                    } else if sum >= -1.0e-15 * max_diag && jit_rel > 0.0 {
                        l[i][j] = 0.0;
                    } else {
                        ok = false;
                        break;
                    }
                } else if l[j][j] > 0.0 {
                    l[i][j] = sum / l[j][j];
                } else {
                    l[i][j] = 0.0;
                }
            }
            if !ok {
                break;
            }
        }
        if ok {
            return Ok(l);
        }
    }
    Err("cov_matrix is not positive semi-definite".to_string())
}

#[inline]
fn linear_quantile(sorted: &[f64], q: f64) -> f64 {
    let n = sorted.len();
    if n == 0 {
        return 0.0;
    }
    if n == 1 {
        return sorted[0];
    }
    let pos = q.clamp(0.0, 1.0) * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    let frac = pos - (lo as f64);
    sorted[lo] * (1.0 - frac) + sorted[hi] * frac
}

pub(crate) fn monte_carlo_stress_paths_impl(
    weights: &[f64],
    mean_returns: &[f64],
    cov_matrix: &[Vec<f64>],
    n_paths: usize,
    horizon_days: usize,
    seed: u64,
) -> Result<(f64, f64, f64, f64, f64, f64), String> {
    let n = weights.len();
    if n == 0 {
        return Err("weights must be non-empty".to_string());
    }
    if mean_returns.len() != n {
        return Err(format!(
            "mean_returns length ({}) does not match weights length ({})",
            mean_returns.len(),
            n
        ));
    }
    if cov_matrix.len() != n || cov_matrix.iter().any(|r| r.len() != n) {
        return Err(format!("cov_matrix must be square ({}x{})", n, n));
    }
    if weights.iter().any(|v| !v.is_finite())
        || mean_returns.iter().any(|v| !v.is_finite())
        || cov_matrix
            .iter()
            .any(|row| row.iter().any(|v| !v.is_finite()))
    {
        return Err("weights, mean_returns, and cov_matrix must all be finite".to_string());
    }
    if n_paths == 0 {
        return Err("n_paths must be >= 1".to_string());
    }
    if horizon_days == 0 {
        return Ok((0.0, 0.0, 0.0, 0.0, 0.0, 0.0));
    }

    // Symmetrize covariance matrix
    let mut cov = vec![vec![0.0_f64; n]; n];
    for i in 0..n {
        if cov_matrix[i][i] < -1.0e-12 {
            return Err(format!(
                "cov_matrix diagonal [{}][{}] must be non-negative, got {}",
                i, i, cov_matrix[i][i]
            ));
        }
        cov[i][i] = cov_matrix[i][i].max(0.0);
        for j in (i + 1)..n {
            let sym = 0.5 * (cov_matrix[i][j] + cov_matrix[j][i]);
            cov[i][j] = sym;
            cov[j][i] = sym;
        }
    }

    let chol = cholesky_psd_safe(&cov)?;
    let h_f = horizon_days as f64;
    let sqrt_h = h_f.sqrt();
    let drifts: Vec<f64> = (0..n)
        .map(|i| (mean_returns[i] - 0.5 * cov[i][i]) * h_f)
        .collect();
    if drifts.iter().any(|v| !v.is_finite()) {
        return Err("drifts overflowed to non-finite values".to_string());
    }

    let mut terminal_returns: Vec<f64> = (0..n_paths)
        .into_par_iter()
        .map(|p| {
            let mut rng = path_rng_seed(seed, p);
            let mut z = vec![0.0_f64; n];
            let mut k = 0usize;
            while k < n {
                let u1 = splitmix64_uniform01(&mut rng);
                let u2 = splitmix64_uniform01(&mut rng);
                let r = (-2.0 * u1.ln()).sqrt();
                let theta = 2.0 * std::f64::consts::PI * u2;
                z[k] = r * theta.cos();
                if k + 1 < n {
                    z[k + 1] = r * theta.sin();
                }
                k += 2;
            }

            let mut port_ret = 0.0_f64;
            for i in 0..n {
                let mut shock = 0.0_f64;
                for j in 0..=i {
                    shock += chol[i][j] * z[j];
                }
                let log_ret = drifts[i] + sqrt_h * shock;
                if !log_ret.is_finite() || log_ret > 709.0 {
                    return f64::NAN;
                }
                let asset_ret = log_ret.exp() - 1.0;
                port_ret += weights[i] * asset_ret;
                if !port_ret.is_finite() {
                    return f64::NAN;
                }
            }
            port_ret
        })
        .collect();

    if terminal_returns.iter().any(|v| !v.is_finite()) {
        return Err("simulated terminal returns overflowed to non-finite values".to_string());
    }

    terminal_returns.sort_by(|a, b| a.total_cmp(b));

    let p5 = linear_quantile(&terminal_returns, 0.05);
    let p25 = linear_quantile(&terminal_returns, 0.25);
    let p50 = linear_quantile(&terminal_returns, 0.50);
    let p75 = linear_quantile(&terminal_returns, 0.75);
    let p95 = linear_quantile(&terminal_returns, 0.95);

    let mut tail_sum = 0.0_f64;
    let mut tail_count = 0usize;
    for &r in &terminal_returns {
        if r <= p5 {
            tail_sum += r;
            tail_count += 1;
        } else {
            break;
        }
    }
    let es95 = if tail_count > 0 {
        tail_sum / (tail_count as f64)
    } else {
        p5
    };

    if !(p5.is_finite()
        && p25.is_finite()
        && p50.is_finite()
        && p75.is_finite()
        && p95.is_finite()
        && es95.is_finite())
    {
        return Err("simulated quantile outputs overflowed to non-finite values".to_string());
    }

    Ok((p5, p25, p50, p75, p95, es95))
}

/// Simulate rayon-parallel Cholesky-correlated multi-asset GBM terminal portfolio returns
/// and return `(p5, p25, p50, p75, p95, expected_shortfall_95)`.
///
/// Uses a deterministic per-path SplitMix64 PRNG seeded by `seed` and PSD-safe Cholesky
/// decomposition with diagonal jitter fallback.
#[pyfunction]
pub fn monte_carlo_stress_paths(
    py: Python<'_>,
    weights: Vec<f64>,
    mean_returns: Vec<f64>,
    cov_matrix: Vec<Vec<f64>>,
    n_paths: usize,
    horizon_days: usize,
    seed: u64,
) -> PyResult<(f64, f64, f64, f64, f64, f64)> {
    py.allow_threads(|| {
        monte_carlo_stress_paths_impl(
            &weights,
            &mean_returns,
            &cov_matrix,
            n_paths,
            horizon_days,
            seed,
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
    fn test_hrp_weights_single_uncorrelated_and_zero_var() {
        // 1-asset
        assert_eq!(hrp_weights_impl(&[vec![0.04]]).unwrap(), vec![1.0]);

        // 2 uncorrelated assets -> exact inverse variance
        let cov = vec![vec![0.01, 0.0], vec![0.0, 0.04]];
        let w = hrp_weights_impl(&cov).unwrap();
        assert_eq!(w.len(), 2);
        assert!((w[0] - 0.8).abs() < 1.0e-12, "w={:?}", w);
        assert!((w[1] - 0.2).abs() < 1.0e-12, "w={:?}", w);

        // Zero-variance asset handled cleanly
        let cov_zero = vec![
            vec![0.0, 0.0, 0.0],
            vec![0.0, 0.04, 0.01],
            vec![0.0, 0.01, 0.09],
        ];
        let wz = hrp_weights_impl(&cov_zero).unwrap();
        assert_eq!(wz.len(), 3);
        assert!(wz.iter().all(|v| v.is_finite() && *v >= 0.0));
        assert!((wz.iter().sum::<f64>() - 1.0).abs() < 1.0e-12);

        // Invalid inputs
        assert!(hrp_weights_impl(&[vec![0.01, 0.0], vec![0.0]]).is_err());
        assert!(hrp_weights_impl(&[vec![-0.01]]).is_err());
        assert!(hrp_weights_impl(&[vec![f64::NAN]]).is_err());
    }

    #[test]
    fn test_min_cvar_weights_prefers_safer_asset_and_respects_cap() {
        // Asset 0: steady small returns; Asset 1: severe crash days
        let mut ret = Vec::with_capacity(100);
        for t in 0..100 {
            let r0 = if t % 10 == 0 { -0.005 } else { 0.001 };
            let r1 = if t % 10 == 0 { -0.15 } else { 0.005 };
            ret.push(vec![r0, r1]);
        }
        let w = min_cvar_weights_impl(&ret, 0.95, 0.75, 200).unwrap();
        assert_eq!(w.len(), 2);
        assert!((w.iter().sum::<f64>() - 1.0).abs() < 1.0e-9);
        assert!(w.iter().all(|&wi| wi >= -1.0e-12 && wi <= 0.75 + 1.0e-9));
        assert!(w[0] > 0.70, "expected safer asset near cap 0.75, got {:?}", w);

        // Infeasible cap rejected
        assert!(min_cvar_weights_impl(&ret, 0.95, 0.4, 50).is_err());
        assert!(min_cvar_weights_impl(&ret, 1.0, 0.8, 50).is_err());
    }

    #[test]
    fn test_monte_carlo_stress_paths_determinism_and_psd() {
        let weights = vec![0.6, 0.4];
        let means = vec![0.0005, 0.0003];
        // Singular rank-1 PSD covariance matrix (perfect correlation)
        let cov_psd = vec![vec![0.0004, 0.0002], vec![0.0002, 0.0001]];

        let r1 = monte_carlo_stress_paths_impl(&weights, &means, &cov_psd, 2000, 21, 42).unwrap();
        let r2 = monte_carlo_stress_paths_impl(&weights, &means, &cov_psd, 2000, 21, 42).unwrap();
        assert_eq!(r1, r2, "same seed must produce identical results");
        let (p5, p25, p50, p75, p95, es95) = r1;
        assert!(es95 <= p5 + 1.0e-12);
        assert!(p5 <= p25 && p25 <= p50 && p50 <= p75 && p75 <= p95);

        // Zero horizon -> all zeros
        let z = monte_carlo_stress_paths_impl(&weights, &means, &cov_psd, 100, 0, 7).unwrap();
        assert_eq!(z, (0.0, 0.0, 0.0, 0.0, 0.0, 0.0));

        // Invalid inputs
        assert!(monte_carlo_stress_paths_impl(&weights, &means, &cov_psd, 0, 21, 1).is_err());
        assert!(monte_carlo_stress_paths_impl(&[f64::NAN, 0.5], &means, &cov_psd, 10, 5, 1).is_err());
    }

    #[test]
    fn test_monte_carlo_path_rng_seeds_no_weyl_overlap() {
        // Verify path 2's initial draws do not repeat path 0's 3rd/4th draws.
        let seed = 42u64;
        let mut s0 = path_rng_seed(seed, 0);
        let _p0_0 = splitmix64_uniform01(&mut s0);
        let _p0_1 = splitmix64_uniform01(&mut s0);
        let p0_2 = splitmix64_uniform01(&mut s0);
        let p0_3 = splitmix64_uniform01(&mut s0);

        let mut s2 = path_rng_seed(seed, 2);
        let p2_0 = splitmix64_uniform01(&mut s2);
        let p2_1 = splitmix64_uniform01(&mut s2);
        assert_ne!(p2_0, p0_2);
        assert_ne!(p2_1, p0_3);

        let mut s1 = path_rng_seed(seed, 1);
        let p1_0 = splitmix64_uniform01(&mut s1);
        assert_ne!(p1_0, _p0_1);
    }

    #[test]
    fn test_monte_carlo_stress_paths_overflow_guard() {
        let weights = vec![1.0];
        let extreme_means = vec![1000.0];
        let cov = vec![vec![0.0001]];
        assert!(
            monte_carlo_stress_paths_impl(&weights, &extreme_means, &cov, 100, 1, 42).is_err(),
            "extreme drift causing exp overflow must return Err"
        );
    }
}
