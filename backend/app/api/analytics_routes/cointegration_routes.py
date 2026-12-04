"""Pairs cointegration scanner analytics sub-router."""

from datetime import timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import COINT_NO_PAIR_UNIVERSE_AS_OF_SEMANTICS
from app.api.analytics import (
    CacheService,
    CointScannerResponse,
    DataService,
    get_cache_service,
    get_data_service,
    get_db_session,
)

router = APIRouter()


@router.get("/coint", response_model=CointScannerResponse)
async def get_cointegration_pairs(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    lookback_days: int = Query(default=756, ge=60, le=2520, description="Historical price lookback"),
    p_value_threshold: float = Query(default=0.05, gt=0, le=1.0, description="Cointegration p-value threshold"),
    max_half_life: Optional[int] = Query(default=60, ge=1, le=1000, description="Max OU half-life filter"),
    include_spread_series: bool = Query(default=False, description="Include historical spread series"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    cache_service: CacheService = Depends(get_cache_service),
) -> CointScannerResponse:
    """
    Pairs cointegration scanner across holdings/watchlists implementing Engle-Granger,
    Johansen rank tests, OLS hedge ratios, Ornstein-Uhlenbeck mean-reversion half-life,
    and spread z-scores.
    """
    from app.services.cointegration_service import (
        DECISION_TEST,
        DIAGNOSTIC_TEST,
        MIN_PAIR_DEPTH_RATIO,
        MULTIPLICITY_CORRECTION,
        SIGNAL_DIAGNOSTIC_UNAVAILABLE,
        SIGNAL_DIRECTIVE_HEADS,
        SIGNAL_NOT_COINTEGRATED,
        SIGNAL_NOTIONAL_CONVENTION,
        SIGNAL_SPURIOUS,
        SIGNAL_STATIONARITY_UNDETERMINED,
        SIGNAL_ZSCORE_THRESHOLD,
        SIGNAL_ZSCORE_THRESHOLD_BASIS,
        STATIONARITY_ALPHA,
        STATIONARITY_GATE_PASSED,
        STATIONARITY_GATE_SPURIOUS,
        STATIONARITY_GATE_UNRESOLVED,
        STATIONARITY_LAG_RULE,
        multiplicity_report,
        stationarity_gate_of,
    )

    class _PairsDisclosure(CointScannerResponse):
        """The scanner response plus the fields this route owes its consumers."""

        model_config = {"extra": "allow"}

        def __getattr__(self, name: str) -> Any:
            if name == "error":
                return None
            return super().__getattr__(name)

    def _publish(
        response: CointScannerResponse,
        *,
        extras: Optional[Mapping[str, Any]] = None,
    ) -> CointScannerResponse:
        error = getattr(response, "error", None)
        if not (isinstance(error, str) and error.strip()):
            error = None
        payload = response.model_dump()
        if error is None:
            payload.pop("error", None)
        published = _PairsDisclosure(**payload, **dict(extras or {}))
        if error is None:
            published.__dict__.pop("error", None)
        return published

    def _quote_unit(ticker: str) -> str:
        return "INR" if ticker.endswith((".NS", ".BO")) else "USD"

    def _depth_warning(
        response: CointScannerResponse,
        depth_by_ticker: Mapping[str, int],
        shallow: List[str],
    ) -> str:
        threshold = getattr(response, "minimum_depth_ratio", None)
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            threshold = MIN_PAIR_DEPTH_RATIO
        pairs = list(getattr(response, "pairs", None) or [])
        limited = getattr(response, "depth_limited_pair_count", None)
        if isinstance(limited, bool) or not isinstance(limited, int):
            limited = sum(
                1 for pair in pairs if getattr(pair, "depth_status", None) == "partial"
            )
        counts = {
            ticker: value
            for ticker, value in (depth_by_ticker or {}).items()
            if not isinstance(value, bool) and isinstance(value, int)
        }
        deepest = max(counts.values()) if counts else None

        def describe(ticker: str) -> str:
            value = counts.get(ticker)
            if value is None or not deepest:
                return f"{ticker} (usable observation count not measured)"
            return (
                f"{ticker} ({value} of {deepest} usable price observations, "
                f"{value / deepest:.0%})"
            )

        if shallow and deepest:
            named = ", ".join(describe(ticker) for ticker in sorted(shallow))
        else:
            named = (
                "no single ticker is individually below the threshold, so the "
                "limited pairs are the ones whose overlapping window is shorter "
                "than the deepest pair's"
            )
        return (
            f"Depth-limited pairs: {limited} of {len(pairs)} delivered pairs ran "
            f"on less than {threshold:.0%} of the deepest pair's overlap "
            f"(minimum_depth_ratio {threshold}). Shallow history: {named}. "
            f"Their Engle-Granger p-values, Johansen ranks and OU half-lives rest "
            f"on that shorter sample, so they are weaker evidence than the "
            f"full-depth pairs and the scan is reported as partial."
        )

    def _signal_head(signal: Any) -> str:
        text = str(signal or "").strip()
        return text.split(" ", 1)[0] if text else ""

    def _withholding_counts(pairs: Iterable[Any]) -> Dict[str, int]:
        counts = {
            SIGNAL_SPURIOUS: 0,
            SIGNAL_STATIONARITY_UNDETERMINED: 0,
            SIGNAL_DIAGNOSTIC_UNAVAILABLE: 0,
        }
        for pair in pairs:
            head = _signal_head(getattr(pair, "signal", None))
            if head in counts:
                counts[head] += 1
        return counts

    def _verdict_counts(pairs: Iterable[Any]) -> Dict[str, int]:
        counts = {
            STATIONARITY_GATE_PASSED: 0,
            STATIONARITY_GATE_SPURIOUS: 0,
            STATIONARITY_GATE_UNRESOLVED: 0,
            _core.GATE_VERDICT_NOT_RECORDED: 0,
        }
        for pair in pairs:
            verdict = stationarity_gate_of(pair)
            counts[verdict if verdict in counts else _core.GATE_VERDICT_NOT_RECORDED] += 1
        return counts

    def _directives(
        response: CointScannerResponse,
        family: Mapping[str, Any],
    ) -> List[Dict[str, Any]]:
        corrected = family.get("corrected_threshold")
        published: List[Dict[str, Any]] = []
        for pair in list(getattr(response, "pairs", None) or []):
            if _signal_head(getattr(pair, "signal", None)) not in SIGNAL_DIRECTIVE_HEADS:
                continue
            published.append(
                {
                    "ticker_a": getattr(pair, "ticker_a", None),
                    "ticker_b": getattr(pair, "ticker_b", None),
                    "direction": _signal_head(getattr(pair, "signal", None)),
                    "engle_granger_pvalue": getattr(pair, "engle_granger_pvalue", None),
                    "decision_test": DECISION_TEST,
                    "diagnostic_test": DIAGNOSTIC_TEST,
                    "johansen_agrees_with_decision": getattr(
                        pair, "johansen_agrees_with_decision", None
                    ),
                    "stationarity_gate": getattr(pair, "stationarity_gate", None),
                    "stationarity_leg_a": getattr(pair, "stationarity_leg_a", None),
                    "stationarity_leg_b": getattr(pair, "stationarity_leg_b", None),
                    "comparisons_made": family.get("comparisons_made"),
                    "correction_applied": MULTIPLICITY_CORRECTION,
                    "corrected_p_value_threshold": corrected,
                    "survives_correction": True,
                    "spread_zscore": getattr(pair, "current_spread_zscore", None),
                    "zscore_threshold": SIGNAL_ZSCORE_THRESHOLD,
                    "hedge_ratio_beta": getattr(pair, "hedge_ratio_beta", None),
                    "notional_convention": (
                        f"1 unit of currency notional in {getattr(pair, 'ticker_a', None)} "
                        f"against {getattr(pair, 'hedge_ratio_beta', None)} units in "
                        f"{getattr(pair, 'ticker_b', None)}"
                    ),
                    "overlap_observations": getattr(pair, "overlap_observations", None),
                    "depth_status": getattr(pair, "depth_status", None),
                    "ou_half_life_days": getattr(pair, "ou_half_life_days", None),
                }
            )
        return published

    def _disclosure(
        response: CointScannerResponse,
        *,
        depth_by_ticker: Optional[Mapping[str, int]] = None,
        shallow: Optional[List[str]] = None,
        depth_status: str = "unavailable",
    ) -> Dict[str, Any]:
        pairs = list(getattr(response, "pairs", None) or [])
        tickers_in_pairs = sorted(
            {
                str(getattr(pair, leg, "") or "").strip().upper()
                for pair in pairs
                for leg in ("ticker_a", "ticker_b")
                if getattr(pair, leg, None)
            }
        )
        units = sorted({_quote_unit(ticker) for ticker in tickers_in_pairs})
        warnings: List[str] = []
        extras: Dict[str, Any] = {}

        if len(units) == 1:
            unit = units[0]
            extras["currency"] = unit
            extras["currency_provenance"] = "derived"
            extras["currency_basis"] = (
                f"last_price_a, last_price_b and the price-space "
                f"intercept_alpha are the raw native quote prices of the "
                f"{len(tickers_in_pairs)} scanned scrips, so {unit} is the unit this fit "
                f"is expressed in; it follows from the scrips' exchange suffix "
                f"and is a property of the calculation's input prices rather "
                f"than a field read off a quote payload. No FX conversion is "
                f"applied."
            )
        elif units:
            extras["currency_provenance"] = "mixed"
            extras["currency_basis"] = (
                f"The delivered pair prices span {' and '.join(units)} and the "
                f"scan applies no FX conversion, so hedge_ratio_beta and "
                f"intercept_alpha are a fit across two monetary units and no "
                f"single currency is declared for this payload."
            )
            warnings.append(
                f"Pair prices from {' and '.join(units)} were fitted together "
                f"without FX conversion, so no single monetary unit is declared "
                f"for this scan."
            )
        else:
            extras["currency_provenance"] = "unavailable"
            extras["currency_basis"] = (
                "No pair row was delivered, so this payload publishes no "
                "monetary value and no unit is declared for it."
            )

        if depth_status == "partial":
            warnings.append(
                _depth_warning(response, depth_by_ticker or {}, list(shallow or []))
            )
        extras["test_agreement"] = _core._pairs_test_agreement(
            list(getattr(response, "pairs", None) or []),
            test_roles=getattr(response, "test_roles", None),
        )
        extras["estimate_uncertainty"] = _core._pairs_estimate_uncertainty(
            list(getattr(response, "pairs", None) or []),
            comparisons=getattr(response, "scanned_pairs_count", None),
            p_value_threshold=p_value_threshold,
        )

        family = multiplicity_report(
            pairs,
            family_alpha=p_value_threshold,
            comparisons_made=getattr(response, "scanned_pairs_count", None),
        )
        gate_open = {
            f"{getattr(pair, 'ticker_a', None)}/{getattr(pair, 'ticker_b', None)}"
            for pair in pairs
            if stationarity_gate_of(pair) == STATIONARITY_GATE_PASSED
        }
        family["actionable_pairs_count"] = len(
            set(family.get("surviving_pairs") or []) & gate_open
        )
        family["actionable_pairs_basis"] = (
            "surviving_pairs intersected with the delivered rows whose recorded "
            "stationarity_gate verdict is both_legs_i1. surviving_pairs is a "
            "multiplicity measurement over the p-value alone, so it can be larger "
            "than this; the difference is exactly the pairs whose cointegration "
            "p-value survived the family correction but whose legs were never "
            "shown to be I(1). The family arithmetic is unchanged."
        )
        extras["multiple_testing"] = family
        extras["signal_policy"] = {
            "zscore_threshold": SIGNAL_ZSCORE_THRESHOLD,
            "zscore_threshold_basis": SIGNAL_ZSCORE_THRESHOLD_BASIS,
            "zscore_threshold_provenance": "fixed_engine_constant_not_calibrated",
            "engle_granger_p_value_threshold": p_value_threshold,
            "p_value_threshold_comparison": "strictly_less_than",
            "engle_granger_role": "published_decision",
            "johansen_role": "diagnostic_only",
            "notional_convention": SIGNAL_NOTIONAL_CONVENTION,
            "gate": MULTIPLICITY_CORRECTION,
            "gate_rule": (
                "A signal names a position only when all of: Engle-Granger "
                "declared the pair cointegrated, the stationarity gate passed on "
                "both legs, the Johansen diagnostic agrees, hedge_ratio_beta is "
                "positive, the p-value survives the "
                f"{MULTIPLICITY_CORRECTION} correction over the whole family, and "
                f"the spread z-score is past +/-{SIGNAL_ZSCORE_THRESHOLD:g}. "
                "Every other state is published under its own non-action head and "
                "carries the reason inline."
            ),
            "stationarity_gate_rule": (
                "both legs must agree I(1): ADF rejects the unit root AND KPSS "
                "fails to reject stationarity, on log price"
            ),
            "stationarity_lag_rule": STATIONARITY_LAG_RULE,
            "stationarity_alpha": STATIONARITY_ALPHA,
            "stationarity_withholding_heads": [
                SIGNAL_SPURIOUS,
                SIGNAL_STATIONARITY_UNDETERMINED,
            ],
            "action_naming_heads": list(SIGNAL_DIRECTIVE_HEADS),
        }
        directives = _directives(response, family)
        extras["directives"] = directives
        extras["directive_count"] = len(directives)
        withheld = [
            pair
            for pair in pairs
            if _signal_head(getattr(pair, "signal", None)) not in SIGNAL_DIRECTIVE_HEADS
        ]
        extras["directive_withheld_count"] = len(withheld)
        contested = sum(
            1
            for pair in pairs
            if _signal_head(getattr(pair, "signal", None)) == "CONTESTED_TESTS_DISAGREE"
        )
        extras["contested_pair_count"] = contested
        withholding = _withholding_counts(pairs)
        extras["spurious_regression_rejected_count"] = withholding[SIGNAL_SPURIOUS]
        extras["stationarity_undetermined_count"] = withholding[
            SIGNAL_STATIONARITY_UNDETERMINED
        ]
        extras["diagnostic_unavailable_count"] = withholding[
            SIGNAL_DIAGNOSTIC_UNAVAILABLE
        ]
        extras["diagnostic_unavailable_count_basis"] = (
            f"Rows whose published signal head is {SIGNAL_DIAGNOSTIC_UNAVAILABLE}: "
            f"pairs Engle-Granger declared cointegrated whose johansen diagnostic "
            f"produced no verdict, because the statistic was not computable. This "
            f"is a count of CANDIDATES WITHHELD FOR A MISSING MEASUREMENT, and it "
            f"is NOT a subset of contested_pair_count and NOT a disagreement: two "
            f"tests that returned opposite verdicts is a claim about the data, while "
            f"this is a claim about the computation - only one of the two tests "
            f"answered. A pair here is withheld on conservative grounds (the gate "
            f"requires agreement and there is nothing to agree with), and no "
            f"direction is published for it. See test_agreement.unavailable_count "
            f"for the same count over every delivered row, which also counts pairs "
            f"Engle-Granger never declared cointegrated."
        )
        extras["spurious_regression_rejected_count_basis"] = (
            f"Rows whose published signal head is {SIGNAL_SPURIOUS}: pairs "
            f"Engle-Granger declared cointegrated that the stationarity gate "
            f"then withheld, because a leg measured stationary. This is a count "
            f"of CANDIDATES SUPPRESSED, and it is NOT the number of rows "
            f"carrying the {STATIONARITY_GATE_SPURIOUS} verdict - a pair that "
            f"Engle-Granger did not declare cointegrated returns "
            f"{SIGNAL_NOT_COINTEGRATED} at the first rung of "
            f"`build_pair_signal`, above the stationarity rungs, so it was "
            f"never a candidate, yet it still carries the verdict because the "
            f"verdict measures the two legs. See "
            f"stationarity_gate_verdict_counts for the row totals."
        )
        extras["stationarity_undetermined_count_basis"] = (
            f"Rows whose published signal head is "
            f"{SIGNAL_STATIONARITY_UNDETERMINED}: pairs Engle-Granger declared "
            f"cointegrated that the stationarity gate then withheld, because a "
            f"leg's I(1) was never established - an absent measurement, not a "
            f"finding. This is a count of CANDIDATES SUPPRESSED, and it is NOT "
            f"the number of rows carrying the {STATIONARITY_GATE_UNRESOLVED} "
            f"verdict: a pair that Engle-Granger did not declare cointegrated "
            f"returns {SIGNAL_NOT_COINTEGRATED} at the first rung of "
            f"`build_pair_signal`, above the stationarity rungs, so it was "
            f"never a candidate, yet it still carries the verdict because the "
            f"verdict measures the two legs. See "
            f"stationarity_gate_verdict_counts for the row totals."
        )
        extras["stationarity_gate_verdict_counts"] = _verdict_counts(pairs)
        extras["stationarity_gate_verdict_counts_basis"] = (
            f"Counts of all delivered rows by the stationarity_gate.verdict on "
            f"the row itself, keyed by the engine's own verdict tokens "
            f"({STATIONARITY_GATE_PASSED}, {STATIONARITY_GATE_SPURIOUS}, "
            f"{STATIONARITY_GATE_UNRESOLVED}, {_core.GATE_VERDICT_NOT_RECORDED}), and "
            f"summing to returned_pairs_count. This is the family "
            f"spurious_regression_rejected_count and "
            f"stationarity_undetermined_count are drawn from, not its sum: each "
            f"of those two counts only the subset of a verdict that "
            f"Engle-Granger had already declared cointegrated, so a universe "
            f"holding one stationary series contributes every pair it forms to "
            f"the totals here and only the pairs that looked tradeable to the "
            f"counts there. A stationary series is a fact about the universe, "
            f"not about a pair."
        )

        declared = family.get("declared_positive_count") or 0
        survivors = family.get("survivor_count") or 0
        comparisons = family.get("comparisons_made") or 0
        survive_text = (
            f"{survivors} survive{'s' if survivors == 1 else ''}"
        )
        pair_text = f"{declared} pair{'' if declared == 1 else 's'}"
        if comparisons and declared and not survivors:
            warnings.append(
                f"Multiple testing: {comparisons} simultaneous cointegration "
                f"tests were run at alpha={p_value_threshold:g}, so "
                f"{p_value_threshold * 100:g}% of them are expected to look "
                f"significant by chance alone "
                f"({p_value_threshold * comparisons:.2f} false positives "
                f"expected). {pair_text} {'was' if declared == 1 else 'were'} "
                f"declared cointegrated and {survive_text} "
                f"{MULTIPLICITY_CORRECTION} at p < "
                f"{family.get('corrected_threshold')}. The declared positives are "
                f"the null expectation, not a discovery, and no spread directive "
                f"is published for them."
            )
        elif comparisons and declared:
            warnings.append(
                f"Multiple testing: {comparisons} simultaneous cointegration "
                f"tests were run at alpha={p_value_threshold:g}, so "
                f"{p_value_threshold * 100:g}% of them are expected to look "
                f"significant by chance alone "
                f"({p_value_threshold * comparisons:.2f} false positives "
                f"expected). {pair_text} {'was' if declared == 1 else 'were'} "
                f"declared cointegrated and {survive_text} "
                f"{MULTIPLICITY_CORRECTION} at p < "
                f"{family.get('corrected_threshold')}; only the survivors may "
                f"carry a spread directive."
            )
        if contested:
            warnings.append(
                f"Contested pairs: {contested} pair{'' if contested == 1 else 's'} "
                f"{'is' if contested == 1 else 'are'} cointegrated under "
                f"engle_granger but not under the johansen diagnostic, so the "
                f"two tests disagree. A contested pair is not a trade and "
                f"publishes no direction; see test_agreement."
            )
        if withholding[SIGNAL_DIAGNOSTIC_UNAVAILABLE]:
            unavailable = withholding[SIGNAL_DIAGNOSTIC_UNAVAILABLE]
            warnings.append(
                f"Diagnostic unavailable: {unavailable} pair"
                f"{'' if unavailable == 1 else 's'} "
                f"{'is' if unavailable == 1 else 'are'} cointegrated under "
                f"engle_granger and the johansen diagnostic produced no verdict "
                f"for {'it' if unavailable == 1 else 'them'}, because the "
                f"statistic was not computable. This is a statement about the "
                f"computation, not about the pair: the two tests did not "
                f"conflict, because only one of them answered. "
                f"{'That pair' if unavailable == 1 else 'Those pairs'} withheld "
                f"no direction and {'is' if unavailable == 1 else 'are'} counted "
                f"in diagnostic_unavailable_count, separately from "
                f"contested_pair_count; see test_agreement."
            )
        if warnings:
            extras["warnings"] = warnings
        return extras

    try:
        if isinstance(tickers, str) and tickers.strip():
            parsed = _core._parse_tickers(tickers, max_items=_core._MAX_COINT_TICKERS)
            ticker_list = [ticker for ticker in (parsed or "").split(",") if ticker]
            explicit_universe = True
        else:
            try:
                ticker_list, _ = await _core.resolve_allocation(None, db)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail="No portfolio positions found") from exc
            if len(ticker_list) > _core._MAX_COINT_TICKERS:
                raise HTTPException(
                    status_code=422,
                    detail=f"At most {_core._MAX_COINT_TICKERS} tickers are allowed",
                )
            explicit_universe = False

        if len(ticker_list) < 2:
            coverage = _core._universe_coverage(ticker_list, [])
            response = CointScannerResponse(
                as_of=_core.datetime.now().strftime("%Y-%m-%d"),
                latest_observation_date=None,
                as_of_semantics=COINT_NO_PAIR_UNIVERSE_AS_OF_SEMANTICS,
                universe_size=len(ticker_list),
                requested_universe_size=len(ticker_list),
                requested_tickers=coverage["requested_tickers"],
                available_tickers=coverage["available_tickers"],
                missing_tickers=coverage["missing_tickers"],
                universe_coverage=coverage,
                scanned_pairs_count=0,
                analyzed_pairs_count=0,
                cointegrated_pairs_count=0,
                returned_pairs_count=0,
                returned_cointegrated_pairs_count=0,
                returned_non_cointegrated_pairs_count=0,
                data_status="unavailable",
                universe_scope=_core.UNIVERSE_SCOPES[1] if explicit_universe else _core.UNIVERSE_SCOPES[0],
                depth_status="unavailable",
                test_roles=_core.TEST_ROLES,
                pairs=[],
            )
            return _publish(response, extras=_disclosure(response))

        end = _core.datetime.now().strftime("%Y-%m-%d")
        start = (_core.datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

        price_data_dict = await _core._fetch_price_series_dict(data_service, ticker_list, start, end)

        if len(price_data_dict) < 2:
            coverage = _core._universe_coverage(ticker_list, price_data_dict.keys())
            response = CointScannerResponse(
                as_of=end,
                as_of_semantics="request_end_no_usable_price_data",
                latest_observation_date=_core._latest_observation_date(price_data_dict),
                universe_size=len(ticker_list),
                requested_universe_size=len(ticker_list),
                requested_tickers=coverage["requested_tickers"],
                available_tickers=coverage["available_tickers"],
                missing_tickers=coverage["missing_tickers"],
                universe_coverage=coverage,
                scanned_pairs_count=0,
                analyzed_pairs_count=0,
                cointegrated_pairs_count=0,
                returned_pairs_count=0,
                returned_cointegrated_pairs_count=0,
                returned_non_cointegrated_pairs_count=0,
                unpairable_tickers=[],
                data_status=_core._data_status(coverage),
                universe_scope=_core.UNIVERSE_SCOPES[1] if explicit_universe else _core.UNIVERSE_SCOPES[0],
                depth_status="unavailable",
                test_roles=_core.TEST_ROLES,
                pairs=[],
                error="Insufficient price data available for at least 2 tickers",
            )
            return _publish(response, extras=_disclosure(response))

        coint_service = _core.CointegrationService(db_session=db, cache_service=cache_service)
        result = await coint_service.scan_pairs(
            price_data=price_data_dict,
            p_value_threshold=p_value_threshold,
            max_half_life=max_half_life,
            include_spread_series=include_spread_series,
            lookback_days=lookback_days,
        )
        coverage = _core._universe_coverage(ticker_list, price_data_dict.keys())
        returned_cointegrated = sum(1 for pair in result.pairs if pair.is_cointegrated)
        depth_by_ticker = _core.usable_observations_by_ticker(price_data_dict)
        depth_status = getattr(result, "depth_status", None) or "unavailable"
        shallow = list(getattr(result, "shallow_tickers", None) or [])
        if depth_status != "unavailable" and not shallow and depth_by_ticker:
            shallow = _core.shallow_tickers(depth_by_ticker)
            if shallow:
                depth_status = "partial"
        coverage = {
            **coverage,
            "depth_status": depth_status,
            "shallow_tickers": shallow,
            "usable_observations_by_ticker": depth_by_ticker,
        }
        family_report = multiplicity_report(
            list(result.pairs),
            family_alpha=p_value_threshold,
            comparisons_made=result.scanned_pairs_count,
        )
        multiplicity_unconfirmed = bool(
            (family_report.get("declared_positive_count") or 0)
            and not (family_report.get("survivor_count") or 0)
        )
        gate_withholding = _withholding_counts(list(result.pairs))
        stationarity_unresolved = bool(
            gate_withholding[SIGNAL_SPURIOUS]
            or gate_withholding[SIGNAL_STATIONARITY_UNDETERMINED]
        )
        update: Dict[str, Any] = {
            "requested_tickers": coverage["requested_tickers"],
            "available_tickers": coverage["available_tickers"],
            "missing_tickers": coverage["missing_tickers"],
            "requested_universe_size": len(ticker_list),
            "analyzed_pairs_count": result.scanned_pairs_count,
            "returned_pairs_count": len(result.pairs),
            "returned_cointegrated_pairs_count": returned_cointegrated,
            "returned_non_cointegrated_pairs_count": len(result.pairs) - returned_cointegrated,
            "universe_scope": _core.UNIVERSE_SCOPES[1] if explicit_universe else _core.UNIVERSE_SCOPES[0],
            "depth_status": depth_status,
            "shallow_tickers": shallow,
            "usable_observations_by_ticker": depth_by_ticker,
            "test_roles": _core.TEST_ROLES,
            "data_status": _core._data_status(
                coverage,
                partial=(
                    bool(result.unpairable_tickers)
                    or depth_status == "partial"
                    or multiplicity_unconfirmed
                    or stationarity_unresolved
                ),
            ),
            "universe_coverage": coverage,
        }
        scan_error = getattr(result, "error", None)
        if isinstance(scan_error, str) and scan_error.strip():
            update["error"] = scan_error
        response = result.model_copy(update=update)
        return _publish(
            response,
            extras=_disclosure(
                response,
                depth_by_ticker=depth_by_ticker,
                shallow=shallow,
                depth_status=depth_status,
            ),
        )
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics request")
    except Exception:
        _core.logger.error("Cointegration request failed")
        raise HTTPException(status_code=500, detail="Internal server error")
