'use client';

import Link from 'next/link';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Globe,
  RefreshCw,
  AlertCircle,
  Landmark,
  ArrowLeftRight,
  TrendingUp,
  Download,
  Printer,
} from 'lucide-react';
import {
  ResponsiveContainer,
  LineChart,
  Line,
  BarChart,
  Bar,
  ReferenceLine,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
} from 'recharts';

import { macroApi } from '@/lib/api';
import {
  exportToCsv,
  printTearSheet,
  type TearSheetSection,
} from '@/lib/exportUtils';
import type {
  MacroFxPoint,
  MacroFxResponse,
  MacroRatePoint,
  MacroRatesResponse,
  FpiMonthlyPoint,
  FpiMonthlyResponse,
} from '@/types';

const isFiniteNum = (val: number | null | undefined): val is number =>
  val !== null && val !== undefined && Number.isFinite(val);

const formatRate = (
  val: number | null | undefined,
  digits: number = 2,
  suffix: string = '',
  prefix: string = ''
): string => (isFiniteNum(val) ? `${prefix}${val.toFixed(digits)}${suffix}` : 'N/A');

const formatCrSigned = (val: number | null | undefined): string => {
  if (!isFiniteNum(val)) return 'N/A';
  const sign = val > 0 ? '+' : val < 0 ? '-' : '';
  return `${sign}₹${Math.abs(val).toLocaleString('en-IN', { maximumFractionDigits: 0 })} Cr`;
};

interface NormalizedFxRow {
  date: string;
  usd_inr: number | null;
  eur_inr: number | null;
  gbp_inr: number | null;
  jpy_inr: number | null;
}

interface NormalizedRateRow {
  date: string;
  india_10y_pct: number | null;
  india_short_rate_pct: number | null;
  rbi_repo_pct: number | null;
  india_cpi_index: number | null;
}

interface NormalizedFpiRow {
  date: string;
  equity_net_cr: number | null;
  debt_net_cr: number | null;
  hybrid_net_cr: number | null;
  total_net_cr: number | null;
}

function normalizeFxPoint(row: MacroFxPoint): NormalizedFxRow {
  return {
    date: row.date ?? row.Date ?? '',
    usd_inr: row.usd_inr ?? row.usdinr ?? row.USDINR ?? null,
    eur_inr: row.eur_inr ?? row.eurinr ?? row.EURINR ?? null,
    gbp_inr: row.gbp_inr ?? row.gbpinr ?? row.GBPINR ?? null,
    jpy_inr: row.jpy_inr ?? row.jpyinr ?? row.JPYINR ?? null,
  };
}

function normalizeRatePoint(row: MacroRatePoint): NormalizedRateRow {
  return {
    date: row.date ?? row.Date ?? '',
    india_10y_pct: row.india_10y_pct ?? row.India10Y_Pct ?? null,
    india_short_rate_pct: row.india_short_rate_pct ?? row.IndiaShortRate_Pct ?? null,
    rbi_repo_pct: row.rbi_repo_pct ?? row.RBIRepo_Pct ?? null,
    india_cpi_index: row.india_cpi_index ?? row.IndiaCPI_Index ?? null,
  };
}

function normalizeFpiPoint(row: FpiMonthlyPoint): NormalizedFpiRow {
  const equity = row.equity_net_cr ?? row.Equity_Net_Cr ?? row.equity_cr ?? null;
  const debt = row.debt_net_cr ?? row.Debt_Net_Cr ?? row.debt_cr ?? null;
  const hybrid = row.hybrid_net_cr ?? row.Hybrid_Net_Cr ?? row.hybrid_cr ?? null;
  const total =
    row.total_net_cr ??
    row.Total_Net_Cr ??
    row.total_cr ??
    (isFiniteNum(equity) || isFiniteNum(debt) || isFiniteNum(hybrid)
      ? (equity ?? 0) + (debt ?? 0) + (hybrid ?? 0)
      : null);
  return {
    date: row.date ?? row.Date ?? '',
    equity_net_cr: equity,
    debt_net_cr: debt,
    hybrid_net_cr: hybrid,
    total_net_cr: total,
  };
}

