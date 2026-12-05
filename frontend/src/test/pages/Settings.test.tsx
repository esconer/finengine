import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import SettingsPage from '@/app/dashboard/settings/page';

const updateConfigMock = vi.fn().mockResolvedValue({
  primary_source: 'bfinance',
  cache_ttl_minutes: 60,
  enable_cache: true,
});
const clearCacheMock = vi.fn().mockResolvedValue({
  cleared: { stock_timeseries: 1520, analytics_cache: 12, fetch_logs: 40 },
  total_rows_cleared: 1572,
  portfolio_preserved: true,
});
const getConfigMock = vi.fn().mockResolvedValue({
  primary_source: 'bfinance',
  cache_ttl_minutes: 60,
  enable_cache: true,
});
const getLakeHealthMock = vi.fn().mockResolvedValue({
  data_status: 'available',
  has_local: true,
  lake_dir: '/data/bfinance-lake',
  lake_url: 'https://lake.example.com/v1',
  policy: 'local_first',
  contract_version: '2.1.0',
  parquet_files: 1245,
  as_of: '2026-12-03',
  datasets: {
    equities_ohlcv: { rows: 250000, latest_date: '2026-12-03', status: 'ready' },
    amfi_nav: { rows: 145000, latest_date: null, status: 'partial' },
  },
});
const syncLakeMock = vi.fn().mockResolvedValue({
  status: 'completed',
  profile: 'full',
  downloaded: 14,
  up_to_date_skipped: 1231,
  total_in_manifest: 1245,
  contract_version: '2.1.0',
});

