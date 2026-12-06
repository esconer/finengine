"""Regression tests for `regime_service.classify` volatility pooling,
`ann_ret_method` disclosure, and symmetric sticky transition prior.
"""

import numpy as np
import pandas as pd
import pytest

from app.services import regime_service as rs
from app.services.regime_service import _label_states_by_risk, classify

SEED = 20260214
WINDOW = rs.REGIME_FEATURE_WINDOW_DAYS
YEAR = rs.TRADING_DAYS_PER_YEAR

ALLOWED_ANN_RET_METHODS = {
    "geometric_cagr_from_compounded_state_returns",
    "arithmetic_mean_fallback_product_negative",
    "no_observations",
}


def _benchmark_frame(seed=SEED, periods=900):
    """Regime-switching synthetic benchmark, so the 3 states are distinct."""
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0006, 0.011, periods)
    rets[300:340] = rng.normal(-0.011, 0.021, 40)   # crisis stretch
    rets[600:640] = rng.normal(0.004, 0.026, 40)    # bull stretch
    dates = pd.bdate_range("2020-01-01", periods=periods)
    close = 100.0 * np.exp(np.cumsum(rets))
    return pd.DataFrame({"adj_close": pd.Series(close, index=dates)})


def _mirror_classify_internals(frame):
    """Reproduce `classify`'s feature construction and symmetric-prior HMM fit."""
    close = frame["adj_close"].astype(float)
    ret_1d = close.pct_change().dropna()
    ret21 = np.log(close / close.shift(WINDOW)).dropna()
    vol21 = (ret_1d.rolling(WINDOW).std() * np.sqrt(YEAR)).dropna()
    common = ret21.index.intersection(vol21.index)
    feats = pd.concat(
        [ret21.loc[common].rename("ret21"), vol21.loc[common].rename("vol21")], axis=1
    ).dropna()

    from hmmlearn.hmm import GaussianHMM
    from sklearn.preprocessing import StandardScaler

    x_scaled = StandardScaler().fit_transform(feats.values)
    hmm = GaussianHMM(
        n_components=rs.REGIME_STATES,
        covariance_type=rs.HMM_COVARIANCE_TYPE,
        init_params="mc",
        params="mc",
        random_state=rs.HMM_RANDOM_STATE,
        n_iter=rs.HMM_N_ITER,
        tol=rs.HMM_TOL,
    )
    hmm.startprob_ = np.full(rs.REGIME_STATES, 1.0 / rs.REGIME_STATES)
    hmm.transmat_ = np.array([
        [0.96, 0.02, 0.02],
        [0.02, 0.96, 0.02],
        [0.02, 0.02, 0.96],
    ])
    hmm.fit(x_scaled)
    states = hmm.predict(x_scaled)

    return {
        "ret_1d": ret_1d,
        "vol21": vol21,
        "common": common,
        "states": states,
    }


@pytest.fixture(scope="module")
def classified():
    frame = _benchmark_frame()
    payload = classify(frame)
    assert payload is not None
    return {"frame": frame, "payload": payload, "internals": _mirror_classify_internals(frame)}


