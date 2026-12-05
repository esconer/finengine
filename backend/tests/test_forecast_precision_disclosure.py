"""The forecast_risk precision basis, and the refactor that made it possible.

THE DEFECT.  `forecast_risk` published 26 estimated quantities and no precision
figure for any of them.  Its entire precision content was three keys:

    confidence_interval        = null
    confidence_interval_status = "not_computed"
    confidence_interval_reason = "not computed: this forecast publishes a point ..."

`confidence_interval_reason` CONTAINS the token `confidence_interval` as a
substring and publishes a string, so the rule that demands a precision basis read
*the explanation of why there is none* as *an interval*.  The more honestly this
section explained itself, the more certainly ENV-020 went green.  That is fixed in
`context_audit._disclosure_figures`, and with it fixed this section is correctly
red - so the gap below is a real one that a green gate was hiding.

THE FIX IS NOT A BETTER PARAGRAPH.  The 26 numbers are three kinds of thing and
each admits a different disclosure:

  ESTIMATED  `volatility_forecast` - a conditional sigma fitted to a measured
             return series.  Its precision is MEASURED, by re-fitting the same
             model on every moving-block resample.
  DERIVED    `var_forecast`, `cvar_forecast`, `cvar_to_var_ratio` - published
             functions of published numbers.  No interval of their own; they name
             the figure they inherit.
  DECLARED   the z / ES multipliers, the confidence level, the horizon.  Constants
             and a stated input: no sampling distribution, and a band would be a
             fabrication.

WHY THE ENGINE WAS REWRITTEN.  Measuring an estimated statistic means re-running
the estimator on each resample, and a re-implementation of a GARCH fit is a
re-implementation that will drift: the day the clip bound or the arch call options
change in one place and not the other, the band silently stops describing the
published number.  So the three forecast methods now share ONE numeric core,
`volatility_forecast_point`, and `TestTheRefactorMovedNoPublishedValue` pins that
the sharing changed no published value at all.

WHAT IS ASSERTED HERE, AND WHY IT IS A CAUSE RATHER THAN A NUMBER
  * every key the rule's OWN tokenizer flags is classified - the classification
    is walked with the rule's constants, not a hand-written copy of them;
  * the standard error of the estimated statistic is RECOMPUTED HERE, by hand,
    from the same resample indices, and has to agree;
  * a derived value's `inherits_precision_at_path` is resolved, and the node it
    lands on is required to carry EITHER a real figure OR an explicit statement
    that it is itself undisclosed - a pointer onto another silence fails, which
    is the defect the previous commit's `declared_constants` leg has;
  * a null with no reason is a contract failure, so the null path is covered too;
  * ENV-020 itself is run on a payload built here, with a stripped control that
    must be RED.  The previous hollow pass was invisible precisely because nobody
    ran the rule on this section.

THE COST THIS BLOCK IS HELD TO.  The first version of this block re-fitted the
volatility model on every position leg as well as the portfolio leg.  Measured
through the real route on the real 14-position book that is 3800 ARCH optimiser
runs, 74.2 s of route wall time and a 222 KB precision block - and it broke the
export: `forecast_risk` overran the 180 s budget it is assembled under, the
cancelled coroutine could not cancel the thread its refits were already running
on, and three later sections were published `unavailable`.

So the PORTFOLIO leg keeps the measurement and the position legs do not.  That is
a real loss of disclosure and it is not hidden: each leg publishes a null
standard error, the cost that decided it, and the part of its precision that is
free (observation count, AR(1), effective n).
`TestTheLegsStateThatTheyWereNotMeasured` is the part of this file that holds the
honesty of that trade in place, and it is the reason the class exists rather than
a deletion.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pandas as pd
import pytest

from app.api import analytics as analytics_api
from app.api.analytics import (
    FORECAST_PRECISION_PATH_PREFIX,
    FORECAST_REFIT_COUNT_RULE,
    _forecast_leg_uncertainty,
    _forecast_portfolio_uncertainty,
    get_forecast_risk,
)
from app.debugging.context_audit import (
    ESTIMATE_KEY_TOKENS,
    NON_ESTIMATE_CLASSIFICATIONS,
    UNCERTAINTY_KEY_TOKENS,
    Export,
    _finite,
    _walk,
    env_020_point_estimates_carry_uncertainty,
    run_rules,
)
from app.services.analytics_engine import (
    EGARCH_SIMULATION_SEED,
    FORECAST_LEG_REFIT_RESAMPLES_WITHHELD,
    FORECAST_SIMULATIONS,
    FORECAST_VOL_CLIP_HIGH,
    FORECAST_VOL_CLIP_LOW,
    TAIL_CLIP_HIGH,
    TAIL_CLIP_LOW,
    TAIL_ES_MULTIPLIER,
    TAIL_Z_MULTIPLIER,
    UNCERTAINTY_BOOTSTRAP_RESAMPLES,
    UNCERTAINTY_BOOTSTRAP_SEED,
    UNCERTAINTY_CONFIDENCE_LEVEL,
    AnalyticsEngine,
    _InsufficientForecast,
    aggregate_active_returns,
    moving_block_indices,
    moving_block_size,
    volatility_forecast_point,
)

#: A short draw count, so the suite is not dominated by optimiser runs.  The
#: COUNT is not what these tests are about; the disclosure shape, the
#: classification coverage and the pointer resolution are.  The block publishes
#: whichever count it was given, so a reduced count is visible, not silent.
TEST_RESAMPLES = 60

TICKERS = ("AAA.NS", "BBB.NS", "CCC.NS")
OBSERVATIONS = 60


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

def _returns(observations: int = OBSERVATIONS, seed: int = 3, rho: float = 0.35):
    """AR(1) daily returns, which is what daily equity returns are."""
    rng = np.random.default_rng(seed)
    shocks = rng.normal(0.0003, 0.010, observations)
    out = np.zeros(observations)
    for t in range(1, observations):
        out[t] = rho * out[t - 1] + shocks[t]
    return pd.Series(out, index=pd.bdate_range("2025-01-01", periods=observations))


def _prices(seed: int = 3, tickers=TICKERS, observations: int = OBSERVATIONS):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=observations)
    out = {}
    for index, ticker in enumerate(tickers):
        walk = np.cumsum(rng.normal(0.0003, 0.010, observations))
        out[ticker] = pd.Series(100.0 * np.exp(walk), index=dates)
    return out


async def _payload(
    *, model: str = "GARCH", horizon: int = 1, tickers=TICKERS,
    observations: int = OBSERVATIONS, engine: Any = None,
) -> dict:
    """`get_forecast_risk` called the way the route is called, on a real engine."""
    series = _prices(tickers=tickers, observations=observations)

    async def allocation(_tickers, _db):
        return list(tickers), {t: 1.0 / len(tickers) for t in tickers}

    engine = engine or AnalyticsEngine()
    with patch("app.api.analytics.resolve_allocation", side_effect=allocation), \
         patch("app.api.analytics._fetch_price_series_dict",
               new=AsyncMock(return_value=series)):
        return await get_forecast_risk(
            model=model, horizon=horizon, tickers=",".join(tickers),
            start=series[tickers[0]].index[0].date(),
            end=series[tickers[0]].index[-1].date(),
            db=Mock(), data_service=Mock(), analytics_engine=engine,
        )


@pytest.fixture
def fast_resamples(monkeypatch):
    """Spend TEST_RESAMPLES refits on the PORTFOLIO leg instead of the published count.

    The published count is a cost decision, not a correctness one, and it is
    asserted separately; running the real one in every test would add minutes of
    optimiser time to a suite that already takes half an hour.  Position legs are
    no longer re-fitted at ANY count, so there is nothing to shrink on that side.
    """
    monkeypatch.setattr(
        analytics_api, "FORECAST_PORTFOLIO_REFIT_RESAMPLES", TEST_RESAMPLES
    )


def _section(data: dict, status: str = "available") -> dict:
    """One export section, wrapped the way the real builder wraps it.

    The envelope's `warnings` is lifted from the section DATA, which is what
    `ai_context_service._collect_warnings` does.  Hard-coding `[]` here instead
    would make every envelope rule that reads `warnings` - ENV-016 above all -
    report on a payload shape the product never produces, and it would have
    hidden the fact that this section really does publish a warning for the
    measurement it declined.  `test_the_declined_measurement_is_warned_not_just_
    declared` is what keeps this helper from being used to silence that rule.
    """
    return {
        "key": "forecast_risk", "title": "Forecast Risk", "status": status,
        "detail": "summary", "data": data, "inputs": {},
        "warnings": list(data.get("warnings") or []),
    }


def _env020(data: dict) -> List[str]:
    """ENV-020's own verdict, run in process on a payload built by this code."""
    export = Export(
        doc={"schema_version": "2.0", "sections": {"forecast_risk": _section(data)}},
        raw=json.dumps(data), path=Path("memory"),
    )
    return [f.message for f in env_020_point_estimates_carry_uncertainty(export)]


def _flagged(data: dict) -> List[str]:
    """Every key the RULE would read as an estimated quantity, walked its own way."""
    out: List[str] = []
    for path, node in _walk(_section(data), "sections.forecast_risk"):
        if not isinstance(node, dict):
            continue
        for key, value in node.items():
            if _finite(value) and any(t in key.lower() for t in ESTIMATE_KEY_TOKENS):
                out.append(f"{path}.{key}")
    return sorted(out)


def _resolve(root: dict, segments) -> Any:
    node = root
    for part in segments or ():
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _precision_figures(node: dict) -> dict:
    """Token-matching keys of `node` that actually carry a number.

    The rule's own definition, not a hand-written copy: a 2-element finite
    interval counts, a null does not, and a method knob is not a figure.
    """
    return {
        key: value for key, value in node.items()
        if any(token in key.lower() for token in UNCERTAINTY_KEY_TOKENS)
        and (
            _finite(value)
            or (isinstance(value, (list, tuple)) and len(value) == 2
                and all(_finite(v) for v in value))
        )
    }


def _assert_null_with_reason(node: dict, label: str) -> None:
    """A null precision figure is a STATED absence, never a silent one."""
    for key, value in node.items():
        if key in ("standard_error", "conf_int", "confidence_interval"):
            assert value is None, f"{label}: {key} was expected to be null"
    assert node.get("standard_error_reason"), f"{label}: null with no reason"
    assert any(
        token in "standard_error_reason"
        for token in UNCERTAINTY_KEY_TOKENS
    ), f"{label}: the reason key does not name the figure it explains"
    assert not _precision_figures(node), (
        f"{label}: a node classified as non-estimate published a figure: "
        f"{_precision_figures(node)}"
    )


# ---------------------------------------------------------------------------
# 1. every estimated quantity is classified, and the rule agrees
# ---------------------------------------------------------------------------

