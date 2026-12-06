import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import EquityResearchPage from '@/app/dashboard/equity-research/page';

const navMocks = vi.hoisted(() => ({ search: '' }));

const mocks = vi.hoisted(() => {
  const baseProfile = {
    symbol: 'RELIANCE',
    ticker: 'RELIANCE.NS',
    name: 'Reliance Industries Limited',
    sector: 'Energy',
    industry_group: 'Oil & Gas',
    industry: 'Refining',
    sub_industry: 'Integrated',
    indices: ['NIFTY 50'],
    current_price: 2900.0,
    market_cap_cr: 1900000.0,
    stock_pe: 24.5,
    roce: 16.2,
    roe: 14.5,
    book_value: 1200.0,
    dividend_yield: 0.4,
    custom_ratios: {
      piotroski_score: 7,
      graham_number: 3250.0,
      graham_upside_pct: 12.0,
      enterprise_value_cr: 1950000.0,
      ev_to_ebitda: 12.4,
      interest_coverage: 8.5,
      cfo_to_pat_ratio: 1.15,
    },
    pros: ['Strong market position'],
    cons: ['High capex cycle'],
    peers: [],
    concall_count: 0,
    annual_reports: [],
    credit_ratings: [],
  };

  return {
    baseProfile,
    getFullProfile: vi.fn(),
    getShareholding: vi.fn(),
    getConcalls: vi.fn(),
    getCustomRatios: vi.fn(),
    getAiMemoPrompt: vi.fn(),
    getAiForensicPrompt: vi.fn(),
    getAiDossier: vi.fn(),
    downloadExcelModel: vi.fn(),
    getFinancialStatements: vi.fn(),
    getInsiderTransactions: vi.fn(),
    getIndicators: vi.fn(),
    getVerifiedSnapshot: vi.fn(),
    getStockData: vi.fn(),
  };
});

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(navMocks.search),
}));

vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: any) => <div data-testid="recharts-responsive">{children}</div>,
  AreaChart: ({ children }: any) => <div data-testid="recharts-area-chart">{children}</div>,
  Area: () => <div />,
  XAxis: () => <div />,
  YAxis: () => <div />,
  CartesianGrid: () => <div />,
  Tooltip: () => <div />,
  Legend: () => <div />,
}));

vi.mock('@/lib/api', () => ({
  equityResearchApi: {
    getFullProfile: mocks.getFullProfile,
    getShareholding: mocks.getShareholding,
    getConcalls: mocks.getConcalls,
    getCustomRatios: mocks.getCustomRatios,
    getAiMemoPrompt: mocks.getAiMemoPrompt,
    getAiForensicPrompt: mocks.getAiForensicPrompt,
    getAiDossier: mocks.getAiDossier,
    downloadExcelModel: mocks.downloadExcelModel,
  },
  companyDataApi: {
    getFinancialStatements: mocks.getFinancialStatements,
    getInsiderTransactions: mocks.getInsiderTransactions,
  },
  dataApi: {
    getIndicators: mocks.getIndicators,
    getVerifiedSnapshot: mocks.getVerifiedSnapshot,
    getStockData: mocks.getStockData,
  },
}));

