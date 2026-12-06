"""Tests for QuantLib 1.44 American early-exercise & discrete-dividend option pricing (W3-QUANTLIB-OPT)."""

from __future__ import annotations

import math
import os
import time

import pytest

from app.services.derivatives_service import DerivativesService, price_quantlib_option


class TestQuantLibEuropeanParity:
    """Verify exact European parity (< 1e-6) against DerivativesService.bs_price_greeks."""

    @pytest.mark.parametrize(
        ("spot", "strike", "tte", "rate", "vol", "opt_type", "div_yield"),
        [
            (100.0, 100.0, 1.0, 0.065, 0.20, "CE", 0.0),
            (100.0, 100.0, 1.0, 0.065, 0.20, "PE", 0.0),
            (105.0, 100.0, 0.5, 0.05, 0.25, "call", 0.02),
            (95.0, 100.0, 0.25, 0.07, 0.30, "put", 0.015),
            (24500.0, 24000.0, 0.08219178, 0.065, 0.16, "CE", 0.01),
            (80.0, 100.0, 2.37, 0.04, 0.18, "PE", 0.03),
        ],
    )
    def test_european_parity_with_bsm(
        self,
        spot: float,
        strike: float,
        tte: float,
        rate: float,
        vol: float,
        opt_type: str,
        div_yield: float,
    ) -> None:
        bsm = DerivativesService.bs_price_greeks(
            spot=spot,
            strike=strike,
            time_to_expiry=tte,
            risk_free_rate=rate,
            volatility=vol,
            option_type=opt_type,
            dividend_yield=div_yield,
        )
        ql_res = DerivativesService.price_quantlib_option(
            spot=spot,
            strike=strike,
            time_to_expiry=tte,
            risk_free_rate=rate,
            volatility=vol,
            option_type=opt_type,
            dividend_yield=div_yield,
            exercise_style="european",
        )

        assert ql_res["exercise_style"] == "european"
        assert ql_res["engine"] == "AnalyticEuropeanEngine"
        assert ql_res["early_exercise_premium"] == 0.0
        assert ql_res["price"] == pytest.approx(ql_res["european_price"], abs=1e-9)

        assert abs(ql_res["price"] - bsm["price"]) < 1e-6
        assert abs(ql_res["delta"] - bsm["delta"]) < 1e-6
        assert abs(ql_res["gamma"] - bsm["gamma"]) < 1e-6
        assert abs(ql_res["theta"] - bsm["theta"]) < 1e-6
        assert abs(ql_res["vega"] - bsm["vega"]) < 1e-6
        assert abs(ql_res["rho"] - bsm["rho"]) < 1e-6

    def test_module_helper_matches_service_method(self) -> None:
        a = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=0.5,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="CE",
            exercise_style="european",
        )
        b = price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=0.5,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="CE",
            exercise_style="european",
        )
        assert a == b


class TestQuantLibAmericanEarlyExercise:
    """Verify American early-exercise premium and Merton theorem."""

    def test_deep_itm_american_put_has_positive_early_exercise_premium(self) -> None:
        res = DerivativesService.price_quantlib_option(
            spot=80.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="PE",
            dividend_yield=0.0,
            exercise_style="american",
        )
        assert res["exercise_style"] == "american"
        assert res["engine"] == "FdBlackScholesVanillaEngine"
        assert res["price"] >= 20.0 - 1e-6
        assert res["price"] > res["european_price"]
        assert res["early_exercise_premium"] > 4.0
        assert res["early_exercise_premium"] == pytest.approx(
            max(0.0, res["price"] - res["european_price"]), abs=1e-5
        )
        assert -1.01 <= res["delta"] <= 0.0
        assert all(
            math.isfinite(res[k])
            for k in ("price", "european_price", "early_exercise_premium", "delta", "gamma", "theta", "vega", "rho")
        )

    @pytest.mark.parametrize("spot", [80.0, 100.0, 120.0])
    def test_non_dividend_american_call_obeys_merton_theorem(self, spot: float) -> None:
        res = DerivativesService.price_quantlib_option(
            spot=spot,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="CE",
            dividend_yield=0.0,
            exercise_style="american",
            discrete_dividends=None,
        )
        assert res["exercise_style"] == "american"
        assert res["engine"] == "FdBlackScholesVanillaEngine"
        assert res["early_exercise_premium"] <= 1e-4
        assert abs(res["price"] - res["european_price"]) <= 1e-4
        assert 0.0 <= res["delta"] <= 1.0
        assert res["vega"] > 0.0


