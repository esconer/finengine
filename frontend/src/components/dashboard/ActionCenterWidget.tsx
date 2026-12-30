'use client';

import React, { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import {
  ArrowRight,
  Clock,
  IndianRupee,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Zap,
} from 'lucide-react';
import {
  decisionsApi,
  type ActionPlanResponse,
  type ActionTicket,
  type ActionTicketAction,
} from '@/lib/api';
import { cn, formatCurrency } from '@/lib/utils';

const ACTION_BADGE_STYLES: Record<ActionTicketAction, string> = {
  BUY: 'bg-emerald-100 text-emerald-800 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800/70',
  ADD: 'bg-emerald-100 text-emerald-800 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800/70',
  TRIM: 'bg-rose-100 text-rose-800 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800/70',
  SELL: 'bg-rose-100 text-rose-800 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800/70',
  WAIT_FOR_LTCG:
    'bg-amber-100 text-amber-900 border-amber-200 dark:bg-amber-950/60 dark:text-amber-300 dark:border-amber-800/70',
  HARVEST_LTCG:
    'bg-indigo-100 text-indigo-800 border-indigo-200 dark:bg-indigo-950/60 dark:text-indigo-300 dark:border-indigo-800/70',
  HARVEST_STCL:
    'bg-purple-100 text-purple-800 border-purple-200 dark:bg-purple-950/60 dark:text-purple-300 dark:border-purple-800/70',
  HOLD: 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
};

function regimePillStyle(regime: string): string {
  const norm = regime.toLowerCase();
  if (norm === 'crisis') {
    return 'bg-rose-100 text-rose-800 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800/70';
  }
  if (norm === 'bull') {
    return 'bg-emerald-100 text-emerald-800 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800/70';
  }
  if (norm === 'calm') {
    return 'bg-blue-100 text-blue-800 border-blue-200 dark:bg-blue-950/60 dark:text-blue-300 dark:border-blue-800/70';
  }
  return 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700';
}

function formatRegimeLabel(regime: string): string {
  if (!regime) return 'Unknown';
  return regime.charAt(0).toUpperCase() + regime.slice(1).toLowerCase();
}

function formatShares(shares: number | null | undefined): string {
  if (shares === null || shares === undefined || !Number.isFinite(shares)) {
    return 'N/A';
  }
  return `${Math.trunc(shares).toLocaleString('en-IN')} sh`;
}

function formatSignedPct(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) {
    return 'N/A';
  }
  const sign = val > 0 ? '+' : '';
  return `${sign}${val.toFixed(1)}%`;
}

export interface ActionCenterWidgetProps {
  className?: string;
}

