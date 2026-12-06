"""Unit tests for W1-DATA Tier-1 data service & utility fixes."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.services.company_data_service import CompanyDataService
from app.services.currency_service import (
    CurrencyConversionService,
    CurrencyUnavailableError,
    FXRate,
)
from app.services.filings_alerts_service import (
    FilingsAlertsService,
    _check_rule_condition,
)
from app.services.screener_service import ScreenerService
from app.services.tradebook_importer import parse_tradebook_csv
from app.utils.allocations import gross_exposure, half_up, half_up_to


# ---------------------------------------------------------------------------
# 1. CompanyDataService: ROE fallback scaling, yf D/E scaling, 0.0 ratios,
#    negative book value P/B guard, and TTM look-ahead filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_company_data_bf_roe_fallback_zero_ratios_and_negative_bv():
    ratios = SimpleNamespace(
        market_cap=100.0,
        stock_pe=0.0,
        peg_ratio=0.0,
        price_to_book=None,
        current_price=500.0,
        book_value=-25.0,
        eps_ttm=0.0,
        dividend_yield=0.0,
        high_52w=600.0,
        low_52w=400.0,
        roe=None,  # triggers fallback to info["returnOnEquity"]
        roce=18.5,
        debt_to_equity=0.0,  # genuine zero must not be dropped
        face_value=10.0,
    )
    profile = SimpleNamespace(
        company_id=42,
        name="Zero Debt Negative BV Ltd",
        sector="Industrials",
        industry_group="Capital Goods",
        industry="Machinery",
        sub_industry="Heavy",
        indices=["NIFTY 50"],
        about="Test company",
        ratios=ratios,
        analysis=SimpleNamespace(pros=[], cons=[]),
    )
    fake_ticker = SimpleNamespace(
        info={
            "returnOnEquity": 0.165,  # decimal fraction -> must scale to 16.5%
            "debtToEquity": 99.0,  # must NOT override genuine r.debt_to_equity == 0.0
            "trailingPE": 25.0,  # must NOT override genuine r.stock_pe == 0.0
            "trailingEps": 12.0,  # must NOT override genuine r.eps_ttm == 0.0
        },
        _profile_degraded=False,
    )

    svc = CompanyDataService()
    with (
        patch("bfinance.Ticker", return_value=fake_ticker),
        patch(
            "app.services.company_data_service.MarketDataGateway.get_profile_sync",
            return_value=profile,
        ),
    ):
        res = await svc.get_fundamentals("TESTCO.NS", source_order=["bfinance"])

    assert res["return_on_equity"] == pytest.approx(16.5)
    assert res["debt_to_equity"] == 0.0
    assert res["pe_ratio_ttm"] == 0.0
    assert res["peg_ratio"] == 0.0
    assert res["eps_ttm"] == 0.0
    assert res["dividend_yield"] == 0.0
    assert res["book_value"] == -25.0
    # Negative book value must NOT produce a negative computed P/B
    assert "price_to_book" not in res


@pytest.mark.asyncio
async def test_company_data_yf_debt_to_equity_scaled_to_ratio():
    fake_yf_ticker = MagicMock()
    fake_yf_ticker.info = {
        "longName": "Global Corp",
        "marketCap": 50_000_000_000,
        "returnOnEquity": 0.22,
        "debtToEquity": 45.0,  # yfinance percent -> 0.45 ratio
    }
    svc = CompanyDataService()
    with patch("yfinance.Ticker", return_value=fake_yf_ticker):
        res = await svc.get_fundamentals("AAPL", source_order=["yfinance"])

    assert res["return_on_equity"] == pytest.approx(22.0)
    assert res["debt_to_equity"] == pytest.approx(0.45)


@pytest.mark.asyncio
async def test_company_data_statements_drops_ttm_when_curr_date_set():
    stmt_df = pd.DataFrame(
        {
            "2023-03-31": [1000.0],
            "2024-03-31": [1200.0],
            "2025-03-31": [1500.0],
            "TTM": [1600.0],
        },
        index=["Total Revenue"],
    )
    fake_bf_ticker = MagicMock()
    fake_bf_ticker.get_income_stmt.return_value = stmt_df

    svc = CompanyDataService()
    with patch("bfinance.Ticker", return_value=fake_bf_ticker):
        hist = await svc.get_financial_statements(
            "RELIANCE.NS",
            statement="income",
            freq="annual",
            curr_date="2024-06-01",
            source_order=["bfinance"],
        )
        live = await svc.get_financial_statements(
            "RELIANCE.NS",
            statement="income",
            freq="annual",
            curr_date=None,
            source_order=["bfinance"],
        )

    assert hist["periods"] == ["2023-03-31", "2024-03-31"]
    assert "TTM" not in hist["periods"]
    assert "2025-03-31" not in hist["periods"]
    assert "TTM" in live["periods"]


# ---------------------------------------------------------------------------
# 2. ScreenerService: reject NaN / Inf fundamentals in custom screen filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_screener_custom_filter_rejects_nan_and_inf():
    tickers = [
        SimpleNamespace(
            symbol="GOOD",
            info={
                "returnOnCapitalEmployed": 22.0,
                "returnOnEquity": 0.20,
                "trailingPE": 15.0,
                "marketCapInCr": 5000.0,
                "dividendYield": 2.0,
            },
        ),
        SimpleNamespace(
            symbol="NAN_ROCE",
            info={
                "returnOnCapitalEmployed": float("nan"),
                "returnOnEquity": 0.20,
                "trailingPE": 15.0,
                "marketCapInCr": 5000.0,
                "dividendYield": 2.0,
            },
        ),
        SimpleNamespace(
            symbol="NAN_PE",
            info={
                "returnOnCapitalEmployed": 22.0,
                "returnOnEquity": 0.20,
                "trailingPE": float("nan"),
                "marketCapInCr": 5000.0,
                "dividendYield": 2.0,
            },
        ),
        SimpleNamespace(
            symbol="INF_ROE",
            info={
                "returnOnCapitalEmployed": 22.0,
                "returnOnEquity": float("inf"),
                "trailingPE": 15.0,
                "marketCapInCr": 5000.0,
                "dividendYield": 2.0,
            },
        ),
        SimpleNamespace(
            symbol="NINF_MCAP",
            info={
                "returnOnCapitalEmployed": 22.0,
                "returnOnEquity": 0.20,
                "trailingPE": 15.0,
                "marketCapInCr": float("-inf"),
                "dividendYield": 2.0,
            },
        ),
        SimpleNamespace(
            symbol="NAN_DIV",
            info={
                "returnOnCapitalEmployed": 22.0,
                "returnOnEquity": 0.20,
                "trailingPE": 15.0,
                "marketCapInCr": 5000.0,
                "dividendYield": float("nan"),
            },
        ),
    ]

    class FakeScreen:
        def __init__(self, name, description, filter_fn):
            self.filter_fn = filter_fn

        def run(self, max_stocks=None):
            rows = []
            for t in tickers:
                if self.filter_fn(t):
                    rows.append(
                        {
                            "Symbol": t.symbol,
                            "Name": t.symbol,
                            "Price": 100.0,
                            "MarketCap_Cr": t.info["marketCapInCr"],
                            "PE": t.info["trailingPE"],
                            "ROCE_%": t.info["returnOnCapitalEmployed"],
                            "ROE_%": t.info["returnOnEquity"] * 100,
                            "DivYield_%": t.info["dividendYield"],
                        }
                    )
            return pd.DataFrame(rows)

    svc = ScreenerService()
    svc._cache.clear()
    with patch("app.services.screener_service.bf.Screen", FakeScreen):
        res = await svc.run_custom_screen(
            min_roce=15.0,
            min_roe=15.0,
            max_pe=25.0,
            min_mcap_cr=1000.0,
            min_div_yield=1.0,
        )

    assert [s["symbol"] for s in res["stocks"]] == ["GOOD"]
    assert set(res["unscored"]["symbols"].keys()) == {
        "NAN_ROCE",
        "NAN_PE",
        "INF_ROE",
        "NINF_MCAP",
        "NAN_DIV",
    }


# ---------------------------------------------------------------------------
# 3. CurrencyConversionService: per-pair TTL, INR triangulation, amount==0
#    validation, and negative INR formatting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_currency_per_pair_ttl_isolation():
    svc = CurrencyConversionService()
    svc._cache_duration = timedelta(seconds=60)

    fetch_mock = AsyncMock(
        side_effect=[
            (84.0, False),  # initial USD_INR
            (91.0, False),  # EUR_INR fetch
            (86.5, False),  # refreshed USD_INR after expiry
        ]
    )
    with patch.object(svc, "_fetch_exchange_rate", fetch_mock):
        r1 = await svc.get_exchange_rate("USD", "INR")
        assert float(r1) == pytest.approx(84.0)

        # Age USD_INR past TTL without expiring EUR_INR
        svc._pair_updated["USD_INR"] -= 120.0
        svc._pair_updated["INR_USD"] -= 120.0

        # Fetching EUR_INR must NOT reset USD_INR's TTL
        eur = await svc.get_exchange_rate("EUR", "INR")
        assert float(eur) == pytest.approx(91.0)

        # USD_INR must re-fetch now, while EUR_INR stays cached
        r2 = await svc.get_exchange_rate("USD", "INR")
        assert float(r2) == pytest.approx(86.5)
        eur_cached = await svc.get_exchange_rate("EUR", "INR")
        assert float(eur_cached) == pytest.approx(91.0)
        assert fetch_mock.call_count == 3


@pytest.mark.asyncio
async def test_currency_inr_triangulation_and_zero_amount_validation():
    svc = CurrencyConversionService()

    async def fake_fetch(src: str, dst: str):
        rates = {
            ("USD", "INR"): (84.0, False),
            ("EUR", "INR"): (90.0, False),
        }
        return rates[(src, dst)]

    with patch.object(svc, "_fetch_exchange_rate", side_effect=fake_fetch):
        usd_to_eur = await svc.get_exchange_rate("USD", "EUR")
        assert isinstance(usd_to_eur, FXRate)
        assert float(usd_to_eur) == pytest.approx(84.0 / 90.0)
        assert usd_to_eur.provenance == "live"
        assert not usd_to_eur.is_fallback

        converted = await svc.convert_amount(100.0, "USD", "EUR")
        assert converted == pytest.approx(100.0 * 84.0 / 90.0)

    # Zero amount still validates currency codes
    assert await svc.convert_amount(0.0, "USD", "INR") == 0.0
    with pytest.raises(ValueError, match="No exchange rate configured"):
        await svc.convert_amount(0.0, "XYZ", "INR")
    with pytest.raises(ValueError, match="No exchange rate configured"):
        await svc.convert_amount(0.0, "USD", "BOGUS")

    # Fallback propagation on cross-pair
    svc_fb = CurrencyConversionService()
    with patch.object(
        svc_fb,
        "_fetch_exchange_rate",
        side_effect=[(83.0, True), (90.0, False)],
    ):
        with pytest.raises(CurrencyUnavailableError):
            await svc_fb.convert_amount(10.0, "USD", "EUR", allow_fallback=False)


def test_currency_negative_inr_formatting():
    svc = CurrencyConversionService()
    assert svc.format_currency(-25_000_000.0, "INR") == "-₹2.50 Cr"
    assert svc.format_currency(-250_000.0, "INR") == "-₹2.50 L"
    assert svc.format_currency(-5_000.0, "INR") == "-₹5,000.00"
    assert svc.format_currency(-5_000.0, "USD") == "-$5,000.00"
    assert svc.format_currency_indian(-5_000.0, "INR") == "-₹5.00 K"
    assert svc.format_currency_indian(-25_000_000.0, "INR") == "-₹2.50 Cr"


# ---------------------------------------------------------------------------
# 4. FilingsAlertsService: negative drawdown threshold & exact deal ticker
# ---------------------------------------------------------------------------


def test_alerts_drawdown_negative_and_positive_thresholds():
    # Negative threshold convention: deeper drawdown (more negative) triggers
    assert _check_rule_condition("drawdown_pct", -15.0, -10.0) is True
    assert _check_rule_condition("drawdown_pct", -10.0, -10.0) is True
    assert _check_rule_condition("drawdown_pct", -5.0, -10.0) is False
    assert _check_rule_condition("drawdown_pct", 0.0, -10.0) is False

    # Positive magnitude threshold convention still works for signed or unsigned values
    assert _check_rule_condition("drawdown_pct", -15.0, 10.0) is True
    assert _check_rule_condition("drawdown_pct", 15.0, 10.0) is True
    assert _check_rule_condition("drawdown_pct", -5.0, 10.0) is False
    assert _check_rule_condition("drawdown_pct", 5.0, 10.0) is False


def test_bulk_block_deals_exact_symbol_matching(tmp_path):
    deals = [
        {"symbol": "RELIANCE", "client": "Fund A", "qty": 1000},
        {"symbol": "RELIANCE.NS", "client": "Fund B", "qty": 2000},
        {"symbol": "RELIANCEPOWER", "client": "Fund C", "qty": 3000},
        {"symbol": "REL", "client": "Fund D", "qty": 4000},
    ]
    fake_lake = SimpleNamespace(bulk_deals=lambda: deals)
    fake_bf = SimpleNamespace(lake=SimpleNamespace(default_lake=lambda: fake_lake))

    svc = FilingsAlertsService(db_path=tmp_path / "alerts.db", bfinance_loader=lambda: fake_bf)
    matched = svc.get_bulk_block_deals(ticker="RELIANCE.NS")
    assert [row["client"] for row in matched] == ["Fund A", "Fund B"]


# ---------------------------------------------------------------------------
# 5. allocations.half_up_to: Decimal(str(val)) avoids IEEE-754 drift
# ---------------------------------------------------------------------------


def test_allocations_half_up_to_avoids_ieee754_drift():
    assert half_up_to(1.005, 2) == 1.01
    assert half_up_to(2.675, 2) == 2.68
    assert half_up_to(-1.005, 2) == -1.01
    assert half_up_to(-2.675, 2) == -2.68
    assert half_up(2.5) == 3
    assert half_up(-2.5) == -3
    assert gross_exposure({"A": 0.1, "B": 0.2, "C": 0.7}) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 6. TradebookImporter: Groww Stock name with spaces + generic dedup taxes
# ---------------------------------------------------------------------------


def test_tradebook_groww_stock_name_with_spaces_and_generic_taxes_dedup():
    groww_csv = """Stock name,Type,Quantity,Value,Exchange,Exchange Order Id,Execution date and time,Order status
