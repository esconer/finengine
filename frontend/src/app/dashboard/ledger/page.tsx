'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { portfolioApi } from '@/lib/api';
import { useAnalyticsStore, usePortfolioStore } from '@/lib/store';
import { formatCurrency, formatPercentage, toDateOnlyString } from '@/lib/utils';
import { exportToCsv } from '@/lib/exportUtils';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import type {
    PortfolioDisposal,
    PortfolioRealizedGainsResponse,
    PortfolioTaxLot,
    PortfolioTransaction,
    PortfolioXirrResponse,
} from '@/types';
import {
    Receipt,
    RefreshCw,
    AlertCircle,
    PlusCircle,
    Trash2,
    TrendingUp,
    IndianRupee,
    Clock,
    CheckCircle2,
    Briefcase,
    GitBranch,
    Upload,
    ArrowUpRight,
    Download,
    FileJson,
} from 'lucide-react';

const MISSING = '\u2014';

function formatQuantity(val: number | null | undefined): string {
    if (val === null || val === undefined || !Number.isFinite(val)) {
        return 'N/A';
    }
    return val.toLocaleString('en-IN', { maximumFractionDigits: 4 });
}

export default function PortfolioLedgerPage() {
    const [transactions, setTransactions] = useState<PortfolioTransaction[]>([]);
    const [taxLots, setTaxLots] = useState<PortfolioTaxLot[]>([]);
    const [realizedGains, setRealizedGains] = useState<PortfolioRealizedGainsResponse | null>(null);
    const [xirrData, setXirrData] = useState<PortfolioXirrResponse | null>(null);

    const [loading, setLoading] = useState<boolean>(true);
    const [error, setError] = useState<string | null>(null);
    const [actionMessage, setActionMessage] = useState<string | null>(null);
    const [submitting, setSubmitting] = useState<boolean>(false);
    const [deletingId, setDeletingId] = useState<number | null>(null);

    // Create Transaction Form State
    const [ticker, setTicker] = useState<string>('');
    const [txnType, setTxnType] = useState<string>('BUY');
    const [tradeDate, setTradeDate] = useState<string>(() => toDateOnlyString(new Date()));
    const [quantity, setQuantity] = useState<string>('');
    const [price, setPrice] = useState<string>('');
    const [fees, setFees] = useState<string>('0');
    const [taxes, setTaxes] = useState<string>('0');
    const [currency, setCurrency] = useState<string>('INR');
    const [notes, setNotes] = useState<string>('');

    const isMountedRef = useRef<boolean>(true);
    useEffect(() => {
        isMountedRef.current = true;
        return () => {
            isMountedRef.current = false;
        };
    }, []);

    const loadLedger = useCallback(async () => {
        if (!isMountedRef.current) return;
        setLoading(true);
        setError(null);
        try {
            const [txRes, lotsRes, gainsRes, xirrRes] = await Promise.all([
                portfolioApi.getTransactions(),
                portfolioApi.getTaxLots(),
                portfolioApi.getRealizedGains(),
                portfolioApi.getXirr(),
            ]);
            if (!isMountedRef.current) return;
            setTransactions(txRes.transactions ?? []);
            setTaxLots(lotsRes.tax_lots ?? lotsRes.lots ?? []);
            setRealizedGains(gainsRes);
            setXirrData(xirrRes);
        } catch (err) {
            if (!isMountedRef.current) return;
            setError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Failed to load portfolio ledger data.'
            );
        } finally {
            if (isMountedRef.current) {
                setLoading(false);
            }
        }
    }, []);

    useEffect(() => {
        void loadLedger();
    }, [loadLedger]);

    const handleCreateTransaction = async (e: React.FormEvent) => {
        e.preventDefault();
        setError(null);
        setActionMessage(null);

        const cleanTicker = ticker.trim().toUpperCase();
        const qtyNum = Number(quantity);
        const priceNum = Number(price);
        const feesNum = fees.trim() === '' ? 0 : Number(fees);
        const taxesNum = taxes.trim() === '' ? 0 : Number(taxes);

        if (!cleanTicker || !Number.isFinite(qtyNum) || qtyNum <= 0 || !Number.isFinite(priceNum) || priceNum < 0) {
            setError('Please enter a valid ticker, positive quantity, and non-negative price.');
            return;
        }

        setSubmitting(true);
        try {
            await portfolioApi.createTransaction({
                ticker: cleanTicker,
                txn_type: txnType,
                trade_date: tradeDate,
                quantity: qtyNum,
                price: priceNum,
                fees: Number.isFinite(feesNum) && feesNum >= 0 ? feesNum : 0,
                taxes: Number.isFinite(taxesNum) && taxesNum >= 0 ? taxesNum : 0,
                currency,
                notes: notes.trim() ? notes.trim() : null,
            });
            setTicker('');
            setQuantity('');
            setPrice('');
            setFees('0');
            setTaxes('0');
            setNotes('');
            setActionMessage(`Recorded ${txnType} transaction for ${cleanTicker}.`);
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            await loadLedger();
            try {
                await usePortfolioStore?.getState?.()?.fetchPortfolio?.();
            } catch {
                // Non-blocking portfolio refresh
            }
        } catch (err) {
            setError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Failed to create transaction.'
            );
        } finally {
            setSubmitting(false);
        }
    };

    const handleDeleteTransaction = useCallback(async (id: number, sym: string) => {
        setDeletingId(id);
        setError(null);
        setActionMessage(null);
        try {
            await portfolioApi.deleteTransaction(id);
            setActionMessage(`Deleted transaction #${id} (${sym}).`);
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            await loadLedger();
            try {
                await usePortfolioStore?.getState?.()?.fetchPortfolio?.();
            } catch {
                // Non-blocking portfolio refresh
            }
        } catch (err) {
            setError(
                err instanceof Error && err.message
                    ? err.message
                    : `Failed to delete transaction #${id}.`
            );
        } finally {
            setDeletingId(null);
        }
    }, [loadLedger]);

    const transactionColumns = useMemo<DataTableColumn<PortfolioTransaction>[]>(() => [
        {
            accessorKey: 'trade_date',
            header: 'Trade Date',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.trade_date}</span>;
            },
        },
        {
            accessorKey: 'ticker',
            header: 'Ticker',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-semibold text-xs">{data.ticker}</span>;
            },
        },
        {
            accessorKey: 'txn_type',
            header: 'Type',
            cell: ({ row }) => {
                const data = row.original;
                const upper = (data.txn_type ?? '').toUpperCase();
                const badgeClass =
                    upper === 'BUY'
                        ? 'bg-emerald-100 dark:bg-emerald-900/30 text-emerald-700 dark:text-emerald-300'
                        : upper === 'SELL'
                        ? 'bg-rose-100 dark:bg-rose-900/30 text-rose-700 dark:text-rose-300'
                        : 'bg-blue-100 dark:bg-blue-900/30 text-blue-700 dark:text-blue-300';
                return (
                    <span className={`inline-flex px-2 py-0.5 rounded text-xs font-semibold ${badgeClass}`}>
                        {data.txn_type}
                    </span>
                );
            },
        },
        {
            accessorKey: 'quantity',
            header: 'Qty',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatQuantity(data.quantity)}</span>;
            },
        },
        {
            accessorKey: 'price',
            header: 'Price',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.price, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'fees',
            header: 'Fees',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.fees, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'taxes',
            header: 'Taxes',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.taxes, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'notes',
            header: 'Notes',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="text-xs text-gray-500 dark:text-gray-400">{data.notes ?? MISSING}</span>;
            },
        },
        {
            id: 'actions',
            header: 'Actions',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <button
                        type="button"
                        onClick={() => handleDeleteTransaction(data.id, data.ticker)}
                        disabled={deletingId === data.id}
                        aria-label={`Delete transaction ${data.id} for ${data.ticker}`}
                        className="inline-flex items-center gap-1 px-2 py-1 text-xs font-medium text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-900/30 rounded disabled:opacity-50"
                    >
                        <Trash2 className="w-3.5 h-3.5" />
                        <span>Delete</span>
                    </button>
                );
            },
        },
    ], [deletingId, handleDeleteTransaction]);

    const taxLotColumns = useMemo<DataTableColumn<PortfolioTaxLot>[]>(() => [
        {
            accessorKey: 'ticker',
            header: 'Ticker',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-semibold text-xs">{data.ticker}</span>;
            },
        },
        {
            accessorKey: 'acquired_date',
            header: 'Acquired',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.acquired_date ?? MISSING}</span>;
            },
        },
        {
            accessorKey: 'original_quantity',
            header: 'Orig Qty',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatQuantity(data.original_quantity)}</span>;
            },
        },
        {
            accessorKey: 'remaining_quantity',
            header: 'Rem Qty',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs font-semibold">{formatQuantity(data.remaining_quantity)}</span>;
            },
        },
        {
            accessorKey: 'unit_cost',
            header: 'Unit Cost',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.unit_cost, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'unit_cost_net',
            header: 'Net Unit Cost',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.unit_cost_net, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'holding_days',
            header: 'Holding Days',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <span className="font-mono text-xs">
                        {typeof data.holding_days === 'number' && Number.isFinite(data.holding_days)
                            ? data.holding_days.toLocaleString('en-IN')
                            : 'N/A'}
                    </span>
                );
            },
        },
        {
            accessorKey: 'term_class',
            header: 'Term',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="text-xs font-semibold uppercase">{data.term_class ?? MISSING}</span>;
            },
        },
        {
            accessorKey: 'status',
            header: 'Status',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="text-xs capitalize">{data.status}</span>;
            },
        },
    ], []);

    const disposalColumns = useMemo<DataTableColumn<PortfolioDisposal>[]>(() => [
        {
            accessorKey: 'disposal_date',
            header: 'Disposal Date',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.disposal_date}</span>;
            },
        },
        {
            accessorKey: 'ticker',
            header: 'Ticker',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-semibold text-xs">{data.ticker}</span>;
            },
        },
        {
            accessorKey: 'quantity_disposed',
            header: 'Qty Disposed',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatQuantity(data.quantity_disposed)}</span>;
            },
        },
        {
            accessorKey: 'cost_basis_unit',
            header: 'Cost Basis / Unit',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.cost_basis_unit, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'proceeds_unit',
            header: 'Proceeds / Unit',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.proceeds_unit, data.currency || 'INR')}</span>;
            },
        },
        {
            accessorKey: 'realized_pnl_net',
            header: 'Realized P&L (Net)',
            cell: ({ row }) => {
                const data = row.original;
                const val = data.realized_pnl_net;
                const colorClass =
                    typeof val === 'number' && Number.isFinite(val)
                        ? val >= 0
                            ? 'text-emerald-600 dark:text-emerald-400'
                            : 'text-rose-600 dark:text-rose-400'
                        : 'text-gray-500 dark:text-gray-400';
                return (
                    <span className={`font-mono text-xs font-semibold ${colorClass}`}>
                        {formatCurrency(val, data.currency || 'INR')}
                    </span>
                );
            },
        },
        {
            accessorKey: 'holding_period_days',
            header: 'Holding Days',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <span className="font-mono text-xs">
                        {typeof data.holding_period_days === 'number' && Number.isFinite(data.holding_period_days)
                            ? data.holding_period_days.toLocaleString('en-IN')
                            : 'N/A'}
                    </span>
                );
            },
        },
        {
            accessorKey: 'term_class',
            header: 'Term',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="text-xs font-semibold uppercase">{data.term_class}</span>;
            },
        },
    ], []);

    const handleExportLedgerCsv = () => {
        if (transactions.length === 0) return;
        const rows = transactions.map((t) => ({
            id: t.id,
            trade_date: t.trade_date,
            ticker: t.ticker,
            txn_type: t.txn_type,
            quantity: Number.isFinite(t.quantity) ? t.quantity : null,
            price: Number.isFinite(t.price) ? t.price : null,
            fees: Number.isFinite(t.fees) ? t.fees : null,
            taxes: Number.isFinite(t.taxes) ? t.taxes : null,
            currency: t.currency || 'INR',
            notes: t.notes ?? '',
        }));
        exportToCsv('portfolio_ledger_transactions', rows, [
            { key: 'id', label: 'ID' },
            { key: 'trade_date', label: 'Trade Date' },
            { key: 'ticker', label: 'Ticker' },
            { key: 'txn_type', label: 'Type' },
            { key: 'quantity', label: 'Quantity' },
            { key: 'price', label: 'Price' },
            { key: 'fees', label: 'Fees' },
            { key: 'taxes', label: 'Taxes' },
            { key: 'currency', label: 'Currency' },
            { key: 'notes', label: 'Notes' },
        ]);
    };

    const handleExportLedgerJson = () => {
        if (transactions.length === 0 && taxLots.length === 0 && !(realizedGains?.disposals?.length)) return;
        const payload = {
            exported_at: new Date().toISOString(),
            xirr: xirrData,
            realized_gains: realizedGains,
            transactions,
            tax_lots: taxLots,
        };
        const blob = new Blob([JSON.stringify(payload, null, 2)], {
            type: 'application/json;charset=utf-8;',
        });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = 'portfolio_ledger_full.json';
        a.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    };

    const xirrDisplay =
        xirrData && xirrData.xirr !== null && Number.isFinite(xirrData.xirr)
            ? formatPercentage(xirrData.xirr)
            : 'N/A';

    const realizedTotalNet = realizedGains
        ? (realizedGains.summary?.total_realized_pnl_net ?? realizedGains.total_realized_pnl_net ?? null)
        : null;
    const realizedStcgNet = realizedGains
        ? (realizedGains.summary?.stcg_net ?? realizedGains.stcg_total ?? null)
        : null;
    const realizedLtcgNet = realizedGains
        ? (realizedGains.summary?.ltcg_net ?? realizedGains.ltcg_total ?? null)
        : null;
    const xirrCashFlowCount = xirrData
        ? (xirrData.cash_flow_count ?? xirrData.distinct_dates ?? null)
        : null;

    return (
        <div className="space-y-6 pb-12">
            {/* Header */}
            <div className="flex flex-wrap items-center justify-between gap-4">
                <div>
                    <h1 className="text-2xl font-bold text-gray-900 dark:text-white flex items-center gap-2">
                        <Receipt className="w-6 h-6 text-emerald-500" />
                        <span>Portfolio Ledger &amp; Tax Lots</span>
                    </h1>
                    <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
                        Record trades, audit FIFO tax lots, track STCG/LTCG realized gains, and monitor portfolio XIRR.
                    </p>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                    <button
                        type="button"
                        onClick={handleExportLedgerCsv}
                        disabled={transactions.length === 0}
                        className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium rounded-lg bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 border border-gray-300 dark:border-gray-700 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-50 transition-colors"
                        title="Export ledger transactions to CSV"
                    >
                        <Download className="w-3.5 h-3.5" />
                        <span>CSV</span>
                    </button>
                    <button
                        type="button"
                        onClick={handleExportLedgerJson}
                        disabled={transactions.length === 0 && taxLots.length === 0 && !(realizedGains?.disposals?.length)}
                        className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium rounded-lg bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 border border-gray-300 dark:border-gray-700 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-50 transition-colors"
                        title="Export ledger, tax lots, and realized gains to JSON"
                    >
                        <FileJson className="w-3.5 h-3.5" />
                        <span>JSON</span>
                    </button>
                    <button
                        type="button"
                        onClick={loadLedger}
                        disabled={loading}
                        className="inline-flex items-center gap-2 px-3 py-2 text-sm font-medium rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
                    >
                        <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
                        <span>Refresh</span>
                    </button>
                </div>
            </div>

            {/* Institutional Portfolio Workflow Toolbar */}
            <div
                data-testid="ledger-portfolio-toolbar"
                className="flex flex-wrap items-center justify-between gap-3 p-3.5 rounded-xl bg-slate-900/90 border border-slate-800 shadow-sm"
            >
                <div className="flex flex-wrap items-center gap-2">
                    <Link
                        href="/dashboard/portfolio?action=tax"
                        data-testid="ledger-link-tax-report"
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-emerald-600/20 hover:bg-emerald-600/30 text-emerald-300 border border-emerald-500/40 transition-colors"
                    >
                        <Receipt className="w-3.5 h-3.5" />
                        <span>Indian Tax Report (STCG/LTCG)</span>
                        <ArrowUpRight className="w-3 h-3 opacity-80" />
                    </Link>

                    <Link
                        href="/dashboard/portfolio?action=corp-action"
                        data-testid="ledger-link-corp-action"
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-amber-600/20 hover:bg-amber-600/30 text-amber-300 border border-amber-500/40 transition-colors"
                    >
                        <GitBranch className="w-3.5 h-3.5" />
                        <span>Corporate Actions (Split/Bonus/Demerger)</span>
                        <ArrowUpRight className="w-3 h-3 opacity-80" />
                    </Link>

                    <Link
                        href="/dashboard/portfolio?action=import"
                        data-testid="ledger-link-csv-import"
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-indigo-600/20 hover:bg-indigo-600/30 text-indigo-300 border border-indigo-500/40 transition-colors"
                    >
                        <Upload className="w-3.5 h-3.5" />
                        <span>Import Zerodha/Groww/Generic CSV</span>
                        <ArrowUpRight className="w-3 h-3 opacity-80" />
                    </Link>
                </div>

                <Link
                    href="/dashboard/portfolio"
                    data-testid="ledger-link-portfolio"
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 transition-colors"
                >
                    <Briefcase className="w-3.5 h-3.5 text-blue-400" />
                    <span>Portfolio Holdings</span>
                    <ArrowUpRight className="w-3 h-3 opacity-80" />
                </Link>
            </div>

            {error && (
                <div
                    data-testid="ledger-error"
                    className="p-4 rounded-xl bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-300 flex flex-wrap items-center justify-between gap-3 text-sm"
                >
                    <div className="flex items-center gap-2">
                        <AlertCircle className="w-5 h-5 shrink-0" />
                        <span>{error}</span>
                    </div>
                    <button
                        type="button"
                        onClick={loadLedger}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors"
                    >
                        <RefreshCw className="w-3.5 h-3.5" />
                        Retry
                    </button>
                </div>
            )}

            {actionMessage && (
                <div
                    data-testid="ledger-action-message"
                    className="p-3 rounded-xl bg-emerald-50 dark:bg-emerald-900/20 border border-emerald-200 dark:border-emerald-800 text-emerald-800 dark:text-emerald-300 flex items-center gap-2 text-sm"
                >
                    <CheckCircle2 className="w-4 h-4 shrink-0" />
                    <span>{actionMessage}</span>
                </div>
            )}

            {/* Summary KPI Cards — zero mock deltas */}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
                <MetricCard
                    title="Portfolio XIRR"
                    value={xirrDisplay}
                    icon={TrendingUp}
                    loading={loading}
                />
                <MetricCard
                    title="Total Realized P&L (Net)"
                    value={formatCurrency(realizedTotalNet, 'INR')}
                    icon={IndianRupee}
                    loading={loading}
                />
                <MetricCard
                    title="STCG Total"
                    value={formatCurrency(realizedStcgNet, 'INR')}
                    icon={Clock}
                    loading={loading}
                />
                <MetricCard
                    title="LTCG Total"
                    value={formatCurrency(realizedLtcgNet, 'INR')}
                    icon={Receipt}
                    loading={loading}
                />
            </div>

            {xirrData && (xirrData.reason || xirrData.xirr === null) && (
                <p
                    data-testid="xirr-status-note"
                    className="text-xs text-gray-500 dark:text-gray-400"
                >
                    XIRR status: <span className="font-mono">{xirrData.status}</span>
                    {' · '}Cash flows: {typeof xirrCashFlowCount === 'number' && Number.isFinite(xirrCashFlowCount)
                        ? xirrCashFlowCount.toLocaleString('en-IN')
                        : 'N/A'}
                    {xirrData.reason ? ` · ${xirrData.reason}` : ''}
                </p>
            )}

            {/* Add Transaction Form */}
            <form
                onSubmit={handleCreateTransaction}
                className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-4"
            >
                <h2 className="text-sm font-semibold text-gray-900 dark:text-white flex items-center gap-2">
                    <PlusCircle className="w-4 h-4 text-blue-500" />
                    <span>Record Transaction</span>
                </h2>

                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                    <div>
                        <label htmlFor="ledger-ticker" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Ticker
                        </label>
                        <input
                            id="ledger-ticker"
                            type="text"
                            required
                            value={ticker}
                            onChange={(e) => setTicker(e.target.value)}
                            placeholder="e.g. RELIANCE.NS"
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>

                    <div>
                        <label htmlFor="ledger-txn-type" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Transaction Type
                        </label>
                        <select
                            id="ledger-txn-type"
                            value={txnType}
                            onChange={(e) => setTxnType(e.target.value)}
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        >
                            <option value="BUY">BUY</option>
                            <option value="SELL">SELL</option>
                            <option value="DIVIDEND">DIVIDEND</option>
                        </select>
                    </div>

                    <div>
                        <label htmlFor="ledger-trade-date" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Trade Date
                        </label>
                        <input
                            id="ledger-trade-date"
                            type="date"
                            required
                            value={tradeDate}
                            onChange={(e) => setTradeDate(e.target.value)}
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>

                    <div>
                        <label htmlFor="ledger-currency" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Currency
                        </label>
                        <select
                            id="ledger-currency"
                            value={currency}
                            onChange={(e) => setCurrency(e.target.value)}
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        >
                            <option value="INR">INR</option>
                            <option value="USD">USD</option>
                        </select>
                    </div>

                    <div>
                        <label htmlFor="ledger-quantity" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Quantity
                        </label>
                        <input
                            id="ledger-quantity"
                            type="number"
                            step="any"
                            min="0"
                            required
                            value={quantity}
                            onChange={(e) => setQuantity(e.target.value)}
                            placeholder="10"
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>

                    <div>
                        <label htmlFor="ledger-price" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Price
                        </label>
                        <input
                            id="ledger-price"
                            type="number"
                            step="any"
                            min="0"
                            required
                            value={price}
                            onChange={(e) => setPrice(e.target.value)}
                            placeholder="2500"
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>

                    <div>
                        <label htmlFor="ledger-fees" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Fees
                        </label>
                        <input
                            id="ledger-fees"
                            type="number"
                            step="any"
                            min="0"
                            value={fees}
                            onChange={(e) => setFees(e.target.value)}
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>

                    <div>
                        <label htmlFor="ledger-taxes" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Taxes
                        </label>
                        <input
                            id="ledger-taxes"
                            type="number"
                            step="any"
                            min="0"
                            value={taxes}
                            onChange={(e) => setTaxes(e.target.value)}
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>
                </div>

                <div className="flex flex-col sm:flex-row items-end gap-3">
                    <div className="flex-1 w-full">
                        <label htmlFor="ledger-notes" className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            Notes
                        </label>
                        <input
                            id="ledger-notes"
                            type="text"
                            value={notes}
                            onChange={(e) => setNotes(e.target.value)}
                            placeholder="Optional broker ref or rationale"
                            className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        />
                    </div>

                    <button
                        type="submit"
                        disabled={submitting}
                        className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-lg bg-emerald-600 text-white hover:bg-emerald-700 disabled:opacity-50 transition-colors"
                    >
                        <PlusCircle className="w-4 h-4" />
                        <span>{submitting ? 'Saving...' : 'Add Transaction'}</span>
                    </button>
                </div>
            </form>

            {/* Transactions Table */}
            <DataTable<PortfolioTransaction>
                title="Transactions Blotter"
                data={transactions}
                columns={transactionColumns}
                loading={loading}
                searchable={true}
                searchablePlaceholder="Filter transactions..."
            />

            {/* Tax Lots Table */}
            <DataTable<PortfolioTaxLot>
                title="FIFO Tax Lots"
                data={taxLots}
                columns={taxLotColumns}
                loading={loading}
                searchable={true}
                searchablePlaceholder="Filter tax lots..."
            />

            {/* Realized Disposals Table */}
            <DataTable<PortfolioDisposal>
                title="Realized Disposals (STCG / LTCG)"
                data={realizedGains?.disposals ?? []}
                columns={disposalColumns}
                loading={loading}
                searchable={true}
                searchablePlaceholder="Filter disposals..."
            />
        </div>
    );
}
