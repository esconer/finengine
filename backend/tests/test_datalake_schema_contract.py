"""Cross-repo datalake schema contract tests (bfinance-datalake / bfinance <-> finengine)."""

from __future__ import annotations

import bfinance as bf
from bfinance.lake import default_lake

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
