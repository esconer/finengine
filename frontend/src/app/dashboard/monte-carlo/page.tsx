/**
 * Monte Carlo Goals Page
 * Probability of reaching a target value from your portfolio's own return history
 */

'use client';

import React, { useState } from 'react';
import {
  ResponsiveContainer,
  ComposedChart,
  Area,
  Line,
  XAxis,
  YAxis,
  Tooltip,
  ReferenceLine,
  CartesianGrid,
} from 'recharts';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricHelp } from '@/components/ui/MetricHelp';
import {
  SectionProvenance,
  sectionCoverage,
} from '@/components/provenance/SectionProvenance';
import {
  analyticsApi,
  runGoalPlanner,
  type GoalPlannerResponse,
} from '@/lib/api';
import {
  Target,
  AlertTriangle,
  RefreshCw,
  Play,
  Percent,
  Activity,
  Info,
  TrendingUp,
  IndianRupee,
  Calculator,
} from 'lucide-react';

interface MonteCarloResult {
  as_of_semantics?: string | null;
  method: string;
  initial_value: number;
  target_value: number;
  horizon_years: number;
  num_paths: number;
  prob_success: number;
  terminal_percentiles: { p5: number; p25: number; p50: number; p75: number; p95: number };
  fan: { year: number; p5: number; p25: number; p50: number; p75: number; p95: number }[];
  expected_shortfall_vs_target: number;
  historical_mu_annual: number;
  historical_sigma_annual: number;
  student_t_df: number | null;
  disclaimer: string;
  /**
   * The newest delivered observation behind the fitted `mu`/`sigma`. The
   * simulation is conditioned on this return history, so it is the date the
   * whole fan chart rests on.
   */
  latest_observation_date?: string | null;
  warnings?: string[] | null;
  universe_coverage?: {
    missing_tickers?: string[] | null;
  } | null;
}

const METHODS = [
  { id: 'gbm', name: 'GBM', blurb: 'Lognormal, smooth and fast' },
  { id: 'student_t', name: 'Student-t', blurb: 'Fat tails fitted to history' },
  { id: 'bootstrap', name: 'Bootstrap', blurb: 'Resamples actual history' },
] as const;

