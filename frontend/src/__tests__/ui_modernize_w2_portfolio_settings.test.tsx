import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent, within } from '@testing-library/react';
import React from 'react';

// --- Mocks ---
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => '/dashboard/portfolio',
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
}));

vi.mock('@/components/layout/DashboardLayout', () => ({
  DashboardLayout: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="mock-dashboard-layout">{children}</div>
  ),
}));

const getPortfolioMock = vi.fn();
const getXirrMock = vi.fn();
const getFamilyConsolidatedMock = vi.fn();
const normalizeWeightsMock = vi.fn();
const refreshDataMock = vi.fn();
const applyCorporateActionMock = vi.fn();
const getTaxReportMock = vi.fn();
const importCsvMock = vi.fn();
const getForecastRiskMock = vi.fn();

const getConfigMock = vi.fn();
const updateConfigMock = vi.fn();
const clearCacheMock = vi.fn();
const getLakeHealthMock = vi.fn();
const syncLakeMock = vi.fn();
const getBackupsMock = vi.fn();
const triggerBackupMock = vi.fn();
const getBrokerWsStatusMock = vi.fn();
const getMetricsMock = vi.fn();
const optimizeSqliteMock = vi.fn();
const healthCheckMock = vi.fn();

vi.mock('@/lib/api', () => ({
  portfolioApi: {
    getPortfolio: (...args: unknown[]) => getPortfolioMock(...args),
    getXirr: (...args: unknown[]) => getXirrMock(...args),
    getFamilyConsolidated: (...args: unknown[]) => getFamilyConsolidatedMock(...args),
    normalizeWeights: (...args: unknown[]) => normalizeWeightsMock(...args),
    addPosition: vi.fn(),
    updatePosition: vi.fn(),
    deletePosition: vi.fn(),
  },
  dataApi: {
    refreshData: (...args: unknown[]) => refreshDataMock(...args),
    getConfig: (...args: unknown[]) => getConfigMock(...args),
    updateConfig: (...args: unknown[]) => updateConfigMock(...args),
    clearCache: (...args: unknown[]) => clearCacheMock(...args),
  },
  ledgerApi: {
    applyCorporateAction: (...args: unknown[]) => applyCorporateActionMock(...args),
    getTaxReport: (...args: unknown[]) => getTaxReportMock(...args),
    importCsv: (...args: unknown[]) => importCsvMock(...args),
  },
  analyticsApi: {
    getForecastRisk: (...args: unknown[]) => getForecastRiskMock(...args),
  },
  lakeApi: {
    getHealth: (...args: unknown[]) => getLakeHealthMock(...args),
    sync: (...args: unknown[]) => syncLakeMock(...args),
  },
  systemApi: {
    getBackups: (...args: unknown[]) => getBackupsMock(...args),
    triggerBackup: (...args: unknown[]) => triggerBackupMock(...args),
    getBrokerWsStatus: (...args: unknown[]) => getBrokerWsStatusMock(...args),
    getMetrics: (...args: unknown[]) => getMetricsMock(...args),
    optimizeSqlite: (...args: unknown[]) => optimizeSqliteMock(...args),
  },
  healthApi: {
    check: (...args: unknown[]) => healthCheckMock(...args),
  },
}));

const clearAnalyticsCacheMock = vi.fn();
const fetchPortfolioStoreMock = vi.fn().mockResolvedValue(undefined);

vi.mock('@/lib/store', () => {
  const useAnalyticsStore = Object.assign(
    () => ({ clearCache: clearAnalyticsCacheMock }),
    { getState: () => ({ clearCache: clearAnalyticsCacheMock }) }
  );
  return {
    useUIStore: () => ({ darkMode: false, toggleDarkMode: vi.fn(), experienceMode: 'simple' }),
    usePortfolioStore: () => ({
      fetchPortfolio: fetchPortfolioStoreMock,
      setPortfolioSnapshot: vi.fn(),
      setPositionCount: vi.fn(),
    }),
    useAnalyticsStore,
  };
});

import PortfolioPage from '@/app/dashboard/portfolio/page';
import PortfolioManagePage from '@/app/portfolio/manage/page';
import SettingsPage from '@/app/dashboard/settings/page';

