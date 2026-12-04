import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import AlertsTerminalPage from '@/app/dashboard/alerts/page';
import type {
  FilingsResponse,
  BulkBlockDealsResponse,
  AlertRulesListResponse,
  AlertRule,
  AlertEvaluationResponse,
  LakeStatusResponse,
  LakeRefreshResponse,
} from '@/lib/api';

const navState = { search: '' };

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(navState.search),
}));

const getFilingsMock = vi.fn<(...args: unknown[]) => Promise<FilingsResponse>>();
const getBulkBlockDealsMock = vi.fn<(...args: unknown[]) => Promise<BulkBlockDealsResponse>>();
const listRulesMock = vi.fn<(...args: unknown[]) => Promise<AlertRulesListResponse>>();
const createRuleMock = vi.fn<(...args: unknown[]) => Promise<AlertRule>>();
const toggleRuleMock = vi.fn<(...args: unknown[]) => Promise<AlertRule>>();
const deleteRuleMock = vi.fn<
  (...args: unknown[]) => Promise<{ success?: boolean; deleted_id?: number | string }>
>();
const evaluateRulesMock = vi.fn<(...args: unknown[]) => Promise<AlertEvaluationResponse>>();
const getLakeStatusMock = vi.fn<(...args: unknown[]) => Promise<LakeStatusResponse>>();
const triggerLakeRefreshMock = vi.fn<(...args: unknown[]) => Promise<LakeRefreshResponse>>();

vi.mock('@/lib/api', () => ({
  filingsApi: {
    getFilings: (...args: unknown[]) => getFilingsMock(...args),
    getBulkBlockDeals: (...args: unknown[]) => getBulkBlockDealsMock(...args),
  },
  alertsApi: {
    listRules: (...args: unknown[]) => listRulesMock(...args),
    createRule: (...args: unknown[]) => createRuleMock(...args),
    toggleRule: (...args: unknown[]) => toggleRuleMock(...args),
    deleteRule: (...args: unknown[]) => deleteRuleMock(...args),
    evaluateRules: (...args: unknown[]) => evaluateRulesMock(...args),
  },
  lakeApi: {
    getStatus: (...args: unknown[]) => getLakeStatusMock(...args),
    triggerRefresh: (...args: unknown[]) => triggerLakeRefreshMock(...args),
  },
}));

const sampleFilings: FilingsResponse = {
  count: 2,
  filings: [
    {
      id: 'f-1',
      date: '2026-12-03',
      ticker: 'RELIANCE',
      category: 'BOARD MEETING',
      headline: 'Board approves Q3 FY27 unaudited financial results',
      source_url: 'https://www.nseindia.com/filings/reliance-q3.pdf',
    },
    {
      id: 'f-2',
      date: '2026-12-02',
      ticker: 'TCS',
      category: 'ACQUISITION',
      headline: 'Strategic cloud modernization partnership announced',
      source_url: 'javascript:alert(1)',
    },
  ],
};

const sampleDeals: BulkBlockDealsResponse = {
  count: 1,
  deals: [
    {
      id: 'd-1',
      date: '2026-12-03',
      symbol: 'RELIANCE',
      client: 'Vanguard Emerging Markets Fund',
      buy_sell: 'BUY',
      qty: 125000,
      price: 2945.5,
    },
  ],
};

const sampleRules: AlertRulesListResponse = {
  count: 2,
  rules: [
    {
      id: 1,
      ticker: 'RELIANCE',
      rule_type: 'price_above',
      threshold: 3000,
      label: 'Breakout watch',
      enabled: true,
    },
    {
      id: 2,
      ticker: 'TCS',
      rule_type: 'drawdown_pct',
      threshold: 12.5,
      label: 'Drawdown guard',
      enabled: false,
    },
  ],
};

const sampleLakeStatus: LakeStatusResponse = {
  lake_ready: true,
  last_run_at: '2026-12-03T10:15:00Z',
  last_status: 'ok',
  interval_minutes: 60,
};

