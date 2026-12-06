import { create } from 'zustand';
import { persist } from 'zustand/middleware';
import { portfolioApi, analyticsApi, dataApi } from './api';
import { WebSocketClient } from './websocket';
import { escapeCsvCell } from './utils';
import { PortfolioCreateRequest, PortfolioUpdateRequest } from '@/types';
import type { HistoryCoverage, HistoryWarning } from './historyFormat';

// Holding-window disclosure vocabulary lives in one place so every consumer
// (pages, AI-context composition) reads the same provenance fields. Re-exported
// here because the analytics store is the app-wide import site for analytics
// payload shapes.
export type {
    AnalyticsStartSource,
    HistoryCoverage,
    HistoryWarning,
    TickerHistoryCoverage,
} from './historyFormat';
export {
    ANALYTICS_START_SOURCES,
    MIN_ANNUALIZE_OBSERVATIONS,
} from './historyFormat';

/**
 * The disclosure slice every analytics payload may carry. Payload fields the
 * app does not type yet stay reachable through the index signature.
 */
export interface AnalyticsDisclosurePayload {
    realizedRisk?: {
        history_coverage?: HistoryCoverage | null;
        positions?: Record<string, Record<string, unknown>> | null;
        warnings?: HistoryWarning[] | null;
    } | null;
    [key: string]: any;
}

// Types
export interface PortfolioPosition {
    id: number;
    ticker: string;
    weight: number;
    quantity?: number;
    buy_price?: number;
    last_price: number;
    market_value: number;
    native_currency?: string;
    value_currency?: string;
    fx_rate?: number | null;
    fx_provenance?: Record<string, unknown>;
    market_value_base?: number | null;
    buy_price_base?: number | null;
    last_price_base?: number | null;
    current_value_base?: number | null;
    total_cost_base?: number | null;
    unrealized_gain_loss_base?: number | null;
    unrealized_gain_loss_pct_base?: number | null;
    sector: string;
    industry: string;
    custom_name?: string;
    added_on: string;
    updated_on: string;
}

export interface PortfolioStore {
    positions: PortfolioPosition[];
    selectedTickers: string[];
    isLoading: boolean;
    error: string | null;

    /**
     * The book's total value, or `null` when no payload has published one.
     *
     * Typed nullable on purpose: `totalValue || 0` turned "the payload said
     * nothing" into a measured ₹0.00, which on screen is indistinguishable from
     * an empty book that really is worth zero. `dashboard/page.tsx` is already
     * hardened against this laundering ("NaN || 0 is 0, which turns a broken
     * payload into a confident ₹0.00") but it can only harden what the store
     * hands it — a `null` reaches that guard and renders N/A, a laundered 0 does
     * not. A consumer that wants a number must measure, not default.
     */
    totalValue: number | null;
    totalWeight: number;
    positionCount: number;

    // Actions
    fetchPortfolio: () => Promise<boolean>;
    setPositionCount: (count: number) => void;
    setPortfolioSnapshot: (snapshot: {
        positions: PortfolioPosition[] | null;
        total_value: number | null;
        total_weight: number | null;
    }) => void;
    addPosition: (position: {
        ticker: string;
        weight: number;
        quantity: number;
        buy_price: number;
        region?: string;
        custom_name?: string;
    }) => Promise<void>;
    bulkAddPositions: (positions: Array<{
        ticker: string;
        weight: number;
        quantity: number;
        buy_price: number;
        region?: string;
        custom_name?: string;
    }>, autoNormalize?: boolean) => Promise<void>;
    updatePosition: (ticker: string, updates: {
        weight?: number;
        quantity?: number;
        buy_price?: number;
        custom_name?: string;
    }) => Promise<void>;
    removePosition: (ticker: string) => Promise<void>;
    setSelectedTickers: (tickers: string[]) => void;
    clearError: () => void;
    clearPositions: () => void;
}

export type ExperienceMode = 'simple' | 'pro';
export type AnalyticsWindow = '3M' | '6M' | '1Y' | '3Y' | 'HELD';

export interface UIStore {
    darkMode: boolean;
    sidebarOpen: boolean;
    liveDataMode: boolean;
    lastUpdated: string | null;
    experienceMode: ExperienceMode;
    analyticsWindow: AnalyticsWindow;

