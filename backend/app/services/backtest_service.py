"""
Walk-Forward Strategy Backtester Service.
Evaluates dynamic portfolio rebalancing strategies out-of-sample over historical daily returns.
"""

from collections.abc import Iterable, Mapping
from typing import Dict, Any
import math
import numpy as np
import pandas as pd

from app.services import rust_accel
from app.services.optimization_service import STRATEGIES, optimize

_DEFAULT_OPTIMIZE = optimize
from app.utils.holdings import MIN_ANNUALIZE_DAYS
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

TRADING_DAYS = 252

#: Default friction, in basis points, per UNIT OF ONE-WAY TURNOVER.
#:
#: THE UNIT IS THE PART THAT WAS WRONG, and it was undocumented. This function
#: measures `turnover = 0.5 * sum|dw|` and applies `cost_factor` to that, so a
#: book that is fully exited and fully re-entered accrues 2.0 of turnover and
#: pays `2 * transaction_cost_bps / 10000` over one round trip. The parameter is
#: a ONE-WAY rate. Nothing in the signature, the Pydantic field, the route or
#: the frontend said so, so a caller reasoning from the published round-trip
#: figure below and passing THAT number would have doubled the friction.
#:
#: BASIS -- Indian NSE equity DELIVERY round trip, statutory levies only.
#: Brokerage is excluded on purpose: it is broker- and size-dependent (the same
#: source models a Rs 20/order cap), so no single constant is honest for it.
#: Component table taken from the repo's own sourced note at
#: `.scratch/data-correctness-2026-09/p1-bfinance-0.2.0/issues/
#: 16-costs-date-keyed-schedule.md`, which cites the NSE investor levies pages:
#:
#:   STT                  0.100%      buy and sell
#:   Stamp duty           0.015%      BUY ONLY (0% on the sell)
#:   Exchange txn (NSE)   0.0030699%  buy and sell
#:   SEBI turnover        Rs 10/crore = 0.0001%   buy and sell
#:   GST                  18% on (exchange txn + SEBI) ONLY -- not on STT and
#:                        not on stamp duty
#:
#:     buy  leg  = 11.8740 bps
#:     sell leg  = 10.3740 bps
#:     ROUND TRIP = 22.2481 bps
#:
#: 22.2481 is the "~22-23bps" statutory round trip; the one-way average rate is
#: 22.2481 / 2 = 11.12405 bps, rounded to 11.125 bps. Applied to two-way traded
#: notional (`sum|dw| = 2.0 * turnover`), a 100% A->B rotation (`turnover = 1.0`,
#: selling 100% A and buying 100% B) pays `2.0 * 11.125 = 22.25 bps`.
#:
#: WHAT THIS IS NOT, said here rather than left for a reader to infer:
#:   * UNDATED. Finance Act 2026 (assent 30-Mar-2026; NSE Circular Ref 02/2026
#:     dated 31-Mar-2026) moved option-sale, option-exercise and futures-sale
#:     STT with effect from 01-Apr-2026. Equity DELIVERY STT was left unchanged,
#:     so this figure is equally applicable on both sides of that boundary --
#:     but that is a property of the delivery line alone, and it will not
#:     survive a levy change to it. A date-keyed schedule is the real fix and
#:     is deliberately not built here.
#:   * SYMMETRIC. Stamp duty is buy-only, so the buy leg costs 1.5 bps more
#:     than the sell leg and one scalar cannot express that. This default
#:     averages the two legs rather than asserting either.
DEFAULT_TRANSACTION_COST_BPS = 11.125

DEFAULT_FILING_LAG_DAYS = 45
_SURVIVORSHIP_WARNING_DEFAULT = (
    "Backtest ran without point-in-time constituent history; "
    "results may reflect survivorship bias."
)


def _to_timestamp(value: Any) -> pd.Timestamp | None:
    if value is None:
        return None
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(None)
    return ts


def _is_snapshot_schedule(
    pit_constituents: Mapping[Any, Any],
    columns: Iterable[str],
) -> bool:
    """Detect ``{snapshot_date: [tickers]}`` vs ``{ticker: (entry, exit)}``."""
    col_set = set(columns)
    if not pit_constituents:
        return False
    if any(k in col_set for k in pit_constituents):
        return False
    first_val = next(iter(pit_constituents.values()))
    if isinstance(first_val, (str, bytes)) or not isinstance(first_val, Iterable):
        return False
    # Check if keys parse as timestamps.
    try:
        for k in pit_constituents:
            _to_timestamp(k)
        return True
    except (TypeError, ValueError):
        return False


