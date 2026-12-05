import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import React from 'react';
import {
  formatCurrency,
  formatPercentage,
  formatIndianRupees,
  formatLargeNumber,
} from '@/lib/utils';
import { formatRelativeTime } from '@/components/ui/LoadingState';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import apiClient, { portfolioApi, dataApi, ledgerApi, macroApi } from '@/lib/api';
import PortfolioLedgerPage from '@/app/dashboard/ledger/page';

describe('Numeric formatter edge cases (Infinity & negative scaling)', () => {
  it('returns N/A for Infinity and -Infinity across all numeric formatters', () => {
    expect(formatCurrency(Infinity, 'INR')).toBe('N/A');
    expect(formatCurrency(-Infinity, 'INR')).toBe('N/A');
    expect(formatPercentage(Infinity)).toBe('N/A');
    expect(formatPercentage(-Infinity)).toBe('N/A');
    expect(formatIndianRupees(Infinity)).toBe('N/A');
    expect(formatIndianRupees(-Infinity)).toBe('N/A');
    expect(formatLargeNumber(Infinity)).toBe('N/A');
    expect(formatLargeNumber(-Infinity)).toBe('N/A');
  });

  it('formats negative Indian Rupee Cr/L and large K/M/B values symmetrically', () => {
    expect(formatIndianRupees(-1.5e7)).toBe('-₹1.50 Cr');
    expect(formatIndianRupees(-2.5e5)).toBe('-₹2.50 L');
    expect(formatLargeNumber(-2.5e9)).toBe('-2.5B');
    expect(formatLargeNumber(-5e6)).toBe('-5.0M');
    expect(formatLargeNumber(-1.5e3)).toBe('-1.5K');
  });
});

describe('formatRelativeTime invalid date guard', () => {
  it('returns Never instead of Invalid Date for malformed timestamps', () => {
    expect(formatRelativeTime('not-a-valid-date')).toBe('Never');
    expect(formatRelativeTime(new Date('invalid'))).toBe('Never');
  });
});

describe('DataTable custom header with interactive child button', () => {
  it('never nests a <button> inside a <button> while preserving sortable aria-sort', () => {
    type Row = { ticker: string };
    const onHelp = vi.fn();
    const columns: DataTableColumn<Row>[] = [
      {
        accessorKey: 'ticker',
        header: () => (
          <div className="flex items-center">
            <span>Ticker</span>
            <button type="button" aria-label="Ticker help" onClick={onHelp}>
              ?
            </button>
          </div>
        ),
        cell: ({ row }) => row.original.ticker,
      },
    ];

    const { container } = render(
      <DataTable<Row> data={[{ ticker: 'TCS.NS' }, { ticker: 'INFY.NS' }]} columns={columns} />
    );

    // No button may be a descendant of another button
    expect(container.querySelectorAll('button button').length).toBe(0);

    const helpBtn = screen.getByRole('button', { name: 'Ticker help' });
    fireEvent.click(helpBtn);
    expect(onHelp).toHaveBeenCalledTimes(1);

    const sortBtn = screen.getByRole('button', { name: 'Sort by ticker' });
    expect(sortBtn.closest('th')?.getAttribute('aria-sort')).toBeNull();
    fireEvent.click(sortBtn);
    expect(sortBtn.closest('th')?.getAttribute('aria-sort')).toBe('ascending');
  });
});

describe('API client ticker path encoding for NSE ampersand symbols', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('encodes M&M.NS with encodeURIComponent across portfolio and data endpoints', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: {} } as any);
    const putSpy = vi.spyOn(apiClient, 'put').mockResolvedValue({ data: {} } as any);
    const delSpy = vi.spyOn(apiClient, 'delete').mockResolvedValue({ data: {} } as any);

    await portfolioApi.getPosition('M&M.NS');
    await portfolioApi.updatePosition('M&M.NS', { quantity: 10 });
    await portfolioApi.deletePosition('M&M.NS');
    await dataApi.getStockData('M&M.NS');
    await dataApi.getStockQuote('M&M.NS');

    expect(getSpy).toHaveBeenCalledWith('/portfolio/M%26M.NS');
    expect(putSpy).toHaveBeenCalledWith('/portfolio/M%26M.NS', { quantity: 10 });
    expect(delSpy).toHaveBeenCalledWith('/portfolio/M%26M.NS');
    expect(getSpy).toHaveBeenCalledWith('/data/M%26M.NS', { params: undefined });
    expect(getSpy).toHaveBeenCalledWith('/data/quote/M%26M.NS');
  });
});

