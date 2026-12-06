"""Regression, parity, wiring, and TTL-cache tests for FinEngine perf & bug fixes."""

from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services import optimization_service as opt
from app.services import rust_accel
from app.services.derivatives_service import (
    DerivativesService,
    _bs_price_greeks_python,
)
from app.services.filings_alerts_service import FilingsAlertsService
from app.services.market_data_gateway import MarketDataGateway


# ---------------------------------------------------------------------------
# 1. Derivatives Rust batch Greeks wiring & parity
# ---------------------------------------------------------------------------


def test_enrich_option_chain_wires_rust_batch_greeks_with_python_parity(monkeypatch):
    calls_raw = [
        {"strike": 23500.0, "last_price": 620.0, "open_interest": 15000, "volume": 1200, "implied_volatility": 0.18},
        {"strike": 24000.0, "last_price": 260.0, "open_interest": 22000, "volume": 3400, "implied_volatility": 0.165},
        {"strike": 24500.0, "last_price": 75.0, "open_interest": 19000, "volume": 2100, "implied_volatility": 0.175},
    ]
    puts_raw = [
        {"strike": 23500.0, "last_price": 90.0, "open_interest": 18000, "volume": 1900, "implied_volatility": 0.19},
        {"strike": 24000.0, "last_price": 230.0, "open_interest": 25000, "volume": 3100, "implied_volatility": 0.17},
        {"strike": 24500.0, "last_price": 560.0, "open_interest": 12000, "volume": 900, "implied_volatility": 0.18},
    ]

    batch_calls = {"count": 0, "n_items": 0}
    real_batch = rust_accel.option_chain_greeks_batch

    def spy_batch(*args, **kwargs):
        batch_calls["count"] += 1
        batch_calls["n_items"] = len(args[0])
        return real_batch(*args, **kwargs)

    monkeypatch.setattr(rust_accel, "option_chain_greeks_batch", spy_batch)

    enriched = DerivativesService.enrich_option_chain(
        symbol="NIFTY",
        spot=24000.0,
        calls_raw=calls_raw,
        puts_raw=puts_raw,
        expiry="2026-12-31",
        risk_free_rate=0.065,
    )

    assert batch_calls["count"] == 1
    assert batch_calls["n_items"] == 6
    assert enriched["status"] == "ok"

    tte = DerivativesService._time_to_expiry_years("2026-12-31")
    for side_key, opt_type in (("calls", "call"), ("puts", "put")):
        for row in enriched[side_key]:
            py_ref = _bs_price_greeks_python(
                spot=24000.0,
                strike=row["strike"],
                time_to_expiry=tte,
                risk_free_rate=0.065,
                volatility=row["implied_volatility"],
                option_type=opt_type,
                dividend_yield=0.0,
            )
            assert row["theoretical_price"] == pytest.approx(round(py_ref["price"], 6), abs=1e-4)
            assert row["delta"] == pytest.approx(round(py_ref["delta"], 6), abs=1e-4)
            assert row["gamma"] == pytest.approx(round(py_ref["gamma"], 8), abs=1e-6)
            assert row["vega"] == pytest.approx(round(py_ref["vega"], 6), abs=1e-4)
            assert row["theta"] == pytest.approx(round(py_ref["theta"], 6), abs=1e-4)
            assert row["rho"] == pytest.approx(round(py_ref["rho"], 6), abs=1e-4)