beforeEach(() => {
  navMocks.search = '';
  vi.clearAllMocks();

  mocks.getFullProfile.mockResolvedValue(mocks.baseProfile);
  mocks.getShareholding.mockResolvedValue({
    ticker: 'RELIANCE.NS',
    quarterly: {
      periods: ['2025-09-30'],
      rows: { Promoters: [50.3] },
      chart_series: [{ period: '2025-09-30', promoters: 50.3 }],
    },
    yearly: {
      periods: ['2025'],
      rows: { Promoters: [50.3] },
      chart_series: [{ period: '2025', promoters: 50.3 }],
    },
  });
  mocks.getConcalls.mockResolvedValue({ ticker: 'RELIANCE.NS', count: 0, concalls: [] });
  mocks.getCustomRatios.mockResolvedValue({
    ticker: 'RELIANCE.NS',
    piotroski_score: 8,
    graham_number: 3420.5,
    graham_upside_pct: 17.95,
    enterprise_value_cr: 1950000.0,
    ev_to_ebitda: 11.8,
    interest_coverage: 9.25,
    cfo_to_pat_ratio: 1.32,
    current_price: 2900.0,
    ratios_history: {
      periods: ['FY24', 'FY25'],
      rows: { ROCE: [15.4, 16.2] },
    },
  });
  mocks.getIndicators.mockResolvedValue({
    ticker: 'RELIANCE',
    indicators: ['rsi_14', 'macd', 'sma_20', 'bb_upper'],
    descriptions: { rsi_14: '14-day RSI' },
    window: { start: '2026-09-01', end: '2026-12-04' },
    records: [
      { date: '2026-12-03', close: 2885.5, rsi_14: 58.4, macd: 12.3, sma_20: 2840.1 },
      { date: '2026-12-04', close: 2900.0, rsi_14: 61.2, macd: 14.8, sma_20: 2852.4 },
    ],
  });
  mocks.getVerifiedSnapshot.mockResolvedValue({
    ticker: 'RELIANCE',
    snapshot_date: '2026-12-04',
    latest_row: { close: 2900.0, volume: 4520000, rsi_14: 61.2 },
    recent_closes: [{ date: '2026-12-04', close: 2900.0 }],
    note: 'Verified from local DuckDB lake',
  });
  mocks.getStockData.mockResolvedValue({
    ticker: 'RELIANCE',
    source: 'duckdb_lake',
    from_cache: true,
    data: [
      { ticker: 'RELIANCE', date: '2026-12-03', open: 2870, high: 2895, low: 2860, close: 2885.5, adj_close: 2885.5, volume: 4100000 },
      { ticker: 'RELIANCE', date: '2026-12-04', open: 2890, high: 2915, low: 2880, close: 2900.0, adj_close: 2900.0, volume: 4520000 },
    ],
  });
  mocks.getInsiderTransactions.mockResolvedValue({
    ticker: 'RELIANCE',
    count: 1,
    transactions: [
      {
        date: '2026-11-18',
        insider_name: 'Srichakra Commercials LLP',
        relation: 'Promoter Group',
        transaction_type: 'Market Purchase',
        shares: 250000,
        value: 725000000,
      },
    ],
  });
  mocks.getAiDossier.mockResolvedValue({
    ticker: 'RELIANCE',
    format: 'markdown',
    content: '# RELIANCE Institutional Dossier\n\n- Piotroski F-Score: 8/9\n- ROCE: 16.2%',
  });
});