function FanChart({ fan, target }: { fan: MonteCarloResult['fan']; target: number }) {
  if (fan.length === 0) return null;

  return (
    <div className="w-full h-56" role="img" aria-label="Outcome fan chart">
      <ResponsiveContainer width="100%" height="100%">
        <ComposedChart data={fan} margin={{ top: 10, right: 16, left: 8, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" strokeOpacity={0.2} />
          <XAxis dataKey="year" tickFormatter={(v) => `Y${v}`} tick={{ fontSize: 11 }} />
          <YAxis tick={{ fontSize: 11 }} width={64} />
          <Tooltip />
          <ReferenceLine
            y={target}
            stroke="#f59e0b"
            strokeWidth={1.5}
            strokeDasharray="6 4"
            label={{ value: 'Target', position: 'insideTopRight', fill: '#d97706', fontSize: 11 }}
          />
          <Area
            type="monotone"
            dataKey="p95"
            stroke="none"
            fill="rgba(16,185,129,0.14)"
            isAnimationActive={false}
          />
          <Area
            type="monotone"
            dataKey="p75"
            stroke="none"
            fill="rgba(16,185,129,0.22)"
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="p50"
            stroke="#059669"
            strokeWidth={2.5}
            dot={false}
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="p5"
            stroke="#10b981"
            strokeWidth={1}
            strokeDasharray="4 4"
            dot={false}
            isAnimationActive={false}
          />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}

function GoalPlannerFanChart({
  points,
  targetToday,
}: {
  points: GoalPlannerResponse['yearly_fan_chart'];
  targetToday: number;
}) {
  if (points.length === 0) return null;

  return (
    <div className="w-full h-52" role="img" aria-label="Real post-tax SIP trajectory fan chart">
      <ResponsiveContainer width="100%" height="100%">
        <ComposedChart data={points} margin={{ top: 10, right: 16, left: 8, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" strokeOpacity={0.2} />
          <XAxis dataKey="year" tickFormatter={(v) => `Y${v}`} tick={{ fontSize: 11 }} />
          <YAxis tick={{ fontSize: 11 }} width={64} />
          <Tooltip />
          <ReferenceLine
            y={targetToday}
            stroke="#f59e0b"
            strokeWidth={1.5}
            strokeDasharray="6 4"
            label={{ value: "Goal (Today's ₹)", position: 'insideTopRight', fill: '#d97706', fontSize: 11 }}
          />
          <Area
            type="monotone"
            dataKey="real_p90"
            stroke="none"
            fill="rgba(37,99,235,0.16)"
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="invested_inr"
            stroke="#94a3b8"
            strokeWidth={1.5}
            strokeDasharray="4 3"
            dot={false}
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="real_p50"
            stroke="#2563eb"
            strokeWidth={2.5}
            dot={false}
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="real_p10"
            stroke="#60a5fa"
            strokeWidth={1}
            strokeDasharray="3 3"
            dot={false}
            isAnimationActive={false}
          />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}

export default function MonteCarloPage() {
  const [targetInput, setTargetInput] = useState('200000');
  const [horizon, setHorizon] = useState(5);
  const [method, setMethod] = useState<'gbm' | 'student_t' | 'bootstrap'>('student_t');
  const [result, setResult] = useState<MonteCarloResult | null>(null);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Wave 7: Real Post-Tax SIP & Goal Planner state
  const [activeTab, setActiveTab] = useState<'portfolio' | 'goal_planner'>('portfolio');
  const [initialCorpus, setInitialCorpus] = useState('500000');
  const [monthlySip, setMonthlySip] = useState('25000');
  const [annualStepUp, setAnnualStepUp] = useState('10');
  const [goalHorizon, setGoalHorizon] = useState('15');
  const [targetGoalToday, setTargetGoalToday] = useState('10000000');
  const [expectedReturn, setExpectedReturn] = useState('12');
  const [annualVolatility, setAnnualVolatility] = useState('16');
  const [cpiOverride, setCpiOverride] = useState('');
  const [applyLtcgTax, setApplyLtcgTax] = useState(true);
  const [goalResult, setGoalResult] = useState<GoalPlannerResponse | null>(null);
  const [goalRunning, setGoalRunning] = useState(false);
  const [goalError, setGoalError] = useState<string | null>(null);

  const executeGoalPlanner = async (overrideMonthlySip?: number) => {
    setGoalRunning(true);
    setGoalError(null);
    try {
      const cpiTrimmed = cpiOverride.trim();
      const parsedCpi = cpiTrimmed === '' ? null : Number(cpiTrimmed);
      const sipValue = typeof overrideMonthlySip === 'number' && Number.isFinite(overrideMonthlySip)
        ? overrideMonthlySip
        : Number(monthlySip);
      const data = await runGoalPlanner({
        initial_corpus_inr: Number(initialCorpus),
        monthly_sip_inr: sipValue,
        annual_step_up_pct: Number(annualStepUp),
        horizon_years: Number(goalHorizon),
        target_goal_today_inr: Number(targetGoalToday),
        expected_annual_return_pct: Number(expectedReturn),
        annual_volatility_pct: Number(annualVolatility),
        inflation_pct: parsedCpi !== null && Number.isFinite(parsedCpi) ? parsedCpi : null,
        apply_indian_ltcg_tax: applyLtcgTax,
      });
      setGoalResult(data);
    } catch (err) {
      setGoalResult(null);
      setGoalError(err instanceof Error ? err.message : 'Goal planner simulation failed');
    } finally {
      setGoalRunning(false);
    }
  };

  const handleRunGoalPlanner = async (e: React.FormEvent) => {
    e.preventDefault();
    await executeGoalPlanner();
  };

  const handleApplyRequiredSip = async (requiredSip: number) => {
    const rounded = Math.ceil(requiredSip);
    setMonthlySip(String(rounded));
    await executeGoalPlanner(rounded);
  };

  const runSimulation = async () => {
    setRunning(true);
    setError(null);
    try {
      const data = await analyticsApi.runMonteCarlo({
        target_value: Number(targetInput),
        horizon_years: horizon,
        method,
        num_paths: 2000,
      });
      setResult(data);
    } catch (err) {
      setResult(null);
      setError(err instanceof Error ? err.message : 'Simulation failed');
    } finally {
      setRunning(false);
    }
  };

  const fmtMoney = (v: number) =>
    v >= 10_000_000
      ? `₹${(v / 10_000_000).toFixed(2)}Cr`
      : v >= 100_000
        ? `₹${(v / 100_000).toFixed(2)}L`
        : `₹${Math.round(v).toLocaleString('en-IN')}`;

  const pct = result ? Math.round(result.prob_success * 100) : null;

  return (
    <div className="space-y-6">
      {/* Hero Section */}
      <div className="bg-gradient-to-r from-lime-600 to-emerald-600 rounded-lg p-6 text-white">
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-3xl font-bold mb-2">Goal Probability</h1>
            <p className="text-lime-100">
              Can your portfolio hit a target? Simulated from its own return history
            </p>
          </div>
          <Target className="hidden md:block w-16 h-16 text-lime-200" />
        </div>
      </div>

      {/* Tab Switcher */}
      <div
        role="tablist"
        aria-label="Monte Carlo & Goal Planning Modes"
        className="inline-flex rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 p-1 gap-1"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'portfolio'}
          onClick={() => setActiveTab('portfolio')}
          className={`px-4 py-1.5 text-xs font-semibold rounded-md transition-colors ${
            activeTab === 'portfolio'
              ? 'bg-emerald-600 text-white'
              : 'text-gray-700 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700'
          }`}
        >
          Portfolio Goal Probability
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'goal_planner'}
          data-testid="goal-planner-tab"
          onClick={() => setActiveTab('goal_planner')}
          className={`inline-flex items-center gap-1.5 px-4 py-1.5 text-xs font-semibold rounded-md transition-colors ${
            activeTab === 'goal_planner'
              ? 'bg-emerald-600 text-white'
              : 'text-gray-700 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700'
          }`}
        >
          <Calculator className="w-3.5 h-3.5" />
          <span>Real Post-Tax SIP &amp; Goal Planner</span>
        </button>
      </div>

      {activeTab === 'goal_planner' ? (
        <section
          data-testid="goal-planner-panel"
          aria-label="Real Post-Tax SIP & Goal Planner"
          className="space-y-6"
        >
          <form
            onSubmit={handleRunGoalPlanner}
            className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-6 border border-gray-200 dark:border-gray-700 space-y-5"
          >
            <div className="flex items-center gap-2">
              <h2 className="text-lg font-semibold text-gray-900 dark:text-white">
                Real Post-Tax SIP &amp; Goal Planner
              </h2>
              <MetricHelp metric="real_post_tax_sip" />
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
              <div>
                <label htmlFor="gp-initial-corpus" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Initial Corpus (₹)
                </label>
                <input
                  id="gp-initial-corpus"
                  type="number"
                  min="0"
                  value={initialCorpus}
                  onChange={(e) => setInitialCorpus(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-monthly-sip" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Monthly SIP (₹)
                </label>
                <input
                  id="gp-monthly-sip"
                  type="number"
                  min="0"
                  value={monthlySip}
                  onChange={(e) => setMonthlySip(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-step-up" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Annual Step-Up (%)
                </label>
                <input
                  id="gp-step-up"
                  type="number"
                  step="0.5"
                  min="0"
                  max="50"
                  value={annualStepUp}
                  onChange={(e) => setAnnualStepUp(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-horizon" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Horizon (Years)
                </label>
                <input
                  id="gp-horizon"
                  type="number"
                  min="1"
                  max="50"
                  value={goalHorizon}
                  onChange={(e) => setGoalHorizon(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-target-today" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Target Goal (Today&apos;s ₹)
                </label>
                <input
                  id="gp-target-today"
                  type="number"
                  min="1"
                  value={targetGoalToday}
                  onChange={(e) => setTargetGoalToday(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-expected-return" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Expected Annual Return (%)
                </label>
                <input
                  id="gp-expected-return"
                  type="number"
                  step="0.5"
                  value={expectedReturn}
                  onChange={(e) => setExpectedReturn(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-volatility" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  Annual Volatility (%)
                </label>
                <input
                  id="gp-volatility"
                  type="number"
                  step="0.5"
                  min="0"
                  value={annualVolatility}
                  onChange={(e) => setAnnualVolatility(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>

              <div>
                <label htmlFor="gp-cpi-override" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                  CPI Inflation Override (%) — optional
                </label>
                <input
                  id="gp-cpi-override"
                  type="number"
                  step="0.1"
                  min="0"
                  max="25"
                  placeholder="Blank = live MoSPI CPI"
                  value={cpiOverride}
                  onChange={(e) => setCpiOverride(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white font-mono"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-4 pt-2">
              <label className="inline-flex items-center gap-2 text-sm text-gray-700 dark:text-gray-300 cursor-pointer">
                <input
                  id="gp-ltcg-toggle"
                  type="checkbox"
                  checked={applyLtcgTax}
                  onChange={(e) => setApplyLtcgTax(e.target.checked)}
                  className="rounded border-gray-300 text-emerald-600 focus:ring-emerald-500"
                />
                <span>Apply Indian LTCG Tax (12.5% above ₹1.25L exemption)</span>
              </label>

              <button
                type="submit"
                disabled={goalRunning}
                data-testid="run-goal-planner-btn"
                className="inline-flex items-center px-5 py-2.5 bg-emerald-600 hover:bg-emerald-700 disabled:bg-gray-400 text-white text-sm font-medium rounded-lg transition-colors"
              >
                <RefreshCw className={`w-4 h-4 mr-2 ${goalRunning ? 'animate-spin' : ''}`} />
                {goalRunning ? 'Simulating SIP Paths…' : 'Run Goal Planner'}
              </button>
            </div>
          </form>

          {goalError && (
            <div
              data-testid="goal-planner-error"
              className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg p-4 text-sm text-red-700 dark:text-red-300 flex flex-wrap items-center justify-between gap-2"
            >
              <div className="flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                <span>{goalError}</span>
              </div>
              <button
                type="button"
                onClick={() => void executeGoalPlanner()}
                disabled={goalRunning}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors disabled:opacity-60"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                Retry
              </button>
            </div>
          )}

          {goalResult && (
            <div data-testid="goal-planner-results" className="space-y-6">
              {goalResult.warnings.length > 0 && (
                <div className="bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 rounded-lg p-3.5 text-xs text-amber-800 dark:text-amber-300 space-y-1">
                  <div className="font-semibold">Planner Notes</div>
                  <ul className="list-disc pl-5 space-y-0.5">
                    {goalResult.warnings.map((w, idx) => (
                      <li key={idx}>{w}</li>
                    ))}
                  </ul>
                </div>
              )}

              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
                <MetricCard
                  title="Probability of Success"
                  value={`${goalResult.probability_of_success_pct.toFixed(1)}%`}
                  icon={Percent}
                />
                <MetricCard
                  title="Inflation-Adjusted Target"
                  value={fmtMoney(goalResult.inflation_adjusted_target_inr)}
                  icon={Target}
                />
                <div className="flex flex-col gap-2">
                  <MetricCard
                    title="Required Monthly SIP (80%)"
                    value={fmtMoney(goalResult.required_monthly_sip_for_80pct_inr)}
                    icon={IndianRupee}
                  />
                  {typeof goalResult.required_monthly_sip_for_80pct_inr === 'number' &&
                    Number.isFinite(goalResult.required_monthly_sip_for_80pct_inr) &&
                    goalResult.required_monthly_sip_for_80pct_inr > 0 && (
                      <button
                        type="button"
                        onClick={() => void handleApplyRequiredSip(goalResult.required_monthly_sip_for_80pct_inr)}
                        disabled={goalRunning}
                        className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white transition-colors disabled:opacity-60"
                      >
                        <RefreshCw className={`w-3.5 h-3.5 ${goalRunning ? 'animate-spin' : ''}`} />
                        Apply Required SIP &amp; Re-run
                      </button>
                    )}
                </div>
                <MetricCard
                  title="Median Real Post-Tax Corpus"
                  value={fmtMoney(goalResult.real_post_tax_percentiles.p50)}
                  icon={TrendingUp}
                />
              </div>

              <div className="text-xs text-gray-500 dark:text-gray-400 flex flex-wrap gap-x-4 gap-y-1">
                <span>
                  CPI Inflation: <strong className="font-mono tabular-nums text-gray-800 dark:text-gray-200">{goalResult.inflation_pct.toFixed(2)}%</strong> ({goalResult.inflation_source})
                </span>
                <span>
                  Total Invested: <strong className="font-mono tabular-nums text-gray-800 dark:text-gray-200">{fmtMoney(goalResult.total_invested_inr)}</strong>
                </span>
                <span>
                  Est. Median LTCG Tax: <strong className="font-mono tabular-nums text-gray-800 dark:text-gray-200">{fmtMoney(goalResult.estimated_median_ltcg_tax_inr)}</strong>
                </span>
              </div>

              {/* Real vs Nominal Post-Tax Percentiles */}
              <div className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-5 border border-gray-200 dark:border-gray-700 space-y-3">
                <h3 className="text-sm font-semibold text-gray-900 dark:text-white">
                  Real vs. Nominal Post-Tax Percentiles ({goalResult.horizon_years}Y)
                </h3>
                <div className="overflow-x-auto">
                  <table className="w-full text-xs text-left font-mono tabular-nums">
                    <thead className="bg-gray-50 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                      <tr>
                        <th className="py-2 px-3 font-sans">Basis</th>
                        <th className="py-2 px-3 text-right">P10 (Bear)</th>
                        <th className="py-2 px-3 text-right">P25</th>
                        <th className="py-2 px-3 text-right">P50 (Median)</th>
                        <th className="py-2 px-3 text-right">P75</th>
                        <th className="py-2 px-3 text-right">P90 (Bull)</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                      <tr>
                        <td className="py-2 px-3 font-sans font-semibold text-blue-700 dark:text-blue-400">
                          Real Post-Tax (Today&apos;s ₹)
                        </td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.real_post_tax_percentiles.p10)}</td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.real_post_tax_percentiles.p25)}</td>
                        <td className="py-2 px-3 text-right font-semibold">{fmtMoney(goalResult.real_post_tax_percentiles.p50)}</td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.real_post_tax_percentiles.p75)}</td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.real_post_tax_percentiles.p90)}</td>
                      </tr>
                      <tr>
                        <td className="py-2 px-3 font-sans font-medium text-gray-700 dark:text-gray-300">
                          Nominal Post-Tax (Future ₹)
                        </td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.nominal_post_tax_percentiles.p10)}</td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.nominal_post_tax_percentiles.p25)}</td>
                        <td className="py-2 px-3 text-right font-semibold">{fmtMoney(goalResult.nominal_post_tax_percentiles.p50)}</td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.nominal_post_tax_percentiles.p75)}</td>
                        <td className="py-2 px-3 text-right">{fmtMoney(goalResult.nominal_post_tax_percentiles.p90)}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>

              {/* Yearly Trajectory Fan Chart + Table */}
              {goalResult.yearly_fan_chart.length > 0 && (
                <div className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-5 border border-gray-200 dark:border-gray-700 space-y-4">
                  <h3 className="text-sm font-semibold text-gray-900 dark:text-white">
                    Yearly Trajectory (Real Purchasing Power vs. Invested)
                  </h3>
                  <GoalPlannerFanChart
                    points={goalResult.yearly_fan_chart}
                    targetToday={goalResult.target_goal_today_inr}
                  />
                  <div className="overflow-x-auto max-h-64">
                    <table className="w-full text-xs text-left font-mono tabular-nums">
                      <thead className="bg-gray-50 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700 sticky top-0">
                        <tr>
                          <th className="py-2 px-3 font-sans">Year</th>
                          <th className="py-2 px-3 text-right">Invested</th>
                          <th className="py-2 px-3 text-right">Real P10</th>
                          <th className="py-2 px-3 text-right">Real P50</th>
                          <th className="py-2 px-3 text-right">Real P90</th>
                          <th className="py-2 px-3 text-right">Nominal P50</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                        {goalResult.yearly_fan_chart.map((pt) => (
                          <tr key={pt.year}>
                            <td className="py-1.5 px-3 font-sans font-medium">Year {pt.year}</td>
                            <td className="py-1.5 px-3 text-right">{fmtMoney(pt.invested_inr)}</td>
                            <td className="py-1.5 px-3 text-right">{fmtMoney(pt.real_p10)}</td>
                            <td className="py-1.5 px-3 text-right font-semibold text-blue-600 dark:text-blue-400">{fmtMoney(pt.real_p50)}</td>
                            <td className="py-1.5 px-3 text-right">{fmtMoney(pt.real_p90)}</td>
                            <td className="py-1.5 px-3 text-right">{fmtMoney(pt.nominal_p50)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          )}
        </section>
      ) : (
        <>
      {/* Provenance: the return history the simulation was fitted to, and which
          holdings were excluded from it. */}
      <SectionProvenance
        section="Goal probability"
        asOf={result?.latest_observation_date ?? null}
        asOfSemantics={result?.as_of_semantics ?? null}
        coverage={sectionCoverage(result?.universe_coverage)}
        warnings={result?.warnings ?? null}
      />

      {/* Inputs */}
      <div className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-6 border border-gray-200 dark:border-gray-700">
        <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-4">
          Set your goal
        </h3>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-5 mb-5">
          <div>
            <label htmlFor="mc-target" className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Target value (₹)
            </label>
            <input
              id="mc-target"
              type="number"
              min="1"
              value={targetInput}
              onChange={(e) => setTargetInput(e.target.value)}
              disabled={running}
              className="w-full rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-gray-900 dark:text-white tabular-nums focus:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500"
            />
          </div>
          <div>
            <label htmlFor="mc-horizon" className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Horizon: {horizon} year{horizon > 1 ? 's' : ''}
            </label>
            <input
              id="mc-horizon"
              type="range"
              min="1"
              max="30"
              value={horizon}
              onChange={(e) => setHorizon(Number(e.target.value))}
              disabled={running}
              className="w-full accent-emerald-600"
            />
          </div>
          <div>
            <span className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Engine
            </span>
            <div className="flex rounded-lg border border-gray-300 dark:border-gray-600 overflow-hidden">
              {METHODS.map((m) => (
                <button
                  key={m.id}
                  onClick={() => setMethod(m.id)}
                  disabled={running}
                  title={m.blurb}
                  className={`flex-1 px-2 py-2 text-sm font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500 ${
                    method === m.id
                      ? 'bg-emerald-600 text-white'
                      : 'bg-white dark:bg-gray-900 text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800'
                  }`}
                >
                  {m.name}
                </button>
              ))}
            </div>
          </div>
        </div>
        <button
          onClick={runSimulation}
          disabled={running || !targetInput || Number(targetInput) <= 0}
          className="inline-flex items-center px-5 py-2.5 bg-emerald-600 hover:bg-emerald-700 disabled:bg-gray-400 dark:disabled:bg-gray-600 text-white font-medium rounded-lg transition-colors"
        >
          <RefreshCw className={`w-4 h-4 mr-2 ${running ? 'animate-spin' : ''}`} />
          {running ? 'Simulating 2,000 paths…' : 'Run simulation'}
        </button>
        <p className="text-xs text-gray-500 dark:text-gray-400 mt-3">
          Starting value defaults to your current portfolio market value. Returns calibrated on
          up to two years of cached closes (limited by cache depth; min 60 daily observations).
        </p>
      </div>

      {/* Error State */}
      {error && (
        <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg p-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center">
              <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 mr-2" />
              <h3 className="text-red-800 dark:text-red-300 font-medium">Simulation failed</h3>
            </div>
            <p className="text-red-700 dark:text-red-400 text-sm mt-1">{error}</p>
          </div>
          <button
            type="button"
            onClick={runSimulation}
            disabled={running}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors disabled:opacity-60"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            Retry
          </button>
        </div>
      )}

      {/* Empty State */}
      {!result && !running && !error && (
        <div className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-10 border border-gray-200 dark:border-gray-700 text-center">
          <Play className="w-10 h-10 text-emerald-400 mx-auto mb-4" />
          <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-2">
            No simulation yet
          </h3>
          <p className="text-sm text-gray-500 dark:text-gray-400 max-w-md mx-auto">
            Pick a target and horizon, then run the simulation to see your probability of
            success and the full range of outcomes.
          </p>
        </div>
      )}

      {/* Results — kept visible (dimmed) while a re-run is in flight */}
      {result && (
        <div className={`space-y-6 ${running ? 'opacity-50 pointer-events-none' : ''}`}>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
            <MetricCard
              title="Probability of Success"
              value={`${pct}%`}
              icon={Percent}
            />
            <MetricCard
              title="Median Outcome"
              value={fmtMoney(result.terminal_percentiles.p50)}
              icon={Activity}
            />
            <MetricCard
              title="Bad Year (5th pct)"
              value={fmtMoney(result.terminal_percentiles.p5)}
              icon={AlertTriangle}
            />
            <MetricCard
              title="Good Year (95th pct)"
              value={fmtMoney(result.terminal_percentiles.p95)}
              icon={TrendingUp}
            />
          </div>

          <div className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-6 border border-gray-200 dark:border-gray-700">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-4">
              <h3 className="text-lg font-semibold text-gray-900 dark:text-white">
                Range of Outcomes
              </h3>
              <span className="text-xs text-gray-500 dark:text-gray-400">
                {result.num_paths.toLocaleString('en-IN')} paths · {result.method} engine
                {result.student_t_df !== null && ` · tail df ${result.student_t_df}`}
                {' · '}hist. μ {(result.historical_mu_annual * 100).toFixed(1)}% · σ{' '}
                {(result.historical_sigma_annual * 100).toFixed(1)}%
              </span>
            </div>
            <FanChart fan={result.fan} target={result.target_value} />
            <div className="flex justify-between text-xs text-gray-500 dark:text-gray-400 mt-2 tabular-nums">
              <span>Today · {fmtMoney(result.initial_value)}</span>
              <span>{result.horizon_years}y · target {fmtMoney(result.target_value)}</span>
            </div>
          </div>

          {pct !== null && pct < 50 && (
            <div className="bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 rounded-lg p-4">
              <p className="text-sm text-amber-800 dark:text-amber-300">
                Below coin-flip odds. Median outcome lands at{' '}
                <span className="font-semibold tabular-nums">
                  {fmtMoney(result.terminal_percentiles.p50)}
                </span>{' '}
                vs your {fmtMoney(result.target_value)} target — a longer horizon, higher
                contributions, or a different mix changes this math.
              </p>
            </div>
          )}

          <div className="flex items-start space-x-3 bg-blue-50 dark:bg-blue-900/20 border border-blue-200 dark:border-blue-800 rounded-lg p-4">
            <Info className="w-5 h-5 text-blue-600 dark:text-blue-400 mt-0.5 flex-shrink-0" />
            <p className="text-sm text-blue-800 dark:text-blue-300">{result.disclaimer}</p>
          </div>
        </div>
      )}
        </>
      )}
    </div>
  );
}
