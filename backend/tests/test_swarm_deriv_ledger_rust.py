"""Regression & parity tests for T-04 (deriv-ledger-rust)."""

from __future__ import annotations

from datetime import date
import math

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import Base
from app.services import rust_accel
from app.services.derivatives_service import (
    DerivativesService,
    _bs_price_greeks_python,
)
from app.services.ledger_service import (
    generate_indian_tax_report,
    record_transaction,
)


@pytest.fixture
async def ledger_db() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


class TestRollingVolCancellation:
    def test_rolling_vol_recovers_after_huge_returns_exit(self) -> None:
        returns = [1.0e10, 1.0e10 + 1.0, 0.01, -0.02, 0.03, -0.01, 0.02]
        vol, sharpe = rust_accel.compute_rolling_sharpe_vol(
            returns, window=3, rf_daily=0.0, annualization=252.0, force_python=True
        )
        expected_vol_6 = math.sqrt(39.0 / 90000.0) * math.sqrt(252.0)
        assert vol[6] == pytest.approx(expected_vol_6, rel=1e-12, abs=1e-12)
        assert vol[6] == pytest.approx(0.3305, abs=1e-4)
        assert math.isfinite(sharpe[6])

        expected_vol_4 = math.sqrt(57.0 / 90000.0) * math.sqrt(252.0)
        assert vol[4] == pytest.approx(expected_vol_4, rel=1e-12, abs=1e-12)


class TestIndianFifoLeapYearRule:
    def test_exact_12_calendar_months_across_leap_year_is_stcg(self) -> None:
        buy_ord = date(2023, 6, 1).toordinal()
        sell_anniv = date(2024, 6, 1).toordinal()  # 366 days (spans Feb 29, 2024) -> STCG
        sell_next = date(2024, 6, 2).toordinal()  # 367 days (> 12 calendar months) -> LTCG

        stcg, ltcg, matched, _ = rust_accel.fifo_indian_tax_lots(
            [(buy_ord, 10.0, 100.0, True, None), (sell_anniv, 10.0, 150.0, False, None)],
            force_python=True,
        )
        assert matched[0][6] == 366
        assert matched[0][7] is False
        assert stcg == pytest.approx(500.0)
        assert ltcg == pytest.approx(0.0)

        stcg2, ltcg2, matched2, _ = rust_accel.fifo_indian_tax_lots(
            [(buy_ord, 10.0, 100.0, True, None), (sell_next, 10.0, 150.0, False, None)],
            force_python=True,
        )
        assert matched2[0][6] == 367
        assert matched2[0][7] is True
        assert stcg2 == pytest.approx(0.0)
        assert ltcg2 == pytest.approx(500.0)

    def test_feb_29_acquisition_anniversary_rule(self) -> None:
        buy_ord = date(2024, 2, 29).toordinal()
        sell_feb28 = date(2025, 2, 28).toordinal()
        sell_mar01 = date(2025, 3, 1).toordinal()

        _, _, m_stcg, _ = rust_accel.fifo_indian_tax_lots(
            [(buy_ord, 5.0, 100.0, True, None), (sell_feb28, 5.0, 120.0, False, None)],
            force_python=True,
        )
        assert m_stcg[0][7] is False

        _, _, m_ltcg, _ = rust_accel.fifo_indian_tax_lots(
            [(buy_ord, 5.0, 100.0, True, None), (sell_mar01, 5.0, 120.0, False, None)],
            force_python=True,
        )
        assert m_ltcg[0][7] is True


class TestOverflowParityGuards:
    def test_bs_price_greeks_extreme_rate_raises_value_error_not_overflow(self) -> None:
        with pytest.raises(ValueError, match="discount factors overflowed"):
            rust_accel.bs_price_greeks(
                100.0, 100.0, 1.0, -1000.0, 0.0, 0.2, True, force_python=True
            )

    def test_implied_volatility_extreme_rate_returns_none_not_overflow(self) -> None:
        res = rust_accel.implied_volatility(
            10.0, 100.0, 100.0, 1.0, -1000.0, 0.0, True, force_python=True
        )
        assert res is None

    def test_cornish_fisher_var_extreme_returns_no_overflow(self) -> None:
        val = rust_accel.cornish_fisher_var(
            [1.0e100, -1.0e100, 0.0, 0.01], confidence=0.95, force_python=True
        )
        assert math.isfinite(val)
        assert val == pytest.approx(0.0)

    def test_monte_carlo_stress_paths_extreme_drift_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="overflowed"):
            rust_accel.monte_carlo_stress_paths(
                [1.0],
                [1000.0],
                [[0.0001]],
                n_paths=100,
                horizon_days=1,
                seed=42,
                force_python=True,
            )


