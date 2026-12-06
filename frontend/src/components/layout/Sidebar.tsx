/**
 * Sidebar navigation component for the FinEngine dashboard.
 * Simple Mode presents 7 focused everyday workspaces + Settings footer + Unlock Pro CTA.
 * Pro Mode organizes all 27 routes into 5 collapsible domain hubs (expanded by default)
 * with compact single-line rows, mnemonic badges, and tooltip descriptions.
 */

'use client';

import React, { useState } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import {
  LayoutDashboard,
  TrendingDown,
  TrendingUp,
  Target,
  TestTube,
  BarChart3,
  Droplets,
  Zap,
  ChevronLeft,
  ChevronRight,
  ChevronDown,
  Settings,
  Newspaper,
  PieChart,
  SlidersHorizontal,
  Radar,
  BookOpen,
  Filter,
  FileText,
  Landmark,
  Activity,
  Receipt,
  Globe,
  Terminal,
  Bell,
  Briefcase,
  History,
} from 'lucide-react';

import { cn } from '@/lib/utils';
import { openCommandBar } from './CommandBar';
import { useUIStore } from '@/lib/store';

export interface NavigationItem {
  name: string;
  simpleName?: string;
  href: string;
  icon: React.ComponentType<{ className?: string }>;
  description?: string;
  title?: string;
  subtitle?: string;
  mnemonic?: string;
  footer?: boolean;
}

