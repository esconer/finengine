'use client';

/**
 * Bloomberg-grade Filings, Alerts & Local Data Lake Sync Terminal (NEWS / ALERTS / LAKE).
 * Features:
 * 1. Corporate Filings & Bulk/Block Deals Wire with ?ticker= URL sync and ticker filtering
 * 2. Local Alert Rules Manager (create, toggle, delete, and Evaluate Now trigger)
 * 3. Local Data Lake Freshness & Sync Panel with 1-click Refresh Local Lake trigger
 */

import Link from 'next/link';
import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import {
  Bell,
  Newspaper,
  Database,
  RefreshCw,
  AlertCircle,
  ExternalLink,
  Plus,
  Trash2,
  Play,
  CheckCircle2,
  XCircle,
  Search,
  Filter,
  ShieldAlert,
  Clock,
  Download,
  FileJson,
} from 'lucide-react';

import {
  filingsApi,
  alertsApi,
  lakeApi,
  type CorporateFiling,
  type FilingsResponse,
  type BulkBlockDeal,
  type BulkBlockDealsResponse,
  type AlertRule,
  type AlertRuleType,
  type AlertRulesListResponse,
  type AlertEvaluationResponse,
  type TriggeredAlert,
  type LakeStatusResponse,
  type LakeRefreshResponse,
} from '@/lib/api';
import { formatCurrency } from '@/lib/utils';
import { exportToCsv } from '@/lib/exportUtils';
import { MetricHelp } from '@/components/ui/MetricHelp';

type TerminalTab = 'wire' | 'alerts' | 'lake';

const PRESET_TICKERS = ['ALL', 'RELIANCE', 'TCS', 'HDFCBANK', 'INFY', 'ICICIBANK'] as const;

const RULE_TYPE_OPTIONS: ReadonlyArray<{
  value: AlertRuleType;
  label: string;
  unit: 'INR' | 'PCT';
  placeholder: string;
}> = [
  { value: 'price_above', label: 'Price Above (₹)', unit: 'INR', placeholder: 'e.g. 3000' },
  { value: 'price_below', label: 'Price Below (₹)', unit: 'INR', placeholder: 'e.g. 2400' },
  { value: 'drawdown_pct', label: 'Drawdown % (≥)', unit: 'PCT', placeholder: 'e.g. 15' },
  { value: 'promoter_pledge_gt', label: 'Promoter Pledge % (>)', unit: 'PCT', placeholder: 'e.g. 10' },
];

const isFiniteNum = (val: number | null | undefined): val is number =>
  val !== null && val !== undefined && Number.isFinite(val);

const formatInr = (val: number | null | undefined): string =>
  isFiniteNum(val) ? formatCurrency(val, 'INR') : 'N/A';

const formatInt = (val: number | null | undefined): string =>
  isFiniteNum(val) ? Math.round(val).toLocaleString('en-IN') : 'N/A';

const formatPct = (val: number | null | undefined): string =>
  isFiniteNum(val) ? `${val.toFixed(2)}%` : 'N/A';

const formatThreshold = (ruleType: string, val: number | null | undefined): string => {
  if (!isFiniteNum(val)) return 'N/A';
  if (ruleType === 'price_above' || ruleType === 'price_below') {
    return formatInr(val);
  }
  return formatPct(val);
};

