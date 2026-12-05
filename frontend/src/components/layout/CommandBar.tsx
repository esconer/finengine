'use client';

/**
 * Bloomberg-grade keyboard-first terminal Command Bar (<GO>).
 * Triggered globally via Cmd+K / Ctrl+K, '/' (outside editable fields), or openCommandBar().
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  Terminal,
  Search,
  CornerDownLeft,
  Clock,
  Trash2,
  X,
  ArrowUpRight,
} from 'lucide-react';

export const OPEN_COMMAND_BAR_EVENT = 'finengine:open-command-bar';
const HISTORY_STORAGE_KEY = 'finengine.commandbar.history';
const MAX_HISTORY_ITEMS = 12;

export interface ParsedCommand {
  raw: string;
  normalized: string;
  route: string;
  label: string;
  category: 'EQUITY' | 'DERIVATIVES' | 'MACRO' | 'FUNDS' | 'PORTFOLIO' | 'ANALYTICS' | 'NEWS';
}

interface CommandPreset {
  command: string;
  label: string;
  description: string;
  route: string;
  category: ParsedCommand['category'];
}

const BUILTIN_PRESETS: readonly CommandPreset[] = [
  {
    command: 'RELIANCE FA',
    label: 'RELIANCE Financial Analysis',
    description: '10-13Y Ind AS Income Statement, Balance Sheet & Cash Flows',
    route: '/dashboard/equity-research?ticker=RELIANCE&tab=financials',
    category: 'EQUITY',
  },
  {
    command: 'TCS GP',
    label: 'TCS Equity Research Overview',
    description: 'Price profile, ratios, concalls & valuation tear-sheet',
    route: '/dashboard/equity-research?ticker=TCS',
    category: 'EQUITY',
  },
  {
    command: 'HDFCBANK OWN',
    label: 'HDFCBANK Shareholding Pattern',
    description: 'Promoter, FII, DII & public ownership breakdown',
    route: '/dashboard/equity-research?ticker=HDFCBANK&tab=shareholding',
    category: 'EQUITY',
  },
  {
    command: 'NIFTY OMON',
    label: 'NIFTY Option Monitor (OMON)',
    description: 'Split Call/Put option chain, Greeks, PCR, Max Pain & Payoff Builder',
    route: '/dashboard/derivatives?symbol=NIFTY',
    category: 'DERIVATIVES',
  },
  {
    command: 'BANKNIFTY OMON',
    label: 'BANKNIFTY Option Monitor (OMON)',
    description: 'Bank Nifty option chain, IV, Greeks & multi-leg payoff curve',
    route: '/dashboard/derivatives?symbol=BANKNIFTY',
    category: 'DERIVATIVES',
  },
  {
    command: 'MACRO',
    label: 'India Macro, FX & G-Sec Rates',
    description: 'INR cross-rates, 10Y G-Sec yields, RBI repo & NSDL FPI flows',
    route: '/dashboard/macro',
    category: 'MACRO',
  },
  {
    command: 'FX',
    label: 'INR Foreign Exchange Cross-Rates',
    description: 'USD/INR, EUR/INR, GBP/INR, JPY/INR spot curves',
    route: '/dashboard/macro',
    category: 'MACRO',
  },
  {
    command: 'RATES',
    label: 'Sovereign Yields & Policy Rates',
    description: 'India 10Y G-Sec, short-term yield & RBI policy repo rate',
    route: '/dashboard/macro',
    category: 'MACRO',
  },
  {
    command: 'AUM',
    label: 'AMFI Mutual Funds & Monthly AUM',
    description: 'Scheme explorer, NAV analytics & industry AUM flows',
    route: '/dashboard/mutual-funds',
    category: 'FUNDS',
  },
  {
    command: 'MF',
    label: 'Mutual Funds Explorer',
    description: 'Search AMFI schemes, NAV history & risk metrics',
    route: '/dashboard/mutual-funds',
    category: 'FUNDS',
  },
  {
    command: 'PORT',
    label: 'Portfolio Summary',
    description: 'Holdings valuation, P&L & institutional overview',
    route: '/dashboard',
    category: 'PORTFOLIO',
  },
  {
    command: 'LEDGER',
    label: 'Portfolio Ledger & FIFO Tax Lots',
    description: 'Transaction blotter, STCG/LTCG realized gains & XIRR',
    route: '/dashboard/ledger',
    category: 'PORTFOLIO',
  },
  {
    command: 'RISK',
    label: 'Risk Studio',
    description: 'Euler risk attribution, EVT tail risk, Copula & Vol Cones',
    route: '/dashboard/risk-studio',
    category: 'ANALYTICS',
  },
  {
    command: 'SCREENER',
    label: 'Screener Studio',
    description: 'Coffee Can, Magic Formula & compounder screens',
    route: '/dashboard/screener-studio',
    category: 'ANALYTICS',
  },
  {
    command: 'NEWS',
    label: 'Corporate Filings & Bulk/Block Deals Wire',
    description: 'Exchange filings, bulk/block deals, local alert rules & lake sync',
    route: '/dashboard/alerts',
    category: 'NEWS',
  },
  {
    command: 'ALERTS',
    label: 'Local Alert Rules Manager',
    description: 'Price, drawdown & promoter pledge threshold alerts',
    route: '/dashboard/alerts?tab=alerts',
    category: 'NEWS',
  },
  {
    command: 'RELIANCE NEWS',
    label: 'RELIANCE Filings & Bulk/Block Deals',
    description: 'Ticker-filtered corporate filings and deals wire',
    route: '/dashboard/alerts?ticker=RELIANCE',
    category: 'NEWS',
  },
  {
    command: 'LAKE',
    label: 'Local Data Lake Freshness & Sync',
    description: 'Inspect lake readiness, last refresh status & trigger sync',
    route: '/dashboard/alerts?tab=lake',
    category: 'NEWS',
  },
];

const STANDALONE_ROUTES: Record<
  string,
  { route: string; label: string; category: ParsedCommand['category'] }
> = {
  MACRO: { route: '/dashboard/macro', label: 'India Macro, FX & Rates', category: 'MACRO' },
  FX: { route: '/dashboard/macro', label: 'INR FX Cross-Rates', category: 'MACRO' },
  RATES: { route: '/dashboard/macro', label: 'Sovereign Yields & RBI Rates', category: 'MACRO' },
  AUM: { route: '/dashboard/mutual-funds', label: 'AMFI Mutual Funds & AUM', category: 'FUNDS' },
  MF: { route: '/dashboard/mutual-funds', label: 'Mutual Funds Explorer', category: 'FUNDS' },
  PORT: { route: '/dashboard', label: 'Portfolio Summary', category: 'PORTFOLIO' },
  SUMMARY: { route: '/dashboard', label: 'Portfolio Summary', category: 'PORTFOLIO' },
  LEDGER: { route: '/dashboard/ledger', label: 'Portfolio Ledger & Tax Lots', category: 'PORTFOLIO' },
  TAX: { route: '/dashboard/portfolio?action=tax', label: 'Indian Tax Report (STCG/LTCG)', category: 'PORTFOLIO' },
  CORP: { route: '/dashboard/portfolio?action=corp-action', label: 'Corporate Actions (Split/Bonus/Demerger)', category: 'PORTFOLIO' },
  IMPORT: { route: '/dashboard/portfolio?action=import', label: 'Import Broker Tradebook CSV', category: 'PORTFOLIO' },
  RISK: { route: '/dashboard/risk-studio', label: 'Risk Studio', category: 'ANALYTICS' },
  SCREENER: { route: '/dashboard/screener-studio', label: 'Screener Studio', category: 'ANALYTICS' },
  EQS: { route: '/dashboard/screener-studio', label: 'Equity Screener Studio', category: 'ANALYTICS' },
  OMON: { route: '/dashboard/derivatives', label: 'Derivatives & Option Monitor', category: 'DERIVATIVES' },
  OPT: { route: '/dashboard/derivatives', label: 'Derivatives & Option Monitor', category: 'DERIVATIVES' },
  DERIV: { route: '/dashboard/derivatives', label: 'Derivatives & Option Monitor', category: 'DERIVATIVES' },
  TEAR: { route: '/dashboard/tear-sheet', label: 'Performance Tear-Sheet', category: 'ANALYTICS' },
  PAIRS: { route: '/dashboard/pairs', label: 'Cointegration & Pairs Scanner', category: 'ANALYTICS' },
  REGIME: { route: '/dashboard/regime', label: 'HMM Market Regime', category: 'ANALYTICS' },
  MC: { route: '/dashboard/monte-carlo', label: 'Monte Carlo Goal Probability', category: 'ANALYTICS' },
  OPTIMIZE: { route: '/dashboard/optimize', label: 'Portfolio Optimizer', category: 'ANALYTICS' },
  FLOWS: { route: '/dashboard/india-flows', label: 'India Microstructure & Flows', category: 'ANALYTICS' },
  STRESS: { route: '/dashboard/stress-testing', label: 'Stress Testing', category: 'ANALYTICS' },
  NEWS: { route: '/dashboard/alerts', label: 'Filings, Deals & Alerts Wire', category: 'NEWS' },
  ALERTS: { route: '/dashboard/alerts?tab=alerts', label: 'Local Alert Rules Manager', category: 'NEWS' },
  FILINGS: { route: '/dashboard/alerts', label: 'Corporate Filings & Deals Wire', category: 'NEWS' },
  LAKE: { route: '/dashboard/alerts?tab=lake', label: 'Local Data Lake Freshness & Sync', category: 'NEWS' },
  SETTINGS: { route: '/dashboard/settings', label: 'Terminal Settings', category: 'PORTFOLIO' },
};

const TICKER_PATTERN = /^[A-Z0-9&._-]{1,24}$/;

/**
 * Parse a Bloomberg-style terminal command into a concrete dashboard route.
 */
