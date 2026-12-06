import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import React from 'react';
import apiClient, {
  fetchMfXray,
  fetchPortfolioMfXray,
  runGoalPlanner,
  importCasPdf,
  type MfXrayResponse,
  type GoalPlannerResponse,
  type CasImportResponse,
} from '@/lib/api';
import { MetricHelp, METRIC_GLOSSARY } from '@/components/ui/MetricHelp';
import MutualFundsPage from '@/app/dashboard/mutual-funds/page';
import MonteCarloPage from '@/app/dashboard/monte-carlo/page';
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

const MOCK_XRAY_RESPONSE: MfXrayResponse = {
  portfolio_id: '1',
  total_value_inr: 1_050_000,
  direct_equity_value_inr: 250_000,
  mutual_fund_value_inr: 800_000,
  lookthrough_holdings: [
    {
      isin: 'INE040A01034',
      name: 'HDFC Bank Ltd',
      sector: 'Financial Services',
      direct_value_inr: 250_000,
      mf_value_inr: 95_000,
      total_value_inr: 345_000,
      total_weight_pct: 32.86,
      sources: [
        { type: 'direct', name: 'HDFC Bank Ltd', symbol: 'HDFCBANK', value_inr: 250_000 },
        {
          type: 'mutual_fund',
          scheme_code: '122639',
          isin: 'INF879O01027',
          name: 'PPFAS Flexi Cap',
          weight_in_fund_pct: 8.2,
          value_inr: 95_000,
        },
      ],
    },
    {
      isin: 'INE002A01018',
      name: 'Reliance Industries Ltd',
      sector: 'Oil & Gas',
      direct_value_inr: 0,
      mf_value_inr: 72_000,
      total_value_inr: 72_000,
      total_weight_pct: 6.86,
      sources: [
        {
          type: 'mutual_fund',
          scheme_code: '120716',
          isin: 'INF789F01XA0',
          name: 'UTI Nifty 50 Index',
          weight_in_fund_pct: 9.1,
          value_inr: 72_000,
        },
      ],
    },
  ],
  sector_exposure: [
    { sector: 'Financial Services', value_inr: 410_000, weight_pct: 39.05 },
    { sector: 'Information Technology', value_inr: 185_000, weight_pct: 17.62 },
  ],
  overlap_matrix: [
    {
      scheme_a: '122639',
      scheme_b: '120716',
      scheme_a_name: 'PPFAS Flexi Cap',
      scheme_b_name: 'UTI Nifty 50 Index',
      overlap_pct: 34.5,
      common_holdings: [
        {
          isin: 'INE040A01034',
          name: 'HDFC Bank Ltd',
          weight_a_pct: 8.2,
          weight_b_pct: 11.4,
          overlap_weight_pct: 8.2,
        },
        {
          isin: 'INE009A01021',
          name: 'Infosys Ltd',
          weight_a_pct: 5.1,
          weight_b_pct: 6.0,
          overlap_weight_pct: 5.1,
        },
      ],
    },
  ],
  ter_audit: {
    expected_cagr_pct: 12.0,
    schemes: [
      {
        scheme_code: '122640',
        isin: 'INF879O01019',
        scheme_name: 'Parag Parikh Flexi Cap Fund - Regular Plan',
        plan_type: 'Regular',
        value_inr: 500_000,
        regular_ter_pct: 1.33,
        direct_ter_pct: 0.62,
        ter_spread_pct: 0.71,
        paired_scheme_code: '122639',
        annual_drag_inr: 3550,
        ten_year_compounded_savings_inr: 96_420,
      },
      {
        scheme_code: '999999',
        isin: null,
        scheme_name: 'Unmapped Scheme Without Lake TER',
        plan_type: null,
        value_inr: 300_000,
        regular_ter_pct: null,
        direct_ter_pct: null,
        ter_spread_pct: null,
        paired_scheme_code: null,
        annual_drag_inr: null,
        ten_year_compounded_savings_inr: null,
      },
    ],
    total_annual_ter_drag_inr: 3550,
    total_10y_compounded_savings_inr: 96_420,
    regular_plan_count: 1,
  },
  warnings: ['1 Regular plan detected — switching to Direct can save ₹96,420 over 10Y.'],
};

