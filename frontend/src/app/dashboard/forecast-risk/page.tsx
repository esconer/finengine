/**
 * Forecast Risk Page - Future risk projections, GARCH/EWMA/EGARCH models, and educational explainers
 */

'use client';

import React, { useState, useEffect, useMemo, useRef } from 'react';
import Link from 'next/link';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricHelp } from '@/components/ui/MetricHelp';
import {
  SectionProvenance,
  sectionCoverage,
} from '@/components/provenance/SectionProvenance';
import {
  ResponsiveContainer,
  LineChart,
  Line,
  AreaChart,
  Area,
  XAxis,
  YAxis,
  Tooltip,
  CartesianGrid,
} from 'recharts';
import { analyticsApi } from '@/lib/api';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { usePortfolioStore, useUIStore } from '@/lib/store';
import {
  TrendingUp,
  TrendingDown,
  Target,
  Activity,
  Calculator,
  RefreshCw,
  BarChart3,
  AlertTriangle,
  Download,
  HelpCircle,
  X,
  BookOpen,
  Shield,
  Lightbulb,
  Cpu,
  Layers,
} from 'lucide-react';

interface ExplainerContent {
  title: string;
  subtitle?: string;
  whatItMeans: string;
  howItsInferred: string;
  whyItsImportant: string;
  howToInfer: string;
}

const EXPLAINERS: Record<string, ExplainerContent> = {
  var: {
    title: 'Value at Risk (VaR 95%)',
    subtitle: 'Parametric Maximum Expected Downside Loss Boundary',
    whatItMeans:
      'Value at Risk (VaR) calculates the maximum percentage loss expected over your selected time horizon with 95% statistical confidence under standard market conditions.',
    howItsInferred:
      'Inferred from the forward-looking annualized volatility forecast (σ_ann) scaled to the forecast horizon h using the 95% standard normal z-score (1.645): VaR(95%) = -1.645 × σ_ann × √(h / 252).',
    whyItsImportant:
      'Provides a deterministic downside benchmark for stop-loss calibration, cash reserve requirements, and risk-adjusted capital budgeting.',
    howToInfer:
      'If your 1-Day VaR is -2.50%, you can expect that in 19 out of 20 trading days (95%), your portfolio loss will not exceed 2.50%. On the remaining 1 out of 20 days (5%), losses will exceed this threshold.',
  },
  cvar: {
    title: 'Conditional Value at Risk (CVaR 95% / Expected Shortfall)',
    subtitle: 'Expected Loss Severity in Extreme Downside Tail Regimes',
    whatItMeans:
      'CVaR (also known as Expected Shortfall) represents the expected average percentage loss strictly on the worst 5% of trading days when losses breach the 95% VaR threshold.',
    howItsInferred:
      'Computed as the expected tail loss in the worst 5% quantile distribution: CVaR(95%) = -2.06 × σ_ann × √(h / 252).',
    whyItsImportant:
      'While VaR only marks the threshold boundary of normal losses, CVaR quantifies the severity of catastrophic tail events (flash crashes, Black Swan liquidity cascades).',
    howToInfer:
      'A wide spread between CVaR and VaR (e.g. CVaR of -5.2% vs VaR of -2.5%) signals severe fat-tail downside risk, recommending downside options hedging or position size reduction.',
  },
  volatility: {
    title: 'Volatility Forecast (Annualized σ)',
    subtitle: 'Forward-Looking Expected Annualized Return Dispersion',
    whatItMeans:
      'The annualized expected standard deviation of portfolio returns projected into the future by econometric time-series models (GARCH, EWMA, or EGARCH).',
    howItsInferred:
      'Estimated via autoregressive conditional heteroskedasticity equations that model volatility clustering and mean reversion: σ_t² = ω + α ε_{t-1}² + β σ_{t-1}².',
    whyItsImportant:
      'Serves as the primary risk input for inverse-volatility position sizing, option Greeks valuation, and volatility targeting strategies.',
    howToInfer:
      'An annualized volatility of 20% translates to a daily volatility of roughly 20% / √252 ≈ 1.26%. Compare with historical volatility (e.g. 19.5%) to detect expanding or contracting volatility regimes.',
  },
  confidence: {
    title: 'Volatility Confidence Interval',
    subtitle: 'Model Uncertainty Range Around the Volatility Forecast',
    whatItMeans:
      'The lower and upper bounds of the model-based uncertainty range around the forward volatility estimate, returned directly by the forecast engine.',
    howItsInferred:
      'Provided by the backend forecast alongside σ_forecast as the model\'s uncertainty range. (The dashed ±20% lines on the term-structure chart are simple illustrative guides, not statistical confidence bounds.)',
    whyItsImportant:
      'Quantifies model estimation risk and uncertainty in regime transition environments.',
    howToInfer:
      'A narrow band (e.g. 17% – 21%) signifies high model confidence and persistent stability. A wide band (e.g. 12% – 28%) signals structural uncertainty and suggests maintaining defensive liquidity cushions.',
  },
  garch: {
    title: 'GARCH(1,1) Volatility Model',
    subtitle: 'Generalized Autoregressive Conditional Heteroskedasticity',
    whatItMeans:
      'The industry-standard econometric model for financial asset returns, capturing volatility clustering (high volatility days follow high volatility days) and long-term mean reversion.',
    howItsInferred:
      'Fits conditional variance: σ_t² = ω + α ε_{t-1}² + β σ_{t-1}² via Maximum Likelihood Estimation (MLE), where α captures shock sensitivity and β captures persistence.',
    whyItsImportant:
      'Provides accurate multi-day term-structure projections by reverting toward the long-term unconditional variance σ_∞² = ω / (1 - α - β).',
    howToInfer:
      'Best suited for standard multi-day forecasts (5 to 30 days) and structural risk management in typical market conditions.',
  },
  ewma: {
    title: 'EWMA Volatility Model',
    subtitle: 'Exponentially Weighted Moving Average (RiskMetrics standard)',
    whatItMeans:
      'A fast, adaptive volatility model that gives exponentially decaying weights to historical trading days, prioritizing recent price shocks over distant history.',
    howItsInferred:
      'Recursively evaluated using the RiskMetrics standard decay factor λ = 0.94: σ_t² = λ σ_{t-1}² + (1 - λ) r_{t-1}².',
    whyItsImportant:
      'Non-parametric and instantaneously responsive to sudden market turbulence, geopolitical shocks, or central bank rate announcements.',
    howToInfer:
      'Select EWMA when recent days have experienced sharp volatility spikes and you require a forecast that reacts without waiting for econometric parameter calibration.',
  },
  egarch: {
    title: 'EGARCH Model (Exponential GARCH)',
    subtitle: 'Asymmetric Leverage-Effect Conditional Volatility Model',
    whatItMeans:
      'An advanced GARCH variant that models the asymmetric "leverage effect," where negative market returns (selloffs) generate higher volatility spikes than positive market gains of equal magnitude.',
    howItsInferred:
      'Models the natural logarithm of variance: ln(σ_t²) with an asymmetry parameter γ < 0 that captures downside panic amplification.',
    whyItsImportant:
      'Crucial for equity portfolios and stock indices where panics induce sharp volatility spikes during market drawdowns.',
    howToInfer:
      'Select EGARCH during market corrections or downtrends to ensure downside asymmetry is accurately factored into forward VaR calculations.',
  },
  horizon: {
    title: 'Forecast Horizon (1 to 30 Days)',
    subtitle: 'Forward Projection Time Window',
    whatItMeans:
      'The number of upcoming trading days across which volatility and cumulative Value at Risk are projected.',
    howItsInferred:
      'Multi-step forward recursive projection scaled across h trading days via square-root-of-time scaling (√(h/252)).',
    whyItsImportant:
      'Matches your tactical trading or strategic rebalancing horizon with appropriate loss tolerances.',
    howToInfer:
      'Use 1-Day for daily stop-loss monitoring; 5-Day for weekly margin management; and 20-30 Days for monthly risk budgeting and portfolio rebalancing.',
  },
  termStructure: {
    title: 'Forward Volatility Term Structure Chart',
    subtitle: 'Day-by-Day Annualized Volatility Trajectory',
    whatItMeans:
      'Visualizes how the model projects annualized volatility to evolve from Day 1 through Day 30.',
    howItsInferred:
      'Calculated from the recursive variance forecast step-by-step, showing whether volatility will mean-revert upward (contango) or downward (backwardation).',
    whyItsImportant:
      'Reveals whether market risks are expected to escalate or normalize over the coming weeks.',
    howToInfer:
      'An upward curve indicates current calm that is expected to normalize higher. A downward curve indicates current elevated turbulence that is expected to subside.',
  },
  horizonBands: {
    title: 'VaR & CVaR Horizon Bands Chart',
    subtitle: 'Expanding Cumulative Downside Risk Cone',
    whatItMeans:
      'Depicts the expanding cone of maximum probable cumulative portfolio loss as the holding duration increases.',
    howItsInferred:
      'Plotted via square-root-of-time diffusion VaR(t) = VaR_1 × √t alongside the fat-tailed Expected Shortfall (CVaR) envelope.',
    whyItsImportant:
      'Helps asset managers establish maximum allowable drawdown boundaries over multi-week holding horizons.',
    howToInfer:
      'The orange line marks the 95% threshold; the shaded red region indicates expected loss depth if a tail breach occurs.',
  },
  positionTable: {
    title: 'Position-Level Risk Forecasts Table',
    subtitle: 'Asset-Specific Univariate Volatility & VaR Projections',
    whatItMeans:
      'Provides individual forward-looking volatility and Value-at-Risk forecasts for each holding in your active portfolio.',
    howItsInferred:
      'Estimated via separate univariate econometric model fits on each asset’s historical price series.',
    whyItsImportant:
      'Allows you to pinpoint high-risk assets driving portfolio tail risk and target them for rebalancing or hedging.',
    howToInfer:
      'Assets with high volatility forecasts (e.g. >35%) and VaR forecasts worse than -4.0% are categorized as High Risk and deserve closer monitoring.',
  },
};