export const navigation: NavigationItem[] = [
  {
    name: 'Summary',
    href: '/dashboard',
    icon: LayoutDashboard,
    description: 'Portfolio overview and key metrics',
    title: 'Portfolio Summary',
    subtitle: 'Overview of your portfolio performance and key metrics',
    mnemonic: 'PORT',
  },
  {
    name: 'Action Center',
    href: '/dashboard/action-center',
    icon: Zap,
    description: 'What to buy, sell, harvest & how much',
    title: 'Portfolio Decision & Action Center',
    subtitle: 'Prioritized buy/trim/harvest tickets, fresh-cash deployment & trade evaluator',
    mnemonic: 'ACT',
  },
  {
    name: 'Portfolio Management',
    simpleName: 'Holdings & Tax',
    href: '/portfolio/manage',
    icon: BarChart3,
    description: 'Manage holdings, broker CSV import, FIFO ledger & tax views',
    title: 'Portfolio Management',
    subtitle: 'Add, edit, or bulk-import your holdings and manage tax lots',
    mnemonic: 'MANAGE',
  },
  {
    name: 'Portfolio Ledger',
    href: '/dashboard/ledger',
    icon: Receipt,
    description: 'Transactions, FIFO tax lots, STCG/LTCG gains & XIRR',
    title: 'Portfolio Ledger & Tax Lots',
    subtitle: 'Transaction blotter, FIFO tax lots, realized STCG/LTCG gains, and portfolio XIRR',
    mnemonic: 'LEDGER',
  },
  {
    name: 'Tax & Corp Actions',
    href: '/dashboard/portfolio',
    icon: Briefcase,
    description: 'Indian STCG/LTCG tax report, broker CSV import & corporate actions',
    title: 'Portfolio & Institutional Ledger',
    subtitle: 'Holdings, Indian capital gains tax report, CSV tradebook import & corporate actions',
    mnemonic: 'TAX',
  },
  {
    name: 'Risk Studio',
    href: '/dashboard/risk-studio',
    icon: Zap,
    description: 'Consolidated multi-model risk canvas',
    subtitle: 'Consolidated Euler attribution, EVT tail risk, Copula matrix & Vol Cones',
    mnemonic: 'RISK',
  },
  {
    name: 'Stress Testing',
    href: '/dashboard/stress-testing',
    icon: TestTube,
    description: 'Portfolio stress testing scenarios',
    subtitle: 'Portfolio stress testing scenarios and impact analysis',
    mnemonic: 'STRESS',
  },
  {
    name: 'Realized Risk',
    href: '/dashboard/realized-risk',
    icon: TrendingDown,
    description: 'Historical risk metrics and performance',
    subtitle: 'Historical risk metrics and portfolio performance analysis',
    mnemonic: 'REALIZED',
  },
  {
    name: 'Forecast Risk',
    href: '/dashboard/forecast-risk',
    icon: TrendingUp,
    description: 'Future risk projections and VaR forecasts',
    subtitle: 'Future risk projections and Value-at-Risk forecasts',
    mnemonic: 'GARCH',
  },
  {
    name: 'Risk Contribution',
    href: '/dashboard/risk-contribution',
    icon: PieChart,
    description: 'Which positions drive your risk',
    subtitle: 'Euler decomposition of risk per position and tail attribution',
    mnemonic: 'ATTRIB',
  },
  {
    name: 'Concentration',
    href: '/dashboard/concentration',
    icon: BarChart3,
    description: 'Portfolio concentration metrics',
    subtitle: 'Portfolio concentration metrics and diversification analysis',
    mnemonic: 'CONC',
  },
  {
    name: 'Liquidity',
    href: '/dashboard/liquidity',
    icon: Droplets,
    description: 'Liquidity analysis and metrics',
    subtitle: 'Portfolio liquidity analysis and trading constraints',
    mnemonic: 'LIQ',
  },
  {
    name: 'Volatility Sizing',
    href: '/dashboard/volatility-sizing',
    icon: Zap,
    description: 'Dynamic position sizing based on volatility',
    subtitle: 'Dynamic position sizing based on volatility models',
    mnemonic: 'VOLSIZE',
  },
  {
    name: 'Goal Probability',
    simpleName: 'Goal & SIP Planner',
    href: '/dashboard/monte-carlo',
    icon: Target,
    description: 'Monte Carlo odds of hitting a target',
    subtitle: 'Monte Carlo odds of hitting a target from your own return history',
    mnemonic: 'MC',
  },
  {
    name: 'Optimizer',
    href: '/dashboard/optimize',
    icon: SlidersHorizontal,
    description: 'Rebalance within your holdings',
    title: 'Portfolio Optimizer',
    subtitle: 'Rebalance within your holdings across four strategies',
    mnemonic: 'OPTIMIZE',
  },
  {
    name: 'Backtest',
    href: '/dashboard/backtest',
    icon: History,
    description: 'PIT-masked walk-forward strategy backtester',
    title: 'Walk-Forward Strategy Backtest',
    subtitle: 'Out-of-sample rolling rebalances with PIT universe masking and transaction friction',
    mnemonic: 'BTST',
  },
  {
    name: 'Tear-Sheet',
    href: '/dashboard/tear-sheet',
    icon: Newspaper,
    description: 'Full performance suite vs NIFTY 50',
    title: 'Performance Tear-Sheet',
    subtitle: 'Your portfolio against NIFTY 50 via the quantstats suite',
    mnemonic: 'TEAR',
  },
  {
    name: 'Equity Research',
    href: '/dashboard/equity-research',
    icon: BookOpen,
    description: 'Bloomberg-grade equity terminal, concall audio & financial models',
    mnemonic: 'FA',
  },
  {
    name: 'Mutual Funds',
    href: '/dashboard/mutual-funds',
    icon: Landmark,
    description: 'AMFI scheme explorer, NAV trends & risk metrics',
    title: 'Mutual Funds Explorer',
    subtitle: 'Search AMFI schemes, inspect NAV history, volatility & drawdowns',
    mnemonic: 'MF',
  },
  {
    name: 'Screener Studio',
    href: '/dashboard/screener-studio',
    icon: Filter,
    description: 'Coffee Can, Magic Formula & compounder screens',
    mnemonic: 'EQS',
  },
  {
    name: 'Derivatives',
    href: '/dashboard/derivatives',
    icon: Activity,
    description: 'Option chain, Greeks, PCR, Max Pain & Strategy Payoff',
    title: 'Derivatives & Options Desk (OMON)',
    subtitle: 'Split option chain, Greeks, PCR, Max Pain strike & multi-leg strategy payoff builder',
    mnemonic: 'OMON',
  },
  {
    name: 'Pairs Scanner',
    href: '/dashboard/pairs',
    icon: Radar,
    description: 'Cointegration & statistical arbitrage scanner',
    title: 'Cointegration & Pairs Scanner',
    subtitle: 'Engle-Granger & Johansen rank tests with OU half-life estimates',
    mnemonic: 'PAIRS',
  },
  {
    name: 'Factor Exposure',
    href: '/dashboard/factor-exposure',
    icon: Target,
    description: 'Multi-factor risk analysis',
    subtitle: 'Multi-factor risk analysis and exposure metrics',
    mnemonic: 'FACTOR',
  },
  {
    name: 'Filings & Alerts',
    href: '/dashboard/alerts',
    icon: Bell,
    description: 'Corporate filings, bulk/block deals, alert rules & lake sync',
    title: 'Filings, Alerts & Lake Sync',
    subtitle: 'Corporate filings wire, bulk/block deals, local alert rules, and data lake freshness',
    mnemonic: 'NEWS',
  },
  {
    name: 'Macro & FX',
    href: '/dashboard/macro',
    icon: Globe,
    description: 'India FX cross-rates, G-Sec yields, RBI repo & NSDL FPI flows',
    title: 'India Macro, FX & FPI Flows',
    subtitle: 'INR FX cross-rates, sovereign yields, RBI policy rates, and monthly NSDL FPI flows',
    mnemonic: 'FX',
  },
  {
    name: 'India Microstructure',
    href: '/dashboard/india-flows',
    icon: Zap,
    description: 'NSE delivery spikes & institutional flows',
    title: 'India Flows & Microstructure',
    subtitle: 'NSE delivery % spikes, institutional cash flows, and ADV limits',
    mnemonic: 'FLOWS',
  },
  {
    name: 'Market Regime',
    href: '/dashboard/regime',
    icon: Radar,
    description: 'HMM state of NIFTY and your book',
    subtitle: 'Hidden-Markov state of NIFTY and your portfolio inside it',
    mnemonic: 'REGIME',
  },
  {
    name: 'AI Context',
    href: '/dashboard/ai-context',
    icon: FileText,
    description: 'Export portfolio analytics for AI',
    subtitle: 'Generate a JSON or Markdown snapshot of your portfolio analytics',
    mnemonic: 'AI',
  },
  {
    name: 'Settings',
    href: '/dashboard/settings',
    icon: Settings,
    description: 'Configure dashboard preferences and data sources',
    subtitle: 'Configure dashboard preferences and data sources',
    footer: true,
  },
];

