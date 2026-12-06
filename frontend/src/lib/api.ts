/**
 * API client for Daisy Risk Engine
 * Provides typed API calls to the FastAPI backend
 */

import axios, { AxiosInstance, AxiosResponse } from 'axios';
import {
  PortfolioPosition,
  PortfolioSummary,
  PortfolioCreateRequest,
  PortfolioUpdateRequest,
  PortfolioBulkAddRequest,
  StockData,
  ForecastRiskResponse,
  FactorExposureResponse,
  ConcentrationMetrics,
  LiquidityResponse,
  RiskScore,
  StressTestResponse,
  VolatilitySizingResponse,
  TearSheetResponse,
  RiskContributionResponse,
  OptimizationResponse,
  RegimeResponse,
  MonteCarloResponse,
  EquityResearchProfile,
  ShareholdingDataResponse,
  ConcallItem,
  CustomRatiosDataResponse,
  ScreenerStrategyResponse,
  ScreenerStrategyMeta,
  AIContextResponse,
  AIContextDetail,
  LakeHealthResponse,
  LakeSyncRequest,
  LakeSyncResponse,
  MutualFundSearchResponse,
  MutualFundDetailResponse,
  DerivativesSummaryResponse,
  PortfolioTransaction,
  PortfolioTransactionCreateRequest,
  PortfolioTransactionsResponse,
  PortfolioTaxLotsResponse,
  PortfolioRealizedGainsResponse,
  PortfolioXirrResponse,
  FinancialStatementsResponse,
  MacroFxResponse,
  MacroRatesResponse,
  FpiMonthlyResponse,
  AmfiMonthlyAumResponse,
} from '@/types';

const DEFAULT_API_BASE_URL = 'http://localhost:8000/api/v1';

export function normalizeApiBaseUrl(rawUrl?: string): string {
  const trimmed = (rawUrl || '').trim();
  if (!trimmed) {
    return DEFAULT_API_BASE_URL;
  }
  const stripped = trimmed.replace(/\/+$/, '');
  if (!stripped) {
    return DEFAULT_API_BASE_URL;
  }
  return stripped.endsWith('/api/v1') ? stripped : `${stripped}/api/v1`;
}

export const API_BASE_URL = normalizeApiBaseUrl(process.env.NEXT_PUBLIC_API_URL);