function HelpExplainerModal({
  content,
  onClose,
}: {
  content: ExplainerContent | null;
  onClose: () => void;
}) {
  if (!content) return null;

  return (
    // Radix owns Escape, the focus trap and focus restore; the backdrop click
    // it adds on top of the `onClose` below is the behaviour this panel had.
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent
        overlayClassName="bg-black/60 backdrop-blur-sm"
        className="max-w-2xl gap-0 space-y-5 sm:rounded-2xl dark:bg-gray-900 shadow-2xl max-h-[90vh] overflow-y-auto"
      >
        {/* Header */}
        <div className="flex items-start justify-between border-b border-gray-100 dark:border-gray-800 pb-4">
          <div className="flex items-center space-x-3">
            <div className="p-2.5 bg-blue-50 dark:bg-blue-900/30 rounded-xl text-blue-600 dark:text-blue-400">
              <BookOpen className="w-6 h-6" />
            </div>
            <div>
              <DialogTitle className="text-xl font-bold leading-normal text-gray-900 dark:text-white">
                {content.title}
              </DialogTitle>
              {content.subtitle && (
                <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                  {content.subtitle}
                </p>
              )}
            </div>
          </div>
          <button
            onClick={onClose}
            className="p-1.5 text-gray-400 hover:text-gray-600 dark:hover:text-gray-200 rounded-lg hover:bg-gray-100 dark:hover:bg-gray-800 transition-colors"
            aria-label="Close"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Section 1: What it means */}
        <div className="space-y-1.5">
          <div className="flex items-center space-x-2 text-sm font-semibold text-gray-900 dark:text-white">
            <Shield className="w-4 h-4 text-indigo-500" />
            <span>What the number means</span>
          </div>
          <p className="text-sm text-gray-600 dark:text-gray-300 leading-relaxed bg-gray-50 dark:bg-gray-800/50 p-3.5 rounded-xl border border-gray-100 dark:border-gray-800">
            {content.whatItMeans}
          </p>
        </div>

        {/* Section 2: How it is inferred */}
        <div className="space-y-1.5">
          <div className="flex items-center space-x-2 text-sm font-semibold text-gray-900 dark:text-white">
            <Cpu className="w-4 h-4 text-blue-500" />
            <span>How it is inferred & calculated</span>
          </div>
          <p className="text-sm text-gray-600 dark:text-gray-300 leading-relaxed bg-gray-50 dark:bg-gray-800/50 p-3.5 rounded-xl border border-gray-100 dark:border-gray-800 font-mono text-xs">
            {content.howItsInferred}
          </p>
        </div>

        {/* Section 3: Why it is important */}
        <div className="space-y-1.5">
          <div className="flex items-center space-x-2 text-sm font-semibold text-gray-900 dark:text-white">
            <Layers className="w-4 h-4 text-amber-500" />
            <span>Why it is important</span>
          </div>
          <p className="text-sm text-gray-600 dark:text-gray-300 leading-relaxed bg-gray-50 dark:bg-gray-800/50 p-3.5 rounded-xl border border-gray-100 dark:border-gray-800">
            {content.whyItsImportant}
          </p>
        </div>

        {/* Section 4: How to infer and use */}
        <div className="space-y-1.5">
          <div className="flex items-center space-x-2 text-sm font-semibold text-gray-900 dark:text-white">
            <Lightbulb className="w-4 h-4 text-emerald-500" />
            <span>How to infer & act on the number</span>
          </div>
          <p className="text-sm text-gray-600 dark:text-gray-300 leading-relaxed bg-emerald-50/60 dark:bg-emerald-950/30 p-3.5 rounded-xl border border-emerald-200 dark:border-emerald-800/40 text-emerald-900 dark:text-emerald-200">
            {content.howToInfer}
          </p>
        </div>

        {/* Footer */}
        <div className="pt-3 border-t border-gray-100 dark:border-gray-800 flex justify-end">
          <button
            onClick={onClose}
            className="px-5 py-2 text-sm font-medium bg-blue-600 hover:bg-blue-700 text-white rounded-xl transition-colors shadow-sm"
          >
            Got it
          </button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function HelpBtn({
  explainerKey,
  onOpen,
}: {
  explainerKey: string;
  onOpen: (c: ExplainerContent) => void;
}) {
  const content = EXPLAINERS[explainerKey];
  if (!content) return null;

  return (
    <button
      onClick={(e) => {
        e.stopPropagation();
        onOpen(content);
      }}
      className="inline-flex items-center justify-center w-5 h-5 rounded-full bg-blue-100 hover:bg-blue-200 dark:bg-blue-900/50 dark:hover:bg-blue-800 text-blue-700 dark:text-blue-300 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500"
      title="Click to learn what this number means, how it is inferred, and why it is important"
      aria-label={`Learn about ${content.title}`}
    >
      <HelpCircle className="w-3.5 h-3.5" />
    </button>
  );
}

/**
 * One row of the position-level forecast table.
 *
 * The page flattens `ForecastData.positions` (keyed by ticker) into an array and
 * calibrates `risk_level` from the forward volatility. Declaring the fields the
 * columns publish is what makes `row.original` non-optional at compile time
 * instead of a runtime `undefined` → `NaN%` (UA-01, 358fb49).
 */
type ForecastPositionRow = {
  ticker: string;
  volatility_forecast: number | null;
  var_forecast: number | null;
  is_limited_history: boolean;
  history_warning: string | null;
  data_points: number | null;
  /** Calibrated band: 'High' | 'Medium' | 'Low' | 'N/A'. */
  risk_level: string;
};

interface ForecastData {
  as_of_semantics?: string | null;
  model: string;
  horizon: number;
  portfolio: {
    volatility_forecast?: number | null;
    var_forecast?: number | null;
    cvar_forecast?: number | null;
    confidence_interval?: [number, number];
    term_structure?: number[];
  };
  positions: Record<
    string,
    {
      volatility_forecast?: number | null;
      var_forecast?: number | null;
      is_limited_history?: boolean;
      history_warning?: string;
      data_points?: number;
    }
  >;
  // Declared exactly as the warning banner above consumes it — this task must not
  // change what that banner renders. The route also emits `code`-keyed records
  // (e.g. `forecast_precision_leg_refit_declined`) carrying no `ticker`/`message`;
  // the provenance line renders those too, because its warning type accepts the
  // record shape the banner does not model.
  warnings?: Array<{ ticker: string; data_points: number; message: string }>;
  /** Freshness anchor published by the route: its newest delivered observation. */
  latest_observation_date?: string | null;
  universe_coverage?: {
    missing_tickers?: string[] | null;
  } | null;
  model_params?: Record<string, any>;
  methodology?: string;
  error?: string;
}

function ForecastChartTooltip({
  active,
  label,
  payload,
  mode,
}: {
  active?: boolean;
  label?: string | number;
  payload?: ReadonlyArray<{ name?: string; value?: number; color?: string }>;
  mode: 'vol' | 'var';
}) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-2 text-xs shadow-lg text-slate-900 dark:text-slate-100">
      <div className="font-mono font-semibold text-slate-700 dark:text-slate-300 mb-1">{label}</div>
      {payload.map((entry, idx) => {
        const displayName =
          mode === 'vol'
            ? entry.name === 'forecast'
              ? 'Volatility Forecast'
              : entry.name === 'upperCI'
              ? 'Upper +20% (illustrative)'
              : 'Lower −20% (illustrative)'
            : entry.name === 'var'
            ? '95% VaR'
            : '95% CVaR (Expected Shortfall)';
        return (
          <div key={idx} className="flex items-center justify-between gap-4 font-mono tabular-nums">
            <span style={{ color: entry.color }}>{displayName}:</span>
            <span className="font-semibold">{entry.value != null ? `${entry.value}%` : 'N/A'}</span>
          </div>
        );
      })}
    </div>
  );
}

