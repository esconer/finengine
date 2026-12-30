/**
 * Concentration Page - Portfolio concentration metrics
 */

'use client';

import React, { useState, useEffect, useMemo, useRef } from 'react';
import Link from 'next/link';
import { MetricCard } from '@/components/ui/MetricCard';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import {
  SectionProvenance,
  sectionCoverage,
} from '@/components/provenance/SectionProvenance';

import {
  ResponsiveContainer,
  LineChart,
  Line,
  XAxis,
  YAxis,
  Tooltip,
  CartesianGrid,
  Legend,
} from 'recharts';
import { analyticsApi } from '@/lib/api';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { usePortfolioStore, useUIStore } from '@/lib/store';
import { escapeCsvCell } from '@/lib/utils';
import {
  BarChart3,
  Target,
  AlertTriangle,
  TrendingUp,
  RefreshCw,
  Download,
  PieChart,
  HelpCircle,
  X,
  BookOpen,
  Zap,
  Layers,
  ShieldAlert,
  Clock,
  ChevronRight,
  Info,
  CheckCircle2
} from 'lucide-react';

interface ConcentrationData {
  largest_position: number;
  top_3: number;
  top_5: number;
  top_10: number;
  /**
   * `null`, not absent and not `0`. HHI = Σw² ≥ 1/n > 0 for every non-empty
   * book, so the route cannot publish a measured `0.0` here — the engine's
   * no-book shape publishes `None`, and a reader who sees `0.00` reads it as the
   * one book HHI does describe. Guarded with `!= null` everywhere below; never
   * `!== undefined`, and never truthiness (`0` is a value, not an absence).
   */
  herfindahl_index: number | null;
  effective_positions: number;
  diversification_score?: number | null;
  error?: string;
  zero_metrics?: boolean;
  diversification_ratio: number;
  gini_coefficient?: number;
  /** A weight the engine could not compute is `null`, not `0`. */
  by_weight: Record<string, number | null>;
  by_sector: Record<string, number>;
  methodology?: string;
  /**
   * The route publishes `as_of: None` and `as_of_semantics: None` on this
   * envelope, deliberately: concentration is a cross-section of live-quoted
   * market-value weights and a quote carries a refresh instant, not an
   * observation date. Both are declared so a reader is told there is no
   * measurement date rather than shown a bare "N/A" with no reason.
   */
  as_of?: string | null;
  as_of_semantics?: string | null;
  warnings?: string[] | null;
  universe_coverage?: {
    missing_tickers?: string[] | null;
  } | null;
}

/**
 * One row of the position concentration table, exactly as the `by_weight` map
 * yields it. `weight` is `number | null` because a weight the engine could not
 * compute is absent, not zero — declaring it `number` is what let a null flow
 * into the CSV as a confident `0.00%` / `Low`.
 */
type ConcentrationPosition = {
  ticker: string;
  weight: number | null;
  cumulative_weight: number | null;
  sector: string | null;
};

/**
 * A value is a measurement only if it is a finite number. `null`, `NaN` and
 * `undefined` are all the same thing here: unmeasured. This is deliberately
 * NOT a `value || fallback` guard — that would pass a null test and turn a
 * MEASURED 0 into `N/A`, which is the same fabrication in the other direction.
 */
function finiteOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

interface ConcentrationMetric {
  name: string;
  key: string;
  /**
   * `null` is part of the wire, not an accident of it: `herfindahl_index` is
   * published `None` when the engine refused to measure it. `status` is the only
   * thing this row is read for — every threshold comparison happens behind a
   * `== null` guard that yields `'N/A'` — so the figure itself is carried here
   * exactly as it arrived rather than coerced into a number to satisfy a type.
   */
  value: number | null | undefined;
  threshold: number;
  status: 'Good' | 'Warning' | 'Risk' | 'N/A';
  color_class: string;
  description: string;
}

interface ExplainerContent {
  title: string;
  category: string;
  formula?: string;
  whatItMeans: string;
  howInferred: string;
  whyImportant: string;
  howToInterpret: string[];
}