export function ActionCenterWidget({ className }: ActionCenterWidgetProps) {
  const [plan, setPlan] = useState<ActionPlanResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [freshCashInput, setFreshCashInput] = useState<string>('');

  const loadPlan = useCallback(async (freshCashInr: number, isRefresh = false) => {
    if (isRefresh) {
      setSubmitting(true);
    } else {
      setLoading(true);
    }
    setError(null);
    try {
      if (typeof decisionsApi?.getActionPlan !== 'function') { setPlan(null); return; }
      const resp = await decisionsApi.getActionPlan({
        fresh_cash_inr: freshCashInr,
        tax_aware: true,
      });
      setPlan(resp);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to load action plan.');
    } finally {
      setLoading(false);
      setSubmitting(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        if (typeof decisionsApi?.getActionPlan !== 'function') {
          if (active) setPlan(null);
          return;
        }
        const resp = await decisionsApi.getActionPlan({ fresh_cash_inr: 0, tax_aware: true });
        if (active) {
          setPlan(resp);
        }
      } catch (err) {
        if (active) {
          setError(err instanceof Error ? err.message : 'Unable to load action plan.');
        }
      } finally {
        if (active) {
          setLoading(false);
        }
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const handlePlanSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const parsed = Number(freshCashInput.replace(/,/g, '').trim());
    const cash = Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
    await loadPlan(cash, true);
  };

  const topTickets: ActionTicket[] = React.useMemo(() => {
    if (!plan?.tickets?.length) return [];
    const actionable = plan.tickets.filter((t) => t.action !== 'HOLD');
    return (actionable.length > 0 ? actionable : plan.tickets).slice(0, 3);
  }, [plan]);

  if (loading) {
    return (
      <section
        data-testid="action-center-widget-loading"
        aria-label="Portfolio Action Plan loading"
        className={cn(
          'rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm',
          className
        )}
      >
        <div className="flex items-center justify-between mb-4">
          <div className="h-5 w-44 rounded bg-slate-200 dark:bg-slate-800 animate-pulse" />
          <div className="h-4 w-32 rounded bg-slate-200 dark:bg-slate-800 animate-pulse" />
        </div>
        <div className="space-y-2.5">
          {[0, 1, 2].map((i) => (
            <div
              key={i}
              className="h-12 rounded-lg bg-slate-100 dark:bg-slate-800/70 animate-pulse"
            />
          ))}
        </div>
      </section>
    );
  }

  if (error || !plan || !plan.summary) {
    return (
      <section
        data-testid="action-center-widget-error"
        aria-label="Portfolio Action Plan"
        className={cn(
          'rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm',
          className
        )}
      >
        <div className="flex items-center justify-between gap-2 mb-2">
          <div className="flex items-center gap-2">
            <Zap className="w-4 h-4 text-blue-600 dark:text-blue-400" />
            <h2 className="text-sm font-semibold text-slate-900 dark:text-white">
              Portfolio Action Plan
            </h2>
          </div>
          <Link
            href="/dashboard/action-center"
            className="inline-flex items-center gap-1 text-xs font-medium text-blue-700 dark:text-blue-300 hover:underline"
          >
            <span>Open Action Center</span>
            <ArrowRight className="w-3.5 h-3.5" />
          </Link>
        </div>
        <div className="flex items-center justify-between gap-3 rounded-lg border border-amber-200 dark:border-amber-800/60 bg-amber-50/70 dark:bg-amber-950/30 px-3 py-2.5 text-xs text-amber-900 dark:text-amber-200">
          <span className="flex items-center gap-2">
            <ShieldAlert className="w-4 h-4 shrink-0" />
            <span>{error || 'Action plan is temporarily unavailable.'}</span>
          </span>
          <button
            type="button"
            onClick={() => loadPlan(0, true)}
            className="inline-flex items-center gap-1 px-2 py-1 rounded bg-white dark:bg-slate-900 border border-amber-300 dark:border-amber-700 text-amber-900 dark:text-amber-200 font-medium hover:bg-amber-100 dark:hover:bg-amber-900/40 transition-colors"
          >
            <RefreshCw className="w-3 h-3" />
            <span>Retry</span>
          </button>
        </div>
      </section>
    );
  }

  const regime = plan.regime_context?.current_regime ?? 'unavailable';
  const volDelta = plan.before_after_projection?.deltas?.annualized_volatility_pct;

  return (
    <section
      data-testid="action-center-widget"
      aria-label="Portfolio Action Plan"
      className={cn(
        'rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm',
        className
      )}
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-slate-100 dark:border-slate-800">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="inline-flex items-center justify-center w-7 h-7 rounded-lg bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300 border border-blue-200/80 dark:border-blue-800/60">
            <Zap className="w-4 h-4" />
          </span>
          <h2 className="text-sm sm:text-base font-semibold text-slate-900 dark:text-white">
            Portfolio Action Plan
          </h2>
          <span
            data-testid="widget-regime-pill"
            className={cn(
              'inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold border',
              regimePillStyle(regime)
            )}
          >
            {formatRegimeLabel(regime)} Regime
          </span>
        </div>

        <Link
          href="/dashboard/action-center"
          className="inline-flex items-center gap-1 text-xs font-semibold text-blue-700 dark:text-blue-300 hover:text-blue-800 dark:hover:text-blue-200 transition-colors"
        >
          <span>Open Action Center →</span>
        </Link>
      </div>

      {plan.status === 'empty_portfolio' ? (
        <div className="py-5 text-center space-y-2.5">
          <p className="text-sm text-slate-700 dark:text-slate-300">
            {plan.onboarding_note ||
              'Add holdings to generate prioritized buy, trim, and Indian tax-harvesting actions.'}
          </p>
          <Link
            href="/portfolio/manage"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold transition-colors"
          >
            <span>Add Holdings</span>
            <ArrowRight className="w-3.5 h-3.5" />
          </Link>
        </div>
      ) : (
        <>
          {/* Inline Fresh Cash Deployer */}
          <form
            onSubmit={handlePlanSubmit}
            className="mt-3 flex flex-wrap items-center gap-2 rounded-lg bg-slate-50 dark:bg-slate-950/70 border border-slate-200/80 dark:border-slate-800 px-3 py-2"
          >
            <label
              htmlFor="widget-fresh-cash-input"
              className="text-xs font-medium text-slate-700 dark:text-slate-300 flex items-center gap-1"
            >
              <IndianRupee className="w-3.5 h-3.5 text-emerald-600 dark:text-emerald-400" />
              <span>Deploy fresh cash ₹</span>
            </label>
            <input
              id="widget-fresh-cash-input"
              data-testid="widget-fresh-cash-input"
              type="number"
              min={0}
              step="1000"
              value={freshCashInput}
              onChange={(e) => setFreshCashInput(e.target.value)}
              placeholder="50000"
              className="w-32 rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1 text-xs font-mono tabular-nums text-slate-900 dark:text-white placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <button
              type="submit"
              disabled={submitting}
              data-testid="widget-plan-btn"
              className="inline-flex items-center gap-1 px-3 py-1 rounded-md bg-blue-600 hover:bg-blue-700 disabled:opacity-60 text-white text-xs font-semibold transition-colors"
            >
              {submitting ? (
                <RefreshCw className="w-3 h-3 animate-spin" />
              ) : (
                <Sparkles className="w-3 h-3" />
              )}
              <span>Plan</span>
            </button>
            {plan.fresh_cash_plan && plan.fresh_cash_plan.deployed_inr > 0 && (
              <span className="ml-auto text-[11px] font-medium text-emerald-700 dark:text-emerald-300 tabular-nums">
                Inflow: {formatCurrency(plan.fresh_cash_plan.deployed_inr, 'INR')} (₹0 tax)
              </span>
            )}
          </form>

          {/* Top 3 Prioritized Action Rows */}
          <div className="mt-3 divide-y divide-slate-100 dark:divide-slate-800/80">
            {topTickets.length === 0 ? (
              <p className="py-4 text-xs text-slate-600 dark:text-slate-400">
                Your portfolio is currently within target bands with no urgent actions.
              </p>
            ) : (
              topTickets.map((ticket) => (
                <div
                  key={`${ticket.ticker}-${ticket.action}`}
                  data-testid={`widget-ticket-${ticket.ticker}`}
                  className="py-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-2"
                >
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span
                        className={cn(
                          'inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-bold uppercase tracking-wide border',
                          ACTION_BADGE_STYLES[ticket.action]
                        )}
                      >
                        {ticket.action.replace(/_/g, ' ')}
                      </span>
                      <span className="text-xs font-semibold text-slate-900 dark:text-white truncate">
                        {ticket.plain_english_headline}
                      </span>
                    </div>
                    <div className="flex items-center gap-2 text-[11px] text-slate-600 dark:text-slate-400">
                      <Clock className="w-3 h-3 shrink-0 text-slate-400" />
                      <span className="truncate">{ticket.timing_signal}</span>
                    </div>
                  </div>

                  <div className="flex sm:flex-col items-center sm:items-end justify-between gap-1 shrink-0 tabular-nums">
                    <span className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                      {formatCurrency(
                        ticket.recommended_shares != null &&
                          ticket.recommended_shares > 0 &&
                          ticket.current_price_inr != null
                          ? Math.round(ticket.recommended_shares * ticket.current_price_inr * 100) / 100
                          : Math.abs(ticket.delta_inr),
                        'INR'
                      )}
                    </span>
                    <span className="text-[11px] font-mono text-slate-500 dark:text-slate-400">
                      {formatShares(ticket.recommended_shares)}
                    </span>
                  </div>
                </div>
              ))
            )}
          </div>
        </>
      )}

      {/* Footer micro-bar */}
      <div className="mt-3 pt-2.5 border-t border-slate-100 dark:border-slate-800 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-600 dark:text-slate-400">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 tabular-nums">
          <span>
            Est. Tax Saved:{' '}
            <strong className="text-emerald-700 dark:text-emerald-300">
              {formatCurrency(plan.summary?.potential_tax_saved_inr ?? 0, 'INR')}
            </strong>
          </span>
          <span>
            Vol Impact:{' '}
            <strong className="text-slate-900 dark:text-slate-100">
              {formatSignedPct(volDelta)}
            </strong>
          </span>
        </div>
        <p className="text-[10px] text-slate-500 dark:text-slate-400 truncate max-w-full">
          {plan.model_disclosure}
        </p>
      </div>
    </section>
  );
}

export default ActionCenterWidget;
