"""Wave 3 acceptance tests for W3-COV-OPT:
1. Shrinkage covariance (Ledoit-Wolf & OAS) in _as_matrices() and optimize()
2. Idzorek (2005) per-view confidence calibration in Black-Litterman
3. Fast HiGHS LP solver with truthful solver attribution and fallback in _min_cvar()
"""

from __future__ import annotations

import cvxpy as cp
import numpy as np
import pandas as pd
import pytest
from sklearn.covariance import OAS, LedoitWolf

from app.services import optimization_service as opt


def _make_returns(n_days: int = 250, n_assets: int = 6, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    factor = rng.normal(0.0004, 0.01, size=(n_days, 1))
    idio = rng.normal(0.0001, 0.012, size=(n_days, n_assets))
    data = factor + idio
    cols = [f"A{i:02d}" for i in range(n_assets)]
    return pd.DataFrame(data, columns=cols)


# ===========================================================================
# 1. Shrinkage Covariance (Ledoit-Wolf & OAS)
# ===========================================================================
class TestShrinkageCovariance:
    def test_sample_default_unchanged_and_surfaces_metadata(self):
        rets = _make_returns()
        res = opt.optimize(rets, "min_vol", include_uncertainty=False)
        assert res["cov_estimator"] == "sample"
        assert res["cov_shrinkage"] is None

    @pytest.mark.parametrize("estimator,sk_cls", [("ledoit_wolf", LedoitWolf), ("oas", OAS)])
    def test_shrinkage_matches_sklearn_and_is_psd(self, estimator, sk_cls):
        rets = _make_returns(n_days=80, n_assets=10, seed=7)
        # Inject a NaN row to verify finite-row alignment
        rets.iloc[5, 2] = np.nan

        mu, cov, assets = opt._as_matrices(rets, cov_estimator=estimator)
        assert assets == list(rets.columns)
        assert mu.shape == (10,)
        assert cov.shape == (10, 10)

        clean = rets.dropna(how="any").to_numpy(dtype=float)
        fitted = sk_cls().fit(clean)
        expected_cov = opt._nearest_psd(fitted.covariance_ * opt.TRADING_DAYS)
        assert np.allclose(cov, expected_cov, atol=1e-10)
        eigvals = np.linalg.eigvalsh(cov)
        assert float(eigvals[0]) >= -1e-12

        res = opt.optimize(
            rets, "min_vol", cov_estimator=estimator, include_uncertainty=False
        )
        assert res["cov_estimator"] == estimator
        assert isinstance(res["cov_shrinkage"], float)
        assert 0.0 <= res["cov_shrinkage"] <= 1.0
        assert res["cov_shrinkage"] == pytest.approx(float(fitted.shrinkage_), abs=1e-10)
        assert sum(res["weights"].values()) == pytest.approx(1.0, abs=1e-4)

    def test_shrinkage_reduces_condition_number_in_small_sample(self):
        rets = _make_returns(n_days=25, n_assets=20, seed=99)
        _, cov_sample, _ = opt._as_matrices(rets, cov_estimator="sample")
        _, cov_lw, _ = opt._as_matrices(rets, cov_estimator="ledoit_wolf")
        _, cov_oas, _ = opt._as_matrices(rets, cov_estimator="oas")
        assert np.linalg.cond(cov_lw) < np.linalg.cond(cov_sample)
        assert np.linalg.cond(cov_oas) < np.linalg.cond(cov_sample)

    def test_invalid_cov_estimator_raises_value_error(self):
        rets = _make_returns()
        with pytest.raises(ValueError, match="cov_estimator"):
            opt._as_matrices(rets, cov_estimator="invalid_method")
        with pytest.raises(ValueError, match="cov_estimator"):
            opt.optimize(rets, "min_vol", cov_estimator="invalid_method", include_uncertainty=False)


# ===========================================================================
# 2. Idzorek (2005) Per-View Confidence for Black-Litterman
# ===========================================================================
class TestIdzorekBlackLittermanConfidence:
    def test_confidence_limits_converge_to_view_and_prior(self):
        rets = _make_returns(n_days=250, n_assets=5, seed=11)
        _, cov, _ = opt._as_matrices(rets)
        n = cov.shape[0]
        w_mkt = np.ones(n) / n
        pi = 2.5 * (cov @ w_mkt)
        P = np.zeros((1, n))
        P[0, 0] = 1.0
        Q = np.array([0.25])
        tau = 0.05

        # c_k = 1.0 => mu_bl[0] -> Q[0]
        mu_certain, _ = opt._black_litterman_posterior(
            cov, pi, P, Q, tau, confidences=np.array([1.0])
        )
        assert mu_certain[0] == pytest.approx(float(Q[0]), abs=1e-5)

        # c_k -> 0+ => mu_bl -> pi
        mu_uncertain, _ = opt._black_litterman_posterior(
            cov, pi, P, Q, tau, confidences=np.array([1e-8])
        )
        assert np.allclose(mu_uncertain, pi, atol=1e-6)

        # c_k = 0.5 => (1 - 0.5) / 0.5 = 1.0 => exact He-Litterman
        mu_half, cov_half = opt._black_litterman_posterior(
            cov, pi, P, Q, tau, confidences=np.array([0.5])
        )
        mu_hl, cov_hl = opt._black_litterman_posterior(cov, pi, P, Q, tau)
        assert np.allclose(mu_half, mu_hl, atol=1e-10)
        assert np.allclose(cov_half, cov_hl, atol=1e-10)

    def test_higher_confidence_tilts_weights_more_strongly(self):
        rets = _make_returns(n_days=250, n_assets=5, seed=19)
        views = {"A00": 0.25}
        res_low = opt.optimize(
            rets,
            "black_litterman",
            views=views,
            view_confidences={"A00": 0.1},
            include_uncertainty=False,
        )
        res_high = opt.optimize(
            rets,
            "black_litterman",
            views=views,
            view_confidences={"A00": 0.95},
            include_uncertainty=False,
        )
        assert res_high["weights"]["A00"] > res_low["weights"]["A00"]

    @pytest.mark.parametrize("bad_conf", [0.0, -0.2, 1.01, float("nan"), float("inf")])
    def test_invalid_view_confidence_raises_value_error(self, bad_conf):
        rets = _make_returns(n_days=100, n_assets=4, seed=3)
        with pytest.raises(ValueError, match="confidence"):
            opt.optimize(
                rets,
                "black_litterman",
                views={"A00": 0.15},
                view_confidences={"A00": bad_conf},
                include_uncertainty=False,
            )


# ===========================================================================
# 3. Fast HiGHS LP Solver for _min_cvar
# ===========================================================================
class TestMinCvarHighsSolver:
    def test_min_cvar_highs_exact_parity_with_clarabel(self):
        rets = _make_returns(n_days=300, n_assets=8, seed=23)
        solver_h: list[str] = []
        solver_c: list[str] = []
        w_highs = opt._min_cvar(
            rets, beta=0.95, use_rust=False, solver_used=solver_h, lp_solver="highs"
        )
        w_clarabel = opt._min_cvar(
            rets, beta=0.95, use_rust=False, solver_used=solver_c, lp_solver="clarabel"
        )
        assert solver_h == ["cvxpy/highs"]
        assert solver_c == ["cvxpy/clarabel"]
        assert np.allclose(w_highs, w_clarabel, atol=1e-5)

        res_h = opt.optimize(
            rets, "min_cvar", beta=0.95, lp_solver="highs", include_uncertainty=False
        )
        assert res_h["solver"] == "cvxpy/highs"
        assert res_h["problem_status"] == "optimal"

        # Default optimize() uses HiGHS LP solver for min_cvar
        res_default = opt.optimize(rets, "min_cvar", beta=0.95, include_uncertainty=False)
        assert res_default["solver"] == "cvxpy/highs"

    def test_min_cvar_highs_falls_back_to_clarabel_on_solver_error(self, monkeypatch):
        rets = _make_returns(n_days=120, n_assets=5, seed=31)
        orig_solve = cp.Problem.solve

        def fail_highs(self, *args, **kwargs):
            if kwargs.get("solver") == cp.HIGHS:
                raise cp.error.SolverError("Simulated HiGHS failure")
            return orig_solve(self, *args, **kwargs)

        monkeypatch.setattr(cp.Problem, "solve", fail_highs)
        solver_used: list[str] = []
        w = opt._min_cvar(
            rets, beta=0.95, use_rust=False, solver_used=solver_used, lp_solver="highs"
        )
        assert solver_used == ["cvxpy/clarabel"]
        assert float(w.sum()) == pytest.approx(1.0, abs=1e-5)