@pytest.fixture(scope="module")
def per_state(classified):
    """State-for-state published figures vs. pooled daily variance and mean-of-sigmas."""
    internals = classified["internals"]
    published = classified["payload"]["states"]
    rows = []
    for state in range(rs.REGIME_STATES):
        mask = internals["states"] == state
        r_sub = internals["ret_1d"].loc[internals["common"]].values[mask]
        rows.append(
            {
                "state": state,
                "n": len(r_sub),
                "published": published[state],
                "mean_of_annualised_sigmas": float(
                    internals["vol21"].loc[internals["common"]].values[mask].mean()
                ),
                "pooled_daily_variance": float(np.sqrt(YEAR * np.var(r_sub, ddof=1))),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# ann_vol: pooled daily variance (Jensen-correct), ddof=1
# ---------------------------------------------------------------------------
class TestAnnVolIsPooledVarianceNotMeanOfAnnualisedSigmas:
    def test_published_ann_vol_is_the_jensen_correct_pooled_figure(self, per_state):
        for row in per_state:
            assert row["published"]["ann_vol"] == pytest.approx(
                row["pooled_daily_variance"], abs=1e-4
            )
            assert row["published"]["observations"] == row["n"]

    def test_published_ann_vol_is_no_longer_the_mean_of_annualised_sigmas(self, per_state):
        for row in per_state:
            assert row["published"]["ann_vol"] != pytest.approx(
                row["mean_of_annualised_sigmas"], abs=1e-4
            )
            assert row["mean_of_annualised_sigmas"] < row["pooled_daily_variance"]

    def test_labels_are_ordered_by_cagr_independent_of_ann_vol(self, per_state):
        table = pd.DataFrame(
            {
                "cagr": [row["published"]["ann_ret"] for row in per_state],
                "ann_vol": [row["published"]["ann_vol"] for row in per_state],
            },
            index=[row["state"] for row in per_state],
        )
        baseline = _label_states_by_risk(table)
        assert _label_states_by_risk(table.iloc[::-1]) == baseline
        rescaled = table.copy()
        rescaled["ann_vol"] = 1e6
        assert _label_states_by_risk(rescaled) == baseline
        assert set(baseline.values()) == {"crisis", "calm", "bull"}


# ---------------------------------------------------------------------------
# ann_ret_method disclosure & extreme loss day behavior
# ---------------------------------------------------------------------------
class TestAnnRetPublishesWhichDefinitionProducedIt:
    def test_every_state_row_carries_a_disclosed_method(self, classified):
        rows = classified["payload"]["states"]
        assert len(rows) == rs.REGIME_STATES
        for row in rows:
            assert row["ann_ret_method"] in ALLOWED_ANN_RET_METHODS
        assert {row["ann_ret_method"] for row in rows} == {
            "geometric_cagr_from_compounded_state_returns"
        }

    def test_a_total_loss_day_is_refused_by_scaler(self):
        dates = pd.bdate_range("2020-01-01", periods=900)
        rng = np.random.default_rng(7)
        rets = rng.normal(0.0006, 0.012, 900)
        rets[300:340] = rng.normal(-0.011, 0.021, 40)
        rets[600:640] = rng.normal(0.004, 0.026, 40)
        rets[700] = -1.0
        with pytest.raises(ValueError, match="infinity"):
            classify(pd.Series(rets, index=dates), is_returns=True)

    def test_a_worse_than_total_loss_day_is_dropped_before_it_can_switch(self):
        dates = pd.bdate_range("2020-01-01", periods=900)
        rng = np.random.default_rng(7)
        rets = rng.normal(0.0006, 0.012, 900)
        rets[300:340] = rng.normal(-0.011, 0.021, 40)
        rets[600:640] = rng.normal(0.004, 0.026, 40)
        rets[700] = -1.5
        payload = classify(pd.Series(rets, index=dates), is_returns=True)
        assert payload is not None
        assert {row["ann_ret_method"] for row in payload["states"]} == {
            "geometric_cagr_from_compounded_state_returns"
        }


# ---------------------------------------------------------------------------
# Transition matrix: permutation-invariant symmetric sticky prior
# ---------------------------------------------------------------------------
class TestTransitionMatrixSymmetricStickyPrior:
    def test_payload_declares_configured_sticky_prior_basis(self, classified):
        payload = classified["payload"]
        assert payload["transition_matrix_basis"] == "configured_sticky_prior_not_fitted"
        assert {row["regime"] for row in payload["states"]} == {"crisis", "calm", "bull"}

    def test_published_transition_matrix_is_symmetric_96_diag_2_off_diag(self, classified):
        matrix = classified["payload"]["transition_matrix"]
        assert set(matrix.keys()) == {"crisis", "calm", "bull"}
        for src, row in matrix.items():
            assert set(row.keys()) == {"crisis", "calm", "bull"}
            for dst, val in row.items():
                assert val == (96.0 if src == dst else 2.0)
            assert sum(row.values()) == pytest.approx(100.0)