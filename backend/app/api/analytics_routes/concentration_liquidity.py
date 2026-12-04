"""Concentration, liquidity, and liquidity-limits analytics sub-router."""

import asyncio
from datetime import timedelta
from typing import Any, Dict, Mapping, Optional

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    AnalyticsEngine,
    DataService,
    PortfolioPosition,
    ProviderError,
    get_analytics_engine,
    get_data_service,
    get_db_session,
)

router = APIRouter()


@router.get("/concentration")
async def get_concentration_metrics(
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """
    Get portfolio concentration metrics
    """
    try:
        # Actual DB positions
        weights = await _core._load_portfolio_allocation(db)
        requested_tickers = await _core._load_portfolio_tickers(db)
        if not weights:
            return {
                # The same refusal `herfindahl_index` below was given, and for
                # the same reason - the reason is recorded below. These four are
                # not merely unmeasured on this branch, they are OUT OF RANGE on
                # any book the measured branch can measure: the engine filters
                # weights to finite, strictly positive values and normalizes
                # them before summing, so the largest weight and the 3-, 5- and
                # 10-weight sums are each strictly > 0, and `top_10` publishes
                # the engine's OWN 1.0 whenever the book has fewer than ten
                # holdings - i.e. most books. A 0.0 here does not sit beside a
                # real reading; it CONTRADICTS the commonest one.
                "largest_position": None,
                "top_3": None,
                "top_5": None,
                "top_10": None,
                # The same refusal the engine's own no-book shape publishes, and
                # for the same reason: HHI = sum(w_i^2) >= 1/n is strictly
                # positive for every NON-EMPTY book, so 0.0 is not a value any
                # book can produce. It is a THIRD value in a field whose only two
                # real values are 1.0 (one holding) and 0.25 (four equal
                # holdings), so a reader has to consult `n_holdings` to learn
                # which of the three they are looking at - and every consumer
                # reads the number, not the count beside it.
                #
                # It was never cosmetic. `risk_scoring` fed this field straight
                # into `min(30, herfindahl_index * 100)`, so on this branch the
                # concentration leg scored 0 - the BEST possible value on a 0-30
                # scale where 30 is the most concentrated book there is - while
                # not being excluded, dragging `overall_score` down by up to six
                # points. An unmeasured measurement, reported as the safest book
                # in the product.
                #
                # Scoped to `n == 0` exactly. The measured branch below is the
                # engine's and is untouched, so a single-holding book still
                # measures 1.0 and still renders 0% diversification.
                "herfindahl_index": None,
                # N_eff = 1/HHI and a normalized book has HHI <= 1, so N_eff
                # lies in [1, n] on every non-empty book: 0.0 is outside the
                # field's range, not a measurement a book can be asked for.
                "effective_positions": None,
                # The engine's no-book shape had already been made to withhold
                # the index and still published 0.0/1.0 for these three, and
                # this branch copied that. Both copies are corrected together -
                # this early return never calls the engine, so its value is
                # published independently and the engine's would never be
                # consulted here.
                #
                # All three are readings of the `n == 1` book this branch is
                # not: at one holding the score measures 0.0, the Gini measures
                # 0.0 and the ratio N_eff/n measures 1.0. `diversification_ratio:
                # 1.0` published beside `n_holdings: 0` tells a reader the book
                # is perfectly concentrated in one name, and gives them no way to
                # learn that no name was measured.
                "diversification_score": None,
                # The scale itself is the engine's declaration and is
                # deliberately NOT restated here - this branch never calls the
                # engine, and a second copy of that text is the defect a single
                # implementation avoids.
                **_core._concentration_diversification_disclosure({"by_weight": {}}),
                "diversification_ratio": None,
                "gini_coefficient": None,
                "by_weight": {},
                "by_sector": {},
                # No book means no weight mass and no rounding to disclose.
                "by_sector_total": 0.0,
                "by_sector_published_total": 0.0,
                "by_sector_rounding_residual": None,
                "by_sector_rounding_decimals": 4,
                "sector_weight_basis": None,
                "error": "No portfolio positions found",
                "data_status": "unavailable",
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "zero_metrics": True
            }
        
        # Calculate concentration metrics using analytics engine
        concentration_result = await analytics_engine.concentration_analysis(weights)
        
        # Sector allocation from actual position metadata, weighted by the SAME
        # market-value weights the metrics above use (stored `weight` can be stale).
        sector_result = await db.execute(select(PortfolioPosition))
        positions = sector_result.scalars().all()
        sector_totals: Dict[str, float] = {}
        for pos in positions:
            w = weights.get(pos.ticker, 0.0)
            if w <= 0:
                continue
            sector = pos.sector or "Unknown"
            sector_totals[sector] = sector_totals.get(sector, 0.0) + w

        # Round ONCE, at the end.  Rounding a running partial sum per position
        # let each of N positions add up to 5e-5 of error, so a sector published
        # 0.0984 where the exact weight is 0.0983 and the displayed map summed
        # to 1.0001. Ordering is by weight descending (ties by name) so a
        # repeated export is byte-identical; nothing is renormalized, and the
        # display-only rounding residual is published instead of being folded
        # back into the largest sector.
        by_sector = {
            sector: round(weight, 4)
            for sector, weight in sorted(
                sector_totals.items(), key=lambda item: (-item[1], item[0])
            )
        }
        sector_weight_total = float(sum(sector_totals.values()))
        sector_published_total = float(sum(by_sector.values()))
        sector_rounding_residual = round(1.0 - sector_published_total, 12)
        # Read once: the coverage universe, the published `by_weight` and the
        # `n_holdings` the scale declares are the same population, and reading it
        # from three places is how they would come to disagree.
        by_weight = concentration_result.get("by_weight", {})
        by_weight = by_weight if isinstance(by_weight, Mapping) else {}
        coverage = _core._universe_coverage(
            requested_tickers,
            by_weight.keys(),
            active=_core._active_weight_tickers(weights),
        )
        return {
            # Subscripts, not `.get(key, <number>)`, for all eight reads on
            # this measured path.
            #
            # WHAT THE ENGINE CONTRACT ACTUALLY GUARANTEES. On a real
            # `AnalyticsEngine`, `concentration_analysis` returns exactly one
            # of two shapes -- the measured dict, and `_empty_concentration`,
            # which its own `except Exception` arm returns as well -- and BOTH
            # publish every key read here. The engine has no third shape: its
            # empty, all-zero, negative and non-finite branches all land on
            # `_empty_concentration`, which carries the full key set.
            #
            # That comment used to read "so each of these defaults was
            # unreachable", and THAT was the false claim -- not the shape
            # count, which is right. This route does not read the engine
            # CLASS; it reads whatever `analytics_engine.concentration_analysis`
            # returns, and that collaborator arrives through
            # `Depends(get_analytics_engine)`. A substituted engine is
            # reachable at this seam and can return a PARTIAL dict: three
            # tests did exactly that, with 6-7 of these 9 keys absent, and a
            # scoped 6-file gate missed it because it did not run them. So
            # every one of the eight defaults WAS reachable -- which is the
            # whole defect, since a default is only safe once nothing can
            # reach it.
            #
            # The fix is NOT to tolerate a partial dict at this layer. The
            # engine has no third shape to fix, and
            # `tests/test_concentration_hhi_no_fabricated_default.py` pins a
            # partial engine dict as a NON-200 refusal on purpose -- a stand-in
            # that does not honour the contract is a broken test, not a new
            # production shape. So the stand-ins now delegate to a real engine
            # (the idiom already used by `_RecordingEngine` in
            # `tests/test_model_sample_and_aggregation_disclosure.py`) instead
            # of hand-rolling a dict, and
            # `tests/test_concentration_hhi_no_fabricated_default.py` pins
            # that every engine shape carries all nine keys.
            #
            # For five of the eight the default was worse than merely
            # reachable. It is a value the engine genuinely publishes on the
            # measured path, so it was indistinguishable from a real reading:
            #   diversification_score  0.0 -- correct at one holding, which the
            #     repo's own invariant requires to render 0%
            #   diversification_ratio  1.0 -- correct at one holding (N_eff/n)
            #   gini_coefficient       0.0 -- correct at one holding
            #   top_10                 1.0 -- the engine's OWN value whenever
            #     the book has fewer than 10 holdings, i.e. most books
            # and for the remaining three the default is a value the engine
            # never publishes at all, because it filters weights to strictly
            # positive before normalizing them, so largest_position/top_3/
            # top_5 are all > 0, and effective_positions = 1/HHI lies in
            # [1, n] on every non-empty book. A zero there reads as a
            # measurement no book can produce.
            #
            # Without the defaults a key that is not published raises
            # `KeyError` into this route's `except Exception`, which logs and
            # returns 500: a loud refusal beats a quiet zero that a reader
            # would take for "maximally concentrated" or "perfectly
            # diversified". The `n == 0` branch above is separate committed
            # code, is deliberately unchanged, and still returns its own keys.
            "largest_position": concentration_result["largest_position"],
            "top_3": concentration_result["top_3"],
            "top_5": concentration_result["top_5"],
            "top_10": concentration_result["top_10"],
            # Subscript, not `.get(..., 0.0)`. That default was a stand-in for
            # a measurement never taken, on the measured path, in a field whose
            # only two real values are 1.0 (one holding) and 0.25 (four equal):
            # HHI = sum(w_i^2) >= 1/n > 0 for every non-empty book, so 0.0 is
            # not a reachable MEASUREMENT on the real engine. Its 1.0 sibling
            # is in `_empty_concentration`, which refuses the index with `None`
            # (WM-6) -- and a key PRESENT with a stored `None` is what
            # `.get(key, 0.0)` returns `None` from, not 0.0, so on both engine
            # shapes the default could not fire.
            #
            # That was also why the comment here used to say the key was
            # unreachable "because `concentration_analysis` returns exactly one
            # of two shapes, and both carry the key". The shape count is
            # right; the conclusion was not, for the reason given above: the
            # collaborator is DI-substitutable, so a partial dict IS reachable
            # and the default WOULD have fired on it -- publishing 0.0, the
            # safest book in the product, for a concentration nobody measured.
            #
            # WM-4/WM-5 fixed the other reader of this same field -- the
            # `concentration_score` above in risk_scoring and the summary
            # payload -- and left this line behind, so the route published a
            # fabricated 0.0 that its sibling had already been made to refuse.
            # Removing the default makes a broken engine contract raise
            # `KeyError` into this route's `except Exception`, which logs and
            # returns 500: a loud refusal beats a quiet zero.
            "herfindahl_index": concentration_result["herfindahl_index"],
            "effective_positions": concentration_result["effective_positions"],
            "diversification_score": concentration_result["diversification_score"],
            # The score's scale, the two formulas and the `n` it was measured
            # over, so a reader can recompute the published index from the
            # published HHI instead of taking 98.5 on trust.
            **_core._concentration_diversification_disclosure(concentration_result),
            "diversification_ratio": concentration_result["diversification_ratio"],
            "gini_coefficient": concentration_result["gini_coefficient"],
            "by_weight": by_weight,
            "by_sector": by_sector,
            "by_sector_total": round(sector_weight_total, 12),
            "by_sector_published_total": round(sector_published_total, 12),
            "by_sector_rounding_residual": sector_rounding_residual,
            "by_sector_rounding_decimals": 4,
            "sector_weight_basis": (
                "market_value_weights_normalized_to_100_percent"
            ),
            "universe_coverage": coverage,
            "data_status": _core._data_status(coverage),
            # DI-2: these are cross-section statistics of a live-quoted book, and
            # a live quote carries a REFRESH instant, not an observation date, so
            # there is no real valuation date to publish. `as_of` stays null and
            # the reason is named, rather than borrowing a date from a price
            # series this payload never read. Stating the basis next to the
            # numbers is what lets a reader age the section themselves.
            "as_of": None,
            "as_of_semantics": None,
            "valuation_basis": _core.CONCENTRATION_VALUATION_BASIS,
            "valuation_date_status": "unavailable",
            "valuation_date_unavailable_reason": (
                "concentration_is_a_cross_section_of_live_quoted_market_value_"
                "weights_and_a_quote_carries_a_refresh_instant_not_an_observation_"
                "date"
            ),
            "warnings": [_core.CONCENTRATION_NO_VALUATION_DATE_WARNING],
            "methodology": "Concentration analysis using Herfindahl-Hirschman Index (HHI), Effective Positions (N_eff), and Lorenz Gini Coefficient"
        }
        
    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Concentration request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/liquidity")
async def get_liquidity_metrics(
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    analytics_engine: AnalyticsEngine = Depends(get_analytics_engine)
) -> Dict:
    """
    Get portfolio liquidity analysis
    """
    try:
        # Actual DB positions
        allocation = await _core._load_portfolio_allocation(db)
        requested_tickers = await _core._load_portfolio_tickers(db)
        if not allocation:
            return {
                "overall_score": None,
                "overall_score_raw": None,
                "overall_band": None,
                "liquidation_time_days": None,
                "risk_level": None,
                "by_position": {},
                "volume_stats": {},
                "currency": _core.LIQUIDITY_SCORING_CURRENCY,
                "base_currency": _core.LIQUIDITY_SCORING_CURRENCY,
                "currency_provenance": "derived",
                "monetary_unit": "rupees",
                "volume_unit": "shares",
                "turnover_unit": "rupees_per_session",
                "latest_observation_date": None,
                "observation_window": {"start": None, "end": None, "ticker_count": 0, "per_ticker": {}},
                "error": "No portfolio positions found",
                "data_status": "unavailable",
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "zero_metrics": True
            }
        if not await _core._has_positive_portfolio_value(db):
            return {
                "overall_score": None,
                "overall_score_raw": None,
                "overall_band": None,
                "liquidation_time_days": None,
                "risk_level": None,
                "by_position": {},
                "volume_stats": {},
                "currency": _core.LIQUIDITY_SCORING_CURRENCY,
                "base_currency": _core.LIQUIDITY_SCORING_CURRENCY,
                "currency_provenance": "derived",
                "monetary_unit": "rupees",
                "volume_unit": "shares",
                "turnover_unit": "rupees_per_session",
                "latest_observation_date": None,
                "observation_window": {"start": None, "end": None, "ticker_count": 0, "per_ticker": {}},
                "error": "No positive portfolio market value available for liquidity analysis",
                "data_status": "unavailable",
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "zero_metrics": True,
            }
        tickers = _core._active_weight_tickers(allocation)
        
        # Fetch price and volume data + market caps for liquidity analysis concurrently
        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
        
        sem = asyncio.Semaphore(5)
        async def fetch_liq(ticker: str):
            async with sem:
                try:
                    df = await data_service.fetch_historical_data(ticker, start, end)
                except Exception:
                    _core.logger.error("Liquidity price history fetch failed for %s", ticker)
                    df = None
                try:
                    quote = await data_service.fetch_quote(ticker)
                except Exception:
                    _core.logger.error("Liquidity quote fetch failed for %s", ticker)
                    quote = None
                mc = quote.get('market_cap') if isinstance(quote, dict) else None
                return ticker, df, mc

        liq_results = await asyncio.gather(*[fetch_liq(t) for t in tickers])
        price_data_dict = {}
        market_caps_dict = {}
        for ticker, df, mc in liq_results:
            if mc:
                market_caps_dict[ticker] = mc
            if df is not None and not df.empty:
                price_col = next(
                    (c for c in ("adj_close", "close", "Adj Close", "Close") if c in df.columns),
                    None,
                )
                vol_col = 'Volume' if 'Volume' in df.columns else ('volume' if 'volume' in df.columns else None)
                # A fresh yfinance fetch carries `date` as a COLUMN over an
                # integer row index. Read it off the DELIVERED frame, before the
                # price/volume projection below drops every column but the two
                # the engine needs: projected first, the only dated evidence is
                # gone and the frame keeps a positional RangeIndex, so every
                # delivered-window date and the section's `latest_observation_date`
                # come back null over ~20 real bars per leg. Promoted here, the
                # engine still sees the Close/Volume frame it expects and the
                # reported window describes observations rather than row numbers.
                # Never synthesise dates from a positional index.
                date_col = next((c for c in ("date", "Date") if c in df.columns), None)
                dated = (
                    pd.to_datetime(df[date_col], errors="coerce")
                    if date_col is not None
                    else None
                )
                if vol_col and price_col in df.columns:
                    frame = df[[price_col, vol_col]].rename(columns={vol_col: 'Volume', price_col: 'Close'})
                elif price_col in df.columns:
                    frame = df[[price_col]].rename(columns={price_col: 'Close'})
                else:
                    frame = None
                if frame is not None:
                    if dated is not None:
                        keep = ~dated.isna()
                        frame = frame[keep.to_numpy()]
                        frame.index = pd.DatetimeIndex(dated[keep.to_numpy()], name=frame.index.name)
                    price_data_dict[ticker] = frame
        
        if not price_data_dict:
            return {
                "overall_score": None,
                "overall_score_raw": None,
                "overall_band": None,
                "liquidation_time_days": None,
                "risk_level": None,
                "by_position": {},
                "volume_stats": {},
                "currency": _core.LIQUIDITY_SCORING_CURRENCY,
                "base_currency": _core.LIQUIDITY_SCORING_CURRENCY,
                "currency_provenance": "derived",
                "monetary_unit": "rupees",
                "volume_unit": "shares",
                "turnover_unit": "rupees_per_session",
                "data_range": {"start": start, "end": end},
                "observation_window": {"start": None, "end": None, "ticker_count": 0, "per_ticker": {}},
                "latest_observation_date": None,
                "error": "No price data available for liquidity analysis",
                "data_status": "unavailable",
                "universe_coverage": _core._universe_coverage(requested_tickers, []),
                "zero_metrics": True
            }
        
        # Calculate liquidity metrics using analytics engine
        liquidity_result = await analytics_engine.liquidity_analysis(price_data_dict, market_caps=market_caps_dict)
        coverage = _core._universe_coverage(
            requested_tickers,
            liquidity_result.get("by_position", {}).keys(),
            active=tickers,
        )
        # The delivered range is measured from the frames that were actually
        # handed to the engine, not from the requested window: a 30-day request
        # whose newest bar is three days old must publish that gap rather than
        # the request end as its freshness.
        delivered = _core._liquidity_observation_window(price_data_dict)
        latest_observation_date = _core._latest_observation_date(price_data_dict)
        by_position = liquidity_result.get("by_position", {})
        by_position = dict(by_position) if isinstance(by_position, Mapping) else {}
        spread_block, per_position_spread = _core._liquidity_score_spread_disclosure(
            by_position
        )
        for ticker, facts in per_position_spread.items():
            if isinstance(by_position.get(ticker), Mapping):
                by_position[ticker] = {**by_position[ticker], **facts}
        volume_stats = liquidity_result.get("volume_stats", {})
        volume_stats = dict(volume_stats) if isinstance(volume_stats, Mapping) else {}
        volume_stats.update(
            _core._liquidity_volume_band_residual(volume_stats, positions=by_position)
        )
        volume_stats.update(
            _core._liquidity_volume_mean_basis(delivered, positions=by_position)
        )
        scoring_block = _core._liquidity_scoring_block(
            liquidity_result,
            data_range={"start": start, "end": end},
            observation_window=delivered,
        )
        scoring_block["spread"] = spread_block

        # A score banded partly on an estimated or floored market cap is a
        # fallback, not a clean measurement, so the section says so instead of
        # reporting `available` over inputs it never measured. Each leg keeps
        # its own provenance in `by_position`; the section only counts them.
        estimate_disclosure = _core._liquidity_market_cap_estimate_disclosure(by_position)
        non_measured = list(estimate_disclosure.get("non_measured_market_caps") or [])

        result = {
            "overall_score": liquidity_result.get("overall_score"),
            "overall_score_raw": liquidity_result.get("overall_score_raw"),
            "overall_band": liquidity_result.get("overall_band"),
            "liquidation_time_days": liquidity_result.get("liquidation_time_days"),
            # The value is the engine's band of the mean score and is NOT
            # changed; what was missing was the rule that produced it, without
            # which the per-leg distribution beside it could not be reconciled.
            "liquidation_time_days_aggregation": _core.LIQUIDATION_TIME_AGGREGATION,
            "risk_level": liquidity_result.get("risk_level"),
            "by_position": by_position,
            "volume_stats": volume_stats,
            "currency": _core.LIQUIDITY_SCORING_CURRENCY,
            "base_currency": _core.LIQUIDITY_SCORING_CURRENCY,
            "currency_provenance": "derived",
            "currency_basis": (
                "The liquidity score is computed against fixed INR-denominated "
                "thresholds (turnover tiers in Cr/day, market-cap tiers in Cr, "
                "INR 1bn floor), so INR is the unit the score is expressed in; "
                "it is not read from a quote."
            ),
            "monetary_unit": "rupees",
            "volume_unit": "shares",
            "turnover_unit": "rupees_per_session",
            "data_range": {"start": start, "end": end},
            "observation_window": delivered,
            "requested_days": int(
                _core._calendar_day_gap(end, start) or 0
            ),
            "latest_observation_date": latest_observation_date,
            "scoring": scoring_block,
            "universe_coverage": coverage,
            "data_status": _core._data_status(coverage, partial=bool(non_measured)),
            "methodology": "Liquidity scoring based on trading volume and market capitalization",
        }
        result.update(estimate_disclosure)
        if non_measured:
            # The warning is the section-level half of the disclosure: it is what
            # makes a reader of `data_status` alone see that the headline score
            # is not a clean measurement, and it is what the linked dashboard
            # summary reads when it declines to publish `liquidity_score`.
            floored = list(
                (estimate_disclosure.get("non_measured_by_provenance") or {}).get(
                    "fallback"
                )
                or []
            )
            result["warnings"] = [
                f"{len(non_measured)} of {estimate_disclosure['market_cap_count']} "
                "market caps the score was banded on are not measured ("
                f"{', '.join(non_measured)}): "
                + (
                    f"{len(floored)} sit on the fixed INR "
                    f"{_core._liquidity_floor_value(scoring_block):,.0f} floor "
                    f"({', '.join(floored)})"
                    if floored
                    else "each is annualised from measured daily turnover"
                )
                + ", so the published score, band and liquidation window are "
                "partly derived from a substitute for a measurement. Each leg "
                "keeps its own market_cap_provenance in by_position."
            ]
        return result

    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Liquidity request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/liquidity-limits")
async def get_liquidity_limits(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers or portfolio"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service)
) -> Dict[str, Any]:
    """
    Compute participation-based liquidation limits (days-to-liquidate @ 10% & 20% ADV),
    Amihud illiquidity metric, and maximum sane position sizing.
    """
    try:
        if isinstance(tickers, str) and tickers.strip():
            parsed = _core._parse_tickers(tickers)
            ticker_list = [t for t in (parsed or "").split(",") if t]
            positions = [
                # An ad-hoc request supplies tickers, not positions.  All three
                # value fields stay null so the service has nothing to fall back
                # on: seeding a notional here made every position-level
                # liquidation figure a measurement of a number the user never
                # gave us.
                PortfolioPosition(ticker=t, weight=1.0 / len(ticker_list), quantity=None, buy_price=100.0, last_price=None, market_value=None)
                for t in ticker_list
            ]
            ad_hoc = True
        else:
            result = await db.execute(select(PortfolioPosition))
            positions = result.scalars().all()
            ad_hoc = False

        if not positions:
            return {
                "portfolio_value": 0.0,
                "currency": "INR",
                "base_currency": "INR",
                "currency_provenance": {
                    "aggregation": "empty",
                    "base_currency": "INR",
                },
                "portfolio_weighted_days_to_liquidate_10pct": 0.0,
                "portfolio_weighted_days_to_liquidate_20pct": 0.0,
                "portfolio_amihud_score": 0.0,
                "positions": [],
                "message": "No positions found",
                "data_status": "unavailable",
                "universe_coverage": _core._universe_coverage([], []),
                "zero_metrics": True
            }

        converted_values, currency_provenance = await _core._convert_analytics_positions(
            positions
        )
        fx_rates = {}
        for position in positions:
            source_currency = _core._analytics_position_currency(position)
            pair = currency_provenance.get("pairs", {}).get(
                f"{source_currency}->INR", {}
            )
            fx_rates[position.ticker] = float(pair.get("rate", 1.0) or 1.0)

        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=60)).strftime('%Y-%m-%d')

        price_dfs = {}
        fetch_failures: Dict[str, str] = {}
        ll_sem = asyncio.Semaphore(5)

        async def _fetch_liq_limit_leg(ticker: str):
            async with ll_sem:
                try:
                    df = await data_service.fetch_historical_data(ticker, start, end)
                    return ticker, df, None
                except Exception as exc:
                    _core.logger.warning("Liquidity history unavailable for %s: %s", ticker, type(exc).__name__)
                    return ticker, None, type(exc).__name__

        for ticker, df, err_name in await asyncio.gather(*(_fetch_liq_limit_leg(p.ticker) for p in positions)):
            if err_name is not None:
                fetch_failures[ticker] = err_name
            elif df is not None and not df.empty:
                price_dfs[ticker] = df

        from app.services.india_data_service import IndiaDataService
        india_svc = IndiaDataService(db=db)
        result_payload = await india_svc.calculate_portfolio_liquidity_limits(
            positions=positions,
            price_history=price_dfs,
            converted_values=converted_values,
            fx_rates=fx_rates,
            base_currency="INR",
            currency_provenance=currency_provenance,
        )
        requested_tickers = [p.ticker for p in positions]
        coverage = _core._universe_coverage(requested_tickers, price_dfs.keys())
        coverage["failed_tickers"] = sorted(fetch_failures)
        result_payload["universe_coverage"] = coverage
        result_payload["latest_observation_date"] = _core._latest_observation_date(price_dfs)
        if fetch_failures:
            result_payload.setdefault("warnings", []).append(
                "Missing price history: " + ", ".join(sorted(fetch_failures))
            )
        if not ad_hoc:
            # Price coverage decides availability only when there is a
            # portfolio to measure.  An ad-hoc request has none, so coverage
            # must not upgrade a payload whose every position figure is null.
            if coverage["status"] == "unavailable":
                result_payload["data_status"] = "unavailable"
            elif coverage["status"] == "partial":
                result_payload["data_status"] = "partial"
        if ad_hoc:
            # Synthetic per-ticker placeholders must not masquerade as a real
            # portfolio valuation.
            result_payload["mode"] = "ad_hoc"
            result_payload["portfolio_value"] = None
            result_payload["data_status"] = "unavailable"
            result_payload["position_value_status"] = "unmeasured"
            result_payload["note"] = (
                "An ad-hoc request supplies tickers, not positions. Position "
                "value, portfolio weight and every liquidation figure derived "
                "from them are uncomputable, so they publish null (per position, "
                "position_value_status='unmeasured') rather than a placeholder "
                "notional. Price history and universe coverage below are still "
                "measured and are reported for the tickers requested."
            )
        return result_payload
    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Liquidity limits request failed")
        raise HTTPException(status_code=500, detail="Internal server error")