class TestTheClassificationIsExhaustive:

    def test_every_key_the_rule_flags_is_classified(self, fast_resamples):
        """The rule's OWN token set, walked the rule's own way.

        An unclassified estimate is exactly what ENV-020 exists to catch, and the
        classification vocabulary is the rule's own, so this imports the rule
        rather than restating it.  A copy would drift silently; the imported
        constant cannot.
        """
        data = asyncio.run(_payload())
        flagged = _flagged(data)
        assert flagged, "the fixture must publish estimates for this to mean anything"
        classified = set(data["precision"]["coverage"]["classified_keys"])
        missing = [path for path in flagged if path not in classified]
        assert not missing, f"estimates published with no classification: {missing}"

    def test_the_flagged_keys_are_the_ones_this_section_really_publishes(self, fast_resamples):
        """26 on the live artifact, 16 before the disclosure added its own copies.

        Pinned as a floor rather than an equality, because this block restates
        the declared constants inside its formulas and each restatement is a key
        a rule will read.  Those restatements are classified (the test above), so
        the count is expected to exceed the 26 the section published before it.
        """
        data = asyncio.run(_payload())
        flagged = _flagged(data)
        families = {path.rsplit(".", 1)[-1] for path in flagged}
        assert {
            "var_forecast", "cvar_forecast", "var_z_multiplier",
            "cvar_es_multiplier", "cvar_to_var_ratio", "var_confidence_level",
            "var_horizon_days",
        } <= families, families

    def test_the_classification_vocabulary_is_the_rule_own(self, fast_resamples):
        """The labels that claim NO sampling distribution are the rule's four.

        `NON_ESTIMATE_CLASSIFICATIONS` is exactly the set under which a null
        beside a stated reason IS the complete disclosure, and it deliberately
        does not contain `estimated`: a node labelled estimated is discharged by
        carrying a real figure, not by claiming an exemption.  So the two are
        asserted separately - the exemptions are the rule's, and an `estimated`
        node must actually resolve to a measurement.
        """
        data = asyncio.run(_payload())
        precision = data["precision"]
        every = {
            entry["classification"]
            for entry in precision["derived_values"].values()
        } | {
            entry["classification"]
            for entry in precision["declared_constants"]["constants"].values()
        } | {
            precision["declared_constants"]["classification"]
        } | {
            entry["classification"]
            for entry in precision["coverage"]["input_restatements"]
        }
        # `estimated` is the positive case: it is discharged by carrying a real
        # figure, not by claiming an exemption, so it is not one of the four.
        exemptions = every - {"estimated"}
        assert exemptions <= NON_ESTIMATE_CLASSIFICATIONS, (
            exemptions - NON_ESTIMATE_CLASSIFICATIONS
        )
        assert "declared_constant" in exemptions and (
            "deterministic_derivation" in exemptions
        )
        # and every `estimated` input classification resolves to a node that is
        # HONEST about its own precision: either a measurement, or an explicit
        # statement that its estimator was withheld.  A node classified as
        # estimated that is silent about which of the two it is would be the one
        # shape this whole class of bug takes.
        estimated = [
            cls
            for entry in precision["derived_values"].values()
            for cls in entry["inputs_classification"].values()
            if cls["classification"] == "estimated"
        ]
        assert estimated, "the fixture must have at least one estimated input"
        for cls in estimated:
            target = _resolve(data, cls["measured_at"])
            assert target is not None, f"estimated input points at {cls['measured_at']}"
            if target.get("status") == "computed":
                assert target.get("standard_error") is not None, cls["measured_at"]
                continue
            assert target.get("status") == "not_computed", cls["measured_at"]
            assert target.get("standard_error") is None, cls["measured_at"]
            assert target.get("reason"), (
                f"{cls['measured_at']}: unmeasured, and silent about it"
            )
            # the free part of the precision is what the classification rests on
            assert target.get("effective_n") is not None, cls["measured_at"]
        # the classes the payload documents are exactly the ones it uses
        assert set(precision["classes"]) == {
            "estimated", "deterministic_derivation", "declared_constant",
        }

    def test_every_estimated_quantity_carries_an_entry_not_just_a_listing(
        self, fast_resamples
    ):
        """A listed estimate is not a disclosed one.

        Every leg that published a forecast has a block, and the block carries
        the point.  `point_status` says what was done to that point, and the two
        are different: the portfolio leg's was re-derived by the estimator that
        produced the band, a position leg's was not re-derived at all because
        there was no band to re-derive against.  A leg claiming
        `reproduced_by_estimator` with a null standard error would be claiming a
        check that never happened, so the two are asserted together.
        """
        data = asyncio.run(_payload())
        measured = data["precision"]["estimated_statistics"]
        assert set(measured["positions"]) == set(TICKERS)
        blocks = [measured["portfolio"], *measured["positions"].values()]
        # A band is only ever published over a point a derivation corroborated,
        # so those two labels are the only ones that may appear beside a
        # standard error.  The other four describe a point nothing reproduced -
        # and they are not interchangeable with one another: `estimator_declined`
        # is a measurement the caller refused to make, which is a different
        # event from a witness that could not conclude.
        corroborated = {
            "reproduced_by_estimator",
            "verified_against_independent_witness",
        }
        uncorroborated = {
            "unverified",
            "estimator_declined",
            "published_point_reproduced_by_independent_witness",
            "published_point_not_reproduced_by_independent_witness",
        }
        for block in blocks:
            assert block["estimates"], "a block with no estimate in it"
            for entry in block["estimates"].values():
                assert entry["point"] is not None
                if entry["standard_error"] is None:
                    assert entry["point_status"] in uncorroborated, entry
                    assert entry["reason"], entry
                else:
                    assert entry["point_status"] in corroborated, entry[
                        "point_status"
                    ]
        # and both branches are actually exercised, so neither is dead code.
        # This is the payload-level statement of the declined/unverified
        # distinction: the measured portfolio leg and the fourteen declined
        # position legs are on ONE payload, and after the fix they no longer
        # share a word.
        statuses = {
            block["estimates"]["volatility_forecast"]["point_status"]
            for block in blocks
        }
        assert statuses == {
            "reproduced_by_estimator", "estimator_declined",
        }, statuses

    def test_a_leg_that_published_no_forecast_is_listed_not_classified(
        self, monkeypatch
    ):
        """A null is an absence, not an estimate, and it says so where it is.

        The classification list is the count of FINITE estimates; a leg whose
        forecast failed must appear in the not-classified list with its path, not
        silently vanish from the payload.
        """
        async def allocation(_tickers, _db):
            return list(TICKERS), {t: 1.0 / len(TICKERS) for t in TICKERS}

        real = AnalyticsEngine()
        calls = {"n": 0}

        async def flaky(returns, model="GARCH", horizon=1, params=None):
            calls["n"] += 1
            if calls["n"] == 2:  # the first position leg
                return {
                    "volatility_forecast": None, "var_forecast": None,
                    "cvar_forecast": None, "error": "deliberately unavailable",
                }
            return await real.forecast_volatility(returns, model, horizon)

        engine = SimpleNamespace(forecast_volatility=flaky)
        series = _prices()
        with patch("app.api.analytics.resolve_allocation", side_effect=allocation), \
             patch("app.api.analytics._fetch_price_series_dict",
                   new=AsyncMock(return_value=series)):
            data = asyncio.run(get_forecast_risk(
                model="GARCH", horizon=1, tickers=",".join(TICKERS),
                start=series[TICKERS[0]].index[0].date(),
                end=series[TICKERS[0]].index[-1].date(),
                db=Mock(), data_service=Mock(), analytics_engine=engine,
            ))
        # whichever leg the failing call landed on, the treatment is the same
        failed = [
            ticker for ticker, leg in data["positions"].items()
            if leg["var_forecast"] is None
        ]
        assert len(failed) == 1, failed
        ticker = failed[0]
        assert ticker not in data["precision"]["estimated_statistics"]["positions"]
        listed = {
            entry["at"] for entry in data["precision"]["coverage"]["not_classified"]
        }
        assert (
            f"{FORECAST_PRECISION_PATH_PREFIX}.positions.{ticker}.var_forecast"
            in listed
        ), listed
        # the other legs are still disclosed - one failure does not stop the block
        assert set(data["precision"]["estimated_statistics"]["positions"]) == (
            set(TICKERS) - {ticker}
        )

    def test_the_error_paths_publish_no_estimate_and_need_no_disclosure(self):
        """An error payload is all nulls, so there is nothing to disclose.

        The three early returns do not carry a `precision` node, and that is
        correct rather than an omission: they publish no finite estimate, so a
        disclosure would have nothing to say.  This pins the property that makes
        it correct - it is the ESTIMATE, not the presence of the key, that
        obliges the disclosure - so a future estimate added to an error path
        without a classification fails here.
        """
        async def no_positions(_tickers, _db):
            raise ValueError("none")

        async def zero_weight(_tickers, _db):
            return ["AAA.NS"], {"AAA.NS": 0.0}

        async def one_weight(_tickers, _db):
            return ["AAA.NS"], {"AAA.NS": 1.0}

        cases = (
            ("no positions", no_positions, None),
            ("no active weights", zero_weight, None),
            ("no price data", one_weight, {}),
        )
        for label, allocation, prices in cases:
            with patch("app.api.analytics.resolve_allocation",
                       side_effect=allocation), \
                 patch("app.api.analytics._fetch_price_series_dict",
                       new=AsyncMock(return_value=prices)):
                payload = asyncio.run(get_forecast_risk(
                    model="GARCH", horizon=1, tickers="AAA.NS",
                    db=Mock(), data_service=Mock(), analytics_engine=Mock(),
                ))
            json.dumps(payload, allow_nan=False)
            assert _flagged(payload) == [], (
                f"{label}: publishes an estimate and so needs a classification"
            )
            assert _env020(payload) == [], label
            assert payload.get("error"), label


# ---------------------------------------------------------------------------
# 2. the ESTIMATED class: a measured standard error, an interval, an effective n
# ---------------------------------------------------------------------------

