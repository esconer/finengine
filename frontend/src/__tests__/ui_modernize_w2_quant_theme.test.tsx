import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';

vi.mock('next/link', () => ({
  default: ({ children, href, ...props }: any) => (
    <a href={typeof href === 'string' ? href : '#'} {...props}>
      {children}
    </a>
  ),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/dashboard',
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('recharts', () => {
  const Stub = ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="recharts-stub">{children}</div>
  );
  return {
    ResponsiveContainer: Stub,
    AreaChart: Stub,
    LineChart: Stub,
    BarChart: Stub,
    PieChart: Stub,
    ComposedChart: Stub,
    ScatterChart: Stub,
    Area: () => null,
    Line: () => null,
    Bar: () => null,
    Pie: () => null,
    Cell: () => null,
    Scatter: () => null,
    XAxis: () => null,
    YAxis: () => null,
    CartesianGrid: () => null,
    Tooltip: () => null,
    Legend: () => null,
    ReferenceLine: () => null,
  };
});

const apiMocks = vi.hoisted(() => ({
  apiGet: vi.fn(),
  getRealizedRisk: vi.fn(),
  getForecastRisk: vi.fn(),
  runStressTest: vi.fn(),
  getConcentrationMetrics: vi.fn(),
  getLiquidityMetrics: vi.fn(),
  getFactorExposure: vi.fn(),
  getRegime: vi.fn(),
  getTearSheet: vi.fn(),
  runBacktest: vi.fn(),
  getChain: vi.fn(),
  getSummary: vi.fn(),
  getPortfolio: vi.fn(),
  getPerformanceHistory: vi.fn(),
}));

vi.mock('@/lib/api', () => ({
  default: {
    get: apiMocks.apiGet,
    post: vi.fn().mockResolvedValue({ data: {} }),
  },
  apiClient: {
    get: apiMocks.apiGet,
    post: vi.fn().mockResolvedValue({ data: {} }),
  },
  analyticsApi: {
    getRealizedRisk: apiMocks.getRealizedRisk,
    getForecastRisk: apiMocks.getForecastRisk,
    runStressTest: apiMocks.runStressTest,
    getConcentrationMetrics: apiMocks.getConcentrationMetrics,
    getLiquidityMetrics: apiMocks.getLiquidityMetrics,
    getFactorExposure: apiMocks.getFactorExposure,
    getRegime: apiMocks.getRegime,
    getTearSheet: apiMocks.getTearSheet,
    runBacktest: apiMocks.runBacktest,
    getPerformanceHistory: apiMocks.getPerformanceHistory,
    runFastPairsScreen: vi.fn().mockResolvedValue({ pairs: [] }),
  },
  derivativesApi: {
    getChain: apiMocks.getChain,
    getSummary: apiMocks.getSummary,
    calculateGreeks: vi.fn().mockResolvedValue({}),
    calculateAmericanGreeks: vi.fn().mockResolvedValue({}),
    calculateStrategyPayoff: vi.fn().mockResolvedValue({ spot_grid: [], expiry_payoff: [] }),
  },
  portfolioApi: {
    getPortfolio: apiMocks.getPortfolio,
  },
  dataApi: {
    getHistory: vi.fn().mockResolvedValue({ dates: [], prices: [] }),
  },
}));

vi.mock('@/lib/store', () => ({
  usePortfolioStore: vi.fn(() => ({
    positions: [
      { ticker: 'RELIANCE.NS', weight: 0.6, quantity: 10, last_price: 2500, market_value: 25000 },
      { ticker: 'TCS.NS', weight: 0.4, quantity: 5, last_price: 3500, market_value: 17500 },
    ],
    totalValue: 42500,
    loading: false,
    fetchPortfolio: vi.fn(),
  })),
  useAnalyticsStore: vi.fn(() => ({
    realizedRisk: {
      portfolio: {
        annual_return: 0.14,
        annual_volatility: 0.16,
        sharpe_ratio: 1.25,
        sortino_ratio: 1.65,
        max_drawdown: -0.11,
        var_95: -0.021,
        cvar_95: -0.032,
        hit_ratio: 0.56,
      },
      full_history_portfolio: {
        annual_return: 0.15,
        annual_volatility: 0.17,
        sharpe_ratio: 1.3,
        sortino_ratio: 1.7,
      },
      positions: {},
      latest_observation_date: '2026-12-04',
    },
    loading: false,
    error: null,
    fetchRealizedRisk: vi.fn(),
  })),
  useUIStore: Object.assign(
    vi.fn((selector?: (s: any) => any) => {
      const state = {
        darkMode: false,
        experienceMode: 'pro',
        analyticsWindow: '1Y',
        toggleDarkMode: vi.fn(),
        setExperienceMode: vi.fn(),
        setAnalyticsWindow: vi.fn(),
        updateLastUpdated: vi.fn(),
        addNotification: vi.fn(),
      };
      return selector ? selector(state) : state;
    }),
    {
      getState: () => ({
        darkMode: false,
        experienceMode: 'pro',
        analyticsWindow: '1Y',
        toggleDarkMode: vi.fn(),
        setExperienceMode: vi.fn(),
        setAnalyticsWindow: vi.fn(),
        updateLastUpdated: vi.fn(),
        addNotification: vi.fn(),
      }),
    }
  ),
  useRiskMetrics: vi.fn(() => null),
}));

beforeEach(() => {
  vi.clearAllMocks();
  apiMocks.apiGet.mockResolvedValue({ data: {} });
  apiMocks.getPortfolio.mockResolvedValue({
    positions: [{ ticker: 'RELIANCE.NS', weight: 0.6 }, { ticker: 'TCS.NS', weight: 0.4 }],
    total_value: 42500,
  });
  apiMocks.getPerformanceHistory.mockResolvedValue({ dates: [], values: [] });
  apiMocks.getForecastRisk.mockResolvedValue({
    portfolio: { volatility_forecast: 0.18, var_forecast: -0.024, cvar_forecast: -0.035 },
    positions: {},
    latest_observation_date: '2026-12-04',
  });
  apiMocks.runStressTest.mockResolvedValue({
    portfolio_impact: -0.18,
    position_impacts: {},
    latest_observation_date: '2026-12-04',
  });
  apiMocks.getConcentrationMetrics.mockResolvedValue({
    herfindahl_index: 0.52,
    effective_positions: 1.92,
    largest_holding: 0.6,
    top_3: 1.0,
    sector_exposure: {},
    positions: {},
    latest_observation_date: '2026-12-04',
  });
  apiMocks.getLiquidityMetrics.mockResolvedValue({
    overall_score: 8.5,
    risk_level: 'Low',
    liquidation_time_days: '1 day',
    positions: { 'RELIANCE.NS': { score: 9.0, category: 'High' } },
    latest_observation_date: '2026-12-04',
  });
  apiMocks.getFactorExposure.mockResolvedValue({
    portfolio: { market: 1.08, alpha: 0.0002, annualized_alpha: 0.05 },
    r_squared: 0.78,
    positions: {},
    latest_observation_date: '2026-12-04',
  });
  apiMocks.getRegime.mockResolvedValue({
    as_of: '2026-12-04',
    current_regime: 'Calm',
    stability_pct: 74.0,
    regime_probabilities: { Calm: 75, Bull: 13, Crisis: 12 },
    realtime_ewma_vol: 0.103,
    realtime_parkinson_vol: 0.112,
    states: [
      { regime: 'Calm', ann_ret: 0.046, ann_vol: 0.103, historical_days_pct: 75 },
      { regime: 'Bull', ann_ret: 0.183, ann_vol: 0.148, historical_days_pct: 13 },
      { regime: 'Crisis', ann_ret: -0.288, ann_vol: 0.193, historical_days_pct: 12 },
    ],
    recent_history: [
      { date: '2026-12-02', regime: 'Calm' },
      { date: '2026-12-03', regime: 'Calm' },
      { date: '2026-12-04', regime: 'Calm' },
    ],
    observations: 1500,
  });
  apiMocks.getTearSheet.mockResolvedValue({
    window: { start: '2025-12-04', end: '2026-12-04' },
    holdings: { 'RELIANCE.NS': 0.6, 'TCS.NS': 0.4 },
    metrics: {
      total_return: 0.22,
      cagr: 0.15,
      sharpe: 1.25,
      sortino: 1.65,
      max_drawdown: -0.11,
      calmar: 1.36,
      volatility: 0.16,
    },
    full_history: null,
    relative_vs_nifty: { benchmark_sharpe: 0.9, benchmark_cagr: 0.12 },
    monthly_returns: {},
    underwater: [],
    methodology: 'test',
  });
  apiMocks.getChain.mockResolvedValue({
    symbol: 'NIFTY',
    spot_price: 24500,
    expiries: ['2026-12-31'],
    rows: [],
    as_of: '2026-12-04',
  });
  apiMocks.getSummary.mockResolvedValue({
    ban_list: [],
    as_of: '2026-12-04',
  });
});

describe('W2 Quant Theme Unification & MetricHelp Glossary Adoption', () => {
  it('wires sharpe_ratio, sortino_ratio, max_drawdown, var_95, cvar_95, and risk_score on realized-risk', async () => {
    const { default: RealizedRiskPage } = await import('@/app/dashboard/realized-risk/page');
    render(<RealizedRiskPage />);

    expect(await screen.findByTestId('metric-help-sharpe_ratio')).toBeTruthy();
    expect(screen.getByTestId('metric-help-sortino_ratio')).toBeTruthy();
    expect(screen.getByTestId('metric-help-max_drawdown')).toBeTruthy();
    expect(screen.getByTestId('metric-help-var_95')).toBeTruthy();
    expect(screen.getByTestId('metric-help-cvar_95')).toBeTruthy();
    expect(screen.getByTestId('metric-help-risk_score')).toBeTruthy();

    fireEvent.click(screen.getByTestId('metric-help-sharpe_ratio'));
    expect(screen.getByRole('dialog', { name: /Sharpe Ratio explanation/i })).toBeTruthy();
  });

  it('wires gjr_garch and var_95 on forecast-risk', async () => {
    const { default: ForecastRiskPage } = await import('@/app/dashboard/forecast-risk/page');
    render(<ForecastRiskPage />);

    expect(await screen.findByTestId('metric-help-gjr_garch')).toBeTruthy();
    expect(screen.getByTestId('metric-help-var_95')).toBeTruthy();
  });

  it('wires stress_impact on stress-testing', async () => {
    const { default: StressTestingPage } = await import('@/app/dashboard/stress-testing/page');
    render(<StressTestingPage />);

    expect(await screen.findByTestId('metric-help-stress_impact')).toBeTruthy();
  });

  it('wires option_greeks, pcr_max_pain, american_early_exercise and dual-mode classes on derivatives', async () => {
    const { default: DerivativesPage } = await import('@/app/dashboard/derivatives/page');
    const { container } = render(<DerivativesPage />);

    expect(await screen.findByTestId('metric-help-option_greeks')).toBeTruthy();
    expect(screen.getByTestId('metric-help-pcr_max_pain')).toBeTruthy();
    expect(screen.getByTestId('metric-help-american_early_exercise')).toBeTruthy();

    const html = container.innerHTML;
    expect(html).toContain('bg-white dark:bg-slate-900');
    expect(html).toContain('border-slate-200 dark:border-slate-800');
  });

  it('uses dual-mode light/dark classes on backtest page', async () => {
    const { default: BacktestPage } = await import('@/app/dashboard/backtest/page');
    const { container } = render(<BacktestPage />);

    await waitFor(() => {
      expect(screen.getByTestId('run-backtest-btn')).toBeTruthy();
    });

    const html = container.innerHTML;
    expect(html).toContain('bg-white dark:bg-slate-900');
    expect(html).toContain('border-slate-200 dark:border-slate-800');
  });

  it('wires sharpe_ratio, sortino_ratio, and max_drawdown on tear-sheet', async () => {
    const { default: TearSheetPage } = await import('@/app/dashboard/tear-sheet/page');
    render(<TearSheetPage />);

    expect(await screen.findByTestId('metric-help-sharpe_ratio')).toBeTruthy();
    expect(screen.getByTestId('metric-help-sortino_ratio')).toBeTruthy();
    expect(screen.getByTestId('metric-help-max_drawdown')).toBeTruthy();
  });

  it('wires hhi_concentration on concentration', async () => {
    const { default: ConcentrationPage } = await import('@/app/dashboard/concentration/page');
    render(<ConcentrationPage />);

    expect(await screen.findByTestId('metric-help-hhi_concentration')).toBeTruthy();
  });

  it('wires adv_liquidity on liquidity', async () => {
    const { default: LiquidityPage } = await import('@/app/dashboard/liquidity/page');
    render(<LiquidityPage />);

    expect(await screen.findByTestId('metric-help-adv_liquidity')).toBeTruthy();
  });

  it('wires factor_beta on factor-exposure', async () => {
    const { default: FactorExposurePage } = await import('@/app/dashboard/factor-exposure/page');
    render(<FactorExposurePage />);

    expect(await screen.findByTestId('metric-help-factor_beta')).toBeTruthy();
  });

  it('wires hmm_regime on regime', async () => {
    const { default: RegimePage } = await import('@/app/dashboard/regime/page');
    render(<RegimePage />);

    expect(await screen.findByTestId('metric-help-hmm_regime')).toBeTruthy();
  });

  it('wires cointegration_half_life on pairs', async () => {
    apiMocks.apiGet.mockResolvedValue({ data: { pairs: [], as_of: '2026-12-04' } });
    const { default: PairsPage } = await import('@/app/dashboard/pairs/page');
    render(<PairsPage />);

    expect(await screen.findByTestId('metric-help-cointegration_half_life')).toBeTruthy();
  });

  it('wires delivery_spike on india-flows', async () => {
    apiMocks.apiGet.mockResolvedValue({
      data: {
        flows: [],
        anomalies: [],
        data_status: 'available',
        as_of: '2026-12-04',
      },
    });
    const { default: IndiaFlowsPage } = await import('@/app/dashboard/india-flows/page');
    render(<IndiaFlowsPage />);

    expect(await screen.findByTestId('metric-help-delivery_spike')).toBeTruthy();
  });
});
