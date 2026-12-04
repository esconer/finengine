'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { derivativesApi } from '@/lib/api';
import { formatCurrency } from '@/lib/utils';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import type {
    DerivativesSummaryResponse,
    FuturesRow,
    OptionChainRow,
    ParticipantOIRow,
} from '@/types';
import {
    Activity,
    RefreshCw,
    AlertCircle,
    ShieldAlert,
    BarChart3,
    Target,
    TrendingUp,
    TrendingDown,
} from 'lucide-react';

const PRESET_SYMBOLS = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY'] as const;
const MISSING = '\u2014';

function formatIndianInteger(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) {
        return 'N/A';
    }
    return Math.round(value).toLocaleString('en-IN');
}

function formatRatio(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) {
        return 'N/A';
    }
    return value.toFixed(2);
}

export default function DerivativesPage() {
    const [symbolInput, setSymbolInput] = useState<string>('NIFTY');
    const [activeSymbol, setActiveSymbol] = useState<string>('NIFTY');
    const [selectedExpiry, setSelectedExpiry] = useState<string>('ALL');
    const [summary, setSummary] = useState<DerivativesSummaryResponse | null>(null);
    const [loading, setLoading] = useState<boolean>(true);
    const [error, setError] = useState<string | null>(null);
    const fetchSeqRef = useRef(0);

    const fetchSummary = useCallback(async (sym: string) => {
        const seq = ++fetchSeqRef.current;
        setLoading(true);
        setError(null);
        try {
            const data = await derivativesApi.getSummary(sym);
            if (seq !== fetchSeqRef.current) return;
            setSummary(data);
            setSelectedExpiry('ALL');
        } catch (err) {
            if (seq !== fetchSeqRef.current) return;
            setSummary(null);
            setError(
                err instanceof Error && err.message
                    ? err.message
                    : `Failed to load derivatives summary for ${sym}.`
            );
        } finally {
            if (seq === fetchSeqRef.current) setLoading(false);
        }
    }, []);

    useEffect(() => {
        fetchSummary(activeSymbol);
    }, [activeSymbol, fetchSummary]);

    const handleSymbolSubmit = (e: React.FormEvent) => {
        e.preventDefault();
        const cleaned = symbolInput.trim().toUpperCase();
        if (!cleaned) return;
        if (cleaned === activeSymbol) {
            fetchSummary(cleaned);
        } else {
            setActiveSymbol(cleaned);
        }
    };

    const filteredOptionChain = useMemo<OptionChainRow[]>(() => {
        const rows = summary?.option_chain ?? [];
        if (selectedExpiry === 'ALL') return rows;
        return rows.filter((row) => row.expiry === selectedExpiry);
    }, [summary, selectedExpiry]);

    const optionColumns = useMemo<DataTableColumn<OptionChainRow>[]>(() => [
        {
            accessorKey: 'strike',
            header: 'Strike',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono font-semibold">{formatCurrency(data.strike, 'INR')}</span>;
            },
        },
        {
            accessorKey: 'option_type',
            header: 'Type',
            cell: ({ row }) => {
                const data = row.original;
                const isCall = data.option_type.toUpperCase() === 'CE' || data.option_type.toUpperCase() === 'CALL';
                return (
                    <span
                        className={`inline-flex px-2 py-0.5 rounded text-xs font-semibold ${
                            isCall
                                ? 'bg-emerald-100 dark:bg-emerald-900/30 text-emerald-700 dark:text-emerald-300'
                                : 'bg-rose-100 dark:bg-rose-900/30 text-rose-700 dark:text-rose-300'
                        }`}
                    >
                        {data.option_type}
                    </span>
                );
            },
        },
        {
            accessorKey: 'expiry',
            header: 'Expiry',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.expiry || MISSING}</span>;
            },
        },
        {
            accessorKey: 'close',
            header: 'Close (INR)',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.close, 'INR')}</span>;
            },
        },
        {
            accessorKey: 'open_interest',
            header: 'Open Interest',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatIndianInteger(data.open_interest)}</span>;
            },
        },
        {
            accessorKey: 'volume',
            header: 'Volume',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatIndianInteger(data.volume)}</span>;
            },
        },
    ], []);

    const futuresColumns = useMemo<DataTableColumn<FuturesRow>[]>(() => [
        {
            accessorKey: 'date',
            header: 'Date',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.date || MISSING}</span>;
            },
        },
        {
            accessorKey: 'symbol',
            header: 'Symbol',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-semibold text-xs">{data.symbol}</span>;
            },
        },
        {
            accessorKey: 'expiry',
            header: 'Expiry',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.expiry || MISSING}</span>;
            },
        },
        {
            accessorKey: 'close',
            header: 'Close (INR)',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatCurrency(data.close, 'INR')}</span>;
            },
        },
        {
            accessorKey: 'open_interest',
            header: 'Open Interest',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatIndianInteger(data.open_interest)}</span>;
            },
        },
        {
            accessorKey: 'volume',
            header: 'Volume',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatIndianInteger(data.volume)}</span>;
            },
        },
    ], []);

    const participantColumns = useMemo<DataTableColumn<ParticipantOIRow>[]>(() => [
        {
            accessorKey: 'date',
            header: 'Date',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.date || MISSING}</span>;
            },
        },
        {
            accessorKey: 'client_type',
            header: 'Participant',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-semibold text-xs">{data.client_type}</span>;
            },
        },
        {
            accessorKey: 'fut_idx_long',
            header: 'Index Fut Long',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatIndianInteger(data.fut_idx_long)}</span>;
            },
        },
        {
            accessorKey: 'fut_idx_short',
            header: 'Index Fut Short',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{formatIndianInteger(data.fut_idx_short)}</span>;
            },
        },
        {
            accessorKey: 'net_idx_fut',
            header: 'Net Index Futures',
            cell: ({ row }) => {
                const data = row.original;
                const val = data.net_idx_fut;
                const colorClass =
                    val === null || val === undefined || !Number.isFinite(val)
                        ? 'text-gray-400'
                        : val >= 0
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-rose-600 dark:text-rose-400';
                return (
                    <span className={`font-mono text-xs font-semibold ${colorClass}`}>
                        {formatIndianInteger(val)}
                    </span>
                );
            },
        },
    ], []);

    return (
        <div className="space-y-6 pb-12">
            {/* Header */}
            <div className="flex flex-wrap items-center justify-between gap-4">
                <div>
                    <h1 className="text-2xl font-bold text-gray-900 dark:text-white flex items-center gap-2">
                        <Activity className="w-6 h-6 text-indigo-500" />
                        <span>Derivatives &amp; F&amp;O Analytics</span>
                    </h1>
                    <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
                        NSE option chain open interest, PCR, Max Pain strike, futures contracts, F&amp;O ban list, and participant OI.
                    </p>
                </div>

                {summary && (
                    <div className="flex items-center gap-3 text-xs text-gray-500 dark:text-gray-400">
                        <span
                            data-testid="derivatives-data-status"
                            className="px-2.5 py-1 rounded-full bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 font-medium text-gray-700 dark:text-gray-300"
                        >
                            Status: {summary.data_status}
                        </span>
                        <span data-testid="derivatives-as-of">
                            As of: {summary.as_of ?? MISSING}
                        </span>
                    </div>
                )}
            </div>

            {/* Symbol Controls */}
            <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-4 flex flex-col lg:flex-row lg:items-end justify-between gap-4">
                <div className="flex flex-wrap items-center gap-2">
                    {PRESET_SYMBOLS.map((sym) => (
                        <button
                            key={sym}
                            type="button"
                            onClick={() => {
                                setSymbolInput(sym);
                                setActiveSymbol(sym);
                            }}
                            className={`px-3 py-1.5 text-xs font-semibold rounded-lg border transition ${
                                activeSymbol === sym
                                    ? 'bg-blue-600 text-white border-blue-600'
                                    : 'bg-gray-50 dark:bg-gray-900 text-gray-700 dark:text-gray-300 border-gray-200 dark:border-gray-700 hover:border-blue-400'
                            }`}
                        >
                            {sym}
                        </button>
                    ))}
                </div>

                <form onSubmit={handleSymbolSubmit} className="flex flex-wrap items-end gap-3">
                    <div>
                        <label
                            htmlFor="derivatives-symbol-input"
                            className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                        >
                            Underlying Symbol
                        </label>
                        <input
                            id="derivatives-symbol-input"
                            type="text"
                            value={symbolInput}
                            onChange={(e) => setSymbolInput(e.target.value)}
                            placeholder="e.g. NIFTY, RELIANCE"
                            className="px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                        />
                    </div>

                    {summary && summary.expiries.length > 0 && (
                        <div>
                            <label
                                htmlFor="derivatives-expiry-select"
                                className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                            >
                                Expiry Filter
                            </label>
                            <select
                                id="derivatives-expiry-select"
                                value={selectedExpiry}
                                onChange={(e) => setSelectedExpiry(e.target.value)}
                                className="px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                            >
                                <option value="ALL">All Expiries</option>
                                {summary.expiries.map((exp) => (
                                    <option key={exp} value={exp}>
                                        {exp}
                                    </option>
                                ))}
                            </select>
                        </div>
                    )}

                    <button
                        type="submit"
                        disabled={loading}
                        className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
                    >
                        <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
                        <span>Load</span>
                    </button>
                </form>
            </div>

            {error && (
                <div
                    data-testid="derivatives-error"
                    className="p-4 rounded-xl bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-300 flex flex-wrap items-center justify-between gap-3 text-sm"
                >
                    <div className="flex items-center gap-2">
                        <AlertCircle className="w-5 h-5 shrink-0" />
                        <span>{error}</span>
                    </div>
                    <button
                        type="button"
                        onClick={() => fetchSummary(activeSymbol)}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors"
                    >
                        <RefreshCw className="w-3.5 h-3.5" />
                        Retry
                    </button>
                </div>
            )}

            {!loading && !error && summary?.data_status === 'unavailable' && (
                <div
                    data-testid="derivatives-unavailable"
                    className="p-5 rounded-xl bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-300 text-sm"
                >
                    Derivatives data for {summary.symbol} is currently unavailable. Sync the full Data Lake profile in Settings to pull F&amp;O datasets.
                </div>
            )}

            {/* KPI Cards — absent values strictly N/A, never 0 */}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
                <MetricCard
                    title="PCR (OI)"
                    value={formatRatio(summary?.pcr_oi)}
                    icon={BarChart3}
                    loading={loading}
                />
                <MetricCard
                    title="Max Pain Strike"
                    value={formatCurrency(summary?.max_pain_strike, 'INR')}
                    icon={Target}
                    loading={loading}
                />
                <MetricCard
                    title="Total Call OI"
                    value={formatIndianInteger(summary?.total_call_oi)}
                    icon={TrendingUp}
                    loading={loading}
                />
                <MetricCard
                    title="Total Put OI"
                    value={formatIndianInteger(summary?.total_put_oi)}
                    icon={TrendingDown}
                    loading={loading}
                />
            </div>

            {/* F&O Ban List */}
            {!loading && summary && (
                <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-white flex items-center gap-2 mb-3">
                        <ShieldAlert className="w-4 h-4 text-amber-500" />
                        <span>NSE F&amp;O Ban List</span>
                    </h2>
                    {summary.fo_ban_list.length > 0 ? (
                        <div className="flex flex-wrap gap-2" data-testid="fo-ban-list">
                            {summary.fo_ban_list.map((ticker) => (
                                <span
                                    key={ticker}
                                    className="px-2.5 py-1 rounded-md text-xs font-mono font-semibold bg-amber-100 dark:bg-amber-900/30 text-amber-800 dark:text-amber-300 border border-amber-200 dark:border-amber-800"
                                >
                                    {ticker}
                                </span>
                            ))}
                        </div>
                    ) : (
                        <p className="text-xs text-gray-500 dark:text-gray-400">
                            {summary.data_status === 'unavailable'
                                ? 'F&O ban list unavailable.'
                                : 'No securities currently on the F&O ban list.'}
                        </p>
                    )}
                </div>
            )}

            {/* Option Chain Table */}
            <DataTable<OptionChainRow>
                title={`Option Chain — ${summary?.symbol ?? activeSymbol}`}
                data={filteredOptionChain}
                columns={optionColumns}
                loading={loading}
                searchable={true}
                searchablePlaceholder="Filter strike or expiry..."
            />

            {/* Futures Table */}
            <DataTable<FuturesRow>
                title={`Futures — ${summary?.symbol ?? activeSymbol}`}
                data={summary?.futures ?? []}
                columns={futuresColumns}
                loading={loading}
                searchable={true}
                searchablePlaceholder="Filter futures..."
            />

            {/* Participant OI Table */}
            <DataTable<ParticipantOIRow>
                title="Participant-wise Index Futures OI"
                data={summary?.participant_oi ?? []}
                columns={participantColumns}
                loading={loading}
                searchable={true}
                searchablePlaceholder="Filter participant (FII, DII, Client, Pro)..."
            />
        </div>
    );
}
