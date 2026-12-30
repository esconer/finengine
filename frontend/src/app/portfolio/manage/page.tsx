/**
 * Portfolio Management Page
 * Complete CRUD interface for portfolio management with currency toggle and risk analytics
 */

'use client';

import React, { useState, useEffect, useMemo, useRef } from 'react';
import Link from 'next/link';
import {
    Plus,
    DollarSign,
    TrendingUp,
    TrendingDown,
    RefreshCw,
    Filter,
    Edit2,
    Trash2,
    Check,
    X,
    AlertTriangle,
    Shield,
    Activity,
    UploadCloud,
    Scale,
    CheckCircle2
} from 'lucide-react';
import {
    PortfolioPosition,
    PortfolioSummary,
    PortfolioCreateRequest,
    PortfolioUpdateRequest,
    Currency
} from '@/types';
import { DashboardLayout } from '@/components/layout/DashboardLayout';
import { LoadingState } from '@/components/ui/LoadingState';
import { PortfolioStats } from '@/components/portfolio/PortfolioStats';
import { AddPositionModalSimple } from '@/components/portfolio/AddPositionModalSimple';
import { PortfolioDropzone } from '@/components/portfolio/PortfolioDropzone';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { analyticsApi, dataApi, portfolioApi } from '@/lib/api';
import { usePortfolioStore, useAnalyticsStore, useUIStore } from '@/lib/store';
import { cn, formatCurrency as sharedFormatCurrency, toDateOnlyString } from '@/lib/utils';
import {
    forecastRiskLevel,
    formatForecastPercent,
    formatForecastSignedPercent,
} from '@/lib/forecast-risk-format';

// Payload already carries snake_case calculated fields (PortfolioPosition)
type SimplePortfolioPosition = PortfolioPosition;

/**
 * A monetary value that PRESERVES absence.
 *
 * This helper used to be typed `(…): number` with a terminal `return 0`. Every
 * N/A guard written over its result was therefore dead code — `Number.isFinite(
 * monetaryValue(…))` is unconditionally true — so the `% Return` cell's N/A
 * branch at its call site could not be reached, and a holding the engine could
 * not cost rendered a green `+0.00%`.
 *
 * The two forms below differ only in the terminal case, and which one a call
 * site needs follows from what it does with an absent value:
 *   - a REDUCTION (`sum + …`) keeps the 0-absorbing form: an absent leg
 *     contributes nothing to a total stated over the legs that were measured.
 *   - anything rendering ONE holding's figure reads the nullable form, so the
 *     render can say N/A instead of publishing a fabricated zero.
 */
const measuredValue = (base: number | null | undefined, native: number | null | undefined): number | null => {
    if (typeof base === 'number' && Number.isFinite(base)) return base;
    if (typeof native === 'number' && Number.isFinite(native)) return native;
    return null;
};

/** The reduction form: an absent leg adds nothing rather than voiding the sum. */
const monetaryValue = (base: number | null | undefined, native: number | null | undefined): number => {
    return measuredValue(base, native) ?? 0;
};

/**
 * The three forecast columns, as TEXT, with absence preserved.
 *
 * `volatility_forecast` and `var_forecast` arrive as DECIMALS —
 * `analytics_engine.py:5937` `"volatility_forecast_units": "annualized"` and
 * `:5921` `"var_units": "1_day_cumulative_return_decimal"` — so the columns
 * have to multiply by 100. They did not, and printed `0.42%` for a 42% forecast
 * and `-0.03%` for a -3.1% VaR.
 *
 * The scale and the banding both come from `@/lib/forecast-risk-format`, the
 * one module `dashboard/forecast-risk` also goes through. Each helper returns
 * `null` — never a formatted string — when the engine published nothing, so a
 * caller cannot format an absence by accident, and each cell renders N/A on
 * `null`. A MEASURED zero still formats: 0 → `0.00%`, and a band.
 *
 * The risk band is read off the SAME `volatility_forecast` the volatility cell
 * above publishes, so the badge cannot contradict the number beside it.
 */
const forecastVolatilityText = (position: SimplePortfolioPosition) =>
    formatForecastPercent(position.volatility_forecast);

const forecastVarText = (position: SimplePortfolioPosition) =>
    formatForecastSignedPercent(position.var_forecast);

const forecastRisk = (position: SimplePortfolioPosition) =>
    forecastRiskLevel(position.volatility_forecast);