describe('PortfolioLedgerPage canonical backend wire contracts', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('reads tax_lots, realized_gains.summary, optional holding_days/term_class, and optional xirr cash_flow_count without crashing', async () => {
    vi.spyOn(portfolioApi, 'getTransactions').mockResolvedValue({
      count: 1,
      transactions: [
        {
          id: 10,
          ticker: 'M&M.NS',
          txn_type: 'BUY',
          trade_date: '2025-01-15',
          quantity: 10,
          price: 3000,
          fees: 25,
          taxes: 15,
          currency: 'INR',
          notes: null,
        },
      ],
    });
    // Exact backend shape from ledger.py:121 (`tax_lots`, no `holding_days` or `term_class`)
    vi.spyOn(portfolioApi, 'getTaxLots').mockResolvedValue({
      count: 1,
      tax_lots: [
        {
          id: 101,
          ticker: 'M&M.NS',
          buy_transaction_id: 10,
          acquired_date: '2025-01-15',
          original_quantity: 10,
          remaining_quantity: 10,
          unit_cost: 3000,
          unit_cost_net: 3004,
          currency: 'INR',
          status: 'OPEN',
        },
      ],
    });
    // Exact backend shape from ledger_service.py (`summary` nested object)
    vi.spyOn(portfolioApi, 'getRealizedGains').mockResolvedValue({
      disposals: [],
      summary: {
        stcg_net: 12500,
        ltcg_net: 45000,
        total_realized_pnl_net: 57500,
      },
    });
    // Exact backend early-unavailable shape from ledger_service.py (no `cash_flow_count`)
    vi.spyOn(portfolioApi, 'getXirr').mockResolvedValue({
      xirr: null,
      status: 'unavailable',
      reason: 'Need at least 2 distinct dated cash flows',
      distinct_dates: 1,
    });

    render(<PortfolioLedgerPage />);

    await waitFor(() => {
      expect(screen.getByText('₹57,500.00')).toBeDefined();
      expect(screen.getByText('₹12,500.00')).toBeDefined();
      expect(screen.getByText('₹45,000.00')).toBeDefined();
    });

    // Tax lot from `tax_lots` key rendered without crashing on absent holding_days/term_class
    expect(screen.getAllByText('M&M.NS').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByTestId('xirr-status-note').textContent).toContain('Cash flows: 1');
  });
});

describe('Ledger & Macro API client wire contracts', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('routes ledgerApi tax-report and import-csv to /portfolio/portfolios/... with canonical param names', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { summary: {} } });
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: { imported_count: 1 } });

    await ledgerApi.getTaxReport('default', { fy: 'FY2024-25' });
    expect(getSpy).toHaveBeenCalledWith('/portfolio/portfolios/default/tax-report', {
      params: { financial_year: 'FY2024-25' },
    });

    await ledgerApi.importCsv('default', { csv_content: 'ticker,qty\nTCS.NS,1', broker: 'zerodha' });
    expect(postSpy).toHaveBeenCalledWith('/portfolio/portfolios/default/import-csv', {
      csv_content: 'ticker,qty\nTCS.NS,1',
      broker_format: 'zerodha',
    });
  });

  it('translates macroApi days/months into ISO start dates', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { count: 0, records: [] } });
    await macroApi.getFxRates({ days: 30 });
    expect(getSpy).toHaveBeenCalledWith('/macro/fx', {
      params: { start: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/) },
    });
  });
});
