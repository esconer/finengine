'use client';

/**
 * Route-aware horizontal Workspace Hub tab bar.
 * Consolidates related multi-page domains into 5 cohesive hubs without removing
 * or breaking any existing URLs. In Simple Mode, surfaces core tabs plus a
 * compact "+N Pro" button that unlocks the full Pro Quant Lab hub.
 */

import React from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { Sparkles } from 'lucide-react';
import { useUIStore } from '@/lib/store';
import { cn } from '@/lib/utils';

export interface WorkspaceHubTab {
  label: string;
  href: string;
  mode: 'simple' | 'pro';
}

export interface WorkspaceHubDefinition {
  id: string;
  label: string;
  tabs: WorkspaceHubTab[];
}

export const WORKSPACE_HUBS: readonly WorkspaceHubDefinition[] = [
  {
    id: 'portfolio-tax',
    label: 'Portfolio & Tax',
    tabs: [
      { label: 'Holdings & Import', href: '/portfolio/manage', mode: 'simple' },
      { label: 'Ledger & FIFO Lots', href: '/dashboard/ledger', mode: 'simple' },
      { label: 'Tax & Family View', href: '/dashboard/portfolio', mode: 'simple' },
    ],
  },
  {
    id: 'risk-crash',
    label: 'Risk & Crash Lab',
    tabs: [
      { label: 'Risk Studio', href: '/dashboard/risk-studio', mode: 'simple' },
      { label: 'Stress Testing', href: '/dashboard/stress-testing', mode: 'simple' },
      { label: 'Realized', href: '/dashboard/realized-risk', mode: 'pro' },
      { label: 'Forecast (GARCH)', href: '/dashboard/forecast-risk', mode: 'pro' },
      { label: 'Attribution', href: '/dashboard/risk-contribution', mode: 'pro' },
      { label: 'Concentration', href: '/dashboard/concentration', mode: 'pro' },
      { label: 'Liquidity', href: '/dashboard/liquidity', mode: 'pro' },
      { label: 'Vol Sizing', href: '/dashboard/volatility-sizing', mode: 'pro' },
    ],
  },
  {
    id: 'strategy-goals',
    label: 'Strategy & Goals',
    tabs: [
      { label: 'Goal & SIP', href: '/dashboard/monte-carlo', mode: 'simple' },
      { label: 'Optimizer', href: '/dashboard/optimize', mode: 'simple' },
      { label: 'Backtest', href: '/dashboard/backtest', mode: 'pro' },
      { label: 'Tear-Sheet', href: '/dashboard/tear-sheet', mode: 'pro' },
    ],
  },
  {
    id: 'research-quant',
    label: 'Research & Quant',
    tabs: [
      { label: 'Equity Research', href: '/dashboard/equity-research', mode: 'simple' },
      { label: 'Mutual Funds', href: '/dashboard/mutual-funds', mode: 'simple' },
      { label: 'Screener', href: '/dashboard/screener-studio', mode: 'pro' },
      { label: 'Derivatives (OMON)', href: '/dashboard/derivatives', mode: 'pro' },
      { label: 'Pairs', href: '/dashboard/pairs', mode: 'pro' },
      { label: 'Factors', href: '/dashboard/factor-exposure', mode: 'pro' },
    ],
  },
  {
    id: 'macro-wire',
    label: 'Macro & Wire',
    tabs: [
      { label: 'Filings & Alerts', href: '/dashboard/alerts', mode: 'simple' },
      { label: 'Macro & FX', href: '/dashboard/macro', mode: 'simple' },
      { label: 'NSE Flows', href: '/dashboard/india-flows', mode: 'pro' },
      { label: 'Market Regime', href: '/dashboard/regime', mode: 'pro' },
    ],
  },
];

function isRouteMatch(pathname: string, href: string): boolean {
  if (!pathname) return false;
  const cleanPath = pathname.length > 1 && pathname.endsWith('/') ? pathname.slice(0, -1) : pathname;
  return cleanPath === href || cleanPath.startsWith(`${href}/`);
}

export function WorkspaceHubTabs({ className }: { className?: string }) {
  const pathname = usePathname();
  const experienceMode = useUIStore((s) => s.experienceMode) ?? 'simple';
  const setExperienceMode = useUIStore((s) => s.setExperienceMode);

  const activeHub = WORKSPACE_HUBS.find((hub) =>
    hub.tabs.some((tab) => isRouteMatch(pathname, tab.href))
  );

  if (!activeHub) return null;

  const visibleTabs = activeHub.tabs.filter(
    (tab) =>
      experienceMode === 'pro' ||
      tab.mode === 'simple' ||
      isRouteMatch(pathname, tab.href)
  );
  const hiddenProCount = activeHub.tabs.length - visibleTabs.length;

  return (
    <nav
      aria-label={`${activeHub.label} workspace tabs`}
      data-testid="workspace-hub-tabs"
      className={cn(
        'mb-3 flex items-center gap-2 overflow-x-auto pb-1 scrollbar-thin',
        className
      )}
    >
      <span className="shrink-0 text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400 pr-1">
        {activeHub.label}
      </span>

      <div className="inline-flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/80 p-1">
        {visibleTabs.map((tab) => {
          const active = isRouteMatch(pathname, tab.href);
          return (
            <Link
              key={tab.href}
              href={tab.href}
              aria-current={active ? 'page' : undefined}
              className={cn(
                'shrink-0 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors whitespace-nowrap',
                active
                  ? 'bg-blue-600 text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white'
              )}
            >
              {tab.label}
            </Link>
          );
        })}

        {experienceMode === 'simple' && hiddenProCount > 0 && (
          <button
            type="button"
            onClick={() => setExperienceMode?.('pro')}
            data-testid="workspace-hub-unlock-pro"
            aria-label={`Unlock ${hiddenProCount} Pro tabs in ${activeHub.label}`}
            className="shrink-0 inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-medium text-indigo-700 dark:text-indigo-300 bg-indigo-50 dark:bg-indigo-950/50 hover:bg-indigo-100 dark:hover:bg-indigo-900/60 transition-colors whitespace-nowrap"
          >
            <Sparkles className="w-3 h-3" />
            <span>+{hiddenProCount} Pro</span>
          </button>
        )}
      </div>
    </nav>
  );
}

export default WorkspaceHubTabs;
