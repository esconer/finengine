import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import DerivativesPage from '@/app/dashboard/derivatives/page';

const getSummaryMock = vi.fn();
const getChainMock = vi.fn();
const calculatePayoffMock = vi.fn();

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(''),
}));

vi.mock('@/lib/api', () => ({
  derivativesApi: {
    getSummary: (...args: unknown[]) => getSummaryMock(...args),
    getChain: (...args: unknown[]) => getChainMock(...args),
    calculatePayoff: (...args: unknown[]) => calculatePayoffMock(...args),
  },
}));

vi.mock('@/lib/exportUtils', () => ({
  exportToCsv: vi.fn(),
  printTearSheet: vi.fn(),
}));

vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="responsive-container">{children}</div>
  ),
  AreaChart: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="area-chart">{children}</div>
  ),
  Area: () => <div />,
  ReferenceLine: () => <div />,
  XAxis: () => <div />,
  YAxis: () => <div />,
  CartesianGrid: () => <div />,
  Tooltip: () => <div />,
}));

describe('DerivativesPage (OMON Desk)', () => {
  beforeEach(() => {
    vi.clearAllMocks();

    getChainMock.mockResolvedValue({
      status: 'ok',
      symbol: 'NIFTY',
      spot: 24520.5,
      expiry: '2026-12-10',
      expiries: ['2026-12-10', '2026-12-31'],
      total_call_oi: 12500000,
      total_put_oi: 14750000,
      pcr_oi: 1.18,
      pcr_volume: 1.05,
      max_pain_strike: 24500,
      calls: [
        {
          strike: 24500,
          option_type: 'call',
          last_price: 142.5,
          open_interest: 3200000,
          volume: 950000,
          implied_volatility: 0.165,
          delta: 0.521,
          gamma: 0.0012,
          theta: -12.4,
          vega: 9.8,
        },
      ],
      puts: [
        {
          strike: 24500,
          option_type: 'put',
          last_price: null,
          open_interest: null,
          volume: null,
          implied_volatility: null,
          delta: null,
          gamma: null,
          theta: null,
          vega: null,
        },
      ],
    });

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
      option_chain: [],
      futures: [],
      participant_oi: [],
    });

    calculatePayoffMock.mockResolvedValue({
      spot: 24520.5,
      spot_range_pct: 0.15,
      points: 61,
      spot_grid: [23500, 24500, 25500],
      expiry_payoff: [-55, 145, -55],
      net_premium: -55,
      max_profit: null,
      max_loss: -55,
      max_profit_unlimited: true,
      max_loss_unlimited: false,
      breakevens: [24355, 24645],
    });
  });

  it('loads NIFTY chain + summary, renders calls/puts Greeks, ban list, and N/A for absent fields', async () => {
    render(<DerivativesPage />);

    await waitFor(() => {
      expect(getChainMock).toHaveBeenCalledWith('NIFTY', undefined);
      expect(getSummaryMock).toHaveBeenCalledWith('NIFTY');
    });

    expect(await screen.findByText('1.18')).toBeDefined();
    expect(screen.getByText('1,25,00,000')).toBeDefined();
    expect(screen.getByText('1,47,50,000')).toBeDefined();
    expect(screen.getByText('₹142.50')).toBeDefined();
    expect(screen.getByText('16.50%')).toBeDefined();
    expect(screen.getByText('0.521')).toBeDefined();
    expect(screen.getByText('RBLBANK')).toBeDefined();
    expect(screen.getByText('SAIL')).toBeDefined();
    // Absent put fields render N/A, never 0
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(4);
    expect(screen.queryByText('₹0.00')).toBeNull();
  });

  it('filters by expiry and switches symbol via preset button', async () => {
    render(<DerivativesPage />);
    await screen.findByText('1.18');

    const expirySelect = screen.getByLabelText('Expiry');
    fireEvent.change(expirySelect, { target: { value: '2026-12-10' } });

    await waitFor(() => {
      expect(getChainMock).toHaveBeenCalledWith('NIFTY', { expiry: '2026-12-10' });
    });

    fireEvent.click(screen.getByRole('button', { name: 'BANKNIFTY' }));

    await waitFor(() => {
      expect(getChainMock).toHaveBeenCalledWith('BANKNIFTY', undefined);
      expect(getSummaryMock).toHaveBeenCalledWith('BANKNIFTY');
    });
  });

  it('maps Bull Call Spread legs to side long/short and renders spot_grid + expiry_payoff without crashing on numeric points', async () => {
    render(<DerivativesPage />);
    await screen.findByText('1.18');

    fireEvent.click(screen.getByRole('button', { name: 'Bull Call Spread' }));
    fireEvent.click(screen.getByRole('button', { name: 'Compute Payoff Curve' }));

    await waitFor(() => {
      expect(calculatePayoffMock).toHaveBeenCalledTimes(1);
    });

    const sentPayload = calculatePayoffMock.mock.calls[0][0];
    expect(sentPayload.legs).toEqual([
      expect.objectContaining({ option_type: 'CE', side: 'long' }),
      expect.objectContaining({ option_type: 'CE', side: 'short' }),
    ]);

    expect(await screen.findByText('Unlimited')).toBeDefined();
    expect(screen.getByTestId('area-chart')).toBeDefined();
  });

  it('surfaces error banner with Retry when both chain and summary fail', async () => {
    getChainMock.mockRejectedValueOnce(new Error('Option chain offline'));
    getSummaryMock.mockRejectedValueOnce(new Error('Derivatives summary offline'));

    render(<DerivativesPage />);

    expect(await screen.findByTestId('derivatives-error')).toHaveTextContent(
      'Option chain offline'
    );
  });
});
