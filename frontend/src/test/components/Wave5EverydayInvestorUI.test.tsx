import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import React from 'react';

const axiosMocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('axios', () => ({
  default: {
    create: vi.fn(() => ({
      get: axiosMocks.get,
      post: axiosMocks.post,
      put: axiosMocks.put,
      delete: axiosMocks.delete,
      interceptors: {
        request: { use: vi.fn() },
        response: { use: vi.fn() },
      },
    })),
  },
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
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

const storeState = vi.hoisted(() => ({
  positions: [
    {
      id: 1,
      ticker: 'RELIANCE.NS',
      weight: 0.6,
      quantity: 100,
      buy_price: 2400,
      last_price: 2900,
      market_value: 290000,
      current_value_base: 290000,
      buy_price_base: 2400,
      last_price_base: 2900,
      total_cost_base: 240000,
      unrealized_gain_loss_base: 50000,
      unrealized_gain_loss_pct_base: 20.83,
      sector: 'Energy',
    },
    {
      id: 2,
      ticker: 'TCS.NS',
      weight: 0.4,
      quantity: 50,
      buy_price: 3500,
      last_price: 3800,
      market_value: 190000,
      current_value_base: 190000,
      buy_price_base: 3500,
      last_price_base: 3800,
      total_cost_base: 175000,
      unrealized_gain_loss_base: 15000,
      unrealized_gain_loss_pct_base: 8.57,
      sector: 'IT',
    },
  ],
  totalValue: 480000,
  fetchPortfolio: vi.fn().mockResolvedValue(undefined),
  updateLastUpdated: vi.fn(),
  clearCache: vi.fn(),
}));

vi.mock('@/lib/store', () => ({
  usePortfolioStore: Object.assign(
    () => ({
      positions: storeState.positions,
      fetchPortfolio: storeState.fetchPortfolio,
      isLoading: false,
      error: null,
      totalValue: storeState.totalValue,
    }),
    {
      getState: () => ({
        fetchPortfolio: storeState.fetchPortfolio,
      }),
    }
  ),
  useUIStore: (selector?: (s: { experienceMode: string; lastUpdated: null; updateLastUpdated: () => void; liveDataMode: boolean }) => unknown) => {
    const state = {
      experienceMode: 'everyday',
      lastUpdated: null,
      updateLastUpdated: storeState.updateLastUpdated,
      liveDataMode: true,
    };
    return typeof selector === 'function' ? selector(state) : state;
  },
  useAnalyticsStore: {
    getState: () => ({
      clearCache: storeState.clearCache,
    }),
  },
}));

vi.mock('@/hooks/useAnalytics', () => ({
  usePortfolioAnalytics: () => ({
    data: {
      summary: {
        realized_volatility: 0.16,
        instrument_volatility: 0.16,
        instrument_volatility_days: 252,
        sharpe_ratio: 1.1,
        max_drawdown: -0.12,
      },
      riskScore: null,
      realizedRisk: null,
      forecastRisk: null,
      concentration: { diversification_score: 72 },
    },
    loading: false,
    error: null,
    refresh: vi.fn(),
  }),
  usePerformanceData: () => ({ performanceData: [], loading: false }),
  useSectorAllocation: () => [
    { name: 'Energy', value: 290000 },
    { name: 'IT', value: 190000 },
  ],
}));

vi.mock('@/components/charts/PerformanceChart', () => ({
  PerformanceChart: () => <div data-testid="perf-chart-stub" />,
}));
vi.mock('@/components/charts/SectorAllocationChart', () => ({
  SectorAllocationChart: () => <div data-testid="sector-chart-stub" />,
}));
vi.mock('@/components/charts/RiskMetricsDisplay', () => ({
  RiskMetricsDisplay: () => <div data-testid="risk-metrics-stub" />,
}));

import { METRIC_GLOSSARY, MetricHelp } from '@/components/ui/MetricHelp';
import { portfolioApi, ledgerApi, analyticsApi } from '@/lib/api';
import DashboardSummary from '@/app/dashboard/page';
import PortfolioLedgerPage from '@/app/dashboard/ledger/page';
import OptimizePage from '@/app/dashboard/optimize/page';

describe('Wave 5B Everyday Investor UI', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe('1. MetricHelp glossary entries', () => {
    const requiredKeys = [
      'tri_benchmark',
      'ltcg_harvest',
      'statutory_charges',
      'inflow_rebalance',
    ] as const;

    it('contains all 4 Wave 5B plain-English glossary entries', () => {
      for (const key of requiredKeys) {
        const entry = METRIC_GLOSSARY[key];
        expect(entry).toBeDefined();
        expect(entry.label.length).toBeGreaterThan(3);
        expect(entry.plainEnglish.length).toBeGreaterThan(20);
        expect(entry.goodRange.length).toBeGreaterThan(10);
        expect(entry.formula.length).toBeGreaterThan(5);
      }
    });

    it('renders and opens popover via metric prop for each new glossary key', () => {
      for (const key of requiredKeys) {
        const { unmount } = render(<MetricHelp metric={key} />);
        const btn = screen.getByTestId(`metric-help-${key}`);
        fireEvent.click(btn);
        expect(screen.getByRole('dialog')).toBeDefined();
        expect(screen.getByText(METRIC_GLOSSARY[key].label)).toBeDefined();
        unmount();
      }
    });
  });

  describe('2. API client methods', () => {
    it('portfolioApi.getHealthBrief calls GET /portfolio/health-brief', async () => {
      const mockResp = {
        as_of: '2026-12-05',
        portfolio_value_inr: 480000,
        holdings_count: 2,
        benchmark_basis: 'NIFTY50_TRI',
        items: [],
      };
      axiosMocks.get.mockResolvedValueOnce({ data: mockResp });

      const result = await portfolioApi.getHealthBrief();
      expect(axiosMocks.get).toHaveBeenCalledWith('/portfolio/health-brief');
      expect(result).toEqual(mockResp);
    });

    it('ledgerApi.getTaxHarvest calls GET /portfolio/portfolios/1/tax-harvest with optional params', async () => {
      const mockResp = {
        ltcg_exemption_limit_inr: 125000,
        ltcg_exemption_remaining_inr: 90000,
        total_potential_tax_saved_inr: 11250,
        ltcg_cliff_alerts: [],
        ltcg_125k_harvest_plan: [],
        tax_loss_harvest_candidates: [],
      };
      axiosMocks.get.mockResolvedValueOnce({ data: mockResp });

      const result = await ledgerApi.getTaxHarvest(1, { as_of_date: '2026-12-05', fy_realized_ltcg_inr: 35000, brokerage_pct: 0.1 });
      expect(axiosMocks.get).toHaveBeenCalledWith('/portfolio/portfolios/1/tax-harvest', {
        params: { as_of_date: '2026-12-05', fy_realized_ltcg_inr: 35000, brokerage_pct: 0.1 },
      });
      expect(result).toEqual(mockResp);
    });

    it('portfolioApi.rebalancePortfolio preserves 2-arg payload and supports optional cost/tax/inflow options', async () => {
      axiosMocks.post.mockResolvedValue({ data: { success: true, total_portfolio_value: 100000, message: 'ok' } });

      await portfolioApi.rebalancePortfolio({ 'A.NS': 0.5, 'B.NS': 0.5 }, true);
      expect(axiosMocks.post).toHaveBeenNthCalledWith(1, '/portfolio/rebalance', {
        new_weights: { 'A.NS': 0.5, 'B.NS': 0.5 },
        dry_run: true,
      });

      await portfolioApi.rebalancePortfolio({ 'A.NS': 0.5, 'B.NS': 0.5 }, true, {
        include_costs_and_tax: true,
        brokerage_pct: 0.001,
        inflow_only_inr: 50000,
      });
      expect(axiosMocks.post).toHaveBeenNthCalledWith(2, '/portfolio/rebalance', {
        new_weights: { 'A.NS': 0.5, 'B.NS': 0.5 },
        dry_run: true,
        include_costs_and_tax: true,
        brokerage_pct: 0.001,
        inflow_only_inr: 50000,
      });
    });
  });

  describe('3. Dashboard Portfolio Health Brief strip', () => {
    it('renders severity badge, plain-English title/detail, and action_route deep link', async () => {
      vi.spyOn(analyticsApi, 'getRegime').mockRejectedValue(new Error('skip'));
      vi.spyOn(analyticsApi, 'getRiskContribution').mockRejectedValue(new Error('skip'));
      vi.spyOn(portfolioApi, 'getHealthBrief').mockResolvedValue({
        as_of: '2026-12-05',
        portfolio_value_inr: 480000,
        holdings_count: 2,
        benchmark_basis: 'NIFTY50_TRI',
        items: [
          {
            id: 'conc-1',
            severity: 'high',
            title: 'Single-stock concentration in RELIANCE.NS',
            detail: 'RELIANCE.NS is 60% of your portfolio — above the 25% comfort threshold.',
            action_label: 'Rebalance weights',
            action_route: '/dashboard/optimize',
          },
          {
            id: 'tax-1',
            severity: 'medium',
            title: '₹90,000 LTCG exemption remaining for FY26-27',
            detail: 'Review open long-term lots to harvest gains tax-free before March 31.',
            action_label: 'Open Tax Planner',
            action_route: '/dashboard/ledger',
          },
        ],
      });

      render(<DashboardSummary />);

      const strip = await screen.findByTestId('portfolio-health-brief');
      expect(within(strip).getByText('Portfolio Health Brief')).toBeDefined();
      expect(within(strip).getByText(/Single-stock concentration in RELIANCE\.NS/i)).toBeDefined();
      expect(within(strip).getByText(/above the 25% comfort threshold/i)).toBeDefined();
      expect(within(strip).getByText(/HIGH/i)).toBeDefined();
      const link = within(strip).getByRole('link', { name: /Rebalance weights/i });
      expect(link.getAttribute('href')).toBe('/dashboard/optimize');
    });

    it('gracefully hides Health Brief without crashing when getHealthBrief rejects', async () => {
      vi.spyOn(analyticsApi, 'getRegime').mockRejectedValue(new Error('skip'));
      vi.spyOn(analyticsApi, 'getRiskContribution').mockRejectedValue(new Error('skip'));
      vi.spyOn(portfolioApi, 'getHealthBrief').mockRejectedValue(new Error('offline'));

      render(<DashboardSummary />);

      await waitFor(() => {
        expect(screen.getByText('Portfolio Overview')).toBeDefined();
      });
      expect(screen.queryByTestId('portfolio-health-brief')).toBeNull();
    });
  });

  describe('4. Ledger Tax Harvest & LTCG Cliff Planner', () => {
    it('renders exemption remaining, potential tax saved, cliff alerts, 1.25L harvest plan, and loss candidates', async () => {
      vi.spyOn(portfolioApi, 'getTransactions').mockResolvedValue({ count: 0, transactions: [] });
      vi.spyOn(portfolioApi, 'getTaxLots').mockResolvedValue({ count: 0, lots: [] });
      vi.spyOn(portfolioApi, 'getRealizedGains').mockResolvedValue({
        total_realized_pnl_net: 0,
        stcg_total: 0,
        ltcg_total: 0,
        disposals: [],
      });
      vi.spyOn(portfolioApi, 'getXirr').mockResolvedValue({
        xirr: 0.145,
        status: 'computed',
        reason: null,
        cash_flow_count: 3,
      });
      vi.spyOn(ledgerApi, 'getTaxHarvest').mockResolvedValue({
        portfolio_id: 1,
        as_of_date: '2026-12-05',
        financial_year: 'FY2026-27',
        ltcg_exemption_limit_inr: 125000,
        ltcg_exemption_used_inr: 40000,
        ltcg_exemption_remaining_inr: 85000,
        total_potential_tax_saved_inr: 13680,
        ltcg_cliff_alerts: [
          {
            ticker: 'INFY.NS',
            buy_date: '2025-12-20',
            holding_days: 351,
            days_to_ltcg: 14,
            unrealized_gain_inr: 40000,
            tax_saved_by_waiting_inr: 3000,
          },
        ],
        ltcg_125k_harvest_plan: [
          {
            ticker: 'RELIANCE.NS',
            buy_date: '2024-06-15',
            holding_days: 538,
            quantity_to_harvest: 25,
            harvested_gain_inr: 60000,
            estimated_tax_saved_inr: 7500,
            round_trip_statutory_cost_inr: 420,
            net_benefit_inr: 7080,
          },
        ],
        tax_loss_harvest_candidates: [
          {
            ticker: 'HDFCBANK.NS',
            buy_date: '2026-08-01',
            holding_days: 126,
            loss_class: 'STCL',
            unrealized_loss_inr: -18000,
            estimated_tax_saved_inr: 3600,
          },
        ],
      });

      render(<PortfolioLedgerPage />);

      const planner = await screen.findByTestId('tax-harvest-planner');
      expect(within(planner).getByText(/Tax Harvest & LTCG Cliff Planner/i)).toBeDefined();
      expect(within(planner).getByTestId('metric-help-ltcg_harvest')).toBeDefined();
      expect(within(planner).getByText('₹85,000.00')).toBeDefined();
      expect(within(planner).getByText('₹13,680.00')).toBeDefined();
      expect(within(planner).getByText('STCL')).toBeDefined();
      expect(within(planner).getByText(/₹7,080\.00/)).toBeDefined();
      expect(within(planner).getByText('INFY.NS')).toBeDefined();
      expect(within(planner).getByText(/14d to LTCG/i)).toBeDefined();
      expect(within(planner).getByText('RELIANCE.NS')).toBeDefined();
      expect(within(planner).getByText('HDFCBANK.NS')).toBeDefined();
    });
  });

  describe('5. Optimize Cost- & Tax-Aware Rebalance Ticket + Inflow-Only Forwarding', () => {
    const optimizeFixture = {
      strategy: 'hrp',
      weights: { 'RELIANCE.NS': 0.5, 'TCS.NS': 0.5 },
      expected_annual_return: 0.14,
      expected_annual_volatility: 0.16,
      expected_sharpe: 0.9,
      solver: 'hrp-test',
      universe: ['RELIANCE.NS', 'TCS.NS'],
      current_weights: { 'RELIANCE.NS': 0.6, 'TCS.NS': 0.4 },
      trades_required: {
        'RELIANCE.NS': { current_weight: 0.6, recommended_weight: 0.5, weight_delta: -0.1 },
        'TCS.NS': { current_weight: 0.4, recommended_weight: 0.5, weight_delta: 0.1 },
      },
      data_status: 'available',
      disclaimer: 'For illustration only.',
    };

    const simWithCosts = {
      success: true,
      dry_run: true,
      message: 'Dry run complete',
      total_portfolio_value: 480000,
      total_turnover_pct: 0.1,
      total_buy_inr: 48000,
      total_sell_inr: 48000,
      orders: [
        {
          ticker: 'RELIANCE.NS',
          action: 'Sell',
          current_weight: 0.6,
          target_weight: 0.5,
          weight_delta: -0.1,
          current_quantity: 100,
          target_quantity: 83,
          shares_delta: -17,
          price: 2900,
          cash_delta: -48000,
        },
      ],
      cost_and_tax_summary: {
        included: true,
        inflow_only_mode: false,
        inflow_only_inr: null,
        total_statutory_charges_inr: 245.5,
        total_estimated_tax_inr: 1850.0,
        total_friction_inr: 2095.5,
        total_friction_bps: 43.7,
        basis: 'net_of_statutory_cost_and_fifo_tax',
      },
    };

    it('renders cost_and_tax_summary with MetricHelp and forwards inflow_only_inr only when > 0', async () => {
      vi.spyOn(analyticsApi, 'runOptimization').mockResolvedValue(optimizeFixture as never);
      const rebalSpy = vi
        .spyOn(portfolioApi, 'rebalancePortfolio')
        .mockResolvedValue(simWithCosts as never);

      render(<OptimizePage />);

      fireEvent.click(screen.getByRole('button', { name: /Run HRP/i }));
      await screen.findByTestId('apply-panel');

      fireEvent.click(screen.getByRole('button', { name: /Apply these trades/i }));
      const ticket = await screen.findByTestId('apply-ticket');
      expect(within(ticket).getByTestId('metric-help-inflow_rebalance')).toBeDefined();

      // Blank inflow_only_inr -> 2-arg call (100% backward compatible)
      fireEvent.click(within(ticket).getByTestId('apply-simulate'));
      await waitFor(() => {
        expect(rebalSpy).toHaveBeenCalledTimes(1);
      });
      expect(rebalSpy).toHaveBeenNthCalledWith(
        1,
        { 'RELIANCE.NS': 0.5, 'TCS.NS': 0.5 },
        true
      );

      // Cost and tax summary appears
      const costBox = await within(ticket).findByTestId('rebalance-cost-tax-summary');
      expect(within(costBox).getByTestId('metric-help-statutory_charges')).toBeDefined();
      expect(within(costBox).getByText(/₹245\.50/)).toBeDefined();
      expect(within(costBox).getByText(/₹1,850\.00/)).toBeDefined();
      expect(within(costBox).getByText(/43\.7\s*bps/i)).toBeDefined();

      // Enter New Cash Only (₹) > 0 -> forwards { inflow_only_inr: 50000 } on Simulate and Apply
      const inflowInput = within(ticket).getByTestId('inflow-only-input');
      fireEvent.change(inflowInput, { target: { value: '50000' } });

      // Changing inflow invalidates previous simulation, so Simulate first
      fireEvent.click(within(ticket).getByTestId('apply-simulate'));
      await waitFor(() => {
        expect(rebalSpy).toHaveBeenCalledTimes(2);
      });
      expect(rebalSpy).toHaveBeenNthCalledWith(
        2,
        { 'RELIANCE.NS': 0.5, 'TCS.NS': 0.5 },
        true,
        { inflow_only_inr: 50000 }
      );

      fireEvent.click(within(ticket).getByTestId('apply-confirm'));
      await waitFor(() => {
        expect(rebalSpy).toHaveBeenCalledTimes(3);
      });
      expect(rebalSpy).toHaveBeenNthCalledWith(
        3,
        { 'RELIANCE.NS': 0.5, 'TCS.NS': 0.5 },
        false,
        { inflow_only_inr: 50000 }
      );
    });
  });
});