    // Actions
    toggleDarkMode: () => void;
    toggleSidebar: () => void;
    toggleLiveDataMode: () => void;
    updateLastUpdated: () => void;
    setExperienceMode: (mode: ExperienceMode) => void;
    toggleExperienceMode: () => void;
    setAnalyticsWindow: (window: AnalyticsWindow) => void;
}

export interface AnalyticsStore {
    cache: Map<string, any>;
    isCalculating: boolean;
    realTimeData: {
        analyticsData: AnalyticsDisclosurePayload;
        marketData: any;
        portfolioData: any;
        lastUpdate: string | null;
        isConnected: boolean;
    };

    // Actions
    setCachedData: (key: string, data: any) => void;
    getCachedData: (key: string) => any;
    clearCache: () => void;
    clearCacheKey: (key: string) => void;
    updateRealTimeData: (type: string, data: any) => void;
    setWebSocketConnection: (connected: boolean) => void;
}

// Coalesce StrictMode/route refreshes for the same shared portfolio snapshot.
let portfolioFetchInFlight: Promise<boolean> | null = null;

/**
 * A total value, or `null` when the payload published none.
 *
 * `?? null` is not enough: a `NaN` from an upstream computation is not absence,
 * but it is equally not a measurement, and storing it would let the `number`
 * half of `totalValue: number | null` vouch for a figure no engine produced.
 * `0` is a real measurement and survives unchanged.
 */
const measuredTotal = (value: number | null | undefined): number | null =>
    typeof value === 'number' && Number.isFinite(value) ? value : null;

async function waitForPortfolioFetch(): Promise<void> {
    const pending = portfolioFetchInFlight;
    if (pending) await pending;
}

