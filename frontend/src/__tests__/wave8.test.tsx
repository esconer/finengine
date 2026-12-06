import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import React from 'react';
import fs from 'node:fs';
import path from 'node:path';
import { escapeCsvCell, rowsToCsv, CSVExporter } from '@/lib/exportCsv';
import apiClient, {
  API_BASE_URL,
  fetchItr2TaxReport,
  downloadItr2Schedule112aCsvUrl,
  fetchDividendTdsSummary,
  type Itr2TaxReportResponse,
  type DividendTdsSummaryResponse,
} from '@/lib/api';
import PortfolioLedgerPage from '@/app/dashboard/ledger/page';

// Stub Recharts ResponsiveContainer for jsdom
vi.mock('recharts', async () => {
  const actual = await vi.importActual<typeof import('recharts')>('recharts');
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="responsive-container">{children}</div>
    ),
  };
});

const MOCK_ITR2_REPORT: Itr2TaxReportResponse = {
  fy: '2025-26',
  period_start: '2025-04-01',
  period_end: '2026-03-31',
  portfolio_id: 1,
  schedule_112a_rows: [
    {
      isin: 'INE002A01018',
      symbol: 'RELIANCE.NS',
      quantity: 100,
      buy_date: '2017-06-01',
      sell_date: '2025-05-10',
      sale_value_inr: 256000,
      cost_of_acquisition_inr: 60000,
      fmv_2018_per_share_inr: 960,
      effective_cost_inr: 96000,
      ltcg_inr: 160000,
    },
  ],
  stcg_total_inr: 15000,
  ltcg_total_inr: 160000,
  ltcg_exemption_inr: 125000,
  ltcg_exemption_used_inr: 125000,
  taxable_ltcg_inr: 35000,
  estimated_stcg_tax_inr: 3000,
  estimated_ltcg_tax_inr: 4375,
  estimated_total_tax_inr: 7375,
  advance_tax_buckets: {
    upto_jun15: { period: '2025-04-01 to 2025-06-15', stcg_inr: 0, ltcg_inr: 160000 },
    jun16_to_sep15: { period: '2025-06-16 to 2025-09-15', stcg_inr: 5000, ltcg_inr: 0 },
    sep16_to_dec15: { period: '2025-09-16 to 2025-12-15', stcg_inr: 0, ltcg_inr: 0 },
    dec16_to_mar15: { period: '2025-12-16 to 2026-03-15', stcg_inr: 10000, ltcg_inr: 0 },
    mar16_to_mar31: { period: '2026-03-16 to 2026-03-31', stcg_inr: 0, ltcg_inr: 0 },
  },
  warnings: [],
};

const MOCK_DIVIDEND_TDS: DividendTdsSummaryResponse = {
  portfolio_id: 1,
  fy: '2025-26',
  period_start: '2025-04-01',
  period_end: '2026-03-31',
  threshold_inr: 5000,
  tds_rate_pct: 10,
  total_dividend_inr: 8900,
  total_estimated_tds_inr: 650,
  companies_above_5000_threshold: [
    {
      symbol: 'ITC.NS',
      total_dividend_inr: 6500,
      tds_applicable: true,
      estimated_tds_inr: 650,
      payout_count: 2,
    },
  ],
  companies: [
    {
      symbol: 'ITC.NS',
      total_dividend_inr: 6500,
      tds_applicable: true,
      estimated_tds_inr: 650,
      payout_count: 2,
    },
    {
      symbol: 'TCS.NS',
      total_dividend_inr: 2400,
      tds_applicable: false,
      estimated_tds_inr: 0,
      payout_count: 1,
    },
  ],
  warnings: [
    'Sec 194 TDS warning: ITC.NS FY 2025-26 dividends of Rs 6,500.00 exceed Rs 5,000 threshold; estimated 10% TDS = Rs 650.00.',
  ],
};

