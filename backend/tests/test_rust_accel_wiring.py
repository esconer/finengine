"""Targeted unit tests verifying production wiring of `app.services.rust_accel`
across Monte Carlo GBM, Tail Dependence Matrix, Pairwise Correlation Bootstrap,
and Ledger XIRR, including < 1e-12 numerical parity, refusal semantics, and
automatic Python fallback when Rust is unavailable.
"""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

from app.services import monte_carlo_service as mc
from app.services import rust_accel
from app.services.analytics_engine import pairwise_average_correlation_statistics
from app.services.ledger_service import _solve_xirr_rate
from app.services.tail_risk_service import (
    TAIL_DEPENDENCE_NON_FINITE_LEG,
    TAIL_DEPENDENCE_T_FIT_FAILED,
    TAIL_DEPENDENCE_ZERO_DISPERSION,
    TailRiskService,
)

TOL = 1e-12


class TestMonteCarloRustWiring:
    def test_simulate_goal_gbm_dispatches_to_rust_and_matches_python_fallback(self) -> None:
        rng = np.random.default_rng(42)
        returns = pd.Series(
            rng.normal(0.0005, 0.012, 260),
            index=pd.bdate_range("2025-01-01", periods=260),
        )

        with patch.object(
            rust_accel,
            "simulate_gbm_checkpoints",
            wraps=rust_accel.simulate_gbm_checkpoints,
        ) as spy:
            rs_payload = mc.simulate_goal(
                returns, 100_000.0, 130_000.0, 2.0, method="gbm", num_paths=400, seed=123
            )
            assert spy.call_count >= 1

        with patch.object(rust_accel, "HAS_RUST_CORE", False):
            py_payload = mc.simulate_goal(
                returns, 100_000.0, 130_000.0, 2.0, method="gbm", num_paths=400, seed=123
            )

        assert rs_payload == py_payload

        # Raw checkpoint parity < 1e-12 with identical RNG seed
        mu, sigma, daily = mc._calibrate(returns)
        rs_term, rs_cp, _, _ = mc._simulate_bounded_checkpoints(
            mu, sigma, daily, 100_000.0, 2.0, 400, "gbm", np.random.default_rng(999)
        )
        with patch.object(rust_accel, "HAS_RUST_CORE", False):
            py_term, py_cp, _, _ = mc._simulate_bounded_checkpoints(
                mu, sigma, daily, 100_000.0, 2.0, 400, "gbm", np.random.default_rng(999)
            )
        rel_term = np.max(np.abs(rs_term - py_term) / np.maximum(np.abs(py_term), 1.0))
        rel_cp = np.max(np.abs(rs_cp - py_cp) / np.maximum(np.abs(py_cp), 1.0))
        assert rel_term < TOL
        assert rel_cp < TOL


class TestTailRiskRustWiring:
    def test_tail_dependence_matrix_dispatches_to_rust_and_preserves_refusal_priority(self) -> None:
        rng = np.random.default_rng(2026)
        n = 150
        base = rng.standard_t(df=4.0, size=n) * 0.01
        real_a = base + rng.normal(0.0, 0.005, size=n)
        real_b = 0.8 * base + rng.normal(0.0, 0.005, size=n)
        inf_leg = real_a.copy()
        inf_leg[10] = np.inf
        flat_leg = np.full(n, 0.004)
        df = pd.DataFrame(
            {"A": real_a, "B": real_b, "INF": inf_leg, "FLAT": flat_leg}
        )

        with patch.object(
            rust_accel,
            "bivariate_tail_dependence_matrix",
            wraps=rust_accel.bivariate_tail_dependence_matrix,
        ) as spy:
            rs_out = TailRiskService.calculate_tail_dependence_matrix(df)
            assert spy.call_count == 1

        with patch.object(rust_accel, "_rust_core", None), patch.object(
            rust_accel, "HAS_RUST_CORE", False
        ):
            py_out = TailRiskService.calculate_tail_dependence_matrix(df)

        assert rs_out == py_out

        # Exact 3-token priority: non_finite_leg > zero_dispersion_leg > marginal_t_fit_failed
        by_pair = {tuple(e["pair"]): e["reason"] for e in rs_out["unmeasurable_pairs"]}
        assert by_pair[("INF", "FLAT")] == TAIL_DEPENDENCE_NON_FINITE_LEG
        assert by_pair[("A", "INF")] == TAIL_DEPENDENCE_NON_FINITE_LEG
        assert by_pair[("A", "FLAT")] == TAIL_DEPENDENCE_ZERO_DISPERSION

        # Verify marginal_t_fit_failed when marginal t.fit raises
        with patch("app.services.tail_risk_service.stats.t.fit", side_effect=RuntimeError("boom")):
            failed_out = TailRiskService.calculate_tail_dependence_matrix(df[["A", "B"]])
        assert failed_out["unmeasurable_pairs"] == [
            {"pair": ["A", "B"], "reason": TAIL_DEPENDENCE_T_FIT_FAILED}
        ]
        assert failed_out["matrix"][0][1] is None

        # Verify < 1e-12 parity with calculate_bivariate_tail_dependence
        lam_bi, rho_bi, nu_bi, reason_bi = TailRiskService.calculate_bivariate_tail_dependence(
            df["A"], df["B"]
        )
        assert reason_bi is None
        assert lam_bi is not None and rho_bi is not None and nu_bi is not None
        assert abs(rs_out["matrix"][0][1] - round(lam_bi, 4)) < TOL


