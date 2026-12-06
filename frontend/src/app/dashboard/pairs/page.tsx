'use client';

import React, { useState, useEffect, useMemo } from 'react';
import Link from 'next/link';
import { RefreshCw, Radar, AlertCircle, Cpu, Download, FileJson, Zap } from 'lucide-react';
import api, {
    analyticsApi,
    dataApi,
    portfolioApi,
    type FastPairInput,
    type FastPairScreenItem,
    type FastPairsScreenResponse,
} from '@/lib/api';
import { useUIStore } from '@/lib/store';
import { exportToCsv } from '@/lib/exportUtils';
import { MetricHelp } from '@/components/ui/MetricHelp';
import {
    SectionProvenance,
    sectionCoverage,
} from '@/components/provenance/SectionProvenance';

const LOOKBACK_DAYS = 252;
const P_VALUE_THRESHOLD = 0.05;

interface CointPairRow {
    ticker_a: string;
    ticker_b: string;
    engle_granger_pvalue: number;
    hedge_ratio_beta: number;
    ou_half_life_days: number | null;
    current_spread_zscore: number | null;
    signal: string;
}

interface CointScanEnvelope {
    pairs?: CointPairRow[] | null;
    as_of?: string | null;
    as_of_semantics?: string | null;
    latest_observation_date?: string | null;
    warnings?: string[] | null;
    missing_tickers?: string[] | null;
    available_tickers?: string[] | null;
    requested_tickers?: string[] | null;
    universe_coverage?: {
        missing_tickers?: string[] | null;
    } | null;
}

interface RankedFastPair extends FastPairScreenItem {
    computed_zscore: number | null;
    computed_half_life: number | null;
}

function computeSpreadStats(residuals: number[]): { zscore: number | null; halfLife: number | null } {
    const clean = residuals.filter((v) => typeof v === 'number' && Number.isFinite(v));
    if (clean.length < 5) return { zscore: null, halfLife: null };

    const mean = clean.reduce((acc, v) => acc + v, 0) / clean.length;
    const variance = clean.reduce((acc, v) => acc + (v - mean) ** 2, 0) / clean.length;
    const std = Math.sqrt(variance);
    const last = clean[clean.length - 1];
    const zscore = std > 1e-12 && Number.isFinite(last) ? (last - mean) / std : null;

    // AR(1) estimate on residuals: r_t = phi * r_{t-1} + c -> half-life = -ln(2) / ln(phi)
    let sumX = 0;
    let sumY = 0;
    const n = clean.length - 1;
    for (let i = 0; i < n; i++) {
        sumX += clean[i];
        sumY += clean[i + 1];
    }
    const meanX = sumX / n;
    const meanY = sumY / n;
    let num = 0;
    let den = 0;
    for (let i = 0; i < n; i++) {
        const dx = clean[i] - meanX;
        num += dx * (clean[i + 1] - meanY);
        den += dx * dx;
    }
    let halfLife: number | null = null;
    if (den > 1e-12) {
        const phi = num / den;
        if (Number.isFinite(phi) && phi > 0 && phi < 1) {
            const hl = -Math.log(2) / Math.log(phi);
            if (Number.isFinite(hl) && hl > 0 && hl < 10000) {
                halfLife = hl;
            }
        }
    }

    return {
        zscore: zscore !== null && Number.isFinite(zscore) ? zscore : null,
        halfLife,
    };
}

function fmtNum(val: number | null | undefined, decimals = 4): string {
    return typeof val === 'number' && Number.isFinite(val) ? val.toFixed(decimals) : 'N/A';
}