class TestDerivativesPrecisionAndDividendYield:
    def test_deep_otm_put_delta_avoids_cancellation(self) -> None:
        # Deep OTM put: d1 ~= 16.2, so norm.cdf(d1) rounds to 1.0 in float64,
        # but -df_q * norm.cdf(-d1) preserves exact negative tail delta.
        res = _bs_price_greeks_python(
            spot=500.0,
            strike=100.0,
            time_to_expiry=0.25,
            risk_free_rate=0.05,
            volatility=0.20,
            option_type="put",
            dividend_yield=0.02,
        )
        assert res["delta"] < 0.0
        assert math.isfinite(res["delta"])

    def test_enrich_option_chain_respects_optional_dividend_yield(self) -> None:
        calls = [{"strike": 100.0, "last_price": 10.0, "implied_volatility": 0.20, "open_interest": 100}]
        puts = [{"strike": 100.0, "last_price": 8.0, "implied_volatility": 0.20, "open_interest": 100}]

        chain_q0 = DerivativesService.enrich_option_chain(
            symbol="NIFTY",
            spot=100.0,
            calls_raw=calls,
            puts_raw=puts,
            expiry="2027-06-01",
            risk_free_rate=0.06,
            as_of=date(2026, 6, 1),
        )
        chain_q4 = DerivativesService.enrich_option_chain(
            symbol="NIFTY",
            spot=100.0,
            calls_raw=calls,
            puts_raw=puts,
            expiry="2027-06-01",
            risk_free_rate=0.06,
            as_of=date(2026, 6, 1),
            dividend_yield=0.04,
        )

        # Positive dividend yield reduces call price/delta and increases put price.
        assert chain_q4["calls"][0]["theoretical_price"] < chain_q0["calls"][0]["theoretical_price"]
        assert chain_q4["calls"][0]["delta"] < chain_q0["calls"][0]["delta"]
        assert chain_q4["puts"][0]["theoretical_price"] > chain_q0["puts"][0]["theoretical_price"]


class TestLedgerGrandfatheringBuyFeeHandling:
    @pytest.mark.asyncio
    async def test_sec112a_grandfathering_does_not_double_deduct_buy_fees(
        self, ledger_db: AsyncSession
    ) -> None:
        # Buy 100 @ 500 with Rs 1,000 buy fees (unit_cost=500, unit_cost_net=510).
        # Sell 100 @ 2800 with Rs 500 sell fees.
        # FMV on 31-Jan-2018 = 960 -> overrides acquisition cost (including pre-2018 buy fees).
        # Gross LTCG = (2800 - 960) * 100 = 184,000; only sell fee (500) is deductible -> net = 183,500.
        await record_transaction(
            ledger_db,
            {
                "ticker": "RELIANCE.NS",
                "txn_type": "BUY",
                "trade_date": "2016-05-01",
                "quantity": 100,
                "price": 500.0,
                "fees": 1000.0,
                "currency": "INR",
            },
        )
        await record_transaction(
            ledger_db,
            {
                "ticker": "RELIANCE.NS",
                "txn_type": "SELL",
                "trade_date": "2024-08-15",
                "quantity": 100,
                "price": 2800.0,
                "fees": 500.0,
                "currency": "INR",
            },
        )

        report = await generate_indian_tax_report(
            ledger_db,
            portfolio_id="default",
            financial_year="FY2024-25",
            grandfathering_fmv={"RELIANCE.NS": 960.0},
        )
        disp = report["disposals"][0]
        assert disp["grandfathered"] is True
        assert disp["deemed_cost_unit"] == pytest.approx(960.0)
        assert disp["allocated_fees"] == pytest.approx(500.0)
        assert disp["realized_pnl_gross"] == pytest.approx(184_000.0)
        assert disp["realized_pnl_net"] == pytest.approx(183_500.0)
        assert report["summary"]["ltcg_net"] == pytest.approx(183_500.0)