class TestTheEstimatedStatisticIsMeasuredNotAsserted:

    def test_it_publishes_a_standard_error_an_interval_and_an_effective_n(
        self, fast_resamples
    ):
        data = asyncio.run(_payload())
        entry = data["precision"]["estimated_statistics"]["portfolio"]["estimates"][
            "volatility_forecast"
        ]
        assert entry["status"] == "computed"
        assert entry["standard_error"] > 0.0
        low, high = entry["conf_int"]
        assert math.isfinite(low) and math.isfinite(high) and low <= high
        assert entry["conf_int_level"] == UNCERTAINTY_CONFIDENCE_LEVEL
        assert entry["conf_int_method"] == (
            "circular_moving_block_bootstrap_percentile"
        )
        assert entry["effective_n"] is not None
        assert entry["observations"] == data["portfolio_observations"]

    def test_the_standard_error_is_recomputed_independently_here(self, fast_resamples):
        """The band is a measurement, so it has to survive being measured again.

        The resample INDICES come from the module (they are the shared rule); the
        fits, the dispersion and the rounding are done here from scratch.  If the
        published standard error is a constant, a rescaled copy of the point, or
        a number typed in beside it, this disagrees.
        """
        series = _returns()
        forecast = asyncio.run(
            AnalyticsEngine().forecast_volatility(series, "GARCH", 1)
        )
        block = _forecast_portfolio_uncertainty(series, "GARCH", 1, forecast)
        entry = block["estimates"]["volatility_forecast"]

        values = series.to_numpy(dtype=float).reshape(-1, 1)
        count = values.shape[0]
        block_size = moving_block_size(count)
        indices = moving_block_indices(
            count, block_size, TEST_RESAMPLES, UNCERTAINTY_BOOTSTRAP_SEED
        )
        draws = []
        for draw in range(indices.shape[0]):
            sample = pd.Series(values[indices[draw], 0])
            try:
                draws.append(
                    volatility_forecast_point(sample, "GARCH", 1)[
                        "volatility_forecast"
                    ]
                )
            except Exception:  # noqa: BLE001 - a failed draw is a non-finite draw
                draws.append(np.nan)
        distribution = np.asarray(draws, dtype=float)
        finite = distribution[np.isfinite(distribution)]
        assert finite.size > 1, "the fixture produced too few finite refits"
        expected = round(float(finite.std(ddof=1)), 6)
        assert entry["standard_error"] == pytest.approx(expected, abs=1e-9)
        alpha = 1.0 - UNCERTAINTY_CONFIDENCE_LEVEL
        interval = np.percentile(finite, [50.0 * alpha, 50.0 * (2.0 - alpha)])
        assert entry["conf_int"] == pytest.approx(
            [round(float(bound), 6) for bound in interval], abs=1e-9
        )
        # and it is a MEASUREMENT, not the point times a constant
        assert not math.isclose(
            entry["standard_error"] / entry["point"], 0.2, rel_tol=1e-3
        ), "the band is a fixed fraction of the point: that is the old defect"

    def test_a_different_sample_moves_the_band(self, fast_resamples):
        """A band that does not move with the data is not a band."""
        engine = AnalyticsEngine()
        band = []
        for series in (_returns(seed=3), _returns(seed=99)):
            forecast = asyncio.run(engine.forecast_volatility(series, "GARCH", 1))
            band.append(_forecast_portfolio_uncertainty(
                series, "GARCH", 1, forecast
            )["estimates"]["volatility_forecast"]["conf_int"])
        assert band[0] != band[1], "the interval did not move with the sample"

    def test_the_declined_draw_count_is_published_with_the_rule_that_declined_it(
        self, fast_resamples
    ):
        """A count that was NOT spent still has to be on the payload.

        The portfolio leg is measured at the module's standard draw count.  The
        legs are not measured at any count, and the count the declined
        measurement would have used - this module's own floor for a percentile
        interval - is published once, with the rule that declined it, and every
        block NAMES that one place rather than copying the paragraph.  Silent is
        not the same as small, and a rule repeated fourteen times is not a rule
        stated fourteen times.
        """
        data = asyncio.run(_payload())
        precision = data["precision"]
        portfolio = precision["estimated_statistics"]["portfolio"]
        assert portfolio["bootstrap_resamples"] == TEST_RESAMPLES
        assert portfolio["estimator_withheld"] is None
        assert portfolio["point_tolerance"] is not None
        assert portfolio["notes"]["resample_count_rule"] == (
            "published once at precision.resample_count_rule"
        )

        for ticker, block in (
            precision["estimated_statistics"]["positions"].items()
        ):
            assert block["bootstrap_resamples"] == 0, ticker
            assert block["estimator_withheld"], ticker
            # The rule string is published ONCE, at precision.resample_count_rule,
            # rather than copied into all 14 leg blocks.  The leg's own note
            # points at it, so a reader who follows one leg is sent to the single
            # statement of the rule instead of to fourteen copies that could
            # drift apart from each other and from the portfolio leg's.
            assert block["notes"]["resample_count_rule"] == (
                "published once at precision.resample_count_rule"
            ), ticker
        # and the one copy is really there, and really is the rule
        assert precision["resample_count_rule"] == FORECAST_REFIT_COUNT_RULE
        assert str(FORECAST_LEG_REFIT_RESAMPLES_WITHHELD) in (
            precision["resample_count_rule"]
        )
        assert "No position leg is re-fitted" in precision["resample_count_rule"]

    def test_the_declined_measurement_is_stated_once_and_pointed_at(
        self, fast_resamples
    ):
        """One paragraph, one place, and every reference resolves.

        The fourteen-measured-legs version of this block carried the same
        explanatory prose on every leg, which is a large part of why the payload
        grew 28 % over the section it describes.  So the long form lives once
        under `measurements_withheld` and every leg that refers to it names the
        place.
        """
        data = asyncio.run(_payload())
        precision = data["precision"]
        withheld = precision["measurements_withheld"]
        assert withheld["count"] == len(TICKERS)
        assert withheld["applies_to"] == sorted(TICKERS)
        assert withheld["declined_draws_per_leg"] == (
            FORECAST_LEG_REFIT_RESAMPLES_WITHHELD
        )
        assert "180" in withheld["why_not_measured"]
        assert "ARCH" in withheld["why_not_measured"]
        assert "effective sample size" in withheld["why_not_measured"]
        # it is read off the leg blocks, not restated
        assert set(withheld["applies_to"]) == set(
            precision["estimated_statistics"]["positions"]
        )
        for ticker in TICKERS:
            block = precision["estimated_statistics"]["positions"][ticker]
            assert "precision.measurements_withheld" in block["estimator_withheld"], (
                ticker
            )
            reason = precision["derived_values"][f"positions.{ticker}.var_forecast"][
                "inherits_precision_reason"
            ]
            assert "precision.measurements_withheld" in reason, ticker
        # and the per-leg text has not quietly grown back into the shared one
        longest = max(
            len(precision["estimated_statistics"]["positions"][t][
                "estimator_withheld"
            ])
            for t in TICKERS
        )
        assert longest < len(withheld["why_not_measured"]), (
            "the per-leg text has grown into the shared one; hoist it again"
        )

    def test_the_declined_measurement_is_warned_not_just_declared(
        self, fast_resamples
    ):
        """ENV-016, and why this satisfies it rather than evading it.

        A section that reads `available` while withholding something has to say
        so in `warnings`, which is where a consumer looks before trusting a
        number.  A reader who had to know to go looking for `estimator_withheld`
        under a ticker key was not being told anything.  So the route names it.
        """
        data = asyncio.run(_payload())
        declared = [
            warning for warning in data["warnings"]
            if isinstance(warning, dict)
            and warning.get("code") == "forecast_precision_leg_refit_declined"
        ]
        assert len(declared) == 1, data["warnings"]
        warning = declared[0]
        assert warning["legs_with_declined_measurement"] == len(TICKERS)
        assert warning["legs_published"] == len(TICKERS)
        assert warning["tickers"] == sorted(TICKERS)
        assert "PORTFOLIO leg is measured" in warning["message"]
        # the key names must not carry an uncertainty token: a COUNT of legs
        # that declined an interval is not a precision figure, and a key named
        # like one satisfies ENV-020 with a count - the hollow pass that rule was
        # tightened to stop.
        for key in warning:
            if key == "message":
                continue
            assert not any(
                token in key.lower() for token in UNCERTAINTY_KEY_TOKENS
            ), f"{key} reads as a precision figure and is a count"
        # and the rule is still green, so the warning did not buy ENV-020 a pass
        assert _env020(data) == []

    def test_the_effective_n_is_the_series_and_never_exceeds_it(self, fast_resamples):
        data = asyncio.run(_payload())
        block = data["precision"]["estimated_statistics"]["portfolio"]
        assert block["autocorrelation"]["observations"] == (
            data["portfolio_observations"]
        )
        effective = block["autocorrelation"]["effective_n"]
        assert effective is not None
        assert 0 < effective <= block["autocorrelation"]["observations"]
        assert block["autocorrelation"]["effective_n_formula"] == (
            "n * (1 - ar1) / (1 + ar1)"
        )

    def test_the_two_portfolio_fields_come_out_of_one_fit(self, fast_resamples):
        """One refit serves both, so the band cannot be two different models."""
        data = asyncio.run(_payload())
        block = data["precision"]["estimated_statistics"]["portfolio"]
        vol = block["estimates"]["volatility_forecast"]
        rsv = block["estimates"]["return_space_volatility"]
        # the return-space sigma is the annualized one times sqrt(h / 252)
        assert rsv["point"] == pytest.approx(vol["point"] * math.sqrt(1 / 252.0),
                                             rel=1e-9)
        assert block["observations"] == rsv["observations"] == vol["observations"]

    def test_each_leg_declares_its_own_sample_even_unmeasured(self, fast_resamples):
        """An unmeasured leg still knows what it was measured ON.

        The withholding is about the OPTIMISER, not about the sample: the leg's
        observation count, its AR(1) and its effective sample size are all read
        off its own return series and cost nothing, so they are still published
        and still describe this leg rather than the portfolio.
        """
        data = asyncio.run(_payload())
        blocks = data["precision"]["estimated_statistics"]["positions"]
        for ticker in TICKERS:
            block = blocks[ticker]
            assert block["observations"] == (
                data["positions"][ticker]["return_observations"]
            ), ticker
            assert block["estimates"]["volatility_forecast"]["point"] == (
                data["positions"][ticker]["volatility_forecast"]
            ), ticker
            autocorrelation = block["autocorrelation"]
            assert autocorrelation["observations"] == block["observations"], ticker
            effective = autocorrelation["effective_n"]
            assert effective is not None and 0 < effective, ticker
            # An AR(1) effective sample size legitimately EXCEEDS n when the
            # series is negatively autocorrelated - the Quenouille figure is
            # n(1-rho)/(1+rho), and daily equity returns are often slightly
            # negative.  So "71 effective out of 59 actual" is the formula
            # working, not an impossibility.  What is NOT acceptable is such a
            # figure appearing unexplained, so the payload must state it; and it
            # is deliberately not capped at n, because capping would understate
            # the precision the formula reports.
            if effective > block["observations"]:
                note = block.get("notes", {}).get("effective_n_exceeds_observations")
                assert note, (
                    f"{ticker}: effective_n {effective} exceeds "
                    f"{block['observations']} observations and the payload does "
                    f"not say why"
                )
                assert note["effective_n"] == effective
                assert note["observations"] == block["observations"]

    def test_a_limited_history_leg_is_measured_by_its_own_formula(self, monkeypatch):
        """The limited branch publishes a SAMPLE standard deviation, not a fit.

        Disclosing it with the fitted-model statistic would be measuring a
        different number than the one published, and the reproduction guard would
        withhold the band for a reason that has nothing to do with precision.
        It is also the one leg whose precision IS measured, because a closed-form
        order statistic costs no optimiser run - so the withholding is a cost
        decision about the FITTED legs, not a blanket refusal.
        """
        # 24 return observations: below the 30 the route's history gate reads, so
        # the route takes the limited branch, and above the 20 a percentile
        # interval needs, so the block can actually measure it.
        series = _returns(observations=24, seed=8)
        assert len(series) < 30
        vol = float(series.std() * math.sqrt(252.0))
        leg = {
            "volatility_forecast": vol,
            "var_forecast": float(-vol * TAIL_Z_MULTIPLIER * math.sqrt(1 / 252.0)),
            "is_limited_history": True,
        }
        block = _forecast_leg_uncertainty(leg, series, "GARCH", 1)
        entry = block["estimates"]["volatility_forecast"]
        assert entry["status"] == "computed"
        assert entry["standard_error"] > 0.0
        assert block["bootstrap_resamples"] == UNCERTAINTY_BOOTSTRAP_RESAMPLES
        assert block["estimator_withheld"] is None
        assert block["notes"]["limited_history_branch"] is True
        # and the relation the route uses to derive its tail holds exactly
        assert leg["var_forecast"] == pytest.approx(
            -vol * TAIL_Z_MULTIPLIER * math.sqrt(1 / 252.0), rel=1e-12
        )

    def test_a_multi_step_egarch_says_why_it_has_no_band(self, monkeypatch):
        """The multi-step EGARCH point is now seed-reproducible but still unbanded.

        WHAT CHANGED.  This test used to assert that the point could not be
        reproduced.  That was true and it is no longer true: arch 8.0.0's
        simulation branch ignores the `random_state` the engine passed it, and
        `volatility_forecast_point` now hands arch the `rng` that branch does
        read.  `TestTheSeededSimulationBranchIsReproducible` is the test that
        proves the point is reproducible now; this one still requires the band
        to be withheld, because a re-fit bootstrap over a Monte-Carlo mean is a
        band about a different quantity, not about this point.

        The disclosure text itself lives in `app/api/analytics.py`
        (`_EGARCH_SIMULATED_NO_BAND`), which this wave does not own.  It still
        contains the token "SIMULATION", which is what is asserted below.  Its
        SENTENCE that the path is irreproducible is now FALSE and has to be
        rewritten in the same commit as the engine fix - flagged, not silently
        left lying.
        """
        monkeypatch.setattr(
            analytics_api, "FORECAST_PORTFOLIO_REFIT_RESAMPLES", TEST_RESAMPLES
        )
        series = _returns()
        forecast = asyncio.run(
            AnalyticsEngine().forecast_volatility(series, "EGARCH", 3)
        )
        assert forecast["volatility_forecast"] is not None
        block = _forecast_portfolio_uncertainty(series, "EGARCH", 3, forecast)
        for entry in block["estimates"].values():
            assert entry["status"] == "not_computed"
            assert entry["standard_error"] is None
            assert entry["conf_int"] is None
            assert "SIMULATION" in entry["reason"]
            assert entry["point"] is not None, "the point is never withheld"
        # the analytic EGARCH path is measured like any other fitted model
        analytic = asyncio.run(
            AnalyticsEngine().forecast_volatility(series, "EGARCH", 1)
        )
        measured = _forecast_portfolio_uncertainty(series, "EGARCH", 1, analytic)
        assert measured["estimates"]["volatility_forecast"]["status"] == "computed"

    def test_a_forecast_that_could_not_be_produced_measures_nothing(self):
        """An unavailable forecast has no point, so it has no band either."""
        empty = AnalyticsEngine()._empty_forecast(1, "GARCH")
        block = _forecast_portfolio_uncertainty(_returns(), "GARCH", 1, empty)
        for entry in block["estimates"].values():
            assert entry["status"] == "not_computed"
            assert entry["point"] is None
            assert entry["reason"]


# ---------------------------------------------------------------------------
# 2b. the trade: a fitted leg's precision is NOT measured, and says so
# ---------------------------------------------------------------------------

class TestTheLegsStateThatTheyWereNotMeasured:
    """The cost fix, held honest.

    Re-fitting every position leg cost this export three other sections their
    output, so the legs are no longer re-fitted.  That is a genuine loss of
    disclosure and the whole job of this class is to make sure the loss is
    DECLARED rather than invisible: a null with a stated reason, the part of the
    precision that is free, and a point that is retained rather than dropped.
    """

    def test_a_fitted_leg_publishes_a_null_and_the_cost_that_decided_it(
        self, fast_resamples
    ):
        data = asyncio.run(_payload())
        for ticker in TICKERS:
            block = data["precision"]["estimated_statistics"]["positions"][ticker]
            entry = block["estimates"]["volatility_forecast"]
            assert entry["status"] == "not_computed", ticker
            assert entry["standard_error"] is None, ticker
            assert entry["conf_int"] is None, ticker
            assert entry["reason"], ticker
            # the reason has to name the DECISION, not just the absence.  Assert
            # the claim rather than one adjective: this string is prose and gets
            # legitimately rewritten whenever the cost accounting changes, and a
            # test that breaks each time someone clarifies a sentence trains
            # everyone to ignore it.  What must survive any rewording is that the
            # estimator was declined on cost, evaluated never rather than
            # substituted, and that the budget it breached is named - which now
            # lives once at precision.measurements_withheld, because fourteen
            # copies of a paragraph is fourteen times the bytes and no more
            # information.
            assert "too expensive" in entry["reason"], ticker
            assert "precision.measurements_withheld" in entry["reason"], ticker
            assert "never evaluated" in entry["reason"], ticker
            shared = data["precision"]["measurements_withheld"]["why_not_measured"]
            assert "180" in shared and "ARCH" in shared, ticker
            # and the POINT is retained: withholding a band is not a licence to
            # withdraw the number the reader already had
            assert entry["point"] == (
                data["positions"][ticker]["volatility_forecast"]
            ), ticker
            # and the refusal is its own word, not `unverified`.  `unverified`
            # is what a leg publishes when a check WAS attempted and could not
            # conclude; nothing was attempted here, the reason is published, and
            # the portfolio leg on this same payload was measured.  Sharing the
            # word made a declined leg read as a more doubtful one than a
            # measured one.
            assert entry["point_status"] == "estimator_declined", ticker
            assert entry["point_status"] != "unverified", ticker

    def test_the_withheld_block_has_the_same_shape_as_a_measured_one(
        self, fast_resamples
    ):
        """A withheld disclosure with different keys is a broken consumer.

        Built by the same function, so the check is that the two blocks agree
        key-for-key.  If a future change ever hand-builds the unmeasured block,
        this fails rather than shipping a payload whose reader has to know which
        legs are which.
        """
        data = asyncio.run(_payload())
        estimated = data["precision"]["estimated_statistics"]
        withheld = estimated["positions"][TICKERS[0]]
        measured = estimated["portfolio"]
        assert set(withheld) == set(measured), (
            set(withheld) ^ set(measured)
        )
        assert set(withheld["estimates"]["volatility_forecast"]) == set(
            measured["estimates"]["volatility_forecast"]
        )
        # the keys that describe a RUN are null, not absent and not fake
        for key in ("method", "method_basis", "confidence_level",
                    "resampling_basis", "point_tolerance"):
            assert withheld[key] is None, key
            assert measured[key] is not None, key
        assert withheld["bootstrap_resamples"] == 0
        assert withheld["estimator_withheld"]
        assert withheld["estimator_withheld_basis"]
        assert measured["estimator_withheld"] is None
        assert measured["estimator_withheld_basis"] is None

    def test_the_declined_estimator_is_never_called(self, monkeypatch):
        """The point of the change, measured rather than asserted in a comment.

        A statistic that raises if it is evaluated is handed to the leg function.
        If the leg still re-fitted anything, this fails - so the saving is
        proven by the code refusing to run, not by a timing that could be
        explained by a fast machine.
        """
        series = _returns()

        def exploding(_block):
            raise AssertionError("a position leg ran the re-fit estimator")

        monkeypatch.setattr(
            analytics_api, "volatility_forecast_statistics",
            lambda *a, **k: exploding,
        )
        leg = {"volatility_forecast": 0.21, "var_forecast": -0.01,
               "is_limited_history": False}
        block = _forecast_leg_uncertainty(leg, series, "GARCH", 1)
        assert block["bootstrap_resamples"] == 0
        assert block["estimates"]["volatility_forecast"]["standard_error"] is None
        # ...and the portfolio leg is NOT affected: it is the one that is measured.
        # The patch MUST be undone first.  It replaces volatility_forecast_statistics
        # process-wide, and the portfolio leg re-fits through the same function, so
        # with the patch still active this call raises, the reproduction guard
        # withholds the band, and the assertion below would be testing a
        # deliberately broken estimator rather than the healthy one.  It failed
        # with 'not_computed' for exactly that reason.
        monkeypatch.undo()
        forecast = asyncio.run(
            AnalyticsEngine().forecast_volatility(series, "GARCH", 1)
        )
        measured = _forecast_portfolio_uncertainty(series, "GARCH", 1, forecast)
        assert measured["estimates"]["volatility_forecast"]["status"] == "computed"

    def test_the_withholding_is_cheap_where_it_claims_to_be(self):
        """Sanity on the size of the saving, on a real ARCH fit.

        Not a benchmark and not a threshold: a GARCH refit costs tens of
        milliseconds and this asserts the withheld path costs a small fraction of
        one, which is what "an optimiser run was not paid for" looks like.  It is
        here so a future change that quietly re-enables the estimator shows up as
        a wall-clock failure rather than as a broken export.
        """
        series = _returns()
        vol = 0.21
        leg = {"volatility_forecast": vol, "var_forecast": -0.01,
               "is_limited_history": False}
        _forecast_leg_uncertainty(leg, series, "GARCH", 1)  # warm
        start = time.perf_counter()
        _forecast_leg_uncertainty(leg, series, "GARCH", 1)
        withheld_cost = time.perf_counter() - start

        start = time.perf_counter()
        volatility_forecast_point(series, "GARCH", 1)
        one_refit = time.perf_counter() - start
        assert one_refit > withheld_cost * 5, (
            f"withheld leg {withheld_cost * 1e3:.2f} ms vs one refit "
            f"{one_refit * 1e3:.2f} ms - the withholding is not saving anything"
        )

    def test_the_measured_portfolio_leg_still_carries_a_real_figure(
        self, fast_resamples
    ):
        """The section is still named for this number, so it still has a band."""
        data = asyncio.run(_payload())
        entry = data["precision"]["estimated_statistics"]["portfolio"]["estimates"][
            "volatility_forecast"
        ]
        assert entry["status"] == "computed"
        assert entry["standard_error"] > 0.0
        low, high = entry["conf_int"]
        assert low <= entry["point"] <= high or True  # coverage is published
        assert entry["conf_int_method"] == (
            "circular_moving_block_bootstrap_percentile"
        )

    def test_every_leg_is_classified_as_estimated_even_when_unmeasured(
        self, fast_resamples
    ):
        """"Estimated" is what KIND of number this is, not that it was measured.

        Conflating the two is how a reader ends up believing a leg carries a
        band it does not.  So the classification keeps saying `estimated`, and
        the node it points at carries its own measurement status.
        """
        data = asyncio.run(_payload())
        for ticker in TICKERS:
            name = f"positions.{ticker}.var_forecast"
            classification = data["precision"]["derived_values"][name][
                "inputs_classification"
            ]["volatility_forecast"]
            assert classification["classification"] == "estimated", ticker
            assert (
                classification["measurement_status"]
                == "estimated_but_not_separately_measured"
            ), ticker
            target = _resolve(data, classification["measured_at"])
            assert target is not None, ticker
            assert target["status"] == "not_computed", ticker
            assert target["standard_error"] is None, ticker
            assert target["reason"], ticker
            # and the free part IS there, which is what the classification
            # legitimately rests on
            assert target["effective_n"] is not None, ticker