export default function PairsScannerPage() {
    const isProMode = useUIStore((s) => s?.experienceMode) === 'pro';
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [pairs, setPairs] = useState<CointPairRow[]>([]);
    const [scan, setScan] = useState<CointScanEnvelope | null>(null);

    // Rust Fast Universe Screen state
    const [fastTickersInput, setFastTickersInput] = useState<string>('');
    const [fastLoading, setFastLoading] = useState<boolean>(false);
    const [fastError, setFastError] = useState<string | null>(null);
    const [fastResponse, setFastResponse] = useState<FastPairsScreenResponse | null>(null);

    const fetchPairs = async () => {
        setLoading(true);
        setError(null);
        try {
            const res = await api.get(`/analytics/coint?lookback_days=${LOOKBACK_DAYS}&p_value_threshold=${P_VALUE_THRESHOLD}`);
            const envelope = (res.data ?? {}) as CointScanEnvelope;
            setScan(envelope);
            setPairs(envelope.pairs ?? []);
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : 'Failed to scan cointegrated pairs');
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        fetchPairs();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    const rankedFastPairs = useMemo<RankedFastPair[]>(() => {
        if (!fastResponse?.results) return [];
        return fastResponse.results
            .map((item) => {
                const stats = item.collinear_or_degenerate
                    ? { zscore: null, halfLife: null }
                    : computeSpreadStats(item.residuals ?? []);
                return {
                    ...item,
                    computed_zscore: stats.zscore,
                    computed_half_life: stats.halfLife,
                };
            })
            .sort((a, b) => {
                if (a.collinear_or_degenerate !== b.collinear_or_degenerate) {
                    return a.collinear_or_degenerate ? 1 : -1;
                }
                const adfA = typeof a.adf_t_stat === 'number' && Number.isFinite(a.adf_t_stat) ? a.adf_t_stat : Number.POSITIVE_INFINITY;
                const adfB = typeof b.adf_t_stat === 'number' && Number.isFinite(b.adf_t_stat) ? b.adf_t_stat : Number.POSITIVE_INFINITY;
                return adfA - adfB;
            });
    }, [fastResponse]);

    const runFastUniverseScreen = async () => {
        setFastLoading(true);
        setFastError(null);
        try {
            let tickers = fastTickersInput
                .split(',')
                .map((t) => t.trim().toUpperCase())
                .filter(Boolean);

            if (tickers.length < 2) {
                const fromScan = Array.from(
                    new Set([
                        ...(scan?.available_tickers ?? []),
                        ...(scan?.requested_tickers ?? []),
                        ...pairs.flatMap((p) => [p.ticker_a, p.ticker_b]),
                    ].filter(Boolean))
                );
                tickers = fromScan;
            }

            if (tickers.length < 2) {
                const portfolio = await portfolioApi.getPortfolio({ currency: 'INR' });
                tickers = Array.from(
                    new Set((portfolio.positions ?? []).map((p) => p.ticker).filter(Boolean))
                );
            }

            const uniqueTickers = Array.from(new Set(tickers)).slice(0, 20);
            if (uniqueTickers.length < 2) {
                setFastError('Enter at least 2 comma-separated tickers (e.g. RELIANCE.NS, TCS.NS, INFY.NS) or add portfolio holdings first.');
                return;
            }

            const end = new Date().toISOString().slice(0, 10);
            const startDate = new Date();
            startDate.setDate(startDate.getDate() - LOOKBACK_DAYS);
            const start = startDate.toISOString().slice(0, 10);

            const batch = await dataApi.getBatchStockData({
                tickers: uniqueTickers,
                start,
                end,
            });

            const priceMaps = new Map<string, Map<string, number>>();
            for (const ticker of uniqueTickers) {
                const series = batch.data?.[ticker] ?? [];
                const byDate = new Map<string, number>();
                for (const bar of series) {
                    const px = Number.isFinite(bar.adj_close) && bar.adj_close > 0 ? bar.adj_close : bar.close;
                    if (bar.date && typeof px === 'number' && Number.isFinite(px) && px > 0) {
                        byDate.set(bar.date.slice(0, 10), px);
                    }
                }
                if (byDate.size >= 10) {
                    priceMaps.set(ticker, byDate);
                }
            }

            const usableTickers = Array.from(priceMaps.keys());
            if (usableTickers.length < 2) {
                setFastError('Fewer than 2 tickers returned sufficient historical price bars for fast screening.');
                return;
            }

            const pairInputs: FastPairInput[] = [];
            for (let i = 0; i < usableTickers.length; i++) {
                for (let j = i + 1; j < usableTickers.length; j++) {
                    const symA = usableTickers[i];
                    const symB = usableTickers[j];
                    const mapA = priceMaps.get(symA)!;
                    const mapB = priceMaps.get(symB)!;
                    const commonDates = Array.from(mapA.keys())
                        .filter((d) => mapB.has(d))
                        .sort();
                    if (commonDates.length < 10) continue;
                    pairInputs.push({
                        symbol_a: symA,
                        symbol_b: symB,
                        series_a: commonDates.map((d) => mapA.get(d)!),
                        series_b: commonDates.map((d) => mapB.get(d)!),
                    });
                }
            }

            if (pairInputs.length === 0) {
                setFastError('No ticker pairs shared enough overlapping trading dates to screen.');
                return;
            }

            const res = await analyticsApi.runFastPairsScreen({ pairs: pairInputs });
            setFastResponse(res);
        } catch (err: unknown) {
            setFastResponse(null);
            setFastError(err instanceof Error ? err.message : 'Fast universe pair screening failed');
        } finally {
            setFastLoading(false);
        }
    };

    const handleExportCsv = () => {
        if (rankedFastPairs.length > 0) {
            const rows = rankedFastPairs.map((p) => ({
                pair: `${p.symbol_a} / ${p.symbol_b}`,
                adf_t_stat: fmtNum(p.adf_t_stat, 4),
                beta: fmtNum(p.beta, 4),
                alpha: fmtNum(p.alpha, 4),
                r_squared: fmtNum(p.r_squared, 4),
                ou_half_life_days: fmtNum(p.computed_half_life, 1),
                spread_zscore: fmtNum(p.computed_zscore, 2),
                observations: p.observations,
                status: p.collinear_or_degenerate ? 'Degenerate' : 'Valid',
            }));
            exportToCsv('pairs_fast_screen', rows, [
                { key: 'pair', label: 'Pair' },
                { key: 'adf_t_stat', label: 'ADF t-Stat' },
                { key: 'beta', label: 'Hedge Ratio (Beta)' },
                { key: 'alpha', label: 'Intercept (Alpha)' },
                { key: 'r_squared', label: 'R-Squared' },
                { key: 'ou_half_life_days', label: 'OU Half-Life (Days)' },
                { key: 'spread_zscore', label: 'Spread Z-Score' },
                { key: 'observations', label: 'Observations' },
                { key: 'status', label: 'Status' },
            ]);
            return;
        }
        if (pairs.length === 0) return;
        const rows = pairs.map((p) => ({
            pair: `${p.ticker_a} / ${p.ticker_b}`,
            engle_granger_pvalue: fmtNum(p.engle_granger_pvalue, 4),
            hedge_ratio_beta: fmtNum(p.hedge_ratio_beta, 4),
            ou_half_life_days: fmtNum(p.ou_half_life_days, 1),
            current_spread_zscore: fmtNum(p.current_spread_zscore, 2),
            signal: p.signal,
        }));
        exportToCsv('cointegration_pairs', rows, [
            { key: 'pair', label: 'Pair' },
            { key: 'engle_granger_pvalue', label: 'P-Value (EG)' },
            { key: 'hedge_ratio_beta', label: 'Hedge Ratio (Beta)' },
            { key: 'ou_half_life_days', label: 'OU Half-Life (Days)' },
            { key: 'current_spread_zscore', label: 'Spread Z-Score' },
            { key: 'signal', label: 'Signal' },
        ]);
    };

    const handleExportJson = () => {
        if (pairs.length === 0 && !fastResponse) return;
        const payload = {
            exported_at: new Date().toISOString(),
            cointegration_scan: scan,
            fast_screen: fastResponse,
        };
        const blob = new Blob([JSON.stringify(payload, null, 2)], {
            type: 'application/json;charset=utf-8;',
        });
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = 'cointegration_pairs_report.json';
        anchor.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    };

    return (
        <div className="space-y-6">
            <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-4">
                <div>
                    <h1 className="text-2xl font-bold text-gray-900 dark:text-white flex items-center gap-2">
                        <Radar className="w-6 h-6 text-blue-600" />
                        Cointegration &amp; Pairs Scanner
                        <MetricHelp metricKey="cointegration_half_life" />
                    </h1>
                    <p className="text-sm text-gray-500 dark:text-gray-400">
                        Engle-Granger &amp; Johansen rank tests with Ornstein-Uhlenbeck mean-reversion half-life.
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <button
                        type="button"
                        onClick={handleExportCsv}
                        disabled={pairs.length === 0 && rankedFastPairs.length === 0}
                        className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium rounded-lg bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 border border-gray-300 dark:border-gray-700 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-50 transition-colors"
                        title="Export pairs table to CSV"
                    >
                        <Download className="w-3.5 h-3.5" />
                        CSV
                    </button>
                    <button
                        type="button"
                        onClick={handleExportJson}
                        disabled={pairs.length === 0 && !fastResponse}
                        className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium rounded-lg bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 border border-gray-300 dark:border-gray-700 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-50 transition-colors"
                        title="Export pairs scan data to JSON"
                    >
                        <FileJson className="w-3.5 h-3.5" />
                        JSON
                    </button>
                    <button
                        onClick={fetchPairs}
                        disabled={loading}
                        className="inline-flex items-center gap-2 px-3 py-2 text-sm font-medium rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
                    >
                        <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
                        Scan Universe
                    </button>
                </div>
            </div>

            <SectionProvenance
                section="Cointegration & pairs"
                asOf={scan?.as_of ?? scan?.latest_observation_date ?? null}
                asOfSemantics={scan?.as_of_semantics ?? null}
                coverage={sectionCoverage(
                    scan?.universe_coverage ?? { missing_tickers: scan?.missing_tickers },
                )}
                warnings={scan?.warnings ?? null}
            />

            {error && (
                <div
                    data-testid="pairs-error"
                    className="p-4 rounded-xl bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-300 flex flex-wrap items-center justify-between gap-3"
                >
                    <div className="flex items-center gap-2">
                        <AlertCircle className="w-5 h-5 flex-shrink-0" />
                        <span>{error}</span>
                    </div>
                    <button
                        type="button"
                        onClick={fetchPairs}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors"
                    >
                        <RefreshCw className="w-3.5 h-3.5" />
                        Retry
                    </button>
                </div>
            )}

            {/* Rust Fast Universe Screen Panel */}
            <div
                data-testid="fast-pairs-screen-section"
                className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-6 shadow-sm space-y-4"
            >
                <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
                    <div>
                        <div className="flex flex-wrap items-center gap-2">
                            <Cpu className="w-5 h-5 text-emerald-600 dark:text-emerald-400" />
                            <h2 className="text-lg font-semibold text-gray-900 dark:text-white">
                                Rust Fast Universe Screen
                            </h2>
                            {fastResponse && (
                                <span
                                    data-testid="fast-pairs-engine-badge"
                                    className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-mono font-semibold border ${
                                        fastResponse.engine.toLowerCase().includes('rust')
                                            ? 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-900/30 dark:text-emerald-300 dark:border-emerald-700'
                                            : 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-900/30 dark:text-amber-300 dark:border-amber-700'
                                    }`}
                                >
                                    {fastResponse.engine.toLowerCase().includes('rust') ? 'RUST' : 'PYTHON'} · {fastResponse.engine}
                                </span>
                            )}
                        </div>
                        <p className="text-xs text-gray-500 dark:text-gray-400 mt-1">
                            Batch OLS spread regression &amp; Dickey-Fuller t-statistic screening across your universe (leave tickers blank to screen active holdings).
                        </p>
                    </div>

                    <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
                        <input
                            type="text"
                            value={fastTickersInput}
                            onChange={(e) => setFastTickersInput(e.target.value)}
                            placeholder="Optional tickers (e.g. TCS.NS, INFY.NS, WIPRO.NS)"
                            aria-label="Fast screen tickers"
                            className="px-3 py-2 text-xs font-mono border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-900 text-gray-900 dark:text-white sm:w-72"
                        />
                        <button
                            type="button"
                            onClick={runFastUniverseScreen}
                            disabled={fastLoading}
                            className="inline-flex items-center justify-center gap-1.5 px-4 py-2 text-xs font-semibold rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white disabled:opacity-50 transition-colors shrink-0"
                        >
                            <Zap className={`w-3.5 h-3.5 ${fastLoading ? 'animate-pulse' : ''}`} />
                            {fastLoading ? 'Screening...' : 'Run Fast Universe Screen'}
                        </button>
                    </div>
                </div>

                {fastError && (
                    <div className="p-3 rounded-lg bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-xs text-red-700 dark:text-red-300 flex items-center gap-2">
                        <AlertCircle className="w-4 h-4 shrink-0" />
                        <span>{fastError}</span>
                    </div>
                )}

                {fastResponse && (
                    <div className="space-y-3">
                        <div className="flex flex-wrap items-center gap-4 text-xs font-mono text-gray-500 dark:text-gray-400">
                            <span>Pairs Screened: <strong className="text-gray-900 dark:text-white">{fastResponse.pair_count}</strong></span>
                            <span>Valid: <strong className="text-emerald-600 dark:text-emerald-400">{fastResponse.valid_count}</strong></span>
                            <span>Degenerate: <strong className="text-amber-600 dark:text-amber-400">{fastResponse.degenerate_count}</strong></span>
                        </div>

                        {rankedFastPairs.length === 0 ? (
                            <div className="py-6 text-center text-xs text-gray-500 dark:text-gray-400">
                                Fast screen completed with 0 candidate pairs.
                            </div>
                        ) : (
                            <div className="overflow-x-auto">
                                <table className="w-full text-left text-xs text-gray-600 dark:text-gray-300 tabular-nums">
                                    <thead className="bg-gray-50 dark:bg-gray-700/50 text-[11px] uppercase text-gray-700 dark:text-gray-300">
                                        <tr>
                                            <th className="px-3 py-2.5">Pair</th>
                                            <th className="px-3 py-2.5">ADF t-Stat</th>
                                            <th className="px-3 py-2.5">Hedge Ratio (β)</th>
                                            <th className="px-3 py-2.5">R²</th>
                                            <th className="px-3 py-2.5">OU Half-Life</th>
                                            <th className="px-3 py-2.5">Spread Z-Score</th>
                                            <th className="px-3 py-2.5">Obs</th>
                                            <th className="px-3 py-2.5">Status</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                                        {rankedFastPairs.map((item) => {
                                            const adfStrong =
                                                typeof item.adf_t_stat === 'number' &&
                                                Number.isFinite(item.adf_t_stat) &&
                                                item.adf_t_stat < -2.86;
                                            return (
                                                <tr key={`${item.symbol_a}-${item.symbol_b}`} className="hover:bg-gray-50 dark:hover:bg-gray-700/30">
                                                    <td className="px-3 py-2.5 font-semibold text-gray-900 dark:text-white">
                                                        {item.symbol_a} / {item.symbol_b}
                                                    </td>
                                                    <td className="px-3 py-2.5 font-mono">
                                                        <span
                                                            className={`inline-flex px-2 py-0.5 rounded font-semibold ${
                                                                adfStrong
                                                                    ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300'
                                                                    : 'bg-gray-100 text-gray-700 dark:bg-gray-700 dark:text-gray-300'
                                                            }`}
                                                        >
                                                            {fmtNum(item.adf_t_stat, 3)}
                                                        </span>
                                                    </td>
                                                    <td className="px-3 py-2.5 font-mono">{fmtNum(item.beta, 4)}</td>
                                                    <td className="px-3 py-2.5 font-mono">{fmtNum(item.r_squared, 4)}</td>
                                                    <td className="px-3 py-2.5 font-mono">
                                                        {item.computed_half_life !== null && Number.isFinite(item.computed_half_life)
                                                            ? `${item.computed_half_life.toFixed(1)}d`
                                                            : 'N/A'}
                                                    </td>
                                                    <td
                                                        className={`px-3 py-2.5 font-mono ${
                                                            item.computed_zscore !== null &&
                                                            Number.isFinite(item.computed_zscore) &&
                                                            Math.abs(item.computed_zscore) > 2
                                                                ? 'text-amber-600 dark:text-amber-400 font-bold'
                                                                : ''
                                                        }`}
                                                    >
                                                        {item.computed_zscore !== null && Number.isFinite(item.computed_zscore)
                                                            ? `${item.computed_zscore.toFixed(2)}σ`
                                                            : 'N/A'}
                                                    </td>
                                                    <td className="px-3 py-2.5 font-mono">{item.observations}</td>
                                                    <td className="px-3 py-2.5">
                                                        <span
                                                            className={`inline-flex px-2 py-0.5 rounded text-[11px] font-semibold ${
                                                                item.collinear_or_degenerate
                                                                    ? 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300'
                                                                    : 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300'
                                                            }`}
                                                        >
                                                            {item.collinear_or_degenerate ? 'Degenerate' : 'Valid'}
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
                )}
            </div>

            <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-6 shadow-sm">
                <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 mb-4">
                    <div>
                        <h3 className="text-lg font-semibold text-gray-900 dark:text-white">
                            Ranked Statistical Arbitrage &amp; Mean-Reversion Pairs
                        </h3>
                        {!isProMode && (
                            <p className="text-xs text-gray-500 dark:text-gray-400">
                                Switch to Pro Mode for expanded custom-universe OLS &amp; Dickey-Fuller screening controls.
                            </p>
                        )}
                    </div>
                    <div className="flex flex-wrap items-center gap-2 text-xs shrink-0">
                        <Link
                            href="/dashboard/backtest"
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white font-semibold transition-colors"
                        >
                            <span>Backtest Pair Strategy</span>
                        </Link>
                        <Link
                            href="/dashboard/action-center"
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
                        >
                            <span>Open Action Center</span>
                        </Link>
                    </div>
                </div>
                {loading ? (
                    <div className="py-12 text-center text-gray-500">Scanning pairs across your universe...</div>
                ) : error ? (
                    <div className="py-12 text-center text-gray-500">
                        Pair scan could not be completed. Use Retry above to try again.
                    </div>
                ) : pairs.length === 0 ? (
                    <div className="py-12 text-center text-gray-500">
                        No cointegrated pairs found at p &lt; {P_VALUE_THRESHOLD}. Add more holdings to expand scanning universe.
                    </div>
                ) : (
                    <div className="overflow-x-auto">
                        <table className="w-full text-left text-sm text-gray-500 dark:text-gray-400 tabular-nums">
                            <thead className="bg-gray-50 dark:bg-gray-700/50 text-xs uppercase text-gray-700 dark:text-gray-300">
                                <tr>
                                    <th className="px-4 py-3">Pair</th>
                                    <th className="px-4 py-3">P-Value (EG)</th>
                                    <th className="px-4 py-3">Hedge Ratio (β)</th>
                                    <th className="px-4 py-3">OU Half-Life</th>
                                    <th className="px-4 py-3">Spread Z-Score</th>
                                    <th className="px-4 py-3">Signal</th>
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
                                {pairs.map((p, idx) => (
                                    <tr key={idx} className="hover:bg-gray-50 dark:hover:bg-gray-700/30">
                                        <td className="px-4 py-3 font-semibold text-gray-900 dark:text-white">
                                            {p.ticker_a} / {p.ticker_b}
                                        </td>
                                        <td className="px-4 py-3">
                                            <span className={`inline-flex px-2 py-0.5 rounded text-xs font-semibold ${Number.isFinite(p.engle_granger_pvalue) && p.engle_granger_pvalue < 0.01 ? 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300' : 'bg-gray-100 text-gray-800 dark:bg-gray-700 dark:text-gray-300'}`}>
                                                {Number.isFinite(p.engle_granger_pvalue) ? p.engle_granger_pvalue.toFixed(4) : 'N/A'}
                                            </span>
                                        </td>
                                        <td className="px-4 py-3 font-mono">
                                            {Number.isFinite(p.hedge_ratio_beta) ? p.hedge_ratio_beta.toFixed(4) : 'N/A'}
                                        </td>
                                        <td className="px-4 py-3">
                                            {p.ou_half_life_days != null && Number.isFinite(p.ou_half_life_days) ? `${p.ou_half_life_days.toFixed(1)} days` : 'N/A'}
                                        </td>
                                        <td className={`px-4 py-3 font-mono ${p.current_spread_zscore != null && Number.isFinite(p.current_spread_zscore) && Math.abs(p.current_spread_zscore) > 2 ? 'text-amber-600 dark:text-amber-400 font-bold' : ''}`}>
                                            {p.current_spread_zscore != null && Number.isFinite(p.current_spread_zscore) ? `${p.current_spread_zscore.toFixed(2)}σ` : 'N/A'}
                                        </td>
                                        <td className="px-4 py-3">
                                            <span className={`inline-flex px-2 py-0.5 rounded text-xs font-semibold ${p.signal === 'NEUTRAL' || p.signal === 'NOT_COINTEGRATED' ? 'bg-gray-100 text-gray-800 dark:bg-gray-700 dark:text-gray-300' : 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300'}`}>
                                                {p.signal === 'NOT_COINTEGRATED' ? 'Not cointegrated' : p.signal}
                                            </span>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </div>
        </div>
    );
}