/** 7 focused everyday workspaces shown in Simple Mode */
const SIMPLE_MODE_HREFS = new Set<string>([
  '/dashboard',
  '/dashboard/action-center',
  '/portfolio/manage',
  '/dashboard/stress-testing',
  '/dashboard/monte-carlo',
  '/dashboard/equity-research',
  '/dashboard/mutual-funds',
  '/dashboard/alerts',
]);

interface ProDomainHub {
  id: string;
  label: string;
  hrefs: readonly string[];
}

/** 5 collapsible domain hubs in Pro Mode covering all 27 non-footer routes */
const PRO_DOMAIN_HUBS: readonly ProDomainHub[] = [
  {
    id: 'core-portfolio',
    label: 'Core & Portfolio',
    hrefs: [
      '/dashboard',
      '/dashboard/action-center',
      '/portfolio/manage',
      '/dashboard/ledger',
      '/dashboard/portfolio',
    ],
  },
  {
    id: 'risk-tail',
    label: 'Risk & Tail Analytics',
    hrefs: [
      '/dashboard/risk-studio',
      '/dashboard/stress-testing',
      '/dashboard/realized-risk',
      '/dashboard/forecast-risk',
      '/dashboard/risk-contribution',
      '/dashboard/concentration',
      '/dashboard/liquidity',
      '/dashboard/volatility-sizing',
    ],
  },
  {
    id: 'strategy-goals',
    label: 'Strategy & Goals',
    hrefs: [
      '/dashboard/monte-carlo',
      '/dashboard/optimize',
      '/dashboard/backtest',
      '/dashboard/tear-sheet',
    ],
  },
  {
    id: 'research-quant',
    label: 'Research & Quant',
    hrefs: [
      '/dashboard/equity-research',
      '/dashboard/mutual-funds',
      '/dashboard/screener-studio',
      '/dashboard/derivatives',
      '/dashboard/pairs',
      '/dashboard/factor-exposure',
    ],
  },
  {
    id: 'macro-system',
    label: 'Macro, Wire & System',
    hrefs: [
      '/dashboard/alerts',
      '/dashboard/macro',
      '/dashboard/india-flows',
      '/dashboard/regime',
      '/dashboard/ai-context',
    ],
  },
];

interface SidebarProps {
  isCollapsed?: boolean;
  onToggleCollapse?: () => void;
  className?: string;
}

