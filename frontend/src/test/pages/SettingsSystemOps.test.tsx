import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import SettingsPage from '@/app/dashboard/settings/page';
import type {
  SystemBackupsListResponse,
  SystemBackupRunResponse,
  BrokerWsStatusResponse,
  SystemMetricsResponse,
} from '@/lib/api';

const getConfigMock = vi.fn().mockResolvedValue({
  primary_source: 'bfinance' as const,
  cache_ttl_minutes: 60,
  enable_cache: true,
});
const updateConfigMock = vi.fn().mockResolvedValue({
  primary_source: 'bfinance' as const,
  cache_ttl_minutes: 60,
  enable_cache: true,
});
const clearCacheMock = vi.fn().mockResolvedValue({
  cleared: {},
  total_rows_cleared: 0,
  portfolio_preserved: true,
});
const getLakeHealthMock = vi.fn().mockResolvedValue({
  data_status: 'available' as const,
  has_local: true,
  lake_dir: '/data/bfinance-lake',
  lake_url: 'https://lake.example.com/v1',
  policy: 'local_first',
  contract_version: '2.1.0',
  parquet_files: 1200,
  as_of: '2026-12-03',
  datasets: {},
});
const syncLakeMock = vi.fn().mockResolvedValue({
  status: 'completed',
  profile: 'core_longterm',
  downloaded: 0,
  up_to_date_skipped: 1200,
  total_in_manifest: 1200,
  contract_version: '2.1.0',
});

const getBackupsMock = vi.fn<() => Promise<SystemBackupsListResponse>>();
const triggerBackupMock = vi.fn<() => Promise<SystemBackupRunResponse>>();
const getBrokerWsStatusMock = vi.fn<() => Promise<BrokerWsStatusResponse>>();
const getMetricsMock = vi.fn<() => Promise<SystemMetricsResponse>>();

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
    getBackups: () => getBackupsMock(),
    triggerBackup: () => triggerBackupMock(),
    getBrokerWsStatus: () => getBrokerWsStatusMock(),
    getMetrics: () => getMetricsMock(),
  },
}));

vi.mock('@/lib/store', () => ({
  useUIStore: () => ({ darkMode: true, toggleDarkMode: vi.fn() }),
  usePortfolioStore: () => ({ fetchPortfolio: vi.fn().mockResolvedValue(undefined) }),
}));

const sampleBackupsResponse: SystemBackupsListResponse = {
  count: 2,
  backup_dir: '/var/lib/finengine/backups',
  backups: [
    {
      filename: 'finengine_20261203_090000.db',
      size_bytes: 2621440,
      created_at: '2026-12-03T09:00:00Z',
      integrity_ok: true,
    },
    {
      filename: 'finengine_20261202_090000.db',
      size_bytes: 20480,
      created_at: '2026-12-02T09:00:00Z',
      integrity_ok: false,
    },
  ],
};

const disabledBrokerWsResponse: BrokerWsStatusResponse = {
  provider: null,
  enabled: false,
  status: 'disabled',
  supported_providers: ['zerodha_kite', 'upstox'],
};

const enabledBrokerWsResponse: BrokerWsStatusResponse = {
  provider: 'zerodha_kite',
  enabled: true,
  status: 'connected',
  supported_providers: ['zerodha_kite', 'upstox'],
};

const sampleMetricsResponse: SystemMetricsResponse = {
  uptime_seconds: 5420,
  requests_total: 42,
  errors_total: 1,
  routes: {
    'GET /api/v1/portfolio': {
      count: 30,
      errors: 0,
      client_errors: 0,
      p50_ms: 4.2,
      p95_ms: 11.5,
    },
    'GET /api/v1/analytics/stress-test': {
      count: 12,
      errors: 1,
      client_errors: 0,
      p50_ms: 18.0,
      p95_ms: 42.6,
    },
  },
  kernels: {
    hrp_weights: { rust: 305, python: 10, total: 315 },
    correlated_mc: { rust: 5, python: 4, total: 9 },
  },
  kernel_totals: {
    rust: 310,
    python: 14,
  },
  caches: {
    fx_rates: { hits: 8, misses: 2, hit_rate: 0.8 },
    price_history: { hits: 76, misses: 14, hit_rate: 0.8444 },
  },
};