export default function PortfolioManagePage() {
    // State management
    const [positions, setPositions] = useState<SimplePortfolioPosition[]>([]);
    const [summary, setSummary] = useState<PortfolioSummary | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [isLoadingForecast, setIsLoadingForecast] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [forecastNotice, setForecastNotice] = useState<string | null>(null);
    const [isNormalizing, setIsNormalizing] = useState(false);
    const [isRefreshingPrices, setIsRefreshingPrices] = useState(false);
    const [actionMessage, setActionMessage] = useState<string | null>(null);
    const [currency, setCurrency] = useState<Currency>('INR');
    const { setPortfolioSnapshot, setPositionCount } = usePortfolioStore();
    const uiState = typeof useUIStore === 'function' ? useUIStore() : undefined;
    const isSimpleMode = uiState?.experienceMode === 'simple';
    const [showForecastCols, setShowForecastCols] = useState(false);
    const showForecast = !isSimpleMode || showForecastCols;
    const fetchSequence = useRef(0);

    // Modal states
    const [showAddModal, setShowAddModal] = useState(false);
    const [showImportModal, setShowImportModal] = useState(false);
    const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
    const [isDeleting, setIsDeleting] = useState(false);

    // Editing states
    const [editingTicker, setEditingTicker] = useState<string | null>(null);
    const [editingValues, setEditingValues] = useState<{
        quantity: number;
        buy_price: number;
        weight: number;
        custom_name: string;
        added_on: string;
    }>({
        quantity: 0,
        buy_price: 0,
        weight: 0,
        custom_name: '',
        added_on: ''
    });

    // Filter states
    const [searchQuery, setSearchQuery] = useState('');
    const [sortBy, setSortBy] = useState<keyof SimplePortfolioPosition>('current_value');
    const [sortDirection, setSortDirection] = useState<'asc' | 'desc'>('desc');

    // Fetch forecast risk data for all positions
    const fetchForecastRisk = async (positions: SimplePortfolioPosition[], sequence: number) => {
        try {
            setIsLoadingForecast(true);

            if (positions.length === 0) return;

            // Get unique tickers from positions
            const tickers = positions.map(p => p.ticker).join(',');

            const response = await analyticsApi.getForecastRisk({
                model: 'GARCH',
                horizon: 1,
                tickers
            });
            if (sequence !== fetchSequence.current) return;

            const data = (response as any)?.data || response;
            if (data) {
                // Surface backend null+flag contract (error / is_limited_history)
                setForecastNotice(
                    data.error
                        ? String(data.error)
                        : data.is_limited_history
                            ? 'Limited price history — forecasts may be unreliable.'
                            : null
                );
            }
            if (data && data.positions) {
                // Update positions with forecast risk data
                //
                // The RISK BAND is deliberately not stored here. It used to be
                // (`risk_level: getRiskLevel(vol)`) and read back by the badge,
                // which put a second copy of the banding rule on this page —
                // the copy that drifted into percent-space thresholds and made
                // every row green "Low". It is now derived at the render from
                // the same `volatility_forecast` the cell above publishes, via
                // the one shared helper, so there is nothing left to drift.
                const updatedPositions = positions.map(position => {
                    const tickerData = data.positions?.[position.ticker];
                    const vol =
                        tickerData && typeof tickerData.volatility_forecast === 'number'
                            ? tickerData.volatility_forecast
                            : undefined;
                    const varFc =
                        tickerData && typeof tickerData.var_forecast === 'number'
                            ? tickerData.var_forecast
                            : undefined;
                    return {
                        ...position,
                        volatility_forecast: vol,
                        var_forecast: varFc,
                    };
                });

                setPositions(updatedPositions);
            }
        } catch (err) {
            if (sequence !== fetchSequence.current) return;
            console.error('Failed to fetch forecast risk:', err);
            // No forecast data → N/A, never a fabricated risk classification
            setForecastNotice('Forecast risk unavailable — showing N/A.');
            const updatedPositions = positions.map(position => ({
                ...position,
                volatility_forecast: undefined,
                var_forecast: undefined
            }));
            setPositions(updatedPositions);
        } finally {
            if (sequence === fetchSequence.current) setIsLoadingForecast(false);
        }
    };

    // Fetch portfolio data
    const fetchPortfolio = async () => {
        const sequence = ++fetchSequence.current;
        try {
            setIsLoading(true);
            setError(null);

            const data = await portfolioApi.getPortfolio({ currency });
            if (sequence !== fetchSequence.current) return;

            // Preserve native fields for editing while using the API's explicit
            // base-currency fields for every displayed monetary value.
            const transformedPositions = data.positions.map((pos: any) => {
                const nativeCost = pos.quantity * pos.buy_price;
                const nativeCurrent = pos.current_value ?? pos.market_value ?? 0;
                const baseCost = monetaryValue(pos.total_cost_base, nativeCost);
                const baseCurrent = monetaryValue(pos.current_value_base, nativeCurrent);
                return {
                    ...pos,
                    total_cost: nativeCost,
                    unrealized_gain_loss: nativeCurrent - nativeCost,
                    unrealized_gain_loss_pct: nativeCost > 0 ? ((nativeCurrent - nativeCost) / nativeCost) * 100 : NaN,
                    current_value: nativeCurrent,
                    total_cost_base: baseCost,
                    current_value_base: baseCurrent,
                    market_value_base: monetaryValue(pos.market_value_base, baseCurrent),
                    unrealized_gain_loss_base: monetaryValue(
                        pos.unrealized_gain_loss_base,
                        baseCurrent - baseCost
                    ),
                    // A per-holding PERCENTAGE, so absence must survive to the
                    // render. Routed through `monetaryValue` the derived NaN
                    // (no usable cost basis) became a real 0 here, one step
                    // BEFORE the cell's guard ever ran — so the cell saw a
                    // measured 0.00% and had no way to tell it from a flat
                    // holding. `measuredValue` keeps it null and the cell
                    // renders N/A.
                    unrealized_gain_loss_pct_base: measuredValue(
                        pos.unrealized_gain_loss_pct_base,
                        baseCost > 0 ? ((baseCurrent - baseCost) / baseCost) * 100 : NaN
                    ),
                    buy_price_base: monetaryValue(pos.buy_price_base, pos.buy_price),
                    last_price_base: monetaryValue(pos.last_price_base, pos.last_price),
                };
            });

            setPositions(transformedPositions);
            setSummary({
                positions: transformedPositions,
                total_value: data.total_value,
                total_positions: data.total_positions,
                total_weight: data.total_weight,
                sectors: data.sectors,
                currency: data.currency,
                base_currency: data.base_currency,
                currency_provenance: data.currency_provenance,
                position_currencies: data.position_currencies
            });
            setPositionCount?.(data.total_positions);
            if (currency === 'INR') {
                setPortfolioSnapshot?.({
                    positions: transformedPositions,
                    total_value: data.total_value,
                    total_weight: data.total_weight,
                });
            }

            // Fire-and-forget: GARCH latency must not block first paint
            // (forecast columns have their own isLoadingForecast skeletons).
            void fetchForecastRisk(transformedPositions, sequence);
        } catch (err) {
            if (sequence !== fetchSequence.current) return;
            console.error('Failed to fetch portfolio:', err);
            setError('Failed to load portfolio data. Please try again.');
        } finally {
            if (sequence === fetchSequence.current) setIsLoading(false);
        }
    };

    // Initialize data
    useEffect(() => {
        fetchPortfolio();
    }, [currency]);

    // Handle currency toggle
    const handleCurrencyChange = (newCurrency: Currency) => {
        setCurrency(newCurrency);
    };

    // Normalize portfolio weights to 100%
    const handleNormalizeWeights = async () => {
        if (typeof portfolioApi?.normalizeWeights !== 'function') return;
        setIsNormalizing(true);
        setError(null);
        setActionMessage(null);
        try {
            const res = await portfolioApi.normalizeWeights();
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            setActionMessage(res?.message || 'Portfolio weights normalized to 100%.');
            await fetchPortfolio();
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Failed to normalize portfolio weights.');
        } finally {
            setIsNormalizing(false);
        }
    };

    // Force refresh held ticker prices
    const handleRefreshPrices = async () => {
        if (typeof dataApi?.refreshData !== 'function') return;
        const tickers = Array.from(
            new Set(positions.map(p => p.ticker).filter((t): t is string => Boolean(t && t.trim())))
        );
        if (tickers.length === 0) return;

        setIsRefreshingPrices(true);
        setError(null);
        setActionMessage(null);
        try {
            const res = (await dataApi.refreshData(tickers)) as unknown as {
                refreshed?: string[] | number;
                failed?: string[] | number;
                message?: string;
            };
            const refreshedCount = Array.isArray(res?.refreshed)
                ? res.refreshed.length
                : typeof res?.refreshed === 'number'
                    ? res.refreshed
                    : tickers.length;
            const failedCount = Array.isArray(res?.failed)
                ? res.failed.length
                : typeof res?.failed === 'number'
                    ? res.failed
                    : 0;
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            setActionMessage(
                res?.message ||
                `Refreshed prices for ${refreshedCount} ticker(s)${failedCount > 0 ? ` (${failedCount} failed)` : ''}.`
            );
            await fetchPortfolio();
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Failed to refresh held ticker prices.');
        } finally {
            setIsRefreshingPrices(false);
        }
    };

    // Add new position
    const handleAddPosition = async (positionData: PortfolioCreateRequest) => {
        try {
            await portfolioApi.addPosition(positionData);
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
            // Refresh portfolio data
            await fetchPortfolio();
        } catch (error) {
            console.error('Failed to add position:', error);
            throw error;
        }
    };

    // Update position
    const handleUpdatePosition = async (id: number, updates: PortfolioUpdateRequest) => {
        try {
            const position = positions.find(p => p.id === id);
            if (!position) throw new Error('Position not found');

            await portfolioApi.updatePosition(position.ticker, updates);
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }

            // Refresh portfolio data
            await fetchPortfolio();
        } catch (error) {
            console.error('Failed to update position:', error);
            throw error;
        }
    };

    // Focus return is the dialog wrapper's job: it records the opener when the
    // confirm mounts and hands focus back on teardown, skipping a row that a
    // successful delete has already removed.
    const closeDeleteConfirm = () => {
        setDeleteConfirm(null);
        setError(null);
    };

    // Delete position
    const handleDeletePosition = async (ticker: string) => {
        setIsDeleting(true);
        try {
            await portfolioApi.deletePosition(ticker);
            try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }

            // Refresh portfolio data
            await fetchPortfolio();
            closeDeleteConfirm();

            return true;
        } catch (error) {
            console.error('Failed to delete position:', error);
            throw error;
        } finally {
            setIsDeleting(false);
        }
    };

    // Quick edit functions
    const startEditing = (position: SimplePortfolioPosition) => {
        setEditingTicker(position.ticker);
        setEditingValues({
            quantity: position.quantity,
            buy_price: position.buy_price,
            weight: position.weight,
            custom_name: position.custom_name || '',
            added_on: position.added_on ? position.added_on.slice(0, 10) : toDateOnlyString(new Date())
        });
    };

    const cancelEditing = () => {
        setEditingTicker(null);
        setEditingValues({
            quantity: 0,
            buy_price: 0,
            weight: 0,
            custom_name: '',
            added_on: ''
        });
    };

    const saveEditing = async () => {
        if (!editingTicker) return;

        const position = positions.find(p => p.ticker === editingTicker);
        if (!position) return;

        // Block invalid input before the backend 422 arrives
        if (!(editingValues.quantity > 0) || !(editingValues.buy_price > 0)) {
            setError('Quantity and buy price must be greater than 0.');
            return;
        }

        const today = toDateOnlyString(new Date());
        const positionDate = position.added_on ? position.added_on.slice(0, 10) : '';
        const updates: PortfolioUpdateRequest = {
            quantity: editingValues.quantity,
            buy_price: editingValues.buy_price,
            weight: editingValues.weight,
            custom_name: editingValues.custom_name
        };
        if (editingValues.added_on && editingValues.added_on !== positionDate) {
            if (/^\d{4}-\d{2}-\d{2}$/.test(editingValues.added_on) && editingValues.added_on <= today) {
                updates.added_on = editingValues.added_on;
            } else {
                setError('Invalid buy date: must be a valid date, not in the future. Save cancelled.');
                return;
            }
        }

        try {
            await handleUpdatePosition(position.id, updates);
            setEditingTicker(null);
            setError(null);
        } catch (error) {
            setError(error instanceof Error ? error.message : 'Failed to save changes');
        }
    };

    // Handle sorting
    const handleSort = (field: keyof SimplePortfolioPosition) => {
        if (field === sortBy) {
            setSortDirection(sortDirection === 'asc' ? 'desc' : 'asc');
        } else {
            setSortBy(field);
            setSortDirection('desc');
        }
    };

    // Filter and sort positions
    const filteredPositions = useMemo(() => {
        return positions
            .filter(pos => {
                const matchesSearch = !searchQuery ||
                    pos.ticker.toLowerCase().includes(searchQuery.toLowerCase()) ||
                    (pos.custom_name && pos.custom_name.toLowerCase().includes(searchQuery.toLowerCase())) ||
                    (pos.sector && pos.sector.toLowerCase().includes(searchQuery.toLowerCase()));

                return matchesSearch;
            })
            .sort((a, b) => {
                const aVal = a[sortBy];
                const bVal = b[sortBy];

                if (typeof aVal === 'string' && typeof bVal === 'string') {
                    return sortDirection === 'asc'
                        ? aVal.localeCompare(bVal)
                        : bVal.localeCompare(aVal);
                }

                if (typeof aVal === 'number' && typeof bVal === 'number') {
                    return sortDirection === 'asc' ? aVal - bVal : bVal - aVal;
                }

                return 0;
            });
    }, [positions, searchQuery, sortBy, sortDirection]);

    // Calculate total portfolio metrics in the selected response currency.
    const { totalGainLoss, totalCost } = useMemo(() => ({
        totalGainLoss: positions.reduce(
            (sum, pos) => sum + monetaryValue(
                pos.unrealized_gain_loss_base,
                pos.unrealized_gain_loss
            ),
            0
        ),
        totalCost: positions.reduce(
            (sum, pos) => sum + monetaryValue(pos.total_cost_base, pos.total_cost),
            0
        ),
    }), [positions]);
    // The two SUMS above are reductions over the legs that were measured, so an
    // absent leg contributes nothing and they stay numbers. The RATIO is a
    // different kind of quantity: its fallback fires on a zero DENOMINATOR, not
    // on a missing summand. `totalCost > 0 ? … : 0` therefore published 0.00%
    // for a book it could not compute a return for — and because `totalGainLoss`
    // was also 0 on such a book, `0 >= 0` painted that withheld 0 green, so the
    // card read as a measured "no change" on a book that was never weighed.
    //
    // `null` states the third possibility: the cost basis is zero or absent, so
    // there is no return to report. This is the same shape the sibling card in
    // `PortfolioStats.tsx` already carries (`stats.avgGainLoss == null`).
    const totalGainLossPct = totalCost > 0 ? (totalGainLoss / totalCost) * 100 : null;

    const formatCurrency = (amount: number) =>
        sharedFormatCurrency(amount, currency);

    if (isLoading) {
        return (
            <DashboardLayout>
                <LoadingState
                    message="Fetching your investment data..."
                />
            </DashboardLayout>
        );
    }

    return (
        <DashboardLayout>
            <div className="space-y-6">
                {/* Header with Currency Toggle and Actions */}
                <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between space-y-4 lg:space-y-0">
                    <div>
                        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">
                            Portfolio Management
                        </h1>
                        <p className="text-gray-600 dark:text-gray-400 mt-1">
                            Manage your investment positions with real-time tracking
                        </p>
                        <p className="text-xs text-gray-500 dark:text-gray-400 mt-1">
                            Values are shown in {currency}; P&L uses current live FX.
                        </p>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                        {/* Currency Toggle */}
                        <div className="flex bg-gray-100 dark:bg-gray-800 rounded-lg p-1">
                            <button
                                onClick={() => handleCurrencyChange('USD')}
                                className={cn(
                                    'flex items-center space-x-2 px-3 py-1.5 rounded-md text-sm font-medium transition-all',
                                    currency === 'USD'
                                        ? 'bg-white dark:bg-gray-700 text-gray-900 dark:text-white shadow'
                                        : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white'
                                )}
                            >
                                <DollarSign className="w-4 h-4" />
                                <span>USD</span>
                            </button>
                            <button
                                onClick={() => handleCurrencyChange('INR')}
                                className={cn(
                                    'flex items-center space-x-2 px-3 py-1.5 rounded-md text-sm font-medium transition-all',
                                    currency === 'INR'
                                        ? 'bg-white dark:bg-gray-700 text-gray-900 dark:text-white shadow'
                                        : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white'
                                )}
                            >
                                <span className="text-lg">₹</span>
                                <span>INR</span>
                            </button>
                        </div>

                        {/* Action Buttons */}
                        <button
                            type="button"
                            onClick={handleNormalizeWeights}
                            disabled={isNormalizing || positions.length === 0}
                            aria-label="Normalize portfolio weights to 100%"
                            data-testid="normalize-weights-btn"
                            className="flex items-center space-x-2 px-3 py-2 text-sm font-medium text-violet-700 dark:text-violet-300 bg-violet-50 dark:bg-violet-950/40 border border-violet-200 dark:border-violet-800 rounded-lg hover:bg-violet-100 dark:hover:bg-violet-900/50 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-violet-500 transition-colors disabled:opacity-50"
                        >
                            <Scale className={cn("w-4 h-4", isNormalizing && "animate-pulse")} />
                            <span>{isNormalizing ? 'Normalizing...' : 'Normalize Weights'}</span>
                        </button>

                        <button
                            type="button"
                            onClick={handleRefreshPrices}
                            disabled={isRefreshingPrices || positions.length === 0}
                            aria-label="Force refresh held ticker prices"
                            data-testid="refresh-prices-btn"
                            className="flex items-center space-x-2 px-3 py-2 text-sm font-medium text-cyan-700 dark:text-cyan-300 bg-cyan-50 dark:bg-cyan-950/40 border border-cyan-200 dark:border-cyan-800 rounded-lg hover:bg-cyan-100 dark:hover:bg-cyan-900/50 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-cyan-500 transition-colors disabled:opacity-50"
                        >
                            <RefreshCw className={cn("w-4 h-4", isRefreshingPrices && "animate-spin")} />
                            <span>{isRefreshingPrices ? 'Refreshing...' : 'Refresh Prices'}</span>
                        </button>

                        <button
                            onClick={fetchPortfolio}
                            className="flex items-center space-x-2 px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300 bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 rounded-lg hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
                        >
                            <RefreshCw className="w-4 h-4" />
                            <span>Refresh</span>
                        </button>

                        <button
                            type="button"
                            onClick={() => setShowImportModal(true)}
                            className="flex items-center space-x-2 px-4 py-2 text-sm font-medium text-slate-800 dark:text-slate-200 bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-700 rounded-lg hover:bg-slate-50 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 transition-colors"
                        >
                            <UploadCloud className="w-4 h-4 text-blue-600 dark:text-blue-400" />
                            <span>Import CSV</span>
                        </button>

                        <button
                            onClick={() => setShowAddModal(true)}
                            className="flex items-center space-x-2 px-4 py-2 text-sm font-medium text-white bg-blue-600 border border-transparent rounded-lg hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 transition-colors"
                        >
                            <Plus className="w-4 h-4" />
                            <span>Add Position</span>
                        </button>
                    </div>
                </div>

                {/* Action Feedback Banner */}
                {actionMessage && (
                    <div
                        data-testid="manage-action-banner"
                        className="bg-emerald-50 dark:bg-emerald-900/20 border border-emerald-200 dark:border-emerald-800 rounded-lg p-4 flex flex-wrap items-center justify-between gap-3"
                    >
                        <div className="flex items-center space-x-2">
                            <CheckCircle2 className="w-5 h-5 text-emerald-600 dark:text-emerald-400 shrink-0" />
                            <p className="text-sm font-medium text-emerald-800 dark:text-emerald-200">{actionMessage}</p>
                        </div>
                        <button
                            type="button"
                            onClick={() => setActionMessage(null)}
                            className="text-xs font-semibold text-emerald-700 dark:text-emerald-300 hover:underline"
                        >
                            Dismiss
                        </button>
                    </div>
                )}

                {/* Error Display */}
                {error && (
                    <div
                        data-testid="manage-portfolio-error"
                        className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg p-4 flex flex-wrap items-center justify-between gap-3"
                    >
                        <div className="flex items-center space-x-2">
                            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 shrink-0" />
                            <p className="text-sm font-medium text-red-800 dark:text-red-200">{error}</p>
                        </div>
                        <button
                            type="button"
                            onClick={fetchPortfolio}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 hover:bg-red-700 text-white transition-colors"
                        >
                            <RefreshCw className="w-3.5 h-3.5" />
                            Retry
                        </button>
                    </div>
                )}

                {/* Forecast null+flag notice (error / is_limited_history) */}
                {forecastNotice && (
                    <div className="bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 rounded-lg p-4">
                        <div className="flex items-center space-x-2">
                            <AlertTriangle className="w-5 h-5 text-amber-600" />
                            <p className="text-sm font-medium text-amber-800 dark:text-amber-200">{forecastNotice}</p>
                        </div>
                    </div>
                )}

                {/* Portfolio Summary */}
                {summary && (
                    <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
                        <div className="bg-white dark:bg-gray-900 rounded-lg shadow p-6">
                            <div className="flex items-center">
                                <div className="flex-shrink-0">
                                    <DollarSign className="h-8 w-8 text-blue-600" />
                                </div>
                                <div className="ml-4">
                                    <p className="text-sm font-medium text-gray-500 dark:text-gray-400">Total Value</p>
                                    <p className="text-2xl font-semibold tabular-nums text-gray-900 dark:text-white">
                                        {formatCurrency(summary.total_value)}
                                    </p>
                                </div>
                            </div>
                        </div>

                        <div className="bg-white dark:bg-gray-900 rounded-lg shadow p-6">
                            <div className="flex items-center">
                                <div className="flex-shrink-0">
                                    {totalGainLoss >= 0 ? (
                                        <TrendingUp className="h-8 w-8 text-green-600" />
                                    ) : (
                                        <TrendingDown className="h-8 w-8 text-red-600" />
                                    )}
                                </div>
                                <div className="ml-4 min-w-0">
                                    <p className="text-sm font-medium text-gray-500 dark:text-gray-400">Total Gain/Loss</p>
                                    <p className={cn(
                                        'text-xl xl:text-2xl font-semibold tabular-nums whitespace-nowrap',
                                        totalGainLoss >= 0 ? 'text-green-600' : 'text-red-600'
                                    )}>
                                        {totalGainLoss >= 0 ? '+' : ''}
                                        {formatCurrency(totalGainLoss)}
                                    </p>
                                    <p className={cn(
                                        'text-sm tabular-nums',
                                        // No colour on the withheld state: green
                                        // reads as "no change" and red as "a loss",
                                        // and the data supports neither claim.
                                        totalGainLossPct === null
                                            ? ''
                                            : totalGainLoss >= 0 ? 'text-green-600' : 'text-red-600'
                                    )}>
                                        {totalGainLossPct === null
                                            ? 'N/A'
                                            : `${totalGainLoss >= 0 ? '+' : ''}${totalGainLossPct.toFixed(2)}%`}
                                    </p>
                                </div>
                            </div>
                        </div>

                        <div className="bg-white dark:bg-gray-900 rounded-lg shadow p-6">
                            <div className="flex items-center">
                                <div className="flex-shrink-0">
                                    <Filter className="h-8 w-8 text-purple-600" />
                                </div>
                                <div className="ml-4">
                                    <p className="text-sm font-medium text-gray-500 dark:text-gray-400">Positions</p>
                                    <p className="text-2xl font-semibold tabular-nums text-gray-900 dark:text-white">
                                        {summary.total_positions}
                                    </p>
                                </div>
                            </div>
                        </div>

                        <div className="bg-white dark:bg-gray-900 rounded-lg shadow p-6">
                            <div className="flex items-center">
                                <div className="flex-shrink-0">
                                    <TrendingUp className="h-8 w-8 text-orange-600" />
                                </div>
                                <div className="ml-4">
                                    <p className="text-sm font-medium text-gray-500 dark:text-gray-400">Avg Weight</p>
                                    <p className="text-2xl font-semibold tabular-nums text-gray-900 dark:text-white">
                                        {summary.total_positions > 0
                                            ? ((summary.total_weight / summary.total_positions) * 100).toFixed(1)
                                            : '0'
                                        }%
                                    </p>
                                </div>
                            </div>
                        </div>
                    </div>
                )}

                {/* Search Filter */}
                {positions.length > 0 && (
                    <div className="bg-white dark:bg-gray-900 rounded-lg shadow p-4">
                        <div className="flex items-center space-x-4">
                            <div className="flex-1">
                                <input
                                    id="portfolio-search"
                                    type="text"
                                    // A placeholder is not an accessible name: it
                                    // vanishes on focus and is skipped by several
                                    // screen readers. This names the control.
                                    aria-label="Search positions by ticker, name, or sector"
                                    placeholder="Search by ticker, name, or sector..."
                                    value={searchQuery}
                                    onChange={(e) => setSearchQuery(e.target.value)}
                                    className="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 dark:bg-gray-800 dark:text-white"
                                />
                            </div>
                            {isSimpleMode && (
                                <button
                                    type="button"
                                    onClick={() => setShowForecastCols((prev) => !prev)}
                                    className="px-3 py-2 text-xs font-medium rounded-lg border border-gray-300 dark:border-gray-600 text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800 transition-colors shrink-0"
                                >
                                    {showForecastCols ? 'Hide GARCH Forecasts' : 'Show GARCH Forecasts'}
                                </button>
                            )}
                        </div>
                    </div>
                )}

                {/* Portfolio Statistics */}
                {positions.length > 0 && (
                    <PortfolioStats
                        positions={positions}
                        currency={currency}
                    />
                )}

                {/* Portfolio Table with CRUD Operations */}
                {positions.length > 0 ? (
                    <div className="bg-white dark:bg-gray-900 rounded-lg shadow overflow-hidden">
                        <div className="overflow-x-auto">
                            <table className="min-w-full divide-y divide-gray-200 dark:divide-gray-700 tabular-nums">
                                <thead className="bg-gray-50 dark:bg-gray-800">
                                    <tr>
                                        <th
                                            className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700"
                                            onClick={() => handleSort('ticker')}
                                        >
                                            Symbol {sortBy === 'ticker' && (sortDirection === 'asc' ? '↑' : '↓')}
                                        </th>
                                        <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                                            Quantity
                                        </th>
                                        <th
                                            className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700"
                                            onClick={() => handleSort('buy_price')}
                                        >
                                            Buy Price {sortBy === 'buy_price' && (sortDirection === 'asc' ? '↑' : '↓')}
                                        </th>
                                        <th
                                            className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700"
                                            onClick={() => handleSort('added_on')}
                                        >
                                            Buy Date {sortBy === 'added_on' && (sortDirection === 'asc' ? '↑' : '↓')}
                                        </th>
                                        <th
                                            className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700"
                                            onClick={() => handleSort('weight')}
                                        >
                                            Weight {sortBy === 'weight' && (sortDirection === 'asc' ? '↑' : '↓')}
                                        </th>
                                        <th
                                            className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700"
                                            onClick={() => handleSort('current_value')}
                                        >
                                            Current Value {sortBy === 'current_value' && (sortDirection === 'asc' ? '↑' : '↓')}
                                        </th>
                                        <th
                                            className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700"
                                            onClick={() => handleSort('unrealized_gain_loss')}
                                        >
                                            Gain/Loss {sortBy === 'unrealized_gain_loss' && (sortDirection === 'asc' ? '↑' : '↓')}
                                        </th>
                                        <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                                            % Return
                                        </th>
                                        {showForecast && (
                                            <>
                                                <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                                                    Volatility Forecast
                                                </th>
                                                <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                                                    VaR Forecast
                                                </th>
                                                <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                                                    Risk Level
                                                </th>
                                            </>
                                        )}
                                        <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                                            Actions
                                        </th>
                                    </tr>
                                </thead>
                                <tbody className="bg-white dark:bg-gray-900 divide-y divide-gray-200 dark:divide-gray-700">
                                    {filteredPositions.map((position) => (
                                        <tr key={position.id ?? position.ticker} className="hover:bg-gray-50 dark:hover:bg-gray-800">
                                            <td className="px-6 py-4 whitespace-nowrap">
                                                <div>
                                                    <div className="text-sm font-medium text-gray-900 dark:text-white">
                                                        {editingTicker === position.ticker ? (
                                                            <input
                                                                type="text"
                                                                aria-label={`Custom name for ${position.ticker}`}
                                                                value={editingValues.custom_name || ''}
                                                                onChange={(e) => setEditingValues(prev => ({ ...prev, custom_name: e.target.value }))}
                                                                className="w-full px-2 py-1 bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 text-gray-900 dark:text-white rounded text-sm"
                                                                placeholder="Custom name"
                                                            />
                                                        ) : (
                                                            <>
                                                                <Link
                                                                    href={`/dashboard/equity-research?ticker=${encodeURIComponent(position.ticker)}`}
                                                                    className="hover:text-blue-600 dark:hover:text-blue-400 hover:underline"
                                                                >
                                                                    {position.ticker}
                                                                </Link>
                                                                {position.custom_name && (
                                                                    <div className="text-xs text-gray-500 dark:text-gray-400 mt-1">
                                                                        {position.custom_name}
                                                                    </div>
                                                                )}
                                                            </>
                                                        )}
                                                    </div>
                                                    <div className="text-sm text-gray-500 dark:text-gray-400">
                                                        {position.sector}
                                                    </div>
                                                </div>
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {editingTicker === position.ticker ? (
                                                    <input
                                                        type="number"
                                                        value={editingValues.quantity}
                                                        onChange={(e) => setEditingValues(prev => ({ ...prev, quantity: parseFloat(e.target.value) || 0 }))}
                                                        aria-label={`Quantity for ${position.ticker}`}
                                                        className="w-20 px-2 py-1 bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 text-gray-900 dark:text-white rounded text-sm"
                                                        step="0.01"
                                                    />
                                                ) : (
                                                    typeof position.quantity === 'number' && Number.isFinite(position.quantity)
                                                        ? position.quantity.toLocaleString(currency === 'INR' ? 'en-IN' : 'en-US')
                                                        : 'N/A'
                                                )}
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {editingTicker === position.ticker ? (
                                                    <input
                                                        type="number"
                                                        value={editingValues.buy_price}
                                                        onChange={(e) => setEditingValues(prev => ({ ...prev, buy_price: parseFloat(e.target.value) || 0 }))}
                                                        aria-label={`Buy price for ${position.ticker}`}
                                                        className="w-24 px-2 py-1 bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 text-gray-900 dark:text-white rounded text-sm"
                                                        step="0.01"
                                                    />
                                                ) : (
                                                    formatCurrency(monetaryValue(position.buy_price_base, position.buy_price))
                                                )}
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {editingTicker === position.ticker ? (
                                                    <input
                                                        type="date"
                                                        value={editingValues.added_on}
                                                        max={toDateOnlyString(new Date())}
                                                        onChange={(e) => setEditingValues(prev => ({ ...prev, added_on: e.target.value }))}
                                                        aria-label={`Buy date for ${position.ticker}`}
                                                        className="w-32 px-2 py-1 bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 text-gray-900 dark:text-white rounded text-sm"
                                                    />
                                                ) : (
                                                    position.added_on ? position.added_on.slice(0, 10) : '—'
                                                )}
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {typeof position.weight === 'number'
                                                    ? `${(position.weight * 100).toFixed(2)}%`
                                                    : <span className="text-gray-500">N/A</span>}
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {formatCurrency(monetaryValue(position.current_value_base, position.current_value))}
                                            </td>
                                            <td className={cn(
                                                "px-6 py-4 whitespace-nowrap text-sm font-medium",
                                                monetaryValue(position.unrealized_gain_loss_base, position.unrealized_gain_loss) >= 0 ? "text-green-600" : "text-red-600"
                                            )}>
                                                {monetaryValue(position.unrealized_gain_loss_base, position.unrealized_gain_loss) >= 0 ? '+' : ''}
                                                {formatCurrency(monetaryValue(position.unrealized_gain_loss_base, position.unrealized_gain_loss))}
                                            </td>
                                            <td className={cn(
                                                "px-6 py-4 whitespace-nowrap text-sm font-medium",
                                                monetaryValue(position.unrealized_gain_loss_base, position.unrealized_gain_loss) >= 0 ? "text-green-600" : "text-red-600"
                                            )}>
                                                {(() => {
                                                    // The guard reads the RAW nullable field, not the
                                                    // post-helper value: `monetaryValue` absorbed the
                                                    // absent case as 0, so this N/A branch was
                                                    // unreachable and every uncostable holding showed a
                                                    // green +0.00%.
                                                    const pct = measuredValue(
                                                        position.unrealized_gain_loss_pct_base,
                                                        position.unrealized_gain_loss_pct
                                                    );
                                                    return pct === null ? (
                                                        <span className="text-gray-500">N/A</span>
                                                    ) : (
                                                        `${monetaryValue(position.unrealized_gain_loss_base, position.unrealized_gain_loss) >= 0 ? '+' : ''}${pct.toFixed(2)}%`
                                                    );
                                                })()}
                                            </td>
                                            {showForecast && (
                                            <>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {isLoadingForecast ? (
                                                    <div className="flex items-center space-x-1">
                                                        <Activity className="w-3 h-3 animate-pulse" />
                                                        <span>Loading...</span>
                                                    </div>
                                                ) : forecastVolatilityText(position) !== null ? (
                                                    <div className="flex items-center space-x-1">
                                                        <Activity className="w-4 h-4 text-blue-500" />
                                                        <span>{forecastVolatilityText(position)}</span>
                                                    </div>
                                                ) : (
                                                    <span className="text-gray-500">N/A</span>
                                                )}
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white">
                                                {isLoadingForecast ? (
                                                    <div className="flex items-center space-x-1">
                                                        <Activity className="w-3 h-3 animate-pulse" />
                                                        <span>Loading...</span>
                                                    </div>
                                                ) : forecastVarText(position) !== null ? (
                                                    <div className="flex items-center space-x-1">
                                                        <AlertTriangle className="w-4 h-4 text-orange-500" />
                                                        <span className={cn(
                                                            "font-medium",
                                                            position.var_forecast != null && position.var_forecast >= 0 ? "text-green-600" : "text-red-600"
                                                        )}>
                                                            {forecastVarText(position)}
                                                        </span>
                                                    </div>
                                                ) : (
                                                    <span className="text-gray-500">N/A</span>
                                                )}
                                            </td>
                                            <td className="px-6 py-4 whitespace-nowrap text-sm">
                                                {isLoadingForecast ? (
                                                    <div className="flex items-center space-x-1">
                                                        <Activity className="w-3 h-3 animate-pulse" />
                                                        <span>Loading...</span>
                                                    </div>
                                                ) : forecastRisk(position) !== null ? (
                                                    <span className={cn(
                                                        "inline-flex items-center px-2 py-1 rounded-full text-xs font-medium",
                                                        forecastRisk(position) === 'Low' ? "bg-green-100 text-green-800 dark:bg-green-900/20 dark:text-green-400" :
                                                        forecastRisk(position) === 'Medium' ? "bg-yellow-100 text-yellow-800 dark:bg-yellow-900/20 dark:text-yellow-400" :
                                                        "bg-red-100 text-red-800 dark:bg-red-900/20 dark:text-red-400"
                                                    )}>
                                                        <Shield className="w-3 h-3 mr-1" />
                                                        {forecastRisk(position)}
                                                    </span>
                                                ) : (
                                                    <span className="text-gray-500">N/A</span>
                                                )}
                                            </td>
                                            </>
                                            )}
                                            <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-500 dark:text-gray-400">
                                                {editingTicker === position.ticker ? (
                                                    <div className="flex items-center space-x-2">
                                                        <button
                                                            type="button"
                                                            onClick={saveEditing}
                                                            className="text-green-600 dark:text-green-400 hover:text-green-900 dark:hover:text-green-300"
                                                            aria-label={`Save ${position.ticker}`}
                                                        >
                                                            <Check className="w-4 h-4" />
                                                        </button>
                                                        <button
                                                            type="button"
                                                            onClick={cancelEditing}
                                                            className="text-red-600 dark:text-red-400 hover:text-red-900 dark:hover:text-red-300"
                                                            aria-label={`Cancel editing ${position.ticker}`}
                                                        >
                                                            <X className="w-4 h-4" />
                                                        </button>
                                                    </div>
                                                ) : (
                                                    <div className="flex items-center space-x-2.5">
                                                        <Link
                                                            href={`/dashboard/action-center?ticker=${encodeURIComponent(position.ticker)}`}
                                                            className="text-xs font-medium text-indigo-600 dark:text-indigo-400 hover:text-indigo-900 dark:hover:text-indigo-300 hover:underline"
                                                        >
                                                            Evaluate
                                                        </Link>
                                                        <button
                                                            type="button"
                                                            onClick={() => startEditing(position)}
                                                            className="text-blue-600 dark:text-blue-400 hover:text-blue-900 dark:hover:text-blue-300"
                                                            aria-label={`Edit ${position.ticker}`}
                                                        >
                                                            <Edit2 className="w-4 h-4" />
                                                        </button>
                                                        <button
                                                            type="button"
                                                            onClick={() => setDeleteConfirm(position.ticker)}
                                                            className="text-red-600 dark:text-red-400 hover:text-red-900 dark:hover:text-red-300"
                                                            aria-label={`Delete ${position.ticker}`}
                                                        >
                                                            <Trash2 className="w-4 h-4" />
                                                        </button>
                                                    </div>
                                                )}
                                            </td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    </div>
                ) : (
                    <div className="bg-white dark:bg-gray-900 rounded-lg shadow p-12 text-center">
                        <Plus className="mx-auto h-12 w-12 text-gray-400" />
                        <h3 className="mt-2 text-sm font-medium text-gray-900 dark:text-white">No positions</h3>
                        <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
                            Get started by adding your first portfolio position.
                        </p>
                        <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
                            <button
                                type="button"
                                onClick={() => setShowAddModal(true)}
                                className="inline-flex items-center px-4 py-2 border border-transparent shadow-sm text-sm font-medium rounded-md text-white bg-blue-600 hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500"
                            >
                                <Plus className="-ml-1 mr-2 h-5 w-5" />
                                Add Position
                            </button>
                            <button
                                type="button"
                                onClick={() => setShowImportModal(true)}
                                className="inline-flex items-center px-4 py-2 border border-slate-300 dark:border-slate-700 shadow-sm text-sm font-medium rounded-md text-slate-800 dark:text-slate-200 bg-white dark:bg-slate-800 hover:bg-slate-50 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500"
                            >
                                <UploadCloud className="-ml-1 mr-2 h-5 w-5 text-blue-600 dark:text-blue-400" />
                                Import CSV
                            </button>
                        </div>
                    </div>
                )}

                {/* Add Position Modal */}
                <AddPositionModalSimple
                    isOpen={showAddModal}
                    onClose={() => setShowAddModal(false)}
                    onAdd={handleAddPosition}
                    currency={currency}
                />

                {/* Import Portfolio CSV Dropzone Modal */}
                <PortfolioDropzone
                    isOpen={showImportModal}
                    onClose={() => setShowImportModal(false)}
                    onSuccess={() => {
                        try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
                        fetchPortfolio();
                    }}
                />

                {/* Delete Confirmation Dialog */}
                <Dialog
                    open={deleteConfirm !== null}
                    onOpenChange={(open) => { if (!open) closeDeleteConfirm(); }}
                >
                    <DialogContent
                        className="max-w-md gap-0 rounded-lg bg-white dark:bg-gray-900"
                        closeOnOutsideClick={false}
                    >
                        {deleteConfirm !== null && (
                            <>
                                <DialogTitle className="text-lg font-medium text-gray-900 dark:text-white mb-4">
                                    Confirm Delete
                                </DialogTitle>
                                <p className="text-gray-600 dark:text-gray-400 mb-4">
                                    Are you sure you want to delete position {deleteConfirm}? This action cannot be undone.
                                </p>
                                {error && (
                                    <p className="text-sm text-red-600 dark:text-red-400 mb-4">{error}</p>
                                )}
                                <div className="flex justify-end space-x-3">
                                    <button
                                        onClick={closeDeleteConfirm}
                                        className="px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300 bg-gray-100 dark:bg-gray-800 border border-gray-300 dark:border-gray-600 rounded-md hover:bg-gray-200 dark:hover:bg-gray-700"
                                    >
                                        Cancel
                                    </button>
                                    <button
                                        onClick={async () => {
                                            try {
                                                await handleDeletePosition(deleteConfirm);
                                            } catch (err) {
                                                // Keep the dialog open and surface the real message
                                                setError(err instanceof Error ? err.message : 'Failed to delete position');
                                            }
                                        }}
                                        disabled={isDeleting}
                                        className="px-4 py-2 text-sm font-medium text-white bg-red-600 border border-transparent rounded-md hover:bg-red-700 disabled:opacity-50"
                                    >
                                        {isDeleting ? 'Deleting…' : 'Delete'}
                                    </button>
                                </div>
                            </>
                        )}
                    </DialogContent>
                </Dialog>
            </div>
        </DashboardLayout>
    );
}