export default function MacroFxPage() {
  const [fxRes, setFxRes] = useState<MacroFxResponse | null>(null);
  const [ratesRes, setRatesRes] = useState<MacroRatesResponse | null>(null);
  const [fpiRes, setFpiRes] = useState<FpiMonthlyResponse | null>(null);

  const [loadingFx, setLoadingFx] = useState(true);
  const [loadingRates, setLoadingRates] = useState(true);
  const [loadingFpi, setLoadingFpi] = useState(true);

  const [fxError, setFxError] = useState<string | null>(null);
  const [ratesError, setRatesError] = useState<string | null>(null);
  const [fpiError, setFpiError] = useState<string | null>(null);

  const [selectedPair, setSelectedPair] = useState<'usd_inr' | 'eur_inr' | 'gbp_inr' | 'jpy_inr'>('usd_inr');
  const seqRef = useRef(0);

  const fetchAll = useCallback(async () => {
    const seq = ++seqRef.current;
    setLoadingFx(true);
    setLoadingRates(true);
    setLoadingFpi(true);
    setFxError(null);
    setRatesError(null);
    setFpiError(null);

    const [fxOut, ratesOut, fpiOut] = await Promise.allSettled([
      macroApi.getFxRates({ days: 365 }),
      macroApi.getMacroRates({ days: 1095 }),
      macroApi.getFpiMonthly({ months: 24 }),
    ]);

    if (seq !== seqRef.current) return;

    if (fxOut.status === 'fulfilled') {
      setFxRes(fxOut.value);
    } else {
      setFxRes(null);
      setFxError(fxOut.reason instanceof Error ? fxOut.reason.message : 'Failed to load India FX cross-rates');
    }
    setLoadingFx(false);

    if (ratesOut.status === 'fulfilled') {
      setRatesRes(ratesOut.value);
    } else {
      setRatesRes(null);
      setRatesError(
        ratesOut.reason instanceof Error ? ratesOut.reason.message : 'Failed to load India sovereign yields & policy rates'
      );
    }
    setLoadingRates(false);

    if (fpiOut.status === 'fulfilled') {
      setFpiRes(fpiOut.value);
    } else {
      setFpiRes(null);
      setFpiError(fpiOut.reason instanceof Error ? fpiOut.reason.message : 'Failed to load NSDL monthly FPI flows');
    }
    setLoadingFpi(false);
  }, []);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const fxSeries = useMemo<NormalizedFxRow[]>(() => {
    const raw = fxRes?.records ?? fxRes?.series ?? fxRes?.rates ?? [];
    return raw.map(normalizeFxPoint).filter((r) => Boolean(r.date));
  }, [fxRes]);

  const latestFx = useMemo<NormalizedFxRow | null>(() => {
    if (fxRes?.latest) return normalizeFxPoint(fxRes.latest);
    return fxSeries.length > 0 ? fxSeries[fxSeries.length - 1] : null;
  }, [fxRes, fxSeries]);

  const ratesSeries = useMemo<NormalizedRateRow[]>(() => {
    const raw = ratesRes?.records ?? ratesRes?.series ?? ratesRes?.rates ?? [];
    return raw.map(normalizeRatePoint).filter((r) => Boolean(r.date));
  }, [ratesRes]);

  const latestRates = useMemo<NormalizedRateRow | null>(() => {
    if (ratesRes?.latest) return normalizeRatePoint(ratesRes.latest);
    return ratesSeries.length > 0 ? ratesSeries[ratesSeries.length - 1] : null;
  }, [ratesRes, ratesSeries]);

  const fpiSeries = useMemo<NormalizedFpiRow[]>(() => {
    const raw = fpiRes?.records ?? fpiRes?.series ?? fpiRes?.flows ?? [];
    return raw.map(normalizeFpiPoint).filter((r) => Boolean(r.date));
  }, [fpiRes]);

  const latestFpi = useMemo<NormalizedFpiRow | null>(() => {
    if (fpiRes?.latest) return normalizeFpiPoint(fpiRes.latest);
    return fpiSeries.length > 0 ? fpiSeries[fpiSeries.length - 1] : null;
  }, [fpiRes, fpiSeries]);

  const isLoadingAny = loadingFx || loadingRates || loadingFpi;

  const hasAnyMacroData =
    fxSeries.length > 0 || ratesSeries.length > 0 || fpiSeries.length > 0;

  const handleExportMacroCsv = () => {
    const byDate = new Map<
      string,
      {
        date: string;
        usd_inr: number | string;
        eur_inr: number | string;
        gbp_inr: number | string;
        jpy_inr: number | string;
        india_10y_pct: number | string;
        india_short_rate_pct: number | string;
        rbi_repo_pct: number | string;
        india_cpi_index: number | string;
        fpi_equity_net_cr: number | string;
        fpi_debt_net_cr: number | string;
        fpi_hybrid_net_cr: number | string;
        fpi_total_net_cr: number | string;
      }
    >();

    const ensureRow = (date: string) => {
      const existing = byDate.get(date);
      if (existing) return existing;
      const fresh = {
        date,
        usd_inr: '',
        eur_inr: '',
        gbp_inr: '',
        jpy_inr: '',
        india_10y_pct: '',
        india_short_rate_pct: '',
        rbi_repo_pct: '',
        india_cpi_index: '',
        fpi_equity_net_cr: '',
        fpi_debt_net_cr: '',
        fpi_hybrid_net_cr: '',
        fpi_total_net_cr: '',
      };
      byDate.set(date, fresh);
      return fresh;
    };

    for (const row of fxSeries) {
      const target = ensureRow(row.date);
      if (isFiniteNum(row.usd_inr)) target.usd_inr = row.usd_inr;
      if (isFiniteNum(row.eur_inr)) target.eur_inr = row.eur_inr;
      if (isFiniteNum(row.gbp_inr)) target.gbp_inr = row.gbp_inr;
      if (isFiniteNum(row.jpy_inr)) target.jpy_inr = row.jpy_inr;
    }

    for (const row of ratesSeries) {
      const target = ensureRow(row.date);
      if (isFiniteNum(row.india_10y_pct)) target.india_10y_pct = row.india_10y_pct;
      if (isFiniteNum(row.india_short_rate_pct)) target.india_short_rate_pct = row.india_short_rate_pct;
      if (isFiniteNum(row.rbi_repo_pct)) target.rbi_repo_pct = row.rbi_repo_pct;
      if (isFiniteNum(row.india_cpi_index)) target.india_cpi_index = row.india_cpi_index;
    }

    for (const row of fpiSeries) {
      const target = ensureRow(row.date);
      if (isFiniteNum(row.equity_net_cr)) target.fpi_equity_net_cr = row.equity_net_cr;
      if (isFiniteNum(row.debt_net_cr)) target.fpi_debt_net_cr = row.debt_net_cr;
      if (isFiniteNum(row.hybrid_net_cr)) target.fpi_hybrid_net_cr = row.hybrid_net_cr;
      if (isFiniteNum(row.total_net_cr)) target.fpi_total_net_cr = row.total_net_cr;
    }

    const combinedRows = Array.from(byDate.values()).sort((a, b) =>
      a.date.localeCompare(b.date)
    );

    exportToCsv('india_macro_fx_fpi_dataset', combinedRows, [
      { key: 'date', label: 'Date' },
      { key: 'usd_inr', label: 'USD/INR' },
      { key: 'eur_inr', label: 'EUR/INR' },
      { key: 'gbp_inr', label: 'GBP/INR' },
      { key: 'jpy_inr', label: 'JPY/INR' },
      { key: 'india_10y_pct', label: 'India 10Y G-Sec (%)' },
      { key: 'india_short_rate_pct', label: 'India Short Rate (%)' },
      { key: 'rbi_repo_pct', label: 'RBI Repo (%)' },
      { key: 'india_cpi_index', label: 'India CPI Index' },
      { key: 'fpi_equity_net_cr', label: 'FPI Equity Net (INR Cr)' },
      { key: 'fpi_debt_net_cr', label: 'FPI Debt Net (INR Cr)' },
      { key: 'fpi_hybrid_net_cr', label: 'FPI Hybrid Net (INR Cr)' },
      { key: 'fpi_total_net_cr', label: 'FPI Total Net (INR Cr)' },
    ]);
  };

  const handleExportMacroPdfBrief = () => {
    const sections: TearSheetSection[] = [
      {
        heading: 'India FX Cross-Rates (INR)',
        subtitle: `As of: ${fxRes?.as_of ?? latestFx?.date ?? 'N/A'}`,
        metrics: [
          { label: 'USD / INR', value: formatRate(latestFx?.usd_inr, 2, '', '₹') },
          { label: 'EUR / INR', value: formatRate(latestFx?.eur_inr, 2, '', '₹') },
          { label: 'GBP / INR', value: formatRate(latestFx?.gbp_inr, 2, '', '₹') },
          { label: 'JPY / INR', value: formatRate(latestFx?.jpy_inr, 4, '', '₹') },
        ],
      },
      {
        heading: 'Sovereign Yields & RBI Policy Rates',
        subtitle: `As of: ${ratesRes?.as_of ?? latestRates?.date ?? 'N/A'}`,
        metrics: [
          { label: 'India 10Y G-Sec', value: formatRate(latestRates?.india_10y_pct, 2, '%') },
          { label: 'Short-Term Rate', value: formatRate(latestRates?.india_short_rate_pct, 2, '%') },
          { label: 'RBI Repo Rate', value: formatRate(latestRates?.rbi_repo_pct, 2, '%') },
          { label: 'India CPI Index', value: formatRate(latestRates?.india_cpi_index, 2) },
        ],
      },
      {
        heading: 'NSDL Monthly FPI Net Investment Flows (Last 12 Months)',
        subtitle: `Latest Month: ${fpiRes?.as_of ?? latestFpi?.date ?? 'N/A'}`,
        metrics: [
          {
            label: 'FPI Equity Net',
            value: formatCrSigned(latestFpi?.equity_net_cr),
            tone: isFiniteNum(latestFpi?.equity_net_cr)
              ? latestFpi.equity_net_cr >= 0
                ? 'positive'
                : 'negative'
              : 'neutral',
          },
          {
            label: 'FPI Debt Net',
            value: formatCrSigned(latestFpi?.debt_net_cr),
            tone: isFiniteNum(latestFpi?.debt_net_cr)
              ? latestFpi.debt_net_cr >= 0
                ? 'positive'
                : 'negative'
              : 'neutral',
          },
          {
            label: 'FPI Hybrid Net',
            value: formatCrSigned(latestFpi?.hybrid_net_cr),
            tone: 'neutral',
          },
          {
            label: 'FPI Total Net',
            value: formatCrSigned(latestFpi?.total_net_cr),
            tone: isFiniteNum(latestFpi?.total_net_cr)
              ? latestFpi.total_net_cr >= 0
                ? 'positive'
                : 'negative'
              : 'neutral',
          },
        ],
        table:
          fpiSeries.length > 0
            ? {
                headers: ['Month', 'Equity Net', 'Debt Net', 'Hybrid Net', 'Total Net'],
                rightAlignColumns: [1, 2, 3, 4],
                rows: [...fpiSeries]
                  .reverse()
                  .slice(0, 12)
                  .map((row) => [
                    row.date,
                    formatCrSigned(row.equity_net_cr),
                    formatCrSigned(row.debt_net_cr),
                    formatCrSigned(row.hybrid_net_cr),
                    formatCrSigned(row.total_net_cr),
                  ]),
              }
            : undefined,
      },
    ];

    printTearSheet('India Macro, FX & FPI Institutional Brief', sections, {
      subtitle: 'RBI Cross-Rates, Sovereign G-Sec Yields & NSDL FPI Net Flows',
      asOf:
        fxRes?.as_of ??
        ratesRes?.as_of ??
        fpiRes?.as_of ??
        latestFx?.date ??
        latestRates?.date ??
        latestFpi?.date ??
        undefined,
    });
  };

  const pairMeta: Record<
    'usd_inr' | 'eur_inr' | 'gbp_inr' | 'jpy_inr',
    { label: string; color: string; digits: number }
  > = {
    usd_inr: { label: 'USD / INR', color: '#3b82f6', digits: 2 },
    eur_inr: { label: 'EUR / INR', color: '#10b981', digits: 2 },
    gbp_inr: { label: 'GBP / INR', color: '#f59e0b', digits: 2 },
    jpy_inr: { label: 'JPY / INR', color: '#a855f7', digits: 4 },
  };

  return (
    <div className="space-y-6 text-slate-900 dark:text-slate-100">
      {/* Terminal Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 bg-white dark:bg-slate-900/80 backdrop-blur border border-slate-200 dark:border-slate-800 p-4 rounded-xl shadow-lg">
        <div className="flex items-center gap-3">
          <div className="p-2.5 bg-blue-600/20 text-blue-600 dark:text-blue-400 rounded-lg border border-blue-500/30">
            <Globe className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-slate-900 dark:text-white flex items-center gap-2">
              India Macro, FX & FPI Terminal
              <span className="px-2 py-0.5 text-xs font-medium bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30 rounded">
                RBI / NSDL / Lake
              </span>
            </h1>
            <p className="text-xs text-slate-600 dark:text-slate-400">
              INR cross-rates (USD/EUR/GBP/JPY), sovereign G-Sec yields, RBI policy rates & monthly NSDL FPI flows
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 self-start md:self-auto">
          <button
            type="button"
            onClick={handleExportMacroCsv}
            disabled={!hasAnyMacroData}
            data-testid="export-macro-csv-btn"
            className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Download className="w-3.5 h-3.5 text-emerald-600 dark:text-emerald-400" />
            <span>Export Macro CSV</span>
          </button>

          <button
            type="button"
            onClick={handleExportMacroPdfBrief}
            disabled={isLoadingAny}
            data-testid="export-macro-pdf-btn"
            className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Printer className="w-3.5 h-3.5 text-purple-400" />
            <span>Export PDF Brief</span>
          </button>

          <button
            type="button"
            onClick={fetchAll}
            disabled={isLoadingAny}
            className="inline-flex items-center gap-2 px-3.5 py-2 bg-blue-600/20 hover:bg-blue-600/30 text-blue-700 dark:text-blue-300 border border-blue-500/40 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoadingAny ? 'animate-spin' : ''}`} />
            <span>Refresh Terminal</span>
          </button>
        </div>
      </div>

      {/* Section 1: India FX Cross-Rates */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 pb-3">
          <div className="flex items-center gap-2">
            <ArrowLeftRight className="w-4 h-4 text-blue-600 dark:text-blue-400" />
            <div>
              <h2 className="text-sm font-bold text-slate-900 dark:text-white uppercase tracking-wider">
                India FX Cross-Rates (INR)
              </h2>
              <p className="text-xs text-slate-600 dark:text-slate-400">
                As of: {fxRes?.as_of ?? latestFx?.date ?? 'N/A'}
                {fxRes?.data_status ? ` · Status: ${fxRes.data_status}` : ''}
              </p>
            </div>
          </div>
          <div className="flex bg-slate-50 dark:bg-slate-950 p-1 rounded-lg border border-slate-200 dark:border-slate-800">
            {(['usd_inr', 'eur_inr', 'gbp_inr', 'jpy_inr'] as const).map((pair) => (
              <button
                key={pair}
                type="button"
                onClick={() => setSelectedPair(pair)}
                className={`px-2.5 py-1 text-xs font-mono font-semibold rounded transition-colors ${
                  selectedPair === pair
                    ? 'bg-blue-600 text-white'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {pairMeta[pair].label}
              </button>
            ))}
          </div>
        </div>

        {fxError ? (
          <div
            data-testid="macro-fx-error"
            className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-4 rounded-lg flex items-center justify-between gap-3 text-xs"
          >
            <div className="flex items-center gap-2">
              <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />
              <span>{fxError}</span>
            </div>
            <button
              type="button"
              onClick={fetchAll}
              className="px-3 py-1 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 rounded font-semibold"
            >
              Retry
            </button>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
              {(['usd_inr', 'eur_inr', 'gbp_inr', 'jpy_inr'] as const).map((pair) => {
                const val = latestFx?.[pair];
                const meta = pairMeta[pair];
                return (
                  <div
                    key={pair}
                    className={`bg-slate-50 dark:bg-slate-950/80 p-3.5 rounded-lg border transition-colors ${
                      selectedPair === pair ? 'border-blue-500/60' : 'border-slate-200 dark:border-slate-800'
                    }`}
                  >
                    <div className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">{meta.label}</div>
                    <div className="text-lg font-bold text-slate-900 dark:text-white mt-1 font-mono tabular-nums">
                      {loadingFx ? '...' : formatRate(val, meta.digits, '', '₹')}
                    </div>
                  </div>
                );
              })}
            </div>

            {!loadingFx && fxSeries.length > 0 ? (
              <div className="h-64 w-full pt-2">
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={fxSeries} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} />
                    <XAxis dataKey="date" stroke="#64748b" tick={{ fontSize: 11 }} minTickGap={30} />
                    <YAxis
                      stroke="#64748b"
                      tick={{ fontSize: 11 }}
                      domain={['auto', 'auto']}
                      tickFormatter={(v: number) => `₹${v.toFixed(pairMeta[selectedPair].digits === 4 ? 2 : 1)}`}
                    />
                    <Tooltip
                      wrapperClassName="!bg-white dark:!bg-slate-900 !border !border-slate-200 dark:!border-slate-700 !rounded-lg !shadow-md text-xs text-slate-900 dark:text-slate-100"
                      contentStyle={{
                        backgroundColor: 'transparent',
                        border: 'none',
                        fontSize: '12px',
                      }}
                      formatter={(value) => {
                        const num = typeof value === 'number' ? value : Number(value);
                        return [
                          formatRate(Number.isFinite(num) ? num : null, pairMeta[selectedPair].digits, '', '₹'),
                          pairMeta[selectedPair].label,
                        ];
                      }}
                    />
                    <Line
                      type="monotone"
                      dataKey={selectedPair}
                      name={pairMeta[selectedPair].label}
                      stroke={pairMeta[selectedPair].color}
                      strokeWidth={2}
                      dot={false}
                      connectNulls
                    />
                  </LineChart>
                </ResponsiveContainer>
              </div>
            ) : !loadingFx ? (
              <p className="text-xs text-slate-600 dark:text-slate-400 text-center py-6">
                No FX cross-rate series available. Sync the Data Lake in{' '}
                <Link href="/dashboard/settings" className="underline font-semibold text-blue-600 dark:text-blue-400">
                  Settings
                </Link>{' '}
                to populate historical INR FX rates.
              </p>
            ) : (
              <div className="h-64 w-full rounded-lg bg-slate-100 dark:bg-slate-800/60 animate-pulse" aria-label="Loading FX chart" />
            )}
          </>
        )}
      </section>

      {/* Section 2: India Sovereign Yields & Policy Rates */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 pb-3">
          <div className="flex items-center gap-2">
            <Landmark className="w-4 h-4 text-emerald-600 dark:text-emerald-400" />
            <div>
              <h2 className="text-sm font-bold text-slate-900 dark:text-white uppercase tracking-wider">
                India Sovereign Yields & Policy Rates
              </h2>
              <p className="text-xs text-slate-600 dark:text-slate-400">
                As of: {ratesRes?.as_of ?? latestRates?.date ?? 'N/A'}
                {ratesRes?.data_status ? ` · Status: ${ratesRes.data_status}` : ''}
              </p>
            </div>
          </div>
        </div>

        {ratesError ? (
          <div
            data-testid="macro-rates-error"
            className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-4 rounded-lg flex items-center justify-between gap-3 text-xs"
          >
            <div className="flex items-center gap-2">
              <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />
              <span>{ratesError}</span>
            </div>
            <button
              type="button"
              onClick={fetchAll}
              className="px-3 py-1 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 rounded font-semibold"
            >
              Retry
            </button>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
              <div className="bg-slate-50 dark:bg-slate-950/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-800">
                <div className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">India 10Y G-Sec Yield</div>
                <div className="text-lg font-bold text-emerald-600 dark:text-emerald-400 mt-1 font-mono tabular-nums">
                  {loadingRates ? '...' : formatRate(latestRates?.india_10y_pct, 2, '%')}
                </div>
              </div>
              <div className="bg-slate-50 dark:bg-slate-950/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-800">
                <div className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">India Short-Term Rate</div>
                <div className="text-lg font-bold text-cyan-700 dark:text-cyan-300 mt-1 font-mono tabular-nums">
                  {loadingRates ? '...' : formatRate(latestRates?.india_short_rate_pct, 2, '%')}
                </div>
              </div>
              <div className="bg-slate-50 dark:bg-slate-950/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-800">
                <div className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">RBI Policy Repo Rate</div>
                <div className="text-lg font-bold text-amber-700 dark:text-amber-300 mt-1 font-mono tabular-nums">
                  {loadingRates ? '...' : formatRate(latestRates?.rbi_repo_pct, 2, '%')}
                </div>
              </div>
              <div className="bg-slate-50 dark:bg-slate-950/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-800">
                <div className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">India CPI Index</div>
                <div className="text-lg font-bold text-slate-900 dark:text-white mt-1 font-mono tabular-nums">
                  {loadingRates ? '...' : formatRate(latestRates?.india_cpi_index, 2)}
                </div>
              </div>
            </div>

            {!loadingRates && ratesSeries.length > 0 ? (
              <div className="h-64 w-full pt-2">
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={ratesSeries} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} />
                    <XAxis dataKey="date" stroke="#64748b" tick={{ fontSize: 11 }} minTickGap={30} />
                    <YAxis
                      stroke="#64748b"
                      tick={{ fontSize: 11 }}
                      domain={['auto', 'auto']}
                      tickFormatter={(v: number) => `${v.toFixed(1)}%`}
                    />
                    <Tooltip
                      wrapperClassName="!bg-white dark:!bg-slate-900 !border !border-slate-200 dark:!border-slate-700 !rounded-lg !shadow-md text-xs text-slate-900 dark:text-slate-100"
                      contentStyle={{
                        backgroundColor: 'transparent',
                        border: 'none',
                        fontSize: '12px',
                      }}
                    />
                    <Legend />
                    <Line
                      type="monotone"
                      dataKey="india_10y_pct"
                      name="10Y G-Sec (%)"
                      stroke="#10b981"
                      strokeWidth={2}
                      dot={false}
                      connectNulls
                    />
                    <Line
                      type="monotone"
                      dataKey="india_short_rate_pct"
                      name="Short Rate (%)"
                      stroke="#06b6d4"
                      strokeWidth={2}
                      dot={false}
                      connectNulls
                    />
                    <Line
                      type="stepAfter"
                      dataKey="rbi_repo_pct"
                      name="RBI Repo (%)"
                      stroke="#f59e0b"
                      strokeWidth={2}
                      dot={false}
                      connectNulls
                    />
                  </LineChart>
                </ResponsiveContainer>
              </div>
            ) : !loadingRates ? (
              <p className="text-xs text-slate-600 dark:text-slate-400 text-center py-6">
                No macro interest rate series available from the Data Lake.
              </p>
            ) : (
              <div className="h-64 w-full rounded-lg bg-slate-100 dark:bg-slate-800/60 animate-pulse" aria-label="Loading rates chart" />
            )}
          </>
        )}
      </section>

      {/* Section 3: NSDL Monthly FPI Flows */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 pb-3">
          <div className="flex items-center gap-2">
            <TrendingUp className="w-4 h-4 text-indigo-600 dark:text-indigo-400" />
            <div>
              <h2 className="text-sm font-bold text-slate-900 dark:text-white uppercase tracking-wider">
                NSDL Monthly FPI Net Investment Flows
              </h2>
              <p className="text-xs text-slate-600 dark:text-slate-400">
                Latest Month: {fpiRes?.as_of ?? latestFpi?.date ?? 'N/A'}
                {fpiRes?.data_status ? ` · Status: ${fpiRes.data_status}` : ''}
              </p>
            </div>
          </div>
        </div>

        {fpiError ? (
          <div
            data-testid="macro-fpi-error"
            className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-4 rounded-lg flex items-center justify-between gap-3 text-xs"
          >
            <div className="flex items-center gap-2">
              <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />
              <span>{fpiError}</span>
            </div>
            <button
              type="button"
              onClick={fetchAll}
              className="px-3 py-1 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 rounded font-semibold"
            >
              Retry
            </button>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
              {[
                { label: 'FPI Equity Net', val: latestFpi?.equity_net_cr },
                { label: 'FPI Debt Net', val: latestFpi?.debt_net_cr },
                { label: 'FPI Hybrid Net', val: latestFpi?.hybrid_net_cr },
                { label: 'FPI Total Net', val: latestFpi?.total_net_cr },
              ].map((card) => (
                <div key={card.label} className="bg-slate-50 dark:bg-slate-950/80 p-3.5 rounded-lg border border-slate-200 dark:border-slate-800">
                  <div className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">{card.label}</div>
                  <div
                    className={`text-base font-bold mt-1 font-mono tabular-nums ${
                      !isFiniteNum(card.val)
                        ? 'text-slate-600 dark:text-slate-400'
                        : card.val > 0
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : card.val < 0
                        ? 'text-red-600 dark:text-red-400'
                        : 'text-slate-900 dark:text-white'
                    }`}
                  >
                    {loadingFpi ? '...' : formatCrSigned(card.val)}
                  </div>
                </div>
              ))}
            </div>

            {!loadingFpi && fpiSeries.length > 0 ? (
              <>
                <div className="h-64 w-full pt-2">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart data={fpiSeries} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                      <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} />
                      <XAxis dataKey="date" stroke="#64748b" tick={{ fontSize: 11 }} minTickGap={20} />
                      <YAxis
                        stroke="#64748b"
                        tick={{ fontSize: 11 }}
                        tickFormatter={(v: number) => `₹${(v / 1000).toFixed(0)}k`}
                      />
                      <ReferenceLine y={0} stroke="#475569" />
                      <Tooltip
                        wrapperClassName="!bg-white dark:!bg-slate-900 !border !border-slate-200 dark:!border-slate-700 !rounded-lg !shadow-md text-xs text-slate-900 dark:text-slate-100"
                        contentStyle={{
                          backgroundColor: 'transparent',
                          border: 'none',
                          fontSize: '12px',
                        }}
                        formatter={(value) => {
                          const num = typeof value === 'number' ? value : Number(value);
                          return [formatCrSigned(Number.isFinite(num) ? num : null), 'Net Flow'];
                        }}
                      />
                      <Legend />
                      <Bar dataKey="equity_net_cr" name="Equity Net (₹ Cr)" fill="#3b82f6" />
                      <Bar dataKey="debt_net_cr" name="Debt Net (₹ Cr)" fill="#10b981" />
                    </BarChart>
                  </ResponsiveContainer>
                </div>

                <div className="overflow-x-auto max-h-64 border border-slate-200 dark:border-slate-800 rounded-lg">
                  <table className="w-full text-xs text-left text-slate-700 dark:text-slate-300 tabular-nums">
                    <thead className="bg-slate-50 dark:bg-slate-950 text-slate-600 dark:text-slate-400 font-mono border-b border-slate-200 dark:border-slate-800 sticky top-0">
                      <tr>
                        <th className="py-2 px-3">Month</th>
                        <th className="py-2 px-3 text-right">Equity Net</th>
                        <th className="py-2 px-3 text-right">Debt Net</th>
                        <th className="py-2 px-3 text-right">Hybrid Net</th>
                        <th className="py-2 px-3 text-right">Total Net</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200 dark:divide-slate-800 font-mono">
                      {[...fpiSeries].reverse().slice(0, 12).map((row) => (
                        <tr key={row.date} className="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                          <td className="py-2 px-3 text-slate-800 dark:text-slate-200">{row.date}</td>
                          <td className="py-2 px-3 text-right">{formatCrSigned(row.equity_net_cr)}</td>
                          <td className="py-2 px-3 text-right">{formatCrSigned(row.debt_net_cr)}</td>
                          <td className="py-2 px-3 text-right">{formatCrSigned(row.hybrid_net_cr)}</td>
                          <td className="py-2 px-3 text-right font-semibold">{formatCrSigned(row.total_net_cr)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </>
            ) : !loadingFpi ? (
              <p className="text-xs text-slate-600 dark:text-slate-400 text-center py-6">
                No NSDL monthly FPI flow records available from the Data Lake.
              </p>
            ) : (
              <div className="h-64 w-full rounded-lg bg-slate-100 dark:bg-slate-800/60 animate-pulse" aria-label="Loading FPI chart" />
            )}
          </>
        )}
      </section>
    </div>
  );
}