export function Sidebar({ isCollapsed = false, onToggleCollapse, className }: SidebarProps) {
  const pathname = usePathname();
  const experienceMode = useUIStore((s) => s.experienceMode) ?? 'simple';
  const toggleExperienceMode = useUIStore((s) => s.toggleExperienceMode);
  const [collapsedHubs, setCollapsedHubs] = useState<Record<string, boolean>>({});

  const navByHref = React.useMemo(
    () => new Map(navigation.map((item) => [item.href, item])),
    []
  );

  const isActiveRoute = (href: string) => {
    if (href === '/dashboard') {
      return pathname === '/dashboard' || pathname === '/dashboard/';
    }
    return pathname === href || pathname.startsWith(`${href}/`);
  };

  const toggleHub = (hubId: string) => {
    setCollapsedHubs((prev) => ({ ...prev, [hubId]: !prev[hubId] }));
  };

  const renderNavItem = (item: NavigationItem, displayLabel: string) => {
    const isActive = isActiveRoute(item.href);
    const Icon = item.icon;
    const tooltip = item.description
      ? item.mnemonic
        ? `${displayLabel} (${item.mnemonic}) — ${item.description}`
        : `${displayLabel} — ${item.description}`
      : item.mnemonic
        ? `${displayLabel} (${item.mnemonic})`
        : displayLabel;

    return (
      <Link
        key={item.href}
        href={item.href}
        aria-current={isActive ? 'page' : undefined}
        title={tooltip}
        className={cn(
          'group flex items-center rounded-lg px-2.5 py-1.5 text-sm font-medium transition-colors',
          isActive
            ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300 ring-1 ring-inset ring-blue-200/80 dark:ring-blue-800/60'
            : 'text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800/80 hover:text-slate-950 dark:hover:text-white',
          isCollapsed ? 'justify-center px-2' : 'justify-start'
        )}
      >
        <Icon
          className={cn(
            'flex-shrink-0 w-4 h-4 transition-colors',
            isActive
              ? 'text-blue-600 dark:text-blue-400'
              : 'text-slate-500 dark:text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200'
          )}
        />

        {!isCollapsed && (
          <div className="ml-2.5 min-w-0 flex-1 flex items-center justify-between gap-2">
            <span className="block text-[13px] font-medium truncate">
              {displayLabel}
            </span>
            {item.mnemonic && (
              <span
                className={cn(
                  'shrink-0 px-1.5 py-0.5 text-[10px] font-mono font-semibold rounded border leading-none',
                  isActive
                    ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/40'
                    : 'bg-slate-100 dark:bg-slate-900 text-slate-500 dark:text-slate-400 border-slate-200 dark:border-slate-700/80'
                )}
              >
                {item.mnemonic}
              </span>
            )}
          </div>
        )}
      </Link>
    );
  };

  // In Simple Mode, render the 7 focused everyday workspaces (+ active route if deep-linked to a Pro route)
  const simpleModeItems = React.useMemo(() => {
    const items: NavigationItem[] = [];
    for (const item of navigation) {
      if (item.footer) continue;
      if (SIMPLE_MODE_HREFS.has(item.href) || isActiveRoute(item.href)) {
        items.push(item);
      }
    }
    return items;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pathname]);

  return (
    <aside
      className={cn(
        'relative flex flex-col bg-white dark:bg-slate-950 border-r border-slate-200 dark:border-slate-800 transition-all duration-300 ease-in-out',
        isCollapsed ? 'w-16' : 'w-64',
        className
      )}
    >
      {/* Brand Header */}
      <div className="flex items-center justify-between px-4 py-3.5 border-b border-slate-200 dark:border-slate-800">
        {!isCollapsed && (
          <div className="flex items-center space-x-2.5">
            <div className="flex items-center justify-center w-8 h-8 bg-blue-600 rounded-lg shadow-sm">
              <BarChart3 className="w-4 h-4 text-white" />
            </div>
            <span className="text-base font-semibold tracking-tight text-slate-900 dark:text-white">
              FinEngine
            </span>
          </div>
        )}

        {onToggleCollapse && (
          <button
            type="button"
            onClick={onToggleCollapse}
            className="p-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
            aria-label={isCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          >
            {isCollapsed ? (
              <ChevronRight className="w-4 h-4 text-slate-600 dark:text-slate-400" />
            ) : (
              <ChevronLeft className="w-4 h-4 text-slate-600 dark:text-slate-400" />
            )}
          </button>
        )}
      </div>

      {/* Bloomberg <GO> Command Bar Trigger */}
      <div className="px-3 pt-3 pb-1">
        <button
          type="button"
          onClick={openCommandBar}
          data-testid="sidebar-command-trigger"
          title="Open Terminal Command Bar (Cmd+K or /)"
          aria-label="Open Terminal Command Bar"
          className={cn(
            'w-full flex items-center rounded-lg border border-slate-700/80 bg-slate-900 text-slate-200 hover:border-amber-500/60 hover:text-amber-200 transition-colors',
            isCollapsed ? 'justify-center p-2' : 'justify-between px-3 py-2'
          )}
        >
          <span className="flex items-center gap-2 min-w-0">
            <Terminal className="w-4 h-4 text-amber-400 shrink-0" />
            {!isCollapsed && (
              <span className="text-xs font-mono font-semibold truncate">
                Terminal &lt;GO&gt;
              </span>
            )}
          </span>
          {!isCollapsed && (
            <kbd className="px-1.5 py-0.5 text-[10px] font-mono bg-slate-800 text-amber-300 border border-slate-700 rounded">
              ⌘K
            </kbd>
          )}
        </button>
      </div>

      {/* Main Navigation */}
      <nav aria-label="Primary navigation" className="flex-1 px-2.5 py-3 space-y-3 overflow-y-auto">
        {experienceMode === 'simple' ? (
          <div className="space-y-1">
            {!isCollapsed && (
              <div className="px-2.5 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400 dark:text-slate-500">
                Workspaces
              </div>
            )}
            {simpleModeItems.map((item) =>
              renderNavItem(item, item.simpleName ?? item.name)
            )}

            {!isCollapsed && (
              <div className="px-1 pt-3">
                <button
                  type="button"
                  onClick={toggleExperienceMode}
                  data-testid="sidebar-unlock-pro"
                  className="w-full rounded-xl border border-dashed border-indigo-300 dark:border-indigo-700/80 bg-indigo-50/70 dark:bg-indigo-950/35 px-3 py-2.5 text-left text-xs text-indigo-700 dark:text-indigo-300 hover:bg-indigo-100/70 dark:hover:bg-indigo-950/60 transition-colors"
                >
                  <span className="font-semibold block">Unlock Pro Quant Lab</span>
                  <span className="text-[11px] text-indigo-600/85 dark:text-indigo-400/85">
                    GARCH, Factors, Pairs, Regime, Derivatives
                  </span>
                </button>
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-2.5">
            {PRO_DOMAIN_HUBS.map((hub) => {
              const hubItems = hub.hrefs
                .map((href) => navByHref.get(href))
                .filter((item): item is NavigationItem => Boolean(item));
              if (hubItems.length === 0) return null;

              const isHubCollapsed = Boolean(collapsedHubs[hub.id]) && !isCollapsed;

              return (
                <div key={hub.id} className="space-y-0.5">
                  {!isCollapsed && (
                    <button
                      type="button"
                      onClick={() => toggleHub(hub.id)}
                      aria-expanded={!isHubCollapsed}
                      data-testid={`sidebar-hub-${hub.id}`}
                      className="w-full flex items-center justify-between px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 transition-colors"
                    >
                      <span>{hub.label}</span>
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
                          {hubItems.length}
                        </span>
                        {isHubCollapsed ? (
                          <ChevronRight className="w-3 h-3" />
                        ) : (
                          <ChevronDown className="w-3 h-3" />
                        )}
                      </span>
                    </button>
                  )}

                  {!isHubCollapsed && (
                    <div className="space-y-0.5">
                      {hubItems.map((item) => renderNavItem(item, item.name))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </nav>

      {/* Pinned Settings Footer */}
      <div className="p-3 border-t border-slate-200 dark:border-slate-800">
        {navigation
          .filter((item) => item.footer)
          .map((item) => {
            const isActive = isActiveRoute(item.href);
            const Icon = item.icon;

            return (
              <Link
                key={item.name}
                href={item.href}
                aria-current={isActive ? 'page' : undefined}
                title={item.description ? `${item.name} — ${item.description}` : item.name}
                className={cn(
                  'group flex items-center rounded-lg px-2.5 py-2 text-sm font-medium transition-colors',
                  isActive
                    ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300'
                    : 'text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-950 dark:hover:text-white',
                  isCollapsed && 'justify-center px-0'
                )}
              >
                <Icon className="w-4 h-4 flex-shrink-0 text-slate-500 dark:text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200" />
                {!isCollapsed && <span className="ml-2.5 text-[13px]">{item.name}</span>}
              </Link>
            );
          })}
      </div>
    </aside>
  );
}

export default Sidebar;