const MOCK_GOAL_RESPONSE: GoalPlannerResponse = {
  horizon_years: 15,
  inflation_pct: 5.4,
  inflation_source: 'MoSPI CPI (live)',
  risk_free_rate_pct: 6.75,
  risk_free_source: 'RBI 91D T-Bill',
  total_invested_inr: 9_820_000,
  target_goal_today_inr: 10_000_000,
  inflation_adjusted_target_inr: 22_015_000,
  probability_of_success_pct: 74.2,
  real_post_tax_percentiles: {
    p10: 7_200_000,
    p25: 9_600_000,
    p50: 12_800_000,
    p75: 16_900_000,
    p90: 21_400_000,
  },
  nominal_post_tax_percentiles: {
    p10: 15_850_000,
    p25: 21_130_000,
    p50: 28_180_000,
    p75: 37_200_000,
    p90: 47_110_000,
  },
  estimated_median_ltcg_tax_inr: 2_150_000,
  yearly_fan_chart: [
    { year: 1, invested_inr: 800_000, real_p10: 710_000, real_p50: 840_000, real_p90: 980_000, nominal_p50: 885_000 },
    { year: 15, invested_inr: 9_820_000, real_p10: 7_200_000, real_p50: 12_800_000, real_p90: 21_400_000, nominal_p50: 28_180_000 },
  ],
  required_monthly_sip_for_80pct_inr: 29_500,
  warnings: ['Consider a 10% step-up or ₹4,500 higher SIP to clear 80% success odds.'],
};

const MOCK_CAS_RESPONSE: CasImportResponse = {
  status: 'ok',
  dry_run: true,
  provider: 'cams_kfintech',
  folios_parsed: 3,
  transactions_parsed: 24,
  transactions_imported: 0,
  duplicates_skipped: 2,
  holdings_summary: [
    {
      isin: 'INF879O01027',
      scheme_name: 'Parag Parikh Flexi Cap Direct Growth',
      folio: '10293847/12',
      units: 1245.5,
    },
  ],
  warnings: ['2 duplicate transactions skipped via idempotency key.'],
};

describe('Wave 7 — MetricHelp Glossary Entries', () => {
  const wave7Keys = [
    'mf_xray_overlap',
    'ter_drag_10y',
    'real_post_tax_sip',
    'sec112a_grandfathering',
  ] as const;

  it.each(wave7Keys)('renders and opens glossary popover for %s', (key) => {
    expect(METRIC_GLOSSARY[key]).toBeDefined();
    render(<MetricHelp metric={key} />);

    const trigger = screen.getByTestId(`metric-help-${key}`);
    fireEvent.click(trigger);

    expect(screen.getByText(METRIC_GLOSSARY[key].label)).toBeDefined();
    expect(screen.getByText(METRIC_GLOSSARY[key].plainEnglish)).toBeDefined();

    fireEvent.click(screen.getByText('Show formula & pro details'));
    expect(screen.getByText(METRIC_GLOSSARY[key].formula)).toBeDefined();
  });
});

