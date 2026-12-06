"""Differential & edge-case tests for Bloomberg-grade Rust kernels in `finengine_core`
and `app.services.rust_accel`:
- Options & Derivatives Desk (`bs_price_greeks`, `implied_volatility`,
  `option_chain_greeks_batch`, `strategy_payoff_grid`)
- Heavy Analytics Engine Risk (`ewma_volatility_series`, `historical_var_cvar`,
  `cornish_fisher_var`, `drawdown_metrics`, `concentration_hhi_gini`,
  `stress_test_portfolio`)
- Indian FIFO Tax-Lot & Section 112A Grandfathering (`fifo_indian_tax_lots`)

Verifies Rust vs pure-Python fallback parity within `1e-9` (target `< 1e-12`) and
strict NaN/Inf/boundary guards.
"""

from __future__ import annotations

import math
from datetime import date

import numpy as np
import pytest

import finengine_core
from app.services import rust_accel

TOL = 1e-9


# ---------------------------------------------------------------------------
# 1. Options & Derivatives Desk kernels
# ---------------------------------------------------------------------------


class TestOptionsKernels:
    @pytest.mark.parametrize("is_call", [True, False])
    @pytest.mark.parametrize(
        "spot,strike,t_years,rate,div_yield,sigma",
        [
            (100.0, 100.0, 1.0, 0.05, 0.0, 0.20),
            (24500.0, 25000.0, 0.25, 0.065, 0.012, 0.18),
            (24500.0, 23000.0, 0.08, 0.07, 0.015, 0.35),
            (100.0, 110.0, 0.0, 0.05, 0.0, 0.20),
            (110.0, 100.0, -0.5, 0.05, 0.0, 0.20),
            (100.0, 100.0, 0.0, 0.05, 0.0, 0.20),
            (105.0, 100.0, 0.5, 0.05, 0.01, 0.0),
            (95.0, 100.0, 0.5, 0.05, 0.01, 0.0),
        ],
    )
    def test_bs_price_greeks_parity(
        self,
        spot: float,
        strike: float,
        t_years: float,
        rate: float,
        div_yield: float,
        sigma: float,
        is_call: bool,
    ) -> None:
        rs = rust_accel.bs_price_greeks(spot, strike, t_years, rate, div_yield, sigma, is_call)
        py = rust_accel.bs_price_greeks(
            spot, strike, t_years, rate, div_yield, sigma, is_call, force_python=True
        )
        assert np.allclose(rs, py, rtol=TOL, atol=TOL)

    def test_bs_put_call_parity_and_guards(self) -> None:
        s, k, t, r, q, sig = 24200.0, 24000.0, 0.5, 0.065, 0.012, 0.22
        call = rust_accel.bs_price_greeks(s, k, t, r, q, sig, True)
        put = rust_accel.bs_price_greeks(s, k, t, r, q, sig, False)
        rhs = s * math.exp(-q * t) - k * math.exp(-r * t)
        assert abs((call[0] - put[0]) - rhs) < 1e-11
        assert abs((call[1] - put[1]) - math.exp(-q * t)) < 1e-12
        assert abs(call[2] - put[2]) < 1e-12
        assert abs(call[3] - put[3]) < 1e-11

        for force_py in (False, True):
            with pytest.raises(ValueError):
                rust_accel.bs_price_greeks(float("nan"), 100.0, 0.5, 0.05, 0.0, 0.2, True, force_python=force_py)
            with pytest.raises(ValueError):
                rust_accel.bs_price_greeks(100.0, 0.0, 0.5, 0.05, 0.0, 0.2, True, force_python=force_py)
            with pytest.raises(ValueError):
                rust_accel.bs_price_greeks(100.0, 100.0, 0.5, 0.05, 0.0, -0.1, True, force_python=force_py)

    @pytest.mark.parametrize("is_call", [True, False])
    @pytest.mark.parametrize("sigma", [0.02, 0.15, 0.45, 1.25, 3.5])
    def test_implied_volatility_roundtrip_and_parity(self, is_call: bool, sigma: float) -> None:
        s, k, t, r, q = 24000.0, 24400.0, 0.3, 0.065, 0.01
        price = rust_accel.bs_price_greeks(s, k, t, r, q, sigma, is_call)[0]
        iv_rs = rust_accel.implied_volatility(price, s, k, t, r, q, is_call)
        iv_py = rust_accel.implied_volatility(price, s, k, t, r, q, is_call, force_python=True)
        assert iv_rs is not None and iv_py is not None
        assert abs(iv_rs - sigma) < TOL
        assert abs(iv_rs - iv_py) < TOL

    def test_implied_volatility_arbitrage_and_non_finite_refusal(self) -> None:
        for force_py in (False, True):
            # Below intrinsic lower bound
            assert rust_accel.implied_volatility(5.0, 120.0, 100.0, 0.5, 0.05, 0.0, True, force_python=force_py) is None
            # Above spot upper bound
            assert rust_accel.implied_volatility(125.0, 120.0, 100.0, 0.5, 0.05, 0.0, True, force_python=force_py) is None
            # Non-finite / non-positive time
            assert rust_accel.implied_volatility(float("nan"), 100.0, 100.0, 0.5, 0.05, 0.0, True, force_python=force_py) is None
            assert rust_accel.implied_volatility(5.0, 100.0, 100.0, 0.0, 0.05, 0.0, True, force_python=force_py) is None

    def test_option_chain_greeks_batch_parity(self) -> None:
        rng = np.random.default_rng(7)
        n = 64
        spots = rng.uniform(22000.0, 26000.0, n).tolist()
        strikes = rng.uniform(22000.0, 26000.0, n).tolist()
        t_years = rng.uniform(0.01, 1.5, n).tolist()
        rates = np.full(n, 0.065).tolist()
        divs = np.full(n, 0.012).tolist()
        sigmas = rng.uniform(0.08, 0.65, n).tolist()
        is_calls = [bool(i % 2 == 0) for i in range(n)]

        rs = rust_accel.option_chain_greeks_batch(spots, strikes, t_years, rates, divs, sigmas, is_calls)
        py = rust_accel.option_chain_greeks_batch(
            spots, strikes, t_years, rates, divs, sigmas, is_calls, force_python=True
        )
        assert len(rs) == n
        assert np.allclose(rs, py, rtol=TOL, atol=TOL)

        with pytest.raises(ValueError):
            rust_accel.option_chain_greeks_batch(spots[:-1], strikes, t_years, rates, divs, sigmas, is_calls)

    def test_strategy_payoff_grid_iron_condor_and_parity(self) -> None:
        grid = np.linspace(90.0, 130.0, 81).tolist()
        # Iron condor: buy 95P @1, sell 100P @3, sell 120C @3, buy 125C @1 -> net credit 4
        legs = [
            (95.0, 1.0, 1.0, False, True),
            (100.0, 3.0, 1.0, False, False),
            (120.0, 3.0, 1.0, True, False),
            (125.0, 1.0, 1.0, True, True),
        ]
        rs = rust_accel.strategy_payoff_grid(grid, legs)
        py = rust_accel.strategy_payoff_grid(grid, legs, force_python=True)
        assert np.allclose(rs[0], py[0], rtol=TOL, atol=TOL)
        assert abs(rs[1] - 4.0) < TOL and abs(rs[1] - py[1]) < TOL
        assert abs(rs[2] + 1.0) < TOL and abs(rs[2] - py[2]) < TOL
        assert np.allclose(rs[3], py[3], rtol=TOL, atol=TOL)
        assert np.allclose(rs[3], [96.0, 124.0], rtol=TOL, atol=TOL)


