import React from 'react';
import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import apiClient, {
  analyticsApi,
  dataApi,
  ledgerApi,
  portfolioApi,
  systemApi,
} from '@/lib/api';
import {
  analyticsWindowToDays,
  usePerformanceData,
  usePerformanceHistory,
  usePortfolioAnalytics,
} from '@/hooks/useAnalytics';
import { usePortfolioStore, useUIStore } from '@/lib/store';
import { AddPositionModalSimple } from '@/components/portfolio/AddPositionModalSimple';
import { PortfolioDropzone } from '@/components/portfolio/PortfolioDropzone';

describe('W1 API Wiring — 11 new typed backend API wrappers', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('wires all 4 previously unwired product/ops endpoints with URL encoding and params', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { ok: true } } as any);
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: { optimized: true } } as any);

    await portfolioApi.getFamilyConsolidated();
    expect(getSpy).toHaveBeenLastCalledWith('/portfolio/family-consolidated', undefined);

    await portfolioApi.getFamilyConsolidated([1, 2, 5]);
    expect(getSpy).toHaveBeenLastCalledWith('/portfolio/family-consolidated', {
      params: { portfolio_ids: '1,2,5' },
    });

    await systemApi.optimizeSqlite();
    expect(postSpy).toHaveBeenLastCalledWith('/data/ops/sqlite-optimize');

    await dataApi.getIndicators('M&M.NS', {
      indicators: ['rsi', 'macd'],
      lookback_days: 120,
      end_date: '2026-12-01',
    });
    expect(getSpy).toHaveBeenLastCalledWith('/data/indicators/M%26M.NS', {
      params: {
        indicators: 'rsi,macd',
        lookback_days: 120,
        end_date: '2026-12-01',
      },
    });

    await dataApi.getVerifiedSnapshot('M&M.NS', {
      look_back_days: 15,
      end_date: '2026-12-01',
    });
    expect(getSpy).toHaveBeenLastCalledWith('/data/verified-snapshot/M%26M.NS', {
      params: {
        look_back_days: 15,
        end_date: '2026-12-01',
      },
    });
  });

  it('wires all 7 raw apiClient bypass routes as typed wrappers', async () => {
    const getSpy = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { ok: true } } as any);
    const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: { applied: true } } as any);

    await analyticsApi.getCointegration({ tickers: 'INFY.NS,TCS.NS' });
    expect(getSpy).toHaveBeenLastCalledWith('/analytics/coint', {
      params: { tickers: 'INFY.NS,TCS.NS' },
    });

    await analyticsApi.getCorrelationStability({ lookback_days: 180 });
    expect(getSpy).toHaveBeenLastCalledWith('/analytics/correlation-stability', {
      params: { lookback_days: 180 },
    });

    await analyticsApi.getDeliveryAnomalies({ days: 30 });
    expect(getSpy).toHaveBeenLastCalledWith('/analytics/delivery-anomalies', {
      params: { days: 30 },
    });

    await analyticsApi.getIndiaFlows({ days: 60 });
    expect(getSpy).toHaveBeenLastCalledWith('/analytics/india-flows', {
      params: { days: 60 },
    });

    await analyticsApi.getLiquidityLimits({ portfolio_value: 1000000 });
    expect(getSpy).toHaveBeenLastCalledWith('/analytics/liquidity-limits', {
      params: { portfolio_value: 1000000 },
    });

    await analyticsApi.getVolCone({ ticker: 'INFY.NS' });
    expect(getSpy).toHaveBeenLastCalledWith('/analytics/vol-cone', {
      params: { ticker: 'INFY.NS' },
    });

    await ledgerApi.applyCorporateAction(7, {
      ticker: 'INFY.NS',
      action_type: 'SPLIT',
      ratio: 2,
    });
    expect(postSpy).toHaveBeenLastCalledWith('/portfolio/portfolios/7/corporate-action', {
      ticker: 'INFY.NS',
      action_type: 'SPLIT',
      ratio: 2,
    });
  });
});

