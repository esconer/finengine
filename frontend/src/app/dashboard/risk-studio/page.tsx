'use client';

import React, { useState, useEffect, useMemo } from 'react';
import Link from 'next/link';
import { LoadingState } from '@/components/ui/LoadingState';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricHelp } from '@/components/ui/MetricHelp';
import {
  Dialog,
  DialogContent,
  DialogClose,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  SectionProvenance,
  sectionCoverage,
} from '@/components/provenance/SectionProvenance';
import apiClient, { type TailCorrMethod } from '@/lib/api';
import { useUIStore } from '@/lib/store';
import { escapeCsvCell } from '@/lib/utils';
import {
  ShieldAlert,
  TrendingUp,
  Activity,
  Layers,
  Flame,
  AlertTriangle,
  RefreshCw,
  Info,
  CheckCircle2,
  Download,
  HelpCircle,
  X,
  Scale,
  Percent,
  Sliders,
  Sparkles
} from 'lucide-react';

import {
  ResponsiveContainer,
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  CartesianGrid,
  Cell,
  LineChart,
  Line,
  Legend
} from 'recharts';

/**
 * Educational copy ONLY.
 *
 * There is deliberately no per-metric benchmark field. The one it replaced on
 * this page already carried an `e.g.` prefix, but an `e.g.` prefix is still a
 * string constant: identical for every book, on every load, and measured from
 * nothing. Two of its siblings went further and named real holdings beside a
 * fabricated attribution. A reading that depends on the response is rendered by
 * {@link HelpExplainerModal}'s `measured` prop instead, and a metric the routes
 * do not publish says so.
 */
interface ExplainerContent {
  title: string;
  what: string;
  howInferred: string;
  whyImportant: string;
  howToInfer: string;
}

const EXPLAINERS: Record<string, ExplainerContent> = {
  portfolio_volatility: {
    title: 'Annualized Portfolio Volatility (σ_p)',
    what: 'The annualized standard deviation of daily portfolio returns, reflecting overall day-to-day fluctuation magnitude.',
    howInferred: 'Computed as σ_p = √(w^T Σ w) × √252 using the full empirical covariance matrix of constituent returns.',
    whyImportant: 'The cornerstone metric for asset pricing, Sharpe ratios, and standard risk budgeting.',
    howToInfer: 'The measured figure is one standard deviation of annualized daily return — the band the book is expected to occupy within a year.'
  },
  evt_pot_var_99: {
    title: '99% EVT-POT Value at Risk (1-Day)',
    what: 'Extreme Value Theory (EVT) Peaks-Over-Threshold (POT) 1-day maximum loss expected at the 99% statistical confidence level.',
    howInferred: 'Fits a Generalized Pareto Distribution (GPD) over losses exceeding the 95th percentile threshold u: VaR_99 = u + (β/ξ)[((N/N_u)(1 - 0.99))^(-ξ) - 1].',
    whyImportant: 'Gaussian normal distribution models severely underestimate fat-tail crashes; EVT explicitly models fat-tailed extreme events.',
    howToInfer: 'A negative figure is the loss floor reached or exceeded on roughly 1 session in 100 — it is a tail quantile, not an average day.'
  },
  evt_pot_es_99: {
    title: '99% EVT Expected Shortfall / CVaR',
    what: 'The conditional average expected loss on days when portfolio losses breach the 99% EVT VaR threshold.',
    howInferred: 'Calculated as ES_99 = (VaR_99 / (1 - ξ)) + ((β - ξ u) / (1 - ξ)) from the fitted Generalized Pareto Distribution.',
    whyImportant: 'Answers the critical crisis question: "If a 1-in-100 day crash occurs, how deep will the average loss actually be?"',
    howToInfer: 'It is at least as severe as VaR by construction: the average loss on the days that breach VaR, so it sizes the crash rather than its trigger.'
  },
  correlation_regime: {
    title: 'Rolling Pairwise Correlation Regime',
    what: 'Real-time diagnostic indicating whether portfolio assets are co-moving normally or experiencing liquidity breakdown contagion.',
    howInferred: 'Calculates the average 60-day rolling pairwise correlation across all holding pairs and compares it to the historical 90th percentile threshold.',
    whyImportant: 'During market-wide panics, cross-asset correlations spike toward +1.0, destroying diversification benefits.',
    howToInfer: 'Read the measured average against the measured 90th-percentile threshold below it: below the threshold the book is still diversifying, above it it is not.'
  },
  euler_tail_share: {
    title: 'Euler Volatility vs Tail Loss Attribution',
    what: 'Side-by-side grouped comparison showing each stock\'s contribution to routine volatility (Blue) versus crisis tail losses (Red).',
    howInferred: 'Euler volatility shares derived from w_i(Σ w)_i / σ_p; Tail CVaR shares derived from mean loss on worst 5% days scaled by weight.',
    whyImportant: 'Identifies positions that seem safe day-to-day but become dominant loss drivers during steep market downturns.',
    howToInfer: 'Where a position\'s tail share sits far above its volatility share, it is calm in normal markets and a dominant loss driver in crashes.'
  },
  copula_tail_dependence: {
    title: 'Bivariate Student-t Copula Lower-Tail Dependence (λL)',
    what: 'Statistical coefficient measuring the joint probability of two assets crashing simultaneously during extreme market tail events.',
    howInferred: 'Derived from bivariate Student-t Copula parameter estimation: λL = 2 t_{ν+1}(-√(((ν+1)(1-ρ))/(1+ρ))).',
    whyImportant: 'Standard Pearson correlation measures linear comovement around the mean; Copula tail dependence captures non-linear joint crash risk.',
    howToInfer: 'A λL well above zero means the pair\'s crashes coincide in the tail. Cells above 0.25 are highlighted; a withheld cell is N/A, not zero.'
  },
  volatility_cones: {
    title: 'Volatility Term Structure & Quantile Cones',
    what: 'Multi-tenor volatility distribution envelope plotting current realized volatility against the historical min/max envelope with quartile bands and a forward GARCH forecast.',
    howInferred: 'Calculates rolling historical annualized volatilities across 10D, 21D, 63D, 126D, and 252D windows and overlays the forward GARCH projection.',
    whyImportant: 'Shows whether current portfolio volatility is compressed (mean-reversion upside) or elevated (mean-reversion downside) relative to history.',
    howToInfer: 'If current realized volatility sits near the Min boundary, volatility is historically subdued; if near the Max, it is elevated.'
  },
  correlation_stability: {
    title: '60-Day Rolling Correlation Stability Gauge',
    what: 'Continuous monitoring gauge tracking average cross-holding correlation against systemic contagion thresholds.',
    howInferred: 'Evaluates (∑_{i<j} Corr_{60D}(R_i, R_j)) / (N(N-1)/2) relative to the historical 90th percentile threshold this route measures.',
    whyImportant: 'Protects the portfolio from "diversification illusion" where uncorrelated assets suddenly synchronize during market panics.',
    howToInfer: 'A measured average far below the measured threshold means the diversification is real rather than an artefact of a calm sample.'
  },
  gpd_parameters: {
    title: 'Generalized Pareto Distribution (GPD) Shape & Scale',
    what: 'The governing parameters of the EVT Peaks-Over-Threshold tail distribution fit.',
    howInferred: 'Maximum likelihood parameter estimation over tail exceedances: Shape (ξ) dictates tail heaviness; Scale (β) dictates spread.',
    whyImportant: 'A negative or fat-tailed shape parameter confirms that extreme events follow power-law behavior rather than a thin Gaussian bell curve.',
    howToInfer: 'Fat Tailed: Yes validates that tail stop-losses must use EVT-POT rather than standard Gaussian normal metrics.'
  }
};

