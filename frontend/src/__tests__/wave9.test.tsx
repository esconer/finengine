import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import BacktestPage from '@/app/dashboard/backtest/page';
import DerivativesPage from '@/app/dashboard/derivatives/page';

const runBacktestMock = vi.fn();
const getSummaryMock = vi.fn();
const getChainMock = vi.fn();
const calculatePayoffMock = vi.fn();

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(''),
}));

vi.mock('@/lib/api', () => ({
  analyticsApi: {
    runBacktest: (...args: unknown[]) => runBacktestMock(...args),
  },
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

describe('Wave 9: /dashboard/backtest Page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('invokes analyticsApi.runBacktest with selected parameters and renders KPIs + equity/drawdown charts', async () => {
    runBacktestMock.mockResolvedValue({
      strategy: 'min_vol',
      lookback_days: 126,
      lookback_days_requested: 126,
      rebalance_freq_days: 63,
      rebalance_freq_days_requested: 63,
      requested_windows_honoured: true,
      simulated_days: 300,
      input_days: 426,
      annualized: true,
      minimum_observations_required: 20,
      cagr: 0.1642,
      annualized_volatility: 0.142,
      sharpe_ratio: 0.85,
      sortino_ratio: 1.24,
      max_drawdown: -0.1125,
      calmar_ratio: 1.46,
      total_turnover: 1.85,
      total_rebalances: 5,
      benchmark_method: 'equal_weight_buy_and_hold',
      strategy_accounting: 'self_financing_weight_drift',
      benchmark_cagr: 0.121,
      benchmark_volatility: 0.165,
      benchmark_sharpe: 0.49,
      benchmark_max_drawdown: -0.158,
      equity_curve: [
        { date: '2025-01-01', strategy: 1.0, benchmark: 1.0 },
        { date: '2026-01-01', strategy: 1.1642, benchmark: 1.121 },
      ],
      drawdowns: [
        { date: '2025-01-01', strategy: 0.0, benchmark: 0.0 },
        { date: '2025-06-01', strategy: -0.1125, benchmark: -0.158 },
      ],
      rebalance_events: [],
      universe: ['RELIANCE', 'TCS', 'HDFCBANK'],
      history_days_analyzed: 426,
      pit_integrity: {
        pit_filtered: true,
        filing_lag_days: 45,
        excluded_pre_entry_bars: 18,
        survivorship_warning: null,
      },
    });

    render(<BacktestPage />);

    fireEvent.change(screen.getByLabelText('Strategy / Weighting'), {
      target: { value: 'min_vol' },
    });
    fireEvent.change(screen.getByLabelText('Rebalance Frequency'), {
      target: { value: '63' },
    });
    fireEvent.change(screen.getByLabelText('Transaction Cost (One-Way bps)'), {
      target: { value: '12' },
    });
    fireEvent.change(screen.getByLabelText('Slippage (One-Way bps)'), {
      target: { value: '3' },
    });
    fireEvent.click(screen.getByLabelText(/Enable Point-in-Time \(PIT\) Universe Masking/i));
    fireEvent.click(screen.getByTestId('run-backtest-btn'));

    await waitFor(() => {
      expect(runBacktestMock).toHaveBeenCalledTimes(1);
    });

    const sentPayload = runBacktestMock.mock.calls[0][0] as Record<string, unknown>;
    expect(sentPayload).toMatchObject({
      strategy: 'min_vol',
      rebalance_freq_days: 63,
      transaction_cost_bps: 15,
    });
    expect(typeof sentPayload.pit_constituents).toBe('object');
    expect(sentPayload.pit_constituents).not.toBeNull();
    expect(typeof sentPayload.pit_constituents).not.toBe('boolean');

    expect(await screen.findByTestId('kpi-cagr')).toHaveTextContent('16.42%');
    expect(screen.getByTestId('kpi-sharpe')).toHaveTextContent('0.85');
    expect(screen.getByTestId('kpi-sortino')).toHaveTextContent('1.24');
    expect(screen.getByTestId('kpi-maxdd')).toHaveTextContent('-11.25%');
    expect(screen.getByTestId('kpi-turnover')).toHaveTextContent('185.0%');
    expect(screen.getByTestId('backtest-equity-chart')).toBeDefined();
    expect(screen.getByTestId('backtest-drawdown-chart')).toBeDefined();
    expect(screen.getByTestId('pit-integrity-banner')).toHaveTextContent('18 pre-entry bars masked');
  });

  it('renders honest N/A (never fabricated 0.0%) when annualized metrics are null/missing', async () => {
    runBacktestMock.mockResolvedValue({
      strategy: 'hrp',
      lookback_days: 20,
      lookback_days_requested: 252,
      rebalance_freq_days: 21,
      rebalance_freq_days_requested: 21,
      requested_windows_honoured: false,
      simulated_days: 12,
      input_days: 32,
      annualized: false,
      minimum_observations_required: 20,
      cagr: null,
      annualized_volatility: null,
      sharpe_ratio: null,
      max_drawdown: null,
      calmar_ratio: null,
      total_turnover: null,
      total_rebalances: 1,
      benchmark_method: 'equal_weight_buy_and_hold',
      strategy_accounting: 'self_financing_weight_drift',
      benchmark_cagr: null,
      benchmark_volatility: null,
      benchmark_sharpe: null,
      benchmark_max_drawdown: null,
      equity_curve: [],
      drawdowns: [],
      rebalance_events: [],
      universe: ['RELIANCE', 'TCS'],
      history_days_analyzed: 32,
    });

    render(<BacktestPage />);
    fireEvent.click(screen.getByTestId('run-backtest-btn'));

    expect(await screen.findByTestId('kpi-cagr')).toHaveTextContent('N/A');
    expect(screen.getByTestId('kpi-sharpe')).toHaveTextContent('N/A');
    expect(screen.getByTestId('kpi-sortino')).toHaveTextContent('N/A');
    expect(screen.getByTestId('kpi-maxdd')).toHaveTextContent('N/A');
    expect(screen.getByTestId('kpi-calmar')).toHaveTextContent('N/A');
    expect(screen.getByTestId('kpi-turnover')).toHaveTextContent('N/A');
    expect(screen.queryByText('0.00%')).toBeNull();
  });
});