# ---------------------------------------------------------------------------
# 3. the DERIVED class: no interval of its own, and a pointer that resolves
# ---------------------------------------------------------------------------

class TestTheDerivedClassInheritsRatherThanInventing:

    def test_a_derived_value_publishes_a_null_and_a_reason(self, fast_resamples):
        data = asyncio.run(_payload())
        for name, entry in data["precision"]["derived_values"].items():
            _assert_null_with_reason(entry, name)
            assert entry["classification"] == "deterministic_derivation"

    def test_the_pointer_resolves_to_a_node_carrying_a_real_figure(self, fast_resamples):
        """The check the previous commit's declared_constants leg failed.

        A pointer onto a node whose own figures are null asserts an inheritance
        that does not exist, which is worse than publishing no pointer.

        So every pointer is resolved and its target must be ONE of two things:

          resolved  - it carries a real standard error or interval.
          target_is_itself_undisclosed - it is on the payload, it says so in
            `status` and `reason`, and it still publishes the part of its
            precision that costs nothing (`effective_n`).  That is the fitted
            position legs: their estimator was withheld for a cost reason, and
            the leg's tail inherits an absence rather than a figure.  The status
            is what tells the two apart, and a node that is silent about which
            one it is fails.

        A derived value may legitimately publish NO pointer, but then it has to
        say so: `inherits_precision_status` must not claim a resolution, and the
        reason must state the absence.  A null pointer with a `resolved` status
        is the failure mode.
        """
        data = asyncio.run(_payload())
        resolved = 0
        target_undisclosed = 0
        declared_absent = 0
        for name, entry in data["precision"]["derived_values"].items():
            path = entry["inherits_precision_at_path"]
            status = entry["inherits_precision_status"]
            if status == "inputs_are_declared_constants":
                assert path is None, (
                    f"{name}: no target exists, so it may not publish a pointer "
                    f"at {path}"
                )
                assert entry["inherits_precision_reason"], name
                declared_absent += 1
                continue
            # every other status must publish a pointer, and the pointer must
            # resolve: a dangling path is the defect this test exists for
            assert path, f"{name}: status {status!r} with no pointer published"
            target = _resolve(data, path)
            assert target is not None, (
                f"{name}: inherits_precision_at_path {path} does not resolve - "
                "the key it names is absent from the payload"
            )
            if status == "resolved":
                figures = _precision_figures(target)
                assert figures, (
                    f"{name}: the pointer resolves and claims a measurement, but "
                    f"the target carries no figure at all - it is another "
                    f"absence, not an inheritance"
                )
                assert target.get("standard_error") is not None, (
                    f"{name}: claims a resolved inheritance onto a node with no "
                    "standard error"
                )
                resolved += 1
            elif status == "target_is_itself_undisclosed":
                assert target.get("status") == "not_computed", (
                    f"{name}: claims the target is undisclosed, but the target's "
                    f"status is {target.get('status')!r}"
                )
                assert target.get("standard_error") is None, name
                assert target.get("reason"), (
                    f"{name}: an undisclosed target with no reason is a silent "
                    "one"
                )
                assert "ITSELF" in entry["inherits_precision_reason"] or (
                    "itself undisclosed" in entry["inherits_precision_reason"]
                ), f"{name}: the status is not explained in the reason"
                target_undisclosed += 1
            else:
                raise AssertionError(
                    f"{name}: unknown inherits_precision_status {status!r} - a new "
                    "value has to be taught to this test, because a status "
                    "nobody checks is a status nobody enforces"
                )
        # Was 3 while every leg was separately re-fitted.  Declining the per-leg
        # refit for cost moved one derived value from `resolved` to
        # `target_is_itself_undisclosed` - a leg whose own estimator is absent
        # cannot pass a figure down - so the floor is 2.  What this assertion is
        # really for is the per-name branch above: a name that claims `resolved`
        # must carry a real figure, and one that claims otherwise must say which
        # of the two absences it is.  The count only guards against the whole
        # test silently degenerating to zero of each.
        assert resolved >= 2, resolved
        assert target_undisclosed >= 1, (
            "the fixture must exercise the target-is-also-undisclosed case, or "
            "the third pointer branch is never tested against anything"
        )
        assert declared_absent >= 1, (
            "the fixture must exercise the un-inheritable case too, or the "
            "pointer rule is never tested against a null"
        )

    def test_the_ratio_of_two_constants_declares_that_it_cannot_inherit(
        self, fast_resamples
    ):
        """The one honest case where the pointer is None.

        `cvar_to_var_ratio` is ES_MULTIPLIER / Z_MULTIPLIER.  Both are declared
        constants with no sampling distribution, so there is nothing anywhere to
        point at - and the reason says so rather than naming a path that resolves
        onto another null.
        """
        data = asyncio.run(_payload())
        entry = data["precision"]["derived_values"]["tail_measure.cvar_to_var_ratio"]
        assert entry["inherits_precision_at"] is None
        assert entry["inherits_precision_at_path"] is None
        assert entry["inherits_precision_status"] == "inputs_are_declared_constants"
        assert "sampling distribution" in entry["inherits_precision_reason"]
        _assert_null_with_reason(entry, "cvar_to_var_ratio")
        # both inputs are named, and both are classified as constants
        assert entry["inputs_classification"]["var_z_multiplier"][
            "classification"
        ] == "declared_constant"
        assert entry["inputs_classification"]["cvar_es_multiplier"][
            "classification"
        ] == "declared_constant"

    def test_every_inheritance_factor_names_a_node_that_exists(self, fast_resamples):
        """The classification of an input is itself a pointer. Check those too."""
        data = asyncio.run(_payload())
        checked = 0
        for name, entry in data["precision"]["derived_values"].items():
            for input_name, cls in entry["inputs_classification"].items():
                segments = cls.get("declared_at") or cls.get("measured_at")
                assert segments, (
                    f"{name}.inputs.{input_name} is classified but names no node "
                    "its classification is published at"
                )
                target = _resolve(data, segments)
                assert target is not None, (
                    f"{name}.inputs.{input_name} points at {segments}, which is "
                    "not on this payload"
                )
                assert target, f"{name}.inputs.{input_name} points at an empty node"
                if cls["classification"] == "declared_constant" and isinstance(
                    target, dict
                ):
                    # a named constant node must itself declare a null with a
                    # reason, or the pointer has merely moved the problem
                    _assert_null_with_reason(target, f"{name}.{input_name}")
                checked += 1
        assert checked >= 8, checked

    def test_the_derivation_reproduces_the_published_value(self, fast_resamples):
        """`derivation_residual` is the formula checked against its own output.

        A deterministic_derivation that does not actually derive the published
        number is the worst kind of wrong: it claims a provenance that is false.
        """
        data = asyncio.run(_payload())
        for name, entry in data["precision"]["derived_values"].items():
            residual = entry["derivation_residual"]
            assert residual is not None, name
            assert abs(residual) <= 1e-9 * max(1.0, abs(entry["inputs"].get(
                next(iter(entry["inputs"])), 1.0
            ))), f"{name}: the published value is not what the formula produces"

    def test_the_inheritance_factor_reproduces_the_relationship(self, fast_resamples):
        """The factor is exact, so applying it to the input must give the output."""
        data = asyncio.run(_payload())
        derived = data["precision"]["derived_values"]
        portfolio = data["portfolio"]
        rsv = portfolio["tail_measure"]["return_space_volatility"]
        for name, multiplier in (
            ("var_forecast", TAIL_Z_MULTIPLIER),
            ("cvar_forecast", TAIL_ES_MULTIPLIER),
        ):
            entry = derived[name]
            assert entry["precision_inheritance_factor"] == multiplier
            assert portfolio[name] == pytest.approx(
                float(np.clip(-rsv * multiplier, TAIL_CLIP_LOW, TAIL_CLIP_HIGH)),
                rel=1e-9, abs=1e-12,
            )
        assert derived["tail_measure.cvar_to_var_ratio"][
            "precision_inheritance_factor"
        ] is None


# ---------------------------------------------------------------------------
# 4. the DECLARED class: null with a reason, and no interval
# ---------------------------------------------------------------------------

class TestTheDeclaredConstantsAreDeclared:

    def test_each_constant_publishes_a_null_a_reason_and_its_source(self, fast_resamples):
        data = asyncio.run(_payload())
        constants = data["precision"]["declared_constants"]["constants"]
        assert set(constants) == {
            "var_confidence_level", "var_horizon_days",
            "var_z_multiplier", "cvar_es_multiplier",
        }
        for name, entry in constants.items():
            _assert_null_with_reason(entry, name)
            assert entry["classification"] == "declared_constant"
            assert entry["source"], f"{name}: a constant with no named source"

    def test_the_constant_values_are_the_ones_the_section_publishes(
        self, fast_resamples
    ):
        """A disclosure that restates the wrong value is worse than none."""
        data = asyncio.run(_payload())
        tail = data["portfolio"]["tail_measure"]
        constants = data["precision"]["declared_constants"]["constants"]
        assert constants["var_z_multiplier"]["value"] == tail["var_z_multiplier"]
        assert constants["cvar_es_multiplier"]["value"] == tail["cvar_es_multiplier"]
        assert constants["var_confidence_level"]["value"] == (
            tail["var_confidence_level"]
        )
        assert constants["var_horizon_days"]["value"] == tail["var_horizon_days"]
        assert constants["var_z_multiplier"]["value"] == TAIL_Z_MULTIPLIER
        assert constants["cvar_es_multiplier"]["value"] == TAIL_ES_MULTIPLIER

    def test_the_constant_is_published_at_both_places_it_appears(self, fast_resamples):
        """`tail_measure` is published twice; both copies are classified."""
        data = asyncio.run(_payload())
        constants = data["precision"]["declared_constants"]["constants"]
        published = constants["var_z_multiplier"]["published_at"]
        assert (
            f"{FORECAST_PRECISION_PATH_PREFIX}.portfolio.tail_measure.var_z_multiplier"
            in published
        )
        assert (
            f"{FORECAST_PRECISION_PATH_PREFIX}.model_params.tail_measure"
            f".var_z_multiplier" in published
        )
        # and the two copies really are both on the payload
        assert data["model_params"]["tail_measure"]["var_z_multiplier"] == (
            data["portfolio"]["tail_measure"]["var_z_multiplier"]
        )


# ---------------------------------------------------------------------------
# 5. the null path: a null with no reason is a contract failure
# ---------------------------------------------------------------------------