/**
 * The measured reading for THIS book, keyed by the same `itemKey` a
 * {@link HelpBtn} carries. Every entry is computed from the response the page
 * already holds, so the panel moves with the metric. An EMPTY line list is the
 * not-measured state and is rendered as one — never backfilled.
 */
type MeasuredReading = {
  lines: string[];
  reason?: string;
};

/**
 * The engine's own reasons for withholding a lower-tail coefficient, in the
 * reader's words. Same idiom as `MarginalImpactPanel`'s `STATE_LABEL`: a token
 * with no entry here falls back to the raw token rather than to a blank, so a
 * reason the backend adds later still names itself instead of vanishing. These
 * strings are what makes an N/A cell accountable — the reason travels from
 * `TailRiskService` with the payload precisely so it can be shown.
 */
const UNMEASURABLE_REASON_LABELS: Record<string, string> = {
  zero_dispersion_leg:
    'one leg has no dispersion (a frozen or single-row series), so its correlation is undefined',
  marginal_t_fit_failed:
    'the marginal Student-t fit failed, so λL has no degrees of freedom to use',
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
          <div className="p-2 bg-indigo-500/20 text-indigo-400 rounded-lg">
            <Info className="w-6 h-6" />
          </div>
          <DialogTitle className="text-xl font-bold text-slate-900 dark:text-white">{info.title}</DialogTitle>
        </div>

        <div className="space-y-4 text-sm leading-relaxed">
          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-indigo-400 uppercase tracking-wider mb-1">What This Means</h4>
            <p className="text-slate-800 dark:text-slate-200">{info.what}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-indigo-400 uppercase tracking-wider mb-1">How It Is Inferred</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.howInferred}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-indigo-400 uppercase tracking-wider mb-1">Why It Is Important</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.whyImportant}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-indigo-400 uppercase tracking-wider mb-1">How To Interpret</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.howToInfer}</p>
          </div>

          {/* The measured box. It used to be a static string, so it read the same on every
            load and for every book; now it is read off the response, and an empty
            reading renders the explicit not-measured state instead of a
            plausible figure. */}
          <div
            data-testid="explainer-measured"
            className="bg-indigo-50 dark:bg-indigo-950/40 p-3 rounded-lg border border-indigo-200 dark:border-indigo-800/50 text-indigo-900 dark:text-indigo-200 text-xs font-medium"
          >
            📊 <span className="font-semibold text-indigo-700 dark:text-indigo-300">Measured On This Book:</span>
            {measured && measured.lines.length > 0 ? (
              <ul className="mt-1 space-y-0.5 list-disc list-inside font-mono">
                {measured.lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            ) : (
              <p className="mt-1 font-mono">
                Not measured — {measured?.reason ?? 'no component route published a value for this metric'}.
              </p>
            )}
          </div>
        </div>

        <div className="mt-6 flex justify-end">
          <DialogClose asChild>
            <button
              className="px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white rounded-lg font-medium text-sm transition-colors"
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
      className="inline-flex items-center justify-center w-4 h-4 ml-1.5 text-slate-400 hover:text-indigo-400 rounded-full hover:bg-slate-100 dark:hover:bg-slate-800/60 transition-colors"
      title={label || 'Click to understand this metric'}
      aria-label={label || 'Explainer info'}
    >
      <HelpCircle className="w-3.5 h-3.5" />
    </button>
  );
}

