/**
 * Header component for the FinEngine dashboard
 * Features user controls, User Guide trigger, notifications, and responsive mobile navigation
 */

'use client';

import React, { useState } from 'react';
import {
  Moon,
  Sun,
  Menu,
  RefreshCw,
  Activity,
  FileDown,
  HelpCircle,
} from 'lucide-react';
import { useUIStore, usePortfolioStore } from '@/lib/store';
// Type-only, so it is erased at compile time and costs no runtime edge.
// `ExportService` is reached through `await import()` in the handler below.
import type { RiskMetricsSnapshot } from '@/lib/export';
import api from '@/lib/api';
import { useNotifications } from '@/hooks/useRealTime';
import { formatRelativeTime } from '@/components/ui/LoadingState';
import { openFeatureGuide } from './FeatureGuideDrawer';
import { cn } from '@/lib/utils';

/**
 * Collect the risk figures the review PDF is allowed to quote.
 *
 * `allSettled` on purpose: these three routes fail independently, and a route
 * that fails leaves its own block `undefined` so the document omits that
 * section's sentences. Nothing is substituted from a neighbouring route and no
 * failure is converted into a number — a PDF that silently drops its risk
 * section is recoverable, one that invents it is not.
 */
async function loadRiskMetrics(): Promise<RiskMetricsSnapshot> {
  const [contribution, limits, liquidity] = await Promise.allSettled([
    api.get<RiskMetricsSnapshot['riskContribution']>('/analytics/risk-contribution'),
    api.get<RiskMetricsSnapshot['liquidityLimits']>('/analytics/liquidity-limits'),
    api.get<RiskMetricsSnapshot['liquidity']>('/analytics/liquidity'),
  ]);

  const snapshot: RiskMetricsSnapshot = {};
  if (contribution.status === 'fulfilled') {
    snapshot.riskContribution = contribution.value?.data ?? null;
  } else {
    console.error('Risk contribution unavailable for PDF export:', contribution.reason);
  }
  if (limits.status === 'fulfilled') {
    snapshot.liquidityLimits = limits.value?.data ?? null;
  } else {
    console.error('Liquidity limits unavailable for PDF export:', limits.reason);
  }
  if (liquidity.status === 'fulfilled') {
    snapshot.liquidity = liquidity.value?.data ?? null;
  } else {
    console.error('Liquidity score unavailable for PDF export:', liquidity.reason);
  }
  return snapshot;
}

interface HeaderProps {
  title?: string;
  subtitle?: string;
  onMenuClick?: () => void;
  className?: string;
}

