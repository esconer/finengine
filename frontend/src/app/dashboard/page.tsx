'use client';

import React, { useState, useEffect, useMemo, useRef } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricHelp } from '@/components/ui/MetricHelp';
import { formatRelativeTime } from '@/components/ui/LoadingState';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';

import { PerformanceChart } from '@/components/charts/PerformanceChart';
import { SectorAllocationChart } from '@/components/charts/SectorAllocationChart';
import { RiskMetricsDisplay } from '@/components/charts/RiskMetricsDisplay';
import { AddPositionModalSimple } from '@/components/portfolio/AddPositionModalSimple';
import { ActionCenterWidget } from '@/components/dashboard/ActionCenterWidget';
import { usePortfolioStore, useUIStore, useAnalyticsStore, type PortfolioPosition } from '@/lib/store';
import { portfolioApi, analyticsApi, type PortfolioHealthBriefResponse } from '@/lib/api';
import { usePortfolioAnalytics, usePerformanceData, useSectorAllocation } from '@/hooks/useAnalytics';
import {
  TrendingUp,
  TrendingDown,
  DollarSign,
  Target,
  Activity,
  AlertTriangle,
  BarChart3,
  Shield,
  RefreshCw,
  Download,
  Radar,
  PieChart,
  ArrowRight,
  BookOpen,
  FileSearch,
  Layers,
  ChevronDown,
  ChevronUp,
  Sparkles,
} from 'lucide-react';

const REGIME_CHIP: Record<string, string> = {
  calm: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-300',
  bull: 'bg-blue-100 text-blue-800 dark:bg-blue-900/30 dark:text-blue-300',
  crisis: 'bg-red-100 text-red-800 dark:bg-red-900/30 dark:text-red-300'
};

const HEALTH_SEVERITY_BADGE: Record<string, string> = {
  high: 'bg-rose-100 text-rose-800 border-rose-200 dark:bg-rose-900/30 dark:text-rose-300 dark:border-rose-800',
  critical: 'bg-rose-100 text-rose-800 border-rose-200 dark:bg-rose-900/30 dark:text-rose-300 dark:border-rose-800',
  medium: 'bg-amber-100 text-amber-800 border-amber-200 dark:bg-amber-900/30 dark:text-amber-300 dark:border-amber-800',
  warning: 'bg-amber-100 text-amber-800 border-amber-200 dark:bg-amber-900/30 dark:text-amber-300 dark:border-amber-800',
  low: 'bg-blue-100 text-blue-800 border-blue-200 dark:bg-blue-900/30 dark:text-blue-300 dark:border-blue-800',
  info: 'bg-emerald-100 text-emerald-800 border-emerald-200 dark:bg-emerald-900/30 dark:text-emerald-300 dark:border-emerald-800',
};

// Reuse shared relative-time formatter (with invalid-date guard).
const formatLastUpdated = (timestamp: string | null) => formatRelativeTime(timestamp);