export default function RiskStudioPage() {
  const experienceMode = useUIStore((s) => s?.experienceMode);
  const isProMode = experienceMode === 'pro';
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [tailUpdating, setTailUpdating] = useState(false);
  const [corrMethod, setCorrMethod] = useState<TailCorrMethod>('pearson');
  const [error, setError] = useState<string | null>(null);
  const [activeExplainer, setActiveExplainer] = useState<string | null>(null);

  const [riskContribution, setRiskContribution] = useState<any>(null);
  const [tailRisk, setTailRisk] = useState<any>(null);
  const [volCone, setVolCone] = useState<any>(null);
  const [correlation, setCorrelation] = useState<any>(null);

  // Risk Studio is a COMPOSITE of four endpoints, and it is only as fresh as
  // its STALEST leg — the rule the backend's exporter applies to every
  // composite (`COMPOSITE_AS_OF_SEMANTICS = "oldest_component_observation"`).
  // Taking the newest date here would date the whole studio off whichever leg
  // happened to be freshest, which is exactly the claim the composite rule
  // forbids. The legs publish their freshness under different field names, so
  // each contributes the field its own route declares.
  const componentDates = [
    riskContribution?.latest_observation_date,
    tailRisk?.as_of,
    volCone?.latest_observation_date ?? volCone?.as_of,
    correlation?.as_of,
  ].filter((value): value is string => typeof value === 'string' && value.trim().length > 0);
  const oldestComponentDate = componentDates.length
    ? componentDates.reduce((oldest, current) => (current < oldest ? current : oldest))
    : null;
  const legsReportingFreshness = componentDates.length;

  const fetchData = async (methodOverride?: TailCorrMethod) => {
    try {
      setError(null);
      const activeMethod = methodOverride ?? corrMethod;
      const tailRequest =
        activeMethod === 'kendall'
          ? apiClient.get('/analytics/tail-dependence', { params: { corr_method: 'kendall' } })
          : apiClient.get('/analytics/tail-dependence');
      const [rcRes, trRes, vcRes, corrRes] = await Promise.allSettled([
        apiClient.get('/analytics/risk-contribution'),
        tailRequest,
        apiClient.get('/analytics/vol-cone'),
        apiClient.get('/analytics/correlation-stability')
      ]);

      const results = [rcRes, trRes, vcRes, corrRes];
      const rejectedCount = results.filter(r => r.status === 'rejected').length;
      if (rejectedCount === results.length) {
        setError('Failed to load Risk Studio analytics');
      } else if (rejectedCount > 0) {
        console.warn(`Partial Risk Studio failure: ${rejectedCount} endpoints were unreachable.`);
      }

      if (rcRes.status === 'fulfilled') setRiskContribution(rcRes.value.data);
      if (trRes.status === 'fulfilled') setTailRisk(trRes.value.data);
      if (vcRes.status === 'fulfilled') setVolCone(vcRes.value.data);
      if (corrRes.status === 'fulfilled') setCorrelation(corrRes.value.data);
    } catch (err: any) {
      setError(err.message || 'Failed to load Risk Studio analytics');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  };

  useEffect(() => {
    fetchData();
  }, []);

  const handleRefresh = () => {
    setRefreshing(true);
    fetchData();
  };

  const handleCorrMethodChange = async (nextMethod: TailCorrMethod) => {
    if (nextMethod === corrMethod) return;
    setCorrMethod(nextMethod);
    setTailUpdating(true);
    try {
      const res = await apiClient.get('/analytics/tail-dependence', {
        params: { corr_method: nextMethod },
      });
      setTailRisk(res.data);
    } catch (err) {
      console.warn('Failed to update tail-dependence correlation method:', err);
    } finally {
      setTailUpdating(false);
    }
  };

  // Format helpers — API contract is fractions; null/undefined → em dash, never scaled guesses
  const fmtPct = (val: number | undefined | null) => {
    if (val === undefined || val === null || isNaN(val)) return '—';
    return `${(val * 100).toFixed(2)}%`;
  };

  // Null-aware correlation regime values (never substitute plausible constants)
  const corrAvg = correlation?.current_avg_correlation ?? null;
  const corrThreshold = correlation?.historical_threshold_90th ?? correlation?.percentile_90_threshold ?? null;
  // Unknown fat-tail conclusion stays unknown — never coerced to "No"
  const fatTailed: boolean | null = tailRisk?.is_fat_tailed ?? tailRisk?.gpd_parameters?.is_fat_tailed ?? null;

  // Prepare Euler Chart Data — BOTH shares stay null when that model's
  // attribution is absent. `volShare || 0` claimed a holding with no measured
  // volatility share contributed exactly 0% of portfolio risk, which is a
  // fabricated position in the bar chart and in the CSV.
  const eulerPositions = useMemo(() =>
    riskContribution?.positions?.volatility
      ? Object.entries(riskContribution.positions.volatility).map(([ticker, volShare]: [string, any]) => ({
          ticker: ticker.replace('.NS', '').replace('.BO', ''),
          fullTicker: ticker,
          vol_contrib: volShare != null
            ? +(volShare * 100).toFixed(1)
            : null,
          cvar_contrib: riskContribution.positions.cvar_tail?.[ticker] != null
            ? +((riskContribution.positions.cvar_tail[ticker]) * 100).toFixed(1)
            : null
        }))
      : [],
    [riskContribution]);
  const hasCvarTail = eulerPositions.some(p => p.cvar_contrib != null);

  const sectorRollup = riskContribution?.sector_rollup?.volatility || riskContribution?.sector_vol_shares;
  const copulaTickers: string[] = Array.isArray(tailRisk?.tail_dependence_matrix?.tickers)
    ? tailRisk.tail_dependence_matrix.tickers
    : Array.isArray(tailRisk?.tickers)
      ? tailRisk.tickers
      : [];
  // `null` is a MEANINGFUL cell value here, not an absent array: the endpoint
  // withholds the λL of a pair it could not measure rather than publishing a
  // number for it. Typing this as `number[][]` is what licensed the per-cell
  // `?? 0.0` below to read a refusal as a measurement — and 0.0 is the
  // STRONGEST claim this domain allows ("these two never crash together"),
  // which is the opposite of unknown.
  const copulaMatrix: (number | null)[][] = Array.isArray(tailRisk?.tail_dependence_matrix?.matrix)
    ? tailRisk.tail_dependence_matrix.matrix
    : Array.isArray(tailRisk?.matrix)
      ? tailRisk.matrix
      : [];

  // Why each cell was withheld, as the endpoint states it. A withheld pair is
  // (correctly) absent from `high_tail_risk_pairs`, which filters on
  // `lower_tail_lambda >= 0.20` and has no lambda to compare — so this is the
  // only place the cause is ever published, and an N/A the reader cannot
  // account for is one they will read as a bug.
  const unmeasurablePairs: { pair: string[]; reason: string | null }[] = (
    (Array.isArray(tailRisk?.tail_dependence_matrix?.unmeasurable_pairs)
      ? tailRisk.tail_dependence_matrix.unmeasurable_pairs
      : Array.isArray(tailRisk?.unmeasurable_pairs)
        ? tailRisk.unmeasurable_pairs
        : []) as any[]
  )
    // The pair is what makes the cell accountable, so an entry without a
    // 2-ticker pair is not a withheld pair at all. A missing REASON is kept:
    // dropping it would silently under-count the withheld pairs, which is the
    // same erasure the N/A exists to stop.
    .filter((entry: any) => Array.isArray(entry?.pair) && entry.pair.length === 2)
    .map((entry: any) => ({
      pair: entry.pair as string[],
      reason: typeof entry.reason === 'string' ? entry.reason : null,
    }));

  // `—` when the payload states no reason: this file's own absent-value marker
  // (`fmtPct`, the fat-tail flag, the GPD shape), rather than a blank or a word
  // this page invented.
  const reasonLabel = (reason: string | null) =>
    (reason ? UNMEASURABLE_REASON_LABELS[reason] ?? reason : '—');

  /** The withheld reason for one CELL, or null when that pair was measured. */
  const unmeasurableReasonFor = (a: string, b: string): string | null => {
    const hit = unmeasurablePairs.find(
      ({ pair }) => (pair[0] === a && pair[1] === b) || (pair[0] === b && pair[1] === a)
    );
    return hit?.reason ?? null;
  };

  // Prepare Vol Cone Chart Data — null quantiles stay undefined (gaps), never 0
  const coneChartData = useMemo(() => {
    if (!Array.isArray(volCone?.windows)) return [];
    const garchVol = volCone?.current_forecast?.annualized_vol;
    const pct = (v: unknown) => (v != null ? +(Number(v) * 100).toFixed(1) : undefined);
    return volCone.windows.map((w: any) => ({
      window: `${w.window_days}D`,
      min: pct(w.min),
      p25: pct(w.p25),
      median: pct(w.median),
      p75: pct(w.p75),
      max: pct(w.max),
      realized: pct(w.current_realized),
      garch: pct(garchVol),
      insufficient_data: w.insufficient_data === true
    }));
  }, [volCone]);
  const volConeAllInsufficient =
    coneChartData.length > 0 && coneChartData.every((w: any) => w.insufficient_data);

  /**
   * One measured line per published value, or none at all. Returning `[]` for an
   * unpublished value is what keeps the modal's not-measured state reachable:
   * `fmtPct` would have turned the absent value into a literal "—" line, which
   * reads as a rendered measurement rather than an absent one.
   */
  const measuredLine = (
    label: string,
    value: unknown,
    render: (value: number) => string
  ): string[] =>
    typeof value === 'number' && Number.isFinite(value)
      ? [`${label} ${render(value)}`]
      : [];

  // The two Euler legs, largest first, as the panel reports them. Both stay out
  // when neither model published a share — same rule as the bar chart's nulls.
  const topEulerLines = eulerPositions
    .filter((p) => p.vol_contrib != null || p.cvar_contrib != null)
    .slice(0, 3)
    .map(
      (p) =>
        `${p.ticker} vol ${p.vol_contrib != null ? `${p.vol_contrib}%` : 'N/A'} · tail ${
          p.cvar_contrib != null ? `${p.cvar_contrib}%` : 'N/A'
        }`
    );

  // The highest MEASURED off-diagonal λL. A withheld cell stays out of the
  // comparison entirely: ranking it would treat "not measured" as a value.
  const strongestTailDependence = (() => {
    let best: { pair: string; lambda: number } | null = null;
    for (let r = 0; r < copulaTickers.length; r++) {
      for (let c = r + 1; c < copulaTickers.length; c++) {
        const measured = copulaMatrix[r]?.[c];
        if (typeof measured !== 'number' || !Number.isFinite(measured)) continue;
        if (!best || measured > best.lambda) {
          best = { pair: `${copulaTickers[r]} / ${copulaTickers[c]}`, lambda: measured };
        }
      }
    }
    return best;
  })();

  const gpdShape = tailRisk?.gpd_shape_xi ?? tailRisk?.gpd_parameters?.shape_xi ?? null;
  const gpdScale = tailRisk?.gpd_scale_beta ?? tailRisk?.gpd_parameters?.scale_beta ?? null;

  /**
   * The measured reading behind each explainer, keyed by `itemKey`. Every entry
   * is read off one of the four responses this page already fetched, so the panel
   * moves with the metric instead of narrating a constant.
   */
  const measuredReadings: Record<string, MeasuredReading> = {
    portfolio_volatility: {
      lines: measuredLine(
        'Annualized portfolio volatility',
        riskContribution?.portfolio_volatility_annualized,
        fmtPct
      ),
    },
    evt_pot_var_99: {
      lines: measuredLine(
        '99% EVT-POT VaR (1-day)',
        tailRisk?.evt_pot_var_99 ?? tailRisk?.evt_var_99,
        fmtPct
      ),
    },
    evt_pot_es_99: {
      lines: measuredLine(
        '99% EVT expected shortfall',
        tailRisk?.evt_pot_es_99 ?? tailRisk?.evt_es_99,
        fmtPct
      ),
    },
    correlation_regime: {
      lines: [
        ...measuredLine('Avg pairwise correlation (60D)', corrAvg, (v) => v.toFixed(3)),
        ...measuredLine('Historical 90th-percentile threshold', corrThreshold, (v) => v.toFixed(3)),
      ],
    },
    euler_tail_share: {
      lines: topEulerLines,
      reason: 'the risk-contribution route published no position share',
    },
    copula_tail_dependence: {
      lines: strongestTailDependence
        ? [`${strongestTailDependence.pair} λL ${strongestTailDependence.lambda.toFixed(3)}`]
        : [],
      reason: 'no pair in the copula matrix carried a measured λL',
    },
    volatility_cones: {
      lines: coneChartData
        .filter((w: any) => w.realized != null)
        .map((w: any) => `${w.window} realized ${w.realized}%`),
      reason: 'the vol-cone route published no realized window',
    },
    correlation_stability: {
      lines: [
        ...measuredLine('Rolling 60D average correlation', corrAvg, (v) => v.toFixed(3)),
        ...measuredLine('Historical 90th-percentile threshold', corrThreshold, (v) => v.toFixed(3)),
      ],
    },
    gpd_parameters: {
      lines: [
        ...measuredLine('Shape ξ', gpdShape, (v) => v.toFixed(4)),
        ...measuredLine('Scale β', gpdScale, (v) => v.toFixed(4)),
        ...(typeof fatTailed === 'boolean' ? [`Fat tailed: ${fatTailed ? 'yes' : 'no'}`] : []),
      ],
      reason: 'the tail-dependence route published no GPD fit',
    },
  };

  // Export CSV
  const handleExportCSV = () => {
    const rows: string[] = [];
    rows.push('Daisy Risk Engine - Consolidated Risk Studio Report');
    rows.push(`Generated On,${new Date().toISOString()}`);
    rows.push('');
    rows.push('Core Risk Metrics');
    rows.push(`Annualized Portfolio Volatility,${fmtPct(riskContribution?.portfolio_volatility_annualized)}`);
    rows.push(`99% EVT-POT VaR (1-Day),${fmtPct(tailRisk?.evt_pot_var_99 ?? tailRisk?.evt_var_99)}`);
    rows.push(`99% EVT Expected Shortfall,${fmtPct(tailRisk?.evt_pot_es_99 ?? tailRisk?.evt_es_99)}`);
    rows.push(`Correlation Regime,${escapeCsvCell(correlation?.alert_level ?? 'N/A')}`);
    rows.push('');
    rows.push('Euler Volatility & Tail CVaR Position Decomposition');
    rows.push('Ticker,Volatility Risk Share (%),Tail CVaR Loss Share (%)');
    for (const p of eulerPositions) {
      rows.push(`${escapeCsvCell(p.fullTicker)},${p.vol_contrib != null ? `${p.vol_contrib}%` : 'N/A'},${p.cvar_contrib != null ? `${p.cvar_contrib}%` : 'N/A'}`);
    }
    rows.push('');
    rows.push('Bivariate Student-t Copula Lower-Tail Dependence Matrix');
    rows.push([escapeCsvCell('Asset'), ...copulaTickers.map(escapeCsvCell)].join(','));
    for (let r = 0; r < copulaTickers.length; r++) {
      const rowVals = [escapeCsvCell(copulaTickers[r])];
      for (let c = 0; c < copulaTickers.length; c++) {
        const measured = copulaMatrix[r]?.[c] ?? null;
        // The same rule as the cell, in the same token. `(… ??
        // (r === c ? 1.0 : 0.0)).toFixed(4)` published "0.0000" — a
        // four-decimal, spreadsheet-grade endorsement of a claim the engine
        // had explicitly refused to make, and a downloaded file outlives the
        // page that would have explained it.
        if (measured === null && r !== c) {
          rowVals.push('N/A');
        } else {
          rowVals.push((measured ?? 1).toFixed(4));
        }
      }
      rows.push(rowVals.join(','));
    }
    if (unmeasurablePairs.length > 0) {
      // The matrix's N/A cells have to be accountable inside the export too.
      rows.push('');
      rows.push('Unmeasurable Pairs (lambda_L withheld - no measurement, NOT zero)');
      for (const { pair, reason } of unmeasurablePairs) {
        rows.push(`${pair.map(escapeCsvCell).join(' / ')},${escapeCsvCell(reasonLabel(reason))}`);
      }
    }

    const csvContent = 'data:text/csv;charset=utf-8,' + rows.join('\n');
    const encodedUri = encodeURI(csvContent);
    const link = document.createElement('a');
    link.setAttribute('href', encodedUri);
    link.setAttribute('download', `risk_studio_${new Date().toISOString().split('T')[0]}.csv`);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };

  if (loading) {
    return (
      <LoadingState message="Compiling institutional risk canvas (Euler, EVT, Copula, Vol Cones)..." />
    );
  }

  return (
    <div className="space-y-6 pb-12">
      {/* Active Explainer Modal */}
      {activeExplainer && (
        <HelpExplainerModal
          itemKey={activeExplainer}
          measured={measuredReadings[activeExplainer] ?? null}
          onClose={() => setActiveExplainer(null)}
        />
      )}

      {/* Hero Section */}
      <div className="bg-gradient-to-r from-indigo-900 via-slate-900 to-slate-950 border border-slate-200 dark:border-slate-800 rounded-xl p-6 text-white shadow-xl relative overflow-hidden">
        <div className="absolute right-0 top-0 translate-x-8 -translate-y-8 w-64 h-64 bg-indigo-500/10 rounded-full blur-3xl pointer-events-none" />
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 relative z-10">
          <div>
            <div className="flex items-center space-x-3 mb-2">
              <ShieldAlert className="h-7 w-7 text-indigo-400" />
              <h1 className="text-3xl font-bold tracking-tight">Consolidated Risk Studio</h1>
              <span className="px-3 py-0.5 rounded-full text-xs font-semibold bg-indigo-50 dark:bg-indigo-500/20 text-indigo-700 dark:text-indigo-300 border border-indigo-200 dark:border-indigo-500/30">
                MULTI-MODEL SUITE
              </span>
            </div>
            <p className="text-slate-700 dark:text-slate-300 max-w-2xl text-sm leading-relaxed">
              Consolidated institutional risk canvas uniting Euler risk attribution, Extreme Value Theory (EVT-POT), Student-t Copula tail dependence, and Volatility Cones.
            </p>
          </div>
          <div className="flex items-center space-x-3 self-start sm:self-auto">
            <button
              onClick={handleExportCSV}
              className="flex items-center bg-slate-100 dark:bg-slate-800/80 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 rounded-xl px-3.5 py-2 text-xs font-semibold transition-colors shadow-sm"
              title="Export Risk Studio Report to CSV"
            >
              <Download className="w-4 h-4 mr-1.5 text-indigo-400" />
              Export CSV
            </button>
            <button
              onClick={handleRefresh}
              disabled={refreshing}
              className="flex items-center space-x-2 px-4 py-2 text-xs font-semibold text-slate-800 dark:text-slate-200 bg-indigo-600 hover:bg-indigo-500 rounded-xl transition disabled:opacity-50 shadow-md"
            >
              <RefreshCw className={`w-4 h-4 ${refreshing ? 'animate-spin text-slate-900 dark:text-white' : ''}`} />
              <span>Refresh Studio</span>
            </button>
          </div>
        </div>
      </div>

      {/* Provenance for the composite: the STALEST of its four component legs,
          labelled with the backend's own composite policy rather than a
          page-local paraphrase of it. */}
      <SectionProvenance
        section="Risk Studio"
        asOf={oldestComponentDate}
        asOfSemantics={
          legsReportingFreshness === 4
            ? 'oldest_component_observation'
            : null
        }
        coverage={sectionCoverage(
          riskContribution?.universe_coverage ?? tailRisk?.universe_coverage,
        )}
        warnings={[
          ...(Array.isArray(riskContribution?.warnings) ? riskContribution.warnings : []),
          ...(Array.isArray(tailRisk?.warnings) ? tailRisk.warnings : []),
        ]}
      />

      {error && (
        <div
          data-testid="risk-studio-error"
          className="p-4 bg-rose-50 dark:bg-rose-950/40 border border-rose-200 dark:border-rose-800/60 rounded-xl flex flex-wrap items-center justify-between gap-3 text-rose-800 dark:text-rose-300 text-sm"
        >
          <div className="flex items-center space-x-3">
            <AlertTriangle className="h-5 w-5 text-rose-400 shrink-0" />
            <span>{error}</span>
          </div>
          <button
            type="button"
            onClick={handleRefresh}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-rose-700 hover:bg-rose-600 text-white transition-colors"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            Retry
          </button>
        </div>
      )}

      {/* Top Headline Metrics Row */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="relative group">
          <MetricCard
            title="Portfolio Volatility (ann.)"
            value={fmtPct(riskContribution?.portfolio_volatility_annualized)}
            icon={Activity}
          />
          <div className="absolute top-4 right-4 z-10">
            <HelpBtn onClick={() => setActiveExplainer('portfolio_volatility')} />
          </div>
        </div>

        <div className="relative group">
          <MetricCard
            title="99% EVT-POT VaR (1-Day)"
            value={fmtPct(tailRisk?.evt_pot_var_99 ?? tailRisk?.evt_var_99)}
            icon={Flame}
          />
          <div className="absolute top-4 right-4 z-10">
            <HelpBtn onClick={() => setActiveExplainer('evt_pot_var_99')} />
          </div>
        </div>

        <div className="relative group">
          <MetricCard
            title="99% Expected Shortfall"
            value={fmtPct(tailRisk?.evt_pot_es_99 ?? tailRisk?.evt_es_99)}
            icon={ShieldAlert}
          />
          <div className="absolute top-4 right-4 z-10">
            <HelpBtn onClick={() => setActiveExplainer('evt_pot_es_99')} />
          </div>
        </div>

        <div className="relative group">
          <MetricCard
            title="Correlation Regime"
            value={correlation?.alert_level ?? 'N/A'}
            icon={Layers}
          />
          <div className="absolute top-4 right-4 z-10">
            <HelpBtn onClick={() => setActiveExplainer('correlation_regime')} />
          </div>
        </div>
      </div>

      {/* Decision Clarity: Risk Studio Action Summary Strip */}
      {(eulerPositions.length > 0 || correlation?.is_regime_break != null) && (
        <div className="bg-indigo-50 dark:bg-indigo-950/30 border border-indigo-200 dark:border-indigo-800/50 rounded-xl p-4 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs">
          <div className="text-indigo-950 dark:text-indigo-100 space-y-0.5 tabular-nums">
            <div className="font-bold text-indigo-800 dark:text-indigo-300">Tail Risk Action Summary</div>
            <p>
              {eulerPositions[0]
                ? `Top tail-risk driver: ${eulerPositions[0].ticker} (${eulerPositions[0].cvar_contrib != null ? `${eulerPositions[0].cvar_contrib}%` : 'N/A'} CVaR share).`
                : 'Euler tail-risk decomposition active.'}{' '}
              {correlation?.is_regime_break === true
                ? 'Correlations have spiked above the 90th percentile — diversification is thinning.'
                : 'Cross-asset correlation regime is within historical bounds.'}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <Link
              href="/dashboard/volatility-sizing"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white font-semibold transition-colors"
            >
              <span>Size Down Top Tail Driver</span>
            </Link>
            <Link
              href="/dashboard/stress-testing"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Run Stress Test</span>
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

      {/* Main 2x2 Canvas Grid */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* 1. Euler Risk Contribution */}
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 flex flex-col justify-between shadow-sm">
          <div>
            <div className="flex items-center justify-between mb-2">
              <div className="flex items-center space-x-2">
                <Activity className="h-5 w-5 text-indigo-400" />
                <h3 className="text-base font-bold text-slate-900 dark:text-white">Euler Volatility & Tail CVaR Share</h3>
                <HelpBtn onClick={() => setActiveExplainer('euler_tail_share')} />
              </div>
              <span className="text-xs bg-indigo-50 dark:bg-indigo-950/60 border border-indigo-200 dark:border-indigo-800/60 text-indigo-700 dark:text-indigo-300 px-2.5 py-0.5 rounded font-mono">
                Attribution
              </span>
            </div>
            <p className="text-xs text-slate-400 mb-4">
              Exact percentage of portfolio variance and worst 5% tail losses driven by each asset.
            </p>
            <div className="h-64 w-full">
              {eulerPositions.length === 0 ? (
                <div data-testid="euler-empty" className="h-full flex items-center justify-center text-xs text-slate-500">
                  No risk contribution data available
                </div>
              ) : (
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={eulerPositions} margin={{ top: 10, right: 10, left: -20, bottom: 25 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="currentColor" className="text-slate-300 dark:text-slate-700" opacity={0.3} />
                  <XAxis dataKey="ticker" stroke="#94a3b8" fontSize={10} angle={-35} textAnchor="end" interval={0} />
                  <YAxis stroke="#94a3b8" fontSize={11} unit="%" />
                  <Tooltip
                    content={({ active, payload }) => {
                      if (active && payload && payload.length) {
                        const d = payload[0].payload;
                        return (
                          <div className="bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 p-2.5 rounded-lg text-xs text-slate-800 dark:text-slate-200 shadow-xl">
                            <p className="font-semibold text-slate-900 dark:text-white mb-1">{d.fullTicker}</p>
                            <p className="text-blue-400">Vol Share: {d.vol_contrib != null ? `${d.vol_contrib}%` : 'N/A'}</p>
                            <p className="text-rose-400">CVaR Share: {d.cvar_contrib != null ? `${d.cvar_contrib}%` : 'N/A'}</p>
                          </div>
                        );
                      }
                      return null;
                    }}
                  />
                  <Bar dataKey="vol_contrib" name="Vol Share (%)" fill="#3b82f6" radius={[4, 4, 0, 0]} isAnimationActive={false} />
                  {hasCvarTail && (
                    <Bar dataKey="cvar_contrib" name="CVaR Share (%)" fill="#f43f5e" radius={[4, 4, 0, 0]} isAnimationActive={false} />
                  )}
                </BarChart>
              </ResponsiveContainer>
              )}
            </div>
            {eulerPositions.length > 0 && !hasCvarTail && (
              <p className="text-xs text-slate-500 mt-2">
                Not enough tail observations to attribute CVaR shares — volatility shares only.
              </p>
            )}
          </div>
          {sectorRollup && (
            <div className="mt-4 pt-3 border-t border-slate-200 dark:border-slate-800 flex flex-wrap gap-2 text-xs">
              <span className="text-slate-400 font-semibold">Sector Rollup:</span>
              {Object.entries(sectorRollup).map(([sec, share]: [string, any]) => (
                <span key={sec} className="bg-slate-100 dark:bg-slate-800/80 border border-slate-200 dark:border-slate-700/50 px-2 py-0.5 rounded text-slate-700 dark:text-slate-300">
                  {sec}: <strong className="text-indigo-700 dark:text-indigo-300 font-mono tabular-nums">{(share * 100).toFixed(1)}%</strong>
                </span>
              ))}
            </div>
          )}
        </div>

        {/* 2. Bivariate Student-t Copula Lower-Tail Matrix */}
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 flex flex-col justify-between shadow-sm">
          <div>
            <div className="flex items-center justify-between mb-2">
              <div className="flex items-center space-x-2">
                <Flame className="h-5 w-5 text-rose-400" />
                <h3 className="text-base font-bold text-slate-900 dark:text-white">Lower-Tail Copula Crash Dependence (λL)</h3>
                <HelpBtn onClick={() => setActiveExplainer('copula_tail_dependence')} />
              </div>
              <span className="text-xs bg-rose-50 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-800/60 text-rose-700 dark:text-rose-300 px-2.5 py-0.5 rounded font-mono">
                Copula Matrix
              </span>
            </div>
            <p className="text-xs text-slate-400 mb-3">
              Bivariate Student-t Copula tail dependence coefficient measuring simultaneous crash comovement.
            </p>
            {isProMode && (
              <div
                data-testid="tail-corr-method-control"
                className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/85 dark:bg-slate-950/70 px-3 py-2"
              >
                <div className="flex items-center gap-1.5">
                  <span className="text-xs font-medium text-slate-700 dark:text-slate-300">
                    Tail Copula Correlation
                  </span>
                  <MetricHelp metricKey="kendall_copula" />
                </div>
                <div
                  role="group"
                  aria-label="Tail Copula Correlation"
                  className="inline-flex rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 p-0.5"
                >
                  {(
                    [
                      { id: 'pearson', label: 'Pearson' },
                      { id: 'kendall', label: 'Kendall-τ' },
                    ] as const
                  ).map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      disabled={tailUpdating}
                      aria-pressed={corrMethod === opt.id}
                      onClick={() => handleCorrMethodChange(opt.id)}
                      className={`px-2.5 py-1 text-[11px] font-mono font-semibold rounded transition-colors ${
                        corrMethod === opt.id
                          ? 'bg-indigo-600 text-white'
                          : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                      }`}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>
            )}
            {copulaTickers.length > 0 && copulaMatrix.length > 0 ? (
              <div className="overflow-x-auto border border-slate-200 dark:border-slate-800 rounded-lg bg-slate-50 dark:bg-slate-950/60 p-2 max-h-64">
                <table className="w-full text-xs text-center tabular-nums border-collapse">
                  <thead>
                    <tr>
                      <th className="p-2 text-left text-slate-400 sticky left-0 bg-slate-50 dark:bg-slate-950">Asset</th>
                      {copulaTickers.map(t => (
                        <th key={t} className="p-2 font-mono text-slate-700 dark:text-slate-300 min-w-[70px]">{t.replace('.NS', '')}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {copulaTickers.map((rowTicker, rowIdx) => (
                      <tr key={rowTicker} className="border-t border-slate-200 dark:border-slate-800/60">
                        <td className="p-2 text-left font-mono font-medium text-slate-700 dark:text-slate-300 sticky left-0 bg-slate-50/95 dark:bg-slate-950/90">{rowTicker.replace('.NS', '').replace('.BO', '')}</td>
                        {copulaTickers.map((colTicker, colIdx) => {
                          const isSelf = rowIdx === colIdx;
                          const measured = copulaMatrix[rowIdx]?.[colIdx] ?? null;
                          // The diagonal is a DEFINITION, not a measurement: a
                          // series always fully crashes with itself, so λL = 1
                          // whether or not any fit succeeded. An em-dash there
                          // would assert the opposite — that nobody knows
                          // whether X crashes with itself — which is false. It
                          // is read from the payload when the payload carries
                          // it, and falls back to that definition (never to a
                          // measurement) only when a ragged matrix leaves the
                          // cell absent. Its band is deliberately neither rose
                          // nor emerald for the same reason: 1.0 on the shared
                          // scale is not a verdict about X against anything.
                          //
                          // Off the diagonal there is nothing to fall back to.
                          // `?? (isSelf ? 1.0 : 0.0)` published the strongest
                          // claim this domain allows — "these two never crash
                          // together" — on the emerald band, for a pair the
                          // engine had just refused to measure.
                          const num = isSelf ? (measured ?? 1) : measured;
                          const withheldReason = isSelf
                            ? null
                            : unmeasurableReasonFor(rowTicker, colTicker);
                          if (num === null) {
                            // NO band. Emerald asserts a verdict and rose
                            // asserts the opposite one; an unmeasured cell
                            // supports neither. Dim rather than slate, so it
                            // never reads as a measured low.
                            return (
                              <td
                                key={colTicker}
                                data-role="unmeasured"
                                className="p-1.5 font-mono text-slate-600"
                                title={`${rowTicker} ↔ ${colTicker}: λL not measured${withheldReason ? ` — ${reasonLabel(withheldReason)}` : ''}`}
                              >
                                N/A
                              </td>
                            );
                          }
                          const intensity = isSelf
                            ? 'bg-slate-100 dark:bg-slate-800/80 text-slate-400'
                            : num > 0.25
                              ? 'bg-rose-50 dark:bg-rose-500/20 text-rose-700 dark:text-rose-300 font-bold border border-rose-200 dark:border-rose-500/30'
                              : 'bg-emerald-50 dark:bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 font-medium';
                          return (
                            <td
                              key={colTicker}
                              className={`p-1.5 font-mono ${intensity}`}
                              title={isSelf
                                ? `${rowTicker} ↔ ${colTicker}: λL = 1 by definition (self-pair), not a measurement`
                                : `${rowTicker} ↔ ${colTicker}: λL = ${num.toFixed(3)}`}
                            >
                              {num.toFixed(3)}
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="h-48 flex items-center justify-center text-xs text-slate-500">
                No copula matrix data available
              </div>
            )}
            {/* An N/A cell the reader cannot account for is one they will assume
                is a bug. The engine withholds these pairs on purpose and
                publishes why, so the cause is shown next to the matrix rather
                than left for the reader to infer from a hole. */}
            {unmeasurablePairs.length > 0 && (
              <p data-testid="copula-unmeasurable-pairs" className="text-xs text-slate-500 mt-2">
                λL withheld for {unmeasurablePairs.length} of the copula pairs —{' '}
                {unmeasurablePairs
                  .map(({ pair, reason }) => `${pair.join(' ↔ ')} (${reasonLabel(reason)})`)
                  .join('; ')}
                . Those cells are unmeasured, not zero.
              </p>
            )}
          </div>
          <div className="mt-4 pt-3 border-t border-slate-200 dark:border-slate-800 flex items-center justify-between text-xs text-slate-400">
            <span>EVT Shape (ξ): <strong className="text-slate-900 dark:text-white font-mono">{tailRisk?.gpd_shape_xi != null ? Number(tailRisk.gpd_shape_xi).toFixed(4) : (tailRisk?.gpd_parameters?.shape_xi?.toFixed(4) || '—')}</strong></span>
            <span>Scale (β): <strong className="text-slate-900 dark:text-white font-mono">{tailRisk?.gpd_scale_beta != null ? Number(tailRisk.gpd_scale_beta).toFixed(4) : (tailRisk?.gpd_parameters?.scale_beta?.toFixed(4) || '—')}</strong></span>
            <div className="flex items-center space-x-1.5">
              <span>Fat Tailed: <strong className={`font-bold ${fatTailed == null ? 'text-slate-400' : fatTailed ? 'text-emerald-400' : 'text-rose-400'}`}>{fatTailed == null ? '—' : fatTailed ? 'Yes' : 'No'}</strong></span>
              <HelpBtn onClick={() => setActiveExplainer('gpd_parameters')} />
            </div>
          </div>
        </div>

        {/* 3. Realized Volatility Cones */}
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 shadow-sm">
          <div className="flex items-center justify-between mb-2">
            <div className="flex items-center space-x-2">
              <TrendingUp className="h-5 w-5 text-amber-400" />
              <h3 className="text-base font-bold text-slate-900 dark:text-white">Volatility Term Structure & Cones</h3>
              <HelpBtn onClick={() => setActiveExplainer('volatility_cones')} />
            </div>
            <span className="text-xs bg-amber-50 dark:bg-amber-950/60 border border-amber-200 dark:border-amber-800/60 text-amber-700 dark:text-amber-300 px-2.5 py-0.5 rounded font-mono">
              Realized vs GARCH
            </span>
          </div>
          <p className="text-xs text-slate-400 mb-4">
            Multi-window historical realized volatility bands alongside forward GARCH forecast.
          </p>
          <div className="h-64 w-full">
            {!volCone || coneChartData.length === 0 ? (
              <div data-testid="vol-cone-empty" className="h-full flex items-center justify-center text-xs text-slate-500">
                Volatility cone data unavailable
              </div>
            ) : volConeAllInsufficient ? (
              <div data-testid="vol-cone-insufficient" className="h-full flex items-center justify-center text-xs text-slate-500">
                Insufficient history to build volatility cones for these windows
              </div>
            ) : (
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={coneChartData} margin={{ top: 10, right: 10, left: -20, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="currentColor" className="text-slate-300 dark:text-slate-700" opacity={0.3} />
                <XAxis dataKey="window" stroke="#94a3b8" fontSize={11} />
                <YAxis stroke="#94a3b8" fontSize={11} unit="%" />
                <Tooltip
                  content={({ active, payload }) => {
                    if (active && payload && payload.length) {
                      const d = payload[0].payload;
                      return (
                        <div className="bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 p-2.5 rounded-lg text-xs text-slate-800 dark:text-slate-200 shadow-xl">
                           <p className="font-semibold text-slate-900 dark:text-white mb-1">{d.window} Lookback Window</p>
                           <p className="text-amber-700 dark:text-amber-300 font-bold tabular-nums">Realized: {d.realized != null ? `${d.realized}%` : 'N/A'}</p>
                          <p className="text-slate-400">Max: {d.max != null ? `${d.max}%` : 'N/A'}</p>
                          <p className="text-slate-400">Median: {d.median != null ? `${d.median}%` : 'N/A'}</p>
                          <p className="text-slate-400">Min: {d.min != null ? `${d.min}%` : 'N/A'}</p>
                          {d.garch != null && <p className="text-emerald-400 font-semibold">GARCH Forecast: {d.garch}%</p>}
                        </div>
                      );
                    }
                    return null;
                  }}
                />
                <Legend wrapperStyle={{ fontSize: '11px', paddingTop: '10px' }} />
                <Line type="monotone" dataKey="max" stroke="#f59e0b" strokeDasharray="4 4" name="Max (Ceiling)" dot={false} connectNulls={false} isAnimationActive={false} />
                <Line type="monotone" dataKey="realized" stroke="#fbbf24" strokeWidth={2.5} name="Realized Vol" connectNulls={false} isAnimationActive={false} />
                <Line type="monotone" dataKey="min" stroke="#f59e0b" strokeDasharray="4 4" name="Min (Floor)" dot={false} connectNulls={false} isAnimationActive={false} />
                <Line type="monotone" dataKey="garch" stroke="#10b981" strokeWidth={2} name="GARCH Forecast" isAnimationActive={false} />
              </LineChart>
            </ResponsiveContainer>
            )}
          </div>
        </div>

        {/* 4. Rolling Correlation Stability */}
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 flex flex-col justify-between shadow-sm">
          <div>
            <div className="flex items-center justify-between mb-2">
              <div className="flex items-center space-x-2">
                <Layers className="h-5 w-5 text-purple-400" />
                <h3 className="text-base font-bold text-slate-900 dark:text-white">Rolling 60-Day Correlation Stability</h3>
                <HelpBtn onClick={() => setActiveExplainer('correlation_stability')} />
              </div>
              <span className={`text-xs px-2.5 py-0.5 rounded border font-mono ${
                correlation?.is_regime_break == null
                  ? 'bg-slate-100 dark:bg-slate-800 border-slate-300 dark:border-slate-700 text-slate-400'
                  : correlation.is_regime_break
                    ? 'bg-rose-50 dark:bg-rose-950 border-rose-200 dark:border-rose-800 text-rose-700 dark:text-rose-300'
                    : 'bg-emerald-50 dark:bg-emerald-950 border-emerald-200 dark:border-emerald-800 text-emerald-700 dark:text-emerald-300'
              }`}>
                {correlation?.is_regime_break == null ? 'N/A' : correlation.is_regime_break ? 'Regime Break Alert' : 'Diversified Regime'}
              </span>
            </div>
            <p className="text-xs text-slate-400 mb-4">
              Rolling pairwise correlation vs 90th percentile threshold ({corrThreshold != null ? corrThreshold.toFixed(2) : 'N/A'}).
            </p>
            <div className="p-4 bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg space-y-3">
              <div className="flex items-center justify-between text-xs">
                <span className="text-slate-400">Current 60-Day Average:</span>
                <span className="font-mono text-sm font-bold text-slate-900 dark:text-white">
                  {corrAvg != null ? corrAvg.toFixed(3) : 'N/A'}
                </span>
              </div>
              <div className="flex items-center justify-between text-xs">
                <span className="text-slate-400">Historical 90th Percentile:</span>
                <span className="font-mono text-xs font-semibold text-amber-400">
                  {corrThreshold != null ? corrThreshold.toFixed(3) : 'N/A'}
                </span>
              </div>
              <div className="w-full bg-slate-100 dark:bg-slate-800 rounded-full h-2.5 overflow-hidden border border-slate-200 dark:border-slate-700/50">
                <div
                  className={`h-full rounded-full transition-all duration-500 ${
                    corrAvg != null && corrThreshold != null
                      ? (corrAvg > corrThreshold ? 'bg-rose-500' : 'bg-emerald-500')
                      : 'bg-slate-600'
                  }`}
                  style={{
                    width: `${corrAvg != null && corrThreshold != null ? Math.min(100, Math.max(0, (((corrAvg) / (corrThreshold)) * 50))) : 0}%`
                  }}
                />
              </div>
            </div>
          </div>
          <div className="mt-4 pt-3 border-t border-slate-200 dark:border-slate-800 flex items-center space-x-2 text-xs text-slate-400">
            <Info className="h-4 w-4 text-indigo-400 shrink-0" />
            <span>Lower correlation ensures portfolio resilience against market-wide liquidity shocks.</span>
          </div>
        </div>
      </div>
    </div>
  );
}