describe('Wave 7 — API Client Contracts', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('fetchMfXray POSTs to /mutual-funds/xray with expected payload', async () => {
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValueOnce({ data: MOCK_XRAY_RESPONSE });
    const payload = {
      direct_equities: [{ symbol: 'HDFCBANK', value_inr: 250_000 }],
      mutual_funds: [{ scheme_code: '122639', value_inr: 500_000 }],
      expected_cagr_pct: 12,
    };

    const res = await fetchMfXray(payload);
    expect(postSpy).toHaveBeenCalledWith('/mutual-funds/xray', payload);
    expect(res.total_value_inr).toBe(1_050_000);
  });

  it('fetchPortfolioMfXray GETs /mutual-funds/portfolios/{id}/xray', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: MOCK_XRAY_RESPONSE });

    const res = await fetchPortfolioMfXray(7);
    expect(getSpy).toHaveBeenCalledWith('/mutual-funds/portfolios/7/xray');
    expect(res.ter_audit.regular_plan_count).toBe(1);
  });

  it('runGoalPlanner POSTs to /analytics/goal-planner with expected payload', async () => {
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValueOnce({ data: MOCK_GOAL_RESPONSE });
    const payload = {
      initial_corpus_inr: 500_000,
      monthly_sip_inr: 25_000,
      annual_step_up_pct: 10,
      horizon_years: 15,
      target_goal_today_inr: 10_000_000,
      expected_annual_return_pct: 12,
      annual_volatility_pct: 16,
      inflation_pct: null,
      apply_indian_ltcg_tax: true,
    };

    const res = await runGoalPlanner(payload);
    expect(postSpy).toHaveBeenCalledWith('/analytics/goal-planner', payload);
    expect(res.probability_of_success_pct).toBe(74.2);
  });

  it('importCasPdf POSTs multipart FormData to /portfolio/portfolios/{id}/import-cas', async () => {
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValueOnce({ data: MOCK_CAS_RESPONSE });
    const pdfFile = new File(['%PDF-1.4 mock'], 'cas_statement.pdf', { type: 'application/pdf' });

    const res = await importCasPdf(3, pdfFile, { password: 'PAN1234X', dryRun: true });

    expect(postSpy).toHaveBeenCalledTimes(1);
    const [url, body, config] = postSpy.mock.calls[0];
    expect(url).toBe('/portfolio/portfolios/3/import-cas');
    expect(body).toBeInstanceOf(FormData);
    const fd = body as FormData;
    expect(fd.get('file')).toBe(pdfFile);
    expect(fd.get('password')).toBe('PAN1234X');
    expect(fd.get('dry_run')).toBe('true');
    expect(config?.headers).toEqual({ 'Content-Type': 'multipart/form-data' });
    expect(res.folios_parsed).toBe(3);
  });
});

