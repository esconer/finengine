"""Wave 3 tests for W3-GJR-VOL: GJR-GARCH leverage, Student-t parametric VaR/ES,
EGARCH support, and thread-safe bounded LRU memo cache.
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import pytest
from scipy import integrate, stats

from app.services import volatility_service
from app.services.volatility_service import (
    VolatilityService,
    _compute_parametric_tail_risk,
    clear_garch_cache,
)


def _simulate_gjr_garch_returns(
    n: int = 1200,
    omega: float = 1e-5,
    alpha: float = 0.03,
    gamma: float = 0.16,
    beta: float = 0.85,
    df: float | None = None,
    seed: int = 2026,
) -> np.ndarray:
    """Generate a synthetic GJR-GARCH(1,1,1) return series with known leverage gamma."""
    rng = np.random.default_rng(seed)
    if df is not None:
        raw_z = rng.standard_t(df, size=n)
        z = raw_z * np.sqrt((df - 2.0) / df)
    else:
        z = rng.standard_normal(size=n)

    r = np.zeros(n, dtype=np.float64)
    sigma2 = np.zeros(n, dtype=np.float64)
    uncond_var = omega / max(1e-6, 1.0 - alpha - 0.5 * gamma - beta)
    sigma2[0] = uncond_var
    r[0] = np.sqrt(sigma2[0]) * z[0]

    for t in range(1, n):
        neg_ind = 1.0 if r[t - 1] < 0.0 else 0.0
        sigma2[t] = (
            omega
            + (alpha + gamma * neg_ind) * (r[t - 1] ** 2)
            + beta * sigma2[t - 1]
        )
        r[t] = np.sqrt(sigma2[t]) * z[t]
    return r


# ---------------------------------------------------------------------------
# 1. Exact Student-t & Normal Parametric VaR / ES Verification vs scipy.integrate.quad
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("df", [3.0, 4.5, 8.0, 25.0])
def test_student_t_parametric_var_es_matches_numerical_quadrature(df: float) -> None:
    """Closed-form standardized Student-t VaR and ES must match numerical integration."""
    daily_vol = 0.0175
    tail = _compute_parametric_tail_risk(daily_vol, dist="t", df=df)
    assert tail is not None

    scale = np.sqrt((df - 2.0) / df)
    for alpha, var_key, es_key in (
        (0.05, "var_95", "es_95"),
        (0.01, "var_99", "es_99"),
    ):
        t_alpha = float(stats.t.ppf(alpha, df=df))
        expected_var = daily_vol * scale * t_alpha

        # Numerical E[r | r <= VaR_alpha] = (daily_vol * scale / alpha) * int_{-inf}^{t_alpha} x f_df(x) dx
        integral_val, _ = integrate.quad(
            lambda x: x * stats.t.pdf(x, df=df),
            -np.inf,
            t_alpha,
            epsabs=1e-12,
            epsrel=1e-11,
        )
        expected_es = daily_vol * scale * (integral_val / alpha)

        assert tail[var_key] == pytest.approx(expected_var, rel=1e-9, abs=1e-12)
        assert tail[es_key] == pytest.approx(expected_es, rel=1e-9, abs=1e-12)
        assert tail[es_key] < tail[var_key] < 0.0

    # 99% tail must be strictly deeper (more negative) than 95% tail
    assert tail["var_99"] < tail["var_95"] < 0.0
    assert tail["es_99"] < tail["es_95"] < 0.0


def test_student_t_heavier_tail_than_normal_and_converges_as_df_grows() -> None:
    """Fat-tailed Student-t (df=4) has deeper 99% ES than Normal; large df converges to Normal."""
    daily_vol = 0.02
    norm_tail = _compute_parametric_tail_risk(daily_vol, dist="normal")
    t4_tail = _compute_parametric_tail_risk(daily_vol, dist="t", df=4.0)
    t500_tail = _compute_parametric_tail_risk(daily_vol, dist="t", df=500.0)

    assert norm_tail is not None and t4_tail is not None and t500_tail is not None
    # Heavy tails -> significantly more negative 99% ES
    assert t4_tail["es_99"] < norm_tail["es_99"]
    assert t4_tail["var_99"] < norm_tail["var_99"]
    # High df converges closely to Normal
    assert t500_tail["var_95"] == pytest.approx(norm_tail["var_95"], rel=5e-3)
    assert t500_tail["es_99"] == pytest.approx(norm_tail["es_99"], rel=1e-2)
    # Invalid df <= 2 returns None (infinite variance)
    assert _compute_parametric_tail_risk(daily_vol, dist="t", df=2.0) is None
    assert _compute_parametric_tail_risk(daily_vol, dist="t", df=1.5) is None


# ---------------------------------------------------------------------------
# 2. GJR-GARCH Leverage Detection, Student-t Innovations, and EGARCH
# ---------------------------------------------------------------------------


def test_gjr_garch_detects_asymmetric_leverage_and_publishes_metadata() -> None:
    """GJR-GARCH(1,1,1) on asymmetric-shock returns must recover positive leverage_gamma."""
    clear_garch_cache()
    rets = _simulate_gjr_garch_returns(n=1500, alpha=0.02, gamma=0.18, beta=0.84, seed=101)
    res = VolatilityService.forecast_garch_volatility(
        rets, horizon=21, vol_model="gjr_garch", dist="normal"
    )

    assert res["model"] == "GJR-GARCH(1,1,1)"
    assert res["vol_model"] == "gjr_garch"
    assert res["innovation_dist"] == "normal"
    assert res["horizon"] == 21
    assert res["annualized_vol"] > 0.0
    assert "leverage_gamma" in res
    assert res["leverage_gamma"] > 0.05
    assert "student_t_df" not in res
    assert res["params"]["gamma"] == pytest.approx(res["leverage_gamma"])
    assert res["parametric_tail_risk"] is not None
    assert set(res["parametric_tail_risk"].keys()) == {"var_95", "es_95", "var_99", "es_99"}


def test_gjr_garch_with_student_t_innovations_recovers_fat_tails() -> None:
    """GJR-GARCH with dist='t' on fat-tailed returns publishes student_t_df and exact VaR/ES."""
    clear_garch_cache()
    rets = _simulate_gjr_garch_returns(
        n=1500, alpha=0.03, gamma=0.14, beta=0.84, df=5.0, seed=202
    )
    res = VolatilityService.forecast_garch_volatility(
        rets, horizon=10, vol_model="gjr_garch", dist="t"
    )

    assert res["model"] == "GJR-GARCH(1,1,1)"
    assert res["vol_model"] == "gjr_garch"
    assert res["innovation_dist"] == "t"
    assert "student_t_df" in res
    assert 2.5 < res["student_t_df"] < 15.0
    assert res["leverage_gamma"] > 0.03

    tail = res["parametric_tail_risk"]
    assert tail is not None
    assert tail["es_99"] < tail["var_99"] < tail["var_95"] < 0.0
    assert tail["es_95"] < tail["var_95"] < 0.0


def test_egarch_single_and_multi_step_forecasts_succeed() -> None:
    """EGARCH must succeed for both horizon=1 (analytic) and horizon>1 (simulation)."""
    clear_garch_cache()
    rets = _simulate_gjr_garch_returns(n=600, alpha=0.04, gamma=0.12, beta=0.85, seed=303)

    res_1d = VolatilityService.forecast_garch_volatility(
        rets, horizon=1, vol_model="egarch", dist="t"
    )
    assert res_1d["model"] == "EGARCH(1,1,1)"
    assert res_1d["vol_model"] == "egarch"
    assert res_1d["innovation_dist"] == "t"
    assert res_1d["horizon"] == 1
    assert np.isfinite(res_1d["annualized_vol"]) and res_1d["annualized_vol"] > 0.0
    assert "leverage_gamma" in res_1d
    assert "student_t_df" in res_1d
    assert res_1d["parametric_tail_risk"] is not None

    res_21d = VolatilityService.forecast_garch_volatility(
        rets, horizon=21, vol_model="egarch", dist="normal"
    )
    assert res_21d["model"] == "EGARCH(1,1,1)"
    assert res_21d["vol_model"] == "egarch"
    assert res_21d["innovation_dist"] == "normal"
    assert res_21d["horizon"] == 21
    assert np.isfinite(res_21d["annualized_vol"]) and res_21d["annualized_vol"] > 0.0


def test_default_garch_call_is_backward_compatible() -> None:
    """Default call signature preserves model='GARCH(1,1)' and all legacy keys."""
    clear_garch_cache()
    rng = np.random.default_rng(77)
    s = pd.Series(rng.normal(0.0, 0.015, 250))
    res = VolatilityService.forecast_garch_volatility(s)

    assert res["model"] == "GARCH(1,1)"
    assert res["horizon"] == 21
    assert res["vol_model"] == "garch"
    assert res["innovation_dist"] == "normal"
    assert "leverage_gamma" not in res
    assert "student_t_df" not in res
    assert {"omega", "alpha", "beta", "persistence"}.issubset(res["params"].keys())
    assert res["parametric_tail_risk"] is not None


# ---------------------------------------------------------------------------
# 3. Thread-Safe Bounded LRU Memo Cache Speedup & Semantics
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_garch_lru_cache_speedup_and_clear_helper() -> None:
    """Repeated forecast on identical array hits LRU cache and returns exact isolated copy."""
    clear_garch_cache()
    rets = _simulate_gjr_garch_returns(n=800, df=6.0, seed=404)

    t0 = time.perf_counter()
    first = VolatilityService.forecast_garch_volatility(
        rets, horizon=21, vol_model="gjr_garch", dist="t"
    )
    cold_ms = (time.perf_counter() - t0) * 1000.0

    # Warm cache hit (take median of 20 calls to eliminate OS scheduling jitter)
    hit_times_ms = []
    for _ in range(20):
        t1 = time.perf_counter()
        second = VolatilityService.forecast_garch_volatility(
            rets, horizon=21, vol_model="gjr_garch", dist="t"
        )
        hit_times_ms.append((time.perf_counter() - t1) * 1000.0)
    median_hit_ms = float(np.median(hit_times_ms))

    assert second == first
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert median_hit_ms < 0.2, f"Expected cache hit < 0.2ms, got {median_hit_ms:.4f}ms (cold={cold_ms:.2f}ms)"
        assert cold_ms > median_hit_ms * 10.0

    # Mutation isolation: mutating returned dict must not corrupt cache
    second["params"]["omega"] = -999.0
    second["parametric_tail_risk"]["var_99"] = 123.0
    third = VolatilityService.forecast_garch_volatility(
        rets, horizon=21, vol_model="gjr_garch", dist="t"
    )
    assert third["params"]["omega"] == first["params"]["omega"]
    assert third["parametric_tail_risk"]["var_99"] == first["parametric_tail_risk"]["var_99"]

    # Annualization factor rescales dynamically on cache hit
    weekly = VolatilityService.forecast_garch_volatility(
        rets,
        horizon=21,
        annualization_factor=np.sqrt(52.0),
        vol_model="gjr_garch",
        dist="t",
    )
    assert weekly["annualized_vol"] == pytest.approx(
        first["annualized_vol"] * np.sqrt(52.0 / 252.0), rel=1e-12
    )

    # clear_garch_cache empties cache cleanly
    assert len(volatility_service._GARCH_CACHE) >= 1
    clear_garch_cache()
    assert len(volatility_service._GARCH_CACHE) == 0


def test_garch_lru_cache_is_bounded_and_thread_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache enforces maxsize bound and handles concurrent calls without corruption."""
    clear_garch_cache()
    monkeypatch.setattr(volatility_service, "_GARCH_CACHE_MAXSIZE", 4)

    rng = np.random.default_rng(505)
    series_list = [rng.normal(0.0, 0.015 + i * 0.001, 100) for i in range(6)]

    def _run(arr: np.ndarray) -> float:
        res = VolatilityService.forecast_garch_volatility(arr, horizon=5)
        return float(res["annualized_vol"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        vols = list(pool.map(_run, series_list))

    assert all(np.isfinite(v) and v > 0.0 for v in vols)
    assert len(volatility_service._GARCH_CACHE) <= 4
    clear_garch_cache()


# ---------------------------------------------------------------------------
# 4. Input Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"vol_model": "invalid_model"},
        {"vol_model": ""},
        {"dist": "laplace"},
        {"dist": ""},
        {"horizon": 0},
        {"horizon": -5},
        {"p": 0},
        {"q": 0},
    ],
)
def test_forecast_garch_volatility_rejects_invalid_arguments(kwargs: dict) -> None:
    """Invalid vol_model, dist, horizon, p, or q must raise ValueError immediately."""
    rng = np.random.default_rng(12)
    rets = rng.normal(0.0, 0.01, 60)
    with pytest.raises(ValueError):
        VolatilityService.forecast_garch_volatility(rets, **kwargs)
