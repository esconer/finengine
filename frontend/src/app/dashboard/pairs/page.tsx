'use client';

import React, { useState, useEffect } from 'react';
import { RefreshCw, Radar, AlertCircle } from 'lucide-react';
import api from '@/lib/api';
import {
    SectionProvenance,
    sectionCoverage,
} from '@/components/provenance/SectionProvenance';

const LOOKBACK_DAYS = 252;
const P_VALUE_THRESHOLD = 0.05;

/**
 * One row of `/analytics/coint`'s `pairs` array, shaped from
 * `backend/app/models/schemas.py:496 CointPairResult`.
 *
 * The two nullable fields are not defensive typing — they are the schema's own:
 * `ou_half_life_days` and `current_spread_zscore` are `Optional[float] = None`
 * because `_get_cached_pair` reconstructs the model from DB cache rows written by
 * older builds, and the schema's docstring says "Absent means 'not recorded',
 * not 'zero'" (`schemas.py:499-503`). Every other field the table reads is a
 * REQUIRED `float` on that model, so it is typed `number` here rather than
 * widened to `number | null` out of caution: a column that cannot be absent
 * should not look as though it can.
 *
 * This interface is what makes the defect visible to the compiler. `pairs` was
 * `useState<any[]>`, so every element was `any`, `x.toFixed(2)` on an `any` is
 * legal, and a clean `tsc --noEmit` said nothing at all about the null that the
 * next row render dereferences. Typing the array is the fix for the blind spot;
 * the guard at the call site is the fix for the crash.
 */
interface CointPairRow {
    ticker_a: string;
    ticker_b: string;
    engle_granger_pvalue: number;
    hedge_ratio_beta: number;
    ou_half_life_days: number | null;
    current_spread_zscore: number | null;
    signal: string;
}

/**
 * The scan envelope, not just its rows.
 *
 * `/analytics/coint` publishes `as_of` AND `as_of_semantics` (three tokens,
 * not two: `latest_available_observation`,
 * `request_end_no_usable_price_data`, and
 * `request_end_universe_too_small_for_pairs` when the universe is too small
 * to form a pair — see `COINT_NO_PAIR_UNIVERSE_AS_OF_SEMANTICS`), plus
 * `missing_tickers` and `warnings`. Reading only `res.data.pairs` threw all of
 * that away, which is how a scan dated by its REQUEST end became
 * indistinguishable from one dated by its newest delivered observation.
 */
interface CointScanEnvelope {
    pairs?: CointPairRow[] | null;
    as_of?: string | null;
    as_of_semantics?: string | null;
    latest_observation_date?: string | null;
    warnings?: string[] | null;
    missing_tickers?: string[] | null;
    universe_coverage?: {
        missing_tickers?: string[] | null;
    } | null;
}

export default function PairsScannerPage() {
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [pairs, setPairs] = useState<CointPairRow[]>([]);
    const [scan, setScan] = useState<CointScanEnvelope | null>(null);

    const fetchPairs = async () => {
        setLoading(true);
        setError(null);
        try {
            const res = await api.get(`/analytics/coint?lookback_days=${LOOKBACK_DAYS}&p_value_threshold=${P_VALUE_THRESHOLD}`);
            const envelope = (res.data ?? {}) as CointScanEnvelope;
            setScan(envelope);
            setPairs(envelope.pairs ?? []);
        } catch (err: any) {
            setError(err?.message || 'Failed to scan cointegrated pairs');
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        fetchPairs();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    return (
        <div className="space-y-6">
            <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-4">
                <div>
                    <h1 className="text-2xl font-bold text-gray-900 dark:text-white flex items-center gap-2">
                        <Radar className="w-6 h-6 text-blue-600" />
                        Cointegration & Pairs Scanner
                    </h1>
                    <p className="text-sm text-gray-500 dark:text-gray-400">
                        Engle-Granger & Johansen rank tests with Ornstein-Uhlenbeck mean-reversion half-life.
                    </p>
                </div>
                <button
                    onClick={fetchPairs}
                    disabled={loading}
                    className="inline-flex items-center gap-2 px-3 py-2 text-sm font-medium rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
                >
                    <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
                    Scan Universe
                </button>
            </div>

            {/* Provenance: this is one of the few sections whose route publishes
                `as_of_semantics`, and it is a free-form string rather than an
                enum, so it is rendered verbatim and the three tokens it takes
                — `latest_available_observation` (a real newest bar),
                `request_end_no_usable_price_data` (prices asked for, none came
                back) and `request_end_universe_too_small_for_pairs` (fewer than
                two names, so no pair was ever tested) — mean very different
                things. Rendered with the date, never dropped. */}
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

            <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-6 shadow-sm">
                <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-4">
                    Ranked Statistical Arbitrage & Mean-Reversion Pairs
                </h3>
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
                                            <span className={`inline-flex px-2 py-0.5 rounded text-xs font-semibold ${p.engle_granger_pvalue < 0.01 ? 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300' : 'bg-gray-100 text-gray-800 dark:bg-gray-700 dark:text-gray-300'}`}>
                                                {p.engle_granger_pvalue.toFixed(4)}
                                            </span>
                                        </td>
                                        <td className="px-4 py-3 font-mono">{p.hedge_ratio_beta.toFixed(4)}</td>
                                        <td className="px-4 py-3">
                                            {p.ou_half_life_days != null && Number.isFinite(p.ou_half_life_days) ? `${p.ou_half_life_days.toFixed(1)} days` : 'N/A'}
                                        </td>
                                        {/* `current_spread_zscore` is `Optional[float] =
                                            None`, so `.toFixed(2)` on it THREW and one
                                            unrecorded pair took the whole table down
                                            with it. The half-life cell above already
                                            guards its own optional and renders 'N/A' —
                                            this cell now matches its sibling, and the
                                            amber "wide spread" highlight is applied only
                                            to a z-score that actually exists. */}
                                        <td className={`px-4 py-3 font-mono ${p.current_spread_zscore != null && Math.abs(p.current_spread_zscore) > 2 ? 'text-amber-600 dark:text-amber-400 font-bold' : ''}`}>
                                            {p.current_spread_zscore == null ? 'N/A' : `${p.current_spread_zscore.toFixed(2)}σ`}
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
