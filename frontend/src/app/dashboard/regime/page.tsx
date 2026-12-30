/**
 * Market Regime Page
 * Hidden-Markov Model (HMM) classification of NIFTY 50 (Calm / Bull / Crisis)
 * + Conditional portfolio behavior and institutional state analytics
 */

'use client';

import React, { useState, useEffect } from 'react';
import Link from 'next/link';
import { MetricCard } from '@/components/ui/MetricCard';
import {
  Dialog,
  DialogContent,
  DialogClose,
  DialogTitle,
} from '@/components/ui/dialog';
import { analyticsApi } from '@/lib/api';
import { useUIStore } from '@/lib/store';
import { escapeCsvCell } from '@/lib/utils';
import {
  Radar,
  AlertTriangle,
  RefreshCw,
  Gauge,
  Waves,
  CalendarRange,
  Download,
  HelpCircle,
  X,
  Info,
  TrendingUp,
  ShieldAlert,
  Zap,
  CheckCircle2,
  Sliders,
  History
} from 'lucide-react';

/**
 * Educational copy ONLY.
 *
 * There is deliberately no per-metric benchmark field. It carried a string
 * constant the model can never measure — an invented share-of-history split
 * across the three states — under a "Quantitative Benchmark" heading, and two of
 * its siblings narrated an invented portfolio return and an invented per-state
 * distribution of return and volatility. What the route measures is rendered by
 * {@link HelpExplainerModal}'s `measured` prop instead; what it does not says so.
 */
interface ExplainerContent {
  title: string;
  what: string;
  howInferred: string;
  whyImportant: string;
  howToInfer: string;
}

const EXPLAINERS: Record<string, ExplainerContent> = {
  current_regime: {
    title: 'Active Market Regime (HMM State)',
    what: 'The most probable latent macroeconomic state currently governing the NIFTY 50 index (Calm, Bull Rally, or Crisis).',
    howInferred: 'Inferred via the Viterbi algorithm from a 3-state Gaussian Hidden Markov Model trained on daily returns and 21-day rolling volatility.',
    whyImportant: 'Asset return distributions and correlations shift drastically across market regimes; static models fail during transitions.',
    howToInfer: 'Calm indicates stable, low-volatility normal market conditions; Bull indicates high-momentum rallies; Crisis indicates elevated-volatility drawdowns.'
  },
  stability: {
    title: 'Regime Persistence & Stability',
    what: 'The statistical stability of the current market state, reflecting low day-over-day state flipping.',
    howInferred: 'Computed as 1.0 minus the historical empirical regime transition frequency: Stability = (1 - State_Flips) × 100%.',
    whyImportant: 'A high stability score (> 70%) ensures regime signals are persistent trends rather than noisy high-frequency oscillations.',
    howToInfer: 'The measured score is the share of analysed sessions the model left the current state: high means the state has held, low means it is flipping.'
  },
  benchmark_vol: {
    title: 'Benchmark Volatility (Active Regime)',
    what: 'The annualized standard deviation of NIFTY 50 returns specifically during periods classified as this regime.',
    howInferred: 'Computed as σ_{regime} = std(R_{NIFTY} | State = Active) × √252.',
    whyImportant: 'Demonstrates the baseline market risk environment you are currently operating in.',
    howToInfer: 'Compare the active regime\'s volatility with the same figure for the other two states: it is the risk you are holding in the market itself.'
  },
  days_in_regime: {
    title: 'Historical Frequency / Share of History',
    what: 'The percentage of all analyzed trading sessions that have spent time in the active regime state.',
    howInferred: 'Count(Days in Active State) / Total Trading Days analyzed.',
    whyImportant: 'Identifies whether current market conditions are the dominant state of the fitted history or a rare one.',
    howToInfer: 'The measured share is the active state\'s occupancy of the fitted sample; a small share means the current conditions are the anomaly, not the norm.'
  },
  hmm_three_states: {
    title: '3-State Gaussian Hidden Markov Model',
    what: 'An econometric clustering algorithm that partitions market history into 3 unobservable latent states without subjective human bias.',
    howInferred: 'Trained using Expectation-Maximization (Baum-Welch algorithm) to jointly fit Gaussian emission distributions (mean return and covariance) and transition probabilities.',
    whyImportant: 'Captures volatility clustering, fat tails, and non-linear market phase transitions simultaneously.',
    howToInfer: 'The measured return and volatility of all three fitted states are listed with this panel; the spread across them is what makes the split worth having.'
  },
  regime_timeline: {
    title: '120-Day Daily Regime Timeline',
    what: 'A chronological daily sequence showing how the model classified each trading session over the last 6 months.',
    howInferred: 'Viterbi path reconstruction mapping each day to its highest posterior probability regime state.',
    whyImportant: 'Reveals regime transition clusters and how long each state has held.',
    howToInfer: 'Solid green blocks indicate sustained calm conditions; red stripes highlight drawdown shocks; blue indicates explosive rallies.'
  },
  portfolio_in_regime: {
    title: 'Portfolio Performance Inside Active Regime',
    what: 'Your actual portfolio\'s annualized return and realized volatility during days when NIFTY was in the active market regime.',
    howInferred: 'Evaluates your book\'s returns filtered strictly to the overlapping trading days of the current regime.',
    whyImportant: 'Validates whether your portfolio is effectively capturing upside or defending capital under the prevailing macro conditions.',
    howToInfer: 'Compare the measured portfolio return with the state\'s measured index return over the same overlapping days; the gap is what the book added inside this regime.'
  },
  regime_probabilities: {
    title: 'Real-Time Posterior Regime Probabilities',
    what: 'The exact mathematical probability distribution across all 3 market regimes inferred for today\'s session.',
    howInferred: 'Computed via Bayesian state inference: P(State_k | Returns, High/Low Range, EWMA Volatility) from the fitted Gaussian HMM.',
    whyImportant: 'Provides continuous early-warning detection: a rising probability precedes a discrete regime flip by however long the model takes to cross.',
    howToInfer: 'A probability is a share of model belief, not a forecast. A weight on the high-volatility state is a reason to size down, not a call.'
  },
  intraday_volatility: {
    title: 'Intraday Range (Parkinson) vs EWMA Volatility',
    what: 'Real-time diagnostic comparing intraday High-Low price excursion volatility against fast-decay exponential volatility.',
    howInferred: 'Parkinson vol evaluates ln(High/Low)^2 / (4 ln 2) to capture true intraday swings; EWMA vol uses an exponential decay factor (span=10).',
    whyImportant: 'Solves the "close-to-close blindness" where intraday panic swings are hidden by a modest closing change.',
    howToInfer: 'Where Parkinson vol sits above EWMA vol, the session\'s movement happened inside the range and the close understated it.'
  }
};

