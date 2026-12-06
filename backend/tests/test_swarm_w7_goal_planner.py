"""Tests for Wave 7 W7-GOAL-PLANNER: real post-tax Indian goal planner & route."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from bfinance.lake import LakeClient
from fastapi.testclient import TestClient

from main import app
from app.services.monte_carlo_service import simulate_real_post_tax_goal

EXPECTED_KEYS = {
    "horizon_years",
    "inflation_pct",
    "inflation_source",
    "risk_free_rate_pct",
    "risk_free_source",
    "total_invested_inr",
    "target_goal_today_inr",
    "inflation_adjusted_target_inr",
    "probability_of_success_pct",
    "real_post_tax_percentiles",
    "nominal_post_tax_percentiles",
    "estimated_median_ltcg_tax_inr",
    "yearly_fan_chart",
    "required_monthly_sip_for_80pct_inr",
    "warnings",
}


def _make_populated_lake(tmp_path: Path) -> LakeClient:
    macro_dir = tmp_path / "macro"
    macro_dir.mkdir(parents=True, exist_ok=True)

    cpi_df = pd.DataFrame(
        {
            "period_month": ["2025-12", "2026-01", "2026-02", "2026-03"],
            "cpi_combined": [195.4, 196.1, 196.8, 197.5],
            "yoy_inflation_pct": [5.22, 4.95, 4.80, 4.65],
            "provisional": [False, False, False, True],
            "source": ["MOSPI"] * 4,
        }
    )
    cpi_df.to_parquet(macro_dir / "india_cpi.parquet", index=False)

    yc_df = pd.DataFrame(
        {
            "date": pd.to_datetime(
                ["2026-03-10", "2026-03-10", "2026-03-20", "2026-03-20", "2026-03-20"]
            ),
            "tenor": ["1Y", "10Y", "1Y", "5Y", "10Y"],
            "tenor_years": [1.0, 10.0, 1.0, 5.0, 10.0],
            "yield_pct": [6.50, 6.95, 6.60, 6.82, 7.08],
            "source": ["FBIL"] * 5,
        }
    )
    yc_df.to_parquet(macro_dir / "sovereign_yield_curve.parquet", index=False)

    return LakeClient(lake_dir=tmp_path)


def _make_empty_lake(tmp_path: Path) -> LakeClient:
    empty_dir = tmp_path / "empty_lake"
    empty_dir.mkdir(parents=True, exist_ok=True)
    return LakeClient(lake_dir=empty_dir)


class TestSimulateRealPostTaxGoal:
    def test_deterministic_seeded_simulation_and_schema(self, tmp_path: Path) -> None:
        lake = _make_empty_lake(tmp_path)
        kwargs = dict(
            initial_corpus_inr=500_000.0,
            monthly_sip_inr=30_000.0,
            annual_step_up_pct=8.0,
            horizon_years=15,
            target_goal_today_inr=12_000_000.0,
            expected_annual_return_pct=12.0,
            annual_volatility_pct=15.0,
            inflation_pct=5.5,
            n_simulations=1000,
            seed=42,
            lake=lake,
        )
        res_a = simulate_real_post_tax_goal(**kwargs)
        res_b = simulate_real_post_tax_goal(**kwargs)

        assert res_a == res_b
        assert EXPECTED_KEYS.issubset(res_a.keys())
        assert res_a["inflation_source"] == "user_override"
        assert len(res_a["yearly_fan_chart"]) == 15
        assert [pt["year"] for pt in res_a["yearly_fan_chart"]] == list(range(1, 16))
        rp = res_a["real_post_tax_percentiles"]
        assert rp["p10"] <= rp["p25"] <= rp["p50"] <= rp["p75"] <= rp["p90"]
        np_ = res_a["nominal_post_tax_percentiles"]
        assert np_["p10"] <= np_["p25"] <= np_["p50"] <= np_["p75"] <= np_["p90"]

    def test_step_up_sip_principal_accumulation_exactness(self, tmp_path: Path) -> None:
        lake = _make_empty_lake(tmp_path)
        initial = 250_000.0
        sip = 20_000.0
        step_up = 10.0
        horizon = 5

        res = simulate_real_post_tax_goal(
            initial_corpus_inr=initial,
            monthly_sip_inr=sip,
            annual_step_up_pct=step_up,
            horizon_years=horizon,
            target_goal_today_inr=2_000_000.0,
            expected_annual_return_pct=10.0,
            annual_volatility_pct=0.0,
            inflation_pct=5.0,
            n_simulations=50,
            seed=1,
            lake=lake,
        )

        # Year y (0-based k=0..4) contributes 12 * sip * (1.10 ** k)
        expected_cumulative = initial
        for k in range(horizon):
            expected_cumulative += 12.0 * sip * ((1.0 + step_up / 100.0) ** k)
            assert res["yearly_fan_chart"][k]["invested_inr"] == pytest.approx(
                expected_cumulative, abs=0.02
            )

        assert res["total_invested_inr"] == pytest.approx(expected_cumulative, abs=0.02)

    def test_indian_ltcg_exemption_and_12_5pct_tax_math(self, tmp_path: Path) -> None:
        lake = _make_empty_lake(tmp_path)

        # Zero volatility => exact deterministic GBM growth factor exp(mu * horizon)
        initial = 1_000_000.0
        horizon = 10
        mu_pct = 12.0
        exemption = 125_000.0
        rate_pct = 12.5

        res_taxed = simulate_real_post_tax_goal(
            initial_corpus_inr=initial,
            monthly_sip_inr=0.0,
            horizon_years=horizon,
            target_goal_today_inr=2_000_000.0,
            expected_annual_return_pct=mu_pct,
            annual_volatility_pct=0.0,
            inflation_pct=0.0,
            apply_indian_ltcg_tax=True,
            ltcg_rate_pct=rate_pct,
            ltcg_annual_exemption_inr=exemption,
            n_simulations=50,
            seed=7,
            lake=lake,
        )
        res_untaxed = simulate_real_post_tax_goal(
            initial_corpus_inr=initial,
            monthly_sip_inr=0.0,
            horizon_years=horizon,
            target_goal_today_inr=2_000_000.0,
            expected_annual_return_pct=mu_pct,
            annual_volatility_pct=0.0,
            inflation_pct=0.0,
            apply_indian_ltcg_tax=False,
            n_simulations=50,
            seed=7,
            lake=lake,
        )

        expected_pre_tax = initial * ((1.0 + mu_pct / 100.0) ** horizon)
        expected_tax = max(0.0, expected_pre_tax - initial - exemption) * (rate_pct / 100.0)
        expected_post_tax = expected_pre_tax - expected_tax

        assert res_untaxed["estimated_median_ltcg_tax_inr"] == 0.0
        assert res_untaxed["nominal_post_tax_percentiles"]["p50"] == pytest.approx(
            expected_pre_tax, rel=1e-6
        )
        assert res_taxed["estimated_median_ltcg_tax_inr"] == pytest.approx(
            expected_tax, abs=0.05
        )
        assert res_taxed["nominal_post_tax_percentiles"]["p50"] == pytest.approx(
            expected_post_tax, abs=0.05
        )

        # LTCG gains (>12m horizon) below Rs 1.25L exemption incur zero LTCG tax
        res_exempt = simulate_real_post_tax_goal(
            initial_corpus_inr=500_000.0,
            monthly_sip_inr=0.0,
            horizon_years=2,
            target_goal_today_inr=500_000.0,
            expected_annual_return_pct=5.0,
            annual_volatility_pct=0.0,
            inflation_pct=0.0,
            apply_indian_ltcg_tax=True,
            ltcg_rate_pct=12.5,
            ltcg_annual_exemption_inr=125_000.0,
            n_simulations=50,
            seed=7,
            lake=lake,
        )
        # Gain is ~52.6k < 125k exemption
        assert res_exempt["estimated_median_ltcg_tax_inr"] == 0.0

    def test_real_deflation_invariants(self, tmp_path: Path) -> None:
        lake = _make_empty_lake(tmp_path)
        common = dict(
            initial_corpus_inr=500_000.0,
            monthly_sip_inr=25_000.0,
            horizon_years=12,
            target_goal_today_inr=8_000_000.0,
            expected_annual_return_pct=12.0,
            annual_volatility_pct=15.0,
            n_simulations=500,
            seed=99,
            lake=lake,
        )

        res_infl = simulate_real_post_tax_goal(**common, inflation_pct=6.0)
        res_zero = simulate_real_post_tax_goal(**common, inflation_pct=0.0)

        # Positive inflation strictly deflates real wealth vs nominal wealth
        assert (
            res_infl["real_post_tax_percentiles"]["p50"]
            < res_infl["nominal_post_tax_percentiles"]["p50"]
        )
        deflator = 1.06**12
        assert res_infl["real_post_tax_percentiles"]["p50"] == pytest.approx(
            res_infl["nominal_post_tax_percentiles"]["p50"] / deflator, abs=0.05
        )
        assert res_infl["inflation_adjusted_target_inr"] == pytest.approx(
            8_000_000.0 * deflator, abs=0.05
        )
        for pt in res_infl["yearly_fan_chart"]:
            assert pt["real_p50"] < pt["nominal_p50"]

        # Zero inflation => real == nominal everywhere
        assert (
            res_zero["real_post_tax_percentiles"]["p50"]
            == res_zero["nominal_post_tax_percentiles"]["p50"]
        )
        assert res_zero["real_post_tax_percentiles"] == res_zero["nominal_post_tax_percentiles"]
        assert res_zero["inflation_adjusted_target_inr"] == res_zero["target_goal_today_inr"]
        for pt in res_zero["yearly_fan_chart"]:
            assert pt["real_p50"] == pt["nominal_p50"]

    def test_macro_auto_wiring_from_lake_and_empty_fallback(self, tmp_path: Path) -> None:
        populated_lake = _make_populated_lake(tmp_path)
        res_lake = simulate_real_post_tax_goal(
            initial_corpus_inr=100_000.0,
            monthly_sip_inr=20_000.0,
            horizon_years=10,
            target_goal_today_inr=5_000_000.0,
            inflation_pct=None,
            n_simulations=200,
            seed=11,
            lake=populated_lake,
        )
        assert res_lake["inflation_pct"] == pytest.approx(4.65)
        assert res_lake["inflation_source"] == "mospi_cpi_lake"
        assert res_lake["risk_free_rate_pct"] == pytest.approx(7.08)
        assert res_lake["risk_free_source"] == "fbil_yield_curve_lake"
        assert res_lake["warnings"] == []

        # User override still wires 10Y G-Sec from lake
        res_override = simulate_real_post_tax_goal(
            initial_corpus_inr=100_000.0,
            monthly_sip_inr=20_000.0,
            horizon_years=10,
            target_goal_today_inr=5_000_000.0,
            inflation_pct=5.25,
            n_simulations=200,
            seed=11,
            lake=populated_lake,
        )
        assert res_override["inflation_pct"] == pytest.approx(5.25)
        assert res_override["inflation_source"] == "user_override"
        assert res_override["risk_free_rate_pct"] == pytest.approx(7.08)
        assert res_override["risk_free_source"] == "fbil_yield_curve_lake"

        # Empty lake falls back gracefully to 6.0% CPI with warning and unavailable G-Sec
        empty_lake = _make_empty_lake(tmp_path)
        res_empty = simulate_real_post_tax_goal(
            initial_corpus_inr=100_000.0,
            monthly_sip_inr=20_000.0,
            horizon_years=10,
            target_goal_today_inr=5_000_000.0,
            inflation_pct=None,
            n_simulations=200,
            seed=11,
            lake=empty_lake,
        )
        assert res_empty["inflation_pct"] == pytest.approx(6.0)
        assert res_empty["inflation_source"] == "default_6pct_fallback"
        assert res_empty["risk_free_rate_pct"] is None
        assert res_empty["risk_free_source"] == "unavailable"
        assert len(res_empty["warnings"]) >= 1

    def test_required_monthly_sip_monotonicity_and_80pct_verification(
        self, tmp_path: Path
    ) -> None:
        lake = _make_empty_lake(tmp_path)
        base_kwargs = dict(
            initial_corpus_inr=200_000.0,
            monthly_sip_inr=10_000.0,
            annual_step_up_pct=5.0,
            horizon_years=15,
            expected_annual_return_pct=12.0,
            annual_volatility_pct=15.0,
            inflation_pct=6.0,
            n_simulations=1000,
            seed=123,
            lake=lake,
        )

        res_low = simulate_real_post_tax_goal(
            **base_kwargs, target_goal_today_inr=5_000_000.0
        )
        res_mid = simulate_real_post_tax_goal(
            **base_kwargs, target_goal_today_inr=10_000_000.0
        )
        res_high = simulate_real_post_tax_goal(
            **base_kwargs, target_goal_today_inr=20_000_000.0
        )

        assert (
            0.0
            < res_low["required_monthly_sip_for_80pct_inr"]
            < res_mid["required_monthly_sip_for_80pct_inr"]
            < res_high["required_monthly_sip_for_80pct_inr"]
        )

        # Running with required_monthly_sip_for_80pct_inr must hit >= 80% success
        req_sip = res_mid["required_monthly_sip_for_80pct_inr"]
        verify_kwargs = dict(base_kwargs)
        verify_kwargs["monthly_sip_inr"] = req_sip
        verify_res = simulate_real_post_tax_goal(
            **verify_kwargs, target_goal_today_inr=10_000_000.0
        )
        assert verify_res["probability_of_success_pct"] >= 80.0
        assert verify_res["probability_of_success_pct"] <= 82.0

        # If initial corpus alone already achieves >= 80%, required SIP is 0.0
        res_already_funded = simulate_real_post_tax_goal(
            initial_corpus_inr=50_000_000.0,
            monthly_sip_inr=10_000.0,
            horizon_years=10,
            target_goal_today_inr=5_000_000.0,
            inflation_pct=5.0,
            n_simulations=500,
            seed=123,
            lake=lake,
        )
        assert res_already_funded["required_monthly_sip_for_80pct_inr"] == 0.0


class TestGoalPlannerRoute:
    def test_post_goal_planner_route_success_and_validation(self) -> None:
        client = TestClient(app)

        payload = {
            "initial_corpus_inr": 500_000.0,
            "monthly_sip_inr": 35_000.0,
            "annual_step_up_pct": 10.0,
            "horizon_years": 15,
            "target_goal_today_inr": 10_000_000.0,
            "expected_annual_return_pct": 12.0,
            "annual_volatility_pct": 15.0,
            "inflation_pct": 5.5,
            "apply_indian_ltcg_tax": True,
            "ltcg_rate_pct": 12.5,
            "ltcg_annual_exemption_inr": 125_000.0,
            "n_simulations": 500,
            "seed": 42,
        }
        resp = client.post("/api/v1/analytics/goal-planner", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert EXPECTED_KEYS.issubset(data.keys())
        assert data["horizon_years"] == 15
        assert data["inflation_pct"] == pytest.approx(5.5)
        assert data["inflation_source"] == "user_override"
        assert len(data["yearly_fan_chart"]) == 15
        assert 0.0 <= data["probability_of_success_pct"] <= 100.0

        # Validation failures -> 422
        for bad_override in (
            {"horizon_years": 0},
            {"horizon_years": 51},
            {"target_goal_today_inr": 0},
            {"target_goal_today_inr": -100},
            {"initial_corpus_inr": -1},
            {"monthly_sip_inr": -500},
        ):
            bad_payload = {**payload, **bad_override}
            bad_resp = client.post("/api/v1/analytics/goal-planner", json=bad_payload)
            assert bad_resp.status_code == 422, f"Expected 422 for {bad_override}"
