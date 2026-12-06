'use client';

import React, { Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { DashboardSkeleton } from '@/components/layout/DashboardSkeleton';
import {
  AlertTriangle,
  ArrowDown,
  ArrowRight,
  ArrowUp,
  ArrowUpDown,
  Calculator,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Download,
  IndianRupee,
  Info,
  RefreshCw,
  Scale,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Zap,
} from 'lucide-react';
import {
  decisionsApi,
  type ActionPlanRequest,
  type ActionPlanResponse,
  type ActionTicket,
  type ActionTicketAction,
  type EvaluateTradeRequest,
  type EvaluateTradeResponse,
  type TargetAllocationMethod,
} from '@/lib/api';
import { downloadCsv, rowsToCsv } from '@/lib/exportCsv';
import { useUIStore } from '@/lib/store';
import { cn, formatCurrency } from '@/lib/utils';

const DEFAULT_DISCLOSURE =
  'Quantitative decision-support model based on historical market data, portfolio weights, and Indian tax rules (Sec 111A/112A). Not SEBI-registered investment advice.';

const TARGET_METHOD_OPTIONS: Array<{ value: TargetAllocationMethod; label: string }> = [
  { value: 'hrp', label: 'HRP (Hierarchical Risk Parity)' },
  { value: 'min_vol', label: 'Min Vol (Minimum Variance)' },
  { value: 'risk_parity', label: 'Risk Parity (Equal Risk Contrib)' },
  { value: 'max_sharpe', label: 'Max Sharpe (Tangency)' },
  { value: 'min_cvar', label: 'Min CVaR (Tail-Risk Min)' },
  { value: 'equal_weight', label: 'Equal Weight (1/N)' },
];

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

const PRIORITY_STYLES: Record<string, string> = {
  high: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800/70',
  medium:
    'bg-amber-50 text-amber-800 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800/70',
  low: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
};

const CAP_LABELS: Record<string, string> = {
  inverse_vol: 'Inverse-Vol / Risk-Parity Cap',
  half_kelly: 'Half-Kelly Cap',
  concentration_sector: 'Concentration & Sector Cap',
  adv_liquidity: '10% ADV Liquidity Cap',
};

type SortColumn =
  | 'ticker'
  | 'action'
  | 'priority'
  | 'current_weight_pct'
  | 'delta_inr'
  | 'recommended_shares'
  | 'euler_risk_contribution_pct'
  | 'hhi_contribution'
  | 'ltcg_cliff_days'
  | 'rsi_14'
  | 'estimated_tax_inr'
  | 'estimated_statutory_cost_inr';

function fmtPct(val: number | null | undefined, digits = 1): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'N/A';
  return `${val.toFixed(digits)}%`;
}

function fmtSignedPct(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'N/A';
  const sign = val > 0 ? '+' : '';
  return `${sign}${val.toFixed(digits)}%`;
}

function fmtNum(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'N/A';
  return val.toFixed(digits);
}

function fmtSignedNum(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'N/A';
  const sign = val > 0 ? '+' : '';
  return `${sign}${val.toFixed(digits)}`;
}

function fmtShares(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'N/A';
  return `${Math.trunc(val).toLocaleString('en-IN')} shares`;
}

function fmtSharesShort(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'N/A';
  return Math.trunc(val).toLocaleString('en-IN');
}

function formatRegimeLabel(regime: string | null | undefined): string {
  if (!regime) return 'Unavailable';
  return regime.charAt(0).toUpperCase() + regime.slice(1).toLowerCase();
}

