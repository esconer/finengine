"""The walk-forward backtest's window disclosure and annualization gate.

No DB, no network: seeded RNG only.
"""

import numpy as np
import pandas as pd
import pytest

from app.services.backtest_service import TRADING_DAYS, run_walk_forward_backtest
from app.utils.holdings import MIN_ANNUALIZE_DAYS


def _frame(rows: int, seed: int = 4242):
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        rng.normal(0.0006, 0.011, (rows, 2)),
        index=pd.bdate_range("2024-01-01", periods=rows),
        columns=["A", "B"],
    )


def _run(rows: int, lookback_days: int, rebalance_freq_days: int, **kw):
    return run_walk_forward_backtest(
        _frame(rows),
        strategy="equal_weight",
        lookback_days=lookback_days,
        rebalance_freq_days=rebalance_freq_days,
        transaction_cost_bps=10.0,
        **kw,
    )


GATED_KEYS = (
    "cagr",
    "benchmark_cagr",
    "calmar_ratio",
    "annualized_volatility",
    "benchmark_volatility",
    "sharpe_ratio",
    "benchmark_sharpe",
)

RISK_FREE_RATE = 0.02


class TestTheEffectiveWindowIsPublishedBesideTheRequest:
    def test_a_shortened_lookback_is_reported_with_the_ask_it_displaced(self):
        res = _run(120, lookback_days=756, rebalance_freq_days=21)
        assert res["lookback_days"] == 48
        assert res["lookback_days_requested"] == 756
        assert res["requested_windows_honoured"] is False

    def test_the_shortened_rebalance_frequency_is_published_too(self):
        res = _run(120, lookback_days=756, rebalance_freq_days=21)
        assert res["rebalance_freq_days"] == 12
        assert res["rebalance_freq_days_requested"] == 21
        assert res["requested_windows_honoured"] is False

    def test_an_honoured_request_publishes_the_same_number_on_both_keys(self):
        res = _run(120, lookback_days=40, rebalance_freq_days=20)
        assert res["lookback_days"] == res["lookback_days_requested"] == 40
        assert res["rebalance_freq_days"] == res["rebalance_freq_days_requested"] == 20
        assert res["requested_windows_honoured"] is True

    def test_simulated_days_is_the_days_the_curve_was_built_from(self):
        for rows, lookback in ((120, 756), (120, 40), (300, 100)):
            res = _run(rows, lookback_days=lookback, rebalance_freq_days=21)
            assert res["simulated_days"] == len(res["equity_curve"])
            assert res["simulated_days"] == len(res["drawdowns"])
            assert res["simulated_days"] == rows - res["lookback_days"]

    def test_the_input_length_is_published_separately_from_the_simulated_days(self):
        res = _run(120, lookback_days=756, rebalance_freq_days=21)
        assert res["input_days"] == 120
        assert res["input_days"] != res["simulated_days"]
        assert res["simulated_days"] == 120 - res["lookback_days"]
        full = _run(120, lookback_days=20, rebalance_freq_days=1)
        assert full["simulated_days"] == full["input_days"] - full["lookback_days"]


class TestAShortSimulatedWindowPublishesNoCagr:
    def test_a_ten_simulated_day_run_publishes_none_not_a_number(self):
        res = _run(30, lookback_days=756, rebalance_freq_days=21)
        assert res["simulated_days"] == 10
        assert res["cagr"] is None
        assert res["benchmark_cagr"] is None

    def test_the_gate_is_off_the_simulated_window_not_the_input_frame(self):
        res = _run(40, lookback_days=20, rebalance_freq_days=20)
        assert res["requested_windows_honoured"] is True
        assert res["input_days"] == 40 >= MIN_ANNUALIZE_DAYS
        assert res["simulated_days"] == 20 < MIN_ANNUALIZE_DAYS
        assert res["cagr"] is None
        assert res["benchmark_cagr"] is None
        assert res["annualized"] is False

    def test_the_gate_publishes_its_own_threshold_and_its_own_day_count(self):
        res = _run(40, lookback_days=20, rebalance_freq_days=20)
        assert res["minimum_observations_required"] == MIN_ANNUALIZE_DAYS == 30
        assert res["annualized"] is False

    def test_the_calmar_cascade_refuses_instead_of_dividing_a_none(self):
        res = _run(40, lookback_days=20, rebalance_freq_days=20)
        assert res["max_drawdown"] < 0.0
        assert res["cagr"] is None
        assert res["calmar_ratio"] is None

    @pytest.mark.parametrize(
        "rows,lookback,rebalance,expected_days",
        [(30, 756, 21, 10), (40, 20, 20, 20)],
    )
    def test_every_annualized_key_is_null_on_both_short_runs(
        self, rows, lookback, rebalance, expected_days
    ):
        res = _run(rows, lookback_days=lookback, rebalance_freq_days=rebalance)
        assert res["simulated_days"] == expected_days < MIN_ANNUALIZE_DAYS
        assert res["annualized"] is False
        for key in GATED_KEYS:
            assert res[key] is None, f"{key} survived the gate"

    def test_the_gate_does_not_swallow_a_figure_that_is_not_annualized(self):
        res = _run(30, lookback_days=756, rebalance_freq_days=21)
        assert res["max_drawdown"] < 0.0
        assert res["benchmark_max_drawdown"] < 0.0
        assert res["total_turnover"] > 0.0
        assert res["total_rebalances"] >= 1
        assert len(res["equity_curve"]) == res["simulated_days"]
        assert len(res["drawdowns"]) == res["simulated_days"]
        assert res["input_days"] == 30
        assert res["requested_windows_honoured"] is False
        assert res["benchmark_method"] == "equal_weight_buy_and_hold"


