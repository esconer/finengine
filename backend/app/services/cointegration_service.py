"""
Cointegration Pairs Scanner Service
Implements Engle-Granger two-step test, Johansen rank test, OLS hedge ratio estimation,
Ornstein-Uhlenbeck (OU) mean-reversion speed/half-life, spread z-scores, and caching.
"""

import asyncio
import inspect
import os
import warnings
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from hashlib import sha1
from itertools import combinations
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd
from arch.unitroot import ADF, KPSS
import statsmodels.api as sm
from statsmodels.tsa.stattools import coint
from statsmodels.tsa.vector_ar.vecm import coint_johansen
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schemas import CointPairResult, CointScannerResponse
from app.services.cache_service import (
    CacheService,
    cache_generation_is_current,
    get_cache_generation,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# In-memory TTL cache for cointegration computations
#
# Bounded, and the bound is not redundant with the TTL. The sweep in
# `_set_cached_pair` reclaims only entries already older than
# `CACHE_TTL_HOURS`, so within a day nothing is ever reclaimed - while
# `_mem_cache_key` folds in `p_value_threshold` and `lookback_days`, both
# caller-controlled query parameters, plus `include_spread_series` and the
# coverage fingerprint. Those folds are correct (a different threshold really
# is a different measurement, and the contract gate below would rather recompute
# than serve a row computed under other parameters), but they multiply the
# number of distinct keys ONE CLIENT can address, and with no ceiling every one
# of them is retained for the full 24h. Measured: 900 (p_value_threshold x
# lookback_days) writes retained 900 entries and 49 MiB of `spread_series`
# payloads, growing 1:1 with the sweep and never bending over.
#
# 256 sits above one complete scan of a 22-ticker universe (C(22,2) = 231
# pairs), so re-scanning the same book is still served entirely from the memo,
# and well below the point where the marginal hit rate pays for the residency:
# the worst case is ~1.6 MiB of lean pairs, ~14 MiB with spread series
# attached. `OrderedDict` plus `move_to_end` on a served hit makes this LRU
# rather than FIFO, so the pairs a scan actually re-reads are the ones that
# survive eviction.
_IN_MEMORY_COINT_CACHE: OrderedDict[str, Tuple[datetime, Dict[str, Any]]] = OrderedDict()
_COINT_CACHE_MAX_ENTRIES = 256
CACHE_TTL_HOURS = 24

# DB cache namespace. AnalyticsCache.ticker is String(10) and metric_name is
# String(50), so full tickers cannot be embedded: the pair identity is a
# stable sha1 digest of "A|B" (order-sensitive; scan_pairs emits sorted
# combos so keys are canonical). Previously f"{a[:4]}_{b[:4]}" collided
# (e.g. RELIANCE/RELCAP) and metric coint_{date} was shared by every pair,
# so each write evicted all other pairs of the day (last-write-wins).
COINT_DB_TICKER = "COINT"

# A cached row is only as good as the computation that produced it, and the
# Johansen rung changed its ANSWER: it used to return a bare `bool`, casting a
# complex trace statistic to real and publishing the carved-out real part as a
# measurement. Rows written before that fix can hold such a value, and
# `_cached_pair_satisfies_contract` cannot detect it - a corrupted `False` is
# indistinguishable from a legitimately measured `False` once it is a bool in
# a dict, and the contract gate does not (and cannot) re-derive the test.
#
# The DB read path has no TTL at all (CACHE_TTL_HOURS guards only the
# in-memory dict), and both keys are built from pair identity, date, threshold
# and coverage - nothing about the code that wrote them. So a row written by
# the old rung stays reachable until the pair's `last_date` rolls over, which
# for a same-day re-scan is never.
#
# Folding this token into both keys is the same invalidation the history
# coverage already performs: rows written under a different contract are
# addressed by a different key, so they are misses rather than stale answers.
# Bump it whenever a change to this module alters a MEASUREMENT a cached row
# carries. Bump only on such a change - a change to a display string or a
# signal head does not invalidate a measurement and should not force a
# rescan of the whole book.
COINT_CONTRACT_VERSION = "johansen-tristate-1"

# ---------------------------------------------------------------------------
# Pairs depth + dual-test contract (V3-14)
# ---------------------------------------------------------------------------
# Two cointegration tests run on every pair but only ONE of them decides.
# `is_cointegrated` is the Engle-Granger verdict; the Johansen rank test is a
# diagnostic cross-check whose disagreement is reported, never acted on.
DECISION_TEST = "engle_granger"
DIAGNOSTIC_TEST = "johansen"
JOHANSEN_ROLE = "diagnostic_only"

# The engine's own minimum usable-observation gate. `analyze_pair_cointegration`
# returns None below it, so the route and the engine can share this number
# instead of each keeping its own idea of "enough history".
MIN_PAIR_OBSERVATIONS = 30

# Depth ratio against the deepest pair of the same scan below which a pair is
# materially under-sampled. Engle-Granger p-values and OU half-lives both lose
# power as the sample shrinks, so a pair that clears the absolute gate but only
# covers, say, 106 of a possible 174 sessions is `partial`, not `complete`.
MIN_PAIR_DEPTH_RATIO = 0.75

# `universe_scope` is set by the route (only the caller knows whether the
# universe came from holdings alone or from holdings + watchlist).
UNIVERSE_SCOPES = ("holdings_only", "holdings_and_watchlist")

# One place for a consumer to learn which test decided and which one only
# cross-checks; published on the scanner response.
TEST_ROLES = {
    DECISION_TEST: "published_decision",
    DIAGNOSTIC_TEST: JOHANSEN_ROLE,
}

# ---------------------------------------------------------------------------
# Directive gate + multiplicity (SI-1 / AD-1)
# ---------------------------------------------------------------------------
# `signal` used to name a trade - `LONG_SPREAD (Long A, Short B)` - from two
# facts the payload itself contradicted. It fired on an Engle-Granger p-value
# below the threshold and a spread z-score past a hardcoded +/-1.5, and it
# never consulted the diagnostic test: on the audited 14-name book all four
# decision-positive pairs carried `johansen_agrees_with_decision: false` and
# two of them still shipped a directive. The +/-1.5 appeared nowhere in the
# export, and neither directive published the hedge ratio that sizes it, so
# "Long A, Short B" read 1:1 mis-sized a 0.0086-beta spread by ~116x and a
# 33.64-beta spread by ~34x.
#
# A directive is now published only when ALL of these hold, and the string
# carries the evidence that allowed it:
#   1. Engle-Granger declared the pair cointegrated (the decision rule is
#      unchanged: `p_value < p_value_threshold`),
#   2. the Johansen diagnostic AGREES - a pair whose two tests conflict is a
#      contested result, not a trade,
#   3. `hedge_ratio_beta` is positive, so "Long A, Short B" is even the right
#      sign of position,
#   4. the p-value survives the family-wise correction over the whole scan,
#   5. the spread z-score is past the published threshold.
SIGNAL_ZSCORE_THRESHOLD = 1.5
SIGNAL_ZSCORE_THRESHOLD_BASIS = (
    "Absolute spread z-score at which a directive may be published. The spread "
    "is P_A - (alpha + beta * P_B) with alpha/beta the pair's OLS hedge-ratio "
    "fit, standardised by that pair's own sample mean and sample standard "
    "deviation (ddof=1), so the number is a departure from this pair's own "
    "average spread and is unitless. 1.5 is a fixed engineering constant, not "
    "a calibrated level: no power, false-rate or backtest is published for it, "
    "so it means 'unusually wide for this pair' and nothing stronger."
)

SIGNAL_NOTIONAL_CONVENTION = (
    "hedge_ratio_beta is the level-OLS slope of P_A on P_B, so the hedge-neutral "
    "position is 1 share of A against hedge_ratio_beta shares of B. 'One unit' is "
    "share count (not currency notional), and no FX conversion is applied."
)

# The correction that gates a directive. Bonferroni, not Benjamini-Hochberg:
# a directive is an instruction to place a position, so the family-wise error
# rate is the error that matters - a BH threshold would control the expected
# *proportion* of false discoveries and let one false trade through one time
# in twenty. The BH count is still published beside it, because on a family
# this size the two can disagree and the reader is entitled to see both.
MULTIPLICITY_CORRECTION = "bonferroni_family_wise_error"

# Head of every `signal` string, so a consumer can classify without parsing.
SIGNAL_NOT_COINTEGRATED = "NOT_COINTEGRATED"
SIGNAL_NEUTRAL = "NEUTRAL"
SIGNAL_CONTESTED = "CONTESTED_TESTS_DISAGREE"
SIGNAL_NON_DIRECTIONAL = "NON_DIRECTIONAL_HEDGE_RATIO"
SIGNAL_UNCONFIRMED = "UNCONFIRMED_AFTER_MULTIPLE_TESTING_CORRECTION"
SIGNAL_CORRECTION_PENDING = "DIRECTIVE_WITHHELD_PENDING_MULTIPLE_TESTING_CORRECTION"
SIGNAL_DIRECTIVE_HEADS = ("LONG_SPREAD", "SHORT_SPREAD")

# Two more heads, both in the same family as the rungs above: they withhold,
# and neither contains a position token. They are NOT in
# `SIGNAL_DIRECTIVE_HEADS`, so a consumer that filters on that tuple cannot
# reach a pair these two describe.
SIGNAL_SPURIOUS = "SPURIOUS_REGRESSION_REJECTED"
SIGNAL_STATIONARITY_UNDETERMINED = "STATIONARITY_UNDETERMINED"

# The diagnostic did not answer. Deliberately NOT `CONTESTED_TESTS_DISAGREE`:
# that head claims two tests ran and returned opposite verdicts, which is a
# claim about the DATA. This one claims a test produced no verdict at all,
# which is a claim about the COMPUTATION. Collapsing them would report a
# measurement failure as an empirical finding - and would, for a `None` that
# arrived as `False`, have asserted a disagreement that never happened.
SIGNAL_DIAGNOSTIC_UNAVAILABLE = "JOHANSEN_DIAGNOSTIC_UNAVAILABLE"

# ---------------------------------------------------------------------------
# Stationarity gate: the precondition cointegration is DEFINED on
# ---------------------------------------------------------------------------
# Cointegration is a statement about the RELATIONSHIP between two I(1)
# series. `analyze_pair_cointegration` tested that relationship and never
# tested the precondition: a pair of two already-stationary series routinely
# returns a low Engle-Granger p-value, because the regression of a stationary
# A on a stationary B has small residuals whatever their relationship is. That
# is textbook spurious regression, and this scanner published it as a pair to
# trade, with a p-value that reads as evidence.
#
# Prices are non-stationary by construction, so the object of the test is
# log(price), never the price.
#
# BOTH tests must run and BOTH must agree, and the rule for each is published:
#   ADF  - null is a unit root. `p < alpha` REJECTS it, i.e. the leg is I(0).
#   KPSS - null is stationarity. `p < alpha` REJECTS it, i.e. the leg is I(1).
# One test alone is how a spurious pair gets through with a confidence number
# attached: each has a known false-positive rate in the OPPOSITE direction
# (ADF has trouble detecting a root in a nearly-deterministic series; KPSS has
# trouble detecting stationarity under serially correlated residuals), and
# measuring a 200-draw Monte Carlo of daily random walks at alpha=0.05 put
# ADF's false rejection of the unit root at 5/200 and KPSS's false acceptance
# of stationarity at 11/200 - the pair rule mislabels a random walk on roughly
# 0.1% of draws, where either test alone mislabels 2.5% and 5.5%.
STATIONARITY_ALPHA = 0.05
STATIONARITY_TRANSFORM = "log_price"

# The lag rule, chosen explicitly and published with the result. `arch` would
# otherwise default `ADF.max_lags` to Schwert's ceil(12 * (n/100)**0.25), which
# is derived for MONTHLY macro series: at this scanner's real sample sizes
# (107-174 sessions on the audited 14-name book) that is 13-14 candidate lags,
# and 14 free lag coefficients on a 174-observation regression is the
# autocorrelation of a monthly series, not of a daily one. Daily Indian equity
# log returns are close to white noise - the lag-1 ACF on a simulated
# NSE-shaped series is -0.087 - so the defensible rule for THIS data is a
# small explicit ceiling that still lets the data add a lag when the
# autocorrelation is genuinely there. `max_lags=1` with AIC selection chooses
# 0 or 1 lags of dlog(price) per leg, which is the most an equity return series
# at this frequency can justify, and the resolved count is published next to
# the rule so a reader sees the number that was actually used.
STATIONARITY_ADF_MAX_LAGS = 1
STATIONARITY_ADF_LAG_SELECTION = "aic"
# `trend="c"` (constant, no deterministic linear trend) on BOTH tests. A log
# price over one to two years of sessions has no trend term to model, and
# adding one would absorb real mean reversion and call a drifting random walk
# stationary. The two tests must also be specified on the same trend: ADF's
# `trend` is a regression term, KPSS's is the null being tested (level- vs
# trend-stationarity), and a mismatched pair would disagree for a definitional
# reason rather than an evidential one.
STATIONARITY_TREND = "c"
# KPSS's `lags` is a Newey-West/Bartlett bandwidth on the long-run variance
# estimate, not a regression lag count, so it is specified on its own rule:
# Newey-West (1994) automatic bandwidth floor(4 * (n/100)**(2/9)) = 3 at n=30
# and 4 at n=174. It is named rather than left to `arch`'s data-dependent
# default so the number in the payload is a stated rule, not a black box.
STATIONARITY_KPSS_BANDWIDTH_RULE = "newey_west_1994_automatic_4x(n/100)^(2/9)"
STATIONARITY_LAG_RULE = (
    f"adf:max_lags={STATIONARITY_ADF_MAX_LAGS},"
    f"lag_selection={STATIONARITY_ADF_LAG_SELECTION},"
    f"kpss:bandwidth={STATIONARITY_KPSS_BANDWIDTH_RULE},"
    f"trend={STATIONARITY_TREND},transform={STATIONARITY_TRANSFORM}"
)

# A leg below this many aligned observations has no verdict. `arch` does not
# refuse them - it returns a confident p-value from a 5-point series - so the
# floor is this module's to enforce, and the answer is `undetermined`, never
# `stationary`.
MIN_STATIONARITY_OBSERVATIONS = MIN_PAIR_OBSERVATIONS

# Per-leg verdict vocabulary. `i1` and `stationary` are only ever written when
# ADF and KPSS AGREE; anything else - a test that would not run, a
# non-positive price, or the two tests contradicting each other - is
# `undetermined` with a reason attached.
STATIONARITY_I1 = "i1"
STATIONARITY_STATIONARY = "stationary"
STATIONARITY_UNDETERMINED = "undetermined"

# Pair-level gate vocabulary.
STATIONARITY_GATE_PASSED = "both_legs_i1"
STATIONARITY_GATE_SPURIOUS = "spurious_regression_rejected"
STATIONARITY_GATE_UNRESOLVED = "i1_not_established_on_both_legs"


def _count_usable(series: Any) -> int:
    """Finite, non-null observations in a price series.

    0 is a measured count here, not a missing value: the series WAS inspected
    and contained no usable observation. Callers that need to distinguish
    "empty" from "not inspected" must handle None themselves.
    """
    if series is None:
        return 0
    try:
        values = pd.Series(series)
    except (TypeError, ValueError):
        return 0
    try:
        return int(values.replace([np.inf, -np.inf], np.nan).dropna().size)
    except (TypeError, ValueError):
        return 0


def usable_observations_by_ticker(price_data: Optional[Dict[str, pd.Series]]) -> Dict[str, int]:
    """Usable price observations per ticker, for per-ticker depth disclosure.

    ETFs and recent listings routinely have far less history than their peers
    (NIFTYIETF ~106-109 usable sessions against 168-174 for its peers over the
    same window), so an aggregate "how much data did this scan use" figure
    hides a materially thinner pair. The route publishes this map so the
    asymmetry is visible instead of implied.
    """
    if not price_data:
        return {}
    return {ticker: _count_usable(series) for ticker, series in price_data.items()}


def pair_depth_ratio(
    overlap_observations: Optional[int],
    reference_observations: Optional[int],
) -> Optional[float]:
    """Overlap as a fraction of the deepest pair in the same scan.

    None whenever either count is unknown or the reference is not positive: a
    ratio against a missing or zero reference would be invented.
    """
    if overlap_observations is None or reference_observations is None:
        return None
    if isinstance(overlap_observations, bool) or isinstance(reference_observations, bool):
        return None
    try:
        overlap = float(overlap_observations)
        reference = float(reference_observations)
    except (TypeError, ValueError):
        return None
    if overlap < 0 or reference <= 0:
        return None
    return round(overlap / reference, 4)


def assess_pair_depth(
    overlap_observations: Optional[int],
    reference_observations: Optional[int],
) -> Dict[str, Any]:
    """Depth verdict for one pair of a scan.

    ``status`` uses the shared public vocabulary:
    ``available``  - the pair ran on at least MIN_PAIR_DEPTH_RATIO of the
      deepest pair's history;
    ``partial``    - the pair ran, but on materially less history;
    ``unavailable``- the overlap was never measured, so completeness cannot be
      claimed in either direction.
    """
    ratio = pair_depth_ratio(overlap_observations, reference_observations)
    if ratio is None:
        return {"status": "unavailable", "depth_ratio": None, "depth_limited": None}
    return {
        "status": "partial" if ratio < MIN_PAIR_DEPTH_RATIO else "available",
        "depth_ratio": ratio,
        "depth_limited": ratio < MIN_PAIR_DEPTH_RATIO,
    }


def summarize_pair_depth(depths: List[Dict[str, Any]]) -> Tuple[str, int]:
    """Roll per-pair depth verdicts up to (response status, limited count).

    ``unavailable`` dominates ``partial`` dominates ``available``: a single
    unmeasured pair already means the section cannot be called complete.
    """
    statuses = {depth.get("status") for depth in depths}
    if not statuses:
        return "available", 0
    limited = sum(1 for depth in depths if depth.get("depth_limited") is True)
    if "unavailable" in statuses:
        return "unavailable", limited
    if "partial" in statuses:
        return "partial", limited
    return "available", limited


def shallow_tickers(
    counts: Dict[str, int],
    minimum_ratio: float = MIN_PAIR_DEPTH_RATIO,
) -> List[str]:
    """Tickers whose own history is materially thinner than the deepest one.

    Per-ticker version of the pair depth rule: a ticker listed halfway through
    the window drags every pair it enters down with it.
    """
    if not counts:
        return []
    deepest = max(counts.values())
    if deepest <= 0:
        # Nothing was measured anywhere; no ticker can be singled out.
        return []
    return sorted(
        ticker
        for ticker, count in counts.items()
        if count / deepest < minimum_ratio
    )


def with_test_role_metadata(pair: CointPairResult) -> CointPairResult:
    """Fill the dual-test role fields on a (possibly legacy) pair result.

    Cache rows written before these fields existed load fine because every one
    of them is Optional; this upgrades them from the engine's own constants
    instead of leaving the contract hole open. Nothing here is measured data
    beyond `johansen_agrees_with_decision`, which is a comparison of two
    booleans the row already carries.
    """
    if (
        pair.decision_test == DECISION_TEST
        and pair.johansen_role == JOHANSEN_ROLE
        and pair.johansen_agrees_with_decision is not None
    ):
        return pair
    diagnostic = pair.johansen_cointegrated
    return pair.model_copy(
        update={
            "decision_test": DECISION_TEST,
            "johansen_role": JOHANSEN_ROLE,
            # None in, None out. `None == False` is True in Python, so
            # comparing a missing diagnostic against a False decision would
            # back-fill a row that never ran its second test with a claim
            # that the two tests agree - a measurement the row does not carry.
            "johansen_agrees_with_decision": (
                None if diagnostic is None else diagnostic == pair.is_cointegrated
            ),
        }
    )


# ---------------------------------------------------------------------------
# Multiplicity: the correction over the whole family of pair tests
# ---------------------------------------------------------------------------


def _is_real(value: Any) -> bool:
    """True for a finite real number (bools are not measurements)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        return False
    return bool(np.isfinite(float(value)))


def _pvalue_of(value: Any) -> Optional[float]:
    """A p-value clamped into [0, 1], or None when it is not one.

    Out-of-range values are clamped rather than dropped so the family size
    still counts the test that produced them; a p-value is a probability and
    cannot be outside the unit interval.
    """
    if not _is_real(value):
        return None
    return float(min(1.0, max(0.0, float(value))))


def _carries_non_finite(value: Any) -> bool:
    """True when any number anywhere inside `value` is NaN or an infinity.

    The published payload NESTS, so a check over a model's own top-level fields
    would pass while the figure that actually reaches the wire is the degenerate
    one: the per-leg stationarity records are dicts of p-values and
    `spread_series` is a list of dicts. So this walks both, rather than trusting
    the caller to have flattened first.

    The sibling of `_is_real`, and deliberately not a re-implementation of it:
    `_is_real` answers "is this one thing a finite real number", which is False
    for `None`, a string, a dict and `nan` alike, so it cannot be the predicate
    here - every non-numeric leaf would read as a failure. This one asks only
    about finiteness, and leaves everything else alone.

    Non-numeric leaves (`None`, `str`, `bool`, dates) are not measurements and
    cannot be non-finite, so they pass through. Bools are excluded explicitly
    because `isinstance(True, int)` is True and `np.isfinite(True)` is
    harmless, but `bool` is a declaration and should never be read as one of
    these figures.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float, np.integer, np.floating)):
        return not bool(np.isfinite(float(value)))
    if isinstance(value, dict):
        return any(_carries_non_finite(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_carries_non_finite(item) for item in value)
    return False


def bonferroni_threshold(family_alpha: float, comparisons: int) -> Optional[float]:
    """`alpha / comparisons`, or None when the family is empty.

    None rather than a number is the honest answer for a scan that ran no
    test: "the corrected threshold" of zero tests is not 0.0 (which would
    read as an infinitely strict gate) and not 1.0 (which would read as no
    gate at all).
    """
    if not _is_real(family_alpha):
        return None
    alpha = float(family_alpha)
    if not (0.0 < alpha <= 1.0):
        return None
    if isinstance(comparisons, bool) or not isinstance(comparisons, (int, np.integer)):
        return None
    if int(comparisons) <= 0:
        return None
    return alpha / int(comparisons)


def benjamini_hochberg_threshold(
    p_values: List[Optional[float]],
    q: float,
) -> Optional[float]:
    """The largest BH critical value any p-value clears, or None.

    Step-up: sort ascending, take the largest k with `p_(k) <= k * q / m`, and
    reject the first k. The published number is `k*q/m` at that k, so a reader
    can re-derive the rejection set from the payload alone. None means no
    p-value cleared the first step, i.e. zero discoveries.
    """
    usable = [p for p in p_values if p is not None]
    m = len(usable)
    if m == 0 or not _is_real(q):
        return None
    q_val = float(q)
    if not (0.0 < q_val <= 1.0):
        return None
    ordered = sorted(usable)
    best: Optional[Tuple[int, float]] = None
    for index, p_value in enumerate(ordered, start=1):
        if p_value <= index * q_val / m:
            best = (index, index * q_val / m)
    if best is None:
        return None
    return best[1]


def benjamini_hochberg_threshold_basis(
    p_values: List[Optional[float]],
    q: float,
) -> str:
    """Why the published BH threshold is the number it is, or why there is none.

    `corrected_threshold: null` is a real answer, not an absent one: the step-up
    takes the largest `k` with `p_(k) <= k*q/m` over the delivered p-values, and
    when no rank qualifies there is no critical value to publish. Publishing
    `0.0` in its place would be a different claim - a threshold that rejects
    every p-value including the ones that cleared nothing - and the reader
    cannot tell the two apart from the number alone.

    So the reason travels with the number, in the shape this module uses
    everywhere else: the family size and `q` it is computed over, the rank that
    came closest to qualifying with its p-value and its own cutoff, the margin
    it missed by, and the family's smallest p-value. A reader can sort the
    published `declared_positive_pairs` and re-derive every number in it. When a
    threshold does exist the same string states the `k` that qualified and the
    cutoff it published, so the two cases are the same shape and the key does
    not appear and disappear with the value.
    """
    usable = [p for p in p_values if p is not None]
    m = len(usable)
    if m == 0 or not _is_real(q):
        return (
            "No Benjamini-Hochberg threshold exists because the step-up ran over "
            "no p-values: there is no rank to compare against a cutoff, so there "
            "is no threshold to publish. 0.0 is not published in its place, "
            "because 0.0 would be a cutoff that rejects every test including the "
            "tests that were never run."
        )
    ordered = sorted(usable)
    q = float(q)
    best: Optional[Tuple[int, float]] = None
    for index, p_value in enumerate(ordered, start=1):
        if p_value <= index * q / m:
            best = (index, index * q / m)
    smallest = ordered[0]
    if best is not None:
        rank, cutoff = best
        return (
            f"The Benjamini-Hochberg step-up takes the largest rank k with "
            f"p_(k) <= k*q/m over the {m} delivered p-values at q={q:g}. Rank "
            f"k={rank} qualified at p_(k)={ordered[rank - 1]:.6g} <= "
            f"{rank}*{q:g}/{m} = {cutoff:.12g}, so the published threshold is "
            f"{cutoff:.12g} and the first {rank} sorted p-values are the "
            f"discoveries. The family's smallest p-value is {smallest:.6g}."
        )
    # No rank qualified. The rank that came CLOSEST is the one a reader has to
    # check, and it is not always the first: the cutoff grows with the rank, so
    # the binding comparison is per-rank, not "is the minimum below q/m".
    gaps = [
        (p_value - index * q / m, index, p_value, index * q / m)
        for index, p_value in enumerate(ordered, start=1)
    ]
    gap, rank, p_value, cutoff = min(gaps)
    return (
        f"No Benjamini-Hochberg threshold exists, and none is published: over the "
        f"{m} delivered p-values at q={q:g} the step-up takes the largest rank k "
        f"with p_(k) <= k*q/m, and no rank qualifies. The rank that came closest "
        f"was k={rank}, at p={p_value:.6g} against its own cutoff "
        f"{rank}*{q:g}/{m} = {cutoff:.12g}, short by {gap:.6g}. The family's "
        f"smallest p-value is {smallest:.6g}, so the rejection set is empty and "
        f"nothing survives the correction. The null is published rather than 0.0 "
        f"because 0.0 would state a threshold that rejects every p-value in the "
        f"family, which is a different claim from there being no threshold to "
        f"test them against."
    )


def multiplicity_report(
    pairs: List[CointPairResult],
    *,
    family_alpha: float = 0.05,
    comparisons_made: Optional[int] = None,
) -> Dict[str, Any]:
    """What survives the correction over this scan's whole family of tests.

    `comparisons_made` is the number of tests the scan actually ran, which is
    NOT always the number of rows it delivered: `max_half_life` drops rows
    after the test. The family size is the number of *tests*, so a Bonferroni
    threshold computed from delivered rows alone would be anti-conservative
    and would silently shrink as rows were filtered.

    Nothing here decides anything - it is the measurement `build_pair_signal`
    gates on, and the block the payload publishes so a reader can check the
    arithmetic. `benjamini_hochberg_fdr` is computed over delivered rows only
    and says so; that is why it is not the gate.
    """
    rows = list(pairs or [])
    alpha = float(family_alpha) if _is_real(family_alpha) else 0.05
    if isinstance(comparisons_made, bool) or not isinstance(
        comparisons_made, (int, np.integer)
    ):
        comparisons_made = len(rows)
    comparisons = int(comparisons_made)

    p_values: List[Optional[float]] = [_pvalue_of(getattr(p, "engle_granger_pvalue", None)) for p in rows]
    keys = [
        f"{getattr(p, 'ticker_a', None)}/{getattr(p, 'ticker_b', None)}"
        for p in rows
    ]
    delivered = [(key, p) for key, p in zip(keys, p_values) if p is not None]
    uncorrected = [(key, p) for key, p in delivered if p < alpha]
    corrected = bonferroni_threshold(alpha, comparisons)
    surviving = (
        [(key, p) for key, p in uncorrected if p < corrected]
        if corrected is not None
        else []
    )
    bh_threshold = benjamini_hochberg_threshold([p for _, p in delivered], alpha)
    bh_surviving = (
        [(key, p) for key, p in delivered if p <= bh_threshold]
        if bh_threshold is not None
        else []
    )

    return {
        "gate": MULTIPLICITY_CORRECTION,
        "gate_basis": (
            "A published signal is a position instruction, so the family-wise "
            "error rate is the error that matters and Bonferroni is the gate. "
            "The Benjamini-Hochberg count is published beside it for "
            "comparison; it is computed on delivered rows only and therefore "
            "is not the gate."
        ),
        "comparisons_made": comparisons,
        "delivered_pvalue_count": len(delivered),
        "family_alpha": alpha,
        "corrected_threshold": round(corrected, 12) if corrected is not None else None,
        "declared_positive_count": len(uncorrected),
        "expected_false_positives_uncorrected": round(alpha * comparisons, 6),
        "survivor_count": len(surviving),
        "declared_positive_pairs": sorted(key for key, _ in uncorrected),
        "surviving_pairs": sorted(key for key, _ in surviving),
        "bonferroni": {
            "correction": "bonferroni",
            "controls": "family_wise_error_rate",
            "alpha": alpha,
            "comparisons": comparisons,
            "corrected_threshold": round(corrected, 12) if corrected is not None else None,
            "survivor_count": len(surviving),
        },
        "benjamini_hochberg_fdr": {
            "correction": "benjamini_hochberg_fdr",
            "controls": "false_discovery_rate",
            "q": alpha,
            "comparisons_used": len(delivered),
            "scope": "delivered_rows_only",
            "corrected_threshold": round(bh_threshold, 12) if bh_threshold is not None else None,
            # An absent value is null PLUS a reason. The Bonferroni side above
            # carries its explanation in `note` and `gate_basis`; the BH side
            # carried a bare null, so a reader met a silence that read like an
            # oversight. Same convention, same place: the reason is a key beside
            # the figure and is present in BOTH shapes, so it does not appear and
            # disappear with the value.
            "corrected_threshold_basis": benjamini_hochberg_threshold_basis(
                [p for _, p in delivered], alpha
            ),
            "survivor_count": len(bh_surviving),
        },
        "note": (
            f"{comparisons} simultaneous cointegration tests were run at "
            f"alpha={alpha:g}, so {alpha * 100:g}% of them are expected to look "
            f"significant by chance alone "
            f"({alpha * comparisons:.2f} false positives expected); "
            f"{len(uncorrected)} were declared positive and "
            f"{len(surviving)} survive {MULTIPLICITY_CORRECTION} at "
            + (
                f"p < {corrected:.6g}."
                if corrected is not None
                else "a threshold that does not exist (no test was run)."
            )
            + (
                ""
                if len(delivered) == comparisons
                else (
                    f" The correction is computed over all {comparisons} tests "
                    f"run, of which {len(delivered)} rows were delivered; "
                    f"counting delivered rows instead would understate the "
                    f"family and loosen the threshold."
                )
            )
        ),
    }


def _size_ratio_error(beta: Any) -> Optional[float]:
    """How badly a 1:1 read of a `beta`-hedge mis-sizes it.

    `1 unit of A : beta units of B` read as `1 : 1` is off by `beta` when
    `beta > 1` and by `1 / beta` when `beta < 1`. Returns None for a
    non-positive or non-finite beta, which is not a spread at all and is
    gated out earlier.
    """
    if not _is_real(beta) or float(beta) <= 0.0:
        return None
    value = float(beta)
    return max(value, 1.0 / value)


def _finite_text(value: Optional[float], digits: int = 6) -> str:
    if value is None:
        return "unknown"
    return f"{float(value):.{digits}f}"


def build_pair_signal(
    pair: CointPairResult,
    *,
    family_alpha: float = 0.05,
    comparisons_made: Optional[int] = None,
    corrected_threshold: Optional[float] = None,
) -> str:
    """The published `signal` for one pair, gated and self-describing.

    The gate chain, in order, and the head each rung emits:

    | rung                                    | head                            |
    |-----------------------------------------|---------------------------------|
    | Engle-Granger said not cointegrated     | `NOT_COINTEGRATED`              |
    | a leg tested stationary (spurious)      | `SPURIOUS_REGRESSION_REJECTED`  |
    | a leg never established I(1)            | `STATIONARITY_UNDETERMINED`     |
    | Johansen disagrees with the decision     | `CONTESTED_TESTS_DISAGREE`      |
    | `hedge_ratio_beta <= 0`                   | `NON_DIRECTIONAL_HEDGE_RATIO`   |
    | p-value fails the family correction       | `UNCONFIRMED_AFTER_...`         |
    | no z-score extreme past the threshold     | `NEUTRAL`                       |
    | all of the above                          | `LONG_SPREAD` / `SHORT_SPREAD`  |

    Only the last rung names a position, and it carries the threshold, the
    hedge ratio, the notional convention, the comparison count and the
    corrected p-value it was allowed by. No rung ever names a direction it
    cannot size.

    The two stationarity rungs sit directly under the cointegration verdict and
    above the diagnostic, because a low Engle-Granger p-value is only evidence
    of a relationship when both legs are I(1). A pair that fails the gate
    reports the p-value it actually measured - the test result stays true - and
    the reason it is not a spread to trade.
    """
    p_value = _pvalue_of(getattr(pair, "engle_granger_pvalue", None))
    alpha = float(family_alpha) if _is_real(family_alpha) else 0.05
    if isinstance(comparisons_made, bool) or not isinstance(
        comparisons_made, (int, np.integer)
    ):
        comparisons_made = 1
    comparisons = max(1, int(comparisons_made))
    if corrected_threshold is None:
        corrected_threshold = bonferroni_threshold(alpha, comparisons)
    p_text = "unknown" if p_value is None else f"{p_value:.6f}"

    if not bool(getattr(pair, "is_cointegrated", False)):
        return SIGNAL_NOT_COINTEGRATED

    # Stationarity, before anything that reads the p-value as evidence. The
    # p-value is still quoted: the test ran and its answer is unchanged, which
    # is exactly why the reason it is not a trade has to travel with it.
    gate = getattr(pair, "stationarity_gate", None)
    gate_verdict = stationarity_gate_of(pair)
    if gate_verdict in (STATIONARITY_GATE_SPURIOUS, STATIONARITY_GATE_UNRESOLVED):
        head = (
            SIGNAL_SPURIOUS
            if gate_verdict == STATIONARITY_GATE_SPURIOUS
            else SIGNAL_STATIONARITY_UNDETERMINED
        )
        reason = (gate or {}).get("reason") if isinstance(gate, dict) else None
        return (
            f"{head} (engle_granger p={p_text} < {alpha:g} declared this pair "
            f"cointegrated, but cointegration is defined between two I(1) series "
            f"and the per-leg ADF/KPSS tests on log price did not establish that, "
            f"under lag rule [{STATIONARITY_LAG_RULE}]: "
            f"{reason or 'no stationarity reason was recorded for this pair.'} "
            f"the p-value above is the cointegration test's real result and is "
            f"published unchanged; it is not evidence of a spread to trade, so no "
            f"direction is published.)"
        )

    # A None here means the diagnostic produced no verdict, which is a
    # different claim from a False, and it gets its own head. Both block: a
    # pair whose second test could not be computed is not one this function
    # has the evidence to call a trade. It is refused on CONSERVATIVE grounds
    # (the gate requires agreement and there is nothing to agree with), not
    # because the two tests were weighed and found to conflict.
    johansen = getattr(pair, "johansen_cointegrated", None)
    if johansen is None:
        return (
            f"{SIGNAL_DIAGNOSTIC_UNAVAILABLE} (engle_granger p={p_text} < "
            f"{alpha:g} declared this pair cointegrated, but the johansen "
            f"diagnostic produced no verdict for it - the statistic was not "
            f"computable, so there is no second test to agree or disagree "
            f"with. This is a statement about the computation, not about the "
            f"pair: the two tests did not conflict, because only one of them "
            f"answered. No direction is published.)"
        )
    if not johansen:
        return (
            f"{SIGNAL_CONTESTED} (engle_granger p={p_text} < {alpha:g} declared "
            f"this pair cointegrated, johansen_cointegrated=False, so the "
            f"two tests conflict; a contested pair is not a trade and no "
            f"direction is published. See test_agreement.)"
        )

    beta = getattr(pair, "hedge_ratio_beta", None)
    if not _is_real(beta) or float(beta) <= 0.0:
        # No leg names here: a consumer that greps for a position-naming token
        # must not find one in a string whose whole point is that it names
        # nothing.
        return (
            f"{SIGNAL_NON_DIRECTIONAL} (hedge_ratio_beta="
            f"{_finite_text(beta if _is_real(beta) else None)} is not positive, "
            f"so a long/short position on these two legs would be the wrong "
            f"sign of position rather than the wrong size; no direction is "
            f"published.)"
        )

    if corrected_threshold is None or p_value is None or p_value >= corrected_threshold:
        return (
            f"{SIGNAL_UNCONFIRMED} (engle_granger p={p_text} and johansen agree, "
            f"but the declared cointegration does not survive "
            f"{MULTIPLICITY_CORRECTION}: it needs p < {alpha:g}/{comparisons} = "
            f"{corrected_threshold:.6g} and this p-value is {p_text}."
            + (
                ""
                if corrected_threshold is not None
                else " No test was run, so no corrected threshold exists."
            )
            + " No direction is published.)"
        )

    zscore = getattr(pair, "current_spread_zscore", None)
    if not _is_real(zscore) or abs(float(zscore)) < SIGNAL_ZSCORE_THRESHOLD:
        return SIGNAL_NEUTRAL

    ticker_a = getattr(pair, "ticker_a", None)
    ticker_b = getattr(pair, "ticker_b", None)
    head = (
        "SHORT_SPREAD" if float(zscore) >= SIGNAL_ZSCORE_THRESHOLD else "LONG_SPREAD"
    )
    verb = "Short" if head == "SHORT_SPREAD" else "Long"
    size_error = _size_ratio_error(beta)
    return (
        f"{head} ({verb} {ticker_a} 1.0 : {ticker_b} {_finite_text(beta)}; "
        f"hedge_ratio_beta={_finite_text(beta)} shares of {ticker_b} per 1 share "
        f"of {ticker_a} - read 1:1 this mis-sizes by "
        f"{size_error:.1f}x; spread z={float(zscore):+.4f} past the published "
        f"threshold +/-{SIGNAL_ZSCORE_THRESHOLD:g}; engle_granger "
        f"p={p_text} < corrected {corrected_threshold:.6g} = {alpha:g}/"
        f"{comparisons} ({MULTIPLICITY_CORRECTION}); "
        f"johansen_agrees_with_decision=true)"
    )


def apply_signal_directives(
    pairs: List[CointPairResult],
    *,
    family_alpha: float = 0.05,
    comparisons_made: Optional[int] = None,
) -> List[CointPairResult]:
    """Re-derive every `signal` with the family correction attached.

    `analyze_pair_cointegration` analyses one pair and cannot know how many
    tests the scan ran, so it stops at the withheld state. The scan is the only
    place that knows the family size, so it re-derives the strings here. This
    runs on cached rows too, which is why it is idempotent: the input is
    recomputed from the measured fields, never from the previous string.
    """
    rows = list(pairs or [])
    if isinstance(comparisons_made, bool) or not isinstance(
        comparisons_made, (int, np.integer)
    ):
        comparisons_made = len(rows)
    comparisons = int(comparisons_made)
    corrected = bonferroni_threshold(family_alpha, comparisons)
    return [
        pair.model_copy(
            update={
                "signal": build_pair_signal(
                    pair,
                    family_alpha=family_alpha,
                    comparisons_made=comparisons,
                    corrected_threshold=corrected,
                )
            }
        )
        for pair in rows
    ]


def _utcnow() -> datetime:
    """Naive UTC now: datetime.utcnow() replacement (DeprecationWarning on
    Python >= 3.12). Strips tz so stored values stay comparable with legacy
    cached rows (aware vs naive subtraction would raise TypeError)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _db_cache_keys(
    ticker_a: str,
    ticker_b: str,
    last_date: str,
    p_value_threshold: float = 0.05,
    include_spread_series: bool = False,
    lookback_days: Optional[int] = None,
    history_coverage: Optional[str] = None,
) -> Tuple[str, str]:
    """Build a durable key including effective history coverage.

    Pair/date/threshold/spread flags alone are insufficient: the same pair
    requested over 60 versus 2,520 observations has different p-values,
    spread points, and OU diagnostics. The contract version is in the digest
    for the reason on `COINT_CONTRACT_VERSION`: a row written by a build whose
    computation changed is a miss, not a stale answer.
    """
    coverage = history_coverage or ("lookback:unknown" if lookback_days is None else f"lookback:{int(lookback_days)}")
    raw = (
        f"{ticker_a}|{ticker_b}|{p_value_threshold}|"
        f"{int(include_spread_series)}|lookback:{lookback_days}|coverage:{coverage}"
        f"|contract:{COINT_CONTRACT_VERSION}"
    )
    digest = sha1(raw.encode("utf-8")).hexdigest()[:8]
    return COINT_DB_TICKER, f"coint_{digest}_{last_date}"


def _mem_cache_key(
    ticker_a: str,
    ticker_b: str,
    last_date: str,
    p_value_threshold: float = 0.05,
    include_spread_series: bool = False,
    lookback_days: Optional[int] = None,
    history_coverage: Optional[str] = None,
) -> str:
    """Single source of truth for the in-memory key."""
    coverage = history_coverage or ("lookback:unknown" if lookback_days is None else f"lookback:{int(lookback_days)}")
    return (
        f"coint_{ticker_a}_{ticker_b}_{last_date}"
        f"_{p_value_threshold}_{int(include_spread_series)}"
        f"_{lookback_days}_{coverage}"
        # A build whose computation changed addresses its rows by a different
        # key, so a memo entry written under the old contract is a miss
        # rather than a stale answer. See `COINT_CONTRACT_VERSION`.
        f"_c{COINT_CONTRACT_VERSION}"
    )


def _store_coint_cache_entry(
    cache_key: str, entry: Tuple[datetime, Dict[str, Any]]
) -> None:
    """Write one memo entry and hold the cache to its entry ceiling.

    Every write goes through here - `_set_cached_pair` and the DB-hit
    repopulation in `_get_cached_pair` - so the ceiling cannot be bypassed by
    the next write path added. `OrderedDict` order is recency order: a re-insert
    is promoted here, and `_get_cached_pair` promotes a pair it serves, so
    `popitem(last=False)` evicts the least recently used entry rather than the
    merely oldest-written one.

    Eviction is a residency decision and nothing else. A dropped entry is a
    miss, which costs exactly what never having written it would have cost -
    the durable tier below (`cache_service`) and a recomputation are both
    unaffected, and no measurement is lost, only the shortcut to it.
    """
    _IN_MEMORY_COINT_CACHE[cache_key] = entry
    _IN_MEMORY_COINT_CACHE.move_to_end(cache_key)
    while len(_IN_MEMORY_COINT_CACHE) > _COINT_CACHE_MAX_ENTRIES:
        _IN_MEMORY_COINT_CACHE.popitem(last=False)


def _history_coverage(series_a: pd.Series, series_b: pd.Series) -> str:
    """Return a deterministic effective-overlap identity for cache keys."""
    frame = pd.DataFrame({"a": series_a, "b": series_b}).replace([np.inf, -np.inf], np.nan).dropna()
    if frame.empty:
        return "empty:0"
    start = frame.index[0]
    end = frame.index[-1]
    start_text = start.strftime("%Y-%m-%d") if hasattr(start, "strftime") else str(start)[:32]
    end_text = end.strftime("%Y-%m-%d") if hasattr(end, "strftime") else str(end)[:32]
    numeric = frame.apply(pd.to_numeric, errors="coerce")
    if numeric.notna().any().any():
        payload = np.ascontiguousarray(numeric.fillna(0.0).to_numpy(dtype=float))
    else:
        payload = np.ascontiguousarray(frame.astype(str).to_numpy())
    value_digest = sha1(payload.tobytes()).hexdigest()[:12]
    return f"{len(frame)}:{start_text}:{end_text}:{value_digest}"


def compute_ou_parameters(spread: np.ndarray) -> Tuple[Optional[float], Optional[float]]:
    """
    Estimate Ornstein-Uhlenbeck (OU) mean-reversion speed (theta) and half-life (t_1/2).

    Continuous: dz_t = theta * (mu - z_t) dt + sigma dW_t
    Discrete AR(1) regression: Delta z_t = a + gamma * z_{t-1} + e_t

    where gamma = e^(-theta) - 1 => theta = -ln(1 + gamma)
    Half-life: t_{1/2} = -ln(2) / ln(1 + gamma) = ln(2) / theta

    Returns:
        (ou_reversion_speed_theta, ou_half_life_days)
    """
    if len(spread) < 10:
        return None, None

    z = np.asarray(spread, dtype=float)
    # Filter non-finite values
    valid_mask = np.isfinite(z)
    z = z[valid_mask]
    if len(z) < 10:
        return None, None

    dz = z[1:] - z[:-1]
    z_lag = z[:-1]

    # Guard against zero or degenerate variance in spread series
    if float(np.var(z_lag)) < 1e-12:
        return None, None

    # Linear regression: dz = a + gamma * z_lag
    try:
        # np.polyfit returns [gamma, a] for degree 1
        gamma, _ = np.polyfit(z_lag, dz, 1)
    except Exception as e:
        logger.debug(f"OU polyfit error: {e}")
        return None, None

    # Mean reverting requires -2 < gamma < 0
    if gamma >= 0:
        # Non-mean-reverting / explosive or unit root
        return None, None

    if -1.0 < gamma < 0:
        theta = float(-np.log(1.0 + gamma))
        rounded_theta = round(theta, 6)
        if np.isfinite(theta) and rounded_theta > 0.0:
            half_life = float(np.log(2.0) / theta)
            if np.isfinite(half_life):
                return rounded_theta, round(half_life, 2)
        return None, None
    elif -2.0 < gamma <= -1.0:
        # Oscillatory overshoot: the discrete AR(1) flips sign each step, so no
        # continuous-time half-life exists. Return (None, None) as the
        # oscillatory flag — never fabricate half_life=1.0.
        logger.debug(f"OU oscillatory regime (gamma={gamma:.4f}); no half-life defined")
        return None, None
    else:
        return None, None


# Resolved once at import, outside the rung's try block on purpose: an
# AttributeError raised while filtering would be swallowed by that handler and
# would refuse EVERY pair in the scan, turning a typo into a silent
# whole-scan outage. `np.exceptions` is the numpy >= 1.25 home; the top-level
# alias covers older builds; RuntimeWarning is the last resort and is
# strictly broader than intended.
_COMPLEX_WARNING = getattr(np, "ComplexWarning", None) or getattr(
    np.exceptions, "ComplexWarning", RuntimeWarning
)


def test_johansen_cointegration(
    series_a: np.ndarray, series_b: np.ndarray
) -> Optional[bool]:
    """Perform the Johansen rank test; True if the trace statistic for r=0
    exceeds its 95% critical value.

    Returns None when the test could not be computed, which is a THIRD answer
    and not `False`. `False` means "the diagnostic ran and did not reject coin
    integration"; None means "there is no diagnostic verdict for this pair".
    Publishing the first as the second tells a reader the two tests conflict
    when in fact one of them never answered.

    Why None is reachable, and why it is detected where it is:

    statsmodels builds the trace statistic as
        lr1[i] = -t * sum(log(1 - a[i:]))            (vecm.py:717)
    where `a` is the VECM's canonical-correlation eigenvalues. `lr1` is
    allocated float64 (vecm.py:709) while `a` is a complex array (numpy's
    `linalg.eig` always returns complex128, and the matrix it is given,
    `inv(skk) @ sig`, is a product of two symmetric positive-definite matrices
    whose spectrum is therefore real but is not forced to be stored as such).
    A canonical correlation is a correlation, so it belongs in [0, 1) - but on
    a near-singular residual covariance `skk` (short samples, collinear legs,
    near-constant series) it can come out at or above 1. Then `1 - a` is
    non-positive, numpy's log of it is complex, and the float64 assignment
    silently discards the imaginary part: the stored statistic is the real
    part of a number that has no real value, and a `ComplexWarning` is the
    only trace that anything went wrong.

    The check therefore runs on `res.eig` - the eigenvalue array, which
    statsmodels returns intact and never writes through the float64 `lr1` -
    BEFORE those statistics are read. Taking `.real` of the statistic, or
    `np.real_if_close`, would convert that visible warning into an invisible
    fabricated number, which is strictly worse than publishing nothing: a
    refusal is a claim the reader can check, a salvaged real part is a claim
    they cannot. The dropped imaginary part is exactly `-pi` per offending
    eigenvalue, so it is large (`-t*pi`, about -104 on a 33-observation
    sample) rather than a rounding crumb - the published statistic is off by
    a term of that order, not in its last digit.

    A genuinely complex eigenvalue (a conjugate pair, real and imaginary parts
    both non-zero) is refused on the same grounds: the statistic built from it
    is not a real quantity at all. Measured, that case does not arise here -
    `inv(skk) @ sig` is a product of two symmetric positive-definite matrices,
    which is similar to a symmetric matrix and so has an all-real spectrum, and
    50,000 sampled 2x2 SPD products produced no complex eigenvalue. The check
    is kept because the argument is a property of the construction, not a
    guarantee about the input, and it costs one array comparison.
    """
    try:
        data = np.column_stack([series_a, series_b])
        with warnings.catch_warnings():
            # The ComplexWarning is not the signal - it fires on EVERY call
            # (numpy warns on the complex-to-float cast even when the
            # imaginary part is exactly 0.0, which is the healthy case), so
            # treating it as one would refuse every pair in the scan. It is
            # silenced here only because the eigenvalue check below has
            # already turned the degradation into a refusal; without that
            # check this would be hiding a defect.
            warnings.simplefilter("ignore", _COMPLEX_WARNING)
            # det_order=0 (constant term), k_ar_diff=1 (lag order)
            res = coint_johansen(data, det_order=0, k_ar_diff=1)

        eigenvalues = np.asarray(res.eig)
        if not np.all(np.isfinite(eigenvalues)):
            logger.debug("Johansen eigenvalues are not finite; refusing")
            return None
        if np.any(np.abs(np.imag(eigenvalues)) > 0.0):
            logger.debug(
                "Johansen eigenvalues are a complex conjugate pair; the trace "
                "statistic would be complex and statsmodels would discard its "
                "imaginary part into a float64 array. Refusing."
            )
            return None
        canonical = np.real(eigenvalues)
        if np.any(canonical >= 1.0):
            logger.debug(
                "Johansen canonical correlation at or outside the unit circle "
                f"({np.round(canonical, 6).tolist()}): 1-a is non-positive, so "
                "log(1-a) is complex and the imaginary part statsmodels drops "
                "into the float64 trace statistic is not zero. Refusing."
            )
            return None

        # Trace statistic for rank 0: res.lr1[0]
        # 95% critical value for rank 0: res.cvt[0, 1]
        #
        # Guarded BEFORE the cast, not after. `_is_real` rejects a complex by
        # type, so it is only useful on the raw value: `float()` on a numpy
        # complex scalar does NOT raise the way `float()` on a Python complex
        # does - it discards the imaginary part and emits a ComplexWarning, so
        # a `float()` first would hand `_is_real` an already-truncated real
        # number and the guard would pass on a fabricated value. The real
        # `lr1` is float64 today, so this is defence against a statsmodels
        # that widens the array rather than a live defect - but it is the
        # difference between a guard and a decoration.
        raw_trace = res.lr1[0]
        raw_crit = res.cvt[0, 1]
        if not _is_real(raw_trace) or not _is_real(raw_crit):
            logger.debug(
                f"Johansen statistic is not a finite real number "
                f"(trace={raw_trace!r}, crit={raw_crit!r}); refusing"
            )
            return None
        trace_stat_r0 = float(raw_trace)
        crit_val_95_r0 = float(raw_crit)
        return bool(trace_stat_r0 > crit_val_95_r0)
    except Exception as e:
        logger.debug(f"Johansen test error: {e}")
        return None


# ---------------------------------------------------------------------------
# The stationarity gate itself
# ---------------------------------------------------------------------------


def kpss_bandwidth(observations: int) -> int:
    """Newey-West (1994) automatic Bartlett bandwidth, never below 1.

    KPSS's `lags` bounds the long-run variance estimate, so a bandwidth of 0
    would leave it undefined. Published alongside the p-value rather than left
    to `arch`'s data-dependent default, so the number in the payload is a
    stated rule a reader can re-derive from the observation count.
    """
    try:
        n = int(observations)
    except (TypeError, ValueError):
        return 1
    if n <= 0:
        return 1
    return max(1, int(4.0 * (n / 100.0) ** (2.0 / 9.0)))


def _undetermined_leg(ticker: str, observations: int, reason: str) -> Dict[str, Any]:
    """A leg with no verdict, carrying the reason it has none.

    Never writes `stationary`: an absent measurement is not a negative one, and
    a reader who cannot tell those apart is reading a fabrication.
    """
    return {
        "ticker": ticker,
        "observations": observations,
        "transform": STATIONARITY_TRANSFORM,
        "alpha": STATIONARITY_ALPHA,
        "lag_rule": STATIONARITY_LAG_RULE,
        "adf_pvalue": None,
        "adf_lags": None,
        "kpss_pvalue": None,
        "kpss_bandwidth": None,
        "verdict": STATIONARITY_UNDETERMINED,
        "reason": reason,
    }


def assess_leg_stationarity(
    prices: Any,
    ticker: str = "",
    *,
    alpha: float = STATIONARITY_ALPHA,
) -> Dict[str, Any]:
    """Is this one leg of a pair I(1)? ADF and KPSS, and only if they agree.

    Returns a dict that always carries the ADF p-value, the KPSS p-value, the
    lag rule and a verdict of `i1` / `stationary` / `undetermined`. A verdict
    is written ONLY when both tests ran and both pointed the same way:

      leg A    ADF null: unit root    KPSS null: stationarity
      i1       p >= alpha             p <  alpha
      station.  p <  alpha             p >= alpha
      undet.   anything else, including the two contradicting each other

    `undetermined` is a real answer, not a fallback: it blocks the pair, and
    it publishes the reason it is unresolved rather than a number nobody ran.
    """
    alpha = float(alpha) if _is_real(alpha) else STATIONARITY_ALPHA
    try:
        values = np.asarray(prices, dtype=float).ravel()
    except (TypeError, ValueError):
        return _undetermined_leg(
            ticker, 0, "the leg's prices are not a numeric array, so log(price) is undefined."
        )

    finite = values[np.isfinite(values)]
    if finite.size and bool(np.any(finite <= 0.0)):
        # log(price) is undefined on a non-positive print, and silently dropping
        # those rows would make the stationarity verdict about a DIFFERENT
        # window than the cointegration test that is being gated.
        return _undetermined_leg(
            ticker,
            int(finite.size),
            f"{int(np.sum(finite <= 0.0))} of {int(finite.size)} usable prices are "
            f"not strictly positive, so log(price) is undefined for them and the leg "
            f"was not tested on the window the cointegration test used.",
        )

    observations = int(finite.size)
    if observations < MIN_STATIONARITY_OBSERVATIONS:
        return _undetermined_leg(
            ticker,
            observations,
            f"{observations} observations is below the {MIN_STATIONARITY_OBSERVATIONS}"
            f"-observation floor for a unit-root test, so no test was run and no "
            f"stationarity verdict exists.",
        )

    log_prices = np.log(finite)
    try:
        adf = ADF(
            log_prices,
            max_lags=STATIONARITY_ADF_MAX_LAGS,
            method=STATIONARITY_ADF_LAG_SELECTION,
            trend=STATIONARITY_TREND,
        )
        kpss = KPSS(
            log_prices,
            lags=kpss_bandwidth(observations),
            trend=STATIONARITY_TREND,
        )
        adf_pvalue = _pvalue_of(adf.pvalue)
        kpss_pvalue = _pvalue_of(kpss.pvalue)
        adf_lags = int(adf.lags) if adf.lags is not None else None
        kpss_lags = int(kpss.lags) if kpss.lags is not None else None
    except Exception as exc:
        # `arch` raises InfeasibleTestException on a locally constant leg
        # rather than declining to answer. That is still no verdict.
        logger.debug(f"Stationarity test unavailable for {ticker}: {exc}")
        return _undetermined_leg(
            ticker,
            observations,
            f"the unit-root test could not be estimated ({type(exc).__name__}), so "
            f"no stationarity verdict exists for this leg.",
        )

    result: Dict[str, Any] = {
        "ticker": ticker,
        "observations": observations,
        "transform": STATIONARITY_TRANSFORM,
        "alpha": alpha,
        "lag_rule": STATIONARITY_LAG_RULE,
        "adf_pvalue": round(adf_pvalue, 6) if adf_pvalue is not None else None,
        "adf_lags": adf_lags,
        "kpss_pvalue": round(kpss_pvalue, 6) if kpss_pvalue is not None else None,
        "kpss_bandwidth": kpss_lags,
        "verdict": STATIONARITY_UNDETERMINED,
        "reason": None,
    }

    if adf_pvalue is None or kpss_pvalue is None:
        result["reason"] = (
            "a test returned a p-value outside [0, 1] or not a number, so no "
            "stationarity verdict exists."
        )
        return result

    adf_text = f"adf_p={adf_pvalue:.6f}"
    kpss_text = f"kpss_p={kpss_pvalue:.6f}"
    adf_rejected = adf_pvalue < alpha
    kpss_rejected = kpss_pvalue < alpha

    if adf_rejected and not kpss_rejected:
        result["verdict"] = STATIONARITY_STATIONARY
        result["reason"] = (
            f"{adf_text} rejected the unit root and {kpss_text} did not reject level "
            f"stationarity; both tests agree the leg is I(0), so a low cointegration "
            f"p-value against it is a regression of stationarity on stationarity."
        )
    elif not adf_rejected and kpss_rejected:
        result["verdict"] = STATIONARITY_I1
        result["reason"] = (
            f"{adf_text} did not reject the unit root and {kpss_text} rejected level "
            f"stationarity; both tests agree the leg is I(1), which is the "
            f"precondition cointegration is defined on."
        )
    else:
        # The two tests contradict each other. That is not a cointegration
        # result and it is not a stationarity result either.
        direction = (
            "both tests reject their null, so each reads the leg the other's way"
            if adf_rejected
            else "neither test rejects its null, so neither reads a root or a level"
        )
        result["reason"] = (
            f"{adf_text} against {kpss_text}: {direction}; the two tests disagree, "
            f"so no stationarity verdict exists for this leg."
        )
    return result


def assess_pair_stationarity(
    leg_a: Dict[str, Any],
    leg_b: Dict[str, Any],
) -> Dict[str, Any]:
    """The pair-level gate: is a low cointegration p-value about a shared trend?

    Returns the gate vocabulary plus a reason that names the leg and the test
    that decided it. Both legs I(1) is the only state in which a cointegration
    p-value means what a reader assumes it means.
    """
    verdict_a = (leg_a or {}).get("verdict")
    verdict_b = (leg_b or {}).get("verdict")

    def _name(leg: Dict[str, Any], verdict: Any) -> str:
        return f"{leg.get('ticker') or 'a leg'} ({verdict})"

    if verdict_a == STATIONARITY_STATIONARY or verdict_b == STATIONARITY_STATIONARY:
        stationary = [
            _name(leg, verdict)
            for leg, verdict in ((leg_a, verdict_a), (leg_b, verdict_b))
            if verdict == STATIONARITY_STATIONARY
        ]
        return {
            "verdict": STATIONARITY_GATE_SPURIOUS,
            "leg_a_verdict": verdict_a,
            "leg_b_verdict": verdict_b,
            "reason": (
                f"{' and '.join(stationary)} rejected the unit root while "
                f"failing to reject stationarity on the same leg: both tests agree "
                f"that leg is already stationary. Engle-Granger tests a RELATIONSHIP "
                f"between two I(1) series, so a low p-value here is a regression of "
                f"stationarity on stationarity and the pair is not a spread to trade."
            ),
        }
    if verdict_a == STATIONARITY_I1 and verdict_b == STATIONARITY_I1:
        return {
            "verdict": STATIONARITY_GATE_PASSED,
            "leg_a_verdict": verdict_a,
            "leg_b_verdict": verdict_b,
            "reason": (
                "both legs tested I(1) by ADF and KPSS, so the pair's "
                "cointegration p-value is a statement about a relationship between "
                "two non-stationary series."
            ),
        }
    unresolved = [
        _name(leg, verdict)
        for leg, verdict in ((leg_a, verdict_a), (leg_b, verdict_b))
        if verdict != STATIONARITY_I1
    ]
    return {
        "verdict": STATIONARITY_GATE_UNRESOLVED,
        "leg_a_verdict": verdict_a,
        "leg_b_verdict": verdict_b,
        "reason": (
            f"cointegration is only defined between two I(1) series, and "
            f"{' and '.join(unresolved) or 'a leg'} did not establish that. This is "
            f"not a finding that the pair is spurious - it is an absent measurement, "
            f"and the reason travels with the pair instead of a verdict nobody ran."
        ),
    }


def stationarity_gate_of(pair: Any) -> Optional[str]:
    """The pair-level stationarity gate carried by a result, or None.

    None means "not recorded" - a row written before this gate existed. Absent
    is not a pass and not a fail: the cache contract
    (`CointegrationService._cached_pair_satisfies_contract`) is what stops an
    unmeasured row from reaching a published payload, exactly as it does for
    the hedge-regression standard errors.
    """
    gate = getattr(pair, "stationarity_gate", None)
    if isinstance(gate, dict):
        verdict = gate.get("verdict")
    else:
        verdict = gate
    return verdict if isinstance(verdict, str) and verdict else None


def analyze_pair_cointegration(
    ticker_a: str,
    ticker_b: str,
    series_a: pd.Series,
    series_b: pd.Series,
    p_value_threshold: float = 0.05,
    include_spread_series: bool = False,
    precomputed_leg_stationarity: Optional[Dict[str, Tuple[pd.Index, Dict[str, Any]]]] = None,
) -> Optional[CointPairResult]:
    """
    Analyze a single pair of price series for cointegration.

    Args:
        ticker_a: Symbol of asset A (dependent variable)
        ticker_b: Symbol of asset B (independent variable)
        series_a: Price series for asset A
        series_b: Price series for asset B
        p_value_threshold: Cointegration p-value significance threshold
        include_spread_series: Whether to include historical spread data points

    Returns:
        CointPairResult or None if insufficient overlapping data
    """
    # Synchronize price series
    df = pd.DataFrame({"a": series_a, "b": series_b}).dropna()
    if len(df) < MIN_PAIR_OBSERVATIONS:
        return None

    p_a = df["a"].values.astype(float)
    p_b = df["b"].values.astype(float)

    # 1. Engle-Granger Two-Step Test
    try:
        t_stat, p_val, _ = coint(p_a, p_b)
        engle_granger_tstat = float(t_stat)
        engle_granger_pvalue = float(p_val)
    except ValueError as e:
        if (
            "x is constant" in str(e)
            and np.all(p_a > 0.0)
            and np.ptp(p_a) == 0.0
            and np.ptp(p_b) > 0.0
        ):
            # A positive constant leg vs a varying leg is not collinear; newer
            # statsmodels raises in adfuller on the identically-zero residual
            # instead of returning a finite non-cointegrated p-value.
            engle_granger_tstat = 0.0
            engle_granger_pvalue = 1.0
        else:
            logger.debug(f"Engle-Granger error for {ticker_a}-{ticker_b}: {e}")
            return None
    except Exception as e:
        logger.debug(f"Engle-Granger error for {ticker_a}-{ticker_b}: {e}")
        return None

    # 1a. A verdict the test itself declines to stand behind.
    #
    # `coint` does not raise on collinear legs - it WARNS
    # (`CollinearityWarning`, "y0 and y1 are (almost) perfectly colinear.
    # Cointegration test is not reliable in this case") and returns, on that
    # same branch, a t-statistic that is hardcoded there:
    #
    #     if res_co.rsquared < 1 - 100 * SQRTEPS:
    #         res_adf = adfuller(...)
    #     else:
    #         warnings.warn(..., CollinearityWarning)
    #         res_adf = (-np.inf,)
    #
    # so the warning and a non-finite statistic are not two symptoms of one
    # condition - they are one condition read off two channels, and reading it
    # off the return value is how you avoid touching the warning at all. The
    # `except` above can never see it, because a warning is not an exception.
    #
    # What it cost when it was published: `p` is `cdf(-inf)` = 0.0, which is
    # the strongest possible reading of "strongly cointegrated" and the exact
    # opposite of the truth. The regression residual is identically zero, so
    # there is no sampling distribution to compare against and the test has no
    # answer. `bool(0.0 < p_value_threshold)` then published the pair as
    # cointegrated on a statistic its own author called unreliable.
    #
    # Refused, never repaired. Clipping `-inf` to a large finite number
    # publishes a statistic the test never computed; writing `0.0` publishes a
    # finite one that reads as an ordinary measurement. Both are the same
    # defect in different clothes, and a refusal is the answer this module
    # already gives when it cannot measure something (`MIN_PAIR_OBSERVATIONS`
    # above). `CointPairResult.is_cointegrated` is a required `bool`, so a pair
    # with no valid verdict has no representable payload at all - which is why
    # this is a `None` rather than a new signal head.
    #
    # The warning is NOT suppressed: it still reaches the caller, because a
    # silent refusal is how a reader cannot tell a vanished pair from one that
    # was never scanned.
    if not (_is_real(engle_granger_tstat) and _is_real(engle_granger_pvalue)):
        logger.debug(
            f"Engle-Granger declined to answer for {ticker_a}-{ticker_b}: "
            f"tstat={engle_granger_tstat!r} pvalue={engle_granger_pvalue!r} is not "
            f"a finite measurement (collinear legs make statsmodels return -inf "
            f"with p=0.0, and warn that the result is not reliable). Refusing "
            f"rather than publishing a statistic the test disowns."
        )
        return None

    is_coint = bool(engle_granger_pvalue < p_value_threshold)

    # 1b. The precondition the verdict above is read against. Measured on
    # log(price) - prices are non-stationary by construction, so the LEVEL is
    # not the object of the test - and on the same index-aligned window the
    # Engle-Granger regression just used, so the two verdicts are about the
    # same sample. This runs whether or not Engle-Granger was positive, so a
    # negative pair also carries its legs' stationarity rather than leaving the
    # reader to assume it was checked.
    cached_a = (
        precomputed_leg_stationarity.get(ticker_a)
        if precomputed_leg_stationarity is not None
        else None
    )
    if cached_a is not None and df.index.equals(cached_a[0]):
        stationarity_leg_a = dict(cached_a[1])
    else:
        stationarity_leg_a = assess_leg_stationarity(p_a, ticker_a)

    cached_b = (
        precomputed_leg_stationarity.get(ticker_b)
        if precomputed_leg_stationarity is not None
        else None
    )
    if cached_b is not None and df.index.equals(cached_b[0]):
        stationarity_leg_b = dict(cached_b[1])
    else:
        stationarity_leg_b = assess_leg_stationarity(p_b, ticker_b)
    stationarity_gate = assess_pair_stationarity(stationarity_leg_a, stationarity_leg_b)

    # 2. OLS Hedge Ratio (beta) and Intercept (alpha): P_A = alpha + beta * P_B + epsilon
    try:
        # np.polyfit(p_b, p_a, 1) returns [beta, alpha]
        beta, alpha = np.polyfit(p_b, p_a, 1)
        beta = float(beta)
        alpha = float(alpha)
    except Exception as e:
        logger.debug(f"OLS hedge ratio error for {ticker_a}-{ticker_b}: {e}")
        return None

    # The hedge ratio is the one figure that SIZES a directive, so it is the
    # last one that may not be a fabrication. `np.polyfit` does not raise on a
    # degenerate fit - it warns and returns `nan` - and the float() casts above
    # would carry that straight into the payload and into the f-strings that
    # render `hedge_ratio_beta` into `signal`. Same rule, same refusal: not
    # measurable means not published.
    if not (_is_real(beta) and _is_real(alpha)):
        logger.debug(
            f"OLS hedge ratio is not finite for {ticker_a}-{ticker_b}: "
            f"beta={beta!r} alpha={alpha!r}. Refusing."
        )
        return None

    # 2b. Standard errors for that regression. The slope drives a TRADE: a
    # directive says how many units of B to short per unit of A, and a slope
    # published with no standard error gives that instruction false precision.
    # `np.polyfit(..., cov=True)` returns the covariance of [slope, intercept]
    # scaled by the residual variance, so the diagonal is the OLS variance of
    # each coefficient with df = n - 2. Unmeasurable is None, never 0.0.
    beta_std_error: Optional[float] = None
    alpha_std_error: Optional[float] = None
    hedge_regression_observations: Optional[int] = None
    hedge_regression_std_error_basis: Optional[str] = None
    try:
        _n = int(len(p_b))
        if _n > 2:
            _hac_lags = kpss_bandwidth(_n)
            _x = sm.add_constant(p_b, has_constant="add")
            _ols_hac = sm.OLS(p_a, _x).fit(
                cov_type="HAC",
                cov_kwds={"maxlags": _hac_lags},
            )
            _bse = np.asarray(_ols_hac.bse, dtype=float)
            if (
                _bse.size == 2
                and np.all(np.isfinite(_bse))
                and float(_bse[0]) >= 0.0
                and float(_bse[1]) >= 0.0
            ):
                alpha_std_error = float(_bse[0])
                beta_std_error = float(_bse[1])
                hedge_regression_observations = _n
                hedge_regression_std_error_basis = (
                    f"ols_hac_newey_west_bartlett_maxlags_{_hac_lags}"
                )
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug(f"OLS HAC hedge ratio SE unavailable for {ticker_a}-{ticker_b}: {exc}")

    # 3. Spread time series: z_t = P_A - (alpha + beta * P_B)
    spread = p_a - (alpha + beta * p_b)

    # 4. Johansen Rank Test
    johansen_coint = test_johansen_cointegration(p_a, p_b)

    # 5. Ornstein-Uhlenbeck Mean-Reversion Parameters
    theta, half_life = compute_ou_parameters(spread)

    # 6. Current Spread Z-Score
    spread_mean = float(np.mean(spread))
    spread_std = float(np.std(spread, ddof=1)) if len(spread) > 1 else 0.0
    current_zscore: Optional[float] = None
    if spread_std > 1e-8:
        current_zscore = round(float((spread[-1] - spread_mean) / spread_std), 4)

    # 7. Trading Signal — gated on cointegration: a z-score extreme on a
    # non-cointegrated pair (p >= threshold) is spurious mean-reversion, not
    # a trade. Such pairs render "Not cointegrated" downstream.
    #
    # A single pair is not a trade either. This function cannot see how many
    # tests the surrounding scan ran, so it stops at the rungs it has the
    # evidence for and never names a position; `scan_pairs` re-derives the
    # string through `apply_signal_directives` once the family size is known.
    last_p_a = float(p_a[-1])
    last_p_b = float(p_b[-1])

    if not is_coint:
        signal = SIGNAL_NOT_COINTEGRATED
    elif stationarity_gate["verdict"] in (
        STATIONARITY_GATE_SPURIOUS,
        STATIONARITY_GATE_UNRESOLVED,
    ):
        # `build_pair_signal` owns this rung so the scan's re-derivation and the
        # single-pair string can never disagree; calling it here keeps the
        # published string and the payload's own gate field from diverging.
        signal = build_pair_signal(
            CointPairResult(
                ticker_a=ticker_a,
                ticker_b=ticker_b,
                engle_granger_pvalue=engle_granger_pvalue,
                engle_granger_tstat=engle_granger_tstat,
                is_cointegrated=True,
                hedge_ratio_beta=beta,
                intercept_alpha=alpha,
                johansen_cointegrated=johansen_coint,
                last_price_a=last_p_a,
                last_price_b=last_p_b,
                signal=SIGNAL_NEUTRAL,
                stationarity_gate=stationarity_gate,
            ),
            family_alpha=p_value_threshold,
            comparisons_made=1,
        )
    elif johansen_coint is None:
        # The diagnostic did not answer. It blocks like a conflict does, but
        # it is not one: no second verdict exists to conflict with the
        # decision, and saying "the two tests conflict" here would report a
        # computation failure as an empirical disagreement.
        signal = (
            f"{SIGNAL_DIAGNOSTIC_UNAVAILABLE} (engle_granger p="
            f"{engle_granger_pvalue:.6f} < {p_value_threshold:g} declared this "
            f"pair cointegrated, but the johansen diagnostic produced no "
            f"verdict - the statistic was not computable, so there is no "
            f"second test to agree or disagree with. This is a statement "
            f"about the computation, not about the pair: the two tests did "
            f"not conflict, because only one of them answered. No direction "
            f"is published.)"
        )
    elif not johansen_coint:
        # The diagnostic contradicts the decision. Publishing a direction here
        # is the SI-1 defect: two tests of different nulls disagreeing is a
        # contested result, and the payload already carries the flag that says
        # so. Naming a trade anyway is what the gate removes.
        signal = (
            f"{SIGNAL_CONTESTED} (engle_granger p="
            f"{engle_granger_pvalue:.6f} < {p_value_threshold:g} declared this "
            f"pair cointegrated, johansen_cointegrated=False, so the "
            f"two tests conflict; a contested pair is not a trade and no "
            f"direction is published.)"
        )
    elif beta <= 0.0:
        # No leg names in a withheld string: a consumer that greps for a
        # position-naming token must not find one here.
        signal = (
            f"{SIGNAL_NON_DIRECTIONAL} (hedge_ratio_beta={beta:.6f} is not "
            f"positive, so a long/short position on these two legs would be "
            f"the wrong sign of position rather than the wrong size; no "
            f"direction is published.)"
        )
    elif current_zscore is None or abs(current_zscore) < SIGNAL_ZSCORE_THRESHOLD:
        signal = SIGNAL_NEUTRAL
    else:
        signal = (
            f"{SIGNAL_CORRECTION_PENDING} (spread z={current_zscore:+.4f} is "
            f"past +/-{SIGNAL_ZSCORE_THRESHOLD:g} and both tests agree, but a "
            f"single pair analysis cannot apply the {MULTIPLICITY_CORRECTION} "
            f"correction for the scan it belongs to, so no direction is "
            f"published here.)"
        )

    # 8. Optional Spread Series
    spread_points = None
    if include_spread_series:
        spread_points = []
        dates = df.index
        # Withheld, exactly as the headline above is. A spread with no
        # dispersion has no denominator, so `(s - mean) / std` is not a number
        # this module is able to compute - and `0.0` says "this point sits
        # exactly at the mean", which is a claim about the market that a
        # degenerate input cannot support. The headline at step 6 already
        # publishes `None` for the same spread; publishing `0.0` per point
        # while the headline withholds is the module contradicting itself
        # inside one payload, and the series is the field a chart draws, so it
        # is the one that has to agree.
        #
        # `Optional[float]` is representable all the way out: the series is
        # typed `List[Dict[str, Any]]` and `_carries_non_finite` passes a
        # non-numeric leaf through by design, so the `None` is both
        # serialisable and invisible to that guard. Note the shape is unchanged
        # - the key is still present, holding nothing - so a consumer reading
        # `point["zscore"]` cannot raise on an absent key it used to read.
        for dt, s_val in zip(dates, spread):
            d_str = dt.strftime("%Y-%m-%d") if hasattr(dt, "strftime") else str(dt)[:10]
            z_val: Optional[float] = (
                round(float((s_val - spread_mean) / spread_std), 4)
                if spread_std > 1e-8
                else None
            )
            spread_points.append({
                "date": d_str,
                "spread": round(float(s_val), 4),
                "zscore": z_val,
            })

    def _date_text(value: Any) -> Optional[str]:
        if isinstance(value, (int, float, np.integer, np.floating)):
            return None
        try:
            parsed = pd.Timestamp(value)
            if pd.isna(parsed):
                return None
            return parsed.strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError):
            return None

    overlap_start = _date_text(df.index[0])
    overlap_end = _date_text(df.index[-1])
    result = CointPairResult(
        ticker_a=ticker_a,
        ticker_b=ticker_b,
        engle_granger_pvalue=round(engle_granger_pvalue, 6),
        engle_granger_tstat=round(engle_granger_tstat, 4),
        is_cointegrated=is_coint,
        hedge_ratio_beta=round(beta, 6),
        intercept_alpha=round(alpha, 4),
        hedge_ratio_beta_std_error=(
            round(beta_std_error, 6) if beta_std_error is not None else None
        ),
        intercept_alpha_std_error=(
            round(alpha_std_error, 6) if alpha_std_error is not None else None
        ),
        hedge_regression_observations=hedge_regression_observations,
        hedge_regression_std_error_basis=hedge_regression_std_error_basis,
        ou_half_life_days=half_life,
        ou_reversion_speed_theta=theta,
        current_spread_zscore=current_zscore,
        johansen_cointegrated=johansen_coint,
        last_price_a=round(last_p_a, 2),
        last_price_b=round(last_p_b, 2),
        observation_date_a=overlap_end,
        observation_date_b=overlap_end,
        overlap_start=overlap_start,
        overlap_end=overlap_end,
        overlap_observations=len(df),
        price_basis="adjusted_close_when_available",
        signal=signal,
        spread_series=spread_points,
        # Engle-Granger decided `is_cointegrated`; Johansen is diagnostic only,
        # so a disagreement is reported rather than acted on.
        decision_test=DECISION_TEST,
        johansen_role=JOHANSEN_ROLE,
        # None in, None out. `bool(None == False)` would be True, publishing
        # agreement for a diagnostic that produced no verdict at all.
        johansen_agrees_with_decision=(
            None if johansen_coint is None else bool(johansen_coint == is_coint)
        ),
        # `is_cointegrated` above is unchanged: the p-value the test returned is
        # still the p-value it returned. What the legs are made of travels
        # beside it, because that is what decides whether the number is
        # evidence of a relationship or an artefact of two stationary series.
        stationarity_leg_a=stationarity_leg_a,
        stationarity_leg_b=stationarity_leg_b,
        stationarity_gate=stationarity_gate,
    )

    # 9. Nothing non-finite is published, whatever produced it.
    #
    # The specific guards above - the Engle-Granger statistic at 1a, the hedge
    # ratio at 2 - each cover the one field whose failure they were written for,
    # and this covers the rest: the OU parameters, the z-score, the spread
    # points, and any nested per-leg p-value. `_carries_non_finite` walks the
    # built payload rather than a hand-listed tuple of locals, so a field added
    # later is covered by construction instead of by remembering to list it.
    #
    # Why this is a refusal and not a scrub: `-inf` and `nan` are not JSON.
    # `json.dumps` emits them as bare `-Infinity` / `NaN` by default, which RFC
    # 8259 does not allow, so a strict parser (`JSON.parse`) throws on the whole
    # response rather than skipping one field - one pair's statistic takes down
    # every pair's data. Substituting a finite stand-in would hide that behind a
    # number that looks measured. The module's rule stands: a refusal is a valid
    # answer, a fabricated number is the defect.
    if _carries_non_finite(result.model_dump()):
        logger.debug(
            f"Refusing to publish {ticker_a}-{ticker_b}: the payload carries a "
            f"non-finite figure. A NaN or infinity cannot cross the wire as JSON, "
            f"so this pair is dropped rather than published unparseable."
        )
        return None

    return result


class CointegrationService:
    """
    Service for Cointegration scanning, parameter estimation, and caching.
    """

    def __init__(
        self,
        db_session: Optional[AsyncSession] = None,
        cache_service: Optional[CacheService] = None,
    ):
        self.db = db_session
        self.cache_service = cache_service

    async def _get_cached_pair(
        self,
        ticker_a: str,
        ticker_b: str,
        last_date: str,
        p_value_threshold: float = 0.05,
        include_spread_series: bool = False,
        lookback_days: Optional[int] = None,
        history_coverage: Optional[str] = None,
        cache_generation: Optional[int] = None,
    ) -> Optional[CointPairResult]:
        """Check in-memory cache and DB cache for computed pair result"""
        if cache_generation is not None and not cache_generation_is_current(cache_generation):
            return None
        cache_key = _mem_cache_key(
            ticker_a,
            ticker_b,
            last_date,
            p_value_threshold,
            include_spread_series,
            lookback_days=lookback_days,
            history_coverage=history_coverage,
        )

        # 1. In-memory check
        if cache_key in _IN_MEMORY_COINT_CACHE:
            if cache_generation is not None and not cache_generation_is_current(cache_generation):
                return None
            ts, data = _IN_MEMORY_COINT_CACHE[cache_key]
            if (
                _utcnow() - ts < timedelta(hours=CACHE_TTL_HOURS)
                and self._cached_pair_satisfies_contract(data)
            ):
                try:
                    hit = with_test_role_metadata(CointPairResult(**data))
                except Exception:
                    pass
                else:
                    # LRU: a pair that was just served is the one least likely
                    # to be worth evicting. Promotion happens only on the
                    # return path, so a row the contract gate rejects does not
                    # renew its own lease on the cache.
                    _IN_MEMORY_COINT_CACHE.move_to_end(cache_key)
                    return hit

        # 2. Database check
        if self.cache_service is not None:
            try:
                db_ticker, metric_name = _db_cache_keys(
                    ticker_a,
                    ticker_b,
                    last_date,
                    p_value_threshold,
                    include_spread_series,
                    lookback_days=lookback_days,
                    history_coverage=history_coverage,
                )
                cached = await self.cache_service.get_cached_analytics(
                    ticker=db_ticker,
                    metric_name=metric_name,
                )
                if cached and cached.get("model_params"):
                    pair_data = cached["model_params"]
                    if pair_data.get("ticker_a") == ticker_a and pair_data.get("ticker_b") == ticker_b and self._cached_pair_satisfies_contract(pair_data):
                        # Rows written by older builds carry none of the
                        # role/depth fields; every one of them is Optional, so
                        # the load still succeeds and the roles are backfilled
                        # from the engine constants.
                        res = with_test_role_metadata(CointPairResult(**pair_data))
                        if cache_generation is not None and not cache_generation_is_current(cache_generation):
                            return None
                        _store_coint_cache_entry(cache_key, (_utcnow(), pair_data))
                        return res
            except Exception as e:
                logger.debug(f"DB cache read error: {e}")

        return None

    @staticmethod
    def _cached_pair_satisfies_contract(pair_data: Any) -> bool:
        """Is a cached row able to answer the CURRENT contract?

        A cache entry that predates a newly-required field is not a usable cache
        entry. The role/depth fields could be backfilled from engine constants
        because they are declarations; a standard error cannot, because it is a
        MEASUREMENT that needs the return series. So a row missing one is treated
        as a miss and recomputed rather than served with the uncertainty silently
        absent -- otherwise the cache launders a contract hole into the artifact
        and the omission is indistinguishable from a deliberate `not_computed`.

        The stationarity gate is the same kind of measurement and the same rule.
        A row written before the gate existed carries no ADF or KPSS verdict, and
        `build_pair_signal` reads an absent gate as "not recorded" rather than as
        a pass - so serving it would publish a directive the gate was supposed to
        have stopped, for up to `CACHE_TTL_HOURS` after a deploy, and the only
        trace would be a pair with no stationarity field on it.
        """
        if not isinstance(pair_data, dict):
            return False
        if pair_data.get("hedge_ratio_beta_std_error") is None:
            return False
        # The pair-level gate, and both legs' verdicts, are all measurements.
        # Membership is checked against the published vocabulary rather than
        # mere truthiness: a row whose verdict this build does not recognise is
        # a row it cannot reason about, and "I could not parse it" must not
        # reach a published payload as a gate that did not fire.
        gate = pair_data.get("stationarity_gate")
        if not isinstance(gate, dict) or gate.get("verdict") not in (
            STATIONARITY_GATE_PASSED,
            STATIONARITY_GATE_SPURIOUS,
            STATIONARITY_GATE_UNRESOLVED,
        ):
            return False
        for leg in ("stationarity_leg_a", "stationarity_leg_b"):
            if not isinstance(pair_data.get(leg), dict):
                return False
            if pair_data[leg].get("verdict") not in (
                STATIONARITY_I1,
                STATIONARITY_STATIONARY,
                STATIONARITY_UNDETERMINED,
            ):
                return False
        # A non-finite figure is the same class of defect as a missing
        # measurement, and this row shape is exactly what a build BEFORE the
        # collinearity refusal wrote: `engle_granger_tstat = -inf` with
        # `is_cointegrated = True`, cached and then re-served. Serving it would
        # republish the precise verdict `analyze_pair_cointegration` now refuses
        # to produce - for up to CACHE_TTL_HOURS in memory, and until
        # `last_date` rolls over in the DB, which for a same-day rescan is
        # never. Recomputing it now yields no row at all, so a miss here costs
        # nothing and a hit would cost a wrong answer.
        #
        # Checked on the row rather than by bumping `COINT_CONTRACT_VERSION`,
        # deliberately: a bump invalidates every cached pair in the book and
        # forces a full rescan, whereas the rows that are actually wrong are
        # exactly the ones carrying a non-finite figure, and those are the ones
        # this drops.
        if _carries_non_finite(pair_data):
            return False
        try:
            return int(pair_data.get("hedge_regression_observations") or 0) > 2
        except (TypeError, ValueError):
            return False

    async def _set_cached_pair(
        self,
        ticker_a: str,
        ticker_b: str,
        last_date: str,
        result: CointPairResult,
        p_value_threshold: float = 0.05,
        include_spread_series: bool = False,
        lookback_days: Optional[int] = None,
        history_coverage: Optional[str] = None,
        cache_generation: Optional[int] = None,
    ) -> None:
        """Store pair result in memory and DB cache.

        ``cache_generation`` is captured before the expensive pair analysis;
        a purge/source switch that advances the token makes this late write
        stale instead of repopulating a cleared memo.
        """
        if cache_generation is not None and not cache_generation_is_current(cache_generation):
            return
        cache_key = _mem_cache_key(
            ticker_a,
            ticker_b,
            last_date,
            p_value_threshold,
            include_spread_series,
            lookback_days=lookback_days,
            history_coverage=history_coverage,
        )
        pair_dict = result.model_dump() if hasattr(result, "model_dump") else result.dict()

        # 1. In-memory store
        if cache_generation is not None and not cache_generation_is_current(cache_generation):
            return
        _store_coint_cache_entry(cache_key, (_utcnow(), pair_dict))
        # TTL sweep: drop expired entries on every write (cache is
        # per-key-per-day-per-params, so long-running scanners grow it otherwise).
        # The SIZE ceiling lives in `_store_coint_cache_entry` above - this
        # sweep cannot stand in for it, because nothing here is expired until
        # a full `CACHE_TTL_HOURS` after it was written.
        now = _utcnow()
        stale = [k for k, (ts, _) in _IN_MEMORY_COINT_CACHE.items()
                 if now - ts >= timedelta(hours=CACHE_TTL_HOURS)]
        for k in stale:
            _IN_MEMORY_COINT_CACHE.pop(k, None)

        # 2. Database store
        if cache_generation is not None and not cache_generation_is_current(cache_generation):
            return
        if self.cache_service is not None:
            try:
                db_ticker, metric_name = _db_cache_keys(
                    ticker_a,
                    ticker_b,
                    last_date,
                    p_value_threshold,
                    include_spread_series,
                    lookback_days=lookback_days,
                    history_coverage=history_coverage,
                )
                await self.cache_service.set_cached_analytics(
                    ticker=db_ticker,
                    metric_name=metric_name,
                    metric_value=float(result.engle_granger_pvalue),
                    calculation_date=_utcnow(),
                    model_params=pair_dict,
                )
            except Exception as e:
                logger.debug(f"DB cache write error: {e}")

    def pre_screen_pairs(
        self,
        price_data: Dict[str, pd.Series],
        max_half_life: float = 60.0,
        adf_t_threshold: float = -2.0,
        adf_lags: int = 0,
    ) -> List[Dict[str, Any]]:
        """Fast Rust-accelerated rayon parallel OLS + OU half-life + DF pre-screen."""
        return batch_screen_cointegration_pairs(
            price_data,
            max_half_life=max_half_life,
            adf_t_threshold=adf_t_threshold,
            adf_lags=adf_lags,
        )

    async def scan_pairs(
        self,
        price_data: Dict[str, pd.Series],
        p_value_threshold: float = 0.05,
        max_half_life: Optional[int] = 60,
        include_spread_series: bool = False,
        lookback_days: Optional[int] = None,
        use_rust_prefilter: bool = False,
        prefilter_adf_t_threshold: float = -2.0,
    ) -> CointScannerResponse:
        """
        Scan all pairwise combinations in the universe for cointegration.

        Args:
            price_data: Dictionary mapping ticker to close price pd.Series
            p_value_threshold: Maximum Engle-Granger p-value for cointegration
            max_half_life: Optional maximum OU half-life filter in trading days
            include_spread_series: Whether to include historical spread data
            lookback_days: Optional requested lookback; actual pair coverage is
                also fingerprinted so sliced histories cannot share results.

        Returns:
            CointScannerResponse with scanned & cointegrated pair metrics
        """
        tickers = sorted([t for t in price_data.keys() if price_data[t] is not None and not price_data[t].empty])
        n = len(tickers)
        # Per-ticker depth, measured once and published so an uneven universe
        # (young ETF next to decade-old stocks) is visible in the contract
        # rather than hidden behind a single "how much data" impression.
        ticker_observations = usable_observations_by_ticker(price_data)
        thin_tickers = shallow_tickers(ticker_observations)

        if n < 2:
            return CointScannerResponse(
                as_of=_utcnow().strftime("%Y-%m-%d"),
                latest_observation_date=None,
                as_of_semantics="latest_available_observation",
                universe_size=n,
                scanned_pairs_count=0,
                analyzed_pairs_count=0,
                cointegrated_pairs_count=0,
                returned_pairs_count=0,
                returned_cointegrated_pairs_count=0,
                returned_non_cointegrated_pairs_count=0,
                data_status="unavailable",
                test_roles=dict(TEST_ROLES),
                usable_observations_by_ticker=ticker_observations,
                minimum_pair_observations=MIN_PAIR_OBSERVATIONS,
                minimum_depth_ratio=MIN_PAIR_DEPTH_RATIO,
                depth_status="unavailable",
                depth_limited_pair_count=0,
                shallow_tickers=thin_tickers,
                pairs=[],
            )

        # Find latest available date across series
        all_dates = []
        for s in price_data.values():
            if s is not None and not s.empty and hasattr(s.index[-1], "strftime"):
                all_dates.append(s.index[-1].strftime("%Y-%m-%d"))
            elif s is not None and not s.empty:
                all_dates.append(str(s.index[-1])[:10])
        as_of_date = max(all_dates) if all_dates else _utcnow().strftime("%Y-%m-%d")

        pair_combinations = list(combinations(tickers, 2))
        # Fence late cache writes if a purge/source switch happens while the
        # pair's statsmodels analysis is running.
        cache_generation = get_cache_generation()
        scanned_count = len(pair_combinations)
        analyzed_count = 0
        all_results: List[CointPairResult] = []

        # Step 1: Check cache sequentially (safe for shared AsyncSession) and
        # partition pairs into cached hits vs uncached compute jobs.
        pair_entries: List[Tuple[str, str, int, str, Optional[CointPairResult]]] = []
        uncached_indices: List[int] = []
        uncached_tickers: set[str] = set()

        for idx, (t1, t2) in enumerate(pair_combinations):
            s1 = price_data[t1]
            s2 = price_data[t2]
            overlap_obs = int(pd.DataFrame({"a": s1, "b": s2}).dropna().shape[0])
            coverage = _history_coverage(s1, s2)

            cached_result = await self._get_cached_pair(
                t1,
                t2,
                as_of_date,
                p_value_threshold,
                include_spread_series,
                lookback_days=lookback_days,
                history_coverage=coverage,
                cache_generation=cache_generation,
            )
            pair_entries.append((t1, t2, overlap_obs, coverage, cached_result))
            if cached_result is None:
                uncached_indices.append(idx)
                if overlap_obs >= MIN_PAIR_OBSERVATIONS:
                    uncached_tickers.add(t1)
                    uncached_tickers.add(t2)

        # Optional Rust parallel OU/ADF pre-filter: narrows uncached pairs to
        # stationary mean-reverting candidates before full statsmodels verification,
        # while still preserving every stationarity/collinearity refusal invariant.
        if use_rust_prefilter and uncached_indices:
            hl_cap = float(max_half_life) if max_half_life is not None else 252.0
            screen_hits = await asyncio.to_thread(
                batch_screen_cointegration_pairs,
                price_data,
                max_half_life=hl_cap,
                adf_t_threshold=prefilter_adf_t_threshold,
            )
            passed_pairs = {(h["ticker_a"], h["ticker_b"]) for h in screen_hits}
            uncached_indices = [
                job_idx
                for job_idx in uncached_indices
                if (pair_entries[job_idx][0], pair_entries[job_idx][1]) in passed_pairs
            ]
            uncached_tickers = {
                t
                for job_idx in uncached_indices
                if pair_entries[job_idx][2] >= MIN_PAIR_OBSERVATIONS
                for t in (pair_entries[job_idx][0], pair_entries[job_idx][1])
            }

        # Step 2: Pre-compute per-ticker leg stationarity ONCE per unique
        # ticker (N calls instead of N*(N-1) calls) when indices are unique.
        # Pair analysis only reuses the cached verdict when its overlap index
        # equals the ticker's full clean index, preserving exact parity on
        # uneven histories.
        max_workers = min(8, max(2, os.cpu_count() or 4))
        sem = asyncio.Semaphore(max_workers)
        precomputed_stationarity: Dict[str, Tuple[pd.Index, Dict[str, Any]]] = {}

        if uncached_tickers:
            async def _compute_leg_stationarity(
                ticker: str,
            ) -> Optional[Tuple[str, pd.Index, Dict[str, Any]]]:
                clean_s = price_data[ticker].dropna()
                if len(clean_s) < MIN_PAIR_OBSERVATIONS or not clean_s.index.is_unique:
                    return None
                async with sem:
                    verdict = await asyncio.to_thread(
                        assess_leg_stationarity,
                        clean_s.to_numpy(dtype=float),
                        ticker,
                    )
                return ticker, clean_s.index, verdict

            leg_results = await asyncio.gather(
                *(_compute_leg_stationarity(t) for t in sorted(uncached_tickers))
            )
            for leg_item in leg_results:
                if leg_item is not None:
                    ticker_k, clean_idx, verdict_dict = leg_item
                    precomputed_stationarity[ticker_k] = (clean_idx, verdict_dict)

        # Step 3: Evaluate uncached candidate pairs concurrently under bounded
        # semaphore while preserving deterministic pair_combinations ordering.
        computed_by_idx: Dict[int, Optional[CointPairResult]] = {}
        if uncached_indices:
            async def _compute_pair(job_idx: int) -> Tuple[int, Optional[CointPairResult]]:
                t1, t2, _ov, _cov, _cached = pair_entries[job_idx]
                async with sem:
                    _ap_kwargs = {
                        "ticker_a": t1,
                        "ticker_b": t2,
                        "series_a": price_data[t1],
                        "series_b": price_data[t2],
                        "p_value_threshold": p_value_threshold,
                        "include_spread_series": include_spread_series,
                    }
                    if "precomputed_leg_stationarity" in inspect.signature(analyze_pair_cointegration).parameters:
                        _ap_kwargs["precomputed_leg_stationarity"] = precomputed_stationarity
                    res = await asyncio.to_thread(
                        analyze_pair_cointegration,
                        **_ap_kwargs,
                    )
                return job_idx, res

            pair_outputs = await asyncio.gather(
                *(_compute_pair(job_idx) for job_idx in uncached_indices)
            )
            for job_idx, pair_res in pair_outputs:
                computed_by_idx[job_idx] = pair_res

        # Step 4: Reassemble in deterministic pair_combinations order and write
        # newly computed results to cache sequentially.
        for idx, (t1, t2, overlap_obs, coverage, cached_result) in enumerate(pair_entries):
            if cached_result is not None:
                analyzed_count += 1
                all_results.append(cached_result)
                continue

            pair_res = computed_by_idx.get(idx)
            if pair_res is not None:
                analyzed_count += 1
                await self._set_cached_pair(
                    t1,
                    t2,
                    as_of_date,
                    pair_res,
                    p_value_threshold,
                    include_spread_series,
                    lookback_days=lookback_days,
                    history_coverage=coverage,
                    cache_generation=cache_generation,
                )
                all_results.append(pair_res)
            elif overlap_obs >= MIN_PAIR_OBSERVATIONS:
                # Pair had enough overlap to enter Engle-Granger (e.g., refused
                # as collinear), so it remains in the tested family; pairs
                # skipped for < MIN_PAIR_OBSERVATIONS overlap are excluded.
                analyzed_count += 1

        # Filter and rank pairs
        # Primary rank: cointegrated first, then ascending p-value
        def rank_key(p: CointPairResult) -> Tuple[int, float]:
            return (0 if p.is_cointegrated else 1, p.engle_granger_pvalue)

        sorted_pairs = sorted(all_results, key=rank_key)

        # max_half_life: a cointegrated pair with missing/oversized OU half-life
        # is filtered OUT of pairs (and the count) so the response invariant
        # count == sum(p.is_cointegrated for p in pairs) holds. Non-cointegrated
        # pairs remain listed (they are never counted).
        def half_life_ok(p: CointPairResult) -> bool:
            if max_half_life is None:
                return True
            return p.ou_half_life_days is not None and p.ou_half_life_days <= max_half_life

        kept_pairs = [
            p for p in sorted_pairs
            if (not p.is_cointegrated) or half_life_ok(p)
        ]
        cointegrated_count = sum(1 for p in kept_pairs if p.is_cointegrated)

        returned_cointegrated = sum(1 for pair in kept_pairs if pair.is_cointegrated)
        returned_universe = {
            ticker
            for pair in kept_pairs
            for ticker in (pair.ticker_a, pair.ticker_b)
        }

        # Pair depth: the reference is the deepest OVERLAP actually analyzed in
        # this scan (a cached pair reports the same overlap it was computed
        # on, so fresh and cached results are treated identically). A pair that
        # clears the absolute gate but covers materially less of that window
        # is published as `partial` instead of silently passing as complete.
        measured_overlaps = [
            int(pair.overlap_observations)
            for pair in kept_pairs
            if isinstance(pair.overlap_observations, int)
            and not isinstance(pair.overlap_observations, bool)
        ]
        reference_overlap = max(measured_overlaps) if measured_overlaps else None
        depths = [
            assess_pair_depth(pair.overlap_observations, reference_overlap)
            for pair in kept_pairs
        ]
        depth_status, depth_limited_count = summarize_pair_depth(depths)
        pairs_with_depth = [
            pair.model_copy(
                update={
                    "depth_ratio": depths[index]["depth_ratio"],
                    "depth_status": depths[index]["status"],
                }
            )
            for index, pair in enumerate(kept_pairs)
        ]

        # The family is every test the scan RAN, not every row it delivered:
        # `max_half_life` and the depth gates can drop rows after the test, and
        # a correction computed from the survivors would loosen as rows are
        # filtered. Re-derive every `signal` with that family attached so a
        # directive can only be published on a pair whose p-value survives the
        # correction over all `scanned_count` simultaneous tests.
        pairs_with_depth = apply_signal_directives(
            pairs_with_depth,
            family_alpha=p_value_threshold,
            comparisons_made=analyzed_count,
        )

        unpairable = sorted(set(tickers) - returned_universe)
        return CointScannerResponse(
            as_of=as_of_date,
            latest_observation_date=as_of_date,
            as_of_semantics="latest_available_observation",
            universe_size=n,
            requested_universe_size=n,
            scanned_pairs_count=scanned_count,
            analyzed_pairs_count=analyzed_count,
            cointegrated_pairs_count=cointegrated_count,
            returned_pairs_count=len(pairs_with_depth),
            returned_cointegrated_pairs_count=returned_cointegrated,
            returned_non_cointegrated_pairs_count=len(pairs_with_depth) - returned_cointegrated,
            unpairable_tickers=unpairable,
            # Depth-limited pairs are real results on thin history, so the
            # section reports `partial` rather than `complete`.
            data_status=(
                "partial"
                if (unpairable or depth_status != "available")
                else "available"
            ),
            usable_observations_by_ticker=ticker_observations,
            minimum_pair_observations=MIN_PAIR_OBSERVATIONS,
            minimum_depth_ratio=MIN_PAIR_DEPTH_RATIO,
            reference_pair_observations=reference_overlap,
            depth_status=depth_status,
            depth_limited_pair_count=depth_limited_count,
            shallow_tickers=thin_tickers,
            test_roles=dict(TEST_ROLES),
            pairs=pairs_with_depth,
        )


def compute_fast_cointegration_spread(
    series_y: np.ndarray | list[float],
    series_x: np.ndarray | list[float],
) -> Optional[Dict[str, Any]]:
    """Rust-accelerated OLS cointegration spread & Dickey-Fuller t-stat screener.

    Returns ``None`` on collinear, constant, non-finite, or undersized inputs.
    """
    from app.services import rust_accel

    y_list = [float(v) for v in series_y]
    x_list = [float(v) for v in series_x]
    res = rust_accel.ols_cointegration_spread(y_list, x_list)
    if res is None:
        return None
    alpha, beta, residuals, r_squared, adf_t_stat = res
    return {
        "alpha": float(alpha),
        "beta": float(beta),
        "residuals": [float(r) for r in residuals],
        "r_squared": float(r_squared),
        "adf_t_stat": float(adf_t_stat),
    }


def batch_screen_cointegration_pairs(
    price_data: Dict[str, pd.Series],
    max_half_life: float = 60.0,
    adf_t_threshold: float = -2.86,
    adf_lags: int = 0,
) -> List[Dict[str, Any]]:
    """Rust-accelerated rayon parallel OLS + OU half-life + DF pre-screener.

    Aligns positive close prices into a `(T, N)` log-price matrix and screens
    all `N*(N-1)/2` pairs via `rust_accel.batch_ou_adf_screen`. Non-positive or
    non-finite prices are masked to `NaN` so collinear/zero-variance/degenerate
    pairs are skipped cleanly with zero NaN leakage.
    """
    from app.services import rust_accel

    tickers = sorted(
        t for t, s in price_data.items() if s is not None and not s.empty
    )
    if len(tickers) < 2:
        return []

    aligned = pd.concat(
        {t: pd.to_numeric(price_data[t], errors="coerce") for t in tickers},
        axis=1,
    )
    vals = aligned.to_numpy(dtype=np.float64, copy=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        log_prices = np.where(np.isfinite(vals) & (vals > 0.0), np.log(vals), np.nan)

    candidates = rust_accel.batch_ou_adf_screen(
        log_prices,
        max_half_life=float(max_half_life),
        adf_t_threshold=float(adf_t_threshold),
        adf_lags=int(adf_lags),
    )
    return [
        {
            "ticker_a": tickers[i],
            "ticker_b": tickers[j],
            "beta": float(beta),
            "half_life": float(half_life),
            "adf_t": float(adf_t),
        }
        for (i, j, beta, half_life, adf_t) in candidates
    ]
