import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import MacroFxPage from '@/app/dashboard/macro/page';
import type {
  MacroFxResponse,
  MacroRatesResponse,
  FpiMonthlyResponse,
} from '@/types';

const getFxRatesMock = vi.fn<(...args: unknown[]) => Promise<MacroFxResponse>>();
const getMacroRatesMock = vi.fn<(...args: unknown[]) => Promise<MacroRatesResponse>>();
const getFpiMonthlyMock = vi.fn<(...args: unknown[]) => Promise<FpiMonthlyResponse>>();

const exportToCsvMock = vi.fn();
const printTearSheetMock = vi.fn();

vi.mock('@/lib/api', () => ({
  macroApi: {
    getFxRates: (...args: unknown[]) => getFxRatesMock(...args),
    getMacroRates: (...args: unknown[]) => getMacroRatesMock(...args),
    getFpiMonthly: (...args: unknown[]) => getFpiMonthlyMock(...args),
  },
}));

vi.mock('@/lib/exportUtils', () => ({
  exportToCsv: (...args: unknown[]) => exportToCsvMock(...args),
  printTearSheet: (...args: unknown[]) => printTearSheetMock(...args),
}));

vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="responsive-container">{children}</div>
  ),
  LineChart: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="line-chart">{children}</div>
  ),
  BarChart: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="bar-chart">{children}</div>
  ),
  Line: () => <div />,
  Bar: () => <div />,
  ReferenceLine: () => <div />,
  XAxis: () => <div />,
  YAxis: () => <div />,
  CartesianGrid: () => <div />,
  Tooltip: () => <div />,
  Legend: () => <div />,
}));

const sampleFxResponse: MacroFxResponse = {
  data_status: 'available',
  as_of: '2026-12-03',
  count: 2,
  latest: {
    date: '2026-12-03',
    usd_inr: 84.42,
    eur_inr: 89.15,
    gbp_inr: 106.78,
    jpy_inr: 0.5512,
  },
  series: [
    {
      date: '2026-12-02',
      usd_inr: 84.3,
      eur_inr: 88.95,
      gbp_inr: 106.4,
      jpy_inr: 0.549,
    },
    {
      date: '2026-12-03',
      usd_inr: 84.42,
      eur_inr: 89.15,
      gbp_inr: 106.78,
      jpy_inr: 0.5512,
    },
  ],
};

const sampleRatesResponse: MacroRatesResponse = {
  data_status: 'available',
  as_of: '2026-12-03',
  count: 2,
  latest: {
    date: '2026-12-03',
    india_10y_pct: 6.82,
    india_short_rate_pct: 6.45,
    rbi_repo_pct: 6.5,
    india_cpi_index: 194.2,
  },
  series: [
    {
      date: '2026-11-01',
      india_10y_pct: 6.85,
      india_short_rate_pct: 6.48,
      rbi_repo_pct: 6.5,
      india_cpi_index: 193.5,
    },
    {
      date: '2026-12-03',
      india_10y_pct: 6.82,
      india_short_rate_pct: 6.45,
      rbi_repo_pct: 6.5,
      india_cpi_index: 194.2,
    },
  ],
};

const sampleFpiResponse: FpiMonthlyResponse = {
  data_status: 'available',
  as_of: '2026-11',
  count: 2,
  latest: {
    date: '2026-11',
    equity_net_cr: 12500,
    debt_net_cr: -4200,
    hybrid_net_cr: 300,
    total_net_cr: 8600,
  },
  series: [
    {
      date: '2026-10',
      equity_net_cr: -9400,
      debt_net_cr: 5100,
      hybrid_net_cr: null,
      total_net_cr: -4300,
    },
    {
      date: '2026-11',
      equity_net_cr: 12500,
      debt_net_cr: -4200,
      hybrid_net_cr: 300,
      total_net_cr: 8600,
    },
  ],
};

