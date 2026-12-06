"""An unoccupied HMM state must not be ranked on a CAGR that was never measured.

An unoccupied state publishes `ann_ret: None` with `ann_ret_method: "no_observations"`
and is placed at the worst label slot (`crisis`) rather than competing for `calm`/`bull`
on a fabricated 0.0.
"""

import json

import numpy as np
import pandas as pd
import pytest

from app.services import regime_service as rs
from app.services.regime_service import _label_states_by_risk, classify

SEED = 20260214
REGIME_RANK = {"crisis": 0, "calm": 1, "bull": 2}
DRAWDOWN_DAYS = 60
LOSING_STATE_DAYS = 30
EMPTY_STATE = 2
LOSING_STATE = 1
EMPTY_ROW = 1


class TestAnUnmeasuredStateIsNotRankedInTheMeasuredRange:
    @staticmethod
    def _table():
        return pd.DataFrame(
            {"cagr": [-0.42, None, 0.31], "ann_vol": [0.25, None, 0.18]},
            index=[0, 1, 2],
        )

    def test_the_empty_state_is_not_labelled_calm_or_bull(self):
        labels = _label_states_by_risk(self._table())
        assert labels[EMPTY_ROW] not in {"bull", "calm"}

    def test_the_measured_states_keep_their_order_around_the_unmeasured_one(self):
        labels = _label_states_by_risk(self._table())
        assert REGIME_RANK[labels[2]] > REGIME_RANK[labels[0]]

    def test_every_state_is_still_labelled_exactly_once(self):
        labels = _label_states_by_risk(self._table())
        assert sorted(labels) == [0, 1, 2]
        assert sorted(labels.values()) == ["bull", "calm", "crisis"]

    def test_the_ordering_is_invariant_to_row_order(self):
        table = self._table()
        assert _label_states_by_risk(table.iloc[::-1]) == _label_states_by_risk(table)
        assert _label_states_by_risk(table.iloc[[2, 0, 1]]) == _label_states_by_risk(table)

    def test_the_ann_ret_fallback_column_is_ordered_the_same_way(self):
        table = pd.DataFrame(
            {"ann_ret": [-0.42, None, 0.31], "ann_vol": [0.25, None, 0.18]},
            index=[0, 1, 2],
        )
        labels = _label_states_by_risk(table)
        assert labels[EMPTY_ROW] not in {"bull", "calm"}

    def test_a_fully_measured_table_orders_exactly_as_before(self):
        table = pd.DataFrame(
            {"cagr": [-0.42, 0.02, 0.31], "ann_vol": [0.25, 0.20, 0.18]},
            index=[0, 1, 2],
        )
        assert _label_states_by_risk(table) == {0: "crisis", 1: "calm", 2: "bull"}

    def test_a_measured_zero_is_still_ranked_on_its_merits(self):
        table = pd.DataFrame(
            {"cagr": [-0.42, 0.0, 0.31], "ann_vol": [0.25, 0.20, 0.18]},
            index=[0, 1, 2],
        )
        assert _label_states_by_risk(table) == {0: "crisis", 1: "calm", 2: "bull"}


def _frame_with_a_leading_drawdown(seed=SEED, periods=900):
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0006, 0.011, periods)
    rets[:DRAWDOWN_DAYS] = -0.05
    dates = pd.bdate_range("2020-01-01", periods=periods)
    close = 100.0 * np.cumprod(1.0 + rets)
    return pd.DataFrame({"adj_close": pd.Series(close, index=dates)})


@pytest.fixture(scope="module")
def payload_with_an_unoccupied_state():
    from hmmlearn.hmm import GaussianHMM

    original = GaussianHMM.predict

    def only_two_states(self, X, *args, **kwargs):
        states = np.zeros(len(X), dtype=int)
        states[:LOSING_STATE_DAYS] = LOSING_STATE
        assert EMPTY_STATE not in set(states.tolist())
        return states

    GaussianHMM.predict = only_two_states
    try:
        payload = classify(_frame_with_a_leading_drawdown())
    finally:
        GaussianHMM.predict = original
    assert payload is not None
    return payload


class TestAnUnoccupiedStateIsPublishedWithoutAFabricatedFigure:
    def test_exactly_one_state_captured_no_days(self, payload_with_an_unoccupied_state):
        rows = payload_with_an_unoccupied_state["states"]
        unoccupied = [r for r in rows if r["observations"] == 0]
        assert len(unoccupied) == 1
        assert unoccupied[0]["historical_days_pct"] == 0.0

    def test_an_unoccupied_state_publishes_no_annualized_return(self, payload_with_an_unoccupied_state):
        row = next(
            r for r in payload_with_an_unoccupied_state["states"] if r["observations"] == 0
        )
        assert row["ann_ret"] is None
        assert row["ann_ret_method"] == "no_observations"
        assert row["annualization_factor"] is None
        assert row["ann_vol"] is None

    def test_an_unoccupied_state_is_never_labelled_calm_or_bull(self, payload_with_an_unoccupied_state):
        row = next(
            r for r in payload_with_an_unoccupied_state["states"] if r["observations"] == 0
        )
        assert row["regime"] not in {"bull", "calm"}

    def test_the_state_is_still_visible_rather_than_dropped(self, payload_with_an_unoccupied_state):
        rows = payload_with_an_unoccupied_state["states"]
        assert len(rows) == rs.REGIME_STATES
        assert {r["regime"] for r in rows} == set(REGIME_RANK)

    def test_the_measured_states_are_unaffected_by_the_empty_one(self, payload_with_an_unoccupied_state):
        rows = payload_with_an_unoccupied_state["states"]
        measured = {r["regime"]: r for r in rows if r["observations"] > 0}
        assert len(measured) == 2
        for row in measured.values():
            assert row["ann_ret"] is not None
            assert row["ann_ret_method"] == "geometric_cagr_from_compounded_state_returns"
        ranked = sorted(measured.values(), key=lambda r: r["ann_ret"])
        assert REGIME_RANK[ranked[1]["regime"]] > REGIME_RANK[ranked[0]["regime"]]

    def test_the_withheld_state_is_publishable_as_json(self, payload_with_an_unoccupied_state):
        states = payload_with_an_unoccupied_state["states"]
        dumped = json.dumps(states, allow_nan=False)
        assert json.loads(dumped)[0]["observations"] is not None
