'use client';

import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import {
  AlertCircle,
  ArrowUpRight,
  BookOpen,
  Briefcase,
  CheckCircle2,
  Download,
  FileSpreadsheet,
  FileText,
  GitBranch,
  IndianRupee,
  Printer,
  Receipt,
  RefreshCw,
  TrendingUp,
  Upload,
} from 'lucide-react';

import apiClient, {
  ledgerApi,
  portfolioApi,
  type LedgerCsvImportResponse,
  type LedgerTaxReportResponse,
} from '@/lib/api';
import {
  exportExcelXml,
  exportToCsv,
  printTearSheet,
  type ExportColumn,
  type TearSheetSection,
} from '@/lib/exportUtils';
import { formatCurrency, formatPercentage, toDateOnlyString } from '@/lib/utils';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import type { PortfolioPosition, PortfolioSummary, PortfolioXirrResponse } from '@/types';

type ActiveModal = 'tax' | 'import' | 'corporate-action' | null;
type BrokerFormat = 'auto' | 'zerodha' | 'groww' | 'generic';
type CorporateActionType = 'SPLIT' | 'BONUS' | 'DEMERGER';

interface RealizedTradeRow {
  ticker: string;
  financial_year: string;
  acquired_date: string;
  disposal_date: string;
  holding_period_days: number | null;
  term_class: string;
  quantity_disposed: number | null;
  cost_basis_unit: number | null;
  proceeds_unit: number | null;
  realized_pnl_net: number | null;
}

interface NormalizedTaxSummary {
  financialYear: string;
  stcgNet: number;
  ltcgNet: number;
  ltcgExemptionLimit: number;
  ltcgExemptionUsed: number;
  taxableLtcg: number;
  estimatedTax: number | null;
  trades: RealizedTradeRow[];
}

interface CorporateActionResponse {
  portfolio_id?: string;
  action_type?: string;
  ticker?: string;
  ratio?: number;
  multiplier?: number;
  effective_date?: string;
  message?: string;
}

