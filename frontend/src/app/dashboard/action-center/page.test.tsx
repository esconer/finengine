import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import ActionCenterPage from '@/app/dashboard/action-center/page';
import { ActionCenterWidget } from '@/components/dashboard/ActionCenterWidget';
import {
  decisionsApi,
  type ActionPlanResponse,
  type EvaluateTradeResponse,
} from '@/lib/api';
import { useUIStore } from '@/lib/store';

const navState = { search: '' };
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(navState.search),
}));

// eslint-disable-next-line @next/next/no-html-link-for-pages
vi.mock('next/link', () => ({
  default: ({
    children,
    href,
    ...rest
  }: {
    children: React.ReactNode;
    href: string;
    [key: string]: unknown;
  }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

const MOCK_DISCLOSURE =
  'Quantitative decision-support model based on historical market data, portfolio weights, and Indian tax rules (Sec 111A/112A). Not SEBI-registered investment advice.';

const SAMPLE_ACTION_PLAN: ActionPlanResponse = {
  status: 'ok',
  as_of: '2026-12-05T15:45:00Z',
  portfolio_id: null,
  portfolio_value_inr: 1850000,
  fresh_cash_inr: 0,
  target_method: 'hrp',
  cov_estimator: 'ledoit_wolf',
  fallback_reason: null,
  regime_context: {
    current_regime: 'calm',
    stability_pct: 88.4,
    crash_veto_applied: false,
    unavailable_reason: null,
  },
  onboarding_note: null,
  summary: {
    actionable_count: 2,
    wait_for_ltcg_count: 1,
    harvest_count: 0,
    total_buy_inr: 62700,
    total_sell_inr: 136900,
    estimated_tax_inr: 4120,
    estimated_statutory_cost_inr: 286.4,
    potential_tax_saved_inr: 19450,
    recommended_cash_reserve_pct: 0,
  },
  tickets: [
    {
      ticker: 'RELIANCE.NS',
      action: 'WAIT_FOR_LTCG',
      priority: 'high',
      current_weight_pct: 27.4,
      target_weight_pct: 20.0,
      delta_weight_pct: -7.4,
      delta_inr: -136900,
      current_price_inr: 2850,
      recommended_shares: 48,
      timing_signal: 'Wait 11 days for LTCG tax cliff (saves ₹4,180)',
      estimated_tax_inr: 0,
      estimated_tax_if_executed_now_inr: 11146.67,
      estimated_statutory_cost_inr: 152.3,
      net_benefit_rationale:
        'Exceeds 20% single-stock cap (27.4%), but waiting 11 days converts FIFO lot from 20% STCG to 12.5% LTCG.',
      plain_english_headline:
        'Trim RELIANCE by 48 shares (₹1,36,800) — Wait 11 days to save ₹4,180 in STCG tax',
      quantitative_drivers: {
        weight_breach_pct: 7.4,
        euler_risk_contribution_pct: 33.8,
        hhi_contribution: 0.0751,
        ltcg_cliff_days: 11,
        rsi_14: 62.4,
        trend_vs_200sma: 'above',
        adv_20d_inr: 18500000000,
        days_to_liquidate_at_10pct_adv: 0.01,
        regime_state: 'calm',
      },
    },
    {
      ticker: 'HDFCBANK.NS',
      action: 'ADD',
      priority: 'medium',
      current_weight_pct: 8.2,
      target_weight_pct: 14.0,
      delta_weight_pct: 5.8,
      delta_inr: 62700,
      current_price_inr: 1650,
      recommended_shares: 38,
      timing_signal: 'Execute now',
      estimated_tax_inr: 0,
      estimated_tax_if_executed_now_inr: null,
      estimated_statutory_cost_inr: 73.99,
      net_benefit_rationale: 'Underweight by 5.8% with low marginal risk contribution.',
      plain_english_headline: 'Add 38 shares of HDFCBANK (₹62,700) to reduce concentration',
      quantitative_drivers: {
        weight_breach_pct: 0,
        euler_risk_contribution_pct: 6.4,
        hhi_contribution: 0.0067,
        ltcg_cliff_days: null,
        rsi_14: 49.2,
        trend_vs_200sma: 'above',
        adv_20d_inr: 22000000000,
        days_to_liquidate_at_10pct_adv: 0.01,
        regime_state: 'calm',
      },
    },
    {
      ticker: 'UNPRICED.NS',
      action: 'TRIM',
      priority: 'low',
      current_weight_pct: 5.0,
      target_weight_pct: 3.0,
      delta_weight_pct: -2.0,
      delta_inr: -37000,
      current_price_inr: null,
      recommended_shares: null,
      timing_signal: 'Execute now',
      estimated_tax_inr: 0,
      estimated_tax_if_executed_now_inr: null,
      estimated_statutory_cost_inr: 0,
      net_benefit_rationale: 'Price unavailable in local data lake; share count omitted honestly.',
      plain_english_headline: 'Review UNPRICED.NS trim — latest market price unavailable',
      quantitative_drivers: {
        weight_breach_pct: 0,
        euler_risk_contribution_pct: null,
        hhi_contribution: 0.0025,
        ltcg_cliff_days: null,
        rsi_14: null,
        trend_vs_200sma: null,
        adv_20d_inr: null,
        days_to_liquidate_at_10pct_adv: null,
        regime_state: 'calm',
      },
    },
  ],
  fresh_cash_plan: null,
  before_after_projection: {
    before: {
      herfindahl_index: 0.1942,
      effective_positions: 5.15,
      max_single_weight_pct: 27.4,
      top_sector_weight_pct: 44.1,
      annualized_volatility_pct: 18.6,
      expected_sharpe: 0.84,
      max_risk_contribution_pct: 33.8,
    },
    after: {
      herfindahl_index: 0.141,
      effective_positions: 7.09,
      max_single_weight_pct: 20.0,
      top_sector_weight_pct: 37.8,
      annualized_volatility_pct: 16.2,
      expected_sharpe: 0.96,
      max_risk_contribution_pct: 22.1,
    },
    deltas: {
      herfindahl_index: -0.0532,
      effective_positions: 1.94,
      max_single_weight_pct: -7.4,
      top_sector_weight_pct: -6.3,
      annualized_volatility_pct: -2.4,
      expected_sharpe: 0.12,
      max_risk_contribution_pct: -11.7,
    },
    total_tax_and_cost_drag_inr: 4406.4,
    basis_note:
      'Before/After scored on identical aligned return sample and Ledoit-Wolf covariance (PA-2).',
  },
  data_quality_warnings: ['UNPRICED.NS has no verified market price; share count set to N/A.'],
  model_disclosure: MOCK_DISCLOSURE,
};

const SAMPLE_BUY_EVAL: EvaluateTradeResponse = {
  status: 'ok',
  as_of: '2026-12-05T15:50:00Z',
  ticker: 'INFY.NS',
  side: 'BUY',
  sizing_mode: 'auto_optimal_4cap',
  current_price_inr: 1800,
  proposed_amount_inr: 126000,
  proposed_shares: 70,
  held_quantity: 0,
  oversell_warning: false,
  message: null,
  fit_score: {
    score: 84,
    verdict: 'Strong Fit',
    sub_scores: {
      diversification_fit: 21,
      concentration_fit: 25,
      risk_vol_fit: 18,
      liquidity_timing_fit: 20,
    },
    measured_legs: 4,
    total_legs: 4,
  },
  sizing_caps: {
    caps: {
      inverse_vol: {
        weight_pct: 12.5,
        amount_inr: 231250,
        formula: 'sigma_book / (sigma_i * max(N_eff, 5))',
        unavailable_reason: null,
      },
      half_kelly: {
        weight_pct: 6.8,
        amount_inr: 126000,
        formula: '0.5 * (mu_i - r_f) / sigma_i^2',
        unavailable_reason: null,
      },
      concentration_sector: {
        weight_pct: 20.0,
        amount_inr: 370000,
        formula: 'min(max_single - w_0, max_sector - w_sector_0)',
        unavailable_reason: null,
      },
      adv_liquidity: {
        weight_pct: 100.0,
        amount_inr: 1500000000,
        formula: '0.10 * ADV_20d',
        unavailable_reason: null,
      },
    },
    binding_constraint: 'half_kelly',
    optimal_amount_inr: 126000,
    optimal_shares: 70,
  },
  marginal_impact: {
    avg_correlation_to_portfolio: 0.24,
    marginal_vol_delta_pct: -0.45,
    marginal_var_95_delta_pct: -0.32,
    marginal_cvar_95_delta_pct: -0.41,
    marginal_sharpe_delta: 0.045,
    marginal_hhi_delta: -0.0182,
    post_trade_weight_pct: 6.38,
    post_trade_sector_weight_pct: 22.4,
    sector_cap_breached: false,
  },
  timing_check: {
    timing_signal: 'Execute now',
    rsi_14: 54.2,
    close_vs_50sma_pct: 2.1,
    close_vs_200sma_pct: 6.8,
    atr_14_pct: 1.75,
    adv_20d_inr: 15000000000,
    regime_state: 'calm',
    ltcg_cliff_warning: null,
    fo_ban_status: 'not_checked_unavailable',
    fo_ban_reason: 'NSE MWPL/F&O ban feed is not yet wired in local data lake',
  },
  statutory_costs: {
    stt: 126,
    stamp_duty: 18.9,
    exchange_txn: 4.1,
    sebi: 0.13,
    gst: 0.76,
    brokerage: 0,
    total_inr: 149.89,
    schedule_date: '2026-12-05',
    fallback_reason: null,
  },
  tax_preview: null,
  warnings: [],
  fo_ban_status: 'not_checked_unavailable',
  fo_ban_reason: 'NSE MWPL/F&O ban feed is not yet wired in local data lake',
  model_disclosure: MOCK_DISCLOSURE,
};

const SAMPLE_SELL_EVAL: EvaluateTradeResponse = {
  ...SAMPLE_BUY_EVAL,
  ticker: 'RELIANCE.NS',
  side: 'SELL',
  sizing_mode: 'user_specified',
  current_price_inr: 2850,
  proposed_amount_inr: 142500,
  proposed_shares: 50,
  held_quantity: 100,
  sizing_caps: null,
  fit_score: {
    score: 64,
    verdict: 'Moderate Fit (Watch Constraints)',
    sub_scores: {
      diversification_fit: 18,
      concentration_fit: 25,
      risk_vol_fit: 16,
      liquidity_timing_fit: 5,
    },
    measured_legs: 4,
    total_legs: 4,
  },
  timing_check: {
    timing_signal: 'Wait 11 days for LTCG tax cliff (saves ₹4,180)',
    rsi_14: 62.4,
    close_vs_50sma_pct: 3.4,
    close_vs_200sma_pct: 9.1,
    atr_14_pct: 1.42,
    adv_20d_inr: 18500000000,
    regime_state: 'calm',
    ltcg_cliff_warning: {
      days_to_ltcg: 11,
      tax_saved_by_waiting_inr: 4180,
      message: 'Waiting 11 days converts FIFO lot(s) from 20% STCG to 12.5% LTCG, saving ₹4,180.',
    },
    fo_ban_status: 'not_checked_unavailable',
    fo_ban_reason: 'NSE MWPL/F&O ban feed is not yet wired in local data lake',
  },
  tax_preview: {
    stcg_gain_inr: 55733.33,
    ltcg_gain_inr: 0,
    estimated_stcg_tax_inr: 11146.67,
    estimated_ltcg_tax_inr: 0,
    total_estimated_tax_inr: 11146.67,
    lots_consumed: [
      {
        lot_id: 4,
        acquired_date: '2025-12-16',
        quantity_disposed: 50,
        unit_cost_inr: 1735.33,
        term_class: 'STCG',
        days_to_ltcg: 11,
        estimated_gain_inr: 55733.33,
        estimated_tax_inr: 11146.67,
      },
    ],
  },
};

describe('Portfolio Decision & Action Center Page', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    navState.search = '';
    useUIStore.setState({ experienceMode: 'simple' });
    window.history.replaceState({}, '', '/dashboard/action-center');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders Simple Mode with grouped Action Cards, 3 KPI delta pills, expandable numbers, honest N/A shares, and model_disclosure', async () => {
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);

    render(<ActionCenterPage />);

    // Sole H1
    const headings = screen.getAllByRole('heading', { level: 1 });
    expect(headings).toHaveLength(1);
    expect(headings[0].textContent).toContain('Portfolio Decision & Action Center');

    // Simple KPI pills
    const kpiPills = await screen.findByTestId('simple-kpi-pills');
    expect(within(kpiPills).getByText('Concentration Risk')).toBeDefined();
    expect(within(kpiPills).getByText('Expected Swings')).toBeDefined();
    expect(within(kpiPills).getByText('Tax & Charges')).toBeDefined();

    // Grouped cards: Do Now & Wait (Save Tax)
    const doNow = screen.getByTestId('group-do-now');
    expect(within(doNow).getByText(/Add 38 shares of HDFCBANK/i)).toBeDefined();

    const waitTax = screen.getByTestId('group-wait-tax');
    expect(within(waitTax).getByText(/Wait 11 days to save ₹4,180/i)).toBeDefined();

    // Honest N/A on unpriced holding (recommended_shares: null -> never fabricates 0)
    const unpricedShares = screen.getByTestId('ticket-shares-UNPRICED.NS');
    expect(unpricedShares.textContent).toBe('N/A');

    // Expand "Show numbers" disclosure on RELIANCE.NS
    expect(screen.queryByTestId('ticket-numbers-RELIANCE.NS')).toBeNull();
    fireEvent.click(screen.getByTestId('show-numbers-RELIANCE.NS'));
    const numbers = screen.getByTestId('ticket-numbers-RELIANCE.NS');
    expect(within(numbers).getByText(/33\.8%/)).toBeDefined();
    expect(within(numbers).getByText(/62\.4/)).toBeDefined();

    // Always-visible regulatory disclosure
    expect(screen.getByTestId('model-disclosure-banner').textContent).toContain(
      'Not SEBI-registered investment advice'
    );
  });

  it('renders Pro Mode quant controls, sortable Quantitative Driver Matrix, Before/After table with PA-2 note, and honest N/A', async () => {
    useUIStore.setState({ experienceMode: 'pro' });
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);

    render(<ActionCenterPage />);

    expect(await screen.findByTestId('pro-quant-controls')).toBeDefined();
    expect(screen.getByTestId('target-method-select')).toBeDefined();
    expect(screen.getByTestId('max-single-weight-slider')).toBeDefined();
    expect(screen.getByTestId('max-sector-weight-slider')).toBeDefined();

    // Before/After Risk Decomposition table with PA-2 basis note
    const baTable = screen.getByTestId('pro-before-after-table');
    expect(within(baTable).getByText(/Herfindahl Index/i)).toBeDefined();
    expect(screen.getByTestId('pa2-basis-note').textContent).toContain('PA-2');

    // Quantitative Driver Matrix & honest N/A shares
    const matrix = screen.getByTestId('pro-driver-matrix');
    expect(within(matrix).getByTestId('export-matrix-csv-btn')).toBeDefined();
    expect(within(matrix).getByTestId('matrix-shares-UNPRICED.NS').textContent).toBe('N/A');
  });

  it('forwards fresh cash deployment amount and renders Fresh Cash Buys allocations', async () => {
    const planWithCash: ActionPlanResponse = {
      ...SAMPLE_ACTION_PLAN,
      fresh_cash_inr: 100000,
      fresh_cash_plan: {
        fresh_cash_inr: 100000,
        deployed_inr: 98420,
        unallocated_residual_inr: 1580,
        estimated_statutory_cost_inr: 116.14,
        capital_gains_tax_inr: 0,
        tax_avoided_note: 'Inflow-only deployment reduces concentration without triggering capital gains tax.',
        allocations: [
          {
            ticker: 'HDFCBANK.NS',
            current_weight_pct: 8.2,
            post_inflow_weight_pct: 11.4,
            target_weight_pct: 14.0,
            allocation_inr: 62700,
            recommended_shares: 38,
            current_price_inr: 1650,
            statutory_cost_inr: 73.99,
            rationale: 'Largest underweight gap (-5.8%) with low marginal risk contribution.',
          },
        ],
      },
    };

    const spy = vi
      .spyOn(decisionsApi, 'getActionPlan')
      .mockResolvedValueOnce(SAMPLE_ACTION_PLAN)
      .mockResolvedValueOnce(planWithCash);

    render(<ActionCenterPage />);
    await screen.findByTestId('simple-kpi-pills');

    fireEvent.change(screen.getByTestId('fresh-cash-input'), { target: { value: '100000' } });
    fireEvent.click(screen.getByTestId('generate-plan-btn'));

    await waitFor(() => {
      expect(spy).toHaveBeenCalledTimes(2);
    });
    expect(spy).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ fresh_cash_inr: 100000, tax_aware: true })
    );

    const cashSection = await screen.findByTestId('fresh-cash-buys-section');
    expect(within(cashSection).getByTestId('fresh-cash-card-HDFCBANK.NS')).toBeDefined();
    expect(within(cashSection).getByText(/38 shares/i)).toBeDefined();
  });

  it('evaluates BUY trade in blank-amount auto 4-Cap sizing mode and shows Pro 4-Cap breakdown + fo_ban_status', async () => {
    useUIStore.setState({ experienceMode: 'pro' });
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);
    const evalSpy = vi.spyOn(decisionsApi, 'evaluateTrade').mockResolvedValue(SAMPLE_BUY_EVAL);

    render(<ActionCenterPage />);
    await screen.findByTestId('pro-driver-matrix');

    fireEvent.click(screen.getByTestId('tab-trade-evaluator'));
    fireEvent.change(screen.getByTestId('eval-ticker-input'), { target: { value: 'INFY.NS' } });
    fireEvent.click(screen.getByTestId('evaluate-trade-btn'));

    await waitFor(() => {
      expect(evalSpy).toHaveBeenCalledTimes(1);
    });
    const callArg = evalSpy.mock.calls[0][0];
    expect(callArg.ticker).toBe('INFY.NS');
    expect(callArg.side).toBe('BUY');
    expect(callArg.amount_inr).toBeUndefined();
    expect(callArg.shares).toBeUndefined();

    const fitBadge = await screen.findByTestId('portfolio-fit-badge');
    expect(fitBadge.textContent).toContain('84 / 100');
    expect(fitBadge.textContent).toContain('Strong Fit');

    // Pro 4-Cap breakdown + binding constraint + honest F&O ban disclosure
    const caps = screen.getByTestId('four-cap-sizing-breakdown');
    expect(caps.textContent).toContain('Half-Kelly Cap');
    expect(screen.getByTestId('fo-ban-disclosure').textContent).toContain(
      'not_checked_unavailable'
    );
  });

  it('evaluates SELL trade with LTCG cliff warning and Pro FIFO Lot Tax Preview', async () => {
    useUIStore.setState({ experienceMode: 'pro' });
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);
    const evalSpy = vi.spyOn(decisionsApi, 'evaluateTrade').mockResolvedValue(SAMPLE_SELL_EVAL);

    render(<ActionCenterPage />);
    await screen.findByTestId('pro-driver-matrix');

    fireEvent.click(screen.getByTestId('tab-trade-evaluator'));
    fireEvent.click(screen.getByTestId('eval-side-sell'));
    fireEvent.change(screen.getByTestId('eval-ticker-input'), {
      target: { value: 'RELIANCE.NS' },
    });
    fireEvent.change(screen.getByTestId('eval-shares-input'), { target: { value: '50' } });
    fireEvent.click(screen.getByTestId('evaluate-trade-btn'));

    await waitFor(() => {
      expect(evalSpy).toHaveBeenCalledWith(
        expect.objectContaining({ ticker: 'RELIANCE.NS', side: 'SELL', shares: 50 })
      );
    });

    const cliff = await screen.findByTestId('ltcg-cliff-warning');
    expect(cliff.textContent).toContain('Wait 11 days');
    expect(cliff.textContent).toContain('4,180');

    const fifo = screen.getByTestId('fifo-lot-tax-preview');
    expect(fifo.textContent).toContain('2025-12-16');
    expect(fifo.textContent).toContain('STCG');
  });

  it('renders clean empty portfolio onboarding state with link to /portfolio/manage and model_disclosure', async () => {
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue({
      ...SAMPLE_ACTION_PLAN,
      status: 'empty_portfolio',
      portfolio_value_inr: 0,
      onboarding_note: 'Add your first holding to unlock prioritized actions.',
      tickets: [],
      before_after_projection: null,
      data_quality_warnings: [],
    });

    render(<ActionCenterPage />);

    const empty = await screen.findByTestId('empty-portfolio-state');
    expect(empty.textContent).toContain('Add your first holding');
    const cta = screen.getByTestId('empty-portfolio-cta');
    expect(cta.getAttribute('href')).toBe('/portfolio/manage');
    expect(screen.getByTestId('model-disclosure-banner').textContent).toContain(
      'Not SEBI-registered investment advice'
    );
  });

  it('auto-switches to Trade Evaluator and triggers evaluation when ?ticker=RELIANCE.NS&side=BUY is in URL', async () => {
    window.history.replaceState({}, '', '/dashboard/action-center?ticker=RELIANCE.NS&side=BUY');
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);
    const evalSpy = vi.spyOn(decisionsApi, 'evaluateTrade').mockResolvedValue({
      ...SAMPLE_BUY_EVAL,
      ticker: 'RELIANCE.NS',
    });

    render(<ActionCenterPage />);

    await waitFor(() => {
      expect(evalSpy).toHaveBeenCalledWith(
        expect.objectContaining({ ticker: 'RELIANCE.NS', side: 'BUY' })
      );
    });
    expect(await screen.findByTestId('eval-result-panel')).toBeDefined();
  });

  it('updates Trade Evaluator immediately on in-route searchParams change (?ticker=TCS&side=BUY)', async () => {
    vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);
    const evalSpy = vi.spyOn(decisionsApi, 'evaluateTrade').mockResolvedValue({
      ...SAMPLE_BUY_EVAL,
      ticker: 'TCS',
    });

    const { rerender } = render(<ActionCenterPage />);
    await screen.findByTestId('simple-kpi-pills');
    expect(evalSpy).not.toHaveBeenCalled();

    navState.search = 'ticker=TCS&side=BUY';
    rerender(<ActionCenterPage />);

    await waitFor(() => {
      expect(evalSpy).toHaveBeenCalledWith(
        expect.objectContaining({ ticker: 'TCS', side: 'BUY' })
      );
    });
    expect((screen.getByTestId('eval-ticker-input') as HTMLInputElement).value).toBe('TCS');
    expect(await screen.findByTestId('eval-result-panel')).toBeDefined();
  });

  it('renders compact ActionCenterWidget with top 3 rows, inline fresh cash input, and link to /dashboard/action-center', async () => {
    const spy = vi.spyOn(decisionsApi, 'getActionPlan').mockResolvedValue(SAMPLE_ACTION_PLAN);

    render(<ActionCenterWidget />);

    const widget = await screen.findByTestId('action-center-widget');
    expect(within(widget).getByText('Portfolio Action Plan')).toBeDefined();
    expect(within(widget).getByTestId('widget-regime-pill').textContent).toContain('Calm Regime');
    expect(within(widget).getByTestId('widget-ticket-RELIANCE.NS')).toBeDefined();
    expect(within(widget).getByTestId('widget-ticket-UNPRICED.NS').textContent).toContain('N/A');

    fireEvent.change(within(widget).getByTestId('widget-fresh-cash-input'), {
      target: { value: '50000' },
    });
    fireEvent.click(within(widget).getByTestId('widget-plan-btn'));

    await waitFor(() => {
      expect(spy).toHaveBeenCalledWith(
        expect.objectContaining({ fresh_cash_inr: 50000, tax_aware: true })
      );
    });
  });
});
