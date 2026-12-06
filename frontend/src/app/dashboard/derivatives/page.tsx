'use client';

/**
 * Bloomberg-grade Options & Derivatives Desk (OMON).
 * Features:
 * - Symbol selector (NIFTY, BANKNIFTY, RELIANCE, TCS, HDFCBANK, or custom) + ?symbol= URL sync
 * - Expiry selector + PCR (OI & Volume) + Max Pain + Spot KPI strip
 * - Split Call / Strike / Put Option Chain table (OI, IV%, Delta, Gamma, Theta, Vega, LTP) with ITM highlighting
 * - Interactive Multi-Leg Strategy Payoff Builder (Long Straddle, Bull Call Spread, Iron Condor, Custom)
 *   calling POST /api/v1/derivatives/payoff with Recharts payoff curve
 * - One-click CSV export and printable PDF tear-sheet
 */

import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import {
  Activity,
  RefreshCw,
  AlertCircle,
  Download,
  Printer,
  Plus,
  Trash2,
  Layers,
  ShieldAlert,
  Play,
} from 'lucide-react';
import {
  ResponsiveContainer,
  AreaChart,
  Area,
  ReferenceLine,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
} from 'recharts';

import { MetricHelp } from '@/components/ui/MetricHelp';
import {
  derivativesApi,
  type DerivativesChainResponse,
  type OptionChainStrikeRow,
  type OptionExerciseStyle,
  type OptionGreeksResponse,
  type OptionQuoteGreeks,
  type QuantlibOptionPriceResponse,
  type StrategyPayoffResponse,
} from '@/lib/api';
import { exportToCsv, printTearSheet } from '@/lib/exportUtils';
import { useUIStore } from '@/lib/store';
import { formatCurrency } from '@/lib/utils';
import type { DerivativesSummaryResponse, OptionChainRow } from '@/types';

interface DerivTooltipProps {
  active?: boolean;
  label?: string | number;
  payload?: ReadonlyArray<{ name?: string; value?: number; color?: string }>;
  mode: 'iv' | 'payoff';
}

function DerivativesChartTooltip({ active, label, payload, mode }: DerivTooltipProps) {
  if (!active || !payload || payload.length === 0) return null;
  const nLabel = Number(label);
  const header =
    mode === 'iv'
      ? `Strike: ${formatInr(Number.isFinite(nLabel) ? nLabel : null)}`
      : `Expiry Spot: ${formatInr(Number.isFinite(nLabel) ? nLabel : null)}`;
  return (
    <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-2 text-xs shadow-lg text-slate-900 dark:text-slate-100">
      <div className="font-mono font-semibold text-slate-700 dark:text-slate-300 mb-1 tabular-nums">{header}</div>
      {payload.map((entry, idx) => {
        const n = typeof entry.value === 'number' ? entry.value : Number(entry.value);
        const formatted =
          mode === 'iv'
            ? (Number.isFinite(n) ? `${n.toFixed(2)}%` : 'N/A')
            : formatInr(Number.isFinite(n) ? n : null);
        const name = mode === 'iv' ? (entry.name === 'callIv' ? 'Call IV' : entry.name === 'putIv' ? 'Put IV' : (entry.name || 'IV')) : 'Strategy P&L';
        return (
          <div key={idx} className="flex items-center justify-between gap-4 font-mono tabular-nums">
            <span style={{ color: entry.color }}>{name}:</span>
            <span className="font-semibold">{formatted}</span>
          </div>
        );
      })}
    </div>
  );
}

const PRESET_SYMBOLS = ['NIFTY', 'BANKNIFTY', 'RELIANCE', 'TCS', 'HDFCBANK'] as const;

const isFiniteNum = (val: number | null | undefined): val is number =>
  val !== null && val !== undefined && Number.isFinite(val);

const formatInr = (val: number | null | undefined): string =>
  isFiniteNum(val) ? formatCurrency(val, 'INR') : 'N/A';

const formatInt = (val: number | null | undefined): string =>
  isFiniteNum(val) ? Math.round(val).toLocaleString('en-IN') : 'N/A';

const formatRatio = (val: number | null | undefined, digits: number = 2): string =>
  isFiniteNum(val) ? val.toFixed(digits) : 'N/A';

const toIvPctNumber = (val: number | null | undefined): number | null => {
  if (!isFiniteNum(val) || val < 0) return null;
  return Math.abs(val) <= 3 ? val * 100 : val;
};

const formatIvCardPct = (val: number | null | undefined): string =>
  isFiniteNum(val) ? `${val.toFixed(1)}%` : 'N/A';

const formatSkewPp = (val: number | null | undefined): string =>
  isFiniteNum(val) ? `${val >= 0 ? '+' : ''}${val.toFixed(2)} pp` : 'N/A';

const formatIvPct = (val: number | null | undefined): string => {
  if (!isFiniteNum(val)) return 'N/A';
  // Handle decimal volatility (e.g. 0.165 -> 16.50%) vs already-percent (e.g. 16.5 -> 16.50%)
  const pct = Math.abs(val) <= 3 ? val * 100 : val;
  return `${pct.toFixed(2)}%`;
};

const formatPayoffBound = (val: number | string | null | undefined): string => {
  if (typeof val === 'string' && val.trim()) return val;
  if (typeof val === 'number' && Number.isFinite(val)) return formatCurrency(val, 'INR');
  return 'N/A';
};

interface NormalizedOptionSide {
  oi: number | null;
  volume: number | null;
  iv: number | null;
  delta: number | null;
  gamma: number | null;
  theta: number | null;
  vega: number | null;
  ltp: number | null;
}

interface SplitStrikeRow {
  strike: number;
  expiry: string;
  call: NormalizedOptionSide;
  put: NormalizedOptionSide;
}

const EMPTY_SIDE: NormalizedOptionSide = {
  oi: null,
  volume: null,
  iv: null,
  delta: null,
  gamma: null,
  theta: null,
  vega: null,
  ltp: null,
};

function normalizeQuote(q?: OptionQuoteGreeks | null): NormalizedOptionSide {
  if (!q) return { ...EMPTY_SIDE };
  return {
    oi: isFiniteNum(q.oi) ? q.oi : isFiniteNum(q.open_interest) ? q.open_interest : null,
    volume: isFiniteNum(q.volume) ? q.volume : null,
    iv: isFiniteNum(q.iv) ? q.iv : isFiniteNum(q.implied_volatility) ? q.implied_volatility : null,
    delta: isFiniteNum(q.delta) ? q.delta : null,
    gamma: isFiniteNum(q.gamma) ? q.gamma : null,
    theta: isFiniteNum(q.theta) ? q.theta : null,
    vega: isFiniteNum(q.vega) ? q.vega : null,
    ltp: isFiniteNum(q.ltp)
      ? q.ltp
      : isFiniteNum(q.last_price)
      ? q.last_price
      : isFiniteNum(q.close)
      ? q.close
      : null,
  };
}

function buildSplitChain(
  chainRes: DerivativesChainResponse | null,
  summaryRes: DerivativesSummaryResponse | null,
  selectedExpiry: string
): SplitStrikeRow[] {
  const byStrike = new Map<number, SplitStrikeRow>();

  const rawCalls = Array.isArray(chainRes?.calls) ? chainRes.calls : [];
  const rawPuts = Array.isArray(chainRes?.puts) ? chainRes.puts : [];

  if (rawCalls.length > 0 || rawPuts.length > 0) {
    const defaultExpiry = chainRes?.expiry ?? '';
    for (const row of rawCalls) {
      if (!isFiniteNum(row.strike)) continue;
      const rowExpiry = row.expiry ?? defaultExpiry;
      if (selectedExpiry !== 'ALL' && rowExpiry && rowExpiry !== selectedExpiry) continue;
      const existing = byStrike.get(row.strike) ?? {
        strike: row.strike,
        expiry: rowExpiry,
        call: { ...EMPTY_SIDE },
        put: { ...EMPTY_SIDE },
      };
      existing.call = normalizeQuote(row);
      byStrike.set(row.strike, existing);
    }
    for (const row of rawPuts) {
      if (!isFiniteNum(row.strike)) continue;
      const rowExpiry = row.expiry ?? defaultExpiry;
      if (selectedExpiry !== 'ALL' && rowExpiry && rowExpiry !== selectedExpiry) continue;
      const existing = byStrike.get(row.strike) ?? {
        strike: row.strike,
        expiry: rowExpiry,
        call: { ...EMPTY_SIDE },
        put: { ...EMPTY_SIDE },
      };
      existing.put = normalizeQuote(row);
      byStrike.set(row.strike, existing);
    }
  }

  const rawChainRows: OptionChainStrikeRow[] =
    chainRes?.chain ?? chainRes?.strikes ?? chainRes?.option_chain ?? [];

  for (const row of rawChainRows) {
    if (!isFiniteNum(row.strike)) continue;
    const rowExpiry = row.expiry ?? chainRes?.expiry ?? '';
    if (selectedExpiry !== 'ALL' && rowExpiry && rowExpiry !== selectedExpiry) continue;

    if (row.call || row.put) {
      byStrike.set(row.strike, {
        strike: row.strike,
        expiry: rowExpiry,
        call: normalizeQuote(row.call),
        put: normalizeQuote(row.put),
      });
    } else if (row.option_type) {
      const existing = byStrike.get(row.strike) ?? {
        strike: row.strike,
        expiry: rowExpiry,
        call: { ...EMPTY_SIDE },
        put: { ...EMPTY_SIDE },
      };
      const side = normalizeQuote(row);
      const t = row.option_type.toUpperCase();
      if (t === 'CE' || t === 'CALL') existing.call = side;
      else if (t === 'PE' || t === 'PUT') existing.put = side;
      byStrike.set(row.strike, existing);
    }
  }

  // Fallback to summary option_chain when /chain returned no strike rows
  if (byStrike.size === 0 && summaryRes?.option_chain) {
    for (const row of summaryRes.option_chain as OptionChainRow[]) {
      if (!isFiniteNum(row.strike)) continue;
      if (selectedExpiry !== 'ALL' && row.expiry && row.expiry !== selectedExpiry) continue;
      const existing = byStrike.get(row.strike) ?? {
        strike: row.strike,
        expiry: row.expiry ?? '',
        call: { ...EMPTY_SIDE },
        put: { ...EMPTY_SIDE },
      };
      const side: NormalizedOptionSide = {
        oi: isFiniteNum(row.open_interest) ? row.open_interest : null,
        volume: isFiniteNum(row.volume) ? row.volume : null,
        iv: null,
        delta: null,
        gamma: null,
        theta: null,
        vega: null,
        ltp: isFiniteNum(row.close) ? row.close : null,
      };
      const t = (row.option_type || '').toUpperCase();
      if (t === 'CE' || t === 'CALL') existing.call = side;
      else if (t === 'PE' || t === 'PUT') existing.put = side;
      byStrike.set(row.strike, existing);
    }
  }

  return Array.from(byStrike.values()).sort((a, b) => a.strike - b.strike);
}