export function parseBloombergCommand(rawInput: string): ParsedCommand | null {
  const trimmed = rawInput.trim();
  if (!trimmed) return null;

  const tokens = trimmed.toUpperCase().split(/\s+/).filter(Boolean);
  if (tokens.length === 0) return null;

  // 1. Single-token standalone terminal function
  if (tokens.length === 1) {
    const token = tokens[0];
    const standalone = STANDALONE_ROUTES[token];
    if (standalone) {
      return {
        raw: trimmed,
        normalized: token,
        route: standalone.route,
        label: standalone.label,
        category: standalone.category,
      };
    }

    if (TICKER_PATTERN.test(token)) {
      return {
        raw: trimmed,
        normalized: `${token} EQ`,
        route: `/dashboard/equity-research?ticker=${encodeURIComponent(token)}`,
        label: `${token} — Equity Research`,
        category: 'EQUITY',
      };
    }
    return null;
  }

  // 2. Two-or-more token "<TICKER> <FUNC>" syntax
  const ticker = tokens[0];
  const fn = tokens[1];
  if (!TICKER_PATTERN.test(ticker)) return null;

  const encodedTicker = encodeURIComponent(ticker);

  if (fn === 'FA' || fn === 'FIN') {
    return {
      raw: trimmed,
      normalized: `${ticker} ${fn}`,
      route: `/dashboard/equity-research?ticker=${encodedTicker}&tab=financials`,
      label: `${ticker} — Financial Analysis`,
      category: 'EQUITY',
    };
  }

  if (fn === 'GP' || fn === 'EQ') {
    return {
      raw: trimmed,
      normalized: `${ticker} ${fn}`,
      route: `/dashboard/equity-research?ticker=${encodedTicker}`,
      label: `${ticker} — Equity Research`,
      category: 'EQUITY',
    };
  }

  if (fn === 'OWN') {
    return {
      raw: trimmed,
      normalized: `${ticker} OWN`,
      route: `/dashboard/equity-research?ticker=${encodedTicker}&tab=shareholding`,
      label: `${ticker} — Shareholding & Ownership`,
      category: 'EQUITY',
    };
  }

  if (fn === 'OMON' || fn === 'OPT') {
    return {
      raw: trimmed,
      normalized: `${ticker} ${fn}`,
      route: `/dashboard/derivatives?symbol=${encodedTicker}`,
      label: `${ticker} — Option Monitor (OMON)`,
      category: 'DERIVATIVES',
    };
  }

  if (fn === 'NEWS' || fn === 'FILINGS' || fn === 'ALERTS') {
    return {
      raw: trimmed,
      normalized: `${ticker} ${fn}`,
      route: `/dashboard/alerts?ticker=${encodedTicker}`,
      label: `${ticker} — Filings & Alerts Wire`,
      category: 'NEWS',
    };
  }

  return null;
}

