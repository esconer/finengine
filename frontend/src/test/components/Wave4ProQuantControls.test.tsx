import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MetricHelp, METRIC_GLOSSARY } from '@/components/ui/MetricHelp';
import { useUIStore } from '@/lib/store';

const mocks = vi.hoisted(() => ({
  apiGet: vi.fn(),
  runOptimization: vi.fn(),
  getTailDependence: vi.fn(),
  getSummary: vi.fn(),
  getChain: vi.fn(),
  calculateGreeks: vi.fn(),
  calculatePayoff: vi.fn(),
  priceQuantlibOption: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(''),
}));

vi.mock('@/lib/exportUtils', () => ({
  exportToCsv: vi.fn(),
  printTearSheet: vi.fn(),
}));

vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  ScatterChart: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Scatter: () => <div />,
  BarChart: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Bar: () => <div />,
  LineChart: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Line: () => <div />,
  AreaChart: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Area: () => <div />,
  ReferenceLine: () => <div />,
  XAxis: () => <div />,
  YAxis: () => <div />,
  CartesianGrid: () => <div />,
  Tooltip: () => <div />,
  Legend: () => <div />,
  Cell: () => <div />,
}));

vi.mock('@/lib/api', () => ({
  default: { get: mocks.apiGet },
  analyticsApi: {
    runOptimization: mocks.runOptimization,
    getTailDependence: mocks.getTailDependence,
  },
  portfolioApi: {
    rebalancePortfolio: vi.fn(),
    getPortfolio: vi.fn(),
  },
  dataApi: {
    getBatchStockData: vi.fn(),
  },
  derivativesApi: {
    getSummary: mocks.getSummary,
    getChain: mocks.getChain,
    calculateGreeks: mocks.calculateGreeks,
    calculatePayoff: mocks.calculatePayoff,
    priceQuantlibOption: mocks.priceQuantlibOption,
  },
}));

describe('Wave 4 Pro Quant Lab — MetricHelp glossary entries', () => {
  const keys = [
    'cov_shrinkage',
    'kendall_copula',
    'gjr_garch',
    'american_early_exercise',
  ] as const;

  it.each(keys)('exposes glossary entry and interactive help popover for %s', (metricKey) => {
    expect(METRIC_GLOSSARY[metricKey]).toBeDefined();
    expect(METRIC_GLOSSARY[metricKey].plainEnglish.length).toBeGreaterThan(10);
    expect(METRIC_GLOSSARY[metricKey].formula.length).toBeGreaterThan(3);

    render(<MetricHelp metricKey={metricKey} />);
    const btn = screen.getByTestId(`metric-help-${metricKey}`);
    fireEvent.click(btn);

    expect(screen.getByText(METRIC_GLOSSARY[metricKey].label)).toBeTruthy();
    expect(screen.getByText(METRIC_GLOSSARY[metricKey].plainEnglish)).toBeTruthy();

    fireEvent.click(screen.getByText(/Show formula & pro details/i));
    expect(screen.getByText(METRIC_GLOSSARY[metricKey].formula)).toBeTruthy();
  });
});

describe('Wave 4 Pro Quant Lab — API client contracts', () => {
  it('forwards cov_estimator, view_confidences, corr_method, and QuantLib pricing payloads', async () => {
    const actual = await vi.importActual<typeof import('@/lib/api')>('@/lib/api');
    const postSpy = vi.spyOn(actual.default, 'post').mockResolvedValue({ data: { ok: true } });
    const getSpy = vi.spyOn(actual.default, 'get').mockResolvedValue({ data: { ok: true } });

    try {
      await actual.analyticsApi.runOptimization({
        strategy: 'black_litterman',
        cov_estimator: 'ledoit_wolf',
        view_confidences: { 'RELIANCE.NS': 0.8 },
      });
      expect(postSpy).toHaveBeenCalledWith('/analytics/optimize/run', {
        strategy: 'black_litterman',
        cov_estimator: 'ledoit_wolf',
        view_confidences: { 'RELIANCE.NS': 0.8 },
      });

      await actual.analyticsApi.getTailDependence({ corr_method: 'kendall' });
      expect(getSpy).toHaveBeenCalledWith('/analytics/tail-dependence', {
        params: { corr_method: 'kendall' },
      });

      await actual.derivativesApi.priceQuantlibOption({
        spot: 100,
        strike: 105,
        time_to_expiry: 0.5,
        risk_free_rate: 0.065,
        volatility: 0.25,
        option_type: 'PE',
        exercise_style: 'american',
        discrete_dividends: [[0.25, 2.0]],
      });
      expect(postSpy).toHaveBeenCalledWith('/derivatives/price-quantlib', {
        spot: 100,
        strike: 105,
        time_to_expiry: 0.5,
        risk_free_rate: 0.065,
        volatility: 0.25,
        option_type: 'PE',
        exercise_style: 'american',
        discrete_dividends: [[0.25, 2.0]],
      });
    } finally {
      postSpy.mockRestore();
      getSpy.mockRestore();
    }
  });
});