describe('AlertsTerminalPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    navState.search = '';
    getFilingsMock.mockResolvedValue(sampleFilings);
    getBulkBlockDealsMock.mockResolvedValue(sampleDeals);
    listRulesMock.mockResolvedValue(sampleRules);
    createRuleMock.mockResolvedValue({
      id: 3,
      ticker: 'INFY',
      rule_type: 'price_below',
      threshold: 1750,
      label: 'Accumulation zone',
      enabled: true,
    });
    toggleRuleMock.mockResolvedValue({
      id: 1,
      ticker: 'RELIANCE',
      rule_type: 'price_above',
      threshold: 3000,
      label: 'Breakout watch',
      enabled: false,
    });
    deleteRuleMock.mockResolvedValue({ success: true, deleted_id: 1 });
    evaluateRulesMock.mockResolvedValue({
      evaluated_count: 2,
      triggered_count: 1,
      triggered: [
        {
          rule_id: 1,
          ticker: 'RELIANCE',
          rule_type: 'price_above',
          threshold: 3000,
          current_value: 3045.25,
          label: 'Breakout watch',
          message: 'RELIANCE crossed above ₹3,000.00',
        },
      ],
    });
    getLakeStatusMock.mockResolvedValue(sampleLakeStatus);
    triggerLakeRefreshMock.mockResolvedValue({
      status: 'started',
      message: 'Local lake refresh queued.',
    });
  });

  it('renders corporate filings feed, bulk/block deals table, and sanitizes unsafe filing URLs', async () => {
    render(<AlertsTerminalPage />);

    await waitFor(() => {
      expect(getFilingsMock).toHaveBeenCalledWith(undefined, 50);
      expect(getBulkBlockDealsMock).toHaveBeenCalledWith(undefined, 50);
      expect(listRulesMock).toHaveBeenCalled();
      expect(getLakeStatusMock).toHaveBeenCalled();
    });

    expect(
      await screen.findByText('Board approves Q3 FY27 unaudited financial results')
    ).toBeDefined();
    expect(
      screen.getByText('Strategic cloud modernization partnership announced')
    ).toBeDefined();

    // Only the safe https URL should render a Source link; javascript: URL is stripped
    const sourceLinks = screen.getAllByRole('link', { name: /Source/i });
    expect(sourceLinks).toHaveLength(1);
    expect(sourceLinks[0]).toHaveAttribute(
      'href',
      'https://www.nseindia.com/filings/reliance-q3.pdf'
    );

    // Bulk/block deals table content
    expect(screen.getByText('Vanguard Emerging Markets Fund')).toBeDefined();
    expect(screen.getByText('1,25,000')).toBeDefined();
    expect(screen.getByText('BUY')).toBeDefined();

    // KPI strip counts
    expect(screen.getByText('1 / 2')).toBeDefined();
    expect(screen.getByText('READY')).toBeDefined();
  });

  it('filters corporate filings and bulk deals by preset ticker, manual input, limit, and URL query param', async () => {
    render(<AlertsTerminalPage />);
    await screen.findByText('Board approves Q3 FY27 unaudited financial results');

    // Click preset ticker button
    fireEvent.click(screen.getByRole('button', { name: 'RELIANCE' }));
    await waitFor(() => {
      expect(getFilingsMock).toHaveBeenCalledWith('RELIANCE', 50);
      expect(getBulkBlockDealsMock).toHaveBeenCalledWith('RELIANCE', 50);
    });
    expect(screen.getByText('Filter: RELIANCE')).toBeDefined();

    // Submit custom ticker filter
    const tickerFilterInput = screen.getByLabelText('Filter filings and deals by ticker');
    fireEvent.change(tickerFilterInput, { target: { value: 'infy' } });
    fireEvent.click(screen.getByRole('button', { name: /Filter <GO>/i }));

    await waitFor(() => {
      expect(getFilingsMock).toHaveBeenCalledWith('INFY', 50);
      expect(getBulkBlockDealsMock).toHaveBeenCalledWith('INFY', 50);
    });

    // Change wire limit
    fireEvent.change(screen.getByLabelText('Limit'), { target: { value: '25' } });
    await waitFor(() => {
      expect(getFilingsMock).toHaveBeenCalledWith('INFY', 25);
      expect(getBulkBlockDealsMock).toHaveBeenCalledWith('INFY', 25);
    });

    // Clear ticker filter
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    await waitFor(() => {
      expect(getFilingsMock).toHaveBeenCalledWith(undefined, 25);
    });
  });

  it('initializes ticker filter from ?ticker= search param on mount', async () => {
    navState.search = 'ticker=tcs';
    render(<AlertsTerminalPage />);

    await waitFor(() => {
      expect(getFilingsMock).toHaveBeenCalledWith('TCS', 50);
      expect(getBulkBlockDealsMock).toHaveBeenCalledWith('TCS', 50);
    });
    expect(screen.getByText('Filter: TCS')).toBeDefined();
  });

  it('renders alert rules and supports creating, toggling, and deleting a rule', async () => {
    render(<AlertsTerminalPage />);
    await screen.findByText('1 / 2');

    // Switch to Local Alert Rules tab
    fireEvent.click(screen.getByRole('tab', { name: /Local Alert Rules/i }));

    expect(await screen.findByText('Breakout watch')).toBeDefined();
    expect(screen.getByText('Drawdown guard')).toBeDefined();
    expect(screen.getByText('12.50%')).toBeDefined();

    // Create a new rule
    fireEvent.change(screen.getByLabelText('Ticker'), { target: { value: 'infy' } });
    fireEvent.change(screen.getByLabelText('Rule Type'), {
      target: { value: 'price_below' },
    });
    fireEvent.change(screen.getByLabelText(/Threshold/i), { target: { value: '1750' } });
    fireEvent.change(screen.getByLabelText('Label (Optional)'), {
      target: { value: 'Accumulation zone' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Add Rule/i }));

    await waitFor(() => {
      expect(createRuleMock).toHaveBeenCalledWith({
        ticker: 'INFY',
        rule_type: 'price_below',
        threshold: 1750,
        label: 'Accumulation zone',
      });
    });
    expect(await screen.findByText('Accumulation zone')).toBeDefined();

    // Toggle RELIANCE rule from ENABLED to PAUSED
    const enabledButtons = screen.getAllByRole('button', { name: 'ENABLED' });
    // First row is newly created INFY, second row is RELIANCE
    fireEvent.click(enabledButtons[1]);

    await waitFor(() => {
      expect(toggleRuleMock).toHaveBeenCalledWith(1, false);
    });

    // Delete RELIANCE rule
    fireEvent.click(
      screen.getByRole('button', { name: 'Delete alert rule for RELIANCE' })
    );

    await waitFor(() => {
      expect(deleteRuleMock).toHaveBeenCalledWith(1);
    });
    expect(screen.queryByText('Breakout watch')).toBeNull();
  });

  it('evaluates alert rules and renders triggered alerts output', async () => {
    render(<AlertsTerminalPage />);
    await screen.findByText('1 / 2');

    fireEvent.click(screen.getByRole('tab', { name: /Local Alert Rules/i }));
    fireEvent.click(screen.getByRole('button', { name: /Evaluate Now/i }));

    await waitFor(() => {
      expect(evaluateRulesMock).toHaveBeenCalledTimes(1);
    });

    expect(await screen.findByText('TRIGGERED')).toBeDefined();
    expect(screen.getByText('RELIANCE crossed above ₹3,000.00')).toBeDefined();
    expect(screen.getByText(/Evaluated: 2 \| Triggered: 1/)).toBeDefined();
  });

  it('shows clean evaluation message when zero alerts are triggered and surfaces API errors', async () => {
    getFilingsMock.mockRejectedValueOnce(new Error('Filings service unreachable'));
    evaluateRulesMock.mockResolvedValueOnce({
      evaluated_count: 2,
      triggered_count: 0,
      triggered: [],
    });

    render(<AlertsTerminalPage />);

    expect(await screen.findByText('Filings service unreachable')).toBeDefined();

    fireEvent.click(screen.getByRole('tab', { name: /Local Alert Rules/i }));
    fireEvent.click(screen.getByRole('button', { name: /Evaluate Now/i }));

    expect(
      await screen.findByText('All enabled rules evaluated cleanly — 0 alerts triggered.')
    ).toBeDefined();
  });
});