class TestAnalyticsEngineRustWiring:
    def test_pairwise_avg_corr_dispatches_to_rust_and_preserves_nan_and_constant_guards(self) -> None:
        rng = np.random.default_rng(77)
        n_rows, n_draws, n_cols = 50, 40, 5
        factor = rng.normal(0.0, 0.015, size=(n_rows, 1))
        vals = 0.6 * factor + rng.normal(0.0, 0.01, size=(n_rows, n_cols))
        vals[:20, 3] = np.nan  # late-listed leg
        vals[:, 4] = 0.004  # constant leg
        idx = rng.integers(0, n_rows, size=(n_draws, n_rows))
        block = np.transpose(vals[idx], (1, 0, 2))  # (rows, draws, cols)

        fn = pairwise_average_correlation_statistics()["avg_pairwise_correlation"]
        with patch.object(
            rust_accel,
            "pairwise_avg_corr_bootstrap",
            wraps=rust_accel.pairwise_avg_corr_bootstrap,
        ) as spy:
            rs_res = fn(block)
            assert spy.call_count >= 1

        with patch.object(rust_accel, "HAS_RUST_CORE", False):
            py_res = fn(block)

        assert np.array_equal(np.isnan(rs_res), np.isnan(py_res))
        assert np.max(np.abs(rs_res - py_res)) < TOL

        # All-constant block must return NaN on both paths
        const_block = np.full((30, 3, 3), 0.001, dtype=float)
        assert np.isnan(fn(const_block)).all()
        with patch.object(rust_accel, "HAS_RUST_CORE", False):
            assert np.isnan(fn(const_block)).all()


class TestLedgerXirrRustWiring:
    def test_solve_xirr_rate_dispatches_to_rust_matches_python_and_refuses_invalid(self) -> None:
        d0 = date(2023, 1, 1)
        flows = [
            (d0, -100_000.0),
            (d0 + timedelta(days=180), -25_000.0),
            (d0 + timedelta(days=365), 15_000.0),
            (d0 + timedelta(days=730), 142_500.0),
        ]

        with patch.object(
            rust_accel,
            "compute_xirr",
            wraps=rust_accel.compute_xirr,
        ) as spy:
            rs_rate = _solve_xirr_rate(flows)
            assert spy.call_count == 1

        with patch.object(rust_accel, "HAS_RUST_CORE", False):
            py_rate = _solve_xirr_rate(flows)

        assert rs_rate is not None and py_rate is not None
        assert abs(rs_rate - py_rate) < TOL

        # Honest None refusals on degenerate inputs
        assert _solve_xirr_rate([(d0, -100.0)]) is None
        assert _solve_xirr_rate([(d0, -100.0), (d0 + timedelta(days=30), -50.0)]) is None
        assert _solve_xirr_rate([(d0, -100.0), (d0, 120.0)]) is None
        assert _solve_xirr_rate([(d0, -100.0), (d0 + timedelta(days=365), float("nan"))]) is None
        assert _solve_xirr_rate([(d0, -100.0), (d0 + timedelta(days=365), float("inf"))]) is None
