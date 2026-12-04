'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { mutualFundsApi } from '@/lib/api';
import { formatCurrency } from '@/lib/utils';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import type {
    MutualFundDetailResponse,
    MutualFundSchemeSummary,
    MutualFundSearchResponse,
} from '@/types';
import {
    Landmark,
    Search,
    RefreshCw,
    AlertCircle,
    TrendingUp,
    Activity,
    TrendingDown,
    IndianRupee,
} from 'lucide-react';
import {
    ResponsiveContainer,
    AreaChart,
    Area,
    XAxis,
    YAxis,
    Tooltip,
    CartesianGrid,
} from 'recharts';

const MISSING = '\u2014';

function formatDirectPercent(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) {
        return 'N/A';
    }
    return `${value.toFixed(2)}%`;
}

export default function MutualFundsPage() {
    const [query, setQuery] = useState<string>('');
    const [category, setCategory] = useState<string>('');
    const [searchResult, setSearchResult] = useState<MutualFundSearchResponse | null>(null);
    const [loadingSearch, setLoadingSearch] = useState<boolean>(true);
    const [searchError, setSearchError] = useState<string | null>(null);

    const [selectedCode, setSelectedCode] = useState<string | null>(null);
    const [lookbackDays, setLookbackDays] = useState<number>(365);
    const [schemeDetail, setSchemeDetail] = useState<MutualFundDetailResponse | null>(null);
    const [loadingDetail, setLoadingDetail] = useState<boolean>(false);
    const [detailError, setDetailError] = useState<string | null>(null);
    const searchSeqRef = useRef(0);
    const detailSeqRef = useRef(0);

    const runSearch = useCallback(async (qVal: string, catVal: string) => {
        const seq = ++searchSeqRef.current;
        setLoadingSearch(true);
        setSearchError(null);
        try {
            const params: { q?: string; category?: string; limit: number } = { limit: 50 };
            if (qVal.trim()) params.q = qVal.trim();
            if (catVal.trim()) params.category = catVal.trim();
            const res = await mutualFundsApi.search(params);
            if (seq !== searchSeqRef.current) return;
            setSearchResult(res);
        } catch (err) {
            if (seq !== searchSeqRef.current) return;
            setSearchResult(null);
            setSearchError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Failed to load mutual fund schemes.'
            );
        } finally {
            if (seq === searchSeqRef.current) setLoadingSearch(false);
        }
    }, []);

    const loadSchemeDetail = useCallback(async (code: string, days: number) => {
        const seq = ++detailSeqRef.current;
        setLoadingDetail(true);
        setDetailError(null);
        try {
            const detail = await mutualFundsApi.getScheme(code, days);
            if (seq !== detailSeqRef.current) return;
            setSchemeDetail(detail);
        } catch (err) {
            if (seq !== detailSeqRef.current) return;
            setSchemeDetail(null);
            setDetailError(
                err instanceof Error && err.message
                    ? err.message
                    : `Failed to load NAV history for scheme ${code}.`
            );
        } finally {
            if (seq === detailSeqRef.current) setLoadingDetail(false);
        }
    }, []);

    useEffect(() => {
        runSearch('', '');
    }, [runSearch]);

    useEffect(() => {
        if (selectedCode) {
            loadSchemeDetail(selectedCode, lookbackDays);
        }
    }, [selectedCode, lookbackDays, loadSchemeDetail]);

    const handleSearchSubmit = (e: React.FormEvent) => {
        e.preventDefault();
        runSearch(query, category);
    };

    const schemes = searchResult?.schemes ?? [];

    const columns = useMemo<DataTableColumn<MutualFundSchemeSummary>[]>(() => [
        {
            accessorKey: 'scheme_code',
            header: 'Code',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs font-medium">{data.scheme_code}</span>;
            },
        },
        {
            accessorKey: 'scheme_name',
            header: 'Scheme Name',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <span className="font-medium text-gray-900 dark:text-white max-w-md block truncate" title={data.scheme_name}>
                        {data.scheme_name}
                    </span>
                );
            },
        },
        {
            accessorKey: 'amc',
            header: 'AMC',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="text-xs text-gray-600 dark:text-gray-300">{data.amc ?? MISSING}</span>;
            },
        },
        {
            accessorKey: 'category',
            header: 'Category',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="text-xs text-gray-600 dark:text-gray-300">{data.category ?? MISSING}</span>;
            },
        },
        {
            accessorKey: 'nav',
            header: 'Latest NAV',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <span className="font-mono text-xs font-semibold">
                        {formatCurrency(data.nav, 'INR')}
                    </span>
                );
            },
        },
        {
            accessorKey: 'nav_date',
            header: 'NAV Date',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.nav_date ?? MISSING}</span>;
            },
        },
        {
            id: 'actions',
            header: 'Inspect',
            cell: ({ row }) => {
                const data = row.original;
                const isSelected = selectedCode === data.scheme_code;
                return (
                    <button
                        type="button"
                        onClick={() => setSelectedCode(data.scheme_code)}
                        aria-label={`Inspect ${data.scheme_name}`}
                        className={`px-3 py-1 text-xs font-medium rounded-md transition ${
                            isSelected
                                ? 'bg-blue-600 text-white'
                                : 'bg-gray-100 dark:bg-gray-700 text-gray-800 dark:text-gray-200 hover:bg-blue-600 hover:text-white'
                        }`}
                    >
                        {isSelected ? 'Selected' : 'Inspect'}
                    </button>
                );
            },
        },
    ], [selectedCode]);

    return (
        <div className="space-y-6 pb-12">
            {/* Header */}
            <div className="flex flex-wrap items-center justify-between gap-4">
                <div>
                    <h1 className="text-2xl font-bold text-gray-900 dark:text-white flex items-center gap-2">
                        <Landmark className="w-6 h-6 text-blue-500" />
                        <span>Mutual Funds Explorer</span>
                    </h1>
                    <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
                        Search AMFI mutual fund schemes, inspect INR NAV history, 1Y returns, volatility, and drawdowns.
                    </p>
                </div>
                <div className="flex items-center gap-3 text-xs text-gray-500 dark:text-gray-400">
                    {searchResult && (
                        <>
                            <span
                                data-testid="mf-data-status"
                                className="px-2.5 py-1 rounded-full bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 font-medium text-gray-700 dark:text-gray-300"
                            >
                                Status: {searchResult.data_status}
                            </span>
                            <span data-testid="mf-as-of">
                                As of: {searchResult.as_of ?? MISSING}
                            </span>
                        </>
                    )}
                </div>
            </div>

            {/* Search & Category Filter */}
            <form
                onSubmit={handleSearchSubmit}
                className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-4 flex flex-col sm:flex-row gap-3 items-end"
            >
                <div className="flex-1 w-full">
                    <label
                        htmlFor="mf-search-query"
                        className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                    >
                        Search Scheme Name or Code
                    </label>
                    <input
                        id="mf-search-query"
                        type="text"
                        value={query}
                        onChange={(e) => setQuery(e.target.value)}
                        placeholder="e.g. Parag Parikh, Nifty 50 Index, 122639"
                        className="w-full px-3 py-2 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                </div>
                <div className="sm:w-64 w-full">
                    <label
                        htmlFor="mf-category-filter"
                        className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                    >
                        Category
                    </label>
                    <input
                        id="mf-category-filter"
                        type="text"
                        value={category}
                        onChange={(e) => setCategory(e.target.value)}
                        placeholder="e.g. Flexi Cap, Index, Debt"
                        className="w-full px-3 py-2 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                </div>
                <button
                    type="submit"
                    disabled={loadingSearch}
                    className="inline-flex items-center justify-center gap-2 px-4 py-2 text-sm font-medium rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
                >
                    {loadingSearch ? (
                        <RefreshCw className="w-4 h-4 animate-spin" />
                    ) : (
                        <Search className="w-4 h-4" />
                    )}
                    <span>Search</span>
                </button>
            </form>

            {searchError && (
                <div
                    data-testid="mf-search-error"
                    className="p-4 rounded-xl bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-300 flex flex-wrap items-center justify-between gap-3 text-sm"
                >
                    <div className="flex items-center gap-2">
                        <AlertCircle className="w-5 h-5 shrink-0" />
                        <span>{searchError}</span>
                    </div>
                    <button
                        type="button"
                        onClick={() => runSearch(query, category)}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors"
                    >
                        <RefreshCw className="w-3.5 h-3.5" />
                        Retry
                    </button>
                </div>
            )}

            {!loadingSearch && !searchError && searchResult?.data_status === 'unavailable' && (
                <div
                    data-testid="mf-unavailable"
                    className="p-6 rounded-xl bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-300 text-sm"
                >
                    Mutual fund data is currently unavailable from the Data Lake. Sync the Data Lake in Settings to populate AMFI NAV history.
                </div>
            )}

            {/* Schemes DataTable */}
            <DataTable<MutualFundSchemeSummary>
                title="AMFI Mutual Fund Schemes"
                data={schemes}
                columns={columns}
                loading={loadingSearch}
                searchable={true}
                searchablePlaceholder="Filter loaded schemes..."
            />

            {/* Selected Scheme Detail Section */}
            {selectedCode && (
                <section
                    aria-label="Scheme Analytics"
                    className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-6 space-y-6"
                >
                    <div className="flex flex-wrap items-center justify-between gap-4">
                        <div>
                            <h2 className="text-lg font-semibold text-gray-900 dark:text-white">
                                {schemeDetail?.scheme_name ?? `Scheme ${selectedCode}`}
                            </h2>
                            <p className="text-xs text-gray-500 dark:text-gray-400 font-mono mt-0.5">
                                Code: {selectedCode} · Latest NAV Date: {schemeDetail?.latest_date ?? MISSING}
                            </p>
                        </div>

                        <div className="flex items-center gap-2">
                            <label
                                htmlFor="mf-lookback-days"
                                className="text-xs font-medium text-gray-600 dark:text-gray-300"
                            >
                                Lookback Window
                            </label>
                            <select
                                id="mf-lookback-days"
                                value={lookbackDays}
                                onChange={(e) => setLookbackDays(Number(e.target.value))}
                                className="px-3 py-1.5 text-xs border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                            >
                                <option value={90}>90 Days</option>
                                <option value={180}>180 Days</option>
                                <option value={365}>1 Year (365D)</option>
                                <option value={1095}>3 Years (1095D)</option>
                            </select>
                        </div>
                    </div>

                    {detailError && (
                        <div
                            data-testid="mf-detail-error"
                            className="p-3 rounded-lg bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 text-xs flex items-center gap-2"
                        >
                            <AlertCircle className="w-4 h-4 shrink-0" />
                            <span>{detailError}</span>
                        </div>
                    )}

                    {/* KPI Cards — zero mock deltas, absent values rendered as N/A */}
                    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
                        <MetricCard
                            title="Latest NAV"
                            value={formatCurrency(schemeDetail?.latest_nav, 'INR')}
                            icon={IndianRupee}
                            loading={loadingDetail}
                        />
                        <MetricCard
                            title="1Y Return"
                            value={formatDirectPercent(schemeDetail?.return_1y_pct)}
                            icon={TrendingUp}
                            loading={loadingDetail}
                        />
                        <MetricCard
                            title="Annualized Volatility"
                            value={formatDirectPercent(schemeDetail?.annualized_vol_pct)}
                            icon={Activity}
                            loading={loadingDetail}
                        />
                        <MetricCard
                            title="Max Drawdown"
                            value={formatDirectPercent(schemeDetail?.max_drawdown_pct)}
                            icon={TrendingDown}
                            loading={loadingDetail}
                        />
                    </div>

                    {/* NAV History Chart */}
                    {!loadingDetail && schemeDetail && schemeDetail.history.length > 0 && (
                        <div className="h-72 w-full" data-testid="mf-nav-chart">
                            <ResponsiveContainer width="100%" height="100%">
                                <AreaChart data={schemeDetail.history}>
                                    <CartesianGrid strokeDasharray="3 3" stroke="#374151" opacity={0.25} />
                                    <XAxis
                                        dataKey="date"
                                        tick={{ fontSize: 11 }}
                                        minTickGap={30}
                                    />
                                    <YAxis
                                        domain={['auto', 'auto']}
                                        tick={{ fontSize: 11 }}
                                        tickFormatter={(v: number) => `₹${v.toLocaleString('en-IN')}`}
                                    />
                                    <Tooltip
                                        formatter={(value) => {
                                            const numeric = typeof value === 'number' ? value : Number(value);
                                            return [formatCurrency(Number.isFinite(numeric) ? numeric : null, 'INR'), 'NAV'];
                                        }}
                                    />
                                    <Area
                                        type="monotone"
                                        dataKey="nav"
                                        stroke="#2563eb"
                                        fill="#3b82f6"
                                        fillOpacity={0.18}
                                        strokeWidth={2}
                                    />
                                </AreaChart>
                            </ResponsiveContainer>
                        </div>
                    )}

                    {!loadingDetail && schemeDetail && schemeDetail.history.length === 0 && (
                        <p className="text-sm text-gray-500 dark:text-gray-400 text-center py-6">
                            No NAV history points available for the selected window.
                        </p>
                    )}
                </section>
            )}
        </div>
    );
}