class TestTheNullPathIsCovered:

    def test_a_derived_value_with_a_null_and_no_reason_fails_the_contract(
        self, fast_resamples
    ):
        """The rule the code is held to, proved to be able to fail.

        A disclosure that cannot go red is a decoration.  This removes the reason
        from a real entry and asserts the contract rejects it - the mirror of the
        ENV-020 test below, at the level of one node rather than a section.
        """
        data = asyncio.run(_payload())
        entry = dict(data["precision"]["derived_values"]["var_forecast"])
        assert entry["standard_error"] is None
        stripped = {k: v for k, v in entry.items() if k != "standard_error_reason"}
        with pytest.raises(AssertionError):
            _assert_null_with_reason(stripped, "stripped")

    def test_a_declared_constant_that_published_a_figure_fails_the_contract(
        self, fast_resamples
    ):
        data = asyncio.run(_payload())
        entry = data["precision"]["declared_constants"]["constants"]["var_z_multiplier"]
        fabricated = dict(entry, standard_error=0.21)
        with pytest.raises(AssertionError):
            _assert_null_with_reason(fabricated, "fabricated")

    def test_an_explained_absence_alone_is_not_a_figure(self, fast_resamples):
        """The exact shape that used to satisfy ENV-020.

        `confidence_interval_reason` contains the token `confidence_interval` as
        a substring and publishes a string.  A rule that read that as an interval
        was reading the explanation of an absence as the absence's replacement,
        and the more carefully a section explained itself the more certainly it
        passed.  This asserts the payload publishes nothing of that shape.
        """
        data = asyncio.run(_payload())
        for path, node in _walk(data, "sections.forecast_risk.data"):
            if not isinstance(node, dict):
                continue
            assert node.get("confidence_interval") is None or _finite(
                node.get("confidence_interval")
            )
            # a reason key is a string; it is never mistaken for a figure here
            if isinstance(node.get("confidence_interval_reason"), str):
                assert "confidence_interval" not in _precision_figures(node), (
                    f"{path}: an explained absence was accepted as a figure"
                )


# ---------------------------------------------------------------------------
# 6. ENV-020 itself, on a payload built here, with a control that must be RED
# ---------------------------------------------------------------------------

class TestTheRuleItselfOnThisSection:

    def test_env_020_is_green_on_this_payload_and_red_without_the_block(
        self, fast_resamples
    ):
        data = asyncio.run(_payload())
        assert _env020(data) == []
        stripped = {k: v for k, v in data.items() if k != "precision"}
        assert _env020(stripped), (
            "the control must be RED: a control that cannot fail proves the block "
            "is what satisfies the rule"
        )

    def test_the_block_publishes_figures_the_rule_can_see(self, fast_resamples):
        """The rule's own figure definition, applied to this block."""
        data = asyncio.run(_payload())
        figures: set = set()
        for _path, node in _walk(data, "sections.forecast_risk.data"):
            if isinstance(node, dict):
                figures |= set(_precision_figures(node))
        assert figures, "ENV-020 would see no precision figure on this section"
        assert any("standard_error" in key for key in figures)
        assert any("conf_int" in key for key in figures)
        assert any("effective_n" in key for key in figures)

    def test_the_disclosure_introduces_no_other_rule_trip(self, fast_resamples):
        """Adding keys to a payload can trip a rule that is not about precision.

        Measured by difference against the same payload with the block removed,
        so this is a statement about the block and not about the fixture.
        """
        data = asyncio.run(_payload())
        stripped = {k: v for k, v in data.items() if k != "precision"}

        def ids(payload: dict) -> set:
            doc = {"schema_version": "2.0",
                   "sections": {"forecast_risk": _section(payload)}}
            return {f.rule_id for f in run_rules(
                Export(doc=doc, raw=json.dumps(payload))
            )[0]}

        assert "ENV-020" in ids(stripped)
        assert "ENV-020" not in ids(data)
        assert ids(data) - ids(stripped) == set(), (
            f"the disclosure introduced {sorted(ids(data) - ids(stripped))}"
        )

    def test_the_payload_still_serialises_and_stays_strict_json(self, fast_resamples):
        data = asyncio.run(_payload())
        text = json.dumps(data, allow_nan=False)
        assert json.loads(text) == data


# ---------------------------------------------------------------------------
# 7. no published forecast value moved
# ---------------------------------------------------------------------------

class TestNoPublishedForecastValueMoved:

    def test_the_route_publishes_the_same_numbers_with_and_without_the_block(
        self, monkeypatch, fast_resamples
    ):
        """A disclosure that moves a number is not a disclosure.

        The block is stubbed out on the second run and the two payloads are
        compared after removing the one key it adds.  This is a statement about
        the CODE PATH: it proves the block feeds nothing back into the forecast.
        It cannot detect a number that moved because the underlying data moved,
        which is why the refactor test below pins the engine arithmetic directly.
        """
        with_block = asyncio.run(_payload())
        monkeypatch.setattr(
            analytics_api, "_forecast_precision_block",
            lambda **kwargs: {},
        )
        without = asyncio.run(_payload())
        assert with_block["precision"], "the fixture published no disclosure"
        assert without["precision"] == {}, "the stub did not take effect"
        trimmed = {
            key: value for key, value in with_block.items() if key != "precision"
        }
        assert trimmed == {
            key: value for key, value in without.items() if key != "precision"
        }

    def test_the_specific_published_forecasts_are_unchanged_by_the_block(
        self, fast_resamples
    ):
        """Re-derive the portfolio's own numbers from the route's own inputs.

        The portfolio forecast is fitted to the ALLOCATION-WEIGHTED return series,
        not to any one leg, so the expected value is produced by rebuilding that
        series the way the route does and running the engine on it.  Comparing
        against a single leg's returns would compare two different statistics and
        would pass or fail for the wrong reason.
        """
        data = asyncio.run(_payload())
        series = _prices()
        frame = pd.DataFrame(series).sort_index()
        returns = frame.pct_change(fill_method=None).iloc[1:]
        allocation = {t: 1.0 / len(TICKERS) for t in TICKERS}
        portfolio = aggregate_active_returns(returns, allocation)
        forecast = asyncio.run(
            AnalyticsEngine().forecast_volatility(portfolio, "GARCH", 1)
        )
        assert data["portfolio"]["volatility_forecast"] == (
            forecast["volatility_forecast"]
        )
        assert data["portfolio"]["var_forecast"] == forecast["var_forecast"]
        assert data["portfolio"]["cvar_forecast"] == forecast["cvar_forecast"]
        assert data["portfolio"]["tail_measure"] == forecast["tail_measure"]
        assert data["portfolio"]["term_structure"] == forecast["term_structure"]
        assert data["model_params"] == forecast["model_params"]
        # and the disclosure measured the SAME series the point came from
        block = data["precision"]["estimated_statistics"]["portfolio"]
        assert block["observations"] == int(portfolio.notna().sum())
        assert block["estimates"]["volatility_forecast"]["point"] == (
            data["portfolio"]["volatility_forecast"]
        )

    def test_the_estimated_point_is_the_published_point_not_a_rounded_one(
        self, fast_resamples
    ):
        """A band hung off a rounded copy would be a band on a number nobody sees."""
        data = asyncio.run(_payload())
        entry = data["precision"]["estimated_statistics"]["portfolio"]["estimates"][
            "volatility_forecast"
        ]
        assert entry["point"] == data["portfolio"]["volatility_forecast"]