const EXPLAINERS: Record<string, ExplainerContent> = {
  largest_position: {
    title: 'Largest Position Weight',
    category: 'Single-Asset Exposure',
    formula: '$$w_{\\max} = \\max_{i} w_i$$',
    whatItMeans: 'The exact percentage of total portfolio capital allocated to your single largest holding.',
    howInferred: 'Calculated directly from position market valuations: $w_i = \\text{Market Value}_i / \\sum \\text{Market Value}_j$.',
    whyImportant: 'Protects the portfolio from single-stock catastrophic events (governance failures, earnings collapses, fraud).',
    howToInterpret: [
      '< 10%: Outstanding institutional risk control; no single company dominates.',
      '10% - 15%: Moderate concentration; acceptable for high-conviction core ideas.',
      '> 15%: Elevated single-stock idiosyncratic risk; consider trimming.'
    ]
  },
  top_3_holdings: {
    title: 'Top 3 Holdings Concentration',
    category: 'Core Conviction Triage',
    formula: '$$\\text{Top 3 Weight} = \\sum_{i=1}^3 w_{(i)}$$',
    whatItMeans: 'The cumulative portfolio weight concentrated in your three largest asset holdings.',
    howInferred: 'Sum of the top 3 highest-weight constituents sorted in descending order.',
    whyImportant: 'Reveals whether overall portfolio returns are disproportionately driven by just three companies.',
    howToInterpret: [
      '< 35%: Broad, well-balanced multi-asset allocation.',
      '35% - 50%: Focused core allocation with balanced satellite positions.',
      '> 50%: High concentration; portfolio behaves like a tri-stock basket.'
    ]
  },
  herfindahl_index: {
    title: 'Herfindahl-Hirschman Index (HHI)',
    category: 'Institutional Concentration Metric',
    formula: '$$HHI = \\sum_{i=1}^N w_i^2 \\quad \\in [1/N, 1.0]$$',
    whatItMeans: 'The gold standard mathematical index of concentration, ranging from $1/N$ (perfect equal weight) to $1.0$ (complete single-stock monopoly).',
    howInferred: 'Every constituent weight is squared and summed. Squaring penalizes outsized holdings exponentially.',
    whyImportant: 'Used by central banks, antitrust regulators, and sovereign wealth funds to quantify true concentration.',
    howToInterpret: [
      'HHI < 0.10: Highly diversified portfolio (effective diversification of 10+ stocks).',
      'HHI 0.10 - 0.18: Moderately diversified portfolio.',
      'HHI > 0.18: Heavily concentrated portfolio with elevated idiosyncratic risk.'
    ]
  },
  effective_positions: {
    title: 'Effective Number of Positions (N_eff)',
    category: 'Diversification Equivalent Count',
    formula: '$$N_{\\text{eff}} = \\frac{1}{HHI} = \\frac{1}{\\sum_{i=1}^N w_i^2}$$',
    whatItMeans: 'The number of equal-weighted stocks that would provide the exact same level of diversification as your actual uneven portfolio.',
    howInferred: 'Calculated as the mathematical inverse of the Herfindahl Index ($1/HHI$).',
    whyImportant: 'A portfolio with 50 stocks where 1 stock is 80% has an $N_{\\text{eff}} \\approx 1.5$, not 50! $N_{\\text{eff}}$ reveals true effective diversification.',
    howToInterpret: [
      'N_eff ≈ Total Positions (N): Portfolio is near perfectly equal-weighted.',
      'N_eff << Total Positions (N): Substantial capital is trapped in top few holdings.'
    ]
  },
  diversification_score: {
    title: 'Portfolio Diversification Score',
    category: 'Health Index KPI',
    formula: '$$\\text{DivScore} = \\left( \\frac{1 - HHI}{1 - 1/N} \\right) \\times 100\\%$$',
    whatItMeans: 'A normalized 0% to 100% score measuring how close your portfolio is to theoretical maximum diversification ($100\\% = \\text{equal weight}$, $0\\% = \\text{single holding}$).',
    howInferred: 'Derived from HHI normalized against the theoretical minimum concentration for $N$ holdings.',
    whyImportant: 'Universal benchmark metric required by institutional investment committees.',
    howToInterpret: [
      '> 85%: Exceptional diversification across constituents.',
      '65% - 85%: Well-balanced allocation with controlled conviction overweights.',
      '< 65%: High concentration requiring active risk oversight.'
    ]
  },
  lorenz_curve: {
    title: 'Lorenz Concentration Curve & Gini Coefficient',
    category: 'Capital Inequality Curve',
    formula: '$$\\text{Gini} = \\frac{2 \\sum_{i=1}^N i \\cdot w_{(i)} - (N + 1)}{N}$$',
    whatItMeans: 'Visualizes cumulative portfolio capital distribution against the theoretical 45-degree equal-weight benchmark line.',
    howInferred: 'Constituents are ranked ascending by weight and plotted cumulatively against asset percentile.',
    whyImportant: 'The bowed area between the blue curve and the dashed diagonal line represents capital inequality (Gini coefficient).',
    howToInterpret: [
      'Closer to 45° Line (Gini < 0.25): Highly balanced capital distribution.',
      'Bowing Downward (Gini > 0.40): Substantial weight skew toward top holdings.'
    ]
  },
  sector_concentration: {
    title: 'Sector & Industry Exposure Distribution',
    category: 'Macro Exposure Triage',
    formula: '$$\\text{Sector Weight}_k = \\sum_{i \\in \\text{Sector}_k} w_i$$',
    whatItMeans: 'The cumulative percentage of portfolio capital invested in each economic sector (Technology, Financials, Healthcare, Utilities, etc.).',
    howInferred: 'Summing constituent weights grouped by official exchange industry classification.',
    whyImportant: 'Ensures the portfolio is resilient against sector-specific regulatory shocks or cyclical downturns.',
    howToInterpret: [
      'Sector > 30%: Dominant sector risk; subject to cyclical sector drawdowns.',
      'Evenly distributed across 4+ sectors: Robust macroeconomic resilience.'
    ]
  },
  concentration_risk_tier: {
    title: 'Position Concentration Risk Tiers',
    category: 'Constituent Triage Rules',
    formula: '$$\\text{Tier} = \\begin{cases} \\text{High} & w_i > 15\\% \\\\ \\text{Medium} & 10\\% < w_i \\le 15\\% \\\\ \\text{Low} & w_i \\le 10\\% \\end{cases}$$',
    whatItMeans: 'A 3-tier risk classification evaluating whether an individual position exceeds safe single-stock allocation limits.',
    howInferred: 'Mapped directly from each constituent weight relative to institutional risk thresholds.',
    whyImportant: 'Enables quick scanning of positions that may require rebalancing or profit taking.',
    howToInterpret: [
      'High Risk (>15%): Flagged for potential trim or stop-loss tightening.',
      'Medium Risk (10-15%): Core conviction positions.',
      'Low Risk (<10%): Standard balanced positions.'
    ]
  },
  risk_assessment_badges: {
    title: 'Concentration Risk Diagnostics',
    category: 'Portfolio Health Checks',
    formula: '$$\\text{Rules: Largest } \\le 15\\%, \\text{ Top 3 } \\le 50\\%, HHI \\le 0.15$$',
    whatItMeans: 'Automated diagnostic summary checking whether single-asset, top-3, and portfolio HHI metrics meet institutional compliance rules.',
    howInferred: 'Live threshold logic evaluated against your actual holdings.',
    whyImportant: 'Gives instantaneous visual confirmation of compliance with portfolio mandate rules.',
    howToInterpret: [
      'Well Diversified: All concentration indicators are within institutional safety limits.',
      'Monitor Closely: One or more holdings are nearing upper allocation limits.',
      'Risk Managed: Overall concentration risk is safely bounded.'
    ]
  }
};

interface HelpExplainerModalProps {
  itemKey: string | null;
  onClose: () => void;
}

