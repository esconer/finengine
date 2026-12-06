"""Objective-claim tests: published `expected_sharpe` must match its stated basis,
and `min_cvar` publishes the `cvar_beta` it actually solved at.

Pure tests: no DB, no network, seeded RNG only.
"""

import numpy as np
import pandas as pd
import pytest

from app.services.optimization_service import (
    EXPECTED_SHARPE_SCORED_ON_BL_POSTERIOR,
    EXPECTED_SHARPE_SCORED_ON_SAMPLE,
    SHARPE_OBJECTIVE_STRATEGIES,
    _as_matrices,
    _black_litterman_posterior,
    optimize,
)

RF = 0.02
TAU = 0.05
DELTA = 2.5

_DISPLAY_STEP = 1e-4
_WEIGHT_ROUNDING_STEP = 5e-7


def _book(seed: int, n: int = 14, n_obs: int = 170) -> pd.DataFrame:
    """Factor-correlated 14-asset daily return frame; the PA-1 fixture."""
    rng = np.random.default_rng(seed)
    factors = rng.normal(size=(n_obs, n))
    loadings = np.linalg.cholesky(np.cov(factors, rowvar=False))
    vols = rng.uniform(0.10, 0.42, n)
    return pd.DataFrame(
        factors @ loadings * vols / np.sqrt(n),
        columns=[f"A{i:02d}" for i in range(n)],
    )


_VIEWS = {"A03": 0.18, "A05": -0.05}


def _posterior_sharpe(rets: pd.DataFrame, w: np.ndarray, views) -> float:
    """`(mu_bl @ w) / sqrt(w @ cov_bl @ w)` on predictive covariance Sigma + M."""
    _mu, cov, assets = _as_matrices(rets)
    n = len(assets)
    idx = {a: i for i, a in enumerate(assets)}
    pi = DELTA * (cov @ (np.ones(n) / n))
    rows, qs = [], []
    for ticker, value in views.items():
        row = np.zeros(n)
        row[idx[ticker]] = 1.0
        rows.append(row)
        qs.append(float(value))
    mu_bl, cov_bl = _black_litterman_posterior(cov, pi, np.array(rows), np.array(qs), TAU)
    return float(mu_bl @ w) / float(np.sqrt(w @ cov_bl @ w))


def _sample_sharpe(rets: pd.DataFrame, w: np.ndarray) -> float:
    """What `moments_basis` says `expected_sharpe` is."""
    mu, cov, _assets = _as_matrices(rets)
    return (float(mu @ w) - RF) / float(np.sqrt(w @ cov @ w))


def _weights(result, rets: pd.DataFrame) -> np.ndarray:
    return np.array([result["weights"][a] for a in rets.columns], dtype=float)


# --------------------------------------------------------------------------
# (a) no record claims a Sharpe it did not maximise
# --------------------------------------------------------------------------

@pytest.mark.parametrize("seed", [0, 1, 2, 3])
def test_black_litterman_no_longer_claims_the_sharpe_it_did_not_maximise(seed):
    result = optimize(_book(seed), "black_litterman", risk_free_rate=RF, views=_VIEWS)
    assert result["objective"]["expected_sharpe_was_the_optimised_objective"] is False
    assert "black_litterman" not in SHARPE_OBJECTIVE_STRATEGIES
    assert "max_sharpe" in SHARPE_OBJECTIVE_STRATEGIES


@pytest.mark.parametrize("seed", [0, 1, 2, 3])
def test_the_two_bl_sharpes_are_different_functions_of_the_same_weights(seed):
    """Published expected_sharpe is the sample Sharpe, distinct from posterior Sharpe."""
    rets = _book(seed)
    result = optimize(rets, "black_litterman", risk_free_rate=RF, views=_VIEWS)
    w = _weights(result, rets)

    published = result["expected_sharpe"]
    sample = _sample_sharpe(rets, w)
    posterior = _posterior_sharpe(rets, w, _VIEWS)
    budget = _DISPLAY_STEP + _WEIGHT_ROUNDING_STEP * len(rets.columns)

    assert abs(published - sample) <= budget
    assert abs(published - posterior) > 0.5
    if seed == 0:
        assert published < 0.0 < posterior


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_max_sharpe_still_genuinely_maximises_the_published_sharpe(seed):
    rets = _book(seed)
    result = optimize(rets, "max_sharpe", risk_free_rate=RF)
    w = _weights(result, rets)

    assert result["objective"]["expected_sharpe_was_the_optimised_objective"] is True
    assert result["expected_sharpe"] == pytest.approx(_sample_sharpe(rets, w), abs=1e-3)


def test_the_objective_block_names_what_the_sharpe_was_scored_on():
    for strategy in ("hrp", "min_vol", "max_sharpe", "min_cvar"):
        block = optimize(_book(0), strategy, risk_free_rate=RF)["objective"]
        assert block["expected_sharpe_scored_on"] == EXPECTED_SHARPE_SCORED_ON_SAMPLE
    bl = optimize(_book(0), "black_litterman", risk_free_rate=RF, views=_VIEWS)["objective"]
    assert bl["expected_sharpe_scored_on"] == EXPECTED_SHARPE_SCORED_ON_BL_POSTERIOR
    assert bl["expected_sharpe_scored_on"] != EXPECTED_SHARPE_SCORED_ON_SAMPLE


def test_every_strategy_publishes_the_two_objective_keys():
    for strategy in ("hrp", "min_vol", "max_sharpe", "min_cvar", "black_litterman"):
        block = optimize(_book(0), strategy, risk_free_rate=RF)["objective"]
        assert "expected_sharpe_scored_on" in block
        assert "cvar_beta" in block


# --------------------------------------------------------------------------
# (b) min_cvar publishes the beta level it actually solved at
# --------------------------------------------------------------------------

def test_min_cvar_publishes_solved_beta_and_tracks_argument():
    default_obj = optimize(_book(0), "min_cvar", risk_free_rate=RF)["objective"]
    assert "requested beta" not in default_obj["what_was_optimised"]
    assert default_obj["cvar_beta"] == pytest.approx(0.95)

    custom_obj = optimize(_book(0), "min_cvar", risk_free_rate=RF, beta=0.90)["objective"]
    assert custom_obj["cvar_beta"] == pytest.approx(0.90)


@pytest.mark.parametrize("strategy", ["hrp", "min_vol", "max_sharpe", "black_litterman"])
def test_cvar_beta_is_null_for_every_strategy_that_has_no_cvar_level(strategy):
    assert optimize(_book(0), strategy, risk_free_rate=RF)["objective"]["cvar_beta"] is None