describe('Wave 8 — exportCsv.ts Bundle Split & Formula-Injection Protection', () => {
  it('contains zero heavy library imports (no jspdf, xlsx, recharts, or file-saver)', () => {
    const csvSource = fs.readFileSync(
      path.resolve(__dirname, '../lib/exportCsv.ts'),
      'utf-8'
    );
    expect(csvSource).not.toMatch(/\bfrom\s+['"](jspdf|xlsx|recharts|file-saver|react)['"]/);
    expect(csvSource).not.toMatch(/require\(['"](jspdf|xlsx|recharts|file-saver)['"]\)/);
  });

  it('neutralizes OWASP CSV formula injection payloads and quotes commas/quotes', () => {
    expect(escapeCsvCell('=SUM(A1:A10)')).toBe('"\'=SUM(A1:A10)"');
    expect(escapeCsvCell('+1+1')).toBe('"\'+1+1"');
    expect(escapeCsvCell('-2+3')).toBe('"\'-2+3"');
    expect(escapeCsvCell('@HYPERLINK("http://evil")')).toBe('"\'@HYPERLINK(""http://evil"")"');
    expect(escapeCsvCell('\n=1+1')).toBe('"\'\n=1+1"');
    expect(escapeCsvCell('\r=SUM(A1)')).toBe('"\'\r=SUM(A1)"');
    expect(escapeCsvCell(' =SUM(A1)')).toBe('"\' =SUM(A1)"');
    expect(escapeCsvCell('  +1+1')).toBe('"\'  +1+1"');
    expect(escapeCsvCell('\t-2+3')).toBe('"\'\t-2+3"');
    expect(escapeCsvCell('  @HYPERLINK("http://evil")')).toBe('"\'  @HYPERLINK(""http://evil"")"');
    expect(escapeCsvCell('RELIANCE, "NSE"')).toBe('"RELIANCE, ""NSE"""');
    expect(escapeCsvCell(null)).toBe('""');
  });

  it('serializes rows to RFC-4180 CSV and triggers download via CSVExporter', () => {
    const csv = rowsToCsv([
      { symbol: '=CMD', gain: 1250.5 },
      { symbol: 'TCS.NS', gain: 300 },
    ]);
    expect(csv).toBe('"symbol","gain"\r\n"\'=CMD","1250.5"\r\n"TCS.NS","300"');

    const createUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-csv');
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    CSVExporter.exportToCSV([{ symbol: 'INFY.NS', ltcg: 5000 }], 'schedule_112a');
    expect(createUrlSpy).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);

    createUrlSpy.mockRestore();
    revokeSpy.mockRestore();
    clickSpy.mockRestore();
  });
});

describe('Wave 8 — API Client ITR-2 & Sec 194 Dividend TDS Helpers', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('fetchItr2TaxReport GETs /portfolio/portfolios/{id}/tax-report/export with itr2_json format', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: MOCK_ITR2_REPORT });
    const res = await fetchItr2TaxReport(1, '2025-26');
    expect(getSpy).toHaveBeenCalledWith('/portfolio/portfolios/1/tax-report/export', {
      params: { fy: '2025-26', format: 'itr2_json' },
    });
    expect(res.ltcg_exemption_inr).toBe(125000);
    expect(res.schedule_112a_rows).toHaveLength(1);
  });

  it('downloadItr2Schedule112aCsvUrl builds exact itr2_csv export URL', () => {
    const url = downloadItr2Schedule112aCsvUrl(2, '2024-25');
    expect(url).toBe(
      `${API_BASE_URL}/portfolio/portfolios/2/tax-report/export?fy=2024-25&format=itr2_csv`
    );
  });

  it('fetchDividendTdsSummary GETs /portfolio/portfolios/{id}/dividends/tds-summary', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: MOCK_DIVIDEND_TDS });
    const res = await fetchDividendTdsSummary(1, '2025-26');
    expect(getSpy).toHaveBeenCalledWith('/portfolio/portfolios/1/dividends/tds-summary', {
      params: { fy: '2025-26' },
    });
    expect(res.companies_above_5000_threshold).toHaveLength(1);
    expect(res.total_estimated_tds_inr).toBe(650);
  });
});

describe('Wave 8 — Ledger Page ITR-2 Schedule 112A & Sec 194 Dividend TDS UI', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('renders ITR-2 Schedule 112A card, FY selector, CSV download link, JSON preview, and Sec 194 TDS alert badge', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockImplementation(async (url: string) => {
      if (url.includes('/portfolio/transactions')) return { data: { count: 0, transactions: [] } };
      if (url.includes('/portfolio/tax-lots')) return { data: { count: 0, lots: [] } };
      if (url.includes('/portfolio/realized-gains')) {
        return { data: { total_realized_pnl_net: 0, stcg_total: 0, ltcg_total: 0, disposals: [] } };
      }
      if (url.includes('/portfolio/xirr')) {
        return { data: { xirr: null, status: 'insufficient_cash_flows', reason: null, cash_flow_count: 0 } };
      }
      if (url.includes('/tax-report/export')) {
        return { data: MOCK_ITR2_REPORT };
      }
      if (url.includes('/dividends/tds-summary')) {
        return { data: MOCK_DIVIDEND_TDS };
      }
      return { data: null };
    });

    render(<PortfolioLedgerPage />);

    expect(await screen.findByTestId('itr2-tds-card')).toBeDefined();
    expect(await screen.findByTestId('sec194-tds-alert-badge')).toHaveTextContent(
      'Sec 194 TDS Alert: 1 company > ₹5,000'
    );

    const csvLink = screen.getByTestId('itr2-csv-download-link') as HTMLAnchorElement;
    expect(csvLink.getAttribute('href')).toContain('fy=2025-26&format=itr2_csv');

    // Toggle JSON preview
    fireEvent.click(screen.getByTestId('itr2-json-preview-btn'));
    const preview = await screen.findByTestId('itr2-json-preview');
    expect(preview.textContent).toContain('INE002A01018');
    expect(preview.textContent).toContain('upto_jun15');

    // Change FY selector triggers reload for 2024-25
    fireEvent.change(screen.getByTestId('itr2-fy-select'), { target: { value: '2024-25' } });
    await waitFor(() => {
      expect(getSpy).toHaveBeenCalledWith(
        '/portfolio/portfolios/1/tax-report/export',
        expect.objectContaining({ params: { fy: '2024-25', format: 'itr2_json' } })
      );
    });
    expect(csvLink.getAttribute('href')).toContain('fy=2024-25&format=itr2_csv');
  });
});