describe('W1 API Wiring — global analyticsWindow & useAnalytics hooks', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useUIStore.setState({ analyticsWindow: '1Y' });
    usePortfolioStore.setState({
      positions: [
        {
          id: 1,
          ticker: 'INFY.NS',
          weight: 1,
          quantity: 10,
          buy_price: 1500,
          last_price: 1600,
          market_value: 16000,
          sector: 'IT',
          industry: 'Software',
          added_on: '2025-01-01',
          updated_on: '2026-12-01',
        },
      ],
    });
  });

  it('maps every AnalyticsWindow token to exact calendar lookback days', () => {
    expect(analyticsWindowToDays('3M')).toBe(90);
    expect(analyticsWindowToDays('6M')).toBe(180);
    expect(analyticsWindowToDays('1Y')).toBe(365);
    expect(analyticsWindowToDays('3Y')).toBe(1095);
    expect(analyticsWindowToDays('HELD')).toBe(3650);
  });

  it('re-fetches usePerformanceHistory when useUIStore.setAnalyticsWindow changes, and respects explicit days override', async () => {
    const perfSpy = vi
      .spyOn(analyticsApi, 'getPerformanceHistory')
      .mockResolvedValue([]);

    const { rerender } = renderHook(
      ({ days }: { days?: number }) => usePerformanceHistory(days),
      { initialProps: { days: undefined as number | undefined } }
    );

    await waitFor(() =>
      expect(perfSpy).toHaveBeenCalledWith(
        expect.objectContaining({ days: 365, include_metadata: true })
      )
    );

    act(() => {
      useUIStore.getState().setAnalyticsWindow('3M');
    });

    await waitFor(() =>
      expect(perfSpy).toHaveBeenCalledWith(
        expect.objectContaining({ days: 90, include_metadata: true })
      )
    );

    act(() => {
      useUIStore.getState().setAnalyticsWindow('HELD');
    });

    await waitFor(() =>
      expect(perfSpy).toHaveBeenCalledWith(
        expect.objectContaining({ days: 3650, include_metadata: true })
      )
    );

    // Explicit days override must take precedence over global analyticsWindow
    rerender({ days: 45 });
    await waitFor(() =>
      expect(perfSpy).toHaveBeenCalledWith(
        expect.objectContaining({ days: 45, include_metadata: true })
      )
    );
    expect(usePerformanceHistory).toBe(usePerformanceData);
  });

  it('wires analyticsWindow lookback_days into usePortfolioAnalytics and re-fetches on window switch', async () => {
    vi.spyOn(analyticsApi, 'getSummary').mockResolvedValue({});
    vi.spyOn(analyticsApi, 'getRealizedRisk').mockResolvedValue({ portfolio: {} } as any);
    vi.spyOn(analyticsApi, 'getForecastRisk').mockResolvedValue({ portfolio: {} } as any);
    const factorSpy = vi
      .spyOn(analyticsApi, 'getFactorExposure')
      .mockResolvedValue({ portfolio: {} } as any);
    vi.spyOn(analyticsApi, 'getConcentrationMetrics').mockResolvedValue({} as any);
    vi.spyOn(analyticsApi, 'getLiquidityMetrics').mockResolvedValue({} as any);
    vi.spyOn(analyticsApi, 'getRiskScore').mockResolvedValue({} as any);

    renderHook(() => usePortfolioAnalytics());

    await waitFor(() =>
      expect(factorSpy).toHaveBeenCalledWith(
        expect.objectContaining({ tickers: 'INFY.NS', lookback_days: 365 })
      )
    );

    act(() => {
      useUIStore.getState().setAnalyticsWindow('6M');
    });

    await waitFor(() =>
      expect(factorSpy).toHaveBeenCalledWith(
        expect.objectContaining({ tickers: 'INFY.NS', lookback_days: 180 })
      )
    );
  });
});