function HelpExplainerModal({ itemKey, onClose }: HelpExplainerModalProps) {
  if (!itemKey || !EXPLAINERS[itemKey]) return null;
  const exp = EXPLAINERS[itemKey];

  return (
    // Radix owns Escape, the focus trap and focus restore; the backdrop click
    // it adds on top of the `onClose` below is the behaviour this panel had.
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent
        overlayClassName="bg-black/60 backdrop-blur-sm"
        className="max-w-2xl gap-0 sm:rounded-2xl dark:bg-gray-900 shadow-2xl max-h-[90vh] overflow-y-auto relative text-gray-900 dark:text-gray-100"
      >
        {/* Header */}
        <div className="flex items-start justify-between pb-4 border-b border-gray-100 dark:border-gray-800">
          <div className="flex items-center space-x-3">
            <div className="p-2.5 rounded-xl bg-purple-50 dark:bg-purple-950/40 text-purple-600 dark:text-purple-400 border border-purple-200/50 dark:border-purple-800/40">
              <BookOpen className="w-5 h-5" />
            </div>
            <div>
              <span className="text-xs font-semibold uppercase tracking-wider text-purple-600 dark:text-purple-400">
                {exp.category}
              </span>
              <DialogTitle className="text-xl font-bold leading-normal text-gray-900 dark:text-white">
                {exp.title}
              </DialogTitle>
            </div>
          </div>
          <button
            onClick={onClose}
            className="p-2 rounded-xl text-gray-400 hover:text-gray-700 dark:hover:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-800 transition-colors"
            aria-label="Close"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Content Body */}
        <div className="mt-5 space-y-4 text-sm leading-relaxed">
          {/* What it means */}
          <div>
            <h3 className="text-xs font-bold uppercase tracking-wider text-gray-400 dark:text-gray-500 mb-1.5 flex items-center gap-1.5">
              <Info className="w-3.5 h-3.5 text-blue-500" />
              What this metric means
            </h3>
            <p className="text-gray-700 dark:text-gray-300 bg-gray-50 dark:bg-gray-800/60 p-3.5 rounded-xl border border-gray-100 dark:border-gray-800">
              {exp.whatItMeans}
            </p>
          </div>

          {/* Formula */}
          {exp.formula && (
            <div>
              <h3 className="text-xs font-bold uppercase tracking-wider text-gray-400 dark:text-gray-500 mb-1.5 flex items-center gap-1.5">
                <Zap className="w-3.5 h-3.5 text-amber-500" />
                Mathematical Formulation
              </h3>
              <div className="bg-purple-50/50 dark:bg-purple-950/20 text-purple-900 dark:text-purple-200 font-mono text-xs p-3.5 rounded-xl border border-purple-200/40 dark:border-purple-900/30 overflow-x-auto">
                {exp.formula}
              </div>
            </div>
          )}

          {/* How it is calculated */}
          <div>
            <h3 className="text-xs font-bold uppercase tracking-wider text-gray-400 dark:text-gray-500 mb-1.5 flex items-center gap-1.5">
              <Layers className="w-3.5 h-3.5 text-purple-500" />
              How it is inferred & calculated
            </h3>
            <p className="text-gray-700 dark:text-gray-300 bg-gray-50 dark:bg-gray-800/60 p-3.5 rounded-xl border border-gray-100 dark:border-gray-800">
              {exp.howInferred}
            </p>
          </div>

          {/* Why it is important */}
          <div>
            <h3 className="text-xs font-bold uppercase tracking-wider text-gray-400 dark:text-gray-500 mb-1.5 flex items-center gap-1.5">
              <ShieldAlert className="w-3.5 h-3.5 text-red-500" />
              Why it is critical for risk management
            </h3>
            <p className="text-gray-700 dark:text-gray-300 bg-gray-50 dark:bg-gray-800/60 p-3.5 rounded-xl border border-gray-100 dark:border-gray-800">
              {exp.whyImportant}
            </p>
          </div>

          {/* How to interpret */}
          <div>
            <h3 className="text-xs font-bold uppercase tracking-wider text-gray-400 dark:text-gray-500 mb-2 flex items-center gap-1.5">
              <Clock className="w-3.5 h-3.5 text-emerald-500" />
              How to infer & act on these values
            </h3>
            <div className="space-y-2">
              {exp.howToInterpret.map((rule, idx) => (
                <div
                  key={idx}
                  className="flex items-start gap-2.5 bg-emerald-50/40 dark:bg-emerald-950/20 text-emerald-950 dark:text-emerald-200 p-3 rounded-xl border border-emerald-200/40 dark:border-emerald-900/30 text-xs"
                >
                  <ChevronRight className="w-4 h-4 text-emerald-600 dark:text-emerald-400 shrink-0 mt-0.5" />
                  <span>{rule}</span>
                </div>
              ))}
            </div>
          </div>
        </div>

        {/* Footer */}
        <div className="mt-6 pt-4 border-t border-gray-100 dark:border-gray-800 flex justify-end">
          <button
            onClick={onClose}
            className="px-5 py-2 text-xs font-semibold bg-purple-600 hover:bg-purple-700 text-white rounded-xl transition-colors shadow-sm"
          >
            Got it, close
          </button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function HelpBtn({ itemKey, onOpen }: { itemKey: string; onOpen: (key: string) => void }) {
  return (
    <button
      onClick={(e) => {
        e.stopPropagation();
        onOpen(itemKey);
      }}
      className="inline-flex items-center justify-center w-5 h-5 rounded-full text-gray-400 hover:text-purple-600 dark:hover:text-purple-400 hover:bg-purple-50 dark:hover:bg-purple-950/40 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-purple-500 focus-visible:ring-offset-2"
      title="Click to understand what this means and how it is calculated"
      aria-label="Help"
    >
      <HelpCircle className="w-3.5 h-3.5" />
    </button>
  );
}

function LorenzChartTooltip({
  active,
  label,
  payload,
}: {
  active?: boolean;
  label?: string | number;
  payload?: ReadonlyArray<{ name?: string; value?: number; color?: string }>;
}) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-2 text-xs shadow-lg text-slate-900 dark:text-slate-100">
      <div className="font-mono font-semibold text-slate-700 dark:text-slate-300 mb-1">{label}</div>
      {payload.map((entry, idx) => {
        const displayName =
          entry.name === 'Portfolio Concentration' || entry.name === 'portfolioCumPct'
            ? 'Portfolio Concentration'
            : 'Equal-Weight Benchmark';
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

export default function ConcentrationPage() {
  const isProMode = useUIStore((s) => s?.experienceMode) === 'pro';
  const [concentrationData, setConcentrationData] = useState<ConcentrationData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [positionData, setPositionData] = useState<ConcentrationPosition[]>([]);
  const [activeExplainer, setActiveExplainer] = useState<string | null>(null);

  const { positions, fetchPortfolio } = usePortfolioStore();
  const fetchSeq = useRef(0);
  const positionKey = positions.map(p => `${p.ticker}:${p.weight}:${p.last_price}`).join(',');
  const inFlightRef = useRef<{ key: string; promise: Promise<void> } | null>(null);

  // Compute Lorenz Inequality Curve
  const lorenzCurveData = useMemo(() => {
    if (!positionData || positionData.length === 0) {
      return [{ assetPct: '0%', portfolioCumPct: 0, equalWeightPct: 0 }, { assetPct: '100%', portfolioCumPct: 100, equalWeightPct: 100 }];
    }
    // Rank weights ascending for true Lorenz curve. Unmeasured legs have no
    // place on a Lorenz axis — they are dropped from the curve rather than
    // sorted as if they were a 0% holding, which would flatten the line and
    // understate real inequality. An absent weight is not the smallest weight.
    const measured = positionData.filter(p => p.weight !== null).map(p => p.weight as number);
    if (measured.length === 0) {
      return [{ assetPct: '0%', portfolioCumPct: 0, equalWeightPct: 0 }, { assetPct: '100%', portfolioCumPct: 100, equalWeightPct: 100 }];
    }
    const sortedWeights = measured.sort((a, b) => a - b);
    const points = [{ assetPct: '0%', portfolioCumPct: 0, equalWeightPct: 0 }];
    let cumSum = 0;
    for (let i = 0; i < sortedWeights.length; i++) {
      cumSum += sortedWeights[i];
      const assetPctNum = Math.round(((i + 1) / sortedWeights.length) * 100);
      points.push({
        assetPct: `${assetPctNum}%`,
        portfolioCumPct: Number((cumSum * 100).toFixed(1)),
        equalWeightPct: assetPctNum,
      });
    }
    return points;
  }, [positionData]);

  const handleExportCSV = () => {
    if (!positionData || positionData.length === 0) return;
    const headers = ['Ticker', 'Weight', 'Cumulative Weight', 'Sector', 'Concentration Risk'];
    const rows = positionData.map(p => {
      // `weightVal` and the weight column read the SAME value, so the tier and
      // the number can no longer disagree. An unmeasured weight yields N/A in
      // both: `?? 0` used to print a confident "0.00%" and then call it "Low",
      // and the next column read `p.weight * 100` unguarded into "NaN%".
      const weightVal = finiteOrNull(p.weight);
      // A tier derived from an absent weight is itself absent. "Low" is a
      // claim about a measurement the engine never made.
      const riskLevel =
        weightVal === null ? 'N/A'
          : weightVal > 0.15 ? 'High'
            : weightVal > 0.10 ? 'Medium'
              : 'Low';
      return [
        p.ticker,
        weightVal === null ? 'N/A' : (weightVal * 100).toFixed(2) + '%',
        p.cumulative_weight === null ? 'N/A' : (p.cumulative_weight * 100).toFixed(2) + '%',
        p.sector ?? 'N/A',
        riskLevel,
      ].map(escapeCsvCell).join(',');
    });
    const csvContent = [headers.map(escapeCsvCell).join(','), ...rows].join('\n');
    const blob = new Blob([csvContent], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `concentration-holdings.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const fetchConcentrationData = async () => {
    if (inFlightRef.current?.key === positionKey) {
      return inFlightRef.current.promise;
    }

    const request = (async () => {
      const seq = ++fetchSeq.current;
      setLoading(true);
      setError(null);
      try {
        const data = await analyticsApi.getConcentrationMetrics() as ConcentrationData;
        if (seq !== fetchSeq.current) return;

        if (data.zero_metrics) {
          setError(data.error || 'Concentration metrics unavailable');
          setConcentrationData(null);
          setPositionData([]);
          return;
        }

        setConcentrationData(data);
        useUIStore.getState().updateLastUpdated();

        // Convert by_weight data for table with real sector and pre-calculated cumulative weights
        // A weight the engine could not compute stays null. It is NOT added to
        // the running total as a zero: a partially-measured running sum is not a
        // measurement either, so once an unmeasured leg is seen the cumulative
        // weight is withheld from that point on rather than reported as a share
        // of a denominator that no longer describes the book.
        let cumWeight: number | null = 0;
        const sortedEntries = Object.entries(data.by_weight || {}).sort(([, a], [, b]) => (b as number) - (a as number));
        const positionsList: ConcentrationPosition[] = sortedEntries.map(([ticker, rawWeight]) => {
          const weight = finiteOrNull(rawWeight);
          cumWeight = cumWeight === null || weight === null ? null : cumWeight + weight;
          const pos = positions.find(p => p.ticker === ticker);
          return {
            ticker,
            weight,
            cumulative_weight: cumWeight,
            sector: pos?.sector || null
          };
        });
        setPositionData(positionsList);
      } catch (error) {
        if (seq !== fetchSeq.current) return;
        console.error('Failed to fetch concentration data:', error);
        setError(error instanceof Error ? error.message : 'Failed to load concentration data');
        setConcentrationData(null);
        setPositionData([]);
      } finally {
        if (seq === fetchSeq.current) setLoading(false);
      }
    })();

    inFlightRef.current = { key: positionKey, promise: request };
    try {
      await request;
    } finally {
      if (inFlightRef.current?.promise === request) {
        inFlightRef.current = null;
      }
    }
  };

  useEffect(() => {
    fetchPortfolio();
    fetchConcentrationData();
  }, []);

  useEffect(() => {
    if (positions.length > 0) {
      fetchConcentrationData();
    }
  }, [positions]);

  const handleRefresh = () => {
    fetchConcentrationData();
  };

  const formatPercentage = (value: number | undefined | null, decimals = 1) => {
    if (value === undefined || value === null || isNaN(value)) {
      return 'N/A';
    }
    return `${(value * 100).toFixed(decimals)}%`;
  };

  const formatRatio = (value: number | undefined | null, decimals = 2) => {
    if (value === undefined || value === null || isNaN(value)) return 'N/A';
    return value.toFixed(decimals);
  };

  const getConcentrationStatus = (metric: string, value: number): 'Good' | 'Warning' | 'Risk' => {
    const thresholds: Record<string, { good: number; warning: number }> = {
      largest_position: { good: 0.10, warning: 0.15 },
      top_3: { good: 0.40, warning: 0.50 },
      herfindahl_index: { good: 0.10, warning: 0.18 },
    };

    const threshold = thresholds[metric];
    if (!threshold) return 'Good';

    if (value <= threshold.good) return 'Good';
    if (value <= threshold.warning) return 'Warning';
    return 'Risk';
  };

  // Concentration metrics for display
  const concentrationMetrics: ConcentrationMetric[] = [
    {
      name: 'Largest Position',
      key: 'largest_position',
      value: concentrationData?.largest_position,
      threshold: 0.15,
      status: concentrationData?.largest_position == null ? 'N/A' : getConcentrationStatus('largest_position', concentrationData.largest_position),
      color_class: 'bg-blue-500',
      description: 'Weight of the largest individual holding'
    },
    {
      name: 'Top 3 Holdings',
      key: 'top_3_holdings',
      value: concentrationData?.top_3,
      threshold: 0.50,
      status: concentrationData?.top_3 == null ? 'N/A' : getConcentrationStatus('top_3', concentrationData.top_3),
      color_class: 'bg-purple-500',
      description: 'Combined weight of top 3 positions'
    },
    {
      name: 'Herfindahl Index',
      key: 'herfindahl_index',
      value: concentrationData?.herfindahl_index,
      threshold: 0.18,
      status: concentrationData?.herfindahl_index == null ? 'N/A' : getConcentrationStatus('herfindahl_index', concentrationData.herfindahl_index),
      color_class: 'bg-amber-500',
      description: 'Sum of squared constituent weights'
    },
    {
      name: 'Effective Positions',
      key: 'effective_positions',
      value: concentrationData?.effective_positions,
      threshold: 8,
      status: concentrationData?.effective_positions == null ? 'N/A' : 'Good',
      color_class: 'bg-emerald-500',
      description: 'Equal-weighted diversification equivalent'
    },
  ];

  // Position concentration table columns
  const positionColumns: DataTableColumn<ConcentrationPosition>[] = [
    {
      header: 'Ticker',
      accessorKey: 'ticker',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="font-medium text-gray-900 dark:text-white">
            {data.ticker}
          </div>
        );
      },
    },
    {
      header: 'Weight',
      accessorKey: 'weight',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="font-semibold text-gray-900 dark:text-white">
            {formatPercentage(data.weight)}
          </div>
        );
      },
    },
    {
      header: 'Cumulative %',
      accessorKey: 'cumulative_weight',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-gray-700 dark:text-gray-300 font-mono text-xs">
            {formatPercentage(data.cumulative_weight)}
          </div>
        );
      },
    },
    {
      header: 'Sector',
      accessorKey: 'sector',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-gray-600 dark:text-gray-400 text-xs">
            {data.sector ?? 'N/A'}
          </div>
        );
      },
    },
    {
      header: 'Concentration Risk',
      accessorKey: 'concentration_risk',
      cell: ({ row }) => {
        const data = row.original;
        // Same rule as the CSV export: an unmeasured weight has no tier. `?? 0`
        // painted a green "Low" badge beside an N/A weight, which reads as a
        // clean bill of health for a holding the engine could not size.
        const weightVal = finiteOrNull(data.weight);
        const riskLevel =
          weightVal === null ? 'N/A'
            : weightVal > 0.15 ? 'High'
              : weightVal > 0.10 ? 'Medium'
                : 'Low';
        const colorClass = riskLevel === 'High' ? 'bg-red-100 text-red-800 dark:bg-red-900/30 dark:text-red-300 border border-red-200 dark:border-red-800' :
          riskLevel === 'Medium' ? 'bg-yellow-100 text-yellow-800 dark:bg-yellow-900/30 dark:text-yellow-300 border border-yellow-200 dark:border-yellow-800' :
            riskLevel === 'N/A' ? 'bg-slate-100 text-slate-700 dark:bg-slate-800/60 dark:text-slate-400 border border-slate-300 dark:border-slate-700' :
              'bg-green-100 text-green-800 dark:bg-green-900/30 dark:text-green-300 border border-green-200 dark:border-green-800';
        return (
          <span className={`px-2.5 py-0.5 text-xs rounded-full font-semibold ${colorClass}`}>
            {riskLevel}
          </span>
        );
      },
    },
  ];

  // Sector concentration data
  const sectorData = concentrationData?.by_sector ? Object.entries(concentrationData.by_sector)
    .map(([sector, weight]) => ({
      sector: sector.replace(/_/g, ' '),
      weight,
      percentage: formatPercentage(weight)
    }))
    .filter(s => s.weight > 0.01)
    .sort((a, b) => b.weight - a.weight) : [];

  const divScore: number | null = positions.length === 0 ? null : positions.length === 1 ? 0.0 : (concentrationData?.diversification_score ??
    (concentrationData?.herfindahl_index != null ?
      Number((((1 - concentrationData.herfindahl_index) / (1 - 1 / positions.length)) * 100).toFixed(1)) : null));

  return (
    <div className="space-y-6">
      {/* Help Explainer Modal */}
      <HelpExplainerModal
        itemKey={activeExplainer}
        onClose={() => setActiveExplainer(null)}
      />

      {/* Hero Section */}
      <div className="bg-gradient-to-r from-purple-700 via-indigo-600 to-blue-700 rounded-2xl p-6 text-white shadow-lg relative overflow-hidden">
        <div className="relative z-10 flex flex-col md:flex-row md:items-center justify-between gap-4">
          <div>
            <div className="flex items-center gap-2 mb-1">
              <span className="px-2.5 py-0.5 text-xs font-semibold bg-white/20 rounded-full">
                Capital Concentration & Diversification
              </span>
            </div>
            <h1 className="text-2xl sm:text-3xl font-bold tracking-tight">
              Concentration Analysis
            </h1>
            <p className="text-purple-100 text-sm mt-1 max-w-2xl">
              Evaluate capital distribution inequality, single-holding exposure limits, Herfindahl concentration, and sector diversification.
            </p>
            <div className="flex flex-wrap items-center mt-3 gap-4 text-xs text-purple-200">
              <div className="flex items-center gap-1.5">
                <span className="w-2 h-2 rounded-full bg-emerald-400 animate-pulse" />
                Effective Positions: <strong className="text-white">{concentrationData?.effective_positions != null ? concentrationData.effective_positions.toFixed(1) : 'N/A'} of {positions.length}</strong>
              </div>
              <div>•</div>
              <div className="flex items-center gap-1">
                Diversification Score: <strong className="text-white">{divScore == null ? 'N/A' : `${divScore}%`}</strong>
                <HelpBtn itemKey="diversification_score" onOpen={setActiveExplainer} />
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              onClick={handleRefresh}
              disabled={loading}
              className="flex items-center px-4 py-2 text-xs font-semibold bg-white text-purple-700 hover:bg-purple-50 rounded-xl transition-all shadow-sm disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 mr-1.5 ${loading ? 'animate-spin' : ''}`} />
              Refresh
            </button>
          </div>
        </div>
      </div>

      {/* Provenance: this section declares no measurement date and says why, so
          the line states the absence rather than leaving it to be inferred. */}
      <SectionProvenance
        section="Concentration"
        asOf={concentrationData?.as_of ?? null}
        asOfSemantics={concentrationData?.as_of_semantics ?? null}
        coverage={sectionCoverage(concentrationData?.universe_coverage)}
        warnings={concentrationData?.warnings ?? null}
      />

      {/* Error State */}
      {error && (
        <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-xl p-4">
          <div className="flex items-center">
            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 mr-2" />
            <h3 className="text-red-800 dark:text-red-300 font-medium">Error Loading Concentration Data</h3>
          </div>
          <p className="text-red-700 dark:text-red-400 text-sm mt-1">{error}</p>
          <button
            onClick={handleRefresh}
            className="mt-2 px-3 py-1 bg-red-100 dark:bg-red-800 text-red-700 dark:text-red-300 rounded text-sm hover:bg-red-200 dark:hover:bg-red-700 transition-colors"
          >
            Try Again
          </button>
        </div>
      )}

      {/* 4 Concentration Metric Cards */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
        <div className="relative">
          <MetricCard
            title="Largest Position"
            value={concentrationData?.largest_position != null ? formatPercentage(concentrationData.largest_position) : 'N/A'}
            icon={Target}
            loading={loading}
          />
          <div className="absolute bottom-3 right-3 z-10">
            <HelpBtn itemKey="largest_position" onOpen={setActiveExplainer} />
          </div>
        </div>

        <div className="relative">
          <MetricCard
            title="Top 3 Holdings"
            value={concentrationData?.top_3 != null ? formatPercentage(concentrationData.top_3) : 'N/A'}
            icon={BarChart3}
            loading={loading}
          />
          <div className="absolute bottom-3 right-3 z-10">
            <HelpBtn itemKey="top_3_holdings" onOpen={setActiveExplainer} />
          </div>
        </div>

        <div className="relative">
          <MetricCard
            title="Herfindahl Index"
            value={concentrationData?.herfindahl_index != null ? formatRatio(concentrationData.herfindahl_index) : 'N/A'}
            icon={AlertTriangle}
            loading={loading}
            helpKey="hhi_concentration"
          />
          <div className="absolute bottom-3 right-3 z-10">
            <HelpBtn itemKey="herfindahl_index" onOpen={setActiveExplainer} />
          </div>
        </div>

        <div className="relative">
          <MetricCard
            title="Effective Positions"
            value={concentrationData?.effective_positions != null ? formatRatio(concentrationData.effective_positions) : 'N/A'}
            icon={TrendingUp}
            loading={loading}
          />
          <div className="absolute bottom-3 right-3 z-10">
            <HelpBtn itemKey="effective_positions" onOpen={setActiveExplainer} />
          </div>
        </div>
      </div>

      {/* Lorenz Curve & Sector Exposure */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Lorenz Inequality Curve */}
        <div className="bg-white dark:bg-gray-800 rounded-xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div>
              <div className="flex items-center gap-1.5">
                <h3 className="text-lg font-semibold text-gray-900 dark:text-white">
                  Lorenz Concentration Curve
                </h3>
                <HelpBtn itemKey="lorenz_curve" onOpen={setActiveExplainer} />
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400">
                Cumulative portfolio capital vs equal-weight benchmark
              </p>
            </div>
            <TrendingUp className="w-5 h-5 text-blue-500" />
          </div>
          <div className="h-64">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={lorenzCurveData}>
                <CartesianGrid strokeDasharray="3 3" opacity={0.2} />
                <XAxis dataKey="assetPct" tick={{ fontSize: 11 }} />
                <YAxis unit="%" domain={[0, 100]} tick={{ fontSize: 11 }} />
                <Tooltip content={<LorenzChartTooltip />} />
                <Legend verticalAlign="top" height={36} wrapperStyle={{ fontSize: '12px' }} />
                <Line
                  type="monotone"
                  dataKey="equalWeightPct"
                  stroke="#9ca3af"
                  strokeDasharray="4 4"
                  strokeWidth={1.5}
                  dot={false}
                  name="Equal-Weight"
                  isAnimationActive={false}
                />
                <Line
                  type="monotone"
                  dataKey="portfolioCumPct"
                  stroke="#3b82f6"
                  strokeWidth={2.5}
                  dot={{ r: 3 }}
                  name="Portfolio Concentration"
                  isAnimationActive={false}
                />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>

        {/* Sector Concentration Distribution */}
        <div className="bg-white dark:bg-gray-800 rounded-xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
          <div className="flex items-center justify-between mb-4">
            <div>
              <div className="flex items-center gap-1.5">
                <h3 className="text-lg font-semibold text-gray-900 dark:text-white">
                  Sector Concentration
                </h3>
                <HelpBtn itemKey="sector_concentration" onOpen={setActiveExplainer} />
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400">Industry exposure distribution</p>
            </div>
            <PieChart className="w-5 h-5 text-purple-500" />
          </div>
          {sectorData.length > 0 ? (
            <div className="space-y-4 pt-2">
              {sectorData.slice(0, 6).map((sector) => (
                <div key={sector.sector} className="space-y-1.5">
                  <div className="flex items-center justify-between text-sm">
                    <span className="font-medium text-gray-700 dark:text-gray-300">
                      {sector.sector}
                    </span>
                    <span className="font-semibold text-gray-900 dark:text-white">
                      {sector.percentage}
                    </span>
                  </div>
                  <div className="w-full bg-gray-200 dark:bg-gray-700 rounded-full h-2.5">
                    <div
                      className="h-2.5 rounded-full bg-purple-600 dark:bg-purple-500 transition-all duration-500"
                      style={{ width: `${Math.min(sector.weight * 100, 100)}%` }}
                    />
                  </div>
                </div>
              ))}
              {sectorData.length > 6 && (
                <p className="text-xs text-gray-500 dark:text-gray-400">
                  +{sectorData.length - 6} more sector{sectorData.length - 6 !== 1 ? 's' : ''} not shown
                </p>
              )}
            </div>
          ) : (
            <div className="h-64 flex items-center justify-center text-gray-400 text-sm">
              No sector concentration data available
            </div>
          )}
        </div>
      </div>

      {/* Position-Level Analysis Table */}
      {positionData.length > 0 && (
        <div className="bg-white dark:bg-gray-800 rounded-xl shadow-md border border-gray-200 dark:border-gray-700 overflow-hidden">
          <div className="p-5 border-b border-gray-200 dark:border-gray-700 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <h3 className="text-lg font-semibold text-gray-900 dark:text-white">
                Position Concentration Details ({positionData.length})
              </h3>
              <HelpBtn itemKey="concentration_risk_tier" onOpen={setActiveExplainer} />
            </div>
            <button
              onClick={handleExportCSV}
              className="flex items-center px-3 py-1.5 text-xs font-semibold bg-gray-100 dark:bg-gray-700 text-gray-700 dark:text-gray-300 rounded-xl hover:bg-gray-200 dark:hover:bg-gray-600 transition-colors"
            >
              <Download className="w-3.5 h-3.5 mr-1.5" />
              CSV Export
            </button>
          </div>

          <DataTable
            data={positionData}
            columns={positionColumns}
            loading={loading}
            searchablePlaceholder="Search constituent ticker..."
            exportable={false}
          />
        </div>
      )}

      {/* Concentration Risk Assessment */}
      <div className="bg-white dark:bg-gray-800 rounded-xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2">
            <h3 className="text-lg font-semibold text-gray-900 dark:text-white">
              Concentration Risk Assessment
            </h3>
            <HelpBtn itemKey="risk_assessment_badges" onOpen={setActiveExplainer} />
          </div>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
          <div className="text-center p-4 rounded-xl bg-gray-50 dark:bg-gray-900/40 border border-gray-100 dark:border-gray-800">
            <div className="w-14 h-14 bg-green-100 dark:bg-green-900/30 rounded-full flex items-center justify-center mx-auto mb-3 text-green-600 dark:text-green-400">
              <Target className="w-7 h-7" />
            </div>
            <h4 className="font-bold text-gray-900 dark:text-white">
              {concentrationData == null ? 'N/A' : concentrationMetrics.filter(m => m.status === 'Good').length >= 3 ? 'Well Diversified' : 'Moderate Diversification'}
            </h4>
            <p className="text-xs text-gray-600 dark:text-gray-400 mt-1">
              {concentrationData == null
                ? 'HHI = N/A — concentration metrics unavailable.'
                : <>Portfolio shows good diversification across holdings (HHI = {concentrationData.herfindahl_index != null ? formatRatio(concentrationData.herfindahl_index) : 'N/A'}).</>}
            </p>
          </div>

          <div className="text-center p-4 rounded-xl bg-gray-50 dark:bg-gray-900/40 border border-gray-100 dark:border-gray-800">
            <div className="w-14 h-14 bg-yellow-100 dark:bg-yellow-900/30 rounded-full flex items-center justify-center mx-auto mb-3 text-yellow-600 dark:text-yellow-400">
              <BarChart3 className="w-7 h-7" />
            </div>
            <h4 className="font-bold text-gray-900 dark:text-white">
              {concentrationData == null ? 'N/A' : 'Monitor Closely'}
            </h4>
            <p className="text-xs text-gray-600 dark:text-gray-400 mt-1">
              {concentrationData == null
                ? 'N/A'
                : concentrationMetrics.filter(m => m.status === 'Warning').length > 0
                  ? `${concentrationMetrics.filter(m => m.status === 'Warning').length} concentration metrics near upper threshold.`
                  : 'All position weights within standard risk limits.'
              }
            </p>
          </div>

          <div className="text-center p-4 rounded-xl bg-gray-50 dark:bg-gray-900/40 border border-gray-100 dark:border-gray-800">
            <div className="w-14 h-14 bg-red-100 dark:bg-red-900/30 rounded-full flex items-center justify-center mx-auto mb-3 text-red-600 dark:text-red-400">
              <AlertTriangle className="w-7 h-7" />
            </div>
            <h4 className="font-bold text-gray-900 dark:text-white">
              {concentrationData == null ? 'N/A' : concentrationMetrics.filter(m => m.status === 'Risk').length > 0 ? 'High Concentration Risk' : 'Risk Managed'}
            </h4>
            <p className="text-xs text-gray-600 dark:text-gray-400 mt-1">
              {concentrationData == null
                ? 'N/A'
                : concentrationMetrics.filter(m => m.status === 'Risk').length > 0
                  ? 'Consider rebalancing largest positions.'
                  : 'Concentration risk appears well managed and bounded.'
              }
            </p>
          </div>
        </div>
      </div>

      {/* Concentration Insights */}
      <div className="bg-white dark:bg-gray-800 rounded-xl shadow-md p-6 border border-gray-200 dark:border-gray-700">
        <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-4">
          Concentration Analysis Insights
        </h3>
        <div className="space-y-4">
          {concentrationData?.largest_position != null && concentrationData.largest_position > 0.15 ? (
            <div className="flex items-start space-x-3 bg-red-50/50 dark:bg-red-950/20 p-3.5 rounded-xl border border-red-200/50 dark:border-red-900/30">
              <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 shrink-0 mt-0.5" />
              <div>
                <h4 className="font-semibold text-gray-900 dark:text-white text-sm">High Single Position Risk</h4>
                <p className="text-xs text-gray-600 dark:text-gray-400 mt-0.5">
                  Largest position accounts for {formatPercentage(concentrationData.largest_position)}, which may increase portfolio volatility during stock-specific drawdowns.
                </p>
              </div>
            </div>
          ) : concentrationData?.largest_position != null ? (
            <div className="flex items-start space-x-3 bg-emerald-50/50 dark:bg-emerald-950/20 p-3.5 rounded-xl border border-emerald-200/50 dark:border-emerald-900/30">
              <CheckCircle2 className="w-5 h-5 text-emerald-600 dark:text-emerald-400 shrink-0 mt-0.5" />
              <div>
                <h4 className="font-semibold text-gray-900 dark:text-white text-sm">Controlled Single Position Allocation</h4>
                <p className="text-xs text-gray-600 dark:text-gray-400 mt-0.5">
                  Largest holding is {formatPercentage(concentrationData.largest_position)}, safely below the 15% institutional risk ceiling.
                </p>
              </div>
            </div>
          ) : (
            <div data-testid="largest-holding-na" className="flex items-start space-x-3 bg-gray-50 dark:bg-gray-900/40 p-3.5 rounded-xl border border-gray-200 dark:border-gray-800">
              <Info className="w-5 h-5 text-gray-400 shrink-0 mt-0.5" />
              <div>
                <h4 className="font-semibold text-gray-900 dark:text-white text-sm">Largest Holding Unavailable</h4>
                <p className="text-xs text-gray-600 dark:text-gray-400 mt-0.5">
                  Largest holding is N/A — concentration metrics returned no data.
                </p>
              </div>
            </div>
          )}

          {/* `!= null`, not truthiness and not `!== undefined`: this field is published
              as `null` when the engine refused it, and `0` is a value the falsy half
              of that question would throw away rather than read. */}
          {concentrationData?.herfindahl_index != null && concentrationData.herfindahl_index < 0.20 && (
            <div className="flex items-start space-x-3 bg-purple-50/50 dark:bg-purple-950/20 p-3.5 rounded-xl border border-purple-200/50 dark:border-purple-900/30">
              <Target className="w-5 h-5 text-purple-600 dark:text-purple-400 shrink-0 mt-0.5" />
              <div>
                <h4 className="font-semibold text-gray-900 dark:text-white text-sm">Good Diversification</h4>
                <p className="text-xs text-gray-600 dark:text-gray-400 mt-0.5 tabular-nums">
                  Herfindahl Index of {formatRatio(concentrationData.herfindahl_index)} indicates a well-diversified portfolio with an effective count of {formatRatio(concentrationData.effective_positions)} equal-weighted assets.
                </p>
              </div>
            </div>
          )}

          {concentrationData?.herfindahl_index != null && concentrationData.herfindahl_index >= 0.20 && (
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 bg-amber-50 dark:bg-amber-950/30 p-4 rounded-xl border border-amber-200 dark:border-amber-800/50">
              <div className="flex items-start space-x-3">
                <Target className="w-5 h-5 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
                <div>
                  <h4 className="font-semibold text-amber-900 dark:text-amber-200 text-sm">Elevated Concentration Warning</h4>
                  <p className="text-xs text-amber-800 dark:text-amber-300 mt-0.5 tabular-nums">
                    Herfindahl Index of {formatRatio(concentrationData.herfindahl_index)} means your portfolio behaves like only {formatRatio(concentrationData.effective_positions)} equal-weighted stocks
                    {positionData[0]?.ticker ? ` (led by ${positionData[0].ticker})` : ''}.
                    {!isProMode && ' Switch to Pro Mode for full Lorenz inequality analysis.'}
                  </p>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2 shrink-0 text-xs">
                <Link
                  href="/dashboard/optimize"
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 text-white font-semibold transition-colors"
                >
                  <span>Optimize Weights</span>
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

          <div className="flex flex-wrap items-center gap-2 pt-1 text-xs">
            <Link
              href="/dashboard/optimize"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white font-semibold transition-colors"
            >
              <span>Optimize Weights</span>
            </Link>
            <Link
              href="/dashboard/action-center"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Open Action Center</span>
            </Link>
          </div>

          <div className="flex items-start space-x-3 bg-blue-50/50 dark:bg-blue-950/20 p-3.5 rounded-xl border border-blue-200/50 dark:border-blue-900/30">
            <BarChart3 className="w-5 h-5 text-blue-600 dark:text-blue-400 shrink-0 mt-0.5" />
            <div>
              <h4 className="font-semibold text-gray-900 dark:text-white text-sm">Analysis Methodology</h4>
              <p className="text-xs text-gray-600 dark:text-gray-400 mt-0.5">
                {concentrationData?.methodology || 'Concentration analysis using Herfindahl-Hirschman Index (HHI), Effective Positions (N_eff), and Lorenz Inequality Curve.'}
              </p>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}