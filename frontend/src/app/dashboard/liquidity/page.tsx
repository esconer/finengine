/**
 * Liquidity Page - Portfolio liquidity analysis and educational engine
 */

'use client';

import React, { useState, useEffect, useRef } from 'react';
import Link from 'next/link';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricCardLoading, DataTableLoading } from '@/components/ui/LoadingState';
import {
  SectionProvenance,
  sectionCoverage,
} from '@/components/provenance/SectionProvenance';
import { analyticsApi } from '@/lib/api';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import * as appStore from '@/lib/store';
const { usePortfolioStore } = appStore;
import { escapeCsvCell } from '@/lib/utils';
import {
  Droplets,
  Clock,
  AlertTriangle,
  TrendingDown,
  RefreshCw,
  Download,
  BarChart3,
  Activity,
  HelpCircle,
  X,
  Info
} from 'lucide-react';

/**
 * Educational copy ONLY.
 *
 * There is deliberately no per-metric benchmark field. It carried string
 * constants under a "Target Benchmark" heading — the same defect as the
 * "Quantitative Benchmark" strings on the other four pages, only differently
 * labelled — and its sibling copy named six real holdings as examples of liquid
 * and illiquid scrips. What the response measures is rendered by
 * {@link HelpExplainerModal}'s `measured` prop instead.
 */
interface ExplainerContent {
  title: string;
  what: string;
  howInferred: string;
  whyImportant: string;
  howToInfer: string;
}

