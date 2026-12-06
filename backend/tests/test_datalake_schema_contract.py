"""Cross-repo datalake schema contract tests (bfinance-datalake / bfinance <-> finengine)."""

from __future__ import annotations

import inspect

import bfinance as bf
from bfinance.costs import (
    CostScheduleCoverageError,
    DELIVERY_BUY,
    DELIVERY_SELL,
    bundled_schedule,
    quote,
    quote_leg,
)
from bfinance.lake import benchmark_returns, default_lake
from bfinance.mutual_fund import MutualFund

from app.services.market_data_gateway import MarketDataGateway


def test_datalake_client_required_contract_methods():
    """Verify the bfinance LakeClient exposes every dataset accessor FinEngine reads."""
    lake = default_lake()
    required_methods = (
        "fx_rates",
        "macro_rates",
        "amfi_monthly_aum",
        "fii_dii_flows",
        "fpi_monthly_flows",
        "financials",
        "has_local",
        "health",
    )
    for method in required_methods:
        assert hasattr(lake, method), f"LakeClient missing required attribute: {method}"


def test_datalake_gateway_and_bfinance_policy_contract():
    """Verify MarketDataGateway and bfinance policy context manager contract."""
    assert callable(getattr(bf, "policy", None))
    assert callable(getattr(bf, "Ticker", None))
    assert callable(getattr(MarketDataGateway, "get_profile_sync", None))
    assert callable(getattr(MarketDataGateway, "clear_cache", None))


def test_datalake_client_wave6_p3_accessors_and_signatures():
    """Verify Wave 6 / p3 LakeClient methods and signatures consumed by FinEngine."""
    lake = default_lake()
    expected_params: dict[str, tuple[str, ...]] = {
        "sovereign_yield_curve": ("as_of", "tenors"),
        "cpi_inflation": ("start", "end"),
        "mf_ter": ("scheme_code", "amc", "direct_only"),
        "mf_holdings": ("scheme_code", "month"),
        "fmv_2018": ("queries",),
        "iv_surface": ("query", "start", "end"),
        "dividend_schedule": ("query", "start", "end", "exchange"),
        "resolve": ("query",),
        "factor_returns": ("start", "end"),
        "mutual_fund": ("scheme_code", "start", "end"),
        "index_history": ("index_name", "start", "end"),
    }
    for method_name, required_params in expected_params.items():
        fn = getattr(lake, method_name, None)
        assert callable(fn), f"LakeClient missing callable Wave 6 method: {method_name}"
        sig = inspect.signature(fn)
        for param_name in required_params:
            assert param_name in sig.parameters, (
                f"LakeClient.{method_name} missing expected parameter {param_name!r}; "
                f"got {list(sig.parameters)}"
            )


def test_bfinance_costs_quote_leg_offline_contract():
    """Verify bfinance.costs symbols and offline quote_leg execution contract."""
    assert callable(quote_leg)
    assert callable(quote)
    assert callable(bundled_schedule)
    assert issubclass(CostScheduleCoverageError, Exception)

    sig = inspect.signature(quote_leg)
    for param_name in ("shape", "trade_date", "amount", "premium", "brokerage_pct", "schedule"):
        assert param_name in sig.parameters, f"quote_leg missing parameter {param_name!r}"

    known_components = {
        "stt",
        "stamp_duty",
        "exchange_charge",
        "ipft",
        "sebi_turnover",
        "gst",
        "brokerage",
    }
    for leg_shape in (DELIVERY_BUY, DELIVERY_SELL):
        leg = quote_leg(leg_shape, trade_date="2025-04-01", amount=100_000.0)
        assert leg.total_rupees > 0.0
        assert len(leg.items) > 0
        for item in leg.items:
            assert item.component in known_components, (
                f"Unexpected cost component {item.component!r} for {leg_shape!r}"
            )


def test_bfinance_lake_benchmark_returns_contract():
    """Verify bfinance.lake.benchmark_returns signature consumed by BenchmarkService."""
    assert callable(benchmark_returns)
    sig = inspect.signature(benchmark_returns)
    for param_name in ("index", "basis", "start", "end"):
        assert param_name in sig.parameters, (
            f"benchmark_returns missing parameter {param_name!r}"
        )
    assert sig.parameters["basis"].default == "tri"


def test_bfinance_mutual_fund_contract_offline():
    """Verify bfinance.mutual_fund.MutualFund class contract offline."""
    sig = inspect.signature(MutualFund)
    assert "scheme_code_or_isin" in sig.parameters
    assert "lake" in sig.parameters

    mf = MutualFund("120503", lake=default_lake())
    for method_name in ("holdings", "nav_history", "aum_history"):
        assert callable(getattr(mf, method_name, None)), (
            f"MutualFund missing callable method: {method_name}"
        )
    for prop_name in ("ter", "paired_direct_scheme", "isin", "scheme_code"):
        assert isinstance(getattr(MutualFund, prop_name, None), property), (
            f"MutualFund missing property: {prop_name}"
        )