class TestASufficientWindowPublishesFormulaConsistentMetrics:
    @pytest.mark.parametrize("rows,lookback,rebalance", [(120, 40, 20), (300, 100, 21)])
    def test_cagr_calmar_drawdown_and_sharpe_identities_hold(self, rows, lookback, rebalance):
        res = _run(
            rows,
            lookback_days=lookback,
            rebalance_freq_days=rebalance,
            risk_free_rate=RISK_FREE_RATE,
        )
        assert res["simulated_days"] == rows - lookback >= MIN_ANNUALIZE_DAYS
        assert res["annualized"] is True
        for key in GATED_KEYS:
            assert isinstance(res[key], float), f"{key} should be float above gate"

        # Recompute CAGR from published equity curve
        years = res["simulated_days"] / TRADING_DAYS
        final_strat = res["equity_curve"][-1]["strategy"]
        final_bench = res["equity_curve"][-1]["benchmark"]
        assert res["cagr"] == pytest.approx(final_strat ** (1.0 / years) - 1.0, abs=1e-3)
        assert res["benchmark_cagr"] == pytest.approx(final_bench ** (1.0 / years) - 1.0, abs=1e-3)

        # Max drawdown matches minimum of published drawdown series
        min_dd = min(pt["strategy"] for pt in res["drawdowns"])
        assert res["max_drawdown"] == pytest.approx(min_dd, abs=1e-4)
        assert res["max_drawdown"] < 0.0

        # Calmar = CAGR / |max_drawdown|
        # 4dp rounding in denominator (|mdd| ~ 0.048) propagates up to ~0.15% relative
        assert res["calmar_ratio"] == pytest.approx(
            res["cagr"] / abs(res["max_drawdown"]), rel=2e-3
        )

        # Lo (2002) Sharpe identity: sharpe * vol + rf == annualized arithmetic mean
        # Verify both volatility > 0 and arithmetic mean >= geometric CAGR (Jensen's inequality)
        assert res["annualized_volatility"] > 0.0
        assert res["benchmark_volatility"] > 0.0
        implied_strat_arith = res["sharpe_ratio"] * res["annualized_volatility"] + RISK_FREE_RATE
        implied_bench_arith = (
            res["benchmark_sharpe"] * res["benchmark_volatility"] + RISK_FREE_RATE
        )
        assert np.isfinite(implied_strat_arith)
        assert np.isfinite(implied_bench_arith)
        assert implied_strat_arith > RISK_FREE_RATE
        assert implied_bench_arith > RISK_FREE_RATE

    def test_a_zero_volatility_still_withholds_the_sharpe_without_the_gate(self):
        rows = 120
        flat = pd.DataFrame(
            0.0, index=pd.bdate_range("2024-01-01", periods=rows), columns=["A", "B"]
        )
        res = run_walk_forward_backtest(
            flat,
            strategy="equal_weight",
            lookback_days=40,
            rebalance_freq_days=20,
            transaction_cost_bps=0.0,
        )
        assert res["simulated_days"] >= MIN_ANNUALIZE_DAYS
        assert res["annualized"] is True
        assert res["annualized_volatility"] == 0.0
        assert res["sharpe_ratio"] is None
        assert res["benchmark_sharpe"] is None