const samplePortfolioSummary = {
  positions: [
    {
      id: 1,
      ticker: 'RELIANCE.NS',
      custom_name: 'Reliance Industries',
      sector: 'Energy',
      quantity: 10,
      buy_price: 2500,
      last_price: 2900,
      total_cost: 25000,
      market_value: 29000,
      current_value: 29000,
      weight: 0.6,
      unrealized_gain_loss: 4000,
      unrealized_gain_loss_pct: 0.16,
      added_on: '2024-04-01',
    },
    {
      id: 2,
      ticker: 'TCS.NS',
      custom_name: 'Tata Consultancy Services',
      sector: 'IT',
      quantity: 5,
      buy_price: 3800,
      last_price: 4000,
      total_cost: 19000,
      market_value: 20000,
      current_value: 20000,
      weight: 0.4,
      unrealized_gain_loss: 1000,
      unrealized_gain_loss_pct: 0.0526,
      added_on: '2024-05-01',
    },
  ],
  total_value: 49000,
  total_positions: 2,
  total_weight: 1.0,
  sectors: { Energy: 0.6, IT: 0.4 },
  currency: 'INR',
  base_currency: 'INR',
};

const sampleFamilyComplete = {
  portfolio_count: 3,
  total_positions: 5,
  unique_ticker_count: 3,
  overlapping_ticker_count: 1,
  total_cost_basis: 500000,
  total_market_value: 625000,
  unrealized_pnl: 125000,
  unrealized_pnl_pct: 25.0,
  unpriced_position_count: 0,
  valuation_complete: true,
  portfolios: [
    {
      id: 1,
      name: 'Self Demat',
      position_count: 2,
      priced_position_count: 2,
      unpriced_position_count: 0,
      total_cost_basis: 250000,
      total_market_value: 320000,
      unrealized_pnl: 70000,
      weight_in_family_pct: 51.2,
    },
    {
      id: 2,
      name: 'Spouse Demat',
      position_count: 2,
      priced_position_count: 2,
      unpriced_position_count: 0,
      total_cost_basis: 150000,
      total_market_value: 185000,
      unrealized_pnl: 35000,
      weight_in_family_pct: 29.6,
    },
    {
      id: 3,
      name: 'Family HUF',
      position_count: 1,
      priced_position_count: 1,
      unpriced_position_count: 0,
      total_cost_basis: 100000,
      total_market_value: 120000,
      unrealized_pnl: 20000,
      weight_in_family_pct: 19.2,
    },
  ],
  consolidated_holdings: [
    {
      ticker: 'HDFCBANK.NS',
      sector: 'Financial Services',
      total_quantity: 200,
      weighted_avg_cost: 1500,
      total_cost_basis: 300000,
      last_price: 1800,
      market_value: 360000,
      unrealized_pnl: 60000,
      weight_pct: 57.6,
      held_in_portfolios: ['Self Demat', 'Spouse Demat', 'Family HUF'],
      portfolio_count: 3,
    },
  ],
  overlapping_tickers: [
    {
      ticker: 'HDFCBANK.NS',
      sector: 'Financial Services',
      portfolio_count: 3,
      held_in_portfolios: ['Self Demat', 'Spouse Demat', 'Family HUF'],
      total_quantity: 200,
      market_value: 360000,
      combined_weight_pct: 57.6,
    },
  ],
  sector_allocation: [
    {
      sector: 'Financial Services',
      holding_count: 3,
      tickers: ['HDFCBANK.NS'],
      market_value: 360000,
      weight_pct: 57.6,
    },
    {
      sector: 'IT',
      holding_count: 2,
      tickers: ['TCS.NS', 'INFY.NS'],
      market_value: 265000,
      weight_pct: 42.4,
    },
  ],
};

const sampleFamilyIncomplete = {
  ...sampleFamilyComplete,
  total_market_value: null,
  unrealized_pnl: null,
  unrealized_pnl_pct: null,
  unpriced_position_count: 2,
  valuation_complete: false,
};