const EXPLAINERS: Record<string, ExplainerContent> = {
  overall_score: {
    title: 'Overall Liquidity Score (0 - 10)',
    what: 'A composite portfolio score measuring how easily active positions can be converted into cash without causing significant market price slippage or impact.',
    howInferred: 'Derived by aggregating individual constituent liquidity scores weighted by trading volume, daily turnover (Volume × Price), and market capitalization across all active holdings.',
    whyImportant: 'High liquidity ensures you can enter, exit, or rebalance positions rapidly during market stress without paying steep liquidity penalties or moving the market against yourself.',
    howToInfer: '8.0 – 10.0 indicates strong institutional liquidity (liquidate within 1-2 days). 6.0 – 8.0 represents adequate liquidity (2-5 days). Below 6.0 indicates potential trading bottlenecks.'
  },
  days_to_liquidate: {
    title: 'Estimated Portfolio Liquidation Horizon',
    what: 'The projected number of active trading days required to completely liquidate all portfolio holdings under normal market conditions without exceeding 10% of daily volume (Participation Rate ≤ 10%).',
    howInferred: 'Calculated as Position Shares / (0.10 × 30-Day Average Daily Volume) across all constituents, taking the portfolio-weighted execution timeline.',
    whyImportant: 'Forcing a fast liquidation on illiquid positions in a single day creates severe market impact and slippage, eroding portfolio returns.',
    howToInfer: '1-2 days means your portfolio has minimal execution friction. 2-5 days represents standard liquidity. Over 5 days requires phased block execution or algorithmic VWAP/TWAP slicing.'
  },
  liquidity_risk_level: {
    title: 'Liquidity Risk Classification',
    what: 'The aggregate risk tier (Low, Medium, High) reflecting potential exit friction and market impact exposure.',
    howInferred: 'Mapped directly from the Overall Liquidity Score: Score ≥ 8.0 → Low Risk; 6.0 ≤ Score < 8.0 → Medium Risk; Score < 6.0 → High Risk.',
    whyImportant: 'Provides immediate risk governance for fund managers, ensuring the portfolio adheres to regulatory redemption and cash-buffer requirements.',
    howToInfer: 'Low: Safe for fast redemptions. Medium: Monitor mid-cap allocations during market drawdowns. High: High risk of lock-in or heavy discount sales during panics.'
  },
  high_liquidity_positions: {
    title: 'High Liquidity Constituents Count & Ratio',
    what: 'The number and percentage of portfolio positions that achieve a High liquidity rating (Score ≥ 8.0/10).',
    howInferred: 'Count of positions where Category = "High" divided by the count of SCORED positions.',
    whyImportant: 'Shows the concentration of cash-convertible assets that can be tapped immediately to meet unexpected capital calls or redeploy into new opportunities.',
    howToInfer: 'A higher share provides structural stability and ensures that large redemptions can be fulfilled by trimming large-caps without touching small-cap core holdings.'
  },
  position_levels: {
    title: 'Position Liquidity Score Ranking (0 - 10)',
    what: 'Relative liquidity ranking for each active stock and ETF holding in your portfolio.',
    howInferred: 'Calculated from 30-day average daily turnover (₹ Value Traded/day), average daily volume, and market capitalization from NSE/BSE exchange feeds.',
    whyImportant: 'Identifies which specific holdings are liquid anchors and which are illiquid small-caps that require careful order sizing.',
    howToInfer: 'Green (8-10): Ultra liquid; execute at market. Yellow (6-8): Mid-tier; use limit orders. Red (<6): Illiquid; slice orders across multiple sessions.'
  },
  distribution: {
    title: 'Portfolio Liquidity Distribution',
    what: 'Breakdown of active positions across three primary liquidity tiers: High (8-10), Medium (6-8), and Low (0-6).',
    howInferred: 'Classifies constituents by their individual liquidity score and visualizes the allocation across the three tiers.',
    whyImportant: 'Prevents the illusion of safety where a portfolio has high overall value but is heavily concentrated in a long tail of illiquid small-caps.',
    howToInfer: 'Healthy portfolios have a pyramidal or top-heavy distribution with the majority of positions in High and Medium tiers.'
  },
  ticker_col: {
    title: 'Ticker Symbol',
    what: 'Official NSE/BSE security identifier with exchange suffix (e.g. .NS for National Stock Exchange).',
    howInferred: 'Extracted directly from your portfolio holdings database.',
    whyImportant: 'Uniquely identifies the asset for execution and market microstructure analysis.',
    howToInfer: 'Verify against exchange listings to ensure accurate market data matching.'
  },
  score_col: {
    title: 'Constituent Liquidity Score',
    what: 'Individual asset score from 0.0 to 10.0 reflecting its relative liquidity in the Indian equity and ETF marketplace.',
    howInferred: 'Derived from 30-day average volume, price, and daily rupee turnover.',
    whyImportant: 'Tells you how fast you can trade this specific stock without paying excessive bid-ask spreads.',
    howToInfer: 'Scores above 8.0 mean you can trade large quantities instantly. Scores below 6.0 suggest phased execution.'
  },
  category_col: {
    title: 'Liquidity Category',
    what: 'Categorical badge (High, Medium, Low) summarizing the asset execution tier.',
    howInferred: 'High (Score ≥ 8.0), Medium (6.0 ≤ Score < 8.0), Low (Score < 6.0).',
    whyImportant: 'Provides an instant visual indicator of execution constraints in trading dashboards.',
    howToInfer: 'Use High-liquidity assets for tactical rebalancing; handle Low-liquidity assets with patient limit orders.'
  },
  volume_col: {
    title: '30-Day Average Traded Volume',
    what: 'Mean daily number of shares or ETF units traded across NSE and BSE over the past 30 trading sessions.',
    howInferred: 'Calculated as Sum(Daily Volume) / 30 from clean exchange OHLCV data.',
    whyImportant: 'Direct measure of market depth and continuous order-flow matching.',
    howToInfer: 'Format uses Indian numbering notation (Cr = Crores / 10M, L = Lakhs / 100K). Higher volume means tighter spreads and deeper order books.'
  },
  market_cap_col: {
    title: 'Market Capitalization / Fund AUM',
    what: 'Total equity market valuation (Total Shares × Current Market Price) for companies, or total Assets Under Management (AUM) for Exchange-Traded Funds (ETFs).',
    howInferred: 'Retrieved dynamically from live exchange market feeds (yfinance / NSE FastInfo) and localized into Indian Rupee Crores (₹ Cr).',
    whyImportant: 'Large-cap companies and large ETFs typically enjoy deep institutional backing, market maker support, and low slippage.',
    howToInfer: '₹20,000+ Cr = Large Cap / Major ETF; ₹5,000 - ₹20,000 Cr = Mid Cap; < ₹5,000 Cr = Small Cap / Micro Cap.'
  },
  spread_col: {
    title: 'Estimated Bid-Ask Spread',
    what: 'The percentage difference between the highest price a buyer is willing to pay (Bid) and the lowest price a seller is willing to accept (Ask).',
    howInferred: 'Estimated empirically from daily turnover, volume depth, and volatility: Spread ≈ max(0.02%, Base - log(Turnover)).',
    whyImportant: 'The spread represents the immediate round-trip transaction cost incurred just to enter and exit a position.',
    howToInfer: '0.02% – 0.08% is ultra-tight (large caps & index ETFs). 0.10% – 0.30% is standard mid-cap spread. Over 0.35% means trading friction is significant.'
  },
  liquidation_time_col: {
    title: 'Position Liquidation Time',
    what: 'Projected timeframe to execute your entire held quantity without exceeding 10% of the daily market volume.',
    howInferred: 'Computed as Quantity / (0.10 × 30-Day Average Daily Volume).',
    whyImportant: 'Ensures order execution does not overwhelm the market and trigger price collapse.',
    howToInfer: '1-2 days = trivial execution. 2-5 days = standard execution. 5-10 days = requires careful algorithmic execution.'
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
        overlayClassName="bg-black/60 backdrop-blur-sm"
        className="max-w-xl gap-0 sm:rounded-xl bg-white dark:bg-slate-900 dark:bg-slate-900 border-slate-300 dark:border-slate-700 dark:border-slate-700 shadow-2xl relative text-slate-900 dark:text-slate-100 max-h-[90vh] overflow-y-auto"
      >
        <button
          onClick={onClose}
          className="absolute top-4 right-4 text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white p-1 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
          aria-label="Close explainer"
        >
          <X className="w-5 h-5" />
        </button>

        <div className="flex items-center space-x-3 mb-4">
          <div className="p-2 bg-cyan-500/20 text-cyan-400 rounded-lg">
            <Info className="w-6 h-6" />
          </div>
          <DialogTitle className="text-xl font-bold leading-normal text-slate-900 dark:text-white">{info.title}</DialogTitle>
        </div>

        <div className="space-y-4 text-sm leading-relaxed">
          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-cyan-400 uppercase tracking-wider mb-1">What This Number Means</h4>
            <p className="text-slate-800 dark:text-slate-200">{info.what}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-cyan-400 uppercase tracking-wider mb-1">How It Is Inferred</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.howInferred}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-cyan-400 uppercase tracking-wider mb-1">Why It Is Important</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.whyImportant}</p>
          </div>

          <div className="bg-slate-100 dark:bg-slate-800/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-700/60">
            <h4 className="text-xs font-semibold text-cyan-400 uppercase tracking-wider mb-1">How To Interpret This Value</h4>
            <p className="text-slate-700 dark:text-slate-300">{info.howToInfer}</p>
          </div>

          {/* The measured box. It used to be a static string under a "Target Benchmark"
            heading, so it read the same on every load and for every book; now it
            is read off the response, and an empty reading renders the explicit
            not-measured state instead of a plausible figure. */}
          <div
            data-testid="explainer-measured"
            className="bg-emerald-50 dark:bg-emerald-950/40 p-3 rounded-lg border border-emerald-200 dark:border-emerald-800/50 text-emerald-900 dark:text-emerald-200 text-xs font-medium"
          >
            📊 <span className="font-semibold text-emerald-700 dark:text-emerald-300">Measured On This Book:</span>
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
          <button
            onClick={onClose}
            className="px-4 py-2 bg-cyan-600 hover:bg-cyan-500 text-white rounded-lg font-medium text-sm transition-colors"
          >
            Got It
          </button>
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
      className="inline-flex items-center justify-center w-4 h-4 ml-1.5 text-slate-400 hover:text-cyan-400 rounded-full hover:bg-slate-100 dark:hover:bg-slate-800/60 transition-colors"
      title={label || 'Click to understand this metric'}
      aria-label={label || 'Explainer info'}
    >
      <HelpCircle className="w-3.5 h-3.5" />
    </button>
  );
}