const formatTimestamp = (raw: string | null | undefined): string => {
  if (!raw || !raw.trim()) return 'Never';
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  return parsed.toLocaleString('en-IN', {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
};

const sanitizeHttpUrl = (raw: string | null | undefined): string | null => {
  if (!raw || typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
};

function normalizeFilings(payload: FilingsResponse | CorporateFiling[] | null | undefined): CorporateFiling[] {
  if (!payload) return [];
  if (Array.isArray(payload)) return payload;
  if (Array.isArray(payload.filings)) return payload.filings;
  if (Array.isArray(payload.items)) return payload.items;
  if (Array.isArray(payload.data)) return payload.data;
  return [];
}

function normalizeDeals(payload: BulkBlockDealsResponse | BulkBlockDeal[] | null | undefined): BulkBlockDeal[] {
  if (!payload) return [];
  if (Array.isArray(payload)) return payload;
  if (Array.isArray(payload.deals)) return payload.deals;
  if (Array.isArray(payload.items)) return payload.items;
  if (Array.isArray(payload.data)) return payload.data;
  return [];
}

function normalizeRules(payload: AlertRulesListResponse | AlertRule[] | null | undefined): AlertRule[] {
  if (!payload) return [];
  if (Array.isArray(payload)) return payload;
  if (Array.isArray(payload.rules)) return payload.rules;
  if (Array.isArray(payload.items)) return payload.items;
  return [];
}

function normalizeTriggered(payload: AlertEvaluationResponse | null | undefined): TriggeredAlert[] {
  if (!payload) return [];
  if (Array.isArray(payload.triggered)) return payload.triggered;
  if (Array.isArray(payload.alerts)) return payload.alerts;
  return [];
}

function getRuleTypeLabel(ruleType: string): string {
  const match = RULE_TYPE_OPTIONS.find((opt) => opt.value === ruleType);
  return match ? match.label : ruleType;
}

function AlertsTerminalInner() {
  const searchParams = useSearchParams();
  const initialTickerParam = (searchParams.get('ticker') || '').trim().toUpperCase();
  const rawTabParam = (searchParams.get('tab') || '').trim().toLowerCase();
  const initialTab: TerminalTab =
    rawTabParam === 'alerts' || rawTabParam === 'lake' || rawTabParam === 'wire'
      ? rawTabParam
      : 'wire';

  const [activeTab, setActiveTab] = useState<TerminalTab>(initialTab);

  // Wire state
  const [tickerInput, setTickerInput] = useState<string>(initialTickerParam);
  const [appliedTicker, setAppliedTicker] = useState<string>(initialTickerParam);
  const [wireLimit, setWireLimit] = useState<number>(50);
  const [filings, setFilings] = useState<CorporateFiling[]>([]);
  const [deals, setDeals] = useState<BulkBlockDeal[]>([]);
  const [loadingFilings, setLoadingFilings] = useState<boolean>(true);
  const [loadingDeals, setLoadingDeals] = useState<boolean>(true);
  const [filingsError, setFilingsError] = useState<string | null>(null);
  const [dealsError, setDealsError] = useState<string | null>(null);

  // Alerts state
  const [rules, setRules] = useState<AlertRule[]>([]);
  const [loadingRules, setLoadingRules] = useState<boolean>(true);
  const [rulesError, setRulesError] = useState<string | null>(null);
  const [ruleActionError, setRuleActionError] = useState<string | null>(null);
  const [submittingRule, setSubmittingRule] = useState<boolean>(false);
  const [busyRuleId, setBusyRuleId] = useState<string | number | null>(null);

  // Create rule form
  const [formTicker, setFormTicker] = useState<string>(initialTickerParam || 'RELIANCE');
  const [formRuleType, setFormRuleType] = useState<AlertRuleType>('price_above');
  const [formThreshold, setFormThreshold] = useState<string>('');
  const [formLabel, setFormLabel] = useState<string>('');

  // Evaluation state
  const [evaluating, setEvaluating] = useState<boolean>(false);
  const [evalResult, setEvalResult] = useState<AlertEvaluationResponse | null>(null);
  const [evalError, setEvalError] = useState<string | null>(null);

  // Lake state
  const [lakeStatus, setLakeStatus] = useState<LakeStatusResponse | null>(null);
  const [loadingLake, setLoadingLake] = useState<boolean>(true);
  const [lakeError, setLakeError] = useState<string | null>(null);
  const [refreshingLake, setRefreshingLake] = useState<boolean>(false);
  const [lakeRefreshMessage, setLakeRefreshMessage] = useState<string | null>(null);
  const [lakeRefreshError, setLakeRefreshError] = useState<string | null>(null);

  const wireSeqRef = useRef(0);

  // Sync URL ?ticker= and ?tab= parameters when navigated from CommandBar
  useEffect(() => {
    const param = (searchParams.get('ticker') || '').trim().toUpperCase();
    const tabParam = (searchParams.get('tab') || '').trim().toLowerCase();
    if (param) {
      setTickerInput(param);
      setAppliedTicker(param);
      setFormTicker(param);
      setActiveTab('wire');
    } else if (tabParam === 'wire' || tabParam === 'alerts' || tabParam === 'lake') {
      setActiveTab(tabParam);
    }
  }, [searchParams]);

  const fetchWire = useCallback(async (ticker: string, limit: number) => {
    const seq = ++wireSeqRef.current;
    setLoadingFilings(true);
    setLoadingDeals(true);
    setFilingsError(null);
    setDealsError(null);

    const effectiveTicker = ticker.trim().toUpperCase() || undefined;
    const [filingsRes, dealsRes] = await Promise.allSettled([
      filingsApi.getFilings(effectiveTicker, limit),
      filingsApi.getBulkBlockDeals(effectiveTicker, limit),
    ]);

    if (seq !== wireSeqRef.current) return;

    if (filingsRes.status === 'fulfilled') {
      setFilings(normalizeFilings(filingsRes.value));
    } else {
      setFilings([]);
      setFilingsError(
        filingsRes.reason instanceof Error
          ? filingsRes.reason.message
          : 'Failed to load corporate filings'
      );
    }
    setLoadingFilings(false);

    if (dealsRes.status === 'fulfilled') {
      setDeals(normalizeDeals(dealsRes.value));
    } else {
      setDeals([]);
      setDealsError(
        dealsRes.reason instanceof Error
          ? dealsRes.reason.message
          : 'Failed to load bulk/block deals'
      );
    }
    setLoadingDeals(false);
  }, []);

  const fetchRules = useCallback(async () => {
    setLoadingRules(true);
    setRulesError(null);
    try {
      const res = await alertsApi.listRules();
      setRules(normalizeRules(res));
    } catch (err) {
      setRules([]);
      setRulesError(err instanceof Error ? err.message : 'Failed to load alert rules');
    } finally {
      setLoadingRules(false);
    }
  }, []);

  const fetchLakeStatus = useCallback(async () => {
    setLoadingLake(true);
    setLakeError(null);
    try {
      const status = await lakeApi.getStatus();
      setLakeStatus(status);
    } catch (err) {
      setLakeStatus(null);
      setLakeError(err instanceof Error ? err.message : 'Failed to load local lake status');
    } finally {
      setLoadingLake(false);
    }
  }, []);

  useEffect(() => {
    void fetchWire(appliedTicker, wireLimit);
  }, [appliedTicker, wireLimit, fetchWire]);

  useEffect(() => {
    void fetchRules();
    void fetchLakeStatus();
  }, [fetchRules, fetchLakeStatus]);

  const handleExportCsv = () => {
    if (activeTab === 'alerts' && rules.length > 0) {
      const rows = rules.map((r) => ({
        id: r.id,
        ticker: r.ticker,
        rule_type: r.rule_type,
        threshold: isFiniteNum(r.threshold) ? r.threshold : null,
        label: r.label ?? '',
        enabled: r.enabled ? 'ENABLED' : 'PAUSED',
      }));
      exportToCsv('alert_rules', rows, [
        { key: 'id', label: 'ID' },
        { key: 'ticker', label: 'Ticker' },
        { key: 'rule_type', label: 'Rule Type' },
        { key: 'threshold', label: 'Threshold' },
        { key: 'label', label: 'Label' },
        { key: 'enabled', label: 'Status' },
      ]);
      return;
    }

    if (filings.length > 0) {
      const rows = filings.map((f) => ({
        date: f.date ?? f.filing_date ?? f.published_at ?? 'N/A',
        ticker: (f.ticker ?? f.symbol ?? 'N/A').toUpperCase(),
        category: f.category ?? f.exchange ?? f.source ?? '',
        headline: f.headline ?? f.subject ?? f.title ?? '',
        url: f.source_url ?? f.url ?? f.attachment_url ?? '',
      }));
      exportToCsv(`corporate_filings_${appliedTicker || 'all'}`, rows, [
        { key: 'date', label: 'Date' },
        { key: 'ticker', label: 'Ticker' },
        { key: 'category', label: 'Category' },
        { key: 'headline', label: 'Headline' },
        { key: 'url', label: 'Source URL' },
      ]);
      return;
    }

    if (deals.length > 0) {
      const rows = deals.map((d) => ({
        date: d.date ?? d.deal_date ?? d.trade_date ?? 'N/A',
        symbol: (d.symbol ?? d.ticker ?? 'N/A').toUpperCase(),
        client: d.client ?? d.client_name ?? 'N/A',
        side: (d.buy_sell ?? d.side ?? d.transaction_type ?? 'N/A').toUpperCase(),
        qty: isFiniteNum(d.qty) ? d.qty : isFiniteNum(d.quantity) ? d.quantity : null,
        price: isFiniteNum(d.price) ? d.price : isFiniteNum(d.trade_price) ? d.trade_price : null,
      }));
      exportToCsv(`bulk_block_deals_${appliedTicker || 'all'}`, rows, [
        { key: 'date', label: 'Date' },
        { key: 'symbol', label: 'Symbol' },
        { key: 'client', label: 'Client' },
        { key: 'side', label: 'Buy/Sell' },
        { key: 'qty', label: 'Qty' },
        { key: 'price', label: 'Price' },
      ]);
    }
  };

  const handleExportJson = () => {
    if (filings.length === 0 && deals.length === 0 && rules.length === 0) return;
    const payload = {
      exported_at: new Date().toISOString(),
      ticker_filter: appliedTicker || 'ALL',
      filings,
      deals,
      alert_rules: rules,
      evaluation: evalResult,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: 'application/json;charset=utf-8;',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `filings_alerts_${(appliedTicker || 'all').toLowerCase()}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const handleRefreshAll = () => {
    void fetchWire(appliedTicker, wireLimit);
    void fetchRules();
    void fetchLakeStatus();
  };

  const handleApplyTicker = (e: React.FormEvent) => {
    e.preventDefault();
    setAppliedTicker(tickerInput.trim().toUpperCase());
  };

  const handleSelectPresetTicker = (preset: string) => {
    const next = preset === 'ALL' ? '' : preset;
    setTickerInput(next);
    setAppliedTicker(next);
  };

  const handleCreateRule = async (e: React.FormEvent) => {
    e.preventDefault();
    setRuleActionError(null);

    const ticker = formTicker.trim().toUpperCase();
    const threshold = Number(formThreshold);
    if (!ticker) {
      setRuleActionError('Ticker is required.');
      return;
    }
    if (!formThreshold.trim() || !Number.isFinite(threshold)) {
      setRuleActionError('Threshold must be a valid finite number.');
      return;
    }

    setSubmittingRule(true);
    try {
      const created = await alertsApi.createRule({
        ticker,
        rule_type: formRuleType,
        threshold,
        label: formLabel.trim() || undefined,
      });
      setRules((prev) => [created, ...prev.filter((r) => r.id !== created.id)]);
      setFormThreshold('');
      setFormLabel('');
    } catch (err) {
      setRuleActionError(err instanceof Error ? err.message : 'Failed to create alert rule');
    } finally {
      setSubmittingRule(false);
    }
  };

  const handleToggleRule = async (rule: AlertRule) => {
    setRuleActionError(null);
    setBusyRuleId(rule.id);
    try {
      const updated = await alertsApi.toggleRule(rule.id, !rule.enabled);
      setRules((prev) =>
        prev.map((item) =>
          item.id === rule.id
            ? { ...item, ...updated, enabled: typeof updated?.enabled === 'boolean' ? updated.enabled : !rule.enabled }
            : item
        )
      );
    } catch (err) {
      setRuleActionError(err instanceof Error ? err.message : 'Failed to update alert rule');
    } finally {
      setBusyRuleId(null);
    }
  };

  const handleDeleteRule = async (rule: AlertRule) => {
    setRuleActionError(null);
    setBusyRuleId(rule.id);
    try {
      await alertsApi.deleteRule(rule.id);
      setRules((prev) => prev.filter((item) => item.id !== rule.id));
    } catch (err) {
      setRuleActionError(err instanceof Error ? err.message : 'Failed to delete alert rule');
    } finally {
      setBusyRuleId(null);
    }
  };

  const handleEvaluateRules = async () => {
    setEvaluating(true);
    setEvalError(null);
    try {
      const res = await alertsApi.evaluateRules();
      setEvalResult(res);
    } catch (err) {
      setEvalResult(null);
      setEvalError(err instanceof Error ? err.message : 'Failed to evaluate alert rules');
    } finally {
      setEvaluating(false);
    }
  };

  const handleTriggerLakeRefresh = async () => {
    setRefreshingLake(true);
    setLakeRefreshError(null);
    setLakeRefreshMessage(null);
    try {
      const res: LakeRefreshResponse = await lakeApi.triggerRefresh();
      setLakeRefreshMessage(
        res.message ||
          (res.status ? `Lake refresh status: ${res.status}` : 'Local data lake refresh triggered.')
      );
      await fetchLakeStatus();
    } catch (err) {
      setLakeRefreshError(
        err instanceof Error ? err.message : 'Failed to trigger local data lake refresh'
      );
    } finally {
      setRefreshingLake(false);
    }
  };

  const enabledRulesCount = useMemo(
    () => rules.filter((r) => r.enabled).length,
    [rules]
  );

  const triggeredAlerts = useMemo(
    () => normalizeTriggered(evalResult),
    [evalResult]
  );

  const selectedRuleMeta = useMemo(
    () => RULE_TYPE_OPTIONS.find((opt) => opt.value === formRuleType) ?? RULE_TYPE_OPTIONS[0],
    [formRuleType]
  );

  return (
    <div className="space-y-6 text-slate-900 dark:text-slate-100">
      {/* Terminal Header */}
      <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4 border-b border-slate-200 dark:border-slate-800 pb-4">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="px-2 py-0.5 text-[11px] font-mono font-bold tracking-wider rounded bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/40">
              NEWS
            </span>
            <span className="px-2 py-0.5 text-[11px] font-mono font-bold tracking-wider rounded bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/40">
              ALERTS
            </span>
            <span className="px-2 py-0.5 text-[11px] font-mono font-bold tracking-wider rounded bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/40">
              LAKE
            </span>
            <h1 className="text-xl sm:text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              Filings, Alerts &amp; Local Lake Sync
            </h1>
          </div>
          <p className="text-xs sm:text-sm text-slate-600 dark:text-slate-400">
            Corporate filings wire, bulk/block deals tape, local threshold alert rules, and DuckDB/Parquet lake freshness.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 self-start lg:self-auto">
          <button
            type="button"
            onClick={handleExportCsv}
            disabled={filings.length === 0 && deals.length === 0 && rules.length === 0}
            className="inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-white dark:bg-slate-900 hover:bg-slate-200 dark:hover:bg-slate-800 border border-slate-300 dark:border-slate-700 text-xs font-mono font-semibold text-slate-800 dark:text-slate-200 disabled:opacity-40 transition-colors"
            title="Export active filings, deals, or alert rules to CSV"
          >
            <Download className="w-3.5 h-3.5" />
            <span>CSV</span>
          </button>
          <button
            type="button"
            onClick={handleExportJson}
            disabled={filings.length === 0 && deals.length === 0 && rules.length === 0}
            className="inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-white dark:bg-slate-900 hover:bg-slate-200 dark:hover:bg-slate-800 border border-slate-300 dark:border-slate-700 text-xs font-mono font-semibold text-slate-800 dark:text-slate-200 disabled:opacity-40 transition-colors"
            title="Export filings, deals, and alert rules to JSON"
          >
            <FileJson className="w-3.5 h-3.5" />
            <span>JSON</span>
          </button>
          <button
            type="button"
            onClick={handleRefreshAll}
            className="inline-flex items-center justify-center gap-2 px-3.5 py-2 rounded-lg bg-white dark:bg-slate-900 hover:bg-slate-200 dark:hover:bg-slate-800 border border-slate-300 dark:border-slate-700 text-xs font-mono font-semibold text-amber-700 dark:text-amber-300 transition-colors"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            <span>Refresh Terminal</span>
          </button>
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="rounded-xl bg-white dark:bg-slate-900/80 border border-slate-200 dark:border-slate-800 p-3.5">
          <div className="flex items-center justify-between text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">
            <span>Corporate Filings</span>
            <Newspaper className="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
          </div>
          <div className="mt-1.5 text-xl font-mono font-bold text-slate-900 dark:text-white tabular-nums">
            {loadingFilings ? '…' : formatInt(filings.length)}
          </div>
          <div className="mt-0.5 text-[11px] font-mono text-slate-500 truncate">
            Filter: {appliedTicker || 'ALL TICKERS'}
          </div>
        </div>

        <div className="rounded-xl bg-white dark:bg-slate-900/80 border border-slate-200 dark:border-slate-800 p-3.5">
          <div className="flex items-center justify-between text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">
            <span>Bulk / Block Deals</span>
            <Filter className="w-3.5 h-3.5 text-cyan-600 dark:text-cyan-400" />
          </div>
          <div className="mt-1.5 text-xl font-mono font-bold text-slate-900 dark:text-white tabular-nums">
            {loadingDeals ? '…' : formatInt(deals.length)}
          </div>
          <div className="mt-0.5 text-[11px] font-mono text-slate-500 truncate">
            Limit: {wireLimit} rows
          </div>
        </div>

        <div className="rounded-xl bg-white dark:bg-slate-900/80 border border-slate-200 dark:border-slate-800 p-3.5">
          <div className="flex items-center justify-between text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">
            <span>Active Alert Rules</span>
            <Bell className="w-3.5 h-3.5 text-rose-600 dark:text-rose-400" />
          </div>
          <div className="mt-1.5 text-xl font-mono font-bold text-slate-900 dark:text-white tabular-nums">
            {loadingRules ? '…' : `${enabledRulesCount} / ${rules.length}`}
          </div>
          <div className="mt-0.5 text-[11px] font-mono text-slate-500 truncate">
            Triggered: {evalResult ? formatInt(triggeredAlerts.length) : 'Not evaluated'}
          </div>
        </div>

        <div className="rounded-xl bg-white dark:bg-slate-900/80 border border-slate-200 dark:border-slate-800 p-3.5">
          <div className="flex items-center justify-between text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">
            <span>Local Data Lake</span>
            <Database className="w-3.5 h-3.5 text-emerald-600 dark:text-emerald-400" />
          </div>
          <div className="mt-1.5 flex items-center gap-2">
            {loadingLake ? (
              <span className="text-xl font-mono font-bold text-slate-600 dark:text-slate-400">…</span>
            ) : lakeStatus?.lake_ready ? (
              <span className="inline-flex items-center gap-1.5 text-sm font-mono font-bold text-emerald-600 dark:text-emerald-400">
                <CheckCircle2 className="w-4 h-4" />
                READY
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 text-sm font-mono font-bold text-amber-600 dark:text-amber-400">
                <XCircle className="w-4 h-4" />
                {lakeError ? 'UNAVAILABLE' : 'NOT READY'}
              </span>
            )}
          </div>
          <div className="mt-0.5 text-[11px] font-mono text-slate-500 truncate">
            Status: {lakeStatus?.last_status || 'N/A'}
          </div>
        </div>
      </div>

      {/* Section Tabs */}
      <div
        className="flex flex-wrap items-center gap-2 border-b border-slate-200 dark:border-slate-800 pb-3"
        role="tablist"
        aria-label="Filings, Alerts and Lake Sync sections"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'wire'}
          onClick={() => setActiveTab('wire')}
          className={`inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-mono font-semibold border transition-colors ${
            activeTab === 'wire'
              ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/50'
              : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-400 border-slate-200 dark:border-slate-800 hover:text-slate-800 dark:hover:text-slate-200 hover:border-slate-300 dark:hover:border-slate-700'
          }`}
        >
          <Newspaper className="w-3.5 h-3.5" />
          <span>Filings &amp; Deals Wire</span>
          <span className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-950/70 text-[10px]">
            {filings.length + deals.length}
          </span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'alerts'}
          onClick={() => setActiveTab('alerts')}
          className={`inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-mono font-semibold border transition-colors ${
            activeTab === 'alerts'
              ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/50'
              : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-400 border-slate-200 dark:border-slate-800 hover:text-slate-800 dark:hover:text-slate-200 hover:border-slate-300 dark:hover:border-slate-700'
          }`}
        >
          <Bell className="w-3.5 h-3.5" />
          <span>Local Alert Rules</span>
          <span className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-950/70 text-[10px]">
            {rules.length}
          </span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'lake'}
          onClick={() => setActiveTab('lake')}
          className={`inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-mono font-semibold border transition-colors ${
            activeTab === 'lake'
              ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/50'
              : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-400 border-slate-200 dark:border-slate-800 hover:text-slate-800 dark:hover:text-slate-200 hover:border-slate-300 dark:hover:border-slate-700'
          }`}
        >
          <Database className="w-3.5 h-3.5" />
          <span>Local Data Lake Sync</span>
        </button>
      </div>

      {/* TAB 1: Corporate Filings & Bulk/Block Deals Wire */}
      {activeTab === 'wire' && (
        <div className="space-y-6">
          {/* Ticker Filter Controls */}
          <div className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 p-4 space-y-3">
            <form
              onSubmit={handleApplyTicker}
              className="flex flex-col sm:flex-row sm:items-center gap-3"
            >
              <div className="relative flex-1 max-w-sm">
                <Search className="w-4 h-4 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  type="text"
                  value={tickerInput}
                  onChange={(e) => setTickerInput(e.target.value.toUpperCase())}
                  placeholder="Filter by ticker (e.g. RELIANCE, TCS)..."
                  className="w-full pl-9 pr-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-900 dark:text-amber-100 placeholder:text-slate-500 focus:outline-none focus:border-amber-500 uppercase"
                  aria-label="Filter filings and deals by ticker"
                />
              </div>

              <div className="flex items-center gap-2">
                <label className="text-[11px] font-mono text-slate-600 dark:text-slate-400" htmlFor="wire-limit">
                  Limit
                </label>
                <select
                  id="wire-limit"
                  value={wireLimit}
                  onChange={(e) => setWireLimit(Number(e.target.value))}
                  className="px-2.5 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-800 dark:text-slate-200 focus:outline-none focus:border-amber-500"
                >
                  <option value={25}>25</option>
                  <option value={50}>50</option>
                  <option value={100}>100</option>
                </select>

                <button
                  type="submit"
                  aria-label="Apply Filter — Filter <GO>"
                  className="px-3.5 py-2 rounded-lg bg-amber-500 hover:bg-amber-400 text-slate-950 text-xs font-semibold transition-colors"
                >
                  Apply Filter
                </button>

                {appliedTicker && (
                  <button
                    type="button"
                    onClick={() => handleSelectPresetTicker('ALL')}
                    className="px-3 py-2 rounded-lg bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-700 dark:text-slate-300 text-xs font-mono transition-colors"
                  >
                    Clear
                  </button>
                )}
              </div>
            </form>

            <div className="flex flex-wrap items-center gap-1.5">
              {PRESET_TICKERS.map((preset) => {
                const isSelected =
                  (preset === 'ALL' && !appliedTicker) || appliedTicker === preset;
                return (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => handleSelectPresetTicker(preset)}
                    className={`px-2.5 py-1 rounded text-[11px] font-mono font-semibold border transition-colors ${
                      isSelected
                        ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300 border-amber-500/50'
                        : 'bg-slate-50 dark:bg-slate-950 text-slate-600 dark:text-slate-400 border-slate-200 dark:border-slate-800 hover:text-slate-800 dark:hover:text-slate-200'
                    }`}
                  >
                    {preset}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Corporate Filings Wire */}
          <section className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 overflow-hidden">
            <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Newspaper className="w-4 h-4 text-amber-600 dark:text-amber-400" />
                <h2 className="text-sm font-mono font-bold text-slate-900 dark:text-white uppercase tracking-wide">
                  Corporate Filings Wire
                </h2>
              </div>
              <span className="text-[11px] font-mono text-slate-600 dark:text-slate-400">
                {loadingFilings ? 'Loading…' : `${filings.length} filings`}
              </span>
            </div>

            {filingsError ? (
              <div className="p-4 flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-rose-700 dark:text-rose-300 bg-rose-50 dark:bg-rose-950/30">
                <div className="flex items-center gap-2">
                  <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
                  <span>{filingsError}</span>
                </div>
                <button
                  type="button"
                  onClick={() => void fetchWire(appliedTicker, wireLimit)}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-rose-600 hover:bg-rose-700 text-white font-sans font-semibold transition-colors"
                >
                  <RefreshCw className="w-3 h-3" />
                  Retry
                </button>
              </div>
            ) : loadingFilings ? (
              <div className="p-6 text-center text-xs font-mono text-slate-600 dark:text-slate-400">
                Loading corporate filings…
              </div>
            ) : filings.length === 0 ? (
              <div className="p-6 text-center text-xs font-mono text-slate-500">
                No corporate filings found{appliedTicker ? ` for ${appliedTicker}` : ''}.
              </div>
            ) : (
              <div className="divide-y divide-slate-200 dark:divide-slate-800/80 max-h-[420px] overflow-y-auto">
                {filings.map((item, idx) => {
                  const raw = item as Record<string, any>;
                  const rawTs = item.date ?? item.filing_date ?? item.published_at ?? raw.FilingTimestamp ?? null;
                  const filingDate = typeof rawTs === 'string' && rawTs.length >= 10 ? rawTs.slice(0, 10) : (rawTs ?? 'N/A');
                  const ticker = String(item.ticker ?? item.symbol ?? raw.CompanyName ?? raw.ScripCode ?? 'N/A').toUpperCase();
                  const headline = item.headline ?? raw.Headline ?? item.subject ?? item.title ?? 'Untitled filing';
                  const category = item.category ?? raw.Category ?? raw.DocumentType ?? item.exchange ?? item.source ?? null;
                  const safeLink = sanitizeHttpUrl(
                    item.source_url ?? item.url ?? item.attachment_url ?? raw.PDFUrl
                  );

                  return (
                    <div
                      key={item.id ?? raw.NewsId ?? `${ticker}-${filingDate}-${idx}`}
                      className="px-4 py-3 hover:bg-slate-50 dark:hover:bg-slate-800/40 transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-2"
                    >
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-[11px] font-mono text-slate-600 dark:text-slate-400 tabular-nums">
                            {filingDate}
                          </span>
                          <Link
                            href={`/dashboard/equity-research?ticker=${encodeURIComponent(ticker)}`}
                            className="px-1.5 py-0.5 text-[11px] font-mono font-bold rounded bg-blue-500/15 text-blue-700 dark:text-blue-300 border border-blue-500/30 hover:bg-blue-500/25 transition-colors"
                          >
                            {ticker}
                          </Link>
                          {category && (
                            <span className="px-1.5 py-0.5 text-[10px] font-mono uppercase rounded bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border border-slate-300 dark:border-slate-700">
                              {category}
                            </span>
                          )}
                        </div>
                        <p className="text-xs sm:text-sm text-slate-900 dark:text-slate-100 break-words">{headline}</p>
                      </div>

                      {safeLink && (
                        <a
                          href={safeLink}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 shrink-0 px-2.5 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 hover:border-amber-500/60 text-[11px] font-mono text-amber-700 dark:text-amber-300 transition-colors self-start sm:self-center"
                        >
                          <span>Source</span>
                          <ExternalLink className="w-3 h-3" />
                        </a>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* Bulk / Block Deals Table */}
          <section className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 overflow-hidden">
            <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Filter className="w-4 h-4 text-cyan-600 dark:text-cyan-400" />
                <h2 className="text-sm font-mono font-bold text-slate-900 dark:text-white uppercase tracking-wide">
                  Bulk &amp; Block Deals Tape
                </h2>
                <MetricHelp metricKey="delivery_spike" />
              </div>
              <span className="text-[11px] font-mono text-slate-600 dark:text-slate-400">
                {loadingDeals ? 'Loading…' : `${deals.length} deals`}
              </span>
            </div>

            {dealsError ? (
              <div className="p-4 flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-rose-700 dark:text-rose-300 bg-rose-50 dark:bg-rose-950/30">
                <div className="flex items-center gap-2">
                  <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
                  <span>{dealsError}</span>
                </div>
                <button
                  type="button"
                  onClick={() => void fetchWire(appliedTicker, wireLimit)}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-rose-600 hover:bg-rose-700 text-white font-sans font-semibold transition-colors"
                >
                  <RefreshCw className="w-3 h-3" />
                  Retry
                </button>
              </div>
            ) : loadingDeals ? (
              <div className="p-6 text-center text-xs font-mono text-slate-600 dark:text-slate-400">
                Loading bulk/block deals…
              </div>
            ) : deals.length === 0 ? (
              <div className="p-6 text-center text-xs font-mono text-slate-500">
                No bulk or block deals found{appliedTicker ? ` for ${appliedTicker}` : ''}.
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left border-collapse tabular-nums">
                  <thead>
                    <tr className="bg-slate-50 dark:bg-slate-950/80 border-b border-slate-200 dark:border-slate-800 text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">
                      <th className="px-4 py-2.5">Date</th>
                      <th className="px-4 py-2.5">Symbol</th>
                      <th className="px-4 py-2.5">Client</th>
                      <th className="px-4 py-2.5">Buy / Sell</th>
                      <th className="px-4 py-2.5 text-right">Qty</th>
                      <th className="px-4 py-2.5 text-right">Price</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200 dark:divide-slate-800/70 text-xs font-mono">
                    {deals.map((deal, idx) => {
                      const dealDate = deal.date ?? deal.deal_date ?? deal.trade_date ?? 'N/A';
                      const symbol = (deal.symbol ?? deal.ticker ?? 'N/A').toUpperCase();
                      const client = deal.client ?? deal.client_name ?? 'N/A';
                      const rawSide = (
                        deal.buy_sell ??
                        deal.side ??
                        deal.transaction_type ??
                        'N/A'
                      ).toUpperCase();
                      const isBuy = rawSide.startsWith('B');
                      const isSell = rawSide.startsWith('S');
                      const qty = isFiniteNum(deal.qty)
                        ? deal.qty
                        : isFiniteNum(deal.quantity)
                        ? deal.quantity
                        : null;
                      const price = isFiniteNum(deal.price)
                        ? deal.price
                        : isFiniteNum(deal.trade_price)
                        ? deal.trade_price
                        : null;

                      return (
                        <tr
                          key={deal.id ?? `${symbol}-${dealDate}-${idx}`}
                          className="hover:bg-slate-50 dark:hover:bg-slate-800/40 transition-colors"
                        >
                          <td className="px-4 py-2.5 text-slate-600 dark:text-slate-400 whitespace-nowrap tabular-nums">
                            {dealDate}
                          </td>
                          <td className="px-4 py-2.5 font-bold text-amber-700 dark:text-amber-300 whitespace-nowrap">
                            <Link
                              href={`/dashboard/equity-research?ticker=${encodeURIComponent(symbol)}`}
                              className="hover:underline"
                            >
                              {symbol}
                            </Link>
                          </td>
                          <td className="px-4 py-2.5 text-slate-800 dark:text-slate-200 max-w-xs truncate" title={client}>
                            {client}
                          </td>
                          <td className="px-4 py-2.5 whitespace-nowrap">
                            <span
                              className={`px-2 py-0.5 rounded text-[10px] font-bold border ${
                                isBuy
                                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/40'
                                  : isSell
                                  ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/40'
                                  : 'bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border-slate-300 dark:border-slate-700'
                              }`}
                            >
                              {rawSide}
                            </span>
                          </td>
                          <td className="px-4 py-2.5 text-right text-slate-900 dark:text-slate-100 tabular-nums whitespace-nowrap">
                            {formatInt(qty)}
                          </td>
                          <td className="px-4 py-2.5 text-right text-slate-900 dark:text-slate-100 tabular-nums whitespace-nowrap">
                            {formatInr(price)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      )}

      {/* TAB 2: Local Alert Rules Manager */}
      {activeTab === 'alerts' && (
        <div className="space-y-6">
          {/* Create Alert Rule Form */}
          <section className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 p-4 space-y-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Plus className="w-4 h-4 text-amber-600 dark:text-amber-400" />
                <h2 className="text-sm font-mono font-bold text-slate-900 dark:text-white uppercase tracking-wide">
                  Create Local Alert Rule
                </h2>
              </div>
            </div>

            {ruleActionError && (
              <div className="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/40 border border-rose-500/40 flex items-center gap-2 text-xs font-mono text-rose-700 dark:text-rose-300">
                <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
                <span>{ruleActionError}</span>
              </div>
            )}

            <form
              onSubmit={handleCreateRule}
              className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3 items-end"
            >
              <div>
                <label
                  htmlFor="alert-ticker"
                  className="block text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400 mb-1"
                >
                  Ticker
                </label>
                <input
                  id="alert-ticker"
                  type="text"
                  required
                  value={formTicker}
                  onChange={(e) => setFormTicker(e.target.value.toUpperCase())}
                  placeholder="RELIANCE"
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-900 dark:text-amber-100 uppercase focus:outline-none focus:border-amber-500"
                />
              </div>

              <div>
                <label
                  htmlFor="alert-rule-type"
                  className="block text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400 mb-1"
                >
                  Rule Type
                </label>
                <select
                  id="alert-rule-type"
                  value={formRuleType}
                  onChange={(e) => setFormRuleType(e.target.value as AlertRuleType)}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-900 dark:text-slate-100 focus:outline-none focus:border-amber-500"
                >
                  {RULE_TYPE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label
                  htmlFor="alert-threshold"
                  className="block text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400 mb-1"
                >
                  Threshold ({selectedRuleMeta.unit === 'INR' ? '₹' : '%'})
                </label>
                <input
                  id="alert-threshold"
                  type="number"
                  step="any"
                  required
                  value={formThreshold}
                  onChange={(e) => setFormThreshold(e.target.value)}
                  placeholder={selectedRuleMeta.placeholder}
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-900 dark:text-slate-100 tabular-nums focus:outline-none focus:border-amber-500"
                />
              </div>

              <div>
                <label
                  htmlFor="alert-label"
                  className="block text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400 mb-1"
                >
                  Label (Optional)
                </label>
                <input
                  id="alert-label"
                  type="text"
                  value={formLabel}
                  onChange={(e) => setFormLabel(e.target.value)}
                  placeholder="Breakout watch"
                  className="w-full px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-900 dark:text-slate-100 focus:outline-none focus:border-amber-500"
                />
              </div>

              <button
                type="submit"
                disabled={submittingRule}
                className="inline-flex items-center justify-center gap-1.5 px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-400 disabled:opacity-50 text-slate-950 text-xs font-mono font-bold transition-colors"
              >
                <Plus className="w-3.5 h-3.5" />
                <span>{submittingRule ? 'Saving…' : 'Add Rule'}</span>
              </button>
            </form>
          </section>

          {/* Rules Table + Evaluate Now */}
          <section className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 overflow-hidden">
            <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <Bell className="w-4 h-4 text-rose-600 dark:text-rose-400" />
                <h2 className="text-sm font-mono font-bold text-slate-900 dark:text-white uppercase tracking-wide">
                  Configured Alert Rules
                </h2>
                <span className="text-[11px] font-mono text-slate-600 dark:text-slate-400">
                  ({enabledRulesCount} active / {rules.length} total)
                </span>
              </div>

              <button
                type="button"
                onClick={handleEvaluateRules}
                disabled={evaluating}
                className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-emerald-500 hover:bg-emerald-400 disabled:opacity-50 text-slate-950 text-xs font-mono font-bold transition-colors"
              >
                <Play className="w-3.5 h-3.5" />
                <span>{evaluating ? 'Evaluating…' : 'Evaluate Now'}</span>
              </button>
            </div>

            {rulesError ? (
              <div className="p-4 flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-rose-700 dark:text-rose-300 bg-rose-50 dark:bg-rose-950/30">
                <div className="flex items-center gap-2">
                  <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
                  <span>{rulesError}</span>
                </div>
                <button
                  type="button"
                  onClick={() => void fetchRules()}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-rose-600 hover:bg-rose-700 text-white font-sans font-semibold transition-colors"
                >
                  <RefreshCw className="w-3 h-3" />
                  Retry
                </button>
              </div>
            ) : loadingRules ? (
              <div className="p-6 text-center text-xs font-mono text-slate-600 dark:text-slate-400">
                Loading alert rules…
              </div>
            ) : rules.length === 0 ? (
              <div className="p-6 text-center text-xs font-mono text-slate-500">
                No alert rules configured yet. Add a price, drawdown, or promoter pledge rule above.
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left border-collapse tabular-nums">
                  <thead>
                    <tr className="bg-slate-50 dark:bg-slate-950/80 border-b border-slate-200 dark:border-slate-800 text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">
                      <th className="px-4 py-2.5">Ticker</th>
                      <th className="px-4 py-2.5">Rule Type</th>
                      <th className="px-4 py-2.5 text-right">Threshold</th>
                      <th className="px-4 py-2.5">Label</th>
                      <th className="px-4 py-2.5">Status</th>
                      <th className="px-4 py-2.5 text-right">Actions</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200 dark:divide-slate-800/70 text-xs font-mono">
                    {rules.map((rule) => {
                      const isBusy = busyRuleId === rule.id;
                      return (
                        <tr
                          key={rule.id}
                          className="hover:bg-slate-50 dark:hover:bg-slate-800/40 transition-colors"
                        >
                          <td className="px-4 py-2.5 font-bold text-amber-700 dark:text-amber-300 whitespace-nowrap">
                            {rule.ticker}
                          </td>
                          <td className="px-4 py-2.5 text-slate-800 dark:text-slate-200 whitespace-nowrap">
                            {getRuleTypeLabel(rule.rule_type)}
                          </td>
                          <td className="px-4 py-2.5 text-right text-slate-900 dark:text-slate-100 tabular-nums whitespace-nowrap">
                            {formatThreshold(rule.rule_type, rule.threshold)}
                          </td>
                          <td className="px-4 py-2.5 text-slate-700 dark:text-slate-300 max-w-xs truncate">
                            {rule.label || '—'}
                          </td>
                          <td className="px-4 py-2.5 whitespace-nowrap">
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => handleToggleRule(rule)}
                              className={`px-2.5 py-0.5 rounded text-[10px] font-bold border transition-colors disabled:opacity-50 ${
                                rule.enabled
                                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/40 hover:bg-emerald-500/25'
                                  : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-400 border-slate-300 dark:border-slate-700 hover:text-slate-800 dark:hover:text-slate-200'
                              }`}
                            >
                              {rule.enabled ? 'ENABLED' : 'PAUSED'}
                            </button>
                          </td>
                          <td className="px-4 py-2.5 text-right whitespace-nowrap">
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => handleDeleteRule(rule)}
                              className="inline-flex items-center gap-1 px-2 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 hover:border-rose-500/60 text-slate-600 dark:text-slate-400 hover:text-rose-700 dark:hover:text-rose-300 transition-colors disabled:opacity-50"
                              aria-label={`Delete alert rule for ${rule.ticker}`}
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                              <span>Delete</span>
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* Triggered Alerts Output */}
          <section className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 overflow-hidden">
            <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ShieldAlert className="w-4 h-4 text-amber-600 dark:text-amber-400" />
                <h2 className="text-sm font-mono font-bold text-slate-900 dark:text-white uppercase tracking-wide">
                  Evaluation Output &amp; Triggered Alerts
                </h2>
              </div>
              {evalResult && (
                <span className="text-[11px] font-mono text-slate-600 dark:text-slate-400">
                  Evaluated: {formatInt(evalResult.evaluated_count ?? evalResult.evaluated ?? rules.length)} | Triggered: {formatInt(triggeredAlerts.length)}
                </span>
              )}
            </div>

            {evalError ? (
              <div className="p-4 flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-rose-700 dark:text-rose-300 bg-rose-50 dark:bg-rose-950/30">
                <div className="flex items-center gap-2">
                  <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
                  <span>{evalError}</span>
                </div>
                <button
                  type="button"
                  onClick={() => void handleEvaluateRules()}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-rose-600 hover:bg-rose-700 text-white font-sans font-semibold transition-colors"
                >
                  <RefreshCw className="w-3 h-3" />
                  Retry
                </button>
              </div>
            ) : !evalResult ? (
              <div className="p-6 text-center text-xs font-mono text-slate-500">
                Click <span className="text-emerald-600 dark:text-emerald-400 font-semibold">Evaluate Now</span> to run all enabled alert rules against local market &amp; fundamentals data.
              </div>
            ) : triggeredAlerts.length === 0 ? (
              <div className="p-6 text-center text-xs font-mono text-emerald-700 dark:text-emerald-300">
                All enabled rules evaluated cleanly — 0 alerts triggered.
              </div>
            ) : (
              <div className="divide-y divide-slate-200 dark:divide-slate-800/80">
                {triggeredAlerts.map((alert, idx) => {
                  const observed = isFiniteNum(alert.current_value)
                    ? alert.current_value
                    : isFiniteNum(alert.observed_value)
                    ? alert.observed_value
                    : null;

                  return (
                    <div
                      key={alert.rule_id ?? alert.id ?? `${alert.ticker}-${idx}`}
                      className="px-4 py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2 bg-rose-50/70 dark:bg-rose-950/15"
                    >
                      <div className="space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="px-1.5 py-0.5 text-[11px] font-mono font-bold rounded bg-rose-500/20 text-rose-700 dark:text-rose-300 border border-rose-500/40">
                            TRIGGERED
                          </span>
                          <Link
                            href={`/dashboard/equity-research?ticker=${encodeURIComponent(alert.ticker)}`}
                            className="text-xs font-mono font-bold text-amber-700 dark:text-amber-300 hover:underline"
                          >
                            {alert.ticker}
                          </Link>
                          <span className="text-xs font-mono text-slate-700 dark:text-slate-300">
                            {getRuleTypeLabel(alert.rule_type)}
                          </span>
                        </div>
                        <p className="text-xs text-slate-800 dark:text-slate-200">
                          {alert.message || alert.label || 'Threshold breached'}
                        </p>
                      </div>

                      <div className="text-xs font-mono text-right tabular-nums space-y-0.5 shrink-0">
                        <div className="text-rose-700 dark:text-rose-300">
                          Observed: {formatThreshold(alert.rule_type, observed)}
                        </div>
                        <div className="text-slate-600 dark:text-slate-400">
                          Threshold: {formatThreshold(alert.rule_type, alert.threshold)}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      )}

      {/* TAB 3: Local Data Lake Freshness & Sync Panel */}
      {activeTab === 'lake' && (
        <section className="rounded-xl bg-white dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 p-5 space-y-5">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 pb-4">
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <Database className="w-4 h-4 text-emerald-600 dark:text-emerald-400" />
                <h2 className="text-sm font-mono font-bold text-slate-900 dark:text-white uppercase tracking-wide">
                  Local Data Lake Freshness &amp; Sync
                </h2>
              </div>
              <p className="text-xs text-slate-600 dark:text-slate-400">
                Monitor DuckDB/Parquet local lake readiness and trigger an immediate background refresh.
              </p>
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={fetchLakeStatus}
                disabled={loadingLake}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-950 hover:bg-slate-200 dark:hover:bg-slate-800 border border-slate-300 dark:border-slate-700 text-xs font-mono text-slate-700 dark:text-slate-300 transition-colors disabled:opacity-50"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${loadingLake ? 'animate-spin' : ''}`} />
                <span>Check Status</span>
              </button>

              <button
                type="button"
                onClick={handleTriggerLakeRefresh}
                disabled={refreshingLake}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-400 disabled:opacity-50 text-slate-950 text-xs font-mono font-bold transition-colors"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${refreshingLake ? 'animate-spin' : ''}`} />
                <span>{refreshingLake ? 'Refreshing Lake…' : 'Refresh Local Lake'}</span>
              </button>
            </div>
          </div>

          {lakeError && (
            <div className="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/40 border border-rose-500/40 flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-rose-700 dark:text-rose-300">
              <div className="flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
                <span>{lakeError}</span>
              </div>
              <button
                type="button"
                onClick={() => void fetchLakeStatus()}
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-rose-600 hover:bg-rose-700 text-white font-sans font-semibold transition-colors"
              >
                <RefreshCw className="w-3 h-3" />
                Retry
              </button>
            </div>
          )}

          {lakeRefreshError && (
            <div className="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/40 border border-rose-500/40 flex items-center gap-2 text-xs font-mono text-rose-700 dark:text-rose-300">
              <AlertCircle className="w-4 h-4 shrink-0 text-rose-600 dark:text-rose-400" />
              <span>{lakeRefreshError}</span>
            </div>
          )}

          {lakeRefreshMessage && (
            <div className="p-3 rounded-lg bg-emerald-50 dark:bg-emerald-950/40 border border-emerald-500/40 flex items-center gap-2 text-xs font-mono text-emerald-700 dark:text-emerald-300">
              <CheckCircle2 className="w-4 h-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
              <span>{lakeRefreshMessage}</span>
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <div className="rounded-lg bg-slate-50 dark:bg-slate-950/90 border border-slate-200 dark:border-slate-800 p-4 space-y-1">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">Lake Readiness</div>
              <div className="text-base font-mono font-bold">
                {loadingLake ? (
                  <span className="text-slate-600 dark:text-slate-400">Loading…</span>
                ) : lakeStatus?.lake_ready ? (
                  <span className="text-emerald-600 dark:text-emerald-400">TRUE (Ready)</span>
                ) : (
                  <span className="text-amber-600 dark:text-amber-400">
                    {lakeStatus ? 'FALSE (Not Ready)' : 'N/A'}
                  </span>
                )}
              </div>
            </div>

            <div className="rounded-lg bg-slate-50 dark:bg-slate-950/90 border border-slate-200 dark:border-slate-800 p-4 space-y-1">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400 flex items-center gap-1">
                <Clock className="w-3 h-3" />
                <span>last_run_at</span>
              </div>
              <div className="text-sm font-mono font-semibold text-slate-900 dark:text-slate-100 tabular-nums">
                {loadingLake ? 'Loading…' : formatTimestamp(lakeStatus?.last_run_at)}
              </div>
            </div>

            <div className="rounded-lg bg-slate-50 dark:bg-slate-950/90 border border-slate-200 dark:border-slate-800 p-4 space-y-1">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">last_status</div>
              <div className="text-sm font-mono font-bold text-amber-700 dark:text-amber-300 uppercase">
                {loadingLake ? 'Loading…' : lakeStatus?.last_status || 'N/A'}
              </div>
            </div>

            <div className="rounded-lg bg-slate-50 dark:bg-slate-950/90 border border-slate-200 dark:border-slate-800 p-4 space-y-1">
              <div className="text-[11px] font-mono uppercase text-slate-600 dark:text-slate-400">interval_minutes</div>
              <div className="text-base font-mono font-bold text-slate-900 dark:text-slate-100 tabular-nums">
                {loadingLake
                  ? 'Loading…'
                  : isFiniteNum(lakeStatus?.interval_minutes)
                  ? `${lakeStatus.interval_minutes} min`
                  : 'N/A'}
              </div>
            </div>
          </div>

          {lakeStatus?.error && (
            <div className="p-3 rounded-lg bg-amber-50 dark:bg-amber-950/30 border border-amber-500/40 text-xs font-mono text-amber-800 dark:text-amber-200">
              Last Sync Error: {lakeStatus.error}
            </div>
          )}
        </section>
      )}
    </div>
  );
}

export default function AlertsTerminalPage() {
  return (
    <Suspense
      fallback={
        <div className="py-6 text-slate-600 dark:text-slate-400 font-mono text-xs">
          Loading Filings, Alerts &amp; Lake Sync Terminal…
        </div>
      }
    >
      <AlertsTerminalInner />
    </Suspense>
  );
}