def test_enrich_option_chain_edge_cases_and_fallback(monkeypatch):
    # Zero TTE & tiny/zero volatility edge cases + forced Rust error fallback
    def boom(*args, **kwargs):
        raise RuntimeError("simulated rust failure")

    monkeypatch.setattr(rust_accel, "option_chain_greeks_batch", boom)

    enriched = DerivativesService.enrich_option_chain(
        symbol="NIFTY",
        spot=100.0,
        calls_raw=[
            {"strike": 95.0, "last_price": 6.0, "open_interest": 100, "volume": 10, "implied_volatility": 1e-18},
            {"strike": 105.0, "last_price": 2.0, "open_interest": 150, "volume": 20, "implied_volatility": 0.25},
        ],
        puts_raw=[
            {"strike": 100.0, "last_price": 3.0, "open_interest": 120, "volume": 15, "implied_volatility": 0.22},
        ],
        expiry="2026-12-31",
        risk_free_rate=0.05,
    )
    assert enriched["status"] == "ok"
    assert len(enriched["calls"]) == 2
    assert len(enriched["puts"]) == 1
    for row in enriched["calls"] + enriched["puts"]:
        assert row["theoretical_price"] is not None
        assert np.isfinite(row["theoretical_price"])
        assert np.isfinite(row["delta"])
        assert np.isfinite(row["gamma"])


def test_single_bs_price_greeks_uses_rust_with_unit_parity():
    rust_out = DerivativesService.bs_price_greeks(
        spot=100.0,
        strike=105.0,
        time_to_expiry=0.5,
        risk_free_rate=0.06,
        volatility=0.25,
        option_type="call",
        dividend_yield=0.01,
    )
    py_out = _bs_price_greeks_python(
        spot=100.0,
        strike=105.0,
        time_to_expiry=0.5,
        risk_free_rate=0.06,
        volatility=0.25,
        option_type="call",
        dividend_yield=0.01,
    )
    for key in ("price", "delta", "gamma", "vega", "theta", "rho"):
        assert rust_out[key] == pytest.approx(py_out[key], abs=1e-5)


# ---------------------------------------------------------------------------
# 2. Optimization Rust min_cvar_weights wiring & fallback
# ---------------------------------------------------------------------------


def test_min_cvar_wires_rust_and_preserves_invariants(monkeypatch):
    rng = np.random.default_rng(7)
    rets = pd.DataFrame(rng.normal(0.0004, 0.012, (250, 5)), columns=list("ABCDE"))

    called = {"count": 0}
    real_fn = rust_accel.min_cvar_weights

    def spy_min_cvar(*args, **kwargs):
        called["count"] += 1
        return real_fn(*args, **kwargs)

    monkeypatch.setattr(rust_accel, "min_cvar_weights", spy_min_cvar)

    w_rust = opt._min_cvar(rets, beta=0.95)
    assert called["count"] == 1
    assert w_rust.shape == (5,)
    assert np.isfinite(w_rust).all()
    assert (w_rust >= 0.0).all()
    assert (w_rust <= 1.0).all()
    assert float(w_rust.sum()) == pytest.approx(1.0, abs=1e-9)

    res = opt.optimize(rets, "min_cvar", beta=0.95, include_uncertainty=False)
    assert res["problem_status"] == "optimal"
    assert sum(res["weights"].values()) == pytest.approx(1.0, abs=1e-4)
    assert all(0.0 <= v <= 1.0 for v in res["weights"].values())


def test_min_cvar_falls_back_to_cvxpy_on_rust_error(monkeypatch):
    rng = np.random.default_rng(11)
    rets = pd.DataFrame(rng.normal(0.0003, 0.01, (150, 3)), columns=list("XYZ"))

    def boom(*args, **kwargs):
        raise RuntimeError("rust unavailable")

    monkeypatch.setattr(rust_accel, "min_cvar_weights", boom)
    w_fb = opt._min_cvar(rets, beta=0.95)
    assert w_fb.shape == (3,)
    assert np.isfinite(w_fb).all()
    assert (w_fb >= -1e-7).all()
    assert float(w_fb.sum()) == pytest.approx(1.0, abs=1e-6)