interface LiquidityData {
  overall_score: number | null;
  liquidation_time_days: string;
  risk_level: string;
  error?: string;
  zero_metrics?: boolean;
  by_position: Record<string, {
    score: number;
    category: string;
    avg_volume?: number;
    avg_turnover?: number;
    market_cap?: number;
    spread?: number;
    liquidation_days: string;
  }>;
  volume_stats: {
    avg_volume: number;
    total_portfolio_volume: number;
    high_volume_pct: number;
    medium_volume_pct: number;
    low_volume_pct: number;
  };
  methodology?: string;
  /** The newest delivered daily observation the scoring was measured on. */
  latest_observation_date?: string | null;
  warnings?: string[] | null;
  universe_coverage?: {
    missing_tickers?: string[] | null;
  } | null;
}

type PositionLiquidity = {
  ticker: string;
  score: number | null;
  category: 'High' | 'Medium' | 'Low' | null;
  liquidation_days: string | null;
  volume_30d: number | null;
  avg_turnover: number | null;
  market_cap: number | null;
  bid_ask_spread: number | null;
}

export default function LiquidityPage() {
  const uiStoreHook = Object.prototype.hasOwnProperty.call(appStore, 'useUIStore') ? appStore.useUIStore : null;
  const isProMode = typeof uiStoreHook === 'function' ? uiStoreHook((st) => st?.experienceMode) === 'pro' : false;
  const [liquidityData, setLiquidityData] = useState<LiquidityData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [positionData, setPositionData] = useState<PositionLiquidity[]>([]);
  const [activeExplainer, setActiveExplainer] = useState<string | null>(null);

  const { positions, fetchPortfolio } = usePortfolioStore();
  const fetchSeq = useRef(0);
  const positionKey = positions.map(p => `${p.ticker}:${p.weight}:${p.last_price}`).join(',');
  const inFlightRef = useRef<{ key: string; promise: Promise<void> } | null>(null);

  const fetchLiquidityData = async () => {
    if (inFlightRef.current?.key === positionKey) {
      return inFlightRef.current.promise;
    }

    const request = (async () => {
      const seq = ++fetchSeq.current;
      setLoading(true);
      setError(null);

      try {
        const data = await analyticsApi.getLiquidityMetrics() as LiquidityData;
        if (seq !== fetchSeq.current) return;

        if (data.zero_metrics) {
          setError(data.error || 'Liquidity metrics unavailable');
          setLiquidityData(null);
          setPositionData([]);
          return;
        }

        setLiquidityData(data);

        // Convert by_position data for table
        const positionsList: PositionLiquidity[] = [];

        if (data.by_position && Object.keys(data.by_position).length > 0) {
          Object.entries(data.by_position).forEach(([ticker, posData]: [string, any]) => {
            positionsList.push({
              ticker,
              score: posData.score ?? null,
              category: posData.category ?? null,
              liquidation_days: posData.liquidation_days ?? null,
              volume_30d: posData.avg_volume ?? null,
              avg_turnover: posData.avg_turnover ?? (posData.avg_volume && positions.find(p => p.ticker === ticker)?.last_price ? posData.avg_volume * positions.find(p => p.ticker === ticker)!.last_price : null),
              market_cap: posData.market_cap && posData.market_cap > 0 ? posData.market_cap : null,
              bid_ask_spread: posData.spread && posData.spread > 0 ? posData.spread : null,
            });
          });
        }

        setPositionData(positionsList.sort((a, b) => (b.score ?? -1) - (a.score ?? -1)));
      } catch (err) {
        if (seq !== fetchSeq.current) return;
        console.error('Failed to fetch liquidity data:', err);
        setError(err instanceof Error ? err.message : 'Failed to load liquidity data');
        setLiquidityData(null);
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
    fetchLiquidityData();
  }, []);

  useEffect(() => {
    if (positions.length > 0) {
      fetchLiquidityData();
    }
  }, [positions]);

  const handleRefresh = () => {
    fetchLiquidityData();
  };

  // Format metrics for display
  const formatScore = (value: number | undefined | null, decimals = 1) => {
    if (value === undefined || value === null || isNaN(value)) {
      return 'N/A';
    }
    return `${value.toFixed(decimals)}/10`;
  };

  const formatCurrency = (value: number | undefined | null) => {
    if (value === undefined || value === null || isNaN(value)) {
      return 'N/A';
    }
    if (value >= 10000000000000) return `₹${(value / 1000000000000).toFixed(2)} L Cr`;
    if (value >= 10000000) return `₹${(value / 10000000).toLocaleString('en-IN', { maximumFractionDigits: 2 })} Cr`;
    if (value >= 100000) return `₹${(value / 100000).toLocaleString('en-IN', { maximumFractionDigits: 2 })} L`;
    return `₹${value.toLocaleString('en-IN')}`;
  };

  const formatVolume = (value: number | undefined | null) => {
    if (value === undefined || value === null || isNaN(value)) {
      return 'N/A';
    }
    if (value >= 10000000) return `${(value / 10000000).toFixed(2)} Cr`;
    if (value >= 100000) return `${(value / 100000).toFixed(2)} L`;
    if (value >= 1000) return `${(value / 1000).toFixed(1)}K`;
    return value.toLocaleString('en-IN');
  };

  /**
   * FRACTION in, percent out. Both call sites pass fractions: `bid_ask_spread`
   * is a fraction of price, and `highLiquidityShare` is `count / scoredCount`.
   * The scale is therefore declared once here rather than sniffed per value —
   * the old `Math.abs(value) <= 1.0 && value !== 0 ? value * 100 : value`
   * multiplied exactly the legitimate values and left the ones a wide spread or
   * a fully-covered book can produce (1.5 → "1.5%") unscaled.
   */
  const formatPercentage = (value: number | undefined | null, decimals = 2) => {
    if (value === undefined || value === null || isNaN(value)) {
      return 'N/A';
    }
    return `${(value * 100).toFixed(decimals)}%`;
  };

  const getScoreColor = (score: number | null): string => {
    if (score == null || isNaN(score)) return 'text-gray-500 dark:text-gray-400 font-medium';
    if (score >= 8) return 'text-emerald-500 dark:text-emerald-400 font-bold';
    if (score >= 6) return 'text-amber-500 dark:text-amber-400 font-bold';
    return 'text-rose-500 dark:text-rose-400 font-bold';
  };

  const getScoreBgColor = (score: number | null): string => {
    if (score == null || isNaN(score)) return 'bg-gray-50 dark:bg-gray-800 border-gray-200 dark:border-gray-700';
    if (score >= 8) return 'bg-emerald-50 dark:bg-emerald-950/20 border-emerald-200 dark:border-emerald-800/40';
    if (score >= 6) return 'bg-amber-50 dark:bg-amber-950/20 border-amber-200 dark:border-amber-800/40';
    return 'bg-rose-50 dark:bg-rose-950/20 border-rose-200 dark:border-rose-800/40';
  };

  // CSV Export
  const handleExportCSV = () => {
    if (!positionData.length) return;
    const headers = ['Ticker', 'Liquidity Score', 'Category', 'Avg Volume (30D)', 'Market Cap (INR)', 'Bid-Ask Spread (%)', 'Liquidation Time (Days)'];
    const rows = positionData.map(p => [
      p.ticker,
      p.score != null ? p.score.toFixed(1) : 'N/A',
      p.category ?? 'N/A',
      p.volume_30d,
      p.market_cap ?? 'N/A',
      p.bid_ask_spread != null ? (p.bid_ask_spread * 100).toFixed(2) + '%' : 'N/A',
      p.liquidation_days ?? 'N/A'
    ].map(escapeCsvCell));
    const csvContent = 'data:text/csv;charset=utf-8,' + [headers.map(escapeCsvCell).join(','), ...rows.map(r => r.join(','))].join('\n');
    const encodedUri = encodeURI(csvContent);
    const link = document.createElement('a');
    link.setAttribute('href', encodedUri);
    link.setAttribute('download', `portfolio_liquidity_${new Date().toISOString().split('T')[0]}.csv`);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };

  const overallScore: number | null = liquidityData?.overall_score ?? null;
  const isScored = (p: PositionLiquidity) =>
    typeof p.score === 'number' && Number.isFinite(p.score);
  const highVolumeCount = positionData.filter(p => p.score != null && p.score >= 8).length;
  const mediumVolumeCount = positionData.filter(p => p.score != null && p.score >= 6 && p.score < 8).length;
  const lowVolumeCount = positionData.filter(p => p.score != null && p.score < 6).length;
  // The buckets above only ever count SCORED positions, so dividing by
  // positionData.length reported a share of a denominator that includes holdings
  // the page never classified. The share is over the scored set; the unscored
  // remainder is stated rather than silently folded in or silently dropped.
  const scoredCount = positionData.filter(isScored).length;
  const unscoredCount = positionData.length - scoredCount;
  const highLiquidityShare = scoredCount > 0 ? highVolumeCount / scoredCount : null;
  const unscoredDisclosure =
    unscoredCount > 0
      ? ` — ${unscoredCount} of ${positionData.length} unscored`
      : '';
  // Share of the SCORED set, or null when nothing is scored. A bar and a
  // percentage both need a measurement, so both read N/A rather than 0.
  const shareOfScored = (count: number): number | null =>
    scoredCount > 0 ? (count / scoredCount) * 100 : null;
  const shareLabel = (count: number): string => {
    const share = shareOfScored(count);
    return share === null ? 'N/A' : `${share.toFixed(1)}%`;
  };

  /**
   * One measured line per published value, or none at all. Returning `[]` for an
   * unpublished value is what keeps the modal's not-measured state reachable:
   * `formatScore`/`formatPercentage` would have turned the absent value into a
   * literal "N/A" line, which reads as a rendered measurement rather than an
   * absent one.
   */
  const measuredLine = (
    label: string,
    value: number | null | undefined,
    render: (value: number) => string
  ): string[] =>
    typeof value === 'number' && Number.isFinite(value) ? [`${label} ${render(value)}`] : [];

  /** "<label>: n of N scored positions" — over the SCORED set, never all rows. */
  const measuredCount = (
    label: string,
    predicate: (p: PositionLiquidity) => boolean
  ): string[] =>
    scoredCount > 0
      ? [
          `${label}: ${positionData.filter(predicate).length} of ${scoredCount} scored positions${unscoredDisclosure}`,
        ]
      : [];

  const rankedPositions = positionData
    .filter(isScored)
    .slice(0, 3)
    .map((p) => `${p.ticker} ${p.score!.toFixed(1)}/10`);

  /**
   * The measured reading behind each explainer, keyed by `itemKey`. Every entry
   * is read off the response this page already fetched, so the panel moves with
   * the metric instead of narrating a constant.
   */
  const measuredReadings: Record<string, MeasuredReading> = {
    overall_score: {
      lines: measuredLine('Overall liquidity score', overallScore, (v) => `${v.toFixed(1)}/10`),
    },
    days_to_liquidate: {
      lines: liquidityData?.liquidation_time_days
        ? [`Portfolio liquidation horizon ${liquidityData.liquidation_time_days}`]
        : [],
      reason: 'the route published no liquidation horizon',
    },
    liquidity_risk_level: {
      lines: liquidityData?.risk_level ? [`Classified ${liquidityData.risk_level}`] : [],
      reason: 'the route published no risk classification',
    },
    high_liquidity_positions: {
      // The page's own tier counters, not a re-derived bucket: those already
      // exclude unscored rows, and an unscored row counted as "Low" would be a
      // fabricated tier.
      lines: scoredCount > 0
        ? [`${highVolumeCount} of ${scoredCount} scored positions ≥ 8.0${unscoredDisclosure}`]
        : [],
      reason: 'no position carried a measured score',
    },
    position_levels: { lines: rankedPositions, reason: 'no position carried a measured score' },
    distribution: {
      lines: scoredCount > 0
        ? [
            `High (8-10): ${highVolumeCount} of ${scoredCount}${unscoredDisclosure}`,
            `Medium (6-8): ${mediumVolumeCount} of ${scoredCount}${unscoredDisclosure}`,
            `Low (<6): ${lowVolumeCount} of ${scoredCount}${unscoredDisclosure}`,
          ]
        : [],
      reason: 'no position carried a measured score',
    },
    // The column explainers describe a COLUMN, so what is measured is that
    // column's own population — how many rows the route actually scored.
    ticker_col: {
      lines: positionData.length ? [`${positionData.length} positions in the table`] : [],
      reason: 'the table has no rows',
    },
    score_col: {
      lines: scoredCount > 0
        ? [`${scoredCount} of ${positionData.length} positions carry a score${unscoredDisclosure}`]
        : [],
      reason: 'no position carried a measured score',
    },
    category_col: {
      lines: [
        ...measuredCount('High', (p) => p.category === 'High'),
        ...measuredCount('Medium', (p) => p.category === 'Medium'),
        ...measuredCount('Low', (p) => p.category === 'Low'),
      ],
      reason: 'no position carried a measured score',
    },
    volume_col: {
      lines: [
        ...measuredLine(
          'Average position volume (30D)',
          liquidityData?.volume_stats?.avg_volume,
          formatVolume
        ),
        ...measuredLine(
          'Total portfolio volume (30D)',
          liquidityData?.volume_stats?.total_portfolio_volume,
          formatVolume
        ),
      ],
      reason: 'the route published no volume statistics',
    },
    market_cap_col: {
      lines: (() => {
        const withCap = positionData.filter((p) => p.market_cap != null);
        return withCap.length
          ? [`${withCap.length} of ${positionData.length} positions carry a market cap`]
          : [];
      })(),
      reason: 'no position carried a market cap',
    },
    spread_col: {
      lines: (() => {
        const withSpread = positionData.filter((p) => p.bid_ask_spread != null);
        return withSpread.length
          ? [`${withSpread.length} of ${positionData.length} positions carry an estimated spread`]
          : [];
      })(),
      reason: 'no position carried an estimated spread',
    },
    liquidation_time_col: {
      lines: (() => {
        const withDays = positionData.filter((p) => p.liquidation_days != null);
        return withDays.length
          ? [`${withDays.length} of ${positionData.length} positions carry a liquidation horizon`]
          : [];
      })(),
      reason: 'no position carried a liquidation horizon',
    },
  };

  // Position liquidity table columns with ? explainers
  const positionColumns: DataTableColumn<PositionLiquidity>[] = [
    {
      header: () => (
        <div className="flex items-center">
          <span>Ticker</span>
          <HelpBtn onClick={() => setActiveExplainer('ticker_col')} />
        </div>
      ),
      accessorKey: 'ticker',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="font-semibold text-gray-900 dark:text-white">
            {data.ticker}
          </div>
        );
      },
    },
    {
      header: () => (
        <div className="flex items-center">
          <span>Liquidity Score</span>
          <HelpBtn onClick={() => setActiveExplainer('score_col')} />
        </div>
      ),
      accessorKey: 'score',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className={`${getScoreColor(data.score)}`}>
            {formatScore(data.score)}
          </div>
        );
      },
    },
    {
      header: () => (
        <div className="flex items-center">
          <span>Category</span>
          <HelpBtn onClick={() => setActiveExplainer('category_col')} />
        </div>
      ),
      accessorKey: 'category',
      cell: ({ row }) => {
        const data = row.original;
        const colorClass = data.category === 'High' ? 'bg-emerald-50 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-500/40' :
          data.category === 'Medium' ? 'bg-amber-50 dark:bg-amber-500/20 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-500/40' :
            data.category === 'Low' ? 'bg-rose-50 dark:bg-rose-500/20 text-rose-700 dark:text-rose-300 border border-rose-200 dark:border-rose-500/40' :
              'bg-slate-500/20 text-slate-700 dark:text-slate-300 border border-slate-500/40';
        return (
          <span className={`px-2.5 py-0.5 text-xs rounded-full font-semibold ${colorClass}`}>
            {data.category ?? 'N/A'}
          </span>
        );
      },
    },
    {
      header: () => (
        <div className="flex items-center">
          <span>Avg Volume (30D)</span>
          <HelpBtn onClick={() => setActiveExplainer('volume_col')} />
        </div>
      ),
      accessorKey: 'volume_30d',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-gray-900 dark:text-white font-mono">
            {formatVolume(data.volume_30d)}
          </div>
        );
      },
    },
    {
      header: () => (
        <div className="flex items-center">
          <span>Market Cap / AUM</span>
          <HelpBtn onClick={() => setActiveExplainer('market_cap_col')} />
        </div>
      ),
      accessorKey: 'market_cap',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-gray-900 dark:text-white font-mono font-medium">
            {formatCurrency(data.market_cap)}
          </div>
        );
      },
    },
    {
      header: () => (
        <div className="flex items-center">
          <span>Bid-Ask Spread</span>
          <HelpBtn onClick={() => setActiveExplainer('spread_col')} />
        </div>
      ),
      accessorKey: 'bid_ask_spread',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-gray-900 dark:text-white font-mono">
            {formatPercentage(data.bid_ask_spread, 2)}
          </div>
        );
      },
    },
    {
      header: () => (
        <div className="flex items-center">
          <span>Liquidation Time</span>
          <HelpBtn onClick={() => setActiveExplainer('liquidation_time_col')} />
        </div>
      ),
      accessorKey: 'liquidation_days',
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-slate-700 dark:text-slate-300 font-medium">
            {data.liquidation_days ? `${data.liquidation_days} days` : 'N/A'}
          </div>
        );
      },
    },
  ];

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
      <div className="bg-gradient-to-r from-cyan-600 via-sky-600 to-blue-600 rounded-xl p-6 text-white shadow-lg relative overflow-hidden">
        <div className="absolute right-0 top-0 translate-x-8 -translate-y-8 w-64 h-64 bg-white/10 rounded-full blur-3xl pointer-events-none" />
        <div className="flex items-center justify-between relative z-10">
          <div>
            <div className="flex items-center space-x-3 mb-2">
              <h1 className="text-3xl font-bold tracking-tight">Liquidity Analysis</h1>
              <span className="px-3 py-0.5 rounded-full text-xs font-semibold bg-white/20 text-white backdrop-blur-sm">
                NSE/BSE MICROSTRUCTURE
              </span>
            </div>
            <p className="text-cyan-100 max-w-2xl text-sm leading-relaxed">
              Real-time constituent market depth, daily rupee turnover analysis, execution timelines, and trading constraints across all {positions.length} active positions.
            </p>
            <div className="flex flex-wrap items-center mt-4 gap-3">
              <div className="bg-black/20 backdrop-blur-md px-3 py-1.5 rounded-lg text-cyan-100 text-xs font-medium border border-white/10">
                Overall Score:{' '}
                {loading && liquidityData === null ? (
                  <span className="inline-block w-12 h-4 ml-1 align-middle bg-white/20 rounded animate-pulse" aria-label="Loading overall score" />
                ) : (
                  <span className="font-bold text-slate-900 dark:text-white ml-1">{formatScore(overallScore)}</span>
                )}
              </div>
              <div className="bg-black/20 backdrop-blur-md px-3 py-1.5 rounded-lg text-cyan-100 text-xs font-medium border border-white/10">
                Risk Level: <span className="font-bold text-slate-900 dark:text-white ml-1">{liquidityData?.risk_level || 'N/A'}</span>
              </div>
              <div className="bg-black/20 backdrop-blur-md px-3 py-1.5 rounded-lg text-cyan-100 text-xs font-medium border border-white/10">
                Est. Liquidation: <span className="font-bold text-slate-900 dark:text-white ml-1">{liquidityData?.liquidation_time_days ? `${liquidityData.liquidation_time_days} days` : 'N/A'}</span>
              </div>
            </div>
          </div>
          <div className="hidden md:flex items-center space-x-3">
            <button
              onClick={handleRefresh}
              disabled={loading}
              className="bg-white/20 hover:bg-white/30 rounded-xl p-2.5 transition-colors border border-white/10 shadow-sm"
              title="Refresh Liquidity Metrics"
            >
              <RefreshCw className={`w-5 h-5 ${loading ? 'animate-spin' : ''}`} />
            </button>
            <div className="p-3 bg-white/10 backdrop-blur-md rounded-xl border border-white/20 shadow-inner">
              <Droplets className="w-10 h-10 text-cyan-200" />
            </div>
          </div>
        </div>
      </div>

      {/* Provenance: the observation date, coverage and warnings the route
          already publishes for these liquidity scores. */}
      <SectionProvenance
        section="Liquidity"
        asOf={liquidityData?.latest_observation_date ?? null}
        coverage={sectionCoverage(liquidityData?.universe_coverage)}
        warnings={liquidityData?.warnings ?? null}
      />

      {/* Error State */}
      {(error || liquidityData?.error) && (
        <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-xl p-4">
          <div className="flex items-center">
            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 mr-2" />
            <h3 className="text-red-800 dark:text-red-300 font-medium">Error Loading Liquidity Data</h3>
          </div>
          <p className="text-red-700 dark:text-red-400 text-sm mt-1">{error || liquidityData?.error}</p>
          <button
            onClick={handleRefresh}
            className="mt-2 px-3 py-1 bg-red-100 dark:bg-red-800 text-red-700 dark:text-red-300 rounded text-sm hover:bg-red-200 dark:hover:bg-red-700 transition-colors"
          >
            Try Again
          </button>
        </div>
      )}

      {/* Loading skeleton (first load) */}
      {loading && liquidityData === null && (
        <div className="space-y-6">
          <MetricCardLoading count={4} />
          <DataTableLoading rows={6} columns={7} />
        </div>
      )}

      {/* Metric Cards with ? Buttons */}
      {!loading && (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          <div className="relative group">
            <MetricCard
              title="Overall Liquidity Score"
              value={formatScore(overallScore)}
              icon={Droplets}
              loading={loading}
              helpKey="adv_liquidity"
            />
            <div className="absolute top-4 right-4 z-10">
              <HelpBtn onClick={() => setActiveExplainer('overall_score')} />
            </div>
          </div>

          <div className="relative group">
            <MetricCard
              title="Avg. Days to Liquidate"
              value={liquidityData?.liquidation_time_days ? `${liquidityData.liquidation_time_days} days` : 'N/A'}
              icon={Clock}
              loading={loading}
            />
            <div className="absolute top-4 right-4 z-10">
              <HelpBtn onClick={() => setActiveExplainer('days_to_liquidate')} />
            </div>
          </div>

          <div className="relative group">
            <MetricCard
              title="Liquidity Risk"
              value={liquidityData?.risk_level || 'N/A'}
              icon={AlertTriangle}
              loading={loading}
            />
            <div className="absolute top-4 right-4 z-10">
              <HelpBtn onClick={() => setActiveExplainer('liquidity_risk_level')} />
            </div>
          </div>

          <div className="relative group">
            <MetricCard
              title="High Liquidity Positions"
              value={liquidityData == null || highLiquidityShare === null
                ? 'N/A'
                : `${highVolumeCount} (${formatPercentage(highLiquidityShare, 1)})${unscoredDisclosure}`}
              icon={TrendingDown}
              loading={loading}
            />
            <div className="absolute top-4 right-4 z-10">
              <HelpBtn onClick={() => setActiveExplainer('high_liquidity_positions')} />
            </div>
          </div>
        </div>
      )}

      {/* Liquidity Breakdown */}
      {!loading && !error && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            {/* Position Liquidity Levels */}
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 shadow-sm">
              <div className="flex items-center justify-between mb-4">
                <div className="flex items-center space-x-2">
                  <h3 className="text-lg font-semibold text-slate-900 dark:text-white">
                    Position Liquidity Levels
                  </h3>
                  <HelpBtn onClick={() => setActiveExplainer('position_levels')} />
                </div>
                <BarChart3 className="w-5 h-5 text-slate-400" />
              </div>
              <div className="space-y-3.5">
                {positionData.slice(0, 8).map((position) => (
                  <div key={position.ticker} className="flex items-center justify-between">
                    <div className="flex items-center space-x-2.5">
                      <span className="text-sm font-medium text-slate-800 dark:text-slate-200 w-28 truncate">
                        {position.ticker}
                      </span>
                      <span className={`px-2 py-0.5 text-xs rounded-full font-semibold ${
                        position.category === 'High' ? 'bg-emerald-50 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-500/30' :
                        position.category === 'Medium' ? 'bg-amber-50 dark:bg-amber-500/20 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-500/30' :
                        position.category === 'Low' ? 'bg-rose-50 dark:bg-rose-500/20 text-rose-700 dark:text-rose-300 border border-rose-200 dark:border-rose-500/30' :
                        'bg-slate-500/20 text-slate-700 dark:text-slate-300 border border-slate-500/30'
                      }`}>
                        {position.category ?? 'N/A'}
                      </span>
                    </div>
                    <div className="flex items-center space-x-3">
                      <div className="w-28 bg-slate-800 not-dark:bg-slate-200 dark:bg-slate-800 rounded-full h-2.5 overflow-hidden">
                        {/* An unscored holding draws NO fill. `?? 0` produced a
                            0%-wide bar that is visually identical to a holding
                            the engine genuinely scored zero — the score label
                            beside it says N/A, the bar said "scored zero".
                            A MEASURED 0 still draws its (empty) bar, because
                            0 is a measurement. Same rule as the absent-state
                            bars on factor-exposure. */}
                        {isScored(position) && (
                          <div
                            data-testid={`liquidity-score-bar-${position.ticker}`}
                            className={`h-full rounded-full transition-all duration-500 ${
                              position.category === 'High' ? 'bg-emerald-500' :
                              position.category === 'Medium' ? 'bg-amber-500' :
                              position.category === 'Low' ? 'bg-rose-500' : 'bg-slate-500'
                            }`}
                            /* `isScored` proved this is a finite number, so the
                               width needs no null fallback of its own. */
                            style={{ width: `${((position.score as number) / 10) * 100}%` }}
                          />
                        )}
                      </div>
                      <span className={`text-sm font-mono ${getScoreColor(position.score)} w-12 text-right`}>
                        {formatScore(position.score)}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {/* Liquidity Distribution */}
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 shadow-sm">
              <div className="flex items-center justify-between mb-4">
                <div className="flex items-center space-x-2">
                  <h3 className="text-lg font-semibold text-slate-900 dark:text-white">
                    Liquidity Distribution
                  </h3>
                  <HelpBtn onClick={() => setActiveExplainer('distribution')} />
                </div>
                <Activity className="w-5 h-5 text-slate-400" />
              </div>

              <div className="space-y-5 pt-2">
                <div className="space-y-2">
                  <div className="flex items-center justify-between text-sm">
                    <span className="font-medium text-slate-700 dark:text-slate-300 flex items-center">
                      <span className="w-2.5 h-2.5 rounded-full bg-emerald-500 mr-2" />
                      High Liquidity (8.0 - 10.0)
                    </span>
                    <span className="text-emerald-400 font-semibold font-mono">
                      {highVolumeCount} positions ({shareLabel(highVolumeCount)}{unscoredDisclosure})
                    </span>
                  </div>
                  <div className="w-full bg-slate-100 dark:bg-slate-800 rounded-full h-3 overflow-hidden">
                    {shareOfScored(highVolumeCount) !== null && (
                      <div
                        className="h-full bg-emerald-500 rounded-full transition-all duration-500"
                        style={{ width: `${shareOfScored(highVolumeCount)}%` }}
                      />
                    )}
                  </div>
                </div>

                <div className="space-y-2">
                  <div className="flex items-center justify-between text-sm">
                    <span className="font-medium text-slate-700 dark:text-slate-300 flex items-center">
                      <span className="w-2.5 h-2.5 rounded-full bg-amber-500 mr-2" />
                      Medium Liquidity (6.0 - 7.9)
                    </span>
                    <span className="text-amber-400 font-semibold font-mono">
                      {mediumVolumeCount} positions ({shareLabel(mediumVolumeCount)})
                    </span>
                  </div>
                  <div className="w-full bg-slate-100 dark:bg-slate-800 rounded-full h-3 overflow-hidden">
                    {shareOfScored(mediumVolumeCount) !== null && (
                      <div
                        className="h-full bg-amber-500 rounded-full transition-all duration-500"
                        style={{ width: `${shareOfScored(mediumVolumeCount)}%` }}
                      />
                    )}
                  </div>
                </div>

                <div className="space-y-2">
                  <div className="flex items-center justify-between text-sm">
                    <span className="font-medium text-slate-700 dark:text-slate-300 flex items-center">
                      <span className="w-2.5 h-2.5 rounded-full bg-rose-500 mr-2" />
                      Low Liquidity (0.0 - 5.9)
                    </span>
                    <span className="text-rose-400 font-semibold font-mono">
                      {lowVolumeCount} positions ({shareLabel(lowVolumeCount)})
                    </span>
                  </div>
                  <div className="w-full bg-slate-100 dark:bg-slate-800 rounded-full h-3 overflow-hidden">
                    {shareOfScored(lowVolumeCount) !== null && (
                      <div
                        className="h-full bg-rose-500 rounded-full transition-all duration-500"
                        style={{ width: `${shareOfScored(lowVolumeCount)}%` }}
                      />
                    )}
                  </div>
                </div>
              </div>
            </div>
          </div>

          {/* Position-Level Liquidity Analysis Table */}
          {positionData.length > 0 && (
            <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl shadow-sm overflow-hidden">
              <div className="p-5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
                <div>
                  <h3 className="text-lg font-bold text-slate-900 dark:text-white">
                    Position-Level Liquidity Analysis ({positionData.length})
                  </h3>
                  <p className="text-xs text-slate-400 mt-0.5">
                    Constituent order execution metrics, 30-day average daily volumes, and real-time market capitalizations.
                  </p>
                </div>
                <button
                  onClick={handleExportCSV}
                  className="flex items-center px-3.5 py-1.5 text-xs font-semibold bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 rounded-lg border border-slate-300 dark:border-slate-700 transition-colors shadow-sm"
                >
                  <Download className="w-3.5 h-3.5 mr-1.5 text-cyan-400" />
                  Export CSV
                </button>
              </div>

              <DataTable
                data={positionData}
                columns={positionColumns}
                loading={loading}
                searchablePlaceholder="Search positions by ticker..."
                exportable={false}
              />
            </div>
          )}

          {/* Decision Clarity: Execution Plan Callout */}
      {positionData.length > 0 && (
        <div className="bg-cyan-50 dark:bg-cyan-950/30 border border-cyan-200 dark:border-cyan-800/50 rounded-xl p-4 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs">
          <div className="text-cyan-950 dark:text-cyan-100 space-y-0.5 tabular-nums">
            <div className="font-bold text-cyan-800 dark:text-cyan-300">Execution &amp; Exit Plan Summary</div>
            <p>
              {positionData.filter((p) => p.category === 'Low').length > 0
                ? `${positionData.filter((p) => p.category === 'Low').length} holding${positionData.filter((p) => p.category === 'Low').length === 1 ? '' : 's'} flagged Low Liquidity — stage exits at ≤10% of 30D ADV per session to limit market impact.`
                : `All ${positionData.length} measured holdings sit in High/Medium liquidity tiers for orderly execution.`}
              {!isProMode && ' Switch to Pro Mode for detailed market-impact participation metrics.'}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <Link
              href="/dashboard/india-flows"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 text-white font-semibold transition-colors"
            >
              <span>Check NSE ADV &amp; Delivery Flows</span>
            </Link>
            <Link
              href="/dashboard/action-center"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Open Action Center</span>
            </Link>
            <Link
              href="/portfolio/manage"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Review Positions</span>
            </Link>
          </div>
        </div>
      )}

      {/* Liquidity Risk Assessment & Insights */}
          <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-6 shadow-sm">
            <h3 className="text-lg font-bold text-slate-900 dark:text-white mb-4">
              Liquidity Risk Assessment
            </h3>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <div className="p-4 rounded-xl bg-emerald-50 dark:bg-emerald-950/20 border border-emerald-200 dark:border-emerald-800/40">
                <div className="flex items-center justify-between mb-1.5">
                  <h4 className="font-semibold text-emerald-800 dark:text-emerald-300 text-sm">
                    {overallScore == null ? 'Liquidity Data Unavailable' : overallScore >= 8 ? 'Robust Market Depth' : overallScore >= 6 ? 'Adequate Liquidity Buffer' : 'Limited Liquidity'}
                  </h4>
                  <span className="px-2 py-0.5 rounded-full text-xs font-bold tabular-nums bg-emerald-100 dark:bg-emerald-500/20 text-emerald-800 dark:text-emerald-300">
                    {overallScore == null ? 'N/A' : overallScore >= 8 ? 'LOW RISK' : overallScore >= 6 ? 'MEDIUM RISK' : 'HIGH RISK'}
                  </span>
                </div>
                <p className="text-xs text-slate-700 dark:text-slate-300 leading-relaxed">
                  {highVolumeCount} of {scoredCount} scored holdings{unscoredDisclosure} are high-liquidity large-caps/ETFs capable of rapid cash conversion with minimal price impact.
                </p>
              </div>

              <div className="p-4 rounded-xl bg-amber-50 dark:bg-amber-950/20 border border-amber-200 dark:border-amber-800/40">
                <div className="flex items-center justify-between mb-1.5">
                  <h4 className="font-semibold text-amber-800 dark:text-amber-300 text-sm">Monitor Mid-Cap Volatility</h4>
                  <span className="px-2 py-0.5 rounded-full text-xs font-bold tabular-nums bg-amber-100 dark:bg-amber-500/20 text-amber-800 dark:text-amber-300">
                    MEDIUM RISK
                  </span>
                </div>
                <p className="text-xs text-slate-700 dark:text-slate-300 leading-relaxed">
                  {mediumVolumeCount} position{mediumVolumeCount !== 1 ? 's' : ''} require standard limit orders or multi-session execution during turbulent volatility regimes.
                </p>
              </div>

              <div className="p-4 rounded-xl bg-rose-50 dark:bg-rose-950/20 border border-rose-200 dark:border-rose-800/40">
                <div className="flex items-center justify-between mb-1.5">
                  <h4 className="font-semibold text-rose-800 dark:text-rose-300 text-sm">Execution Discipline</h4>
                  <span className="px-2 py-0.5 rounded-full text-xs font-bold tabular-nums bg-rose-100 dark:bg-rose-500/20 text-rose-800 dark:text-rose-300">
                    ACTION ADVISORY
                  </span>
                </div>
                <p className="text-xs text-slate-700 dark:text-slate-300 leading-relaxed">
                  {lowVolumeCount > 0
                    ? `${lowVolumeCount} small-cap position(s) should be liquidated using participation limits (≤ 10% daily volume) to prevent severe slippage.`
                    : 'All active holdings maintain healthy trading depth; zero severe liquidity traps detected.'}
                </p>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