export default function ForecastRiskPage() {
  const isProMode = useUIStore((s) => s?.experienceMode) === 'pro';
  const [selectedModel, setSelectedModel] = useState('GARCH');
  const [forecastHorizon, setForecastHorizon] = useState(1);
  const [forecastData, setForecastData] = useState<ForecastData | null>(null);
  const [loading, setLoading] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [positionData, setPositionData] = useState<ForecastPositionRow[]>([]);
  const [activeExplainer, setActiveExplainer] = useState<ExplainerContent | null>(null);
  const fetchSeq = useRef(0);

  const { positions } = usePortfolioStore();
  const { updateLastUpdated } = useUIStore();

  // Generate multi-day projection curve from portfolio forecast & term structure
  const { volForecastCurve, varConfidenceCurve, hasCurveBase } = useMemo(() => {
    const baseVolRaw = forecastData?.portfolio?.volatility_forecast ?? null;
    const baseVarRaw = forecastData?.portfolio?.var_forecast ?? null;
    const baseCvarRaw = forecastData?.portfolio?.cvar_forecast ?? null;
    if (baseVolRaw == null || baseVarRaw == null || baseCvarRaw == null) {
      return { volForecastCurve: [], varConfidenceCurve: [], hasCurveBase: false as const };
    }
    const baseVol = baseVolRaw * 100;
    const baseVar = baseVarRaw * 100;
    const baseCvar = baseCvarRaw * 100;

    const termStructure = forecastData?.portfolio?.term_structure || [];
    const maxDays = Math.max(forecastHorizon, 10);
    const volCurve = [];
    const varCurve = [];

    // Calculate 1-day normalized base VaR
    const hFactorCurrent = Math.sqrt(Math.max(1, forecastHorizon) / 252.0);
    const var1DayPct = hFactorCurrent > 0 ? (baseVar / Math.sqrt(forecastHorizon)) : baseVar;
    const cvar1DayPct = hFactorCurrent > 0 ? (baseCvar / Math.sqrt(forecastHorizon)) : baseCvar;

    for (let day = 1; day <= maxDays; day++) {
      const dayFactor = Math.sqrt(day);
      let termVol = baseVol;

      if (termStructure.length >= day) {
        termVol = Number((termStructure[day - 1] * 100).toFixed(2));
      } else if (termStructure.length > 0) {
        termVol = Number((termStructure[termStructure.length - 1] * 100).toFixed(2));
      }
      // else: flat baseVol — no fabricated term shape when backend sent none

      volCurve.push({
        day: `Day ${day}`,
        forecast: termVol,
        upperCI: Number((termVol * 1.2).toFixed(2)),
        lowerCI: Number((termVol * 0.8).toFixed(2)),
      });

      const dayVar = Number((var1DayPct * dayFactor).toFixed(2));
      const dayCvar = Number((cvar1DayPct * dayFactor).toFixed(2));

      varCurve.push({
        day: `Day ${day}`,
        var: dayVar,
        cvar: dayCvar,
        upperBound: Number((dayVar * 0.8).toFixed(2)),
        lowerBound: Number((dayCvar * 1.2).toFixed(2)),
      });
    }

    return { volForecastCurve: volCurve, varConfidenceCurve: varCurve, hasCurveBase: true as const };
  }, [forecastData, forecastHorizon]);

  const fetchForecastData = async () => {
    const seq = ++fetchSeq.current;
    setLoading(true);
    setFetchError(null);
    try {
      const tickers = positions.map((p) => p.ticker).join(',');
      const data = await analyticsApi.getForecastRisk({
        model: selectedModel,
        horizon: forecastHorizon,
        tickers: tickers || undefined,
      });
      if (seq !== fetchSeq.current) return;

      setForecastData(data);

      // Convert positions data for table with calibrated risk level
      const positionsList: ForecastPositionRow[] = Object.entries(data.positions || {}).map(
        ([ticker, posData]: [string, any]) => {
          const volValue = posData?.volatility_forecast ?? null;
          // Calibrate risk level by annualized forward volatility:
          // > 35% = High (Smallcap / High Beta)
          // 20% - 35% = Medium (Midcap / Typical Equity)
          // < 20% = Low (Large-cap / Utility / Index ETF)
          // null = N/A (never assume 20%)
          const riskLevel =
            volValue == null ? 'N/A' : volValue > 0.35 ? 'High' : volValue > 0.20 ? 'Medium' : 'Low';

          return {
            ticker,
            volatility_forecast: posData?.volatility_forecast ?? null,
            var_forecast: posData?.var_forecast ?? null,
            is_limited_history: posData?.is_limited_history ?? false,
            history_warning: posData?.history_warning ?? null,
            data_points: posData?.data_points ?? null,
            risk_level: riskLevel,
          };
        }
      );
      setPositionData(positionsList);
      updateLastUpdated();
    } catch (error) {
      if (seq !== fetchSeq.current) return;
      console.error('Failed to fetch forecast data:', error);
      setFetchError(error instanceof Error ? error.message : 'Failed to load forecast data');
      setForecastData(null);
      setPositionData([]);
    } finally {
      if (seq === fetchSeq.current) setLoading(false);
    }
  };

  useEffect(() => {
    fetchForecastData();
    return () => {
      // Invalidate in-flight responses when deps change / unmount
      fetchSeq.current++;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [positions, selectedModel, forecastHorizon]);

  const handleModelChange = (model: string) => {
    setSelectedModel(model);
  };

  const handleHorizonChange = (horizon: number) => {
    setForecastHorizon(Math.max(1, Math.min(30, horizon)));
  };

  const handleRefresh = () => {
    fetchForecastData();
  };

  const handleExportCSV = async () => {
    if (positionData.length > 0) {
      // Dynamic import keeps jsPDF/xlsx/file-saver out of the initial chunk (01-O1)
      const { CSVExporter } = await import('@/lib/export');
      CSVExporter.exportToCSV(positionData, `position_risk_forecasts_${selectedModel}_${forecastHorizon}d`);
    }
  };

  // Format metrics for display
  const formatPercentage = (value: number | null | undefined, decimals = 2) => {
    if (value === null || value === undefined || isNaN(value)) {
      return 'N/A';
    }
    return `${(value * 100).toFixed(decimals)}%`;
  };

  // Position forecast table columns
  const positionColumns: DataTableColumn<ForecastPositionRow>[] = useMemo(() => [
    {
      header: 'Ticker',
      accessorKey: 'ticker',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="flex items-center space-x-2">
            <span className="font-semibold text-gray-900 dark:text-white">
              {data.ticker}
            </span>
            {data.is_limited_history && (
              <span
                className="inline-flex items-center text-[10px] font-mono px-1.5 py-0.5 rounded bg-amber-100 dark:bg-amber-900/60 text-amber-800 dark:text-amber-300 border border-amber-300 dark:border-amber-700/50"
                title={data.history_warning || `Limited history: ${data.data_points} trading days`}
              >
                ⚠️ &lt;30d history
              </span>
            )}
          </div>
        );
      },
    },
    {
      header: 'Volatility Forecast',
      accessorKey: 'volatility_forecast',
      cell: ({ row }) => {
        const data = row.original;
        const volatility = data.volatility_forecast;
        const displayValue = formatPercentage(volatility);

        return (
          <div
            className={`font-mono ${
              loading ? 'animate-pulse' : ''
            } ${displayValue === 'N/A' ? 'text-gray-400' : 'text-gray-900 dark:text-white'}`}
          >
            {displayValue}
          </div>
        );
      },
    },
    {
      header: `${forecastHorizon}-Day VaR (95% Downside)`,
      accessorKey: 'var_forecast',
      cell: ({ row }) => {
        const data = row.original;
        const varValue = data.var_forecast;
        const displayValue = formatPercentage(varValue);

        return (
          <div
            className={`font-mono font-medium ${
              loading ? 'animate-pulse' : ''
            } ${displayValue === 'N/A' ? 'text-gray-400' : 'text-red-600 dark:text-red-400'}`}
          >
            {displayValue}
          </div>
        );
      },
    },
    {
      header: 'Risk Level',
      accessorKey: 'risk_level',
      cell: ({ row }) => {
        const data = row.original;
        const riskLevel = data.risk_level;
        if (riskLevel == null || riskLevel === 'N/A') {
          return (
            <span className="px-2.5 py-0.5 text-xs font-semibold rounded-full text-gray-500 bg-gray-100 dark:bg-gray-800 dark:text-gray-400 border border-gray-200 dark:border-gray-700">
              N/A
            </span>
          );
        }
        const colorClass =
          riskLevel === 'High'
            ? 'text-red-700 bg-red-100 dark:bg-red-900/40 dark:text-red-300 border border-red-200 dark:border-red-800'
            : riskLevel === 'Medium'
            ? 'text-yellow-700 bg-yellow-100 dark:bg-yellow-900/40 dark:text-yellow-300 border border-yellow-200 dark:border-yellow-800'
            : 'text-green-700 bg-green-100 dark:bg-green-900/40 dark:text-green-300 border border-green-200 dark:border-green-800';

        return (
          <span
            className={`px-2.5 py-0.5 text-xs font-semibold rounded-full ${colorClass} ${
              loading ? 'animate-pulse' : ''
            }`}
          >
            {riskLevel}
          </span>
        );
      },
    },
  ], [forecastHorizon, loading]);

  const models = [
    {
      name: 'GARCH',
      title: 'GARCH(1,1)',
      description: 'Generalized Autoregressive Conditional Heteroskedasticity (Clustering + Mean Reversion)',
      explainerKey: 'garch',
    },
    {
      name: 'EWMA',
      title: 'EWMA (RiskMetrics)',
      description: 'Exponentially Weighted Moving Average (Fast adaptive shock weighting)',
      explainerKey: 'ewma',
    },
    {
      name: 'EGARCH',
      title: 'EGARCH(1,1)',
      description: 'Exponential GARCH (Asymmetric leverage effect for selloff panic)',
      explainerKey: 'egarch',
    },
  ];

  const horizons = [1, 5, 10, 20, 30];

  return (
    <div className="space-y-6">
      {/* Educational Explainer Modal */}
      <HelpExplainerModal
        content={activeExplainer}
        onClose={() => setActiveExplainer(null)}
      />

      {/* Hero Section */}
      <div className="bg-gradient-to-r from-blue-700 via-indigo-700 to-purple-800 rounded-2xl p-6 text-white shadow-xl">
        <div className="flex items-center justify-between">
          <div className="space-y-2">
            <div className="flex items-center space-x-3">
              <h1 className="text-3xl font-extrabold tracking-tight">
                Forecast Risk
              </h1>
              <span className="px-3 py-1 bg-white/20 backdrop-blur-sm rounded-full text-xs font-semibold tracking-wide uppercase">
                Multi-Model Engine
              </span>
            </div>
            <p className="text-blue-100 text-sm max-w-2xl">
              Forward-looking volatility projections, multi-horizon Value-at-Risk (VaR), and Conditional VaR (Expected Shortfall) calibrated across active holdings.
            </p>
            <div className="flex flex-wrap items-center gap-2 pt-2 text-xs font-mono">
              <span className="bg-white/10 px-3 py-1 rounded-lg border border-white/10">
                Model: <strong className="text-white">{selectedModel}</strong>
              </span>
              <span className="bg-white/10 px-3 py-1 rounded-lg border border-white/10">
                Horizon: <strong className="text-white">{forecastHorizon} day{forecastHorizon !== 1 ? 's' : ''}</strong>
              </span>
              {forecastData?.model_params && (
                <span className="bg-white/10 px-3 py-1 rounded-lg border border-white/10 text-blue-200">
                  Params: {Object.entries(forecastData.model_params).map(([k, v]) => `${k}:${v}`).join(', ')}
                </span>
              )}
            </div>
          </div>
          <div className="hidden md:flex items-center space-x-3">
            <button
              onClick={handleRefresh}
              disabled={loading}
              className="bg-white/15 hover:bg-white/25 rounded-xl p-3 transition-colors border border-white/10 shadow-sm"
              title="Refresh Forecasts"
            >
              <RefreshCw className={`w-5 h-5 ${loading ? 'animate-spin' : ''}`} />
            </button>
            <TrendingUp className="w-14 h-14 text-blue-200/80" />
          </div>
        </div>
      </div>

      {/* Provenance: the freshness anchor, coverage and warnings the route
          already publishes for these forecasts. */}
      <SectionProvenance
        section="Forecast risk"
        asOf={forecastData?.latest_observation_date ?? null}
        asOfSemantics={forecastData?.as_of_semantics ?? null}
        coverage={sectionCoverage(forecastData?.universe_coverage)}
        warnings={forecastData?.warnings ?? null}
      />

      {/* Insufficient History Warning Banner */}
      {forecastData?.warnings && forecastData.warnings.length > 0 && (
        <div className="bg-amber-50 dark:bg-amber-950/40 border border-amber-300 dark:border-amber-700/60 rounded-xl p-4 flex items-start space-x-3 shadow-sm">
          <AlertTriangle className="w-5 h-5 text-amber-600 dark:text-amber-400 flex-shrink-0 mt-0.5" />
          <div className="text-sm">
            <h4 className="font-semibold text-amber-900 dark:text-amber-200">
              Limited Historical Depth Notice ({forecastData.warnings.length} Instrument{forecastData.warnings.length > 1 ? 's' : ''})
            </h4>
            <div className="text-amber-800 dark:text-amber-300 mt-1 space-y-1">
              {forecastData.warnings.map((w, idx) => (
                <p key={idx}>
                  • <strong className="font-mono">{w.ticker}</strong>: {w.message}
                </p>
              ))}
              <p className="text-xs text-amber-700 dark:text-amber-400 mt-2">
                💡 <em>Tip:</em> For continuous multi-year historical risk models on Nifty 50, consider adding continuous benchmark ETF instruments like <code className="font-bold font-mono bg-amber-100 dark:bg-amber-900/50 px-1 py-0.5 rounded">NIFTYBEES.NS</code> or <code className="font-bold font-mono bg-amber-100 dark:bg-amber-900/50 px-1 py-0.5 rounded">SETFNIF50.NS</code>.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* Forecast Error Banner (backend reports uncomputable forecast honestly) */}
      {forecastData?.error && (
        <div data-testid="forecast-error-banner" className="bg-amber-50 dark:bg-amber-950/40 border border-amber-300 dark:border-amber-700/60 rounded-xl p-4 flex items-start space-x-3 shadow-sm">
          <AlertTriangle className="w-5 h-5 text-amber-600 dark:text-amber-400 flex-shrink-0 mt-0.5" />
          <div className="text-sm">
            <h4 className="font-semibold text-amber-900 dark:text-amber-200">
              Forecast Unavailable
            </h4>
            <p className="text-amber-800 dark:text-amber-300 mt-1">
              {forecastData.error}
            </p>
          </div>
        </div>
      )}

      {/* Fetch Failure Banner (stale forecast data is cleared on failure) */}
      {fetchError && (
        <div data-testid="forecast-fetch-error" className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-xl p-4">
          <div className="flex items-center">
            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 mr-2" />
            <h3 className="text-red-800 dark:text-red-300 font-medium">Error Loading Forecast Data</h3>
          </div>
          <p className="text-red-700 dark:text-red-400 text-sm mt-1">{fetchError}</p>
          <button
            onClick={handleRefresh}
            className="mt-2 px-3 py-1 bg-red-100 dark:bg-red-800 text-red-700 dark:text-red-300 rounded text-sm hover:bg-red-200 dark:hover:bg-red-700 transition-colors"
          >
            Try Again
          </button>
        </div>
      )}

      {/* Forecast Metrics Cards */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
        <div className="relative">
          <MetricCard
            title={`${forecastHorizon}-Day VaR (95%)`}
            value={formatPercentage(forecastData?.portfolio?.var_forecast)}
            icon={Calculator}
            loading={loading}
            helpKey="var_95"
          />
          <div className="absolute bottom-4 right-4 z-10">
            <HelpBtn explainerKey="var" onOpen={setActiveExplainer} />
          </div>
        </div>

        <div className="relative">
          <MetricCard
            title={`${forecastHorizon}-Day CVaR (95%)`}
            value={formatPercentage(forecastData?.portfolio?.cvar_forecast)}
            icon={Calculator}
            loading={loading}
          />
          <div className="absolute bottom-4 right-4 z-10">
            <HelpBtn explainerKey="cvar" onOpen={setActiveExplainer} />
          </div>
        </div>

        <div className="relative">
          <MetricCard
            title="Volatility Forecast"
            value={formatPercentage(forecastData?.portfolio?.volatility_forecast)}
            icon={Activity}
            loading={loading}
          />
          <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
            {selectedModel} forward projection · {forecastHorizon}d horizon — differs from Volatility Sizing (current conditional) &amp; Realized Risk (trailing realized) by model + window
          </p>
          <div className="absolute bottom-4 right-4 z-10">
            <HelpBtn explainerKey="volatility" onOpen={setActiveExplainer} />
          </div>
        </div>

        <div className="relative">
          <MetricCard
            title="Confidence Interval"
            value={
              forecastData?.portfolio?.confidence_interval
                ? `${formatPercentage(
                    forecastData.portfolio.confidence_interval[0]
                  )} - ${formatPercentage(
                    forecastData.portfolio.confidence_interval[1]
                  )}`
                : 'N/A'
            }
            icon={Target}
            loading={loading}
          />
          <div className="absolute bottom-4 right-4 z-10">
            <HelpBtn explainerKey="confidence" onOpen={setActiveExplainer} />
          </div>
        </div>
      </div>

      {/* Model & Horizon Configuration */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Forecast Model Selection */}
        <div className="bg-white dark:bg-gray-800 rounded-2xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center space-x-2">
              <h3 className="text-lg font-bold text-gray-900 dark:text-white">
                Forecast Model
              </h3>
              <MetricHelp metricKey="gjr_garch" />
              <HelpBtn explainerKey="garch" onOpen={setActiveExplainer} />
            </div>
            <span className="text-xs text-gray-500 font-mono">Select statistical model</span>
          </div>

          <div className="space-y-3">
            {models.map((model) => (
              <div
                key={model.name}
                role="button"
                tabIndex={0}
                className={`p-4 border-2 rounded-xl cursor-pointer transition-all ${
                  selectedModel === model.name
                    ? 'border-blue-500 bg-blue-50/70 dark:bg-blue-900/20 shadow-sm'
                    : 'border-gray-200 dark:border-gray-700 hover:border-gray-300 dark:hover:border-gray-600 bg-transparent'
                }`}
                onClick={() => handleModelChange(model.name)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    handleModelChange(model.name);
                  }
                }}
              >
                <div className="flex items-center justify-between">
                  <div className="flex items-center space-x-2">
                    <h4
                      className={`font-semibold ${
                        selectedModel === model.name
                          ? 'text-blue-900 dark:text-blue-300'
                          : 'text-gray-900 dark:text-white'
                      }`}
                    >
                      {model.name}
                    </h4>
                    <HelpBtn explainerKey={model.explainerKey} onOpen={setActiveExplainer} />
                  </div>
                  {selectedModel === model.name && (
                    <div className="w-3.5 h-3.5 bg-blue-600 rounded-full ring-4 ring-blue-100 dark:ring-blue-900/50"></div>
                  )}
                </div>
                <p
                  className={`text-xs mt-1.5 leading-relaxed ${
                    selectedModel === model.name
                      ? 'text-blue-700 dark:text-blue-300'
                      : 'text-gray-500 dark:text-gray-400'
                  }`}
                >
                  {model.description}
                </p>
              </div>
            ))}
          </div>
        </div>

        {/* Forecast Horizon Selection */}
        <div className="bg-white dark:bg-gray-800 rounded-2xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center space-x-2">
              <h3 className="text-lg font-bold text-gray-900 dark:text-white">
                Forecast Horizon
              </h3>
              <HelpBtn explainerKey="horizon" onOpen={setActiveExplainer} />
            </div>
            <span className="text-xs text-gray-500 font-mono">1 – 30 Days</span>
          </div>

          <div className="grid grid-cols-5 gap-2.5">
            {horizons.map((horizon) => (
              <button
                key={horizon}
                className={`py-3 px-2 rounded-xl border-2 transition-all ${
                  forecastHorizon === horizon
                    ? 'border-blue-500 bg-blue-50/70 dark:bg-blue-900/30 text-blue-900 dark:text-blue-200 font-bold shadow-sm'
                    : 'border-gray-200 dark:border-gray-700 hover:border-gray-300 dark:hover:border-gray-600 text-gray-700 dark:text-gray-300'
                }`}
                onClick={() => handleHorizonChange(horizon)}
              >
                <div className="text-center">
                  <div className="text-lg tabular-nums">{horizon}</div>
                  <div className="text-[11px] uppercase tracking-wider font-semibold opacity-75">
                    day{horizon !== 1 ? 's' : ''}
                  </div>
                </div>
              </button>
            ))}
          </div>

          {/* Custom Horizon Input */}
          <div className="mt-5 pt-4 border-t border-gray-100 dark:border-gray-700/60">
            <div className="flex items-center justify-between mb-2">
              <label
                htmlFor="forecast-risk-horizon"
                className="text-xs font-semibold uppercase tracking-wider text-gray-600 dark:text-gray-300"
              >
                Custom Horizon (1 - 30 days)
              </label>
              <span className="text-xs font-mono tabular-nums text-blue-600 dark:text-blue-400 font-bold">
                {forecastHorizon} Days Active
              </span>
            </div>
            <input
              id="forecast-risk-horizon"
              type="range"
              min="1"
              max="30"
              value={forecastHorizon}
              // A bare slider position ("1".."30") is the number alone; the unit
              // only ever appears in the sibling span, which a screen reader
              // reaches separately. Carry the day count in the value text.
              aria-valuetext={`${forecastHorizon} ${forecastHorizon === 1 ? 'day' : 'days'}`}
              onChange={(e) => handleHorizonChange(parseInt(e.target.value) || 1)}
              className="w-full h-2 bg-gray-200 dark:bg-gray-700 rounded-lg appearance-none cursor-pointer accent-blue-600"
            />
          </div>
        </div>
      </div>

      {/* Forecast Charts (guarded: no synthetic curve when base forecasts are null) */}
      {hasCurveBase ? (
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Term Structure Chart */}
        <div className="bg-white dark:bg-gray-800 rounded-2xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div>
              <div className="flex items-center space-x-2">
                <h3 className="text-base font-bold text-gray-900 dark:text-white">
                  Forward Volatility Term Structure
                </h3>
                <HelpBtn explainerKey="termStructure" onOpen={setActiveExplainer} />
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                {selectedModel} model forward {forecastHorizon}-day annualized volatility projection
              </p>
            </div>
            <Activity className="w-5 h-5 text-blue-500" />
          </div>
          <div className="h-64">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={volForecastCurve}>
                <CartesianGrid strokeDasharray="3 3" opacity={0.15} />
                <XAxis dataKey="day" tick={{ fontSize: 11 }} />
                <YAxis tick={{ fontSize: 11 }} unit="%" domain={['auto', 'auto']} />
                <Tooltip content={<ForecastChartTooltip mode="vol" />} />
                <Line
                  type="monotone"
                  dataKey="upperCI"
                  stroke="#93c5fd"
                  strokeDasharray="3 3"
                  strokeWidth={1}
                  dot={false}
                  name="upperCI"
                  isAnimationActive={false}
                />
                <Line
                  type="monotone"
                  dataKey="forecast"
                  stroke="#3b82f6"
                  strokeWidth={2.5}
                  dot={{ r: 3 }}
                  name="forecast"
                  isAnimationActive={false}
                />
                <Line
                  type="monotone"
                  dataKey="lowerCI"
                  stroke="#93c5fd"
                  strokeDasharray="3 3"
                  strokeWidth={1}
                  dot={false}
                  name="lowerCI"
                  isAnimationActive={false}
                />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>

        {/* Decision Clarity: Forecast Takeaway Strip (spans full grid on lg) */}
        <div className="lg:col-span-2 bg-indigo-50 dark:bg-indigo-950/30 border border-indigo-200 dark:border-indigo-800/50 rounded-xl p-4 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs">
          <div className="text-indigo-950 dark:text-indigo-100 space-y-0.5 tabular-nums">
            <div className="font-bold text-indigo-800 dark:text-indigo-300">Forecast Takeaway ({forecastHorizon}-Day Horizon)</div>
            <p>
              Model-projected tail exposure over the next {forecastHorizon} trading day{forecastHorizon === 1 ? '' : 's'} — validate crash resilience or adjust position sizes to stay within your risk budget.
              {!isProMode && ' Switch to Pro Mode for full GARCH/EGARCH parameter tuning.'}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <Link
              href="/dashboard/stress-testing"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white font-semibold transition-colors"
            >
              <span>Stress-Test Shocks</span>
            </Link>
            <Link
              href="/dashboard/volatility-sizing"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Adjust Position Sizes</span>
            </Link>
            <Link
              href="/dashboard/action-center"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Open Action Center</span>
            </Link>
          </div>
        </div>

        {/* VaR & CVaR Horizon Bands */}
        <div className="bg-white dark:bg-gray-800 rounded-2xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div>
              <div className="flex items-center space-x-2">
                <h3 className="text-base font-bold text-gray-900 dark:text-white">
                  VaR & CVaR Horizon Bands
                </h3>
                <HelpBtn explainerKey="horizonBands" onOpen={setActiveExplainer} />
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                Square-root-of-time scaling with fat-tailed Expected Shortfall envelope
              </p>
            </div>
            <Calculator className="w-5 h-5 text-purple-500" />
          </div>
          <div className="h-64">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={varConfidenceCurve}>
                <CartesianGrid strokeDasharray="3 3" opacity={0.15} />
                <XAxis dataKey="day" tick={{ fontSize: 11 }} />
                <YAxis tick={{ fontSize: 11 }} unit="%" domain={['auto', 0]} />
                <Tooltip content={<ForecastChartTooltip mode="var" />} />
                <Area
                  type="monotone"
                  dataKey="cvar"
                  stroke="#ef4444"
                  fill="#ef4444"
                  fillOpacity={0.2}
                  strokeWidth={1.5}
                  name="cvar"
                  isAnimationActive={false}
                />
                <Line
                  type="monotone"
                  dataKey="var"
                  stroke="#f59e0b"
                  strokeWidth={2.5}
                  dot={{ r: 2 }}
                  name="var"
                  isAnimationActive={false}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>
      ) : (
        <div data-testid="forecast-curve-empty" className="bg-white dark:bg-gray-800 rounded-2xl shadow-md p-6 border border-gray-200 dark:border-gray-700 text-center">
          <p className="text-sm font-semibold text-gray-500 dark:text-gray-400">
            Projection curves unavailable (N/A) — volatility / VaR forecast returned no data.
          </p>
        </div>
      )}

      {/* Position-Level Forecasts Table */}
      {positionData.length > 0 && (
        <DataTable
          title="Position-Level Risk Forecasts"
          data={positionData}
          columns={positionColumns}
          loading={loading}
          searchablePlaceholder="Search positions by ticker..."
          actions={
            <div className="flex items-center space-x-3">
              <HelpBtn explainerKey="positionTable" onOpen={setActiveExplainer} />
              <button
                onClick={handleExportCSV}
                className="flex items-center px-3.5 py-1.5 text-xs font-semibold bg-gray-100 dark:bg-gray-700 text-gray-700 dark:text-gray-200 rounded-lg hover:bg-gray-200 dark:hover:bg-gray-600 transition-colors border border-gray-300 dark:border-gray-600 shadow-sm"
              >
                <Download className="w-3.5 h-3.5 mr-1.5" />
                Export CSV
              </button>
            </div>
          }
        />
      )}

      {/* Forecast Insights */}
      <div className="bg-white dark:bg-gray-800 rounded-2xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
        <h3 className="text-lg font-bold text-gray-900 dark:text-white mb-4">
          Forecast Insights & Methodology
        </h3>
        <div className="space-y-4 text-sm">
          {forecastData?.portfolio?.var_forecast &&
            Math.abs(forecastData.portfolio.var_forecast) > 0.05 && (
              <div className="flex items-start space-x-3 bg-red-50 dark:bg-red-950/30 p-3.5 rounded-xl border border-red-200 dark:border-red-800/40">
                <AlertTriangle className="w-5 h-5 text-red-600 mt-0.5 flex-shrink-0" />
                <div>
                  <h4 className="font-semibold text-red-900 dark:text-red-200">
                    High Forecast Downside Risk Detected
                  </h4>
                  <p className="text-xs text-red-800 dark:text-red-300 mt-0.5">
                    Portfolio VaR forecast of{' '}
                    {formatPercentage(forecastData.portfolio.var_forecast)} indicates elevated loss potential over the upcoming{' '}
                    {forecastHorizon} day{forecastHorizon !== 1 ? 's' : ''}.
                  </p>
                </div>
              </div>
            )}

          <div className="flex items-start space-x-3">
            <BarChart3 className="w-5 h-5 text-blue-600 mt-0.5 flex-shrink-0" />
            <div>
              <h4 className="font-semibold text-gray-900 dark:text-white">
                Econometric Methodology
              </h4>
              <p className="text-xs text-gray-600 dark:text-gray-300 mt-0.5">
                {forecastData?.methodology ||
                  `Risk forecasts estimated via analytical ${selectedModel} model expectation with ${forecastHorizon}-day horizon.`}
              </p>
            </div>
          </div>

          <div className="flex items-start space-x-3">
            <Target className="w-5 h-5 text-green-600 mt-0.5 flex-shrink-0" />
            <div>
              <h4 className="font-semibold text-gray-900 dark:text-white">
                Active Model Parameters
              </h4>
              <p className="text-xs text-gray-600 dark:text-gray-300 mt-0.5 font-mono">
                Current model: {forecastData?.model || selectedModel} | Parameters:{' '}
                {forecastData?.model_params
                  ? Object.entries(forecastData.model_params)
                      .map(([k, v]) => `${k}:${v}`)
                      .join(', ')
                  : 'Standard'}
              </p>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}