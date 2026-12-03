import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import DerivativesPage from '@/app/dashboard/derivatives/page';

const getSummaryMock = vi.fn();

vi.mock('@/lib/api', () => ({
  derivativesApi: {
    getSummary: (...args: unknown[]) => getSummaryMock(...args),
  },
}));

describe('DerivativesPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getSummaryMock.mockResolvedValue({
      data_status: 'available',
      symbol: 'NIFTY',
      as_of: '2026-12-03',
      pcr_oi: 1.18,
      total_call_oi: 12500000,
      total_put_oi: 14750000,
      max_pain_strike: 24500,
      expiries: ['2026-12-10', '2026-12-31'],
      fo_ban_list: ['RBLBANK', 'SAIL'],
      option_chain: [
        {
          strike: 24500,
          option_type: 'CE',
          expiry: '2026-12-10',
          close: 142.5,
          open_interest: 3200000,
          volume: 950000,
        },
        {
          strike: 24500,
          option_type: 'PE',
          expiry: '2026-12-31',
          close: null,
          open_interest: null,
          volume: null,
        },
      ],
      futures: [
        {
          date: '2026-12-03',
          symbol: 'NIFTY',
          expiry: '2026-12-31',
          close: 24610.25,
          open_interest: 11200000,
          volume: 210000,
        },
      ],
      participant_oi: [
        {
          date: '2026-12-03',
          client_type: 'FII',
          fut_idx_long: 185000,
          fut_idx_short: 140000,
          net_idx_fut: 45000,
        },
      ],
    });
  });

  it('loads NIFTY derivatives summary, formats en-IN INR/OI values, and renders ban list & tables', async () => {
    render(<DerivativesPage />);

    await waitFor(() => {
      expect(getSummaryMock).toHaveBeenCalledWith('NIFTY');
    });

    expect(await screen.findByText('1.18')).toBeDefined();
    expect(screen.getByText('1,25,00,000')).toBeDefined();
    expect(screen.getByText('1,47,50,000')).toBeDefined();
    expect(screen.getByTestId('fo-ban-list')).toHaveTextContent('RBLBANK');
    expect(screen.getByTestId('fo-ban-list')).toHaveTextContent('SAIL');
    expect(screen.getByText('₹24,610.25')).toBeDefined();
    expect(screen.getByText('FII')).toBeDefined();
    expect(screen.getByText('45,000')).toBeDefined();
    // Absent fields in second option row render N/A, never 0
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByText('Active')).toBeNull();
  });

  it('filters option chain by expiry and switches symbol via preset button', async () => {
    render(<DerivativesPage />);
    await screen.findByText('1.18');

    const expirySelect = screen.getByLabelText('Expiry Filter');
    fireEvent.change(expirySelect, { target: { value: '2026-12-10' } });

    expect(screen.getByText('₹142.50')).toBeDefined();

    fireEvent.click(screen.getByRole('button', { name: 'BANKNIFTY' }));

    await waitFor(() => {
      expect(getSummaryMock).toHaveBeenCalledWith('BANKNIFTY');
    });
  });

  it('renders N/A for all null summary KPIs and shows unavailable notice when unavailable', async () => {
    getSummaryMock.mockResolvedValueOnce({
      data_status: 'unavailable',
      symbol: 'NIFTY',
      as_of: null,
      pcr_oi: null,
      total_call_oi: null,
      total_put_oi: null,
      max_pain_strike: null,
      expiries: [],
      fo_ban_list: [],
      option_chain: [],
      futures: [],
      participant_oi: [],
    });

    render(<DerivativesPage />);

    expect(await screen.findByTestId('derivatives-unavailable')).toBeDefined();
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(4);
    expect(screen.queryByText('₹0.00')).toBeNull();
  });
});