interface EditableLeg {
  id: string;
  option_type: 'CE' | 'PE';
  action: 'BUY' | 'SELL';
  strike: number;
  premium: number;
  quantity: number;
  lot_size?: number;
}

type StrategyPresetKey = 'LONG_STRADDLE' | 'BULL_CALL_SPREAD' | 'IRON_CONDOR';

function defaultStepForSpot(spot: number): number {
  if (spot >= 40000) return 200;
  if (spot >= 15000) return 100;
  if (spot >= 2000) return 50;
  return 20;
}

function lookupPremium(
  rows: SplitStrikeRow[],
  targetStrike: number,
  optionType: 'CE' | 'PE',
  fallback: number
): number {
  if (rows.length === 0) return fallback;
  let closest = rows[0];
  let bestDiff = Math.abs(rows[0].strike - targetStrike);
  for (const r of rows) {
    const diff = Math.abs(r.strike - targetStrike);
    if (diff < bestDiff) {
      bestDiff = diff;
      closest = r;
    }
  }
  const ltp = optionType === 'CE' ? closest.call.ltp : closest.put.ltp;
  return isFiniteNum(ltp) && ltp > 0 ? Number(ltp.toFixed(2)) : fallback;
}

function buildPresetLegs(
  preset: StrategyPresetKey,
  spot: number,
  rows: SplitStrikeRow[]
): EditableLeg[] {
  const step = defaultStepForSpot(spot);
  const atm = Math.round(spot / step) * step;

  if (preset === 'LONG_STRADDLE') {
    return [
      {
        id: 'leg-1',
        option_type: 'CE',
        action: 'BUY',
        strike: atm,
        premium: lookupPremium(rows, atm, 'CE', Math.round(step * 1.6)),
        quantity: 1,
        lot_size: 1,
      },
      {
        id: 'leg-2',
        option_type: 'PE',
        action: 'BUY',
        strike: atm,
        premium: lookupPremium(rows, atm, 'PE', Math.round(step * 1.5)),
        quantity: 1,
        lot_size: 1,
      },
    ];
  }

  if (preset === 'BULL_CALL_SPREAD') {
    const upper = atm + step * 2;
    return [
      {
        id: 'leg-1',
        option_type: 'CE',
        action: 'BUY',
        strike: atm,
        premium: lookupPremium(rows, atm, 'CE', Math.round(step * 1.8)),
        quantity: 1,
        lot_size: 1,
      },
      {
        id: 'leg-2',
        option_type: 'CE',
        action: 'SELL',
        strike: upper,
        premium: lookupPremium(rows, upper, 'CE', Math.round(step * 0.7)),
        quantity: 1,
        lot_size: 1,
      },
    ];
  }

  // IRON_CONDOR
  const putShort = atm - step * 2;
  const putLong = atm - step * 4;
  const callShort = atm + step * 2;
  const callLong = atm + step * 4;
  return [
    {
      id: 'leg-1',
      option_type: 'PE',
      action: 'BUY',
      strike: putLong,
      premium: lookupPremium(rows, putLong, 'PE', Math.round(step * 0.35)),
      quantity: 1,
      lot_size: 1,
    },
    {
      id: 'leg-2',
      option_type: 'PE',
      action: 'SELL',
      strike: putShort,
      premium: lookupPremium(rows, putShort, 'PE', Math.round(step * 0.85)),
      quantity: 1,
      lot_size: 1,
    },
    {
      id: 'leg-3',
      option_type: 'CE',
      action: 'SELL',
      strike: callShort,
      premium: lookupPremium(rows, callShort, 'CE', Math.round(step * 0.85)),
      quantity: 1,
      lot_size: 1,
    },
    {
      id: 'leg-4',
      option_type: 'CE',
      action: 'BUY',
      strike: callLong,
      premium: lookupPremium(rows, callLong, 'CE', Math.round(step * 0.35)),
      quantity: 1,
      lot_size: 1,
    },
  ];
}