vi.mock('@/lib/api', () => ({
  dataApi: {
    getConfig: (...args: unknown[]) => getConfigMock(...(args as [])),
    updateConfig: (...args: unknown[]) => updateConfigMock(...(args as [])),
    clearCache: (...args: unknown[]) => clearCacheMock(...(args as [])),
  },
  lakeApi: {
    getHealth: (...args: unknown[]) => getLakeHealthMock(...(args as [])),
    sync: (...args: unknown[]) => syncLakeMock(...(args as [])),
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

vi.mock('@/lib/store', () => ({
  useUIStore: () => ({ darkMode: true, toggleDarkMode: vi.fn() }),
  usePortfolioStore: () => ({ fetchPortfolio: vi.fn().mockResolvedValue(undefined) }),
}));

describe('SettingsPage — data source preference, cache purge & Data Lake Health', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('loads persisted primary source and renders the fallback chain', async () => {
    render(<SettingsPage />);

    await waitFor(() => {
      expect(getConfigMock).toHaveBeenCalled();
    });

    // Default (persisted) source is bfinance -> chain explainer reflects it
    await waitFor(() => {
      expect(screen.getByText(/bfinance → yfinance → Alpha Vantage/)).toBeDefined();
    });
    expect(screen.getByText('Clear Market Data Cache')).toBeDefined();
    expect(screen.getByText(/Portfolio holdings \(tickers, quantities, avg buy prices\) are never touched/)).toBeDefined();
  });

  it('persists yfinance as primary on save', async () => {
    render(<SettingsPage />);

    // Switch primary source to yfinance (second source card)
    const yfCard = await waitFor(() => screen.getByText('yfinance'));
    fireEvent.click(yfCard);

    await waitFor(() => {
      expect(screen.getByText(/yfinance → bfinance → Alpha Vantage/)).toBeDefined();
    });

    fireEvent.click(screen.getByText('Save Data Source Preference'));

    await waitFor(() => {
      expect(updateConfigMock).toHaveBeenCalledWith({ primary_source: 'yfinance' });
    });
    await waitFor(() => {
      expect(screen.getByText('Data-source preference saved.')).toBeDefined();
    });
  });

  it('renders only real data-source controls — no placebo fields, no hardcoded Active pills', async () => {
    render(<SettingsPage />);

    await waitFor(() => {
      expect(getConfigMock).toHaveBeenCalled();
      expect(getLakeHealthMock).toHaveBeenCalled();
    });

    // Placebo sections removed (B15): nothing behind them is persisted.
    expect(screen.queryByText('Valuation Currency')).toBeNull();
    expect(screen.queryByText('Primary Benchmark Index')).toBeNull();
    expect(screen.queryByText(/Default Lookback Window/)).toBeNull();
    expect(screen.queryByText('Risk-Free Rate (%)')).toBeNull();
    expect(screen.queryByText('Target Volatility Sizing (%)')).toBeNull();
    // Hardcoded feed health pills removed (B19): no endpoint backs them.
    expect(screen.queryByText('Active')).toBeNull();
    expect(screen.getByText('Save Data Source Preference')).toBeDefined();
  });

  it('surfaces backend error text when saving fails (B20)', async () => {
    updateConfigMock.mockRejectedValueOnce(new Error('backend rejected the config'));
    render(<SettingsPage />);

    const yfCard = await screen.findByText('yfinance');
    fireEvent.click(yfCard);
    fireEvent.click(screen.getByText('Save Data Source Preference'));

    await screen.findByText('backend rejected the config');
    expect(screen.queryByText('Data-source preference saved.')).toBeNull();
  });

  it('purges cache on confirm and reports counts with holdings preserved', async () => {
    render(<SettingsPage />);

    fireEvent.click(await screen.findByText('Clear Market Data Cache'));

    await waitFor(() => {
      expect(clearCacheMock).toHaveBeenCalled();
    });

    await waitFor(() => {
      expect(screen.getByText(/Cleared 1,572 cached rows/)).toBeDefined();
    });
    expect(screen.getByText(/Portfolio holdings preserved/)).toBeDefined();
    expect(screen.getByText(/stock_timeseries: 1,520/)).toBeDefined();
  });

  it('does not purge when the confirm dialog is dismissed', async () => {
    window.confirm = vi.fn(() => false);
    render(<SettingsPage />);

    fireEvent.click(await screen.findByText('Clear Market Data Cache'));

    expect(clearCacheMock).not.toHaveBeenCalled();
  });

  it('renders live Data Lake health metadata, dataset rows, and triggers profile sync', async () => {
    render(<SettingsPage />);

    await waitFor(() => {
      expect(getLakeHealthMock).toHaveBeenCalled();
    });

    expect(await screen.findByTestId('lake-status-badge')).toHaveTextContent('Available');
    expect(screen.getByText('local_first')).toBeDefined();
    expect(screen.getByText('2.1.0')).toBeDefined();
    expect(screen.getByText('1,245')).toBeDefined();
    expect(screen.getByText('equities_ohlcv')).toBeDefined();
    expect(screen.getByText('2,50,000')).toBeDefined();
    // Absent latest_date renders em-dash
    expect(screen.getByText('amfi_nav')).toBeDefined();

    // Change sync profile to full and trigger sync
    const profileSelect = screen.getByLabelText('Sync Profile');
    fireEvent.change(profileSelect, { target: { value: 'full' } });
    fireEvent.click(screen.getByRole('button', { name: 'Sync Data Lake' }));

    await waitFor(() => {
      expect(syncLakeMock).toHaveBeenCalledWith({ profile: 'full' });
    });

    const syncBanner = await screen.findByTestId('lake-sync-result');
    expect(syncBanner).toHaveTextContent('Sync completed (full, contract 2.1.0)');
    expect(syncBanner).toHaveTextContent('Downloaded: 14');
    // Refreshes health after sync
    expect(getLakeHealthMock).toHaveBeenCalledTimes(2);
  });

  it('surfaces Data Lake sync errors cleanly', async () => {
    syncLakeMock.mockRejectedValueOnce(new Error('Manifest download failed'));
    render(<SettingsPage />);

    await screen.findByTestId('lake-status-badge');
    fireEvent.click(screen.getByRole('button', { name: 'Sync Data Lake' }));

    const errBanner = await screen.findByTestId('lake-sync-error');
    expect(errBanner).toHaveTextContent('Manifest download failed');
  });
});