def _filter_pit_universe_with_mask(
    returns: pd.DataFrame,
    pit_constituents: Mapping[Any, Any] | None = None,
) -> tuple[pd.DataFrame, np.ndarray, Dict[str, Any]]:
    """Internal PIT filter returning ``(masked_returns, active_bool_matrix, metadata)``."""
    if pit_constituents is None:
        return (
            returns.copy(),
            np.ones((len(returns), len(returns.columns)), dtype=bool),
            {
                "pit_filtered": False,
                "excluded_pre_entry_bars": 0,
                "excluded_post_exit_bars": 0,
                "survivorship_warning": _SURVIVORSHIP_WARNING_DEFAULT,
            },
        )

    masked = returns.copy().astype(float)
    try:
        idx_dates = pd.to_datetime(masked.index)
        if getattr(idx_dates, "tz", None) is not None:
            idx_dates = idx_dates.tz_convert(None)
    except (TypeError, ValueError) as exc:
        raise ValueError("PIT universe filtering requires a datetime-like DataFrame index") from exc

    excluded_pre_entry = 0
    excluded_post_exit = 0
    survivorship_warning: str | None = None

    if _is_snapshot_schedule(pit_constituents, masked.columns):
        snapshots = sorted(
            ((_to_timestamp(dt), {str(t) for t in members}) for dt, members in pit_constituents.items()),
            key=lambda pair: pair[0],
        )
        first_seen: dict[str, pd.Timestamp] = {}
        for snap_dt, members in snapshots:
            for ticker in members:
                if ticker not in first_seen:
                    first_seen[ticker] = snap_dt

        n_rows_pit = len(masked)
        cols_list = [str(c) for c in masked.columns]
        n_cols_pit = len(cols_list)
        col_to_idx = {c: idx for idx, c in enumerate(cols_list)}

        # Vectorized O(S * N + T) lookup replacing the O(T * N) Python cell loop.
        # Row 0 of snap_table is all-False (bars strictly before the first snapshot).
        snap_table = np.zeros((len(snapshots) + 1, n_cols_pit), dtype=bool)
        for s_idx, (_snap_dt, members) in enumerate(snapshots):
            for ticker in members:
                c_idx = col_to_idx.get(ticker)
                if c_idx is not None:
                    snap_table[s_idx + 1, c_idx] = True

        idx_ns = idx_dates.to_numpy(dtype="datetime64[ns]").view("int64")
        snap_ns = pd.DatetimeIndex([s[0] for s in snapshots]).to_numpy(dtype="datetime64[ns]").view("int64")
        # searchsorted(side="right") returns count of snapshots <= bar_dt, in [0, len(snapshots)]
        pos = np.searchsorted(snap_ns, idx_ns, side="right")
        active_matrix = snap_table[pos] if n_rows_pit > 0 else np.zeros((0, n_cols_pit), dtype=bool)

        max_i64 = np.iinfo(np.int64).max
        first_seen_ns = np.array(
            [
                pd.Timestamp(first_seen[c]).as_unit("ns").value if c in first_seen else max_i64
                for c in cols_list
            ],
            dtype=np.int64,
        )
        inactive_mask = ~active_matrix
        pre_entry_mask = inactive_mask & (idx_ns[:, None] < first_seen_ns[None, :])
        excluded_pre_entry = int(pre_entry_mask.sum())
        excluded_post_exit = int(inactive_mask.sum()) - excluded_pre_entry

        masked = pd.DataFrame(
            np.where(active_matrix, masked.to_numpy(dtype=float), np.nan),
            index=masked.index,
            columns=masked.columns,
        )
    else:
        active_matrix = np.ones((len(masked), len(masked.columns)), dtype=bool)
        missing_cols: list[str] = []
        for col_idx, col in enumerate(masked.columns):
            if col not in pit_constituents:
                missing_cols.append(str(col))
                continue
            spec = pit_constituents[col]
            if isinstance(spec, (tuple, list)):
                if len(spec) != 2:
                    raise ValueError(
                        f"PIT constituent window for '{col}' must be a 2-tuple (entry_date, exit_date)"
                    )
                entry_ts = _to_timestamp(spec[0])
                exit_ts = _to_timestamp(spec[1])
            else:
                entry_ts = _to_timestamp(spec)
                exit_ts = None

            if entry_ts is not None and exit_ts is not None and entry_ts > exit_ts:
                raise ValueError(
                    f"PIT entry_date ({entry_ts.date()}) is after exit_date ({exit_ts.date()}) for '{col}'"
                )

            if entry_ts is not None:
                pre_mask = idx_dates < entry_ts
                excluded_pre_entry += int(pre_mask.sum())
                active_matrix[pre_mask, col_idx] = False
                masked.loc[pre_mask, col] = np.nan
            if exit_ts is not None:
                post_mask = idx_dates > exit_ts
                excluded_post_exit += int(post_mask.sum())
                active_matrix[post_mask, col_idx] = False
                masked.loc[post_mask, col] = np.nan

        if missing_cols:
            survivorship_warning = (
                f"Missing PIT constituent windows for: {', '.join(sorted(missing_cols))}"
            )

    return masked, active_matrix, {
        "pit_filtered": True,
        "excluded_pre_entry_bars": int(excluded_pre_entry),
        "excluded_post_exit_bars": int(excluded_post_exit),
        "survivorship_warning": survivorship_warning,
    }


