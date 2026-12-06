"""R1: `current_price` is nullable on the TWO equity-research responses, and on
nothing else.

`equity_research_service` stopped substituting `0.0` for an unmeasured price and
now returns `None`. Both routes declare a `response_model`, so `None` into a
non-`Optional` float was a pydantic `ValidationError` - a 500 on
`/company/{symbol}/full-profile` and `/company/{symbol}/custom-ratios`, verified
live before this change.

The wire half of that is guarded by `test_equity_research_null_price_contract.py`,
whose skip-gate computes itself from pydantic and therefore opened on its own
when these declarations landed. What is NOT guarded anywhere is the scope: the
third `current_price` in this file belongs to a different producer with a
different contract, and widening it would weaken a declaration that is correct.

So this file pins the two declarations that had to move, and - more importantly -
pins the one that must NOT have.

All upstream I/O faked. No network.
"""

from __future__ import annotations

import json
from typing import Optional

import pytest
from pydantic import ValidationError

from app.models.schemas import (
    CustomRatiosResponse,
    EquityResearchProfileResponse,
    StockQuoteResponse,
)

# The minimum each model needs; everything else is defaulted.
_PROFILE_MIN = {
    "symbol": "GLITCH",
    "ticker": "GLITCH.NS",
    "name": "Glitch Industries",
    "indices": [],
    "custom_ratios": {"piotroski_score": 7},
}
_RATIOS_MIN = {
    "ticker": "GLITCH.NS",
    "piotroski_score": 7,
    "ratios_history": {},
}


class TestTheTwoDeclarationsThatHadToMove:
    @pytest.mark.parametrize(
        "model,payload",
        [
            (EquityResearchProfileResponse, _PROFILE_MIN),
            (CustomRatiosResponse, _RATIOS_MIN),
        ],
    )
    def test_the_annotation_is_optional(self, model, payload):
        fields = model.model_fields
        assert fields["current_price"].annotation == Optional[float]
        assert fields["current_price"].default is None

    @pytest.mark.parametrize(
        "model,payload",
        [
            (EquityResearchProfileResponse, _PROFILE_MIN),
            (CustomRatiosResponse, _RATIOS_MIN),
        ],
    )
    def test_a_null_price_constructs_instead_of_raising(self, model, payload):
        """The 500, stated as the defect. `ValidationError` here is what the
        route turned into `status_code=500`."""
        built = model(**payload, current_price=None)
        assert built.current_price is None

    @pytest.mark.parametrize(
        "model,payload",
        [
            (EquityResearchProfileResponse, _PROFILE_MIN),
            (CustomRatiosResponse, _RATIOS_MIN),
        ],
    )
    def test_a_null_price_reaches_the_wire_as_null(self, model, payload):
        """Not merely constructible: `None` must serialise, because the failure
        mode was a serialisation-time rejection, not a construction-time one."""
        body = json.loads(model(**payload, current_price=None).model_dump_json())
        assert "current_price" in body
        assert body["current_price"] is None

    @pytest.mark.parametrize(
        "model,payload",
        [
            (EquityResearchProfileResponse, _PROFILE_MIN),
            (CustomRatiosResponse, _RATIOS_MIN),
        ],
    )
    def test_a_measured_price_is_untouched(self, model, payload):
        """Widening to Optional must not change what a real price does."""
        assert model(**payload, current_price=1234.5).current_price == 1234.5

    @pytest.mark.parametrize(
        "model,payload",
        [
            (EquityResearchProfileResponse, _PROFILE_MIN),
            (CustomRatiosResponse, _RATIOS_MIN),
        ],
    )
    def test_the_field_is_no_longer_required(self, model, payload):
        """An older caller that omitted the key entirely cannot break. This is
        why the default is `None` rather than the field being merely
        `Optional[float]` without a default."""
        assert not model.model_fields["current_price"].is_required()
        assert model(**payload).current_price is None


class TestTheDeclarationThatMustNotMove:
    """`StockQuoteResponse.current_price` is a DIFFERENT producer.

    The quote route always has a price, a separate frontend declaration
    (`api.ts:569`) still types it non-optionally, and widening it here would
    weaken a correct declaration to fix an unrelated route. Pinned so a future
    sweep for "make everything Optional" fails here instead of silently.
    """

    def test_the_quote_price_is_still_required_and_non_nullable(self):
        fields = StockQuoteResponse.model_fields
        assert fields["current_price"].annotation is float
        assert fields["current_price"].is_required()

    def test_the_quote_price_still_rejects_a_null(self):
        with pytest.raises(ValidationError):
            StockQuoteResponse(**{**_QUOTE_MIN(), "current_price": None})


def _QUOTE_MIN():  # noqa: N802 - a fixture-shaped helper, kept near its user
    return {"ticker": "AAA.NS", "name": "AAA"}