# ---------------------------------------------------------------------------
# 3. TTL negative-cache hit, expiry & invalidation tests (mocked monotonic clock)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_market_data_gateway_fx_and_macro_negative_cache(monkeypatch):
    import bfinance as bf

    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    MarketDataGateway.clear_cache()
    fx_calls = {"n": 0}
    macro_calls = {"n": 0}

    def empty_fx(start=None, end=None):
        fx_calls["n"] += 1
        return pd.DataFrame()

    def empty_macro(start=None, end=None):
        macro_calls["n"] += 1
        return pd.DataFrame()

    monkeypatch.setattr(bf, "fx_rates", empty_fx)
    monkeypatch.setattr(bf, "macro_rates", empty_macro)

    assert await MarketDataGateway.get_fx_rates(start="2025-01-01", end="2025-01-10") == []
    clock["t"] += 1.0
    assert await MarketDataGateway.get_fx_rates(start="2025-01-01", end="2025-01-10") == []
    assert fx_calls["n"] == 1

    # Explicit clear_cache invalidates cached empty result
    MarketDataGateway.clear_cache()
    assert await MarketDataGateway.get_fx_rates(start="2025-01-01", end="2025-01-10") == []
    assert fx_calls["n"] == 2

    # Advancing monotonic clock past TTL expires negative cache
    clock["t"] += 10_000.0
    assert await MarketDataGateway.get_fx_rates(start="2025-01-01", end="2025-01-10") == []
    assert fx_calls["n"] == 3

    # Same for macro rates
    assert await MarketDataGateway.get_macro_rates(start="2025-01-01", end="2025-01-10") == []
    clock["t"] += 1.0
    assert await MarketDataGateway.get_macro_rates(start="2025-01-01", end="2025-01-10") == []
    assert macro_calls["n"] == 1

    MarketDataGateway.clear_cache()
    assert await MarketDataGateway.get_macro_rates(start="2025-01-01", end="2025-01-10") == []
    assert macro_calls["n"] == 2


def test_filings_service_negative_cache_and_invalidation(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    fetch_calls = {"n": 0}

    class EmptyTicker:
        def __init__(self, symbol: str):
            self.symbol = symbol

        def announcements(self):
            fetch_calls["n"] += 1
            return []

    fake_bf = SimpleNamespace(Ticker=EmptyTicker, lake=None)
    svc = FilingsAlertsService(db_path=":memory:", bfinance_loader=lambda: fake_bf)

    assert svc.get_corporate_filings(ticker="RELIANCE.NS", limit=10) == []
    clock["t"] += 1.0
    assert svc.get_corporate_filings(ticker="RELIANCE.NS", limit=10) == []
    assert fetch_calls["n"] == 1

    svc.clear_cache()
    assert svc.get_corporate_filings(ticker="RELIANCE.NS", limit=10) == []
    assert fetch_calls["n"] == 2

    clock["t"] += 10_000.0
    assert svc.get_corporate_filings(ticker="RELIANCE.NS", limit=10) == []
    assert fetch_calls["n"] == 3


@pytest.mark.asyncio
async def test_derivatives_get_option_chain_negative_cache_and_invalidation(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    DerivativesService.clear_cache()
    bf_calls = {"n": 0}

    def none_chain(symbol: str, expiry=None):
        bf_calls["n"] += 1
        return None

    async def empty_summary(symbol: str = "NIFTY"):
        return {"data_status": "unavailable", "option_chain": []}

    monkeypatch.setattr(DerivativesService, "_fetch_bfinance_chain_sync", classmethod(lambda cls, s, e=None: none_chain(s, e)))
    monkeypatch.setattr(MarketDataGateway, "get_derivatives_summary", classmethod(lambda cls, symbol="NIFTY": empty_summary(symbol)))

    res1 = await DerivativesService.get_option_chain("NIFTY")
    clock["t"] += 1.0
    res2 = await DerivativesService.get_option_chain("NIFTY")

    assert res1["status"] == "unavailable"
    assert res2["status"] == "unavailable"
    assert bf_calls["n"] == 1

    DerivativesService.clear_cache()
    await DerivativesService.get_option_chain("NIFTY")
    assert bf_calls["n"] == 2

    clock["t"] += 10_000.0
    await DerivativesService.get_option_chain("NIFTY")
    assert bf_calls["n"] == 3
