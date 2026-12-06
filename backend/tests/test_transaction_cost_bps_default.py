"""`transaction_cost_bps` must charge the statutory NSE delivery round trip.

`run_walk_forward_backtest` measures one-way turnover:

    turnover = 0.5 * sum|dw|

where a 100% A -> B rotation has `turnover = 1.0` (selling 100% of A and buying
100% of B = two-way traded notional `sum|dw| = 2.0 * turnover`).
`transaction_cost_bps` is a ONE-WAY rate (`11.125 bps` default), applied to the
two-way traded notional `2.0 * turnover`, so a 100% A -> B rotation charges the
full statutory NSE equity delivery round trip of `22.25 bps` (`2 * 11.125 bps`).

No DB, no network: seeded RNG and stubbed optimizer.
"""

from __future__ import annotations

import inspect

import numpy as np
import pandas as pd
import pytest

from app.api.analytics import BacktestRequest
from app.services import backtest_service
from app.services.backtest_service import (
    DEFAULT_TRANSACTION_COST_BPS,
    run_walk_forward_backtest,
)

# Statutory NSE equity delivery levies (brokerage excluded)
STT_PCT = 0.100                      # buy AND sell
STAMP_DUTY_PCT = 0.015               # BUY ONLY
NSE_TXN_PCT = 0.0030699              # buy AND sell
SEBI_TURNOVER_PCT = 10 / 1e7 * 100   # Rs 10/crore, both sides
GST_RATE = 0.18                      # on (exchange txn + SEBI) only

ROUND_TRIP_LOWER_BPS = 22.0
ROUND_TRIP_UPPER_BPS = 23.0


def _statutory_round_trip_bps() -> float:
    """Delivery round trip from the component table, in bps."""
    buy = (
        STT_PCT + STAMP_DUTY_PCT + NSE_TXN_PCT + SEBI_TURNOVER_PCT
        + GST_RATE * (NSE_TXN_PCT + SEBI_TURNOVER_PCT)
    )
    sell = (
        STT_PCT + NSE_TXN_PCT + SEBI_TURNOVER_PCT
        + GST_RATE * (NSE_TXN_PCT + SEBI_TURNOVER_PCT)
    )
    return (buy + sell) * 100.0


STATUTORY_ROUND_TRIP_BPS = _statutory_round_trip_bps()


def _frame(rows: int = 300, seed: int = 99):
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        rng.normal(0.0006, 0.011, (rows, 2)),
        index=pd.bdate_range("2024-01-01", periods=rows),
        columns=["A", "B"],
    )


@pytest.fixture()
def stubbed_optimizer(monkeypatch):
    def _fake(returns, strategy=None, risk_free_rate=None):
        return {"weights": {"A": 0.8, "B": 0.2}}

    monkeypatch.setattr(backtest_service, "optimize", _fake)


class TestTheDefaultIsTheMeasuredFigure:
    def test_the_statutory_table_reproduces_the_documented_band(self):
        assert ROUND_TRIP_LOWER_BPS <= STATUTORY_ROUND_TRIP_BPS <= ROUND_TRIP_UPPER_BPS

    def test_the_default_charges_the_statutory_round_trip(self):
        assert DEFAULT_TRANSACTION_COST_BPS == pytest.approx(11.125)
        charged = 2.0 * DEFAULT_TRANSACTION_COST_BPS
        assert charged == pytest.approx(22.25)
        assert ROUND_TRIP_LOWER_BPS <= charged <= ROUND_TRIP_UPPER_BPS
        assert charged == pytest.approx(STATUTORY_ROUND_TRIP_BPS, abs=0.05)


class TestFullRotationChargesFullRoundTrip:
    def test_100_percent_a_to_b_rotation_charges_exact_22_25_bps(self, monkeypatch):
        """A 100% A->B rotation (turnover=1.0) sells 100% A and buys 100% B -> 22.25 bps."""
        # Zero returns so weights do not drift between rebalances.
        flat = pd.DataFrame(
            0.0,
            index=pd.bdate_range("2024-01-01", periods=60),
            columns=["A", "B"],
        )
        targets = iter([
            {"weights": {"A": 1.0, "B": 0.0}},  # from [0.5, 0.5] -> turnover 0.5
            {"weights": {"A": 0.0, "B": 1.0}},  # from [1.0, 0.0] -> turnover 1.0 (full rotation)
        ])

        def _fake(returns, strategy=None, risk_free_rate=None):
            return next(targets, {"weights": {"A": 0.0, "B": 1.0}})

        monkeypatch.setattr(backtest_service, "optimize", _fake)
        res = run_walk_forward_backtest(
            flat, strategy="hrp", lookback_days=20, rebalance_freq_days=20,
        )
        full_rotation_event = res["rebalance_events"][1]
        assert full_rotation_event["turnover"] == pytest.approx(1.0)
        # 2.0 * 1.0 * (11.125 / 10000) = 0.002225 (exact 22.25 bps)
        assert full_rotation_event["cost_penalty"] == pytest.approx(22.25 / 10000.0, abs=1e-6)

    def test_engine_bills_round_trip_per_unit_one_way_turnover(self, stubbed_optimizer):
        res = run_walk_forward_backtest(
            _frame(), strategy="hrp", lookback_days=100, rebalance_freq_days=21,
        )
        turnover = sum(e["turnover"] for e in res["rebalance_events"])
        cost = sum(e["cost_penalty"] for e in res["rebalance_events"])
        assert turnover > 0
        # cost = 2.0 * turnover * (transaction_cost_bps / 10000)
        round_trip_bps = cost / turnover * 10000.0
        assert round_trip_bps == pytest.approx(22.25, abs=0.15)

    def test_cost_tracks_the_rate_the_caller_passes(self, stubbed_optimizer):
        kw = dict(strategy="hrp", lookback_days=100, rebalance_freq_days=21)
        base = run_walk_forward_backtest(_frame(), **kw)
        dearer = run_walk_forward_backtest(
            _frame(), transaction_cost_bps=2 * DEFAULT_TRANSACTION_COST_BPS, **kw,
        )
        assert base["total_turnover"] == dearer["total_turnover"]
        assert sum(e["cost_penalty"] for e in dearer["rebalance_events"]) > sum(
            e["cost_penalty"] for e in base["rebalance_events"]
        )


class TestBothEntryPointsShareOneConstant:
    def test_the_request_field_reads_the_service_default(self):
        assert BacktestRequest().transaction_cost_bps == DEFAULT_TRANSACTION_COST_BPS

    def test_the_service_signature_default_is_the_constant(self):
        assert (
            inspect.signature(run_walk_forward_backtest)
            .parameters["transaction_cost_bps"].default
            == DEFAULT_TRANSACTION_COST_BPS
        )


class TestTheNegativeGuardIsIntact:
    @pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
    def test_a_negative_or_nonfinite_bps_is_still_refused(self, bad):
        with pytest.raises(ValueError):
            run_walk_forward_backtest(
                _frame(), strategy="hrp", transaction_cost_bps=bad,
            )

    def test_zero_is_still_accepted(self):
        res = run_walk_forward_backtest(
            _frame(), strategy="hrp", transaction_cost_bps=0.0,
        )
        assert res["total_rebalances"] > 0