describe('Wave 7 — Dashboard UI Panels', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('MutualFundsPage: switches to Portfolio X-Ray & TER Audit tab and renders X-Ray results', async () => {
    vi.spyOn(apiClient, 'get').mockImplementation(async (url: string) => {
      if (url.includes('/mutual-funds/portfolios/1/xray')) {
        return { data: MOCK_XRAY_RESPONSE };
      }
      if (url.includes('/mutual-funds/aum')) {
        return { data: { count: 0, records: [] } };
      }
      return { data: { data_status: 'available', as_of: '2026-12-05', count: 0, schemes: [] } };
    });

    render(<MutualFundsPage />);

    fireEvent.click(screen.getByTestId('mf-xray-tab'));
    expect(screen.getByTestId('mf-xray-tab-panel')).toBeDefined();
    expect(screen.getByTestId('metric-help-mf_xray_overlap')).toBeDefined();
    expect(screen.getByTestId('metric-help-ter_drag_10y')).toBeDefined();

    fireEvent.click(screen.getByTestId('run-portfolio-xray-btn'));

    const resultsEl = await screen.findByTestId('mf-xray-results');
    expect(resultsEl).toBeDefined();
    expect(screen.getByText('HDFC Bank Ltd')).toBeDefined();
    expect(screen.getAllByText('Financial Services').length).toBeGreaterThanOrEqual(1);
    // Object-array sources formatted cleanly (never "[object Object]")
    expect(resultsEl.textContent).not.toContain('[object Object]');
    expect(screen.getByText(/Direct \(HDFCBANK\), PPFAS Flexi Cap \(8\.2%\)/)).toBeDefined();
    // Object-array common_holdings renders count (2) safely + overlap %
    expect(screen.getByText('34.5%')).toBeDefined();
    expect(screen.getByText('2')).toBeDefined();
    // TER audit handles both populated regular_ter_pct and nullable lake fields safely
    expect(screen.getByText('1.33%')).toBeDefined();
    expect(screen.getByText('0.62%')).toBeDefined();
    expect(screen.getByText('Unmapped Scheme Without Lake TER')).toBeDefined();
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(4);
    expect(screen.getByTestId('ter-savings-highlight')).toHaveTextContent('₹96,420.00');
    expect(screen.getByTestId('mf-xray-warnings')).toHaveTextContent('1 Regular plan detected');
  });

  it('MonteCarloPage: switches to Real Post-Tax SIP & Goal Planner tab and renders results', async () => {
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValueOnce({ data: MOCK_GOAL_RESPONSE });

    render(<MonteCarloPage />);

    fireEvent.click(screen.getByTestId('goal-planner-tab'));
    expect(screen.getByTestId('goal-planner-panel')).toBeDefined();
    expect(screen.getByTestId('metric-help-real_post_tax_sip')).toBeDefined();

    fireEvent.change(screen.getByLabelText('Monthly SIP (₹)'), { target: { value: '30000' } });
    fireEvent.click(screen.getByTestId('run-goal-planner-btn'));

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/analytics/goal-planner',
        expect.objectContaining({
          monthly_sip_inr: 30000,
          inflation_pct: null,
          apply_indian_ltcg_tax: true,
        })
      );
    });

    expect(await screen.findByTestId('goal-planner-results')).toBeDefined();
    expect(screen.getByText('74.2%')).toBeDefined();
    expect(screen.getByText(/MoSPI CPI \(live\)/)).toBeDefined();
    expect(screen.getByText('₹29,500')).toBeDefined();
    expect(screen.getByText('Year 15')).toBeDefined();
  });

  it('PortfolioLedgerPage: renders Local CAS PDF Import card and previews CAS import', async () => {
    vi.spyOn(apiClient, 'get').mockImplementation(async (url: string) => {
      if (url.includes('/portfolio/transactions')) return { data: { count: 0, transactions: [] } };
      if (url.includes('/portfolio/tax-lots')) return { data: { count: 0, lots: [] } };
      if (url.includes('/portfolio/realized-gains')) {
        return { data: { total_realized_pnl_net: 0, stcg_total: 0, ltcg_total: 0, disposals: [] } };
      }
      if (url.includes('/portfolio/xirr')) {
        return { data: { xirr: null, status: 'insufficient_cash_flows', reason: null, cash_flow_count: 0 } };
      }
      return { data: null };
    });
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValueOnce({ data: MOCK_CAS_RESPONSE });

    render(<PortfolioLedgerPage />);

    expect(await screen.findByTestId('cas-pdf-import-card')).toBeDefined();
    expect(screen.getByTestId('metric-help-sec112a_grandfathering')).toBeDefined();
    expect(
      screen.getAllByText(/Decrypted 100% locally — password is never stored or uploaded/).length
    ).toBeGreaterThanOrEqual(1);

    const fileInput = screen.getByLabelText('CAS PDF File (.pdf)');
    const pdfFile = new File(['%PDF-1.4 test'], 'my_cas.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [pdfFile] } });

    fireEvent.change(screen.getByLabelText(/PDF Password \(Optional\)/), {
      target: { value: 'ABCDE1234F' },
    });

    fireEvent.click(screen.getByTestId('cas-import-submit-btn'));

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/portfolio/portfolios/1/import-cas',
        expect.any(FormData),
        expect.objectContaining({ headers: { 'Content-Type': 'multipart/form-data' } })
      );
    });

    expect(await screen.findByTestId('cas-import-result')).toBeDefined();
    expect(screen.getByText('Parag Parikh Flexi Cap Direct Growth')).toBeDefined();
    expect(screen.getByText('INF879O01027')).toBeDefined();
    expect(screen.getByText('10293847/12')).toBeDefined();
  });
});
