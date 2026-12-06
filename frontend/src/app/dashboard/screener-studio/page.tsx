'use client';

import React, { useState, useEffect, useMemo, useRef } from 'react';
import Link from 'next/link';
import {
  Filter,
  Sparkles,
  TrendingUp,
  Shield,
  Coins,
  Search,
  Plus,
  Check,
  RefreshCw,
  ExternalLink,
  Sliders,
  AlertCircle,
  BarChart3,
  ArrowUpDown,
  BookOpen,
  Scale,
  Download,
  FileJson,
} from 'lucide-react';
import {
  flexRender,
  useTable,
  type SortingState,
} from '@tanstack/react-table';
import { dataTableFeatures, type DataTableColumn } from '@/components/ui/DataTable';

import { screenerApi, portfolioApi } from '@/lib/api';
import { exportToCsv } from '@/lib/exportUtils';
import { useAnalyticsStore, usePortfolioStore } from '@/lib/store';
import { MarginalImpactPanel } from '@/components/portfolio/MarginalImpactPanel';
import { ScreenerStock, ScreenerStrategyMeta, ScreenerStrategyResponse } from '@/types';

const STRATEGY_ICONS: Record<string, React.ReactNode> = {
  coffee_can: <TrendingUp className="w-4 h-4 text-emerald-600 dark:text-emerald-400" />,
  magic_formula: <Sparkles className="w-4 h-4 text-indigo-600 dark:text-indigo-400" />,
  debt_free: <Shield className="w-4 h-4 text-cyan-600 dark:text-cyan-400" />,
  high_dividend: <Coins className="w-4 h-4 text-amber-600 dark:text-amber-400" />,
  undervalued_growth: <BarChart3 className="w-4 h-4 text-purple-400" />,
};

/**
 * A screened row's price, or `null` when the screen published none.
 *
 * `ScreenerStock.price` is declared `number` (types/index.ts:1072) but the
 * endpoint can omit it — a fundamental-only screen run has no quote to attach.
 * The cell used to read `₹{data.price?.toLocaleString(…)}`, and because React
 * DROPS an `undefined` child rather than stringifying it, the string on screen
 * was a bare `₹`: a currency with no amount, which reads as a price that
 * exists. `null` here is what lets the cell say the row has no price.
 *
 * The same predicate gates the add (`hasPrice` in the row action), so the
 * control and the cell can never disagree about whether a price exists.
 */
const measuredPrice = (stock: { price?: number | null }): number | null => {
  const { price } = stock;
  return typeof price === 'number' && Number.isFinite(price) && price > 0 ? price : null;
};

