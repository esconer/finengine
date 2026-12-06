'use client';

/**
 * PIT-Masked Walk-Forward Strategy Backtester (/dashboard/backtest).
 * Calls POST /api/v1/analytics/backtest via analyticsApi.runBacktest with:
 * - Strategy / weighting selector (HRP, Min Vol, Max Sharpe, Min CVaR, Black-Litterman, Equal Weight)
 * - Rebalance frequency, lookback window, history window
 * - Transaction cost & slippage bps controls (combined into one-way transaction_cost_bps)
 * - PIT universe masking toggle + filing lag days
 * - CAGR, Sharpe, Sortino, Max Drawdown, Calmar, and Turnover KPI cards (honest N/A on null/missing)
 * - Recharts Equity Curve & Drawdown charts (isAnimationActive={false})
 */

import React, { useCallback, useMemo, useState } from 'react';
import Link from 'next/link';
import {
  History,
  Play,
  AlertCircle,
  ShieldCheck,
  AlertTriangle,
  TrendingUp,
  TrendingDown,
  ArrowRight,
  SlidersHorizontal,
} from 'lucide-react';
import {
  ResponsiveContainer,
  AreaChart,
  Area,
  ReferenceLine,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
} from 'recharts';

import {
  analyticsApi,
  type BacktestRequest,
  type BacktestResponse,
  type BacktestStrategy,
  type PitConstituentsMap,
} from '@/lib/api';
import { useUIStore } from '@/lib/store';

interface ChartTooltipProps {
  active?: boolean;
  label?: string | number;
  payload?: ReadonlyArray<{ name?: string; value?: number; color?: string }>;
  suffix?: string;
}

function BacktestChartTooltip({ active, label, payload, suffix = '' }: ChartTooltipProps) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-2 text-xs shadow-lg text-slate-900 dark:text-slate-100">
      <div className="font-mono font-semibold text-slate-700 dark:text-slate-300 mb-1">{label}</div>
      {payload.map((entry, idx) => (
        <div key={idx} className="flex items-center justify-between gap-4 font-mono tabular-nums">
          <span style={{ color: entry.color }}>{entry.name}:</span>
          <span className="font-semibold">
            {typeof entry.value === 'number' && Number.isFinite(entry.value)
              ? `${entry.value.toFixed(2)}${suffix}`
              : 'N/A'}
          </span>
        </div>
      ))}
    </div>
  );
}

const STRATEGIES: ReadonlyArray<{ value: BacktestStrategy; label: string; desc: string }> = [
  { value: 'hrp', label: 'Hierarchical Risk Parity (HRP)', desc: 'Cluster-based inverse-variance allocation' },
  { value: 'min_vol', label: 'Minimum Volatility', desc: 'Global minimum-variance portfolio' },
  { value: 'max_sharpe', label: 'Maximum Sharpe', desc: 'Tangency portfolio maximizing risk-adjusted return' },
  { value: 'min_cvar', label: 'Minimum CVaR (Tail Risk)', desc: 'Expected shortfall minimization' },
  { value: 'black_litterman', label: 'Black-Litterman', desc: 'Equilibrium prior blended with views' },
  { value: 'equal_weight', label: 'Equal Weight (1/N)', desc: 'Periodic equal-weight rebalancing' },
];

const REBALANCE_OPTIONS: ReadonlyArray<{ value: number; label: string }> = [
  { value: 5, label: 'Weekly (5d)' },
  { value: 21, label: 'Monthly (21d)' },
  { value: 63, label: 'Quarterly (63d)' },
  { value: 126, label: 'Semi-Annual (126d)' },
  { value: 252, label: 'Annual (252d)' },
];

const isFiniteNum = (v: number | null | undefined): v is number =>
  v !== null && v !== undefined && Number.isFinite(v);

const formatPct = (v: number | null | undefined, digits = 2): string =>
  isFiniteNum(v) ? `${(v * 100).toFixed(digits)}%` : 'N/A';

const formatRatio = (v: number | null | undefined, digits = 2): string =>
  isFiniteNum(v) ? v.toFixed(digits) : 'N/A';

const formatTurnover = (v: number | null | undefined): string =>
  isFiniteNum(v) ? `${(v * 100).toFixed(1)}%` : 'N/A';

