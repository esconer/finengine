import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import React from 'react';
import PortfolioLedgerPage from '@/app/dashboard/ledger/page';

const getTransactionsMock = vi.fn();
const createTransactionMock = vi.fn();
const deleteTransactionMock = vi.fn();
const getTaxLotsMock = vi.fn();
const getRealizedGainsMock = vi.fn();
const getXirrMock = vi.fn();

vi.mock('@/lib/api', () => ({
  portfolioApi: {
    getTransactions: (...args: unknown[]) => getTransactionsMock(...args),
    createTransaction: (...args: unknown[]) => createTransactionMock(...args),
    deleteTransaction: (...args: unknown[]) => deleteTransactionMock(...args),
    getTaxLots: (...args: unknown[]) => getTaxLotsMock(...args),
    getRealizedGains: (...args: unknown[]) => getRealizedGainsMock(...args),
    getXirr: (...args: unknown[]) => getXirrMock(...args),
  },
}));

describe('PortfolioLedgerPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getTransactionsMock.mockResolvedValue({
      count: 1,
      transactions: [
        {
          id: 101,
          ticker: 'RELIANCE.NS',
          txn_type: 'BUY',
          trade_date: '2025-01-15',
          quantity: 100,
          price: 2500,
          fees: 25,
          taxes: 12.5,
          currency: 'INR',
          notes: 'Initial lot',
        },
      ],
    });
    getTaxLotsMock.mockResolvedValue({
      count: 1,
      lots: [
        {
          id: 1,
          ticker: 'RELIANCE.NS',
          acquired_date: '2025-01-15',
          original_quantity: 100,
          remaining_quantity: 60,
          unit_cost: 2500,
          unit_cost_net: 2500.38,
          currency: 'INR',
          status: 'open',
          holding_days: 687,
          term_class: 'LTCG',
        },
      ],
    });
    getRealizedGainsMock.mockResolvedValue({
      total_realized_pnl_net: 125000,
      stcg_total: 25000,
      ltcg_total: 100000,
      disposals: [
        {
          id: 10,
          ticker: 'TCS.NS',
          disposal_date: '2026-10-10',
          quantity_disposed: 50,
          cost_basis_unit: 3200,
          proceeds_unit: 3700,
          realized_pnl_net: 25000,
          holding_period_days: 180,
          term_class: 'STCG',
          currency: 'INR',
        },
      ],
    });
    getXirrMock.mockResolvedValue({
      xirr: 0.1642,
      status: 'computed',
      reason: null,
      cash_flow_count: 5,
    });
    createTransactionMock.mockResolvedValue({
      id: 102,
      ticker: 'INFY.NS',
      txn_type: 'BUY',
      trade_date: '2026-12-03',
      quantity: 20,
      price: 1850,
      fees: 10,
      taxes: 5,
      currency: 'INR',
      notes: null,
    });
    deleteTransactionMock.mockResolvedValue({ success: true, deleted_id: 101 });
  });

  it('loads transactions, FIFO tax lots, realized gains, and XIRR with en-IN INR formatting', async () => {
    render(<PortfolioLedgerPage />);

    await waitFor(() => {
      expect(getTransactionsMock).toHaveBeenCalled();
      expect(getTaxLotsMock).toHaveBeenCalled();
      expect(getRealizedGainsMock).toHaveBeenCalled();
      expect(getXirrMock).toHaveBeenCalled();
    });

    expect(await screen.findByText('16.42%')).toBeDefined();
    expect(screen.getByText('₹1,25,000.00')).toBeDefined();
    expect(screen.getByText('₹1,00,000.00')).toBeDefined();
    expect(screen.getAllByText('₹25,000.00').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('RELIANCE.NS').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('TCS.NS')).toBeDefined();
    expect(screen.getByText('Initial lot')).toBeDefined();
    expect(screen.queryByText('Active')).toBeNull();
  });

  it('renders N/A and status reason when XIRR is null (never 0.00%)', async () => {
    getXirrMock.mockResolvedValueOnce({
      xirr: null,
      status: 'insufficient_cash_flows',
      reason: 'Need at least two dated cash flows of opposite signs',
      cash_flow_count: 1,
    });

    render(<PortfolioLedgerPage />);

    expect(await screen.findByText('N/A')).toBeDefined();
    expect(screen.getByTestId('xirr-status-note')).toHaveTextContent(
      'Need at least two dated cash flows of opposite signs'
    );
    expect(screen.queryByText('0.00%')).toBeNull();
  });

  it('creates a new transaction and reloads ledger tables', async () => {
    render(<PortfolioLedgerPage />);
    await screen.findByText('16.42%');

    fireEvent.change(screen.getByLabelText('Ticker'), { target: { value: 'INFY.NS' } });
    fireEvent.change(screen.getByLabelText('Quantity'), { target: { value: '20' } });
    fireEvent.change(screen.getByLabelText('Price'), { target: { value: '1850' } });
    fireEvent.change(screen.getByLabelText('Fees'), { target: { value: '10' } });
    fireEvent.change(screen.getByLabelText('Taxes'), { target: { value: '5' } });

    fireEvent.click(screen.getByRole('button', { name: 'Add Transaction' }));

    await waitFor(() => {
      expect(createTransactionMock).toHaveBeenCalledWith(
        expect.objectContaining({
          ticker: 'INFY.NS',
          txn_type: 'BUY',
          quantity: 20,
          price: 1850,
          fees: 10,
          taxes: 5,
          currency: 'INR',
        })
      );
    });

    expect(await screen.findByTestId('ledger-action-message')).toHaveTextContent(
      'Recorded BUY transaction for INFY.NS.'
    );
    expect(getTransactionsMock).toHaveBeenCalledTimes(2);
  });

  it('deletes a transaction and reloads ledger tables', async () => {
    render(<PortfolioLedgerPage />);
    const deleteBtn = await screen.findByRole('button', {
      name: 'Delete transaction 101 for RELIANCE.NS',
    });

    fireEvent.click(deleteBtn);

    await waitFor(() => {
      expect(deleteTransactionMock).toHaveBeenCalledWith(101);
    });

    expect(await screen.findByTestId('ledger-action-message')).toHaveTextContent(
      'Deleted transaction #101 (RELIANCE.NS).'
    );
    expect(getTransactionsMock).toHaveBeenCalledTimes(2);
  });
});
