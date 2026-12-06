'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import {
    portfolioApi,
    ledgerApi,
    importCasPdf,
    fetchItr2TaxReport,
    downloadItr2Schedule112aCsvUrl,
    fetchDividendTdsSummary,
    type TaxHarvestResponse,
    type CasImportResponse,
    type Itr2TaxReportResponse,
    type DividendTdsSummaryResponse,
} from '@/lib/api';
import {
    ResponsiveContainer,
    BarChart,
    Bar,
    XAxis,
    YAxis,
    Tooltip,
    CartesianGrid,
    Legend,
} from 'recharts';
import { useAnalyticsStore, usePortfolioStore } from '@/lib/store';
import { formatCurrency, formatPercentage, toDateOnlyString } from '@/lib/utils';
import { exportToCsv } from '@/lib/exportUtils';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricHelp } from '@/components/ui/MetricHelp';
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
    FileText,
    ShieldCheck,
    AlertTriangle,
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
    const [taxHarvest, setTaxHarvest] = useState<TaxHarvestResponse | null>(null);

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
    const recordFormRef = useRef<HTMLFormElement | null>(null);

    const handlePrefillTrade = useCallback(
        (sym: string, qty?: number | null, note?: string) => {
            setTicker(sym);
            setTxnType('SELL');
            if (typeof qty === 'number' && Number.isFinite(qty) && qty > 0) {
                setQuantity(String(qty));
            }
            if (note) {
                setNotes(note);
            }
            setActionMessage(`Prefilled SELL order for ${sym}. Review price and submit below.`);
            recordFormRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
        },
        [],
    );

    // Wave 7: Local CAS PDF Import state
    const [casFile, setCasFile] = useState<File | null>(null);
    const [casPassword, setCasPassword] = useState<string>('');
    const [casDryRun, setCasDryRun] = useState<boolean>(true);
    const [casImporting, setCasImporting] = useState<boolean>(false);
    const [casError, setCasError] = useState<string | null>(null);
    const [casResult, setCasResult] = useState<CasImportResponse | null>(null);

    // Wave 8: ITR-2 Schedule 112A Export & Sec 194 Dividend TDS state
    const [selectedFy, setSelectedFy] = useState<string>('2025-26');
    const [itr2Report, setItr2Report] = useState<Itr2TaxReportResponse | null>(null);
    const [dividendTds, setDividendTds] = useState<DividendTdsSummaryResponse | null>(null);
    const [taxPanelLoading, setTaxPanelLoading] = useState<boolean>(false);
    const [showItr2JsonPreview, setShowItr2JsonPreview] = useState<boolean>(false);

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
            try {
                const getTaxHarvest = ledgerApi?.getTaxHarvest;
                if (typeof getTaxHarvest === 'function') {
                    const harvestRes = await getTaxHarvest(1);
                    if (isMountedRef.current) {
                        setTaxHarvest(harvestRes ?? null);
                    }
                }
            } catch {
                if (isMountedRef.current) {
                    setTaxHarvest(null);
                }
            }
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

    const loadTaxAndTds = useCallback(async (fy: string) => {
        if (!isMountedRef.current) return;
        setTaxPanelLoading(true);
        try {
            let itr2Promise: Promise<Itr2TaxReportResponse | null> = Promise.resolve(null);
            let tdsPromise: Promise<DividendTdsSummaryResponse | null> = Promise.resolve(null);
            try {
                if (typeof fetchItr2TaxReport === 'function') {
                    itr2Promise = fetchItr2TaxReport(1, fy).catch(() => null);
                }
            } catch {
                // Partial module mock in legacy unit tests
            }
            try {
                if (typeof fetchDividendTdsSummary === 'function') {
                    tdsPromise = fetchDividendTdsSummary(1, fy).catch(() => null);
                }
            } catch {
                // Partial module mock in legacy unit tests
            }
            const [itr2Res, tdsRes] = await Promise.all([itr2Promise, tdsPromise]);
            if (!isMountedRef.current) return;
            setItr2Report(itr2Res ?? null);
            setDividendTds(tdsRes ?? null);
        } finally {
            if (isMountedRef.current) {
                setTaxPanelLoading(false);
            }
        }
    }, []);

    useEffect(() => {
        void loadLedger();
    }, [loadLedger]);

    useEffect(() => {
        void loadTaxAndTds(selectedFy);
    }, [loadTaxAndTds, selectedFy]);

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

    const handleCasImport = async (e: React.FormEvent) => {
        e.preventDefault();
        if (!casFile) {
            setCasError('Please choose a CAMS/KFintech/NSDL/CDSL CAS .pdf file first.');
            return;
        }
        setCasImporting(true);
        setCasError(null);
        try {
            const res = await importCasPdf(1, casFile, {
                password: casPassword || undefined,
                dryRun: casDryRun,
            });
            setCasResult(res);
            if (!res.dry_run) {
                setActionMessage(
                    `Imported ${res.transactions_imported} CAS transactions (${res.duplicates_skipped} duplicates skipped).`
                );
                try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
                await loadLedger();
                try {
                    await usePortfolioStore?.getState?.()?.fetchPortfolio?.();
                } catch {
                    // Non-blocking portfolio refresh
                }
            }
        } catch (err) {
            setCasResult(null);
            setCasError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Failed to parse or import CAS PDF.'
            );
        } finally {
            setCasImporting(false);
        }
    };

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
    const advanceTaxChartData = useMemo(() => {
        if (!itr2Report?.advance_tax_buckets) return [];
        const b = itr2Report.advance_tax_buckets;
        return [
            { bucket: 'Upto Jun 15', stcg_inr: b.upto_jun15.stcg_inr, ltcg_inr: b.upto_jun15.ltcg_inr },
            { bucket: 'Jun 16-Sep 15', stcg_inr: b.jun16_to_sep15.stcg_inr, ltcg_inr: b.jun16_to_sep15.ltcg_inr },
            { bucket: 'Sep 16-Dec 15', stcg_inr: b.sep16_to_dec15.stcg_inr, ltcg_inr: b.sep16_to_dec15.ltcg_inr },
            { bucket: 'Dec 16-Mar 15', stcg_inr: b.dec16_to_mar15.stcg_inr, ltcg_inr: b.dec16_to_mar15.ltcg_inr },
            { bucket: 'Mar 16-Mar 31', stcg_inr: b.mar16_to_mar31.stcg_inr, ltcg_inr: b.mar16_to_mar31.ltcg_inr },
        ];
    }, [itr2Report]);

    let itr2CsvDownloadUrl = '#';
    try {
        if (typeof downloadItr2Schedule112aCsvUrl === 'function') {
            itr2CsvDownloadUrl = downloadItr2Schedule112aCsvUrl(1, selectedFy);
        }
    } catch {
        // Partial module mock in legacy unit tests
    }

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
                className="flex flex-wrap items-center justify-between gap-3 p-3.5 rounded-xl bg-white dark:bg-slate-900/90 border border-slate-200 dark:border-slate-800 shadow-sm"
            >
                <div className="flex flex-wrap items-center gap-2">
                    <Link
                        href="/dashboard/portfolio?action=tax"
                        data-testid="ledger-link-tax-report"
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-emerald-50 hover:bg-emerald-100 dark:bg-emerald-600/20 dark:hover:bg-emerald-600/30 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-500/40 transition-colors"
                    >
                        <Receipt className="w-3.5 h-3.5" />
                        <span>Indian Tax Report (STCG/LTCG)</span>
                        <ArrowUpRight className="w-3 h-3 opacity-80" />
                    </Link>

                    <Link
                        href="/dashboard/portfolio?action=corp-action"
                        data-testid="ledger-link-corp-action"
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-amber-50 hover:bg-amber-100 dark:bg-amber-600/20 dark:hover:bg-amber-600/30 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-500/40 transition-colors"
                    >
                        <GitBranch className="w-3.5 h-3.5" />
                        <span>Corporate Actions (Split/Bonus/Demerger)</span>
                        <ArrowUpRight className="w-3 h-3 opacity-80" />
                    </Link>

                    <Link
                        href="/dashboard/portfolio?action=import"
                        data-testid="ledger-link-csv-import"
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-indigo-50 hover:bg-indigo-100 dark:bg-indigo-600/20 dark:hover:bg-indigo-600/30 text-indigo-700 dark:text-indigo-300 border border-indigo-200 dark:border-indigo-500/40 transition-colors"
                    >
                        <Upload className="w-3.5 h-3.5" />
                        <span>Import Zerodha/Groww/Generic CSV</span>
                        <ArrowUpRight className="w-3 h-3 opacity-80" />
                    </Link>
                </div>

                <Link
                    href="/dashboard/portfolio"
                    data-testid="ledger-link-portfolio"
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 transition-colors"
                >
                    <Briefcase className="w-3.5 h-3.5 text-blue-600 dark:text-blue-400" />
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

            {/* Tax Harvest & LTCG Cliff Planner (Wave 5B) */}
            {taxHarvest && (
                <section
                    data-testid="tax-harvest-planner"
                    className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-4"
                >
                    <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="flex items-center gap-2">
                            <IndianRupee className="w-5 h-5 text-emerald-600 dark:text-emerald-400" />
                            <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                                Tax Harvest &amp; LTCG Cliff Planner
                            </h2>
                            <MetricHelp metric="ltcg_harvest" />
                        </div>
                        {taxHarvest.financial_year && (
                            <span className="text-xs font-mono text-gray-500 dark:text-gray-400">
                                FY {taxHarvest.financial_year}
                            </span>
                        )}
                    </div>

                    {/* Top Exemption & Savings Summary */}
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div className="rounded-lg border border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/60 dark:bg-emerald-950/20 p-3.5">
                            <div className="text-xs text-emerald-800 dark:text-emerald-300 font-medium">
                                Remaining ₹1.25L LTCG Exemption
                            </div>
                            <div className="mt-1 text-xl font-bold font-mono text-emerald-900 dark:text-emerald-200 tabular-nums">
                                {formatCurrency(taxHarvest.ltcg_exemption_remaining_inr, 'INR')}
                            </div>
                            <div className="mt-0.5 text-[11px] text-emerald-700/80 dark:text-emerald-400/80">
                                Annual limit: {formatCurrency(taxHarvest.ltcg_exemption_limit_inr, 'INR')}
                            </div>
                        </div>

                        <div className="rounded-lg border border-blue-200 dark:border-blue-800/60 bg-blue-50/60 dark:bg-blue-950/20 p-3.5">
                            <div className="text-xs text-blue-800 dark:text-blue-300 font-medium">
                                Potential Tax Saved
                            </div>
                            <div className="mt-1 text-xl font-bold font-mono text-blue-900 dark:text-blue-200 tabular-nums">
                                {formatCurrency(taxHarvest.total_potential_tax_saved_inr, 'INR')}
                            </div>
                            <div className="mt-0.5 text-[11px] text-blue-700/80 dark:text-blue-400/80">
                                Net of Indian statutory delivery charges
                            </div>
                        </div>
                    </div>

                    {/* Three Planner Columns */}
                    <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
                        {/* LTCG Cliff Alerts */}
                        <div className="rounded-lg border border-amber-200 dark:border-amber-800/60 bg-amber-50/40 dark:bg-amber-950/10 p-3.5 space-y-2">
                            <h3 className="text-xs font-semibold uppercase tracking-wide text-amber-800 dark:text-amber-300 flex items-center gap-1.5">
                                <Clock className="w-3.5 h-3.5" />
                                <span>LTCG Cliff Alerts (Near 365d)</span>
                            </h3>
                            {taxHarvest.ltcg_cliff_alerts.length === 0 ? (
                                <p className="text-xs text-gray-500 dark:text-gray-400">
                                    No open lots approaching the 365-day LTCG cliff.
                                </p>
                            ) : (
                                <ul className="space-y-2">
                                    {taxHarvest.ltcg_cliff_alerts.map((alert, idx) => (
                                        <li
                                            key={`${alert.ticker}-${alert.lot_id ?? idx}`}
                                            className="rounded-md bg-white dark:bg-gray-900/70 border border-amber-200/70 dark:border-amber-800/40 p-2.5 text-xs space-y-1"
                                        >
                                            <div className="flex items-center justify-between gap-2">
                                                <span className="font-semibold text-gray-900 dark:text-white">
                                                    {alert.ticker}
                                                </span>
                                                <span className="px-1.5 py-0.5 rounded bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200 font-mono text-[11px] font-semibold">
                                                    {alert.days_to_ltcg}d to LTCG
                                                </span>
                                            </div>
                                            <div className="flex items-center justify-between text-[11px] text-gray-600 dark:text-gray-300 font-mono">
                                                <span>Gain: {formatCurrency(alert.unrealized_gain_inr, 'INR')}</span>
                                                {typeof alert.tax_saved_by_waiting_inr === 'number' && (
                                                    <span className="text-emerald-700 dark:text-emerald-400">
                                                        Save {formatCurrency(alert.tax_saved_by_waiting_inr, 'INR')}
                                                    </span>
                                                )}
                                            </div>
                                            <div className="pt-1 flex justify-end">
                                                <button
                                                    type="button"
                                                    onClick={() => handlePrefillTrade(alert.ticker, null, `LTCG cliff alert (${alert.days_to_ltcg}d to LTCG)`)}
                                                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-semibold bg-amber-100 hover:bg-amber-200 dark:bg-amber-900/40 dark:hover:bg-amber-900/60 text-amber-800 dark:text-amber-200 transition-colors"
                                                >
                                                    Prefill Trade
                                                </button>
                                            </div>
                                        </li>
                                    ))}
                                </ul>
                            )}
                        </div>

                        {/* ₹1.25L Harvest Plan */}
                        <div className="rounded-lg border border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/40 dark:bg-emerald-950/10 p-3.5 space-y-2">
                            <h3 className="text-xs font-semibold uppercase tracking-wide text-emerald-800 dark:text-emerald-300 flex items-center gap-1.5">
                                <Receipt className="w-3.5 h-3.5" />
                                <span>₹1.25L Harvest Plan</span>
                            </h3>
                            {taxHarvest.ltcg_125k_harvest_plan.length === 0 ? (
                                <p className="text-xs text-gray-500 dark:text-gray-400">
                                    No eligible LTCG lots to harvest right now.
                                </p>
                            ) : (
                                <ul className="space-y-2">
                                    {taxHarvest.ltcg_125k_harvest_plan.map((item, idx) => (
                                        <li
                                            key={`${item.ticker}-${item.lot_id ?? idx}`}
                                            className="rounded-md bg-white dark:bg-gray-900/70 border border-emerald-200/70 dark:border-emerald-800/40 p-2.5 text-xs space-y-1"
                                        >
                                            <div className="flex items-center justify-between gap-2">
                                                <span className="font-semibold text-gray-900 dark:text-white">
                                                    {item.ticker}
                                                </span>
                                                {typeof item.quantity_to_harvest === 'number' && (
                                                    <span className="font-mono text-[11px] text-gray-500 dark:text-gray-400">
                                                        Qty {formatQuantity(item.quantity_to_harvest)}
                                                    </span>
                                                )}
                                            </div>
                                            <div className="flex flex-wrap items-center justify-between gap-1 text-[11px] font-mono text-gray-600 dark:text-gray-300">
                                                <span>Gain: {formatCurrency(item.harvested_gain_inr, 'INR')}</span>
                                                {typeof item.round_trip_statutory_cost_inr === 'number' && (
                                                    <span>Cost: {formatCurrency(item.round_trip_statutory_cost_inr, 'INR')}</span>
                                                )}
                                            </div>
                                            <div className="flex items-center justify-between gap-2 pt-0.5">
                                                {typeof item.net_benefit_inr === 'number' ? (
                                                    <div className="text-[11px] font-mono tabular-nums font-semibold text-emerald-700 dark:text-emerald-400">
                                                        Net Benefit: {formatCurrency(item.net_benefit_inr, 'INR')}
                                                    </div>
                                                ) : <span />}
                                                <button
                                                    type="button"
                                                    onClick={() => handlePrefillTrade(item.ticker, item.quantity_to_harvest, 'FY LTCG ₹1.25L harvest')}
                                                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-semibold bg-emerald-100 hover:bg-emerald-200 dark:bg-emerald-900/40 dark:hover:bg-emerald-900/60 text-emerald-800 dark:text-emerald-200 transition-colors"
                                                >
                                                    Prefill Trade
                                                </button>
                                            </div>
                                        </li>
                                    ))}
                                </ul>
                            )}
                        </div>

                        {/* Tax-Loss Harvest Candidates */}
                        <div className="rounded-lg border border-rose-200 dark:border-rose-800/60 bg-rose-50/40 dark:bg-rose-950/10 p-3.5 space-y-2">
                            <h3 className="text-xs font-semibold uppercase tracking-wide text-rose-800 dark:text-rose-300 flex items-center gap-1.5">
                                <TrendingUp className="w-3.5 h-3.5" />
                                <span>Tax-Loss Harvest Candidates</span>
                            </h3>
                            {taxHarvest.tax_loss_harvest_candidates.length === 0 ? (
                                <p className="text-xs text-gray-500 dark:text-gray-400">
                                    No unrealized loss lots available for tax-loss harvesting.
                                </p>
                            ) : (
                                <ul className="space-y-2">
                                    {taxHarvest.tax_loss_harvest_candidates.map((cand, idx) => (
                                        <li
                                            key={`${cand.ticker}-${cand.lot_id ?? idx}`}
                                            className="rounded-md bg-white dark:bg-gray-900/70 border border-rose-200/70 dark:border-rose-800/40 p-2.5 text-xs space-y-1"
                                        >
                                            <div className="flex items-center justify-between gap-2">
                                                <span className="font-semibold text-gray-900 dark:text-white">
                                                    {cand.ticker}
                                                </span>
                                                {cand.loss_class && (
                                                    <span className="px-1.5 py-0.5 rounded bg-rose-100 dark:bg-rose-900/40 text-rose-800 dark:text-rose-200 font-mono text-[10px] font-semibold uppercase">
                                                        {cand.loss_class}
                                                    </span>
                                                )}
                                            </div>
                                            <div className="flex items-center justify-between text-[11px] font-mono">
                                                <span className="text-rose-600 dark:text-rose-400">
                                                    Loss: {formatCurrency(cand.unrealized_loss_inr, 'INR')}
                                                </span>
                                                {typeof cand.estimated_tax_saved_inr === 'number' && (
                                                    <span className="text-emerald-700 dark:text-emerald-400">
                                                        Save {formatCurrency(cand.estimated_tax_saved_inr, 'INR')}
                                                    </span>
                                                )}
                                            </div>
                                            <div className="pt-1 flex justify-end">
                                                <button
                                                    type="button"
                                                    onClick={() => handlePrefillTrade(cand.ticker, null, `Tax-loss harvest (${cand.loss_class || 'loss'})`)}
                                                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-semibold bg-rose-100 hover:bg-rose-200 dark:bg-rose-900/40 dark:hover:bg-rose-900/60 text-rose-800 dark:text-rose-200 transition-colors"
                                                >
                                                    Prefill Trade
                                                </button>
                                            </div>
                                        </li>
                                    ))}
                                </ul>
                            )}
                        </div>
                    </div>
                </section>
            )}

            {/* ITR-2 Schedule 112A Export & Sec 194 Dividend TDS (Wave 8) */}
            <section
                data-testid="itr2-tds-card"
                aria-label="ITR-2 Schedule 112A Export & Sec 194 Dividend TDS"
                className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-5"
            >
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center gap-2">
                        <Receipt className="w-5 h-5 text-emerald-600 dark:text-emerald-400" />
                        <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                            ITR-2 Schedule 112A Export &amp; Sec 194 Dividend TDS
                        </h2>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                        <label
                            htmlFor="itr2-fy-select"
                            className="text-xs font-medium text-gray-600 dark:text-gray-300"
                        >
                            Financial Year
                        </label>
                        <select
                            id="itr2-fy-select"
                            data-testid="itr2-fy-select"
                            value={selectedFy}
                            onChange={(e) => setSelectedFy(e.target.value)}
                            className="px-2.5 py-1.5 text-xs font-mono border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                        >
                            <option value="2026-27">FY 2026-27</option>
                            <option value="2025-26">FY 2025-26</option>
                            <option value="2024-25">FY 2024-25</option>
                            <option value="2023-24">FY 2023-24</option>
                        </select>

                        <button
                            type="button"
                            data-testid="itr2-json-preview-btn"
                            onClick={() => setShowItr2JsonPreview((prev) => !prev)}
                            disabled={!itr2Report}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-lg bg-white dark:bg-gray-900 text-gray-700 dark:text-gray-200 border border-gray-300 dark:border-gray-600 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-50 transition-colors"
                        >
                            <FileJson className="w-3.5 h-3.5" />
                            <span>{showItr2JsonPreview ? 'Hide JSON' : 'JSON Preview'}</span>
                        </button>

                        <a
                            href={itr2CsvDownloadUrl}
                            download={`itr2_schedule_112a_FY${selectedFy}.csv`}
                            data-testid="itr2-csv-download-link"
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white transition-colors"
                        >
                            <Download className="w-3.5 h-3.5" />
                            <span>Download Schedule 112A CSV</span>
                        </a>
                    </div>
                </div>

                {taxPanelLoading && !itr2Report && !dividendTds ? (
                    <p className="text-xs text-gray-500 dark:text-gray-400">
                        Loading FY {selectedFy} ITR-2 Schedule CG &amp; Sec 194 dividend TDS summary...
                    </p>
                ) : (
                    <div className="space-y-5">
                        {itr2Report && (
                            <div className="space-y-4">
                                <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3 text-xs">
                                    <div className="rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/60 dark:bg-gray-900/50 p-3">
                                        <div className="text-gray-500 dark:text-gray-400">STCG Total</div>
                                        <div className="mt-1 font-mono tabular-nums font-bold text-gray-900 dark:text-white">
                                            {formatCurrency(itr2Report.stcg_total_inr, 'INR')}
                                        </div>
                                    </div>
                                    <div className="rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/60 dark:bg-gray-900/50 p-3">
                                        <div className="text-gray-500 dark:text-gray-400">LTCG Total</div>
                                        <div className="mt-1 font-mono tabular-nums font-bold text-gray-900 dark:text-white">
                                            {formatCurrency(itr2Report.ltcg_total_inr, 'INR')}
                                        </div>
                                    </div>
                                    <div className="rounded-lg border border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/50 dark:bg-emerald-950/20 p-3">
                                        <div className="text-emerald-700 dark:text-emerald-300">LTCG Exemption</div>
                                        <div className="mt-1 font-mono tabular-nums font-bold text-emerald-800 dark:text-emerald-200">
                                            {formatCurrency(itr2Report.ltcg_exemption_inr, 'INR')}
                                        </div>
                                    </div>
                                    <div className="rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/60 dark:bg-gray-900/50 p-3">
                                        <div className="text-gray-500 dark:text-gray-400">Taxable LTCG</div>
                                        <div className="mt-1 font-mono tabular-nums font-bold text-gray-900 dark:text-white">
                                            {formatCurrency(itr2Report.taxable_ltcg_inr, 'INR')}
                                        </div>
                                    </div>
                                    <div className="rounded-lg border border-amber-200 dark:border-amber-800/60 bg-amber-50/50 dark:bg-amber-950/20 p-3">
                                        <div className="text-amber-800 dark:text-amber-300">Est. STCG Tax (20%)</div>
                                        <div className="mt-1 font-mono tabular-nums font-bold text-amber-900 dark:text-amber-200">
                                            {formatCurrency(itr2Report.estimated_stcg_tax_inr, 'INR')}
                                        </div>
                                    </div>
                                    <div className="rounded-lg border border-blue-200 dark:border-blue-800/60 bg-blue-50/50 dark:bg-blue-950/20 p-3">
                                        <div className="text-blue-800 dark:text-blue-300">Est. LTCG Tax (12.5%)</div>
                                        <div className="mt-1 font-mono tabular-nums font-bold text-blue-900 dark:text-blue-200">
                                            {formatCurrency(itr2Report.estimated_ltcg_tax_inr, 'INR')}
                                        </div>
                                    </div>
                                </div>

                                {advanceTaxChartData.length > 0 && (
                                    <div className="rounded-lg border border-gray-200 dark:border-gray-700 p-3.5">
                                        <div className="text-xs font-semibold text-gray-700 dark:text-gray-300 mb-2">
                                            Advance-Tax Instalment Buckets (STCG vs. LTCG · FY {itr2Report.fy})
                                        </div>
                                        <div className="w-full h-44">
                                            <ResponsiveContainer width="100%" height="100%">
                                                <BarChart data={advanceTaxChartData} margin={{ top: 8, right: 12, left: 4, bottom: 0 }}>
                                                    <CartesianGrid strokeDasharray="3 3" strokeOpacity={0.2} />
                                                    <XAxis dataKey="bucket" tick={{ fontSize: 10 }} />
                                                    <YAxis tick={{ fontSize: 10 }} width={60} />
                                                    <Tooltip />
                                                    <Legend wrapperStyle={{ fontSize: 11 }} />
                                                    <Bar
                                                        dataKey="stcg_inr"
                                                        name="STCG (₹)"
                                                        fill="#f59e0b"
                                                        radius={[3, 3, 0, 0]}
                                                        isAnimationActive={false}
                                                    />
                                                    <Bar
                                                        dataKey="ltcg_inr"
                                                        name="LTCG (₹)"
                                                        fill="#10b981"
                                                        radius={[3, 3, 0, 0]}
                                                        isAnimationActive={false}
                                                    />
                                                </BarChart>
                                            </ResponsiveContainer>
                                        </div>
                                    </div>
                                )}

                                {itr2Report.warnings.length > 0 && (
                                    <ul className="list-disc pl-5 text-xs text-amber-700 dark:text-amber-300 space-y-0.5">
                                        {itr2Report.warnings.map((w, idx) => (
                                            <li key={idx}>{w}</li>
                                        ))}
                                    </ul>
                                )}

                                {showItr2JsonPreview && (
                                    <pre
                                        data-testid="itr2-json-preview"
                                        className="max-h-64 overflow-auto rounded-lg bg-slate-50 dark:bg-slate-950 text-slate-800 dark:text-emerald-300 p-3 text-[11px] font-mono border border-slate-200 dark:border-slate-800"
                                    >
                                        {JSON.stringify(itr2Report, null, 2)}
                                    </pre>
                                )}
                            </div>
                        )}

                        {/* Section 194 Dividend TDS Summary */}
                        {dividendTds && (
                            <div
                                data-testid="sec194-tds-section"
                                className="rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/40 dark:bg-gray-900/40 p-4 space-y-3"
                            >
                                <div className="flex flex-wrap items-center justify-between gap-2">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <h3 className="text-xs font-semibold uppercase tracking-wide text-gray-800 dark:text-gray-200">
                                            Section 194 Dividend TDS Tracker (FY {dividendTds.fy})
                                        </h3>
                                        {dividendTds.companies_above_5000_threshold.length > 0 ? (
                                            <span
                                                data-testid="sec194-tds-alert-badge"
                                                className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200 border border-amber-300 dark:border-amber-700"
                                            >
                                                <AlertTriangle className="w-3 h-3" />
                                                <span>
                                                    Sec 194 TDS Alert: {dividendTds.companies_above_5000_threshold.length}{' '}
                                                    {dividendTds.companies_above_5000_threshold.length === 1 ? 'company' : 'companies'} &gt; ₹5,000
                                                </span>
                                            </span>
                                        ) : (
                                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-50 dark:bg-emerald-950/40 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800">
                                                No company above ₹5,000 Sec 194 threshold
                                            </span>
                                        )}
                                    </div>
                                    <div className="text-xs font-mono text-gray-600 dark:text-gray-300">
                                        Total Dividends: <strong>{formatCurrency(dividendTds.total_dividend_inr, 'INR')}</strong>
                                        {' · '}Est. 10% TDS: <strong>{formatCurrency(dividendTds.total_estimated_tds_inr, 'INR')}</strong>
                                    </div>
                                </div>

                                {dividendTds.companies.length > 0 && (
                                    <div className="overflow-x-auto">
                                        <table className="w-full text-xs text-left tabular-nums">
                                            <thead className="bg-white/70 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                                                <tr>
                                                    <th className="py-1.5 px-2.5">Symbol</th>
                                                    <th className="py-1.5 px-2.5 text-right">Payouts</th>
                                                    <th className="py-1.5 px-2.5 text-right">FY Dividend</th>
                                                    <th className="py-1.5 px-2.5">Sec 194 Status</th>
                                                    <th className="py-1.5 px-2.5 text-right">Est. 10% TDS</th>
                                                </tr>
                                            </thead>
                                            <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                                                {dividendTds.companies.map((c) => (
                                                    <tr key={c.symbol}>
                                                        <td className="py-1.5 px-2.5 font-semibold text-gray-900 dark:text-white">{c.symbol}</td>
                                                        <td className="py-1.5 px-2.5 text-right font-mono tabular-nums">{c.payout_count}</td>
                                                        <td className="py-1.5 px-2.5 text-right font-mono tabular-nums">{formatCurrency(c.total_dividend_inr, 'INR')}</td>
                                                        <td className="py-1.5 px-2.5">
                                                            {c.tds_applicable ? (
                                                                <span className="inline-flex px-2 py-0.5 rounded text-[11px] font-semibold bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200">
                                                                    10% TDS (&gt; ₹5,000)
                                                                </span>
                                                            ) : (
                                                                <span className="text-gray-500 dark:text-gray-400">Exempt (≤ ₹5,000)</span>
                                                            )}
                                                        </td>
                                                        <td className="py-1.5 px-2.5 text-right font-mono tabular-nums font-semibold">
                                                            {formatCurrency(c.estimated_tds_inr, 'INR')}
                                                        </td>
                                                    </tr>
                                                ))}
                                            </tbody>
                                        </table>
                                    </div>
                                )}
                            </div>
                        )}
                    </div>
                )}
            </section>

            {/* Local CAS PDF Import (Wave 7) */}
            <section
                data-testid="cas-pdf-import-card"
                aria-label="Local CAS PDF Import"
                className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-4"
            >
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center gap-2">
                        <FileText className="w-5 h-5 text-indigo-500" />
                        <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                            Local CAS PDF Import
                        </h2>
                        <MetricHelp metric="sec112a_grandfathering" />
                    </div>
                    <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-medium bg-emerald-50 dark:bg-emerald-950/40 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800/60">
                        <ShieldCheck className="w-3.5 h-3.5" />
                        <span>Decrypted 100% locally — password is never stored or uploaded</span>
                    </span>
                </div>

                <form onSubmit={handleCasImport} className="space-y-4">
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                        <div>
                            <label
                                htmlFor="cas-pdf-file"
                                className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                            >
                                CAS PDF File (.pdf)
                            </label>
                            <input
                                id="cas-pdf-file"
                                type="file"
                                accept=".pdf,application/pdf"
                                onChange={(e) => {
                                    const file = e.target.files?.[0] ?? null;
                                    setCasFile(file);
                                    setCasError(null);
                                }}
                                className="w-full text-xs text-gray-700 dark:text-gray-200 file:mr-3 file:py-1.5 file:px-3 file:rounded-lg file:border-0 file:text-xs file:font-semibold file:bg-indigo-50 file:text-indigo-700 hover:file:bg-indigo-100 dark:file:bg-indigo-900/40 dark:file:text-indigo-300 border border-gray-300 dark:border-gray-600 rounded-lg p-1.5 bg-white dark:bg-gray-900"
                            />
                        </div>

                        <div>
                            <label
                                htmlFor="cas-pdf-password"
                                className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                            >
                                PDF Password (Optional) — Decrypted 100% locally — password is never stored or uploaded
                            </label>
                            <input
                                id="cas-pdf-password"
                                type="password"
                                autoComplete="off"
                                value={casPassword}
                                onChange={(e) => setCasPassword(e.target.value)}
                                placeholder="e.g. PAN or statement password (optional)"
                                className="w-full px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                            />
                        </div>
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-3">
                        <label className="inline-flex items-center gap-2 text-xs font-medium text-gray-700 dark:text-gray-300 cursor-pointer">
                            <input
                                id="cas-dry-run"
                                type="checkbox"
                                checked={casDryRun}
                                onChange={(e) => setCasDryRun(e.target.checked)}
                                className="rounded border-gray-300 text-indigo-600 focus:ring-indigo-500"
                            />
                            <span>Dry-Run Preview (inspect parsed folios &amp; holdings without writing to ledger)</span>
                        </label>

                        <button
                            type="submit"
                            disabled={casImporting || !casFile}
                            data-testid="cas-import-submit-btn"
                            className="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white disabled:opacity-50 transition-colors"
                        >
                            <Upload className="w-3.5 h-3.5" />
                            <span>
                                {casImporting
                                    ? 'Processing CAS PDF...'
                                    : casDryRun
                                    ? 'Preview CAS Import'
                                    : 'Import CAS PDF'}
                            </span>
                        </button>
                    </div>
                </form>

                {casError && (
                    <div
                        data-testid="cas-import-error"
                        className="p-3 rounded-lg bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 text-xs flex items-center gap-2"
                    >
                        <AlertCircle className="w-4 h-4 shrink-0" />
                        <span>{casError}</span>
                    </div>
                )}

                {casResult && (
                    <div
                        data-testid="cas-import-result"
                        className="rounded-lg border border-indigo-200 dark:border-indigo-800/60 bg-indigo-50/40 dark:bg-indigo-950/20 p-4 space-y-3"
                    >
                        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                            <span className="font-semibold text-gray-900 dark:text-white">
                                CAS Import Summary · Provider: <span className="font-mono uppercase">{casResult.provider}</span>
                            </span>
                            <span className="px-2 py-0.5 rounded-full font-semibold bg-indigo-100 dark:bg-indigo-900/50 text-indigo-800 dark:text-indigo-200">
                                {casResult.dry_run ? 'Dry-Run Preview' : 'Imported'}
                            </span>
                        </div>

                        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
                            <div className="rounded-md bg-white dark:bg-gray-900/70 p-2.5 border border-gray-200 dark:border-gray-700">
                                <div className="text-gray-500 dark:text-gray-400">Folios Parsed</div>
                                <div className="text-base font-bold font-mono tabular-nums text-gray-900 dark:text-white">
                                    {casResult.folios_parsed}
                                </div>
                            </div>
                            <div className="rounded-md bg-white dark:bg-gray-900/70 p-2.5 border border-gray-200 dark:border-gray-700">
                                <div className="text-gray-500 dark:text-gray-400">Transactions Parsed</div>
                                <div className="text-base font-bold font-mono tabular-nums text-gray-900 dark:text-white">
                                    {casResult.transactions_parsed}
                                </div>
                            </div>
                            <div className="rounded-md bg-white dark:bg-gray-900/70 p-2.5 border border-gray-200 dark:border-gray-700">
                                <div className="text-gray-500 dark:text-gray-400">Imported</div>
                                <div className="text-base font-bold font-mono tabular-nums text-emerald-600 dark:text-emerald-400">
                                    {casResult.transactions_imported}
                                </div>
                            </div>
                            <div className="rounded-md bg-white dark:bg-gray-900/70 p-2.5 border border-gray-200 dark:border-gray-700">
                                <div className="text-gray-500 dark:text-gray-400">Duplicates Skipped</div>
                                <div className="text-base font-bold font-mono tabular-nums text-amber-600 dark:text-amber-400">
                                    {casResult.duplicates_skipped}
                                </div>
                            </div>
                        </div>

                        {casResult.warnings.length > 0 && (
                            <ul className="list-disc pl-5 text-xs text-amber-700 dark:text-amber-300 space-y-0.5">
                                {casResult.warnings.map((w, idx) => (
                                    <li key={idx}>{w}</li>
                                ))}
                            </ul>
                        )}

                        {casResult.holdings_summary.length > 0 && (
                            <div className="overflow-x-auto">
                                <table className="w-full text-xs text-left tabular-nums">
                                    <thead className="bg-white/70 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                                        <tr>
                                            <th className="py-1.5 px-2.5">Scheme Name</th>
                                            <th className="py-1.5 px-2.5">ISIN</th>
                                            <th className="py-1.5 px-2.5">Folio</th>
                                            <th className="py-1.5 px-2.5 text-right">Units</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                                        {casResult.holdings_summary.map((h, idx) => (
                                            <tr key={`${h.isin}-${h.folio}-${idx}`}>
                                                <td className="py-1.5 px-2.5 font-medium text-gray-900 dark:text-white">{h.scheme_name}</td>
                                                <td className="py-1.5 px-2.5 font-mono text-gray-600 dark:text-gray-300">{h.isin}</td>
                                                <td className="py-1.5 px-2.5 font-mono text-gray-600 dark:text-gray-300">{h.folio}</td>
                                                <td className="py-1.5 px-2.5 text-right font-mono tabular-nums font-semibold">{formatQuantity(h.units)}</td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>
                )}
            </section>

            {/* Add Transaction Form */}
            <form
                ref={recordFormRef}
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