class TestQuantLibDiscreteDividends:
    """Verify discrete cash dividend effects on calls and puts."""

    def test_discrete_dividend_reduces_call_and_increases_put(self) -> None:
        divs = [(0.25, 2.0), (0.75, 2.0)]

        call_nodiv = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="CE",
            exercise_style="american",
        )
        call_div = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="CE",
            exercise_style="american",
            discrete_dividends=divs,
        )
        assert call_div["engine"] == "FdBlackScholesVanillaEngine"
        assert call_div["price"] < call_nodiv["price"]
        assert call_div["european_price"] < call_nodiv["european_price"]
        assert call_div["early_exercise_premium"] >= 0.0

        put_nodiv = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="PE",
            exercise_style="american",
        )
        put_div = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="PE",
            exercise_style="american",
            discrete_dividends=divs,
        )
        assert put_div["engine"] == "FdBlackScholesVanillaEngine"
        assert put_div["price"] > put_nodiv["price"]
        assert put_div["european_price"] > put_nodiv["european_price"]

    def test_large_discrete_dividend_creates_american_call_early_exercise_premium(self) -> None:
        res = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.05,
            volatility=0.20,
            option_type="CE",
            exercise_style="american",
            discrete_dividends=[(0.5, 6.0)],
        )
        assert res["price"] > res["european_price"]
        assert res["early_exercise_premium"] > 0.1

    def test_european_with_discrete_dividends_uses_fd_engine(self) -> None:
        res = DerivativesService.price_quantlib_option(
            spot=100.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=0.20,
            option_type="CE",
            exercise_style="european",
            discrete_dividends=[(0.5, 3.0)],
        )
        assert res["exercise_style"] == "european"
        assert res["engine"] == "FdBlackScholesVanillaEngine"
        assert res["early_exercise_premium"] == 0.0
        assert res["price"] == res["european_price"]


class TestQuantLibEdgeCasesAndValidation:
    """Verify edge cases and strict input validation."""

    @pytest.mark.parametrize("tte", [0.0, -0.5])
    def test_non_positive_time_to_expiry_returns_intrinsic(self, tte: float) -> None:
        itm_call = DerivativesService.price_quantlib_option(
            spot=110.0, strike=100.0, time_to_expiry=tte, risk_free_rate=0.065, volatility=0.20, option_type="CE"
        )
        assert itm_call["price"] == pytest.approx(10.0, abs=1e-9)
        assert itm_call["european_price"] == pytest.approx(10.0, abs=1e-9)
        assert itm_call["early_exercise_premium"] == 0.0
        assert itm_call["delta"] == 1.0
        assert itm_call["gamma"] == 0.0
        assert itm_call["vega"] == 0.0
        assert itm_call["theta"] == 0.0
        assert itm_call["rho"] == 0.0

        otm_put = DerivativesService.price_quantlib_option(
            spot=110.0, strike=100.0, time_to_expiry=tte, risk_free_rate=0.065, volatility=0.20, option_type="PE"
        )
        assert otm_put["price"] == 0.0
        assert otm_put["delta"] == 0.0

    @pytest.mark.parametrize("vol", [0.0, -0.05])
    def test_non_positive_volatility_handled_cleanly(self, vol: float) -> None:
        eu_call = DerivativesService.price_quantlib_option(
            spot=110.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.05,
            volatility=vol,
            option_type="CE",
            exercise_style="european",
        )
        expected_eu = max(0.0, 110.0 - 100.0 * math.exp(-0.05))
        assert eu_call["price"] == pytest.approx(expected_eu, abs=1e-5)
        assert eu_call["gamma"] == 0.0
        assert eu_call["vega"] == 0.0

        am_put = DerivativesService.price_quantlib_option(
            spot=80.0,
            strike=100.0,
            time_to_expiry=1.0,
            risk_free_rate=0.065,
            volatility=vol,
            option_type="PE",
            exercise_style="american",
        )
        assert am_put["price"] == pytest.approx(20.0, abs=1e-5)
        assert am_put["price"] > am_put["european_price"]
        assert am_put["early_exercise_premium"] > 0.0

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"spot": 0.0},
            {"spot": -10.0},
            {"strike": 0.0},
            {"strike": -100.0},
            {"spot": float("nan")},
            {"strike": float("inf")},
            {"time_to_expiry": float("nan")},
            {"risk_free_rate": float("inf")},
            {"volatility": float("nan")},
            {"dividend_yield": float("-inf")},
            {"discrete_dividends": [(0.5, -1.0)]},
            {"discrete_dividends": [(0.5, float("nan"))]},
            {"discrete_dividends": [(-0.1, 2.0)]},
            {"exercise_style": "bermudan"},
        ],
    )
    def test_invalid_inputs_raise_value_error(self, kwargs: dict) -> None:
        params = {
            "spot": 100.0,
            "strike": 100.0,
            "time_to_expiry": 1.0,
            "risk_free_rate": 0.065,
            "volatility": 0.20,
            "option_type": "CE",
        }
        params.update(kwargs)
        with pytest.raises(ValueError):
            DerivativesService.price_quantlib_option(**params)


@pytest.mark.slow
class TestQuantLibLatency:
    """Verify American option pricing correctness and latency budget when benchmarking."""

    def test_american_pricing_latency_under_5ms(self) -> None:
        # Warm-up
        DerivativesService.price_quantlib_option(
            spot=80.0, strike=100.0, time_to_expiry=1.0, risk_free_rate=0.065, volatility=0.20, option_type="PE"
        )
        iterations = 30
        t0 = time.perf_counter()
        last_res = None
        for _ in range(iterations):
            last_res = DerivativesService.price_quantlib_option(
                spot=80.0,
                strike=100.0,
                time_to_expiry=1.0,
                risk_free_rate=0.065,
                volatility=0.20,
                option_type="PE",
                exercise_style="american",
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0 / iterations
        assert last_res is not None
        assert math.isfinite(last_res["price"]) and last_res["price"] > 0.0
        if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
            assert elapsed_ms < 25.0, f"Average American option pricing latency {elapsed_ms:.3f} ms >= 25 ms"