export default function ScreenerStudioPage() {
  const [strategies, setStrategies] = useState<ScreenerStrategyMeta[]>([]);
  const [strategiesError, setStrategiesError] = useState<string | null>(null);
  const [activeStrategy, setActiveStrategy] = useState<string>('coffee_can');
  const [screenerData, setScreenerData] = useState<ScreenerStrategyResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [addError, setAddError] = useState<string | null>(null);
  // Escalating feedback for cold-cache runs: the first screen can take up to a
  // minute server-side; after 8s of pending, surface an explanation below the spinner.
  const [slowRunHint, setSlowRunHint] = useState<boolean>(false);
  const slowHintTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const addedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Custom filters
  const [showCustomFilters, setShowCustomFilters] = useState(false);
  const [minRoce, setMinRoce] = useState<number>(15);
  const [minRoe, setMinRoe] = useState<number>(15);
  const [maxPe, setMaxPe] = useState<number>(30);
  const [minMcapCr, setMinMcapCr] = useState<number>(5000);
  const [minDivYield, setMinDivYield] = useState<number>(0);

  // Table state
  const [sorting, setSorting] = useState<SortingState>([
    { id: 'market_cap_cr', desc: true },
  ]);
  const [globalFilter, setGlobalFilter] = useState('');
  const [addedStocks, setAddedStocks] = useState<Record<string, boolean>>({});
  const [addingStock, setAddingStock] = useState<string | null>(null);
  // The screened ticker whose marginal impact is on screen, held by the EXCHANGE
  // SUFFIXED `ticker` the screener already published. `screener_service
  // ._screen_ticker` (backend/app/services/screener_service.py:45-52) stamps
  // `.NS` / `.BO` on that field, which is the same field `handleAddToPortfolio`
  // has always sent — so a screened row is already resolvable by the analytics
  // layer and needs no new plumbing. Holding `symbol` here instead would ask
  // analytics about a ticker that does not exist.
  const [impactTicker, setImpactTicker] = useState<string | null>(null);
  const impactPanelRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (impactTicker) {
      impactPanelRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    }
  }, [impactTicker]);

  const fetchStrategies = async () => {
    try {
      setStrategiesError(null);
      const meta = await screenerApi.getStrategies();
      setStrategies(meta);
    } catch (err) {
      console.error('Error fetching strategies:', err);
      setStrategiesError(err instanceof Error ? err.message : 'Failed to load screening strategies');
    }
  };

  useEffect(() => {
    fetchStrategies();
  }, []);

  const startSlowHintTimer = () => {
    setSlowRunHint(false);
    if (slowHintTimerRef.current) clearTimeout(slowHintTimerRef.current);
    slowHintTimerRef.current = setTimeout(() => setSlowRunHint(true), 8000);
  };

  const clearSlowHintTimer = () => {
    if (slowHintTimerRef.current) {
      clearTimeout(slowHintTimerRef.current);
      slowHintTimerRef.current = null;
    }
    setSlowRunHint(false);
  };

  useEffect(() => {
    return () => {
      if (slowHintTimerRef.current) clearTimeout(slowHintTimerRef.current);
      if (addedTimerRef.current) clearTimeout(addedTimerRef.current);
    };
  }, []);

  const runScreen = async (stratKey: string) => {
    setLoading(true);
    setError(null);
    startSlowHintTimer();
    try {
      const result = await screenerApi.runScreen(stratKey, 50);
      setScreenerData(result);
    } catch (err: any) {
      console.error('Error running screen:', err);
      setError(err?.message || 'Screen execution failed');
    } finally {
      setLoading(false);
      clearSlowHintTimer();
    }
  };

  useEffect(() => {
    if (activeStrategy !== 'custom') {
      runScreen(activeStrategy);
    }
  }, [activeStrategy]);

  const handleCustomScreenSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (
      !(minRoce > 0) ||
      !(minRoe > 0) ||
      !(maxPe > 0) ||
      !(minMcapCr > 0) ||
      !(minDivYield >= 0)
    ) {
      setError('Custom filters must be positive numbers (div. yield ≥ 0).');
      return;
    }
    setLoading(true);
    setError(null);
    setActiveStrategy('custom');
    startSlowHintTimer();
    try {
      const result = await screenerApi.runCustomScreen({
        min_roce: Number(minRoce),
        min_roe: Number(minRoe),
        max_pe: Number(maxPe),
        min_mcap_cr: Number(minMcapCr),
        min_div_yield: Number(minDivYield),
        max_stocks: 50,
      });
      setScreenerData(result);
    } catch (err: any) {
      console.error('Error running custom screen:', err);
      setError(err?.message || 'Custom screen failed');
    } finally {
      setLoading(false);
      clearSlowHintTimer();
    }
  };

  const handleAddToPortfolio = async (stock: ScreenerStock) => {
    // A screened row with no price has no buy price to record. `stock.price || 0`
    // wrote a fabricated 0, which the backend rejects —
    // `schemas.py:17 buy_price: float = Field(..., gt=0)` — so nothing was
    // persisted and the user saw "buy_price: Input should be greater than 0",
    // which names neither the row nor the cause.
    //
    // Defence in depth, not the live path: the Portfolio control is DISABLED for
    // an unpriced row, and the reason is stated on the row's Price cell. It
    // cannot live here instead — a control that cannot be clicked is the only
    // place a click-time message could ever have come from, so a message kept
    // here would be unreachable for a real user.
    const price = measuredPrice(stock);
    if (price === null) return;
    setAddingStock(stock.symbol);
    setAddError(null);
    try {
      // Mirror AddPositionModalSimple weight math: first position in an empty
      // portfolio is 1.0 (zero-state invariant); otherwise value/(total+value).
      const portfolio = await portfolioApi.getPortfolio({ currency: 'INR' });
      const posList = portfolio.positions || [];
      const totalValue = portfolio.total_value || 0;
      const positionValue = 1 * price;
      const weight =
        posList.length === 0 || totalValue <= 0
          ? 1.0
          : positionValue / (totalValue + positionValue);
      await portfolioApi.addPosition({
        ticker: stock.ticker,
        quantity: 1,
        buy_price: price,
        weight,
        region: 'IN',
      });
      try { useAnalyticsStore?.getState?.()?.clearCache?.(); } catch { /* partial store mock */ }
      try {
        await usePortfolioStore?.getState?.()?.fetchPortfolio?.();
      } catch {
        // Non-blocking portfolio refresh
      }
      setAddedStocks((prev) => ({ ...prev, [stock.symbol]: true }));
      if (addedTimerRef.current) clearTimeout(addedTimerRef.current);
      addedTimerRef.current = setTimeout(() => {
        setAddedStocks((prev) => ({ ...prev, [stock.symbol]: false }));
      }, 3000);
    } catch (err) {
      console.error('Failed to add to portfolio:', err);
      setAddError(
        err instanceof Error && err.message
          ? err.message
          : `Could not add ${stock.symbol} to portfolio.`
      );
    } finally {
      setAddingStock(null);
    }
  };

  const handleExportCsv = () => {
    const stocks = screenerData?.stocks ?? [];
    if (stocks.length === 0) return;
    const rows = stocks.map((s) => ({
      symbol: s.symbol,
      ticker: s.ticker,
      name: s.name,
      price: typeof s.price === 'number' && Number.isFinite(s.price) ? s.price : null,
      market_cap_cr: typeof s.market_cap_cr === 'number' && Number.isFinite(s.market_cap_cr) ? s.market_cap_cr : null,
      pe_ratio: typeof s.pe_ratio === 'number' && Number.isFinite(s.pe_ratio) ? s.pe_ratio : null,
      roce_pct: typeof s.roce_pct === 'number' && Number.isFinite(s.roce_pct) ? s.roce_pct : null,
      roe_pct: typeof s.roe_pct === 'number' && Number.isFinite(s.roe_pct) ? s.roe_pct : null,
      dividend_yield_pct:
        typeof s.dividend_yield_pct === 'number' && Number.isFinite(s.dividend_yield_pct)
          ? s.dividend_yield_pct
          : null,
    }));
    exportToCsv(`screener_${activeStrategy}`, rows, [
      { key: 'symbol', label: 'Symbol' },
      { key: 'ticker', label: 'Ticker' },
      { key: 'name', label: 'Company' },
      { key: 'price', label: 'Price (INR)' },
      { key: 'market_cap_cr', label: 'Market Cap (Cr)' },
      { key: 'pe_ratio', label: 'P/E' },
      { key: 'roce_pct', label: 'ROCE (%)' },
      { key: 'roe_pct', label: 'ROE (%)' },
      { key: 'dividend_yield_pct', label: 'Div Yield (%)' },
    ]);
  };

  const handleExportJson = () => {
    const stocks = screenerData?.stocks ?? [];
    if (stocks.length === 0) return;
    const payload = {
      exported_at: new Date().toISOString(),
      strategy: activeStrategy,
      name: screenerData?.name ?? activeStrategy,
      count: stocks.length,
      stocks,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: 'application/json;charset=utf-8;',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `screener_${activeStrategy}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const formatCr = (num?: number | null) => {
    if (num === null || num === undefined) return '-';
    if (num >= 100000) {
      return `₹${(num / 100000).toFixed(2)} L Cr`;
    }
    return `₹${Number(num).toLocaleString('en-IN', { maximumFractionDigits: 0 })} Cr`;
  };

  // TanStack Table columns
  const columns = useMemo<DataTableColumn<ScreenerStock>[]>(
    () => [
      {
        header: '#',
        id: 'index',
        cell: (info) => (
          <span className="text-slate-600 dark:text-slate-400 font-mono text-xs">{info.row.index + 1}</span>
        ),
      },
      {
        accessorKey: 'symbol',
        header: 'Stock & Ticker',
        cell: ({ row }) => {
          const data = row.original;
          return (
            <div className="flex flex-col">
              <div className="flex items-center gap-1.5">
                <Link
                  href={`/dashboard/equity-research?ticker=${encodeURIComponent(data.symbol)}`}
                  className="font-bold text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1"
                >
                  {data.symbol}
                  <ExternalLink className="w-3 h-3 text-slate-500" />
                </Link>
                <span className="px-1.5 py-0.2 text-[10px] bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-400 rounded">
                  NSE
                </span>
              </div>
              <span className="text-xs text-slate-700 dark:text-slate-300 truncate max-w-xs">{data.name}</span>
            </div>
          );
        },
      },
      {
        accessorKey: 'price',
        header: ({ column }) => (
          <button
            onClick={() => column.toggleSorting(column.getIsSorted() === 'asc')}
            className="flex items-center gap-1 text-right w-full justify-end font-mono"
          >
            Price (₹)
            <ArrowUpDown className="w-3 h-3 text-slate-600 dark:text-slate-400" />
          </button>
        ),
        cell: ({ row }) => {
          const data = row.original;
          const price = measuredPrice(data);
          return (
            <div className="text-right font-mono font-semibold text-slate-900 dark:text-white">
              {price === null ? (
                <>
                  {/* The dash is this file's own absent marker for a numeric
                      cell (market cap, P/E, ROCE, ROE, div. yield all use it).
                      The note underneath is what makes the disabled Portfolio
                      control self-explanatory: a `disabled` button cannot be
                      clicked, so a reason that only appeared on click would be
                      unreachable for a real user. */}
                  <span className="text-slate-500">-</span>
                  <div className="text-[10px] font-normal text-slate-500">No price published</div>
                </>
              ) : (
                `₹${price.toLocaleString('en-IN', { minimumFractionDigits: 2 })}`
              )}
            </div>
          );
        },
      },
      {
        accessorKey: 'market_cap_cr',
        header: ({ column }) => (
          <button
            onClick={() => column.toggleSorting(column.getIsSorted() === 'asc')}
            className="flex items-center gap-1 text-right w-full justify-end font-mono"
          >
            Market Cap
            <ArrowUpDown className="w-3 h-3 text-slate-600 dark:text-slate-400" />
          </button>
        ),
        cell: ({ row }) => {
          const data = row.original;
          return (
            <div className="text-right font-mono text-slate-800 dark:text-slate-200">
              {formatCr(data.market_cap_cr)}
            </div>
          );
        },
      },
      {
        accessorKey: 'pe_ratio',
        header: ({ column }) => (
          <button
            onClick={() => column.toggleSorting(column.getIsSorted() === 'asc')}
            className="flex items-center gap-1 text-right w-full justify-end font-mono"
          >
            P/E
            <ArrowUpDown className="w-3 h-3 text-slate-600 dark:text-slate-400" />
          </button>
        ),
        cell: ({ row }) => {
          const data = row.original;
          return (
            <div className="text-right font-mono text-slate-700 dark:text-slate-300">
              {data.pe_ratio !== null && data.pe_ratio !== undefined ? `${data.pe_ratio.toFixed(1)}x` : '-'}
            </div>
          );
        },
      },
      {
        accessorKey: 'roce_pct',
        header: ({ column }) => (
          <button
            onClick={() => column.toggleSorting(column.getIsSorted() === 'asc')}
            className="flex items-center gap-1 text-right w-full justify-end font-mono"
          >
            ROCE (%)
            <ArrowUpDown className="w-3 h-3 text-slate-600 dark:text-slate-400" />
          </button>
        ),
        cell: ({ row }) => {
          const data = row.original;
          return (
            <div className="text-right font-mono font-bold text-emerald-600 dark:text-emerald-400">
              {data.roce_pct !== null && data.roce_pct !== undefined ? `${data.roce_pct.toFixed(1)}%` : '-'}
            </div>
          );
        },
      },
      {
        accessorKey: 'roe_pct',
        header: ({ column }) => (
          <button
            onClick={() => column.toggleSorting(column.getIsSorted() === 'asc')}
            className="flex items-center gap-1 text-right w-full justify-end font-mono"
          >
            ROE (%)
            <ArrowUpDown className="w-3 h-3 text-slate-600 dark:text-slate-400" />
          </button>
        ),
        cell: ({ row }) => {
          const data = row.original;
          return (
            <div className="text-right font-mono font-bold text-emerald-600 dark:text-emerald-400">
              {data.roe_pct !== null && data.roe_pct !== undefined ? `${data.roe_pct.toFixed(1)}%` : '-'}
            </div>
          );
        },
      },
      {
        accessorKey: 'dividend_yield_pct',
        header: ({ column }) => (
          <button
            onClick={() => column.toggleSorting(column.getIsSorted() === 'asc')}
            className="flex items-center gap-1 text-right w-full justify-end font-mono"
          >
            Div Yield
            <ArrowUpDown className="w-3 h-3 text-slate-600 dark:text-slate-400" />
          </button>
        ),
        cell: ({ row }) => {
          const data = row.original;
          return (
            <div className="text-right font-mono text-cyan-700 dark:text-cyan-300">
              {data.dividend_yield_pct !== null && data.dividend_yield_pct !== undefined
                ? `${data.dividend_yield_pct.toFixed(2)}%`
                : '-'}
            </div>
          );
        },
      },
      {
        id: 'actions',
        header: 'Action',
        cell: ({ row }) => {
          const data = row.original;
          const isAdded = addedStocks[data.symbol];
          const isAdding = addingStock === data.symbol;
          // An unpriced row has no buy price to record, so the control that
          // records one is unavailable. The reason is on the row's Price cell,
          // not behind the click.
          const hasPrice = measuredPrice(data) !== null;
          return (
            <div className="flex items-center gap-2">
              <Link
                href={`/dashboard/equity-research?ticker=${encodeURIComponent(data.symbol)}`}
                className="p-1.5 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-blue-700 dark:text-blue-300 rounded text-xs transition-colors"
                title="Deep Equity Research"
              >
                <BookOpen className="w-3.5 h-3.5" />
              </Link>
              {/* The bridge: a screen found this candidate, and the question after
                  "interesting" is "what does it do to the book I already hold".
                  Opens the panel pre-filled with the suffixed ticker. It ADDS
                  nothing — the Portfolio button below is still the only action
                  that writes a position. */}
              <button
                type="button"
                onClick={() => setImpactTicker(data.ticker)}
                aria-label={`What would ${data.ticker} do to your portfolio?`}
                className="inline-flex items-center gap-1 px-2 py-1 bg-cyan-50 dark:bg-slate-800 hover:bg-cyan-100 dark:hover:bg-slate-700 text-cyan-700 dark:text-cyan-300 rounded text-xs font-medium transition-colors border border-cyan-200 dark:border-cyan-800"
                title="What would this do to your portfolio?"
              >
                <Scale className="w-3.5 h-3.5" />
                <span>Fit?</span>
              </button>
              <Link
                href={`/dashboard/action-center?ticker=${encodeURIComponent(data.ticker)}&side=BUY`}
                className="inline-flex items-center px-2 py-1 bg-indigo-50 dark:bg-indigo-950/40 hover:bg-indigo-100 dark:hover:bg-indigo-900/50 text-indigo-700 dark:text-indigo-300 rounded text-xs font-medium transition-colors border border-indigo-200 dark:border-indigo-800"
                title={`Evaluate ${data.ticker} in Action Center`}
              >
                Evaluate
              </Link>
              <button
                onClick={() => handleAddToPortfolio(data)}
                disabled={isAdding || isAdded || !hasPrice}
                title={
                  hasPrice
                    ? `Add ${data.ticker} to your portfolio`
                    : `The screen published no price for ${data.ticker}, so there is no buy price to record`
                }
                className={`flex items-center gap-1 px-2.5 py-1 rounded text-xs font-semibold transition-all disabled:opacity-40 disabled:cursor-not-allowed ${
                  isAdded
                    ? 'bg-emerald-600 text-white'
                    : 'bg-blue-600/30 hover:bg-blue-600 text-blue-700 dark:text-blue-200 hover:text-white border border-blue-500/40'
                }`}
              >
                {isAdded ? (
                  <>
                    <Check className="w-3 h-3" />
                    <span>Added</span>
                  </>
                ) : isAdding ? (
                  <RefreshCw className="w-3 h-3 animate-spin" />
                ) : (
                  <>
                    <Plus className="w-3 h-3" />
                    <span>Portfolio</span>
                  </>
                )}
              </button>
            </div>
          );
        },
      },
    ],
    [addedStocks, addingStock]
  );

  const table = useTable({
    features: dataTableFeatures,
    data: screenerData?.stocks || [],
    columns,
    state: {
      sorting,
      globalFilter,
    },
    onSortingChange: setSorting,
    onGlobalFilterChange: setGlobalFilter,
    initialState: {
      pagination: {
        pageIndex: 0,
        pageSize: 20,
      },
    },
  });

  return (
    <div className="space-y-6 text-slate-900 dark:text-slate-100">
      {/* Header Banner */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 bg-white dark:bg-slate-900/80 backdrop-blur border border-slate-200 dark:border-slate-800 p-4 rounded-xl shadow-lg">
        <div className="flex items-center gap-3">
          <div className="p-2.5 bg-indigo-600/20 text-indigo-600 dark:text-indigo-400 rounded-lg border border-indigo-500/30">
            <Filter className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-slate-900 dark:text-white flex items-center gap-2">
              Screener Studio
              <span className="px-2 py-0.5 text-xs font-medium bg-indigo-500/20 text-indigo-700 dark:text-indigo-300 border border-indigo-500/30 rounded">
                Institutional Formulae
              </span>
            </h1>
            <p className="text-xs text-slate-600 dark:text-slate-400">
              Quantitative screening engine for Indian equities powered by bfinance 10-year audited fundamentals
            </p>
          </div>
        </div>

        <button
          onClick={() => setShowCustomFilters(!showCustomFilters)}
          className="flex items-center gap-2 px-3.5 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 rounded-lg text-xs font-semibold transition-colors self-start md:self-auto"
        >
          <Sliders className="w-4 h-4 text-indigo-600 dark:text-indigo-400" />
          <span>{showCustomFilters ? 'Hide Custom Builder' : 'Custom Screener Builder'}</span>
        </button>
      </div>

      {/* Pre-built Strategy Selector Cards */}
      {strategiesError ? (
        <div className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 p-4 rounded-xl flex items-center justify-between gap-3 text-xs">
          <span className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400" />
            {strategiesError}
          </span>
          <button
            onClick={fetchStrategies}
            className="px-3 py-1.5 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 rounded font-semibold"
          >
            Retry
          </button>
        </div>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3">
          {activeStrategy === 'custom' && (
            <div className="p-3.5 rounded-xl border bg-white dark:bg-slate-900 border-blue-500 shadow-md ring-1 ring-blue-500/30 relative overflow-hidden">
              <div className="flex items-center justify-between mb-1.5">
                <div className="p-1.5 bg-slate-50 dark:bg-slate-950 rounded border border-slate-200 dark:border-slate-800">
                  <Sliders className="w-4 h-4 text-indigo-600 dark:text-indigo-400" />
                </div>
                <span className="w-2 h-2 rounded-full bg-blue-500 animate-pulse" />
              </div>
              <div className="text-xs font-bold text-slate-900 dark:text-white">Custom Screen</div>
              <p className="text-[11px] text-slate-600 dark:text-slate-400 leading-snug">Your multi-parameter filters</p>
            </div>
          )}
          {strategies.map((strat) => {
            const isActive = activeStrategy === strat.key;
            return (
              <button
                key={strat.key}
                onClick={() => setActiveStrategy(strat.key)}
                disabled={loading}
                className={`p-3.5 rounded-xl border text-left transition-all relative overflow-hidden flex flex-col justify-between disabled:opacity-60 ${
                  isActive
                    ? 'bg-white dark:bg-slate-900 border-blue-500 shadow-md ring-1 ring-blue-500/30'
                    : 'bg-white/80 dark:bg-slate-900/60 border-slate-200 dark:border-slate-800 hover:bg-white dark:hover:bg-slate-900 hover:border-slate-300 dark:hover:border-slate-700'
                }`}
              >
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <div className="p-1.5 bg-slate-50 dark:bg-slate-950 rounded border border-slate-200 dark:border-slate-800">
                      {STRATEGY_ICONS[strat.key] || <TrendingUp className="w-4 h-4 text-blue-600 dark:text-blue-400" />}
                    </div>
                    {isActive && (
                      <span className="w-2 h-2 rounded-full bg-blue-500 animate-pulse" />
                    )}
                  </div>
                  <div className="text-xs font-bold text-slate-900 dark:text-white">{strat.name}</div>
                  <p className="text-[11px] text-slate-600 dark:text-slate-400 line-clamp-2 leading-snug">
                    {strat.description}
                  </p>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {/* Custom Screener Builder Drawer */}
      {showCustomFilters && (
        <form
          onSubmit={handleCustomScreenSubmit}
          className="bg-white dark:bg-slate-900 border border-indigo-500/40 p-5 rounded-xl shadow-xl space-y-4 animate-in fade-in slide-in-from-top-2 duration-200"
        >
          <div className="flex items-center justify-between pb-2 border-b border-slate-200 dark:border-slate-800">
            <h3 className="text-sm font-bold text-slate-900 dark:text-white flex items-center gap-2">
              <Sliders className="w-4 h-4 text-indigo-600 dark:text-indigo-400" />
              Multi-Parameter Custom Screening Criteria
            </h3>
            <span className="text-xs text-slate-600 dark:text-slate-400">Scan entire Indian stock universe</span>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-4 text-xs">
            <div>
              <label htmlFor="sf-min-roce" className="block text-slate-700 dark:text-slate-300 font-semibold mb-1">Min ROCE (%)</label>
              <input
                id="sf-min-roce"
                type="number"
                min="0"
                step="0.5"
                value={minRoce}
                onChange={(e) => setMinRoce(Number(e.target.value))}
                className="w-full bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white px-3 py-2 rounded-lg focus:outline-none focus:border-indigo-500 font-mono"
              />
            </div>

            <div>
              <label htmlFor="sf-min-roe" className="block text-slate-700 dark:text-slate-300 font-semibold mb-1">Min ROE (%)</label>
              <input
                id="sf-min-roe"
                type="number"
                min="0"
                step="0.5"
                value={minRoe}
                onChange={(e) => setMinRoe(Number(e.target.value))}
                className="w-full bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white px-3 py-2 rounded-lg focus:outline-none focus:border-indigo-500 font-mono"
              />
            </div>

            <div>
              <label htmlFor="sf-max-pe" className="block text-slate-700 dark:text-slate-300 font-semibold mb-1">Max P/E Multiple</label>
              <input
                id="sf-max-pe"
                type="number"
                min="0"
                step="0.5"
                value={maxPe}
                onChange={(e) => setMaxPe(Number(e.target.value))}
                className="w-full bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white px-3 py-2 rounded-lg focus:outline-none focus:border-indigo-500 font-mono"
              />
            </div>

            <div>
              <label htmlFor="sf-min-mcap" className="block text-slate-700 dark:text-slate-300 font-semibold mb-1">Min Market Cap (₹ Cr)</label>
              <input
                id="sf-min-mcap"
                type="number"
                min="0"
                step="100"
                value={minMcapCr}
                onChange={(e) => setMinMcapCr(Number(e.target.value))}
                className="w-full bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white px-3 py-2 rounded-lg focus:outline-none focus:border-indigo-500 font-mono"
              />
            </div>

            <div>
              <label htmlFor="sf-min-div" className="block text-slate-700 dark:text-slate-300 font-semibold mb-1">Min Div. Yield (%)</label>
              <input
                id="sf-min-div"
                type="number"
                min="0"
                step="0.1"
                value={minDivYield}
                onChange={(e) => setMinDivYield(Number(e.target.value))}
                className="w-full bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white px-3 py-2 rounded-lg focus:outline-none focus:border-indigo-500 font-mono"
              />
            </div>
          </div>

          <div className="flex justify-end pt-2">
            <button
              type="submit"
              disabled={loading}
              className="flex items-center gap-2 px-5 py-2 bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-bold rounded-lg transition-colors shadow-lg shadow-indigo-600/30"
            >
              {loading ? <RefreshCw className="w-4 h-4 animate-spin" /> : <Filter className="w-4 h-4" />}
              <span>Execute Custom Screen</span>
            </button>
          </div>
        </form>
      )}

        {/* Screen Results Workspace */}
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl overflow-hidden shadow-lg space-y-4">
          {addError && (
            <div className="mx-4 mt-4 p-3 bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-700 dark:text-red-300 rounded-lg text-xs flex items-center gap-2">
              <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />
              {addError}
            </div>
          )}
          {/* Active Strategy Header & Search Filter */}
        <div className="p-4 border-b border-slate-200 dark:border-slate-800 flex flex-col sm:flex-row sm:items-center justify-between gap-3 bg-white dark:bg-slate-900/90">
          <div>
            <h3 className="text-sm font-bold text-slate-900 dark:text-white flex items-center gap-2">
              {screenerData?.name || 'Screen Results'}
              {screenerData && (
                <span className="px-2 py-0.5 bg-blue-50 dark:bg-blue-950 text-blue-700 dark:text-blue-300 border border-blue-200 dark:border-blue-800 rounded-full text-xs font-mono">
                  {screenerData.count} Stocks Found
                </span>
              )}
            </h3>
            <p className="text-xs text-slate-600 dark:text-slate-400 mt-0.5">{screenerData?.description}</p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={handleExportCsv}
              disabled={!screenerData?.stocks?.length}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 text-xs font-medium disabled:opacity-40 transition-colors"
              title="Export screened stocks to CSV"
            >
              <Download className="w-3.5 h-3.5" />
              CSV
            </button>
            <button
              type="button"
              onClick={handleExportJson}
              disabled={!screenerData?.stocks?.length}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 text-xs font-medium disabled:opacity-40 transition-colors"
              title="Export screened stocks to JSON"
            >
              <FileJson className="w-3.5 h-3.5" />
              JSON
            </button>
            <div className="relative">
              <input
                type="text"
                value={globalFilter ?? ''}
                onChange={(e) => setGlobalFilter(e.target.value)}
                placeholder="Search screened stocks..."
                className="bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-slate-100 pl-8 pr-3 py-1.5 rounded-lg text-xs focus:outline-none focus:border-blue-500 w-56"
              />
              <Search className="w-3.5 h-3.5 text-slate-600 dark:text-slate-400 absolute left-2.5 top-2.5" />
            </div>
          </div>
        </div>

        {loading ? (
          <div className="flex flex-col items-center justify-center py-20 space-y-3">
            <RefreshCw className="w-7 h-7 text-indigo-600 dark:text-indigo-400 animate-spin" />
            <p className="text-xs text-slate-600 dark:text-slate-400">Scanning Indian equity universe with 10-year audited metrics...</p>
            {slowRunHint && (
              <p className="text-xs text-slate-500 text-center max-w-md leading-relaxed">
                First run audits 10 years of audited fundamentals per stock — this can take up to a minute. Subsequent runs are cached and instant.
              </p>
            )}
          </div>
        ) : error ? (
          <div className="p-6 text-center text-red-700 dark:text-red-300 text-xs space-y-3">
            <AlertCircle className="w-6 h-6 text-red-600 dark:text-red-400 mx-auto" />
            <p>{error}</p>
            <button
              type="button"
              onClick={() => runScreen(activeStrategy)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-red-600 hover:bg-red-700 text-white font-semibold transition-colors"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              Retry
            </button>
          </div>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-xs text-left text-slate-700 dark:text-slate-300 tabular-nums">
                <thead className="bg-slate-50 dark:bg-slate-950 text-slate-600 dark:text-slate-400 font-mono uppercase border-b border-slate-200 dark:border-slate-800">
                  {table.getHeaderGroups().map((headerGroup) => (
                    <tr key={headerGroup.id}>
                      {headerGroup.headers.map((header) => (
                        <th key={header.id} className="py-3 px-4">
                          {header.isPlaceholder
                            ? null
                            : flexRender(header.column.columnDef.header, header.getContext())}
                        </th>
                      ))}
                    </tr>
                  ))}
                </thead>
                <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
                  {table.getRowModel().rows.length === 0 ? (
                    <tr>
                      <td colSpan={columns.length} className="text-center py-10 text-slate-500 space-y-3">
                        <div className="italic">No stocks matched the specified screen criteria.</div>
                        <button
                          type="button"
                          onClick={() => setShowCustomFilters(true)}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-semibold not-italic transition-colors"
                        >
                          <Sliders className="w-3.5 h-3.5" />
                          Modify Filters
                        </button>
                      </td>
                    </tr>
                  ) : (
                    table.getRowModel().rows.map((row) => (
                      <tr key={row.id} className="hover:bg-slate-50 dark:hover:bg-slate-800/40 transition-colors">
                        {row.getAllCells().map((cell) => (
                          <td key={cell.id} className="py-3 px-4">
                            {flexRender(cell.column.columnDef.cell, cell.getContext())}
                          </td>
                        ))}
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>

            {/* Pagination Controls */}
            {table.getFilteredRowModel().rows.length > 0 && (
              <div className="p-4 border-t border-slate-200 dark:border-slate-800 flex items-center justify-between text-xs text-slate-600 dark:text-slate-400">
                <div>
                  Showing {table.state.pagination.pageIndex * table.state.pagination.pageSize + 1} to{' '}
                  {Math.min(
                    (table.state.pagination.pageIndex + 1) * table.state.pagination.pageSize,
                    table.getFilteredRowModel().rows.length
                  )}{' '}
                  of {table.getFilteredRowModel().rows.length} screened stocks
                </div>
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => table.previousPage()}
                    disabled={!table.getCanPreviousPage()}
                    className="px-3 py-1 bg-slate-100 dark:bg-slate-800 text-slate-800 dark:text-slate-200 rounded disabled:opacity-40"
                  >
                    Previous
                  </button>
                  <button
                    onClick={() => table.nextPage()}
                    disabled={!table.getCanNextPage()}
                    className="px-3 py-1 bg-slate-100 dark:bg-slate-800 text-slate-800 dark:text-slate-200 rounded disabled:opacity-40"
                  >
                    Next
                  </button>
                </div>
              </div>
            )}
          </>
        )}
      </div>

      {/* The bridge's panel. Mounted below the table so the screen stays the
          screen; it answers the question the screen raised. The pre-filled
          weight is the panel's own default and is labelled user-supplied there
          — nothing here implies the reader chose it. */}
      {impactTicker ? (
        <div ref={impactPanelRef}>
          <MarginalImpactPanel
            ticker={impactTicker}
            defaultTargetWeight={0.05}
            subject="Screened candidate"
            onClose={() => setImpactTicker(null)}
          />
        </div>
      ) : null}
    </div>
  );
}