/**
 * Programmatically open the global Bloomberg CommandBar from any client component.
 */
export function openCommandBar(): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(OPEN_COMMAND_BAR_EVENT));
  }
}

function loadHistory(): string[] {
  if (typeof window === 'undefined') return [];
  try {
    const raw = window.localStorage.getItem(HISTORY_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((item): item is string => typeof item === 'string' && item.trim().length > 0);
  } catch {
    return [];
  }
}

function saveHistory(items: string[]): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(HISTORY_STORAGE_KEY, JSON.stringify(items.slice(0, MAX_HISTORY_ITEMS)));
  } catch {
    // Ignore quota/privacy storage errors
  }
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest('[contenteditable="true"]'));
}

interface PaletteItem {
  id: string;
  command: string;
  label: string;
  description: string;
  route: string;
  category: ParsedCommand['category'];
  isRecent?: boolean;
}

const CATEGORY_BADGE_STYLES: Record<ParsedCommand['category'], string> = {
  EQUITY: 'bg-blue-500/15 text-blue-300 border-blue-500/30',
  DERIVATIVES: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
  MACRO: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
  FUNDS: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30',
  PORTFOLIO: 'bg-indigo-500/15 text-indigo-300 border-indigo-500/30',
  ANALYTICS: 'bg-purple-500/15 text-purple-300 border-purple-500/30',
  NEWS: 'bg-rose-500/15 text-rose-300 border-rose-500/30',
};

