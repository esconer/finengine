'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { usePortfolioStore, useAnalyticsStore } from '@/lib/store';
import {
    dataApi,
    lakeApi,
    systemApi,
    type BrokerWsStatusResponse,
    type SystemBackupRunResponse,
    type SystemBackupSnapshot,
} from '@/lib/api';
import { DataTable, type DataTableColumn } from '@/components/ui/DataTable';
import type { LakeHealthResponse, LakeSyncProfile, LakeSyncResponse } from '@/types';
import {
    Settings,
    Shield,
    RefreshCw,
    CheckCircle2,
    Server,
    HardDrive,
    Trash2,
    AlertTriangle,
    Database,
    Download,
    Archive,
    Radio,
    ShieldCheck,
    Terminal,
} from 'lucide-react';

type PrimarySource = 'bfinance' | 'yfinance';

interface CacheClearResult {
    cleared: Record<string, number>;
    total_rows_cleared: number;
    portfolio_preserved: boolean;
}

interface DatasetHealthRow {
    dataset: string;
    status: string;
    rows: number | null;
    latest_date: string | null;
}

const SOURCE_META: Record<PrimarySource, { label: string; blurb: string }> = {
    bfinance: {
        label: 'bfinance (Recommended)',
        blurb: 'Fast quotes, 10-13Y Ind AS statements, Indian market depth',
    },
    yfinance: {
        label: 'yfinance',
        blurb: 'Yahoo Finance feed — global coverage, .NS/.BO auto-suffix',
    },
};

const SYNC_PROFILES: Array<{ value: LakeSyncProfile; label: string }> = [
    { value: 'core_longterm', label: 'Core Long-Term (Equities + MF + Macro)' },
    { value: 'core_no_fo', label: 'Core Without F&O' },
    { value: 'full', label: 'Full Lake (Includes F&O Derivatives)' },
];

const MISSING = '\u2014';

function formatBackupSize(snapshot: SystemBackupSnapshot): string {
    if (typeof snapshot.size_bytes === 'number' && Number.isFinite(snapshot.size_bytes) && snapshot.size_bytes >= 0) {
        if (snapshot.size_bytes < 1024) {
            return `${snapshot.size_bytes.toLocaleString('en-IN')} B`;
        }
        if (snapshot.size_bytes < 1024 * 1024) {
            return `${(snapshot.size_bytes / 1024).toFixed(1)} KB`;
        }
        return `${(snapshot.size_bytes / (1024 * 1024)).toFixed(2)} MB`;
    }
    if (typeof snapshot.size_mb === 'number' && Number.isFinite(snapshot.size_mb) && snapshot.size_mb >= 0) {
        return `${snapshot.size_mb.toFixed(2)} MB`;
    }
    if (typeof snapshot.size_kb === 'number' && Number.isFinite(snapshot.size_kb) && snapshot.size_kb >= 0) {
        return `${snapshot.size_kb.toFixed(1)} KB`;
    }
    return MISSING;
}

function formatBackupTimestamp(snapshot: SystemBackupSnapshot): string {
    return snapshot.created_at ?? snapshot.timestamp ?? snapshot.modified_at ?? MISSING;
}

function formatBackupIntegrity(snapshot: SystemBackupSnapshot): { label: string; className: string } {
    if (snapshot.integrity_ok === true || snapshot.integrity === true) {
        return {
            label: 'Verified',
            className: 'bg-emerald-950/60 text-emerald-300 border-emerald-800/70',
        };
    }
    if (snapshot.integrity_ok === false || snapshot.integrity === false) {
        return {
            label: 'Failed',
            className: 'bg-red-950/60 text-red-300 border-red-800/70',
        };
    }
    const raw = (
        typeof snapshot.integrity_status === 'string'
            ? snapshot.integrity_status
            : typeof snapshot.integrity === 'string'
            ? snapshot.integrity
            : ''
    ).trim();
    if (!raw) {
        return {
            label: 'Unchecked',
            className: 'bg-slate-800 text-slate-300 border-slate-700',
        };
    }
    const lower = raw.toLowerCase();
    if (lower === 'ok' || lower === 'valid' || lower === 'passed' || lower === 'verified') {
        return {
            label: raw.toUpperCase() === 'OK' ? 'OK' : raw,
            className: 'bg-emerald-950/60 text-emerald-300 border-emerald-800/70',
        };
    }
    if (lower === 'failed' || lower === 'corrupt' || lower === 'error') {
        return {
            label: raw,
            className: 'bg-red-950/60 text-red-300 border-red-800/70',
        };
    }
    return {
        label: raw,
        className: 'bg-amber-950/60 text-amber-300 border-amber-800/70',
    };
}

function formatLakeStatusBadge(status: LakeHealthResponse['data_status']): {
    label: string;
    className: string;
} {
    switch (status) {
        case 'available':
            return {
                label: 'Available',
                className: 'bg-emerald-950/60 text-emerald-300 border-emerald-800/70',
            };
        case 'partial':
            return {
                label: 'Partial',
                className: 'bg-amber-950/60 text-amber-300 border-amber-800/70',
            };
        case 'unavailable':
        default:
            return {
                label: 'Unavailable',
                className: 'bg-red-950/60 text-red-300 border-red-800/70',
            };
    }
}

