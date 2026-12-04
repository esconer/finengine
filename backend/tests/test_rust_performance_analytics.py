"""Differential & edge-case tests for Rust `performance.rs` kernels and `rust_accel` wrappers."""

from __future__ import annotations

import math

import numpy as np
import pytest

from app.services import rust_accel


def _assert_close_or_both_nan(a: float, b: float, *, abs_tol: float = 1e-12, rel_tol: float = 1e-11) -> None:
    if math.isnan(a) and math.isnan(b):
        return
    assert math.isfinite(a) and math.isfinite(b), f"Mismatch: {a!r} vs {b!r}"
    assert a == pytest.approx(b, abs=abs_tol, rel=rel_tol), f"Mismatch: {a!r} vs {b!r}"


class TestDrawdownSeries:
    def test_standard_parity_and_invariants(self):
        rets = [0.10, 0.10, -0.20, 0.10, 0.20, -0.10, -0.05, 0.02]
        rs = rust_accel.compute_drawdown_series(rets, force_python=False)
        py = rust_accel.compute_drawdown_series(rets, force_python=True)

        assert len(rs[0]) == len(rets)
        assert all(math.isfinite(x) and x <= 0.0 for x in rs[0])
        assert rs[1] <= 0.0
        assert rs[1] == pytest.approx(-0.20, abs=1e-12)
        assert rs[2] == 1  # peak_index
        assert rs[3] == 2  # trough_index
        assert rs[4] == 3  # ongoing 3-bar drawdown at end (idx 5, 6, 7)

        for a, b in zip(rs[0], py[0]):
            _assert_close_or_both_nan(a, b)
        _assert_close_or_both_nan(rs[1], py[1])
        assert rs[2:] == py[2:]

    @pytest.mark.parametrize(
        "rets",
        [
            [],
            [0.0],
            [0.05],
            [-0.15],
            [-1.5, 0.2],
            [float("nan"), 0.10, float("inf"), -0.10, float("-inf"), 0.05],
            [float("nan"), float("nan")],
        ],
    )
    def test_edge_cases_and_non_finite_safety(self, rets):
        rs = rust_accel.compute_drawdown_series(rets, force_python=False)
        py = rust_accel.compute_drawdown_series(rets, force_python=True)

        assert len(rs[0]) == len(rets)
        assert all(math.isfinite(x) and x <= 0.0 for x in rs[0])
        assert math.isfinite(rs[1]) and rs[1] <= 0.0
        for a, b in zip(rs[0], py[0]):
            _assert_close_or_both_nan(a, b)
        _assert_close_or_both_nan(rs[1], py[1])
        assert rs[2:] == py[2:]


class TestRollingSharpeVol:
    def test_random_series_parity(self):
        rng = np.random.default_rng(1234)
        rets = rng.normal(0.0004, 0.012, size=180).tolist()
        window = 21
        rf_daily = 0.04 / 252.0

        rs_vol, rs_sr = rust_accel.compute_rolling_sharpe_vol(
            rets, window, rf_daily, 252.0, force_python=False
        )
        py_vol, py_sr = rust_accel.compute_rolling_sharpe_vol(
            rets, window, rf_daily, 252.0, force_python=True
        )

        assert len(rs_vol) == len(rets)
        assert len(rs_sr) == len(rets)
        for i in range(window - 1):
            assert math.isnan(rs_vol[i])
            assert math.isnan(rs_sr[i])

        for i in range(len(rets)):
            _assert_close_or_both_nan(rs_vol[i], py_vol[i], abs_tol=1e-11)
            _assert_close_or_both_nan(rs_sr[i], py_sr[i], abs_tol=1e-10)

        # Spot check against NumPy at index 50
        sl = np.asarray(rets[50 - window + 1 : 51], dtype=np.float64)
        exp_vol = float(np.std(sl, ddof=1) * np.sqrt(252.0))
        exp_sr = float(((np.mean(sl) - rf_daily) / np.std(sl, ddof=1)) * np.sqrt(252.0))
        assert rs_vol[50] == pytest.approx(exp_vol, abs=1e-11)
        assert rs_sr[50] == pytest.approx(exp_sr, abs=1e-10)

    def test_zero_vol_nan_inf_and_invalid_params(self):
        # Zero-vol window -> vol == 0.0, sharpe == NaN
        flat = [0.005] * 10
        v, s = rust_accel.compute_rolling_sharpe_vol(flat, 5, 0.0, 252.0)
        assert v[4] == pytest.approx(0.0, abs=1e-15)
        assert math.isnan(s[4])

        # NaN / Inf contaminates only overlapping windows
        dirty = [0.01, -0.01, float("nan"), 0.02, -0.01, 0.015, float("inf"), 0.01, -0.02, 0.03]
        rv, rs = rust_accel.compute_rolling_sharpe_vol(dirty, 3, 0.0, 252.0, force_python=False)
        pv, ps = rust_accel.compute_rolling_sharpe_vol(dirty, 3, 0.0, 252.0, force_python=True)
        for a, b in zip(rv, pv):
            _assert_close_or_both_nan(a, b)
        for a, b in zip(rs, ps):
            _assert_close_or_both_nan(a, b)
        assert math.isfinite(rv[5]) and math.isfinite(rs[5])
        assert math.isnan(rv[6]) and math.isnan(rs[6])
        assert math.isfinite(rv[9]) and math.isfinite(rs[9])

        # Empty / window < 2 / non-positive annualization
        assert rust_accel.compute_rolling_sharpe_vol([], 5, 0.0, 252.0) == ([], [])
        iv, isr = rust_accel.compute_rolling_sharpe_vol([0.01, 0.02, 0.03], 1, 0.0, 252.0)
        assert all(math.isnan(x) for x in iv) and all(math.isnan(x) for x in isr)
        iv2, isr2 = rust_accel.compute_rolling_sharpe_vol([0.01, 0.02, 0.03], 2, 0.0, 0.0)
        assert all(math.isnan(x) for x in iv2) and all(math.isnan(x) for x in isr2)