export function CommandBar() {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const [history, setHistory] = useState<string[]>([]);

  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setHistory(loadHistory());
  }, []);

  const closePalette = useCallback(() => {
    setOpen(false);
    setQuery('');
    setActiveIndex(0);
  }, []);

  const openPalette = useCallback(() => {
    setOpen(true);
    setActiveIndex(0);
  }, []);

  // Global keyboard shortcuts: Cmd/Ctrl+K and '/' outside editable inputs
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      const key = e.key.toLowerCase();
      if ((e.metaKey || e.ctrlKey) && key === 'k') {
        e.preventDefault();
        setOpen((prev) => !prev);
        return;
      }

      if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey && !open) {
        if (!isEditableElement(e.target)) {
          e.preventDefault();
          openPalette();
        }
        return;
      }

      if (e.key === 'Escape' && open) {
        e.preventDefault();
        closePalette();
      }
    };

    const handleCustomOpen = () => openPalette();

    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener(OPEN_COMMAND_BAR_EVENT, handleCustomOpen);
    return () => {
      window.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener(OPEN_COMMAND_BAR_EVENT, handleCustomOpen);
    };
  }, [open, openPalette, closePalette]);

  // Auto-focus input when opened
  useEffect(() => {
    if (open) {
      const id = window.requestAnimationFrame(() => {
        inputRef.current?.focus();
      });
      return () => window.cancelAnimationFrame(id);
    }
  }, [open]);

  const parsedDirect = useMemo(() => parseBloombergCommand(query), [query]);

  const items = useMemo<PaletteItem[]>(() => {
    const trimmed = query.trim().toUpperCase();
    const list: PaletteItem[] = [];
    const seenRoutes = new Set<string>();

    if (parsedDirect) {
      list.push({
        id: `direct-${parsedDirect.normalized}`,
        command: parsedDirect.normalized,
        label: parsedDirect.label,
        description: `Execute <GO> → ${parsedDirect.route}`,
        route: parsedDirect.route,
        category: parsedDirect.category,
      });
      seenRoutes.add(`${parsedDirect.normalized}|${parsedDirect.route}`);
    }

    // Recent commands
    for (const histCmd of history) {
      if (trimmed && !histCmd.toUpperCase().includes(trimmed)) continue;
      const parsed = parseBloombergCommand(histCmd);
      if (!parsed) continue;
      const key = `${parsed.normalized}|${parsed.route}`;
      if (seenRoutes.has(key)) continue;
      seenRoutes.add(key);
      list.push({
        id: `hist-${histCmd}`,
        command: parsed.normalized,
        label: parsed.label,
        description: `Recent → ${parsed.route}`,
        route: parsed.route,
        category: parsed.category,
        isRecent: true,
      });
    }

    // Built-in presets
    for (const preset of BUILTIN_PRESETS) {
      if (
        trimmed &&
        !preset.command.toUpperCase().includes(trimmed) &&
        !preset.label.toUpperCase().includes(trimmed) &&
        !preset.description.toUpperCase().includes(trimmed)
      ) {
        continue;
      }
      const key = `${preset.command}|${preset.route}`;
      if (seenRoutes.has(key)) continue;
      seenRoutes.add(key);
      list.push({
        id: `preset-${preset.command}`,
        command: preset.command,
        label: preset.label,
        description: preset.description,
        route: preset.route,
        category: preset.category,
      });
    }

    return list;
  }, [query, parsedDirect, history]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  // Keep active row scrolled into view
  useEffect(() => {
    if (!open || !listRef.current) return;
    const activeEl = listRef.current.querySelector<HTMLElement>(`[data-cmd-idx="${activeIndex}"]`);
    activeEl?.scrollIntoView({ block: 'nearest' });
  }, [activeIndex, open]);

  const executeItem = useCallback(
    (item: PaletteItem) => {
      const updated = [
        item.command,
        ...history.filter((entry) => entry.toUpperCase() !== item.command.toUpperCase()),
      ].slice(0, MAX_HISTORY_ITEMS);
      setHistory(updated);
      saveHistory(updated);
      closePalette();
      router.push(item.route);
    },
    [history, closePalette, router]
  );

  const handleInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (items.length > 0) {
        setActiveIndex((prev) => (prev + 1) % items.length);
      }
      return;
    }

    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (items.length > 0) {
        setActiveIndex((prev) => (prev - 1 + items.length) % items.length);
      }
      return;
    }

    if (e.key === 'Enter') {
      e.preventDefault();
      const target = items[activeIndex] ?? items[0];
      if (target) {
        executeItem(target);
      }
      return;
    }

    if (e.key === 'Escape') {
      e.preventDefault();
      closePalette();
    }
  };

  const handleClearHistory = () => {
    setHistory([]);
    saveHistory([]);
  };

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-[100] flex items-start justify-center bg-slate-950/75 backdrop-blur-sm pt-[10vh] px-4"
      role="dialog"
      aria-modal="true"
      aria-label="FinEngine Terminal Command Bar"
      onClick={closePalette}
    >
      <div
        className="w-full max-w-2xl bg-slate-950 border border-slate-700/90 rounded-xl shadow-2xl shadow-black/70 overflow-hidden text-slate-100"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Terminal Input Bar */}
        <div className="flex items-center gap-3 px-4 py-3.5 border-b border-slate-800 bg-slate-900/90">
          <div className="flex items-center justify-center w-7 h-7 rounded-md bg-amber-500/15 border border-amber-500/40 text-amber-400 shrink-0">
            <Terminal className="w-4 h-4" />
          </div>
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleInputKeyDown}
            placeholder="Type ticker or function: RELIANCE FA, NIFTY OMON, MACRO, LEDGER..."
            className="flex-1 bg-transparent text-sm font-mono text-amber-100 placeholder:text-slate-500 focus:outline-none uppercase tracking-wide"
            autoComplete="off"
            spellCheck={false}
            data-testid="command-bar-input"
          />
          {query && (
            <button
              type="button"
              onClick={() => setQuery('')}
              className="p-1 text-slate-400 hover:text-slate-200 transition-colors"
              aria-label="Clear command input"
            >
              <X className="w-4 h-4" />
            </button>
          )}
          <button
            type="button"
            onClick={() => {
              const target = items[activeIndex] ?? items[0];
              if (target) executeItem(target);
            }}
            disabled={items.length === 0}
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-400 text-slate-950 text-xs font-mono font-bold tracking-wider disabled:opacity-40 transition-colors"
          >
            <span>&lt;GO&gt;</span>
            <CornerDownLeft className="w-3 h-3" />
          </button>
        </div>

        {/* Quick Syntax Legend */}
        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 bg-slate-900/50 border-b border-slate-800/80 text-[11px] font-mono text-slate-400">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span>
              <strong className="text-amber-400">FA</strong> Financials
            </span>
            <span>
              <strong className="text-amber-400">GP</strong> Research
            </span>
            <span>
              <strong className="text-amber-400">OWN</strong> Shareholding
            </span>
            <span>
              <strong className="text-amber-400">OMON</strong> Options
            </span>
            <span>
              <strong className="text-amber-400">NEWS</strong> /{' '}
              <strong className="text-amber-400">MACRO</strong> /{' '}
              <strong className="text-amber-400">AUM</strong> /{' '}
              <strong className="text-amber-400">LEDGER</strong>
            </span>
          </div>
          {history.length > 0 && (
            <button
              type="button"
              onClick={handleClearHistory}
              className="inline-flex items-center gap-1 text-slate-500 hover:text-rose-400 transition-colors"
            >
              <Trash2 className="w-3 h-3" />
              <span>Clear History</span>
            </button>
          )}
        </div>

        {/* Results List */}
        <div
          ref={listRef}
          className="max-h-80 overflow-y-auto divide-y divide-slate-800/60"
          role="listbox"
        >
          {items.length === 0 ? (
            <div className="px-4 py-8 text-center text-xs text-slate-400 font-mono">
              <Search className="w-5 h-5 mx-auto mb-2 text-slate-600" />
              No matching terminal command. Try <span className="text-amber-300">RELIANCE FA</span>,{' '}
              <span className="text-amber-300">NIFTY OMON</span>, or{' '}
              <span className="text-amber-300">MACRO</span>.
            </div>
          ) : (
            items.map((item, idx) => {
              const isSelected = idx === activeIndex;
              return (
                <button
                  key={item.id}
                  type="button"
                  role="option"
                  aria-selected={isSelected}
                  data-cmd-idx={idx}
                  onMouseEnter={() => setActiveIndex(idx)}
                  onClick={() => executeItem(item)}
                  className={`w-full text-left px-4 py-2.5 flex items-center justify-between gap-3 transition-colors ${
                    isSelected
                      ? 'bg-slate-800/90 text-white'
                      : 'bg-transparent text-slate-300 hover:bg-slate-900/80'
                  }`}
                >
                  <div className="min-w-0 flex items-center gap-3">
                    <div className="flex items-center gap-1.5 shrink-0">
                      {item.isRecent ? (
                        <Clock className="w-3.5 h-3.5 text-slate-500" />
                      ) : (
                        <ArrowUpRight
                          className={`w-3.5 h-3.5 ${
                            isSelected ? 'text-amber-400' : 'text-slate-500'
                          }`}
                        />
                      )}
                      <span className="font-mono text-xs font-bold text-amber-300 bg-slate-900 border border-slate-700 px-2 py-0.5 rounded">
                        {item.command}
                      </span>
                    </div>
                    <div className="min-w-0">
                      <div className="text-xs font-semibold text-slate-100 truncate">
                        {item.label}
                      </div>
                      <div className="text-[11px] text-slate-400 truncate">
                        {item.description}
                      </div>
                    </div>
                  </div>
                  <span
                    className={`shrink-0 px-2 py-0.5 text-[10px] font-mono font-semibold uppercase rounded border ${
                      CATEGORY_BADGE_STYLES[item.category]
                    }`}
                  >
                    {item.category}
                  </span>
                </button>
              );
            })
          )}
        </div>

        {/* Footer Hints */}
        <div className="px-4 py-2 bg-slate-900/90 border-t border-slate-800 flex items-center justify-between text-[11px] font-mono text-slate-500">
          <div className="flex items-center gap-3">
            <span>↑↓ Navigate</span>
            <span>↵ Execute &lt;GO&gt;</span>
            <span>ESC Close</span>
          </div>
          <span>Cmd+K / Ctrl+K / /</span>
        </div>
      </div>
    </div>
  );
}

export default CommandBar;
