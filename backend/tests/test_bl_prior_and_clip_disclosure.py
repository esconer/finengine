"""Black-Litterman disclosure tests: equilibrium prior (`w_mkt_basis`) and
pre-publication clip (`long_only_clip`).

Pure tests: no DB, no network, seeded RNG only.
"""

import inspect

import cvxpy as cp
import numpy as np
import pandas as pd
import pytest

from app.services.optimization_service import (
    BL_PATH_NOT_APPLICABLE,
    BL_PATH_SOLVER_FAILURE,
    BL_PATH_TANGENCY,
    W_MKT_BASIS_EQUAL_WEIGHT,
    _black_litterman,
    _black_litterman_solved,
    _clip_record,
    _long_only_clip_block,
    optimize,
)

RF = 0.02
ALL_STRATEGIES = ("hrp", "min_vol", "max_sharpe", "min_cvar", "black_litterman")


def _book(
    seed: int = 7,
    n: int = 8,
    n_obs: int = 400,
    scale: float = 0.01,
    drift: float = 0.0,
):
    """Correlated book: 3 factors + idiosyncratic noise (never diagonal)."""
    rng = np.random.default_rng(seed)
    beta = rng.uniform(0.3, 1.4, size=(n, 3))
    factors = rng.normal(scale=scale * 2, size=(n_obs, 3))
    idio = rng.normal(scale=scale, size=(n_obs, n))
    return pd.DataFrame(
        factors @ beta.T + idio + drift,
        columns=[f"A{i:02d}" for i in range(n)],
    )


_ALL_STRATEGY_BOOK = _book(9, 5, drift=0.0005)


def _bl(frame, **kw):
    return optimize(frame, "black_litterman", risk_free_rate=RF, **kw)


# --------------------------------------------------------------------------
# EL-1: the prior is published, and published as what it is
# --------------------------------------------------------------------------

def test_black_litterman_publishes_the_synthetic_prior_basis():
    result = _bl(_book(0, 5), views={"A00": 0.18, "A02": -0.05})
    assert result["w_mkt_basis"] == W_MKT_BASIS_EQUAL_WEIGHT == "equal_weight_synthetic"
    assert result["w_mkt_basis_reason"]


@pytest.mark.parametrize("strategy", ALL_STRATEGIES)
def test_w_mkt_basis_is_published_for_every_strategy(strategy):
    result = optimize(_ALL_STRATEGY_BOOK, strategy, risk_free_rate=RF)
    assert "w_mkt_basis" in result
    assert result["w_mkt_basis_reason"]
    if strategy == "black_litterman":
        assert result["w_mkt_basis"] == W_MKT_BASIS_EQUAL_WEIGHT
    else:
        assert result["w_mkt_basis"] == BL_PATH_NOT_APPLICABLE


def test_the_prior_is_still_exactly_equal_weight():
    """No views => `mu_bl = pi = delta * Sigma @ (1/n)` => equal weight."""
    weights = _bl(_book(0, 5))["weights"]
    assert set(weights.values()) == {round(1 / 5, 6)}


def test_no_market_cap_input_exists():
    """If a market-cap parameter is added later, w_mkt_basis must report it."""
    for fn in (_black_litterman, _black_litterman_solved, optimize):
        params = set(inspect.signature(fn).parameters)
        assert not params & {"market_caps", "market_cap", "w_mkt", "caps"}


# --------------------------------------------------------------------------
# EL-2a: the clip record is measured off the PRE-clip answer
# --------------------------------------------------------------------------

def test_the_clip_record_reports_the_negative_weight_the_clip_removed():
    record = _clip_record(
        BL_PATH_TANGENCY, np.array([1.0, -0.25, 0.5]), ["A", "B", "C"]
    )
    assert record["applied"] is True
    assert record["clipped_legs"] == ["B"]
    assert record["max_clipped_weight"] == pytest.approx(0.25)
    assert record["max_effect_on_published_weight"] == pytest.approx(1 / 6)


def test_the_clip_record_reports_the_worst_negative_not_the_smallest():
    record = _clip_record(
        BL_PATH_TANGENCY,
        np.array([1.0, -2.4e-12, 0.5, -3.9e-11]),
        ["A", "B", "C", "D"],
    )
    assert record["applied"] is True
    assert record["clipped_legs"] == ["B", "D"]
    assert record["max_clipped_weight"] == pytest.approx(3.9e-11)


