/**
 * Stage 3C — Bloomberg-Grade Terminal UX, Edge-Case & Contract Audit Tests
 *
 * Covers:
 *  1. Empty-portfolio states (0 holdings -> helpful CTA, never crash/infinite spinner)
 *  2. Error & unavailable backend states (clean inline Retry button, zero fabricated values)
 *  3. Special tickers (M&M.NS, L&T.NS, 500325.BO, ETERNAL.NS) URL encoding & deep links
 *  4. Mutation cache invalidation / UI refresh (store, ledger, settings lake sync)
 *  5. Bloomberg-grade ergonomics (en-IN INR formatting, tabular-nums, TanStack row.original)
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react';
import React from 'react';

// ── Shared hoistable mocks ───────────────────────────────────────────────────
const mocks = vi.hoisted(() => ({
  positions: [] as any[],
  portfolioLoading: false,
  portfolioError: null as string | null,
  totalValue: 0 as number | null,
  fetchPortfolio: vi.fn().mockResolvedValue(true),
  clearCache: vi.fn(),
  analyticsData: {
    summary: null,
    realizedRisk: null,
    forecastRisk: null,
    factorExposure: null,
    concentration: null,
    liquidity: null,
    riskScore: null,
  } as any,
  analyticsLoading: false,
  analyticsError: null as string | null,
  refreshAnalytics: vi.fn().mockResolvedValue(undefined),
  // API mocks
  apiGet: vi.fn(),
  getVolatilitySizing: vi.fn(),
  getDerivativesSummary: vi.fn(),
  getDerivativesChain: vi.fn().mockResolvedValue(null),
  getTransactions: vi.fn(),
  getTaxLots: vi.fn(),
  getRealizedGains: vi.fn(),
  getXirr: vi.fn(),
  createTransaction: vi.fn(),
  lakeHealth: vi.fn(),
  lakeSync: vi.fn(),
  addPosition: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  usePathname: () => '/dashboard',
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams('ticker=M%26M.NS'),
}));

vi.mock('next/link', () => ({
  default: ({ children, href, ...rest }: any) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

vi.mock('@/lib/store', () => {
  const usePortfolioStore = Object.assign(
    (selector?: any) => {
      const state = {
        positions: mocks.positions,
        isLoading: mocks.portfolioLoading,
        error: mocks.portfolioError,
        totalValue: mocks.totalValue,
        totalWeight: 0,
        positionCount: mocks.positions.length,
        fetchPortfolio: mocks.fetchPortfolio,
        setPortfolioSnapshot: vi.fn(),
        setPositionCount: vi.fn(),
      };
      return typeof selector === 'function' ? selector(state) : state;
    },
    {
      getState: () => ({
        positions: mocks.positions,
        fetchPortfolio: mocks.fetchPortfolio,
      }),
    }
  );

  const useUIStore = Object.assign(
    (selector?: any) => {
      const state = {
        darkMode: false,
        sidebarOpen: true,
        liveDataMode: true,
        lastUpdated: null,
        toggleDarkMode: vi.fn(),
        toggleSidebar: vi.fn(),
        toggleLiveDataMode: vi.fn(),
        updateLastUpdated: vi.fn(),
      };
      return typeof selector === 'function' ? selector(state) : state;
    },
    {
      getState: () => ({
        updateLastUpdated: vi.fn(),
      }),
    }
  );

  const useAnalyticsStore = Object.assign(
    () => ({
      cache: new Map(),
      clearCache: mocks.clearCache,
    }),
    {
      getState: () => ({
        clearCache: mocks.clearCache,
      }),
    }
  );

  return { usePortfolioStore, useUIStore, useAnalyticsStore };
});

vi.mock('@/hooks/useAnalytics', () => ({
  usePortfolioAnalytics: () => ({
    data: mocks.analyticsData,
    loading: mocks.analyticsLoading,
    error: mocks.analyticsError,
    refresh: mocks.refreshAnalytics,
  }),
  usePerformanceData: () => ({
    performanceData: [],
    freshness: null,
    loading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useSectorAllocation: () => ({
    sectorData: [],
    loading: false,
    error: null,
  }),
}));

vi.mock('@/lib/api', () => ({
  default: {
    get: mocks.apiGet,
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
  portfolioApi: {
    getPortfolio: vi.fn().mockResolvedValue({ positions: [], total_value: 0, total_weight: 0 }),
    addPosition: mocks.addPosition,
    exportCSV: vi.fn(),
    getTransactions: mocks.getTransactions,
    getTaxLots: mocks.getTaxLots,
    getRealizedGains: mocks.getRealizedGains,
    getXirr: mocks.getXirr,
    createTransaction: mocks.createTransaction,
    deleteTransaction: vi.fn(),
  },
  analyticsApi: {
    getRegime: vi.fn().mockResolvedValue(null),
    getRiskContribution: vi.fn().mockResolvedValue(null),
    getVolatilitySizing: mocks.getVolatilitySizing,
    getFactorExposure: vi.fn().mockResolvedValue(null),
    runStressTest: vi.fn().mockResolvedValue(null),
  },
  derivativesApi: {
    getSummary: mocks.getDerivativesSummary,
    getChain: mocks.getDerivativesChain,
  },
  lakeApi: {
    getHealth: mocks.lakeHealth,
    sync: mocks.lakeSync,
  },
  dataApi: {
    getConfig: vi.fn().mockResolvedValue({ primary_source: 'bfinance' }),
    clearCache: vi.fn().mockResolvedValue({ cleared: {}, total_rows_cleared: 0 }),
  },
  systemApi: {
    getBackups: vi.fn().mockResolvedValue({ count: 0, backups: [] }),
    triggerBackup: vi.fn(),
    getBrokerWsStatus: vi.fn().mockResolvedValue({
      provider: null,
      enabled: false,
      supported_providers: [],
    }),
    getMetrics: vi.fn().mockResolvedValue({}),
  },
}));

// Stub heavy Recharts charts so jsdom renders cleanly with zero width(0) warnings
vi.mock('@/components/charts/PerformanceChart', () => ({
  PerformanceChart: () => <div data-testid="perf-chart-stub" />,
}));
vi.mock('@/components/charts/SectorAllocationChart', () => ({
  SectorAllocationChart: () => <div data-testid="sector-chart-stub" />,
}));
vi.mock('@/components/charts/RiskMetricsDisplay', () => ({
  RiskMetricsDisplay: () => <div data-testid="risk-metrics-stub" />,
}));

import DashboardPage from '@/app/dashboard/page';
import RealizedRiskPage from '@/app/dashboard/realized-risk/page';
import FactorExposurePage from '@/app/dashboard/factor-exposure/page';
import StressTestingPage from '@/app/dashboard/stress-testing/page';
import VolatilitySizingPage from '@/app/dashboard/volatility-sizing/page';
import PairsScannerPage from '@/app/dashboard/pairs/page';
import DerivativesPage from '@/app/dashboard/derivatives/page';
import IndiaFlowsPage from '@/app/dashboard/india-flows/page';
import LedgerPage from '@/app/dashboard/ledger/page';
import SettingsPage from '@/app/dashboard/settings/page';
import { MetricCard } from '@/components/ui/MetricCard';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { formatCurrency } from '@/lib/utils';

beforeEach(() => {
  vi.clearAllMocks();
  mocks.positions = [];
  mocks.portfolioLoading = false;
  mocks.portfolioError = null;
  mocks.totalValue = 0;
  mocks.analyticsLoading = false;
  mocks.analyticsError = null;
  mocks.analyticsData = {
    summary: null,
    realizedRisk: null,
    forecastRisk: null,
    factorExposure: null,
    concentration: null,
    liquidity: null,
    riskScore: null,
  };
  mocks.getTransactions.mockResolvedValue({ transactions: [], total: 0 });
  mocks.getTaxLots.mockResolvedValue({ lots: [] });
  mocks.getRealizedGains.mockResolvedValue({ disposals: [], summary: {} });
  mocks.getXirr.mockResolvedValue({ xirr: null, cash_flow_count: 0 });
  mocks.lakeHealth.mockResolvedValue({
    available: true,
    lake_root: '/tmp/lake',
    datasets: {},
  });
  mocks.lakeSync.mockResolvedValue({
    profile: 'core_longterm',
    status: 'completed',
    downloaded: 12,
    up_to_date_skipped: 3,
    total_in_manifest: 15,
    failed: 0,
  });
});

describe('Stage 3C — Empty-Portfolio States (0 holdings -> CTA, no crash/spinner)', () => {
  it('Dashboard renders empty-portfolio CTA with Add Position and Manage Portfolio links', () => {
    render(<DashboardPage />);
    const cta = screen.getByTestId('empty-portfolio-cta');
    expect(cta).toBeInTheDocument();
    expect(cta).toHaveTextContent(/no holdings yet/i);
    expect(screen.getByRole('link', { name: /manage portfolio/i })).toHaveAttribute(
      'href',
      '/portfolio/manage'
    );
  });

  it('Realized Risk renders empty-portfolio CTA linking to /portfolio/manage', () => {
    render(<RealizedRiskPage />);
    const cta = screen.getByTestId('realized-risk-empty-portfolio');
    expect(cta).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /add holdings/i })).toHaveAttribute(
      'href',
      '/portfolio/manage'
    );
  });

  it('Factor Exposure renders empty-portfolio CTA linking to /portfolio/manage', () => {
    render(<FactorExposurePage />);
    const cta = screen.getByTestId('factor-exposure-empty-portfolio');
    expect(cta).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /add holdings/i })).toHaveAttribute(
      'href',
      '/portfolio/manage'
    );
  });

  it('Stress Testing renders empty-portfolio CTA and disables Run All Scenarios when empty', () => {
    render(<StressTestingPage />);
    expect(screen.getByTestId('stress-testing-empty-portfolio')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /run all scenarios/i })).toBeDisabled();
  });
});

describe('Stage 3C — Error & Retry States (clean Retry button, zero fabricated values)', () => {
  it('Dashboard surfaces portfolio load error with working Retry button', async () => {
    mocks.portfolioError = 'Backend gateway unreachable';
    render(<DashboardPage />);
    const banner = screen.getByTestId('dashboard-error');
    expect(banner).toHaveTextContent('Backend gateway unreachable');
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => {
      expect(mocks.fetchPortfolio).toHaveBeenCalled();
    });
  });

  it('Realized Risk surfaces analyticsError with working Retry button', async () => {
    mocks.positions = [{ id: 1, ticker: 'RELIANCE.NS', weight: 1, last_price: 2500, market_value: 2500, sector: 'Energy', industry: 'Oil', added_on: '2025-01-01', updated_on: '2025-01-01' }];
    mocks.analyticsError = 'Realized risk engine timeout';
    render(<RealizedRiskPage />);
    const banner = screen.getByTestId('realized-risk-error');
    expect(banner).toHaveTextContent('Realized risk engine timeout');
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => {
      expect(mocks.refreshAnalytics).toHaveBeenCalled();
    });
  });

  it('Volatility Sizing surfaces fetch failure with inline Retry button', async () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.getVolatilitySizing.mockRejectedValueOnce(new Error('Sizing solver offline'));
    render(<VolatilitySizingPage />);
    await waitFor(() => {
      expect(screen.getByTestId('volatility-sizing-error')).toHaveTextContent('Sizing solver offline');
    });
    mocks.getVolatilitySizing.mockResolvedValueOnce({ data_status: 'unavailable', error: 'No history' });
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => {
      expect(mocks.getVolatilitySizing).toHaveBeenCalledTimes(2);
    });
    errSpy.mockRestore();
  });

  it('Pairs Scanner surfaces error with Retry and hides misleading empty-pairs copy', async () => {
    mocks.apiGet.mockRejectedValueOnce(new Error('Cointegration service down'));
    render(<PairsScannerPage />);
    await waitFor(() => {
      expect(screen.getByTestId('pairs-error')).toHaveTextContent('Cointegration service down');
    });
    expect(screen.queryByText(/No cointegrated pairs found/i)).not.toBeInTheDocument();
    mocks.apiGet.mockResolvedValueOnce({ data: { pairs: [] } });
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => {
      expect(mocks.apiGet).toHaveBeenCalledTimes(2);
    });
  });

  it('Derivatives page surfaces fetch failure with inline Retry button', async () => {
    mocks.getDerivativesChain.mockRejectedValueOnce(new Error('F&O feed unavailable'));
    mocks.getDerivativesSummary.mockRejectedValueOnce(new Error('F&O feed unavailable'));
    render(<DerivativesPage />);
    await waitFor(() => {
      expect(screen.getByTestId('derivatives-error')).toHaveTextContent('F&O feed unavailable');
    });
    mocks.getDerivativesSummary.mockResolvedValueOnce({
      symbol: 'NIFTY',
      data_status: 'unavailable',
      as_of: null,
      expiries: [],
      options: [],
      futures: [],
      fo_ban_list: [],
      participant_oi: [],
      pcr_oi: null,
      max_pain_strike: null,
      total_call_oi: null,
      total_put_oi: null,
    });
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => {
      expect(mocks.getDerivativesSummary).toHaveBeenCalledTimes(2);
    });
  });

  it('India Flows page surfaces fetch failure with inline Retry button', async () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.apiGet.mockRejectedValueOnce(new Error('NSE flows endpoint offline'));
    render(<IndiaFlowsPage />);
    await waitFor(() => {
      expect(screen.getByTestId('india-flows-error')).toHaveTextContent('NSE flows endpoint offline');
    });
    mocks.apiGet.mockResolvedValue({ data: { data_status: 'unavailable' } });
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => {
      expect(mocks.apiGet.mock.calls.length).toBeGreaterThanOrEqual(4);
    });
    errSpy.mockRestore();
  });
});

describe('Stage 3C — Special Tickers (M&M.NS, L&T.NS, 500325.BO, ETERNAL.NS)', () => {
  it('Dashboard positions table encodes special tickers safely in Equity Research deep links', () => {
    mocks.positions = [
      { id: 1, ticker: 'M&M.NS', weight: 0.25, last_price: 2950, last_price_base: 2950, market_value: 29500, market_value_base: 29500, sector: 'Auto', industry: 'Auto', added_on: '2025-01-01', updated_on: '2025-01-01' },
      { id: 2, ticker: 'L&T.NS', weight: 0.25, last_price: 3600, last_price_base: 3600, market_value: 36000, market_value_base: 36000, sector: 'Industrials', industry: 'EPC', added_on: '2025-01-01', updated_on: '2025-01-01' },
      { id: 3, ticker: '500325.BO', weight: 0.25, last_price: 1300, last_price_base: 1300, market_value: 13000, market_value_base: 13000, sector: 'Energy', industry: 'Refining', added_on: '2025-01-01', updated_on: '2025-01-01' },
      { id: 4, ticker: 'ETERNAL.NS', weight: 0.25, last_price: 240, last_price_base: 240, market_value: 24000, market_value_base: 24000, sector: 'Consumer', industry: 'Internet', added_on: '2025-01-01', updated_on: '2025-01-01' },
    ];
    mocks.totalValue = 102500;

    render(<DashboardPage />);

    expect(screen.getByRole('link', { name: 'M&M.NS' })).toHaveAttribute(
      'href',
      '/dashboard/equity-research?ticker=M%26M.NS'
    );
    expect(screen.getByRole('link', { name: 'L&T.NS' })).toHaveAttribute(
      'href',
      '/dashboard/equity-research?ticker=L%26T.NS'
    );
    expect(screen.getByRole('link', { name: '500325.BO' })).toHaveAttribute(
      'href',
      '/dashboard/equity-research?ticker=500325.BO'
    );
    expect(screen.getByRole('link', { name: 'ETERNAL.NS' })).toHaveAttribute(
      'href',
      '/dashboard/equity-research?ticker=ETERNAL.NS'
    );
  });
});

describe('Stage 3C — Mutation Cache Invalidation & Cross-Page Refresh', () => {
  it('Ledger transaction creation clears analytics cache and refreshes portfolio store', async () => {
    mocks.createTransaction.mockResolvedValueOnce({ id: 42 });
    render(<LedgerPage />);
    await waitFor(() => {
      expect(mocks.getTransactions).toHaveBeenCalled();
    });

    fireEvent.change(screen.getByPlaceholderText(/RELIANCE\.NS/i), { target: { value: 'M&M.NS' } });
    fireEvent.change(screen.getByLabelText(/quantity/i), { target: { value: '10' } });
    fireEvent.change(screen.getByLabelText(/^price/i), { target: { value: '2900' } });

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /add transaction/i }));
    });

    await waitFor(() => {
      expect(mocks.createTransaction).toHaveBeenCalled();
      expect(mocks.clearCache).toHaveBeenCalled();
      expect(mocks.fetchPortfolio).toHaveBeenCalled();
    });
  });

  it('Settings Lake sync clears analytics cache and refreshes portfolio store', async () => {
    render(<SettingsPage />);
    await waitFor(() => {
      expect(mocks.lakeHealth).toHaveBeenCalled();
    });

    const syncBtn = screen.getByRole('button', { name: /sync data lake/i });
    await act(async () => {
      fireEvent.click(syncBtn);
    });

    await waitFor(() => {
      expect(mocks.lakeSync).toHaveBeenCalled();
      expect(mocks.clearCache).toHaveBeenCalled();
      expect(mocks.fetchPortfolio).toHaveBeenCalled();
    });
  });
});

describe('Stage 3C — Bloomberg Terminal Ergonomics (en-IN INR, tabular-nums, row.original)', () => {
  it('formatCurrency defaults to en-IN INR and returns N/A for absent values', () => {
    expect(formatCurrency(125000)).toBe('₹1,25,000.00');
    expect(formatCurrency(null)).toBe('N/A');
    expect(formatCurrency(undefined)).toBe('N/A');
    expect(formatCurrency(Number.NaN)).toBe('N/A');
  });

  it('MetricCard renders en-IN INR scale with tabular-nums on value and change badge', () => {
    render(<MetricCard title="Portfolio Value" value={1250000} prefix="₹" change={4.25} />);
    const valueEl = screen.getByText('₹12.50L');
    expect(valueEl.className).toContain('tabular-nums');
    const changeEl = screen.getByText('+4.25%');
    expect(changeEl.className).toContain('tabular-nums');
  });

  it('DataTable applies tabular-nums to rendered cells and reads row.original', () => {
    interface RowItem {
      ticker: string;
      price: number;
    }
    const columns: DataTableColumn<RowItem>[] = [
      {
        header: 'Ticker',
        accessorKey: 'ticker',
        cell: ({ row }) => <span>{row.original.ticker}</span>,
      },
      {
        header: 'Price',
        accessorKey: 'price',
        cell: ({ row }) => <span>{formatCurrency(row.original.price)}</span>,
      },
    ];
    const { container } = render(
      <DataTable
        data={[{ ticker: 'M&M.NS', price: 2950.5 }]}
        columns={columns}
        searchable={false}
      />
    );
    expect(screen.getByText('M&M.NS')).toBeInTheDocument();
    expect(screen.getByText('₹2,950.50')).toBeInTheDocument();
    const cells = container.querySelectorAll('tbody td');
    expect(cells.length).toBe(2);
    cells.forEach((td) => {
      expect(td.className).toContain('tabular-nums');
    });
  });
});
