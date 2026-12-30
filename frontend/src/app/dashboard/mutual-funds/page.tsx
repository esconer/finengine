'use client';

import Link from 'next/link';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
    mutualFundsApi,
    fetchMfXray,
    fetchPortfolioMfXray,
    type MfXrayHoldingSource,
    type MfXrayResponse,
} from '@/lib/api';
import { formatCurrency } from '@/lib/utils';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import { MetricCard } from '@/components/ui/MetricCard';
import { MetricHelp } from '@/components/ui/MetricHelp';
import type {
    AmfiMonthlyAumResponse,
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
    Layers,
    PieChart,
    Plus,
    Trash2,
    AlertTriangle,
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

function isFiniteNum(value: number | null | undefined): value is number {
    return value !== null && value !== undefined && Number.isFinite(value);
}

function formatDirectPercent(value: number | null | undefined): string {
    if (!isFiniteNum(value)) {
        return 'N/A';
    }
    return `${value.toFixed(2)}%`;
}

function formatAumCr(value: number | null | undefined): string {
    if (!isFiniteNum(value)) return 'N/A';
    const sign = value < 0 ? '-' : '';
    const abs = Math.abs(value);
    if (abs >= 100000) {
        return `${sign}₹${(abs / 100000).toFixed(2)} L Cr`;
    }
    return `${sign}₹${abs.toLocaleString('en-IN', { maximumFractionDigits: 0 })} Cr`;
}

function formatXraySource(source: MfXrayHoldingSource | string): string {
    if (typeof source === 'string') return source;
    if (source.type === 'direct') {
        const sym = source.symbol || source.name;
        return sym ? `Direct (${sym})` : 'Direct Equity';
    }
    const label = source.name || source.scheme_code || source.isin || 'Mutual Fund';
    if (isFiniteNum(source.weight_in_fund_pct)) {
        return `${label} (${source.weight_in_fund_pct.toFixed(1)}%)`;
    }
    return label;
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
    const [aumData, setAumData] = useState<AmfiMonthlyAumResponse | null>(null);
    const [loadingAum, setLoadingAum] = useState<boolean>(true);
    const [aumError, setAumError] = useState<string | null>(null);
    const searchSeqRef = useRef(0);
    const detailSeqRef = useRef(0);
    const aumSeqRef = useRef(0);

    // Wave 7: Portfolio X-Ray & TER Audit state
    const [activeTab, setActiveTab] = useState<'explorer' | 'xray'>('explorer');
    const [xrayResult, setXrayResult] = useState<MfXrayResponse | null>(null);
    const [loadingXray, setLoadingXray] = useState<boolean>(false);
    const [xrayError, setXrayError] = useState<string | null>(null);
    const [expectedCagr, setExpectedCagr] = useState<string>('12');
    const [customEquities, setCustomEquities] = useState<Array<{ symbol: string; value_inr: string }>>([
        { symbol: 'HDFCBANK', value_inr: '250000' },
    ]);
    const [customFunds, setCustomFunds] = useState<Array<{ scheme_code: string; value_inr: string }>>([
        { scheme_code: '122639', value_inr: '500000' },
        { scheme_code: '120716', value_inr: '300000' },
    ]);

    const handleAddToXray = useCallback((schemeCode: string) => {
        setCustomFunds((prev) => {
            const exists = prev.some((f) => f.scheme_code.trim() === schemeCode.trim());
            if (exists) return prev;
            const cleaned = prev.filter((f) => f.scheme_code.trim() !== '');
            return [...cleaned, { scheme_code: schemeCode.trim(), value_inr: '100000' }];
        });
        setActiveTab('xray');
    }, []);

    const handleRunPortfolioXray = useCallback(async () => {
        setLoadingXray(true);
        setXrayError(null);
        try {
            const res = await fetchPortfolioMfXray(1);
            setXrayResult(res);
        } catch (err) {
            setXrayResult(null);
            setXrayError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Failed to run active portfolio X-Ray.'
            );
        } finally {
            setLoadingXray(false);
        }
    }, []);

    const handleRunCustomXray = useCallback(
        async (e: React.FormEvent) => {
            e.preventDefault();
            setLoadingXray(true);
            setXrayError(null);
            try {
                const direct_equities = customEquities
                    .filter((row) => row.symbol.trim() && Number(row.value_inr) > 0)
                    .map((row) => ({
                        symbol: row.symbol.trim().toUpperCase(),
                        value_inr: Number(row.value_inr),
                    }));
                const mutual_funds = customFunds
                    .filter((row) => row.scheme_code.trim() && Number(row.value_inr) > 0)
                    .map((row) => ({
                        scheme_code: row.scheme_code.trim(),
                        value_inr: Number(row.value_inr),
                    }));
                const cagrNum = Number(expectedCagr);
                const res = await fetchMfXray({
                    direct_equities,
                    mutual_funds,
                    ...(Number.isFinite(cagrNum) && cagrNum > 0 ? { expected_cagr_pct: cagrNum } : {}),
                });
                setXrayResult(res);
            } catch (err) {
                setXrayResult(null);
                setXrayError(
                    err instanceof Error && err.message
                        ? err.message
                        : 'Failed to run custom MF+Equity X-Ray.'
                );
            } finally {
                setLoadingXray(false);
            }
        },
        [customEquities, customFunds, expectedCagr]
    );

    const loadMonthlyAum = useCallback(async () => {
        const seq = ++aumSeqRef.current;
        setLoadingAum(true);
        setAumError(null);
        if (typeof mutualFundsApi.getMonthlyAum !== 'function') {
            if (seq === aumSeqRef.current) setLoadingAum(false);
            return;
        }
        try {
            const res = await mutualFundsApi.getMonthlyAum();
            if (seq !== aumSeqRef.current) return;
            setAumData(res);
        } catch (err) {
            if (seq !== aumSeqRef.current) return;
            setAumData(null);
            setAumError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Failed to load AMFI monthly industry AUM.'
            );
        } finally {
            if (seq === aumSeqRef.current) setLoadingAum(false);
        }
    }, []);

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
        loadMonthlyAum();
    }, [runSearch, loadMonthlyAum]);

    const latestAumRows = useMemo(() => {
        const raw = aumData?.records ?? aumData?.series ?? aumData?.data ?? [];
        if (raw.length === 0) return [];
        const normalized = raw
            .map((r) => ({
                date: r.date ?? r.Date ?? '',
                category: r.category ?? r.Category ?? 'Uncategorized',
                aum_cr: r.aum_cr ?? r.AUM_Cr ?? r.aaum_cr ?? r.NetAUM_Cr ?? null,
                net_flow_cr:
                    r.net_flow_cr ??
                    r.NetFlow_Cr ??
                    r.net_inflow_cr ??
                    r.NetInflow_Cr ??
                    null,
                folios: r.folios ?? r.Folios ?? null,
            }))
            .filter((r) => Boolean(r.date));
        if (normalized.length === 0) return [];
        const latestDate =
            aumData?.as_of ??
            aumData?.latest?.date ??
            aumData?.latest?.Date ??
            normalized.reduce((max, r) => (r.date > max ? r.date : max), normalized[0].date);
        return normalized
            .filter((r) => r.date === latestDate)
            .sort((a, b) => ((b.aum_cr ?? 0) - (a.aum_cr ?? 0)));
    }, [aumData]);

    const isSummaryAumCategory = (cat: string) =>
        /^(grand\s+total|total\b)/i.test(cat.trim()) || /\bsub\s*-?\s*total\b/i.test(cat);

    const computedTotalAumCr = useMemo<number | null>(() => {
        if (isFiniteNum(aumData?.total_aum_cr)) return aumData.total_aum_cr;
        if (latestAumRows.length === 0) return null;
        const grandTotal = latestAumRows.find((r) => /^grand\s+total$/i.test(r.category.trim()));
        if (grandTotal && isFiniteNum(grandTotal.aum_cr)) return grandTotal.aum_cr;
        const leafRows = latestAumRows.filter((r) => !isSummaryAumCategory(r.category));
        const targetRows = leafRows.length > 0 ? leafRows : latestAumRows;
        let sum = 0;
        let hasAny = false;
        for (const row of targetRows) {
            if (isFiniteNum(row.aum_cr)) {
                sum += row.aum_cr;
                hasAny = true;
            }
        }
        return hasAny ? sum : null;
    }, [aumData, latestAumRows]);

    const computedTotalNetFlowCr = useMemo<number | null>(() => {
        if (isFiniteNum(aumData?.total_net_flow_cr)) return aumData.total_net_flow_cr;
        if (latestAumRows.length === 0) return null;
        const grandTotal = latestAumRows.find((r) => /^grand\s+total$/i.test(r.category.trim()));
        if (grandTotal && isFiniteNum(grandTotal.net_flow_cr)) return grandTotal.net_flow_cr;
        const leafRows = latestAumRows.filter((r) => !isSummaryAumCategory(r.category));
        const targetRows = leafRows.length > 0 ? leafRows : latestAumRows;
        let sum = 0;
        let hasAny = false;
        for (const row of targetRows) {
            if (isFiniteNum(row.net_flow_cr)) {
                sum += row.net_flow_cr;
                hasAny = true;
            }
        }
        return hasAny ? sum : null;
    }, [aumData, latestAumRows]);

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
                    <div className="flex items-center gap-1.5">
                        <button
                            type="button"
                            onClick={() => setSelectedCode(data.scheme_code)}
                            aria-label={`Inspect ${data.scheme_name}`}
                            className={`px-2.5 py-1 text-xs font-medium rounded-md transition ${
                                isSelected
                                    ? 'bg-blue-600 text-white'
                                    : 'bg-gray-100 dark:bg-gray-700 text-gray-800 dark:text-gray-200 hover:bg-blue-600 hover:text-white'
                            }`}
                        >
                            {isSelected ? 'Selected' : 'Inspect'}
                        </button>
                        <button
                            type="button"
                            onClick={() => handleAddToXray(data.scheme_code)}
                            aria-label={`Add ${data.scheme_name} to X-Ray`}
                            className="px-2 py-1 text-xs font-medium rounded-md border border-indigo-200 dark:border-indigo-700 text-indigo-700 dark:text-indigo-300 bg-indigo-50/70 dark:bg-indigo-950/30 hover:bg-indigo-100 dark:hover:bg-indigo-900/50 transition"
                        >
                            Add to X-Ray
                        </button>
                    </div>
                );
            },
        },
    ], [selectedCode, handleAddToXray]);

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

            {/* Tab Switcher */}
            <div
                role="tablist"
                aria-label="Mutual Funds Views"
                className="inline-flex rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 p-1 gap-1"
            >
                <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'explorer'}
                    onClick={() => setActiveTab('explorer')}
                    className={`px-4 py-1.5 text-xs font-semibold rounded-md transition-colors ${
                        activeTab === 'explorer'
                            ? 'bg-blue-600 text-white'
                            : 'text-gray-700 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700'
                    }`}
                >
                    Schemes Explorer
                </button>
                <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'xray'}
                    data-testid="mf-xray-tab"
                    onClick={() => setActiveTab('xray')}
                    className={`inline-flex items-center gap-1.5 px-4 py-1.5 text-xs font-semibold rounded-md transition-colors ${
                        activeTab === 'xray'
                            ? 'bg-blue-600 text-white'
                            : 'text-gray-700 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700'
                    }`}
                >
                    <Layers className="w-3.5 h-3.5" />
                    <span>Portfolio X-Ray &amp; TER Audit</span>
                </button>
            </div>

            {activeTab === 'xray' ? (
                <section
                    data-testid="mf-xray-tab-panel"
                    aria-label="Portfolio X-Ray & TER Audit"
                    className="space-y-6"
                >
                    {/* X-Ray Controls Card */}
                    <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-5">
                        <div className="flex flex-wrap items-center justify-between gap-3">
                            <div>
                                <h2 className="text-base font-semibold text-gray-900 dark:text-white flex items-center gap-2">
                                    <PieChart className="w-5 h-5 text-blue-500" />
                                    <span>Portfolio X-Ray &amp; TER Audit</span>
                                    <MetricHelp metric="mf_xray_overlap" />
                                    <MetricHelp metric="ter_drag_10y" />
                                </h2>
                                <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                                    Look through mutual funds + direct equities for true stock concentration, sector exposure, scheme overlap, and Regular-vs-Direct TER drag.
                                </p>
                            </div>
                            <button
                                type="button"
                                onClick={handleRunPortfolioXray}
                                disabled={loadingXray}
                                data-testid="run-portfolio-xray-btn"
                                className="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white disabled:opacity-50 transition-colors"
                            >
                                <RefreshCw className={`w-3.5 h-3.5 ${loadingXray ? 'animate-spin' : ''}`} />
                                <span>{loadingXray ? 'Running X-Ray...' : 'Run Saved Portfolio X-Ray'}</span>
                            </button>
                        </div>

                        <form onSubmit={handleRunCustomXray} className="space-y-4 pt-3 border-t border-gray-100 dark:border-gray-700">
                            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
                                {/* Direct Equities Inputs */}
                                <div className="space-y-2">
                                    <div className="flex items-center justify-between">
                                        <span className="text-xs font-semibold text-gray-700 dark:text-gray-300">
                                            Direct Equities (Symbol &amp; Value ₹)
                                        </span>
                                        <button
                                            type="button"
                                            onClick={() =>
                                                setCustomEquities((prev) => [...prev, { symbol: '', value_inr: '' }])
                                            }
                                            className="inline-flex items-center gap-1 text-xs text-blue-600 dark:text-blue-400 hover:underline"
                                        >
                                            <Plus className="w-3 h-3" /> Add Equity
                                        </button>
                                    </div>
                                    {customEquities.map((row, idx) => (
                                        <div key={`eq-${idx}`} className="flex items-center gap-2">
                                            <input
                                                type="text"
                                                aria-label={`Direct Equity Symbol ${idx + 1}`}
                                                value={row.symbol}
                                                onChange={(e) =>
                                                    setCustomEquities((prev) =>
                                                        prev.map((item, i) =>
                                                            i === idx ? { ...item, symbol: e.target.value } : item
                                                        )
                                                    )
                                                }
                                                placeholder="e.g. HDFCBANK"
                                                className="flex-1 px-2.5 py-1.5 text-xs border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white"
                                            />
                                            <input
                                                type="number"
                                                min="0"
                                                aria-label={`Direct Equity Value ${idx + 1}`}
                                                value={row.value_inr}
                                                onChange={(e) =>
                                                    setCustomEquities((prev) =>
                                                        prev.map((item, i) =>
                                                            i === idx ? { ...item, value_inr: e.target.value } : item
                                                        )
                                                    )
                                                }
                                                placeholder="Value ₹"
                                                className="w-32 px-2.5 py-1.5 text-xs border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white font-mono"
                                            />
                                            <button
                                                type="button"
                                                aria-label={`Remove Equity ${idx + 1}`}
                                                onClick={() =>
                                                    setCustomEquities((prev) => prev.filter((_, i) => i !== idx))
                                                }
                                                className="p-1.5 text-gray-400 hover:text-red-500"
                                            >
                                                <Trash2 className="w-3.5 h-3.5" />
                                            </button>
                                        </div>
                                    ))}
                                </div>

                                {/* Mutual Funds Inputs */}
                                <div className="space-y-2">
                                    <div className="flex items-center justify-between">
                                        <span className="text-xs font-semibold text-gray-700 dark:text-gray-300">
                                            Mutual Funds (AMFI Scheme Code &amp; Value ₹)
                                        </span>
                                        <button
                                            type="button"
                                            onClick={() =>
                                                setCustomFunds((prev) => [...prev, { scheme_code: '', value_inr: '' }])
                                            }
                                            className="inline-flex items-center gap-1 text-xs text-blue-600 dark:text-blue-400 hover:underline"
                                        >
                                            <Plus className="w-3 h-3" /> Add Fund
                                        </button>
                                    </div>
                                    {customFunds.map((row, idx) => (
                                        <div key={`mf-${idx}`} className="flex items-center gap-2">
                                            <input
                                                type="text"
                                                aria-label={`Mutual Fund Scheme Code ${idx + 1}`}
                                                value={row.scheme_code}
                                                onChange={(e) =>
                                                    setCustomFunds((prev) =>
                                                        prev.map((item, i) =>
                                                            i === idx ? { ...item, scheme_code: e.target.value } : item
                                                        )
                                                    )
                                                }
                                                placeholder="e.g. 122639"
                                                className="flex-1 px-2.5 py-1.5 text-xs border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white font-mono"
                                            />
                                            <input
                                                type="number"
                                                min="0"
                                                aria-label={`Mutual Fund Value ${idx + 1}`}
                                                value={row.value_inr}
                                                onChange={(e) =>
                                                    setCustomFunds((prev) =>
                                                        prev.map((item, i) =>
                                                            i === idx ? { ...item, value_inr: e.target.value } : item
                                                        )
                                                    )
                                                }
                                                placeholder="Value ₹"
                                                className="w-32 px-2.5 py-1.5 text-xs border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white font-mono"
                                            />
                                            <button
                                                type="button"
                                                aria-label={`Remove Fund ${idx + 1}`}
                                                onClick={() =>
                                                    setCustomFunds((prev) => prev.filter((_, i) => i !== idx))
                                                }
                                                className="p-1.5 text-gray-400 hover:text-red-500"
                                            >
                                                <Trash2 className="w-3.5 h-3.5" />
                                            </button>
                                        </div>
                                    ))}
                                </div>
                            </div>

                            <div className="flex flex-wrap items-end justify-between gap-3">
                                <div className="w-44">
                                    <label
                                        htmlFor="xray-expected-cagr"
                                        className="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1"
                                    >
                                        Expected CAGR (%) for 10Y TER Drag
                                    </label>
                                    <input
                                        id="xray-expected-cagr"
                                        type="number"
                                        step="0.5"
                                        min="1"
                                        max="30"
                                        value={expectedCagr}
                                        onChange={(e) => setExpectedCagr(e.target.value)}
                                        className="w-full px-2.5 py-1.5 text-xs border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white font-mono"
                                    />
                                </div>
                                <button
                                    type="submit"
                                    disabled={loadingXray}
                                    data-testid="run-custom-xray-btn"
                                    className="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold rounded-lg bg-blue-600 hover:bg-blue-700 text-white disabled:opacity-50 transition-colors"
                                >
                                    <Layers className="w-3.5 h-3.5" />
                                    <span>Run Custom X-Ray</span>
                                </button>
                            </div>
                        </form>
                    </div>

                    {xrayError && (
                        <div
                            data-testid="mf-xray-error"
                            className="p-4 rounded-xl bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 text-xs flex flex-wrap items-center justify-between gap-2"
                        >
                            <div className="flex items-center gap-2">
                                <AlertCircle className="w-4 h-4 shrink-0" />
                                <span>{xrayError}</span>
                            </div>
                            <button
                                type="button"
                                onClick={handleRunPortfolioXray}
                                className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-red-600 hover:bg-red-700 text-white font-semibold transition-colors"
                            >
                                <RefreshCw className="w-3 h-3" />
                                Retry
                            </button>
                        </div>
                    )}

                    {xrayResult && (
                        <div data-testid="mf-xray-results" className="space-y-6">
                            {/* Warnings */}
                            {xrayResult.warnings.length > 0 && (
                                <div
                                    data-testid="mf-xray-warnings"
                                    className="p-3.5 rounded-xl bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-300 text-xs space-y-1"
                                >
                                    <div className="font-semibold flex items-center gap-1.5">
                                        <AlertTriangle className="w-4 h-4 shrink-0" />
                                        <span>X-Ray Notes &amp; Warnings</span>
                                    </div>
                                    <ul className="list-disc pl-5 space-y-0.5">
                                        {xrayResult.warnings.map((w, idx) => (
                                            <li key={idx}>{w}</li>
                                        ))}
                                    </ul>
                                </div>
                            )}

                            {/* Summary KPIs + 10Y Direct Savings Highlight */}
                            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
                                <MetricCard
                                    title="Total Combined Value"
                                    value={formatCurrency(xrayResult.total_value_inr, 'INR')}
                                    icon={IndianRupee}
                                />
                                <MetricCard
                                    title="Direct Equities"
                                    value={formatCurrency(xrayResult.direct_equity_value_inr, 'INR')}
                                    icon={TrendingUp}
                                />
                                <MetricCard
                                    title="Mutual Funds"
                                    value={formatCurrency(xrayResult.mutual_fund_value_inr, 'INR')}
                                    icon={Landmark}
                                />
                                <div
                                    data-testid="ter-savings-highlight"
                                    className="rounded-xl border border-emerald-200 dark:border-emerald-800 bg-emerald-50/70 dark:bg-emerald-950/30 p-4 flex flex-col justify-between"
                                >
                                    <div className="flex items-center justify-between gap-1 text-xs font-semibold text-emerald-800 dark:text-emerald-300">
                                        <span>10Y Direct Plan Savings</span>
                                        <MetricHelp metric="ter_drag_10y" align="right" />
                                    </div>
                                    <div className="text-xl font-bold font-mono tabular-nums text-emerald-900 dark:text-emerald-200 mt-1">
                                        {formatCurrency(xrayResult.ter_audit.total_10y_compounded_savings_inr, 'INR')}
                                    </div>
                                    <div className="text-[11px] text-emerald-700 dark:text-emerald-400 mt-1">
                                        Annual drag: {formatCurrency(xrayResult.ter_audit.total_annual_ter_drag_inr, 'INR')} · {xrayResult.ter_audit.regular_plan_count} Regular plan(s)
                                    </div>
                                </div>
                            </div>

                            {/* Look-Through Top Holdings */}
                            <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-3">
                                <h3 className="text-sm font-semibold text-gray-900 dark:text-white">
                                    Look-Through Top Holdings ({xrayResult.lookthrough_holdings.length})
                                </h3>
                                <div className="overflow-x-auto">
                                    <table className="w-full text-xs text-left tabular-nums">
                                        <thead className="bg-gray-50 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                                            <tr>
                                                <th className="py-2 px-3">Stock / Holding</th>
                                                <th className="py-2 px-3">Sector</th>
                                                <th className="py-2 px-3 text-right">Direct (₹)</th>
                                                <th className="py-2 px-3 text-right">Via MFs (₹)</th>
                                                <th className="py-2 px-3 text-right">Total (₹)</th>
                                                <th className="py-2 px-3 text-right">Weight</th>
                                                <th className="py-2 px-3">Sources</th>
                                            </tr>
                                        </thead>
                                        <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                                            {xrayResult.lookthrough_holdings.slice(0, 20).map((h, idx) => (
                                                <tr key={`${h.isin ?? h.name}-${idx}`} className="hover:bg-gray-50 dark:hover:bg-gray-700/40">
                                                    <td className="py-2 px-3">
                                                        <div className="font-medium text-gray-900 dark:text-white">{h.name}</div>
                                                        <div className="font-mono text-[10px] text-gray-500 dark:text-gray-400">{h.isin ?? MISSING}</div>
                                                    </td>
                                                    <td className="py-2 px-3 text-gray-600 dark:text-gray-300">{h.sector}</td>
                                                    <td className="py-2 px-3 text-right font-mono">{formatCurrency(h.direct_value_inr, 'INR')}</td>
                                                    <td className="py-2 px-3 text-right font-mono">{formatCurrency(h.mf_value_inr, 'INR')}</td>
                                                    <td className="py-2 px-3 text-right font-mono font-semibold">{formatCurrency(h.total_value_inr, 'INR')}</td>
                                                    <td className="py-2 px-3 text-right font-mono font-semibold text-blue-600 dark:text-blue-400">
                                                        {formatDirectPercent(h.total_weight_pct)}
                                                    </td>
                                                    <td className="py-2 px-3 text-gray-500 dark:text-gray-400">
                                                        {(h.sources ?? []).map(formatXraySource).join(', ') || MISSING}
                                                    </td>
                                                </tr>
                                            ))}
                                        </tbody>
                                    </table>
                                </div>
                            </div>

                            {/* Sector Exposure & Fund Overlap Matrix */}
                            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                                {/* Sector Exposure */}
                                <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-3">
                                    <h3 className="text-sm font-semibold text-gray-900 dark:text-white">
                                        True Sector Exposure
                                    </h3>
                                    <div className="space-y-2.5">
                                        {xrayResult.sector_exposure.map((sec) => (
                                            <div key={sec.sector} className="space-y-1">
                                                <div className="flex items-center justify-between text-xs">
                                                    <span className="font-medium text-gray-800 dark:text-gray-200">{sec.sector}</span>
                                                    <span className="font-mono text-gray-600 dark:text-gray-300">
                                                        {formatCurrency(sec.value_inr, 'INR')} ({isFiniteNum(sec.weight_pct) ? `${sec.weight_pct.toFixed(1)}%` : 'N/A'})
                                                    </span>
                                                </div>
                                                <div className="h-2 rounded-full bg-gray-100 dark:bg-gray-700 overflow-hidden">
                                                    {isFiniteNum(sec.weight_pct) && (
                                                        <div
                                                            className="h-full bg-blue-600 rounded-full"
                                                            style={{ width: `${Math.min(100, Math.max(2, sec.weight_pct))}%` }}
                                                        />
                                                    )}
                                                </div>
                                            </div>
                                        ))}
                                    </div>
                                </div>

                                {/* Fund Overlap Matrix */}
                                <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-3">
                                    <h3 className="text-sm font-semibold text-gray-900 dark:text-white flex items-center gap-1.5">
                                        <span>Fund Overlap Matrix</span>
                                        <MetricHelp metric="mf_xray_overlap" />
                                    </h3>
                                    {xrayResult.overlap_matrix.length === 0 ? (
                                        <p className="text-xs text-gray-500 dark:text-gray-400">
                                            Add at least two mutual funds to inspect pairwise stock overlap.
                                        </p>
                                    ) : (
                                        <div className="overflow-x-auto">
                                            <table className="w-full text-xs text-left tabular-nums">
                                                <thead className="bg-gray-50 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                                                    <tr>
                                                        <th className="py-2 px-2.5">Scheme Pair</th>
                                                        <th className="py-2 px-2.5 text-right">Common</th>
                                                        <th className="py-2 px-2.5 text-right">Overlap %</th>
                                                    </tr>
                                                </thead>
                                                <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                                                    {xrayResult.overlap_matrix.map((pair, idx) => {
                                                        const commonCount = Array.isArray(pair.common_holdings)
                                                            ? pair.common_holdings.length
                                                            : isFiniteNum(pair.common_holdings)
                                                            ? pair.common_holdings
                                                            : 0;
                                                        const ovPct = isFiniteNum(pair.overlap_pct) ? pair.overlap_pct : null;
                                                        return (
                                                            <tr key={`${pair.scheme_a}-${pair.scheme_b}-${idx}`}>
                                                                <td className="py-2 px-2.5 text-gray-800 dark:text-gray-200">
                                                                    <span className="font-medium">{pair.scheme_a_name || pair.scheme_a}</span>
                                                                    <span className="text-gray-400 mx-1">↔</span>
                                                                    <span className="font-medium">{pair.scheme_b_name || pair.scheme_b}</span>
                                                                </td>
                                                                <td className="py-2 px-2.5 text-right font-mono">{commonCount}</td>
                                                                <td className="py-2 px-2.5 text-right font-mono font-semibold">
                                                                    <span
                                                                        className={`px-2 py-0.5 rounded-full ${
                                                                            ovPct !== null && ovPct >= 50
                                                                                ? 'bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300'
                                                                                : ovPct !== null && ovPct >= 25
                                                                                ? 'bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300'
                                                                                : 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300'
                                                                        }`}
                                                                    >
                                                                        {ovPct !== null ? `${ovPct.toFixed(1)}%` : 'N/A'}
                                                                    </span>
                                                                </td>
                                                            </tr>
                                                        );
                                                    })}
                                                </tbody>
                                            </table>
                                        </div>
                                    )}
                                </div>
                            </div>

                            {/* TER Audit Breakdown */}
                            {xrayResult.ter_audit.schemes.length > 0 && (
                                <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-3">
                                    <h3 className="text-sm font-semibold text-gray-900 dark:text-white flex items-center gap-1.5">
                                        <span>Regular vs. Direct TER Audit</span>
                                        <MetricHelp metric="ter_drag_10y" />
                                    </h3>
                                    <div className="overflow-x-auto">
                                        <table className="w-full text-xs text-left tabular-nums">
                                            <thead className="bg-gray-50 dark:bg-gray-900 text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                                                <tr>
                                                    <th className="py-2 px-3">Scheme</th>
                                                    <th className="py-2 px-3">Plan</th>
                                                    <th className="py-2 px-3 text-right">Value (₹)</th>
                                                    <th className="py-2 px-3 text-right">Regular TER</th>
                                                    <th className="py-2 px-3 text-right">Direct TER</th>
                                                    <th className="py-2 px-3 text-right">Annual Drag</th>
                                                    <th className="py-2 px-3 text-right">10Y Savings</th>
                                                </tr>
                                            </thead>
                                            <tbody className="divide-y divide-gray-200 dark:divide-gray-700 font-mono">
                                                {xrayResult.ter_audit.schemes.map((s, idx) => (
                                                    <tr key={`${s.scheme_code ?? s.isin ?? 'scheme'}-${idx}`}>
                                                        <td className="py-2 px-3 font-sans">
                                                            <div className="font-medium text-gray-900 dark:text-white">
                                                                {s.scheme_name ?? s.scheme_code ?? s.isin ?? MISSING}
                                                            </div>
                                                            <div className="font-mono text-[10px] text-gray-500 dark:text-gray-400">
                                                                {s.scheme_code ?? s.isin ?? MISSING}
                                                                {s.paired_scheme_code ? ` · Direct: ${s.paired_scheme_code}` : ''}
                                                            </div>
                                                        </td>
                                                        <td className="py-2 px-3 font-sans capitalize">{s.plan_type ?? MISSING}</td>
                                                        <td className="py-2 px-3 text-right">{formatCurrency(s.value_inr, 'INR')}</td>
                                                        <td className="py-2 px-3 text-right">
                                                            {formatDirectPercent(s.regular_ter_pct ?? s.current_ter_pct)}
                                                        </td>
                                                        <td className="py-2 px-3 text-right">
                                                            {formatDirectPercent(s.direct_ter_pct)}
                                                        </td>
                                                        <td className="py-2 px-3 text-right text-amber-600 dark:text-amber-400">
                                                            {formatCurrency(s.annual_drag_inr, 'INR')}
                                                        </td>
                                                        <td className="py-2 px-3 text-right font-semibold text-emerald-600 dark:text-emerald-400">
                                                            {formatCurrency(s.ten_year_compounded_savings_inr, 'INR')}
                                                        </td>
                                                    </tr>
                                                ))}
                                            </tbody>
                                        </table>
                                    </div>
                                </div>
                            )}
                        </div>
                    )}
                </section>
            ) : (
                <>
            {/* Industry Monthly AUM (AMFI) Summary Panel */}
            <section
                aria-label="Industry Monthly AUM (AMFI)"
                data-testid="amfi-monthly-aum-panel"
                className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-5 space-y-4"
            >
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <div>
                        <h2 className="text-sm font-bold text-gray-900 dark:text-white uppercase tracking-wider">
                            Industry Monthly AUM (AMFI)
                        </h2>
                        <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                            Reporting Month: {aumData?.as_of ?? MISSING}
                            {aumData?.data_status ? ` · Status: ${aumData.data_status}` : ''}
                        </p>
                    </div>
                    <button
                        type="button"
                        onClick={loadMonthlyAum}
                        disabled={loadingAum}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-lg border border-gray-300 dark:border-gray-600 text-gray-700 dark:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-700 disabled:opacity-50"
                    >
                        <RefreshCw className={`w-3.5 h-3.5 ${loadingAum ? 'animate-spin' : ''}`} />
                        <span>Refresh AUM</span>
                    </button>
                </div>

                {aumError ? (
                    <div
                        data-testid="mf-aum-error"
                        className="p-3 rounded-lg bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 text-xs flex items-center justify-between gap-2"
                    >
                        <div className="flex items-center gap-2">
                            <AlertCircle className="w-4 h-4 shrink-0" />
                            <span>{aumError}</span>
                        </div>
                        <button
                            type="button"
                            onClick={loadMonthlyAum}
                            className="px-2.5 py-1 rounded bg-red-600 hover:bg-red-700 text-white font-semibold"
                        >
                            Retry
                        </button>
                    </div>
                ) : (
                    <>
                        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
                            <MetricCard
                                title="Total Industry AUM"
                                value={formatAumCr(computedTotalAumCr)}
                                icon={IndianRupee}
                                loading={loadingAum}
                            />
                            <MetricCard
                                title="Monthly Net Flow"
                                value={formatAumCr(computedTotalNetFlowCr)}
                                icon={TrendingUp}
                                loading={loadingAum}
                            />
                            <MetricCard
                                title="AMFI Categories Tracked"
                                value={
                                    loadingAum
                                        ? '...'
                                        : latestAumRows.length > 0
                                        ? String(latestAumRows.length)
                                        : 'N/A'
                                }
                                icon={Landmark}
                                loading={loadingAum}
                            />
                        </div>

                        {!loadingAum && latestAumRows.length > 0 && (
                            <div className="overflow-x-auto max-h-56 border border-gray-200 dark:border-gray-700 rounded-lg">
                                <table className="w-full text-xs text-left tabular-nums">
                                    <thead className="bg-gray-50 dark:bg-gray-900 text-gray-500 dark:text-gray-400 font-mono border-b border-gray-200 dark:border-gray-700 sticky top-0">
                                        <tr>
                                            <th className="py-2 px-3">Category</th>
                                            <th className="py-2 px-3 text-right">AUM (₹ Cr)</th>
                                            <th className="py-2 px-3 text-right">Net Flow (₹ Cr)</th>
                                            <th className="py-2 px-3 text-right">Folios</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-gray-200 dark:divide-gray-700 font-mono">
                                        {latestAumRows.slice(0, 10).map((row) => {
                                            const aumVal = row.aum_cr;
                                            const flowVal = row.net_flow_cr;
                                            return (
                                                <tr key={`${row.date}-${row.category}`} className="hover:bg-gray-50 dark:hover:bg-gray-700/40">
                                                    <td className="py-2 px-3 font-sans font-medium text-gray-900 dark:text-gray-100">
                                                        {row.category}
                                                    </td>
                                                    <td className="py-2 px-3 text-right text-gray-800 dark:text-gray-200">
                                                        {formatAumCr(aumVal)}
                                                    </td>
                                                    <td
                                                        className={`py-2 px-3 text-right ${
                                                            !isFiniteNum(flowVal)
                                                                ? 'text-gray-500 dark:text-gray-400'
                                                                : flowVal >= 0
                                                                ? 'text-emerald-600 dark:text-emerald-400'
                                                                : 'text-red-600 dark:text-red-400'
                                                        }`}
                                                    >
                                                        {formatAumCr(flowVal)}
                                                    </td>
                                                    <td className="py-2 px-3 text-right text-gray-600 dark:text-gray-300">
                                                        {isFiniteNum(row.folios) ? row.folios.toLocaleString('en-IN') : MISSING}
                                                    </td>
                                                </tr>
                                            );
                                        })}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </>
                )}
            </section>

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
                    Mutual fund data is currently unavailable from the Data Lake. Sync the Data Lake in{' '}
                    <Link href="/dashboard/settings" className="underline font-semibold hover:text-amber-900 dark:hover:text-amber-100">
                        Settings
                    </Link>{' '}
                    to populate AMFI NAV history.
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

                        <div className="flex flex-wrap items-center gap-2">
                            <button
                                type="button"
                                onClick={() => handleAddToXray(selectedCode)}
                                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white transition-colors"
                            >
                                <Layers className="w-3.5 h-3.5" />
                                Add to X-Ray
                            </button>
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
                            className="p-3 rounded-lg bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 text-xs flex flex-wrap items-center justify-between gap-2"
                        >
                            <div className="flex items-center gap-2">
                                <AlertCircle className="w-4 h-4 shrink-0" />
                                <span>{detailError}</span>
                            </div>
                            <button
                                type="button"
                                onClick={() => selectedCode && loadSchemeDetail(selectedCode, lookbackDays)}
                                className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-red-600 hover:bg-red-700 text-white font-semibold transition-colors"
                            >
                                <RefreshCw className="w-3 h-3" />
                                Retry
                            </button>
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
                </>
            )}
        </div>
    );
}