describe('Wave 9: Derivatives EOD IV Smile / Skew Card', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getSummaryMock.mockResolvedValue({
      data_status: 'available',
      symbol: 'NIFTY',
      as_of: '2026-12-05',
      pcr_oi: 1.12,
      total_call_oi: 1000000,
      total_put_oi: 1120000,
      max_pain_strike: 24500,
      expiries: ['2026-12-10'],
      fo_ban_list: [],
      option_chain: [],
      futures: [],
      participant_oi: [],
    });
  });

  it('renders EOD IV Smile chart and ATM/Wing Put-Call skew when multi-strike IVs are present', async () => {
    getChainMock.mockResolvedValue({
      status: 'ok',
      symbol: 'NIFTY',
      spot: 24500,
      expiry: '2026-12-10',
      expiries: ['2026-12-10'],
      calls: [
        { strike: 24300, option_type: 'call', implied_volatility: 0.18, last_price: 260, open_interest: 100000 },
        { strike: 24500, option_type: 'call', implied_volatility: 0.15, last_price: 140, open_interest: 250000 },
        { strike: 24700, option_type: 'call', implied_volatility: 0.14, last_price: 65, open_interest: 180000 },
      ],
      puts: [
        { strike: 24300, option_type: 'put', implied_volatility: 0.21, last_price: 75, open_interest: 210000 },
        { strike: 24500, option_type: 'put', implied_volatility: 0.175, last_price: 145, open_interest: 260000 },
        { strike: 24700, option_type: 'put', implied_volatility: 0.16, last_price: 255, open_interest: 120000 },
      ],
    });

    render(<DerivativesPage />);

    expect(await screen.findByTestId('iv-smile-card')).toBeDefined();
    expect(screen.getByTestId('iv-smile-atm-call')).toHaveTextContent('15.0%');
    expect(screen.getByTestId('iv-smile-atm-put')).toHaveTextContent('17.5%');
    expect(screen.getByTestId('iv-smile-atm-skew')).toHaveTextContent('+2.50 pp');
    expect(screen.getByTestId('iv-smile-wing-skew')).toHaveTextContent('+7.00 pp');
    expect(screen.getByTestId('iv-smile-chart')).toBeDefined();
  });

  it('renders honest N/A and empty notice when option chain has no IV values', async () => {
    getChainMock.mockResolvedValue({
      status: 'ok',
      symbol: 'NIFTY',
      spot: 24500,
      expiry: '2026-12-10',
      expiries: ['2026-12-10'],
      calls: [{ strike: 24500, option_type: 'call', implied_volatility: null, last_price: 140 }],
      puts: [{ strike: 24500, option_type: 'put', implied_volatility: null, last_price: 145 }],
    });

    render(<DerivativesPage />);

    expect(await screen.findByTestId('iv-smile-empty')).toBeDefined();
    expect(screen.getByTestId('iv-smile-atm-call')).toHaveTextContent('N/A');
    expect(screen.getByTestId('iv-smile-atm-put')).toHaveTextContent('N/A');
    expect(screen.getByTestId('iv-smile-atm-skew')).toHaveTextContent('N/A');
    expect(screen.getByTestId('iv-smile-wing-skew')).toHaveTextContent('N/A');
  });
});