function DerivativesDeskContent() {
  const isProMode = useUIStore((s) => s?.experienceMode) === 'pro';
  const searchParams = useSearchParams();
  const initialSymbolParam = (searchParams.get('symbol') || 'NIFTY').trim().toUpperCase() || 'NIFTY';

  const [symbolInput, setSymbolInput] = useState<string>(initialSymbolParam);
  const [activeSymbol, setActiveSymbol] = useState<string>(initialSymbolParam);
  const [selectedExpiry, setSelectedExpiry] = useState<string>('ALL');

  const [chainRes, setChainRes] = useState<DerivativesChainResponse | null>(null);
  const [summaryRes, setSummaryRes] = useState<DerivativesSummaryResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  // Option Pricing & Greeks (European BSM vs QuantLib American FD) state
  const [exerciseStyle, setExerciseStyle] = useState<OptionExerciseStyle>('european');
  const [pricerOptionType, setPricerOptionType] = useState<'CE' | 'PE'>('PE');
  const [pricerSpot, setPricerSpot] = useState<number>(24000);
  const [pricerStrike, setPricerStrike] = useState<number>(24000);
  const [pricerTte, setPricerTte] = useState<number>(0.25);
  const [pricerIvPct, setPricerIvPct] = useState<number>(20);
  const [pricerRatePct, setPricerRatePct] = useState<number>(6.5);
  const [pricerDivYieldPct, setPricerDivYieldPct] = useState<number>(0);
  const [pricerLoading, setPricerLoading] = useState<boolean>(false);
  const [pricerError, setPricerError] = useState<string | null>(null);
  const [pricerResult, setPricerResult] = useState<
    | (OptionGreeksResponse & {
        european_price?: number | null;
        early_exercise_premium?: number | null;
        exercise_style?: string;
        engine?: string;
      })
    | null
  >(null);

  // Strategy Payoff Builder state
  const [strategySpot, setStrategySpot] = useState<number>(24000);
  const [activePreset, setActivePreset] = useState<StrategyPresetKey | 'CUSTOM'>('LONG_STRADDLE');
  const [legs, setLegs] = useState<EditableLeg[]>(() => buildPresetLegs('LONG_STRADDLE', 24000, []));
  const [payoffRes, setPayoffRes] = useState<StrategyPayoffResponse | null>(null);
  const [payoffLoading, setPayoffLoading] = useState<boolean>(false);
  const [payoffError, setPayoffError] = useState<string | null>(null);

  const fetchSeqRef = useRef(0);
  const legIdCounterRef = useRef(10);
  const activePresetRef = useRef<StrategyPresetKey | 'CUSTOM'>('LONG_STRADDLE');

  // Sync URL ?symbol= param when navigating via CommandBar
  useEffect(() => {
    const paramSym = searchParams.get('symbol')?.trim().toUpperCase();
    if (paramSym && paramSym !== activeSymbol) {
      setSymbolInput(paramSym);
      setActiveSymbol(paramSym);
    }
  }, [searchParams, activeSymbol]);

  const fetchDerivatives = useCallback(async (sym: string, expiry?: string) => {
    const seq = ++fetchSeqRef.current;
    setLoading(true);
    setError(null);

    const [chainOut, summaryOut] = await Promise.allSettled([
      typeof derivativesApi.getChain === 'function'
        ? derivativesApi.getChain(sym, expiry && expiry !== 'ALL' ? { expiry } : undefined)
        : Promise.resolve(null),
      derivativesApi.getSummary(sym),
    ]);

    if (seq !== fetchSeqRef.current) return;

    const nextChain = chainOut.status === 'fulfilled' ? chainOut.value : null;
    const nextSummary = summaryOut.status === 'fulfilled' ? summaryOut.value : null;

    setChainRes(nextChain);
    setSummaryRes(nextSummary);

    if (!nextChain && !nextSummary) {
      const msg =
        chainOut.status === 'rejected' && chainOut.reason instanceof Error
          ? chainOut.reason.message
          : summaryOut.status === 'rejected' && summaryOut.reason instanceof Error
          ? summaryOut.reason.message
          : `Failed to load derivatives desk for ${sym}.`;
      setError(msg);
    }

    setLoading(false);
  }, []);

  useEffect(() => {
    fetchDerivatives(activeSymbol, selectedExpiry);
  }, [activeSymbol, selectedExpiry, fetchDerivatives]);

  const expiries = useMemo<string[]>(() => {
    const set = new Set<string>();
    for (const e of chainRes?.expiries ?? []) if (e) set.add(e);
    for (const e of summaryRes?.expiries ?? []) if (e) set.add(e);
    if (chainRes?.expiry) set.add(chainRes.expiry);
    return Array.from(set);
  }, [chainRes, summaryRes]);

  const splitRows = useMemo<SplitStrikeRow[]>(
    () => buildSplitChain(chainRes, summaryRes, selectedExpiry),
    [chainRes, summaryRes, selectedExpiry]
  );

  // Resolve spot price (explicit backend spot, else median strike if chain loaded)
  const spotPrice = useMemo<number | null>(() => {
    if (isFiniteNum(chainRes?.spot)) return chainRes.spot;
    if (isFiniteNum(chainRes?.spot_price)) return chainRes.spot_price;
    if (isFiniteNum(chainRes?.underlying_price)) return chainRes.underlying_price;
    if (splitRows.length > 0) {
      return splitRows[Math.floor(splitRows.length / 2)].strike;
    }
    return null;
  }, [chainRes, splitRows]);

  // Keep strategy builder and option pricer spot aligned when new symbol loads
  useEffect(() => {
    if (isFiniteNum(spotPrice) && spotPrice > 0) {
      setStrategySpot(spotPrice);
      setPricerSpot(spotPrice);
      const step = defaultStepForSpot(spotPrice);
      setPricerStrike(Math.round(spotPrice / step) * step);
      const currentPreset = activePresetRef.current;
      if (currentPreset !== 'CUSTOM') {
        setLegs(buildPresetLegs(currentPreset, spotPrice, splitRows));
      }
    }
  }, [spotPrice, activeSymbol]); // eslint-disable-line react-hooks/exhaustive-deps

  // Compute aggregate PCR (OI & Volume) and Max Pain with null-safe fallbacks
  const kpis = useMemo(() => {
    const callOiSum = splitRows.reduce((acc, r) => acc + (r.call.oi ?? 0), 0);
    const putOiSum = splitRows.reduce((acc, r) => acc + (r.put.oi ?? 0), 0);
    const callVolSum = splitRows.reduce((acc, r) => acc + (r.call.volume ?? 0), 0);
    const putVolSum = splitRows.reduce((acc, r) => acc + (r.put.volume ?? 0), 0);

    const totalCallOi = isFiniteNum(chainRes?.total_call_oi)
      ? chainRes.total_call_oi
      : isFiniteNum(summaryRes?.total_call_oi)
      ? summaryRes.total_call_oi
      : splitRows.some((r) => isFiniteNum(r.call.oi))
      ? callOiSum
      : null;

    const totalPutOi = isFiniteNum(chainRes?.total_put_oi)
      ? chainRes.total_put_oi
      : isFiniteNum(summaryRes?.total_put_oi)
      ? summaryRes.total_put_oi
      : splitRows.some((r) => isFiniteNum(r.put.oi))
      ? putOiSum
      : null;

    const pcrOi = isFiniteNum(chainRes?.pcr_oi)
      ? chainRes.pcr_oi
      : isFiniteNum(summaryRes?.pcr_oi)
      ? summaryRes.pcr_oi
      : isFiniteNum(totalCallOi) && totalCallOi > 0 && isFiniteNum(totalPutOi)
      ? totalPutOi / totalCallOi
      : null;

    const pcrVolume = isFiniteNum(chainRes?.pcr_volume)
      ? chainRes.pcr_volume
      : callVolSum > 0 && splitRows.some((r) => isFiniteNum(r.put.volume))
      ? putVolSum / callVolSum
      : null;

    const maxPain = isFiniteNum(chainRes?.max_pain)
      ? chainRes.max_pain
      : isFiniteNum(chainRes?.max_pain_strike)
      ? chainRes.max_pain_strike
      : isFiniteNum(summaryRes?.max_pain_strike)
      ? summaryRes.max_pain_strike
      : null;

    return { totalCallOi, totalPutOi, pcrOi, pcrVolume, maxPain };
  }, [chainRes, summaryRes, splitRows]);

  const atmStrike = useMemo<number | null>(() => {
    if (!isFiniteNum(spotPrice) || splitRows.length === 0) return null;
    let best = splitRows[0].strike;
    let bestDiff = Math.abs(best - spotPrice);
    for (const r of splitRows) {
      const diff = Math.abs(r.strike - spotPrice);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = r.strike;
      }
    }
    return best;
  }, [spotPrice, splitRows]);

  // EOD IV Smile & Put-Call Skew derived from loaded option chain
  const ivSmileAnalysis = useMemo(() => {
    const points = splitRows
      .map((row) => {
        const callIv = toIvPctNumber(row.call.iv);
        const putIv = toIvPctNumber(row.put.iv);
        if (callIv === null && putIv === null) return null;
        return {
          strike: row.strike,
          callIv: callIv !== null ? Number(callIv.toFixed(2)) : null,
          putIv: putIv !== null ? Number(putIv.toFixed(2)) : null,
        };
      })
      .filter((pt): pt is { strike: number; callIv: number | null; putIv: number | null } => pt !== null);

    const atmRow = atmStrike !== null ? splitRows.find((r) => r.strike === atmStrike) : undefined;
    const atmCallIv = atmRow ? toIvPctNumber(atmRow.call.iv) : null;
    const atmPutIv = atmRow ? toIvPctNumber(atmRow.put.iv) : null;
    const atmSkew =
      atmPutIv !== null && atmCallIv !== null ? atmPutIv - atmCallIv : null;

    // Wing skew: deepest OTM Put IV (strike < spot) minus deepest OTM Call IV (strike > spot)
    let otmPutIv: number | null = null;
    let otmCallIv: number | null = null;
    if (isFiniteNum(spotPrice)) {
      const otmPuts = points.filter((p) => p.strike < spotPrice && p.putIv !== null);
      const otmCalls = points.filter((p) => p.strike > spotPrice && p.callIv !== null);
      if (otmPuts.length > 0) otmPutIv = otmPuts[0].putIv;
      if (otmCalls.length > 0) otmCallIv = otmCalls[otmCalls.length - 1].callIv;
    }
    const wingSkew =
      otmPutIv !== null && otmCallIv !== null ? otmPutIv - otmCallIv : null;

    return {
      points,
      atmCallIv,
      atmPutIv,
      atmSkew,
      wingSkew,
    };
  }, [splitRows, atmStrike, spotPrice]);

  const handleSymbolSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = symbolInput.trim().toUpperCase();
    if (!cleaned) return;
    setSelectedExpiry('ALL');
    if (cleaned === activeSymbol) {
      fetchDerivatives(cleaned, 'ALL');
    } else {
      setActiveSymbol(cleaned);
    }
  };

  const applyPreset = (preset: StrategyPresetKey) => {
    activePresetRef.current = preset;
    setActivePreset(preset);
    const nextLegs = buildPresetLegs(preset, strategySpot, splitRows);
    setLegs(nextLegs);
    setPayoffRes(null);
    setPayoffError(null);
  };

  const addCustomLeg = () => {
    const id = `leg-${++legIdCounterRef.current}`;
    activePresetRef.current = 'CUSTOM';
    setActivePreset('CUSTOM');
    setLegs((prev) => [
      ...prev,
      {
        id,
        option_type: 'CE',
        action: 'BUY',
        strike: atmStrike ?? strategySpot,
        premium: 100,
        quantity: 1,
        lot_size: 1,
      },
    ]);
  };

  const addLegFromChain = (strike: number, optionType: 'CE' | 'PE', ltp: number | null) => {
    const id = `leg-${++legIdCounterRef.current}`;
    activePresetRef.current = 'CUSTOM';
    setActivePreset('CUSTOM');
    setLegs((prev) => [
      ...prev,
      {
        id,
        option_type: optionType,
        action: 'BUY',
        strike,
        premium: isFiniteNum(ltp) ? Number(ltp.toFixed(2)) : 0,
        quantity: 1,
        lot_size: 1,
      },
    ]);
  };

  const updateLeg = <K extends keyof EditableLeg>(id: string, field: K, value: EditableLeg[K]) => {
    activePresetRef.current = 'CUSTOM';
    setActivePreset('CUSTOM');
    setLegs((prev) => prev.map((leg) => (leg.id === id ? { ...leg, [field]: value } : leg)));
  };

  const removeLeg = (id: string) => {
    activePresetRef.current = 'CUSTOM';
    setActivePreset('CUSTOM');
    setLegs((prev) => prev.filter((leg) => leg.id !== id));
  };

  const runOptionPricing = useCallback(async () => {
    if (!Number.isFinite(pricerSpot) || pricerSpot <= 0 || !Number.isFinite(pricerStrike) || pricerStrike <= 0) {
      setPricerError('Spot and Strike must be positive numbers.');
      return;
    }
    setPricerLoading(true);
    setPricerError(null);
    try {
      const common = {
        spot: pricerSpot,
        strike: pricerStrike,
        time_to_expiry: Math.max(0.001, pricerTte),
        risk_free_rate: pricerRatePct / 100,
        volatility: Math.max(0.0001, pricerIvPct / 100),
        option_type: pricerOptionType,
        dividend_yield: Math.max(0, pricerDivYieldPct / 100),
      };
      if (exerciseStyle === 'american') {
        const qlRes: QuantlibOptionPriceResponse = await derivativesApi.priceQuantlibOption({
          ...common,
          exercise_style: 'american',
        });
        setPricerResult(qlRes);
      } else {
        const bsmRes = await derivativesApi.calculateGreeks(common);
        setPricerResult({
          ...bsmRes,
          european_price: bsmRes.price,
          early_exercise_premium: null,
          exercise_style: 'european',
          engine: 'BSM',
        });
      }
    } catch (err) {
      setPricerResult(null);
      setPricerError(
        err instanceof Error && err.message
          ? err.message
          : 'Failed to price option contract.'
      );
    } finally {
      setPricerLoading(false);
    }
  }, [
    exerciseStyle,
    pricerOptionType,
    pricerSpot,
    pricerStrike,
    pricerTte,
    pricerIvPct,
    pricerRatePct,
    pricerDivYieldPct,
  ]);

  const runPayoffCalculation = useCallback(async () => {
    if (legs.length === 0) {
      setPayoffError('Add at least one option leg to compute strategy payoff.');
      return;
    }
    setPayoffLoading(true);
    setPayoffError(null);
    try {
      const result = await derivativesApi.calculatePayoff({
        symbol: activeSymbol,
        spot: strategySpot,
        legs: legs.map(({ option_type, action, strike, premium, quantity, lot_size }) => ({
          option_type,
          side: action === 'SELL' ? 'short' : 'long',
          strike,
          premium,
          quantity,
          lot_size: lot_size ?? 1,
        })),
        spot_range_pct: 0.15,
        points: 61,
      });
      setPayoffRes(result);
    } catch (err) {
      setPayoffRes(null);
      setPayoffError(
        err instanceof Error && err.message
          ? err.message
          : 'Failed to calculate strategy payoff from backend.'
      );
    } finally {
      setPayoffLoading(false);
    }
  }, [activeSymbol, strategySpot, legs]);

  const payoffChartData = useMemo(() => {
    if (
      Array.isArray(payoffRes?.spot_grid) &&
      Array.isArray(payoffRes?.expiry_payoff) &&
      payoffRes.spot_grid.length > 0 &&
      payoffRes.spot_grid.length === payoffRes.expiry_payoff.length
    ) {
      const zipped: { price: number; pnl: number }[] = [];
      for (let i = 0; i < payoffRes.spot_grid.length; i++) {
        const price = payoffRes.spot_grid[i];
        const pnl = payoffRes.expiry_payoff[i];
        if (isFiniteNum(price) && isFiniteNum(pnl)) {
          zipped.push({ price, pnl });
        }
      }
      return zipped;
    }

    const rawCandidate = Array.isArray(payoffRes?.payoff_curve)
      ? payoffRes.payoff_curve
      : Array.isArray(payoffRes?.curve)
      ? payoffRes.curve
      : Array.isArray(payoffRes?.points)
      ? payoffRes.points
      : [];
    return rawCandidate
      .map((pt) => {
        const price = isFiniteNum(pt.spot)
          ? pt.spot
          : isFiniteNum(pt.underlying_price)
          ? pt.underlying_price
          : isFiniteNum(pt.price)
          ? pt.price
          : null;
        const pnl = isFiniteNum(pt.pnl) ? pt.pnl : isFiniteNum(pt.payoff) ? pt.payoff : null;
        if (price === null || pnl === null) return null;
        return { price, pnl };
      })
      .filter((pt): pt is { price: number; pnl: number } => pt !== null);
  }, [payoffRes]);

  const handleExportCsv = () => {
    const flatRows = splitRows.map((row) => ({
      symbol: activeSymbol,
      expiry: row.expiry || selectedExpiry,
      call_oi: row.call.oi,
      call_iv_pct: isFiniteNum(row.call.iv)
        ? Number((Math.abs(row.call.iv) <= 3 ? row.call.iv * 100 : row.call.iv).toFixed(2))
        : null,
      call_delta: row.call.delta,
      call_gamma: row.call.gamma,
      call_theta: row.call.theta,
      call_vega: row.call.vega,
      call_ltp: row.call.ltp,
      strike: row.strike,
      put_ltp: row.put.ltp,
      put_vega: row.put.vega,
      put_theta: row.put.theta,
      put_gamma: row.put.gamma,
      put_delta: row.put.delta,
      put_iv_pct: isFiniteNum(row.put.iv)
        ? Number((Math.abs(row.put.iv) <= 3 ? row.put.iv * 100 : row.put.iv).toFixed(2))
        : null,
      put_oi: row.put.oi,
    }));

    exportToCsv(`${activeSymbol.toLowerCase()}_option_chain.csv`, flatRows, [
      { key: 'symbol', label: 'Symbol' },
      { key: 'expiry', label: 'Expiry' },
      { key: 'call_oi', label: 'Call OI' },
      { key: 'call_iv_pct', label: 'Call IV%' },
      { key: 'call_delta', label: 'Call Delta' },
      { key: 'call_gamma', label: 'Call Gamma' },
      { key: 'call_theta', label: 'Call Theta' },
      { key: 'call_vega', label: 'Call Vega' },
      { key: 'call_ltp', label: 'Call LTP (INR)' },
      { key: 'strike', label: 'Strike (INR)' },
      { key: 'put_ltp', label: 'Put LTP (INR)' },
      { key: 'put_vega', label: 'Put Vega' },
      { key: 'put_theta', label: 'Put Theta' },
      { key: 'put_gamma', label: 'Put Gamma' },
      { key: 'put_delta', label: 'Put Delta' },
      { key: 'put_iv_pct', label: 'Put IV%' },
      { key: 'put_oi', label: 'Put OI' },
    ]);
  };

  const handlePrintTearSheet = () => {
    printTearSheet(
      `${activeSymbol} — Options & Derivatives Tear-Sheet (OMON)`,
      [
        {
          heading: 'Key Positioning Metrics',
          metrics: [
            { label: 'Spot / Underlying', value: formatInr(spotPrice) },
            { label: 'PCR (OI)', value: formatRatio(kpis.pcrOi) },
            { label: 'PCR (Volume)', value: formatRatio(kpis.pcrVolume) },
            { label: 'Max Pain Strike', value: formatInr(kpis.maxPain) },
          ],
        },
        {
          heading: `Option Chain Snapshot (${splitRows.length} Strikes)`,
          table: {
            headers: [
              'Call OI',
              'Call IV%',
              'Call Delta',
              'Call LTP',
              'Strike',
              'Put LTP',
              'Put Delta',
              'Put IV%',
              'Put OI',
            ],
            rightAlignColumns: [0, 1, 2, 3, 4, 5, 6, 7, 8],
            rows: splitRows.slice(0, 30).map((r) => [
              formatInt(r.call.oi),
              formatIvPct(r.call.iv),
              formatRatio(r.call.delta, 3),
              formatInr(r.call.ltp),
              formatInr(r.strike),
              formatInr(r.put.ltp),
              formatRatio(r.put.delta, 3),
              formatIvPct(r.put.iv),
              formatInt(r.put.oi),
            ]),
          },
        },
      ],
      {
        subtitle: `Expiry: ${selectedExpiry}`,
        asOf: chainRes?.as_of ?? summaryRes?.as_of ?? undefined,
      }
    );
  };

  const asOfLabel = chainRes?.as_of ?? summaryRes?.as_of ?? 'N/A';

  return (
    <div className="min-h-screen bg-slate-50 dark:bg-slate-950 text-slate-900 dark:text-slate-100 p-4 lg:p-6 space-y-6 rounded-xl">
      {/* Terminal Header */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 bg-white/95 dark:bg-slate-900/90 border border-slate-200 dark:border-slate-800 p-4 rounded-xl shadow-lg">
        <div className="flex items-center gap-3">
          <div className="p-2.5 bg-amber-500/15 text-amber-400 rounded-lg border border-amber-500/30">
            <Activity className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-slate-900 dark:text-white flex flex-wrap items-center gap-2">
              <span>{activeSymbol} Options &amp; Derivatives Desk</span>
              <span className="px-2 py-0.5 text-xs font-mono font-bold bg-amber-50 dark:bg-amber-500/15 text-amber-800 dark:text-amber-300 border border-amber-300 dark:border-amber-500/40 rounded">
                OMON
              </span>
            </h1>
            <p className="text-xs text-slate-400">
              Split Call/Put Option Chain, Black-Scholes Greeks, PCR, Max Pain &amp; Multi-Leg Payoff Builder · As of {asOfLabel}
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={handleExportCsv}
            disabled={splitRows.length === 0}
            data-testid="export-chain-csv"
            className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-40"
          >
            <Download className="w-3.5 h-3.5 text-emerald-400" />
            <span>Export CSV</span>
          </button>
          <button
            type="button"
            onClick={handlePrintTearSheet}
            disabled={splitRows.length === 0}
            className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-40"
          >
            <Printer className="w-3.5 h-3.5 text-blue-400" />
            <span>Tear-Sheet PDF</span>
          </button>
          <button
            type="button"
            onClick={() => fetchDerivatives(activeSymbol, selectedExpiry)}
            disabled={loading}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 bg-amber-50 dark:bg-amber-500/20 hover:bg-amber-100 dark:hover:bg-amber-500/30 text-amber-800 dark:text-amber-300 border border-amber-300 dark:border-amber-500/40 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span>Refresh</span>
          </button>
        </div>
      </div>

      {/* Symbol & Expiry Control Bar */}
      <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-4 flex flex-col xl:flex-row xl:items-end justify-between gap-4">
        <div className="flex flex-wrap items-center gap-2">
          {PRESET_SYMBOLS.map((sym) => (
            <button
              key={sym}
              type="button"
              onClick={() => {
                setSymbolInput(sym);
                setSelectedExpiry('ALL');
                setActiveSymbol(sym);
              }}
              className={`px-3 py-1.5 text-xs font-mono font-bold rounded-lg border transition-colors ${
                activeSymbol === sym
                  ? 'bg-amber-500 text-slate-950 border-amber-400'
                  : 'bg-slate-50 dark:bg-slate-950 text-slate-700 dark:text-slate-300 border-slate-300 dark:border-slate-700 hover:border-amber-500/50 hover:text-amber-200'
              }`}
            >
              {sym}
            </button>
          ))}
        </div>

        <form onSubmit={handleSymbolSubmit} className="flex flex-wrap items-end gap-3">
          <div>
            <label
              htmlFor="omon-symbol-input"
              className="block text-[11px] font-mono uppercase tracking-wider text-slate-400 mb-1"
            >
              Custom Underlying
            </label>
            <input
              id="omon-symbol-input"
              type="text"
              value={symbolInput}
              onChange={(e) => setSymbolInput(e.target.value)}
              placeholder="e.g. INFY, SBIN"
              className="px-3 py-1.5 text-xs font-mono uppercase rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-amber-500 w-36"
            />
          </div>

          <div>
            <label
              htmlFor="omon-expiry-select"
              className="block text-[11px] font-mono uppercase tracking-wider text-slate-400 mb-1"
            >
              Expiry
            </label>
            <select
              id="omon-expiry-select"
              value={selectedExpiry}
              onChange={(e) => setSelectedExpiry(e.target.value)}
              className="px-3 py-1.5 text-xs font-mono rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white focus:outline-none focus:border-amber-500"
            >
              <option value="ALL">All / Nearest Expiry</option>
              {expiries.map((exp) => (
                <option key={exp} value={exp}>
                  {exp}
                </option>
              ))}
            </select>
          </div>

          <button
            type="submit"
            disabled={loading}
            className="px-4 py-1.5 text-xs font-mono font-bold rounded-lg bg-blue-600 hover:bg-blue-500 text-white disabled:opacity-50 transition-colors"
          >
            LOAD &lt;GO&gt;
          </button>
        </form>
      </div>

      {/* Error Banner */}
      {error && (
        <div
          data-testid="derivatives-error"
          className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-4 rounded-xl flex flex-wrap items-center justify-between gap-3 text-xs"
        >
          <div className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
            <span>{error}</span>
          </div>
          <button
            type="button"
            onClick={() => fetchDerivatives(activeSymbol, selectedExpiry)}
            className="px-3 py-1 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 rounded font-semibold"
          >
            Retry
          </button>
        </div>
      )}

      {/* Decision Clarity: Market Positioning Takeaway Strip */}
      {(isFiniteNum(kpis.pcrOi) || isFiniteNum(kpis.maxPain)) && (
        <div className="bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-800/50 rounded-xl p-4 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs">
          <div className="text-amber-950 dark:text-amber-100 space-y-0.5 tabular-nums">
            <div className="font-bold text-amber-800 dark:text-amber-300">
              Market Positioning Takeaway ({activeSymbol})
            </div>
            <p>
              {isFiniteNum(kpis.pcrOi)
                ? `PCR (OI) is ${kpis.pcrOi.toFixed(2)} (${kpis.pcrOi > 1.2 ? 'heavy put writing / defensive support' : kpis.pcrOi < 0.7 ? 'call overhang / cautious positioning' : 'balanced OI positioning'})`
                : 'PCR (OI) unavailable'}
              {isFiniteNum(kpis.maxPain) && isFiniteNum(spotPrice) && spotPrice > 0
                ? ` · Max Pain at ${formatInr(kpis.maxPain)} (${(((kpis.maxPain - spotPrice) / spotPrice) * 100 >= 0 ? '+' : '')}${(((kpis.maxPain - spotPrice) / spotPrice) * 100).toFixed(2)}% vs Spot)`
                : ''}
              .
              {!isProMode && ' Switch to Pro Mode for expanded BSM/QuantLib FD Pricer & Multi-Leg Payoff Builder.'}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <Link
              href="/dashboard/stress-testing"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 text-white font-semibold transition-colors"
            >
              <span>Compare vs Stress Shocks</span>
            </Link>
            <Link
              href="/dashboard/action-center"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-semibold transition-colors"
            >
              <span>Open Action Center</span>
            </Link>
          </div>
        </div>
      )}

      {/* KPI Strip: Spot, PCR (OI), PCR (Volume), Max Pain, Total Call/Put OI */}
      <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
          <div className="text-[11px] font-mono uppercase text-slate-400">Spot / Underlying</div>
          <div className="text-base font-bold font-mono tabular-nums text-amber-700 dark:text-amber-300 mt-1">
            {loading ? '...' : formatInr(spotPrice)}
          </div>
        </div>
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
          <div className="text-[11px] font-mono uppercase text-slate-500 dark:text-slate-400 flex items-center gap-1">PCR (OI)<MetricHelp metricKey="pcr_max_pain" /></div>
          <div className="text-base font-bold font-mono text-slate-900 dark:text-white mt-1">
            {loading ? '...' : formatRatio(kpis.pcrOi)}
          </div>
        </div>
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
          <div className="text-[11px] font-mono uppercase text-slate-400">PCR (Volume)</div>
          <div className="text-base font-bold font-mono tabular-nums text-cyan-700 dark:text-cyan-300 mt-1">
            {loading ? '...' : formatRatio(kpis.pcrVolume)}
          </div>
        </div>
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
          <div className="text-[11px] font-mono uppercase text-slate-400">Max Pain Strike</div>
          <div className="text-base font-bold font-mono text-emerald-400 mt-1">
            {loading ? '...' : formatInr(kpis.maxPain)}
          </div>
        </div>
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
          <div className="text-[11px] font-mono uppercase text-slate-400">Total Call OI</div>
          <div className="text-base font-bold font-mono tabular-nums text-emerald-700 dark:text-emerald-300 mt-1">
            {loading ? '...' : formatInt(kpis.totalCallOi)}
          </div>
        </div>
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-3.5">
          <div className="text-[11px] font-mono uppercase text-slate-400">Total Put OI</div>
          <div className="text-base font-bold font-mono tabular-nums text-rose-700 dark:text-rose-300 mt-1">
            {loading ? '...' : formatInt(kpis.totalPutOi)}
          </div>
        </div>
      </div>

      {/* Split Call / Strike / Put Option Chain Table */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl shadow-lg overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/95">
          <div>
            <h2 className="text-sm font-bold uppercase tracking-wider text-slate-900 dark:text-white">
              Split Option Chain — {activeSymbol}
            </h2>
            <p className="text-[11px] text-slate-400">
              ITM Calls (green tint) &amp; ITM Puts (rose tint) relative to spot · Click any LTP to append leg to Strategy Builder
            </p>
          </div>
          <span className="text-xs font-mono text-slate-400">
            {splitRows.length} Strikes
          </span>
        </div>

        <div className="overflow-x-auto max-h-[520px]">
          <table className="w-full text-[11px] font-mono tabular-nums border-collapse">
            <thead className="sticky top-0 z-10 bg-slate-50 dark:bg-slate-950 border-b border-slate-200 dark:border-slate-800">
              <tr>
                <th colSpan={7} className="py-1.5 px-2 text-center text-emerald-400 border-r border-slate-200 dark:border-slate-800 uppercase tracking-widest">
                  Calls (CE)
                </th>
                <th className="py-1.5 px-2 text-center text-amber-400 border-r border-slate-200 dark:border-slate-800 uppercase tracking-widest">
                  Strike
                </th>
                <th colSpan={7} className="py-1.5 px-2 text-center text-rose-400 uppercase tracking-widest">
                  Puts (PE)
                </th>
              </tr>
              <tr className="text-slate-400 border-t border-slate-200 dark:border-slate-800/80">
                <th className="py-2 px-2 text-right">OI</th>
                <th className="py-2 px-2 text-right">IV%</th>
                <th className="py-2 px-2 text-right">Delta</th>
                <th className="py-2 px-2 text-right">Gamma</th>
                <th className="py-2 px-2 text-right">Theta</th>
                <th className="py-2 px-2 text-right">Vega</th>
                <th className="py-2 px-2 text-right border-r border-slate-200 dark:border-slate-800">LTP</th>
                <th className="py-2 px-3 text-center bg-white dark:bg-slate-900 border-r border-slate-200 dark:border-slate-800 text-amber-700 dark:text-amber-300">
                  INR
                </th>
                <th className="py-2 px-2 text-right">LTP</th>
                <th className="py-2 px-2 text-right">Vega</th>
                <th className="py-2 px-2 text-right">Theta</th>
                <th className="py-2 px-2 text-right">Gamma</th>
                <th className="py-2 px-2 text-right">Delta</th>
                <th className="py-2 px-2 text-right">IV%</th>
                <th className="py-2 px-2 text-right">OI</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800/70">
              {loading ? (
                <tr>
                  <td colSpan={15} className="py-10 text-center text-slate-400">
                    Loading {activeSymbol} option chain...
                  </td>
                </tr>
              ) : splitRows.length === 0 ? (
                <tr>
                  <td colSpan={15} className="py-10 text-center text-slate-400">
                    No option chain records returned for {activeSymbol}. Sync F&amp;O data or try another symbol.
                  </td>
                </tr>
              ) : (
                splitRows.map((row) => {
                  const isCallItm = isFiniteNum(spotPrice) && row.strike < spotPrice;
                  const isPutItm = isFiniteNum(spotPrice) && row.strike > spotPrice;
                  const isAtm = atmStrike === row.strike;
                  const callBg = isCallItm ? 'bg-emerald-50/70 dark:bg-emerald-950/35' : '';
                  const putBg = isPutItm ? 'bg-rose-50/70 dark:bg-rose-950/35' : '';

                  return (
                    <tr
                      key={`${row.strike}-${row.expiry}`}
                      className={`hover:bg-slate-100 dark:hover:bg-slate-800/50 transition-colors ${
                        isAtm ? 'ring-1 ring-inset ring-amber-500/60' : ''
                      }`}
                    >
                      <td className={`py-1.5 px-2 text-right text-slate-700 dark:text-slate-300 ${callBg}`}>
                        {formatInt(row.call.oi)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-700 dark:text-slate-300 ${callBg}`}>
                        {formatIvPct(row.call.iv)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-emerald-700 dark:text-emerald-300 ${callBg}`}>
                        {formatRatio(row.call.delta, 3)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-400 ${callBg}`}>
                        {formatRatio(row.call.gamma, 4)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-rose-700 dark:text-rose-300 ${callBg}`}>
                        {formatRatio(row.call.theta, 2)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-700 dark:text-slate-300 ${callBg}`}>
                        {formatRatio(row.call.vega, 2)}
                      </td>
                      <td className={`py-1.5 px-2 text-right border-r border-slate-200 dark:border-slate-800 ${callBg}`}>
                        <button
                          type="button"
                          onClick={() => addLegFromChain(row.strike, 'CE', row.call.ltp)}
                          title="Add Call leg to Payoff Builder"
                          className="font-semibold text-emerald-700 dark:text-emerald-300 hover:underline"
                        >
                          {formatInr(row.call.ltp)}
                        </button>
                      </td>

                      {/* Center Strike */}
                      <td
                        className={`py-1.5 px-3 text-center font-bold border-r border-slate-200 dark:border-slate-800 ${
                          isAtm
                            ? 'bg-amber-100 dark:bg-amber-500/20 text-amber-800 dark:text-amber-300'
                            : 'bg-slate-50/90 dark:bg-slate-950/80 text-slate-900 dark:text-white'
                        }`}
                      >
                        {formatInr(row.strike)}
                      </td>

                      {/* Put Side */}
                      <td className={`py-1.5 px-2 text-right ${putBg}`}>
                        <button
                          type="button"
                          onClick={() => addLegFromChain(row.strike, 'PE', row.put.ltp)}
                          title="Add Put leg to Payoff Builder"
                          className="font-semibold text-rose-700 dark:text-rose-300 hover:underline"
                        >
                          {formatInr(row.put.ltp)}
                        </button>
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-700 dark:text-slate-300 ${putBg}`}>
                        {formatRatio(row.put.vega, 2)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-rose-700 dark:text-rose-300 ${putBg}`}>
                        {formatRatio(row.put.theta, 2)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-400 ${putBg}`}>
                        {formatRatio(row.put.gamma, 4)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-rose-700 dark:text-rose-300 ${putBg}`}>
                        {formatRatio(row.put.delta, 3)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-700 dark:text-slate-300 ${putBg}`}>
                        {formatIvPct(row.put.iv)}
                      </td>
                      <td className={`py-1.5 px-2 text-right text-slate-700 dark:text-slate-300 ${putBg}`}>
                        {formatInt(row.put.oi)}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* EOD IV Smile & Put-Call Skew Card */}
      <section
        data-testid="iv-smile-card"
        className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 dark:border-slate-800 pb-3">
          <div>
            <h2 className="text-sm font-bold text-slate-900 dark:text-white uppercase tracking-wider">
              EOD IV Smile &amp; Put-Call Skew
            </h2>
            <p className="text-xs text-slate-400">
              Implied volatility term across strikes for {activeSymbol} ({selectedExpiry === 'ALL' ? 'Nearest Expiry' : selectedExpiry})
            </p>
          </div>
          <span className="text-xs font-mono text-slate-400">
            {ivSmileAnalysis.points.length} IV Strikes
          </span>
        </div>

        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
            <div className="text-[11px] font-mono uppercase text-slate-400">ATM Call IV</div>
            <div data-testid="iv-smile-atm-call" className="text-base font-bold font-mono tabular-nums text-emerald-700 dark:text-emerald-300 mt-1">
              {loading ? '...' : formatIvCardPct(ivSmileAnalysis.atmCallIv)}
            </div>
          </div>
          <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
            <div className="text-[11px] font-mono uppercase text-slate-400">ATM Put IV</div>
            <div data-testid="iv-smile-atm-put" className="text-base font-bold font-mono tabular-nums text-rose-700 dark:text-rose-300 mt-1">
              {loading ? '...' : formatIvCardPct(ivSmileAnalysis.atmPutIv)}
            </div>
          </div>
          <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
            <div className="text-[11px] font-mono uppercase text-slate-400">ATM Put-Call Skew</div>
            <div data-testid="iv-smile-atm-skew" className="text-base font-bold font-mono tabular-nums text-amber-700 dark:text-amber-300 mt-1">
              {loading ? '...' : formatSkewPp(ivSmileAnalysis.atmSkew)}
            </div>
          </div>
          <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
            <div className="text-[11px] font-mono uppercase text-slate-400">Wing Skew (OTM P-C)</div>
            <div data-testid="iv-smile-wing-skew" className="text-base font-bold font-mono tabular-nums text-cyan-700 dark:text-cyan-300 mt-1">
              {loading ? '...' : formatSkewPp(ivSmileAnalysis.wingSkew)}
            </div>
          </div>
        </div>

        {ivSmileAnalysis.points.length >= 2 ? (
          <div
            data-testid="iv-smile-chart"
            className="h-56 w-full bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg p-3"
          >
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={ivSmileAnalysis.points} margin={{ top: 8, right: 16, left: 8, bottom: 0 }}>
                <defs>
                  <linearGradient id="callIvGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor="#10b981" stopOpacity={0.25} />
                    <stop offset="95%" stopColor="#10b981" stopOpacity={0.02} />
                  </linearGradient>
                  <linearGradient id="putIvGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor="#f43f5e" stopOpacity={0.25} />
                    <stop offset="95%" stopColor="#f43f5e" stopOpacity={0.02} />
                  </linearGradient>
                </defs>
                <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} className="text-slate-400 dark:text-slate-700" />
                <XAxis
                  dataKey="strike"
                  stroke="#64748b"
                  tick={{ fontSize: 11 }}
                  tickFormatter={(v: number) => (Number.isFinite(v) ? `₹${Math.round(v).toLocaleString('en-IN')}` : 'N/A')}
                />
                <YAxis
                  stroke="#64748b"
                  tick={{ fontSize: 11 }}
                  tickFormatter={(v: number) => (Number.isFinite(v) ? `${v.toFixed(0)}%` : 'N/A')}
                />
                {isFiniteNum(spotPrice) && spotPrice > 0 && (
                  <ReferenceLine x={spotPrice} stroke="#f59e0b" strokeDasharray="3 3" />
                )}
                <Tooltip content={<DerivativesChartTooltip mode="iv" />} />
                <Area
                  type="monotone"
                  dataKey="callIv"
                  stroke="#10b981"
                  strokeWidth={2}
                  fill="url(#callIvGrad)"
                  connectNulls
                  isAnimationActive={false}
                />
                <Area
                  type="monotone"
                  dataKey="putIv"
                  stroke="#f43f5e"
                  strokeWidth={2}
                  fill="url(#putIvGrad)"
                  connectNulls
                  isAnimationActive={false}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        ) : (
          <div
            data-testid="iv-smile-empty"
            className="bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg p-4 text-xs text-slate-400 font-mono"
          >
            Insufficient strikes with implied volatility to plot an IV smile curve (need at least 2 strikes with IV data).
          </div>
        )}
      </section>

      {/* Option Pricing & Greeks Panel (European BSM vs QuantLib American FD) */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-bold text-slate-900 dark:text-white uppercase tracking-wider">
                Option Pricing &amp; Greeks
              </h2>
              <MetricHelp metricKey="option_greeks" />
              <MetricHelp metricKey="american_early_exercise" />
            </div>
            <p className="text-xs text-slate-400">
              Price European contracts via closed-form BSM or American contracts via QuantLib finite-difference grid
            </p>
          </div>

          <div
            data-testid="exercise-style-control"
            role="group"
            aria-label="Exercise Style"
            className="inline-flex rounded-lg border border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 p-0.5"
          >
            {(
              [
                { id: 'european', label: 'European BSM' },
                { id: 'american', label: 'American FD (QuantLib)' },
              ] as const
            ).map((opt) => (
              <button
                key={opt.id}
                type="button"
                aria-pressed={exerciseStyle === opt.id}
                onClick={() => {
                  setExerciseStyle(opt.id);
                  setPricerError(null);
                }}
                className={`px-3 py-1.5 text-xs font-mono font-semibold rounded-md transition-colors ${
                  exerciseStyle === opt.id
                    ? 'bg-amber-500 text-slate-950'
                    : 'text-slate-700 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-3 items-end text-xs font-mono">
          <div>
            <label htmlFor="pricer-type" className="block text-[11px] uppercase text-slate-400 mb-1">
              Type
            </label>
            <select
              id="pricer-type"
              value={pricerOptionType}
              onChange={(e) => setPricerOptionType(e.target.value as 'CE' | 'PE')}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            >
              <option value="CE">CE (Call)</option>
              <option value="PE">PE (Put)</option>
            </select>
          </div>
          <div>
            <label htmlFor="pricer-spot" className="block text-[11px] uppercase text-slate-400 mb-1">
              Spot (INR)
            </label>
            <input
              id="pricer-spot"
              type="number"
              step="any"
              value={pricerSpot}
              onChange={(e) => setPricerSpot(Number(e.target.value) || 0)}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            />
          </div>
          <div>
            <label htmlFor="pricer-strike" className="block text-[11px] uppercase text-slate-400 mb-1">
              Strike (INR)
            </label>
            <input
              id="pricer-strike"
              type="number"
              step="any"
              value={pricerStrike}
              onChange={(e) => setPricerStrike(Number(e.target.value) || 0)}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            />
          </div>
          <div>
            <label htmlFor="pricer-tte" className="block text-[11px] uppercase text-slate-400 mb-1">
              Expiry (Yrs)
            </label>
            <input
              id="pricer-tte"
              type="number"
              step="0.01"
              min="0.01"
              value={pricerTte}
              onChange={(e) => setPricerTte(Number(e.target.value) || 0.01)}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            />
          </div>
          <div>
            <label htmlFor="pricer-iv" className="block text-[11px] uppercase text-slate-400 mb-1">
              IV (%)
            </label>
            <input
              id="pricer-iv"
              type="number"
              step="0.5"
              min="0.1"
              value={pricerIvPct}
              onChange={(e) => setPricerIvPct(Number(e.target.value) || 0.1)}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            />
          </div>
          <div>
            <label htmlFor="pricer-rate" className="block text-[11px] uppercase text-slate-400 mb-1">
              Rate (%)
            </label>
            <input
              id="pricer-rate"
              type="number"
              step="0.1"
              value={pricerRatePct}
              onChange={(e) => setPricerRatePct(Number(e.target.value) || 0)}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            />
          </div>
          <div>
            <label htmlFor="pricer-div" className="block text-[11px] uppercase text-slate-400 mb-1">
              Div Yield (%)
            </label>
            <input
              id="pricer-div"
              type="number"
              step="0.1"
              min="0"
              value={pricerDivYieldPct}
              onChange={(e) => setPricerDivYieldPct(Number(e.target.value) || 0)}
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white"
            />
          </div>
          <div>
            <button
              type="button"
              onClick={runOptionPricing}
              disabled={pricerLoading}
              data-testid="price-option-btn"
              className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-mono font-bold transition-colors disabled:opacity-50"
            >
              <Play className="w-3.5 h-3.5" />
              <span>{pricerLoading ? 'Pricing...' : 'Price Option'}</span>
            </button>
          </div>
        </div>

        {pricerError && (
          <div className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-3 rounded-lg text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
            <span>{pricerError}</span>
          </div>
        )}

        {pricerResult && (
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3 pt-1">
            <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
              <div className="text-[11px] font-mono uppercase text-slate-400">
                {pricerResult.exercise_style === 'american' ? 'American Price' : 'Theoretical Price'}
              </div>
              <div className="text-base font-bold font-mono tabular-nums text-amber-700 dark:text-amber-300 mt-1">
                {formatInr(pricerResult.price)}
              </div>
            </div>
            {pricerResult.early_exercise_premium !== null &&
              pricerResult.early_exercise_premium !== undefined && (
                <div
                  data-testid="early-exercise-premium"
                  className="bg-emerald-50 dark:bg-emerald-950/30 border border-emerald-200 dark:border-emerald-700/60 rounded-lg p-3"
                >
                  <div className="text-[11px] font-mono uppercase text-emerald-700 dark:text-emerald-300">
                    Early Exercise Premium
                  </div>
                  <div className="text-base font-bold font-mono text-emerald-400 mt-1">
                    {formatInr(pricerResult.early_exercise_premium)}
                  </div>
                </div>
              )}
            <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
              <div className="text-[11px] font-mono uppercase text-slate-400">Delta (Δ)</div>
              <div className="text-base font-bold font-mono text-slate-900 dark:text-white mt-1">
                {formatRatio(pricerResult.delta, 4)}
              </div>
            </div>
            <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
              <div className="text-[11px] font-mono uppercase text-slate-400">Gamma (Γ)</div>
              <div className="text-base font-bold font-mono text-slate-800 dark:text-slate-200 mt-1">
                {formatRatio(pricerResult.gamma, 5)}
              </div>
            </div>
            <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
              <div className="text-[11px] font-mono uppercase text-slate-400">Theta (Θ / day)</div>
              <div className="text-base font-bold font-mono tabular-nums text-rose-700 dark:text-rose-300 mt-1">
                {formatRatio(pricerResult.theta, 3)}
              </div>
            </div>
            <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
              <div className="text-[11px] font-mono uppercase text-slate-400">Vega (ν)</div>
              <div className="text-base font-bold font-mono tabular-nums text-cyan-700 dark:text-cyan-300 mt-1">
                {formatRatio(pricerResult.vega, 3)}
              </div>
            </div>
          </div>
        )}
      </section>

      {/* Interactive Multi-Leg Strategy Payoff Builder */}
      <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-5 shadow-lg space-y-5">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 pb-3">
          <div className="flex items-center gap-2">
            <Layers className="w-4 h-4 text-amber-400" />
            <div>
              <h2 className="text-sm font-bold text-slate-900 dark:text-white uppercase tracking-wider">
                Multi-Leg Strategy Payoff Builder
              </h2>
              <p className="text-xs text-slate-400">
                Build presets or custom option legs and evaluate expiry P&amp;L via POST /api/v1/derivatives/payoff
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {(
              [
                { key: 'LONG_STRADDLE', label: 'Long Straddle' },
                { key: 'BULL_CALL_SPREAD', label: 'Bull Call Spread' },
                { key: 'IRON_CONDOR', label: 'Iron Condor' },
              ] as const
            ).map((preset) => (
              <button
                key={preset.key}
                type="button"
                onClick={() => applyPreset(preset.key)}
                className={`px-2.5 py-1 text-xs font-semibold rounded-lg border transition-colors ${
                  activePreset === preset.key
                    ? 'bg-blue-600 text-white border-blue-500'
                    : 'bg-slate-50 dark:bg-slate-950 text-slate-700 dark:text-slate-300 border-slate-300 dark:border-slate-700 hover:border-blue-500/50'
                }`}
              >
                {preset.label}
              </button>
            ))}
            <button
              type="button"
              onClick={addCustomLeg}
              className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-semibold rounded-lg bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-800 dark:text-slate-200 border border-slate-300 dark:border-slate-700"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>Add Leg</span>
            </button>
          </div>
        </div>

        {/* Spot Input & Legs Editor */}
        <div className="space-y-3">
          <div className="flex flex-wrap items-end justify-between gap-3">
            <div>
              <label
                htmlFor="payoff-spot-input"
                className="block text-[11px] font-mono uppercase text-slate-400 mb-1"
              >
                Reference Spot Price (INR)
              </label>
              <input
                id="payoff-spot-input"
                type="number"
                step="any"
                value={strategySpot}
                onChange={(e) => setStrategySpot(Number(e.target.value) || 0)}
                className="px-3 py-1.5 text-xs font-mono rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white w-40 focus:outline-none focus:border-amber-500"
              />
            </div>

            <button
              type="button"
              onClick={runPayoffCalculation}
              disabled={payoffLoading || legs.length === 0}
              data-testid="calculate-payoff-btn"
              className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-mono font-bold transition-colors disabled:opacity-50"
            >
              <Play className="w-3.5 h-3.5" />
              <span>{payoffLoading ? 'Computing...' : 'Compute Payoff Curve'}</span>
            </button>
          </div>

          <div className="overflow-x-auto border border-slate-200 dark:border-slate-800 rounded-lg">
            <table className="w-full text-xs font-mono text-left">
              <thead className="bg-slate-50 dark:bg-slate-950 text-slate-400 border-b border-slate-200 dark:border-slate-800">
                <tr>
                  <th className="py-2 px-3">Action</th>
                  <th className="py-2 px-3">Type</th>
                  <th className="py-2 px-3">Strike (INR)</th>
                  <th className="py-2 px-3">Premium (INR)</th>
                  <th className="py-2 px-3">Qty / Lots</th>
                  <th className="py-2 px-3 text-right">Remove</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
                {legs.map((leg) => (
                  <tr key={leg.id} className="bg-slate-50 dark:bg-slate-900/60">
                    <td className="py-2 px-3">
                      <select
                        value={leg.action}
                        onChange={(e) => updateLeg(leg.id, 'action', e.target.value as 'BUY' | 'SELL')}
                        className={`px-2 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 font-bold ${
                          leg.action === 'BUY' ? 'text-emerald-400' : 'text-rose-400'
                        }`}
                      >
                        <option value="BUY">BUY</option>
                        <option value="SELL">SELL</option>
                      </select>
                    </td>
                    <td className="py-2 px-3">
                      <select
                        value={leg.option_type}
                        onChange={(e) => updateLeg(leg.id, 'option_type', e.target.value as 'CE' | 'PE')}
                        className="px-2 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-800 dark:text-slate-200"
                      >
                        <option value="CE">CE (Call)</option>
                        <option value="PE">PE (Put)</option>
                      </select>
                    </td>
                    <td className="py-2 px-3">
                      <input
                        type="number"
                        step="any"
                        value={leg.strike}
                        onChange={(e) => updateLeg(leg.id, 'strike', Number(e.target.value) || 0)}
                        className="px-2 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white w-28"
                      />
                    </td>
                    <td className="py-2 px-3">
                      <input
                        type="number"
                        step="any"
                        value={leg.premium}
                        onChange={(e) => updateLeg(leg.id, 'premium', Number(e.target.value) || 0)}
                        className="px-2 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white w-28"
                      />
                    </td>
                    <td className="py-2 px-3">
                      <input
                        type="number"
                        min={1}
                        step={1}
                        value={leg.quantity}
                        onChange={(e) => updateLeg(leg.id, 'quantity', Math.max(1, Number(e.target.value) || 1))}
                        className="px-2 py-1 rounded bg-slate-50 dark:bg-slate-950 border border-slate-300 dark:border-slate-700 text-slate-900 dark:text-white w-20"
                      />
                    </td>
                    <td className="py-2 px-3 text-right">
                      <button
                        type="button"
                        onClick={() => removeLeg(leg.id)}
                        className="p-1 text-slate-500 hover:text-rose-400 transition-colors"
                        aria-label="Remove strategy leg"
                      >
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        {/* Payoff Error */}
        {payoffError && (
          <div className="bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 text-red-800 dark:text-red-200 p-3 rounded-lg text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
            <span>{payoffError}</span>
          </div>
        )}

        {/* Payoff KPI Summary & Curve */}
        {payoffRes && (
          <div className="space-y-4 pt-2">
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
              <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <div className="text-[11px] font-mono uppercase text-slate-400">Max Profit</div>
                <div className="text-base font-bold font-mono text-emerald-400 mt-1">
                  {payoffRes.max_profit_unlimited
                    ? 'Unlimited'
                    : formatPayoffBound(payoffRes.max_profit)}
                </div>
              </div>
              <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <div className="text-[11px] font-mono uppercase text-slate-400">Max Loss</div>
                <div className="text-base font-bold font-mono text-rose-400 mt-1">
                  {payoffRes.max_loss_unlimited
                    ? 'Unlimited'
                    : formatPayoffBound(payoffRes.max_loss)}
                </div>
              </div>
              <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <div className="text-[11px] font-mono uppercase text-slate-400">Breakeven(s)</div>
                <div className="text-sm font-bold font-mono tabular-nums text-amber-700 dark:text-amber-300 mt-1">
                  {payoffRes.breakevens && payoffRes.breakevens.length > 0
                    ? payoffRes.breakevens.map((b) => formatInr(b)).join(', ')
                    : 'N/A'}
                </div>
              </div>
              <div className="bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <div className="text-[11px] font-mono uppercase text-slate-400">Net Premium</div>
                <div className="text-base font-bold font-mono text-slate-900 dark:text-slate-100 mt-1">
                  {formatInr(payoffRes.net_premium ?? payoffRes.net_debit_credit)}
                </div>
              </div>
            </div>

            {payoffChartData.length > 0 && (
              <div className="h-64 w-full bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 rounded-lg p-3">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={payoffChartData} margin={{ top: 8, right: 16, left: 8, bottom: 0 }}>
                    <defs>
                      <linearGradient id="payoffGradient" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="5%" stopColor="#10b981" stopOpacity={0.35} />
                        <stop offset="95%" stopColor="#10b981" stopOpacity={0.02} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid strokeDasharray="3 3" stroke="currentColor" strokeOpacity={0.2} className="text-slate-400 dark:text-slate-700" />
                    <XAxis
                      dataKey="price"
                      stroke="#64748b"
                      tick={{ fontSize: 11 }}
                      tickFormatter={(v: number) => (Number.isFinite(v) ? `₹${Math.round(v).toLocaleString('en-IN')}` : 'N/A')}
                    />
                    <YAxis
                      stroke="#64748b"
                      tick={{ fontSize: 11 }}
                      tickFormatter={(v: number) => (Number.isFinite(v) ? `₹${Math.round(v).toLocaleString('en-IN')}` : 'N/A')}
                    />
                    <ReferenceLine y={0} stroke="#94a3b8" strokeDasharray="4 4" />
                    {isFiniteNum(strategySpot) && strategySpot > 0 && (
                      <ReferenceLine x={strategySpot} stroke="#f59e0b" strokeDasharray="3 3" />
                    )}
                    <Tooltip content={<DerivativesChartTooltip mode="payoff" />} />
                    <Area
                      type="monotone"
                      dataKey="pnl"
                      stroke="#10b981"
                      strokeWidth={2}
                      fill="url(#payoffGradient)"
                      isAnimationActive={false}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            )}
          </div>
        )}
      </section>

      {/* Secondary Context: F&O Ban List (when available from summary) */}
      {summaryRes && summaryRes.fo_ban_list && summaryRes.fo_ban_list.length > 0 && (
        <section className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-xl p-4">
          <h3 className="text-xs font-mono font-bold uppercase tracking-wider text-amber-700 dark:text-amber-300 flex items-center gap-2 mb-2.5">
            <ShieldAlert className="w-4 h-4" />
            <span>NSE F&amp;O Ban List</span>
          </h3>
          <div className="flex flex-wrap gap-2">
            {summaryRes.fo_ban_list.map((ticker) => (
              <span
                key={ticker}
                className="px-2.5 py-1 rounded bg-amber-50 dark:bg-amber-500/15 text-amber-800 dark:text-amber-300 border border-amber-300 dark:border-amber-500/30 text-xs font-mono font-semibold"
              >
                {ticker}
              </span>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

export default function DerivativesPage() {
  return (
    <Suspense
      fallback={
        <div className="min-h-screen bg-slate-50 dark:bg-slate-950 text-slate-400 p-6 font-mono text-xs">
          Initializing Options &amp; Derivatives Desk (OMON)...
        </div>
      }
    >
      <DerivativesDeskContent />
    </Suspense>
  );
}