HDFC Bank,BUY,10,15000.00,NSE,GRW101,10-01-2024 10:15 AM,Executed
Tata Motors Ltd.,BUY,5,4500.00,NSE,GRW102,11-01-2024 11:00 AM,Executed
M & M,BUY,2,5000.00,BSE,GRW103,12-01-2024 12:00 PM,Executed
"""
    parsed_groww = parse_tradebook_csv(groww_csv)
    assert parsed_groww["format"] == "groww"
    assert parsed_groww["errors"] == []
    assert parsed_groww["parsed_count"] == 3
    assert [r["ticker"] for r in parsed_groww["rows"]] == [
        "HDFCBANK.NS",
        "TATAMOTORS.NS",
        "M&M.BO",
    ]

    generic_csv = """date,ticker,side,quantity,price,fees,taxes,currency
2024-03-01,INFY,BUY,10,1500.0,10.0,0.0,INR
2024-03-01,INFY,BUY,10,1500.0,10.0,12.50,INR
2024-03-01,INFY,BUY,10,1500.0,10.0,12.50,INR
"""
    parsed_gen = parse_tradebook_csv(generic_csv)
    assert parsed_gen["format"] == "generic"
    assert parsed_gen["errors"] == []
    # First two rows differ by taxes -> both kept; third is an exact duplicate of second -> skipped
    assert parsed_gen["parsed_count"] == 2
    assert parsed_gen["skipped_duplicates"] == 1
    assert [r["taxes"] for r in parsed_gen["rows"]] == [0.0, 12.5]


def test_derivatives_iv_surface_isolates_latest_trade_date():
    from app.services.derivatives_service import _extract_atm_iv_from_surface

    rows = [
        {"trade_date": "2026-04-01", "dte_days": 30, "atm_iv": 14.0},
        {"trade_date": "2026-04-10", "dte_days": 25, "atm_iv": 19.5},
        {"trade_date": "2026-04-10", "dte_days": 60, "atm_iv": 21.0},
    ]
    iv = _extract_atm_iv_from_surface(rows, dte_days=30)
    assert iv == pytest.approx(0.195)


def test_screener_parquet_supports_datalake_schema_and_fails_closed(tmp_path):
    from app.services.screener_service import query_screener_parquet

    pq_path = tmp_path / "market_screener_latest.parquet"
    pd.DataFrame(
        [
            {
                "Symbol": "TCS",
                "Close": 3850.0,
                "MarketCap_Cr": 1400000.0,
                "PE": 28.5,
                "ROCE_Pct": 55.0,
                "ROE_Pct": 45.0,
                "BookValue_Cr": 95000.0,
            },
            {
                "Symbol": "LOWROCE",
                "Close": 120.0,
                "MarketCap_Cr": 2000.0,
                "PE": 12.0,
                "ROCE_Pct": 5.0,
                "ROE_Pct": 4.0,
                "BookValue_Cr": 1500.0,
            },
        ]
    ).to_parquet(pq_path, index=False)

    res = query_screener_parquet(
        pq_path,
        min_roce=20.0,
        min_roe=20.0,
        max_pe=35.0,
        min_mcap_cr=5000.0,
        universe=["TCS", "LOWROCE"],
    )
    assert len(res) == 1
    assert res[0]["symbol"] == "TCS"
    assert res[0]["price"] == pytest.approx(3850.0)
    assert res[0]["roce_pct"] == pytest.approx(55.0)
    assert res[0]["roe_pct"] == pytest.approx(45.0)
    assert res[0]["book_value"] == pytest.approx(95000.0)

    with pytest.raises(ValueError, match="min_div_yield"):
        query_screener_parquet(pq_path, min_div_yield=2.0)


def test_cointegration_service_module_docstring_preserved():
    from app.services import cointegration_service

    assert cointegration_service.__doc__ is not None
    assert "Cointegration Pairs Scanner Service" in cointegration_service.__doc__