const FY_OPTIONS = ['FY2025-26', 'FY2024-25', 'FY2023-24', 'ALL'] as const;
const DEFAULT_LTCG_EXEMPTION_INR = 125_000;

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === 'number' && Number.isFinite(val)) return val;
  if (typeof val === 'string' && val.trim() !== '') {
    const parsed = Number(val);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function asRecord(val: unknown): Record<string, unknown> {
  return val && typeof val === 'object' ? (val as Record<string, unknown>) : {};
}

function normalizeTaxReport(raw: LedgerTaxReportResponse, fallbackFy: string): NormalizedTaxSummary {
  const root = asRecord(raw);
  const summary = asRecord(raw.summary);

  const stcgNet =
    toFiniteNumber(summary.stcg_net) ??
    toFiniteNumber(raw.stcg_total) ??
    toFiniteNumber(summary.stcg_gross) ??
    0;
  const ltcgNet =
    toFiniteNumber(summary.ltcg_net) ??
    toFiniteNumber(raw.ltcg_total) ??
    toFiniteNumber(summary.ltcg_gross) ??
    0;
  const ltcgExemptionLimit =
    toFiniteNumber(root.ltcg_exemption_limit) ?? DEFAULT_LTCG_EXEMPTION_INR;
  const ltcgExemptionUsed =
    toFiniteNumber(summary.ltcg_exemption_used) ??
    toFiniteNumber(raw.ltcg_exemption_applied) ??
    Math.min(Math.max(ltcgNet, 0), ltcgExemptionLimit);
  const taxableLtcg =
    toFiniteNumber(summary.taxable_ltcg) ??
    Math.max(0, ltcgNet - ltcgExemptionUsed);
  const estimatedTax =
    toFiniteNumber(summary.estimated_total_tax) ??
    toFiniteNumber(raw.estimated_tax_inr);

  const rawRows: unknown[] = Array.isArray(root.disposals)
    ? root.disposals
    : Array.isArray(raw.realized_events)
    ? raw.realized_events
    : [];

  const trades: RealizedTradeRow[] = rawRows.map((item) => {
    const rec = asRecord(item);
    return {
      ticker: String(rec.ticker ?? rec.symbol ?? 'N/A'),
      financial_year: String(rec.financial_year ?? rec.fy ?? fallbackFy),
      acquired_date: String(rec.acquired_date ?? rec.buy_date ?? 'N/A'),
      disposal_date: String(rec.disposal_date ?? rec.sell_date ?? rec.date ?? 'N/A'),
      holding_period_days: toFiniteNumber(rec.holding_period_days ?? rec.holding_days),
      term_class: String(rec.term_class ?? rec.gain_type ?? 'N/A').toUpperCase(),
      quantity_disposed: toFiniteNumber(rec.quantity_disposed ?? rec.quantity),
      cost_basis_unit: toFiniteNumber(
        rec.effective_cost_unit ?? rec.cost_basis_unit ?? rec.actual_cost_unit ?? rec.buy_price
      ),
      proceeds_unit: toFiniteNumber(rec.proceeds_unit ?? rec.sell_price),
      realized_pnl_net: toFiniteNumber(
        rec.realized_pnl_net ?? rec.realized_pnl ?? rec.pnl_net ?? rec.gain
      ),
    };
  });

  return {
    financialYear: String(root.financial_year ?? raw.fy ?? fallbackFy),
    stcgNet,
    ltcgNet,
    ltcgExemptionLimit,
    ltcgExemptionUsed,
    taxableLtcg,
    estimatedTax,
    trades,
  };
}

function getImportSkippedCount(res: LedgerCsvImportResponse): number {
  const rec = asRecord(res);
  const direct = toFiniteNumber(res.skipped_count);
  if (direct !== null) return direct;
  const dup = toFiniteNumber(rec.skipped_duplicates) ?? 0;
  const nonExec = toFiniteNumber(rec.skipped_non_executed) ?? 0;
  return dup + nonExec;
}

function PortfolioPageContent() {
  const searchParams = useSearchParams();
  const isMountedRef = useRef<boolean>(true);
  const handledActionRef = useRef<string | null>(null);
  const [portfolioId, setPortfolioId] = useState<string>('default');
  const [portfolio, setPortfolio] = useState<PortfolioSummary | null>(null);
  const [xirrData, setXirrData] = useState<PortfolioXirrResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [bannerMessage, setBannerMessage] = useState<string | null>(null);

  const [activeModal, setActiveModal] = useState<ActiveModal>(null);

  // Indian Tax Report state
  const [selectedFy, setSelectedFy] = useState<string>('FY2025-26');
  const [taxLoading, setTaxLoading] = useState<boolean>(false);
  const [taxError, setTaxError] = useState<string | null>(null);
  const [taxReport, setTaxReport] = useState<NormalizedTaxSummary | null>(null);

  // Import Tradebook CSV state
  const [brokerFormat, setBrokerFormat] = useState<BrokerFormat>('auto');
  const [csvText, setCsvText] = useState<string>('');
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [importLoading, setImportLoading] = useState<boolean>(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [importResult, setImportResult] = useState<LedgerCsvImportResponse | null>(null);

  // Corporate Action state
  const [caTicker, setCaTicker] = useState<string>('');
  const [caType, setCaType] = useState<CorporateActionType>('SPLIT');
  const [caRatio, setCaRatio] = useState<string>('2');
  const [caDate, setCaDate] = useState<string>(() => toDateOnlyString(new Date()));
  const [caCostAllocPct, setCaCostAllocPct] = useState<string>('');
  const [caDemergedTicker, setCaDemergedTicker] = useState<string>('');
  const [caLoading, setCaLoading] = useState<boolean>(false);
  const [caError, setCaError] = useState<string | null>(null);
  const [caResult, setCaResult] = useState<CorporateActionResponse | null>(null);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const loadPortfolio = useCallback(async () => {
    if (!isMountedRef.current) return;
    setLoading(true);
    setError(null);
    try {
      const [summaryRes, xirrRes] = await Promise.allSettled([
        portfolioApi.getPortfolio({ currency: 'INR' }),
        portfolioApi.getXirr(),
      ]);
      if (!isMountedRef.current) return;

      if (summaryRes.status === 'fulfilled') {
        setPortfolio(summaryRes.value);
      } else {
        setPortfolio(null);
        setError(
          summaryRes.reason instanceof Error
            ? summaryRes.reason.message
            : 'Failed to load portfolio holdings.'
        );
      }

      if (xirrRes.status === 'fulfilled') {
        setXirrData(xirrRes.value);
      } else {
        setXirrData(null);
      }
    } finally {
      if (isMountedRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadPortfolio();
  }, [loadPortfolio]);

  const positions = useMemo<PortfolioPosition[]>(
    () => portfolio?.positions ?? [],
    [portfolio]
  );

  const portfolioTotals = useMemo(() => {
    let totalCost = 0;
    let totalValue = 0;
    for (const pos of positions) {
      const cost = pos.total_cost_base ?? pos.total_cost ?? pos.quantity * pos.buy_price;
      const val = pos.current_value_base ?? pos.market_value_base ?? pos.current_value ?? pos.market_value;
      if (Number.isFinite(cost)) totalCost += cost;
      if (Number.isFinite(val)) totalValue += val;
    }
    const effectiveValue =
      typeof portfolio?.total_value === 'number' && Number.isFinite(portfolio.total_value)
        ? portfolio.total_value
        : totalValue;
    const unrealizedPnl = effectiveValue - totalCost;
    const unrealizedPct = totalCost > 0 ? unrealizedPnl / totalCost : null;
    return {
      totalValue: effectiveValue,
      totalCost,
      unrealizedPnl,
      unrealizedPct,
    };
  }, [positions, portfolio]);

  const activePortfolioId = portfolioId.trim() || 'default';

  // --- Tax Report Handlers ---
  const fetchTaxReport = useCallback(
    async (fy: string) => {
      if (!isMountedRef.current) return;
      setTaxLoading(true);
      setTaxError(null);
      try {
        const res = await ledgerApi.getTaxReport(
          activePortfolioId,
          fy === 'ALL' ? undefined : { financial_year: fy }
        );
        if (!isMountedRef.current) return;
        setTaxReport(normalizeTaxReport(res, fy));
      } catch (err) {
        if (!isMountedRef.current) return;
        setTaxReport(null);
        setTaxError(err instanceof Error ? err.message : 'Failed to load Indian tax report.');
      } finally {
        if (isMountedRef.current) {
          setTaxLoading(false);
        }
      }
    },
    [activePortfolioId]
  );

  const openTaxModal = useCallback(() => {
    setActiveModal('tax');
    void fetchTaxReport(selectedFy);
  }, [fetchTaxReport, selectedFy]);

  // Honor ?action=tax|import|corp-action deep-links from /dashboard/ledger
  useEffect(() => {
    const rawAction = searchParams?.get('action')?.trim().toLowerCase() ?? null;
    if (!rawAction || handledActionRef.current === rawAction) {
      return;
    }
    if (rawAction === 'tax') {
      handledActionRef.current = rawAction;
      openTaxModal();
    } else if (rawAction === 'import') {
      handledActionRef.current = rawAction;
      setImportError(null);
      setImportResult(null);
      setActiveModal('import');
    } else if (rawAction === 'corp-action' || rawAction === 'corporate-action') {
      handledActionRef.current = rawAction;
      setCaError(null);
      setCaResult(null);
      setActiveModal('corporate-action');
    }
  }, [searchParams, openTaxModal]);

  const handleFyChange = (fy: string) => {
    setSelectedFy(fy);
    fetchTaxReport(fy);
  };

  const handleExportTaxCsv = () => {
    if (!taxReport) return;
    const rows = taxReport.trades.map((t) => ({
      ticker: t.ticker,
      financial_year: t.financial_year,
      acquired_date: t.acquired_date,
      disposal_date: t.disposal_date,
      holding_period_days: t.holding_period_days ?? '',
      term_class: t.term_class,
      quantity_disposed: t.quantity_disposed ?? '',
      cost_basis_unit: t.cost_basis_unit ?? '',
      proceeds_unit: t.proceeds_unit ?? '',
      realized_pnl_net: t.realized_pnl_net ?? '',
    }));
    exportToCsv(`indian_tax_report_${taxReport.financialYear}`, rows, [
      { key: 'ticker', label: 'Ticker' },
      { key: 'financial_year', label: 'Financial Year' },
      { key: 'acquired_date', label: 'Acquired Date' },
      { key: 'disposal_date', label: 'Disposal Date' },
      { key: 'holding_period_days', label: 'Holding Days' },
      { key: 'term_class', label: 'Term (STCG/LTCG)' },
      { key: 'quantity_disposed', label: 'Qty Disposed' },
      { key: 'cost_basis_unit', label: 'Cost Basis / Unit (INR)' },
      { key: 'proceeds_unit', label: 'Proceeds / Unit (INR)' },
      { key: 'realized_pnl_net', label: 'Realized P&L Net (INR)' },
    ]);
  };

  const handleExportTaxPdf = () => {
    if (!taxReport) return;
    const sections: TearSheetSection[] = [
      {
        heading: `Indian Capital Gains Summary (${taxReport.financialYear})`,
        subtitle: `Portfolio: ${activePortfolioId} · Section 111A (STCG) & Section 112A (LTCG ₹1.25L Exemption)`,
        metrics: [
          {
            label: 'STCG Net',
            value: formatCurrency(taxReport.stcgNet, 'INR'),
            tone: taxReport.stcgNet >= 0 ? 'positive' : 'negative',
          },
          {
            label: 'LTCG Net',
            value: formatCurrency(taxReport.ltcgNet, 'INR'),
            tone: taxReport.ltcgNet >= 0 ? 'positive' : 'negative',
          },
          {
            label: '₹1.25L Exemption Used',
            value: formatCurrency(taxReport.ltcgExemptionUsed, 'INR'),
            tone: 'neutral',
          },
          {
            label: 'Taxable LTCG',
            value: formatCurrency(taxReport.taxableLtcg, 'INR'),
            tone: taxReport.taxableLtcg > 0 ? 'negative' : 'neutral',
          },
        ],
        notes: [
          `LTCG Exemption Cap: ${formatCurrency(taxReport.ltcgExemptionLimit, 'INR')}`,
          ...(taxReport.estimatedTax !== null
            ? [`Estimated Capital Gains Tax: ${formatCurrency(taxReport.estimatedTax, 'INR')}`]
            : []),
        ],
      },
      {
        heading: `Realized Disposals (${taxReport.trades.length})`,
        table: {
          headers: [
            'Ticker',
            'FY',
            'Acquired',
            'Disposed',
            'Days',
            'Term',
            'Qty',
            'Realized P&L (INR)',
          ],
          rightAlignColumns: [4, 6, 7],
          rows: taxReport.trades.map((t) => [
            t.ticker,
            t.financial_year,
            t.acquired_date,
            t.disposal_date,
            t.holding_period_days !== null ? t.holding_period_days : 'N/A',
            t.term_class,
            t.quantity_disposed !== null ? t.quantity_disposed.toLocaleString('en-IN') : 'N/A',
            t.realized_pnl_net !== null ? formatCurrency(t.realized_pnl_net, 'INR') : 'N/A',
          ]),
        },
      },
    ];
    printTearSheet(`Indian Capital Gains Tax Report — ${taxReport.financialYear}`, sections, {
      subtitle: `Portfolio ID: ${activePortfolioId}`,
      footerNote: 'FinEngine FIFO Tax-Lot Engine — For Analytical & Tax Prep Verification Only',
    });
  };

  // --- CSV Import Handlers ---
  const handleCsvFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0] ?? null;
    setSelectedFile(file);
    setImportError(null);
    if (file) {
      try {
        const text = await file.text();
        setCsvText(text);
      } catch {
        setImportError('Unable to read the selected CSV file.');
      }
    }
  };

  const handleImportCsvSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setImportError(null);
    setImportResult(null);

    const trimmed = csvText.trim();
    if (!trimmed && !selectedFile) {
      setImportError('Select a CSV file or paste Zerodha Kite, Groww, or Generic tradebook CSV rows.');
      return;
    }

    setImportLoading(true);
    try {
      const explicitFormat = brokerFormat !== 'auto' ? brokerFormat : undefined;
      const payload =
        selectedFile && !trimmed
          ? selectedFile
          : {
              csv_content: trimmed,
              ...(explicitFormat ? { broker_format: explicitFormat } : {}),
            };
      const res = await ledgerApi.importCsv(activePortfolioId, payload, explicitFormat);
      setImportResult(res);
      setBannerMessage(
        `Imported ${res.imported_count} trade(s) into portfolio "${activePortfolioId}" (${getImportSkippedCount(res)} skipped).`
      );
      await loadPortfolio();
    } catch (err) {
      setImportError(err instanceof Error ? err.message : 'Failed to import tradebook CSV.');
    } finally {
      setImportLoading(false);
    }
  };

  // --- Corporate Action Handlers ---
  const handleCorporateActionSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setCaError(null);
    setCaResult(null);

    const cleanTicker = caTicker.trim().toUpperCase();
    const ratioNum = Number(caRatio);
    if (!cleanTicker) {
      setCaError('Ticker is required.');
      return;
    }
    if (!Number.isFinite(ratioNum) || ratioNum <= 0) {
      setCaError('Ratio must be a positive finite number.');
      return;
    }

    const body: Record<string, unknown> = {
      ticker: cleanTicker,
      action_type: caType,
      ratio: ratioNum,
      effective_date: caDate,
    };

    if (caType === 'DEMERGER') {
      const cleanDemerged = caDemergedTicker.trim().toUpperCase();
      const allocNum = Number(caCostAllocPct);
      if (!cleanDemerged) {
        setCaError('Demerged ticker is required for DEMERGER corporate actions.');
        return;
      }
      if (!Number.isFinite(allocNum) || allocNum <= 0 || allocNum >= 100) {
        setCaError('Cost allocation % must be strictly between 0 and 100 for DEMERGER.');
        return;
      }
      body.demerged_ticker = cleanDemerged;
      body.cost_allocation_pct = allocNum;
    } else {
      if (caCostAllocPct.trim() !== '') {
        const allocNum = Number(caCostAllocPct);
        if (Number.isFinite(allocNum) && allocNum > 0 && allocNum < 100) {
          body.cost_allocation_pct = allocNum;
        }
      }
      if (caDemergedTicker.trim() !== '') {
        body.demerged_ticker = caDemergedTicker.trim().toUpperCase();
      }
    }

    setCaLoading(true);
    try {
      const response = await apiClient.post<CorporateActionResponse>(
        `/portfolio/portfolios/${encodeURIComponent(activePortfolioId)}/corporate-action`,
        body
      );
      setCaResult(response.data);
      setBannerMessage(
        `Applied ${caType} (${ratioNum}x) on ${cleanTicker} effective ${caDate}.`
      );
      await loadPortfolio();
    } catch (err) {
      setCaError(err instanceof Error ? err.message : 'Failed to apply corporate action.');
    } finally {
      setCaLoading(false);
    }
  };

  // --- Portfolio One-Click Exports ---
  const exportRows = useMemo(
    () =>
      positions.map((pos) => {
        const rawPct = pos.unrealized_gain_loss_pct_base ?? pos.unrealized_gain_loss_pct;
        return {
          ticker: pos.ticker,
          name: pos.custom_name || pos.ticker,
          sector: pos.sector || 'N/A',
          quantity: pos.quantity,
          buy_price: pos.buy_price_base ?? pos.buy_price,
          last_price: pos.last_price_base ?? pos.last_price,
          total_cost: pos.total_cost_base ?? pos.total_cost,
          market_value: pos.current_value_base ?? pos.market_value_base ?? pos.current_value ?? pos.market_value,
          weight_pct:
            typeof pos.weight === 'number' && Number.isFinite(pos.weight)
              ? Number((pos.weight * 100).toFixed(2))
              : null,
          unrealized_pnl: pos.unrealized_gain_loss_base ?? pos.unrealized_gain_loss,
          unrealized_pnl_pct:
            typeof rawPct === 'number' && Number.isFinite(rawPct)
              ? Number((rawPct * 100).toFixed(2))
              : null,
          added_on: pos.added_on,
        };
      }),
    [positions]
  );

  const exportColumns: ExportColumn<(typeof exportRows)[number]>[] = [
    { key: 'ticker', label: 'Ticker' },
    { key: 'name', label: 'Security Name' },
    { key: 'sector', label: 'Sector' },
    { key: 'quantity', label: 'Quantity' },
    { key: 'buy_price', label: 'Avg Buy (INR)' },
    { key: 'last_price', label: 'LTP (INR)' },
    { key: 'total_cost', label: 'Total Cost (INR)' },
    { key: 'market_value', label: 'Market Value (INR)' },
    { key: 'weight_pct', label: 'Weight (%)' },
    { key: 'unrealized_pnl', label: 'Unrealized P&L (INR)' },
    { key: 'unrealized_pnl_pct', label: 'Return (%)' },
    { key: 'added_on', label: 'Added On' },
  ];

  const handleExportPortfolioCsv = () => {
    exportToCsv(`portfolio_holdings_${activePortfolioId}`, exportRows, exportColumns);
  };

  const handleExportPortfolioExcel = () => {
    exportExcelXml(
      `portfolio_holdings_${activePortfolioId}`,
      'Portfolio Holdings',
      exportRows,
      exportColumns
    );
  };

  const handlePrintPortfolioTearSheet = () => {
    const xirrDisplay =
      xirrData && xirrData.xirr !== null && Number.isFinite(xirrData.xirr)
        ? formatPercentage(xirrData.xirr)
        : 'N/A';

    const sections: TearSheetSection[] = [
      {
        heading: 'Portfolio Overview',
        subtitle: `Portfolio ID: ${activePortfolioId} · Base Currency: ${portfolio?.base_currency ?? portfolio?.currency ?? 'INR'}`,
        metrics: [
          {
            label: 'Total Market Value',
            value: formatCurrency(portfolioTotals.totalValue, 'INR'),
          },
          {
            label: 'Total Cost Basis',
            value: formatCurrency(portfolioTotals.totalCost, 'INR'),
          },
          {
            label: 'Unrealized P&L',
            value: formatCurrency(portfolioTotals.unrealizedPnl, 'INR'),
            tone: portfolioTotals.unrealizedPnl >= 0 ? 'positive' : 'negative',
          },
          {
            label: 'Portfolio XIRR',
            value: xirrDisplay,
            tone:
              xirrData?.xirr !== null && xirrData?.xirr !== undefined
                ? xirrData.xirr >= 0
                  ? 'positive'
                  : 'negative'
                : 'neutral',
          },
        ],
      },
      {
        heading: `Holdings Breakdown (${positions.length} Positions)`,
        table: {
          headers: [
            'Ticker',
            'Sector',
            'Qty',
            'Avg Buy',
            'LTP',
            'Market Value',
            'Weight %',
            'Unrealized P&L',
          ],
          rightAlignColumns: [2, 3, 4, 5, 6, 7],
          rows: exportRows.map((row) => [
            row.ticker,
            row.sector,
            typeof row.quantity === 'number' && Number.isFinite(row.quantity)
              ? row.quantity.toLocaleString('en-IN', { maximumFractionDigits: 4 })
              : 'N/A',
            formatCurrency(row.buy_price, 'INR'),
            formatCurrency(row.last_price, 'INR'),
            formatCurrency(row.market_value, 'INR'),
            row.weight_pct !== null ? `${row.weight_pct.toFixed(2)}%` : 'N/A',
            formatCurrency(row.unrealized_pnl, 'INR'),
          ]),
        },
      },
    ];

    printTearSheet(`Portfolio Institutional Tear-Sheet — ${activePortfolioId}`, sections, {
      subtitle: 'Holdings Valuation, Allocation & Performance Summary',
    });
  };

  const xirrDisplay =
    xirrData && xirrData.xirr !== null && Number.isFinite(xirrData.xirr)
      ? formatPercentage(xirrData.xirr)
      : 'N/A';

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 p-4 lg:p-6 space-y-6">
      {/* Institutional Header & Action Toolbar */}
      <div className="bg-slate-900/90 backdrop-blur border border-slate-800 p-4 rounded-xl shadow-lg space-y-4">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="p-2.5 bg-blue-600/20 text-blue-400 rounded-lg border border-blue-500/30">
              <Briefcase className="w-5 h-5" />
            </div>
            <div>
              <h1 className="text-xl font-bold tracking-tight text-white flex items-center gap-2">
                Portfolio &amp; Institutional Ledger
                <span className="px-2 py-0.5 text-xs font-medium bg-emerald-500/20 text-emerald-300 border border-emerald-500/30 rounded">
                  FIFO / Indian Tax
                </span>
              </h1>
              <p className="text-xs text-slate-400">
                Holdings valuation, STCG/LTCG tax reporting, broker CSV import, corporate actions &amp; tear-sheet exports
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <label htmlFor="portfolio-id-input" className="text-xs text-slate-400 font-medium">
              Portfolio ID:
            </label>
            <input
              id="portfolio-id-input"
              type="text"
              value={portfolioId}
              onChange={(e) => setPortfolioId(e.target.value)}
              className="w-28 px-2.5 py-1.5 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-slate-100 focus:outline-none focus:border-blue-500"
              placeholder="default"
            />
            <button
              type="button"
              onClick={loadPortfolio}
              disabled={loading}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-blue-600/20 hover:bg-blue-600/30 text-blue-300 border border-blue-500/40 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
              <span>Refresh</span>
            </button>
          </div>
        </div>

        {/* Institutional Action Toolbar */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-3 border-t border-slate-800">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={openTaxModal}
              data-testid="open-tax-report-btn"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-emerald-600/20 hover:bg-emerald-600/30 text-emerald-300 border border-emerald-500/40 rounded-lg text-xs font-semibold transition-colors"
            >
              <Receipt className="w-3.5 h-3.5" />
              <span>Indian Tax Report (STCG/LTCG)</span>
            </button>

            <button
              type="button"
              onClick={() => {
                setImportError(null);
                setImportResult(null);
                setActiveModal('import');
              }}
              data-testid="open-import-csv-btn"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-indigo-600/20 hover:bg-indigo-600/30 text-indigo-300 border border-indigo-500/40 rounded-lg text-xs font-semibold transition-colors"
            >
              <Upload className="w-3.5 h-3.5" />
              <span>Import Tradebook CSV</span>
            </button>

            <button
              type="button"
              onClick={() => {
                setCaError(null);
                setCaResult(null);
                setActiveModal('corporate-action');
              }}
              data-testid="open-corporate-action-btn"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-amber-600/20 hover:bg-amber-600/30 text-amber-300 border border-amber-500/40 rounded-lg text-xs font-semibold transition-colors"
            >
              <GitBranch className="w-3.5 h-3.5" />
              <span>Apply Corporate Action</span>
            </button>

            <Link
              href="/dashboard/ledger"
              data-testid="full-transaction-ledger-link"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded-lg text-xs font-semibold transition-colors"
            >
              <BookOpen className="w-3.5 h-3.5 text-cyan-400" />
              <span>Full Transaction Ledger</span>
              <ArrowUpRight className="w-3 h-3 opacity-80" />
            </Link>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={handleExportPortfolioCsv}
              disabled={positions.length === 0}
              data-testid="export-portfolio-csv-btn"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
            >
              <Download className="w-3.5 h-3.5 text-blue-400" />
              <span>CSV</span>
            </button>

            <button
              type="button"
              onClick={handleExportPortfolioExcel}
              disabled={positions.length === 0}
              data-testid="export-portfolio-xls-btn"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
            >
              <FileSpreadsheet className="w-3.5 h-3.5 text-emerald-400" />
              <span>Excel (.xls)</span>
            </button>

            <button
              type="button"
              onClick={handlePrintPortfolioTearSheet}
              disabled={positions.length === 0}
              data-testid="export-portfolio-pdf-btn"
              className="inline-flex items-center gap-1.5 px-3 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded-lg text-xs font-semibold transition-colors disabled:opacity-50"
            >
              <Printer className="w-3.5 h-3.5 text-purple-400" />
              <span>PDF Tear-Sheet</span>
            </button>
          </div>
        </div>
      </div>

      {error && (
        <div
          data-testid="portfolio-error"
          className="bg-red-950/40 border border-red-800 text-red-200 p-4 rounded-xl flex items-center justify-between gap-3 text-xs"
        >
          <div className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
            <span>{error}</span>
          </div>
          <button
            type="button"
            onClick={loadPortfolio}
            className="px-3 py-1 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded font-semibold"
          >
            Retry
          </button>
        </div>
      )}

      {bannerMessage && (
        <div
          data-testid="portfolio-action-banner"
          className="bg-emerald-950/40 border border-emerald-700/60 text-emerald-200 p-3.5 rounded-xl flex items-center justify-between gap-3 text-xs"
        >
          <div className="flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
            <span>{bannerMessage}</span>
          </div>
          <button
            type="button"
            onClick={() => setBannerMessage(null)}
            className="text-emerald-300 hover:text-white font-semibold"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* KPI Strip */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>Total Market Value</span>
            <IndianRupee className="w-4 h-4 text-blue-400" />
          </div>
          <div className="text-xl font-bold text-white mt-1.5 font-mono">
            {loading ? '...' : formatCurrency(portfolioTotals.totalValue, 'INR')}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            {positions.length} active position{positions.length === 1 ? '' : 's'}
          </div>
        </div>

        <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>Total Cost Basis</span>
            <FileText className="w-4 h-4 text-slate-400" />
          </div>
          <div className="text-xl font-bold text-white mt-1.5 font-mono">
            {loading ? '...' : formatCurrency(portfolioTotals.totalCost, 'INR')}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">Base Currency: INR</div>
        </div>

        <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>Unrealized P&amp;L</span>
            <TrendingUp className="w-4 h-4 text-emerald-400" />
          </div>
          <div
            className={`text-xl font-bold mt-1.5 font-mono ${
              portfolioTotals.unrealizedPnl >= 0 ? 'text-emerald-400' : 'text-rose-400'
            }`}
          >
            {loading ? '...' : formatCurrency(portfolioTotals.unrealizedPnl, 'INR')}
          </div>
          <div className="text-[11px] text-slate-400 mt-1 font-mono">
            {portfolioTotals.unrealizedPct !== null
              ? formatPercentage(portfolioTotals.unrealizedPct)
              : 'N/A'}
          </div>
        </div>

        <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>Portfolio XIRR</span>
            <Receipt className="w-4 h-4 text-indigo-400" />
          </div>
          <div className="text-xl font-bold text-white mt-1.5 font-mono">
            {loading ? '...' : xirrDisplay}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            {xirrData?.status ? `Status: ${xirrData.status}` : 'Ledger cash-flow annualized'}
          </div>
        </div>
      </div>

      {/* Holdings Table */}
      <section className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden shadow-lg">
        <div className="p-4 border-b border-slate-800 flex items-center justify-between">
          <div>
            <h2 className="text-sm font-bold text-white uppercase tracking-wider">
              Portfolio Holdings ({positions.length})
            </h2>
            <p className="text-xs text-slate-400">
              Live mark-to-market positions synced with the FIFO ledger
            </p>
          </div>
        </div>

        {loading ? (
          <div className="p-10 text-center text-xs text-slate-400 flex items-center justify-center gap-2">
            <RefreshCw className="w-4 h-4 animate-spin text-blue-400" />
            <span>Loading portfolio holdings...</span>
          </div>
        ) : positions.length === 0 ? (
          <div className="p-10 text-center text-xs text-slate-400 space-y-2">
            <p>No positions found in this portfolio.</p>
            <p>Use &ldquo;Import Tradebook CSV&rdquo; to load Zerodha Kite, Groww, or Generic trades.</p>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs text-left text-slate-300">
              <thead className="bg-slate-950 text-slate-400 uppercase font-mono border-b border-slate-800">
                <tr>
                  <th className="py-2.5 px-4">Ticker</th>
                  <th className="py-2.5 px-4">Sector</th>
                  <th className="py-2.5 px-4 text-right">Qty</th>
                  <th className="py-2.5 px-4 text-right">Avg Buy</th>
                  <th className="py-2.5 px-4 text-right">LTP</th>
                  <th className="py-2.5 px-4 text-right">Market Value</th>
                  <th className="py-2.5 px-4 text-right">Weight</th>
                  <th className="py-2.5 px-4 text-right">Unrealized P&amp;L</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800 font-mono">
                {positions.map((pos) => {
                  const buy = pos.buy_price_base ?? pos.buy_price;
                  const ltp = pos.last_price_base ?? pos.last_price;
                  const mv = pos.current_value_base ?? pos.market_value_base ?? pos.current_value ?? pos.market_value;
                  const pnl = pos.unrealized_gain_loss_base ?? pos.unrealized_gain_loss;
                  return (
                    <tr key={pos.id ?? pos.ticker} className="hover:bg-slate-800/40">
                      <td className="py-2.5 px-4 font-sans">
                        <div className="font-semibold text-white">{pos.ticker}</div>
                        {pos.custom_name && (
                          <div className="text-[11px] text-slate-400">{pos.custom_name}</div>
                        )}
                      </td>
                      <td className="py-2.5 px-4 font-sans text-slate-400">{pos.sector || 'N/A'}</td>
                      <td className="py-2.5 px-4 text-right">
                        {typeof pos.quantity === 'number' && Number.isFinite(pos.quantity)
                          ? pos.quantity.toLocaleString('en-IN', { maximumFractionDigits: 4 })
                          : 'N/A'}
                      </td>
                      <td className="py-2.5 px-4 text-right">{formatCurrency(buy, 'INR')}</td>
                      <td className="py-2.5 px-4 text-right">{formatCurrency(ltp, 'INR')}</td>
                      <td className="py-2.5 px-4 text-right font-semibold text-white">
                        {formatCurrency(mv, 'INR')}
                      </td>
                      <td className="py-2.5 px-4 text-right">
                        {typeof pos.weight === 'number' && Number.isFinite(pos.weight)
                          ? `${(pos.weight * 100).toFixed(2)}%`
                          : 'N/A'}
                      </td>
                      <td
                        className={`py-2.5 px-4 text-right font-semibold ${
                          typeof pnl === 'number' && Number.isFinite(pnl)
                            ? pnl >= 0
                              ? 'text-emerald-400'
                              : 'text-rose-400'
                            : 'text-slate-400'
                        }`}
                      >
                        {formatCurrency(pnl, 'INR')}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Modal 1: Indian Tax Report (STCG / LTCG) */}
      <Dialog open={activeModal === 'tax'} onOpenChange={(open) => !open && setActiveModal(null)}>
        <DialogContent
          overlayClassName="bg-black/70 backdrop-blur-sm"
          className="max-w-4xl max-h-[88vh] flex flex-col gap-0 p-0 sm:rounded-xl bg-slate-900 border-slate-700 text-slate-100"
        >
          <div className="p-4 border-b border-slate-800 flex flex-wrap items-center justify-between gap-3">
            <DialogTitle className="text-sm font-bold text-white flex items-center gap-2">
              <Receipt className="w-4 h-4 text-emerald-400" />
              <span>Indian Capital Gains Tax Report (STCG / LTCG)</span>
            </DialogTitle>
            <div className="flex items-center gap-2">
              <label htmlFor="tax-fy-select" className="text-xs text-slate-400">
                Financial Year:
              </label>
              <select
                id="tax-fy-select"
                value={selectedFy}
                onChange={(e) => handleFyChange(e.target.value)}
                className="px-2.5 py-1 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-white"
              >
                {FY_OPTIONS.map((fy) => (
                  <option key={fy} value={fy}>
                    {fy === 'ALL' ? 'All FYs' : fy}
                  </option>
                ))}
              </select>
              <button
                type="button"
                onClick={handleExportTaxCsv}
                disabled={!taxReport}
                className="inline-flex items-center gap-1 px-2.5 py-1 bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded text-xs font-semibold disabled:opacity-50"
              >
                <Download className="w-3 h-3" />
                <span>CSV</span>
              </button>
              <button
                type="button"
                onClick={handleExportTaxPdf}
                disabled={!taxReport}
                className="inline-flex items-center gap-1 px-2.5 py-1 bg-emerald-600/20 hover:bg-emerald-600/30 text-emerald-300 border border-emerald-500/40 rounded text-xs font-semibold disabled:opacity-50"
              >
                <Printer className="w-3 h-3" />
                <span>PDF</span>
              </button>
            </div>
          </div>

          <div className="p-4 overflow-y-auto space-y-4">
            {taxLoading && (
              <div className="py-10 text-center text-xs text-slate-400 flex items-center justify-center gap-2">
                <RefreshCw className="w-4 h-4 animate-spin text-emerald-400" />
                <span>Computing FIFO STCG/LTCG tax report for {selectedFy}...</span>
              </div>
            )}

            {taxError && (
              <div className="p-3 rounded-lg bg-red-950/40 border border-red-800 text-red-200 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
                <span>{taxError}</span>
              </div>
            )}

            {!taxLoading && taxReport && (
              <>
                <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <div className="text-[11px] text-slate-400">STCG Net (Sec 111A)</div>
                    <div
                      className={`text-base font-bold font-mono mt-1 ${
                        taxReport.stcgNet >= 0 ? 'text-emerald-400' : 'text-rose-400'
                      }`}
                    >
                      {formatCurrency(taxReport.stcgNet, 'INR')}
                    </div>
                  </div>

                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <div className="text-[11px] text-slate-400">LTCG Net (Sec 112A)</div>
                    <div
                      className={`text-base font-bold font-mono mt-1 ${
                        taxReport.ltcgNet >= 0 ? 'text-emerald-400' : 'text-rose-400'
                      }`}
                    >
                      {formatCurrency(taxReport.ltcgNet, 'INR')}
                    </div>
                  </div>

                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <div className="text-[11px] text-slate-400">₹1.25L Exemption Applied</div>
                    <div className="text-base font-bold font-mono text-cyan-300 mt-1">
                      {formatCurrency(taxReport.ltcgExemptionUsed, 'INR')}
                    </div>
                  </div>

                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <div className="text-[11px] text-slate-400">Taxable LTCG</div>
                    <div className="text-base font-bold font-mono text-amber-300 mt-1">
                      {formatCurrency(taxReport.taxableLtcg, 'INR')}
                    </div>
                  </div>
                </div>

                {taxReport.estimatedTax !== null && (
                  <div className="bg-slate-950/70 border border-slate-800 rounded-lg px-3.5 py-2.5 text-xs flex items-center justify-between">
                    <span className="text-slate-400">Estimated Total Capital Gains Tax</span>
                    <span className="font-mono font-bold text-white">
                      {formatCurrency(taxReport.estimatedTax, 'INR')}
                    </span>
                  </div>
                )}

                <div className="border border-slate-800 rounded-lg overflow-hidden">
                  <div className="px-3.5 py-2 bg-slate-950 border-b border-slate-800 text-xs font-semibold text-slate-300">
                    Realized Trades ({taxReport.trades.length})
                  </div>
                  {taxReport.trades.length === 0 ? (
                    <div className="p-6 text-center text-xs text-slate-400">
                      No realized disposals recorded for {taxReport.financialYear}.
                    </div>
                  ) : (
                    <div className="overflow-x-auto max-h-72">
                      <table className="w-full text-xs text-left text-slate-300">
                        <thead className="bg-slate-950/80 text-slate-400 font-mono border-b border-slate-800 sticky top-0">
                          <tr>
                            <th className="py-2 px-3">Ticker</th>
                            <th className="py-2 px-3">Acquired</th>
                            <th className="py-2 px-3">Disposed</th>
                            <th className="py-2 px-3 text-right">Days</th>
                            <th className="py-2 px-3">Term</th>
                            <th className="py-2 px-3 text-right">Qty</th>
                            <th className="py-2 px-3 text-right">Realized P&amp;L</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-800 font-mono">
                          {taxReport.trades.map((row, idx) => (
                            <tr key={`${row.ticker}-${row.disposal_date}-${idx}`} className="hover:bg-slate-800/40">
                              <td className="py-2 px-3 font-sans font-semibold text-white">{row.ticker}</td>
                              <td className="py-2 px-3">{row.acquired_date}</td>
                              <td className="py-2 px-3">{row.disposal_date}</td>
                              <td className="py-2 px-3 text-right">
                                {row.holding_period_days !== null ? row.holding_period_days : 'N/A'}
                              </td>
                              <td className="py-2 px-3">
                                <span
                                  className={`px-1.5 py-0.5 rounded text-[10px] font-semibold ${
                                    row.term_class === 'LTCG'
                                      ? 'bg-emerald-500/20 text-emerald-300'
                                      : 'bg-amber-500/20 text-amber-300'
                                  }`}
                                >
                                  {row.term_class}
                                </span>
                              </td>
                              <td className="py-2 px-3 text-right">
                                {row.quantity_disposed !== null
                                  ? row.quantity_disposed.toLocaleString('en-IN')
                                  : 'N/A'}
                              </td>
                              <td
                                className={`py-2 px-3 text-right font-semibold ${
                                  row.realized_pnl_net === null
                                    ? 'text-slate-400'
                                    : row.realized_pnl_net >= 0
                                    ? 'text-emerald-400'
                                    : 'text-rose-400'
                                }`}
                              >
                                {row.realized_pnl_net !== null
                                  ? formatCurrency(row.realized_pnl_net, 'INR')
                                  : 'N/A'}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        </DialogContent>
      </Dialog>

      {/* Modal 2: Import Tradebook CSV */}
      <Dialog open={activeModal === 'import'} onOpenChange={(open) => !open && setActiveModal(null)}>
        <DialogContent
          overlayClassName="bg-black/70 backdrop-blur-sm"
          className="max-w-2xl max-h-[88vh] flex flex-col gap-0 p-0 sm:rounded-xl bg-slate-900 border-slate-700 text-slate-100"
        >
          <div className="p-4 border-b border-slate-800">
            <DialogTitle className="text-sm font-bold text-white flex items-center gap-2">
              <Upload className="w-4 h-4 text-indigo-400" />
              <span>Import Tradebook CSV (Zerodha Kite / Groww / Generic)</span>
            </DialogTitle>
          </div>

          <form onSubmit={handleImportCsvSubmit} className="p-4 space-y-4 overflow-y-auto">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="csv-broker-select" className="block text-xs font-medium text-slate-300 mb-1">
                  Broker Format
                </label>
                <select
                  id="csv-broker-select"
                  value={brokerFormat}
                  onChange={(e) => setBrokerFormat(e.target.value as BrokerFormat)}
                  className="w-full px-3 py-1.5 text-xs bg-slate-950 border border-slate-700 rounded-lg text-white"
                >
                  <option value="auto">Auto-Detect (Zerodha / Groww / Generic)</option>
                  <option value="zerodha">Zerodha Kite Tradebook</option>
                  <option value="groww">Groww Tradebook</option>
                  <option value="generic">Generic CSV</option>
                </select>
              </div>

              <div>
                <label htmlFor="csv-file-input" className="block text-xs font-medium text-slate-300 mb-1">
                  Upload CSV File
                </label>
                <input
                  id="csv-file-input"
                  type="file"
                  accept=".csv,text/csv"
                  onChange={handleCsvFileChange}
                  className="w-full text-xs text-slate-300 file:mr-2 file:py-1 file:px-2.5 file:rounded file:border-0 file:text-xs file:font-semibold file:bg-indigo-600/30 file:text-indigo-200 hover:file:bg-indigo-600/50"
                />
              </div>
            </div>

            <div>
              <label htmlFor="csv-paste-textarea" className="block text-xs font-medium text-slate-300 mb-1">
                Or Paste CSV Content
              </label>
              <textarea
                id="csv-paste-textarea"
                rows={7}
                value={csvText}
                onChange={(e) => setCsvText(e.target.value)}
                placeholder="symbol,trade_date,trade_type,quantity,price&#10;RELIANCE,2024-04-10,buy,10,2950.50"
                className="w-full p-3 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-slate-200 focus:outline-none focus:border-indigo-500"
              />
            </div>

            {importError && (
              <div className="p-3 rounded-lg bg-red-950/40 border border-red-800 text-red-200 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
                <span>{importError}</span>
              </div>
            )}

            {importResult && (
              <div className="p-3 rounded-lg bg-emerald-950/40 border border-emerald-700/60 text-emerald-200 text-xs space-y-1.5">
                <div className="font-semibold flex items-center gap-1.5">
                  <CheckCircle2 className="w-4 h-4 text-emerald-400" />
                  <span>Import Summary</span>
                </div>
                <div className="grid grid-cols-3 gap-2 font-mono">
                  <div>Imported: {importResult.imported_count}</div>
                  <div>Skipped: {getImportSkippedCount(importResult)}</div>
                  <div>Errors: {importResult.errors?.length ?? 0}</div>
                </div>
                {importResult.errors && importResult.errors.length > 0 && (
                  <ul className="list-disc pl-4 text-amber-300 space-y-0.5 pt-1">
                    {importResult.errors.slice(0, 5).map((errLine, idx) => (
                      <li key={idx}>{errLine}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}

            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                type="button"
                onClick={() => setActiveModal(null)}
                className="px-3.5 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg text-xs font-semibold"
              >
                Close
              </button>
              <button
                type="submit"
                disabled={importLoading}
                className="inline-flex items-center gap-1.5 px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white rounded-lg text-xs font-semibold disabled:opacity-50"
              >
                {importLoading ? (
                  <RefreshCw className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Upload className="w-3.5 h-3.5" />
                )}
                <span>{importLoading ? 'Importing...' : 'Import Trades'}</span>
              </button>
            </div>
          </form>
        </DialogContent>
      </Dialog>

      {/* Modal 3: Apply Corporate Action */}
      <Dialog
        open={activeModal === 'corporate-action'}
        onOpenChange={(open) => !open && setActiveModal(null)}
      >
        <DialogContent
          overlayClassName="bg-black/70 backdrop-blur-sm"
          className="max-w-lg max-h-[88vh] flex flex-col gap-0 p-0 sm:rounded-xl bg-slate-900 border-slate-700 text-slate-100"
        >
          <div className="p-4 border-b border-slate-800">
            <DialogTitle className="text-sm font-bold text-white flex items-center gap-2">
              <GitBranch className="w-4 h-4 text-amber-400" />
              <span>Apply Corporate Action (Split / Bonus / Demerger)</span>
            </DialogTitle>
          </div>

          <form onSubmit={handleCorporateActionSubmit} className="p-4 space-y-4 overflow-y-auto">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="ca-ticker" className="block text-xs font-medium text-slate-300 mb-1">
                  Ticker
                </label>
                <input
                  id="ca-ticker"
                  type="text"
                  required
                  value={caTicker}
                  onChange={(e) => setCaTicker(e.target.value)}
                  placeholder="e.g. RELIANCE.NS"
                  className="w-full px-3 py-1.5 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-white"
                />
              </div>

              <div>
                <label htmlFor="ca-type" className="block text-xs font-medium text-slate-300 mb-1">
                  Action Type
                </label>
                <select
                  id="ca-type"
                  value={caType}
                  onChange={(e) => setCaType(e.target.value as CorporateActionType)}
                  className="w-full px-3 py-1.5 text-xs bg-slate-950 border border-slate-700 rounded-lg text-white"
                >
                  <option value="SPLIT">SPLIT</option>
                  <option value="BONUS">BONUS</option>
                  <option value="DEMERGER">DEMERGER</option>
                </select>
              </div>

              <div>
                <label htmlFor="ca-ratio" className="block text-xs font-medium text-slate-300 mb-1">
                  Ratio
                </label>
                <input
                  id="ca-ratio"
                  type="number"
                  step="any"
                  min="0.0001"
                  required
                  value={caRatio}
                  onChange={(e) => setCaRatio(e.target.value)}
                  placeholder="e.g. 2 for 2:1"
                  className="w-full px-3 py-1.5 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-white"
                />
              </div>

              <div>
                <label htmlFor="ca-effective-date" className="block text-xs font-medium text-slate-300 mb-1">
                  Effective Date
                </label>
                <input
                  id="ca-effective-date"
                  type="date"
                  required
                  value={caDate}
                  onChange={(e) => setCaDate(e.target.value)}
                  className="w-full px-3 py-1.5 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-white"
                />
              </div>

              <div>
                <label htmlFor="ca-demerged-ticker" className="block text-xs font-medium text-slate-300 mb-1">
                  Demerged Ticker {caType === 'DEMERGER' ? '(Required)' : '(Optional)'}
                </label>
                <input
                  id="ca-demerged-ticker"
                  type="text"
                  required={caType === 'DEMERGER'}
                  value={caDemergedTicker}
                  onChange={(e) => setCaDemergedTicker(e.target.value)}
                  placeholder="e.g. JIOFIN.NS"
                  className="w-full px-3 py-1.5 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-white"
                />
              </div>

              <div>
                <label htmlFor="ca-cost-alloc" className="block text-xs font-medium text-slate-300 mb-1">
                  Cost Allocation % {caType === 'DEMERGER' ? '(Required)' : '(Optional)'}
                </label>
                <input
                  id="ca-cost-alloc"
                  type="number"
                  step="any"
                  min="0.01"
                  max="99.99"
                  required={caType === 'DEMERGER'}
                  value={caCostAllocPct}
                  onChange={(e) => setCaCostAllocPct(e.target.value)}
                  placeholder="e.g. 4.68"
                  className="w-full px-3 py-1.5 text-xs font-mono bg-slate-950 border border-slate-700 rounded-lg text-white"
                />
              </div>
            </div>

            {caError && (
              <div className="p-3 rounded-lg bg-red-950/40 border border-red-800 text-red-200 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 text-red-400 shrink-0" />
                <span>{caError}</span>
              </div>
            )}

            {caResult && (
              <div className="p-3 rounded-lg bg-emerald-950/40 border border-emerald-700/60 text-emerald-200 text-xs flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
                <span>
                  Corporate action {caResult.action_type ?? caType} applied to{' '}
                  {caResult.ticker ?? caTicker.toUpperCase()} effective{' '}
                  {caResult.effective_date ?? caDate}.
                </span>
              </div>
            )}

            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                type="button"
                onClick={() => setActiveModal(null)}
                className="px-3.5 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg text-xs font-semibold"
              >
                Close
              </button>
              <button
                type="submit"
                disabled={caLoading}
                className="inline-flex items-center gap-1.5 px-4 py-2 bg-amber-600 hover:bg-amber-500 text-white rounded-lg text-xs font-semibold disabled:opacity-50"
              >
                {caLoading ? (
                  <RefreshCw className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <GitBranch className="w-3.5 h-3.5" />
                )}
                <span>{caLoading ? 'Applying...' : 'Apply Action'}</span>
              </button>
            </div>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}

export default function PortfolioPage() {
  return (
    <Suspense
      fallback={
        <div className="min-h-screen bg-slate-950 text-slate-400 p-6 text-xs flex items-center gap-2">
          <RefreshCw className="w-4 h-4 animate-spin text-blue-400" />
          <span>Loading portfolio workspace...</span>
        </div>
      }
    >
      <PortfolioPageContent />
    </Suspense>
  );
}