describe('Wave 4 Pro Quant Lab — OptimizePage Covariance Estimator (Simple vs Pro)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.runOptimization.mockResolvedValue({
      strategy: 'hrp',
      weights: { 'TCS.NS': 0.5, 'INFY.NS': 0.5 },
      expected_annual_return: 0.14,
      expected_annual_volatility: 0.16,
      expected_sharpe: 0.85,
      solver: 'hrp-ledoit-wolf',
      universe: ['TCS.NS', 'INFY.NS'],
      current_weights: { 'TCS.NS': 0.6, 'INFY.NS': 0.4 },
      trades_required: {},
      disclaimer: 'Illustration only.',
    });
  });

  it('hides Covariance Estimator in Simple mode', async () => {
    useUIStore.setState({ experienceMode: 'simple' });
    const OptimizePage = (await import('@/app/dashboard/optimize/page')).default;
    render(<OptimizePage />);

    expect(screen.queryByTestId('cov-estimator-control')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Run HRP/i }));
    await waitFor(() => expect(mocks.runOptimization).toHaveBeenCalled());
    expect(mocks.runOptimization).toHaveBeenCalledWith({ strategy: 'hrp' });
  });

  it('shows Covariance Estimator in Pro mode and passes cov_estimator to runOptimization', async () => {
    useUIStore.setState({ experienceMode: 'pro' });
    const OptimizePage = (await import('@/app/dashboard/optimize/page')).default;
    render(<OptimizePage />);

    expect(screen.getByTestId('cov-estimator-control')).toBeDefined();
    expect(screen.getByTestId('metric-help-cov_shrinkage')).toBeDefined();

    fireEvent.click(screen.getByRole('button', { name: 'Ledoit-Wolf' }));
    fireEvent.click(screen.getByRole('button', { name: /Run HRP/i }));

    await waitFor(() => {
      expect(mocks.runOptimization).toHaveBeenCalledWith({
        strategy: 'hrp',
        cov_estimator: 'ledoit_wolf',
      });
    });

    fireEvent.click(screen.getByRole('button', { name: 'OAS' }));
    fireEvent.click(screen.getByRole('button', { name: /Run HRP/i }));

    await waitFor(() => {
      expect(mocks.runOptimization).toHaveBeenCalledWith({
        strategy: 'hrp',
        cov_estimator: 'oas',
      });
    });
  });
});

describe('Wave 4 Pro Quant Lab — RiskStudioPage Kendall-tau Toggle (Simple vs Pro)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.apiGet.mockImplementation((url: string) =>
      Promise.resolve({
        data: url.includes('tail-dependence')
          ? {
              tail_dependence_matrix: {
                tickers: ['TCS.NS', 'INFY.NS'],
                matrix: [
                  [1.0, 0.22],
                  [0.22, 1.0],
                ],
              },
              warnings: [],
            }
          : {},
      })
    );
  });

  it('hides Tail Copula Correlation toggle in Simple mode', async () => {
    useUIStore.setState({ experienceMode: 'simple' });
    const RiskStudioPage = (await import('@/app/dashboard/risk-studio/page')).default;
    render(<RiskStudioPage />);

    await waitFor(() => expect(screen.getByText(/Lower-Tail Copula Crash Dependence/i)).toBeDefined());
    expect(screen.queryByTestId('tail-corr-method-control')).toBeNull();
  });

  it('shows Tail Copula Correlation toggle in Pro mode and requests corr_method=kendall', async () => {
    useUIStore.setState({ experienceMode: 'pro' });
    const RiskStudioPage = (await import('@/app/dashboard/risk-studio/page')).default;
    render(<RiskStudioPage />);

    await waitFor(() => expect(screen.getByTestId('tail-corr-method-control')).toBeDefined());
    expect(screen.getByTestId('metric-help-kendall_copula')).toBeDefined();

    fireEvent.click(screen.getByRole('button', { name: 'Kendall-τ' }));

    await waitFor(() => {
      expect(mocks.apiGet).toHaveBeenCalledWith('/analytics/tail-dependence', {
        params: { corr_method: 'kendall' },
      });
    });
  });
});

describe('Wave 4 Pro Quant Lab — DerivativesPage QuantLib American FD Pricer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getChain.mockResolvedValue({
      symbol: 'NIFTY',
      spot: 24500,
      expiry: '2026-12-31',
      expiries: ['2026-12-31'],
      calls: [],
      puts: [],
    });
    mocks.getSummary.mockResolvedValue({
      symbol: 'NIFTY',
      as_of: '2026-12-05',
      expiries: ['2026-12-31'],
      option_chain: [],
    });
    mocks.calculateGreeks.mockResolvedValue({
      price: 412.5,
      delta: -0.482,
      gamma: 0.0004,
      theta: -8.12,
      vega: 29.4,
    });
    mocks.priceQuantlibOption.mockResolvedValue({
      price: 438.75,
      european_price: 412.5,
      early_exercise_premium: 26.25,
      delta: -0.511,
      gamma: 0.0005,
      theta: -7.95,
      vega: 28.1,
      rho: -14.2,
      exercise_style: 'american',
      engine: 'FdBlackScholesVanillaEngine',
    });
  });

  it('switches to American FD (QuantLib), calls priceQuantlibOption, and renders Early Exercise Premium', async () => {
    const DerivativesPage = (await import('@/app/dashboard/derivatives/page')).default;
    render(<DerivativesPage />);

    await waitFor(() => expect(screen.getByTestId('exercise-style-control')).toBeDefined());
    expect(screen.getByTestId('metric-help-american_early_exercise')).toBeDefined();

    fireEvent.click(screen.getByRole('button', { name: /American FD \(QuantLib\)/i }));
    fireEvent.click(screen.getByTestId('price-option-btn'));

    await waitFor(() => {
      expect(mocks.priceQuantlibOption).toHaveBeenCalledWith(
        expect.objectContaining({
          exercise_style: 'american',
        })
      );
    });

    expect(await screen.findByTestId('early-exercise-premium')).toBeDefined();
    expect(screen.getByText(/Early Exercise Premium/i)).toBeDefined();
    expect(screen.getByText(/₹26\.25/)).toBeDefined();
  });
});
