"""FastAPI router for the Portfolio Decision & Action Center endpoints."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.analytics import get_data_service
from app.db.database import get_db_session
from app.services.data_service import DataService
from app.services.decision_engine_service import (
    ActionPlanRequest,
    EvaluateTradeRequest,
    build_action_plan,
    evaluate_trade,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Action Plan Response Models
# ---------------------------------------------------------------------------


class RegimeContext(BaseModel):
    current_regime: str
    stability_pct: Optional[float] = None
    crash_veto_applied: bool = False
    unavailable_reason: Optional[str] = None


class ActionPlanSummary(BaseModel):
    actionable_count: int
    wait_for_ltcg_count: int
    harvest_count: int
    total_buy_inr: float
    total_sell_inr: float
    estimated_tax_inr: float
    estimated_statutory_cost_inr: float
    potential_tax_saved_inr: float
    recommended_cash_reserve_pct: float


class QuantitativeDrivers(BaseModel):
    weight_breach_pct: float
    euler_risk_contribution_pct: Optional[float] = None
    hhi_contribution: float
    ltcg_cliff_days: Optional[int] = None
    rsi_14: Optional[float] = None
    trend_vs_200sma: Optional[str] = None
    adv_20d_inr: Optional[float] = None
    days_to_liquidate_at_10pct_adv: Optional[float] = None
    regime_state: str


class ActionTicket(BaseModel):
    ticker: str
    action: Literal[
        "BUY",
        "ADD",
        "TRIM",
        "SELL",
        "HARVEST_LTCG",
        "HARVEST_STCL",
        "WAIT_FOR_LTCG",
        "HOLD",
    ]
    priority: Literal["high", "medium", "low"]
    current_weight_pct: float
    target_weight_pct: float
    delta_weight_pct: float
    delta_inr: float
    current_price_inr: Optional[float] = None
    recommended_shares: Optional[int] = None
    timing_signal: str
    estimated_tax_inr: float
    estimated_tax_if_executed_now_inr: Optional[float] = None
    estimated_statutory_cost_inr: float
    net_benefit_rationale: str
    plain_english_headline: str
    quantitative_drivers: QuantitativeDrivers


class FreshCashAllocationItem(BaseModel):
    ticker: str
    current_weight_pct: float
    post_inflow_weight_pct: float
    target_weight_pct: float
    allocation_inr: float
    recommended_shares: int
    current_price_inr: float
    statutory_cost_inr: float
    rationale: str


class FreshCashPlan(BaseModel):
    fresh_cash_inr: float
    deployed_inr: float
    unallocated_residual_inr: float
    estimated_statutory_cost_inr: float
    capital_gains_tax_inr: float = 0.0
    tax_avoided_note: str
    allocations: List[FreshCashAllocationItem]


class PortfolioStatsSnapshot(BaseModel):
    herfindahl_index: Optional[float] = None
    effective_positions: Optional[float] = None
    max_single_weight_pct: float
    top_sector_weight_pct: float
    annualized_volatility_pct: Optional[float] = None
    expected_sharpe: Optional[float] = None
    max_risk_contribution_pct: Optional[float] = None


class BeforeAfterDeltas(BaseModel):
    herfindahl_index: Optional[float] = None
    effective_positions: Optional[float] = None
    max_single_weight_pct: Optional[float] = None
    top_sector_weight_pct: Optional[float] = None
    annualized_volatility_pct: Optional[float] = None
    expected_sharpe: Optional[float] = None
    max_risk_contribution_pct: Optional[float] = None


class BeforeAfterProjection(BaseModel):
    before: PortfolioStatsSnapshot
    after: PortfolioStatsSnapshot
    deltas: BeforeAfterDeltas
    total_tax_and_cost_drag_inr: float
    basis_note: str


class ActionPlanResponse(BaseModel):
    status: Literal["ok", "empty_portfolio"]
    as_of: str
    portfolio_id: Optional[int] = None
    portfolio_value_inr: float
    fresh_cash_inr: float
    target_method: str
    cov_estimator: Optional[str] = None
    fallback_reason: Optional[str] = None
    regime_context: RegimeContext
    onboarding_note: Optional[str] = None
    summary: ActionPlanSummary
    tickets: List[ActionTicket]
    fresh_cash_plan: Optional[FreshCashPlan] = None
    before_after_projection: Optional[BeforeAfterProjection] = None
    data_quality_warnings: List[str]
    model_disclosure: str


# ---------------------------------------------------------------------------
# Evaluate Trade Response Models
# ---------------------------------------------------------------------------


class SizingCapDetail(BaseModel):
    weight_pct: Optional[float] = None
    amount_inr: Optional[float] = None
    formula: str
    unavailable_reason: Optional[str] = None


class SizingCapsBlock(BaseModel):
    caps: Dict[str, SizingCapDetail]
    binding_constraint: str
    optimal_amount_inr: Optional[float] = None
    optimal_shares: Optional[int] = None


class FitSubScores(BaseModel):
    diversification_fit: Optional[float] = None
    concentration_fit: Optional[float] = None
    risk_vol_fit: Optional[float] = None
    liquidity_timing_fit: Optional[float] = None


class PortfolioFitScore(BaseModel):
    score: float
    verdict: Literal[
        "Strong Fit",
        "Moderate Fit (Watch Constraints)",
        "Poor Fit / High Risk",
    ]
    sub_scores: FitSubScores
    measured_legs: int
    total_legs: int


class MarginalImpactBlock(BaseModel):
    avg_correlation_to_portfolio: Optional[float] = None
    marginal_vol_delta_pct: Optional[float] = None
    marginal_var_95_delta_pct: Optional[float] = None
    marginal_cvar_95_delta_pct: Optional[float] = None
    marginal_sharpe_delta: Optional[float] = None
    marginal_hhi_delta: Optional[float] = None
    post_trade_weight_pct: float
    post_trade_sector_weight_pct: float
    sector_cap_breached: bool


class StatutoryCostBreakdown(BaseModel):
    stt: float
    stamp_duty: float
    exchange_txn: float
    sebi: float
    gst: float
    brokerage: float
    total_inr: float
    schedule_date: str
    fallback_reason: Optional[str] = None


class TimingCheckBlock(BaseModel):
    timing_signal: str
    rsi_14: Optional[float] = None
    close_vs_50sma_pct: Optional[float] = None
    close_vs_200sma_pct: Optional[float] = None
    atr_14_pct: Optional[float] = None
    adv_20d_inr: Optional[float] = None
    regime_state: str
    ltcg_cliff_warning: Optional[Dict[str, Any]] = None
    fo_ban_status: str
    fo_ban_reason: str


class EvaluateTradeResponse(BaseModel):
    status: Literal["ok", "price_unavailable"]
    as_of: str
    ticker: str
    side: Literal["BUY", "SELL"]
    sizing_mode: Optional[Literal["auto_optimal_4cap", "user_specified"]] = None
    current_price_inr: Optional[float] = None
    proposed_amount_inr: Optional[float] = None
    proposed_shares: Optional[int] = None
    held_quantity: Optional[float] = None
    oversell_warning: bool = False
    message: Optional[str] = None
    fit_score: Optional[PortfolioFitScore] = None
    sizing_caps: Optional[SizingCapsBlock] = None
    marginal_impact: Optional[MarginalImpactBlock] = None
    timing_check: Optional[TimingCheckBlock] = None
    statutory_costs: Optional[StatutoryCostBreakdown] = None
    tax_preview: Optional[Dict[str, Any]] = None
    warnings: List[str] = []
    fo_ban_status: str
    fo_ban_reason: str
    model_disclosure: str


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/action-plan", response_model=ActionPlanResponse)
async def post_action_plan(
    req: ActionPlanRequest,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> ActionPlanResponse:
    """Generate a prioritized, tax-aware Portfolio Action Plan."""
    payload = await build_action_plan(db, req, data_service=data_service)
    return ActionPlanResponse(**payload)


@router.post("/evaluate-trade", response_model=EvaluateTradeResponse)
async def post_evaluate_trade(
    req: EvaluateTradeRequest,
    db: AsyncSession = Depends(get_db_session),
    data_service: DataService = Depends(get_data_service),
) -> EvaluateTradeResponse:
    """Evaluate a proposed BUY or SELL trade with 4-Cap Sizing, Fit Score, and Indian Tax Preview."""
    payload = await evaluate_trade(db, req, data_service=data_service)
    return EvaluateTradeResponse(**payload)