describe('W1 API Wiring — AddPositionModalSimple live quote preview', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(portfolioApi, 'getPortfolio').mockResolvedValue({
      positions: [],
      total_value: 0,
      total_weight: 0,
      total_positions: 0,
    } as any);
  });

  it('verifies ticker, shows live quote preview, and 1-click fills Buy Price', async () => {
    const validateSpy = vi
      .spyOn(dataApi, 'validateTicker')
      .mockResolvedValue({ valid: true, message: 'Valid NSE equity', name: 'Infosys Limited' });
    const quoteSpy = vi.spyOn(dataApi, 'getStockQuote').mockResolvedValue({
      ticker: 'INFY.NS',
      current_price: 1542.5,
      currency: 'INR',
      exchange: 'NSE',
      company_name: 'Infosys Limited',
    });

    render(
      <AddPositionModalSimple
        isOpen={true}
        onClose={vi.fn()}
        onAdd={vi.fn().mockResolvedValue(undefined)}
        currency="INR"
      />
    );

    fireEvent.change(screen.getByLabelText('Stock Ticker *'), {
      target: { value: 'INFY.NS' },
    });

    const verifyBtn = screen.getByTestId('verify-ticker-btn');
    expect(verifyBtn).toHaveAttribute('aria-label', 'Verify ticker and fetch live quote');
    fireEvent.click(verifyBtn);

    await waitFor(() => {
      expect(validateSpy).toHaveBeenCalledWith('INFY.NS');
      expect(quoteSpy).toHaveBeenCalledWith('INFY.NS');
    });

    const preview = await screen.findByTestId('quote-preview');
    expect(preview.textContent).toContain('NSE');
    expect(preview.textContent).toContain('1,542.50');

    fireEvent.click(screen.getByTestId('use-live-price-btn'));
    const buyPriceInput = screen.getByLabelText(/Buy Price/i) as HTMLInputElement;
    expect(buyPriceInput.value).toBe('1542.5');
  });

  it('keeps manual submission 100% non-blocking when verify is not clicked', async () => {
    const onAdd = vi.fn().mockResolvedValue(undefined);
    const validateSpy = vi.spyOn(dataApi, 'validateTicker');

    render(
      <AddPositionModalSimple
        isOpen={true}
        onClose={vi.fn()}
        onAdd={onAdd}
        currency="INR"
      />
    );

    fireEvent.change(screen.getByLabelText('Stock Ticker *'), { target: { value: 'TCS.NS' } });
    fireEvent.change(screen.getByLabelText('Quantity *'), { target: { value: '5' } });
    fireEvent.change(screen.getByLabelText(/Buy Price/i), { target: { value: '3800' } });

    await screen.findByDisplayValue('100.00%');
    fireEvent.click(screen.getByRole('button', { name: /Add Position/ }));

    await waitFor(() => expect(onAdd).toHaveBeenCalledTimes(1));
    expect(validateSpy).not.toHaveBeenCalled();
  });
});

describe('W1 API Wiring — PortfolioDropzone uses typed portfolioApi.bulkAddPositions', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('submits CSV rows via portfolioApi.bulkAddPositions instead of raw apiClient.post', async () => {
    vi.spyOn(portfolioApi, 'getPortfolio').mockResolvedValue({
      positions: [],
      total_value: 0,
      total_weight: 0,
      total_positions: 0,
    } as any);
    const bulkSpy = vi.spyOn(portfolioApi, 'bulkAddPositions').mockResolvedValue({
      success: true,
      added: 1,
      failed: 0,
      normalized: true,
      positions: [],
    });
    const rawPostSpy = vi.spyOn(apiClient, 'post');

    const onSuccess = vi.fn();
    const onClose = vi.fn();
    render(<PortfolioDropzone isOpen={true} onClose={onClose} onSuccess={onSuccess} />);

    const file = new File(['ticker,quantity,buy_price\nINFY.NS,10,1500\n'], 'holdings.csv', {
      type: 'text/csv',
    });
    fireEvent.drop(screen.getByLabelText('Upload tradebook CSV'), {
      dataTransfer: { files: [file] },
    });

    await screen.findByText(/Detected 1 valid positions/);
    fireEvent.click(screen.getByLabelText(/I understand each imported position/));
    fireEvent.click(screen.getByRole('button', { name: /Import 1 Positions/ }));

    await waitFor(() => expect(bulkSpy).toHaveBeenCalledTimes(1));
    expect(bulkSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        auto_normalize: true,
        positions: [
          expect.objectContaining({
            ticker: 'INFY.NS',
            quantity: 10,
            buy_price: 1500,
            region: 'IN',
          }),
        ],
      })
    );
    expect(rawPostSpy).not.toHaveBeenCalled();
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