# ---------------------------------------------------------------------------
# 2. Heavy Analytics Engine Risk kernels
# ---------------------------------------------------------------------------


class TestRiskKernels:
    def test_ewma_volatility_series_parity_and_nan_safety(self) -> None:
        rng = np.random.default_rng(101)
        rets = rng.normal(0.0004, 0.015, 250).tolist()
        rets[0] = float("nan")
        rets[15] = float("nan")
        rets[42] = float("inf")
        rets[99] = float("-inf")

        rs = rust_accel.ewma_volatility_series(rets, 0.94)
        py = rust_accel.ewma_volatility_series(rets, 0.94, force_python=True)
        assert math.isnan(rs[0]) and math.isnan(py[0])
        assert np.allclose(rs[1:], py[1:], rtol=TOL, atol=TOL)
        assert all(math.isfinite(v) for v in rs[1:])

        for force_py in (False, True):
            with pytest.raises(ValueError):
                rust_accel.ewma_volatility_series(rets, 1.0, force_python=force_py)
            with pytest.raises(ValueError):
                rust_accel.ewma_volatility_series(rets, 0.0, force_python=force_py)

    def test_historical_var_cvar_and_cornish_fisher_parity(self) -> None:
        rng = np.random.default_rng(2026)
        rets = (rng.standard_t(df=4.0, size=500) * 0.012 - 0.0005).tolist()
        rets[10] = float("nan")
        rets[20] = float("inf")

        for conf in (0.90, 0.95, 0.99):
            rs_var, rs_cvar = rust_accel.historical_var_cvar(rets, conf)
            py_var, py_cvar = rust_accel.historical_var_cvar(rets, conf, force_python=True)
            assert abs(rs_var - py_var) < TOL
            assert abs(rs_cvar - py_cvar) < TOL
            assert rs_cvar >= rs_var >= 0.0

            rs_cf = rust_accel.cornish_fisher_var(rets, conf)
            py_cf = rust_accel.cornish_fisher_var(rets, conf, force_python=True)
            assert abs(rs_cf - py_cf) < TOL
            assert rs_cf > 0.0

    def test_drawdown_metrics_parity(self) -> None:
        rng = np.random.default_rng(55)
        rets = rng.normal(0.0002, 0.018, 300).tolist()
        rets[50] = float("nan")
        rets[120] = float("inf")

        rs = rust_accel.drawdown_metrics(rets)
        py = rust_accel.drawdown_metrics(rets, force_python=True)
        assert abs(rs[0] - py[0]) < TOL
        assert rs[1] == py[1]
        assert rs[2] == py[2]
        assert rs[3] == py[3]
        assert abs(rs[4] - py[4]) < TOL
        assert 0.0 <= rs[0] <= 1.0

        assert rust_accel.drawdown_metrics([]) == (0.0, 0, 0, 0, 0.0)

        # Overflow followed by -1.0 must remain finite in [0, 1] on both Rust and Python
        ov_rs = rust_accel.drawdown_metrics([1.0e308, 1.0, -1.0])
        ov_py = rust_accel.drawdown_metrics([1.0e308, 1.0, -1.0], force_python=True)
        assert ov_rs == ov_py
        assert math.isfinite(ov_rs[0]) and 0.0 <= ov_rs[0] <= 1.0
        assert math.isfinite(ov_rs[4]) and 0.0 <= ov_rs[4] <= 1.0

    def test_concentration_hhi_gini_parity(self) -> None:
        weights = [0.40, 0.25, 0.15, 0.10, 0.07, 0.03, float("nan"), -0.1, 0.0]
        rs = rust_accel.concentration_hhi_gini(weights)
        py = rust_accel.concentration_hhi_gini(weights, force_python=True)
        assert np.allclose(rs, py, rtol=TOL, atol=TOL)
        assert 0.0 < rs[0] <= 1.0
        assert abs(rs[1] - 1.0 / rs[0]) < TOL
        assert 0.0 <= rs[2] <= 1.0
        assert 0.0 <= rs[3] <= 100.0

    def test_stress_test_portfolio_parity_and_guards(self) -> None:
        w = [0.35, 0.30, 0.20, 0.15]
        sm = [1.25, 0.85, 1.40, 0.60]
        va = [1.10, 0.95, 1.20, 0.80]
        rs = rust_accel.stress_test_portfolio(w, -0.25, sm, va)
        py = rust_accel.stress_test_portfolio(w, -0.25, sm, va, force_python=True)
        assert abs(rs[0] - py[0]) < TOL
        assert np.allclose(rs[1], py[1], rtol=TOL, atol=TOL)

        for force_py in (False, True):
            with pytest.raises(ValueError):
                rust_accel.stress_test_portfolio(w, float("nan"), sm, va, force_python=force_py)
            with pytest.raises(ValueError):
                rust_accel.stress_test_portfolio(w[:-1], -0.2, sm, va, force_python=force_py)