function regimePillClass(regime: string | null | undefined): string {
  const norm = (regime ?? '').toLowerCase();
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

function fitBadgeClass(verdict: string | undefined): string {
  if (verdict === 'Strong Fit') {
    return 'bg-emerald-100 text-emerald-900 border-emerald-300 dark:bg-emerald-950/60 dark:text-emerald-200 dark:border-emerald-800';
  }
  if (verdict === 'Moderate Fit (Watch Constraints)') {
    return 'bg-amber-100 text-amber-900 border-amber-300 dark:bg-amber-950/60 dark:text-amber-200 dark:border-amber-800';
  }
  return 'bg-rose-100 text-rose-900 border-rose-300 dark:bg-rose-950/60 dark:text-rose-200 dark:border-rose-800';
}

interface ActionTicketCardProps {
  ticket: ActionTicket;
  expanded: boolean;
  onToggle: () => void;
}

function ActionTicketCard({ ticket, expanded, onToggle }: ActionTicketCardProps) {
  return (
    <article
      data-testid={`ticket-card-${ticket.ticker}`}
      className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-sm space-y-2.5"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="space-y-1 min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <span
              className={cn(
                'inline-flex items-center px-2 py-0.5 rounded text-[11px] font-bold uppercase tracking-wide border',
                ACTION_BADGE_STYLES[ticket.action]
              )}
            >
              {ticket.action.replace(/_/g, ' ')}
            </span>
            <span
              className={cn(
                'inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase border',
                PRIORITY_STYLES[ticket.priority]
              )}
            >
              {ticket.priority}
            </span>
            <span className="text-xs font-mono font-semibold text-slate-600 dark:text-slate-400">
              {ticket.ticker}
            </span>
          </div>
          <h3 className="text-sm font-semibold text-slate-900 dark:text-white leading-snug">
            {ticket.plain_english_headline}
          </h3>
        </div>

        <div className="text-right shrink-0 tabular-nums">
          <div className="text-sm font-bold text-slate-900 dark:text-white">
            {formatCurrency(Math.abs(ticket.delta_inr), 'INR')}
          </div>
          <div
            data-testid={`ticket-shares-${ticket.ticker}`}
            className="text-xs font-mono text-slate-600 dark:text-slate-400"
          >
            {fmtShares(ticket.recommended_shares)}
          </div>
        </div>
      </div>

      <p className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
        {ticket.net_benefit_rationale}
      </p>

      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
        <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-700 dark:text-slate-300 bg-slate-100 dark:bg-slate-800/80 px-2.5 py-1 rounded-md">
          <Clock className="w-3.5 h-3.5 text-blue-600 dark:text-blue-400 shrink-0" />
          <span>{ticket.timing_signal}</span>
        </span>

        <button
          type="button"
          onClick={onToggle}
          aria-expanded={expanded}
          data-testid={`show-numbers-${ticket.ticker}`}
          className="inline-flex items-center gap-1 text-xs font-semibold text-blue-700 dark:text-blue-300 hover:underline"
        >
          <span>{expanded ? 'Hide numbers' : 'Show numbers'}</span>
          {expanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
        </button>
      </div>

      {expanded && (
        <div
          data-testid={`ticket-numbers-${ticket.ticker}`}
          className="mt-2 pt-3 border-t border-slate-100 dark:border-slate-800 grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5 text-xs tabular-nums"
        >
          <div>
            <div className="text-[10px] uppercase text-slate-500 dark:text-slate-400">Weight</div>
            <div className="font-semibold text-slate-900 dark:text-white">
              {fmtPct(ticket.current_weight_pct)} → {fmtPct(ticket.target_weight_pct)}
            </div>
          </div>
          <div>
            <div className="text-[10px] uppercase text-slate-500 dark:text-slate-400">Price</div>
            <div className="font-semibold text-slate-900 dark:text-white">
              {formatCurrency(ticket.current_price_inr, 'INR')}
            </div>
          </div>
          <div>
            <div className="text-[10px] uppercase text-slate-500 dark:text-slate-400">Euler Risk %</div>
            <div className="font-semibold text-slate-900 dark:text-white">
              {fmtPct(ticket.quantitative_drivers.euler_risk_contribution_pct)}
            </div>
          </div>
          <div>
            <div className="text-[10px] uppercase text-slate-500 dark:text-slate-400">RSI-14</div>
            <div className="font-semibold text-slate-900 dark:text-white">
              {fmtNum(ticket.quantitative_drivers.rsi_14, 1)}
            </div>
          </div>
          <div>
            <div className="text-[10px] uppercase text-slate-500 dark:text-slate-400">Est. Tax</div>
            <div className="font-semibold text-slate-900 dark:text-white">
              {formatCurrency(ticket.estimated_tax_inr, 'INR')}
            </div>
          </div>
          <div>
            <div className="text-[10px] uppercase text-slate-500 dark:text-slate-400">
              Statutory Cost
            </div>
            <div className="font-semibold text-slate-900 dark:text-white">
              {formatCurrency(ticket.estimated_statutory_cost_inr, 'INR')}
            </div>
          </div>
        </div>
      )}
    </article>
  );
}

function ActionCenterInner() {
  const searchParams = useSearchParams();
  const searchParamsKey = searchParams?.toString() ?? '';
  const experienceMode = useUIStore((s) => s?.experienceMode) ?? 'simple';
  const isProMode = experienceMode === 'pro';

  const [activeTab, setActiveTab] = useState<'plan' | 'evaluate'>('plan');

  // --- Action Plan state ---
  const [freshCashInput, setFreshCashInput] = useState<string>('');
  const [taxAware, setTaxAware] = useState<boolean>(true);
  const [targetMethod, setTargetMethod] = useState<TargetAllocationMethod>('hrp');
  const [maxSingleWeightPct, setMaxSingleWeightPct] = useState<number>(20);
  const [maxSectorWeightPct, setMaxSectorWeightPct] = useState<number>(40);
  const [riskBudgetInput, setRiskBudgetInput] = useState<string>('');
  const [rebalanceBandPct, setRebalanceBandPct] = useState<number>(2);
  const [brokeragePct, setBrokeragePct] = useState<string>('0');

  const [plan, setPlan] = useState<ActionPlanResponse | null>(null);
  const [planLoading, setPlanLoading] = useState<boolean>(true);
  const [planError, setPlanError] = useState<string | null>(null);
  const [expandedCards, setExpandedCards] = useState<Record<string, boolean>>({});
  const [showHoldTickets, setShowHoldTickets] = useState<boolean>(false);

  // Pro matrix sort state
  const [sortCol, setSortCol] = useState<SortColumn>('priority');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc');

  // --- Trade Evaluator state ---
  const [evalTicker, setEvalTicker] = useState<string>('');
  const [evalSide, setEvalSide] = useState<'BUY' | 'SELL'>('BUY');
  const [evalAmountInput, setEvalAmountInput] = useState<string>('');
  const [evalSharesInput, setEvalSharesInput] = useState<string>('');
  const [evalFunding, setEvalFunding] = useState<'fresh_cash' | 'pro_rata_trim'>('fresh_cash');
  const [evalResult, setEvalResult] = useState<EvaluateTradeResponse | null>(null);
  const [evalLoading, setEvalLoading] = useState<boolean>(false);
  const [evalError, setEvalError] = useState<string | null>(null);

  const buildPlanRequest = useCallback((): ActionPlanRequest => {
    const cashVal = Number(freshCashInput.replace(/,/g, '').trim());
    const cash = Number.isFinite(cashVal) && cashVal > 0 ? cashVal : 0;

    if (!isProMode) {
      return {
        fresh_cash_inr: cash,
        tax_aware: taxAware,
        target_method: 'hrp',
        max_single_weight: 0.2,
      };
    }

    const rbVal = Number(riskBudgetInput.trim());
    const brokVal = Number(brokeragePct.trim());

    return {
      fresh_cash_inr: cash,
      tax_aware: taxAware,
      target_method: targetMethod,
      max_single_weight: maxSingleWeightPct / 100,
      max_sector_weight: maxSectorWeightPct / 100,
      risk_budget_pct: Number.isFinite(rbVal) && rbVal > 0 ? rbVal : null,
      rebalance_band_pct: rebalanceBandPct,
      brokerage_pct: Number.isFinite(brokVal) && brokVal >= 0 ? brokVal : 0,
      include_technicals: true,
    };
  }, [
    freshCashInput,
    isProMode,
    taxAware,
    targetMethod,
    maxSingleWeightPct,
    maxSectorWeightPct,
    riskBudgetInput,
    rebalanceBandPct,
    brokeragePct,
  ]);

  const fetchActionPlan = useCallback(async (reqOverride?: ActionPlanRequest) => {
    setPlanLoading(true);
    setPlanError(null);
    try {
      const resp = await decisionsApi.getActionPlan(reqOverride ?? buildPlanRequest());
      setPlan(resp);
    } catch (err) {
      setPlanError(err instanceof Error ? err.message : 'Failed to generate portfolio action plan.');
    } finally {
      setPlanLoading(false);
    }
  }, [buildPlanRequest]);

  const runTradeEvaluation = useCallback(
    async (overrides?: Partial<EvaluateTradeRequest>) => {
      const tickerClean = (overrides?.ticker ?? evalTicker).trim().toUpperCase();
      if (!tickerClean) {
        setEvalError('Enter an NSE/BSE ticker symbol (e.g. RELIANCE.NS or INFY.NS).');
        return;
      }

      const side = overrides?.side ?? evalSide;
      const amtNum =
        overrides?.amount_inr !== undefined
          ? overrides.amount_inr
          : evalAmountInput.trim()
            ? Number(evalAmountInput.replace(/,/g, '').trim())
            : null;
      const shNum =
        overrides?.shares !== undefined
          ? overrides.shares
          : evalSharesInput.trim()
            ? Math.trunc(Number(evalSharesInput.replace(/,/g, '').trim()))
            : null;

      if (side === 'SELL' && (!amtNum || amtNum <= 0) && (!shNum || shNum <= 0)) {
        setEvalError('For SELL evaluations, enter either an Amount (₹) or number of Shares.');
        return;
      }

      const rbVal = Number(riskBudgetInput.trim());
      const brokVal = Number(brokeragePct.trim());

      const payload: EvaluateTradeRequest = {
        ticker: tickerClean,
        side,
        funding: overrides?.funding ?? evalFunding,
        max_single_weight: isProMode ? maxSingleWeightPct / 100 : 0.2,
        max_sector_weight: isProMode ? maxSectorWeightPct / 100 : 0.4,
        brokerage_pct: isProMode && Number.isFinite(brokVal) && brokVal >= 0 ? brokVal : 0,
      };
      if (isProMode && Number.isFinite(rbVal) && rbVal > 0) {
        payload.risk_budget_pct = rbVal;
      }
      if (amtNum !== null && amtNum !== undefined && Number.isFinite(amtNum) && amtNum > 0) {
        payload.amount_inr = amtNum;
      } else if (shNum !== null && shNum !== undefined && Number.isFinite(shNum) && shNum > 0) {
        payload.shares = shNum;
      }

      setEvalLoading(true);
      setEvalError(null);
      try {
        const resp = await decisionsApi.evaluateTrade(payload);
        setEvalResult(resp);
      } catch (err) {
        setEvalError(err instanceof Error ? err.message : 'Failed to evaluate trade.');
      } finally {
        setEvalLoading(false);
      }
    },
    [
      evalTicker,
      evalSide,
      evalAmountInput,
      evalSharesInput,
      evalFunding,
      isProMode,
      maxSingleWeightPct,
      maxSectorWeightPct,
      riskBudgetInput,
      brokeragePct,
    ]
  );

  // Initial mount: load Action Plan
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const resp = await decisionsApi.getActionPlan({
          fresh_cash_inr: 0,
          tax_aware: true,
          target_method: 'hrp',
          max_single_weight: 0.2,
        });
        if (active) setPlan(resp);
      } catch (err) {
        if (active) {
          setPlanError(
            err instanceof Error ? err.message : 'Failed to generate portfolio action plan.'
          );
        }
      } finally {
        if (active) setPlanLoading(false);
      }
    })();

    return () => {
      active = false;
    };
  }, []);

  // Sync URL query params (?ticker=...&side=...&amount_inr=...&shares=...) on mount and in-route navigation
  useEffect(() => {
    let active = true;
    const rawQuery =
      searchParamsKey ||
      (typeof window !== 'undefined' && window.location.search
        ? window.location.search.replace(/^\?/, '')
        : '');

    if (!rawQuery) {
      return () => {
        active = false;
      };
    }

    const params = new URLSearchParams(rawQuery);
    const qTicker = params.get('ticker')?.trim();
    const qSideRaw = params.get('side')?.trim().toUpperCase();
    const qSide: 'BUY' | 'SELL' = qSideRaw === 'SELL' ? 'SELL' : 'BUY';

    if (qTicker) {
      const normalizedTicker = qTicker.toUpperCase();
      setActiveTab('evaluate');
      setEvalTicker(normalizedTicker);
      setEvalSide(qSide);
      setEvalError(null);

      const qAmount = params.get('amount_inr');
      const qShares = params.get('shares');
      const parsedAmount = qAmount ? Number(qAmount) : null;
      const parsedShares = qShares ? Math.trunc(Number(qShares)) : null;
      setEvalAmountInput(parsedAmount && parsedAmount > 0 ? String(parsedAmount) : '');
      setEvalSharesInput(parsedShares && parsedShares > 0 ? String(parsedShares) : '');

      if (qSide === 'BUY' || (parsedAmount && parsedAmount > 0) || (parsedShares && parsedShares > 0)) {
        setEvalLoading(true);
        decisionsApi
          .evaluateTrade({
            ticker: normalizedTicker,
            side: qSide,
            funding: 'fresh_cash',
            ...(parsedAmount && parsedAmount > 0 ? { amount_inr: parsedAmount } : {}),
            ...(parsedShares && parsedShares > 0 ? { shares: parsedShares } : {}),
          })
          .then((res) => {
            if (active) setEvalResult(res);
          })
          .catch((err) => {
            if (active) {
              setEvalError(err instanceof Error ? err.message : 'Failed to evaluate trade.');
            }
          })
          .finally(() => {
            if (active) setEvalLoading(false);
          });
      }
    }

    return () => {
      active = false;
    };
  }, [searchParamsKey]);

  const groupedTickets = useMemo(() => {
    const tickets = plan?.tickets ?? [];
    const doNow = tickets.filter(
      (t) =>
        t.action === 'SELL' ||
        t.action === 'TRIM' ||
        t.action === 'BUY' ||
        t.action === 'ADD' ||
        t.action === 'HARVEST_LTCG' ||
        t.action === 'HARVEST_STCL'
    );
    const waitTax = tickets.filter((t) => t.action === 'WAIT_FOR_LTCG');
    const hold = tickets.filter((t) => t.action === 'HOLD');
    return { doNow, waitTax, hold };
  }, [plan]);

  const sortedTickets = useMemo(() => {
    const list = [...(plan?.tickets ?? [])];
    const prioRank: Record<string, number> = { high: 0, medium: 1, low: 2 };
    list.sort((a, b) => {
      let cmp = 0;
      switch (sortCol) {
        case 'ticker':
          cmp = a.ticker.localeCompare(b.ticker);
          break;
        case 'action':
          cmp = a.action.localeCompare(b.action);
          break;
        case 'priority':
          cmp = (prioRank[a.priority] ?? 9) - (prioRank[b.priority] ?? 9);
          break;
        case 'current_weight_pct':
          cmp = a.current_weight_pct - b.current_weight_pct;
          break;
        case 'delta_inr':
          cmp = a.delta_inr - b.delta_inr;
          break;
        case 'recommended_shares':
          cmp = (a.recommended_shares ?? -1) - (b.recommended_shares ?? -1);
          break;
        case 'euler_risk_contribution_pct':
          cmp =
            (a.quantitative_drivers.euler_risk_contribution_pct ?? -1) -
            (b.quantitative_drivers.euler_risk_contribution_pct ?? -1);
          break;
        case 'hhi_contribution':
          cmp = a.quantitative_drivers.hhi_contribution - b.quantitative_drivers.hhi_contribution;
          break;
        case 'ltcg_cliff_days':
          cmp =
            (a.quantitative_drivers.ltcg_cliff_days ?? 9999) -
            (b.quantitative_drivers.ltcg_cliff_days ?? 9999);
          break;
        case 'rsi_14':
          cmp = (a.quantitative_drivers.rsi_14 ?? -1) - (b.quantitative_drivers.rsi_14 ?? -1);
          break;
        case 'estimated_tax_inr':
          cmp = a.estimated_tax_inr - b.estimated_tax_inr;
          break;
        case 'estimated_statutory_cost_inr':
          cmp = a.estimated_statutory_cost_inr - b.estimated_statutory_cost_inr;
          break;
      }
      return sortDir === 'asc' ? cmp : -cmp;
    });
    return list;
  }, [plan, sortCol, sortDir]);

  const handleSort = (col: SortColumn) => {
    if (sortCol === col) {
      setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'));
    } else {
      setSortCol(col);
      setSortDir(col === 'ticker' || col === 'action' || col === 'priority' ? 'asc' : 'desc');
    }
  };

  const handleExportMatrixCsv = () => {
    if (!sortedTickets.length) return;
    const rows = sortedTickets.map((t) => ({
      Ticker: t.ticker,
      Action: t.action,
      Priority: t.priority,
      'Current Weight (%)': t.current_weight_pct,
      'Target Weight (%)': t.target_weight_pct,
      'Delta INR': t.delta_inr,
      'Int Shares': t.recommended_shares ?? 'N/A',
      'Euler RC (%)': t.quantitative_drivers.euler_risk_contribution_pct ?? 'N/A',
      'HHI Contrib': t.quantitative_drivers.hhi_contribution,
      'LTCG Cliff Days': t.quantitative_drivers.ltcg_cliff_days ?? 'N/A',
      'RSI-14': t.quantitative_drivers.rsi_14 ?? 'N/A',
      'ADV Days (10%)': t.quantitative_drivers.days_to_liquidate_at_10pct_adv ?? 'N/A',
      'Est. Tax INR': t.estimated_tax_inr,
      'Statutory Cost INR': t.estimated_statutory_cost_inr,
      'Timing Signal': t.timing_signal,
    }));
    const csv = rowsToCsv(rows);
    downloadCsv(csv, `finengine_action_plan_${plan?.target_method ?? 'hrp'}.csv`);
  };

  const renderSortIcon = (col: SortColumn) => {
    if (sortCol !== col) return <ArrowUpDown className="w-3 h-3 opacity-40 inline ml-1" />;
    return sortDir === 'asc' ? (
      <ArrowUp className="w-3 h-3 text-blue-600 dark:text-blue-400 inline ml-1" />
    ) : (
      <ArrowDown className="w-3 h-3 text-blue-600 dark:text-blue-400 inline ml-1" />
    );
  };

  const disclosureText =
    (activeTab === 'evaluate' ? evalResult?.model_disclosure : plan?.model_disclosure) ||
    plan?.model_disclosure ||
    evalResult?.model_disclosure ||
    DEFAULT_DISCLOSURE;

  return (
    <div className="space-y-6 pb-8">
      {/* Page Header (sole h1 on route) */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="space-y-1">
          <div className="flex items-center gap-2.5 flex-wrap">
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              Portfolio Decision &amp; Action Center
            </h1>
            {plan?.regime_context && (
              <span
                data-testid="action-center-regime-pill"
                className={cn(
                  'inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold border',
                  regimePillClass(plan.regime_context.current_regime)
                )}
              >
                {formatRegimeLabel(plan.regime_context.current_regime)} Regime
                {plan.regime_context.stability_pct !== null &&
                plan.regime_context.stability_pct !== undefined
                  ? ` · ${plan.regime_context.stability_pct.toFixed(0)}%`
                  : ''}
              </span>
            )}
            <span
              data-testid="action-center-mode-badge"
              className={cn(
                'inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold border',
                isProMode
                  ? 'bg-indigo-100 text-indigo-800 border-indigo-200 dark:bg-indigo-950/60 dark:text-indigo-300 dark:border-indigo-800'
                  : 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700'
              )}
            >
              {isProMode ? 'Pro Quant Mode' : 'Simple Mode'}
            </span>
          </div>
          <p className="text-sm text-slate-600 dark:text-slate-400">
            Prioritized buy, trim, tax-harvest, and fresh-cash actions plus a 4-cap Indian trade
            evaluator.
          </p>
        </div>

        {/* Workspace Tab Switcher */}
        <div
          role="tablist"
          aria-label="Action Center sections"
          className="inline-flex rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-100 dark:bg-slate-900 p-1 self-start sm:self-auto"
        >
          <button
            type="button"
            role="tab"
            id="tab-action-plan"
            aria-selected={activeTab === 'plan'}
            data-testid="tab-action-plan"
            onClick={() => setActiveTab('plan')}
            className={cn(
              'inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs sm:text-sm font-semibold transition-all',
              activeTab === 'plan'
                ? 'bg-white dark:bg-slate-800 text-blue-700 dark:text-blue-300 shadow-sm'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
            )}
          >
            <Zap className="w-4 h-4" />
            <span>Action Plan &amp; Cash</span>
          </button>
          <button
            type="button"
            role="tab"
            id="tab-trade-evaluator"
            aria-selected={activeTab === 'evaluate'}
            data-testid="tab-trade-evaluator"
            onClick={() => setActiveTab('evaluate')}
            className={cn(
              'inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs sm:text-sm font-semibold transition-all',
              activeTab === 'evaluate'
                ? 'bg-white dark:bg-slate-800 text-blue-700 dark:text-blue-300 shadow-sm'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
            )}
          >
            <Calculator className="w-4 h-4" />
            <span>Check a Trade</span>
          </button>
        </div>
      </div>

      {/* ================================================================== */}
      {/* TAB 1: PORTFOLIO ACTION PLAN & FRESH CASH DEPLOYER                 */}
      {/* ================================================================== */}
      {activeTab === 'plan' && (
        <section role="tabpanel" aria-labelledby="tab-action-plan" className="space-y-6">
          {/* Controls Bar */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void fetchActionPlan();
            }}
            data-testid="action-plan-controls"
            className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-4"
          >
            {!isProMode ? (
              /* Simple Mode single clean bar */
              <div className="flex flex-col sm:flex-row sm:items-end gap-3 sm:gap-4">
                <div className="flex-1 min-w-[200px]">
                  <label
                    htmlFor="fresh-cash-input"
                    className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                  >
                    Fresh Cash to Invest (₹)
                  </label>
                  <div className="relative">
                    <IndianRupee className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
                    <input
                      id="fresh-cash-input"
                      data-testid="fresh-cash-input"
                      type="number"
                      min={0}
                      step="1000"
                      value={freshCashInput}
                      onChange={(e) => setFreshCashInput(e.target.value)}
                      placeholder="e.g. 100000"
                      className="w-full pl-9 pr-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm font-mono tabular-nums text-slate-900 dark:text-white placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                  </div>
                </div>

                <label className="inline-flex items-center gap-2.5 px-3 py-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    data-testid="tax-smart-toggle"
                    checked={taxAware}
                    onChange={(e) => setTaxAware(e.target.checked)}
                    className="w-4 h-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                  />
                  <span className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                    Tax-Smart Mode
                  </span>
                </label>

                <button
                  type="submit"
                  disabled={planLoading}
                  data-testid="generate-plan-btn"
                  className="inline-flex items-center justify-center gap-2 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 disabled:opacity-60 text-white text-sm font-semibold shadow-sm transition-colors"
                >
                  {planLoading ? (
                    <RefreshCw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Sparkles className="w-4 h-4" />
                  )}
                  <span>Generate Plan</span>
                </button>
              </div>
            ) : (
              /* Pro Mode full quant control bar */
              <div data-testid="pro-quant-controls" className="space-y-4">
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5">
                  <div>
                    <label
                      htmlFor="fresh-cash-input"
                      className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                    >
                      Fresh Cash (₹)
                    </label>
                    <input
                      id="fresh-cash-input"
                      data-testid="fresh-cash-input"
                      type="number"
                      min={0}
                      step="1000"
                      value={freshCashInput}
                      onChange={(e) => setFreshCashInput(e.target.value)}
                      placeholder="0"
                      className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-xs font-mono tabular-nums text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                  </div>

                  <div>
                    <label
                      htmlFor="target-method-select"
                      className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                    >
                      Target Method
                    </label>
                    <select
                      id="target-method-select"
                      data-testid="target-method-select"
                      value={targetMethod}
                      onChange={(e) => setTargetMethod(e.target.value as TargetAllocationMethod)}
                      className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-xs font-medium text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                    >
                      {TARGET_METHOD_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="risk-budget-input"
                      className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                    >
                      Risk Budget Vol Cap (%)
                    </label>
                    <input
                      id="risk-budget-input"
                      data-testid="risk-budget-input"
                      type="number"
                      min={1}
                      max={100}
                      step="0.5"
                      value={riskBudgetInput}
                      onChange={(e) => setRiskBudgetInput(e.target.value)}
                      placeholder="Optional (e.g. 15)"
                      className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-xs font-mono tabular-nums text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                  </div>

                  <div>
                    <label
                      htmlFor="brokerage-pct-input"
                      className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                    >
                      Brokerage (%)
                    </label>
                    <input
                      id="brokerage-pct-input"
                      data-testid="brokerage-pct-input"
                      type="number"
                      min={0}
                      max={5}
                      step="0.05"
                      value={brokeragePct}
                      onChange={(e) => setBrokeragePct(e.target.value)}
                      className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-xs font-mono tabular-nums text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 pt-1">
                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <label
                        htmlFor="max-single-weight-slider"
                        className="font-semibold text-slate-700 dark:text-slate-300"
                      >
                        Max Single Stock Cap
                      </label>
                      <span className="font-mono font-semibold tabular-nums text-blue-700 dark:text-blue-300">
                        {maxSingleWeightPct}%
                      </span>
                    </div>
                    <input
                      id="max-single-weight-slider"
                      data-testid="max-single-weight-slider"
                      type="range"
                      min={5}
                      max={40}
                      step={1}
                      value={maxSingleWeightPct}
                      onChange={(e) => setMaxSingleWeightPct(Number(e.target.value))}
                      className="w-full accent-blue-600"
                    />
                  </div>

                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <label
                        htmlFor="max-sector-weight-slider"
                        className="font-semibold text-slate-700 dark:text-slate-300"
                      >
                        Max Sector Cap
                      </label>
                      <span className="font-mono font-semibold tabular-nums text-blue-700 dark:text-blue-300">
                        {maxSectorWeightPct}%
                      </span>
                    </div>
                    <input
                      id="max-sector-weight-slider"
                      data-testid="max-sector-weight-slider"
                      type="range"
                      min={20}
                      max={60}
                      step={1}
                      value={maxSectorWeightPct}
                      onChange={(e) => setMaxSectorWeightPct(Number(e.target.value))}
                      className="w-full accent-blue-600"
                    />
                  </div>

                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <label
                        htmlFor="rebalance-band-slider"
                        className="font-semibold text-slate-700 dark:text-slate-300"
                      >
                        Rebalance Deadband
                      </label>
                      <span className="font-mono font-semibold tabular-nums text-blue-700 dark:text-blue-300">
                        ±{rebalanceBandPct}%
                      </span>
                    </div>
                    <input
                      id="rebalance-band-slider"
                      data-testid="rebalance-band-slider"
                      type="range"
                      min={0}
                      max={15}
                      step={0.5}
                      value={rebalanceBandPct}
                      onChange={(e) => setRebalanceBandPct(Number(e.target.value))}
                      className="w-full accent-blue-600"
                    />
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-3 pt-2 border-t border-slate-100 dark:border-slate-800">
                  <label className="inline-flex items-center gap-2 cursor-pointer select-none">
                    <input
                      type="checkbox"
                      data-testid="tax-smart-toggle"
                      checked={taxAware}
                      onChange={(e) => setTaxAware(e.target.checked)}
                      className="w-4 h-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                    />
                    <span className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                      Tax-Aware Overlay (Sec 111A/112A FIFO Cliff &amp; Harvest)
                    </span>
                  </label>

                  <button
                    type="submit"
                    disabled={planLoading}
                    data-testid="generate-plan-btn"
                    className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 disabled:opacity-60 text-white text-xs sm:text-sm font-semibold shadow-sm transition-colors"
                  >
                    {planLoading ? (
                      <RefreshCw className="w-4 h-4 animate-spin" />
                    ) : (
                      <Sparkles className="w-4 h-4" />
                    )}
                    <span>Generate Plan</span>
                  </button>
                </div>
              </div>
            )}
          </form>

          {/* Error Banner */}
          {planError && (
            <div
              role="alert"
              className="rounded-xl border border-rose-200 dark:border-rose-800/70 bg-rose-50 dark:bg-rose-950/40 p-4 flex items-center justify-between gap-3 text-sm text-rose-900 dark:text-rose-200"
            >
              <div className="flex items-center gap-2">
                <ShieldAlert className="w-5 h-5 shrink-0" />
                <span>{planError}</span>
              </div>
              <button
                type="button"
                onClick={() => void fetchActionPlan()}
                className="px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-rose-300 dark:border-rose-700 text-xs font-semibold"
              >
                Retry
              </button>
            </div>
          )}

          {/* Loading Skeleton */}
          {planLoading && !plan && (
            <div data-testid="action-plan-loading" className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
                {[0, 1, 2].map((i) => (
                  <div
                    key={i}
                    className="h-24 rounded-xl bg-slate-200/70 dark:bg-slate-800/70 animate-pulse"
                  />
                ))}
              </div>
              <div className="h-48 rounded-xl bg-slate-200/70 dark:bg-slate-800/70 animate-pulse" />
            </div>
          )}

          {/* Empty Portfolio State */}
          {plan && plan.status === 'empty_portfolio' && (
            <div
              data-testid="empty-portfolio-state"
              className="rounded-xl border border-dashed border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 p-8 text-center space-y-3"
            >
              <div className="mx-auto w-11 h-11 rounded-full bg-blue-50 dark:bg-blue-950/60 flex items-center justify-center text-blue-600 dark:text-blue-400">
                <Zap className="w-5 h-5" />
              </div>
              <h2 className="text-lg font-semibold text-slate-900 dark:text-white">
                No Portfolio Holdings Found
              </h2>
              <p className="text-sm text-slate-600 dark:text-slate-400 max-w-md mx-auto">
                {plan.onboarding_note ||
                  'Add or import your NSE/BSE holdings to unlock prioritized buy, trim, LTCG cliff, and fresh-cash deployment actions.'}
              </p>
              <div className="pt-1">
                <Link
                  href="/portfolio/manage"
                  data-testid="empty-portfolio-cta"
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-sm font-semibold transition-colors"
                >
                  <span>Go to Portfolio Management</span>
                  <ArrowRight className="w-4 h-4" />
                </Link>
              </div>
            </div>
          )}

          {/* Loaded Action Plan Content */}
          {plan && plan.status === 'ok' && (
            <div className="space-y-6">
              {/* Data Quality Warnings */}
              {plan.data_quality_warnings.length > 0 && (
                <div
                  data-testid="data-quality-warnings"
                  className="rounded-xl border border-amber-200 dark:border-amber-800/70 bg-amber-50/80 dark:bg-amber-950/30 p-3.5 text-xs text-amber-900 dark:text-amber-200 space-y-1"
                >
                  <div className="font-semibold flex items-center gap-1.5">
                    <AlertTriangle className="w-4 h-4 shrink-0" />
                    <span>Data Quality &amp; Constraint Notes</span>
                  </div>
                  <ul className="list-disc pl-5 space-y-0.5">
                    {plan.data_quality_warnings.map((w, idx) => (
                      <li key={idx}>{w}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Before vs. After Projection */}
              {plan.before_after_projection && (
                <>
                  {!isProMode ? (
                    /* Simple Mode: 3 Plain-English KPI Delta Pills */
                    <div
                      data-testid="simple-kpi-pills"
                      className="grid grid-cols-1 md:grid-cols-3 gap-4"
                    >
                      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-sm">
                        <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                          Concentration Risk
                        </div>
                        <div className="mt-1.5 text-lg font-bold tabular-nums text-slate-900 dark:text-white">
                          {fmtPct(plan.before_after_projection.before.max_single_weight_pct)} →{' '}
                          {fmtPct(plan.before_after_projection.after.max_single_weight_pct)}{' '}
                          <span className="text-xs font-medium text-slate-500 dark:text-slate-400">
                            max stock
                          </span>
                        </div>
                        <div className="mt-1 text-xs text-slate-600 dark:text-slate-400 tabular-nums">
                          Top sector:{' '}
                          {fmtPct(plan.before_after_projection.before.top_sector_weight_pct)} →{' '}
                          {fmtPct(plan.before_after_projection.after.top_sector_weight_pct)}
                        </div>
                      </div>

                      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-sm">
                        <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                          Expected Swings
                        </div>
                        <div className="mt-1.5 text-lg font-bold tabular-nums text-slate-900 dark:text-white">
                          {fmtPct(plan.before_after_projection.before.annualized_volatility_pct)} →{' '}
                          {fmtPct(plan.before_after_projection.after.annualized_volatility_pct)}{' '}
                          <span className="text-xs font-medium text-slate-500 dark:text-slate-400">
                            vol
                          </span>
                        </div>
                        <div className="mt-1 text-xs text-slate-600 dark:text-slate-400 tabular-nums">
                          Delta:{' '}
                          {fmtSignedPct(
                            plan.before_after_projection.deltas.annualized_volatility_pct,
                            1
                          )}{' '}
                          annualized
                        </div>
                      </div>

                      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-sm">
                        <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                          Tax &amp; Charges
                        </div>
                        <div className="mt-1.5 text-lg font-bold tabular-nums text-slate-900 dark:text-white">
                          {formatCurrency(
                            plan.before_after_projection.total_tax_and_cost_drag_inr,
                            'INR'
                          )}{' '}
                          <span className="text-xs font-medium text-slate-500 dark:text-slate-400">
                            cost
                          </span>
                        </div>
                        <div className="mt-1 text-xs font-semibold text-emerald-700 dark:text-emerald-300 tabular-nums">
                          {formatCurrency(plan.summary.potential_tax_saved_inr, 'INR')} potential
                          tax saved
                        </div>
                      </div>
                    </div>
                  ) : (
                    /* Pro Mode: Full Before vs. After Risk Decomposition Table */
                    <div
                      data-testid="pro-before-after-table"
                      className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <h2 className="text-sm sm:text-base font-semibold text-slate-900 dark:text-white">
                          Before vs. After Risk Decomposition
                        </h2>
                        <span className="text-xs font-mono text-slate-500 dark:text-slate-400 tabular-nums">
                          Book: {formatCurrency(plan.portfolio_value_inr, 'INR')} · Method:{' '}
                          {plan.target_method.toUpperCase()} ({plan.cov_estimator ?? 'N/A'})
                        </span>
                      </div>

                      <div className="overflow-x-auto">
                        <table className="w-full text-xs tabular-nums">
                          <thead>
                            <tr className="border-b border-slate-200 dark:border-slate-800 text-left text-[11px] uppercase text-slate-500 dark:text-slate-400">
                              <th className="py-2 pr-4 font-semibold">Metric</th>
                              <th className="py-2 px-3 font-semibold text-right">Before</th>
                              <th className="py-2 px-3 font-semibold text-right">After</th>
                              <th className="py-2 pl-3 font-semibold text-right">Delta</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-slate-100 dark:divide-slate-800/80 text-slate-800 dark:text-slate-200">
                            <tr>
                              <td className="py-2 pr-4 font-medium">Herfindahl Index (HHI)</td>
                              <td className="py-2 px-3 text-right">
                                {fmtNum(plan.before_after_projection.before.herfindahl_index, 4)}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtNum(plan.before_after_projection.after.herfindahl_index, 4)}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedNum(
                                  plan.before_after_projection.deltas.herfindahl_index,
                                  4
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">Effective Positions (1/HHI)</td>
                              <td className="py-2 px-3 text-right">
                                {fmtNum(plan.before_after_projection.before.effective_positions, 2)}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtNum(plan.before_after_projection.after.effective_positions, 2)}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedNum(
                                  plan.before_after_projection.deltas.effective_positions,
                                  2
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">Max Single Stock Weight</td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(plan.before_after_projection.before.max_single_weight_pct)}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(plan.before_after_projection.after.max_single_weight_pct)}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedPct(
                                  plan.before_after_projection.deltas.max_single_weight_pct,
                                  1
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">Top Sector Weight</td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(plan.before_after_projection.before.top_sector_weight_pct)}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(plan.before_after_projection.after.top_sector_weight_pct)}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedPct(
                                  plan.before_after_projection.deltas.top_sector_weight_pct,
                                  1
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">Annualized Volatility</td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(
                                  plan.before_after_projection.before.annualized_volatility_pct
                                )}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(
                                  plan.before_after_projection.after.annualized_volatility_pct
                                )}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedPct(
                                  plan.before_after_projection.deltas.annualized_volatility_pct,
                                  2
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">Expected Sample Sharpe</td>
                              <td className="py-2 px-3 text-right">
                                {fmtNum(plan.before_after_projection.before.expected_sharpe, 2)}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtNum(plan.before_after_projection.after.expected_sharpe, 2)}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedNum(
                                  plan.before_after_projection.deltas.expected_sharpe,
                                  2
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">Max Euler Risk Contribution</td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(
                                  plan.before_after_projection.before.max_risk_contribution_pct
                                )}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {fmtPct(
                                  plan.before_after_projection.after.max_risk_contribution_pct
                                )}
                              </td>
                              <td className="py-2 pl-3 text-right font-semibold">
                                {fmtSignedPct(
                                  plan.before_after_projection.deltas.max_risk_contribution_pct,
                                  1
                                )}
                              </td>
                            </tr>
                            <tr>
                              <td className="py-2 pr-4 font-medium">
                                Total Tax + Statutory Friction Drag
                              </td>
                              <td className="py-2 px-3 text-right">—</td>
                              <td className="py-2 px-3 text-right font-semibold">
                                {formatCurrency(
                                  plan.before_after_projection.total_tax_and_cost_drag_inr,
                                  'INR'
                                )}
                              </td>
                              <td className="py-2 pl-3 text-right text-emerald-700 dark:text-emerald-300 font-semibold">
                                Saved {formatCurrency(plan.summary.potential_tax_saved_inr, 'INR')}
                              </td>
                            </tr>
                          </tbody>
                        </table>
                      </div>

                      <p
                        data-testid="pa2-basis-note"
                        className="text-[11px] text-slate-500 dark:text-slate-400 flex items-center gap-1.5"
                      >
                        <Info className="w-3.5 h-3.5 shrink-0" />
                        <span>{plan.before_after_projection.basis_note}</span>
                      </p>
                    </div>
                  )}
                </>
              )}

              {/* Fresh Cash Plan Block (shown in both modes when fresh_cash_plan has allocations) */}
              {plan.fresh_cash_plan && plan.fresh_cash_plan.allocations.length > 0 && (
                <div
                  data-testid="fresh-cash-buys-section"
                  className="rounded-xl border border-emerald-200 dark:border-emerald-800/70 bg-emerald-50/40 dark:bg-emerald-950/20 p-4 sm:p-5 space-y-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <h2 className="text-sm sm:text-base font-semibold text-slate-900 dark:text-white flex items-center gap-2">
                        <IndianRupee className="w-4 h-4 text-emerald-600 dark:text-emerald-400" />
                        <span>Fresh Cash Buys (Inflow-Only, ₹0 Capital Gains Tax)</span>
                      </h2>
                      <p className="text-xs text-slate-600 dark:text-slate-400 mt-0.5">
                        {plan.fresh_cash_plan.tax_avoided_note}
                      </p>
                    </div>
                    <div className="text-right text-xs tabular-nums">
                      <div className="font-bold text-emerald-800 dark:text-emerald-300">
                        Deployed: {formatCurrency(plan.fresh_cash_plan.deployed_inr, 'INR')} /{' '}
                        {formatCurrency(plan.fresh_cash_plan.fresh_cash_inr, 'INR')}
                      </div>
                      <div className="text-slate-600 dark:text-slate-400">
                        Residual:{' '}
                        {formatCurrency(plan.fresh_cash_plan.unallocated_residual_inr, 'INR')} ·
                        Statutory:{' '}
                        {formatCurrency(plan.fresh_cash_plan.estimated_statutory_cost_inr, 'INR')}
                      </div>
                    </div>
                  </div>

                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    {plan.fresh_cash_plan.allocations.map((alloc) => (
                      <div
                        key={alloc.ticker}
                        data-testid={`fresh-cash-card-${alloc.ticker}`}
                        className="rounded-lg border border-emerald-200/80 dark:border-emerald-800/60 bg-white dark:bg-slate-900 p-3.5 flex items-start justify-between gap-3"
                      >
                        <div className="space-y-1 min-w-0">
                          <div className="flex items-center gap-2">
                            <span className="px-1.5 py-0.5 rounded text-[10px] font-bold uppercase bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300">
                              BUY INFLOW
                            </span>
                            <span className="text-sm font-bold text-slate-900 dark:text-white">
                              {alloc.ticker}
                            </span>
                          </div>
                          <p className="text-xs text-slate-600 dark:text-slate-300">
                            {alloc.rationale}
                          </p>
                          <div className="text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                            Weight: {fmtPct(alloc.current_weight_pct)} →{' '}
                            {fmtPct(alloc.post_inflow_weight_pct)} (Target{' '}
                            {fmtPct(alloc.target_weight_pct)})
                          </div>
                        </div>

                        <div className="text-right shrink-0 tabular-nums">
                          <div className="text-sm font-bold text-slate-900 dark:text-white">
                            {formatCurrency(alloc.allocation_inr, 'INR')}
                          </div>
                          <div className="text-xs font-mono text-emerald-700 dark:text-emerald-300 font-semibold">
                            {fmtShares(alloc.recommended_shares)}
                          </div>
                          <div className="text-[11px] text-slate-500 dark:text-slate-400">
                            @ {formatCurrency(alloc.current_price_inr, 'INR')}
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Simple Mode Grouped Action Cards vs Pro Mode Quantitative Driver Matrix */}
              {!isProMode ? (
                <div className="space-y-6">
                  {/* Group 1: Do Now */}
                  <div data-testid="group-do-now" className="space-y-3">
                    <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-700 dark:text-slate-300 flex items-center gap-2">
                      <Zap className="w-4 h-4 text-blue-600 dark:text-blue-400" />
                      <span>Do Now ({groupedTickets.doNow.length})</span>
                    </h2>
                    {groupedTickets.doNow.length === 0 ? (
                      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 text-xs text-slate-600 dark:text-slate-400">
                        No immediate buy, trim, or tax-harvest actions required right now.
                      </div>
                    ) : (
                      <div className="space-y-3">
                        {groupedTickets.doNow.map((ticket) => (
                          <ActionTicketCard
                            key={`${ticket.ticker}-${ticket.action}`}
                            ticket={ticket}
                            expanded={Boolean(expandedCards[`${ticket.ticker}-${ticket.action}`])}
                            onToggle={() =>
                              setExpandedCards((prev) => ({
                                ...prev,
                                [`${ticket.ticker}-${ticket.action}`]:
                                  !prev[`${ticket.ticker}-${ticket.action}`],
                              }))
                            }
                          />
                        ))}
                      </div>
                    )}
                  </div>

                  {/* Group 2: Wait (Save Tax) */}
                  <div data-testid="group-wait-tax" className="space-y-3">
                    <h2 className="text-sm font-semibold uppercase tracking-wider text-amber-800 dark:text-amber-300 flex items-center gap-2">
                      <Clock className="w-4 h-4 text-amber-600 dark:text-amber-400" />
                      <span>Wait (Save Tax) ({groupedTickets.waitTax.length})</span>
                    </h2>
                    {groupedTickets.waitTax.length === 0 ? (
                      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 text-xs text-slate-600 dark:text-slate-400">
                        No holdings are currently inside the 30-day Indian LTCG tax cliff window.
                      </div>
                    ) : (
                      <div className="space-y-3">
                        {groupedTickets.waitTax.map((ticket) => (
                          <ActionTicketCard
                            key={`${ticket.ticker}-${ticket.action}`}
                            ticket={ticket}
                            expanded={Boolean(expandedCards[`${ticket.ticker}-${ticket.action}`])}
                            onToggle={() =>
                              setExpandedCards((prev) => ({
                                ...prev,
                                [`${ticket.ticker}-${ticket.action}`]:
                                  !prev[`${ticket.ticker}-${ticket.action}`],
                              }))
                            }
                          />
                        ))}
                      </div>
                    )}
                  </div>

                  {/* Optional Hold group */}
                  {groupedTickets.hold.length > 0 && (
                    <div className="space-y-2">
                      <button
                        type="button"
                        onClick={() => setShowHoldTickets((s) => !s)}
                        className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white"
                      >
                        {showHoldTickets ? (
                          <ChevronUp className="w-3.5 h-3.5" />
                        ) : (
                          <ChevronDown className="w-3.5 h-3.5" />
                        )}
                        <span>
                          {showHoldTickets ? 'Hide' : 'Show'} Hold Positions (
                          {groupedTickets.hold.length})
                        </span>
                      </button>
                      {showHoldTickets && (
                        <div className="space-y-2.5">
                          {groupedTickets.hold.map((ticket) => (
                            <ActionTicketCard
                              key={`${ticket.ticker}-${ticket.action}`}
                              ticket={ticket}
                              expanded={Boolean(expandedCards[`${ticket.ticker}-${ticket.action}`])}
                              onToggle={() =>
                                setExpandedCards((prev) => ({
                                  ...prev,
                                  [`${ticket.ticker}-${ticket.action}`]:
                                    !prev[`${ticket.ticker}-${ticket.action}`],
                                }))
                              }
                            />
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              ) : (
                /* Pro Mode: Full Sortable Quantitative Driver Matrix + CSV Export */
                <div
                  data-testid="pro-driver-matrix"
                  className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <h2 className="text-sm sm:text-base font-semibold text-slate-900 dark:text-white">
                        Quantitative Driver Matrix ({sortedTickets.length})
                      </h2>
                      <p className="text-xs text-slate-500 dark:text-slate-400">
                        Click column headers to sort. Unpriced holdings report N/A shares honestly.
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={handleExportMatrixCsv}
                      data-testid="export-matrix-csv-btn"
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700 text-xs font-semibold text-slate-800 dark:text-slate-200 transition-colors"
                    >
                      <Download className="w-3.5 h-3.5" />
                      <span>Export CSV</span>
                    </button>
                  </div>

                  <div className="overflow-x-auto">
                    <table className="w-full text-xs tabular-nums">
                      <thead>
                        <tr className="border-b border-slate-200 dark:border-slate-800 text-left text-[11px] uppercase text-slate-500 dark:text-slate-400">
                          <th className="py-2 pr-3">
                            <button type="button" onClick={() => handleSort('ticker')}>
                              Ticker{renderSortIcon('ticker')}
                            </button>
                          </th>
                          <th className="py-2 px-2">
                            <button type="button" onClick={() => handleSort('action')}>
                              Action{renderSortIcon('action')}
                            </button>
                          </th>
                          <th className="py-2 px-2">
                            <button type="button" onClick={() => handleSort('priority')}>
                              Prio{renderSortIcon('priority')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('current_weight_pct')}>
                              Curr → Tgt %{renderSortIcon('current_weight_pct')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('delta_inr')}>
                              Δ₹{renderSortIcon('delta_inr')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('recommended_shares')}>
                              Int Shares{renderSortIcon('recommended_shares')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button
                              type="button"
                              onClick={() => handleSort('euler_risk_contribution_pct')}
                            >
                              Euler RC %{renderSortIcon('euler_risk_contribution_pct')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('hhi_contribution')}>
                              HHI{renderSortIcon('hhi_contribution')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('ltcg_cliff_days')}>
                              Cliff d{renderSortIcon('ltcg_cliff_days')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('rsi_14')}>
                              RSI-14{renderSortIcon('rsi_14')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">ADV d</th>
                          <th className="py-2 px-2 text-right">
                            <button type="button" onClick={() => handleSort('estimated_tax_inr')}>
                              Est. Tax{renderSortIcon('estimated_tax_inr')}
                            </button>
                          </th>
                          <th className="py-2 px-2 text-right">
                            <button
                              type="button"
                              onClick={() => handleSort('estimated_statutory_cost_inr')}
                            >
                              Stat. Cost{renderSortIcon('estimated_statutory_cost_inr')}
                            </button>
                          </th>
                          <th className="py-2 pl-2">Timing Signal</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100 dark:divide-slate-800/80 text-slate-800 dark:text-slate-200">
                        {sortedTickets.map((t) => (
                          <tr
                            key={`${t.ticker}-${t.action}`}
                            className="hover:bg-slate-50 dark:hover:bg-slate-800/40"
                          >
                            <td className="py-2.5 pr-3 font-mono font-semibold text-slate-900 dark:text-white whitespace-nowrap">
                              {t.ticker}
                            </td>
                            <td className="py-2.5 px-2 whitespace-nowrap">
                              <span
                                className={cn(
                                  'inline-flex px-1.5 py-0.5 rounded text-[10px] font-bold border',
                                  ACTION_BADGE_STYLES[t.action]
                                )}
                              >
                                {t.action}
                              </span>
                            </td>
                            <td className="py-2.5 px-2 whitespace-nowrap">
                              <span
                                className={cn(
                                  'inline-flex px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase border',
                                  PRIORITY_STYLES[t.priority]
                                )}
                              >
                                {t.priority}
                              </span>
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {fmtPct(t.current_weight_pct)} → {fmtPct(t.target_weight_pct)}
                            </td>
                            <td className="py-2.5 px-2 text-right font-semibold whitespace-nowrap">
                              {formatCurrency(t.delta_inr, 'INR')}
                            </td>
                            <td
                              data-testid={`matrix-shares-${t.ticker}`}
                              className="py-2.5 px-2 text-right font-mono whitespace-nowrap"
                            >
                              {fmtSharesShort(t.recommended_shares)}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {fmtPct(t.quantitative_drivers.euler_risk_contribution_pct)}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {fmtNum(t.quantitative_drivers.hhi_contribution, 4)}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {t.quantitative_drivers.ltcg_cliff_days !== null &&
                              t.quantitative_drivers.ltcg_cliff_days !== undefined
                                ? `${t.quantitative_drivers.ltcg_cliff_days}d`
                                : '—'}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {fmtNum(t.quantitative_drivers.rsi_14, 1)}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {fmtNum(t.quantitative_drivers.days_to_liquidate_at_10pct_adv, 2)}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {formatCurrency(t.estimated_tax_inr, 'INR')}
                            </td>
                            <td className="py-2.5 px-2 text-right whitespace-nowrap">
                              {formatCurrency(t.estimated_statutory_cost_inr, 'INR')}
                            </td>
                            <td className="py-2.5 pl-2 max-w-[240px] truncate" title={t.timing_signal}>
                              {t.timing_signal}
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
      )}

      {/* ================================================================== */}
      {/* TAB 2: TRADE EVALUATOR ("Check a Trade / How Much to Buy?")        */}
      {/* ================================================================== */}
      {activeTab === 'evaluate' && (
        <section role="tabpanel" aria-labelledby="tab-trade-evaluator" className="space-y-6">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void runTradeEvaluation();
            }}
            data-testid="trade-evaluator-form"
            className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-4"
          >
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3.5 items-end">
              <div>
                <label
                  htmlFor="eval-ticker-input"
                  className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                >
                  Ticker (NSE/BSE)
                </label>
                <input
                  id="eval-ticker-input"
                  data-testid="eval-ticker-input"
                  type="text"
                  value={evalTicker}
                  onChange={(e) => setEvalTicker(e.target.value.toUpperCase())}
                  placeholder="e.g. RELIANCE.NS"
                  className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm font-mono uppercase text-slate-900 dark:text-white placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
              </div>

              <div>
                <span className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  Side
                </span>
                <div className="grid grid-cols-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-slate-100 dark:bg-slate-950 p-0.5">
                  <button
                    type="button"
                    data-testid="eval-side-buy"
                    aria-pressed={evalSide === 'BUY'}
                    onClick={() => setEvalSide('BUY')}
                    className={cn(
                      'py-1.5 rounded-md text-xs font-bold transition-colors',
                      evalSide === 'BUY'
                        ? 'bg-emerald-600 text-white shadow-sm'
                        : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                    )}
                  >
                    BUY
                  </button>
                  <button
                    type="button"
                    data-testid="eval-side-sell"
                    aria-pressed={evalSide === 'SELL'}
                    onClick={() => setEvalSide('SELL')}
                    className={cn(
                      'py-1.5 rounded-md text-xs font-bold transition-colors',
                      evalSide === 'SELL'
                        ? 'bg-rose-600 text-white shadow-sm'
                        : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                    )}
                  >
                    SELL
                  </button>
                </div>
              </div>

              <div>
                <label
                  htmlFor="eval-amount-input"
                  className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                >
                  Amount (₹)
                </label>
                <input
                  id="eval-amount-input"
                  data-testid="eval-amount-input"
                  type="number"
                  min={0}
                  step="1000"
                  value={evalAmountInput}
                  onChange={(e) => {
                    setEvalAmountInput(e.target.value);
                    if (e.target.value) setEvalSharesInput('');
                  }}
                  placeholder={evalSide === 'BUY' ? 'Blank = auto optimal size' : 'Enter ₹ amount'}
                  className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm font-mono tabular-nums text-slate-900 dark:text-white placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
              </div>

              <div>
                <label
                  htmlFor="eval-shares-input"
                  className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                >
                  OR Shares
                </label>
                <input
                  id="eval-shares-input"
                  data-testid="eval-shares-input"
                  type="number"
                  min={0}
                  step="1"
                  value={evalSharesInput}
                  onChange={(e) => {
                    setEvalSharesInput(e.target.value);
                    if (e.target.value) setEvalAmountInput('');
                  }}
                  placeholder="Integer shares"
                  className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-sm font-mono tabular-nums text-slate-900 dark:text-white placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
              </div>

              <div>
                <label
                  htmlFor="eval-funding-select"
                  className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1"
                >
                  Funding Source
                </label>
                <select
                  id="eval-funding-select"
                  data-testid="eval-funding-select"
                  value={evalFunding}
                  onChange={(e) =>
                    setEvalFunding(e.target.value as 'fresh_cash' | 'pro_rata_trim')
                  }
                  className="w-full px-3 py-2 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 text-xs font-medium text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  <option value="fresh_cash">Fresh Cash Inflow</option>
                  <option value="pro_rata_trim">Pro-Rata Trim Existing</option>
                </select>
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <p className="text-xs text-slate-500 dark:text-slate-400">
                {evalSide === 'BUY'
                  ? 'Tip: Leave both Amount and Shares blank on BUY to answer "How much should I buy?" using the 4-Cap Sizing Engine.'
                  : 'SELL evaluations simulate exact Indian FIFO tax lots and check for the 30-day STCG-to-LTCG cliff.'}
              </p>
              <button
                type="submit"
                disabled={evalLoading}
                data-testid="evaluate-trade-btn"
                className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 disabled:opacity-60 text-white text-sm font-semibold shadow-sm transition-colors"
              >
                {evalLoading ? (
                  <RefreshCw className="w-4 h-4 animate-spin" />
                ) : (
                  <Scale className="w-4 h-4" />
                )}
                <span>
                  {evalSide === 'BUY' && !evalAmountInput.trim() && !evalSharesInput.trim()
                    ? 'Calculate Optimal Size'
                    : 'Evaluate Trade'}
                </span>
              </button>
            </div>
          </form>

          {evalError && (
            <div
              role="alert"
              className="rounded-xl border border-rose-200 dark:border-rose-800/70 bg-rose-50 dark:bg-rose-950/40 p-4 text-sm text-rose-900 dark:text-rose-200 flex items-center gap-2"
            >
              <ShieldAlert className="w-5 h-5 shrink-0" />
              <span>{evalError}</span>
            </div>
          )}

          {evalResult && evalResult.status === 'price_unavailable' && (
            <div
              data-testid="eval-price-unavailable"
              className="rounded-xl border border-amber-200 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/40 p-5 text-sm text-amber-900 dark:text-amber-200 space-y-1"
            >
              <div className="font-semibold">Price Unavailable for {evalResult.ticker}</div>
              <p className="text-xs">
                {evalResult.message ||
                  'Latest market price could not be verified from the local data lake.'}
              </p>
            </div>
          )}

          {evalResult && evalResult.status === 'ok' && (
            <div data-testid="eval-result-panel" className="space-y-5">
              {/* Oversell warning */}
              {evalResult.oversell_warning && (
                <div className="rounded-xl border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/40 p-3.5 text-xs text-rose-900 dark:text-rose-200 flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  <span>
                    Requested sell quantity exceeds current held quantity (
                    {evalResult.held_quantity ?? 0} shares).
                  </span>
                </div>
              )}

              {/* LTCG Cliff Warning Banner (SELL) */}
              {evalResult.timing_check?.ltcg_cliff_warning && (
                <div
                  data-testid="ltcg-cliff-warning"
                  className="rounded-xl border border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-950/40 p-4 text-amber-950 dark:text-amber-200 space-y-1"
                >
                  <div className="flex items-center gap-2 font-bold text-sm">
                    <Clock className="w-4 h-4 text-amber-700 dark:text-amber-300 shrink-0" />
                    <span>
                      LTCG Tax Cliff Alert — Wait{' '}
                      {evalResult.timing_check.ltcg_cliff_warning.days_to_ltcg} days to save{' '}
                      {formatCurrency(
                        evalResult.timing_check.ltcg_cliff_warning.tax_saved_by_waiting_inr,
                        'INR'
                      )}
                    </span>
                  </div>
                  <p className="text-xs">{evalResult.timing_check.ltcg_cliff_warning.message}</p>
                </div>
              )}

              {/* Top Summary Row: Traffic-Light Fit Badge + Recommended Size + Costs */}
              <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                {/* Traffic-Light Fit Score */}
                <div
                  data-testid="portfolio-fit-badge"
                  className={cn('rounded-xl border p-4 space-y-1.5', fitBadgeClass(evalResult.fit_score?.verdict))}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold uppercase tracking-wide">
                      Portfolio Fit Score
                    </span>
                    <ShieldCheck className="w-4 h-4" />
                  </div>
                  <div className="text-2xl font-bold tabular-nums">
                    {evalResult.fit_score ? `${evalResult.fit_score.score.toFixed(0)} / 100` : 'N/A'}
                  </div>
                  <div className="text-xs font-semibold">
                    {evalResult.fit_score?.verdict ?? 'Unscored'}
                  </div>
                </div>

                {/* Proposed / Optimal Trade Size */}
                <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-1.5 tabular-nums">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                      {evalResult.sizing_mode === 'auto_optimal_4cap'
                        ? 'Optimal 4-Cap Buy Size'
                        : `Proposed ${evalResult.side}`}
                    </span>
                    <span className="text-[11px] font-mono text-slate-500 dark:text-slate-400">
                      LTP {formatCurrency(evalResult.current_price_inr, 'INR')}
                    </span>
                  </div>
                  <div className="text-xl font-bold text-slate-900 dark:text-white">
                    {fmtShares(evalResult.proposed_shares)}{' '}
                    <span className="text-sm font-semibold text-slate-600 dark:text-slate-400">
                      ({formatCurrency(evalResult.proposed_amount_inr, 'INR')})
                    </span>
                  </div>
                  <div className="text-xs text-slate-600 dark:text-slate-400">
                    {evalResult.sizing_caps?.binding_constraint
                      ? `Binding cap: ${
                          CAP_LABELS[evalResult.sizing_caps.binding_constraint] ??
                          evalResult.sizing_caps.binding_constraint
                        }`
                      : `Post-trade weight: ${fmtPct(evalResult.marginal_impact?.post_trade_weight_pct)}`}
                  </div>
                </div>

                {/* Timing, Statutory Charges & Tax */}
                <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-1.5 tabular-nums">
                  <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                    Timing &amp; Friction
                  </div>
                  <div className="text-xs font-semibold text-slate-900 dark:text-white">
                    {evalResult.timing_check?.timing_signal ?? 'Execute now'}
                  </div>
                  <div className="text-xs text-slate-600 dark:text-slate-400">
                    Statutory Charges:{' '}
                    <strong className="text-slate-900 dark:text-white">
                      {formatCurrency(evalResult.statutory_costs?.total_inr, 'INR')}
                    </strong>
                    {evalResult.tax_preview && (
                      <>
                        {' · '}Est. Tax:{' '}
                        <strong className="text-rose-700 dark:text-rose-300">
                          {formatCurrency(evalResult.tax_preview.total_estimated_tax_inr, 'INR')}
                        </strong>
                      </>
                    )}
                  </div>
                </div>
              </div>

              {/* Pro Mode Deep Quantitative Breakdown */}
              {isProMode && (
                <div data-testid="pro-trade-eval-details" className="space-y-5">
                  {/* 4-Cap Sizing Breakdown */}
                  {evalResult.sizing_caps && (
                    <div
                      data-testid="four-cap-sizing-breakdown"
                      className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <h3 className="text-sm font-semibold text-slate-900 dark:text-white">
                          4-Cap Position Sizing Breakdown
                        </h3>
                        <span className="text-xs font-semibold px-2.5 py-0.5 rounded-full bg-indigo-100 text-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-300">
                          Binding:{' '}
                          {CAP_LABELS[evalResult.sizing_caps.binding_constraint] ??
                            evalResult.sizing_caps.binding_constraint}
                        </span>
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                        {Object.entries(evalResult.sizing_caps.caps).map(([key, cap]) => {
                          const isBinding = evalResult.sizing_caps?.binding_constraint === key;
                          return (
                            <div
                              key={key}
                              className={cn(
                                'rounded-lg border p-3 space-y-1 tabular-nums',
                                isBinding
                                  ? 'border-indigo-400 dark:border-indigo-600 bg-indigo-50/60 dark:bg-indigo-950/30'
                                  : 'border-slate-200 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-950/40'
                              )}
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                                  {CAP_LABELS[key] ?? key}
                                </span>
                                {isBinding && (
                                  <CheckCircle2 className="w-3.5 h-3.5 text-indigo-600 dark:text-indigo-400 shrink-0" />
                                )}
                              </div>
                              <div className="text-sm font-bold text-slate-900 dark:text-white">
                                {cap.amount_inr !== null && cap.amount_inr !== undefined
                                  ? formatCurrency(cap.amount_inr, 'INR')
                                  : 'N/A'}
                              </div>
                              <div className="text-[11px] text-slate-600 dark:text-slate-400">
                                Weight Cap: {fmtPct(cap.weight_pct)}
                              </div>
                              <div className="text-[10px] font-mono text-slate-500 dark:text-slate-400">
                                {cap.unavailable_reason ? cap.unavailable_reason : cap.formula}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Marginal Portfolio Impact Table */}
                  {evalResult.marginal_impact && (
                    <div
                      data-testid="marginal-impact-table"
                      className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-3"
                    >
                      <h3 className="text-sm font-semibold text-slate-900 dark:text-white">
                        Marginal Portfolio Impact
                      </h3>
                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs tabular-nums">
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">Δ Volatility</div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtSignedPct(evalResult.marginal_impact.marginal_vol_delta_pct, 2)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">Δ VaR (95%)</div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtSignedPct(evalResult.marginal_impact.marginal_var_95_delta_pct, 2)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">Δ CVaR (95%)</div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtSignedPct(evalResult.marginal_impact.marginal_cvar_95_delta_pct, 2)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">Δ Sharpe</div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtSignedNum(evalResult.marginal_impact.marginal_sharpe_delta, 3)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">Δ HHI</div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtSignedNum(evalResult.marginal_impact.marginal_hhi_delta, 4)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">
                            Avg Corr to Book
                          </div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtNum(evalResult.marginal_impact.avg_correlation_to_portfolio, 3)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">
                            Post-Trade Weight
                          </div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtPct(evalResult.marginal_impact.post_trade_weight_pct)}
                          </div>
                        </div>
                        <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800">
                          <div className="text-[10px] uppercase text-slate-500">
                            Post-Trade Sector
                          </div>
                          <div className="font-bold text-slate-900 dark:text-white mt-0.5">
                            {fmtPct(evalResult.marginal_impact.post_trade_sector_weight_pct)}
                            {evalResult.marginal_impact.sector_cap_breached && (
                              <span className="ml-1 text-[10px] text-rose-600 dark:text-rose-400">
                                (Cap Breach)
                              </span>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  )}

                  {/* FIFO Lot Tax Preview (for SELLs) */}
                  {evalResult.tax_preview && (
                    <div
                      data-testid="fifo-lot-tax-preview"
                      className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 shadow-sm space-y-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <h3 className="text-sm font-semibold text-slate-900 dark:text-white">
                          FIFO Lot Tax Preview (Indian Sec 111A / 112A)
                        </h3>
                        <div className="flex items-center gap-3 text-xs tabular-nums">
                          <span>
                            STCG Tax:{' '}
                            <strong>
                              {formatCurrency(evalResult.tax_preview.estimated_stcg_tax_inr, 'INR')}
                            </strong>
                          </span>
                          <span>
                            LTCG Tax:{' '}
                            <strong>
                              {formatCurrency(evalResult.tax_preview.estimated_ltcg_tax_inr, 'INR')}
                            </strong>
                          </span>
                        </div>
                      </div>

                      {evalResult.tax_preview.lots_consumed.length > 0 && (
                        <div className="overflow-x-auto">
                          <table className="w-full text-xs tabular-nums">
                            <thead>
                              <tr className="border-b border-slate-200 dark:border-slate-800 text-left text-[11px] uppercase text-slate-500">
                                <th className="py-1.5 pr-3">Acquired</th>
                                <th className="py-1.5 px-2 text-right">Qty</th>
                                <th className="py-1.5 px-2 text-right">Unit Cost</th>
                                <th className="py-1.5 px-2">Term</th>
                                <th className="py-1.5 px-2 text-right">Days to LTCG</th>
                                <th className="py-1.5 px-2 text-right">Gain (₹)</th>
                                <th className="py-1.5 pl-2 text-right">Est. Tax (₹)</th>
                              </tr>
                            </thead>
                            <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                              {evalResult.tax_preview.lots_consumed.map((lot, idx) => (
                                <tr key={`${lot.lot_id ?? 'fallback'}-${idx}`}>
                                  <td className="py-1.5 pr-3 font-mono">{lot.acquired_date}</td>
                                  <td className="py-1.5 px-2 text-right">
                                    {lot.quantity_disposed}
                                  </td>
                                  <td className="py-1.5 px-2 text-right">
                                    {formatCurrency(lot.unit_cost_inr, 'INR')}
                                  </td>
                                  <td className="py-1.5 px-2 font-semibold">{lot.term_class}</td>
                                  <td className="py-1.5 px-2 text-right">{lot.days_to_ltcg}d</td>
                                  <td className="py-1.5 px-2 text-right">
                                    {formatCurrency(lot.estimated_gain_inr, 'INR')}
                                  </td>
                                  <td className="py-1.5 pl-2 text-right font-semibold">
                                    {formatCurrency(lot.estimated_tax_inr, 'INR')}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>
                  )}

                  {/* Technical, Regime & Honest F&O Ban Disclosure Strip */}
                  <div
                    data-testid="technical-regime-strip"
                    className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-sm space-y-2.5 text-xs tabular-nums"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-slate-900 dark:text-white">
                        Technical, Liquidity &amp; Regime Timing Strip
                      </span>
                      <span
                        data-testid="fo-ban-disclosure"
                        className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 font-mono text-[11px]"
                        title={evalResult.fo_ban_reason}
                      >
                        F&amp;O Ban: {evalResult.fo_ban_status}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-slate-600 dark:text-slate-300">
                      <span>
                        RSI-14: <strong>{fmtNum(evalResult.timing_check?.rsi_14, 1)}</strong>
                      </span>
                      <span>
                        vs 50-SMA:{' '}
                        <strong>{fmtSignedPct(evalResult.timing_check?.close_vs_50sma_pct, 1)}</strong>
                      </span>
                      <span>
                        vs 200-SMA:{' '}
                        <strong>
                          {fmtSignedPct(evalResult.timing_check?.close_vs_200sma_pct, 1)}
                        </strong>
                      </span>
                      <span>
                        ATR-14: <strong>{fmtPct(evalResult.timing_check?.atr_14_pct, 2)}</strong>
                      </span>
                      <span>
                        Regime:{' '}
                        <strong>{formatRegimeLabel(evalResult.timing_check?.regime_state)}</strong>
                      </span>
                    </div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400">
                      F&amp;O Ban Status ({evalResult.fo_ban_status}): {evalResult.fo_ban_reason}
                    </p>
                  </div>
                </div>
              )}
            </div>
          )}
        </section>
      )}

      {/* Always-Visible Regulatory Model Disclosure */}
      <footer
        data-testid="model-disclosure-banner"
        className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900/70 px-4 py-3 text-xs text-slate-600 dark:text-slate-400 flex items-start gap-2"
      >
        <Info className="w-4 h-4 text-slate-500 shrink-0 mt-0.5" />
        <p>{disclosureText}</p>
      </footer>
    </div>
  );
}

// useSearchParams requires a Suspense boundary (App Router prerender rule)
export default function ActionCenterPage() {
  return (
    <Suspense fallback={<DashboardSkeleton label="Portfolio Action Center" />}>
      <ActionCenterInner />
    </Suspense>
  );
}
