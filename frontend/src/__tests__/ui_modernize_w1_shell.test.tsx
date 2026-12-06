import React from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { PAGE_GUIDES, FEATURE_TASKS, getPageGuide } from '@/lib/pageGuides';
import { METRIC_GLOSSARY, MetricHelp } from '@/components/ui/MetricHelp';
import { parseBloombergCommand } from '@/components/layout/CommandBar';
import { WorkspaceHubTabs, WORKSPACE_HUBS } from '@/components/layout/WorkspaceHubTabs';
import { PageGuide } from '@/components/layout/PageGuide';
import {
  FeatureGuideDrawer,
  openFeatureGuide,
} from '@/components/layout/FeatureGuideDrawer';
import { Sidebar, navigation } from '@/components/layout/Sidebar';
import { Header } from '@/components/layout/Header';
import { useUIStore } from '@/lib/store';

let mockPathname = '/dashboard';

vi.mock('next/navigation', () => ({
  usePathname: () => mockPathname,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
}));

vi.mock('@/hooks/useRealTime', () => ({
  useNotifications: () => ({ addNotification: vi.fn() }),
}));

describe('W1-SHELL-IA-GUIDE: Page Guides & Expanded MetricHelp', () => {
  it('covers all 28 workspace routes in PAGE_GUIDES with complete metadata', () => {
    const expectedRoutes = [
      '/dashboard',
      '/portfolio/manage',
      '/dashboard/ledger',
      '/dashboard/portfolio',
      '/dashboard/risk-studio',
      '/dashboard/stress-testing',
      '/dashboard/realized-risk',
      '/dashboard/forecast-risk',
      '/dashboard/risk-contribution',
      '/dashboard/concentration',
      '/dashboard/liquidity',
      '/dashboard/volatility-sizing',
      '/dashboard/monte-carlo',
      '/dashboard/optimize',
      '/dashboard/backtest',
      '/dashboard/tear-sheet',
      '/dashboard/equity-research',
      '/dashboard/mutual-funds',
      '/dashboard/screener-studio',
      '/dashboard/derivatives',
      '/dashboard/pairs',
      '/dashboard/factor-exposure',
      '/dashboard/macro',
      '/dashboard/india-flows',
      '/dashboard/regime',
      '/dashboard/alerts',
      '/dashboard/ai-context',
      '/dashboard/settings',
      '/dashboard/action-center',
    ];

    expect(Object.keys(PAGE_GUIDES)).toHaveLength(29);
    for (const route of expectedRoutes) {
      const entry = getPageGuide(route);
      expect(entry, `missing guide for ${route}`).toBeDefined();
      expect(entry?.steps).toHaveLength(3);
      expect(entry?.summary.length).toBeGreaterThan(10);
      expect(entry?.indianContext.length).toBeGreaterThan(10);
      expect(entry?.simpleVsPro.length).toBeGreaterThan(10);
    }
    expect(FEATURE_TASKS.length).toBeGreaterThanOrEqual(10);
  });

  it('includes all 8 new MetricHelp glossary keys with progressive formula disclosure', () => {
    const newKeys = [
      'hhi_concentration',
      'adv_liquidity',
      'factor_beta',
      'hmm_regime',
      'cointegration_half_life',
      'pcr_max_pain',
      'delivery_spike',
      'portfolio_xirr',
    ] as const;

    for (const key of newKeys) {
      expect(METRIC_GLOSSARY[key], `missing glossary key ${key}`).toBeDefined();
    }

    const { unmount } = render(<MetricHelp metric="portfolio_xirr" />);
    fireEvent.click(screen.getByTestId('metric-help-portfolio_xirr'));
    expect(screen.getByText(/Portfolio XIRR/i)).toBeTruthy();
    expect(screen.queryByText(/Σ CF_i/)).toBeNull();

    fireEvent.click(screen.getByText('Show formula & pro details'));
    expect(screen.getByText(/Σ CF_i/)).toBeTruthy();
    unmount();
  });
});