export default function BacktestPage() {
  const isProMode = useUIStore((s) => s?.experienceMode) === 'pro';

  const [strategy, setStrategy] = useState<BacktestStrategy>('hrp');
  const [rebalanceFreqDays, setRebalanceFreqDays] = useState<number>(21);
  const [lookbackDays, setLookbackDays] = useState<number>(252);
  const [historyDays, setHistoryDays] = useState<number>(750);
  const [txCostBps, setTxCostBps] = useState<number>(11.125);
  const [slippageBps, setSlippageBps] = useState<number>(0);
  const [pitMaskEnabled, setPitMaskEnabled] = useState<boolean>(false);
  const [filingLagDays, setFilingLagDays] = useState<number>(45);
  const [tickersInput, setTickersInput] = useState<string>('');

  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<BacktestResponse | null>(null);

  const totalCostBps = useMemo(
    () => Math.max(0, Number(((Number.isFinite(txCostBps) ? txCostBps : 0) + (Number.isFinite(slippageBps) ? slippageBps : 0)).toFixed(4))),
    [txCostBps, slippageBps]
  );

  const runBacktest = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const parsedTickers = tickersInput
        .split(/[,\s]+/)
        .map((t) => t.trim().toUpperCase())
        .filter(Boolean);

      let pitConstituents: PitConstituentsMap | undefined;
      if (pitMaskEnabled) {
        if (parsedTickers.length > 0) {
          const startDate = new Date(Date.now() - historyDays * 86_400_000)
            .toISOString()
            .slice(0, 10);
          pitConstituents = { [startDate]: parsedTickers };
        } else {
          pitConstituents = {};
        }
      }

      const payload: BacktestRequest = {
        strategy,
        rebalance_freq_days: rebalanceFreqDays,
        lookback_days: lookbackDays,
        history_days: historyDays,
        transaction_cost_bps: totalCostBps,
        filing_lag_days: filingLagDays,
        ...(pitConstituents !== undefined ? { pit_constituents: pitConstituents } : {}),
        ...(parsedTickers.length > 0 ? { tickers: parsedTickers } : {}),
      };
      const response = await analyticsApi.runBacktest(payload);
      setResult(response);
    } catch (err) {
      setResult(null);
      setError(
        err instanceof Error && err.message
          ? err.message
          : 'Walk-forward backtest failed.'
      );
    } finally {
      setLoading(false);
    }
  }, [
    strategy,
    rebalanceFreqDays,
    lookbackDays,
    historyDays,
    totalCostBps,
    pitMaskEnabled,
    filingLagDays,
    tickersInput,
  ]);

  const equityData = useMemo(() => {
    if (!result || !Array.isArray(result.equity_curve)) return [];
    return result.equity_curve
      .filter((pt) => isFiniteNum(pt.strategy) && isFiniteNum(pt.benchmark))
      .map((pt) => ({
        date: pt.date,
        strategy: Number((pt.strategy * 100).toFixed(2)),
        benchmark: Number((pt.benchmark * 100).toFixed(2)),
      }));
  }, [result]);

  const drawdownData = useMemo(() => {
    if (!result || !Array.isArray(result.drawdowns)) return [];
    return result.drawdowns
      .filter((pt) => isFiniteNum(pt.strategy) && isFiniteNum(pt.benchmark))
      .map((pt) => ({
        date: pt.date,
        strategy: Number((pt.strategy * 100).toFixed(2)),
        benchmark: Number((pt.benchmark * 100).toFixed(2)),
      }));
  }, [result]);

  const verdictSummary = useMemo(() => {
    if (!result) return null;
    const hasCagrDiff = isFiniteNum(result.cagr) && isFiniteNum(result.benchmark_cagr);
    const hasSharpeDiff = isFiniteNum(result.sharpe_ratio) && isFiniteNum(result.benchmark_sharpe);
    if (!hasCagrDiff && !hasSharpeDiff) {
      return {
        outperformed: null as boolean | null,
        headline: `${result.strategy.toUpperCase()} completed ${result.simulated_days} simulated trading days across ${result.total_rebalances} rebalances at ${totalCostBps.toFixed(2)} bps one-way friction.`,
      };
    }
    const cagrDiffPct = hasCagrDiff ? (result.cagr! - result.benchmark_cagr!) * 100 : null;
    const outperformed = cagrDiffPct !== null ? cagrDiffPct >= 0 : (result.sharpe_ratio! >= result.benchmark_sharpe!);
    const parts: string[] = [];
    if (cagrDiffPct !== null) {
      parts.push(
        `${result.strategy.toUpperCase()} ${cagrDiffPct >= 0 ? 'beat' : 'trailed'} Equal-Weight by ${cagrDiffPct >= 0 ? '+' : ''}${cagrDiffPct.toFixed(2)}% CAGR`
      );
    }
    if (hasSharpeDiff) {
      parts.push(`Sharpe ${result.sharpe_ratio!.toFixed(2)} vs ${result.benchmark_sharpe!.toFixed(2)} benchmark`);
    }
    parts.push(`net of ${totalCostBps.toFixed(2)} bps one-way Indian transaction friction`);
    return { outperformed, headline: `${parts.join(' · ')}.` };
  }, [result, totalCostBps]);

  return (
    <div className="min-h-screen bg-slate-50 dark:bg-slate-950 text-slate-900 dark:text-slate-100 p-4 lg:p-6 space-y-6 rounded-xl">
      {/* Header */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 bg-white/95 dark:bg-slate-900/90 border border-slate-200 dark:border-slate-800 p-4 rounded-xl shadow-lg">
        <div className="flex items-center gap-3">
          <div className="p-2.5 bg-indigo-50 dark:bg-indigo-500/15 text-indigo-700 dark:text-indigo-400 rounded-lg border border-indigo-200 dark:border-indigo-500/30">
            <History className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-slate-900 dark:text-white flex flex-wrap items-center gap-2">
              <span>Walk-Forward Strategy Backtester</span>
              <span className="px-2 py-0.5 text-xs font-mono font-bold bg-indigo-50 dark:bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border border-indigo-200 dark:border-indigo-500/40 rounded">
                BTST
              </span>
            </h1>
            <p className="text-xs text-slate-600 dark:text-slate-400">
              Out-of-sample rolling rebalances with PIT survivorship-bias masking and Indian NSE statutory transaction friction
            </p>
          </div>
        </div>

        <button
          type="button"
          onClick={runBacktest}
          disabled={loading}
          data-testid="run-backtest-btn"
          className="inline-flex items-center justify-center gap-2 px-4 py-2 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-mono font-bold transition-colors disabled:opacity-50"
        >
          <Play className="w-3.5 h-3.5" />
          <span>{loading ? 'Running Backtest...' : 'Run Backtest'}</span>
        </button>
      </div>

      {/* Parameter Configuration Panel */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-4">
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 text-xs font-mono">
          <div>
            <label htmlFor="bt-strategy" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
              Strategy / Weighting
            </label>
            <select
              id="bt-strategy"
              value={strategy}
              onChange={(e) => setStrategy(e.target.value as BacktestStrategy)}
              className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500"
            >
              {STRATEGIES.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label htmlFor="bt-rebalance" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
              Rebalance Frequency
            </label>
            <select
              id="bt-rebalance"
              value={rebalanceFreqDays}
              onChange={(e) => setRebalanceFreqDays(Number(e.target.value) || 21)}
              className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500"
            >
              {REBALANCE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* Progressive disclosure: collapsed by default in Simple Mode, expanded in Pro Mode */}
        <details open={isProMode} className="group pt-2 border-t border-slate-200 dark:border-slate-800">
          <summary className="cursor-pointer select-none list-none flex flex-wrap items-center justify-between gap-2 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-indigo-700 dark:hover:text-indigo-300 transition-colors">
            <span className="inline-flex items-center gap-2">
              <SlidersHorizontal className="w-3.5 h-3.5 text-indigo-600 dark:text-indigo-400" />
              <span>Advanced Parameters &amp; Transaction Cost Assumptions</span>
              {!isProMode && (
                <span className="text-[11px] text-slate-500 dark:text-slate-400 font-normal">
                  (Using NSE statutory defaults · click to customize)
                </span>
              )}
            </span>
            <span className="text-xs font-mono text-slate-600 dark:text-slate-400 tabular-nums">
              Combined One-Way Friction:{' '}
              <span className="text-amber-700 dark:text-amber-300 font-bold">{totalCostBps.toFixed(3)} bps</span>
            </span>
          </summary>

          <div className="mt-4 space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4 text-xs font-mono">
              <div>
                <label htmlFor="bt-lookback" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
                  Lookback Window (Days)
                </label>
                <input
                  id="bt-lookback"
                  type="number"
                  min={20}
                  max={2520}
                  value={lookbackDays}
                  onChange={(e) => setLookbackDays(Math.max(20, Number(e.target.value) || 20))}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500 tabular-nums"
                />
              </div>

              <div>
                <label htmlFor="bt-history" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
                  History Window (Days)
                </label>
                <input
                  id="bt-history"
                  type="number"
                  min={30}
                  max={3650}
                  value={historyDays}
                  onChange={(e) => setHistoryDays(Math.max(30, Number(e.target.value) || 750))}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500 tabular-nums"
                />
              </div>

              <div>
                <label htmlFor="bt-tx-cost" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
                  Transaction Cost (One-Way bps)
                </label>
                <input
                  id="bt-tx-cost"
                  type="number"
                  min={0}
                  max={500}
                  step={0.125}
                  value={txCostBps}
                  onChange={(e) => setTxCostBps(Math.max(0, Number(e.target.value) || 0))}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500 tabular-nums"
                />
              </div>

              <div>
                <label htmlFor="bt-slippage" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
                  Slippage (One-Way bps)
                </label>
                <input
                  id="bt-slippage"
                  type="number"
                  min={0}
                  max={500}
                  step={0.5}
                  value={slippageBps}
                  onChange={(e) => setSlippageBps(Math.max(0, Number(e.target.value) || 0))}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500 tabular-nums"
                />
              </div>

              <div>
                <label htmlFor="bt-filing-lag" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
                  Filing Lag (Days)
                </label>
                <input
                  id="bt-filing-lag"
                  type="number"
                  min={0}
                  max={365}
                  value={filingLagDays}
                  onChange={(e) => setFilingLagDays(Math.max(0, Number(e.target.value) || 0))}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500 tabular-nums"
                />
              </div>

              <div>
                <label htmlFor="bt-tickers" className="block text-[11px] uppercase text-slate-600 dark:text-slate-400 mb-1">
                  Custom Tickers (Optional)
                </label>
                <input
                  id="bt-tickers"
                  type="text"
                  value={tickersInput}
                  onChange={(e) => setTickersInput(e.target.value)}
                  placeholder="Leave blank for active book"
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-indigo-500"
                />
              </div>
            </div>

            {/* PIT Universe Masking Toggle */}
            <div className="flex flex-wrap items-center justify-between gap-4 pt-2 border-t border-slate-200 dark:border-slate-800">
              <label
                htmlFor="bt-pit-toggle"
                className="inline-flex items-center gap-2.5 cursor-pointer select-none text-xs"
              >
                <input
                  id="bt-pit-toggle"
                  type="checkbox"
                  checked={pitMaskEnabled}
                  onChange={(e) => setPitMaskEnabled(e.target.checked)}
                  className="w-4 h-4 rounded border-slate-400 dark:border-slate-600 bg-slate-50 dark:bg-slate-950 text-indigo-600 focus:ring-indigo-500"
                />
                <span className="font-semibold text-slate-800 dark:text-slate-200">
                  Enable Point-in-Time (PIT) Universe Masking
                </span>
                <span className="text-slate-600 dark:text-slate-400">
                  (prevents look-ahead / survivorship bias across constituent entry dates)
                </span>
              </label>
            </div>
          </div>
        </details>
      </section>

      {/* Error Banner */}
      {error && (
        <div
          data-testid="backtest-error"
          className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-4 rounded-xl flex items-center gap-2 text-xs"
        >
          <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {/* Results */}
      {result && (
        <div className="space-y-6">
          {/* Decision Clarity Verdict & Action Strip */}
          {verdictSummary && (
            <div
              className={`p-4 rounded-xl border flex flex-col sm:flex-row sm:items-center justify-between gap-3 text-xs ${
                verdictSummary.outperformed === true
                  ? 'bg-emerald-50 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-800 text-emerald-900 dark:text-emerald-200'
                  : verdictSummary.outperformed === false
                  ? 'bg-amber-50 dark:bg-amber-950/30 border-amber-200 dark:border-amber-800 text-amber-900 dark:text-amber-200'
                  : 'bg-indigo-50 dark:bg-indigo-950/30 border-indigo-200 dark:border-indigo-800 text-indigo-900 dark:text-indigo-200'
              }`}
            >
              <div className="space-y-0.5">
                <div className="font-semibold">Backtest Verdict &amp; Next Step</div>
                <p className="tabular-nums">{verdictSummary.headline}</p>
              </div>
              <div className="flex flex-wrap items-center gap-2 shrink-0">
                <Link
                  href="/dashboard/optimize"
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white font-semibold transition-colors"
                >
                  <span>Apply Strategy in Optimizer</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </Link>
                <Link
                  href="/dashboard/action-center"
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
                >
                  <span>Open Action Center</span>
                </Link>
              </div>
            </div>
          )}

          {/* PIT Integrity / Survivorship Banner */}
          {result.pit_integrity && (
            <div
              data-testid="pit-integrity-banner"
              className={`p-3.5 rounded-xl border text-xs flex flex-wrap items-center justify-between gap-2 ${
                result.pit_integrity.pit_filtered
                  ? 'bg-emerald-50 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-800 text-emerald-800 dark:text-emerald-200'
                  : 'bg-amber-50 dark:bg-amber-950/30 border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-200'
              }`}
            >
              <div className="flex items-center gap-2">
                {result.pit_integrity.pit_filtered ? (
                  <ShieldCheck className="w-4 h-4 text-emerald-600 dark:text-emerald-400 shrink-0" />
                ) : (
                  <AlertTriangle className="w-4 h-4 text-amber-600 dark:text-amber-400 shrink-0" />
                )}
                <span>
                  {result.pit_integrity.survivorship_warning
                    ? result.pit_integrity.survivorship_warning
                    : `PIT universe masking active · ${result.pit_integrity.excluded_pre_entry_bars} pre-entry bars masked · ${result.pit_integrity.filing_lag_days}d filing lag`}
                </span>
              </div>
              <span className="font-mono text-[11px] opacity-80 tabular-nums">
                Simulated {result.simulated_days}d / Input {result.input_days}d · {result.total_rebalances} rebalances
              </span>
            </div>
          )}

          {/* KPI Cards: CAGR, Sharpe, Sortino, MaxDD, Calmar, Turnover */}
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">CAGR</div>
              <div data-testid="kpi-cagr" className="text-base font-bold font-mono tabular-nums text-emerald-700 dark:text-emerald-400 mt-1">
                {formatPct(result.cagr)}
              </div>
              <div className="text-[10px] font-mono tabular-nums text-slate-500 mt-0.5">
                Bench: {formatPct(result.benchmark_cagr)}
              </div>
            </div>

            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">Sharpe Ratio</div>
              <div data-testid="kpi-sharpe" className="text-base font-bold font-mono tabular-nums text-slate-900 dark:text-white mt-1">
                {formatRatio(result.sharpe_ratio)}
              </div>
              <div className="text-[10px] font-mono tabular-nums text-slate-500 mt-0.5">
                Bench: {formatRatio(result.benchmark_sharpe)}
              </div>
            </div>

            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">Sortino Ratio</div>
              <div data-testid="kpi-sortino" className="text-base font-bold font-mono tabular-nums text-cyan-700 dark:text-cyan-300 mt-1">
                {formatRatio(result.sortino_ratio)}
              </div>
              <div className="text-[10px] font-mono tabular-nums text-slate-500 mt-0.5">
                Vol: {formatPct(result.annualized_volatility)}
              </div>
            </div>

            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">Max Drawdown</div>
              <div data-testid="kpi-maxdd" className="text-base font-bold font-mono tabular-nums text-rose-700 dark:text-rose-400 mt-1">
                {formatPct(result.max_drawdown)}
              </div>
              <div className="text-[10px] font-mono tabular-nums text-slate-500 mt-0.5">
                Bench: {formatPct(result.benchmark_max_drawdown)}
              </div>
            </div>

            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">Calmar Ratio</div>
              <div data-testid="kpi-calmar" className="text-base font-bold font-mono tabular-nums text-amber-700 dark:text-amber-300 mt-1">
                {formatRatio(result.calmar_ratio)}
              </div>
              <div className="text-[10px] font-mono text-slate-500 mt-0.5">
                {result.annualized ? 'Annualized' : 'Unannualized'}
              </div>
            </div>

            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">Total Turnover</div>
              <div data-testid="kpi-turnover" className="text-base font-bold font-mono tabular-nums text-indigo-700 dark:text-indigo-300 mt-1">
                {formatTurnover(result.total_turnover)}
              </div>
              <div className="text-[10px] font-mono tabular-nums text-slate-500 mt-0.5">
                {result.total_rebalances} rebalances
              </div>
            </div>
          </div>

          {/* Equity Curve Chart */}
          <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-bold uppercase tracking-wider text-slate-900 dark:text-white flex items-center gap-2">
                <TrendingUp className="w-4 h-4 text-emerald-600 dark:text-emerald-400" />
                <span>Cumulative Equity Curve (Base = 100)</span>
              </h2>
              <span className="text-xs font-mono text-slate-600 dark:text-slate-400">
                Strategy ({result.strategy.toUpperCase()}) vs Equal-Weight Benchmark
              </span>
            </div>

            {equityData.length > 0 ? (
              <div data-testid="backtest-equity-chart" className="h-64 w-full bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={equityData} margin={{ top: 8, right: 16, left: 8, bottom: 0 }}>
                    <defs>
                      <linearGradient id="btStrategyGrad" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="5%" stopColor="#10b981" stopOpacity={0.3} />
                        <stop offset="95%" stopColor="#10b981" stopOpacity={0.02} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} className="text-slate-400 dark:text-slate-700" />
                    <XAxis dataKey="date" stroke="#64748b" tick={{ fontSize: 11 }} />
                    <YAxis stroke="#64748b" tick={{ fontSize: 11 }} />
                    <ReferenceLine y={100} stroke="#64748b" strokeDasharray="4 4" />
                    <Tooltip content={<BacktestChartTooltip />} />
                    <Area
                      type="monotone"
                      dataKey="strategy"
                      name="Strategy"
                      stroke="#10b981"
                      strokeWidth={2}
                      fill="url(#btStrategyGrad)"
                      isAnimationActive={false}
                    />
                    <Area
                      type="monotone"
                      dataKey="benchmark"
                      name="Benchmark"
                      stroke="#94a3b8"
                      strokeWidth={1.5}
                      fill="none"
                      isAnimationActive={false}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            ) : (
              <div className="text-xs font-mono text-slate-600 dark:text-slate-400 p-4 bg-slate-50 dark:bg-slate-950/60 rounded-lg border border-slate-200 dark:border-slate-800">
                No equity curve points returned.
              </div>
            )}
          </section>

          {/* Drawdown Chart */}
          <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-bold uppercase tracking-wider text-slate-900 dark:text-white flex items-center gap-2">
                <TrendingDown className="w-4 h-4 text-rose-600 dark:text-rose-400" />
                <span>Underwater Drawdown Curve (%)</span>
              </h2>
              <span className="text-xs font-mono text-slate-600 dark:text-slate-400">
                Peak-to-trough drawdown
              </span>
            </div>

            {drawdownData.length > 0 ? (
              <div data-testid="backtest-drawdown-chart" className="h-56 w-full bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={drawdownData} margin={{ top: 8, right: 16, left: 8, bottom: 0 }}>
                    <defs>
                      <linearGradient id="btDdGrad" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="5%" stopColor="#f43f5e" stopOpacity={0.35} />
                        <stop offset="95%" stopColor="#f43f5e" stopOpacity={0.02} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} className="text-slate-400 dark:text-slate-700" />
                    <XAxis dataKey="date" stroke="#64748b" tick={{ fontSize: 11 }} />
                    <YAxis
                      stroke="#64748b"
                      tick={{ fontSize: 11 }}
                      tickFormatter={(v: number) => `${v}%`}
                    />
                    <ReferenceLine y={0} stroke="#64748b" strokeDasharray="4 4" />
                    <Tooltip content={<BacktestChartTooltip suffix="%" />} />
                    <Area
                      type="monotone"
                      dataKey="strategy"
                      name="Strategy DD %"
                      stroke="#f43f5e"
                      strokeWidth={2}
                      fill="url(#btDdGrad)"
                      isAnimationActive={false}
                    />
                    <Area
                      type="monotone"
                      dataKey="benchmark"
                      name="Benchmark DD %"
                      stroke="#94a3b8"
                      strokeWidth={1.5}
                      fill="none"
                      isAnimationActive={false}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            ) : (
              <div className="text-xs font-mono text-slate-600 dark:text-slate-400 p-4 bg-slate-50 dark:bg-slate-950/60 rounded-lg border border-slate-200 dark:border-slate-800">
                No drawdown points returned.
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