// Portfolio Store
export const usePortfolioStore = create<PortfolioStore>()(
    persist(
        (set, get) => ({
            positions: [],
            selectedTickers: [],
            isLoading: false,
            error: null,
            totalValue: 0,
            totalWeight: 0,
            positionCount: 0,

            fetchPortfolio: async () => {
                if (portfolioFetchInFlight) return portfolioFetchInFlight;

                const request = (async () => {
                    set({ isLoading: true, error: null });
                    try {
                        const data = await portfolioApi.getPortfolio();
                        set({
                            positions: data.positions || [],
                            // Same contract as `setPortfolioSnapshot`: an absent
                            // total is `null`, not a fabricated 0. `NaN || 0` is
                            // 0, which is exactly the laundering the dashboard
                            // page's guard exists to catch.
                            totalValue: measuredTotal(data.total_value),
                            totalWeight: data.total_weight || 0,
                            positionCount: data.total_positions ?? data.positions?.length ?? 0,
                            isLoading: false,
                        });
                        useUIStore.getState().updateLastUpdated();
                        return true;
                    } catch (error: any) {
                        set({
                            error: error?.message || 'Failed to fetch portfolio',
                            isLoading: false,
                        });
                        return false;
                    }
                })();

                portfolioFetchInFlight = request;
                try {
                    return await request;
                } finally {
                    if (portfolioFetchInFlight === request) {
                        portfolioFetchInFlight = null;
                    }
                }
            },

            setPositionCount: (count) => {
                set({ positionCount: Math.max(0, Math.floor(count || 0)) });
            },

            setPortfolioSnapshot: (snapshot) => {
                // One read of each raw field, then the whole object derives from
                // it. The previous version substituted `[]` into `positions` on
                // one line and read `snapshot.positions.length` off the RAW
                // field on the next: the substitution did not protect the read
                // below it, so an absent `positions` raised
                // "Cannot read properties of undefined (reading 'length')".
                const positions = snapshot.positions ?? [];
                set({
                    positions,
                    // `|| 0` published ₹0.00 for a payload that carried no total.
                    // `null` reaches the dashboard's existing guard and renders
                    // N/A; a measured 0 stays a measured 0.
                    //
                    // Non-finite is absence too: `NaN` is a number the type would
                    // then vouch for but no payload ever measured, which is the
                    // same fabrication one layer down. `?? null` alone lets NaN
                    // through, so the check is explicit.
                    totalValue: measuredTotal(snapshot.total_value),
                    totalWeight: snapshot.total_weight ?? 0,
                    positionCount: positions.length,
                    error: null,
                });
                useUIStore.getState().updateLastUpdated();
            },

            addPosition: async (positionData) => {
                set({ isLoading: true, error: null });
                try {
                    // Ensure region has a default value if not provided (INR/NSE-first product)
                    const completePositionData = {
                        ...positionData,
                        region: positionData.region
                    };
                    const newPosition = await portfolioApi.addPosition(completePositionData);
                    const currentPositions = get().positions;
                    set({
                        positions: [...currentPositions, newPosition],
                        isLoading: false,
                    });
                    // Invalidate cached analytics and refresh portfolio totals
                    useAnalyticsStore.getState().clearCache();
                    await waitForPortfolioFetch();
                    await get().fetchPortfolio();
                } catch (error: any) {
                    set({
                        error: error?.message || 'Failed to add position',
                        isLoading: false,
                    });
                }
            },

            bulkAddPositions: async (positions, autoNormalize = true) => {
                set({ isLoading: true, error: null });
                try {
                    // Ensure all positions have required region field
                    const completePositions = positions.map(position => ({
                        ...position,
                        region: position.region
                    }));
                    const result = await portfolioApi.bulkAddPositions({
                        positions: completePositions,
                        auto_normalize: autoNormalize,
                    });
                    set({ isLoading: false });
                    // Invalidate cached analytics and refresh portfolio data
                    useAnalyticsStore.getState().clearCache();
                    await waitForPortfolioFetch();
                    await get().fetchPortfolio();
                    // Surface partial import failures (fetchPortfolio clears error first)
                    if (result.failed > 0) {
                        set({
                            error: `${result.failed} of ${result.added + result.failed} positions failed to add`,
                        });
                    }
                } catch (error: any) {
                    set({
                        error: error?.message || 'Failed to add positions',
                        isLoading: false,
                    });
                }
            },

            updatePosition: async (ticker, updates) => {
                set({ isLoading: true, error: null });
                try {
                    await portfolioApi.updatePosition(ticker, updates);
                    // Invalidate cached analytics and refresh portfolio data
                    useAnalyticsStore.getState().clearCache();
                    await waitForPortfolioFetch();
                    await get().fetchPortfolio();
                } catch (error: any) {
                    set({
                        error: error?.message || 'Failed to update position',
                        isLoading: false,
                    });
                }
            },

            removePosition: async (ticker) => {
                set({ isLoading: true, error: null });
                try {
                    await portfolioApi.deletePosition(ticker);
                    const currentPositions = get().positions;
                    set({
                        positions: currentPositions.filter(p => p.ticker !== ticker),
                        isLoading: false,
                    });
                    // Invalidate cached analytics and refresh portfolio totals
                    useAnalyticsStore.getState().clearCache();
                    await waitForPortfolioFetch();
                    await get().fetchPortfolio();
                } catch (error: any) {
                    set({
                        error: error?.message || 'Failed to remove position',
                        isLoading: false,
                    });
                }
            },

            setSelectedTickers: (tickers) => {
                set({ selectedTickers: tickers });
            },

            clearError: () => {
                set({ error: null });
            },

            clearPositions: () => {
                useAnalyticsStore.getState().clearCache();
                set({
                    positions: [],
                    selectedTickers: [],
                    totalValue: 0,
                    totalWeight: 0,
                    positionCount: 0,
                    error: null,
                });
            },
        }),
        {
            name: 'portfolio-store',
            partialize: (state) => ({
                positions: state.positions,
                selectedTickers: state.selectedTickers,
                // Persist totals with positions so the hydration window never
                // sees non-empty positions against totalValue === 0 (zero-state invariant)
                //
                // `totalValue` is `number | null`, and that survives the
                // round-trip through storage as itself: a persisted `null`
                // rehydrates to the ABSENT state and the dashboard's guard
                // renders N/A, which is the whole point of the nullable type. It
                // must NOT be coerced to 0 on the way in or out — that is the
                // laundering this shape exists to prevent.
                totalValue: state.totalValue,
                totalWeight: state.totalWeight,
            }),
        }
    )
);