describe('W1-SHELL-IA-GUIDE: CommandBar Missing Routes & BTST Fix', () => {
  it('routes BTST and BACKTEST to /dashboard/backtest instead of equity-research ticker lookup', () => {
    expect(parseBloombergCommand('BTST')?.route).toBe('/dashboard/backtest');
    expect(parseBloombergCommand('backtest')?.route).toBe('/dashboard/backtest');
    expect(parseBloombergCommand('BTST')?.category).toBe('ANALYTICS');
  });

  it('parses all 10 newly added standalone routes accurately', () => {
    const cases: Array<[string, string]> = [
      ['BTST', '/dashboard/backtest'],
      ['BACKTEST', '/dashboard/backtest'],
      ['REALIZED', '/dashboard/realized-risk'],
      ['FORECAST', '/dashboard/forecast-risk'],
      ['GARCH', '/dashboard/forecast-risk'],
      ['FACTOR', '/dashboard/factor-exposure'],
      ['CONC', '/dashboard/concentration'],
      ['LIQ', '/dashboard/liquidity'],
      ['VOLSIZE', '/dashboard/volatility-sizing'],
      ['ATTRIB', '/dashboard/risk-contribution'],
      ['AI', '/dashboard/ai-context'],
      ['MANAGE', '/portfolio/manage'],
    ];

    for (const [cmd, expectedRoute] of cases) {
      expect(parseBloombergCommand(cmd)?.route, `command ${cmd}`).toBe(expectedRoute);
    }
  });
});

describe('W1-SHELL-IA-GUIDE: WorkspaceHubTabs Simple vs Pro', () => {
  beforeEach(() => {
    useUIStore.setState({ experienceMode: 'simple' });
  });

  it('defines all 5 workspace hubs and renders Simple tabs + Pro unlock button', () => {
    expect(WORKSPACE_HUBS).toHaveLength(5);
    mockPathname = '/dashboard/risk-studio';
    render(<WorkspaceHubTabs />);

    expect(screen.getByTestId('workspace-hub-tabs')).toBeTruthy();
    expect(screen.getByText('Risk Studio')).toBeTruthy();
    expect(screen.getByText('Stress Testing')).toBeTruthy();
    expect(screen.queryByText('Forecast (GARCH)')).toBeNull();

    const unlockBtn = screen.getByTestId('workspace-hub-unlock-pro');
    expect(unlockBtn.textContent).toContain('+6 Pro');

    fireEvent.click(unlockBtn);
    expect(useUIStore.getState().experienceMode).toBe('pro');
    expect(screen.getByText('Forecast (GARCH)')).toBeTruthy();
    expect(screen.getByText('Realized')).toBeTruthy();
    expect(screen.getByText('Vol Sizing')).toBeTruthy();
  });

  it('renders Portfolio & Tax hub tabs on /portfolio/manage', () => {
    mockPathname = '/portfolio/manage';
    render(<WorkspaceHubTabs />);

    expect(screen.getByText('Holdings & Import')).toBeTruthy();
    expect(screen.getByText('Ledger & FIFO Lots')).toBeTruthy();
    expect(screen.getByText('Tax & Family View')).toBeTruthy();
  });

  it('returns null on standalone non-hub routes such as /dashboard', () => {
    mockPathname = '/dashboard';
    const { container } = render(<WorkspaceHubTabs />);
    expect(container.firstChild).toBeNull();
  });
});

