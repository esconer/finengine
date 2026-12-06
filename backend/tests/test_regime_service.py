import numpy as np
import pandas as pd
from unittest.mock import AsyncMock, MagicMock, patch
from app.services.regime_service import (
    _label_states_by_risk,
    _looks_like_returns,
    classify,
    detect_regime,
    MIN_OBSERVATIONS,
)


def test_label_states_by_risk():
    df = pd.DataFrame([
        {"ann_ret": -0.28, "ann_vol": 0.22},
        {"ann_ret": 0.07, "ann_vol": 0.09},
        {"ann_ret": 0.50, "ann_vol": 0.21},
    ])
    mapping = _label_states_by_risk(df)
    assert mapping[0] == "crisis"
    assert mapping[1] == "calm"
    assert mapping[2] == "bull"


def test_label_states_non_three_state_no_crash():
    df = pd.DataFrame([
        {"cagr": -0.10, "ann_vol": 0.20},
        {"cagr": 0.25, "ann_vol": 0.15},
    ])
    mapping = _label_states_by_risk(df)
    assert mapping == {0: "state_0", 1: "state_1"}


def test_classify_insufficient_data():
    s = pd.Series([0.01] * 50)
    assert classify(s) is None
    assert classify(None) is None


def test_looks_like_returns_distinguishes_returns_from_prices():
    rng = np.random.default_rng(0)
    idx = pd.date_range("2023-01-01", periods=300, freq="B")
    rets = pd.Series(rng.normal(0.0005, 0.012, 300), index=idx)
    prices = (1.0 + rets).cumprod() * 100.0

    assert _looks_like_returns(rets) is True
    assert _looks_like_returns(prices) is False
    auto = classify(rets)
    explicit = classify(rets, is_returns=True)
    assert auto is not None and explicit is not None
    assert auto["current_regime"] == explicit["current_regime"]
    assert auto["observations"] == explicit["observations"]


def test_classify_synthetic_dataframe():
    rng = np.random.default_rng(42)
    dates = pd.date_range("2024-01-01", periods=300, freq="B")
    close = 100 * np.cumprod(1 + rng.normal(0.0005, 0.01, 300))
    high = close * 1.005
    low = close * 0.995
    bench_df = pd.DataFrame({"close": close, "high": high, "low": low}, index=dates)

    res = classify(bench_df)
    assert res is not None
    assert res["current_regime"] in ["calm", "bull", "crisis"]
    assert 0 <= res["stability_pct"] <= 100
    assert "transition_matrix" in res
    assert "regime_probabilities" in res
    assert len(res["states"]) == 3
    assert res["realtime_ewma_vol"] is not None
    assert res["observations"] >= MIN_OBSERVATIONS


def test_classify_synthetic_series():
    rng = np.random.default_rng(42)
    dates = pd.date_range("2024-01-01", periods=250, freq="B")
    close = pd.Series(100 * np.cumprod(1 + rng.normal(0.0005, 0.01, 250)), index=dates)

    res = classify(close)
    assert res is not None
    assert res["current_regime"] in ["calm", "bull", "crisis"]
    assert res["realtime_parkinson_vol"] is None


async def test_detect_regime_naive_tz_portfolio():
    dates = pd.date_range("2023-01-01", periods=300, freq="B")
    rng = np.random.default_rng(3)
    rets = pd.Series(rng.normal(0.0005, 0.012, 300), index=dates)
    port = pd.Series(rng.normal(0.0006, 0.015, 300), index=dates)
    assert port.index.tz is None
    with patch("app.services.regime_service.BenchmarkService") as cls:
        inst = cls.return_value
        inst.get_benchmark_df = AsyncMock(return_value=None)
        inst.get_returns = AsyncMock(return_value=rets)
        res = await detect_regime(MagicMock(), lookback_days=1100, portfolio_returns=port)
    assert res["current_regime"] in {"calm", "bull", "crisis"}
    assert "portfolio_in_current_regime" in res
    assert res["portfolio_in_current_regime"]["days"] >= 5