describe('W2 Portfolio & Settings Modernization', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getPortfolioMock.mockResolvedValue(samplePortfolioSummary);
    getXirrMock.mockResolvedValue({ xirr: 0.1425, status: 'ok' });
    getFamilyConsolidatedMock.mockResolvedValue(sampleFamilyComplete);
    normalizeWeightsMock.mockResolvedValue({
      success: true,
      message: 'Normalized 2 positions to 100%',
      method: 'proportional',
    });
    refreshDataMock.mockResolvedValue({
      refreshed: ['RELIANCE.NS', 'TCS.NS'],
      failed: [],
    });
    applyCorporateActionMock.mockResolvedValue({
      portfolio_id: 'default',
      action_type: 'SPLIT',
      ticker: 'RELIANCE.NS',
      ratio: 2,
      effective_date: '2026-12-05',
    });
    getForecastRiskMock.mockResolvedValue({ positions: {} });

    getConfigMock.mockResolvedValue({
      primary_source: 'bfinance',
      cache_ttl_minutes: 60,
      enable_cache: true,
    });
    updateConfigMock.mockResolvedValue({ primary_source: 'bfinance' });
    clearCacheMock.mockResolvedValue({ cleared: {}, total_rows_cleared: 0, portfolio_preserved: true });
    getLakeHealthMock.mockResolvedValue({
      data_status: 'available',
      has_local: true,
      lake_dir: '/data/lake',
      lake_url: 'https://lake.local',
      policy: 'local_first',
      contract_version: '2.1.0',
      parquet_files: 100,
      as_of: '2026-12-05',
      datasets: {},
    });
    syncLakeMock.mockResolvedValue({
      status: 'completed',
      profile: 'core_longterm',
      downloaded: 0,
      up_to_date_skipped: 100,
      total_in_manifest: 100,
      contract_version: '2.1.0',
    });
    getBackupsMock.mockResolvedValue({ count: 0, backups: [] });
    getBrokerWsStatusMock.mockResolvedValue({ provider: null, enabled: false, supported_providers: [] });
    getMetricsMock.mockResolvedValue({});
    healthCheckMock.mockResolvedValue({ status: 'healthy', timestamp: '2026-12-05T15:00:00Z' });
    optimizeSqliteMock.mockResolvedValue({
      db_path: '/var/lib/finengine/finengine.db',
      integrity_ok: true,
      quick_check_result: ['ok'],
      wal_checkpoint: { mode: 'PASSIVE', busy: 0, log_frames: 12, checkpointed_frames: 12 },
      db_size_bytes: 5242880,
      wal_size_bytes: 4096,
      optimized: true,
      ran_at: '2026-12-05T15:05:00Z',
    });
  });

  describe('/dashboard/portfolio — Family Consolidated, Normalize/Refresh, MetricHelp & Corporate Action', () => {
    it('renders MetricHelp tooltips for Portfolio XIRR and Indian STCG/LTCG Tax', async () => {
      render(<PortfolioPage />);
      expect(await screen.findByText('RELIANCE.NS')).toBeDefined();
      expect(screen.getByTestId('metric-help-portfolio_xirr')).toBeInTheDocument();
      expect(screen.getByTestId('metric-help-tax_stcg_ltcg')).toBeInTheDocument();
    });

    it('wires Family / Household Consolidated tab with overlapping stocks across accounts', async () => {
      render(<PortfolioPage />);
      await screen.findByText('RELIANCE.NS');

      fireEvent.click(screen.getByTestId('family-consolidated-tab'));

      await waitFor(() => {
        expect(getFamilyConsolidatedMock).toHaveBeenCalledTimes(1);
      });

      const panel = await screen.findByTestId('family-consolidated-panel');
      expect(within(panel).getByTestId('family-portfolio-count')).toHaveTextContent('3');
      expect(within(panel).getByTestId('family-unrealized-pnl-pct')).toHaveTextContent('+25.00%');
      expect(within(panel).getByTestId('family-portfolio-card-1')).toHaveTextContent('Self Demat');
      expect(within(panel).getByTestId('family-portfolio-card-1')).toHaveTextContent('+28.00%');
      expect(within(panel).getByTestId('family-portfolio-card-3')).toHaveTextContent('Family HUF');

      const overlapSection = within(panel).getByTestId('overlapping-tickers-section');
      expect(overlapSection).toHaveTextContent('Overlapping Stocks Across Accounts (1)');
      expect(overlapSection).toHaveTextContent('HDFCBANK.NS');
      expect(overlapSection).toHaveTextContent('Self Demat, Spouse Demat, Family HUF');
      expect(overlapSection).toHaveTextContent('₹3,60,000.00');

      expect(within(panel).getByText('₹1,500.00')).toBeInTheDocument();
      expect(within(panel).getByTestId('family-sector-allocation')).toHaveTextContent('Financial Services');
    });

    it('renders honest N/A when Family Consolidated valuation is incomplete/unpriced', async () => {
      getFamilyConsolidatedMock.mockResolvedValueOnce(sampleFamilyIncomplete);
      render(<PortfolioPage />);
      await screen.findByText('RELIANCE.NS');

      fireEvent.click(screen.getByTestId('family-consolidated-tab'));

      expect(await screen.findByTestId('family-valuation-incomplete-banner')).toHaveTextContent(
        '2 position(s) lack live prices'
      );
      expect(screen.getByTestId('family-market-value')).toHaveTextContent('N/A');
      expect(screen.getByTestId('family-unrealized-pnl')).toHaveTextContent('N/A');
      expect(screen.getByTestId('family-unrealized-pnl-pct')).toHaveTextContent('N/A');
    });

    it('wires Normalize Weights to 100% and Force Refresh Prices buttons', async () => {
      render(<PortfolioPage />);
      await screen.findByText('RELIANCE.NS');

      fireEvent.click(screen.getByTestId('normalize-weights-btn'));
      await waitFor(() => {
        expect(normalizeWeightsMock).toHaveBeenCalledTimes(1);
      });
      expect(await screen.findByTestId('portfolio-action-banner')).toHaveTextContent(
        'Normalized 2 positions to 100%'
      );

      fireEvent.click(screen.getByTestId('force-refresh-prices-btn'));
      await waitFor(() => {
        expect(refreshDataMock).toHaveBeenCalledWith(['RELIANCE.NS', 'TCS.NS']);
      });
      expect(await screen.findByTestId('portfolio-action-banner')).toHaveTextContent(
        'Refreshed live prices for 2 ticker(s).'
      );
    });

    it('submits corporate action via typed ledgerApi.applyCorporateAction', async () => {
      render(<PortfolioPage />);
      await screen.findByText('RELIANCE.NS');

      fireEvent.click(screen.getByTestId('open-corporate-action-btn'));
      fireEvent.change(screen.getByLabelText('Ticker'), { target: { value: 'RELIANCE.NS' } });
      fireEvent.click(screen.getByRole('button', { name: /Apply Action/i }));

      await waitFor(() => {
        expect(applyCorporateActionMock).toHaveBeenCalledTimes(1);
      });
      expect(applyCorporateActionMock.mock.calls[0][1]).toMatchObject({
        ticker: 'RELIANCE.NS',
        action_type: 'SPLIT',
        ratio: 2,
      });
    });
  });

  describe('/portfolio/manage — Accessible Normalize Weights & Refresh Prices buttons', () => {
    it('triggers normalizeWeights and refreshData with accessible names', async () => {
      render(<PortfolioManagePage />);
      await screen.findAllByText('RELIANCE.NS');

      const normBtn = screen.getByRole('button', { name: 'Normalize portfolio weights to 100%' });
      expect(normBtn).toHaveAttribute('data-testid', 'normalize-weights-btn');
      fireEvent.click(normBtn);

      await waitFor(() => {
        expect(normalizeWeightsMock).toHaveBeenCalledTimes(1);
      });
      expect(await screen.findByTestId('manage-action-banner')).toHaveTextContent(
        'Normalized 2 positions to 100%'
      );

      const refreshBtn = screen.getByRole('button', { name: 'Force refresh held ticker prices' });
      expect(refreshBtn).toHaveAttribute('data-testid', 'refresh-prices-btn');
      fireEvent.click(refreshBtn);

      await waitFor(() => {
        expect(refreshDataMock).toHaveBeenCalledWith(['RELIANCE.NS', 'TCS.NS']);
      });
      expect(await screen.findByTestId('manage-action-banner')).toHaveTextContent(
        'Refreshed prices for 2 ticker(s).'
      );
    });
  });

  describe('/dashboard/settings — SQLite Optimize & Backend API Health', () => {
    it('renders API Health status pill and executes SQLite Optimize & Integrity Check', async () => {
      render(<SettingsPage />);

      const healthPill = await screen.findByTestId('api-health-pill');
      expect(healthCheckMock).toHaveBeenCalledTimes(1);
      expect(healthPill).toHaveTextContent('API: Healthy');

      const optimizeCard = screen.getByTestId('sqlite-optimize-card');
      expect(optimizeCard).toBeInTheDocument();

      fireEvent.click(screen.getByTestId('sqlite-optimize-btn'));

      await waitFor(() => {
        expect(optimizeSqliteMock).toHaveBeenCalledTimes(1);
      });

      expect(await screen.findByTestId('sqlite-integrity-badge')).toHaveTextContent('Integrity OK');
      expect(screen.getByTestId('sqlite-wal-checkpoint')).toHaveTextContent('12/12 frames (PASSIVE)');
      expect(screen.getByTestId('sqlite-db-size')).toHaveTextContent('5.00 MB');
      expect(screen.getByTestId('sqlite-wal-size')).toHaveTextContent('4.0 KB');
      expect(screen.getByTestId('sqlite-optimize-ran-at')).toHaveTextContent('2026-12-05T15:05:00Z');
    });

    it('surfaces API unreachable status and SQLite optimize errors cleanly', async () => {
      healthCheckMock.mockRejectedValueOnce(new Error('Connection refused'));
      optimizeSqliteMock.mockRejectedValueOnce(new Error('Database is locked'));

      render(<SettingsPage />);

      expect(await screen.findByTestId('api-health-pill')).toHaveTextContent('API: Unreachable');

      fireEvent.click(screen.getByTestId('sqlite-optimize-btn'));
      expect(await screen.findByTestId('sqlite-optimize-error')).toHaveTextContent('Database is locked');
    });
  });
});