export default function DashboardSummary() {
  const router = useRouter();
  const { positions, fetchPortfolio, isLoading, error, totalValue } = usePortfolioStore();
  const { lastUpdated, updateLastUpdated, liveDataMode, experienceMode } = useUIStore();
  const isSimpleMode = experienceMode === 'simple';
  const [showInstitutionalRisk, setShowInstitutionalRisk] = useState(false);
  const [showAddModal, setShowAddModal] = useState(false);
  const [isSeedingDemo, setIsSeedingDemo] = useState(false);

  const handleLoadDemo = async () => {
    setIsSeedingDemo(true);
    try {
      await portfolioApi.seedDemo(false);
      await fetchPortfolio();
    } catch (err) {
      console.error('Failed to load demo portfolio:', err);
    } finally {
      setIsSeedingDemo(false);
    }
  };
  const [exportError, setExportError] = useState<string | null>(null);
  const { data: analyticsData, loading: analyticsLoading, refresh: refreshAnalytics } = usePortfolioAnalytics();
  const { performanceData, loading: performanceLoading, freshness: performanceFreshness } = usePerformanceData(90);
  const sectorData = useSectorAllocation();
  const [regimeInfo, setRegimeInfo] = useState<{ current_regime: string; stability_pct: number } | null>(null);
  const [riskDrivers, setRiskDrivers] = useState<[string, number][] | null>(null);
  const [healthBrief, setHealthBrief] = useState<PortfolioHealthBriefResponse | null>(null);
  const supplementaryRequestRef = useRef<Promise<{
    regime: { current_regime: string; stability_pct: number } | null;
    risk: Record<string, any> | null;
  }> | null>(null);

  useEffect(() => {
    fetchPortfolio();
  }, [fetchPortfolio]);

  // Supplementary widgets: regime + risk drivers load quietly and never block
  // the page. Coalesce the pair so StrictMode/route refreshes do not duplicate
  // the same in-flight requests.
  useEffect(() => {
    let mounted = true;
    if (!supplementaryRequestRef.current) {
      supplementaryRequestRef.current = Promise.allSettled([
        analyticsApi.getRegime({ with_portfolio: false }),
        analyticsApi.getRiskContribution(),
      ])
        .then(([regimeResult, riskResult]) => ({
          regime: regimeResult.status === 'fulfilled' ? regimeResult.value : null,
          risk: riskResult.status === 'fulfilled' ? riskResult.value : null,
        }))
        .finally(() => {
          supplementaryRequestRef.current = null;
        });
    }

    void supplementaryRequestRef.current.then(({ regime, risk }) => {
      if (!mounted) return;
      if (regime?.current_regime) {
        setRegimeInfo(regime);
      } else {
        setRegimeInfo(null);
      }
      if (risk) {
        const entries = Object.entries(risk.positions?.volatility ?? {}) as [string, number][];
        entries.sort(([, a], [, b]) => b - a);
        setRiskDrivers(entries.slice(0, 3));
      } else {
        setRiskDrivers(null);
      }
    });

    return () => { mounted = false; };
  }, []);

  // Non-blocking Portfolio Health Brief fetch when holdings exist.
  useEffect(() => {
    if (positions.length === 0) {
      setHealthBrief(null);
      return;
    }
    const getHealthBrief = portfolioApi?.getHealthBrief;
    if (typeof getHealthBrief !== 'function') return;
    let mounted = true;
    void Promise.resolve()
      .then(() => getHealthBrief())
      .then((res) => {
        if (mounted && res && Array.isArray(res.items)) {
          setHealthBrief(res);
        }
      })
      .catch(() => {
        if (mounted) {
          setHealthBrief(null);
        }
      });
    return () => {
      mounted = false;
    };
  }, [positions.length]);

  useEffect(() => {
    if (!isLoading && !error && positions.length > 0) {
      updateLastUpdated();
    }
  }, [isLoading, error, positions.length, updateLastUpdated]);

  // Stamp the shared store clock when fresh analytics arrive, like the
  // realized-risk / forecast-risk pages do — the header reads this clock.
  useEffect(() => {
    if (analyticsData.summary) {
      updateLastUpdated();
    }
  }, [analyticsData.summary, updateLastUpdated]);

  // The concentration endpoint owns the canonical base-currency score. Do not
  // recompute it from native position values mixed with a converted total.
  const diversificationScore = useMemo<number | null>(() => {
    if (positions.length === 0) return null;
    if (positions.length === 1) return 0;
    const canonical = analyticsData.concentration?.diversification_score;
    return typeof canonical === 'number' && Number.isFinite(canonical)
      ? canonical
      : null;
  }, [positions.length, analyticsData.concentration]);

  const totalCost = useMemo(() => {
    return positions.reduce((sum, p) => {
      const baseCost = p.total_cost_base;
      if (typeof baseCost === 'number' && Number.isFinite(baseCost)) {
        return sum + baseCost;
      }
      const q = p.quantity || 0;
      const baseBuyPrice = p.buy_price_base;
      if (q > 0 && typeof baseBuyPrice === 'number' && Number.isFinite(baseBuyPrice)) {
        return sum + q * baseBuyPrice;
      }
      // Never mix a legacy native cost into a base-currency total.
      return sum;
    }, 0);
  }, [positions]);

  // Calculate enhanced portfolio metrics
  const portfolioMetrics = useMemo(() => {
    // The store types totalValue as `number` and seeds it to 0, so a zero here is
    // a MEASURED zero (an empty book really is worth ₹0) and is kept as one. What
    // must not happen is a non-finite total being laundered into 0 by `|| 0`:
    // NaN || 0 is 0, which turns a broken payload into a confident ₹0.00.
    const measuredTotalValue = typeof totalValue === 'number' && Number.isFinite(totalValue)
      ? totalValue
      : null;
    // totalCost sums only well-formed base-currency legs, so it can legitimately
    // be 0 for a book that exists (a position with no usable price/qty). A 0 cost
    // basis makes the return ratio undefined, not 0% — `totalCost > 0 ? … : 0`
    // published a confident "0.00%" beside a real +₹1,000 gain.
    const hasCostBasis = totalCost > 0;
    const totalGainLoss = measuredTotalValue === null ? null : measuredTotalValue - totalCost;
    const totalGainLossPct = measuredTotalValue === null || !hasCostBasis
      ? null
      : ((totalGainLoss as number) / totalCost) * 100;
    // A position with an absent weight must not be absorbed as 0: `sum + pos.weight`
    // silently shrank the total, and `totalWeight - 1` then reported a confident
    // drift for a book the page never actually weighed. Any absent leg ⇒ unknown.
    let totalWeight: number | null = 0;
    for (const pos of positions) {
      if (typeof pos.weight !== 'number' || !Number.isFinite(pos.weight)) {
        totalWeight = null;
        break;
      }
      totalWeight += pos.weight;
    }
    return {
      totalValue: measuredTotalValue,
      totalGainLoss,
      totalGainLossPct,
      positionsCount: positions.length,
      totalWeight,
      averageWeight: positions.length > 0 ? (100 / positions.length) : 0,
      topSector: sectorData.length > 0 ? sectorData[0]?.name || 'N/A' : 'N/A',
      riskScore: analyticsData.riskScore?.overall_score ?? null,
      volatility: analyticsData.summary?.realized_volatility ?? null,
      sharpeRatio: analyticsData.summary?.sharpe_ratio ?? null,
      maxDrawdown: analyticsData.summary?.max_drawdown ?? null,
      diversificationScore,
    };
  }, [positions, totalValue, sectorData, totalCost, analyticsData, diversificationScore]);

  // Phase 4: the Ann Vol card reads full-history asset vol (unmasked), so it
  // never N/A-gates on intersection length. Falls back to holding-window
  // realized vol for older summary payloads without the field.
  const summaryAny = analyticsData.summary as any;
  const instrumentVol: number | null = summaryAny?.instrument_volatility ?? null;
  const instrumentVolDays: number | null = summaryAny?.instrument_volatility_days ?? null;
  const volCardValue = instrumentVol ?? portfolioMetrics.volatility;

  // The risk-score route publishes a hardcoded `change: 0` because no previous
  // score is persisted, so an exact zero with no accompanying evidence is
  // UNMEASURED, not "unchanged". Render N/A rather than a fabricated 0.00% and
  // never derive a delta by comparing two different scores.
  const riskScoreDelta = useMemo<{ display: string; reason: string | null } | null>(() => {
    const riskScore = analyticsData.riskScore as any;
    if (!riskScore) return null;
    const change = typeof riskScore.change === 'number' && Number.isFinite(riskScore.change)
      ? riskScore.change
      : null;
    const hasEvidence = Boolean(riskScore.change_status || riskScore.prior_score != null);
    if (change === null || (change === 0 && !hasEvidence)) {
      return { display: 'N/A', reason: 'no persisted prior score' };
    }
    return { display: `${change > 0 ? '+' : ''}${change.toFixed(2)}`, reason: null };
  }, [analyticsData.riskScore]);

  // Caption the delivered performance window whenever it is not a complete
  // measurement. An unavailable window never gets a freshness claim.
  const performanceFreshnessCaption = useMemo<string | null>(() => {
    if (!performanceFreshness) return null;
    const { status } = performanceFreshness;
    if (status === 'available' || status === 'unknown') return null;
    if (status === 'unavailable') {
      return 'Performance window unavailable — no delivered observations for the requested range';
    }
    const expected = performanceFreshness.expectedObservationCount;
    const delivered = `${performanceFreshness.observationCount}${
      expected === null ? '' : ` of ${expected}`
    } observations`;
    const window = performanceFreshness.deliveredStart && performanceFreshness.deliveredEnd
      ? `${performanceFreshness.deliveredStart} to ${performanceFreshness.deliveredEnd}`
      : performanceFreshness.deliveredEnd ?? performanceFreshness.deliveredStart;
    const requested = performanceFreshness.requestedDays === null
      ? ''
      : ` · requested ${performanceFreshness.requestedDays}d`;
    return `Partial performance window — ${delivered}${window ? ` · ${window}` : ''}${requested}${
      performanceFreshness.stale === true ? ' · last observation stale' : ''
    }`;
  }, [performanceFreshness]);

  // DataTable columns with enhanced functionality
  const positionColumns = useMemo<DataTableColumn<PortfolioPosition>[]>(() => [
    {
      header: 'Ticker',
      accessorKey: 'ticker' as keyof PortfolioPosition,
      cell: ({ row }) => {
        const data = row.original;
        if (!data.ticker) {
          return <div className="font-medium text-gray-900 dark:text-white">N/A</div>;
        }
        return (
          <Link
            href={`/dashboard/equity-research?ticker=${encodeURIComponent(data.ticker)}`}
            className="font-medium text-blue-600 dark:text-blue-400 hover:underline"
          >
            {data.ticker}
          </Link>
        );
      },
    },
    {
      header: 'Weight',
      accessorKey: 'weight' as keyof PortfolioPosition,
      cell: ({ row }) => {
        const data = row.original;
        const baseValue = typeof data.market_value_base === 'number'
          ? data.market_value_base
          : (typeof data.current_value_base === 'number' ? data.current_value_base : null);
        const liveWeight = (totalValue && totalValue > 0 && typeof baseValue === 'number')
          ? (baseValue / totalValue)
          : data.weight;
        if (liveWeight == null || !Number.isFinite(liveWeight)) {
          return <div className="text-gray-500">N/A</div>;
        }
        return (
          <div className="text-gray-900 dark:text-white font-medium tabular-nums">
            {`${(liveWeight * 100).toFixed(2)}%`}
          </div>
        );
      },
    },
    {
      header: 'Market Value',
      accessorKey: 'market_value' as keyof PortfolioPosition,
      cell: ({ row }) => {
        const data = row.original;
        const baseValue = typeof data.market_value_base === 'number'
          ? data.market_value_base
          : (typeof data.current_value_base === 'number' ? data.current_value_base : null);
        return (
          <div className="text-gray-900 dark:text-white tabular-nums">
            {baseValue !== null ? `₹${baseValue.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : 'N/A'}
          </div>
        );
      },
    },
    {
      header: 'Price',
      accessorKey: 'last_price' as keyof PortfolioPosition,
      cell: ({ row }) => {
        const data = row.original;
        const basePrice = typeof data.last_price_base === 'number'
          ? data.last_price_base
          : null;
        return (
          <div className="text-gray-900 dark:text-white tabular-nums">
            {basePrice !== null ? `₹${basePrice.toFixed(2)}` : 'N/A'}
          </div>
        );
      },
    },
    {
      header: 'Sector',
      accessorKey: 'sector' as keyof PortfolioPosition,
      cell: ({ row }) => {
        const data = row.original;
        return (
          <div className="text-gray-600 dark:text-gray-400">
            {data.sector || 'N/A'}
          </div>
        );
      },
    },
  ], [totalValue]);

  // Add position handler
  const handleAddPosition = async (positionData: any) => {
    try {
      await portfolioApi.addPosition(positionData);
      // Invalidate cached analytics and refresh portfolio + analytics
      try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
      await fetchPortfolio();
      await refreshAnalytics();
    } catch (error) {
      console.error('Failed to add position:', error);
      throw error;
    }
  };

  const handleExportCSV = async () => {
    try {
      setExportError(null);
      const csvData = await portfolioApi.exportCSV();
      if (typeof csvData !== 'string' || csvData.trim().length === 0) {
        throw new Error('Export returned an empty file');
      }

      const blob = new Blob([csvData], { type: 'text/csv' });
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `portfolio-${new Date().toISOString().split('T')[0]}.csv`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.URL.revokeObjectURL(url);
    } catch (error: any) {
      console.error('Failed to export CSV:', error);
      setExportError(error?.message || 'Failed to export portfolio CSV');
    }
  };

  const handleRefreshData = async () => {
    await fetchPortfolio();
    await refreshAnalytics();
  };

  if (error) {
    return (
      <div className="space-y-6">
        <div
          data-testid="dashboard-error"
          className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg p-4 flex flex-wrap items-center justify-between gap-3"
        >
          <div className="flex items-center">
            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 mr-2 shrink-0" />
            <span className="text-red-800 dark:text-red-300">
              Error loading portfolio: {error}
            </span>
          </div>
          <button
            type="button"
            onClick={handleRefreshData}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            Retry
          </button>
        </div>
      </div>
    );
  }

  const isOverallLoading = isLoading || analyticsLoading;

  return (
    <div className="space-y-6">
      {/* Hero Section with Live Status */}
      <div className="bg-gradient-to-r from-blue-600 to-purple-600 rounded-lg p-6 text-white">
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-3xl font-bold mb-2">Portfolio Overview</h1>
            <p className="text-blue-100">
              Portfolio analytics and risk management
            </p>
            <div className="flex items-center mt-2 space-x-4">
              <div className={`flex items-center ${liveDataMode ? 'text-green-300' : 'text-blue-200'}`}>
                <div className={`w-2 h-2 rounded-full mr-2 ${liveDataMode ? 'bg-green-400' : 'bg-blue-300'}`}></div>
                <span className="text-sm">{liveDataMode ? 'Live Data Active' : 'Live Data Off'}</span>
              </div>
              {lastUpdated && (
                <div className="text-blue-200 text-sm">
                  Last updated: {formatLastUpdated(lastUpdated)}
                </div>
              )}
            </div>
          </div>
          <div className="flex items-center space-x-2 shrink-0">
            <button
              type="button"
              onClick={handleRefreshData}
              disabled={isOverallLoading}
              aria-label="Refresh portfolio data"
              className="inline-flex items-center gap-1.5 bg-white/20 hover:bg-white/30 rounded-lg px-3 py-2 text-sm font-medium transition-colors"
            >
              <RefreshCw className={`w-4 h-4 ${isOverallLoading ? 'animate-spin' : ''}`} />
              <span className="hidden sm:inline">Refresh</span>
            </button>
            <BarChart3 className="hidden md:block w-14 h-14 text-blue-200" />
          </div>
        </div>
      </div>

      {/* Portfolio Action Center CTA (shown when no holdings; otherwise ActionCenterWidget renders) */}
      {positions.length === 0 && (
        <Link
          href="/dashboard/action-center"
          className="group flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-xl border border-indigo-200 dark:border-indigo-800/70 bg-gradient-to-r from-indigo-50 via-white to-blue-50 dark:from-indigo-950/40 dark:via-slate-900 dark:to-blue-950/30 p-4 shadow-sm hover:border-indigo-300 dark:hover:border-indigo-700 transition-colors"
        >
          <div className="flex items-start sm:items-center gap-3">
            <div className="rounded-lg bg-indigo-600/10 dark:bg-indigo-500/20 p-2 text-indigo-600 dark:text-indigo-300 shrink-0">
              <Sparkles className="w-5 h-5" />
            </div>
            <div>
              <div className="text-sm font-semibold text-slate-900 dark:text-white">
                Portfolio Action Center
              </div>
              <p className="text-xs text-slate-600 dark:text-slate-400">
                Review prioritized next actions, tax-harvest alerts, concentration trims, and evaluate new buys before trading.
              </p>
            </div>
          </div>
          <span className="inline-flex items-center gap-1.5 text-sm font-semibold text-indigo-600 dark:text-indigo-300 group-hover:translate-x-0.5 transition-transform shrink-0">
            Portfolio Action Center →
          </span>
        </Link>
      )}

      {/* Compact Live Action Center Widget */}
      {positions.length > 0 && <ActionCenterWidget />}

      {/* Empty Portfolio CTA */}
      {!isOverallLoading && positions.length === 0 && (
        <div
          data-testid="empty-portfolio-cta"
          className="bg-blue-50 dark:bg-blue-950/30 border border-blue-200 dark:border-blue-800 rounded-xl p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-4"
        >
          <div>
            <h2 className="text-base font-semibold text-blue-950 dark:text-blue-100">
              Your portfolio has no holdings yet
            </h2>
            <p className="text-sm text-blue-800/80 dark:text-blue-300 mt-1">
              Add your first NSE/BSE position or import a broker CSV to unlock live risk, factor, and allocation analytics.
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={handleLoadDemo}
              disabled={isSeedingDemo}
              data-testid="load-demo-portfolio-btn"
              className="inline-flex items-center px-4 py-2 text-sm font-semibold rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white transition-colors disabled:opacity-50"
            >
              {isSeedingDemo ? 'Loading Demo...' : 'Load Indian Demo'}
            </button>
            <button
              type="button"
              onClick={() => setShowAddModal(true)}
              className="inline-flex items-center px-4 py-2 text-sm font-semibold rounded-lg bg-blue-600 hover:bg-blue-700 text-white transition-colors"
            >
              Add Position
            </button>
            <Link
              href="/portfolio/manage"
              className="inline-flex items-center px-4 py-2 text-sm font-medium rounded-lg border border-blue-300 dark:border-blue-700 text-blue-900 dark:text-blue-200 hover:bg-blue-100 dark:hover:bg-blue-900/40 transition-colors"
            >
              Manage Portfolio
            </Link>
          </div>
        </div>
      )}

      {/* Key Portfolio Summary Metrics (Deduplicated) */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
        <MetricCard
          title="Total Portfolio Value"
          helpKey="portfolio_value"
          value={portfolioMetrics.totalValue ?? 'N/A'}
          prefix="₹"
          icon={TrendingUp}
          loading={isOverallLoading}
        />
        <div>
          <MetricCard
            title="Unrealized P&L"
            value={portfolioMetrics.totalGainLoss == null
              ? 'N/A'
              : `${portfolioMetrics.totalGainLoss >= 0 ? '+' : '-'}₹${Math.abs(portfolioMetrics.totalGainLoss).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
            change={portfolioMetrics.totalGainLossPct ?? undefined}
            changeType={portfolioMetrics.totalGainLoss == null || portfolioMetrics.totalGainLoss >= 0 ? 'positive' : 'negative'}
            icon={portfolioMetrics.totalGainLoss != null && portfolioMetrics.totalGainLoss < 0 ? TrendingDown : TrendingUp}
            loading={isOverallLoading}
          />
          {!isOverallLoading && positions.length > 0 && (
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">Uses current live FX for mixed-currency positions.</p>
          )}
        </div>
        <div>
          <MetricCard
            title="Annual Volatility"
            helpKey="annual_volatility"
            value={volCardValue === null ? 'N/A' : `${(volCardValue * 100).toFixed(2)}%`}
            icon={Activity}
            loading={analyticsLoading}
          />
          {!analyticsLoading && volCardValue !== null && instrumentVol !== null && (
            <p data-testid="vol-caption" className="text-xs text-gray-500 dark:text-gray-400 mt-1">
              full-history asset vol{instrumentVolDays !== null ? ` · ${instrumentVolDays}d` : ''}
            </p>
          )}
          {!analyticsLoading && volCardValue === null && (
            <p className="text-xs text-gray-500 dark:text-gray-400 mt-2 px-1 leading-snug">
              Holding-window realized vol (√252 annualized) — needs ≥ 30 trading days
            </p>
          )}
        </div>
        <MetricCard
          title="Diversification Score"
          helpKey="diversification_score"
          value={portfolioMetrics.diversificationScore === null
            ? 'N/A'
            : `${portfolioMetrics.diversificationScore.toFixed(1)}%`}
          icon={Shield}
          loading={analyticsLoading}
        />
      </div>

      {/* Portfolio Health Brief Strip (Wave 5B) */}
      {positions.length > 0 && healthBrief && healthBrief.items.length > 0 && (
        <div
          data-testid="portfolio-health-brief"
          className="bg-white dark:bg-gray-800 rounded-xl shadow-md p-5 border border-gray-200 dark:border-gray-700"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div className="flex items-center gap-2">
              <Shield className="w-5 h-5 text-indigo-600 dark:text-indigo-400" />
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                Portfolio Health Brief
              </h2>
            </div>
            <div className="flex items-center gap-2 text-xs text-gray-500 dark:text-gray-400">
              {healthBrief.benchmark_basis && (
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-indigo-50 dark:bg-indigo-950/40 text-indigo-700 dark:text-indigo-300 border border-indigo-200/70 dark:border-indigo-800/60 font-medium">
                  <span>{healthBrief.benchmark_basis}</span>
                  <MetricHelp metric="tri_benchmark" align="right" />
                </span>
              )}
              {healthBrief.as_of && (
                <span className="font-mono">As of {healthBrief.as_of}</span>
              )}
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
            {healthBrief.items.map((item, idx) => {
              const sevKey = (item.severity || 'info').toLowerCase();
              const sevClass =
                HEALTH_SEVERITY_BADGE[sevKey] ??
                'bg-gray-100 text-gray-800 border-gray-200 dark:bg-gray-700 dark:text-gray-200 dark:border-gray-600';
              return (
                <div
                  key={item.id ?? `${item.title}-${idx}`}
                  className="flex flex-col justify-between gap-2.5 rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/70 dark:bg-gray-900/40 p-3.5"
                >
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className={`inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-bold uppercase tracking-wide border ${sevClass}`}
                      >
                        {sevKey.toUpperCase()}
                      </span>
                      {item.category && (
                        <span className="text-[11px] text-gray-500 dark:text-gray-400 capitalize">
                          {item.category}
                        </span>
                      )}
                    </div>
                    <h3 className="text-sm font-semibold text-gray-900 dark:text-white leading-snug">
                      {item.title}
                    </h3>
                    <p className="text-xs text-gray-600 dark:text-gray-300 leading-relaxed">
                      {item.detail}
                    </p>
                  </div>

                  {item.action_route && (
                    <Link
                      href={item.action_route}
                      className="inline-flex items-center text-xs font-semibold text-indigo-600 dark:text-indigo-400 hover:underline"
                    >
                      {item.action_label || 'Review →'}
                    </Link>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Market Regime + Top Risk Drivers */}
      {(regimeInfo || (riskDrivers && riskDrivers.length > 0)) && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {regimeInfo && (
            <Link
              href="/dashboard/regime"
              className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-5 border border-gray-200 dark:border-gray-700 hover:border-blue-300 dark:hover:border-blue-600 transition-colors"
            >
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-xs uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">
                    Market Regime
                  </p>
                  <div className="flex items-center mt-1">
                    <span
                      className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold ${
                        REGIME_CHIP[regimeInfo.current_regime] ??
                        'bg-gray-100 text-gray-800'
                      }`}
                    >
                      {regimeInfo.current_regime.charAt(0).toUpperCase() +
                        regimeInfo.current_regime.slice(1)}
                    </span>
                    <span className="text-xs text-gray-500 dark:text-gray-400 ml-3 tabular-nums">
                      {regimeInfo.stability_pct.toFixed(0)}% stability
                    </span>
                  </div>
                </div>
              </div>
              <span className="text-xs text-blue-600 dark:text-blue-400 font-medium">
                Details →
              </span>
            </Link>
          )}

          {riskDrivers && riskDrivers.length > 0 && (
            <Link
              href="/dashboard/risk-contribution"
              className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-5 border border-gray-200 dark:border-gray-700 hover:border-orange-300 dark:hover:border-orange-600 transition-colors"
            >
              <div className="flex items-center justify-between mb-2">
                <div className="flex items-center space-x-3">
                  <PieChart className="w-6 h-6 text-orange-500" />
                  <p className="text-xs uppercase tracking-wide text-gray-500 dark:text-gray-400">
                    Top Risk Drivers
                  </p>
                </div>
                <span className="text-xs text-orange-600 dark:text-orange-400 font-medium">
                  Details →
                </span>
              </div>
              <div className="space-y-1.5 mt-3">
                {riskDrivers.map(([ticker, share]) => (
                  <div key={ticker} className="flex items-center gap-2">
                    <span className="text-xs font-medium text-gray-700 dark:text-gray-300 w-24 truncate">
                      {ticker}
                    </span>
                    <div className="flex-1 bg-gray-200 dark:bg-gray-700 rounded-full h-1.5 overflow-hidden">
                      <div
                        className="h-1.5 rounded-full bg-orange-500 transition-all duration-300"
                        style={{ width: `${Math.min(100, Math.max(0, share * 100))}%` }}
                      />
                    </div>
                    <span className="text-xs text-gray-600 dark:text-gray-400 w-12 text-right tabular-nums font-mono">
                      {(share * 100).toFixed(0)}%
                    </span>
                  </div>
                ))}
              </div>
            </Link>
          )}
        </div>
      )}

      {/* Risk Metrics Display — progressive disclosure in Simple mode */}
      {isSimpleMode && !showInstitutionalRisk ? (
        <div className="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <Shield className="w-5 h-5 text-blue-600 dark:text-blue-400 shrink-0" />
            <div>
              <div className="text-sm font-semibold text-gray-900 dark:text-white flex items-center gap-2">
                <span>Portfolio Risk Level: {analyticsData.riskScore?.risk_level || 'Evaluating'}</span>
                {portfolioMetrics.riskScore !== null && (
                  <span className="text-xs font-mono tabular-nums px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-200">
                    Score {portfolioMetrics.riskScore.toFixed(0)}/100
                  </span>
                )}
              </div>
              <p className="text-xs text-gray-500 dark:text-gray-400">
                Institutional VaR, CVaR, and GARCH volatility metrics are collapsed in Simple mode.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => setShowInstitutionalRisk(true)}
            className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-blue-400 hover:underline shrink-0"
          >
            Show institutional risk metrics
            <ChevronDown className="w-4 h-4" />
          </button>
        </div>
      ) : (
        <div className="space-y-2">
          {isSimpleMode && (
            <div className="flex justify-end">
              <button
                type="button"
                onClick={() => setShowInstitutionalRisk(false)}
                className="inline-flex items-center gap-1 text-xs font-medium text-gray-500 dark:text-gray-400 hover:text-gray-800 dark:hover:text-gray-200"
              >
                Hide institutional risk metrics
                <ChevronUp className="w-3.5 h-3.5" />
              </button>
            </div>
          )}
          <RiskMetricsDisplay
            data={{
              risk_score: portfolioMetrics.riskScore,
              risk_level: analyticsData.riskScore?.risk_level || 'Unknown',
              annual_volatility: portfolioMetrics.volatility,
              sharpe_ratio: portfolioMetrics.sharpeRatio,
              max_drawdown: portfolioMetrics.maxDrawdown,
              var_95: analyticsData.realizedRisk?.portfolio?.var_95 ?? null,
              cvar_95: analyticsData.realizedRisk?.portfolio?.cvar_95 ?? null,
              forecast_volatility: analyticsData.forecastRisk?.portfolio?.volatility_forecast ?? null,
              forecast_var: analyticsData.forecastRisk?.portfolio?.var_forecast ?? null,
              realized_volatility: analyticsData.summary?.realized_volatility ?? portfolioMetrics.volatility,
            }}
            loading={analyticsLoading}
          />
        </div>
      )}

      {riskScoreDelta && (
        <p data-testid="risk-score-delta-caption" className="text-xs text-gray-500 dark:text-gray-400 -mt-4">
          Risk-score change: {riskScoreDelta.display}
          {riskScoreDelta.reason ? ` — ${riskScoreDelta.reason}` : ''}
        </p>
      )}

      {/* Performance Charts */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <div>
          {performanceFreshnessCaption && (
            <p
              data-testid="performance-freshness-caption"
              className="mb-2 text-xs text-amber-700 dark:text-amber-400"
            >
              {performanceFreshnessCaption}
            </p>
          )}
          <PerformanceChart
            data={performanceData}
            loading={performanceLoading}
            showBenchmark={false}
            currency="INR"
          />
        </div>
        <SectorAllocationChart
          data={sectorData}
          loading={isOverallLoading}
        />
      </div>

      {/* Portfolio Positions Table with Management */}
      <div>
        {exportError && (
          <div
            data-testid="export-error-banner"
            className="mb-4 p-4 bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg flex items-start gap-3"
          >
            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 mt-0.5 shrink-0" />
            <div className="text-sm text-red-800 dark:text-red-300 flex-1">
              <span className="font-semibold">CSV export failed:</span> {exportError}
            </div>
            <button
              type="button"
              onClick={() => setExportError(null)}
              className="text-xs font-semibold text-red-700 dark:text-red-300 hover:underline shrink-0"
            >
              Dismiss
            </button>
          </div>
        )}
        <DataTable
          data={positions}
          columns={positionColumns}
          loading={isOverallLoading}
          searchablePlaceholder="Search positions..."
          exportable={false}
          actions={
            <div className="flex items-center space-x-2">
              <button
                onClick={handleExportCSV}
                className="flex items-center px-3 py-2 text-sm bg-gray-100 dark:bg-gray-700 text-gray-700 dark:text-gray-300 rounded-lg hover:bg-gray-200 dark:hover:bg-gray-600 transition-colors"
              >
                <Download className="w-4 h-4 mr-1" />
                Export
              </button>
              <button
                onClick={() => setShowAddModal(true)}
                className="flex items-center px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white text-sm font-medium rounded-lg transition-colors"
              >
                <TrendingUp className="w-4 h-4 mr-2" />
                Add Position
              </button>
            </div>
          }
        />

        {/* Add Position Modal */}
        <AddPositionModalSimple
          isOpen={showAddModal}
          onClose={() => setShowAddModal(false)}
          onAdd={handleAddPosition}
          currency="INR"
        />
      </div>

      {/* Quick Actions */}
      <div className="bg-white dark:bg-gray-800 rounded-lg shadow-md p-6 border border-gray-200 dark:border-gray-700">
        <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-4">
          Quick Actions
        </h3>
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          <button
            type="button"
            onClick={() => router.push('/dashboard/action-center')}
            className="p-4 text-left rounded-lg border border-indigo-200 dark:border-indigo-700/70 bg-indigo-50/50 dark:bg-indigo-950/30 hover:bg-indigo-50 dark:hover:bg-indigo-950/50 transition-colors"
          >
            <Sparkles className="w-6 h-6 text-indigo-600 dark:text-indigo-400 mb-2" />
            <div className="text-sm font-semibold text-gray-900 dark:text-white flex items-center gap-1">
              Action Center
              <ArrowRight className="w-3.5 h-3.5" />
            </div>
          </button>

          <button
            type="button"
            onClick={() => setShowAddModal(true)}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <TrendingUp className="w-6 h-6 text-green-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Add Position
            </div>
          </button>

          <button
            type="button"
            onClick={() => router.push('/dashboard/ledger')}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <BookOpen className="w-6 h-6 text-emerald-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Ledger &amp; Tax Lots
            </div>
          </button>

          <button
            type="button"
            onClick={() => router.push('/dashboard/equity-research')}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <FileSearch className="w-6 h-6 text-cyan-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Equity Research
            </div>
          </button>

          <button
            type="button"
            onClick={() => router.push('/dashboard/mutual-funds')}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <Layers className="w-6 h-6 text-teal-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Mutual Funds
            </div>
          </button>

          <button
            type="button"
            onClick={() => router.push('/dashboard/realized-risk')}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <RefreshCw className="w-6 h-6 text-blue-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Risk Analytics
            </div>
          </button>

          <button
            type="button"
            onClick={() => router.push('/dashboard/optimize')}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <Target className="w-6 h-6 text-purple-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Rebalance
            </div>
          </button>

          <button
            type="button"
            onClick={() => router.push('/dashboard/stress-testing')}
            className="p-4 text-left rounded-lg border border-gray-200 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
          >
            <Shield className="w-6 h-6 text-orange-600 mb-2" />
            <div className="text-sm font-medium text-gray-900 dark:text-white">
              Stress Test
            </div>
          </button>
        </div>
      </div>

      {/* Portfolio Health Summary */}
      {positions.length > 0 && (
        <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-6">
          <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-4">
            Portfolio Health Summary
          </h3>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div className="text-center">
              <div className={`text-2xl font-bold tabular-nums ${
                diversificationScore === null
                  ? 'text-gray-500 dark:text-gray-400'
                  : diversificationScore <= 20
                  ? 'text-red-500 dark:text-red-400'
                  : diversificationScore <= 60
                  ? 'text-amber-500 dark:text-amber-400'
                  : 'text-green-600 dark:text-green-400'
              }`}>
                {diversificationScore === null ? 'N/A' : `${diversificationScore.toFixed(1)}%`}
              </div>
              <div className="text-sm text-gray-600 dark:text-gray-400">
                Diversification Score
              </div>
            </div>
            <div className="text-center">
              {/* Weight drift needs every leg's weight. When any is absent the
                  sum is unknown, so drift reads N/A rather than a confident
                  figure for a book the page never actually weighed. */}
              <div className={`text-2xl font-bold tabular-nums ${
                portfolioMetrics.totalWeight === null
                  ? 'text-gray-500 dark:text-gray-400'
                  : ((portfolioMetrics.totalWeight - 1) * 100) >= 0
                    ? 'text-blue-600 dark:text-blue-400'
                    : 'text-amber-500 dark:text-amber-400'
              }`}>
                {portfolioMetrics.totalWeight === null
                  ? 'N/A'
                  : `${((portfolioMetrics.totalWeight - 1) * 100).toFixed(1)}%`}
              </div>
              <div className="text-sm text-gray-600 dark:text-gray-400">
                Weight Drift
              </div>
            </div>
            <div className="text-center">
              <div className="text-2xl font-bold tabular-nums text-purple-600 dark:text-purple-400">
                {sectorData.length}
              </div>
              <div className="text-sm text-gray-600 dark:text-gray-400">
                Sectors Covered
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}