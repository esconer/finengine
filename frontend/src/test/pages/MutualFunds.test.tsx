import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import MutualFundsPage from '@/app/dashboard/mutual-funds/page';

const searchMock = vi.fn();
const getSchemeMock = vi.fn();
const getMonthlyAumMock = vi.fn();

vi.mock('@/lib/api', () => ({
  mutualFundsApi: {
    search: (...args: unknown[]) => searchMock(...args),
    getScheme: (...args: unknown[]) => getSchemeMock(...args),
    getMonthlyAum: (...args: unknown[]) => getMonthlyAumMock(...args),
  },
}));

// Stub Recharts ResponsiveContainer for jsdom
vi.mock('recharts', async () => {
  const actual = await vi.importActual<typeof import('recharts')>('recharts');
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="responsive-container">{children}</div>
    ),
  };
});

describe('MutualFundsPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getMonthlyAumMock.mockResolvedValue({ count: 0, records: [] });
    searchMock.mockResolvedValue({
      data_status: 'available',
      as_of: '2026-12-03',
      count: 2,
      schemes: [
        {
          scheme_code: '122639',
          scheme_name: 'Parag Parikh Flexi Cap Fund - Direct Plan - Growth',
          amc: 'PPFAS Mutual Fund',
          category: 'Flexi Cap',
          nav: 84.56,
          nav_date: '2026-12-03',
        },
        {
          scheme_code: '120716',
          scheme_name: 'UTI Nifty 50 Index Fund - Direct Plan - Growth',
          amc: null,
          category: null,
          nav: null,
          nav_date: null,
        },
      ],
    });

    getSchemeMock.mockResolvedValue({
      data_status: 'available',
      scheme_code: '122639',
      scheme_name: 'Parag Parikh Flexi Cap Fund - Direct Plan - Growth',
      latest_nav: 84.56,
      latest_date: '2026-12-03',
      return_1y_pct: 22.45,
      annualized_vol_pct: 12.1,
      max_drawdown_pct: -8.35,
      history: [
        { date: '2026-01-01', nav: 70.12 },
        { date: '2026-12-03', nav: 84.56 },
      ],
    });
  });

  it('loads schemes on mount, formats INR NAV, and renders absent values as N/A or em-dash', async () => {
    render(<MutualFundsPage />);

    await waitFor(() => {
      expect(searchMock).toHaveBeenCalledWith({ limit: 50 });
    });

    expect(await screen.findByText('Parag Parikh Flexi Cap Fund - Direct Plan - Growth')).toBeDefined();
    expect(screen.getByText('₹84.56')).toBeDefined();
    expect(screen.getByText('UTI Nifty 50 Index Fund - Direct Plan - Growth')).toBeDefined();
    // Null NAV renders N/A, never ₹0.00
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText('₹0.00')).toBeNull();
    expect(screen.queryByText('Active')).toBeNull();
  });

  it('submits search query and category filter', async () => {
    render(<MutualFundsPage />);
    await screen.findByText('122639');

    fireEvent.change(screen.getByLabelText('Search Scheme Name or Code'), {
      target: { value: 'Parag' },
    });
    fireEvent.change(screen.getByLabelText('Category'), {
      target: { value: 'Flexi Cap' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));

    await waitFor(() => {
      expect(searchMock).toHaveBeenCalledWith({
        limit: 50,
        q: 'Parag',
        category: 'Flexi Cap',
      });
    });
  });

  it('inspects a scheme and displays live NAV metrics and handles null metrics without fabricating 0%', async () => {
    render(<MutualFundsPage />);

    const inspectBtn = await screen.findByRole('button', {
      name: 'Inspect Parag Parikh Flexi Cap Fund - Direct Plan - Growth',
    });
    fireEvent.click(inspectBtn);

    await waitFor(() => {
      expect(getSchemeMock).toHaveBeenCalledWith('122639', 365);
    });

    expect(await screen.findByText('22.45%')).toBeDefined();
    expect(screen.getByText('12.10%')).toBeDefined();
    expect(screen.getByText('-8.35%')).toBeDefined();
    expect(screen.getByTestId('mf-nav-chart')).toBeDefined();

    // Change lookback window to 180 days with null metrics returned
    getSchemeMock.mockResolvedValueOnce({
      data_status: 'partial',
      scheme_code: '122639',
      scheme_name: 'Parag Parikh Flexi Cap Fund - Direct Plan - Growth',
      latest_nav: null,
      latest_date: null,
      return_1y_pct: null,
      annualized_vol_pct: null,
      max_drawdown_pct: null,
      history: [],
    });

    fireEvent.change(screen.getByLabelText('Lookback Window'), {
      target: { value: '180' },
    });

    await waitFor(() => {
      expect(getSchemeMock).toHaveBeenCalledWith('122639', 180);
    });

    expect(await screen.findByText('No NAV history points available for the selected window.')).toBeDefined();
    expect(screen.queryByText('0.00%')).toBeNull();
  });

  it('renders unavailable notice when lake mutual funds data is unavailable', async () => {
    searchMock.mockResolvedValueOnce({
      data_status: 'unavailable',
      as_of: null,
      count: 0,
      schemes: [],
    });

    render(<MutualFundsPage />);

    expect(await screen.findByTestId('mf-unavailable')).toBeDefined();
    expect(screen.getByTestId('mf-as-of')).toHaveTextContent('As of: —');
  });

  it('normalizes PascalCase AMFI monthly AUM records from backend', async () => {
    getMonthlyAumMock.mockResolvedValueOnce({
      count: 1,
      records: [
        {
          Date: '2026-11-30',
          Category: 'Equity Schemes',
          AUM_Cr: 3050000,
          NetFlow_Cr: 35000,
          Folios: 145000000,
        },
      ],
    });

    render(<MutualFundsPage />);

    expect(await screen.findByText('Equity Schemes')).toBeDefined();
    expect(screen.getByText('14,50,00,000')).toBeDefined();
    expect(screen.getAllByText(/30\.50 L Cr/).length).toBeGreaterThanOrEqual(1);
  });
});
