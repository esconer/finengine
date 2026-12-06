"""Shared empty-book concentration contract constants.

Retained as a constants-only module because external test suites
(test_wave2_transition, test_v3_routes_concentration_liquidity,
test_coverage_analytics_extended, test_bug_sweep_2026_09) import these tuples.
"""

from __future__ import annotations

WITHHELD_ON_AN_EMPTY_BOOK = (
    "largest_position",
    "top_3",
    "top_5",
    "top_10",
    "herfindahl_index",
    "effective_positions",
    "diversification_score",
    "diversification_ratio",
    "gini_coefficient",
)

ZERO_VALUED_ON_AN_EMPTY_BOOK = (
    "n_holdings",
    "by_sector_total",
    "by_sector_published_total",
)