describe('SettingsPage — Local SQLite Backups & Broker WebSocket Feed', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getBackupsMock.mockResolvedValue(sampleBackupsResponse);
    triggerBackupMock.mockResolvedValue({
      success: true,
      filename: 'finengine_20261204_080000.db',
      size_bytes: 2700000,
      integrity_ok: true,
      message: 'Created verified backup finengine_20261204_080000.db',
    });
    getBrokerWsStatusMock.mockResolvedValue(disabledBrokerWsResponse);
    getMetricsMock.mockResolvedValue(sampleMetricsResponse);
  });

  it('lists local SQLite backup snapshots with formatted sizes, timestamps, and integrity badges', async () => {
    render(<SettingsPage />);

    await waitFor(() => {
      expect(getBackupsMock).toHaveBeenCalledTimes(1);
      expect(getBrokerWsStatusMock).toHaveBeenCalledTimes(1);
    });

    expect(await screen.findByText('finengine_20261203_090000.db')).toBeDefined();
    expect(screen.getByText('finengine_20261202_090000.db')).toBeDefined();
    expect(screen.getByText('SQLite Backup Snapshots (2)')).toBeDefined();
    expect(screen.getByText('Directory: /var/lib/finengine/backups')).toBeDefined();
    expect(screen.getByText('2.50 MB')).toBeDefined();
    expect(screen.getByText('20.0 KB')).toBeDefined();
    expect(screen.getByText('2026-12-03T09:00:00Z')).toBeDefined();
    expect(screen.getByText('Verified')).toBeDefined();
    expect(screen.getByText('Failed')).toBeDefined();
  });

  it('triggers a manual SQLite backup via systemApi.triggerBackup and refreshes ops status', async () => {
    render(<SettingsPage />);
    await screen.findByText('finengine_20261203_090000.db');

    fireEvent.click(screen.getByTestId('create-backup-now-btn'));

    await waitFor(() => {
      expect(triggerBackupMock).toHaveBeenCalledTimes(1);
    });

    expect(await screen.findByTestId('backup-create-result')).toHaveTextContent(
      'Created verified backup finengine_20261204_080000.db'
    );
    await waitFor(() => {
      expect(getBackupsMock).toHaveBeenCalledTimes(2);
      expect(getBrokerWsStatusMock).toHaveBeenCalledTimes(2);
    });
  });

  it('surfaces backup creation error cleanly when systemApi.triggerBackup fails', async () => {
    triggerBackupMock.mockRejectedValueOnce(new Error('Disk full while writing SQLite snapshot'));
    render(<SettingsPage />);
    await screen.findByText('finengine_20261203_090000.db');

    fireEvent.click(screen.getByTestId('create-backup-now-btn'));

    expect(await screen.findByTestId('backup-create-error')).toHaveTextContent(
      'Disk full while writing SQLite snapshot'
    );
    expect(screen.queryByTestId('backup-create-result')).toBeNull();
  });

  it('renders empty state when no SQLite backup snapshots exist', async () => {
    getBackupsMock.mockResolvedValueOnce({
      count: 0,
      backup_dir: '/var/lib/finengine/backups',
      backups: [],
    });

    render(<SettingsPage />);

    expect(await screen.findByTestId('backups-empty-state')).toHaveTextContent(
      'No local SQLite backup snapshots found yet.'
    );
    expect(screen.getByText('SQLite Backup Snapshots (0)')).toBeDefined();
  });

  it('renders error banner when loading SQLite backups fails', async () => {
    getBackupsMock.mockRejectedValueOnce(new Error('Backups endpoint returned 500'));

    render(<SettingsPage />);

    expect(await screen.findByTestId('backups-list-error')).toHaveTextContent(
      'Backups endpoint returned 500'
    );
    expect(screen.getByTestId('backups-empty-state')).toBeDefined();
  });

  it('renders disabled Broker WebSocket Feed status card with .env setup hint and supported providers', async () => {
    render(<SettingsPage />);

    expect(await screen.findByTestId('broker-ws-enabled-badge')).toHaveTextContent('Disabled');
    expect(screen.getByTestId('broker-ws-provider')).toHaveTextContent('Unconfigured');
    expect(screen.getByText('disabled')).toBeDefined();
    expect(screen.getByText('zerodha_kite')).toBeDefined();
    expect(screen.getByText('upstox')).toBeDefined();
    expect(screen.getByTestId('broker-ws-env-hint')).toHaveTextContent('BROKER_WS_PROVIDER');
    expect(screen.getByTestId('broker-ws-env-hint')).toHaveTextContent('BROKER_WS_TOKEN');
  });

  it('renders enabled Broker WebSocket Feed status card without .env setup hint', async () => {
    getBrokerWsStatusMock.mockResolvedValueOnce(enabledBrokerWsResponse);

    render(<SettingsPage />);

    expect(await screen.findByTestId('broker-ws-enabled-badge')).toHaveTextContent('Enabled');
    expect(screen.getByTestId('broker-ws-provider')).toHaveTextContent('zerodha_kite');
    expect(screen.getByText('connected')).toBeDefined();
    expect(screen.queryByTestId('broker-ws-env-hint')).toBeNull();
  });

  it('surfaces Broker WebSocket status errors and reloads both ops endpoints via Refresh Ops', async () => {
    getBrokerWsStatusMock.mockRejectedValueOnce(new Error('Broker WS status check failed'));

    render(<SettingsPage />);

    expect(await screen.findByTestId('broker-ws-error')).toHaveTextContent(
      'Broker WS status check failed'
    );

    fireEvent.click(screen.getByRole('button', { name: /Refresh Ops/i }));

    await waitFor(() => {
      expect(getBackupsMock).toHaveBeenCalledTimes(2);
      expect(getBrokerWsStatusMock).toHaveBeenCalledTimes(2);
    });
    expect(await screen.findByTestId('broker-ws-enabled-badge')).toHaveTextContent('Disabled');
  });

  it('renders Runtime Telemetry card with exact backend observability.py payload', async () => {
    render(<SettingsPage />);

    expect(await screen.findByTestId('telemetry-kernels')).toHaveTextContent('310 Rust / 14 Py');
    expect(screen.getByTestId('telemetry-cache-hit-rate')).toHaveTextContent('84.0%');
    expect(screen.getByTestId('telemetry-total-requests')).toHaveTextContent('42');
    expect(screen.getByTestId('telemetry-p95-latency')).toHaveTextContent('42.6 ms');
    expect(screen.getByTestId('telemetry-uptime')).toHaveTextContent('Uptime: 1h 30m');
  });

  it('aggregates kernel counts from kernels map when kernel_totals is omitted', async () => {
    getMetricsMock.mockResolvedValueOnce({
      uptime_seconds: 12.3,
      requests_total: 10,
      errors_total: 0,
      routes: {
        'GET /api/v1/portfolio': {
          count: 10,
          errors: 0,
          client_errors: 0,
          p50_ms: 4.2,
          p95_ms: 11.5,
        },
      },
      kernels: {
        hrp_weights: { rust: 5, python: 2, total: 7 },
      },
      caches: {
        fx_rates: { hits: 8, misses: 2, hit_rate: 0.8 },
      },
    });

    render(<SettingsPage />);

    expect(await screen.findByTestId('telemetry-kernels')).toHaveTextContent('5 Rust / 2 Py');
    expect(screen.getByTestId('telemetry-cache-hit-rate')).toHaveTextContent('80.0%');
    expect(screen.getByTestId('telemetry-total-requests')).toHaveTextContent('10');
    expect(screen.getByTestId('telemetry-p95-latency')).toHaveTextContent('11.5 ms');
    expect(screen.getByTestId('telemetry-uptime')).toHaveTextContent('Uptime: 12s');
  });

  it('falls back gracefully when runtime telemetry fields are partial or non-finite', async () => {
    getMetricsMock.mockResolvedValueOnce({
      uptime_seconds: Number.NaN,
      requests_total: Number.POSITIVE_INFINITY,
      errors_total: 0,
      routes: {},
      kernels: {},
      kernel_totals: {},
      caches: {},
    });

    render(<SettingsPage />);

    expect(await screen.findByTestId('telemetry-kernels')).toHaveTextContent('—');
    expect(screen.getByTestId('telemetry-cache-hit-rate')).toHaveTextContent('—');
    expect(screen.getByTestId('telemetry-total-requests')).toHaveTextContent('—');
    expect(screen.getByTestId('telemetry-p95-latency')).toHaveTextContent('—');
    expect(screen.queryByTestId('telemetry-uptime')).toBeNull();
  });

  it('surfaces Runtime Telemetry errors and recovers on Refresh Ops', async () => {
    getMetricsMock.mockRejectedValueOnce(new Error('Metrics endpoint unavailable'));

    render(<SettingsPage />);

    expect(await screen.findByTestId('runtime-telemetry-error')).toHaveTextContent(
      'Metrics endpoint unavailable'
    );
    expect(screen.getByTestId('runtime-telemetry-empty')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Refresh Ops/i }));

    await waitFor(() => {
      expect(getMetricsMock).toHaveBeenCalledTimes(2);
    });
    expect(await screen.findByTestId('telemetry-kernels')).toHaveTextContent('310 Rust / 14 Py');
  });
});