describe('W2 Equity Research Endpoint Wiring & Honest N/A', () => {
  it('wires Valuation Scorecard tab to getCustomRatios and displays all 6 metrics', async () => {
    render(<EquityResearchPage />);
    await waitFor(() => expect(screen.getByText('Reliance Industries Limited')).toBeDefined());

    fireEvent.click(screen.getByTestId('valuation-tab'));

    await waitFor(() => {
      expect(mocks.getCustomRatios).toHaveBeenCalledWith('RELIANCE');
      expect(screen.getByTestId('custom-ratios-section')).toBeDefined();
    });

    expect(screen.getByTestId('scorecard-piotroski').textContent).toContain('8/9');
    expect(screen.getByTestId('scorecard-graham-number').textContent).toContain('₹3,420.50');
    expect(screen.getByTestId('scorecard-graham-upside').textContent).toContain('+17.95%');
    expect(screen.getByTestId('scorecard-ev-ebitda').textContent).toContain('11.80x');
    expect(screen.getByTestId('scorecard-interest-coverage').textContent).toContain('9.25x');
    expect(screen.getByTestId('scorecard-cfo-pat').textContent).toContain('1.32');
  });

  it('renders honest N/A when getCustomRatios returns null/absent metrics', async () => {
    mocks.getCustomRatios.mockResolvedValueOnce({
      ticker: 'RELIANCE.NS',
      piotroski_score: null,
      graham_number: null,
      graham_upside_pct: null,
      enterprise_value_cr: null,
      ev_to_ebitda: null,
      interest_coverage: null,
      cfo_to_pat_ratio: null,
      current_price: null,
      ratios_history: { periods: [], rows: {} },
    });

    render(<EquityResearchPage />);
    await waitFor(() => expect(screen.getByText('Reliance Industries Limited')).toBeDefined());

    fireEvent.click(screen.getByTestId('valuation-tab'));

    await waitFor(() => expect(mocks.getCustomRatios).toHaveBeenCalledTimes(1));

    expect(screen.getByTestId('scorecard-piotroski').textContent).toContain('N/A');
    expect(screen.getByTestId('scorecard-piotroski').textContent).not.toContain('0/9');
    expect(screen.getByTestId('scorecard-graham-number').textContent).toContain('N/A');
    expect(screen.getByTestId('scorecard-graham-upside').textContent).toContain('N/A');
    expect(screen.getByTestId('scorecard-ev-ebitda').textContent).toContain('N/A');
    expect(screen.getByTestId('scorecard-interest-coverage').textContent).toContain('N/A');
    expect(screen.getByTestId('scorecard-cfo-pat').textContent).toContain('N/A');
  });

  it('wires Technicals & Verified Snapshot tab to getIndicators, getVerifiedSnapshot, and getStockData', async () => {
    render(<EquityResearchPage />);
    await waitFor(() => expect(screen.getByText('Reliance Industries Limited')).toBeDefined());

    fireEvent.click(screen.getByTestId('technicals-tab'));

    await waitFor(() => {
      expect(mocks.getIndicators).toHaveBeenCalledWith('RELIANCE', { lookback_days: 90 });
      expect(mocks.getVerifiedSnapshot).toHaveBeenCalledWith('RELIANCE', { look_back_days: 30 });
      expect(mocks.getStockData).toHaveBeenCalledWith('RELIANCE');
    });

    expect(screen.getByTestId('verified-snapshot-card').textContent).toContain('Verified Ground-Truth Snapshot');
    expect(screen.getByTestId('verified-snapshot-card').textContent).toContain('2026-12-04');
    expect(screen.getByTestId('ohlcv-price-chart').textContent).toContain('duckdb_lake');
    expect(screen.getByTestId('indicators-section').textContent).toContain('rsi_14');
    expect(screen.getByTestId('indicators-section').textContent).toContain('61.20');
  });

  it('wires Insider Activity inside Shareholding tab and handles empty state gracefully', async () => {
    render(<EquityResearchPage />);
    await waitFor(() => expect(screen.getByText('Reliance Industries Limited')).toBeDefined());

    fireEvent.click(screen.getByTestId('shareholding-tab'));

    await waitFor(() => {
      expect(mocks.getInsiderTransactions).toHaveBeenCalledWith('RELIANCE');
      expect(screen.getByTestId('insider-activity-section').textContent).toContain('Srichakra Commercials LLP');
    });

    // Empty state verification on refresh
    mocks.getInsiderTransactions.mockResolvedValueOnce({
      ticker: 'RELIANCE',
      count: 0,
      transactions: [],
    });
    const refreshBtn = screen.getByTestId('insider-activity-section').querySelector('button');
    expect(refreshBtn).not.toBeNull();
    fireEvent.click(refreshBtn!);

    await waitFor(() => {
      expect(screen.getByTestId('insider-activity-section').textContent).toContain(
        'No insider transactions reported for RELIANCE.'
      );
    });
  });

  it('wires AI Dossier button to getAiDossier(ticker, markdown) and displays Markdown in Radix Dialog', async () => {
    render(<EquityResearchPage />);
    await waitFor(() => expect(screen.getByText('Reliance Industries Limited')).toBeDefined());

    fireEvent.click(screen.getByTestId('ai-dossier-btn'));

    await waitFor(() => {
      expect(mocks.getAiDossier).toHaveBeenCalledWith('RELIANCE', 'markdown');
      expect(screen.getByRole('dialog')).toBeDefined();
    });

    expect(screen.getByRole('dialog').textContent).toContain('AI Research Dossier: RELIANCE');
    expect(screen.getByRole('dialog').textContent).toContain('# RELIANCE Institutional Dossier');
  });
});