def filter_pit_universe(
    returns: pd.DataFrame,
    pit_constituents: Mapping[Any, Any] | None = None,
) -> tuple[pd.DataFrame, Dict[str, Any]]:
    """Mask out-of-universe return bars using point-in-time constituent windows.

    Supports two ``pit_constituents`` formats:
    1. Ticker-keyed: ``{ticker: (entry_date, exit_date)}`` (or ``{ticker: entry_date}``),
       where either bound may be ``None`` for open-ended membership.
    2. Snapshot-date-keyed: ``{snapshot_date: [active_tickers...]}`` where each
       snapshot remains active until the next snapshot date.

    Returns ``(masked_returns, metadata)`` where excluded bars are set to ``NaN``
    and ``metadata`` reports ``pit_filtered``, ``excluded_pre_entry_bars``,
    ``excluded_post_exit_bars``, and ``survivorship_warning``.
    """
    masked, _active_matrix, meta = _filter_pit_universe_with_mask(returns, pit_constituents)
    return masked, meta


def apply_filing_lag(
    fundamentals: pd.DataFrame,
    filing_lag_days: int = DEFAULT_FILING_LAG_DAYS,
    *,
    period_end_col: str = "period_end",
    available_date_col: str = "available_date",
    as_of_date: Any = None,
) -> pd.DataFrame:
    """Enforce a reporting/filing lag on fundamental records to prevent look-ahead bias.

    Adds ``filing_lag_days`` to ``period_end_col`` (or the DatetimeIndex when
    ``period_end_col`` is absent) to compute ``available_date_col``. When
    ``as_of_date`` is supplied, rows with ``available_date > as_of_date`` are
    excluded.
    """
    try:
        lag_days = int(filing_lag_days)
    except (TypeError, ValueError) as exc:
        raise ValueError("filing_lag_days must be a non-negative integer") from exc
    if lag_days < 0:
        raise ValueError(f"filing_lag_days must be >= 0, got {lag_days}")

    df = fundamentals.copy()
    delta = pd.Timedelta(days=lag_days)
    as_of_ts = _to_timestamp(as_of_date) if as_of_date is not None else None

    if period_end_col in df.columns:
        period_dates = pd.to_datetime(df[period_end_col])
        if getattr(period_dates.dt, "tz", None) is not None:
            period_dates = period_dates.dt.tz_convert(None)
        avail_dates = period_dates + delta
        df[available_date_col] = avail_dates
        if as_of_ts is not None:
            df = df.loc[avail_dates <= as_of_ts].copy()
    else:
        idx_dates = pd.to_datetime(df.index)
        if getattr(idx_dates, "tz", None) is not None:
            idx_dates = idx_dates.tz_convert(None)
        avail_dates = idx_dates + delta
        df[available_date_col] = avail_dates
        df.index = avail_dates
        if as_of_ts is not None:
            df = df.loc[avail_dates <= as_of_ts].copy()

    return df



