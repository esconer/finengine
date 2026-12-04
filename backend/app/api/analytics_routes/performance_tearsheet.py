"""Performance history and institutional QuantStats tear-sheet sub-router."""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import analytics as _core
from app.api.analytics import (
    BenchmarkService,
    DataService,
    PortfolioPosition,
    ProviderError,
    get_benchmark_service,
    get_data_service,
    get_db_session,
)

router = APIRouter()


async def _run_cpu(*args: Any, **kwargs: Any) -> Any:
    """Delegate to `app.api.analytics._run_cpu` while preserving patchability."""
    return await _core._run_cpu(*args, **kwargs)


@router.get("/performance-history", response_model=None)
async def get_performance_history(
    days: int = Query(default=90, ge=7, le=1825, description="Lookback window in days"),
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers"),
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    benchmark_service: BenchmarkService = Depends(get_benchmark_service),
    include_metadata: bool = Query(
        default=False,
        description=(
            "Opt-in freshness envelope: return {data, data_status, as_of, "
            "as_of_semantics, history_coverage, warnings} instead of the bare "
            "array. The default response is unchanged."
        ),
    ),
) -> Any:
    """
    Historical portfolio value series (price x quantity) over time from cached OHLCV.

    Returns a bare `List[Dict]` by default - the shape every existing consumer
    (frontend hook, chart, backend tests) assumes. `include_metadata=true` opts
    into an envelope that adds the delivered window, the observation count, the
    last delivered observation and a documented freshness verdict; see
    `_performance_history_envelope` for the exact numeric rule. The request is
    never substituted for the delivery: `as_of` is the last delivered
    observation, and no gap is backfilled.

    Row semantics a reader needs before trusting a point:

    * row 0 is the warm-up row (`warm_up: true`). It carries `return: null`,
      because its prior portfolio value lives in the undelivered first
      observation, and it is the date the benchmark is rebased onto the book -
      so `benchmark_value == portfolio_value` there by construction;
    * when a benchmark was measured, a row is delivered only where the
      benchmark was measured too, and a trailing portfolio session with no
      benchmark is withheld, counted and named on the last row (and in the
      envelope's `warnings`) instead of being delivered half-measured.
    """
    try:
        # A direct in-process call (backend unit tests) hands this function the
        # FastAPI `Query` placeholder rather than a bool, and that placeholder is
        # truthy. Only an explicit boolean opts in, so the default response stays
        # the bare array for every caller that does not ask for the envelope.
        if not isinstance(include_metadata, bool):
            include_metadata = False

        # Resolve positions & quantities
        result = await db.execute(select(PortfolioPosition))
        db_positions = {p.ticker: p for p in result.scalars().all()}

        if isinstance(tickers, str) and tickers.strip():
            parsed = _core._parse_tickers(tickers)
            ticker_list = [t for t in (parsed or "").split(",") if t]
        else:
            ticker_list = list(db_positions.keys())
        if len(ticker_list) > _core._MAX_TICKERS:
            raise HTTPException(status_code=422, detail=f"At most {_core._MAX_TICKERS} tickers are allowed")

        end = _core.datetime.now().strftime('%Y-%m-%d')
        start = (_core.datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')

        # Populated once the holding window and the whole-book coverage are both
        # measured; read by `_deliver`, which several early returns reach before
        # that point and correctly report no holding window.
        holding_context: Dict[str, Any] = {}

        def _deliver(
            rows: List[Dict[str, Any]],
            extra: Optional[Iterable[str]] = None,
            coverage: Optional[Mapping[str, Any]] = None,
        ) -> Any:
            if not include_metadata:
                return rows
            return _core._performance_history_envelope(
                rows,
                requested_start=start,
                requested_end=end,
                warnings=extra,
                holding_window=holding_context or None,
                coverage_extra=coverage,
            )

        if not ticker_list:
            return _deliver(
                [], extra=["No positions resolved for the requested tickers."]
            )

        quantities = {}
        for t in ticker_list:
            p = db_positions.get(t)
            if p:
                q = p.quantity if (p.quantity and p.quantity > 0) else 0.0
                if q == 0.0 and p.market_value and p.last_price and p.last_price > 0:
                    q = p.market_value / p.last_price
                if q <= 0:
                    # Degenerate row: no qty and nothing to derive it from.
                    # Never fabricate a share (price x 1.0 = phantom value).
                    _core.logger.warning(f"performance-history: excluding {t} (no usable quantity)")
                    continue
                quantities[t] = q
            else:
                quantities[t] = 1.0

        if not quantities:
            return _deliver(
                [], extra=["No position carried a usable share quantity."]
            )

        # Fetch price data concurrently
        price_data_dict = await _core._fetch_price_series_dict(data_service, list(quantities), start, end)

        if not price_data_dict:
            return _deliver([], extra=["No price data was delivered for the requested window."])

        price_df = pd.DataFrame(price_data_dict)
        # Drop pre-holding dates: quantity x past-price before import is phantom
        # value. db_positions is already loaded above, so no extra query.
        perf_holdings: Dict[str, Dict[str, Any]] = {}
        for t in quantities:
            pos = db_positions.get(t)
            if pos is None:
                continue
            try:
                buy = float(pos.buy_price) if pos.buy_price else None
            except (TypeError, ValueError):
                buy = None
            perf_holdings[t] = {
                "added_on": _core.coerce_holding_date(pos.added_on),
                "buy_price": buy,
            }
        # The holding leg is masked to the CANONICAL window start, resolved by the
        # one rule every other holding-window section uses, not to whatever this
        # route's own 90-day request implies. This function used to call
        # `holding_window` with the request's own price frames, so the buy-price
        # inference saw only `days` of evidence and could resolve a LATER
        # start for a position than every sibling section resolved for the same
        # stored `added_on` - the exact mechanism the v4 export used to carry
        # three holding dates for one portfolio (see the rule note above). The
        # canonical evidence window is anchored to the requested END, is read
        # cache-first through the same DataService this leg already used, and
        # `frames` is deliberately not passed: these frames are `days` wide, and
        # handing them over as "evidence in hand" would silently narrow the
        # evidence window while publishing that it was the canonical one.
        provenance = await _core.holding_provenance(
            data_service, perf_holdings, list(perf_holdings), end=end,
        )
        unmasked_price_dict = {
            t: price_df[t] for t in price_df.columns if t in quantities
        }
        price_df_dict, _perf_effectives = _core.holding_window(
            unmasked_price_dict, _core.canonical_holding_window_input(provenance["detail"])
        )
        # Do not backfill or zero-fill a position before/inside its actual
        # history.  A portfolio value is emitted only for dates where every
        # priced column is usable, so a listing gap cannot create a phantom
        # flat segment.
        price_df = pd.DataFrame(price_df_dict).sort_index().replace([np.inf, -np.inf], np.nan)
        if price_df.empty:
            return _deliver(
                [], extra=["No price data falls inside the current holding window."]
            )
        source_currencies: Dict[str, str] = {}
        for ticker in quantities:
            position = db_positions.get(ticker)
            if position is None:
                position = SimpleNamespace(ticker=ticker, region="")
            source_currencies[ticker] = _core._analytics_position_currency(position)
        target_currency = "INR"
        active_currencies = {
            source_currencies[ticker]
            for ticker in price_df.columns
            if ticker in source_currencies
        }
        rates = {currency: 1.0 for currency in active_currencies}
        fx_pairs: Dict[str, Dict[str, Any]] = {}
        for currency in active_currencies:
            pair_key = f"{currency}->{target_currency}"
            if currency == target_currency:
                fx_pairs[pair_key] = {
                    "rate": 1.0,
                    "provenance": "identity",
                    "source": "identity",
                    "is_fallback": False,
                }
                continue
            rate, rate_metadata = await _core._get_live_fx_rate(
                _core.get_currency_service(), currency, target_currency
            )
            rates[currency] = rate
            fx_pairs[pair_key] = {"rate": rate, **rate_metadata}
        currency_provenance = {
            "base_currency": target_currency,
            "aggregation": (
                "per_position_conversion"
                if any(currency != target_currency for currency in active_currencies)
                else "native_uniform"
            ),
            "source_currencies": sorted(active_currencies),
            "pairs": fx_pairs,
            "rate_provider": "currency_service",
        }
        q_series = pd.Series({
            t: quantities.get(t, 1.0) * rates.get(source_currencies.get(t, target_currency), 1.0)
            for t in price_df.columns
        })
        portfolio_series = price_df.mul(q_series, axis=1).sum(axis=1, min_count=len(q_series))
        # `min_count=len(q_series)` refuses any date where a priced position has
        # no price, so a partial basket is never rescaled into a whole-book
        # number. That refusal is correct but was invisible: a reader could not
        # tell a short series from a thin one. Count it and publish it.
        measurable_price_rows = int(len(price_df))
        constituent_count = int(len(q_series))
        complete_coverage = portfolio_series.notna()
        portfolio_series = portfolio_series.dropna()
        coverage_disclosure = {
            "constituent_count": constituent_count,
            "constituent_count_basis": "priced_positions_required_for_a_portfolio_value",
            "partial_basket_policy": "refused_not_renormalised",
            "measurable_price_rows": measurable_price_rows,
            "complete_coverage_price_rows": int(len(portfolio_series)),
            "refused_partial_coverage_price_rows": measurable_price_rows - int(len(portfolio_series)),
        }
        # Name the legs that actually blocked a whole-book value, so a delivered
        # start later than the holding-window start is attributable instead of
        # looking like absent data.
        refused_legs = _core._refused_coverage_legs(price_df, complete_coverage)
        if portfolio_series.empty:
            return _deliver(
                [], extra=["No date had a usable price for every priced position."]
            )

        # The first observation has no measured return.  Omit it rather than
        # publishing a synthetic 0.0% return; the remaining series retains the
        # exact value/return pairs consumed by the chart.
        daily_returns = portfolio_series.pct_change(fill_method=None).dropna()

        # Benchmark comparison
        bench_val_series = None
        try:
            bench_ret = await benchmark_service.get_returns(start=start, end=end, days=days)
            if bench_ret is not None and not bench_ret.empty:
                common_dates = portfolio_series.index.intersection(bench_ret.index)
                if not common_dates.empty:
                    # Anchor the benchmark to the first date actually emitted
                    # below (the first return needs a prior portfolio value).
                    anchor_date = (
                        daily_returns.index[0]
                        if len(daily_returns) and daily_returns.index[0] in common_dates
                        else common_dates[0]
                    )
                    initial_val = float(portfolio_series.loc[anchor_date])
                    cum_bench = (1.0 + bench_ret.loc[common_dates]).cumprod()
                    anchor_factor = float(cum_bench.loc[anchor_date])
                    if anchor_factor != 0:
                        cum_bench = cum_bench / anchor_factor
                    bench_val_series = initial_val * cum_bench
        except Exception:
            _core.logger.debug("Benchmark data unavailable")

        # A comparison row is only a comparison where BOTH legs were measured on
        # that date.  The benchmark and the book are separate series with
        # separate coverage, and the newest session is exactly where they
        # disagree: the delivered rows ended with a portfolio value and no
        # benchmark point at all, so every chart drew a benchmark line that
        # stopped a day short of the series.  There is no measured benchmark
        # return for such a date, and inventing one (carrying the last level
        # forward, or growing it by the portfolio's own move) would be a
        # fabricated benchmark, so the incomparable rows are withheld from the
        # comparison and named rather than delivered half-measured.
        emitted_dates = list(daily_returns.index)
        withheld_dates: List[str] = []
        if bench_val_series is not None:
            comparable = [
                date_idx
                for date_idx in emitted_dates
                if date_idx in bench_val_series.index
            ]
            if comparable:
                withheld_dates = [
                    str(date_idx)[:10]
                    for date_idx in emitted_dates
                    if date_idx not in bench_val_series.index
                ]
                emitted_dates = comparable

        output = []
        for index, date_idx in enumerate(emitted_dates):
            date_str = str(date_idx)[:10]
            val = float(portfolio_series.loc[date_idx])
            item = {
                "date": date_str,
                "portfolio_value": round(val, 2),
                "portfolio_value_currency": target_currency,
                # The first delivered row has no return of its own: its prior
                # value sits in the undelivered warm-up observation, so any
                # number here is a return against a value this response never
                # published.  The key stays, with null, so every row keeps the
                # same shape and the absence is explicit rather than implied.
                "return": None if index == 0 else round(float(daily_returns.loc[date_idx]), 6),
                "currency": target_currency,
                "base_currency": target_currency,
                "currency_provenance": currency_provenance,
                # Row 0 is the series' warm-up row and the date the benchmark is
                # rebased onto the book: `benchmark_value` equals
                # `portfolio_value` here BY DEFINITION, because both series
                # start from that one anchor.  It is labelled so a reader can
                # tell a declared anchor from a coincidental copy.
                "warm_up": index == 0,
            }
            if index == 0:
                item["warm_up_reason"] = (
                    "first delivered row: no prior portfolio value was "
                    "delivered, so its return is null"
                    + (
                        ", and its portfolio value anchors the benchmark "
                        "rebasing, so benchmark_value equals portfolio_value "
                        "here by construction"
                        if bench_val_series is not None
                        else ""
                    )
                )
                if bench_val_series is None:
                    # No benchmark at all is a disclosed degradation, not a
                    # silently overlay-free chart: it is stated on the row every
                    # bare-array consumer reads first, and in the envelope.
                    item["benchmark_series_status"] = "unavailable"
                    item["benchmark_unavailable_reason"] = (
                        "the benchmark returned no usable returns for the "
                        "requested window, so no row carries a benchmark value"
                    )
            if bench_val_series is not None and date_idx in bench_val_series.index:
                item["benchmark_value"] = round(float(bench_val_series.loc[date_idx]), 2)
                item["benchmark_value_currency"] = target_currency
            if withheld_dates and index == len(emitted_dates) - 1:
                # The series stops here because the benchmark has no
                # measurement after it.  The withheld sessions are named on
                # the row a reader stops at, because the bare-array response
                # has nowhere else to say so.
                item["withheld_portfolio_observation_count"] = len(withheld_dates)
                item["withheld_portfolio_observations"] = list(withheld_dates)
                item["series_end_reason"] = (
                    "the benchmark was not measured on the withheld session(s), "
                    "so no benchmark value exists for them and they are not "
                    "delivered as comparison rows"
                )
            output.append(item)

        extra_warnings: List[str] = []
        if withheld_dates:
            extra_warnings.append(
                f"{len(withheld_dates)} portfolio observation(s) "
                f"({', '.join(withheld_dates)}) carry no measured benchmark and "
                "are not delivered as comparison rows; the benchmark value for "
                "those sessions was never measured and is not estimated here."
            )
        elif bench_val_series is None:
            extra_warnings.append(
                "No benchmark was measured for the requested window, so no row "
                "carries a benchmark value; the delivered series is the "
                "portfolio leg only."
            )
        # The holding-window declaration. The mask cutoff is the canonical
        # intersection every sibling section publishes, the count is in the
        # sibling unit (return observations, so the first held price row is
        # excluded), and the two dates are reconciled here rather than left for a
        # reader to notice: the window starts on one date and the series is
        # measurable from another, and both are true.
        window_start = provenance.get("start")
        if isinstance(window_start, str) and window_start:
            measured_start = _core._observation_date(output[0].get("date")) if output else None
            gap_days = _core._calendar_day_gap(measured_start, window_start)
            per_ticker = {}
            own_returns = price_df.pct_change(fill_method=None)
            for ticker in sorted(price_df.columns):
                held = price_df_dict.get(ticker)
                raw = unmasked_price_dict.get(ticker)
                # Frame attrs (the feed's own coverage declaration) live on the
                # per-ticker series, not on the column the wide frame was built
                # from, so they are read from the fetched series.
                fetched = price_data_dict.get(ticker)
                per_ticker[ticker] = {
                    "raw_days": int(len(raw)) if raw is not None else 0,
                    "masked_days": int(len(held)) if held is not None else 0,
                    "return_observations": int(own_returns[ticker].notna().sum()),
                    "coverage_reason": fetched.attrs.get("coverage_reason") if fetched is not None else None,
                    "limited_history": bool(fetched.attrs.get("limited_history", False)) if fetched is not None else False,
                }
            holding_context.update(_core.publish_holding_coverage(
                detail=provenance["detail"],
                per_ticker=per_ticker,
                requested_start=start,
                requested_end=end,
                # The unit every holding-window section publishes: the measured
                # whole-book return observations, so the first held price row is
                # excluded. Counted on the measured series rather than on the
                # delivered rows, because a row withheld for want of a BENCHMARK
                # is still a measured portfolio return - counting deliveries would
                # make this section's number move with the benchmark leg and
                # disagree with its siblings for a reason that has nothing to do
                # with the holding window.
                covered_days=int(len(daily_returns)),
                evidence_window=provenance["evidence_window"],
            ))
            holding_context["holding_window_start"] = window_start
            holding_context["delivered_measured_start"] = measured_start
            holding_context["holding_window_to_measured_start_gap_days"] = gap_days
            holding_context["measured_start_basis"] = _core.PERFORMANCE_MEASURED_START_BASIS
            holding_context["refused_coverage_legs"] = refused_legs
            holding_context["refused_partial_coverage_price_rows"] = coverage_disclosure[
                "refused_partial_coverage_price_rows"
            ]
        return _deliver(output, extra=extra_warnings, coverage=coverage_disclosure)

    except HTTPException:
        raise
    except ProviderError as exc:
        _core._raise_provider_http_error(exc)
    except Exception:
        _core.logger.error("Performance history request failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/tear-sheet")
async def get_tear_sheet(
    tickers: Optional[str] = Query(default=None, description="Comma-separated tickers"),
    start: Optional[_core.date] = None,
    end: Optional[_core.date] = None,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
    benchmark: BenchmarkService = Depends(get_benchmark_service),
) -> Dict:
    """
    Pro-style performance tear-sheet for the real holdings vs NIFTY.
    Metrics via quantstats; every metric degrades to null independently.
    """

    try:
        start, end = _core._date_window(start, end, default_days=365)

        try:
            ticker_list, weights = await _core.resolve_allocation(tickers, db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Requested resource not found")

        holdings = await _core.resolve_holdings(db, ticker_list)
        # The holding leg is masked to the canonical window start (one rule for
        # every section), not to whatever the 365-day request implies, and the
        # start it used is published with its provenance.
        provenance = await _core.holding_provenance(
            data_service, holdings, _core._active_weight_tickers(weights), end=end,
        )
        returns_df, port_ret, leg_coverage = await _core._build_wide_returns(
            ticker_list, weights, start, end, data_service,
            holdings=_core.canonical_holding_window_input(provenance["detail"]),
        )
        covered_days, mask = _core.holding_window_observation_count(
            port_ret,
            provenance["start"],
            measured_count=leg_coverage.get("covered_days"),
            measured_start=leg_coverage.get("intersection_start"),
        )
        if mask is not None and leg_coverage.get("intersection_start") != provenance["start"]:
            port_ret = port_ret[mask]
        history_coverage = _core.publish_holding_coverage(
            detail=provenance["detail"],
            per_ticker=_core._coverage_per_ticker(leg_coverage),
            requested_start=start,
            requested_end=end,
            covered_days=covered_days,
            evidence_window=provenance["evidence_window"],
        )
        history_coverage["model_used_tickers"] = list(
            leg_coverage.get("model_used_tickers") or []
        )

        # Full-history spans entire cache depth (Phase 1 get_coverage), not
        # the 365d request window — ends the 251-vs-175 confusion. The
        # holding-truthed leg above stays on the requested window.
        full_start = start
        try:
            get_cov = getattr(data_service, "get_coverage", None)
            if callable(get_cov):
                cached_starts = []
                for t in ticker_list:
                    cov = await get_cov(t)
                    cs = cov.get("cached_start") if isinstance(cov, dict) else None
                    if isinstance(cs, str) and cs:
                        cached_starts.append(cs)
                if cached_starts:
                    earliest = min(cached_starts)
                    if earliest < full_start:
                        full_start = earliest
        except Exception:
            full_start = start

        try:
            bench_days = max(756, (pd.to_datetime(end) - pd.to_datetime(full_start)).days + 30)
        except Exception:
            bench_days = 756
        try:
            bench_ret = await benchmark.get_returns(start=full_start, end=end, days=bench_days)
        except Exception:
            _core.logger.warning("Benchmark data unavailable")
            bench_ret = None

        # Everything below the awaits is CPU-bound: 11 `quantstats` ratio
        # statistics and one 1000-resample moving-block bootstrap per field
        # (`_tear_sheet_uncertainty` -> `measure_estimate_uncertainty`,
        # `UNCERTAINTY_BOOTSTRAP_RESAMPLES`). Run on the event loop it stalls
        # every other request - dashboard, websockets, health - for its whole
        # duration, so it goes through `_run_cpu`, the per-loop
        # `asyncio.Semaphore(2)` offload `/optimize`, `/backtest`, `/regime`,
        # `/correlation-stability`, `/vol-cone` and `/tails` already use.
        metrics, metrics_uncertainty = await _run_cpu(
            _core._tear_sheet_holding_metrics, port_ret,
        )

        # --- Full-history instrument risk (DSP-10) ---------------------------
        # CAGR/Sharpe/Sortino/Calmar and benchmark beta/alpha are asset-
        # characteristic questions: the current book measured over the full
        # cache depth (see full_start above). Realized P&L above stays
        # holding-truthed. The second build is cache-served (same frames as
        # the masked call).
        full_returns_df, full_port_ret, full_leg_coverage = await _core._build_wide_returns(
            ticker_list, weights, full_start, end, data_service,
        )
        # The rest of the payload is CPU-bound for the same reason: the other
        # four `_tear_sheet_uncertainty` blocks, the drawdown walk, and the
        # full-history evidence assembly. The full-depth fetch above is the
        # only `await` left, which is why the offload is two closures and not
        # one.
        return await _run_cpu(
            _core._tear_sheet_payload,
            ticker_list=ticker_list,
            weights=weights,
            returns_df=returns_df,
            port_ret=port_ret,
            full_returns_df=full_returns_df,
            full_port_ret=full_port_ret,
            full_leg_coverage=full_leg_coverage,
            bench_ret=bench_ret,
            start=start,
            end=end,
            full_start=full_start,
            history_coverage=history_coverage,
            covered_days=covered_days,
            metrics=metrics,
            metrics_uncertainty=metrics_uncertainty,
        )
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(status_code=404, detail="Requested resource not found")
    except Exception:
        _core.logger.error("Tear-sheet request failed")
        raise HTTPException(status_code=500, detail="Internal server error")