describe('MacroFxPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getFxRatesMock.mockResolvedValue(sampleFxResponse);
    getMacroRatesMock.mockResolvedValue(sampleRatesResponse);
    getFpiMonthlyMock.mockResolvedValue(sampleFpiResponse);
  });

  it('shows loading placeholders and disables action buttons while requests are in flight', () => {
    getFxRatesMock.mockImplementation(() => new Promise<MacroFxResponse>(() => {}));
    getMacroRatesMock.mockImplementation(() => new Promise<MacroRatesResponse>(() => {}));
    getFpiMonthlyMock.mockImplementation(() => new Promise<FpiMonthlyResponse>(() => {}));

    render(<MacroFxPage />);

    expect(screen.getAllByText('...')).toHaveLength(12);
    expect(screen.getByTestId('export-macro-csv-btn')).toBeDisabled();
    expect(screen.getByTestId('export-macro-pdf-btn')).toBeDisabled();
    expect(screen.getByRole('button', { name: /Refresh Terminal/i })).toBeDisabled();
  });

  it('loads and renders FX cross-rate cards, sovereign yields, RBI policy rates, and FPI flows table', async () => {
    render(<MacroFxPage />);

    await waitFor(() => {
      expect(getFxRatesMock).toHaveBeenCalledWith({ days: 365 });
      expect(getMacroRatesMock).toHaveBeenCalledWith({ days: 1095 });
      expect(getFpiMonthlyMock).toHaveBeenCalledWith({ months: 24 });
    });

    // FX KPI cards
    expect(await screen.findByText('₹84.42')).toBeDefined();
    expect(screen.getByText('₹89.15')).toBeDefined();
    expect(screen.getByText('₹106.78')).toBeDefined();
    expect(screen.getByText('₹0.5512')).toBeDefined();

    // Sovereign yields & policy rates cards
    expect(screen.getByText('6.82%')).toBeDefined();
    expect(screen.getByText('6.45%')).toBeDefined();
    expect(screen.getByText('6.50%')).toBeDefined();
    expect(screen.getByText('194.20')).toBeDefined();

    // FPI cards and monthly table rows
    expect(screen.getAllByText('+₹12,500 Cr').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('-₹4,200 Cr').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('+₹300 Cr').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('+₹8,600 Cr').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('2026-10')).toBeDefined();
    expect(screen.getByText('-₹9,400 Cr')).toBeDefined();
    expect(screen.getByText('+₹5,100 Cr')).toBeDefined();
    // Absent hybrid value in 2026-10 renders N/A, never 0
    expect(screen.getByText('N/A')).toBeDefined();
  });

  it('switches the active FX cross-rate pair when a currency tab button is clicked', async () => {
    render(<MacroFxPage />);
    await screen.findByText('₹84.42');

    const eurButton = screen.getByRole('button', { name: 'EUR / INR' });
    fireEvent.click(eurButton);

    expect(eurButton.className).toContain('bg-blue-600');
  });

  it('renders per-section error fallback banners and retries all endpoints when Retry is clicked', async () => {
    getFxRatesMock.mockRejectedValueOnce(new Error('FX lake parquet missing'));
    getMacroRatesMock.mockRejectedValueOnce(new Error('Rates endpoint timed out'));
    getFpiMonthlyMock.mockRejectedValueOnce(new Error('NSDL FPI table unavailable'));

    render(<MacroFxPage />);

    expect(await screen.findByTestId('macro-fx-error')).toHaveTextContent(
      'FX lake parquet missing'
    );
    expect(screen.getByTestId('macro-rates-error')).toHaveTextContent(
      'Rates endpoint timed out'
    );
    expect(screen.getByTestId('macro-fpi-error')).toHaveTextContent(
      'NSDL FPI table unavailable'
    );

    const retryButtons = screen.getAllByRole('button', { name: 'Retry' });
    expect(retryButtons).toHaveLength(3);

    fireEvent.click(retryButtons[0]);

    await waitFor(() => {
      expect(getFxRatesMock).toHaveBeenCalledTimes(2);
      expect(getMacroRatesMock).toHaveBeenCalledTimes(2);
      expect(getFpiMonthlyMock).toHaveBeenCalledTimes(2);
    });

    expect(await screen.findByText('₹84.42')).toBeDefined();
    expect(screen.queryByTestId('macro-fx-error')).toBeNull();
  });

  it('renders empty state notices and keeps CSV export disabled when all series are empty', async () => {
    getFxRatesMock.mockResolvedValueOnce({
      data_status: 'unavailable',
      as_of: null,
      series: [],
    });
    getMacroRatesMock.mockResolvedValueOnce({
      data_status: 'unavailable',
      as_of: null,
      series: [],
    });
    getFpiMonthlyMock.mockResolvedValueOnce({
      data_status: 'unavailable',
      as_of: null,
      series: [],
    });

    render(<MacroFxPage />);

    expect(
      await screen.findByText(/No FX cross-rate series available/i)
    ).toBeDefined();
    expect(
      screen.getByText(/No macro interest rate series available/i)
    ).toBeDefined();
    expect(
      screen.getByText(/No NSDL monthly FPI flow records available/i)
    ).toBeDefined();
    expect(screen.getByTestId('export-macro-csv-btn')).toBeDisabled();
  });

  it('exports combined CSV dataset, triggers PDF tear-sheet print, and refreshes terminal', async () => {
    render(<MacroFxPage />);
    await screen.findByText('₹84.42');

    const csvBtn = screen.getByTestId('export-macro-csv-btn');
    const pdfBtn = screen.getByTestId('export-macro-pdf-btn');
    expect(csvBtn).not.toBeDisabled();
    expect(pdfBtn).not.toBeDisabled();

    fireEvent.click(csvBtn);
    expect(exportToCsvMock).toHaveBeenCalledTimes(1);
    expect(exportToCsvMock).toHaveBeenCalledWith(
      'india_macro_fx_fpi_dataset',
      expect.arrayContaining([
        expect.objectContaining({
          date: '2026-12-03',
          usd_inr: 84.42,
          india_10y_pct: 6.82,
        }),
        expect.objectContaining({
          date: '2026-11',
          fpi_equity_net_cr: 12500,
          fpi_total_net_cr: 8600,
        }),
      ]),
      expect.arrayContaining([
        expect.objectContaining({ key: 'date', label: 'Date' }),
        expect.objectContaining({ key: 'usd_inr', label: 'USD/INR' }),
        expect.objectContaining({ key: 'fpi_total_net_cr', label: 'FPI Total Net (INR Cr)' }),
      ])
    );

    fireEvent.click(pdfBtn);
    expect(printTearSheetMock).toHaveBeenCalledTimes(1);
    expect(printTearSheetMock).toHaveBeenCalledWith(
      'India Macro, FX & FPI Institutional Brief',
      expect.arrayContaining([
        expect.objectContaining({ heading: 'India FX Cross-Rates (INR)' }),
        expect.objectContaining({ heading: 'Sovereign Yields & RBI Policy Rates' }),
        expect.objectContaining({
          heading: 'NSDL Monthly FPI Net Investment Flows (Last 12 Months)',
        }),
      ]),
      expect.objectContaining({
        asOf: '2026-12-03',
      })
    );

    fireEvent.click(screen.getByRole('button', { name: /Refresh Terminal/i }));
    await waitFor(() => {
      expect(getFxRatesMock).toHaveBeenCalledTimes(2);
      expect(getMacroRatesMock).toHaveBeenCalledTimes(2);
      expect(getFpiMonthlyMock).toHaveBeenCalledTimes(2);
    });
  });
});
