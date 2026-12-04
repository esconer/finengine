"""Cross-repo schema contract & Rust quant wiring tests (bfinance v3 <-> finengine)."""
from __future__ import annotations

import numpy as np

import bfinance as bf
from app.services import (
    cointegration_service,
    monte_carlo_service,
    optimization_service,
    rust_accel,
)


def test_bfinance_v3_exports_and_lake_contract():
    """Verify bfinance v3 exposes every top-level API finengine depends on."""
    for attr in ("Ticker", "policy", "fx_rates", "macro_rates", "amfi_monthly_aum"):
        assert hasattr(bf, attr), f"bfinance missing required export: {attr}"
    from bfinance.lake import default_lake

    lake = default_lake()
    for method in (
        "fx_rates",
        "macro_rates",
        "amfi_monthly_aum",
        "fii_dii_flows",
        "fpi_monthly_flows",
        "financials",
        "has_local",
        "health",
    ):
        assert hasattr(lake, method), f"LakeClient missing required attribute: {method}"


def test_optimization_hrp_fast_delegates_to_rust_accel(monkeypatch):
    cov = [[0.04, 0.01, 0.005], [0.01, 0.03, 0.008], [0.005, 0.008, 0.05]]
    labels = ["RELIANCE.NS", "TCS.NS", "HDFCBANK.NS"]
    called = {"count": 0}
    orig = rust_accel.hrp_weights

    def _spy(c):
        called["count"] += 1
        return orig(c)

    monkeypatch.setattr(rust_accel, "hrp_weights", _spy)
    weights = optimization_service.hrp_weights_fast(cov, labels)
    assert called["count"] == 1
    assert abs(float(weights.sum()) - 1.0) < 1e-9
    assert (weights >= 0.0).all()


def test_cointegration_and_monte_carlo_rust_helpers():
    rng = np.random.default_rng(11)
    x = np.cumsum(rng.normal(0.0, 1.0, 120)) + 100.0
    y = 2.0 * x + rng.normal(0.0, 0.5, 120) + 5.0
    res = cointegration_service.compute_fast_cointegration_spread(y, x)
    assert res is not None
    assert abs(res["beta"] - 2.0) < 0.15
    assert res["r_squared"] > 0.9
    # Collinear/constant refusal
    assert cointegration_service.compute_fast_cointegration_spread([1.0] * 30, [2.0] * 30) is None

    stress = monte_carlo_service.simulate_correlated_portfolio_stress(
        weights=[0.5, 0.5],
        mean_returns=[0.10, 0.12],
        cov_matrix=[[0.04, 0.01], [0.01, 0.05]],
        n_paths=1000,
        horizon_days=63,
        seed=123,
    )
    assert stress["expected_shortfall_95"] <= stress["p5"] <= stress["p50"] <= stress["p95"]