// UI Store
// ponytail: useDashboardPreferences (useRealTime.ts) keeps a second darkMode copy —
// zero callers today; delete it when dashboard prefs are consolidated (04-B19)
export const useUIStore = create<UIStore>()(
    persist(
        (set) => ({
            darkMode: false,
            sidebarOpen: true,
            liveDataMode: true,
            lastUpdated: null,
            experienceMode: 'simple',
            analyticsWindow: '1Y',

            toggleDarkMode: () => {
                set((state) => {
                    const newDarkMode = !state.darkMode;
                    // Apply dark mode to document
                    if (typeof document !== 'undefined') {
                        document.documentElement.classList.toggle('dark', newDarkMode);
                    }
                    return { darkMode: newDarkMode };
                });
            },

            toggleSidebar: () => {
                set((state) => ({ sidebarOpen: !state.sidebarOpen }));
            },

            toggleLiveDataMode: () => {
                set((state) => ({ liveDataMode: !state.liveDataMode }));
            },

            updateLastUpdated: () => {
                set({ lastUpdated: new Date().toISOString() });
            },

            setExperienceMode: (mode: ExperienceMode) => {
                set({ experienceMode: mode });
            },

            toggleExperienceMode: () => {
                set((state) => ({
                    experienceMode: state.experienceMode === 'simple' ? 'pro' : 'simple',
                }));
            },

            setAnalyticsWindow: (analyticsWindow: AnalyticsWindow) => {
                set({ analyticsWindow });
            },
        }),
        {
            name: 'ui-store',
            partialize: (state) => ({
                darkMode: state.darkMode,
                sidebarOpen: state.sidebarOpen,
                liveDataMode: state.liveDataMode,
                experienceMode: state.experienceMode,
                analyticsWindow: state.analyticsWindow,
            }),
        }
    )
);

// Analytics Store
export const useAnalyticsStore = create<AnalyticsStore>((set, get) => ({
    cache: new Map(),
    isCalculating: false,
    realTimeData: {
        analyticsData: {},
        marketData: {},
        portfolioData: {},
        lastUpdate: null,
        isConnected: false,
    },

    setCachedData: (key, data) => {
        const currentCache = get().cache;
        currentCache.set(key, {
            data,
            timestamp: Date.now(),
        });
        set({ cache: new Map(currentCache) });
    },

    getCachedData: (key) => {
        const cache = get().cache;
        const cached = cache.get(key);

        if (!cached) return null;

        // Check if cache is expired (5 minutes TTL)
        const isExpired = Date.now() - cached.timestamp > 5 * 60 * 1000;
        if (isExpired) {
            cache.delete(key);
            set({ cache: new Map(cache) });
            return null;
        }

        return cached.data;
    },

    clearCache: () => {
        set({ cache: new Map() });
    },

    clearCacheKey: (key) => {
        const cache = get().cache;
        cache.delete(key);
        set({ cache: new Map(cache) });
    },

    updateRealTimeData: (type, data) => {
        const currentRealTimeData = get().realTimeData;

        switch (type) {
            case 'analytics':
                set({
                    realTimeData: {
                        ...currentRealTimeData,
                        analyticsData: { ...currentRealTimeData.analyticsData, ...data },
                        lastUpdate: new Date().toISOString(),
                    }
                });
                break;
            case 'market_data':
                set({
                    realTimeData: {
                        ...currentRealTimeData,
                        marketData: data,
                        lastUpdate: new Date().toISOString(),
                    }
                });
                break;
            case 'portfolio':
                set({
                    realTimeData: {
                        ...currentRealTimeData,
                        portfolioData: data,
                        lastUpdate: new Date().toISOString(),
                    }
                });
                break;
        }
    },

    setWebSocketConnection: (connected) => {
        const currentRealTimeData = get().realTimeData;
        set({
            realTimeData: {
                ...currentRealTimeData,
                isConnected: connected,
            }
        });
    },
}));

// Hook for CSV export functionality
export const useCSVExport = <T>(data: T[], filename: string) => {
    const exportData = () => {
        if (!data || data.length === 0) {
            console.warn('No data to export');
            return;
        }

        // Convert data to CSV
        const csvContent = convertToCSV(data);
        downloadCSV(csvContent, `${filename}.csv`);
    };

    return { export: exportData };
};

// Helper functions
const convertToCSV = (data: any[]): string => {
    if (data.length === 0) return '';

    const headers = Object.keys(data[0]);
    const csvRows = [
        headers.map(escapeCsvCell).join(','),
        ...data.map(row =>
            headers.map(header => escapeCsvCell(row[header])).join(',')
        )
    ];

    return csvRows.join('\n');
};

const downloadCSV = (content: string, filename: string) => {
    const blob = new Blob([content], { type: 'text/csv;charset=utf-8;' });
    const link = document.createElement('a');

    if (link.download !== undefined) {
        const url = URL.createObjectURL(blob);
        link.setAttribute('href', url);
        link.setAttribute('download', filename);
        link.style.visibility = 'hidden';
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
    }
};