/**
 * The measured reading for THIS book, keyed by the same `itemKey` a
 * {@link HelpBtn} carries. Every entry is read off the response the page already
 * holds, so the panel moves with the metric. An EMPTY line list is the
 * not-measured state and is rendered as one — never backfilled.
 */
type MeasuredReading = {
  lines: string[];
  reason?: string;
};

function HelpExplainerModal({
  itemKey,
  measured,
  onClose,
}: {
  itemKey: string;
  measured: MeasuredReading | null;
  onClose: () => void;
}) {
  const info = EXPLAINERS[itemKey];
  if (!info) return null;

  return (
    // Radix owns Escape, the focus trap and focus restore; the backdrop click
    // it adds on top of the `onClose` below is the behaviour this panel had.
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent
        overlayClassName="bg-black/65 backdrop-blur-sm"
        // The wrapper defaults to `bg-white dark:bg-gray-800` and
        // `border-gray-200 dark:border-gray-700`; this panel has always been
        // slate, and `twMerge` does not resolve `dark:` variants, so both have
        // to be named explicitly. `gap-0` because the panel spaces its sections
        // with margins, and `sm:rounded-xl` because the wrapper's `sm:rounded-lg`
        // would otherwise win inside its media query.
        className="max-w-xl gap-0 rounded-xl sm:rounded-xl bg-white dark:bg-slate-900 dark:bg-slate-900 border-slate-300 dark:border-slate-700 dark:border-slate-700 shadow-2xl relative text-slate-900 dark:text-slate-100 max-h-[90vh] overflow-y-auto"
      >
        <DialogClose asChild>
          <button
            className="absolute top-4 right-4 text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white p-1 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
            aria-label="Close explainer"
          >
            <X className="w-5 h-5" />
          </button>
        </DialogClose>

        <div className="flex items-center space-x-3 mb-4">
          <div className="p-2 bg-sky-500/20 text-sky-400 rounded-lg">
            <Info className="w-6 h-6" />
          </div>
          <DialogTitle className="text-xl font-bold text-slate-900 dark:text-white">{info.title}</DialogTitle>
        </div>

        <div className="space-y-4 text-sm leading-relaxed">
          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-sky-400 uppercase tracking-wider mb-1">What This Means</h4>
            <p className="text-slate-800 dark:text-slate-200">{info.what}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-sky-400 uppercase tracking-wider mb-1">How It Is Inferred</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.howInferred}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-sky-400 uppercase tracking-wider mb-1">Why It Is Important</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.whyImportant}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-sky-400 uppercase tracking-wider mb-1">How To Interpret</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.howToInfer}</p>
          </div>

          {/* The measured box. It used to be a static string, so it read the same on every
            load and for every book; now it is read off the response, and an empty
            reading renders the explicit not-measured state instead of a
            plausible figure. */}
          <div
            data-testid="explainer-measured"
            className="bg-sky-50 dark:bg-sky-950/40 p-3 rounded-lg border border-sky-200 dark:border-sky-800/50 text-sky-900 dark:text-sky-200 text-xs font-medium"
          >
            📊 <span className="font-semibold text-sky-700 dark:text-sky-300">Measured On This Book:</span>
            {measured && measured.lines.length > 0 ? (
              <ul className="mt-1 space-y-0.5 list-disc list-inside font-mono">
                {measured.lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            ) : (
              <p className="mt-1 font-mono">
                Not measured — {measured?.reason ?? 'the route published no value for this metric'}.
              </p>
            )}
          </div>
        </div>

        <div className="mt-6 flex justify-end">
          <DialogClose asChild>
            <button
              className="px-4 py-2 bg-sky-600 hover:bg-sky-500 text-white rounded-lg font-medium text-sm transition-colors"
            >
              Got It
            </button>
          </DialogClose>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function HelpBtn({ onClick, label }: { onClick: () => void; label?: string }) {
  return (
    <button
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      className="inline-flex items-center justify-center w-4 h-4 ml-1.5 text-slate-400 hover:text-sky-400 rounded-full hover:bg-slate-100 dark:hover:bg-slate-800/60 transition-colors"
      title={label || 'Click to understand this metric'}
      aria-label={label || 'Explainer info'}
    >
      <HelpCircle className="w-3.5 h-3.5" />
    </button>
  );
}

interface RegimeData {
  as_of: string;
  current_regime: string;
  stability_pct: number;
  regime_probabilities?: Record<string, number>;
  realtime_ewma_vol?: number | null;
  realtime_parkinson_vol?: number | null;
  /**
   * One fitted HMM state.
   *
   * `ann_ret` / `ann_vol` are `null` for a state the model emitted for ZERO
   * trading days: there is no distribution to take a moment of, so the route
   * withholds rather than publishing a zero. A zero here would be
   * indistinguishable from a state that measured a flat return — the strongest
   * claim this domain allows, made with no observations behind it. `ann_ret_method`
   * is the route's own reason string for the withheld cell.
   */
  states: {
    regime: string;
    ann_ret: number | null;
    ann_vol: number | null;
    ann_ret_method?: string;
    historical_days_pct: number;
  }[];
  recent_history: { date: string; regime: string }[];
  observations: number;
  label_overrides?: { crash_veto_days: number; crash_veto_threshold: number };
  portfolio_in_current_regime?: {
    days: number;
    ann_ret: number | null;
    ann_vol: number | null;
    total_ret?: number | null;
    annualized?: boolean;
    history_coverage?: {
      effective_start: string | null;
      oldest_holding: string | null;
      covered_days: number;
      truncated: boolean;
      annualized: boolean;
      requested_start: string | null;
    } | null;
  };
}

const REGIME_STYLES: Record<string, { label: string; chip: string; dot: string; bg: string }> = {
  calm: {
    label: 'Calm',
    chip: 'bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-200 dark:border-emerald-800/60 text-emerald-700 dark:text-emerald-300',
    dot: 'bg-emerald-500',
    bg: 'bg-emerald-500/20'
  },
  bull: {
    label: 'Bull Rally',
    chip: 'bg-blue-50 dark:bg-blue-950/60 border border-blue-200 dark:border-blue-800/60 text-blue-700 dark:text-blue-300',
    dot: 'bg-blue-500',
    bg: 'bg-blue-500/20'
  },
  crisis: {
    label: 'Crisis',
    chip: 'bg-rose-50 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-800/60 text-rose-700 dark:text-rose-300',
    dot: 'bg-rose-500',
    bg: 'bg-rose-500/20'
  },
};

/**
 * `states[].ann_ret_method`, in the reader's words — the route's own definition
 * qualifier for the number beside it, and the only thing that makes an N/A
 * accountable. Same idiom as `risk-studio`'s `UNMEASURABLE_REASON_LABELS`: a
 * token with no entry here falls back to the raw token rather than to a blank,
 * so a method the backend adds later still names itself instead of vanishing.
 */
const ANN_RET_METHOD_LABELS: Record<string, string> = {
  geometric_cagr_from_compounded_state_returns:
    'geometric CAGR of the state\'s compounded returns',
  arithmetic_mean_fallback_product_negative:
    'arithmetic mean fallback — the compounded product was negative',
  no_observations: 'no observations — this state captured no trading days',
};

/** The route's method token as a reader-facing phrase, never blank. */
const annRetMethodLabel = (method: string | null | undefined): string =>
  method ? ANN_RET_METHOD_LABELS[method] ?? method : 'method not stated';

function regimeStyle(regime: string) {
  const key = regime.toLowerCase();
  return (
    REGIME_STYLES[key] ?? {
      label: regime.charAt(0).toUpperCase() + regime.slice(1),
      chip: 'bg-slate-100 dark:bg-slate-800 border border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-300',
      dot: 'bg-slate-400',
      bg: 'bg-slate-700/20'
    }
  );
}

export default function RegimePage() {
  const isProMode = useUIStore((s) => s?.experienceMode) === 'pro';
  const [data, setData] = useState<RegimeData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeExplainer, setActiveExplainer] = useState<string | null>(null);

  const fetchRegime = async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await analyticsApi.getRegime();
      setData(result);
      useUIStore.getState().updateLastUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to detect market regime');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchRegime();
  }, []);

  const fmtPct = (v: number | null | undefined, decimals = 1) =>
    v === null || v === undefined || Number.isNaN(v)
      ? 'N/A'
      : `${(v * 100).toFixed(decimals)}%`;

  const current = data ? regimeStyle(data.current_regime) : null;
  const currentState = data
    ? data.states.find(
        (st) => st.regime.toLowerCase() === data.current_regime.toLowerCase()
      ) ?? null
    : null;

  const portBlock = data?.portfolio_in_current_regime;
  const portShowTotal = portBlock?.annualized === false;
  const portRetValue = portShowTotal ? (portBlock?.total_ret ?? null) : (portBlock?.ann_ret ?? null);
  const portRetClass =
    portRetValue === null || portRetValue === undefined
      ? 'text-slate-700 dark:text-slate-300'
      : portRetValue >= 0
        ? 'text-emerald-400'
        : 'text-rose-400';

  /**
   * One measured line per published value, or none at all. Returning `[]` for an
   * unpublished value is what keeps the modal's not-measured state reachable:
   * `fmtPct` would have turned the null into a literal "N/A" line, which reads
   * as a rendered measurement rather than an absent one.
   */
  const measuredLine = (
    label: string,
    value: number | null | undefined,
    render: (value: number) => string
  ): string[] =>
    typeof value === 'number' && !Number.isNaN(value) ? [`${label} ${render(value)}`] : [];

  const stateLine = (st: RegimeData['states'][number]) =>
    `${regimeStyle(st.regime).label} return ${fmtPct(st.ann_ret, 2)} · vol ${fmtPct(
      st.ann_vol,
      2
    )}${st.ann_ret === null ? ` · ${annRetMethodLabel(st.ann_ret_method)}` : ''}`;

  /**
   * The measured reading behind each explainer, keyed by `itemKey`. Every entry
   * is read off the response this page already fetched, so the panel moves with
   * the metric instead of narrating a constant.
   */
  const measuredReadings: Record<string, MeasuredReading> = {
    current_regime: {
      lines: [
        ...(data ? [`Active state ${current?.label ?? data.current_regime}`] : []),
        ...(data ? [`as of ${data.as_of} · ${data.observations} sessions analysed`] : []),
      ],
      reason: 'the regime route has not returned a classification',
    },
    stability: {
      lines: measuredLine('Regime stability', data?.stability_pct, (v) => `${v.toFixed(1)}%`),
    },
    benchmark_vol: {
      lines: currentState ? [stateLine(currentState)] : [],
      reason: 'the active state was not found in the fitted state table',
    },
    days_in_regime: {
      lines: measuredLine(
        'Share of fitted history',
        currentState?.historical_days_pct,
        (v) => `${v.toFixed(1)}%`
      ),
    },
    // The invented per-state distribution of return and volatility that used to
    // sit here is replaced by the fitted states themselves.
    hmm_three_states: {
      lines: (data?.states ?? []).map(stateLine),
      reason: 'the regime route published no fitted states',
    },
    regime_timeline: {
      lines: data?.recent_history.length
        ? [`${data.recent_history.length} daily classifications published`]
        : [],
      reason: 'the route published no recent daily history',
    },
    portfolio_in_regime: {
      lines: [
        ...measuredLine('Overlap days', portBlock?.days, (v) => `${v}`),
        ...measuredLine(
          portShowTotal ? 'Portfolio total return' : 'Portfolio annualized return',
          portRetValue,
          (v) => fmtPct(v, 2)
        ),
        ...measuredLine('Portfolio realized vol', portBlock?.ann_vol, (v) => fmtPct(v, 2)),
      ],
      reason: 'no overlapping book history was measured inside the active regime',
    },
    regime_probabilities: {
      lines: Object.entries(data?.regime_probabilities ?? {}).map(
        ([state, probability]) => `${regimeStyle(state).label} ${fmtPct(probability / 100, 1)}`
      ),
      reason: 'the route published no posterior probabilities',
    },
    intraday_volatility: {
      lines: [
        ...measuredLine('Parkinson (intraday)', data?.realtime_parkinson_vol, (v) => fmtPct(v, 2)),
        ...measuredLine('EWMA', data?.realtime_ewma_vol, (v) => fmtPct(v, 2)),
      ],
      reason: 'the route published no real-time intraday or EWMA volatility',
    },
  };

  // Export CSV
  const handleExportCSV = () => {
    if (!data) return;
    const rows: string[] = [];
    rows.push('Daisy Risk Engine - Hidden Markov Market Regime Classification');
    rows.push(`As of Date,${data.as_of}`);
    rows.push(`Observations Analyzed,${data.observations} trading days`);
    rows.push(`Current Active Regime,${escapeCsvCell(current?.label || data.current_regime)}`);
    rows.push(`Regime Stability,${data.stability_pct.toFixed(1)}%`);
    if (data.label_overrides && data.label_overrides.crash_veto_days > 0) {
      rows.push(`Crash-Guard Relabeled Days,${data.label_overrides.crash_veto_days}`);
    }
    rows.push('');
    rows.push('HMM Latent State Parameters');
    rows.push('Regime,Annualized Return (%),Annualized Volatility (%),Share of History (%),Ann. Return Method');
    for (const st of data.states) {
      // `st.ann_ret * 100` on a null writes "0.00%" into the download — the
      // strongest number this table can print, for a state that measured
      // nothing. A downloaded file outlives the page, so the absence has to
      // travel with it.
      rows.push(
        `${escapeCsvCell(regimeStyle(st.regime).label)},${
          st.ann_ret === null ? 'N/A' : `${(st.ann_ret * 100).toFixed(2)}%`
        },${st.ann_vol === null ? 'N/A' : `${(st.ann_vol * 100).toFixed(2)}%`},${st.historical_days_pct.toFixed(1)}%,${escapeCsvCell(annRetMethodLabel(st.ann_ret_method))}`
      );
    }
    rows.push('');
    if (data.portfolio_in_current_regime) {
      rows.push('Portfolio Behavior Inside Current Regime');
      rows.push(`Overlap Days,${data.portfolio_in_current_regime.days}`);
      rows.push(`Portfolio Annualized Return,${data.portfolio_in_current_regime.ann_ret !== null && data.portfolio_in_current_regime.ann_ret !== undefined ? (data.portfolio_in_current_regime.ann_ret * 100).toFixed(2) + '%' : 'N/A (short history)'}`);
      rows.push(`Portfolio Realized Volatility,${data.portfolio_in_current_regime.ann_vol !== null && data.portfolio_in_current_regime.ann_vol !== undefined ? (data.portfolio_in_current_regime.ann_vol * 100).toFixed(2) + '%' : 'N/A'}`);
      rows.push('');
    }
    rows.push('Recent Daily Regime History (Last 120 Days)');
    rows.push('Date,Assigned Regime');
    for (const d of data.recent_history) {
      rows.push(`${escapeCsvCell(d.date)},${escapeCsvCell(regimeStyle(d.regime).label)}`);
    }

    const csvContent = 'data:text/csv;charset=utf-8,' + rows.join('\n');
    const encodedUri = encodeURI(csvContent);
    const link = document.createElement('a');
    link.setAttribute('href', encodedUri);
    link.setAttribute('download', `market_regime_${new Date().toISOString().split('T')[0]}.csv`);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };

  return (
    <div className="space-y-6">
      {/* Active Explainer Modal */}
      {activeExplainer && (
        <HelpExplainerModal
          itemKey={activeExplainer}
          measured={measuredReadings[activeExplainer] ?? null}
          onClose={() => setActiveExplainer(null)}
        />
      )}

      {/* Hero Section */}
      <div className="bg-gradient-to-r from-sky-600 via-blue-600 to-indigo-700 rounded-xl p-6 text-white shadow-xl relative overflow-hidden">
        <div className="absolute right-0 top-0 translate-x-8 -translate-y-8 w-64 h-64 bg-white/10 rounded-full blur-3xl pointer-events-none" />
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 relative z-10">
          <div>
            <div className="flex items-center space-x-3 mb-2">
              <Radar className="w-8 h-8 text-sky-200" />
              <h1 className="text-3xl font-bold tracking-tight">Market Regime</h1>
              <span className="px-3 py-0.5 rounded-full text-xs font-semibold bg-white/20 text-white backdrop-blur-sm">
                HIDDEN MARKOV MODEL
              </span>
            </div>
            <p className="text-sky-100 max-w-2xl text-sm leading-relaxed">
              3-State Gaussian Hidden Markov Model over NIFTY 50 — calm, bull rally, or crisis — and how your book behaves inside it.
            </p>
            {data && (
              <div className="flex items-center mt-3 space-x-4 text-xs text-sky-200 font-medium">
                <span className="bg-black/20 px-2.5 py-1 rounded-md border border-white/10">
                  As of <strong className="text-slate-900 dark:text-white">{data.as_of}</strong>
                </span>
                <span className="bg-black/20 px-2.5 py-1 rounded-md border border-white/10">
                  <strong className="text-slate-900 dark:text-white">{data.observations}</strong> trading days analyzed
                </span>
              </div>
            )}
          </div>
          <div className="flex items-center space-x-3 self-start sm:self-auto">
            <button
              onClick={handleExportCSV}
              disabled={!data || loading}
              className="flex items-center bg-white/20 hover:bg-white/30 rounded-xl px-3.5 py-2.5 text-xs font-semibold transition-colors border border-white/10 shadow-sm"
              title="Export Regime History to CSV"
            >
              <Download className="w-4 h-4 mr-1.5 text-sky-200" />
              Export CSV
            </button>
            <button
              onClick={fetchRegime}
              disabled={loading}
              className="bg-white/20 hover:bg-white/30 rounded-xl p-2.5 transition-colors border border-white/10 shadow-sm"
              title="Refresh Market Regime Detection"
            >
              <RefreshCw className={`w-5 h-5 ${loading ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </div>
      </div>

      {/* Error State */}
      {error && (
        <div className="bg-rose-50 dark:bg-rose-950/30 border border-rose-200 dark:border-rose-800/50 rounded-xl p-4 text-rose-800 dark:text-rose-200 text-sm flex items-center justify-between">
          <div className="flex items-center space-x-3">
            <AlertTriangle className="w-5 h-5 text-rose-400 shrink-0" />
            <div>
              <h4 className="font-semibold text-rose-800 dark:text-rose-300">Regime detection failed</h4>
              <p className="text-xs text-rose-400 mt-0.5">{error}</p>
            </div>
          </div>
          <button
            onClick={fetchRegime}
            className="px-3 py-1.5 bg-rose-600 hover:bg-rose-500 dark:bg-rose-900/60 dark:hover:bg-rose-800 rounded-lg text-xs font-semibold text-white dark:text-rose-100 transition-colors"
          >
            Try Again
          </button>
        </div>
      )}

      {/* Loading State */}
      {loading && !data && (
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-8 text-center space-y-3">
          <RefreshCw className="w-8 h-8 text-sky-400 animate-spin mx-auto" />
          <h3 className="text-base font-semibold text-slate-900 dark:text-white">Classifying NIFTY Market Regimes...</h3>
          <p className="text-xs text-slate-400">
            Fitting a three-state Gaussian Hidden Markov Model over benchmark return distributions and rolling volatility.
          </p>
        </div>
      )}

      {/* Main Content */}
      {data && current && (
        <>
          {/* Current Regime Headline Metrics */}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <div className="relative group">
              <MetricCard title="Current Regime" value={current.label} icon={Radar} helpKey="hmm_regime" />
              <div className="absolute bottom-4 right-4 z-10">
                <HelpBtn onClick={() => setActiveExplainer('current_regime')} />
              </div>
            </div>

            <div className="relative group">
              <MetricCard
                title="Stability"
                value={`${data.stability_pct.toFixed(1)}%`}
                icon={Gauge}
              />
              <div className="absolute bottom-4 right-4 z-10">
                <HelpBtn onClick={() => setActiveExplainer('stability')} />
              </div>
            </div>

            <div className="relative group">
              <MetricCard
                title="Benchmark Vol (this regime)"
                value={currentState ? fmtPct(currentState.ann_vol) : 'N/A'}
                icon={Waves}
              />
              <div className="absolute bottom-4 right-4 z-10">
                <HelpBtn onClick={() => setActiveExplainer('benchmark_vol')} />
              </div>
            </div>

            <div className="relative group">
              <MetricCard
                title="Days in Regime (hist.)"
                value={currentState ? `${currentState.historical_days_pct.toFixed(0)}%` : 'N/A'}
                icon={CalendarRange}
              />
              <div className="absolute bottom-4 right-4 z-10">
                <HelpBtn onClick={() => setActiveExplainer('days_in_regime')} />
              </div>
            </div>
          </div>

          {/* Real-Time Regime Probabilities & Intraday Volatility Diagnostics */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            {/* 1. Real-Time Posterior Probabilities Bar */}
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-sm flex flex-col justify-between">
              <div>
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center space-x-2">
                    <Zap className="w-5 h-5 text-sky-400" />
                    <h3 className="text-base font-bold text-slate-900 dark:text-white">Real-Time Posterior Probability Distribution</h3>
                    <HelpBtn onClick={() => setActiveExplainer('regime_probabilities')} />
                  </div>
                  <span className="text-xs px-2.5 py-0.5 rounded-full bg-sky-50 dark:bg-sky-950/60 border border-sky-200 dark:border-sky-800/60 text-sky-700 dark:text-sky-300 font-mono">
                    Bayesian State Vector
                  </span>
                </div>
                <p className="text-xs text-slate-400 mb-4">
                  Continuous probability distribution across all 3 market states for today's trading session.
                </p>

                {data.regime_probabilities && Object.keys(data.regime_probabilities).length > 0 && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between text-xs font-mono">
                      {Object.entries(data.regime_probabilities).map(([stateKey, val]) => {
                        const st = regimeStyle(stateKey);
                        return (
                          <span key={stateKey} className="text-slate-700 dark:text-slate-300 flex items-center">
                            <span className={`w-2 h-2 rounded-full mr-1.5 ${st.dot}`} />
                            {st.label}: <strong className="ml-1 text-slate-900 dark:text-white">{val}%</strong>
                          </span>
                        );
                      })}
                    </div>

                    <div className="w-full bg-slate-50 dark:bg-slate-950 rounded-full h-3 overflow-hidden flex border border-slate-200 dark:border-slate-800">
                      {Object.entries(data.regime_probabilities).map(([stateKey, val]) => {
                        const st = regimeStyle(stateKey);
                        return (
                          <div
                            key={stateKey}
                            className={`transition-all duration-500 ${st.dot}`}
                            style={{ width: `${val}%` }}
                            title={`${st.label}: ${val}%`}
                          />
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>
              <div className="mt-4 pt-3 border-t border-slate-200 dark:border-slate-800 flex items-center space-x-2 text-xs text-slate-400">
                <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
                <span>Provides early-warning detection if crisis probability starts climbing before a discrete regime shift.</span>
              </div>
            </div>

            {/* 2. Intraday Parkinson vs EWMA Volatility */}
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-sm flex flex-col justify-between">
              <div>
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center space-x-2">
                    <Waves className="w-5 h-5 text-indigo-400" />
                    <h3 className="text-base font-bold text-slate-900 dark:text-white">Intraday Range (Parkinson) vs EWMA Vol</h3>
                    <HelpBtn onClick={() => setActiveExplainer('intraday_volatility')} />
                  </div>
                  <span className="text-xs px-2.5 py-0.5 rounded-full bg-indigo-50 dark:bg-indigo-950/60 border border-indigo-200 dark:border-indigo-800/60 text-indigo-700 dark:text-indigo-300 font-mono">
                    High-Low Range vs Close
                  </span>
                </div>
                <p className="text-xs text-slate-400 mb-4">
                  Evaluates true intraday High-Low price swings alongside fast-decay exponential volatility.
                </p>

                <div className="grid grid-cols-2 gap-3">
                  <div className="p-3 bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg">
                    <p className="text-xs text-slate-400 font-semibold mb-1">Parkinson Range Vol</p>
                    <p className="text-lg font-bold text-indigo-700 dark:text-indigo-300 font-mono tabular-nums">
                      {fmtPct(data.realtime_parkinson_vol)}
                    </p>
                    <p className="text-[10px] text-slate-400 mt-0.5">Captures intraday high-low swings</p>
                  </div>
                  <div className="p-3 bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg">
                    <p className="text-xs text-slate-400 font-semibold mb-1">Fast EWMA Vol (10D)</p>
                    <p className="text-lg font-bold text-sky-700 dark:text-sky-300 font-mono tabular-nums">
                      {fmtPct(data.realtime_ewma_vol)}
                    </p>
                    <p className="text-[10px] text-slate-400 mt-0.5">3x faster reaction than 21D rolling</p>
                  </div>
                </div>
              </div>
              <div className="mt-4 pt-3 border-t border-slate-200 dark:border-slate-800 flex items-center space-x-2 text-xs text-slate-400">
                <Info className="w-4 h-4 text-sky-400 shrink-0" />
                <span>Incorporates high-low volatility directly into regime classification to prevent close-to-close blindness.</span>
              </div>
            </div>
          </div>

          {/* HMM State Table */}
          <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl shadow-sm overflow-hidden">
            <div className="p-5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
              <div className="flex items-center space-x-2">
                <Sliders className="w-5 h-5 text-sky-400" />
                <h3 className="text-base font-bold text-slate-900 dark:text-white">The Three States the Model Found</h3>
                <HelpBtn onClick={() => setActiveExplainer('hmm_three_states')} />
              </div>
              <span className="text-xs px-2.5 py-0.5 rounded-full bg-sky-50 dark:bg-sky-950/60 border border-sky-200 dark:border-sky-800/60 text-sky-700 dark:text-sky-300 font-mono">
                Gaussian HMM
              </span>
            </div>

            <div className="overflow-x-auto">
              <table className="min-w-full tabular-nums text-xs">
                <thead className="bg-slate-50/90 dark:bg-slate-950/80 border-b border-slate-200 dark:border-slate-800">
                  <tr>
                    {['REGIME', 'ANNUALIZED RETURN', 'ANNUALIZED VOLATILITY', 'SHARE OF HISTORY'].map((h) => (
                      <th
                        key={h}
                        className="px-5 py-3 text-left font-semibold text-slate-400 uppercase tracking-wider"
                      >
                        {h}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
                  {data.states.map((state) => {
                    const style = regimeStyle(state.regime);
                    const isCurrent =
                      state.regime.toLowerCase() === data.current_regime.toLowerCase();
                    return (
                      <tr
                        key={state.regime}
                        className={`transition-colors ${
                          isCurrent
                            ? 'bg-sky-50 dark:bg-sky-950/30 font-medium'
                            : 'hover:bg-slate-100/80 dark:hover:bg-slate-800/40'
                        }`}
                      >
                        <td className="px-5 py-3.5">
                          <span
                            className={`inline-flex items-center px-2.5 py-1 rounded-full text-xs font-semibold ${style.chip}`}
                          >
                            <span className={`w-1.5 h-1.5 rounded-full mr-1.5 ${style.dot}`} />
                            {style.label}
                            {isCurrent && (
                              <span className="ml-1.5 font-bold text-slate-900 dark:text-white tracking-wider">· now</span>
                            )}
                          </span>
                        </td>
                        <td className={`px-5 py-3.5 text-sm font-mono font-semibold ${
                          // `null >= 0` is TRUE, so an unmeasured state would
                          // otherwise take the green "a good return" colour on
                          // top of its N/A. Colour is a claim; gate it on the
                          // measurement.
                          state.ann_ret === null
                            ? 'text-slate-400'
                            : state.ann_ret >= 0
                              ? 'text-emerald-400'
                              : 'text-rose-400'
                        }`}>
                          {fmtPct(state.ann_ret)}
                          {state.ann_ret === null && (
                            <span
                              className="block text-[10px] font-normal text-slate-500"
                              title={annRetMethodLabel(state.ann_ret_method)}
                            >
                              {annRetMethodLabel(state.ann_ret_method)}
                            </span>
                          )}
                        </td>
                        <td className="px-5 py-3.5 text-sm font-mono text-slate-800 dark:text-slate-200">
                          {fmtPct(state.ann_vol)}
                        </td>
                        <td className="px-5 py-3.5 text-sm font-mono text-slate-700 dark:text-slate-300">
                          {state.historical_days_pct.toFixed(0)}%
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>

          {/* Recent Regime Timeline */}
          {data.recent_history.length > 0 && (
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 shadow-sm">
              <div className="flex items-center justify-between mb-2">
                <div className="flex items-center space-x-2">
                  <History className="w-5 h-5 text-sky-400" />
                  <h3 className="text-base font-bold text-slate-900 dark:text-white">Last {data.recent_history.length} Trading Days</h3>
                  <HelpBtn onClick={() => setActiveExplainer('regime_timeline')} />
                </div>
                <div className="flex items-center space-x-3 text-xs">
                  <div className="flex items-center space-x-1">
                    <span className="w-2.5 h-2.5 rounded-full bg-emerald-500" />
                    <span className="text-slate-700 dark:text-slate-300">Calm</span>
                  </div>
                  <div className="flex items-center space-x-1">
                    <span className="w-2.5 h-2.5 rounded-full bg-blue-500" />
                    <span className="text-slate-700 dark:text-slate-300">Bull</span>
                  </div>
                  <div className="flex items-center space-x-1">
                    <span className="w-2.5 h-2.5 rounded-full bg-rose-500" />
                    <span className="text-slate-700 dark:text-slate-300">Crisis</span>
                  </div>
                </div>
              </div>
              <p className="text-xs text-slate-400 mb-4">
                One segment per trading day, colored by the posterior regime assigned by the Viterbi sequence.
              </p>
              <div className="flex gap-[2px] h-10 p-1 bg-slate-50/90 dark:bg-slate-950/80 rounded-lg border border-slate-200 dark:border-slate-800" role="img" aria-label="Daily regime timeline">
                {data.recent_history.map((day, i) => {
                  const style = regimeStyle(day.regime);
                  return (
                    <div
                      key={`${day.date}-${i}`}
                      className={`flex-1 min-w-[2.5px] rounded-sm transition-all hover:scale-y-110 ${style.dot}`}
                      title={`${day.date}: ${style.label}`}
                    />
                  );
                })}
              </div>
              <div className="flex justify-between text-xs text-slate-400 mt-2 font-mono tabular-nums">
                <span>{data.recent_history[0].date}</span>
                <span>{data.recent_history[data.recent_history.length - 1].date}</span>
              </div>
              {data.label_overrides && data.label_overrides.crash_veto_days > 0 && (
                <p className="flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300/90 mt-3">
                  <ShieldAlert className="w-3.5 h-3.5 shrink-0" />
                  <span>
                    Crash guard active: {data.label_overrides.crash_veto_days} day
                    {data.label_overrides.crash_veto_days !== 1 ? 's' : ''} with trailing
                    21-day return below {(data.label_overrides.crash_veto_threshold * 100).toFixed(0)}%{' '}
                    {data.label_overrides.crash_veto_days !== 1 ? 'were' : 'was'} relabeled to Crisis.
                  </span>
                </p>
              )}
            </div>
          )}

          {/* Portfolio in Current Regime */}
          <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 shadow-sm">
            <div className="flex items-center space-x-2 mb-4">
              <TrendingUp className="w-5 h-5 text-emerald-400" />
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 w-full">
                <h3 className="text-base font-bold text-slate-900 dark:text-white">Your Portfolio Inside This Regime</h3>
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <Link
                    href="/dashboard/stress-testing"
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-sky-600 hover:bg-sky-500 text-white font-semibold transition-colors"
                  >
                    <span>Run Downside Stress Test</span>
                  </Link>
                  <Link
                    href="/dashboard/volatility-sizing"
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
                  >
                    <span>Vol-Targeted Sizes</span>
                  </Link>
                  <Link
                    href="/dashboard/optimize"
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
                  >
                    <span>Check Drift &amp; Rebalance</span>
                  </Link>
                  <Link
                    href="/dashboard/action-center"
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
                  >
                    <span>Action Center</span>
                  </Link>
                </div>
              </div>
              {!isProMode && <span className="sr-only">Simple mode active</span>}
              <HelpBtn onClick={() => setActiveExplainer('portfolio_in_regime')} />
            </div>
            {data.portfolio_in_current_regime ? (
              <>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-6 p-4 rounded-xl bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800">
                <div>
                  <p className="text-xs uppercase font-semibold tracking-wider text-slate-400 mb-1">
                    Overlap Days
                  </p>
                  <p className="text-2xl font-bold text-slate-900 dark:text-white font-mono tabular-nums">
                    {data.portfolio_in_current_regime.days}
                  </p>
                </div>
                <div>
                  <p className="text-xs uppercase font-semibold tracking-wider text-slate-400 mb-1">
                    {portShowTotal
                      ? `Your Total Return (${portBlock?.days ?? 0}d)`
                      : 'Your Annualized Return'}
                  </p>
                  <p className={`text-2xl font-bold font-mono tabular-nums ${portRetClass}`}>
                    {fmtPct(portRetValue)}
                  </p>
                </div>
                <div>
                  <p className="text-xs uppercase font-semibold tracking-wider text-slate-400 mb-1">
                    Your Annualized Volatility
                  </p>
                  <p className="text-2xl font-bold text-slate-900 dark:text-white font-mono tabular-nums">
                    {fmtPct(data.portfolio_in_current_regime.ann_vol)}
                  </p>
                </div>
              </div>
              {data.portfolio_in_current_regime.history_coverage?.truncated && (
                <p className="text-xs text-slate-400 mt-3">
                  Based on {data.portfolio_in_current_regime.history_coverage.covered_days} days
                  of actual holding history
                  {data.portfolio_in_current_regime.history_coverage.oldest_holding
                    ? ` since ${data.portfolio_in_current_regime.history_coverage.oldest_holding}`
                    : ''}
                  ; pre-import history excluded.
                </p>
              )}
              </>
            ) : (
              <p className="text-xs text-slate-400">
                Add holdings to your portfolio to see how your book historically behaves in{' '}
                {current.label.toLowerCase()} conditions.
              </p>
            )}
          </div>
        </>
      )}
    </div>
  );
}

