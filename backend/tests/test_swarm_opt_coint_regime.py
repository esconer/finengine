"""Regression tests for T-03 (opt-coint-regime) fixes.

Covers:
1. optimization_service:
   - Non-PSD pairwise covariance projection before cp.psd_wrap (min_vol, max_sharpe, optimize)
   - Truthful min_cvar solver attribution & exact CVXPY/Clarabel LP in optimize()
   - black_litterman objective.expected_sharpe_scored_on agreement with sample scoring
   - 2-asset NaN-correlation HRP edge cases (disjoint dates & zero-variance leg)
2. cointegration_service:
   - scanned_pairs_count vs analyzed_pairs_count / Bonferroni denominator when pairs have <30 overlap
   - Stationarity gate wording ("rejected the unit root" for stationary legs)
3. backtest_service:
   - Post-PIT active-universe finiteness validation (allows NaN pre-entry/post-exit, rejects active NaN/inf)
   - One-way transaction_cost_bps contract preservation
4. indicators_service:
   - Chronological Date sorting in _clean_dataframe
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services import optimization_service as opt
from app.services import rust_accel
from app.services.backtest_service import (
    DEFAULT_TRANSACTION_COST_BPS,
    run_walk_forward_backtest,
)
from app.services.cointegration_service import (
    STATIONARITY_I1,
    STATIONARITY_STATIONARY,
    CointegrationService,
    assess_pair_stationarity,
)
from app.services.indicators_service import _clean_dataframe


# ---------------------------------------------------------------------------
# 1. optimization_service
# ---------------------------------------------------------------------------


def _non_psd_staggered_returns() -> pd.DataFrame:
    """Construct a 3-asset staggered-NaN return frame whose pairwise cov() is non-PSD."""
    # Asset A and B are nearly identical where both exist; B and C are nearly identical;
    # A and C are strongly anti-correlated on their separate overlap -> negative eigenvalue.
    idx = pd.date_range("2024-01-01", periods=90, freq="B")
    rng = np.random.default_rng(42)
    z1 = rng.normal(0.001, 0.02, 30)
    z2 = rng.normal(0.001, 0.02, 30)
    z3 = rng.normal(0.001, 0.02, 30)

    a = np.concatenate([z1, np.full(30, np.nan), z3])
    b = np.concatenate([z1 + rng.normal(0, 1e-4, 30), z2, np.full(30, np.nan)])
    c = np.concatenate([np.full(30, np.nan), z2 + rng.normal(0, 1e-4, 30), -z3 + rng.normal(0, 1e-4, 30)])

    df = pd.DataFrame({"A": a, "B": b, "C": c}, index=idx)
    raw_cov = df.cov().to_numpy(dtype=float) * opt.TRADING_DAYS
    assert float(np.linalg.eigvalsh(0.5 * (raw_cov + raw_cov.T))[0]) < -1e-4, (
        "fixture must genuinely produce a non-PSD pairwise covariance matrix"
    )
    return df


def test_non_psd_pairwise_cov_is_projected_and_yields_valid_volatility():
    rets = _non_psd_staggered_returns()
    mu, cov, _assets = opt._as_matrices(rets)
    assert float(np.linalg.eigvalsh(cov)[0]) >= -1e-12

    res_mv = opt.optimize(rets, "min_vol", include_uncertainty=False)
    assert res_mv["expected_annual_volatility"] is not None
    assert res_mv["expected_annual_volatility"] >= 0.0
    assert np.isclose(sum(res_mv["weights"].values()), 1.0, atol=1e-4)

    # Also verify direct _min_vol / _max_sharpe handle raw non-PSD matrices safely
    raw_cov = rets.cov().to_numpy(dtype=float) * opt.TRADING_DAYS
    w_mv = opt._min_vol(raw_cov)
    assert np.isfinite(w_mv).all()
    assert float(w_mv.sum()) == pytest.approx(1.0, abs=1e-5)

    pos_mu = np.array([0.12, 0.10, 0.08])
    w_ms = opt._max_sharpe(pos_mu, raw_cov, rf=0.02)
    assert np.isfinite(w_ms).all()
    assert float(w_ms.sum()) == pytest.approx(1.0, abs=1e-5)


def test_min_cvar_truthful_solver_and_exact_lp_in_optimize():
    rng = np.random.default_rng(123)
    rets = pd.DataFrame(
        rng.normal(0.0005, 0.015, size=(200, 4)),
        columns=["A", "B", "C", "D"],
    )
    res = opt.optimize(rets, "min_cvar", beta=0.95, include_uncertainty=False)
    assert res["solver"] == "cvxpy/highs"
    assert res["problem_status"] == "optimal"

    # Weights from optimize() must match the exact CVXPY LP solution
    w_opt = np.array([res["weights"][c] for c in rets.columns])
    w_lp = opt._min_cvar(rets, beta=0.95, use_rust=False)
    assert np.allclose(w_opt, w_lp, atol=1e-4)

    # When direct _min_cvar uses Rust, it must NOT spoof cp.OPTIMAL in log
    if rust_accel.is_rust_available():
        log: list[str] = []
        solver_used: list[str] = []
        w_rust = opt._min_cvar(rets, beta=0.95, log=log, use_rust=True, solver_used=solver_used)
        assert np.isfinite(w_rust).all()
        assert solver_used == ["rust/finengine_core"]
        assert log == [], "Rust path must not append fake cvxpy cp.OPTIMAL status"


def test_black_litterman_expected_sharpe_scored_on_matches_sample_scoring():
    rng = np.random.default_rng(7)
    rets = pd.DataFrame(
        rng.normal(0.0005, 0.012, size=(250, 4)),
        columns=["A", "B", "C", "D"],
    )
    res = opt.optimize(
        rets,
        "black_litterman",
        views={"A": 0.15},
        risk_free_rate=0.02,
        include_uncertainty=False,
    )
    assert res["objective"]["expected_sharpe_scored_on"] == opt.EXPECTED_SHARPE_SCORED_ON_BL_POSTERIOR
    assert "SAMPLE-moment" in res["objective"]["expected_sharpe_basis"]


def test_hrp_two_asset_nan_corr_disjoint_dates_and_flat_leg():
    # Case A: 2 assets with disjoint non-overlapping dates (pairwise corr is NaN)
    idx = pd.date_range("2024-01-01", periods=60, freq="B")
    rng = np.random.default_rng(9)
    disjoint = pd.DataFrame(
        {
            "EARLY": np.concatenate([rng.normal(0.001, 0.01, 30), np.full(30, np.nan)]),
            "LATE": np.concatenate([np.full(30, np.nan), rng.normal(0.001, 0.01, 30)]),
        },
        index=idx,
    )
    kept, dropped = opt.measurable_clustering_universe(disjoint)
    assert len(kept) == 1
    assert len(dropped) == 1

    res = opt.optimize(disjoint, "hrp", include_uncertainty=False)
    assert res["excluded"] == dropped
    assert res["weights"][dropped[0]] == 0.0
    assert res["weights"][kept[0]] == pytest.approx(1.0, abs=1e-6)

    # Case B: 2 assets where 1 is constant (zero variance -> NaN corr)
    flat_book = pd.DataFrame(
        {
            "FLAT": np.zeros(60),
            "LIVE": rng.normal(0.001, 0.015, 60),
        },
        index=idx,
    )
    kept_f, dropped_f = opt.measurable_clustering_universe(flat_book)
    assert kept_f == ["LIVE"]
    assert dropped_f == ["FLAT"]
    res_f = opt.optimize(flat_book, "hrp", include_uncertainty=False)
    assert res_f["excluded"] == ["FLAT"]
    assert res_f["weights"]["LIVE"] == pytest.approx(1.0, abs=1e-6)
    assert res_f["weights"]["FLAT"] == 0.0


# ---------------------------------------------------------------------------
# 2. cointegration_service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cointegration_skipped_short_overlap_not_in_analyzed_or_bonferroni():
    rng = np.random.default_rng(21)
    dates_long = pd.date_range("2024-01-01", periods=150, freq="B")
    base = 100.0 + np.cumsum(rng.normal(0.0, 1.0, 150))
    # Strongly cointegrated pair A-B with full 150-day overlap
    s_a = pd.Series(base, index=dates_long)
    s_b = pd.Series(2.0 * base + rng.normal(0.0, 0.15, 150), index=dates_long)
    # Ticker C only has 10 overlapping dates (< MIN_PAIR_OBSERVATIONS=30)
    s_c = pd.Series(50.0 + np.cumsum(rng.normal(0.0, 0.5, 10)), index=dates_long[-10:])

    svc = CointegrationService()
    resp = await svc.scan_pairs(
        price_data={"AAA.NS": s_a, "BBB.NS": s_b, "CCC.NS": s_c},
        p_value_threshold=0.05,
        max_half_life=None,
    )
    # 3 total combinations in universe, but only 1 pair had >= 30 overlapping rows
    assert resp.scanned_pairs_count == 3
    assert resp.analyzed_pairs_count == 1
    assert resp.returned_pairs_count == 1
    assert "CCC.NS" in resp.unpairable_tickers
    # Bonferroni denominator must be 1 (not 3)
    pair = resp.pairs[0]
    assert "0.05/3" not in pair.signal


def test_stationarity_gate_wording_rejected_unit_root():
    gate = assess_pair_stationarity(
        {"ticker": "AAA.NS", "verdict": STATIONARITY_STATIONARY},
        {"ticker": "BBB.NS", "verdict": STATIONARITY_I1},
    )
    assert "rejected the unit root" in gate["reason"]
    assert "failed to reject the unit root" not in gate["reason"]


# ---------------------------------------------------------------------------
# 3. backtest_service
# ---------------------------------------------------------------------------


def test_backtest_pit_allows_nan_outside_window_and_rejects_active_nan():
    rng = np.random.default_rng(55)
    dates = pd.date_range("2024-01-01", periods=80, freq="B")
    rets = pd.DataFrame(
        {
            "INCUMBENT": rng.normal(0.0004, 0.01, 80),
            "IPO": rng.normal(0.0006, 0.012, 80),
            "DELISTED": rng.normal(0.0002, 0.011, 80),
        },
        index=dates,
    )
    # Real IPO/delisting NaNs strictly outside their active PIT windows
    rets.loc[dates[:30], "IPO"] = np.nan
    rets.loc[dates[55:], "DELISTED"] = np.nan

    pit = {
        "INCUMBENT": (dates[0], None),
        "IPO": (dates[30], None),
        "DELISTED": (dates[0], dates[54]),
    }

    res = run_walk_forward_backtest(
        rets,
        strategy="equal_weight",
        lookback_days=20,
        rebalance_freq_days=10,
        pit_constituents=pit,
    )
    assert res["pit_integrity"]["pit_filtered"] is True
    assert res["pit_integrity"]["excluded_pre_entry_bars"] == 30
    assert len(res["equity_curve"]) > 0

    # Non-finite bar INSIDE an active PIT window must still be rejected
    bad_rets = rets.copy()
    bad_rets.loc[dates[40], "IPO"] = np.nan
    with pytest.raises(ValueError, match="finite"):
        run_walk_forward_backtest(
            bad_rets,
            strategy="equal_weight",
            lookback_days=20,
            rebalance_freq_days=10,
            pit_constituents=pit,
        )

    # Without PIT filtering, NaNs anywhere must still be rejected
    with pytest.raises(ValueError, match="finite"):
        run_walk_forward_backtest(rets, strategy="equal_weight", lookback_days=20, rebalance_freq_days=10)


def test_backtest_one_way_transaction_cost_contract():
    rng = np.random.default_rng(77)
    dates = pd.date_range("2024-01-01", periods=120, freq="B")
    rets = pd.DataFrame(
        {
            "A": rng.normal(0.0008, 0.01, 120),
            "B": rng.normal(0.0002, 0.025, 120),
        },
        index=dates,
    )
    res = run_walk_forward_backtest(
        rets,
        strategy="min_vol",
        lookback_days=30,
        rebalance_freq_days=20,
        transaction_cost_bps=DEFAULT_TRANSACTION_COST_BPS,
    )
    for ev in res["rebalance_events"]:
        expected_penalty = 2.0 * ev["turnover"] * (DEFAULT_TRANSACTION_COST_BPS / 10000.0)
        assert ev["cost_penalty"] == pytest.approx(expected_penalty, abs=2e-6)


# ---------------------------------------------------------------------------
# 4. indicators_service
# ---------------------------------------------------------------------------


def test_indicators_clean_dataframe_sorts_chronologically():
    unsorted = pd.DataFrame(
        {
            "Date": ["2025-01-05", "2025-01-02", "2025-01-04", "2025-01-03"],
            "Open": [105.0, 102.0, 104.0, 103.0],
            "High": [106.0, 103.0, 105.0, 104.0],
            "Low": [104.0, 101.0, 103.0, 102.0],
            "Close": [105.5, 102.5, 104.5, 103.5],
            "Volume": [1000, 1000, 1000, 1000],
        }
    )
    cleaned = _clean_dataframe(unsorted)
    assert cleaned["Date"].is_monotonic_increasing
    assert list(cleaned["Close"]) == [102.5, 103.5, 104.5, 105.5]
