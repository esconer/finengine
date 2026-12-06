'use client';

/**
 * Interactive FinEngine User Guide Drawer built on Radix Dialog.
 * Triggered via Header "? Guide" button, PageGuide "Full Guide" button, or Shift+?.
 * Three tabs: This Page, All Features & Tasks, and Glossary & Shortcuts.
 */

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import {
  BookOpen,
  Compass,
  Search,
  Sparkles,
  Terminal,
  X,
  ArrowUpRight,
  ChevronDown,
  ChevronUp,
  HelpCircle,
} from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { METRIC_GLOSSARY } from '@/components/ui/MetricHelp';
import {
  FEATURE_TASKS,
  PAGE_GUIDES,
  getPageGuide,
} from '@/lib/pageGuides';
import { cn } from '@/lib/utils';

export type GuideTab = 'this-page' | 'tasks' | 'glossary';

export const OPEN_FEATURE_GUIDE_EVENT = 'finengine:open-feature-guide';

export function openFeatureGuide(tab?: GuideTab): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(
      new CustomEvent<{ tab?: GuideTab }>(OPEN_FEATURE_GUIDE_EVENT, {
        detail: { tab },
      })
    );
  }
}

interface CommandShortcutItem {
  mnemonic: string;
  target: string;
  description: string;
}

const COMMAND_SHORTCUTS: readonly CommandShortcutItem[] = [
  { mnemonic: 'RELIANCE FA', target: 'Equity Financials', description: '10–13Y Ind AS statements' },
  { mnemonic: 'HDFCBANK OWN', target: 'Shareholding', description: 'Promoter, FII/DII & pledge' },
  { mnemonic: 'NIFTY OMON', target: 'Option Chain', description: 'Greeks, PCR, Max Pain & payoff' },
  { mnemonic: 'BTST / BACKTEST', target: 'Backtest', description: 'PIT walk-forward backtester' },
  { mnemonic: 'LEDGER', target: 'FIFO Tax Lots', description: 'CAS import, LTCG harvest, ITR-2' },
  { mnemonic: 'TAX', target: 'Tax Report', description: 'STCG/LTCG & corporate actions' },
  { mnemonic: 'MANAGE', target: 'Holdings', description: 'Add/edit/import CSV holdings' },
  { mnemonic: 'RISK / STRESS', target: 'Risk Lab', description: 'Risk Studio & crash scenarios' },
  { mnemonic: 'REALIZED / FORECAST', target: 'Risk & GARCH', description: 'Realized risk & GJR-GARCH VaR' },
  { mnemonic: 'ATTRIB / CONC / LIQ', target: 'Risk Audit', description: 'Euler share, HHI & ADV liquidity' },
  { mnemonic: 'VOLSIZE / FACTOR', target: 'Quant Sizing', description: 'Vol sizing & factor betas' },
  { mnemonic: 'MF / AUM', target: 'Mutual Funds', description: 'AMFI X-Ray overlap & TER drag' },
  { mnemonic: 'MACRO / FLOWS', target: 'Macro & NSE', description: 'FX, G-Sec, RBI, delivery spikes' },
  { mnemonic: 'NEWS / LAKE / AI', target: 'Wire & Export', description: 'Filings, Lake sync & AI snapshot' },
];

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest('[contenteditable="true"]'));
}

