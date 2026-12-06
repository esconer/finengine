"""Issue 04: regime posterior precision — small posteriors must survive the service.

`classify` rounds `regime_probabilities` to 4dp so small tails (0.04%) survive.
The transition matrix uses the permutation-invariant symmetric sticky prior
(96.0% diagonal, 2.0% off-diagonal) rounded to 1dp.
"""

from unittest.mock import patch

import numpy as np
import pandas as pd

from app.services.regime_service import classify


class _FakeScaler:
    def fit_transform(self, x):
        return np.asarray(x, dtype=float)


class _FakeHMM:
    def __init__(self, *args, **kwargs):
        self.startprob_ = np.full(3, 1.0 / 3.0)
        self.transmat_ = np.eye(3)

    def fit(self, x):
        return self

    def predict(self, x):
        return np.array([i % 3 for i in range(len(x))])

    def predict_proba(self, x):
        n = len(x)
        return np.tile(np.array([0.6, 0.3996, 0.0004]), (n, 1))


def _bench_df():
    rng = np.random.default_rng(7)
    dates = pd.date_range("2024-01-01", periods=300, freq="B")
    close = 100 * np.cumprod(1 + rng.normal(0.0005, 0.01, 300))
    return pd.DataFrame(
        {"close": close, "high": close * 1.005, "low": close * 0.995},
        index=dates,
    )


def _classify_with_tiny_tail():
    with (
        patch("sklearn.preprocessing.StandardScaler", _FakeScaler),
        patch("hmmlearn.hmm.GaussianHMM", _FakeHMM),
    ):
        return classify(_bench_df())


def test_small_posterior_survives_unrounded_to_zero():
    res = _classify_with_tiny_tail()
    probs = res["regime_probabilities"]
    assert set(probs) == {"crisis", "calm", "bull"}
    assert min(probs.values()) == 0.04  # 0.0004 * 100; was 0.0 at 1dp
    assert 0.0 not in probs.values()
    assert abs(sum(probs.values()) - 100.0) < 0.01


def test_transition_matrix_symmetric_sticky_prior_rounding():
    res = _classify_with_tiny_tail()
    tm = res["transition_matrix"]
    for src, row in tm.items():
        for dst, val in row.items():
            assert val == (96.0 if src == dst else 2.0)
    flat = sorted(v for row in tm.values() for v in row.values())
    assert flat == [2.0, 2.0, 2.0, 2.0, 2.0, 2.0, 96.0, 96.0, 96.0]