def run_walk_forward_backtest(
    returns: pd.DataFrame,
    strategy: str = "hrp",
    rebalance_freq_days: int = 21,
    lookback_days: int = 252,
    transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS,
    risk_free_rate: float = 0.065,
    pit_constituents: Mapping[Any, Any] | None = None,
    filing_lag_days: int = DEFAULT_FILING_LAG_DAYS,
) -> Dict[str, Any]:
    """
    Run out-of-sample walk-forward backtest over wide returns dataframe.

    Raises ValueError for invalid input (unknown strategy, bad windows);
    per-window optimizer failures fall back to retaining previous weights.
    """
    # Validate economic controls before any optimizer or simulation work.
    try:
        transaction_cost_bps = float(transaction_cost_bps)
        risk_free_rate = float(risk_free_rate)
    except (TypeError, ValueError) as exc:
        raise ValueError("transaction_cost_bps and risk_free_rate must be finite numbers") from exc
    if not math.isfinite(transaction_cost_bps) or transaction_cost_bps < 0.0:
        raise ValueError("transaction_cost_bps must be finite and >= 0")
    if not math.isfinite(risk_free_rate):
        raise ValueError("risk_free_rate must be finite")
    try:
        filing_lag_days = int(filing_lag_days)
    except (TypeError, ValueError) as exc:
        raise ValueError("filing_lag_days must be a non-negative integer") from exc
    if filing_lag_days < 0:
        raise ValueError(f"filing_lag_days must be >= 0, got {filing_lag_days}")

    # Fail fast on invalid input: a bogus strategy must not be silently
    # swallowed by the per-window solver-failure fallback below.
    if strategy not in STRATEGIES and strategy != "equal_weight":
        raise ValueError(
            f"Unknown strategy '{strategy}'. Choose from {list(STRATEGIES)} or 'equal_weight'"
        )
    if lookback_days < 20:
        raise ValueError(f"lookback_days must be >= 20, got {lookback_days}")
    if rebalance_freq_days < 1:
        raise ValueError(f"rebalance_freq_days must be >= 1, got {rebalance_freq_days}")

    if len(returns) < 30:
        raise ValueError(
            f"Insufficient data for backtest: have {len(returns)} days, "
            f"need at least 30 days."
        )
    if returns.empty or len(returns.columns) == 0:
        raise ValueError("returns must contain at least one asset")

    # A frame shorter than the requested window cannot answer the request, so
    # the window is reduced -- but the reduction is a DIFFERENT quantity from
    # the one that was asked for and is published as such. Both windows are
    # recorded before the rewrite so the payload can name the ask beside the
    # answer; without them a 756-day request silently received a 20-day
    # backtest under the same key, on the same curve, with nothing saying so.
    requested_lookback_days = int(lookback_days)
    requested_rebalance_freq_days = int(rebalance_freq_days)
    requested_windows_honoured = True
    if len(returns) < lookback_days + rebalance_freq_days:
        lookback_days = max(20, int(len(returns) * 0.4))
        rebalance_freq_days = max(5, int(len(returns) * 0.1))
        requested_windows_honoured = False

    assets = list(returns.columns)
    pit_masked_returns, pit_active_bool, pit_meta = _filter_pit_universe_with_mask(
        returns, pit_constituents
    )
    # Validate finiteness AFTER PIT masking so real IPO/delisting frames with
    # NaN pre-entry or post-exit bars are accepted while any non-finite bar
    # inside an active constituent window is still rejected.
    if pit_meta["pit_filtered"]:
        active_vals = pit_masked_returns.to_numpy(dtype=float)[pit_active_bool]
        if active_vals.size > 0 and not np.isfinite(active_vals).all():
            raise ValueError("returns must contain only finite values on active PIT bars")
        pit_active_mask = pd.DataFrame(
            pit_active_bool, index=returns.index, columns=returns.columns
        )
    else:
        if not np.isfinite(returns.to_numpy(dtype=float)).all():
            raise ValueError("returns must contain only finite values")
        pit_active_mask = None

    # One-way rate applied to two-way traded notional (2.0 * turnover = sum|dw|):
    # a 100% A->B rotation (turnover = 1.0) sells 1.0 and buys 1.0, paying
    # 2 * transaction_cost_bps (22.25 bps at the 11.125 bps default).
    cost_factor = transaction_cost_bps / 10000.0

    # Rebalance schedule indices. The final boundary must be len(returns)
    # (exclusive slice end) so the LAST day of the frame is simulated —
    # appending len-1 would silently drop it from every backtest.
    rebalance_indices = list(range(lookback_days, len(returns), rebalance_freq_days))
    if not rebalance_indices or rebalance_indices[-1] != len(returns):
        rebalance_indices.append(len(returns))

    # Strategy weights are self-financing: after each day, holdings drift with
    # their realised returns until the next scheduled boundary.  The benchmark
    # is an explicitly labelled equal-weight buy-and-hold basket (also drifting,
    # with no rebalance or costs), so the two curves remain economically
    # comparable without hidden daily rebalancing.
    rebal_starts = [
        rebalance_indices[i]
        for i in range(len(rebalance_indices) - 1)
        if rebalance_indices[i + 1] > rebalance_indices[i]
    ]
    if not rebal_starts:
        raise ValueError("Backtest produced zero out-of-sample return days.")

    sim_source = pit_masked_returns if pit_active_mask is not None else returns
    sim_returns_mat = np.ascontiguousarray(sim_source.to_numpy(dtype=np.float64))

    if pit_active_mask is not None:
        first_active = pit_active_bool[rebal_starts[0]]
        if first_active.any():
            init_w = np.where(first_active, 1.0 / float(first_active.sum()), 0.0)
        else:
            init_w = np.zeros(len(assets), dtype=np.float64)
    else:
        init_w = np.full(len(assets), 1.0 / float(len(assets)), dtype=np.float64)

    # Phase 1: Compute target weights at each rebalance boundary.
    # If every optimizer call succeeds (the common case), the entire walk-forward
    # PnL simulation runs in a single Rust kernel call with zero Python day-loop.
    # If an optimizer call fails, we compute the exact drifted weights up to that
    # boundary so weight-retention semantics remain 100% identical.
    target_weights_rows: list[np.ndarray] = []
    for r_idx, t_start in enumerate(rebal_starts):
        if pit_active_mask is not None:
            active_flags = pit_active_bool[t_start]
            active_assets = [a for a, is_on in zip(assets, active_flags) if is_on]
        else:
            active_flags = np.ones(len(assets), dtype=bool)
            active_assets = assets

        if not active_assets:
            new_weights = np.zeros(len(assets), dtype=np.float64)
        elif len(active_assets) == 1 or strategy == "equal_weight":
            new_weights = np.where(active_flags, 1.0 / float(len(active_assets)), 0.0)
        else:
            if pit_active_mask is not None:
                train_window = pit_masked_returns.iloc[t_start - lookback_days:t_start][active_assets].dropna(how="any")
            else:
                train_window = returns.iloc[t_start - lookback_days:t_start]

            if len(train_window) < 2:
                new_weights = np.where(active_flags, 1.0 / float(len(active_assets)), 0.0)
            else:
                try:
                    if optimize is _DEFAULT_OPTIMIZE:
                        opt_res = optimize(
                            train_window,
                            strategy=strategy,
                            risk_free_rate=risk_free_rate,
                            include_uncertainty=False,
                        )
                    else:
                        opt_res = optimize(
                            train_window, strategy=strategy, risk_free_rate=risk_free_rate
                        )
                    new_weights = np.array(
                        [opt_res["weights"].get(a, 0.0) if is_on else 0.0 for a, is_on in zip(assets, active_flags)],
                        dtype=np.float64,
                    )
                    new_weights = np.clip(new_weights, 0.0, None)
                    if new_weights.sum() > 0 and np.isfinite(new_weights).all():
                        new_weights /= new_weights.sum()
                    else:
                        new_weights = np.where(active_flags, 1.0 / float(len(active_assets)), 0.0)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Optimization failed on day {t_start} for {strategy}: {e}. Retaining previous weights.")
                    # Recover drifted weights from previous holding period
                    if r_idx == 0:
                        prev_w = init_w.copy()
                    else:
                        prev_w = target_weights_rows[-1].copy()
                        prev_start = rebal_starts[r_idx - 1]
                        for t_prev in range(prev_start, t_start):
                            raw_r = sim_returns_mat[t_prev]
                            fin = np.isfinite(raw_r)
                            if not fin.all() and (prev_w > 0.0).any() and not fin[prev_w > 0.0].all():
                                rem = np.where(fin, prev_w, 0.0)
                                s_rem = float(rem.sum())
                                prev_w = rem / s_rem if s_rem > 0.0 else np.zeros_like(prev_w)
                            safe_r = np.where(fin, raw_r, 0.0)
                            g_r = float(prev_w @ safe_r)
                            denom = 1.0 + g_r
                            if denom <= 1e-12 or not np.isfinite(denom):
                                raise ValueError("backtest encountered non-positive/non-finite simulated wealth") from e
                            prev_w = prev_w * (1.0 + safe_r) / denom
                    retained = np.where(active_flags, prev_w, 0.0)
                    if retained.sum() > 0:
                        new_weights = retained / retained.sum()
                    else:
                        new_weights = np.where(active_flags, 1.0 / float(len(active_assets)), 0.0)

        target_weights_rows.append(new_weights)

    target_weights_mat = np.vstack(target_weights_rows)

    # Phase 2: Run full walk-forward strategy PnL in pure Rust.
    strat_rets, strat_cum, turnovers_arr, _total_cost_drag = rust_accel.backtest_walkforward_pnl(
        sim_returns_mat,
        target_weights_mat,
        rebal_starts,
        transaction_cost_bps,
        initial_weights=init_w,
    )
    total_turnover = float(np.sum(turnovers_arr))

    rebalance_events = []
    for r_idx, t_start in enumerate(rebal_starts):
        turnover = float(turnovers_arr[r_idx])
        cost_penalty = 2.0 * turnover * cost_factor
        rebalance_date = (
            str(returns.index[t_start])[:10]
            if hasattr(returns.index[t_start], "strftime")
            else str(returns.index[t_start])
        )
        rebalance_events.append({
            "date": rebalance_date,
            "turnover": round(turnover, 4),
            "cost_penalty": round(cost_penalty, 6),
            "weights": {a: round(float(w), 4) for a, w in zip(assets, target_weights_rows[r_idx])},
        })

    # Phase 3: Compute equal-weight buy-and-hold benchmark curve.
    # In non-PIT mode (or when initial active basket never fully delists),
    # delegate directly to the Rust PnL kernel with zero transaction costs.
    if pit_active_mask is None:
        bench_rets, bench_cum, _, _ = rust_accel.backtest_walkforward_pnl(
            sim_returns_mat,
            init_w[None, :],
            [rebal_starts[0]],
            0.0,
            initial_weights=init_w,
        )
    else:
        bench_bh_weights = init_w.copy()
        sim_slice = sim_returns_mat[rebal_starts[0]:]
        bench_rets = np.empty(len(sim_slice), dtype=np.float64)
        for offset in range(len(sim_slice)):
            raw_row = sim_slice[offset]
            bar_active = np.isfinite(raw_row)
            row = np.where(bar_active, raw_row, 0.0)
            if (bench_bh_weights > 0.0).any() and not bar_active[bench_bh_weights > 0.0].all():
                b_rem = np.where(bar_active, bench_bh_weights, 0.0)
                b_sum = float(b_rem.sum())
                bench_bh_weights = b_rem / b_sum if b_sum > 0.0 else np.zeros_like(bench_bh_weights)
            if float(bench_bh_weights.sum()) == 0.0 and bar_active.any():
                bench_bh_weights = np.where(bar_active, 1.0 / float(bar_active.sum()), 0.0)
            gross_bench_ret = float(bench_bh_weights @ row)
            bench_denominator = 1.0 + gross_bench_ret
            if bench_denominator <= 1e-12 or not np.isfinite(bench_denominator):
                raise ValueError("backtest encountered non-positive/non-finite simulated wealth")
            bench_bh_weights = bench_bh_weights * (1.0 + row) / bench_denominator
            bench_rets[offset] = gross_bench_ret
        bench_cum = np.cumprod(1.0 + bench_rets)

    sim_index = returns.index[rebal_starts[0]:]
    if isinstance(sim_index, pd.DatetimeIndex):
        dates = sim_index.strftime("%Y-%m-%d").tolist()
    else:
        dates = [str(d)[:10] if hasattr(d, "strftime") else str(d) for d in sim_index]
    strat_wealth = np.concatenate(([1.0], strat_cum))
    bench_wealth = np.concatenate(([1.0], bench_cum))

    strat_peaks = np.maximum.accumulate(strat_wealth)
    bench_peaks = np.maximum.accumulate(bench_wealth)
    strat_dd_all = (strat_wealth - strat_peaks) / strat_peaks
    bench_dd_all = (bench_wealth - bench_peaks) / bench_peaks
    strat_dds = strat_dd_all[1:]
    bench_dds = bench_dd_all[1:]

    n_days = len(strat_rets)
    years = n_days / TRADING_DAYS

    # MIN_ANNUALIZE_DAYS (app/utils/holdings.py) is the codebase's own gate:
    # below it, annualizing "fabricates triple-digit percentages", and its own
    # docstring names "CAGR, Sharpe, Sortino, Calmar, annualized vol". It is
    # applied to the days the curve was actually SIMULATED, not to the input
    # frame -- the frame's length includes the lookback burn, and it is the
    # curve that every annualized figure below describes. A caller whose window
    # was honoured can still land under the gate (40 rows, a 20-day lookback and
    # a 20-day rebalance simulate 20 days), so the route's own input-frame check
    # cannot stand in for it. The estimators are untouched where the gate
    # applies: this is a missing gate, not bad arithmetic. Below the gate the
    # figure is withheld (None), the shape this function already uses for an
    # unusable Sharpe denominator and an unusable Calmar.
    #
    # ONE predicate covers all seven published figures -- cagr,
    # benchmark_cagr, calmar_ratio, annualized_volatility,
    # benchmark_volatility, sharpe_ratio, benchmark_sharpe -- because they are
    # one measurement family: every one of them extrapolates the simulated
    # window to a year. Gating three of them left a 10-day run publishing
    # `annualized_volatility = 0.102` and `sharpe_ratio = 3.0169`, which is the
    # same fabrication as the CAGR the gate had just removed.
    annualizable = n_days >= MIN_ANNUALIZE_DAYS and years > 0

    strat_cagr = float((strat_cum[-1]) ** (1.0 / years) - 1.0) if annualizable else None
    bench_cagr = float((bench_cum[-1]) ** (1.0 / years) - 1.0) if annualizable else None

    # Sharpe (1966) / Lo (2002): mean-based excess return over ddof=1 sample
    # volatility — not geometric CAGR over population std.
    strat_mu_d = float(np.mean(strat_rets))
    strat_sd_d = float(np.std(strat_rets, ddof=1)) if n_days > 1 else 0.0
    bench_mu_d = float(np.mean(bench_rets))
    bench_sd_d = float(np.std(bench_rets, ddof=1)) if n_days > 1 else 0.0

    strat_vol = float(strat_sd_d * np.sqrt(TRADING_DAYS)) if annualizable else None
    bench_vol = float(bench_sd_d * np.sqrt(TRADING_DAYS)) if annualizable else None

    # The Sharpe consumes the volatility, so it inherits the gate through it:
    # without the `is not None` half this raises TypeError on a short run, the
    # same cascade the Calmar below already guards. A Sharpe over a window too
    # short to annualize is not a conservative Sharpe, it is a wrong one -- the
    # denominator is a standard deviation of ten days scaled by sqrt(252).
    strat_sharpe = (
        float((strat_mu_d * TRADING_DAYS - risk_free_rate) / strat_vol)
        if strat_vol is not None and strat_vol > 0
        else None
    )
    bench_sharpe = (
        float((bench_mu_d * TRADING_DAYS - risk_free_rate) / bench_vol)
        if bench_vol is not None and bench_vol > 0
        else None
    )

    strat_mdd = float(np.min(strat_dd_all))
    bench_mdd = float(np.min(bench_dd_all))

    # Calmar consumes the CAGR, so it inherits the gate: without the `is not
    # None` half this raises TypeError on a short run and the caller gets a 500
    # instead of the refusal the CAGR just published.
    strat_calmar = (
        float(strat_cagr / abs(strat_mdd))
        if strat_cagr is not None and abs(strat_mdd) > 0
        else None
    )

    equity_curve = [
        {"date": d, "strategy": round(float(s), 4), "benchmark": round(float(b), 4)}
        for d, s, b in zip(dates, strat_cum, bench_cum)
    ]

    drawdowns = [
        {"date": d, "strategy": round(float(s), 4), "benchmark": round(float(b), 4)}
        for d, s, b in zip(dates, strat_dds, bench_dds)
    ]

    return {
        "strategy": strategy,
        # Which window produced the curve. `*_requested` is what the caller
        # asked for; the unsuffixed keys are what ran. `requested_windows_honoured`
        # is the one-line answer to "did I get what I asked for", and
        # `simulated_days` / `input_days` keep the days analysed distinct from
        # the rows supplied -- conflating the two is how a 48-day backtest was
        # published under a 120-day history.
        "lookback_days": int(lookback_days),
        "lookback_days_requested": requested_lookback_days,
        "rebalance_freq_days": int(rebalance_freq_days),
        "rebalance_freq_days_requested": requested_rebalance_freq_days,
        "requested_windows_honoured": bool(requested_windows_honoured),
        "simulated_days": int(n_days),
        "input_days": int(len(returns)),
        # The gate that withholds the annualized figures, published with its
        # own day count so a null cagr is readable without the source. Every
        # key below that extrapolates the simulated window to a year is null
        # when `annualized` is False; the drawdowns, the curve and the turnover
        # are measured on the window itself and are published either way.
        "annualized": bool(annualizable),
        "minimum_observations_required": MIN_ANNUALIZE_DAYS,
        "cagr": round(strat_cagr, 4) if strat_cagr is not None else None,
        "annualized_volatility": round(strat_vol, 4) if strat_vol is not None else None,
        "sharpe_ratio": round(strat_sharpe, 4) if strat_sharpe is not None else None,
        "max_drawdown": round(strat_mdd, 4),
        "calmar_ratio": round(strat_calmar, 4) if strat_calmar is not None else None,
        "total_turnover": round(total_turnover, 2),
        "total_rebalances": len(rebalance_events),
        "benchmark_method": "equal_weight_buy_and_hold",
        "strategy_accounting": "self_financing_weight_drift",
        "benchmark_cagr": round(bench_cagr, 4) if bench_cagr is not None else None,
        "benchmark_volatility": round(bench_vol, 4) if bench_vol is not None else None,
        "benchmark_sharpe": round(bench_sharpe, 4) if bench_sharpe is not None else None,
        "benchmark_max_drawdown": round(bench_mdd, 4),
        "equity_curve": equity_curve,
        "drawdowns": drawdowns,
        "rebalance_events": rebalance_events,
        "pit_integrity": {
            "pit_filtered": bool(pit_meta["pit_filtered"]),
            "filing_lag_days": int(filing_lag_days),
            "excluded_pre_entry_bars": int(pit_meta["excluded_pre_entry_bars"]),
            "survivorship_warning": pit_meta["survivorship_warning"],
        },
    }