export function FeatureGuideDrawer() {
  const pathname = usePathname();
  const [open, setOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<GuideTab>('this-page');
  const [taskSearch, setTaskSearch] = useState('');
  const [glossarySearch, setGlossarySearch] = useState('');
  const [expandedFormulas, setExpandedFormulas] = useState<Record<string, boolean>>({});

  const currentGuide = useMemo(() => getPageGuide(pathname), [pathname]);

  const handleOpen = useCallback((tab?: GuideTab) => {
    if (tab) {
      setActiveTab(tab);
    } else {
      setActiveTab('this-page');
    }
    setOpen(true);
  }, []);

  useEffect(() => {
    const onCustomOpen = (event: Event) => {
      const customEvent = event as CustomEvent<{ tab?: GuideTab }>;
      handleOpen(customEvent.detail?.tab);
    };

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === '?' && e.shiftKey && !e.metaKey && !e.ctrlKey && !e.altKey) {
        if (!isEditableTarget(e.target)) {
          e.preventDefault();
          handleOpen('this-page');
        }
      }
    };

    window.addEventListener(OPEN_FEATURE_GUIDE_EVENT, onCustomOpen);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener(OPEN_FEATURE_GUIDE_EVENT, onCustomOpen);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [handleOpen]);

  const filteredTasks = useMemo(() => {
    const q = taskSearch.trim().toLowerCase();
    if (!q) return FEATURE_TASKS;
    return FEATURE_TASKS.filter(
      (task) =>
        task.question.toLowerCase().includes(q) ||
        task.description.toLowerCase().includes(q) ||
        task.hub.toLowerCase().includes(q) ||
        task.keywords.some((kw) => kw.toLowerCase().includes(q))
    );
  }, [taskSearch]);

  const filteredPages = useMemo(() => {
    const q = taskSearch.trim().toLowerCase();
    const all = Object.values(PAGE_GUIDES);
    if (!q) return all;
    return all.filter(
      (page) =>
        page.title.toLowerCase().includes(q) ||
        page.summary.toLowerCase().includes(q) ||
        page.hub.toLowerCase().includes(q) ||
        page.route.toLowerCase().includes(q)
    );
  }, [taskSearch]);

  const filteredGlossary = useMemo(() => {
    const q = glossarySearch.trim().toLowerCase();
    const entries = Object.entries(METRIC_GLOSSARY);
    if (!q) return entries;
    return entries.filter(
      ([key, entry]) =>
        key.toLowerCase().includes(q) ||
        entry.label.toLowerCase().includes(q) ||
        entry.plainEnglish.toLowerCase().includes(q) ||
        entry.goodRange.toLowerCase().includes(q) ||
        entry.formula.toLowerCase().includes(q)
    );
  }, [glossarySearch]);

  const toggleFormula = (key: string) => {
    setExpandedFormulas((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent
        className="max-w-3xl max-h-[85vh] overflow-hidden flex flex-col p-0 bg-white dark:bg-slate-950 border-slate-200 dark:border-slate-800"
      >
        {/* Drawer Header */}
        <div className="flex items-start justify-between gap-4 px-6 pt-5 pb-4 border-b border-slate-200 dark:border-slate-800">
          <DialogHeader className="text-left">
            <div className="flex items-center gap-2">
              <div className="flex items-center justify-center w-7 h-7 rounded-lg bg-blue-600/10 dark:bg-blue-500/20 text-blue-600 dark:text-blue-400">
                <BookOpen className="w-4 h-4" />
              </div>
              <DialogTitle className="text-base sm:text-lg font-semibold text-slate-900 dark:text-slate-100">
                FinEngine User Guide
              </DialogTitle>
            </div>
            <DialogDescription className="text-xs sm:text-sm text-slate-600 dark:text-slate-400 mt-1">
              Plain-English walkthroughs, Indian market context, quick-jump tasks, and quantitative glossary.
            </DialogDescription>
          </DialogHeader>

          <button
            type="button"
            onClick={() => setOpen(false)}
            aria-label="Close User Guide"
            className="p-1.5 rounded-lg text-slate-500 hover:text-slate-900 hover:bg-slate-100 dark:text-slate-400 dark:hover:text-slate-100 dark:hover:bg-slate-800 transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Tab Bar */}
        <div
          role="tablist"
          aria-label="User Guide sections"
          className="flex items-center gap-1 px-6 py-2.5 border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900/60"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'this-page'}
            data-testid="guide-tab-this-page"
            onClick={() => setActiveTab('this-page')}
            className={cn(
              'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
              activeTab === 'this-page'
                ? 'bg-white dark:bg-slate-800 text-blue-700 dark:text-blue-300 shadow-sm border border-slate-200 dark:border-slate-700'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            )}
          >
            <HelpCircle className="w-3.5 h-3.5" />
            <span>This Page</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'tasks'}
            data-testid="guide-tab-tasks"
            onClick={() => setActiveTab('tasks')}
            className={cn(
              'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
              activeTab === 'tasks'
                ? 'bg-white dark:bg-slate-800 text-blue-700 dark:text-blue-300 shadow-sm border border-slate-200 dark:border-slate-700'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            )}
          >
            <Compass className="w-3.5 h-3.5" />
            <span>All Features &amp; Tasks</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'glossary'}
            data-testid="guide-tab-glossary"
            onClick={() => setActiveTab('glossary')}
            className={cn(
              'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
              activeTab === 'glossary'
                ? 'bg-white dark:bg-slate-800 text-blue-700 dark:text-blue-300 shadow-sm border border-slate-200 dark:border-slate-700'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            )}
          >
            <Terminal className="w-3.5 h-3.5" />
            <span>Glossary &amp; Shortcuts</span>
          </button>
        </div>

        {/* Scrollable Tab Panel Content */}
        <div className="flex-1 overflow-y-auto px-6 py-5 space-y-5">
          {activeTab === 'this-page' && (
            <div data-testid="guide-panel-this-page" className="space-y-4">
              {currentGuide ? (
                <>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="px-2 py-0.5 rounded-md text-[11px] font-semibold bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300">
                      {currentGuide.hub}
                    </span>
                    <span
                      className={cn(
                        'px-2 py-0.5 rounded-md text-[11px] font-semibold',
                        currentGuide.mode === 'simple'
                          ? 'bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-300 border border-emerald-200/70 dark:border-emerald-800/60'
                          : 'bg-indigo-50 dark:bg-indigo-950/50 text-indigo-700 dark:text-indigo-300 border border-indigo-200/70 dark:border-indigo-800/60'
                      )}
                    >
                      {currentGuide.mode === 'simple' ? 'Simple & Pro' : 'Pro Quant Lab'}
                    </span>
                    <span className="text-xs font-mono text-slate-500 dark:text-slate-400">
                      {currentGuide.route}
                    </span>
                  </div>

                  <div>
                    <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">
                      {currentGuide.title}
                    </h3>
                    <p className="text-sm text-slate-600 dark:text-slate-300 mt-1 leading-relaxed">
                      {currentGuide.summary}
                    </p>
                  </div>

                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/50 p-4">
                    <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400 mb-2.5">
                      How to use this page (3 steps)
                    </h4>
                    <ol className="space-y-2 text-sm text-slate-700 dark:text-slate-200">
                      {currentGuide.steps.map((step, idx) => (
                        <li key={idx} className="flex items-start gap-2.5">
                          <span className="flex items-center justify-center w-5 h-5 rounded-full bg-blue-600 text-white text-[11px] font-semibold shrink-0 mt-0.5">
                            {idx + 1}
                          </span>
                          <span className="leading-relaxed">{step}</span>
                        </li>
                      ))}
                    </ol>
                  </div>

                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div className="rounded-xl border border-amber-200/80 dark:border-amber-800/50 bg-amber-50/60 dark:bg-amber-950/30 p-3.5">
                      <div className="text-[11px] font-semibold uppercase tracking-wider text-amber-800 dark:text-amber-300 mb-1">
                        Indian Market Context
                      </div>
                      <p className="text-xs text-amber-900/90 dark:text-amber-100/90 leading-relaxed">
                        {currentGuide.indianContext}
                      </p>
                    </div>
                    <div className="rounded-xl border border-indigo-200/80 dark:border-indigo-800/50 bg-indigo-50/60 dark:bg-indigo-950/30 p-3.5">
                      <div className="flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wider text-indigo-800 dark:text-indigo-300 mb-1">
                        <Sparkles className="w-3 h-3" />
                        <span>Simple vs. Pro Mode</span>
                      </div>
                      <p className="text-xs text-indigo-900/90 dark:text-indigo-100/90 leading-relaxed">
                        {currentGuide.simpleVsPro}
                      </p>
                    </div>
                  </div>

                  {currentGuide.glossaryKeys.length > 0 && (
                    <div className="space-y-2">
                      <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                        Key Metrics on This Page
                      </h4>
                      <div className="grid grid-cols-1 gap-2">
                        {currentGuide.glossaryKeys.map((key) => {
                          const entry = METRIC_GLOSSARY[key];
                          if (!entry) return null;
                          const isExpanded = Boolean(expandedFormulas[key]);
                          return (
                            <div
                              key={key}
                              className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <span className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                                  {entry.label}
                                </span>
                                <button
                                  type="button"
                                  onClick={() => toggleFormula(key)}
                                  className="inline-flex items-center gap-1 text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline"
                                >
                                  {isExpanded ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
                                  <span>{isExpanded ? 'Hide formula' : 'Formula'}</span>
                                </button>
                              </div>
                              <p className="text-xs text-slate-600 dark:text-slate-300 mt-1">
                                {entry.plainEnglish}
                              </p>
                              {isExpanded && (
                                <div className="mt-2 pt-2 border-t border-slate-100 dark:border-slate-800 text-[11px] font-mono text-slate-700 dark:text-slate-300">
                                  {entry.formula}
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </>
              ) : (
                <div className="text-sm text-slate-600 dark:text-slate-400">
                  Browse the <strong>All Features &amp; Tasks</strong> tab to jump to any FinEngine workspace.
                </div>
              )}
            </div>
          )}

          {activeTab === 'tasks' && (
            <div data-testid="guide-panel-tasks" className="space-y-4">
              <div className="relative">
                <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  type="text"
                  value={taskSearch}
                  onChange={(e) => setTaskSearch(e.target.value)}
                  placeholder="Where do I... (e.g., Zerodha CSV, LTCG harvest, SIP, Nifty options, backtest)?"
                  aria-label="Search features and tasks"
                  data-testid="guide-tasks-search"
                  className="w-full pl-9 pr-3 py-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-sm text-slate-900 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
                />
              </div>

              <div className="space-y-2">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Quick-Jump Tasks ({filteredTasks.length})
                </h4>
                {filteredTasks.length === 0 ? (
                  <p className="text-xs text-slate-500 dark:text-slate-400 py-2">
                    No tasks match &ldquo;{taskSearch}&rdquo;. Try searching for CSV, LTCG, SIP, options, or backtest.
                  </p>
                ) : (
                  <div className="grid grid-cols-1 gap-2">
                    {filteredTasks.map((task) => (
                      <Link
                        key={task.id}
                        href={task.route}
                        onClick={() => setOpen(false)}
                        className="group flex items-start justify-between gap-3 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 hover:border-blue-400 dark:hover:border-blue-500/60 p-3 transition-colors"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="text-xs font-semibold text-slate-900 dark:text-slate-100 group-hover:text-blue-600 dark:group-hover:text-blue-400">
                              {task.question}
                            </span>
                            <span className="px-1.5 py-0.5 text-[10px] font-medium rounded bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-400">
                              {task.hub}
                            </span>
                          </div>
                          <p className="text-xs text-slate-600 dark:text-slate-400 mt-0.5">
                            {task.description}
                          </p>
                        </div>
                        <ArrowUpRight className="w-4 h-4 text-slate-400 group-hover:text-blue-600 dark:group-hover:text-blue-400 shrink-0 mt-0.5" />
                      </Link>
                    ))}
                  </div>
                )}
              </div>

              <div className="space-y-2 pt-2 border-t border-slate-200 dark:border-slate-800">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  All 28 Workspaces ({filteredPages.length})
                </h4>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {filteredPages.map((page) => (
                    <Link
                      key={page.route}
                      href={page.route}
                      onClick={() => setOpen(false)}
                      className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 px-3 py-2 text-xs hover:bg-slate-50 dark:hover:bg-slate-900 transition-colors"
                    >
                      <div className="min-w-0">
                        <div className="font-medium text-slate-900 dark:text-slate-100 truncate">
                          {page.title}
                        </div>
                        <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                          {page.hub}
                        </div>
                      </div>
                      <ArrowUpRight className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                    </Link>
                  ))}
                </div>
              </div>
            </div>
          )}

          {activeTab === 'glossary' && (
            <div data-testid="guide-panel-glossary" className="space-y-5">
              <div className="relative">
                <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  type="text"
                  value={glossarySearch}
                  onChange={(e) => setGlossarySearch(e.target.value)}
                  placeholder="Filter glossary terms (e.g., Sharpe, HHI, XIRR, GARCH, PCR, LTCG, TRI)..."
                  aria-label="Search glossary and shortcuts"
                  data-testid="guide-glossary-search"
                  className="w-full pl-9 pr-3 py-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-sm text-slate-900 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
                />
              </div>

              <div className="space-y-2">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Metric Glossary ({filteredGlossary.length})
                </h4>
                {filteredGlossary.length === 0 ? (
                  <p className="text-xs text-slate-500 dark:text-slate-400 py-2">
                    No glossary terms match &ldquo;{glossarySearch}&rdquo;.
                  </p>
                ) : (
                  <div className="space-y-2">
                    {filteredGlossary.map(([key, entry]) => {
                      const isExpanded = Boolean(expandedFormulas[`gloss-${key}`]);
                      return (
                        <div
                          key={key}
                          className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 p-3"
                        >
                          <div className="flex items-start justify-between gap-2">
                            <span className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                              {entry.label}
                            </span>
                            <button
                              type="button"
                              onClick={() => toggleFormula(`gloss-${key}`)}
                              className="inline-flex items-center gap-1 text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline shrink-0"
                            >
                              {isExpanded ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
                              <span>{isExpanded ? 'Hide formula' : 'Formula'}</span>
                            </button>
                          </div>
                          <p className="text-xs text-slate-600 dark:text-slate-300 mt-1 leading-relaxed">
                            {entry.plainEnglish}
                          </p>
                          <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">Guide: </span>
                            {entry.goodRange}
                          </p>
                          {isExpanded && (
                            <div className="mt-2 pt-2 border-t border-slate-100 dark:border-slate-800 space-y-1 text-[11px]">
                              <div className="font-mono bg-slate-50 dark:bg-slate-950 rounded px-2 py-1 text-slate-800 dark:text-slate-200">
                                {entry.formula}
                              </div>
                              {entry.proNote && (
                                <p className="text-slate-500 dark:text-slate-400">{entry.proNote}</p>
                              )}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              <div className="space-y-2 pt-3 border-t border-slate-200 dark:border-slate-800">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Terminal CommandBar Shortcuts (Cmd+K / Ctrl+K / /)
                </h4>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {COMMAND_SHORTCUTS.map((sc) => (
                    <div
                      key={sc.mnemonic}
                      className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/60 px-3 py-2 text-xs"
                    >
                      <div className="min-w-0">
                        <span className="font-mono font-semibold text-amber-700 dark:text-amber-300">
                          {sc.mnemonic}
                        </span>
                        <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                          {sc.description}
                        </div>
                      </div>
                      <span className="text-[11px] font-medium text-slate-700 dark:text-slate-300 shrink-0">
                        {sc.target}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

export default FeatureGuideDrawer;