export default function SettingsPage() {
    const { fetchPortfolio } = usePortfolioStore();
    const isMountedRef = useRef<boolean>(true);
    const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const cacheTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

    useEffect(() => {
        isMountedRef.current = true;
        return () => {
            isMountedRef.current = false;
            if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
            if (cacheTimerRef.current) clearTimeout(cacheTimerRef.current);
        };
    }, []);

    const [primarySource, setPrimarySource] = useState<PrimarySource>('bfinance');
    const [savedSource, setSavedSource] = useState<PrimarySource | null>(null);
    const [isSaving, setIsSaving] = useState(false);
    const [saveSuccess, setSaveSuccess] = useState(false);
    const [saveError, setSaveError] = useState<string | null>(null);
    const [isClearingCache, setIsClearingCache] = useState(false);
    const [cacheMessage, setCacheMessage] = useState<string | null>(null);
    const [cacheClearedSummary, setCacheClearedSummary] = useState<CacheClearResult | null>(null);

    // Data Lake Health & Sync state
    const [lakeHealth, setLakeHealth] = useState<LakeHealthResponse | null>(null);
    const [lakeLoading, setLakeLoading] = useState<boolean>(true);
    const [lakeError, setLakeError] = useState<string | null>(null);
    const [syncProfile, setSyncProfile] = useState<LakeSyncProfile>('core_longterm');
    const [isSyncing, setIsSyncing] = useState<boolean>(false);
    const [syncResult, setSyncResult] = useState<LakeSyncResponse | null>(null);
    const [syncError, setSyncError] = useState<string | null>(null);

    // Local SQLite Backups & Optional Broker WebSocket Status state
    const [backups, setBackups] = useState<SystemBackupSnapshot[]>([]);
    const [backupDir, setBackupDir] = useState<string | null>(null);
    const [backupsLoading, setBackupsLoading] = useState<boolean>(false);
    const [backupsError, setBackupsError] = useState<string | null>(null);
    const [isCreatingBackup, setIsCreatingBackup] = useState<boolean>(false);
    const [backupCreateResult, setBackupCreateResult] = useState<SystemBackupRunResponse | null>(null);
    const [backupCreateError, setBackupCreateError] = useState<string | null>(null);

    const [brokerWsStatus, setBrokerWsStatus] = useState<BrokerWsStatusResponse | null>(null);
    const [brokerWsLoading, setBrokerWsLoading] = useState<boolean>(false);
    const [brokerWsError, setBrokerWsError] = useState<string | null>(null);

    // Only the primary data-source preference is persisted (backend
    // PUT /data/config accepts primary_source|cache_ttl_minutes|enable_cache).
    // No placebo controls: nothing else is offered until a real backend key exists.
    const dirty = savedSource === null || primarySource !== savedSource;

    const loadLakeHealth = useCallback(async () => {
        if (!isMountedRef.current) return;
        setLakeLoading(true);
        setLakeError(null);
        try {
            const health = await lakeApi.getHealth();
            if (!isMountedRef.current) return;
            setLakeHealth(health);
        } catch (err) {
            if (!isMountedRef.current) return;
            setLakeHealth(null);
            setLakeError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Could not reach the Data Lake health endpoint.'
            );
        } finally {
            if (isMountedRef.current) {
                setLakeLoading(false);
            }
        }
    }, []);

    const loadLocalOps = useCallback(async () => {
        if (!isMountedRef.current) return;
        const canLoadBackups = typeof systemApi?.getBackups === 'function';
        const canLoadBrokerWs = typeof systemApi?.getBrokerWsStatus === 'function';
        if (!canLoadBackups && !canLoadBrokerWs) {
            return;
        }

        if (canLoadBackups) {
            setBackupsLoading(true);
            setBackupsError(null);
        }
        if (canLoadBrokerWs) {
            setBrokerWsLoading(true);
            setBrokerWsError(null);
        }

        const [backupsRes, wsRes] = await Promise.allSettled([
            canLoadBackups ? systemApi.getBackups() : Promise.resolve(null),
            canLoadBrokerWs ? systemApi.getBrokerWsStatus() : Promise.resolve(null),
        ]);

        if (!isMountedRef.current) return;

        if (canLoadBackups) {
            if (backupsRes.status === 'fulfilled' && backupsRes.value) {
                const list =
                    backupsRes.value.backups ??
                    backupsRes.value.snapshots ??
                    backupsRes.value.items ??
                    [];
                setBackups(Array.isArray(list) ? list : []);
                setBackupDir(backupsRes.value.backup_dir ?? null);
            } else if (backupsRes.status === 'rejected') {
                setBackups([]);
                setBackupsError(
                    backupsRes.reason instanceof Error && backupsRes.reason.message
                        ? backupsRes.reason.message
                        : 'Could not load SQLite backup snapshots.'
                );
            }
            setBackupsLoading(false);
        }

        if (canLoadBrokerWs) {
            if (wsRes.status === 'fulfilled' && wsRes.value) {
                setBrokerWsStatus(wsRes.value);
            } else if (wsRes.status === 'rejected') {
                setBrokerWsStatus(null);
                setBrokerWsError(
                    wsRes.reason instanceof Error && wsRes.reason.message
                        ? wsRes.reason.message
                        : 'Could not reach the Broker WebSocket status endpoint.'
                );
            }
            setBrokerWsLoading(false);
        }
    }, []);

    // Load the persisted primary source, live lake health, and local ops status
    useEffect(() => {
        let cancelled = false;
        dataApi.getConfig()
            .then((cfg) => {
                if (!cancelled && cfg?.primary_source) {
                    setPrimarySource(cfg.primary_source);
                    setSavedSource(cfg.primary_source);
                }
            })
            .catch(() => {
                /* keep default bfinance on failure — backend falls back identically */
            });

        void loadLakeHealth();
        void loadLocalOps();

        return () => { cancelled = true; };
    }, [loadLakeHealth, loadLocalOps]);

    const fallbackChain =
        primarySource === 'bfinance'
            ? 'bfinance → yfinance → Alpha Vantage (last resort)'
            : 'yfinance → bfinance → Alpha Vantage (last resort)';

    const handleSavePreferences = async (e: React.FormEvent) => {
        e.preventDefault();
        setIsSaving(true);
        setSaveSuccess(false);
        setSaveError(null);

        try {
            // Persist the data-source preference; the backend cascade honors
            // it on every subsequent fetch (no restart needed).
            await dataApi.updateConfig({ primary_source: primarySource });
            setSavedSource(primarySource);
            setSaveSuccess(true);
            if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
            saveTimerRef.current = setTimeout(() => {
                saveTimerRef.current = null;
                setSaveSuccess(false);
            }, 3000);
        } catch (err) {
            // Keep the error until the next save — validation text must stay readable
            setSaveError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Could not save the data-source preference. Is the backend running?'
            );
        } finally {
            setIsSaving(false);
        }
    };

    const handleClearCache = async () => {
        const confirmed = window.confirm(
            'Purge all cached market data (price history, analytics, fetch logs, NSE microstructure)?\n\n' +
            'Fresh data will be pulled from the configured vendor chain on next use.\n' +
            'Your portfolio holdings (tickers, quantities, avg buy prices) are NOT affected.'
        );
        if (!confirmed) return;

        setIsClearingCache(true);
        setCacheMessage(null);
        setCacheClearedSummary(null);
        try {
            const result = await dataApi.clearCache();
            setCacheClearedSummary(result);
            setCacheMessage(
                `Cleared ${result.total_rows_cleared.toLocaleString('en-IN')} cached rows. ` +
                'Portfolio holdings preserved.'
            );
            // Invalidate analytics cache and refresh live views so stale numbers vanish immediately
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            await fetchPortfolio();
            if (cacheTimerRef.current) clearTimeout(cacheTimerRef.current);
            cacheTimerRef.current = setTimeout(() => {
                cacheTimerRef.current = null;
                setCacheMessage(null);
            }, 6000);
        } catch (err) {
            setCacheMessage(
                err instanceof Error && err.message
                    ? err.message
                    : 'Cache purge failed. Is the backend running?'
            );
        } finally {
            setIsClearingCache(false);
        }
    };

    const handleSyncLake = async () => {
        setIsSyncing(true);
        setSyncError(null);
        setSyncResult(null);
        try {
            const res = await lakeApi.sync({ profile: syncProfile });
            setSyncResult(res);
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            await loadLakeHealth();
            try {
                await fetchPortfolio();
            } catch {
                // Non-blocking portfolio refresh after Lake sync
            }
        } catch (err) {
            setSyncError(
                err instanceof Error && err.message
                    ? err.message
                    : 'Data Lake sync failed.'
            );
        } finally {
            if (isMountedRef.current) {
                setIsSyncing(false);
            }
        }
    };

    const handleCreateBackup = async () => {
        if (typeof systemApi?.triggerBackup !== 'function') return;
        setIsCreatingBackup(true);
        setBackupCreateError(null);
        setBackupCreateResult(null);
        try {
            const res = await systemApi.triggerBackup();
            if (!isMountedRef.current) return;
            setBackupCreateResult(res);
            await loadLocalOps();
        } catch (err) {
            if (!isMountedRef.current) return;
            setBackupCreateError(
                err instanceof Error && err.message
                    ? err.message
                    : 'SQLite backup failed. Is the backend running?'
            );
        } finally {
            if (isMountedRef.current) {
                setIsCreatingBackup(false);
            }
        }
    };

    const nonZeroCleared = cacheClearedSummary
        ? Object.entries(cacheClearedSummary.cleared).filter(
            ([key, count]) => key !== 'in_memory_caches' && count > 0
        )
        : [];

    const datasetRows = useMemo<DatasetHealthRow[]>(() => {
        if (!lakeHealth?.datasets) return [];
        return Object.entries(lakeHealth.datasets).map(([dataset, info]) => ({
            dataset,
            status: info.status,
            rows: typeof info.rows === 'number' && Number.isFinite(info.rows) ? info.rows : null,
            latest_date: info.latest_date ?? null,
        }));
    }, [lakeHealth]);

    const datasetColumns = useMemo<DataTableColumn<DatasetHealthRow>[]>(() => [
        {
            accessorKey: 'dataset',
            header: 'Dataset',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs font-medium">{data.dataset}</span>;
            },
        },
        {
            accessorKey: 'status',
            header: 'Status',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-slate-800 text-slate-200 border border-slate-700">
                        {data.status || MISSING}
                    </span>
                );
            },
        },
        {
            accessorKey: 'rows',
            header: 'Rows',
            cell: ({ row }) => {
                const data = row.original;
                return (
                    <span className="font-mono text-xs">
                        {data.rows !== null ? data.rows.toLocaleString('en-IN') : MISSING}
                    </span>
                );
            },
        },
        {
            accessorKey: 'latest_date',
            header: 'Latest Date',
            cell: ({ row }) => {
                const data = row.original;
                return <span className="font-mono text-xs">{data.latest_date ?? MISSING}</span>;
            },
        },
    ], []);

    const statusBadge = lakeHealth ? formatLakeStatusBadge(lakeHealth.data_status) : null;

    return (
        <div className="space-y-8 pb-16 max-w-5xl">
            {/* Header */}
            <div>
                <h1 className="text-2xl font-bold text-gray-900 dark:text-white flex items-center space-x-2">
                    <Settings className="h-7 w-7 text-blue-500" />
                    <span>Terminal Settings & Quantitative Preferences</span>
                </h1>
                <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
                    Configure the primary market data source, inspect Data Lake health, and purge cached vendor data.
                </p>
            </div>

            {saveSuccess && (
                <div className="p-4 bg-emerald-950/40 border border-emerald-800/60 rounded-xl flex items-center space-x-3 text-emerald-300 text-sm">
                    <CheckCircle2 className="h-5 w-5 text-emerald-400 shrink-0" />
                    <span>Data-source preference saved.</span>
                </div>
            )}

            {saveError && (
                <div className="p-4 bg-red-950/40 border border-red-800/60 rounded-xl flex items-center space-x-3 text-red-300 text-sm">
                    <AlertTriangle className="h-5 w-5 text-red-400 shrink-0" />
                    <span>{saveError}</span>
                </div>
            )}

            {cacheMessage && (
                <div className="p-4 bg-blue-950/40 border border-blue-800/60 rounded-xl flex items-start space-x-3 text-blue-300 text-sm">
                    <CheckCircle2 className="h-5 w-5 text-blue-400 shrink-0 mt-0.5" />
                    <div className="space-y-1">
                        <span>{cacheMessage}</span>
                        {cacheClearedSummary && nonZeroCleared.length > 0 && (
                            <p className="text-[11px] text-blue-400/80">
                                {nonZeroCleared.map(([store, count]) => `${store}: ${count.toLocaleString('en-IN')}`).join(' · ')}
                            </p>
                        )}
                    </div>
                </div>
            )}

            <form onSubmit={handleSavePreferences} className="space-y-6">
                {/* Data Sources & Engine Connectivity */}
                <div className="bg-slate-900 border border-slate-800 rounded-xl p-6">
                    <h2 className="text-base font-semibold text-white flex items-center space-x-2 mb-4">
                        <Server className="h-5 w-5 text-amber-400" />
                        <span>Data Feed Architecture & Infrastructure</span>
                    </h2>

                    {/* Primary data source selector */}
                    <div className="mb-6">
                        <label className="block text-xs font-medium text-slate-300 mb-2">
                            Primary Data Source
                        </label>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                            {(Object.keys(SOURCE_META) as PrimarySource[]).map((source) => {
                                const selected = primarySource === source;
                                return (
                                    <button
                                        key={source}
                                        type="button"
                                        onClick={() => setPrimarySource(source)}
                                        className={`text-left p-4 rounded-lg border transition ${
                                            selected
                                                ? 'border-blue-500 bg-blue-950/40 shadow-lg shadow-blue-900/20'
                                                : 'border-slate-800 bg-slate-950/60 hover:border-slate-600'
                                        }`}
                                    >
                                        <div className="flex items-center justify-between mb-1">
                                            <span className={`text-sm font-medium ${selected ? 'text-blue-300' : 'text-slate-300'}`}>
                                                {SOURCE_META[source].label}
                                            </span>
                                            {selected && (
                                                <span className="flex items-center space-x-1 text-xs text-blue-400">
                                                    <span className="w-2 h-2 rounded-full bg-blue-500 animate-pulse"></span>
                                                    <span>Primary</span>
                                                </span>
                                            )}
                                        </div>
                                        <p className="text-[11px] text-slate-500">{SOURCE_META[source].blurb}</p>
                                    </button>
                                );
                            })}
                        </div>
                        <div className="mt-3 flex items-center space-x-2 text-xs text-slate-400 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2">
                            <HardDrive className="w-4 h-4 text-slate-500 shrink-0" />
                            <span>
                                Fallback chain: <span className="text-slate-200 font-mono">{fallbackChain}</span>
                                {' '}— the other vendor is always the fallback; Alpha Vantage is the last resort.
                            </span>
                        </div>
                        <p className="text-[11px] text-slate-500 mt-2">
                            Applies to price history, live quotes, and fundamentals. Concall audio, audited
                            statements, and screeners remain bfinance-exclusive; USD/INR FX remains yfinance-only.
                        </p>
                    </div>

                    {/* Feed descriptions — status pills removed: no health endpoint backs them */}
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <span className="text-xs font-medium text-slate-300">Market Price Feed</span>
                            <p className="text-[11px] text-slate-500 mt-1">Live & historical daily OHLCV prices</p>
                        </div>

                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <span className="text-xs font-medium text-slate-300">Screener.in Live API</span>
                            <p className="text-[11px] text-slate-500 mt-1">NSE fundamental ratios & quarterly results</p>
                        </div>

                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <span className="text-xs font-medium text-slate-300">NSE Bhavcopy Microstructure</span>
                            <p className="text-[11px] text-slate-500 mt-1">Delivery %, FII/DII institutional cash flows</p>
                        </div>
                    </div>
                </div>

                {/* Save & Cache Controls */}
                <div className="flex flex-col sm:flex-row items-center justify-between gap-4 pt-4 border-t border-slate-800">
                    <div className="flex flex-col items-center sm:items-start gap-1">
                        <button
                            type="button"
                            onClick={handleClearCache}
                            disabled={isClearingCache}
                            className="flex items-center space-x-2 px-4 py-2.5 text-xs font-medium text-red-300 bg-red-950/40 hover:bg-red-950/70 border border-red-900/60 rounded-lg transition disabled:opacity-50"
                        >
                            {isClearingCache ? (
                                <RefreshCw className="w-4 h-4 animate-spin text-red-400" />
                            ) : (
                                <Trash2 className="w-4 h-4" />
                            )}
                            <span>Clear Market Data Cache</span>
                        </button>
                        <p className="text-[11px] text-slate-500 flex items-center gap-1">
                            <Shield className="w-3 h-3" />
                            Portfolio holdings (tickers, quantities, avg buy prices) are never touched.
                        </p>
                    </div>

                    <button
                        type="submit"
                        disabled={isSaving || !dirty}
                        className="flex items-center space-x-2 px-6 py-2.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-500 rounded-lg transition shadow-lg shadow-blue-600/20 disabled:opacity-50"
                    >
                        {isSaving ? (
                            <RefreshCw className="w-4 h-4 animate-spin" />
                        ) : (
                            <CheckCircle2 className="w-4 h-4" />
                        )}
                        <span>Save Data Source Preference</span>
                    </button>
                </div>
            </form>

            {/* Live Data Lake Health & Sync Panel */}
            <section
                aria-label="Data Lake Health and Sync"
                className="bg-slate-900 border border-slate-800 rounded-xl p-6 space-y-5"
            >
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center space-x-2">
                        <Database className="h-5 w-5 text-blue-400" />
                        <h2 className="text-base font-semibold text-white">
                            Data Lake Health &amp; Sync
                        </h2>
                        {statusBadge && (
                            <span
                                data-testid="lake-status-badge"
                                className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium border ${statusBadge.className}`}
                            >
                                {statusBadge.label}
                            </span>
                        )}
                    </div>

                    <button
                        type="button"
                        onClick={loadLakeHealth}
                        disabled={lakeLoading}
                        className="inline-flex items-center space-x-1.5 px-3 py-1.5 text-xs font-medium text-slate-200 bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg transition disabled:opacity-50"
                    >
                        <RefreshCw className={`w-3.5 h-3.5 ${lakeLoading ? 'animate-spin' : ''}`} />
                        <span>Refresh Health</span>
                    </button>
                </div>

                {lakeError && (
                    <div
                        data-testid="lake-health-error"
                        className="p-3 bg-red-950/40 border border-red-800/60 rounded-lg flex items-center space-x-2 text-red-300 text-xs"
                    >
                        <AlertTriangle className="h-4 w-4 text-red-400 shrink-0" />
                        <span>{lakeError}</span>
                    </div>
                )}

                {lakeHealth && (
                    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <p className="text-[11px] text-slate-400">Policy</p>
                            <p className="text-sm font-mono font-medium text-white mt-0.5">
                                {lakeHealth.policy || MISSING}
                            </p>
                        </div>
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <p className="text-[11px] text-slate-400">Contract Version</p>
                            <p className="text-sm font-mono font-medium text-white mt-0.5">
                                {lakeHealth.contract_version ?? MISSING}
                            </p>
                        </div>
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <p className="text-[11px] text-slate-400">Parquet Files</p>
                            <p className="text-sm font-mono font-medium text-white mt-0.5">
                                {typeof lakeHealth.parquet_files === 'number' && Number.isFinite(lakeHealth.parquet_files)
                                    ? lakeHealth.parquet_files.toLocaleString('en-IN')
                                    : MISSING}
                            </p>
                        </div>
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <p className="text-[11px] text-slate-400">Lake As Of</p>
                            <p className="text-sm font-mono font-medium text-white mt-0.5">
                                {lakeHealth.as_of ?? MISSING}
                            </p>
                        </div>
                    </div>
                )}

                {lakeHealth && (
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs text-slate-400">
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <span className="text-slate-500 block mb-0.5">Local Lake Directory</span>
                            <span className="font-mono text-slate-200 break-all">
                                {lakeHealth.has_local ? (lakeHealth.lake_dir ?? MISSING) : 'Not synced locally'}
                            </span>
                        </div>
                        <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                            <span className="text-slate-500 block mb-0.5">Remote Lake URL</span>
                            <span className="font-mono text-slate-200 break-all">
                                {lakeHealth.lake_url ?? MISSING}
                            </span>
                        </div>
                    </div>
                )}

                {/* Sync Controls */}
                <div className="flex flex-col sm:flex-row sm:items-end gap-3 pt-2 border-t border-slate-800">
                    <div className="flex-1">
                        <label
                            htmlFor="lake-sync-profile"
                            className="block text-xs font-medium text-slate-300 mb-1.5"
                        >
                            Sync Profile
                        </label>
                        <select
                            id="lake-sync-profile"
                            value={syncProfile}
                            onChange={(e) => setSyncProfile(e.target.value as LakeSyncProfile)}
                            disabled={isSyncing}
                            className="w-full px-3 py-2 text-xs bg-slate-950 border border-slate-700 rounded-lg text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        >
                            {SYNC_PROFILES.map((opt) => (
                                <option key={opt.value} value={opt.value}>
                                    {opt.label}
                                </option>
                            ))}
                        </select>
                    </div>
                    <button
                        type="button"
                        onClick={handleSyncLake}
                        disabled={isSyncing}
                        className="inline-flex items-center justify-center space-x-2 px-4 py-2 text-xs font-medium text-white bg-blue-600 hover:bg-blue-500 rounded-lg transition disabled:opacity-50"
                    >
                        {isSyncing ? (
                            <RefreshCw className="w-4 h-4 animate-spin" />
                        ) : (
                            <Download className="w-4 h-4" />
                        )}
                        <span>{isSyncing ? 'Syncing Data Lake...' : 'Sync Data Lake'}</span>
                    </button>
                </div>

                {syncError && (
                    <div
                        data-testid="lake-sync-error"
                        className="p-3 bg-red-950/40 border border-red-800/60 rounded-lg flex items-center space-x-2 text-red-300 text-xs"
                    >
                        <AlertTriangle className="h-4 w-4 text-red-400 shrink-0" />
                        <span>{syncError}</span>
                    </div>
                )}

                {syncResult && (
                    <div
                        data-testid="lake-sync-result"
                        className="p-3 bg-emerald-950/40 border border-emerald-800/60 rounded-lg flex items-start space-x-2 text-emerald-300 text-xs"
                    >
                        <CheckCircle2 className="h-4 w-4 text-emerald-400 shrink-0 mt-0.5" />
                        <div>
                            <p className="font-medium">
                                Sync {syncResult.status} ({syncResult.profile}, contract {syncResult.contract_version})
                            </p>
                            <p className="text-emerald-400/80 mt-0.5">
                                Downloaded:{' '}
                                {typeof syncResult.downloaded === 'number' && Number.isFinite(syncResult.downloaded)
                                    ? syncResult.downloaded.toLocaleString('en-IN')
                                    : MISSING}{' '}
                                · Up-to-date skipped:{' '}
                                {typeof syncResult.up_to_date_skipped === 'number' && Number.isFinite(syncResult.up_to_date_skipped)
                                    ? syncResult.up_to_date_skipped.toLocaleString('en-IN')
                                    : MISSING}{' '}
                                · Manifest total:{' '}
                                {typeof syncResult.total_in_manifest === 'number' && Number.isFinite(syncResult.total_in_manifest)
                                    ? syncResult.total_in_manifest.toLocaleString('en-IN')
                                    : MISSING}
                            </p>
                        </div>
                    </div>
                )}

                {/* Datasets Table */}
                {datasetRows.length > 0 && (
                    <DataTable<DatasetHealthRow>
                        title="Lake Datasets"
                        data={datasetRows}
                        columns={datasetColumns}
                        searchable={true}
                        searchablePlaceholder="Filter datasets..."
                    />
                )}
            </section>

            {/* Local SQLite Backups & Broker WebSocket Feed */}
            <section
                aria-label="Local SQLite Backups and Broker WebSocket Feed"
                data-testid="local-ops-section"
                className="bg-slate-900 border border-slate-800 rounded-xl p-6 space-y-6"
            >
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center space-x-2">
                        <Archive className="h-5 w-5 text-emerald-400" />
                        <h2 className="text-base font-semibold text-white">
                            Local SQLite Backups &amp; Broker WebSocket Feed
                        </h2>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                        <button
                            type="button"
                            onClick={loadLocalOps}
                            disabled={backupsLoading || brokerWsLoading}
                            className="inline-flex items-center space-x-1.5 px-3 py-1.5 text-xs font-medium text-slate-200 bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg transition disabled:opacity-50"
                        >
                            <RefreshCw className={`w-3.5 h-3.5 ${backupsLoading || brokerWsLoading ? 'animate-spin' : ''}`} />
                            <span>Refresh Ops</span>
                        </button>

                        <button
                            type="button"
                            onClick={handleCreateBackup}
                            disabled={isCreatingBackup}
                            data-testid="create-backup-now-btn"
                            className="inline-flex items-center space-x-1.5 px-3.5 py-1.5 text-xs font-medium text-white bg-emerald-600 hover:bg-emerald-500 rounded-lg transition disabled:opacity-50"
                        >
                            {isCreatingBackup ? (
                                <RefreshCw className="w-3.5 h-3.5 animate-spin" />
                            ) : (
                                <ShieldCheck className="w-3.5 h-3.5" />
                            )}
                            <span>{isCreatingBackup ? 'Creating Backup...' : 'Create Backup Now'}</span>
                        </button>
                    </div>
                </div>

                {/* SQLite Backup Snapshots */}
                <div className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-300">
                            SQLite Backup Snapshots ({backups.length})
                        </h3>
                        {backupDir && (
                            <span className="text-[11px] font-mono text-slate-500 break-all">
                                Directory: {backupDir}
                            </span>
                        )}
                    </div>

                    {backupCreateError && (
                        <div
                            data-testid="backup-create-error"
                            className="p-3 bg-red-950/40 border border-red-800/60 rounded-lg flex items-center space-x-2 text-red-300 text-xs"
                        >
                            <AlertTriangle className="h-4 w-4 text-red-400 shrink-0" />
                            <span>{backupCreateError}</span>
                        </div>
                    )}

                    {backupCreateResult && (
                        <div
                            data-testid="backup-create-result"
                            className="p-3 bg-emerald-950/40 border border-emerald-800/60 rounded-lg flex items-center space-x-2 text-emerald-300 text-xs"
                        >
                            <CheckCircle2 className="h-4 w-4 text-emerald-400 shrink-0" />
                            <span>
                                {backupCreateResult.message ||
                                    `Created SQLite backup snapshot ${
                                        backupCreateResult.filename ?? backupCreateResult.backup?.filename ?? ''
                                    }.`}
                            </span>
                        </div>
                    )}

                    {backupsError && (
                        <div
                            data-testid="backups-list-error"
                            className="p-3 bg-red-950/40 border border-red-800/60 rounded-lg flex items-center space-x-2 text-red-300 text-xs"
                        >
                            <AlertTriangle className="h-4 w-4 text-red-400 shrink-0" />
                            <span>{backupsError}</span>
                        </div>
                    )}

                    {backupsLoading ? (
                        <div className="p-4 rounded-lg bg-slate-950/60 border border-slate-800 text-xs text-slate-400 flex items-center gap-2">
                            <RefreshCw className="w-3.5 h-3.5 animate-spin text-emerald-400" />
                            <span>Loading SQLite backup snapshots...</span>
                        </div>
                    ) : backups.length === 0 ? (
                        <div
                            data-testid="backups-empty-state"
                            className="p-4 rounded-lg bg-slate-950/60 border border-slate-800 text-xs text-slate-400"
                        >
                            No local SQLite backup snapshots found yet. Click &ldquo;Create Backup Now&rdquo; to take a verified snapshot.
                        </div>
                    ) : (
                        <div className="overflow-x-auto rounded-lg border border-slate-800">
                            <table className="w-full text-xs text-left text-slate-300">
                                <thead className="bg-slate-950 text-slate-400 uppercase font-mono border-b border-slate-800">
                                    <tr>
                                        <th className="py-2 px-3">Filename</th>
                                        <th className="py-2 px-3 text-right">Size</th>
                                        <th className="py-2 px-3">Timestamp</th>
                                        <th className="py-2 px-3">Integrity</th>
                                    </tr>
                                </thead>
                                <tbody className="divide-y divide-slate-800 font-mono">
                                    {backups.map((snap, idx) => {
                                        const integrity = formatBackupIntegrity(snap);
                                        return (
                                            <tr key={`${snap.filename}-${idx}`} className="hover:bg-slate-800/40">
                                                <td className="py-2 px-3 text-slate-100 break-all">
                                                    {snap.filename || MISSING}
                                                </td>
                                                <td className="py-2 px-3 text-right whitespace-nowrap">
                                                    {formatBackupSize(snap)}
                                                </td>
                                                <td className="py-2 px-3 whitespace-nowrap text-slate-400">
                                                    {formatBackupTimestamp(snap)}
                                                </td>
                                                <td className="py-2 px-3 whitespace-nowrap">
                                                    <span
                                                        className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-sans font-medium border ${integrity.className}`}
                                                    >
                                                        {integrity.label}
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

                {/* Optional Broker WebSocket Feed Status */}
                <div className="pt-4 border-t border-slate-800 space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center space-x-2">
                            <Radio className="h-4 w-4 text-cyan-400" />
                            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-300">
                                Optional Broker WebSocket Plugin
                            </h3>
                        </div>

                        {brokerWsStatus && (
                            <span
                                data-testid="broker-ws-enabled-badge"
                                className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium border ${
                                    brokerWsStatus.enabled
                                        ? 'bg-emerald-950/60 text-emerald-300 border-emerald-800/70'
                                        : 'bg-slate-800 text-slate-300 border-slate-700'
                                }`}
                            >
                                {brokerWsStatus.enabled ? 'Enabled' : 'Disabled'}
                            </span>
                        )}
                    </div>

                    {brokerWsError && (
                        <div
                            data-testid="broker-ws-error"
                            className="p-3 bg-red-950/40 border border-red-800/60 rounded-lg flex items-center space-x-2 text-red-300 text-xs"
                        >
                            <AlertTriangle className="h-4 w-4 text-red-400 shrink-0" />
                            <span>{brokerWsError}</span>
                        </div>
                    )}

                    {brokerWsLoading ? (
                        <div className="p-4 rounded-lg bg-slate-950/60 border border-slate-800 text-xs text-slate-400 flex items-center gap-2">
                            <RefreshCw className="w-3.5 h-3.5 animate-spin text-cyan-400" />
                            <span>Checking broker WebSocket plugin status...</span>
                        </div>
                    ) : brokerWsStatus ? (
                        <div className="space-y-3">
                            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                                <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                                    <p className="text-[11px] text-slate-400">Provider</p>
                                    <p
                                        data-testid="broker-ws-provider"
                                        className="text-sm font-mono font-medium text-white mt-0.5"
                                    >
                                        {brokerWsStatus.provider || 'Unconfigured'}
                                    </p>
                                </div>
                                <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                                    <p className="text-[11px] text-slate-400">Plugin Status</p>
                                    <p className="text-sm font-mono font-medium text-white mt-0.5">
                                        {brokerWsStatus.status || (brokerWsStatus.enabled ? 'enabled' : 'disabled')}
                                    </p>
                                </div>
                                <div className="p-3 bg-slate-950/60 border border-slate-800 rounded-lg">
                                    <p className="text-[11px] text-slate-400">Supported Providers</p>
                                    <div className="flex flex-wrap gap-1.5 mt-1">
                                        {Array.isArray(brokerWsStatus.supported_providers) &&
                                        brokerWsStatus.supported_providers.length > 0 ? (
                                            brokerWsStatus.supported_providers.map((prov) => (
                                                <span
                                                    key={prov}
                                                    className="px-2 py-0.5 rounded bg-slate-800 border border-slate-700 text-[11px] font-mono text-cyan-300"
                                                >
                                                    {prov}
                                                </span>
                                            ))
                                        ) : (
                                            <span className="text-xs font-mono text-slate-400">{MISSING}</span>
                                        )}
                                    </div>
                                </div>
                            </div>

                            {(!brokerWsStatus.enabled || !brokerWsStatus.provider) && (
                                <div
                                    data-testid="broker-ws-env-hint"
                                    className="p-3.5 rounded-lg bg-slate-950/80 border border-slate-800 text-xs text-slate-300 space-y-1.5"
                                >
                                    <div className="flex items-center gap-1.5 font-medium text-cyan-300">
                                        <Terminal className="w-3.5 h-3.5 shrink-0" />
                                        <span>Optional Live Tick Feed Setup (.env)</span>
                                    </div>
                                    <p className="text-slate-400">
                                        To enable direct broker WebSocket streaming alongside the local SQLite/Parquet feed, set{' '}
                                        <code className="px-1.5 py-0.5 rounded bg-slate-900 text-cyan-300 font-mono">
                                            BROKER_WS_PROVIDER
                                        </code>{' '}
                                        and{' '}
                                        <code className="px-1.5 py-0.5 rounded bg-slate-900 text-cyan-300 font-mono">
                                            BROKER_WS_TOKEN
                                        </code>{' '}
                                        in your backend <code className="font-mono text-slate-200">.env</code> file and restart the server.
                                    </p>
                                </div>
                            )}
                        </div>
                    ) : (
                        <div className="p-3.5 rounded-lg bg-slate-950/60 border border-slate-800 text-xs text-slate-400">
                            Broker WebSocket plugin is optional. Configure{' '}
                            <code className="px-1 py-0.5 rounded bg-slate-900 text-cyan-300 font-mono">
                                BROKER_WS_PROVIDER
                            </code>{' '}
                            and{' '}
                            <code className="px-1 py-0.5 rounded bg-slate-900 text-cyan-300 font-mono">
                                BROKER_WS_TOKEN
                            </code>{' '}
                            in <code className="font-mono text-slate-200">.env</code> to connect a live broker stream.
                        </div>
                    )}
                </div>
            </section>
        </div>
    );
}