def test_the_clip_record_does_not_claim_a_clip_that_did_nothing():
    record = _clip_record(
        BL_PATH_TANGENCY, np.array([0.5, 0.0, 0.25]), ["A", "B", "C"]
    )
    assert record["applied"] is False
    assert record["clipped_legs"] == []
    assert record["max_clipped_weight"] is None
    assert record["max_effect_on_published_weight"] is None


@pytest.mark.parametrize(
    "path",
    [
        "min_vol_fallback_no_positive_excess",
        "min_vol_fallback_solver_failure",
        "min_vol_fallback_nonpositive_gross",
    ],
)
def test_a_fallback_branch_is_never_reported_as_a_clip(path):
    record = _clip_record(path, None, ["A", "B"])
    assert record["applied"] is False
    assert record["solution_path"] == path

    block = _long_only_clip_block("black_litterman", record)
    assert block["solution_path"] == path
    assert block["applied"] is False
    assert path in block["basis"]


# --------------------------------------------------------------------------
# EL-2b: end-to-end clip & non-finite guard behavior through optimize()
# --------------------------------------------------------------------------

def test_negative_solver_dust_is_clipped_to_zero_and_disclosed(monkeypatch):
    """When the QP solver returns tiny negative residual dust, it is clipped to 0 and disclosed."""
    original_solve = cp.Problem.solve

    def _solve_with_negative_dust(self, *args, **kwargs):
        res = original_solve(self, *args, **kwargs)
        for var in self.variables():
            if var.shape == (5,):
                val = np.asarray(var.value, dtype=float).copy()
                val[2] = -1e-11
                var.value = val
        return res

    monkeypatch.setattr(cp.Problem, "solve", _solve_with_negative_dust)
    result = _bl(_book(0, 5), views={"A00": 0.18, "A02": -0.05})
    clip = result["long_only_clip"]

    assert clip["solution_path"] == BL_PATH_TANGENCY
    assert clip["applied"] is True
    assert clip["clipped_legs"] == ["A02"]
    assert clip["max_clipped_weight"] == pytest.approx(1e-11)
    assert clip["max_effect_on_published_weight"] > 0.0
    assert result["weights"]["A02"] == 0.0
    assert all(w >= 0.0 for w in result["weights"].values())
    assert sum(result["weights"].values()) == pytest.approx(1.0, abs=1e-4)


def test_non_finite_solver_output_triggers_fallback_not_silent_clip(monkeypatch):
    """A `-inf` solver output must fall back to `_min_vol`, never silently clip to 0."""
    original_solve = cp.Problem.solve
    calls = {"n": 0}

    def _solve_with_neg_inf_first(self, *args, **kwargs):
        res = original_solve(self, *args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            for var in self.variables():
                val = np.asarray(var.value, dtype=float).copy()
                val[0] = -np.inf
                var.value = val
        return res

    monkeypatch.setattr(cp.Problem, "solve", _solve_with_neg_inf_first)
    weights, clip = _black_litterman_solved(_book(0, 5), views={"A00": 0.18})
    assert clip["solution_path"] == BL_PATH_SOLVER_FAILURE
    assert clip["applied"] is False
    assert np.isfinite(weights).all()
    assert (weights >= 0.0).all()
    assert weights.sum() == pytest.approx(1.0)


@pytest.mark.parametrize("strategy", ALL_STRATEGIES)
def test_long_only_clip_is_published_for_every_strategy(strategy):
    result = optimize(_ALL_STRATEGY_BOOK, strategy, risk_free_rate=RF)
    block = result["long_only_clip"]
    assert set(block) == {
        "solution_path",
        "applied",
        "clipped_legs",
        "max_clipped_weight",
        "max_effect_on_published_weight",
        "basis",
    }
    assert isinstance(block["applied"], bool)
    assert isinstance(block["clipped_legs"], list)
    assert block["basis"]
    if strategy != "black_litterman":
        assert block["solution_path"] == BL_PATH_NOT_APPLICABLE
        assert block["applied"] is False
        assert block["clipped_legs"] == []