describe('W1-SHELL-IA-GUIDE: PageGuide & FeatureGuideDrawer', () => {
  it('renders PageGuide collapsed by default and expands on click', () => {
    mockPathname = '/dashboard/stress-testing';
    render(<PageGuide />);

    expect(screen.getByTestId('page-guide-strip')).toBeTruthy();
    expect(screen.queryByTestId('page-guide-content')).toBeNull();

    fireEvent.click(screen.getByTestId('page-guide-toggle'));
    const content = screen.getByTestId('page-guide-content');
    expect(content).toBeTruthy();
    expect(content.textContent).toContain('India:');
    expect(content.textContent).toContain('Run All Scenarios');
  });

  it('opens FeatureGuideDrawer via Header Guide button and supports all 3 tabs + live search', async () => {
    mockPathname = '/dashboard/ledger';
    render(
      <>
        <Header title="Portfolio Ledger" />
        <FeatureGuideDrawer />
      </>
    );

    fireEvent.click(screen.getByTestId('header-guide-btn'));

    await waitFor(() => {
      expect(screen.getByRole('dialog')).toBeTruthy();
    });
    expect(screen.getByText('FinEngine User Guide')).toBeTruthy();
    expect(screen.getByTestId('guide-panel-this-page')).toBeTruthy();
    expect(screen.getByText('Ledger & FIFO Lots')).toBeTruthy();

    // Switch to All Features & Tasks and filter
    fireEvent.click(screen.getByTestId('guide-tab-tasks'));
    expect(screen.getByTestId('guide-panel-tasks')).toBeTruthy();
    fireEvent.change(screen.getByTestId('guide-tasks-search'), {
      target: { value: 'Zerodha' },
    });
    expect(screen.getByText(/Import my Zerodha, Groww, or Upstox holdings CSV/i)).toBeTruthy();

    // Switch to Glossary & Shortcuts and filter
    fireEvent.click(screen.getByTestId('guide-tab-glossary'));
    expect(screen.getByTestId('guide-panel-glossary')).toBeTruthy();
    fireEvent.change(screen.getByTestId('guide-glossary-search'), {
      target: { value: 'XIRR' },
    });
    expect(screen.getByText(/Portfolio XIRR/i)).toBeTruthy();
    expect(screen.getByText('BTST / BACKTEST')).toBeTruthy();
  });

  it('opens FeatureGuideDrawer programmatically via openFeatureGuide()', async () => {
    mockPathname = '/dashboard';
    render(<FeatureGuideDrawer />);
    act(() => {
      openFeatureGuide('glossary');
    });

    await waitFor(() => {
      expect(screen.getByTestId('guide-panel-glossary')).toBeTruthy();
    });
  });
});

describe('W1-SHELL-IA-GUIDE: Sidebar 7-item Simple / 5-hub Pro Structure', () => {
  beforeEach(() => {
    mockPathname = '/dashboard';
    useUIStore.setState({ experienceMode: 'simple' });
  });

  it('shows 7 focused workspaces in Simple Mode and 5 collapsible domain hubs in Pro Mode', () => {
    expect(navigation.length).toBe(29);
    render(<Sidebar />);

    // 7 focused Simple Mode workspaces + Settings footer
    const simpleExpected = [
      'Summary',
      'Action Center',
      'Holdings & Tax',
      'Stress Testing',
      'Goal & SIP Planner',
      'Equity Research',
      'Mutual Funds',
      'Filings & Alerts',
      'Settings',
    ];
    for (const label of simpleExpected) {
      expect(screen.getByText(label), `expected Simple link ${label}`).toBeTruthy();
    }
    expect(screen.queryByText('Forecast Risk')).toBeNull();
    expect(screen.queryByText('Screener Studio')).toBeNull();

    // Unlock Pro Quant Lab -> 5 collapsible hubs, all expanded by default
    fireEvent.click(screen.getByTestId('sidebar-unlock-pro'));
    expect(screen.getByTestId('sidebar-hub-core-portfolio')).toBeTruthy();
    expect(screen.getByTestId('sidebar-hub-risk-tail')).toBeTruthy();
    expect(screen.getByTestId('sidebar-hub-strategy-goals')).toBeTruthy();
    expect(screen.getByTestId('sidebar-hub-research-quant')).toBeTruthy();
    expect(screen.getByTestId('sidebar-hub-macro-system')).toBeTruthy();

    expect(screen.getByText('Screener Studio')).toBeTruthy();
    expect(screen.getByText('Realized Risk')).toBeTruthy();
    expect(screen.getByText('Forecast Risk')).toBeTruthy();

    // Collapsing a hub hides its items
    fireEvent.click(screen.getByTestId('sidebar-hub-risk-tail'));
    expect(screen.queryByText('Forecast Risk')).toBeNull();

    // Expanding brings them back
    fireEvent.click(screen.getByTestId('sidebar-hub-risk-tail'));
    expect(screen.getByText('Forecast Risk')).toBeTruthy();
  });
});