export function Header({ title, subtitle, onMenuClick, className }: HeaderProps) {
  const darkMode = useUIStore((s) => s.darkMode);
  const toggleDarkMode = useUIStore((s) => s.toggleDarkMode);
  const liveDataMode = useUIStore((s) => s.liveDataMode);
  const toggleLiveDataMode = useUIStore((s) => s.toggleLiveDataMode);
  const experienceMode = useUIStore((s) => s.experienceMode);
  const setExperienceMode = useUIStore((s) => s.setExperienceMode);
  const analyticsWindow = useUIStore((s) => s.analyticsWindow);
  const setAnalyticsWindow = useUIStore((s) => s.setAnalyticsWindow);
  const lastUpdated = useUIStore((s) => s.lastUpdated);
  const portfolioState = usePortfolioStore((state) => state);
  const { positions, positionCount, fetchPortfolio, isLoading } = portfolioState;
  const { addNotification } = useNotifications();
  const portfolioCount = positionCount || positions.length;
  const [isExportingPdf, setIsExportingPdf] = useState(false);

  const handleRefresh = async () => {
    try {
      const refreshed = await fetchPortfolio();
      if (!refreshed) {
        throw new Error('Portfolio refresh failed');
      }
    } catch (error) {
      console.error('Failed to refresh portfolio:', error);
      addNotification('error', 'Refresh Failed', "Couldn't fetch portfolio data. Try again.");
    }
  };

  const handleExportPdf = async () => {
    setIsExportingPdf(true);
    try {
      const totalVal = positions.reduce(
        (sum, p) => sum + (p.market_value_base ?? p.market_value ?? 0),
        0
      );
      const riskMetrics = await loadRiskMetrics();
      const { ExportService } = await import('@/lib/export');
      await ExportService.exportInstitutionalReviewPDF({
        positions,
        totalValue: totalVal,
        currency: 'INR',
        riskMetrics,
      });
      addNotification('success', 'PDF Exported', 'Institutional review downloaded.');
    } catch (error) {
      console.error('Failed to export PDF:', error);
      addNotification('error', 'Export Failed', "Couldn't generate the PDF review.");
    } finally {
      setIsExportingPdf(false);
    }
  };

  return (
    <header
      className={cn(
        'bg-white dark:bg-slate-950 border-b border-slate-200 dark:border-slate-800 px-4 lg:px-6 py-3.5',
        className
      )}
    >
      <div className="flex items-center justify-between gap-3">
        {/* Left side - Mobile menu + Title */}
        <div className="flex items-center space-x-3 min-w-0">
          {onMenuClick && (
            <button
              type="button"
              onClick={onMenuClick}
              className="lg:hidden p-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
              aria-label="Open menu"
            >
              <Menu className="w-5 h-5 text-slate-600 dark:text-slate-400" />
            </button>
          )}

          <div className="min-w-0">
            {title && (
              <p className="text-lg sm:text-xl font-semibold tracking-tight text-slate-900 dark:text-white truncate">
                {title}
              </p>
            )}
            {subtitle && (
              <p className="text-xs sm:text-sm text-slate-500 dark:text-slate-400 truncate">
                {subtitle}
              </p>
            )}
          </div>
        </div>

        {/* Right side - Controls and user actions */}
        <div className="flex items-center gap-2 sm:gap-2.5 shrink-0">
          {/* Portfolio info */}
          <div className="hidden 2xl:flex items-center gap-3 text-xs text-slate-500 dark:text-slate-400 pr-1">
            <div className="flex items-center gap-1 tabular-nums">
              <Activity className="w-3.5 h-3.5" />
              <span>{portfolioCount} positions</span>
            </div>
            <div className="flex items-center gap-1">
              <span>Last updated: {formatRelativeTime(lastUpdated)}</span>
            </div>
          </div>

          {/* Interactive User Guide trigger */}
          <button
            type="button"
            onClick={() => openFeatureGuide('this-page')}
            data-testid="header-guide-btn"
            aria-label="Open FinEngine User Guide"
            title="Open FinEngine User Guide (Shift+?)"
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium text-blue-700 dark:text-blue-300 bg-blue-50 dark:bg-blue-950/50 hover:bg-blue-100 dark:hover:bg-blue-900/60 border border-blue-200/80 dark:border-blue-800/60 transition-colors"
          >
            <HelpCircle className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">Guide</span>
          </button>

          {/* Simple | Pro Mode Toggle */}
          <div
            role="group"
            aria-label="Interface complexity mode"
            data-testid="experience-mode-toggle"
            className="inline-flex items-center rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-100 dark:bg-slate-900 p-0.5 text-xs font-medium"
          >
            <button
              type="button"
              onClick={() => setExperienceMode('simple')}
              aria-pressed={experienceMode === 'simple'}
              className={cn(
                'px-2.5 py-1 rounded-md transition-all',
                experienceMode === 'simple'
                  ? 'bg-white dark:bg-slate-800 text-blue-700 dark:text-blue-300 shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
              )}
              title="Simple mode: 7 focused workspaces with plain-English helpers"
            >
              Simple
            </button>
            <button
              type="button"
              onClick={() => setExperienceMode('pro')}
              aria-pressed={experienceMode === 'pro'}
              className={cn(
                'px-2.5 py-1 rounded-md transition-all',
                experienceMode === 'pro'
                  ? 'bg-indigo-600 text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
              )}
              title="Pro mode: Unlock full Quant Lab (GARCH, Factors, Pairs, Regime, Derivatives)"
            >
              Pro
            </button>
          </div>

          {/* Synced Analytics Window Pill */}
          <div
            role="group"
            aria-label="Analytics time window"
            data-testid="analytics-window-selector"
            className="hidden xl:inline-flex items-center rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 p-0.5 text-[11px] font-mono"
          >
            {(['3M', '6M', '1Y', '3Y', 'HELD'] as const).map((win) => (
              <button
                key={win}
                type="button"
                onClick={() => setAnalyticsWindow(win)}
                aria-pressed={analyticsWindow === win}
                className={cn(
                  'px-2 py-1 rounded transition-colors',
                  analyticsWindow === win
                    ? 'bg-blue-600 text-white font-semibold'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                )}
              >
                {win}
              </button>
            ))}
          </div>

          {/* Live data toggle */}
          <button
            type="button"
            onClick={toggleLiveDataMode}
            aria-label="Toggle live data"
            aria-pressed={liveDataMode}
            className={cn(
              'flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium transition-colors border',
              liveDataMode
                ? 'bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800/60'
                : 'bg-slate-100 dark:bg-slate-900 text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-800'
            )}
          >
            <RefreshCw
              className={cn('w-3.5 h-3.5', liveDataMode && 'animate-spin')}
            />
            <span className="hidden sm:inline">Live</span>
          </button>

          {/* Export PDF Tear-Sheet */}
          <button
            type="button"
            onClick={handleExportPdf}
            disabled={portfolioCount === 0 || isExportingPdf}
            className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium bg-slate-100 hover:bg-slate-200 dark:bg-slate-900 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 border border-slate-200 dark:border-slate-700 transition disabled:opacity-50"
            title="Download Institutional PDF Review"
          >
            <FileDown
              className={cn('w-3.5 h-3.5 text-indigo-500', isExportingPdf && 'animate-spin')}
            />
            <span className="hidden md:inline">Export PDF</span>
          </button>

          {/* Refresh button */}
          <button
            type="button"
            onClick={handleRefresh}
            disabled={isLoading}
            className="p-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors disabled:opacity-50"
            aria-label="Refresh data"
          >
            <RefreshCw
              className={cn(
                'w-4 h-4 text-slate-600 dark:text-slate-400',
                isLoading && 'animate-spin'
              )}
            />
          </button>

          {/* Dark mode toggle */}
          <button
            type="button"
            onClick={toggleDarkMode}
            aria-label="Toggle dark mode"
            aria-pressed={darkMode}
            className="p-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
          >
            {darkMode ? (
              <Sun className="w-4 h-4 text-slate-600 dark:text-slate-400" />
            ) : (
              <Moon className="w-4 h-4 text-slate-600 dark:text-slate-400" />
            )}
          </button>
        </div>
      </div>
    </header>
  );
}

export default Header;