class BacktestService:
    """Walk-forward backtester with optional Point-in-Time (PIT) universe and filing-lag guards."""

    def __init__(
        self,
        pit_constituents: Mapping[Any, Any] | None = None,
        filing_lag_days: int = DEFAULT_FILING_LAG_DAYS,
    ) -> None:
        try:
            lag_days = int(filing_lag_days)
        except (TypeError, ValueError) as exc:
            raise ValueError("filing_lag_days must be a non-negative integer") from exc
        if lag_days < 0:
            raise ValueError(f"filing_lag_days must be >= 0, got {lag_days}")
        self.pit_constituents = pit_constituents
        self.filing_lag_days = lag_days

    def filter_pit_universe(
        self,
        returns: pd.DataFrame,
        pit_constituents: Mapping[Any, Any] | None = None,
    ) -> tuple[pd.DataFrame, Dict[str, Any]]:
        constituents = self.pit_constituents if pit_constituents is None else pit_constituents
        return filter_pit_universe(returns, constituents)

    def apply_filing_lag(
        self,
        fundamentals: pd.DataFrame,
        filing_lag_days: int | None = None,
        *,
        period_end_col: str = "period_end",
        available_date_col: str = "available_date",
        as_of_date: Any = None,
    ) -> pd.DataFrame:
        lag = self.filing_lag_days if filing_lag_days is None else filing_lag_days
        return apply_filing_lag(
            fundamentals,
            filing_lag_days=lag,
            period_end_col=period_end_col,
            available_date_col=available_date_col,
            as_of_date=as_of_date,
        )

    def run_walk_forward_backtest(
        self,
        returns: pd.DataFrame,
        strategy: str = "hrp",
        rebalance_freq_days: int = 21,
        lookback_days: int = 252,
        transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS,
        risk_free_rate: float = 0.065,
        pit_constituents: Mapping[Any, Any] | None = None,
        filing_lag_days: int | None = None,
    ) -> Dict[str, Any]:
        constituents = self.pit_constituents if pit_constituents is None else pit_constituents
        lag = self.filing_lag_days if filing_lag_days is None else filing_lag_days
        return run_walk_forward_backtest(
            returns,
            strategy=strategy,
            rebalance_freq_days=rebalance_freq_days,
            lookback_days=lookback_days,
            transaction_cost_bps=transaction_cost_bps,
            risk_free_rate=risk_free_rate,
            pit_constituents=constituents,
            filing_lag_days=lag,
        )