class TestTearSheetMetrics:
    def test_full_metrics_parity_with_benchmark(self):
        rng = np.random.default_rng(77)
        bm = rng.normal(0.0003, 0.01, size=252)
        rets = 1.15 * bm + rng.normal(0.0002, 0.004, size=252)

        rs = rust_accel.compute_tear_sheet_metrics(
            rets.tolist(), bm.tolist(), rf_annual=0.04, annualization=252.0, force_python=False
        )
        py = rust_accel.compute_tear_sheet_metrics(
            rets.tolist(), bm.tolist(), rf_annual=0.04, annualization=252.0, force_python=True
        )

        expected_keys = {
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
            "beta",
            "alpha",
            "tracking_error",
            "information_ratio",
            "upside_capture",
            "downside_capture",
        }
        assert set(rs.keys()) == expected_keys
        assert set(py.keys()) == expected_keys
        for k in expected_keys:
            _assert_close_or_both_nan(rs[k], py[k], abs_tol=1e-11)

        assert rs["max_drawdown"] <= 0.0
        assert rs["cvar_95"] <= rs["var_95"]
        assert rs["cvar_99"] <= rs["var_99"]
        assert 0.0 <= rs["win_rate"] <= 1.0
        assert rs["beta"] == pytest.approx(1.15, abs=0.15)

    def test_without_benchmark_and_edge_cases(self):
        rets = [0.01, -0.02, float("nan"), 0.03, float("inf"), -0.01, 0.015]
        rs = rust_accel.compute_tear_sheet_metrics(rets, None, 0.02, 252.0, force_python=False)
        py = rust_accel.compute_tear_sheet_metrics(rets, None, 0.02, 252.0, force_python=True)
        assert len(rs) == 12
        assert "beta" not in rs
        for k in rs:
            _assert_close_or_both_nan(rs[k], py[k], abs_tol=1e-11)

        # Mismatched benchmark length omits benchmark keys
        rs_mis = rust_accel.compute_tear_sheet_metrics(rets, [0.01, 0.02], 0.02, 252.0)
        assert "beta" not in rs_mis

        # Empty input returns all NaN without panicking
        rs_empty = rust_accel.compute_tear_sheet_metrics([], None, 0.02, 252.0)
        assert len(rs_empty) == 12
        assert all(math.isnan(v) for v in rs_empty.values())

    def test_rust_extension_exports_present(self):
        if rust_accel.is_rust_available():
            import finengine_core

            assert hasattr(finengine_core, "compute_drawdown_series")
            assert hasattr(finengine_core, "compute_rolling_sharpe_vol")
            assert hasattr(finengine_core, "compute_tear_sheet_metrics")