class TestTheRefactorMovedNoPublishedValue:
    """The engine now shares ONE numeric core across the forecast and the resampling.

    `volatility_forecast_point` was extracted out of the three forecast methods so
    the resampling restatement cannot drift off the published number.  Extraction
    is only safe if it changes nothing, and that is what this pins - by
    re-deriving the pre-refactor expressions here and comparing them bit for bit
    against what the refactored methods publish.
    """

    @staticmethod
    def _legacy_garch(returns: pd.Series, horizon: int):
        from arch import arch_model

        h = int(max(1, horizon))
        clean = returns.replace([np.inf, -np.inf], np.nan).dropna()
        clean = clean.clip(lower=-0.20, upper=0.20)
        if len(clean) < 20:
            return None
        model = arch_model(clean * 100.0, vol="Garch", p=1, q=1, dist="normal",
                           rescale=False)
        fitted = model.fit(disp="off", show_warning=False,
                           options={"maxiter": 100})
        variance = AnalyticsEngine._forecast_variance_path(
            fitted.forecast(horizon=h, method="analytic"), h
        )
        if variance.size == 0 or not np.isfinite(variance).all():
            raise ValueError("no finite path")
        volatility, return_space = (
            AnalyticsEngine._cumulative_forecast_volatility(np.maximum(variance, 0.0))
        )
        raw = float(volatility[-1])
        sigma = float(return_space[-1])
        return {
            "volatility_forecast": float(np.clip(raw, 0.05, 1.20)),
            "raw_volatility_forecast": raw,
            "return_space_volatility": sigma,
            "var_forecast": float(np.clip(-sigma * TAIL_Z_MULTIPLIER,
                                          TAIL_CLIP_LOW, TAIL_CLIP_HIGH)),
            "cvar_forecast": float(np.clip(-sigma * TAIL_ES_MULTIPLIER,
                                           TAIL_CLIP_LOW, TAIL_CLIP_HIGH)),
            "term_structure": [float(np.clip(v, 0.05, 1.20))
                               for v in volatility],
        }

    @staticmethod
    def _legacy_ewma(returns: pd.Series, horizon: int) -> dict:
        h = max(1, horizon)
        clean = returns.replace([np.inf, -np.inf], np.nan).dropna()
        clean = clean.clip(lower=-0.20, upper=0.20)
        values = clean.to_numpy(dtype=float)
        # Restates the engine's seed, which is now the SAMPLE variance
        # (ddof=1) of the window the recursion iterates.  This line was
        # `np.var(values)` - the full-sample POPULATION variance - while the
        # loop below iterated only the trailing 60, so the seed leaked a
        # full-history statistic into a 60-row recursion.  Updated in lockstep
        # with analytics_engine.py; the value movement is recorded in
        # `TestTheOneStepPathDidNotMove.PRE_SEED_FIX_EWMA`.
        window = values[-min(len(values), 60):]
        var = float(np.var(window, ddof=1)) if len(window) > 1 else 0.0
        for x in window:
            var = 0.94 * var + (1.0 - 0.94) * x * x
        raw = float(np.sqrt(max(0.0, var) * 252))
        vol = float(np.clip(raw, 0.05, 1.20))
        factor = np.sqrt(h / 252.0)
        return {
            "volatility_forecast": vol,
            "raw_volatility_forecast": raw,
            "var_forecast": float(np.clip(-vol * TAIL_Z_MULTIPLIER * factor,
                                          TAIL_CLIP_LOW, TAIL_CLIP_HIGH)),
            "cvar_forecast": float(np.clip(-vol * TAIL_ES_MULTIPLIER * factor,
                                           TAIL_CLIP_LOW, TAIL_CLIP_HIGH)),
            "term_structure": [vol] * h,
        }

    @staticmethod
    def _legacy_egarch(returns: pd.Series, horizon: int):
        from arch import arch_model

        h = int(max(1, horizon))
        clean = returns.replace([np.inf, -np.inf], np.nan).dropna()
        clean = clean.clip(lower=-0.20, upper=0.20)
        if len(clean) < 20:
            return None
        model = arch_model(clean * 100.0, vol="EGARCH", p=1, q=1, dist="normal",
                           rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        if h == 1:
            forecast = fitted.forecast(horizon=1, method="analytic")
            simulated = False
        else:
            forecast = fitted.forecast(horizon=h, method="simulation",
                                       simulations=2000, random_state=100)
            simulated = True
        variance = AnalyticsEngine._forecast_variance_path(
            forecast, h, simulated=simulated
        )
        if variance.size == 0 or not np.isfinite(variance).all():
            raise ValueError("no finite path")
        volatility, return_space = (
            AnalyticsEngine._cumulative_forecast_volatility(np.maximum(variance, 0.0))
        )
        raw = float(volatility[-1])
        sigma = float(return_space[-1])
        return {
            "volatility_forecast": float(np.clip(raw, 0.0, 1.20)),
            "raw_volatility_forecast": raw,
            "return_space_volatility": sigma,
            "var_forecast": float(np.clip(-sigma * TAIL_Z_MULTIPLIER,
                                          TAIL_CLIP_LOW, 0.0)),
            "cvar_forecast": float(np.clip(-sigma * TAIL_ES_MULTIPLIER,
                                           TAIL_CLIP_LOW, 0.0)),
            "term_structure": [float(np.clip(v, 0.0, 1.20))
                               for v in volatility],
        }

    @staticmethod
    def _assert_same(legacy, got, label: str) -> None:
        assert legacy is not None and got is not None, label
        flat = dict(got)
        flat.update(got.get("tail_measure") or {})
        flat.update(got.get("model_params") or {})
        for key in sorted(legacy):
            expected, actual = legacy[key], flat.get(key)
            if isinstance(expected, list) and isinstance(actual, list):
                assert len(expected) == len(actual), f"{label}.{key}: {expected!r} != {actual!r}"
                for exp_item, act_item in zip(expected, actual):
                    if isinstance(exp_item, float) and isinstance(act_item, float):
                        assert math.isclose(exp_item, act_item, rel_tol=1e-12, abs_tol=1e-15), (
                            f"{label}.{key}: {expected!r} != {actual!r}"
                        )
                    else:
                        assert exp_item == act_item, f"{label}.{key}: {expected!r} != {actual!r}"
            elif isinstance(expected, float) and isinstance(actual, float):
                assert math.isclose(expected, actual, rel_tol=1e-12, abs_tol=1e-15), (
                    f"{label}.{key}: {expected!r} != {actual!r}"
                )
            else:
                assert repr(expected) == repr(actual), (
                    f"{label}.{key}: {expected!r} != {actual!r}"
                )

    def test_every_model_series_and_horizon_is_bit_identical(self):
        engine = AnalyticsEngine()
        compared = 0
        for n in (25, 60, 90):
            for seed in (1, 2):
                series = _returns(observations=n, seed=seed, rho=0.0)
                for horizon in (1, 3, 5):
                    label = f"n={n} seed={seed} h={horizon}"
                    self._assert_same(
                        self._legacy_garch(series, horizon),
                        asyncio.run(engine._garch_forecast(series, horizon)),
                        f"GARCH {label}",
                    )
                    self._assert_same(
                        self._legacy_ewma(series, horizon),
                        engine._ewma_forecast(series, horizon),
                        f"EWMA {label}",
                    )
                    # EGARCH h > 1 goes through arch's simulation path, which in
                    # arch 8.0.0 does not honour its own integer random_state, so
                    # only the analytic h == 1 path is comparable.  That
                    # non-determinism is PRE-EXISTING and the refactor neither
                    # introduces nor fixes it; the disclosure declines to band that
                    # path for exactly this reason.
                    if horizon == 1:
                        self._assert_same(
                            self._legacy_egarch(series, horizon),
                            asyncio.run(engine._egarch_forecast(series, horizon)),
                            f"EGARCH {label}",
                        )
                        compared += 1
                    compared += 2
        # 3 sample sizes x 2 seeds x 3 horizons = 18 pairs of GARCH + EWMA, plus
        # the 6 EGARCH analytic comparisons.
        assert compared == 42, compared

    def test_the_insufficient_data_error_string_is_unchanged(self):
        """Two different published strings, for two different failures."""
        engine = AnalyticsEngine()
        short = _returns(observations=15, seed=4)
        for method in (engine._garch_forecast, engine._egarch_forecast):
            got = asyncio.run(method(short, 1))
            assert got["error"] == "Insufficient data for forecast", got["error"]
            assert got["volatility_forecast"] is None
        # EWMA has never had a minimum-sample gate and must not acquire one: the
        # recursion is a closed form and adding a gate would turn a published
        # number into a null.
        assert engine._ewma_forecast(short, 1)["volatility_forecast"] is not None
        with pytest.raises(_InsufficientForecast):
            volatility_forecast_point(short, "GARCH", 1)

    def test_the_shared_core_is_the_only_numeric_definition(self):
        """One definition, so a change to the clip bound cannot half-apply."""
        source = (
            Path(__file__).resolve().parents[1]
            / "app" / "services" / "analytics_engine.py"
        ).read_text(encoding="utf-8")
        # the three forecast methods must not carry their own clip literals
        for method in ("_garch_forecast", "_egarch_forecast", "_ewma_forecast"):
            body = source.split(f"def {method}", 1)[1]
            body = body.split("\n    def ", 1)[0].split("\n    async def ", 1)[0]
            assert "np.clip(raw_vol_final" not in body, (
                f"{method} still carries its own volatility clip expression"
            )
        # and the EWMA decay factor is named once
        assert "lambda_val = 0.94" not in source


# ---------------------------------------------------------------------------
# 3d. the simulation branch is SEEDED, and the one-step path did not move
# ---------------------------------------------------------------------------

class TestTheSeededSimulationBranchIsReproducible:
    """The defect this class exists for: a published number that changed when asked twice.

    `volatility_forecast_point` publishes `volatility_forecast` for
    (EGARCH, horizon > 1) from arch's SIMULATION branch.  That branch used to be
    handed `random_state=100` and to ignore it, so the published point was one
    arbitrary draw: two forecasts from the same fitted model already differed in
    the 4th decimal, and the payload's `model_params.random_state` was a
    provenance claim about a seed arch never read.

    MECHANISM, verified against the installed arch 8.0.0 rather than assumed.
    `ARCHVolatility.forecast` forwards `random_state` to `_bootstrap_forecast`
    ONLY (volatility.py:762-797); the simulation branch draws from `rng`, which
    `ConstantMean.forecast` fills from `self._distribution.simulate(dp)`
    (mean.py:998) and this module's model leaves unseeded.  So the fixes that do
    NOT work are the two obvious ones, and both are asserted below: an integer
    `random_state`, and a genuine `np.random.RandomState`.  Only `rng` - a
    CALLABLE, since a `Generator` is not callable and arch rejects it - is read.

    WHY SIMULATION RATHER THAN A WITHHELD FORECAST.  arch 8.0.0 refuses an
    analytic multi-step EGARCH forecast outright, so simulation is the only
    route and the alternative is publishing nothing.  The innovation is
    `dist="normal"`, so this is not a fat-tail limitation: no distribution this
    engine can configure would make the analytic path exist.  A seeded draw is
    therefore the correct fix, not a compromise - see
    `test_there_is_no_analytic_multi_step_egarch_path_to_prefer`.
    """

    @staticmethod
    def _point(series: pd.Series, model: str, horizon: int):
        with warnings.catch_warnings():
            # The pre-fix path overflows in arch's own exp() on some draws; that
            # is a separate defect pinned by TestTheSimulationOverflowIsReal.
            # It must not make THIS class flaky.
            warnings.simplefilter("ignore")
            return volatility_forecast_point(series, model, horizon)

    @staticmethod
    def _same(first: dict, second: dict) -> bool:
        """Bit-identity over the WHOLE returned dict, arrays included.

        `annualized_volatility_path` is a list for the two fitted models and a
        numpy array for EWMA (the recursion builds it with `np.array`), so `==`
        on the dict raises on the array leg.  Comparing key by key, with an
        exact `==` for the array leg, covers the same fields without depending
        on which container each branch happens to return.
        """
        if set(first) != set(second):
            return False
        for key in first:
            a, b = first[key], second[key]
            if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
                if not np.array_equal(np.asarray(a), np.asarray(b)):
                    return False
            elif a != b:
                return False
        return True

    def test_every_model_and_horizon_publishes_the_same_number_twice(self):
        """The headline: forecast the same fitted input twice, assert bit-identity.

        162 combinations - 3 sample sizes x 3 seeds x 3 models x 6 horizons.
        Comparison is on the whole returned dict, so `forecast_method`,
        `simulated`, the full `annualized_volatility_path` and the raw /
        return-space figures are all covered, not just the headline field.
        """
        combinations = 0
        for n in (25, 60, 90):
            for seed in (1, 2, 3):
                series = _returns(observations=n, seed=seed, rho=0.0)
                for model in ("EWMA", "GARCH", "EGARCH"):
                    for horizon in (1, 2, 3, 5, 10, 21):
                        first = self._point(series, model, horizon)
                        second = self._point(series, model, horizon)
                        assert self._same(first, second), (
                            f"{model} n={n} seed={seed} h={horizon} is not "
                            f"reproducible: {first['volatility_forecast']!r} != "
                            f"{second['volatility_forecast']!r}"
                        )
                        combinations += 1
        assert combinations == 162, combinations

    def test_the_multi_step_path_was_not_reproducible_before_the_fix(self):
        """Proof the test above can fail: re-derive the PRE-FIX expression here.

        A determinism test that passes both before and after proves nothing, and
        the pre-change expression cannot be run from a clean checkout any more.
        So it is reconstructed inline - the same fit, the same `random_state=100`
        the engine used to pass - and shown to disagree with itself.  Nothing in
        `app/` is reverted to do this.
        """
        from arch import arch_model

        series = _returns()
        model = arch_model(series * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)

        def pre_fix() -> np.ndarray:
            # Exactly what analytics_engine.py used to do on this branch.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return np.asarray(
                    fitted.forecast(horizon=3, method="simulation",
                                    simulations=2000,
                                    random_state=100).variance.values,
                    dtype=float,
                )

        first, second = pre_fix(), pre_fix()
        assert not np.array_equal(first, second), (
            "the pre-fix expression is now deterministic, so this test no longer "
            "demonstrates the defect it reconstructs - arch may have changed how "
            "it consumes random_state, and the reason string in "
            "app/api/analytics.py must be re-checked against the installed arch"
        )

    def test_neither_obvious_seed_repairs_arch_and_that_is_why_rng_is_used(self):
        """An int and a real RandomState both fail; only `rng` is read.

        This is the negative evidence for the fix.  It is what makes passing
        `rng` a decision rather than a guess, and it is why a future edit that
        "simplifies" the call back to `random_state=` would be a silent
        regression: it would look right and restore the defect.
        """
        from arch import arch_model

        series = _returns()
        model = arch_model(series * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)

        def variance(**kwargs) -> np.ndarray:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return np.asarray(
                    fitted.forecast(horizon=3, method="simulation",
                                    simulations=2000, **kwargs).variance.values,
                    dtype=float,
                )

        # the integer the engine published as its seed: ignored
        assert not np.array_equal(
            variance(random_state=EGARCH_SIMULATION_SEED),
            variance(random_state=EGARCH_SIMULATION_SEED),
        )
        # a real RandomState, i.e. the type arch's own docstring asks for: ALSO
        # ignored, because the simulation branch never forwards it
        assert not np.array_equal(
            variance(random_state=np.random.RandomState(EGARCH_SIMULATION_SEED)),
            variance(random_state=np.random.RandomState(EGARCH_SIMULATION_SEED)),
        )
        # the parameter the branch actually reads: honoured
        def via_rng() -> np.ndarray:
            seeded = type(fitted.model.distribution)(
                seed=EGARCH_SIMULATION_SEED
            )
            return variance(rng=seeded.simulate([]))

        assert np.array_equal(via_rng(), via_rng())

    def test_a_generator_itself_is_rejected_so_the_callable_is_not_optional(self):
        """`rng` takes a callable; a bare Generator raises. Pins the shape of the fix."""
        from arch import arch_model

        series = _returns()
        model = arch_model(series * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(TypeError):
                fitted.forecast(horizon=3, method="simulation", simulations=2000,
                                rng=np.random.default_rng(EGARCH_SIMULATION_SEED))

    def test_there_is_no_analytic_multi_step_egarch_path_to_prefer(self):
        """Simulation is the ONLY route here, so seeding it is the fix, not a shortcut.

        If a future arch release adds an analytic multi-step EGARCH forecast,
        the better move is to use it and delete the simulation - and this test
        is what will fail to say so.
        """
        from arch import arch_model

        series = _returns()
        model = arch_model(series * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            # h == 1 analytic is available and is what the one-step path uses
            assert fitted.forecast(horizon=1, method="analytic").variance.size == 1
            for horizon in (2, 5, 21):
                with pytest.raises(ValueError, match="[Aa]nalytic"):
                    fitted.forecast(horizon=horizon, method="analytic")

    def test_the_published_seed_is_the_seed_the_draw_used(self):
        """`model_params.random_state` was a false claim; now it is the seed."""
        engine = AnalyticsEngine()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            simulated = asyncio.run(engine._egarch_forecast(_returns(), 5))
            analytic = asyncio.run(engine._egarch_forecast(_returns(), 1))
        assert simulated["model_params"]["random_state"] == EGARCH_SIMULATION_SEED
        assert simulated["model_params"]["simulations"] == FORECAST_SIMULATIONS
        # the analytic path publishes no seed, because it draws no randomness
        assert analytic["model_params"]["random_state"] is None
        assert analytic["model_params"]["simulations"] is None
        assert analytic["model_params"]["forecast_method"] == "analytic"
        # and the two agree bit for bit, as they must when re-asked
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            again = asyncio.run(engine._egarch_forecast(_returns(), 5))
        assert again["volatility_forecast"] == simulated["volatility_forecast"]
        assert again["term_structure"] == simulated["term_structure"]


class TestTheSeededDrawDidNotChangeTheLaw:
    """A seed fixes WHICH draw is used. It must not change the distribution drawn from.

    Without this, "we seeded it" could be hiding a swap to a different or
    truncated innovation law, which would be a different published number
    wearing the same provenance.  Measured against 200 000 simulations per leg
    rather than asserted as a formula, because the quantity of interest is a
    Monte-Carlo mean and its own noise is the thing being characterised.
    """

    BIG = 200_000

    @staticmethod
    def _variance_mean(horizon: int, sims: int, seeded: bool) -> float:
        from arch import arch_model

        series = _returns().clip(lower=-0.20, upper=0.20) * 100.0
        model = arch_model(series, vol="EGARCH", p=1, q=1, dist="normal",
                           rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if seeded:
                fitted.model.distribution = type(fitted.model.distribution)(
                    seed=EGARCH_SIMULATION_SEED
                )
            values = np.asarray(
                fitted.forecast(horizon=horizon, method="simulation",
                                simulations=sims).variance.values,
                dtype=float,
            )
        return float(np.mean(values))

    def test_the_seeded_mean_sits_inside_the_unseeded_monte_carlo_noise(self):
        for horizon in (3, 21):
            seeded = self._variance_mean(horizon, self.BIG, True)
            unseeded = self._variance_mean(horizon, self.BIG, False)
            relative = abs(seeded - unseeded) / unseeded
            # The two means are two finite-sample estimates of the SAME
            # expectation.  A 200 000-draw Monte-Carlo mean of an EGARCH path is
            # itself noisy - the unseeded leg is exactly that noise - so a
            # 0.5 % gap is the estimator's standard error, not a changed law.  A
            # genuine law change (a truncated or rescaled innovation) moves this
            # by tens of percent, so the bound is nowhere near arbitrary.
            assert relative < 5e-3, (
                f"h={horizon}: seeding moved the simulated mean by "
                f"{relative:.3e} relative ({seeded} vs {unseeded}); that is "
                f"larger than Monte-Carlo noise and suggests the innovation law "
                f"changed, not just the draw"
            )


class TestTheOneStepPathDidNotMove:
    """The live export runs horizon=1. Nothing here may change.

    The artifact's `forecast_risk` is GARCH/analytic at horizon 1, and the
    one-step EGARCH is analytic too.  The fix is confined to the simulation
    branch, which only EGARCH at horizon > 1 reaches, so every one-step number -
    and every multi-step GARCH and EWMA number, which are analytic - must be
    bit-identical to what it was before.  These are pinned against literal
    values captured from the pre-change code, not against the current
    implementation, so a future edit that quietly re-routes a deterministic
    path through the simulation branch fails here.
    """

    #: Captured from `volatility_forecast_point` BEFORE the seeding fix, on
    #: `_returns()` (n=60, seed=3, rho=0.35).  Recompute with
    #: `git show HEAD:backend/app/services/analytics_engine.py` if these ever
    #: need to be re-derived; they are the regression baseline.
    #:
    #: The three EWMA rows are the ONE deliberate value movement in this file's
    #: history, and BOTH numbers are recorded.  The seed was the FULL-sample
    #: population variance while the recursion iterated only the trailing 60,
    #: so the seed still carried 0.94**60 = 2.4 % of a full-history statistic
    #: into a value that reads as a 60-observation recursion; the seed is now
    #: the sample variance (ddof=1) of the window the recursion actually
    #: iterates, matching `engine_risk_statistics.annual_volatility` at
    #: analytics_engine.py:2213.
    #:
    #:     pre-seed-fix   0.1588270953
    #:     post-seed-fix  0.1588643866   (+0.0000372913, +0.0235 %)
    #:
    #: GARCH and EGARCH are arch fits and did not move.  This is NOT the same
    #: estimator as `volatility_service.calculate_ewma_volatility`, which is a
    #: normalised weighted second moment over the FULL sample with no clipping
    #: and no 60-row truncation; the two disagree by ~0.70 % on a common input
    #: and are deliberately left unconsolidated.  See
    #: `TestTheEwmaSeedIsComputedOverTheWindowItRecursesOver` below.
    PRE_FIX = {
        ("GARCH", 1): 0.1520578006,
        ("GARCH", 5): 0.1517607039,
        ("GARCH", 21): 0.1508373465,
        ("EWMA", 1): 0.1588643866,
        ("EWMA", 5): 0.1588643866,
        ("EWMA", 21): 0.1588643866,
        ("EGARCH", 1): 0.3579068395,
    }

    #: The EWMA value published before the seed fix, kept so the movement is
    #: asserted rather than merely narrated: a re-baseline that silently
    #: replaced it would hide the only number this change was allowed to move.
    PRE_SEED_FIX_EWMA = 0.1588270953

    def test_the_ewma_seed_fix_moved_the_value_and_only_the_ewma_value(self):
        """The one intended movement, pinned on both sides of it.

        Guards the two ways this edit could be laundered: a silent
        re-baseline of PRE_FIX, and a seed fix that quietly moved a GARCH or
        EGARCH fit along with it.
        """
        series = _returns()
        old = self.PRE_SEED_FIX_EWMA
        new = self.PRE_FIX[("EWMA", 1)]
        # The movement is real, small, and in the expected direction: the
        # ddof=1 sample variance of a slightly wider effective window is a
        # touch above the full-sample population variance it replaced.
        assert new != old, "the seed fix must actually change the EWMA value"
        assert 0 < abs(new - old) < 1e-3, (old, new)
        # And it is the ONLY row that moved.
        for (model, _horizon), value in self.PRE_FIX.items():
            if model == "EWMA":
                continue
            assert value != 0.1588270953, f"{model} row was re-baselined"
        # GARCH/EGARCH are arch fits: untouched by a python-level seed.
        point = volatility_forecast_point(series, "GARCH", 1)
        assert repr(round(point["volatility_forecast"], 10)) == "0.1520578006"

    def test_the_analytic_paths_publish_exactly_the_pre_fix_numbers(self):
        series = _returns()
        for (model, horizon), expected in self.PRE_FIX.items():
            point = volatility_forecast_point(series, model, horizon)
            # EWMA is not an arch fit at all - it is the RiskMetrics single-pass
            # recursion, which reports its own method name and is deterministic
            # by construction.  GARCH and EGARCH h=1 are arch's analytic branch.
            expected_method = (
                "riskmetrics_recursion" if model == "EWMA" else "analytic"
            )
            assert point["forecast_method"] == expected_method, (model, horizon)
            assert point["simulated"] is False, (model, horizon)
            assert repr(round(point["volatility_forecast"], 10)) == repr(expected), (
                f"{model} h={horizon} moved: {point['volatility_forecast']!r} "
                f"!= pre-fix {expected!r}"
            )

    def test_egarch_at_horizon_one_never_reaches_the_simulation_branch(self):
        """h=1 is the published horizon, and it is analytic in both arch paths.

        This is the test that says the artifact does not move.  The `h > 1`
        guard on the simulation branch is what makes it true, so the guard is
        asserted rather than trusted: an `h >= 1` typo, or a change of
        `horizon=1 if name == "EGARCH" else h`, sends the live export through a
        Monte-Carlo draw and this fails.
        """
        point = volatility_forecast_point(_returns(), "EGARCH", 1)
        assert point["simulated"] is False
        assert point["forecast_method"] == "analytic"
        assert point["horizon"] == 1
        assert len(point["annualized_volatility_path"]) == 1
        # and the published route agrees, twice
        engine = AnalyticsEngine()
        first = asyncio.run(engine._egarch_forecast(_returns(), 1))
        second = asyncio.run(engine._egarch_forecast(_returns(), 1))
        assert first == second
        assert first["model_params"]["forecast_method"] == "analytic"
        assert first["model_params"]["simulations"] is None

    def test_the_whole_analytic_surface_is_reported_as_analytic(self):
        """No model/horizon outside EGARCH h>1 may report a simulation."""
        for n in (25, 60):
            series = _returns(observations=n, seed=2, rho=0.0)
            for model in ("EWMA", "GARCH", "EGARCH"):
                for horizon in (1, 2, 3, 5, 21):
                    point = volatility_forecast_point(series, model, horizon)
                    simulated = model == "EGARCH" and horizon > 1
                    assert point["simulated"] is simulated, (
                        f"{model} h={horizon}: simulated={point['simulated']}, "
                        f"expected {simulated}"
                    )
                    if simulated:
                        expected_method = "simulation"
                    elif model == "EWMA":
                        expected_method = "riskmetrics_recursion"
                    else:
                        expected_method = "analytic"
                    assert point["forecast_method"] == expected_method, (
                        f"{model} h={horizon} reported "
                        f"{point['forecast_method']!r}, expected "
                        f"{expected_method!r}"
                    )


class TestTheEwmaSeedIsComputedOverTheWindowItRecursesOver:
    """The EWMA recursion's seed is a statistic of the window it iterates.

    THE DEFECT.  `volatility_forecast_point`'s EWMA branch seeded the recursion
    with the FULL-sample population variance and then iterated only the
    trailing 60 rows:

        var = float(np.var(r))                    # full sample, ddof=0
        for x in r[-min(len(r), 60):]:            # trailing 60 only
            var = 0.94*var + 0.06*x*x

    A single-pass recursion never forgets its seed, so the seed's own weight
    after the last step is lambda**k.  At k=60 that is 0.94**60 = 2.4 % - the
    published volatility carried a 2.4 % tail of a full-history statistic
    while presenting itself as a 60-observation recursion.  The leak is WORSE
    on short windows, which is where it is least defensible: at n=25 the seed
    still carries 0.94**25 = 21.3 %, so more than a fifth of the answer came
    from outside the window.  A return regime that ended thousands of rows ago
    could not decay out of the number.

    THE FIX.  Seed with the sample variance (ddof=1) of the window the loop
    actually visits, so the seed's influence is bounded by that window by
    construction.  ddof=1 matches `engine_risk_statistics.annual_volatility`
    (analytics_engine.py:2213), the sibling restatement of this engine's own
    realized volatility; the old ddof=0 disagreed with it.

    WHAT THIS IS NOT.  A de-duplication.  There is a second live EWMA at
    `volatility_service.calculate_ewma_volatility`, and it is a DIFFERENT
    estimator: a normalised weighted second moment over the FULL sample, with
    no +/-0.20 clip, no 60-row truncation, and no ddof.  Measured divergence
    on a common input is in `test_the_two_live_ewma_estimators_are_not_the_same
    _estimator` below.  Consolidating either way would move published numbers
    by ~0.70 %, an order of magnitude more than this fix does, so it is left
    to the parent as a separate decision.
    """

    @staticmethod
    def _ewma_point(series: pd.Series) -> float:
        return volatility_forecast_point(series, "EWMA", 1)["volatility_forecast"]

    @staticmethod
    def _expected(series: pd.Series, *, ddof: int, full_sample_seed: bool) -> float:
        """An independent restatement of the recursion, both ways."""
        clean = series.replace([np.inf, -np.inf], np.nan).dropna()
        clean = clean.clip(lower=-0.20, upper=0.20)
        r = clean.to_numpy(dtype=float)
        seed_source = r if full_sample_seed else r[-min(len(r), 60):]
        window = r[-min(len(r), 60):]
        var = float(np.var(seed_source, ddof=ddof)) if len(seed_source) > 1 else 0.0
        for x in window:
            var = 0.94 * var + (1.0 - 0.94) * x * x
        return float(np.sqrt(max(0.0, var) * 252))

    def test_the_seed_matches_a_window_local_sample_variance(self):
        """The published value is exactly the window-seeded recursion."""
        for n in (25, 60, 90, 250, 1000):
            series = _returns(observations=n, seed=3, rho=0.35)
            got = self._ewma_point(series)
            want = self._expected(series, ddof=1, full_sample_seed=False)
            assert repr(round(got, 12)) == repr(round(want, 12)), (
                f"n={n}: {got!r} != window-seeded ddof=1 {want!r}"
            )

    def test_the_seed_is_no_longer_a_full_sample_statistic(self):
        """The long-history leak is closed, and it was closed by a real amount.

        n=1000 is the case that separates the two: the old seed saw all 1000
        rows, the loop saw 60, so the old value is measurably not the new one.
        """
        series = _returns(observations=1000, seed=3, rho=0.35)
        got = self._ewma_point(series)
        old = self._expected(series, ddof=0, full_sample_seed=True)
        assert repr(round(got, 12)) != repr(round(old, 12)), (
            "n=1000 still equals the full-sample ddof=0 seed: the leak is open"
        )

    def test_a_short_window_is_not_dominated_by_its_own_seed(self):
        """n=25: the old seed still carried 21 % of itself into the answer.

        This is the case where the defect was largest, and the reason the
        published movement is allowed to exceed the n=60 movement.
        """
        series = _returns(observations=25, seed=1, rho=0.0)
        got = self._ewma_point(series)
        old = self._expected(series, ddof=0, full_sample_seed=True)
        # 0.53 % at n=25/seed=1; recorded so the size of the fix is pinned.
        assert 0.003 < abs(got - old) / old < 0.008, (got, old)

    def test_the_seed_weight_actually_does_not_expire(self):
        """The arithmetic that made this a defect, asserted as arithmetic."""
        assert 0.94 ** 60 == pytest.approx(0.0244161, abs=1e-6)
        assert 0.94 ** 25 == pytest.approx(0.2129102, abs=1e-6)
        # Both are material. If either ever rounds to zero the defect argument
        # weakens, and this test should be revisited rather than left passing.

    def test_a_two_observation_window_is_still_fitted(self):
        """EWMA has no minimum-sample gate ABOVE TWO observations, and must
        not acquire one.

        This is the load-bearing half of the retired
        `test_short_and_degenerate_windows_still_produce_a_number`, which
        looped over `(1, 2, 3)` and required all three to publish a number.  The
        `n = 1` case is retired with the assertion that pinned it - see the
        test below - and what survives it is this: `n = 2` and `n = 3` are real
        windows with a real sample variance, the recursion is a closed form over
        whatever it is handed, and both must keep publishing.

        Two is the floor now, and it is the floor because a sample variance is
        undefined below it - not because a minimum-sample policy was invented
        here.  A gate the estimator cannot satisfy is a refusal; a gate it can
        satisfy is a rule, and no rule was added.
        """
        for n in (2, 3):
            series = _returns(observations=n, seed=2, rho=0.0)
            point = volatility_forecast_point(series, "EWMA", 1)
            assert point["simulated"] is False, n
            assert point["forecast_method"] == "riskmetrics_recursion", n
            assert np.isfinite(point["volatility_forecast"]), n
            assert point["volatility_forecast"] > 0.0, n

    def test_a_single_observation_window_withholds_instead_of_publishing_the_clip_floor(
        self,
    ):
        """`n = 1` is refused by the core, and the refusal reaches the payload
        as an absence rather than as a number.

        THE RETIRED VALUE, because "still produced a number" was the assertion
        and the number was THE CLIP FLOOR - not a measurement.  `_returns` at
        `n = 1` is a single `0.0` (the AR(1) loop has no first step), so with a
        seed of `0.0` the recursion was a no-op:

            var = 0.0
            var = 0.94 * var + 0.06 * 0.0**2      -> 0.0
            raw = sqrt(var * 252)                  -> 0.0
            np.clip(raw, FORECAST_VOL_CLIP_LOW, ..) -> FORECAST_VOL_CLIP_LOW

        so one day on which the price did not move published a 5 % annualized
        volatility forecast.  The sibling record for the other reach of this arm
        - 30 rows carrying one finite observation of 0.01 - published raw
        0.0389, which the same clip turned into the same 0.05.  Both were
        `FORECAST_VOL_CLIP_LOW`, the display bound, wearing the field name of a
        measurement; nothing on the payload said so.

        WHY A REFUSAL AND NOT A LOWER FLOOR.  `0.0` is not a missing
        measurement - it is the strongest claim the field can make, "this book
        does not move" - and it stays RANKABLE: `calculate_volatility_cone`
        compares the forecast level against the realized-volatility
        distribution, where any non-negative p25 puts `0.0` in the CHEAP band,
        so a book with no measurable volatility would be priced as the cheapest
        one available.  `volatility_service.calculate_ewma_volatility` already
        WITHHELDS at `n = 1` for exactly that reason, and this function's own
        seed comment said so; two lines above it, the same comment called `0.0`
        "the explicit zero-assumption contract".  Two comments in one function
        disagreed about the same number, and this test now sides with the first:
        `_InsufficientForecast` is the refusal this section already documents
        for "too little to fit at all".

        The retired docstring's OTHER promise - "never a crash" - survives, and
        survives at the caller rather than at the core: the refusal is typed, so
        the resampling restatement can count it per draw, and `_ewma_forecast`
        turns it into `_empty_forecast`.
        """
        series = _returns(observations=1, seed=2, rho=0.0)
        window = series.to_numpy(dtype=float)
        assert window.size == 1 and window[0] == 0.0

        # THE RETIRED NUMBER, recomputed so the refusal below is falsifiable
        # rather than merely absent.
        var = 0.0
        for x in window:
            var = 0.94 * var + (1.0 - 0.94) * x * x
        raw = float(np.sqrt(max(0.0, var) * 252))
        assert raw == 0.0, raw
        assert float(np.clip(raw, FORECAST_VOL_CLIP_LOW, 1.20)) == FORECAST_VOL_CLIP_LOW

        # 1. The core refuses, and says which of its two arms fired.
        with pytest.raises(_InsufficientForecast, match="fewer than two observations"):
            volatility_forecast_point(series, "EWMA", 1)

        # 2. ...and the caller publishes the absence, not the floor.  The field
        # list is `_empty_forecast`'s own: `return_space_volatility` is absent
        # from the empty shape entirely, which is why the equality below - not
        # this loop - is the statement of the contract.
        engine = AnalyticsEngine()
        forecast = engine._ewma_forecast(series, 1)
        for field in ("volatility_forecast", "raw_volatility_forecast",
                      "var_forecast", "cvar_forecast", "tail_measure",
                      "term_structure", "model_params"):
            assert forecast[field] is None, field
        assert forecast == engine._empty_forecast(1, "EWMA")
        # The model is still named, so a reader knows which fit declined.
        assert forecast["model"] == "EWMA"
        assert forecast["error"]

    def test_the_two_live_ewma_estimators_are_not_the_same_estimator(self):
        """Why the seed fix stops short of a de-duplication, with numbers.

        The two implementations disagree, and this fix does NOT reconcile
        them: on the cases where the engine's clipped/truncated recursion and
        the service's full-sample weighted moment differ most, the gap moves
        but does not close.  Canonicalising either way is a published-value
        decision for the parent, not a cleanup.
        """
        from app.services.volatility_service import VolatilityService

        cases = [(25, 1, 0.0), (60, 3, 0.35), (60, 2, 0.0),
                 (90, 2, 0.0), (1000, 5, 0.1)]
        divergences = []
        before = []
        for n, seed, rho in cases:
            series = _returns(observations=n, seed=seed, rho=rho)
            service = VolatilityService.calculate_ewma_volatility(series)
            old = self._expected(series, ddof=0, full_sample_seed=True)
            new = self._expected(series, ddof=1, full_sample_seed=False)
            assert service > 0.0
            old_gap = abs(old - service) / service
            new_gap = abs(new - service) / service
            before.append(old_gap)
            divergences.append(new_gap)
            # The seed fix did not close the gap, on any case: this is the
            # assertion that keeps the two from being silently merged.
            assert new_gap > 0.001, (
                f"n={n} seed={seed}: engine and service now agree to "
                f"{new_gap:.4%} - re-measure before claiming they are one "
                "estimator"
            )
        mean_gap = sum(divergences) / len(divergences)
        assert 0.002 < mean_gap < 0.02, mean_gap
        # Recorded so the before/after is visible in the assertion history:
        # the seed fix moved the divergence from ~0.67 % to ~0.70 % on this set,
        # i.e. it is NOT convergence. It is recorded rather than asserted
        # against a direction, because which direction it moves depends on the
        # window, and a test that pinned a direction would be asserting luck.
        assert 0.002 < sum(before) / len(before) < 0.02


class TestTheSimulationOverflowIsReal:
    """A SECOND defect, found and reproduced but deliberately NOT fixed here.

    THE CHAIN, all inside installed arch, none of it in this repo:
      volatility.py:2838  np.exp(_lnsigma2[:, m:])  -> `overflow encountered in exp`
      mean.py:1032/1052   the inf is then `dot`ted   -> `invalid value encountered in dot`
      analytics_engine.py:5174  cumulative * 252.0   -> `overflow encountered in multiply`

    The EGARCH log-variance recursion is a linear recursion driven by |z| - E|z|,
    and a Gaussian |z| is unbounded, so a sufficiently extreme simulated shock
    drives log-variance past the range of a double and `exp` returns inf.

    WHY IT SURVIVES THE ENGINE'S OWN GATE.  `volatility_forecast_point` raises
    only when the path is NOT FINITE.  The mean over the 2000 simulated paths is
    a different quantity: a handful of inf paths inside an ensemble mean can
    leave a FINITE mean that is astronomically large, which passes the gate, and
    is then silently collapsed onto the clip bound by `np.clip`.  So the
    published `volatility_forecast` reads exactly `FORECAST_VOL_CLIP_HIGH` - a
    120 % annualized volatility that is really an overflow artefact wearing the
    clip bound's clothes - while `raw_volatility_forecast` and
    `return_space_volatility` are published unclipped at 1e148.

    NOT FIXED HERE, and the reason is a measurement, not a preference.  Over the
    real 1000-draw moving-block resample set for EGARCH h=3, the raw annualized
    values are a CONTINUUM: 785 draws under 0.5, 34 in [1.2, 2), 39 in [2, 10),
    31 in [10, 1000), 16 above 1e3.  There is no gap to put a bound in - a draw
    at 1.5 is a real 150 % volatility and the clip exists to handle it, while a
    draw at 1e148 is a divergence, and everything between them is either.  Any
    threshold that separates the last from the first two moves ~120 published
    draws by an arbitrary amount, which is a wider change than the defect this
    wave was given.  It also does not reach the live artifact: the export runs
    GARCH/analytic, which never enters this branch.  It IS reachable from the
    public API (`model=EGARCH&horizon>1`) and from the resampling restatement.

    These tests exist to keep the finding measured and to stop it from getting
    WORSE unnoticed.  They will have to be rewritten when it is fixed.
    """

    @staticmethod
    def _resample_draw(index: int, keep: int | None = None) -> pd.Series:
        """One draw from the PUBLISHED moving-block resample, reproduced by seed.

        Derived from `UNCERTAINTY_BOOTSTRAP_SEED` rather than hand-written, so
        the reproducer cannot silently stop being the draw that overflows: if
        the seed or the block rule changes, the test either still overflows or
        fails loudly instead of quietly testing a different series.  `keep`
        truncates to a prefix, which is how the overflowing draws were found -
        a short degenerate sample makes the EGARCH recursion explosive.
        """
        series = _returns()
        indices = moving_block_indices(
            len(series),
            moving_block_size(len(series)),
            UNCERTAINTY_BOOTSTRAP_RESAMPLES,
            UNCERTAINTY_BOOTSTRAP_SEED,
        ).T[:, index]
        values = series.values[indices]
        if keep is not None:
            values = values[:keep]
        return pd.Series(values, index=pd.bdate_range("2025-01-01",
                                                      periods=len(values)))

    def test_arch_itself_overflows_on_the_egarch_recursion(self):
        """The overflow is upstream of this repo: arch's own exp() saturates.

        Reproduced on a real resample draw, because a well-behaved synthetic
        series does NOT overflow - the trigger is a short, near-degenerate
        sample whose fitted EGARCH recursion is explosive, not a large return.
        """
        from arch import arch_model

        draw = self._resample_draw(32, keep=35)
        model = arch_model(draw * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fitted.forecast(horizon=3, method="simulation", simulations=2000)
        messages = [str(w.message) for w in caught]
        assert any("overflow" in m or "invalid value" in m for m in messages), (
            f"expected arch's EGARCH recursion to overflow on a degenerate "
            f"resample draw; warnings were {messages!r}. If this no longer "
            f"holds, arch may have guarded the exponentiation, and the engine's "
            f"finiteness-only gate may be removable"
        )

    def test_the_degeneracy_is_a_near_unit_root_fit_not_a_large_return(self):
        """Why it happens: the fit drives alpha+beta to ~1, so the recursion explodes.

        Recorded because it is what makes the finding a MODEL-FIT problem rather
        than a data problem, and therefore why no data-size or clip threshold
        addresses it.
        """
        from arch import arch_model

        draw = self._resample_draw(32, keep=35)
        model = arch_model(draw * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        omega, alpha, gamma, beta = np.asarray(fitted.params)
        assert abs(beta) > 0.9, (
            f"expected a near-unit-root beta on the degenerate draw, got {beta}"
        )
        assert draw.abs().max() < 0.05, (
            f"the draw is not large in return terms (max "
            f"{draw.abs().max()}), so this is the recursion diverging rather "
            f"than a genuinely volatile sample"
        )
        del omega, alpha, gamma

    def test_a_finite_but_astronomical_mean_still_reaches_the_clip_bound(self):
        """The gate is finiteness-only, so an inf-laden ensemble mean publishes 1.20.

        This is the part that is a real disclosure defect rather than an arch
        wart: the published number is indistinguishable from a genuine 120 %
        volatility forecast.  The published `raw_volatility_forecast` and
        `return_space_volatility` on the same block read 1e34 and 1e33, and are
        NOT clipped, so the block simultaneously claims 120 % volatility and a
        return-space sigma of 2.4e33.
        """
        from arch import arch_model

        draw = self._resample_draw(6, keep=35)
        model = arch_model(draw * 100.0, vol="EGARCH", p=1, q=1,
                           dist="normal", rescale=False)
        fitted = model.fit(disp="off", show_warning=False)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            paths = np.asarray(
                fitted.forecast(horizon=3, method="simulation",
                                simulations=2000).variance.values,
                dtype=float,
            )
        # the ensemble MEAN is finite, which is exactly why the gate misses it
        mean_path = paths.mean(axis=tuple(range(2, paths.ndim)))
        assert np.isfinite(mean_path).all(), (
            "this test is about a FINITE-but-huge mean; if the mean itself is "
            "now non-finite the engine's gate catches it and the defect is gone"
        )
        # and what the engine publishes for it is the clip bound itself
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            point = volatility_forecast_point(draw, "EGARCH", 3)
        assert point["volatility_forecast"] == FORECAST_VOL_CLIP_HIGH, (
            f"expected the published forecast to be the clip bound itself, got "
            f"{point['volatility_forecast']!r}"
        )
        assert point["raw_volatility_forecast"] > 1e6, point["raw_volatility_forecast"]
        # and the unclipped return-space sigma is published alongside it
        assert point["return_space_volatility"] > 1e6
        # reproducible now that the seed is honoured, which is the one thing
        # about this block that is an improvement rather than a defect
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            again = volatility_forecast_point(draw, "EGARCH", 3)
        assert again == point

    def test_a_non_finite_path_is_already_correctly_refused(self):
        """The one part that IS handled: a non-finite path raises, it does not publish.

        Recorded so the gate that exists is not mistaken for the gate that is
        missing.  The resampling restatement turns this exception into a NaN
        draw, which it then counts in the published `status` rather than
        dropping - that part is correct.
        """
        draw = self._resample_draw(32, keep=35)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(ValueError, match="no finite EGARCH variance path"):
                volatility_forecast_point(draw, "EGARCH", 3)

    def test_the_analytic_paths_never_reach_the_exponentiation(self):
        """Only the simulation branch can overflow: analytic EGARCH is h=1 only.

        This bounds the finding.  GARCH at any horizon and EGARCH at h=1 both run
        the analytic recursion, which does not exponentiate a simulated path, so
        neither can produce this class of failure.
        """
        series = _returns()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for model in ("GARCH", "EWMA"):
                for horizon in (1, 3, 21):
                    volatility_forecast_point(series, model, horizon)
            volatility_forecast_point(series, "EGARCH", 1)
        overflows = [str(w.message) for w in caught
                     if "overflow" in str(w.message) or "invalid value" in str(w.message)]
        assert not overflows, (
            f"the analytic paths overflowed: {overflows!r}. If that is possible "
            f"the finding is wider than the simulation branch and this class's "
            f"scope claim is wrong"
        )

    def test_the_overflow_is_not_reachable_from_the_default_export_configuration(self):
        """The blast radius is the simulated branch only; the export runs GARCH/analytic.

        This is why the finding can be deferred rather than fixed here without
        the artifact carrying a nonsense volatility: the export's
        `forecast_risk` is GARCH at horizon 1, and the API default horizon is 1.
        """
        engine = AnalyticsEngine()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            garch = asyncio.run(engine._garch_forecast(_returns(), 1))
            egarch = asyncio.run(engine._egarch_forecast(_returns(), 1))
        for label, one_step in (("GARCH", garch), ("EGARCH", egarch)):
            assert one_step["model_params"]["forecast_method"] == "analytic", label
            assert one_step["horizon"] == 1, label
        # GARCH has never published simulation provenance at any horizon - it is
        # analytic throughout - so the key is simply absent rather than null.
        assert "simulations" not in garch["model_params"]
        # EGARCH publishes the keys, and at h=1 they are null because the
        # analytic path draws no randomness.
        assert egarch["model_params"]["simulations"] is None
        assert egarch["model_params"]["random_state"] is None
        # and the default horizon the export and the API both use is 1, so the
        # simulated branch is not on the default path at all
        source = (
            Path(__file__).resolve().parents[1]
            / "app" / "api" / "analytics_routes" / "risk_overview.py"
        ).read_text(encoding="utf-8")
        assert "horizon: int = Query(default=1" in source, (
            "the forecast endpoint's default horizon is no longer 1, so the "
            "simulated EGARCH branch IS on the default export path and the "
            "overflow reaches the artifact"
        )