// Create axios instance
const apiClient: AxiosInstance = axios.create({
  baseURL: API_BASE_URL,
  timeout: 60000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Typed error carrying HTTP status + raw detail so callers can branch on it
export class AppError extends Error {
  status?: number;
  detail?: unknown;

  constructor(message: string, options: { status?: number; detail?: unknown } = {}) {
    super(message);
    this.name = 'AppError';
    this.status = options.status;
    this.detail = options.detail;
  }
}

// Pure message builder (unit-tested): reads FastAPI `{detail}` for ALL statuses,
// string detail → message; array detail (422 shape) → joined; else message/error/HTTP.
export function buildApiErrorMessage(status: number, data: unknown): string {
  const body = (data && typeof data === 'object' ? data : {}) as Record<string, unknown>;

  const { detail, message, error } = body;
  if (detail !== undefined && detail !== null && detail !== '') {
    if (Array.isArray(detail)) {
      const formatted = detail
        .map((err) => `${err?.loc?.[err.loc.length - 1]}: ${err?.msg}`)
        .join(', ');
      if (formatted) return formatted;
    } else if (typeof detail === 'string') {
      return detail;
    }
  }

  if (typeof message === 'string' && message) return message;
  if (typeof error === 'string' && error) return error;

  if (status === 422) return 'Validation failed. Please check your input data.';
  if (status === 409) return 'This ticker already exists in your portfolio';
  return `HTTP ${status}`;
}

// Request interceptor
apiClient.interceptors.request.use(
  (config) => config,
  (error) => Promise.reject(error)
);

// Response interceptor
apiClient.interceptors.response.use(
  (response) => response,
  (error) => {
    let errorMessage = 'Unknown API error';
    let status: number | undefined;
    let detail: unknown;

    if (error.response) {
      status = error.response.status;
      detail = error.response.data?.detail;
      errorMessage = buildApiErrorMessage(error.response.status, error.response.data);
    } else if (error.message) {
      errorMessage = error.message;
    }

    console.error('API Error:', {
      status,
      url: error.config?.url,
      message: errorMessage,
      data: error.response?.data
    });

    return Promise.reject(new AppError(errorMessage, { status, detail }));
  }
);

// Types
export interface APIResponse<T> {
  data: T;
  success: boolean;
  message?: string;
  timestamp: string;
}

export interface ErrorResponse {
  error: string;
  message: string;
  status_code: number;
}

// Performance history wire shapes. Declared locally: the endpoint keeps its
// bare-row default and only wraps the rows when `include_metadata=true`, so
// both responses must typecheck. A row carries the measured portfolio value.
export interface PerformanceHistoryRow {
  date: string;
  portfolio_value: number;
  benchmark_value?: number;
  return?: number;
  [key: string]: unknown;
}

export interface PerformanceHistoryCoverage {
  requested_start?: string | null;
  requested_end?: string | null;
  requested_days?: number | null;
  delivered_start?: string | null;
  delivered_end?: string | null;
  observation_count?: number | null;
  expected_observation_count?: number | null;
  first_observation?: string | null;
  last_observation?: string | null;
  coverage_ratio?: number | null;
  truncated?: boolean | null;
  stale?: boolean | null;
  status?: string | null;
}

export interface PerformanceHistoryEnvelope {
  data: PerformanceHistoryRow[];
  data_status?: 'available' | 'partial' | 'unavailable';
  as_of?: string | null;
  as_of_semantics?: string | null;
  history_coverage?: PerformanceHistoryCoverage | null;
  warnings?: string[] | null;
}

// Realized-risk wire shape. Declared locally, mirroring the performance-history
// shapes above: the endpoint returns an ENVELOPE of blocks, and the per-block
// `number | null` contract (a withheld ratio is absent, never 0) only holds at
// the block level. Mirrors `backend/app/api/analytics.py:4526-4660`.
//
// The envelope was previously typed as a flat metrics block that carried only
// the *portfolio* field list — every `portfolio` / `positions` /
// `instrument_risk` access on the envelope then failed to compile, so the hook
// erased the whole response to `any` and the null contract was never checked.
// A duplicate of that flat block in `src/types` was removed rather than kept
// beside this one: two declarations of one payload drift, and this is the one
// the hook and the pages actually consume.

/** Holding-window position row (analytics.py:4588-4603 + provenance). */
export interface RealizedRiskPositionRow {
  annual_return: number | null;
  annual_volatility: number | null;
  sharpe_ratio: number | null;
  max_drawdown: number | null;
  var_95: number | null;
  sortino_ratio?: number | null;
  weight: number;
  data_points: number;
  return_observations: number | null;
  is_limited_history: boolean;
  history_warning: string | null;
  /** Set by the route's own annualization gate, independent of the engine's. */
  annualized: boolean;
  analytics_start: string | null;
  analytics_start_source: string | null;
  stored_added_on: string | null;
  buy_price_inferred: string | null;
}

/** Full-exchange-history position row (analytics.py:4490-4496). */
export interface InstrumentRiskPositionRow {
  annual_volatility: number | null;
  sharpe_ratio: number | null;
  max_drawdown: number | null;
  total_return: number | null;
  data_points: number;
  annualized: boolean;
}

/** Portfolio block: the metrics the route publishes under `portfolio` and
 *  under `instrument_risk.portfolio` (analytics.py:4467-4475, 4526-4542). */
export interface RealizedRiskPortfolioBlock {
  annual_return: number | null;
  annual_volatility: number | null;
  sharpe_ratio: number | null;
  sortino_ratio: number | null;
  skewness?: number | null;
  kurtosis?: number | null;
  max_drawdown: number | null;
  var_95: number | null;
  cvar_95: number | null;
  hit_ratio: number | null;
  annualized?: boolean;
  /** Only present on `instrument_risk.portfolio` (analytics.py:4474). */
  days?: number;
}

/** Per-ticker coverage row, as published under `history_coverage.tickers`. */
export interface RealizedRiskTickerCoverage {
  effective_start?: string | null;
  analytics_start?: string | null;
  analytics_start_source?: string | null;
  stored_added_on?: string | null;
  buy_price_inferred?: string | null;
  return_observations?: number | null;
  data_points?: number | null;
  is_limited_history?: boolean;
  limited_history?: boolean;
}

export interface RealizedRiskCoverage {
  requested_start?: string | null;
  effective_start?: string | null;
  intersection_start?: string | null;
  oldest_holding?: string | null;
  covered_days?: number | null;
  truncated?: boolean;
  annualized?: boolean;
  full_history_days?: number | null;
  full_history_start?: string | null;
  effective_start_source?: string | null;
  intersection_start_source?: string | null;
  inferred_start_tickers?: string[];
  tickers?: Record<string, RealizedRiskTickerCoverage>;
}

/** One withheld-measurement warning (analytics.py:4582-4587). */
export interface RealizedRiskWarning {
  ticker: string;
  data_points?: number | null;
  return_observations?: number | null;
  message?: string | null;
}

export interface RealizedRiskEnvelope {
  portfolio: RealizedRiskPortfolioBlock;
  positions: Record<string, RealizedRiskPositionRow>;
  instrument_risk: {
    portfolio?: RealizedRiskPortfolioBlock;
    positions?: Record<string, InstrumentRiskPositionRow>;
  };
  universe_coverage?: Record<string, unknown>;
  data_status?: 'available' | 'partial' | 'unavailable';
  warnings: RealizedRiskWarning[];
  data_range?: { start: string | null; end: string | null };
  latest_observation_date?: string | null;
  history_coverage?: RealizedRiskCoverage;
  methodology?: string;
}

// ---------------------------------------------------------------------------
// Marginal trade impact wire shapes.
//
// Declared locally for the same reason as the performance-history and
// realized-risk shapes above: the endpoint returns an ENVELOPE of blocks, and
// the load-bearing contract here is per-figure, not per-block. Mirrors
// `backend/app/models/schemas.py:940-997` (`MarginalTradeImpactRequest`,
// `MarginalTradeImpactResponse`) and the block builders in
// `backend/app/api/analytics.py:12476-13320`.
//
// The one rule these types exist to keep type-safe: a figure is never a bare
// number. Every entry carries `before`, `after`, `delta` AND a `state` from a
// closed vocabulary, so `delta` can be null only alongside a refusal that says
// why. A type that allowed `number` here would let a caller render a refused
// change as a measured one.
// ---------------------------------------------------------------------------

/** How a proposal is funded. Named in the request, never inferred by the server. */
export type MarginalFundingRule = 'sell_and_rebalance' | 'cash_residual';

/**
 * The three states a published figure can carry.
 *
 * `unmeasurable` means a measurement was attempted and came back too small
 * (`observations` names what was seen, `reason` names the floor). `not_attempted`
 * means no measurement was ever made and `reason` says why not. Neither may be
 * rendered as a number.
 */
export type MarginalMeasurementState = 'measured' | 'unmeasurable' | 'not_attempted';

/**
 * A proposed weight is user-SUPPLIED, which is neither `measured` nor
 * "unmeasured" — it was not observed on any feed. Every figure derived from it
 * inherits this, so the panel may not present it as a measurement.
 */
export type MarginalWeightProvenance = 'measured' | 'proposed';

/** One proposed position: a ticker and the fraction-of-1 weight it should carry after. */
export interface MarginalLegRequest {
  ticker: string;
  target_weight: number;
}

export interface MarginalTradeImpactRequest {
  /** 1..50 legs; a ticker may appear at most once. */
  legs: MarginalLegRequest[];
  funding?: MarginalFundingRule;
  /** Days of history the risk half measures over (30..3650, default 365). */
  history_days?: number;
}

/**
 * One before/after/delta figure with its state and its sample.
 *
 * `delta` is `after - before` and is null whenever either side is null, so a
 * refused side cannot produce a number that reads as a measured change.
 * `units` is the endpoint's own label and drives how the figure is rendered.
 */
export interface MarginalStatistic {
  before: number | null;
  after: number | null;
  delta: number | null;
  state: MarginalMeasurementState;
  reason: string | null;
  observations: number | null;
  units?: string;
  /** Present on fraction-of-1 risk figures: the delta in percentage points. */
  delta_percentage_points?: number | null;
  /** Present on per-leg contributions only. */
  contribution_units?: string;
  /** Present on per-leg contributions only. */
  weight_provenance?: MarginalWeightProvenance;
}

/** Fields both the concentration and the risk half publish. */
export interface MarginalBlock {
  state: MarginalMeasurementState;
  reason: string | null;
  metrics: Record<string, MarginalStatistic>;
  weight_provenance_vocabulary?: Record<string, string>;
  proposed_tickers?: string[];
  basis?: string;
  thresholds?: Record<string, unknown>;
}

export interface MarginalConcentrationBlock extends MarginalBlock {
  /** Per-leg share of the book, before AND after. */
  by_leg: Record<string, MarginalStatistic>;
  before: Record<string, unknown>;
  after: Record<string, unknown>;
}

export interface MarginalRiskBlock extends MarginalBlock {
  shared_sessions: number | null;
  minimum_shared_sessions_required: number;
  per_ticker_return_observations?: Record<string, number>;
  tickers_below_minimum_sample?: string[];
  history_window?: Record<string, unknown> | null;
  unmeasurable_correlation_reason?: string | null;
}

/** The published derivation of the proposed book, so the arithmetic is checkable. */
export interface MarginalWeightDerivation {
  funding?: string;
  funding_rule?: string;
  current_weights?: Record<string, number>;
  proposed_weights?: Record<string, number>;
  current_total?: number;
  proposed_total?: number;
  funding_residual?: number | null;
  cash_weight?: number | null;
  proposed_tickers?: string[];
  weight_provenance_vocabulary?: Record<string, string>;
  unnamed_book_weight_before?: number;
  unnamed_book_weight_after?: number;
  unnamed_book_scale_factor?: number | null;
}

export interface MarginalDisclosure {
  proposal_provenance: string;
  /** Always false: the route writes no PortfolioPosition row and no `added_on`. */
  persisted: boolean;
  persistence_note?: string;
  funding_rule?: string;
  weight_derivation?: MarginalWeightDerivation;
  weight_provenance_vocabulary?: Record<string, string>;
  thresholds?: Record<string, unknown>;
  states?: MarginalMeasurementState[];
  minimum_shared_sessions_required?: number;
  history_window?: Record<string, unknown> | null;
  resolved_from?: string;
  resolved_via_resolve_allocation?: boolean;
}

export interface MarginalTradeImpactResponse {
  proposal_provenance: string;
  funding_rule: string;
  current_weights: Record<string, number>;
  proposed_weights: Record<string, number>;
  cash_weight: number | null;
  funding_residual: number | null;
  concentration: MarginalConcentrationBlock;
  risk: MarginalRiskBlock;
  disclosure: MarginalDisclosure;
  universe_coverage: Record<string, unknown>;
  data_status: 'available' | 'partial' | 'unavailable';
  /** Non-null means the route refused outright: no book, or no fundable proposal. */
  error: string | null;
}

export interface PortfolioHealthBriefItem {
  id?: string;
  category?: string;
  severity: 'high' | 'medium' | 'low' | 'info' | 'warning' | 'critical' | string;
  title: string;
  detail: string;
  action_label?: string;
  action_route?: string;
  metric_value?: number | string | null;
  impact_inr?: number | null;
}

export interface PortfolioHealthBriefResponse {
  as_of: string;
  portfolio_value_inr: number;
  holdings_count: number;
  benchmark_basis: string;
  items: PortfolioHealthBriefItem[];
}

export interface RebalanceCostAndTaxSummary {
  included?: boolean;
  inflow_only_mode?: boolean;
  inflow_only_inr?: number | null;
  cost_schedule_date?: string | null;
  cost_schedule_fallback_reason?: string | null;
  brokerage_pct?: number;
  total_statutory_charges_inr: number;
  total_estimated_tax_inr: number;
  total_friction_inr: number;
  total_friction_bps: number;
  basis?: string;
}

export interface RebalancePortfolioOptions {
  include_costs_and_tax?: boolean;
  brokerage_pct?: number;
  inflow_only_inr?: number;
}

// Portfolio API
export const portfolioApi = {
  // Get portfolio summary (defaults to INR currency for Indian market)
  async getPortfolio(params?: {
    region?: string;
    sector?: string;
    currency?: string;  // Default to INR for Indian market
  }): Promise<PortfolioSummary> {
    const defaultParams = {
      currency: 'INR',  // Indian default
      ...params
    };
    const response = await apiClient.get('/portfolio', { params: defaultParams });
    return response.data;
  },

  // Plain-English Portfolio Health Brief (Wave 5B)
  async getHealthBrief(): Promise<PortfolioHealthBriefResponse> {
    const response = await apiClient.get('/portfolio/health-brief');
    return response.data;
  },

  // Load 1-click Indian large-cap demo portfolio with realistic holding dates & FIFO lots
  async seedDemo(replace = false): Promise<{
    status: string;
    positions_added: number;
    transactions_added: number;
    currency?: string;
  }> {
    const response = await apiClient.post('/portfolio/seed-demo', null, {
      params: { replace },
    });
    return response.data;
  },

  // Add position
  async addPosition(data: PortfolioCreateRequest): Promise<PortfolioPosition> {
    const response = await apiClient.post('/portfolio/add', data);
    return response.data;
  },

  // Bulk add positions
  async bulkAddPositions(data: PortfolioBulkAddRequest): Promise<{
    success: boolean;
    added: number;
    failed: number;
    normalized: boolean;
    positions: PortfolioPosition[];
  }> {
    const response = await apiClient.post('/portfolio/bulk_add', data);
    return response.data;
  },

  // Get position
  async getPosition(ticker: string): Promise<PortfolioPosition> {
    const response = await apiClient.get(`/portfolio/${encodeURIComponent(ticker)}`);
    return response.data;
  },

  // Update position
  async updatePosition(ticker: string, data: {
    weight?: number;
    quantity?: number;
    buy_price?: number;
    custom_name?: string;
    added_on?: string;
  }): Promise<PortfolioPosition> {
    const response = await apiClient.put(`/portfolio/${encodeURIComponent(ticker)}`, data);
    return response.data;
  },

  // Delete position
  async deletePosition(ticker: string): Promise<{ success: boolean; message: string; data?: { weights_renormalized: boolean } }> {
    const response = await apiClient.delete(`/portfolio/${encodeURIComponent(ticker)}`);
    return response.data;
  },

  // Export CSV
  async exportCSV(): Promise<string> {
    const response = await apiClient.get('/portfolio/export/csv');
    return response.data;
  },

  // Normalize weights
  async normalizeWeights(method = 'proportional'): Promise<{ success: boolean; message: string; method: string }> {
    const response = await apiClient.post('/portfolio/normalize', null, {
      params: { method },
    });
    return response.data;
  },

  // Rebalance portfolio (live or dry-run simulation)
  //
  // The workflow applies the same normalization rule the volatility-sizing
  // engine publishes (`divide_all_legs_by_gross_exposure`) and REJECTS a
  // target whose gross exposure exceeds 100 % with HTTP 400, because
  // normalization cannot create the financing it requires. `weight_normalization`
  // is the audit trail for the target that was accepted.
  async rebalancePortfolio(
    new_weights: Record<string, number>,
    dry_run = false,
    options?: RebalancePortfolioOptions
  ): Promise<{
    success: boolean;
    dry_run?: boolean;
    message: string;
    total_portfolio_value: number;
    total_portfolio_value_currency?: string;
    total_turnover_pct?: number;
    total_buy_inr?: number;
    total_sell_inr?: number;
    inflow_only_inr?: number | null;
    cost_and_tax_summary?: RebalanceCostAndTaxSummary | null;
    weights?: Record<string, number>;
    simulated_weights?: Record<string, number>;
    weight_normalization?: {
      normalization_rule: string;
      normalization_mode: string;
      weights_normalized: boolean;
      /** Gross exposure of the submitted target, before normalization. */
      submitted_gross_exposure: number;
      /** Gross exposure actually executed; 1.0 for an accepted target. */
      gross_exposure: number;
      execution_eligible: boolean;
      financing_required: boolean;
      net_cash_weight: number;
    };
    orders?: Array<{
      ticker: string;
      current_weight: number;
      target_weight: number;
      weight_delta: number;
      current_quantity: number;
      target_quantity: number;
      shares_delta: number;
      price: number;
      price_currency?: string;
      value_currency?: string;
      cash_delta: number;
      action: string;
    }>;
  }> {
    const payload: Record<string, unknown> = { new_weights, dry_run };
    if (options) {
      if (options.include_costs_and_tax !== undefined) {
        payload.include_costs_and_tax = options.include_costs_and_tax;
      }
      if (options.brokerage_pct !== undefined) {
        payload.brokerage_pct = options.brokerage_pct;
      }
      if (options.inflow_only_inr !== undefined) {
        payload.inflow_only_inr = options.inflow_only_inr;
      }
    }
    const response = await apiClient.post('/portfolio/rebalance', payload);
    return response.data;
  },

  // Portfolio Ledger: Transactions
  async getTransactions(): Promise<PortfolioTransactionsResponse> {
    const response = await apiClient.get('/portfolio/transactions');
    return response.data;
  },

  async createTransaction(data: PortfolioTransactionCreateRequest): Promise<{
    transaction: PortfolioTransaction;
    lots?: unknown[];
    idempotent_replay?: boolean;
  } | PortfolioTransaction> {
    const response = await apiClient.post('/portfolio/transactions', data);
    return response.data;
  },

  async deleteTransaction(id: number): Promise<{ success?: boolean; deleted_id?: number; message?: string }> {
    const response = await apiClient.delete(`/portfolio/transactions/${encodeURIComponent(String(id))}`);
    return response.data;
  },

  // Portfolio Ledger: Tax Lots
  async getTaxLots(): Promise<PortfolioTaxLotsResponse> {
    const response = await apiClient.get('/portfolio/tax-lots');
    return response.data;
  },

  // Portfolio Ledger: Realized Gains
  async getRealizedGains(): Promise<PortfolioRealizedGainsResponse> {
    const response = await apiClient.get('/portfolio/realized-gains');
    return response.data;
  },

  // Portfolio Ledger: XIRR
  async getXirr(): Promise<PortfolioXirrResponse> {
    const response = await apiClient.get('/portfolio/xirr');
    return response.data;
  },

  // Family / Household consolidated view across multiple portfolios
  async getFamilyConsolidated(portfolioIds?: number[]): Promise<FamilyConsolidatedResponse> {
    const params =
      portfolioIds && portfolioIds.length > 0
        ? { portfolio_ids: portfolioIds.join(',') }
        : undefined;
    const response = await apiClient.get(
      '/portfolio/family-consolidated',
      params ? { params } : undefined
    );
    return response.data;
  },
};

export interface FamilyConsolidatedPortfolioSummary {
  portfolio_id?: number;
  id?: number;
  name?: string;
  owner?: string | null;
  position_count?: number;
  total_cost_basis?: number | null;
  total_market_value?: number | null;
  unrealized_pnl?: number | null;
  unrealized_pnl_pct?: number | null;
  [key: string]: unknown;
}

export interface FamilyConsolidatedHolding {
  ticker: string;
  custom_name?: string | null;
  sector?: string | null;
  total_quantity?: number;
  weighted_avg_buy_price?: number | null;
  last_price?: number | null;
  total_cost_basis?: number | null;
  total_market_value?: number | null;
  unrealized_pnl?: number | null;
  unrealized_pnl_pct?: number | null;
  weight_pct?: number | null;
  portfolio_count?: number;
  portfolios?: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface FamilyOverlappingTicker {
  ticker: string;
  portfolio_count?: number;
  portfolios?: Array<Record<string, unknown>>;
  total_market_value?: number | null;
  [key: string]: unknown;
}

export interface FamilySectorAllocationItem {
  sector: string;
  market_value?: number | null;
  weight_pct?: number | null;
  position_count?: number;
  [key: string]: unknown;
}

export interface FamilyConsolidatedResponse {
  portfolio_count: number;
  total_positions: number;
  unique_ticker_count: number;
  overlapping_ticker_count: number;
  total_cost_basis: number | null;
  total_market_value: number | null;
  unrealized_pnl: number | null;
  unrealized_pnl_pct: number | null;
  unpriced_position_count: number;
  valuation_complete: boolean;
  portfolios: FamilyConsolidatedPortfolioSummary[];
  consolidated_holdings: FamilyConsolidatedHolding[];
  overlapping_tickers: FamilyOverlappingTicker[];
  sector_allocation: FamilySectorAllocationItem[];
}

// Data API
export const dataApi = {
  // Get stock data
  async getStockData(ticker: string, params?: {
    start?: string;
    end?: string;
    force_refresh?: boolean;
  }): Promise<{
    ticker: string;
    data: StockData[];
    source: string;
    from_cache: boolean;
    metadata?: Record<string, string>;
  }> {
    const response = await apiClient.get(`/data/${encodeURIComponent(ticker)}`, { params });
    return response.data;
  },

  // Get stock quote
  async getStockQuote(ticker: string): Promise<{
    ticker?: string;
    current_price: number;
    volume?: number;
    sector?: string | null;
    industry?: string | null;
    company_name?: string;
    currency?: string | null;
    exchange?: string | null;
    previous_close?: number | null;
    change_percent?: number | null;
    is_indian?: boolean;
    source?: string | null;
    timestamp?: string | null;
  }> {
    const response = await apiClient.get(`/data/quote/${encodeURIComponent(ticker)}`);
    return response.data;
  },

  // Get batch stock data
  async getBatchStockData(data: {
    tickers: string[];
    start?: string;
    end?: string;
    force_refresh?: boolean;
  }): Promise<{ data: Record<string, StockData[]>; failed_tickers: string[] }> {
    const response = await apiClient.post('/data/batch', data);
    return response.data;
  },

  // Validate ticker
  async validateTicker(ticker: string): Promise<{ valid: boolean; message: string; symbol?: string; name?: string }> {
    const response = await apiClient.post('/data/validate', { ticker });
    return response.data;
  },

  // Refresh data
  async refreshData(tickers: string[]): Promise<{ refreshed: string[]; failed: string[] }> {
    const response = await apiClient.post('/data/refresh', tickers);
    return response.data;
  },

  // Get API config (includes user-selected primary data source)
  async getConfig(): Promise<{
    primary_source: 'bfinance' | 'yfinance';
    cache_ttl_minutes: number;
    enable_cache: boolean;
  }> {
    const response = await apiClient.get('/data/config');
    return response.data;
  },

  // Update API config (primary_source swaps the vendor cascade order)
  async updateConfig(data: {
    primary_source?: 'bfinance' | 'yfinance';
    cache_ttl_minutes?: number;
    enable_cache?: boolean;
  }): Promise<{ primary_source: 'bfinance' | 'yfinance'; cache_ttl_minutes: number; enable_cache: boolean }> {
    const response = await apiClient.put('/data/config', null, { params: data });
    return response.data;
  },

  // Purge cached market data (timeseries, analytics, NSE microstructure,
  // fetch logs + in-process memo caches). Portfolio holdings are preserved
  // server-side and never touched.
  async clearCache(): Promise<{
    cleared: Record<string, number>;
    total_rows_cleared: number;
    portfolio_preserved: boolean;
    message?: string;
  }> {
    const response = await apiClient.post('/data/cache/clear');
    return response.data;
  },

  // Compute technical indicators window for a ticker
  async getIndicators(
    ticker: string,
    params?: {
      indicators?: string[];
      lookback_days?: number;
      end_date?: string;
    }
  ): Promise<IndicatorsWindowResponse> {
    const queryParams: Record<string, string | number> = {};
    if (params?.indicators && params.indicators.length > 0) {
      queryParams.indicators = params.indicators.join(',');
    }
    if (params?.lookback_days !== undefined) {
      queryParams.lookback_days = params.lookback_days;
    }
    if (params?.end_date) {
      queryParams.end_date = params.end_date;
    }
    const response = await apiClient.get(
      `/data/indicators/${encodeURIComponent(ticker)}`,
      Object.keys(queryParams).length > 0 ? { params: queryParams } : undefined
    );
    return response.data;
  },

  // Ground-truth verified OHLCV + indicator snapshot for a ticker
  async getVerifiedSnapshot(
    ticker: string,
    params?: {
      look_back_days?: number;
      end_date?: string;
    }
  ): Promise<VerifiedSnapshotResponse> {
    const response = await apiClient.get(
      `/data/verified-snapshot/${encodeURIComponent(ticker)}`,
      params ? { params } : undefined
    );
    return response.data;
  },
};

export interface IndicatorsWindowResponse {
  ticker: string;
  indicators: string[];
  descriptions: Record<string, string>;
  window: {
    start: string;
    end: string;
  };
  records: Array<Record<string, unknown>>;
}

export interface VerifiedSnapshotResponse {
  ticker: string;
  snapshot_date: string;
  latest_row: Record<string, unknown>;
  recent_closes: Array<Record<string, unknown>>;
  note: string;
}

// Company Data API
export const companyDataApi = {
  // Get company fundamentals
  async getFundamentals(ticker: string): Promise<Record<string, any>> {
    const response = await apiClient.get(`/data/fundamentals/${encodeURIComponent(ticker)}`);
    return response.data;
  },

  // Get financial statements (10-13Y Ind AS statements)
  async getFinancialStatements(
    ticker: string,
    statement: string = 'income',
    freq: string = 'annual'
  ): Promise<FinancialStatementsResponse> {
    const response = await apiClient.get(`/data/financials/${encodeURIComponent(ticker)}`, {
      params: { statement, freq },
    });
    return response.data;
  },

  // Get insider transactions
  async getInsiderTransactions(ticker: string): Promise<{ ticker: string; count: number; transactions: any[] }> {
    const response = await apiClient.get(`/data/insider/${encodeURIComponent(ticker)}`);
    return response.data;
  },
};

// Rust-Accelerated Quant & Point-in-Time (PIT) Analytics Wire Shapes
export interface CorrelatedMcStressRequest {
  weights: number[];
  mean_returns: number[];
  cov_matrix: number[][];
  n_paths?: number;
  horizon_days?: number;
  seed?: number;
}

export interface CorrelatedMcStressResponse {
  p5: number;
  p25: number;
  p50: number;
  p75: number;
  p95: number;
  expected_shortfall_95: number;
  n_paths: number;
  horizon_days: number;
  seed: number;
  n_assets: number;
  engine: string;
}

export interface FastPairInput {
  symbol_a: string;
  symbol_b: string;
  series_a: number[];
  series_b: number[];
}

export interface FastPairsScreenRequest {
  pairs: FastPairInput[];
}

export interface FastPairScreenItem {
  symbol_a: string;
  symbol_b: string;
  collinear_or_degenerate: boolean;
  alpha: number | null;
  beta: number | null;
  r_squared: number | null;
  adf_t_stat: number | null;
  residuals: number[];
  observations: number;
}

export interface FastPairsScreenResponse {
  results: FastPairScreenItem[];
  pair_count: number;
  valid_count: number;
  degenerate_count: number;
  engine: string;
}

export interface HrpFastRequest {
  cov_matrix: number[][];
  labels: string[];
}

export interface HrpFastResponse {
  weights: Record<string, number>;
  labels: string[];
  weight_sum: number;
  solver: string;
}

export type PitConstituentsMap = Record<
  string,
  [string | null, string | null] | string | string[]
>;

export type BacktestStrategy =
  | 'hrp'
  | 'min_vol'
  | 'max_sharpe'
  | 'min_cvar'
  | 'black_litterman'
  | 'equal_weight';

export interface BacktestRequest {
  strategy?: BacktestStrategy | string;
  rebalance_freq_days?: number;
  lookback_days?: number;
  transaction_cost_bps?: number;
  risk_free_rate?: number;
  history_days?: number;
  tickers?: string[];
  pit_constituents?: PitConstituentsMap | null;
  filing_lag_days?: number;
}

export interface PitIntegrityMetadata {
  pit_filtered: boolean;
  filing_lag_days: number;
  excluded_pre_entry_bars: number;
  survivorship_warning: string | null;
}

export interface BacktestCurvePoint {
  date: string;
  strategy: number;
  benchmark: number;
}

export interface BacktestResponse {
  strategy: string;
  lookback_days: number;
  lookback_days_requested: number;
  rebalance_freq_days: number;
  rebalance_freq_days_requested: number;
  requested_windows_honoured: boolean;
  simulated_days: number;
  input_days: number;
  annualized: boolean;
  minimum_observations_required: number;
  cagr: number | null;
  annualized_volatility: number | null;
  sharpe_ratio: number | null;
  sortino_ratio?: number | null;
  max_drawdown: number | null;
  calmar_ratio: number | null;
  total_turnover: number | null;
  total_rebalances: number;
  benchmark_method: string;
  strategy_accounting: string;
  benchmark_cagr: number | null;
  benchmark_volatility: number | null;
  benchmark_sharpe: number | null;
  benchmark_max_drawdown: number;
  equity_curve: BacktestCurvePoint[];
  drawdowns: BacktestCurvePoint[];
  rebalance_events: Array<Record<string, unknown>>;
  universe: string[];
  history_days_analyzed: number;
  pit_integrity?: PitIntegrityMetadata;
}

export type CovEstimator = 'sample' | 'ledoit_wolf' | 'oas';
export type TailCorrMethod = 'pearson' | 'kendall';

// Analytics API
export const analyticsApi = {
  // Get realized risk metrics
  async getRealizedRisk(params?: {
    tickers?: string;
    start?: string;
    end?: string;
  }): Promise<RealizedRiskEnvelope> {
    const response = await apiClient.get('/analytics/realized-risk', { params });
    return response.data;
  },

  // Get forecast risk metrics
  async getForecastRisk(params?: {
    model?: string;
    horizon?: number;
    tickers?: string;
  }): Promise<ForecastRiskResponse> {
    const response = await apiClient.get('/analytics/forecast-risk', { params });
    return response.data;
  },

  // Get factor exposure
  async getFactorExposure(params?: {
    tickers?: string;
    lookback_days?: number;
  }): Promise<FactorExposureResponse> {
    const response = await apiClient.get('/analytics/factor-exposure', { params });
    return response.data;
  },

  // Get concentration metrics
  async getConcentrationMetrics(): Promise<ConcentrationMetrics> {
    const response = await apiClient.get('/analytics/concentration');
    return response.data;
  },

  // Get liquidity metrics
  async getLiquidityMetrics(): Promise<LiquidityResponse> {
    const response = await apiClient.get('/analytics/liquidity');
    return response.data;
  },

  // Get risk score
  async getRiskScore(): Promise<RiskScore> {
    const response = await apiClient.get('/analytics/risk-score');
    return response.data;
  },

  // Run stress test
  async runStressTest(data: {
    scenario: string;
    tickers?: string[];
  }): Promise<StressTestResponse> {
    const response = await apiClient.post('/analytics/stress-test', data);
    return response.data;
  },

  // Get volatility sizing
  async getVolatilitySizing(params?: {
    model?: string;
    target_volatility?: number;
    portfolio_value?: number;
  }): Promise<VolatilitySizingResponse> {
    const response = await apiClient.get('/analytics/volatility-sizing', { params });
    return response.data;
  },

  // Get analytics summary
  async getSummary(): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/summary');
    return response.data;
  },

  // Get historical performance.
  // Default response is the bare row array. `include_metadata=true` opts into
  // the disclosure envelope: { data, data_status, as_of, as_of_semantics,
  // history_coverage, warnings } so a short delivery is measurable instead of
  // being presented as a complete chart.
  async getPerformanceHistory(params?: {
    days?: number;
    tickers?: string;
    include_metadata?: boolean;
  }): Promise<PerformanceHistoryEnvelope | PerformanceHistoryRow[]> {
    const response = await apiClient.get('/analytics/performance-history', { params });
    return response.data;
  },

  // Get quantstats tear-sheet vs NIFTY
  async getTearSheet(params?: {
    tickers?: string;
    start?: string;
    end?: string;
  }): Promise<TearSheetResponse> {
    const response = await apiClient.get('/analytics/tear-sheet', { params });
    return response.data;
  },

  // Euler risk decomposition per position
  async getRiskContribution(params?: {
    tickers?: string;
  }): Promise<RiskContributionResponse> {
    const response = await apiClient.get('/analytics/risk-contribution', { params });
    return response.data;
  },

  // Student-t copula tail dependence & EVT-POT tail risk
  async getTailDependence(params?: {
    corr_method?: TailCorrMethod;
    tickers?: string;
    lookback_days?: number;
  }): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/tail-dependence', { params });
    return response.data;
  },

  // Portfolio optimization (hrp | min_vol | max_sharpe | min_cvar | black_litterman)
  async runOptimization(data: {
    strategy?: string;
    risk_free_rate?: number;
    tickers?: string[];
    cov_estimator?: CovEstimator;
    view_confidences?: Record<string, number>;
  }): Promise<OptimizationResponse> {
    const response = await apiClient.post('/analytics/optimize/run', data);
    return response.data;
  },

  // HMM market-regime classification
  async getRegime(params?: {
    lookback_days?: number;
    with_portfolio?: boolean;
  }): Promise<RegimeResponse> {
    const response = await apiClient.get('/analytics/regime', { params });
    return response.data;
  },

  // Monte Carlo goal-probability simulation
  async runMonteCarlo(data: {
    target_value: number;
    horizon_years: number;
    initial_value?: number;
    method?: 'gbm' | 'student_t' | 'bootstrap';
    num_paths?: number;
    seed?: number;
  }): Promise<MonteCarloResponse> {
    const response = await apiClient.post('/analytics/monte-carlo', data);
    return response.data;
  },

  // Marginal trade impact: what a PROPOSED change does to the persisted book.
  // Before / after / DELTA for the concentration indices and for annualised
  // volatility, VaR, CVaR and Sharpe. Every figure carries an explicit state;
  // an unmeasurable one is `null` plus a reason and is never a zero.
  //
  // The proposal is arithmetic on the caller's own persisted weights and is NOT
  // persisted: `funding` is required to be explicit because "buy X at 5%" does
  // not say where the 5% comes from.
  async getMarginalTradeImpact(
    data: MarginalTradeImpactRequest
  ): Promise<MarginalTradeImpactResponse> {
    const response = await apiClient.post('/analytics/marginal-trade-impact', data);
    return response.data;
  },

  // Rust-accelerated Cholesky-correlated multi-asset GBM stress distribution
  async runCorrelatedMcStress(
    payload: CorrelatedMcStressRequest
  ): Promise<CorrelatedMcStressResponse> {
    const response = await apiClient.post('/analytics/stress-test/correlated-mc', payload);
    return response.data;
  },

  // Rust-accelerated batch OLS spread & Dickey-Fuller cointegration screening
  async runFastPairsScreen(
    payload: FastPairsScreenRequest
  ): Promise<FastPairsScreenResponse> {
    const response = await apiClient.post('/analytics/pairs/fast-screen', payload);
    return response.data;
  },

  // Rust-accelerated Hierarchical Risk Parity (HRP) optimization
  async runHrpFast(payload: HrpFastRequest): Promise<HrpFastResponse> {
    const response = await apiClient.post('/analytics/optimize/hrp-fast', payload);
    return response.data;
  },

  // Walk-forward out-of-sample backtest with optional PIT survivorship-bias controls
  async runBacktest(
    payload: Omit<BacktestRequest, 'pit_constituents'> & {
      pit_constituents?: PitConstituentsMap | boolean | null;
    } = {}
  ): Promise<BacktestResponse> {
    const { pit_constituents, ...rest } = payload;
    const wirePayload: Record<string, unknown> = { ...rest };
    if (pit_constituents === true) {
      wirePayload.pit_constituents = {};
    } else if (pit_constituents && typeof pit_constituents === 'object') {
      wirePayload.pit_constituents = pit_constituents;
    }
    const response = await apiClient.post('/analytics/backtest', wirePayload);
    return response.data;
  },

  // Cointegration & spread diagnostics
  async getCointegration(params?: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/coint', params ? { params } : undefined);
    return response.data;
  },

  // Rolling correlation stability diagnostics
  async getCorrelationStability(params?: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/correlation-stability', params ? { params } : undefined);
    return response.data;
  },

  // NSE delivery volume anomaly scan
  async getDeliveryAnomalies(params?: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/delivery-anomalies', params ? { params } : undefined);
    return response.data;
  },

  // India institutional flows (FII/DII)
  async getIndiaFlows(params?: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/india-flows', params ? { params } : undefined);
    return response.data;
  },

  // Portfolio liquidity capacity & position limits
  async getLiquidityLimits(params?: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/liquidity-limits', params ? { params } : undefined);
    return response.data;
  },

  // Realized volatility cone across horizons
  async getVolCone(params?: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await apiClient.get('/analytics/vol-cone', params ? { params } : undefined);
    return response.data;
  },
};

// AI context API
export const aiContextApi = {
  async getContext(params: {
    format?: 'json' | 'markdown';
    detail?: AIContextDetail;
    include?: string[];
    baseCurrency?: 'INR' | 'USD';
    forecastModel?: 'GARCH' | 'EGARCH' | 'EWMA';
    forecastHorizon?: number;
    factorLookbackDays?: number;
    optimizationStrategy?: 'hrp' | 'min_vol' | 'max_sharpe' | 'min_cvar' | 'black_litterman';
    monteCarloMethod?: 'gbm' | 'student_t' | 'bootstrap';
    monteCarloHorizonYears?: number;
    monteCarloTargetValue?: number;
    monteCarloSeed?: number;
  } = {}): Promise<AIContextResponse | string> {
    const response = await apiClient.get('/ai/context', {
      timeout: 600000,
      responseType: params.format === 'markdown' ? 'text' : 'json',
      params: {
        format: params.format ?? 'json',
        detail: params.detail ?? 'summary',
        include: params.include?.join(','),
        base_currency: params.baseCurrency,
        forecast_model: params.forecastModel,
        forecast_horizon: params.forecastHorizon,
        factor_lookback_days: params.factorLookbackDays,
        optimization_strategy: params.optimizationStrategy,
        monte_carlo_method: params.monteCarloMethod,
        monte_carlo_horizon_years: params.monteCarloHorizonYears,
        monte_carlo_target_value: params.monteCarloTargetValue,
        monte_carlo_seed: params.monteCarloSeed,
      },
    });
    return response.data;
  },
};

// Equity Research API (bfinance integration)
export const equityResearchApi = {
  async getFullProfile(ticker: string): Promise<EquityResearchProfile> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/full-profile`);
    return response.data;
  },

  async getShareholding(ticker: string): Promise<ShareholdingDataResponse> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/shareholding`);
    return response.data;
  },

  async getConcalls(ticker: string): Promise<{ ticker: string; count: number; concalls: ConcallItem[] }> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/concalls`);
    return response.data;
  },

  async getCustomRatios(ticker: string): Promise<CustomRatiosDataResponse> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/custom-ratios`);
    return response.data;
  },

  async getAiMemoPrompt(ticker: string, customInstructions?: string): Promise<{ ticker: string; prompt: string }> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/ai-memo-prompt`, {
      params: customInstructions ? { custom_instructions: customInstructions } : undefined,
    });
    return response.data;
  },

  async getAiForensicPrompt(ticker: string): Promise<{ ticker: string; prompt: string }> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/ai-forensic-prompt`);
    return response.data;
  },

  async getAiDossier(ticker: string, format: string = 'markdown'): Promise<{ ticker: string; format: string; content?: string; data?: any }> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/ai-dossier`, {
      params: { format },
    });
    return response.data;
  },

  async downloadExcelModel(ticker: string): Promise<Blob> {
    const response = await apiClient.get(`/company/${encodeURIComponent(ticker)}/export-excel`, {
      responseType: 'blob',
    });
    return response.data;
  },
};

// Screener API
export const screenerApi = {
  async getStrategies(): Promise<ScreenerStrategyMeta[]> {
    const response = await apiClient.get('/screens');
    return response.data;
  },

  async runScreen(strategy: string, maxStocks: number = 50): Promise<ScreenerStrategyResponse> {
    const response = await apiClient.get(`/screens/${encodeURIComponent(strategy)}`, {
      params: { max_stocks: maxStocks },
    });
    return response.data;
  },

  async runCustomScreen(criteria: {
    min_roce?: number;
    min_roe?: number;
    max_pe?: number;
    min_mcap_cr?: number;
    min_div_yield?: number;
    max_stocks?: number;
  }): Promise<ScreenerStrategyResponse> {
    const response = await apiClient.post('/screens/custom', criteria);
    return response.data;
  },
};

// Local Data Lake Status & Refresh Wire Shapes
export interface LakeStatusResponse {
  lake_ready: boolean;
  last_run_at: string | null;
  last_status: string | null;
  interval_minutes: number | null;
  datasets?: Record<string, unknown> | string[] | null;
  scheduler_running?: boolean | null;
  next_run_at?: string | null;
  error?: string | null;
  message?: string | null;
}

export interface LakeRefreshResponse {
  status?: string | null;
  triggered?: boolean;
  started?: boolean;
  datasets?: string[];
  last_run_at?: string | null;
  last_status?: string | null;
  message?: string | null;
}

// Data Lake Health & Sync API
export const lakeApi = {
  async getHealth(): Promise<LakeHealthResponse> {
    const response = await apiClient.get('/data/lake/health');
    return response.data;
  },

  async sync(data?: LakeSyncRequest): Promise<LakeSyncResponse> {
    const response = await apiClient.post('/data/sync', data ?? {}, {
      timeout: 300000,
    });
    return response.data;
  },

  async getStatus(): Promise<LakeStatusResponse> {
    const response = await apiClient.get('/system/lake/status');
    return response.data;
  },

  async triggerRefresh(datasets?: string[]): Promise<LakeRefreshResponse> {
    const payload = datasets && datasets.length > 0 ? { datasets } : {};
    const response = await apiClient.post('/system/lake/refresh', payload, {
      timeout: 300000,
    });
    return response.data;
  },
};

// Mutual Funds API
export const mutualFundsApi = {
  async search(params?: {
    q?: string;
    category?: string;
    limit?: number;
  }): Promise<MutualFundSearchResponse> {
    const response = await apiClient.get('/mutual-funds/search', {
      params: {
        limit: 50,
        ...params,
      },
    });
    return response.data;
  },

  async getScheme(schemeCode: string, days: number = 365): Promise<MutualFundDetailResponse> {
    const response = await apiClient.get(`/mutual-funds/${encodeURIComponent(schemeCode)}`, {
      params: { days },
    });
    return response.data;
  },

  async getMonthlyAum(params?: {
    start?: string;
    end?: string;
    category?: string;
  }): Promise<AmfiMonthlyAumResponse> {
    const response = await apiClient.get('/mutual-funds/aum', { params });
    return response.data;
  },
};

function daysAgoIsoDate(days: number): string {
  const dt = new Date(Date.now() - Math.max(0, days) * 86_400_000);
  return dt.toISOString().slice(0, 10);
}

function buildMacroDateParams(params?: {
  start?: string;
  end?: string;
  days?: number;
  months?: number;
}): { start?: string; end?: string } | undefined {
  if (!params) return undefined;
  const query: { start?: string; end?: string } = {};
  if (params.start) {
    query.start = params.start;
  } else if (typeof params.days === 'number' && Number.isFinite(params.days) && params.days > 0) {
    query.start = daysAgoIsoDate(params.days);
  } else if (typeof params.months === 'number' && Number.isFinite(params.months) && params.months > 0) {
    query.start = daysAgoIsoDate(Math.round(params.months * 31));
  }
  if (params.end) {
    query.end = params.end;
  }
  return Object.keys(query).length > 0 ? query : undefined;
}

// Macro, FX & FPI Monthly Flows API
export const macroApi = {
  async getFxRates(params?: {
    start?: string;
    end?: string;
    days?: number;
  }): Promise<MacroFxResponse> {
    const response = await apiClient.get('/macro/fx', {
      params: buildMacroDateParams(params),
    });
    return response.data;
  },

  async getMacroRates(params?: {
    start?: string;
    end?: string;
    days?: number;
  }): Promise<MacroRatesResponse> {
    const response = await apiClient.get('/macro/rates', {
      params: buildMacroDateParams(params),
    });
    return response.data;
  },

  async getFpiMonthly(params?: {
    start?: string;
    end?: string;
    months?: number;
  }): Promise<FpiMonthlyResponse> {
    const response = await apiClient.get('/macro/fpi-monthly', {
      params: buildMacroDateParams(params),
    });
    return response.data;
  },
};

// ---------------------------------------------------------------------------
// Derivatives / Options Desk (OMON) & Ledger Tax/CSV Wire Shapes
// ---------------------------------------------------------------------------

export interface OptionQuoteGreeks {
  ltp?: number | null;
  close?: number | null;
  last_price?: number | null;
  theoretical_price?: number | null;
  bid?: number | null;
  ask?: number | null;
  oi?: number | null;
  open_interest?: number | null;
  change_in_oi?: number | null;
  volume?: number | null;
  iv?: number | null;
  implied_volatility?: number | null;
  delta?: number | null;
  gamma?: number | null;
  theta?: number | null;
  vega?: number | null;
  rho?: number | null;
  itm?: boolean | null;
}

export interface OptionChainStrikeRow {
  strike: number;
  expiry?: string | null;
  call?: OptionQuoteGreeks | null;
  put?: OptionQuoteGreeks | null;
  // Flat fallback fields if a backend returns CE/PE rows directly
  option_type?: string | null;
  ltp?: number | null;
  close?: number | null;
  oi?: number | null;
  open_interest?: number | null;
  volume?: number | null;
  iv?: number | null;
  implied_volatility?: number | null;
  delta?: number | null;
  gamma?: number | null;
  theta?: number | null;
  vega?: number | null;
}

export interface DerivativesChainResponse {
  symbol: string;
  as_of?: string | null;
  data_status?: string;
  spot?: number | null;
  spot_price?: number | null;
  underlying_price?: number | null;
  expiry?: string | null;
  expiries?: string[];
  pcr_oi?: number | null;
  pcr_volume?: number | null;
  max_pain?: number | null;
  max_pain_strike?: number | null;
  total_call_oi?: number | null;
  total_put_oi?: number | null;
  total_call_volume?: number | null;
  total_put_volume?: number | null;
  chain?: OptionChainStrikeRow[];
  strikes?: OptionChainStrikeRow[];
  option_chain?: OptionChainStrikeRow[];
  calls?: OptionChainStrikeRow[];
  puts?: OptionChainStrikeRow[];
}

export interface OptionGreeksRequest {
  spot: number;
  strike: number;
  time_to_expiry: number;
  risk_free_rate: number;
  volatility: number;
  option_type: 'CE' | 'PE' | 'call' | 'put';
  dividend_yield?: number;
}

export interface OptionGreeksResponse {
  price: number | null;
  delta: number | null;
  gamma: number | null;
  theta: number | null;
  vega: number | null;
  rho?: number | null;
  iv?: number | null;
}

export type OptionExerciseStyle = 'european' | 'american';

export interface QuantlibOptionPriceRequest {
  spot: number;
  strike: number;
  time_to_expiry: number;
  risk_free_rate?: number;
  volatility: number;
  option_type: 'CE' | 'PE' | 'call' | 'put';
  dividend_yield?: number;
  exercise_style?: OptionExerciseStyle;
  discrete_dividends?: Array<[number, number]>;
  time_steps?: number;
  grid_points?: number;
}

export interface QuantlibOptionPriceResponse {
  price: number | null;
  european_price: number | null;
  early_exercise_premium: number | null;
  delta: number | null;
  gamma: number | null;
  theta: number | null;
  vega: number | null;
  rho?: number | null;
  exercise_style: OptionExerciseStyle | string;
  engine: string;
}

export interface StrategyLegInput {
  option_type: 'CE' | 'PE';
  side?: 'long' | 'short' | 'buy' | 'sell' | 'LONG' | 'SHORT' | 'BUY' | 'SELL';
  action?: 'BUY' | 'SELL';
  strike: number;
  premium: number;
  quantity: number;
  lot_size?: number;
}

export interface StrategyPayoffRequest {
  symbol?: string;
  spot: number;
  legs: StrategyLegInput[];
  spot_range_pct?: number;
  points?: number;
}

export interface StrategyPayoffPoint {
  spot?: number;
  price?: number;
  underlying_price?: number;
  pnl?: number;
  payoff?: number;
}

export interface StrategyPayoffResponse {
  max_profit: number | string | null;
  max_loss: number | string | null;
  max_profit_unlimited?: boolean;
  max_loss_unlimited?: boolean;
  breakevens: number[];
  net_premium?: number | null;
  net_debit_credit?: number | null;
  spot_grid?: number[];
  expiry_payoff?: number[];
  payoff_curve?: StrategyPayoffPoint[];
  curve?: StrategyPayoffPoint[];
  points?: number | StrategyPayoffPoint[];
}

export interface LedgerTaxReportResponse {
  portfolio_id: string | number;
  fy?: string | null;
  as_of?: string | null;
  stcg_total?: number | null;
  ltcg_total?: number | null;
  ltcg_exemption_applied?: number | null;
  estimated_tax_inr?: number | null;
  realized_events?: Array<Record<string, unknown>>;
  summary?: Record<string, unknown>;
}

export interface LedgerCsvImportResponse {
  portfolio_id: string | number;
  imported_count: number;
  skipped_count?: number;
  errors?: string[];
  message?: string;
}

// Derivatives / F&O API
export const derivativesApi = {
  async getSummary(symbol: string = 'NIFTY'): Promise<DerivativesSummaryResponse> {
    const response = await apiClient.get('/derivatives/summary', {
      params: { symbol },
    });
    return response.data;
  },

  async getChain(
    symbol: string,
    params?: {
      expiry?: string;
      risk_free_rate?: number;
    }
  ): Promise<DerivativesChainResponse> {
    const response = await apiClient.get(`/derivatives/chain/${encodeURIComponent(symbol)}`, {
      params,
    });
    return response.data;
  },

  async calculateGreeks(payload: OptionGreeksRequest): Promise<OptionGreeksResponse> {
    const response = await apiClient.post('/derivatives/greeks', payload);
    return response.data;
  },

  async priceQuantlibOption(
    payload: QuantlibOptionPriceRequest
  ): Promise<QuantlibOptionPriceResponse> {
    const response = await apiClient.post('/derivatives/price-quantlib', payload);
    return response.data;
  },

  async calculatePayoff(payload: StrategyPayoffRequest): Promise<StrategyPayoffResponse> {
    const response = await apiClient.post('/derivatives/payoff', payload);
    return response.data;
  },
};

export interface TaxHarvestCliffAlert {
  ticker: string;
  lot_id?: number;
  buy_date?: string;
  holding_days?: number;
  days_to_ltcg: number;
  quantity?: number;
  unit_cost_inr?: number;
  current_price_inr?: number;
  unrealized_gain_inr: number;
  tax_saved_by_waiting_inr: number;
}

export interface TaxHarvestLtcgPlanItem {
  ticker: string;
  lot_id?: number;
  buy_date?: string;
  holding_days?: number;
  available_quantity?: number;
  quantity_to_harvest?: number;
  unit_cost_inr?: number;
  current_price_inr?: number;
  trade_value_inr?: number;
  harvested_gain_inr: number;
  estimated_tax_saved_inr?: number;
  round_trip_statutory_cost_inr: number;
  net_benefit_inr: number;
}

export interface TaxLossHarvestCandidate {
  ticker: string;
  lot_id?: number;
  buy_date?: string;
  holding_days?: number;
  quantity?: number;
  unit_cost_inr?: number;
  current_price_inr?: number;
  unrealized_loss_inr: number;
  loss_class: 'LTCL' | 'STCL' | string;
  set_off_rule?: string;
  estimated_tax_saved_inr: number;
}

export interface TaxHarvestResponse {
  portfolio_id?: number;
  as_of_date?: string;
  financial_year?: string;
  cost_schedule_date?: string;
  ltcg_exemption_limit_inr: number;
  ltcg_exemption_used_inr?: number;
  ltcg_exemption_remaining_inr: number;
  total_potential_tax_saved_inr: number;
  ltcg_cliff_alerts: TaxHarvestCliffAlert[];
  ltcg_125k_harvest_plan: TaxHarvestLtcgPlanItem[];
  tax_loss_harvest_candidates: TaxLossHarvestCandidate[];
}

// Portfolio Ledger Tax Report & Broker CSV Import API
export const ledgerApi = {
  async getTaxHarvest(
    portfolioId: string | number = 1,
    params?: {
      as_of_date?: string;
      fy_realized_ltcg_inr?: number;
      fy_realized_stcg_inr?: number;
      brokerage_pct?: number;
    }
  ): Promise<TaxHarvestResponse> {
    const response = await apiClient.get(
      `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/tax-harvest`,
      params ? { params } : undefined
    );
    return response.data;
  },
  async getTaxReport(
    portfolioId: string | number,
    params?: { financial_year?: string; fy?: string; grandfathering_fmv?: string }
  ): Promise<LedgerTaxReportResponse> {
    const queryParams: Record<string, string> = {};
    const financialYear = params?.financial_year ?? params?.fy;
    if (financialYear) {
      queryParams.financial_year = financialYear;
    }
    if (params?.grandfathering_fmv) {
      queryParams.grandfathering_fmv = params.grandfathering_fmv;
    }
    const response = await apiClient.get(
      `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/tax-report`,
      { params: Object.keys(queryParams).length > 0 ? queryParams : undefined }
    );
    return response.data;
  },

  async importCsv(
    portfolioId: string | number,
    payload: { csv_content: string; broker_format?: string; broker?: string } | File,
    brokerFormat?: string
  ): Promise<LedgerCsvImportResponse> {
    const url = `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/import-csv`;
    if (!('csv_content' in payload)) {
      const formData = new FormData();
      formData.append('file', payload);
      if (brokerFormat) {
        formData.append('broker_format', brokerFormat);
      }
      const response = await apiClient.post(url, formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      return response.data;
    }
    const resolvedFormat = payload.broker_format ?? payload.broker ?? brokerFormat;
    const wireBody: Record<string, string> = { csv_content: payload.csv_content };
    if (resolvedFormat) {
      wireBody.broker_format = resolvedFormat;
    }
    const response = await apiClient.post(url, wireBody);
    return response.data;
  },

  async applyCorporateAction(
    portfolioId: number,
    payload: Record<string, unknown>
  ): Promise<Record<string, unknown>> {
    const response = await apiClient.post(
      `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/corporate-action`,
      payload
    );
    return response.data;
  },
};

// ---------------------------------------------------------------------------
// Corporate Filings, Bulk/Block Deals & Local Alert Rules Wire Shapes
// ---------------------------------------------------------------------------

export interface CorporateFiling {
  id?: string | number | null;
  date?: string | null;
  filing_date?: string | null;
  published_at?: string | null;
  ticker?: string | null;
  symbol?: string | null;
  company_name?: string | null;
  headline?: string | null;
  subject?: string | null;
  title?: string | null;
  category?: string | null;
  source?: string | null;
  url?: string | null;
  source_url?: string | null;
  attachment_url?: string | null;
  exchange?: string | null;
}

export interface FilingsResponse {
  filings?: CorporateFiling[];
  items?: CorporateFiling[];
  data?: CorporateFiling[];
  count?: number;
  ticker?: string | null;
  as_of?: string | null;
  data_status?: string;
  message?: string | null;
}

export interface BulkBlockDeal {
  id?: string | number | null;
  date?: string | null;
  deal_date?: string | null;
  trade_date?: string | null;
  symbol?: string | null;
  ticker?: string | null;
  client?: string | null;
  client_name?: string | null;
  side?: string | null;
  buy_sell?: string | null;
  transaction_type?: string | null;
  deal_type?: string | null;
  qty?: number | null;
  quantity?: number | null;
  price?: number | null;
  trade_price?: number | null;
  value?: number | null;
  exchange?: string | null;
}

export interface BulkBlockDealsResponse {
  deals?: BulkBlockDeal[];
  items?: BulkBlockDeal[];
  data?: BulkBlockDeal[];
  count?: number;
  ticker?: string | null;
  as_of?: string | null;
  data_status?: string;
  message?: string | null;
}

export type AlertRuleType =
  | 'price_above'
  | 'price_below'
  | 'drawdown_pct'
  | 'promoter_pledge_gt';

export interface AlertRule {
  id: number | string;
  ticker: string;
  rule_type: AlertRuleType;
  threshold: number;
  label?: string | null;
  enabled: boolean;
  created_at?: string | null;
  updated_at?: string | null;
  last_triggered_at?: string | null;
}

export interface AlertRuleCreatePayload {
  ticker: string;
  rule_type: AlertRuleType;
  threshold: number;
  label?: string;
  enabled?: boolean;
}

export interface AlertRulesListResponse {
  rules?: AlertRule[];
  items?: AlertRule[];
  count?: number;
}

export interface TriggeredAlert {
  rule_id?: number | string | null;
  id?: number | string | null;
  ticker: string;
  rule_type: AlertRuleType | string;
  threshold: number | null;
  current_value?: number | null;
  observed_value?: number | null;
  label?: string | null;
  message?: string | null;
  triggered_at?: string | null;
  severity?: string | null;
}

export interface AlertEvaluationResponse {
  evaluated_count?: number;
  evaluated?: number;
  triggered_count?: number;
  triggered?: TriggeredAlert[];
  alerts?: TriggeredAlert[];
  evaluated_at?: string | null;
  message?: string | null;
}

// Corporate Filings & Bulk/Block Deals API
export const filingsApi = {
  async getFilings(
    ticker?: string,
    limit?: number
  ): Promise<FilingsResponse | CorporateFiling[]> {
    const params: Record<string, string | number> = {};
    if (ticker && ticker.trim()) params.ticker = ticker.trim().toUpperCase();
    if (typeof limit === 'number' && Number.isFinite(limit) && limit > 0) params.limit = limit;
    const response = await apiClient.get('/filings', {
      params: Object.keys(params).length > 0 ? params : undefined,
    });
    return response.data;
  },

  async getBulkBlockDeals(
    ticker?: string,
    limit?: number
  ): Promise<BulkBlockDealsResponse | BulkBlockDeal[]> {
    const params: Record<string, string | number> = {};
    if (ticker && ticker.trim()) params.ticker = ticker.trim().toUpperCase();
    if (typeof limit === 'number' && Number.isFinite(limit) && limit > 0) params.limit = limit;
    const response = await apiClient.get('/filings/deals', {
      params: Object.keys(params).length > 0 ? params : undefined,
    });
    return response.data;
  },
};

// Local Alert Rules API
export const alertsApi = {
  async listRules(): Promise<AlertRulesListResponse | AlertRule[]> {
    const response = await apiClient.get('/alerts');
    return response.data;
  },

  async createRule(payload: AlertRuleCreatePayload): Promise<AlertRule> {
    const response = await apiClient.post('/alerts', payload);
    return response.data;
  },

  async toggleRule(id: number | string, enabled: boolean): Promise<AlertRule> {
    const response = await apiClient.patch(`/alerts/${encodeURIComponent(String(id))}`, {
      enabled,
    });
    return response.data;
  },

  async deleteRule(
    id: number | string
  ): Promise<{ success?: boolean; deleted_id?: number | string; message?: string }> {
    const response = await apiClient.delete(`/alerts/${encodeURIComponent(String(id))}`);
    return response.data;
  },

  async evaluateRules(): Promise<AlertEvaluationResponse> {
    const response = await apiClient.post('/alerts/evaluate');
    return response.data;
  },
};

// ---------------------------------------------------------------------------
// Local System Operations: SQLite Backups & Broker WebSocket Feed
// ---------------------------------------------------------------------------

export interface SystemBackupSnapshot {
  filename: string;
  path?: string | null;
  size_bytes?: number | null;
  size_kb?: number | null;
  size_mb?: number | null;
  created_at?: string | null;
  timestamp?: string | null;
  modified_at?: string | null;
  integrity?: string | boolean | null;
  integrity_ok?: boolean | null;
  integrity_status?: string | null;
  sha256?: string | null;
}

export interface SystemBackupsListResponse {
  backups?: SystemBackupSnapshot[];
  snapshots?: SystemBackupSnapshot[];
  items?: SystemBackupSnapshot[];
  count?: number;
  backup_dir?: string | null;
  retention_count?: number | null;
  max_backups?: number | null;
  last_backup_at?: string | null;
  status?: string | null;
}

export interface SystemBackupRunResponse {
  success?: boolean;
  status?: string | null;
  filename?: string | null;
  path?: string | null;
  size_bytes?: number | null;
  created_at?: string | null;
  timestamp?: string | null;
  integrity?: string | boolean | null;
  integrity_ok?: boolean | null;
  integrity_status?: string | null;
  backup?: SystemBackupSnapshot | null;
  message?: string | null;
}

export interface BrokerWsStatusResponse {
  provider: string | null;
  enabled: boolean;
  configured?: boolean;
  connected?: boolean;
  status?: string | null;
  supported_providers: string[];
  env_vars?: string[];
  message?: string | null;
  last_tick_at?: string | null;
}

export interface SystemMetricsRouteStats {
  count?: number | null;
  errors?: number | null;
  client_errors?: number | null;
  p50_ms?: number | null;
  p95_ms?: number | null;
  p99_ms?: number | null;
  avg_ms?: number | null;
  [key: string]: unknown;
}

export interface SystemMetricsKernelEntry {
  rust?: number | null;
  python?: number | null;
  total?: number | null;
  [key: string]: unknown;
}

export interface SystemMetricsKernelTotals {
  rust?: number | null;
  python?: number | null;
  [key: string]: unknown;
}

export interface SystemMetricsCacheEntry {
  hits?: number | null;
  misses?: number | null;
  hit_rate?: number | null;
  hit_ratio?: number | null;
  [key: string]: unknown;
}

export interface SystemMetricsResponse {
  uptime_seconds?: number | null;
  requests_total?: number | null;
  errors_total?: number | null;
  routes?: Record<string, SystemMetricsRouteStats> | null;
  kernels?: Record<string, SystemMetricsKernelEntry | number | null | undefined> | null;
  kernel_totals?: SystemMetricsKernelTotals | null;
  caches?: Record<string, SystemMetricsCacheEntry | number | null | undefined> | null;
  /** Optional fallback compatibility for nested request shapes */
  requests?: {
    total?: number | null;
    total_requests?: number | null;
    errors?: number | null;
    p50_ms?: number | null;
    p95_ms?: number | null;
    latency_ms?: {
      p50?: number | null;
      p95?: number | null;
    } | null;
    by_route?: Record<string, SystemMetricsRouteStats> | null;
    [key: string]: unknown;
  } | null;
  status?: string | null;
  timestamp?: string | null;
}

// Local System Operations API (SQLite Backups, Broker WebSocket Feed & Runtime Telemetry)
export const systemApi = {
  async getBackups(): Promise<SystemBackupsListResponse> {
    const response = await apiClient.get('/system/backups');
    return response.data;
  },

  async triggerBackup(): Promise<SystemBackupRunResponse> {
    const response = await apiClient.post('/system/backups/run');
    return response.data;
  },

  async getBrokerWsStatus(): Promise<BrokerWsStatusResponse> {
    const response = await apiClient.get('/system/broker-ws/status');
    return response.data;
  },

  async getMetrics(): Promise<SystemMetricsResponse> {
    const response = await apiClient.get('/system/metrics');
    return response.data;
  },

  async optimizeSqlite(): Promise<SqliteMaintenanceResponse> {
    const response = await apiClient.post('/data/ops/sqlite-optimize');
    return response.data;
  },
};

export interface SqliteMaintenanceResponse {
  db_path: string;
  integrity_ok: boolean;
  quick_check_result: string[] | string;
  wal_checkpoint: Record<string, unknown>;
  db_size_bytes: number;
  wal_size_bytes: number;
  optimized: boolean;
  ran_at: string;
}

// Health check
export const healthApi = {
  async check(): Promise<{ status: string; timestamp: string; services?: Record<string, string> }> {
    const response = await apiClient.get('/health');
    return response.data;
  },
};


// ---------------------------------------------------------------------------
// Wave 7 Wire Shapes & API Helpers: MF+Equity X-Ray, Real Post-Tax Goal Planner, Local CAS PDF Import
// ---------------------------------------------------------------------------

export interface MfXrayDirectEquityInput {
  symbol?: string;
  isin?: string;
  value_inr: number;
}

export interface MfXrayMutualFundInput {
  scheme_code?: string;
  isin?: string;
  value_inr: number;
}

export interface MfXrayRequest {
  direct_equities: MfXrayDirectEquityInput[];
  mutual_funds: MfXrayMutualFundInput[];
  expected_cagr_pct?: number;
}

export interface MfXrayHoldingSource {
  type: 'direct' | 'mutual_fund' | string;
  name: string;
  symbol?: string | null;
  scheme_code?: string | null;
  isin?: string | null;
  weight_in_fund_pct?: number | null;
  value_inr: number;
}

export interface MfXrayLookthroughHolding {
  isin: string | null;
  name: string;
  sector: string;
  direct_value_inr: number;
  mf_value_inr: number;
  total_value_inr: number;
  total_weight_pct: number;
  sources: Array<MfXrayHoldingSource | string>;
}

export interface MfXraySectorExposure {
  sector: string;
  value_inr: number;
  weight_pct: number;
}

export interface MfXrayCommonHolding {
  isin: string;
  name: string;
  weight_a_pct: number;
  weight_b_pct: number;
  overlap_weight_pct: number;
}

export interface MfXrayOverlapPair {
  scheme_a: string;
  scheme_b: string;
  scheme_a_name?: string | null;
  scheme_b_name?: string | null;
  overlap_pct: number;
  common_holdings: MfXrayCommonHolding[] | number;
}

export interface MfXrayTerSchemeAudit {
  scheme_code: string | null;
  isin?: string | null;
  scheme_name: string | null;
  plan_type: string | null;
  value_inr: number;
  regular_ter_pct: number | null;
  current_ter_pct?: number | null;
  direct_ter_pct: number | null;
  ter_spread_pct: number | null;
  paired_scheme_code: string | null;
  paired_direct_scheme_code?: string | null;
  annual_drag_inr: number | null;
  ten_year_compounded_savings_inr: number | null;
}

export interface MfXrayTerAudit {
  expected_cagr_pct?: number;
  schemes: MfXrayTerSchemeAudit[];
  total_annual_ter_drag_inr: number;
  total_10y_compounded_savings_inr: number;
  regular_plan_count: number;
}

export interface MfXrayResponse {
  portfolio_id?: string;
  total_value_inr: number;
  direct_equity_value_inr: number;
  mutual_fund_value_inr: number;
  lookthrough_holdings: MfXrayLookthroughHolding[];
  sector_exposure: MfXraySectorExposure[];
  overlap_matrix: MfXrayOverlapPair[];
  ter_audit: MfXrayTerAudit;
  warnings: string[];
}

export interface GoalPlannerRequest {
  initial_corpus_inr: number;
  monthly_sip_inr: number;
  annual_step_up_pct: number;
  horizon_years: number;
  target_goal_today_inr: number;
  expected_annual_return_pct: number;
  annual_volatility_pct: number;
  inflation_pct?: number | null;
  apply_indian_ltcg_tax?: boolean;
  ltcg_rate_pct?: number;
  ltcg_annual_exemption_inr?: number;
  n_simulations?: number;
  seed?: number | null;
}

export interface GoalPlannerPercentiles {
  p10: number;
  p25: number;
  p50: number;
  p75: number;
  p90: number;
}

export interface GoalPlannerYearlyFanPoint {
  year: number;
  invested_inr: number;
  real_p10: number;
  real_p50: number;
  real_p90: number;
  nominal_p50: number;
}

export interface GoalPlannerResponse {
  horizon_years: number;
  inflation_pct: number;
  inflation_source: string;
  risk_free_rate_pct: number;
  risk_free_source: string;
  total_invested_inr: number;
  target_goal_today_inr: number;
  inflation_adjusted_target_inr: number;
  probability_of_success_pct: number;
  real_post_tax_percentiles: GoalPlannerPercentiles;
  nominal_post_tax_percentiles: GoalPlannerPercentiles;
  estimated_median_ltcg_tax_inr: number;
  yearly_fan_chart: GoalPlannerYearlyFanPoint[];
  required_monthly_sip_for_80pct_inr: number;
  warnings: string[];
}

export interface CasHoldingSummaryItem {
  isin: string;
  scheme_name: string;
  folio: string;
  units: number;
}

export interface CasImportResponse {
  status: string;
  dry_run: boolean;
  provider: string;
  folios_parsed: number;
  transactions_parsed: number;
  transactions_imported: number;
  duplicates_skipped: number;
  holdings_summary: CasHoldingSummaryItem[];
  warnings: string[];
}

export async function fetchMfXray(payload: MfXrayRequest): Promise<MfXrayResponse> {
  const response = await apiClient.post('/mutual-funds/xray', payload);
  return response.data;
}

export async function fetchPortfolioMfXray(
  portfolioId: string | number = 1
): Promise<MfXrayResponse> {
  const response = await apiClient.get(
    `/mutual-funds/portfolios/${encodeURIComponent(String(portfolioId))}/xray`
  );
  return response.data;
}

export async function runGoalPlanner(
  payload: GoalPlannerRequest
): Promise<GoalPlannerResponse> {
  const response = await apiClient.post('/analytics/goal-planner', payload);
  return response.data;
}

export async function importCasPdf(
  portfolioId: string | number,
  file: File,
  options?: { password?: string; dryRun?: boolean }
): Promise<CasImportResponse> {
  const formData = new FormData();
  formData.append('file', file);
  if (options?.password !== undefined && options.password !== '') {
    formData.append('password', options.password);
  }
  formData.append('dry_run', options?.dryRun ? 'true' : 'false');
  const response = await apiClient.post(
    `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/import-cas`,
    formData,
    {
      headers: { 'Content-Type': 'multipart/form-data' },
    }
  );
  return response.data;
}

// ---------------------------------------------------------------------------
// Wave 8 Wire Shapes & API Helpers: ITR-2 Schedule 112A Export & Sec 194 Dividend TDS
// ---------------------------------------------------------------------------

export interface Itr2Schedule112aRow {
  isin: string | null;
  symbol: string;
  quantity: number;
  buy_date: string;
  sell_date: string;
  sale_value_inr: number;
  cost_of_acquisition_inr: number;
  fmv_2018_per_share_inr: number | null;
  effective_cost_inr: number;
  ltcg_inr: number;
}

export interface AdvanceTaxBucket {
  period: string;
  stcg_inr: number;
  ltcg_inr: number;
}

export interface Itr2TaxReportResponse {
  fy: string;
  period_start: string;
  period_end: string;
  portfolio_id: number;
  schedule_112a_rows: Itr2Schedule112aRow[];
  stcg_total_inr: number;
  ltcg_total_inr: number;
  ltcg_exemption_inr: number;
  ltcg_exemption_used_inr?: number;
  taxable_ltcg_inr: number;
  estimated_stcg_tax_inr: number;
  estimated_ltcg_tax_inr: number;
  estimated_total_tax_inr?: number;
  advance_tax_buckets: {
    upto_jun15: AdvanceTaxBucket;
    jun16_to_sep15: AdvanceTaxBucket;
    sep16_to_dec15: AdvanceTaxBucket;
    dec16_to_mar15: AdvanceTaxBucket;
    mar16_to_mar31: AdvanceTaxBucket;
  };
  warnings: string[];
}

export interface DividendTdsCompanyRow {
  symbol: string;
  total_dividend_inr: number;
  tds_applicable: boolean;
  estimated_tds_inr: number;
  recorded_tds_inr?: number;
  payout_count: number;
}

export interface DividendTdsSummaryResponse {
  portfolio_id: number;
  fy: string;
  period_start: string;
  period_end: string;
  threshold_inr: number;
  tds_rate_pct: number;
  total_dividend_inr: number;
  total_estimated_tds_inr: number;
  companies_above_5000_threshold: DividendTdsCompanyRow[];
  companies: DividendTdsCompanyRow[];
  warnings: string[];
}

export async function fetchItr2TaxReport(
  portfolioId: string | number = 1,
  fy: string = '2025-26'
): Promise<Itr2TaxReportResponse> {
  const response = await apiClient.get(
    `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/tax-report/export`,
    { params: { fy, format: 'itr2_json' } }
  );
  return response.data;
}

export function downloadItr2Schedule112aCsvUrl(
  portfolioId: string | number = 1,
  fy: string = '2025-26'
): string {
  const params = new URLSearchParams({ fy, format: 'itr2_csv' });
  return `${API_BASE_URL}/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/tax-report/export?${params.toString()}`;
}

export async function fetchDividendTdsSummary(
  portfolioId: string | number = 1,
  fy: string = '2025-26'
): Promise<DividendTdsSummaryResponse> {
  const response = await apiClient.get(
    `/portfolio/portfolios/${encodeURIComponent(String(portfolioId))}/dividends/tds-summary`,
    { params: { fy } }
  );
  return response.data;
}

// ============================================================================
// Portfolio Decision & Action Center API (/api/v1/decisions/*)
// ============================================================================

export type TargetAllocationMethod =
  | 'hrp'
  | 'min_vol'
  | 'risk_parity'
  | 'equal_weight'
  | 'max_sharpe'
  | 'min_cvar';

export type ActionTicketAction =
  | 'BUY'
  | 'ADD'
  | 'TRIM'
  | 'SELL'
  | 'HARVEST_LTCG'
  | 'HARVEST_STCL'
  | 'WAIT_FOR_LTCG'
  | 'HOLD';

export type ActionTicketPriority = 'high' | 'medium' | 'low';

export interface ActionPlanRequest {
  portfolio_id?: number | null;
  fresh_cash_inr?: number;
  max_single_weight?: number;
  max_sector_weight?: number;
  target_method?: TargetAllocationMethod;
  tax_aware?: boolean;
  risk_budget_pct?: number | null;
  rebalance_band_pct?: number;
  brokerage_pct?: number;
  include_technicals?: boolean;
}

export interface DecisionRegimeContext {
  current_regime: string;
  stability_pct?: number | null;
  crash_veto_applied: boolean;
  unavailable_reason?: string | null;
}

export interface ActionPlanSummary {
  actionable_count: number;
  wait_for_ltcg_count: number;
  harvest_count: number;
  total_buy_inr: number;
  total_sell_inr: number;
  estimated_tax_inr: number;
  estimated_statutory_cost_inr: number;
  potential_tax_saved_inr: number;
  recommended_cash_reserve_pct: number;
}

export interface QuantitativeDrivers {
  weight_breach_pct: number;
  euler_risk_contribution_pct?: number | null;
  hhi_contribution: number;
  ltcg_cliff_days?: number | null;
  rsi_14?: number | null;
  trend_vs_200sma?: string | null;
  adv_20d_inr?: number | null;
  days_to_liquidate_at_10pct_adv?: number | null;
  regime_state: string;
}

export interface ActionTicket {
  ticker: string;
  action: ActionTicketAction;
  priority: ActionTicketPriority;
  current_weight_pct: number;
  target_weight_pct: number;
  delta_weight_pct: number;
  delta_inr: number;
  current_price_inr?: number | null;
  recommended_shares?: number | null;
  timing_signal: string;
  estimated_tax_inr: number;
  estimated_tax_if_executed_now_inr?: number | null;
  estimated_statutory_cost_inr: number;
  net_benefit_rationale: string;
  plain_english_headline: string;
  quantitative_drivers: QuantitativeDrivers;
}

export interface FreshCashAllocationItem {
  ticker: string;
  current_weight_pct: number;
  post_inflow_weight_pct: number;
  target_weight_pct: number;
  allocation_inr: number;
  recommended_shares: number;
  current_price_inr: number;
  statutory_cost_inr: number;
  rationale: string;
}

export interface FreshCashPlan {
  fresh_cash_inr: number;
  deployed_inr: number;
  unallocated_residual_inr: number;
  estimated_statutory_cost_inr: number;
  capital_gains_tax_inr: number;
  tax_avoided_note: string;
  allocations: FreshCashAllocationItem[];
}

export interface PortfolioStatsSnapshot {
  herfindahl_index?: number | null;
  effective_positions?: number | null;
  max_single_weight_pct: number;
  top_sector_weight_pct: number;
  annualized_volatility_pct?: number | null;
  expected_sharpe?: number | null;
  max_risk_contribution_pct?: number | null;
}

export interface BeforeAfterDeltas {
  herfindahl_index?: number | null;
  effective_positions?: number | null;
  max_single_weight_pct?: number | null;
  top_sector_weight_pct?: number | null;
  annualized_volatility_pct?: number | null;
  expected_sharpe?: number | null;
  max_risk_contribution_pct?: number | null;
}

export interface BeforeAfterProjection {
  before: PortfolioStatsSnapshot;
  after: PortfolioStatsSnapshot;
  deltas: BeforeAfterDeltas;
  total_tax_and_cost_drag_inr: number;
  basis_note: string;
}

export interface ActionPlanResponse {
  status: 'ok' | 'empty_portfolio';
  as_of: string;
  portfolio_id?: number | null;
  portfolio_value_inr: number;
  fresh_cash_inr: number;
  target_method: string;
  cov_estimator?: string | null;
  fallback_reason?: string | null;
  regime_context: DecisionRegimeContext;
  onboarding_note?: string | null;
  summary: ActionPlanSummary;
  tickets: ActionTicket[];
  fresh_cash_plan?: FreshCashPlan | null;
  before_after_projection?: BeforeAfterProjection | null;
  data_quality_warnings: string[];
  model_disclosure: string;
}

export interface EvaluateTradeRequest {
  ticker: string;
  side: 'BUY' | 'SELL';
  amount_inr?: number | null;
  shares?: number | null;
  portfolio_id?: number | null;
  max_single_weight?: number;
  max_sector_weight?: number;
  risk_budget_pct?: number | null;
  brokerage_pct?: number;
  funding?: 'fresh_cash' | 'pro_rata_trim';
}

export interface SizingCapDetail {
  weight_pct?: number | null;
  amount_inr?: number | null;
  formula: string;
  unavailable_reason?: string | null;
}

export interface SizingCapsBlock {
  caps: Record<string, SizingCapDetail>;
  binding_constraint: string;
  optimal_amount_inr?: number | null;
  optimal_shares?: number | null;
}

export interface FitSubScores {
  diversification_fit?: number | null;
  concentration_fit?: number | null;
  risk_vol_fit?: number | null;
  liquidity_timing_fit?: number | null;
}

export interface PortfolioFitScore {
  score: number;
  verdict: 'Strong Fit' | 'Moderate Fit (Watch Constraints)' | 'Poor Fit / High Risk';
  sub_scores: FitSubScores;
  measured_legs: number;
  total_legs: number;
}

export interface MarginalImpactBlock {
  avg_correlation_to_portfolio?: number | null;
  marginal_vol_delta_pct?: number | null;
  marginal_var_95_delta_pct?: number | null;
  marginal_cvar_95_delta_pct?: number | null;
  marginal_sharpe_delta?: number | null;
  marginal_hhi_delta?: number | null;
  post_trade_weight_pct: number;
  post_trade_sector_weight_pct: number;
  sector_cap_breached: boolean;
}

export interface StatutoryCostBreakdown {
  stt: number;
  stamp_duty: number;
  exchange_txn: number;
  sebi: number;
  gst: number;
  brokerage: number;
  total_inr: number;
  schedule_date: string;
  fallback_reason?: string | null;
}

export interface LtcgCliffAffectedLot {
  lot_id?: number | null;
  acquired_date: string;
  quantity: number;
  days_to_ltcg: number;
  gain_inr: number;
  tax_saved_by_waiting_inr: number;
}

export interface LtcgCliffWarning {
  days_to_ltcg: number;
  tax_saved_by_waiting_inr: number;
  affected_lots?: LtcgCliffAffectedLot[];
  message: string;
}

export interface TimingCheckBlock {
  timing_signal: string;
  rsi_14?: number | null;
  close_vs_50sma_pct?: number | null;
  close_vs_200sma_pct?: number | null;
  atr_14_pct?: number | null;
  adv_20d_inr?: number | null;
  regime_state: string;
  ltcg_cliff_warning?: LtcgCliffWarning | null;
  fo_ban_status: string;
  fo_ban_reason: string;
}

export interface FifoLotConsumed {
  lot_id?: number | null;
  acquired_date: string;
  quantity_disposed: number;
  unit_cost_inr: number;
  term_class: string;
  days_to_ltcg: number;
  estimated_gain_inr: number;
  estimated_tax_inr: number;
}

export interface TradeTaxPreview {
  stcg_gain_inr: number;
  ltcg_gain_inr: number;
  estimated_stcg_tax_inr: number;
  estimated_ltcg_tax_inr: number;
  total_estimated_tax_inr: number;
  lots_consumed: FifoLotConsumed[];
}

export interface EvaluateTradeResponse {
  status: 'ok' | 'price_unavailable';
  as_of: string;
  ticker: string;
  side: 'BUY' | 'SELL';
  sizing_mode?: 'auto_optimal_4cap' | 'user_specified' | null;
  current_price_inr?: number | null;
  proposed_amount_inr?: number | null;
  proposed_shares?: number | null;
  held_quantity?: number | null;
  oversell_warning: boolean;
  message?: string | null;
  fit_score?: PortfolioFitScore | null;
  sizing_caps?: SizingCapsBlock | null;
  marginal_impact?: MarginalImpactBlock | null;
  timing_check?: TimingCheckBlock | null;
  statutory_costs?: StatutoryCostBreakdown | null;
  tax_preview?: TradeTaxPreview | null;
  warnings: string[];
  fo_ban_status: string;
  fo_ban_reason: string;
  model_disclosure: string;
}

export const decisionsApi = {
  async getActionPlan(req: ActionPlanRequest = {}): Promise<ActionPlanResponse> {
    const response = await apiClient.post('/decisions/action-plan', req);
    return response.data;
  },

  async evaluateTrade(req: EvaluateTradeRequest): Promise<EvaluateTradeResponse> {
    const response = await apiClient.post('/decisions/evaluate-trade', req);
    return response.data;
  },
};

export default apiClient;