# ---------------------------------------------------------------------------
# 3. Indian FIFO Tax-Lot & Section 112A Grandfathering kernel
# ---------------------------------------------------------------------------


class TestIndianFifoTaxKernel:
    def test_fifo_grandfathering_stcg_ltcg_and_open_lots_parity(self) -> None:
        trades = [
            # Pre-2018 equity lot with grandfathering FMV = 180
            (date(2017, 5, 10).toordinal(), 100.0, 120.0, True, 180.0),
            # Post-2018 lot held > 365 days
            (date(2023, 1, 15).toordinal(), 50.0, 210.0, True, None),
            # Recent lot held <= 365 days (STCG)
            (date(2025, 11, 1).toordinal(), 40.0, 260.0, True, None),
            # Partial sell matching 100 from lot 1 (LTCG grandfathered: cost=max(120, min(180, 250))=180 -> gain=7000)
            # + 50 from lot 2 (LTCG: cost=210 -> gain=2000)
            # + 15 from lot 3 (STCG: cost=260 -> loss=-150)
            (date(2026, 2, 10).toordinal(), 165.0, 250.0, False, None),
        ]

        rs_stcg, rs_ltcg, rs_matched, rs_open = rust_accel.fifo_indian_tax_lots(trades)
        py_stcg, py_ltcg, py_matched, py_open = rust_accel.fifo_indian_tax_lots(
            trades, force_python=True
        )

        assert abs(rs_stcg - py_stcg) < TOL
        assert abs(rs_ltcg - py_ltcg) < TOL
        assert abs(rs_ltcg - 9000.0) < TOL
        assert abs(rs_stcg + 150.0) < TOL
        assert len(rs_matched) == len(py_matched) == 3
        for m_rs, m_py in zip(rs_matched, py_matched):
            assert m_rs[:2] == m_py[:2]
            assert m_rs[6:] == m_py[6:]
            assert np.allclose(m_rs[2:6], m_py[2:6], rtol=TOL, atol=TOL)
        assert len(rs_open) == len(py_open) == 1
        assert abs(rs_open[0][1] - 25.0) < TOL
        assert abs(rs_open[0][1] - py_open[0][1]) < TOL

    def test_existing_pyo3_exports_preserved(self) -> None:
        for fn_name in (
            "simulate_gbm_checkpoints",
            "simulate_gbm_checkpoints_bytes",
            "pairwise_avg_corr_bootstrap",
            "pairwise_avg_corr_bootstrap_bytes",
            "bivariate_tail_dependence_matrix",
            "bivariate_tail_dependence_matrix_bytes",
            "compute_xirr",
            "bs_price_greeks",
            "implied_volatility",
            "option_chain_greeks_batch",
            "strategy_payoff_grid",
            "ewma_volatility_series",
            "historical_var_cvar",
            "cornish_fisher_var",
            "drawdown_metrics",
            "concentration_hhi_gini",
            "stress_test_portfolio",
            "fifo_indian_tax_lots",
        ):
            assert hasattr(finengine_core, fn_name), f"Missing PyO3 export: {fn_name}"
