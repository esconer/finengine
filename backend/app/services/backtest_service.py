"""
Walk-Forward Strategy Backtester Service.
Evaluates dynamic portfolio rebalancing strategies out-of-sample over historical daily returns.
"""

from typing import Dict, Any
import math
import numpy as np
import pandas as pd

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
#: 22.2481 is the "~22-23bps" this default is measured against; it is NOT the
#: value to pass in, because the one-way application halves it: 22.2481 / 2 =
#: 11.1240, rounded to 11.1. The previous default of 10.0 therefore modelled a
#: 20.0 bps round trip -- understated by ~11%, not by the ~2x that comparing
#: the raw literal against the round trip suggests.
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
DEFAULT_TRANSACTION_COST_BPS = 11.1


def run_walk_forward_backtest(
    returns: pd.DataFrame,
    strategy: str = "hrp",
    rebalance_freq_days: int = 21,
    lookback_days: int = 252,
    transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS,
    risk_free_rate: float = 0.02,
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
    if not np.isfinite(returns.to_numpy(dtype=float)).all():
        raise ValueError("returns must contain only finite values")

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
    # One-way rate applied to one-way turnover: a full exit and re-entry pays
    # 2 * this, i.e. one round trip. See DEFAULT_TRANSACTION_COST_BPS for the
    # statutory derivation and why the default is 11.1 and not 22.2.
    cost_factor = transaction_cost_bps / 10000.0

    # Rebalance schedule indices. The final boundary must be len(returns)
    # (exclusive slice end) so the LAST day of the frame is simulated —
    # appending len-1 would silently drop it from every backtest.
    rebalance_indices = list(range(lookback_days, len(returns), rebalance_freq_days))
    if not rebalance_indices or rebalance_indices[-1] != len(returns):
        rebalance_indices.append(len(returns))

    daily_strategy_returns = []
    daily_benchmark_returns = []
    rebalance_events = []

    # Strategy weights are self-financing: after each day, holdings drift with
    # their realised returns until the next scheduled boundary.  The benchmark
    # is an explicitly labelled equal-weight buy-and-hold basket (also drifting,
    # with no rebalance or costs), so the two curves remain economically
    # comparable without hidden daily rebalancing.
    current_weights = np.ones(len(assets)) / len(assets)
    bench_bh_weights = np.ones(len(assets)) / len(assets)
    total_turnover = 0.0

    for i in range(len(rebalance_indices) - 1):
        t_start = rebalance_indices[i]
        t_end = rebalance_indices[i + 1]
        if t_end <= t_start:
            continue

        train_window = returns.iloc[t_start - lookback_days:t_start]

        if len(assets) == 1 or strategy == "equal_weight":
            new_weights = np.ones(len(assets)) / len(assets)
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
                new_weights = np.array([opt_res["weights"].get(a, 0.0) for a in assets], dtype=float)
                new_weights = np.clip(new_weights, 0.0, None)
                if new_weights.sum() > 0 and np.isfinite(new_weights).all():
                    new_weights /= new_weights.sum()
                else:
                    new_weights = np.ones(len(assets)) / len(assets)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Optimization failed on day {t_start} for {strategy}: {e}. Retaining previous weights.")
                new_weights = current_weights.copy()

        # One-way turnover: sum|Δw| double-counts (10% A→B reads 0.2 turnover),
        # so halve it before applying the cost rate.  Turnover is measured from
        # the drifted pre-boundary holdings, not from yesterday's target.
        turnover = float(0.5 * np.sum(np.abs(new_weights - current_weights)))
        total_turnover += turnover
        cost_penalty = turnover * cost_factor

        current_weights = new_weights.copy()
        rebalance_date = str(returns.index[t_start])[:10] if hasattr(returns.index[t_start], "strftime") else str(returns.index[t_start])
        rebalance_events.append({
            "date": rebalance_date,
            "turnover": round(turnover, 4),
            "cost_penalty": round(cost_penalty, 6),
            "weights": {a: round(float(w), 4) for a, w in zip(assets, new_weights)}
        })

        test_chunk = returns.iloc[t_start:t_end]
        chunk_vals = test_chunk.to_numpy(dtype=float)
        chunk_index = test_chunk.index

        for offset, row_name in enumerate(chunk_index):
            row = chunk_vals[offset]
            gross_strat_ret = float(current_weights @ row)
            gross_bench_ret = float(bench_bh_weights @ row)

            day_strat_ret = gross_strat_ret
            if offset == 0:
                # Pay scheduled-boundary friction on capital before earning the
                # first return of the new holding period.
                day_strat_ret = (1.0 - cost_penalty) * (1.0 + gross_strat_ret) - 1.0

            strat_denominator = 1.0 + gross_strat_ret
            bench_denominator = 1.0 + gross_bench_ret
            if (
                strat_denominator <= 1e-12
                or bench_denominator <= 1e-12
                or not np.isfinite(strat_denominator)
                or not np.isfinite(bench_denominator)
            ):
                raise ValueError("backtest encountered non-positive/non-finite simulated wealth")

            # w[t+1] = w[t] * (1 + r[t]) / (1 + w[t]ᵀr[t]).
            current_weights = current_weights * (1.0 + row) / strat_denominator
            bench_bh_weights = bench_bh_weights * (1.0 + row) / bench_denominator

            date_str = str(row_name)[:10] if hasattr(row_name, "strftime") else str(row_name)
            daily_strategy_returns.append((date_str, day_strat_ret))
            daily_benchmark_returns.append((date_str, gross_bench_ret))

    if not daily_strategy_returns:
        raise ValueError("Backtest produced zero out-of-sample return days.")

    strat_rets = np.array([r for _, r in daily_strategy_returns])
    bench_rets = np.array([r for _, r in daily_benchmark_returns])
    dates = [d for d, _ in daily_strategy_returns]

    # Include initial wealth 1.0 as the first peak.  The first out-of-sample
    # loss must be able to create a drawdown immediately.
    strat_cum = np.cumprod(1.0 + strat_rets)
    bench_cum = np.cumprod(1.0 + bench_rets)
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
    }
