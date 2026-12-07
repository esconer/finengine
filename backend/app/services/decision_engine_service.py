"""Portfolio Decision & Action Center service.

Composes FinEngine's existing verified optimization, risk-contribution,
concentration, FIFO Indian tax-lot, statutory cost, regime, and technical
indicator services into two deterministic decision workflows:

1. ``build_action_plan``  (``POST /api/v1/decisions/action-plan``)
2. ``evaluate_trade``     (``POST /api/v1/decisions/evaluate-trade``)

Design invariants:
- Zero duplication of statutory costs (always ``bfinance.costs.quote_leg``).
- Zero fabrication: unpriced holdings emit ``recommended_shares = None``;
  unmeasurable correlations/metrics emit ``None``; NSE F&O ban status emits
  ``"not_checked_unavailable"``; empty portfolios return HTTP 200 with
  ``status = "empty_portfolio"``.
- Inflow-only fresh-cash deployment uses ``math.floor`` so
  ``deployed_inr <= fresh_cash_inr`` and triggers ₹0 capital gains tax.
- Exact Sec 2(42A) calendar-month anniversary check (strictly > 12 months)
  for Indian equity LTCG cliff detection (1–30 days from LTCG).
- Before vs. After projection is scored on the identical aligned return
  sample and covariance matrix (PA-2 invariant).
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import math
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import PortfolioPosition
from app.models.ledger import TaxLot
from app.services.analytics_engine import AnalyticsEngine
from app.services.data_service import DataService, canonical_ticker
from app.services.family_portfolio_service import FamilyPosition
from app.services.health_brief_service import _is_unpriced, _position_value_inr
from app.services.indicators_service import IndicatorsService
from app.services.ledger_service import (
    _INDIAN_LTCG_EXEMPTION_INR,
    _INDIAN_LTCG_TAX_RATE,
    _INDIAN_STCG_TAX_RATE,
    analyze_tax_harvest,
    get_realized_gains,
)
from app.services.optimization_service import (
    TRADING_DAYS,
    _estimate_covariance,
    _moments,
    _nearest_psd,
    optimize as optimize_portfolio,
)
from app.services.regime_service import detect_regime
from app.utils.allocations import half_up
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# ---------------------------------------------------------------------------
# Constants & Disclosures
# ---------------------------------------------------------------------------

MODEL_DISCLOSURE = (
    "Quantitative decision-support model based on historical market data, "
    "portfolio weights, and Indian tax rules (Sec 111A/112A). "
    "Not SEBI-registered investment advice."
)

FO_BAN_STATUS_UNAVAILABLE = "not_checked_unavailable"
FO_BAN_REASON_UNAVAILABLE = "NSE MWPL/F&O ban feed is not yet wired in local data lake"

DEFAULT_RISK_FREE_RATE = 0.065
_MIN_COV_SESSIONS = 20
_QTY_EPS = 1e-9
_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_ACTION_ORDER = {
    "WAIT_FOR_LTCG": 0,
    "SELL": 1,
    "TRIM": 2,
    "HARVEST_LTCG": 3,
    "HARVEST_STCL": 4,
    "BUY": 5,
    "ADD": 6,
    "HOLD": 7,
}


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class ActionPlanRequest(BaseModel):
    portfolio_id: Optional[int] = Field(
        default=None,
        description="Optional family_portfolios.id; defaults to primary PortfolioPosition table",
    )
    fresh_cash_inr: float = Field(default=0.0, ge=0.0, le=1e11)
    max_single_weight: float = Field(default=0.20, ge=0.05, le=1.0)
    max_sector_weight: float = Field(default=0.40, ge=0.10, le=1.0)
    target_method: Literal[
        "hrp", "min_vol", "risk_parity", "equal_weight", "max_sharpe", "min_cvar"
    ] = "hrp"
    tax_aware: bool = True
    risk_budget_pct: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=100.0,
        description="Optional annualized portfolio vol ceiling (%)",
    )
    rebalance_band_pct: float = Field(
        default=2.0,
        ge=0.0,
        le=15.0,
        description="Deadband below which drift is HOLD",
    )
    brokerage_pct: float = Field(default=0.0, ge=0.0, le=5.0)
    include_technicals: bool = True


class EvaluateTradeRequest(BaseModel):
    ticker: str = Field(..., min_length=1, max_length=20)
    side: Literal["BUY", "SELL"]
    amount_inr: Optional[float] = Field(default=None, gt=0.0, le=1e11)
    shares: Optional[int] = Field(default=None, gt=0, le=10_000_000)
    portfolio_id: Optional[int] = None
    max_single_weight: float = Field(default=0.20, ge=0.05, le=1.0)
    max_sector_weight: float = Field(default=0.40, ge=0.10, le=1.0)
    risk_budget_pct: Optional[float] = Field(default=None, gt=0.0, le=100.0)
    brokerage_pct: float = Field(default=0.0, ge=0.0, le=5.0)
    funding: Literal["fresh_cash", "pro_rata_trim"] = "fresh_cash"

    @model_validator(mode="after")
    def _validate_sizing_inputs(self) -> "EvaluateTradeRequest":
        if self.amount_inr is not None and self.shares is not None:
            raise ValueError("Provide at most one of 'amount_inr' or 'shares', not both.")
        if self.side == "SELL" and self.amount_inr is None and self.shares is None:
            raise ValueError("For SELL evaluations, provide either 'amount_inr' or 'shares'.")
        return self


# ---------------------------------------------------------------------------
# Pure-Math & Deterministic Helpers (Zero DB / Network Dependencies)
# ---------------------------------------------------------------------------


def _finite(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _finite_pos(val: Any) -> Optional[float]:
    num = _finite(val)
    return num if num is not None and num > 0.0 else None


def _indian_fy_for_date(d: date) -> str:
    """Return Indian financial year label like 'FY2026-27' for a date."""
    start_year = d.year if d.month >= 4 else d.year - 1
    end_short = (start_year + 1) % 100
    return f"FY{start_year}-{end_short:02d}"


def _format_inr(amount: float) -> str:
    """Format INR value with standard comma grouping for plain-English headlines."""
    rounded = round(abs(float(amount)))
    return f"₹{rounded:,.0f}"


def ltcg_eligibility_days(acquired_date: date, as_of_date: date) -> Tuple[bool, int]:
    """Exact Indian Income-tax Act Sec 2(42A) calendar-month anniversary check.

    Listed equity qualifies for LTCG only when held strictly MORE than 12
    calendar months (``as_of_date > anniversary``). Handles leap years cleanly.

    Returns:
        ``(is_ltcg, days_to_ltcg)`` where ``days_to_ltcg == 0`` if already LTCG,
        otherwise the exact number of calendar days until the first LTCG-eligible
        disposal date (``anniversary + 1 day``).
    """
    try:
        anniversary = acquired_date.replace(year=acquired_date.year + 1)
    except ValueError:
        # Feb 29 -> Feb 28 in non-leap year
        anniversary = date(acquired_date.year + 1, 2, 28)

    if as_of_date > anniversary:
        return True, 0

    first_ltcg_date = anniversary + timedelta(days=1)
    return False, max(1, (first_ltcg_date - as_of_date).days)


def project_box_simplex(
    raw_weights: Sequence[float] | np.ndarray,
    max_single_weight: float,
    *,
    max_iter: int = 60,
    tol: float = 1e-12,
) -> Tuple[np.ndarray, float, Optional[str]]:
    """Exact Euclidean (water-filling) projection onto the box-constrained simplex.

    Solves:
        min_w ||w - raw_weights||_2^2
        s.t.  0 <= w_i <= u_eff,  sum(w_i) == 1.0

    If ``N * max_single_weight < 1.0``, relaxes ``u_eff = 1.0 / N`` and emits a
    constraint warning instead of failing or returning an unnormalized vector.
    """
    raw = np.asarray(raw_weights, dtype=float).ravel()
    n = raw.size
    if n == 0:
        return np.array([], dtype=float), float(max_single_weight), None

    raw = np.where(np.isfinite(raw), raw, 0.0)
    u = float(max_single_weight)
    warning: Optional[str] = None

    if n * u < 1.0 - 1e-12:
        u_eff = 1.0 / n
        warning = (
            f"max_single_weight ({u * 100:.1f}%) is infeasible for {n} holdings; "
            f"relaxed effective single-stock cap to {u_eff * 100:.1f}% (1/N)."
        )
        return np.full(n, u_eff, dtype=float), u_eff, warning

    if n == 1:
        return np.array([1.0], dtype=float), max(u, 1.0), None

    u_eff = min(1.0, u)
    # Find lambda such that f(lam) = sum(clip(raw - lam, 0, u_eff)) == 1.0
    # f(lam) is monotonically non-increasing in lam.
    low = float(np.min(raw) - u_eff - 1.0)
    high = float(np.max(raw) + 1.0)

    for _ in range(max_iter):
        mid = 0.5 * (low + high)
        val = float(np.sum(np.clip(raw - mid, 0.0, u_eff)))
        if abs(val - 1.0) <= tol:
            low = high = mid
            break
        if val > 1.0:
            low = mid
        else:
            high = mid

    lam = 0.5 * (low + high)
    proj = np.clip(raw - lam, 0.0, u_eff)
    total = float(np.sum(proj))
    if total > 0.0 and abs(total - 1.0) > 1e-12:
        # Tiny numerical polish without violating upper box bound
        residual = 1.0 - total
        if residual > 0.0:
            slack = np.maximum(0.0, u_eff - proj)
            s_sum = float(np.sum(slack))
            if s_sum > 0.0:
                proj = np.clip(proj + residual * (slack / s_sum), 0.0, u_eff)
        else:
            p_sum = float(np.sum(proj))
            if p_sum > 0.0:
                proj = np.clip(proj + residual * (proj / p_sum), 0.0, u_eff)

    return proj, u_eff, warning


def compute_risk_parity_weights(
    cov: np.ndarray,
    *,
    max_iter: int = 500,
    tol: float = 1e-10,
) -> np.ndarray:
    """Exact Equal Risk Contribution (ERC) weights via Spinu / cyclical coordinate descent.

    Solves ``w_i * (Sigma w)_i = (1/N) * w^T Sigma w`` subject to ``w >= 0, sum(w) = 1``.
    Uses the strictly convex Spinu (2013) reformulation:
        min_{y > 0} 0.5 * y^T Sigma y - (1/N) * sum(log(y_i))
    with exact coordinate updates, then normalizes ``w = y / sum(y)``.
    """
    sigma = np.asarray(cov, dtype=float)
    n = sigma.shape[0]
    if n == 0:
        return np.array([], dtype=float)
    if n == 1:
        return np.array([1.0], dtype=float)

    sigma = _nearest_psd(sigma)
    diag = np.diag(sigma).copy()
    scale = float(np.mean(diag[diag > 0])) if np.any(diag > 0) else 1.0
    ridge = max(scale * 1e-8, 1e-12)
    sigma_reg = sigma + np.eye(n) * ridge

    # Initialize inversely to volatility
    vols = np.sqrt(np.maximum(np.diag(sigma_reg), 1e-12))
    y = 1.0 / vols
    y = y / float(np.sum(y))

    budget = 1.0 / n
    for _ in range(max_iter):
        y_prev = y.copy()
        for i in range(n):
            a_ii = float(sigma_reg[i, i])
            # Cross-term excluding i
            cross = float(sigma_reg[i, :] @ y) - a_ii * y[i]
            disc = cross * cross + 4.0 * a_ii * budget
            y[i] = (-cross + math.sqrt(max(disc, 0.0))) / (2.0 * a_ii)
            if y[i] <= 1e-15:
                y[i] = 1e-15
        if float(np.max(np.abs(y - y_prev))) < tol * max(1.0, float(np.max(y))):
            break

    total = float(np.sum(y))
    if total <= 0.0 or not math.isfinite(total):
        return np.full(n, 1.0 / n, dtype=float)
    return y / total


def compute_euler_vol_contributions(
    cov: np.ndarray,
    weights: Sequence[float] | np.ndarray,
) -> Tuple[Optional[float], np.ndarray]:
    """Analytic Euler volatility risk contributions: ``RC_i = w_i (Sigma w)_i / sigma_p``.

    Returns:
        ``(sigma_p, rc_pct)`` where ``sigma_p`` is annualized portfolio volatility
        (decimal) and ``rc_pct`` is each asset's percentage share of portfolio
        volatility (summing to 100.0 when ``sigma_p > 0``).
    """
    w = np.asarray(weights, dtype=float).ravel()
    n = w.size
    if n == 0:
        return None, np.array([], dtype=float)
    sigma = np.asarray(cov, dtype=float)
    if sigma.shape != (n, n) or not np.isfinite(sigma).all() or not np.isfinite(w).all():
        return None, np.full(n, np.nan, dtype=float)

    sigma_w = sigma @ w
    var_p = float(w @ sigma_w)
    if not math.isfinite(var_p) or var_p <= 1e-16:
        return None, np.full(n, np.nan, dtype=float)

    sigma_p = math.sqrt(var_p)
    rc_abs = (w * sigma_w) / sigma_p
    rc_pct = (rc_abs / sigma_p) * 100.0
    return sigma_p, rc_pct


def apply_risk_budget_scaling(
    weights: np.ndarray,
    cov: Optional[np.ndarray],
    risk_budget_pct: Optional[float],
) -> Tuple[np.ndarray, float]:
    """Scale risky weights down when target volatility exceeds ``risk_budget_pct``.

    Returns ``(scaled_weights, recommended_cash_reserve_pct)``.
    """
    if risk_budget_pct is None or cov is None or weights.size == 0:
        return weights.copy(), 0.0

    sigma_max = float(risk_budget_pct) / 100.0
    var_p = float(weights @ cov @ weights)
    if not math.isfinite(var_p) or var_p <= 1e-16:
        return weights.copy(), 0.0

    sigma_p = math.sqrt(var_p)
    if sigma_p <= sigma_max:
        return weights.copy(), 0.0

    scale = max(0.0, min(1.0, sigma_max / sigma_p))
    cash_reserve_pct = round((1.0 - scale) * 100.0, 2)
    return weights * scale, cash_reserve_pct


def quote_indian_leg_cost(
    is_buy: bool,
    amount_inr: float,
    trade_date: date,
    brokerage_pct: float = 0.0,
) -> Dict[str, Any]:
    """Quote itemized Indian equity delivery statutory charges via ``bfinance.costs.quote_leg``.

    Single source of truth for STT, stamp duty, exchange txn, SEBI fee, GST,
    and brokerage. Never hardcodes statutory percentages.
    """
    if amount_inr <= 0.0 or not math.isfinite(amount_inr):
        return {
            "stt": 0.0,
            "stamp_duty": 0.0,
            "exchange_txn": 0.0,
            "sebi": 0.0,
            "gst": 0.0,
            "brokerage": 0.0,
            "total_inr": 0.0,
            "schedule_date": trade_date.isoformat(),
            "fallback_reason": None,
        }

    import bfinance.costs as bf_costs

    sched = bf_costs.bundled_schedule()
    shape = bf_costs.DELIVERY_BUY if is_buy else bf_costs.DELIVERY_SELL
    fallback_reason: Optional[str] = None
    sched_date = trade_date

    if sched.floor is not None and sched_date < sched.floor:
        sched_date = sched.floor
        fallback_reason = "requested_date_before_schedule_floor"
    elif sched.ceiling is not None and sched_date > sched.ceiling:
        sched_date = sched.ceiling
        fallback_reason = "requested_date_after_schedule_ceiling"

    try:
        leg = bf_costs.quote_leg(
            shape,
            trade_date=sched_date,
            amount=float(amount_inr),
            brokerage_pct=float(brokerage_pct),
            schedule=sched,
        )
    except bf_costs.CostScheduleCoverageError:
        sched_date = sched.ceiling or sched.stt_circular.effective_from or sched.floor
        fallback_reason = "cost_schedule_coverage_fallback"
        leg = bf_costs.quote_leg(
            shape,
            trade_date=sched_date,
            amount=float(amount_inr),
            brokerage_pct=float(brokerage_pct),
            schedule=sched,
        )

    component_map = {
        "stt": 0.0,
        "stamp_duty": 0.0,
        "exchange_txn": 0.0,
        "sebi": 0.0,
        "gst": 0.0,
        "brokerage": 0.0,
    }
    for item in getattr(leg, "items", ()):
        comp = str(getattr(item, "component", "")).lower()
        rupees = round(float(getattr(item, "rupees", 0.0)), 2)
        if comp == "stt":
            component_map["stt"] += rupees
        elif comp == "stamp_duty":
            component_map["stamp_duty"] += rupees
        elif comp in {"exchange_charge", "exchange_txn", "ipft"}:
            component_map["exchange_txn"] += rupees
        elif comp in {"sebi_turnover", "sebi"}:
            component_map["sebi"] += rupees
        elif comp == "gst":
            component_map["gst"] += rupees
        elif comp == "brokerage":
            component_map["brokerage"] += rupees

    return {
        "stt": round(component_map["stt"], 2),
        "stamp_duty": round(component_map["stamp_duty"], 2),
        "exchange_txn": round(component_map["exchange_txn"], 2),
        "sebi": round(component_map["sebi"], 2),
        "gst": round(component_map["gst"], 2),
        "brokerage": round(component_map["brokerage"], 2),
        "total_inr": round(float(leg.total_rupees), 2),
        "schedule_date": sched_date.isoformat(),
        "fallback_reason": fallback_reason,
    }


def allocate_fresh_cash_inflow(
    tickers: Sequence[str],
    current_values: Sequence[float],
    target_weights: Sequence[float],
    prices: Sequence[Optional[float]],
    fresh_cash_inr: float,
    max_single_weight: float,
    *,
    euler_rc_pct: Optional[Sequence[Optional[float]]] = None,
    trade_date: Optional[date] = None,
    brokerage_pct: float = 0.0,
) -> Dict[str, Any]:
    """Inflow-only, tax-free fresh-cash deployment allocator.

    Allocates ``fresh_cash_inr`` proportionally to underweight deficits capped by
    ``max_single_weight`` (relaxed to ``1/N`` if infeasible). Uses ``math.floor``
    for integer shares so ``deployed_inr <= fresh_cash_inr`` and triggers ₹0
    capital gains tax.
    """
    t_date = trade_date or date.today()
    n = len(tickers)
    cash = float(fresh_cash_inr)
    if n == 0 or cash <= 0.0:
        return {
            "fresh_cash_inr": round(max(0.0, cash), 2),
            "deployed_inr": 0.0,
            "unallocated_residual_inr": round(max(0.0, cash), 2),
            "estimated_statutory_cost_inr": 0.0,
            "capital_gains_tax_inr": 0.0,
            "tax_avoided_note": (
                "Inflow-only deployment reduces concentration without triggering "
                "capital gains tax."
            ),
            "allocations": [],
        }

    v_curr = np.asarray(current_values, dtype=float)
    w_tgt = np.asarray(target_weights, dtype=float)
    v0 = float(np.sum(v_curr))
    v1 = v0 + cash
    u_eff = max(float(max_single_weight), 1.0 / n)

    priced_mask = np.array(
        [_finite_pos(p) is not None for p in prices], dtype=bool
    )
    desired_vals = w_tgt * v1
    deficits = np.maximum(0.0, desired_vals - v_curr)
    deficits = np.where(priced_mask, deficits, 0.0)

    # Max additional INR each holding can absorb without breaching u_eff
    max_add = np.maximum(0.0, u_eff * v1 - v_curr)
    max_add = np.where(priced_mask, max_add, 0.0)

    if float(np.sum(deficits)) > 1e-9:
        priority_weights = deficits.copy()
    else:
        # Fallback: allocate inversely to Euler risk contribution
        inv_rc = np.zeros(n, dtype=float)
        for i in range(n):
            if not priced_mask[i]:
                continue
            rc_val = (
                _finite_pos(euler_rc_pct[i])
                if euler_rc_pct is not None and i < len(euler_rc_pct)
                else None
            )
            inv_rc[i] = 1.0 / rc_val if rc_val is not None else 1.0
        priority_weights = inv_rc

    alloc = np.zeros(n, dtype=float)
    remaining_cash = cash
    active = (priority_weights > 1e-12) & (max_add > 1e-9)

    # Iterative water-filling under per-holding max_single_weight headroom
    for _ in range(n + 2):
        if remaining_cash <= 1e-6 or not np.any(active):
            break
        w_sum = float(np.sum(priority_weights[active]))
        if w_sum <= 1e-12:
            break
        proposed = remaining_cash * (priority_weights / w_sum)
        headroom = np.maximum(0.0, max_add - alloc)
        capped = active & (proposed >= headroom - 1e-9)
        if np.any(capped):
            alloc[capped] = max_add[capped]
            remaining_cash = max(0.0, cash - float(np.sum(alloc)))
            active = active & (~capped)
        else:
            alloc[active] += proposed[active]
            remaining_cash = max(0.0, cash - float(np.sum(alloc)))
            break

    allocations: List[Dict[str, Any]] = []
    deployed_total = 0.0
    total_stat_cost = 0.0

    for i in range(n):
        price = _finite_pos(prices[i])
        if price is None or alloc[i] <= 0.0:
            continue
        shares = int(math.floor(alloc[i] / price))
        if shares <= 0:
            continue
        actual_inr = round(shares * price, 2)
        if deployed_total + actual_inr > cash + 1e-6:
            # Strict guard: deployed_inr <= fresh_cash_inr
            affordable = int(math.floor(max(0.0, cash - deployed_total) / price))
            if affordable <= 0:
                continue
            shares = affordable
            actual_inr = round(shares * price, 2)

        cost_quote = quote_indian_leg_cost(
            is_buy=True,
            amount_inr=actual_inr,
            trade_date=t_date,
            brokerage_pct=brokerage_pct,
        )
        deployed_total += actual_inr
        total_stat_cost += cost_quote["total_inr"]

        curr_w_pct = round((v_curr[i] / v0) * 100.0, 2) if v0 > 0.0 else 0.0
        post_w_pct = round(((v_curr[i] + actual_inr) / v1) * 100.0, 2) if v1 > 0.0 else 0.0
        tgt_w_pct = round(w_tgt[i] * 100.0, 2)
        gap_pct = round(curr_w_pct - tgt_w_pct, 2)
        rc_val = (
            _finite(euler_rc_pct[i])
            if euler_rc_pct is not None and i < len(euler_rc_pct)
            else None
        )
        rc_clause = (
            f" with {rc_val:.1f}% Euler risk contribution"
            if rc_val is not None
            else ""
        )
        rationale = (
            f"Underweight by {abs(gap_pct):.1f}% vs target ({tgt_w_pct:.1f}%){rc_clause}; "
            f"adds {shares} shares tax-free."
            if gap_pct < 0
            else f"Balances portfolio exposure toward {tgt_w_pct:.1f}% target{rc_clause} tax-free."
        )

        allocations.append(
            {
                "ticker": tickers[i],
                "current_weight_pct": curr_w_pct,
                "post_inflow_weight_pct": post_w_pct,
                "target_weight_pct": tgt_w_pct,
                "allocation_inr": actual_inr,
                "recommended_shares": shares,
                "current_price_inr": round(price, 2),
                "statutory_cost_inr": cost_quote["total_inr"],
                "rationale": rationale,
            }
        )

    allocations.sort(key=lambda row: row["allocation_inr"], reverse=True)
    deployed_total = round(deployed_total, 2)
    residual = round(max(0.0, cash - deployed_total), 2)

    return {
        "fresh_cash_inr": round(cash, 2),
        "deployed_inr": deployed_total,
        "unallocated_residual_inr": residual,
        "estimated_statutory_cost_inr": round(total_stat_cost, 2),
        "capital_gains_tax_inr": 0.0,
        "tax_avoided_note": (
            "Inflow-only deployment reduces concentration without triggering "
            "capital gains tax."
        ),
        "allocations": allocations,
    }


def simulate_fifo_sell_lots(
    sell_qty: float,
    price_inr: float,
    open_lots: Sequence[Mapping[str, Any]],
    as_of_date: date,
    *,
    fallback_buy_price: Optional[float] = None,
    fallback_acquired_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Simulate FIFO lot consumption for a proposed SELL with exact Sec 2(42A) cliff detection."""
    remaining = max(0.0, float(sell_qty))
    stcg_gain = 0.0
    ltcg_gain = 0.0
    lots_consumed: List[Dict[str, Any]] = []
    cliff_lots: List[Dict[str, Any]] = []

    for lot in open_lots:
        if remaining <= _QTY_EPS:
            break
        lot_rem = float(lot.get("remaining_quantity") or 0.0)
        if lot_rem <= _QTY_EPS:
            continue
        taken = min(lot_rem, remaining)
        unit_cost = float(lot.get("unit_cost") or 0.0)
        acq_raw = lot.get("acquired_date")
        if isinstance(acq_raw, datetime):
            acq_d = acq_raw.date()
        elif isinstance(acq_raw, date):
            acq_d = acq_raw
        else:
            acq_d = as_of_date

        is_ltcg, days_to_ltcg = ltcg_eligibility_days(acq_d, as_of_date)
        term_class = "LTCG" if is_ltcg else "STCG"
        gain = (price_inr - unit_cost) * taken
        rate = _INDIAN_LTCG_TAX_RATE if is_ltcg else _INDIAN_STCG_TAX_RATE
        tax = max(0.0, gain * rate)

        if is_ltcg:
            ltcg_gain += gain
        else:
            stcg_gain += gain

        lots_consumed.append(
            {
                "lot_id": lot.get("id"),
                "acquired_date": acq_d.isoformat(),
                "quantity_disposed": round(taken, 4),
                "unit_cost_inr": round(unit_cost, 2),
                "term_class": term_class,
                "days_to_ltcg": days_to_ltcg,
                "estimated_gain_inr": round(gain, 2),
                "estimated_tax_inr": round(tax, 2),
            }
        )

        # Profitable STCG lot within 1–30 days of LTCG anniversary
        if not is_ltcg and 1 <= days_to_ltcg <= 30 and gain > 0.0:
            saved = gain * (_INDIAN_STCG_TAX_RATE - _INDIAN_LTCG_TAX_RATE)
            cliff_lots.append(
                {
                    "lot_id": lot.get("id"),
                    "acquired_date": acq_d.isoformat(),
                    "quantity": round(taken, 4),
                    "days_to_ltcg": days_to_ltcg,
                    "gain_inr": round(gain, 2),
                    "tax_saved_by_waiting_inr": round(saved, 2),
                }
            )

        remaining -= taken

    # Fallback to position average cost when ledger lots do not cover full quantity
    if remaining > _QTY_EPS and fallback_buy_price is not None and fallback_buy_price > 0.0:
        acq_d = fallback_acquired_date or as_of_date
        is_ltcg, days_to_ltcg = ltcg_eligibility_days(acq_d, as_of_date)
        term_class = "LTCG" if is_ltcg else "STCG"
        gain = (price_inr - fallback_buy_price) * remaining
        rate = _INDIAN_LTCG_TAX_RATE if is_ltcg else _INDIAN_STCG_TAX_RATE
        tax = max(0.0, gain * rate)
        if is_ltcg:
            ltcg_gain += gain
        else:
            stcg_gain += gain

        lots_consumed.append(
            {
                "lot_id": None,
                "acquired_date": acq_d.isoformat(),
                "quantity_disposed": round(remaining, 4),
                "unit_cost_inr": round(fallback_buy_price, 2),
                "term_class": term_class,
                "days_to_ltcg": days_to_ltcg,
                "estimated_gain_inr": round(gain, 2),
                "estimated_tax_inr": round(tax, 2),
            }
        )
        if not is_ltcg and 1 <= days_to_ltcg <= 30 and gain > 0.0:
            saved = gain * (_INDIAN_STCG_TAX_RATE - _INDIAN_LTCG_TAX_RATE)
            cliff_lots.append(
                {
                    "lot_id": None,
                    "acquired_date": acq_d.isoformat(),
                    "quantity": round(remaining, 4),
                    "days_to_ltcg": days_to_ltcg,
                    "gain_inr": round(gain, 2),
                    "tax_saved_by_waiting_inr": round(saved, 2),
                }
            )

    # Intra-order loss netting + IT Act Sec 70(2) STCL-vs-LTCG set-off
    stcl_offset = min(max(0.0, ltcg_gain), max(0.0, -stcg_gain))
    stcg_tax = max(0.0, stcg_gain) * _INDIAN_STCG_TAX_RATE
    ltcg_tax = max(0.0, ltcg_gain - stcl_offset) * _INDIAN_LTCG_TAX_RATE

    total_tax_saved_waiting = round(
        sum(c["tax_saved_by_waiting_inr"] for c in cliff_lots), 2
    )
    min_days_to_ltcg = (
        min(c["days_to_ltcg"] for c in cliff_lots) if cliff_lots else None
    )

    return {
        "stcg_gain_inr": round(stcg_gain, 2),
        "ltcg_gain_inr": round(ltcg_gain, 2),
        "estimated_stcg_tax_inr": round(stcg_tax, 2),
        "estimated_ltcg_tax_inr": round(ltcg_tax, 2),
        "total_estimated_tax_inr": round(stcg_tax + ltcg_tax, 2),
        "lots_consumed": lots_consumed,
        "cliff_lots": cliff_lots,
        "min_days_to_ltcg": min_days_to_ltcg,
        "tax_saved_by_waiting_inr": total_tax_saved_waiting,
    }


def build_timing_signal(
    *,
    action: str,
    delta_inr: float,
    adv_20d_inr: Optional[float],
    regime_state: str,
    include_technicals: bool,
    rsi_14: Optional[float],
    ltcg_cliff_days: Optional[int] = None,
    tax_saved_by_waiting_inr: Optional[float] = None,
) -> str:
    """Deterministic timing signal in strict priority order:
    LTCG Cliff > 10% ADV Liquidity Cap > Crisis Regime Staggering >
    RSI Technical Overextension > Execute now.
    """
    # 1. LTCG Cliff
    if ltcg_cliff_days is not None and ltcg_cliff_days > 0:
        saved = float(tax_saved_by_waiting_inr or 0.0)
        return (
            f"Wait {ltcg_cliff_days} day{'s' if ltcg_cliff_days != 1 else ''} "
            f"for LTCG tax cliff (saves {_format_inr(saved)})"
        )

    # 2. 10% ADV Liquidity Cap
    if adv_20d_inr is not None and adv_20d_inr > 0.0 and abs(delta_inr) > 0.10 * adv_20d_inr:
        days_needed = max(2, int(math.ceil(abs(delta_inr) / (0.10 * adv_20d_inr))))
        return f"Split across {days_needed} trading days (10% ADV liquidity cap)"

    # 3. Crisis Regime Staggering
    if regime_state == "crisis" and action in {"BUY", "ADD", "TRIM", "SELL"}:
        return "Stagger via 2–3 tranches over 10–15 sessions (Crisis Regime)"

    # 4. Technical Overextension
    if include_technicals and rsi_14 is not None and math.isfinite(rsi_14):
        if action in {"BUY", "ADD"} and rsi_14 > 70.0:
            return f"Stagger entry in 2 tranches (RSI {rsi_14:.1f} overbought)"
        if action in {"TRIM", "SELL"} and rsi_14 < 30.0:
            return f"Stage trim on bounces (RSI {rsi_14:.1f} oversold)"

    # 5. Default
    return "Execute now"


def classify_action_ticket(
    *,
    current_weight_pct: float,
    target_weight_pct: float,
    current_quantity: float,
    max_single_weight_pct: float,
    rebalance_band_pct: float,
    tax_aware: bool,
    has_ltcg_cliff: bool,
    tax_saved_by_waiting_inr: float,
    has_inflow_allocation: bool,
    is_top3_inflow: bool,
) -> Tuple[str, str]:
    """Deterministic ticket action & priority classification."""
    delta_w = target_weight_pct - current_weight_pct

    # Pure inflow-driven ADD/BUY when fresh cash is allocated to this holding
    if has_inflow_allocation and delta_w >= -rebalance_band_pct:
        action = "BUY" if current_quantity <= _QTY_EPS else "ADD"
        priority = "high" if is_top3_inflow else "medium"
        return action, priority

    # Full exit
    if target_weight_pct <= 1e-6 and current_weight_pct > 0.0:
        if tax_aware and has_ltcg_cliff and current_weight_pct <= 35.0:
            priority = "high" if tax_saved_by_waiting_inr >= 2500.0 else "medium"
            return "WAIT_FOR_LTCG", priority
        return "SELL", "high"

    # Trim / concentration breach
    if delta_w < -rebalance_band_pct or current_weight_pct > max_single_weight_pct + 1e-6:
        if tax_aware and has_ltcg_cliff and current_weight_pct <= 35.0:
            priority = "high" if tax_saved_by_waiting_inr >= 2500.0 else "medium"
            return "WAIT_FOR_LTCG", priority
        priority = (
            "high"
            if (current_weight_pct > 25.0 or abs(delta_w) >= 5.0)
            else "medium"
        )
        return "TRIM", priority

    # Underweight ADD / BUY
    if delta_w > rebalance_band_pct:
        action = "BUY" if current_quantity <= _QTY_EPS else "ADD"
        priority = "high" if abs(delta_w) >= 5.0 else "medium"
        return action, priority

    return "HOLD", "low"


def compute_four_cap_sizing(
    *,
    price_inr: float,
    portfolio_value_inr: float,
    current_ticker_weight: float,
    current_sector_weight: float,
    max_single_weight: float,
    max_sector_weight: float,
    effective_positions: float,
    portfolio_vol: Optional[float],
    asset_vol: Optional[float],
    asset_mu: Optional[float],
    obs_count: int,
    adv_20d_inr: Optional[float],
    risk_budget_pct: Optional[float] = None,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> Dict[str, Any]:
    """4-Cap Optimal Position Sizing Engine for BUY evaluations.

    Caps:
      1. Inverse-Vol / Risk-Parity Cap
      2. Half-Kelly Cap (only if obs >= 60 and mu > rf)
      3. Concentration & Sector Cap
      4. 10% ADV Liquidity Cap
    """
    basis_value = portfolio_value_inr if portfolio_value_inr > 0.0 else 0.0
    caps: Dict[str, Dict[str, Any]] = {}
    active_caps: List[Tuple[str, float]] = []

    # 1. Inverse-Vol / Risk-Parity Cap
    target_vol = (
        (risk_budget_pct / 100.0)
        if risk_budget_pct is not None and risk_budget_pct > 0.0
        else portfolio_vol
    )
    if (
        basis_value > 0.0
        and asset_vol is not None
        and asset_vol > 1e-6
        and target_vol is not None
        and target_vol > 1e-6
    ):
        denom = asset_vol * max(float(effective_positions or 1.0), 5.0)
        w_vol = min(max_single_weight, target_vol / denom)
        amt_vol = round(max(0.0, w_vol * basis_value), 2)
        caps["inverse_vol_cap"] = {
            "weight_pct": round(w_vol * 100.0, 2),
            "amount_inr": amt_vol,
            "formula": "min(w_max, sigma_book / (sigma_i * max(N_eff, 5)))",
            "unavailable_reason": None,
        }
        active_caps.append(("inverse_vol_cap", amt_vol))
    else:
        caps["inverse_vol_cap"] = {
            "weight_pct": None,
            "amount_inr": None,
            "formula": "min(w_max, sigma_book / (sigma_i * max(N_eff, 5)))",
            "unavailable_reason": (
                "Insufficient portfolio/asset volatility history or empty portfolio"
            ),
        }

    # 2. Half-Kelly Cap (strictly gated on obs >= 60 and mu > rf)
    if (
        basis_value > 0.0
        and obs_count >= 60
        and asset_mu is not None
        and asset_vol is not None
        and asset_vol > 1e-6
        and asset_mu > risk_free_rate
    ):
        raw_kelly = 0.5 * (asset_mu - risk_free_rate) / (asset_vol ** 2)
        w_kelly = float(np.clip(raw_kelly, 0.0, max_single_weight))
        amt_kelly = round(w_kelly * basis_value, 2)
        caps["half_kelly_cap"] = {
            "weight_pct": round(w_kelly * 100.0, 2),
            "amount_inr": amt_kelly,
            "formula": "clip(0.5 * (mu_i - r_f) / sigma_i^2, 0, w_max)",
            "unavailable_reason": None,
        }
        active_caps.append(("half_kelly_cap", amt_kelly))
    else:
        caps["half_kelly_cap"] = {
            "weight_pct": None,
            "amount_inr": None,
            "formula": "clip(0.5 * (mu_i - r_f) / sigma_i^2, 0, w_max)",
            "unavailable_reason": "excess return <= 0 or <60 observations",
        }

    # 3. Concentration & Sector Cap
    if basis_value > 0.0:
        w_conc = max(
            0.0,
            min(
                max_single_weight - current_ticker_weight,
                max_sector_weight - current_sector_weight,
            ),
        )
        amt_conc = round(w_conc * basis_value, 2)
        caps["concentration_sector_cap"] = {
            "weight_pct": round(w_conc * 100.0, 2),
            "amount_inr": amt_conc,
            "formula": "max(0, min(w_max - w_i, w_sector_max - w_sector))",
            "unavailable_reason": None,
        }
        active_caps.append(("concentration_sector_cap", amt_conc))
    else:
        caps["concentration_sector_cap"] = {
            "weight_pct": None,
            "amount_inr": None,
            "formula": "max(0, min(w_max - w_i, w_sector_max - w_sector))",
            "unavailable_reason": "Empty portfolio — concentration headroom requires existing capital base",
        }

    # 4. 10% ADV Liquidity Cap
    if adv_20d_inr is not None and adv_20d_inr > 0.0:
        amt_adv = round(0.10 * adv_20d_inr, 2)
        caps["adv_liquidity_cap"] = {
            "weight_pct": (
                round((amt_adv / basis_value) * 100.0, 2)
                if basis_value > 0.0
                else None
            ),
            "amount_inr": amt_adv,
            "formula": "0.10 * ADV_20d_INR",
            "unavailable_reason": None,
        }
        if basis_value > 0.0:
            active_caps.append(("adv_liquidity_cap", amt_adv))
    else:
        caps["adv_liquidity_cap"] = {
            "weight_pct": None,
            "amount_inr": None,
            "formula": "0.10 * ADV_20d_INR",
            "unavailable_reason": "20-day average daily volume unavailable",
        }

    if basis_value <= 0.0:
        binding_name = "empty_portfolio"
        optimal_amt = None
        optimal_shares = None
    elif active_caps:
        binding_name, optimal_amt = min(active_caps, key=lambda pair: pair[1])
        optimal_shares = (
            int(math.floor(optimal_amt / price_inr))
            if price_inr > 0.0
            else None
        )
    else:
        binding_name = "none_available"
        optimal_amt = None
        optimal_shares = None

    return {
        "caps": caps,
        "binding_constraint": binding_name,
        "optimal_amount_inr": optimal_amt,
        "optimal_shares": optimal_shares,
    }


def compute_portfolio_fit_score(
    *,
    side: str,
    avg_correlation: Optional[float],
    post_trade_weight_pct: float,
    max_single_weight_pct: float,
    post_trade_sector_weight_pct: Optional[float],
    max_sector_weight_pct: float,
    marginal_vol_delta_pct: Optional[float],
    marginal_sharpe_delta: Optional[float],
    trade_amount_inr: float,
    adv_20d_inr: Optional[float],
    has_ltcg_cliff_violation: bool,
    rsi_14: Optional[float],
    regime_state: str,
    oversell_warning: bool = False,
) -> Dict[str, Any]:
    """Deterministic Portfolio Fit Score (0–100) across 4 equal 25-pt sub-scores.

    Renormalizes cleanly when a quantitative leg (e.g., correlation or risk delta)
    is unmeasurable due to short history, never fabricating a substitute metric.
    """
    # 1. Diversification Fit (0–25)
    div_score: Optional[float] = None
    if avg_correlation is not None and math.isfinite(avg_correlation):
        div_score = round(25.0 * float(np.clip(1.0 - max(0.0, avg_correlation), 0.0, 1.0)), 2)

    # 2. Concentration Fit (0–25)
    single_breach = max(0.0, post_trade_weight_pct - max_single_weight_pct)
    sector_breach = (
        max(0.0, post_trade_sector_weight_pct - max_sector_weight_pct)
        if post_trade_sector_weight_pct is not None
        else 0.0
    )
    conc_score = round(
        float(np.clip(25.0 - 2.5 * single_breach - 1.5 * sector_breach, 0.0, 25.0)),
        2,
    )

    # 3. Risk / Vol Fit (0–25)
    risk_score: Optional[float] = None
    if marginal_vol_delta_pct is not None and math.isfinite(marginal_vol_delta_pct):
        sharpe_bonus = (
            15.0 * float(marginal_sharpe_delta)
            if marginal_sharpe_delta is not None and math.isfinite(marginal_sharpe_delta)
            else 0.0
        )
        raw_risk = 18.0 - 3.0 * float(marginal_vol_delta_pct) + sharpe_bonus
        risk_score = round(float(np.clip(raw_risk, 0.0, 25.0)), 2)

    # 4. Liquidity & Timing Fit (0–25)
    liq_score = 25.0
    if adv_20d_inr is not None and adv_20d_inr > 0.0 and trade_amount_inr > 0.10 * adv_20d_inr:
        liq_score -= 10.0
    if side == "SELL" and has_ltcg_cliff_violation:
        liq_score -= 12.0
    if rsi_14 is not None and math.isfinite(rsi_14):
        if side == "BUY" and rsi_14 > 70.0:
            liq_score -= 5.0
        elif side == "SELL" and rsi_14 < 30.0:
            liq_score -= 5.0
    if side == "BUY" and regime_state == "crisis":
        liq_score -= 5.0
    if oversell_warning:
        liq_score -= 25.0
    liq_score = round(float(np.clip(liq_score, 0.0, 25.0)), 2)

    available_scores = [
        s for s in (div_score, conc_score, risk_score, liq_score) if s is not None
    ]
    if available_scores:
        max_possible = 25.0 * len(available_scores)
        total_score = round((sum(available_scores) / max_possible) * 100.0, 1)
    else:
        total_score = 50.0

    if oversell_warning:
        total_score = min(total_score, 35.0)

    if total_score >= 75.0:
        verdict = "Strong Fit"
    elif total_score >= 50.0:
        verdict = "Moderate Fit (Watch Constraints)"
    else:
        verdict = "Poor Fit / High Risk"

    return {
        "score": total_score,
        "verdict": verdict,
        "sub_scores": {
            "diversification_fit": div_score,
            "concentration_fit": conc_score,
            "risk_vol_fit": risk_score,
            "liquidity_timing_fit": liq_score,
        },
        "measured_legs": len(available_scores),
        "total_legs": 4,
    }


# ---------------------------------------------------------------------------
# Internal Data & Metrics Helpers
# ---------------------------------------------------------------------------


def _extract_close_and_volume(df: Optional[pd.DataFrame]) -> Tuple[Optional[pd.Series], Optional[pd.Series]]:
    """Extract lowercase/uppercase close and volume series from a DataService OHLCV frame."""
    if df is None or df.empty:
        return None, None
    cols_lower = {str(c).lower(): c for c in df.columns}
    close_col = cols_lower.get("close") or cols_lower.get("adj close") or cols_lower.get("adj_close")
    vol_col = cols_lower.get("volume")
    close_s = pd.to_numeric(df[close_col], errors="coerce").dropna() if close_col is not None else None
    vol_s = pd.to_numeric(df[vol_col], errors="coerce").dropna() if vol_col is not None else None
    return close_s, vol_s


def _compute_adv_20d_inr(df: Optional[pd.DataFrame]) -> Optional[float]:
    """Compute 20-session average daily traded value in INR from OHLCV frame."""
    close_s, vol_s = _extract_close_and_volume(df)
    if close_s is None or vol_s is None or close_s.empty or vol_s.empty:
        return None
    aligned = pd.concat([close_s.rename("c"), vol_s.rename("v")], axis=1).dropna()
    if len(aligned) < 5:
        return None
    tail = aligned.tail(20)
    dv = (tail["c"] * tail["v"]).replace([np.inf, -np.inf], np.nan).dropna()
    if dv.empty:
        return None
    val = float(dv.mean())
    return round(val, 2) if math.isfinite(val) and val > 0.0 else None


def _compute_technicals_from_df(df: Optional[pd.DataFrame]) -> Dict[str, Any]:
    """Deterministic fallback technicals (RSI-14, 50/200 SMA, ATR-14%) from OHLCV frame."""
    close_s, _ = _extract_close_and_volume(df)
    if close_s is None or len(close_s) < 15:
        return {
            "rsi_14": None,
            "trend_vs_200sma": None,
            "close_vs_50sma_pct": None,
            "close_vs_200sma_pct": None,
            "atr_14_pct": None,
        }

    # Wilder-style RSI-14
    delta = close_s.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    last_gain = _finite(avg_gain.iloc[-1])
    last_loss = _finite(avg_loss.iloc[-1])
    rsi_14: Optional[float] = None
    if last_gain is not None and last_loss is not None:
        if last_loss <= 1e-12:
            rsi_14 = 100.0 if last_gain > 0.0 else 50.0
        else:
            rs = last_gain / last_loss
            rsi_14 = round(100.0 - (100.0 / (1.0 + rs)), 2)

    last_close = _finite_pos(close_s.iloc[-1])
    close_vs_50: Optional[float] = None
    close_vs_200: Optional[float] = None
    trend_200: Optional[str] = None
    if last_close is not None:
        if len(close_s) >= 50:
            sma50 = _finite_pos(close_s.tail(50).mean())
            if sma50 is not None:
                close_vs_50 = round(((last_close - sma50) / sma50) * 100.0, 2)
        if len(close_s) >= 200:
            sma200 = _finite_pos(close_s.tail(200).mean())
            if sma200 is not None:
                close_vs_200 = round(((last_close - sma200) / sma200) * 100.0, 2)
                trend_200 = "above" if last_close >= sma200 else "below"

    # ATR-14 % if high/low exist
    atr_14_pct: Optional[float] = None
    if df is not None and last_close is not None:
        cols_lower = {str(c).lower(): c for c in df.columns}
        h_col = cols_lower.get("high")
        l_col = cols_lower.get("low")
        if h_col is not None and l_col is not None and len(df) >= 15:
            h = pd.to_numeric(df[h_col], errors="coerce")
            l = pd.to_numeric(df[l_col], errors="coerce")
            c_prev = close_s.shift(1)
            tr = pd.concat(
                [(h - l).abs(), (h - c_prev).abs(), (l - c_prev).abs()], axis=1
            ).max(axis=1).dropna()
            if len(tr) >= 14:
                atr_val = _finite_pos(tr.tail(14).mean())
                if atr_val is not None:
                    atr_14_pct = round((atr_val / last_close) * 100.0, 2)

    return {
        "rsi_14": rsi_14,
        "trend_vs_200sma": trend_200,
        "close_vs_50sma_pct": close_vs_50,
        "close_vs_200sma_pct": close_vs_200,
        "atr_14_pct": atr_14_pct,
    }


async def _fetch_technicals_for_ticker(
    db: AsyncSession,
    ticker: str,
    ohlcv_df: Optional[pd.DataFrame],
) -> Dict[str, Any]:
    """Prefer IndicatorsService.verified_snapshot; gracefully fall back to OHLCV computation."""
    try:
        ind_svc = IndicatorsService(db)
        snap = await ind_svc.verified_snapshot(ticker)
        row = snap.get("latest_row") or {}
        close_val = _finite_pos(row.get("close"))
        rsi_val = _finite(row.get("rsi"))
        sma50 = _finite_pos(row.get("close_50_sma"))
        sma200 = _finite_pos(row.get("close_200_sma"))
        atr_val = _finite_pos(row.get("atr"))

        close_vs_50 = (
            round(((close_val - sma50) / sma50) * 100.0, 2)
            if close_val is not None and sma50 is not None
            else None
        )
        close_vs_200 = (
            round(((close_val - sma200) / sma200) * 100.0, 2)
            if close_val is not None and sma200 is not None
            else None
        )
        trend_200 = (
            ("above" if close_val >= sma200 else "below")
            if close_val is not None and sma200 is not None
            else None
        )
        atr_pct = (
            round((atr_val / close_val) * 100.0, 2)
            if close_val is not None and atr_val is not None
            else None
        )
        return {
            "rsi_14": round(rsi_val, 2) if rsi_val is not None else None,
            "trend_vs_200sma": trend_200,
            "close_vs_50sma_pct": close_vs_50,
            "close_vs_200sma_pct": close_vs_200,
            "atr_14_pct": atr_pct,
        }
    except Exception:  # noqa: BLE001
        return _compute_technicals_from_df(ohlcv_df)


async def _load_positions(
    db: AsyncSession,
    portfolio_id: Optional[int],
) -> List[Dict[str, Any]]:
    """Load positions from PortfolioPosition (default) or FamilyPosition (when portfolio_id set)."""
    if portfolio_id is None:
        res = await db.execute(select(PortfolioPosition))
        rows = list(res.scalars().all())
    else:
        res = await db.execute(
            select(FamilyPosition).where(FamilyPosition.portfolio_id == portfolio_id)
        )
        rows = list(res.scalars().all())

    normalized: List[Dict[str, Any]] = []
    for pos in rows:
        tk = canonical_ticker(pos.ticker)
        qty = float(pos.quantity or 0.0)
        last_price = _finite_pos(pos.last_price)
        buy_price = _finite_pos(pos.buy_price)
        value_inr = _position_value_inr(pos)
        unpriced = _is_unpriced(pos)
        sector = (getattr(pos, "sector", None) or "Unknown").strip() or "Unknown"
        added_on = getattr(pos, "added_on", None) or getattr(pos, "created_at", None)
        normalized.append(
            {
                "ticker": tk,
                "raw_ticker": pos.ticker,
                "quantity": qty,
                "last_price": last_price,
                "buy_price": buy_price,
                "value_inr": value_inr,
                "unpriced": unpriced,
                "sector": sector,
                "added_on": added_on,
                "weight_hint": _finite_pos(getattr(pos, "weight", None)),
            }
        )
    return normalized


async def _load_open_tax_lots(
    db: AsyncSession,
    ticker: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch open FIFO TaxLots grouped by canonical ticker."""
    stmt = (
        select(TaxLot)
        .where(TaxLot.remaining_quantity > _QTY_EPS, TaxLot.status != "CLOSED")
        .order_by(TaxLot.acquired_date.asc(), TaxLot.id.asc())
    )
    res = await db.execute(stmt)
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    target_tk = canonical_ticker(ticker) if ticker is not None else None
    for lot in res.scalars().all():
        tk = canonical_ticker(lot.ticker)
        if target_tk is not None and tk != target_tk:
            continue
        grouped[tk].append(
            {
                "id": lot.id,
                "ticker": tk,
                "acquired_date": lot.acquired_date,
                "remaining_quantity": float(lot.remaining_quantity or 0.0),
                "unit_cost": float(lot.unit_cost or 0.0),
                "currency": str(lot.currency or "INR").upper(),
            }
        )
    return grouped


async def _fetch_ohlcv_map(
    data_service: DataService,
    tickers: Sequence[str],
    start: str,
    end: str,
) -> Dict[str, Optional[pd.DataFrame]]:
    """Fetch historical OHLCV frames sequentially via DataService to keep AsyncSession safe."""
    unique = list(dict.fromkeys(tickers))
    if not unique:
        return {}

    result: Dict[str, Optional[pd.DataFrame]] = {}
    for tk in unique:
        try:
            result[tk] = await data_service.fetch_historical_data(tk, start, end)
        except Exception:  # noqa: BLE001
            result[tk] = None
    return result


def _build_returns_frame(
    tickers: Sequence[str],
    ohlcv_map: Mapping[str, Optional[pd.DataFrame]],
) -> pd.DataFrame:
    """Build wide daily simple-returns DataFrame aligned on DatetimeIndex."""
    series_dict: Dict[str, pd.Series] = {}
    for tk in tickers:
        close_s, _ = _extract_close_and_volume(ohlcv_map.get(tk))
        if close_s is None or len(close_s) < 2:
            continue
        ret = close_s.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
        if not ret.empty:
            idx = pd.to_datetime(ret.index)
            if idx.tz is not None:
                idx = idx.tz_localize(None)
            ret.index = idx.normalize()
            ret = ret[~ret.index.duplicated(keep="last")]
            series_dict[tk] = ret
    if not series_dict:
        return pd.DataFrame()
    return pd.DataFrame(series_dict).sort_index()


async def _estimate_portfolio_stats(
    weights_map: Mapping[str, float],
    sectors_map: Mapping[str, str],
    mu: Optional[np.ndarray],
    cov: Optional[np.ndarray],
    assets: Sequence[str],
    analytics_engine: AnalyticsEngine,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> Dict[str, Any]:
    """Compute concentration + risk moments on a single aligned sample (PA-2)."""
    positive_w = {k: float(v) for k, v in weights_map.items() if v > 1e-12}
    conc = await analytics_engine.concentration_analysis(positive_w) if positive_w else {}
    hhi = _finite(conc.get("herfindahl_index"))
    eff_n = _finite(conc.get("effective_positions"))
    max_w_pct = round(max(positive_w.values()) * 100.0, 2) if positive_w else 0.0

    sector_totals: Dict[str, float] = defaultdict(float)
    for tk, w in positive_w.items():
        sector_totals[sectors_map.get(tk, "Unknown")] += w
    top_sector_pct = round(max(sector_totals.values()) * 100.0, 2) if sector_totals else 0.0

    ann_vol_pct: Optional[float] = None
    exp_sharpe: Optional[float] = None
    max_rc_pct: Optional[float] = None

    if mu is not None and cov is not None and len(assets) > 0:
        w_vec = np.array([float(weights_map.get(tk, 0.0)) for tk in assets], dtype=float)
        covered_weight = float(np.sum(w_vec))
        if covered_weight > 1e-9:
            moments = _moments(mu, cov, w_vec, risk_free_rate)
            ret = _finite(moments.get("expected_annual_return"))
            vol = _finite(moments.get("expected_annual_volatility"))
            sharpe = _finite(moments.get("expected_sharpe"))
            # Use covariance-covered weight so uncovered holdings (missing history)
            # do not distort expected_sharpe by subtracting full rf against partial mu.
            unallocated_weight = max(0.0, 1.0 - covered_weight)
            if unallocated_weight > 1e-9 and ret is not None and vol is not None and vol > 0.0:
                sharpe = (ret + unallocated_weight * risk_free_rate - risk_free_rate) / vol
            if vol is not None:
                ann_vol_pct = round(vol * 100.0, 2)
            if sharpe is not None:
                exp_sharpe = round(sharpe, 2)
            _, rc_pct = compute_euler_vol_contributions(cov, w_vec)
            finite_rc = rc_pct[np.isfinite(rc_pct)]
            if finite_rc.size > 0:
                max_rc_pct = round(float(np.max(finite_rc)), 2)

    return {
        "herfindahl_index": round(hhi, 4) if hhi is not None else None,
        "effective_positions": round(eff_n, 2) if eff_n is not None else None,
        "max_single_weight_pct": max_w_pct,
        "top_sector_weight_pct": top_sector_pct,
        "annualized_volatility_pct": ann_vol_pct,
        "expected_sharpe": exp_sharpe,
        "max_risk_contribution_pct": max_rc_pct,
    }


async def _safe_detect_regime(db: AsyncSession) -> Dict[str, Any]:
    """Call detect_regime with graceful degradation when benchmark data is absent."""
    try:
        res = await detect_regime(db)
        return {
            "current_regime": str(res.get("current_regime") or "unknown").lower(),
            "stability_pct": _finite(res.get("stability_pct")),
            "crash_veto_applied": bool(res.get("crash_veto_applied", False)),
            "unavailable_reason": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "current_regime": "unknown",
            "stability_pct": None,
            "crash_veto_applied": False,
            "unavailable_reason": f"Regime detection unavailable: {exc}",
        }


# ---------------------------------------------------------------------------
# Endpoint 1 Service: POST /api/v1/decisions/action-plan
# ---------------------------------------------------------------------------


async def build_action_plan(
    db: AsyncSession,
    req: ActionPlanRequest,
    *,
    data_service: Optional[DataService] = None,
    as_of_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Generate a prioritized, tax-aware Portfolio Action Plan."""
    now_utc = datetime.now(timezone.utc)
    as_of_iso = now_utc.isoformat().replace("+00:00", "Z")
    today = as_of_date or now_utc.date()
    data_svc = data_service if data_service is not None else DataService(db)
    analytics_engine = AnalyticsEngine()

    positions = await _load_positions(db, req.portfolio_id)
    if not positions:
        return {
            "status": "empty_portfolio",
            "as_of": as_of_iso,
            "portfolio_id": req.portfolio_id,
            "portfolio_value_inr": 0.0,
            "fresh_cash_inr": round(req.fresh_cash_inr, 2),
            "target_method": req.target_method,
            "cov_estimator": None,
            "fallback_reason": None,
            "regime_context": {
                "current_regime": "unknown",
                "stability_pct": None,
                "crash_veto_applied": False,
                "unavailable_reason": "Portfolio is empty",
            },
            "onboarding_note": (
                "Your portfolio currently has no holdings. Add positions or import a "
                "broker tradebook to generate a prioritized action plan."
            ),
            "summary": {
                "actionable_count": 0,
                "wait_for_ltcg_count": 0,
                "harvest_count": 0,
                "total_buy_inr": 0.0,
                "total_sell_inr": 0.0,
                "estimated_tax_inr": 0.0,
                "estimated_statutory_cost_inr": 0.0,
                "potential_tax_saved_inr": 0.0,
                "recommended_cash_reserve_pct": 0.0,
            },
            "tickets": [],
            "fresh_cash_plan": None,
            "before_after_projection": None,
            "data_quality_warnings": [],
            "model_disclosure": MODEL_DISCLOSURE,
        }

    data_quality_warnings: List[str] = []
    tickers = [p["ticker"] for p in positions]
    pos_by_ticker = {p["ticker"]: p for p in positions}
    sectors_map = {p["ticker"]: p["sector"] for p in positions}

    values = [p["value_inr"] for p in positions]
    portfolio_value_inr = round(sum(values), 2)
    n_pos = len(positions)

    for p in positions:
        if p["unpriced"]:
            data_quality_warnings.append(
                f"{p['ticker']} has no positive last_price; recommended_shares set to null."
            )

    if portfolio_value_inr > 0.0:
        current_weights = {p["ticker"]: p["value_inr"] / portfolio_value_inr for p in positions}
    else:
        hints = [p["weight_hint"] or 0.0 for p in positions]
        h_sum = sum(hints)
        if h_sum > 0.0:
            current_weights = {p["ticker"]: h / h_sum for p, h in zip(positions, hints)}
        else:
            current_weights = {p["ticker"]: 1.0 / n_pos for p in positions}

    # Fetch 365-day OHLCV + Regime + Tax context
    end_str = today.isoformat()
    start_str = (today - timedelta(days=365)).isoformat()
    ohlcv_map = await _fetch_ohlcv_map(data_svc, tickers, start_str, end_str)
    regime_ctx = await _safe_detect_regime(db)
    open_lots_by_ticker = await _load_open_tax_lots(db)

    returns_df = _build_returns_frame(tickers, ohlcv_map)
    aligned_cols = [tk for tk in tickers if tk in returns_df.columns]
    clean_returns = (
        returns_df[aligned_cols].replace([np.inf, -np.inf], np.nan).dropna(how="any")
        if aligned_cols
        else pd.DataFrame()
    )

    cov_estimator_used: Optional[str] = "ledoit_wolf"
    fallback_reason: Optional[str] = None
    mu_vec: Optional[np.ndarray] = None
    cov_mat: Optional[np.ndarray] = None
    cov_assets: List[str] = []

    if len(aligned_cols) >= 2 and len(clean_returns) >= _MIN_COV_SESSIONS:
        cov_assets = list(aligned_cols)
        mu_vec = clean_returns.mean().to_numpy(dtype=float) * TRADING_DAYS
        try:
            cov_mat, _ = _estimate_covariance(clean_returns, cov_estimator="ledoit_wolf")
            cov_estimator_used = "ledoit_wolf"
        except Exception:  # noqa: BLE001
            cov_mat, _ = _estimate_covariance(clean_returns, cov_estimator="sample")
            cov_estimator_used = "sample"
            fallback_reason = "Ledoit-Wolf covariance unavailable; fell back to sample covariance."
    elif len(aligned_cols) >= 2 and len(clean_returns) >= 2:
        cov_assets = list(aligned_cols)
        mu_vec = clean_returns.mean().to_numpy(dtype=float) * TRADING_DAYS
        cov_mat, _ = _estimate_covariance(clean_returns, cov_estimator="sample")
        cov_estimator_used = "sample"
        fallback_reason = (
            f"Only {len(clean_returns)} shared return sessions (<{_MIN_COV_SESSIONS}); "
            "using equal_weight targets with sample covariance diagnostics."
        )
    else:
        cov_estimator_used = None
        fallback_reason = (
            f"Fewer than {_MIN_COV_SESSIONS} aligned return sessions across holdings; "
            "falling back to equal_weight target allocation."
        )

    # Target weights computation (exclude unpriced holdings from equal_weight & simplex projection)
    priced_tickers = [tk for tk in tickers if not pos_by_ticker[tk]["unpriced"]]
    n_priced = len(priced_tickers)

    def _equal_weight_map() -> Dict[str, float]:
        if n_priced > 0:
            return {
                tk: (1.0 / n_priced if not pos_by_ticker[tk]["unpriced"] else 0.0)
                for tk in tickers
            }
        return {tk: 0.0 for tk in tickers}

    raw_target_map: Dict[str, float] = {}
    effective_method = req.target_method
    if len(clean_returns) < _MIN_COV_SESSIONS or cov_mat is None or len(cov_assets) < 2:
        effective_method = "equal_weight"
        raw_target_map = _equal_weight_map()
    elif req.target_method == "equal_weight":
        raw_target_map = _equal_weight_map()
    elif req.target_method == "risk_parity":
        rp_w = compute_risk_parity_weights(cov_mat)
        for tk, w_val in zip(cov_assets, rp_w):
            raw_target_map[tk] = float(w_val) if not pos_by_ticker[tk]["unpriced"] else 0.0
        # Missing-history or unpriced holdings get 0 raw weight before projection
        for tk in tickers:
            raw_target_map.setdefault(tk, 0.0)
    else:
        try:
            opt_res = await asyncio.to_thread(
                optimize_portfolio,
                clean_returns,
                req.target_method,
                DEFAULT_RISK_FREE_RATE,
                include_uncertainty=False,
                cov_estimator=cov_estimator_used or "sample",
            )
            opt_weights = opt_res.get("weights") or {}
            for tk in tickers:
                raw_target_map[tk] = (
                    float(opt_weights.get(tk, 0.0)) if not pos_by_ticker[tk]["unpriced"] else 0.0
                )
        except Exception as exc:  # noqa: BLE001
            fallback_reason = (
                f"{req.target_method} optimization failed ({exc}); fell back to equal_weight."
            )
            effective_method = "equal_weight"
            raw_target_map = _equal_weight_map()

    if priced_tickers:
        raw_priced_vec = np.array([raw_target_map.get(tk, 0.0) for tk in priced_tickers], dtype=float)
        proj_priced_vec, u_eff, cap_warning = project_box_simplex(raw_priced_vec, req.max_single_weight)
        if cap_warning:
            data_quality_warnings.append(cap_warning)
        proj_by_ticker = {tk: float(w) for tk, w in zip(priced_tickers, proj_priced_vec)}
        proj_vec = np.array([proj_by_ticker.get(tk, 0.0) for tk in tickers], dtype=float)
    else:
        u_eff = float(req.max_single_weight)
        proj_vec = np.zeros(n_pos, dtype=float)

    # Optional risk budget scaling on covariance-aligned assets
    recommended_cash_reserve_pct = 0.0
    if req.risk_budget_pct is not None:
        cov_asset_set = set(cov_assets)
        positive_target_tickers = [
            tk for tk, w_val in zip(tickers, proj_vec) if float(w_val) > 1e-12
        ]
        missing_cov_targets = [
            tk for tk in positive_target_tickers if tk not in cov_asset_set
        ]
        if cov_mat is None or len(cov_assets) == 0:
            data_quality_warnings.append(
                f"Risk-budget scaling ({req.risk_budget_pct:.1f}%) skipped: "
                "insufficient covariance history across holdings."
            )
        elif missing_cov_targets:
            data_quality_warnings.append(
                f"Risk-budget scaling ({req.risk_budget_pct:.1f}%) skipped: "
                f"target holdings missing covariance history ({', '.join(missing_cov_targets)})."
            )
        elif positive_target_tickers:
            asset_idx = [tickers.index(tk) for tk in cov_assets]
            aligned_proj = proj_vec[asset_idx]
            scaled_aligned, recommended_cash_reserve_pct = apply_risk_budget_scaling(
                aligned_proj, cov_mat, req.risk_budget_pct
            )
            for pos_i, val in zip(asset_idx, scaled_aligned):
                proj_vec[pos_i] = val

    target_weights = {tk: float(w) for tk, w in zip(tickers, proj_vec)}

    # Euler risk contributions for CURRENT portfolio
    euler_rc_by_ticker: Dict[str, Optional[float]] = {tk: None for tk in tickers}
    if cov_mat is not None and len(cov_assets) > 0:
        curr_cov_w = np.array([current_weights.get(tk, 0.0) for tk in cov_assets], dtype=float)
        _, rc_pct_arr = compute_euler_vol_contributions(cov_mat, curr_cov_w)
        for tk, rc_val in zip(cov_assets, rc_pct_arr):
            euler_rc_by_ticker[tk] = round(float(rc_val), 2) if math.isfinite(rc_val) else None

    # ADV and Technicals per ticker
    adv_by_ticker: Dict[str, Optional[float]] = {
        tk: _compute_adv_20d_inr(ohlcv_map.get(tk)) for tk in tickers
    }
    tech_by_ticker: Dict[str, Dict[str, Any]] = {}
    if req.include_technicals:
        for tk in tickers:
            tech_by_ticker[tk] = await _fetch_technicals_for_ticker(db, tk, ohlcv_map.get(tk))
    else:
        tech_by_ticker = {
            tk: {
                "rsi_14": None,
                "trend_vs_200sma": None,
                "close_vs_50sma_pct": None,
                "close_vs_200sma_pct": None,
                "atr_14_pct": None,
            }
            for tk in tickers
        }

    # Fresh Cash Inflow-Only Tax-Free Plan
    fresh_cash_plan: Optional[Dict[str, Any]] = None
    inflow_by_ticker: Dict[str, Dict[str, Any]] = {}
    top3_inflow_tickers: set[str] = set()
    if req.fresh_cash_inr > 0.0:
        fresh_cash_plan = allocate_fresh_cash_inflow(
            tickers=tickers,
            current_values=[pos_by_ticker[tk]["value_inr"] for tk in tickers],
            target_weights=[target_weights[tk] for tk in tickers],
            prices=[pos_by_ticker[tk]["last_price"] for tk in tickers],
            fresh_cash_inr=req.fresh_cash_inr,
            max_single_weight=req.max_single_weight,
            euler_rc_pct=[euler_rc_by_ticker[tk] for tk in tickers],
            trade_date=today,
            brokerage_pct=req.brokerage_pct,
        )
        for idx_a, row in enumerate(fresh_cash_plan["allocations"]):
            inflow_by_ticker[row["ticker"]] = row
            if idx_a < 3:
                top3_inflow_tickers.add(row["ticker"])

    # Tax & Harvest Overlay (when tax_aware=True)
    harvest_data: Optional[Dict[str, Any]] = None
    if req.tax_aware:
        try:
            current_fy = _indian_fy_for_date(today)
            realized = await get_realized_gains(db, fy=current_fy)
            r_sum = realized.get("summary") or {}
            fy_ltcg = float(r_sum.get("ltcg_net") or 0.0)
            fy_stcg = float(r_sum.get("stcg_net") or 0.0)
            harvest_data = await analyze_tax_harvest(
                db,
                portfolio_id=req.portfolio_id or 0,
                as_of_date=today,
                fy_realized_ltcg_inr=fy_ltcg,
                fy_realized_stcg_inr=fy_stcg,
                brokerage_pct=req.brokerage_pct,
            )
        except Exception as exc:  # noqa: BLE001
            data_quality_warnings.append(f"Tax harvest overlay unavailable: {exc}")

    # Build deterministic action tickets
    tickets: List[Dict[str, Any]] = []
    regime_state = regime_ctx["current_regime"]
    is_final_fy_quarter = today.month in {1, 2, 3}

    total_buy_inr = 0.0
    total_sell_inr = 0.0
    total_est_tax_inr = 0.0
    total_est_stat_cost_inr = 0.0
    total_potential_tax_saved_inr = 0.0

    # Track post-action INR values for Before vs After projection (excluding WAIT_FOR_LTCG)
    after_values: Dict[str, float] = {tk: pos_by_ticker[tk]["value_inr"] for tk in tickers}

    for tk in tickers:
        pos = pos_by_ticker[tk]
        curr_w = current_weights[tk]
        tgt_w = target_weights[tk]
        curr_w_pct = round(curr_w * 100.0, 2)
        tgt_w_pct = round(tgt_w * 100.0, 2)
        delta_w_pct = round(tgt_w_pct - curr_w_pct, 2)
        price = pos["last_price"]
        qty = pos["quantity"]

        inflow_row = inflow_by_ticker.get(tk)
        if inflow_row is not None and delta_w_pct >= -req.rebalance_band_pct:
            delta_inr = float(inflow_row["allocation_inr"])
            rec_shares: Optional[int] = int(inflow_row["recommended_shares"])
        else:
            delta_inr = round((tgt_w - curr_w) * portfolio_value_inr, 2)
            if price is None or pos["unpriced"]:
                rec_shares = None
            else:
                rec_shares = half_up(abs(delta_inr) / price) if abs(delta_inr) > 0.0 else 0

        # Simulate FIFO lots if this is a trim/sell candidate
        fifo_sim: Optional[Dict[str, Any]] = None
        has_cliff = False
        cliff_days: Optional[int] = None
        tax_saved_waiting = 0.0
        est_tax_now = 0.0

        is_sell_candidate = (
            (tgt_w_pct <= 1e-6 and curr_w_pct > 0.0)
            or (delta_w_pct < -req.rebalance_band_pct)
            or (curr_w_pct > u_eff * 100.0 + 1e-6)
        )
        if is_sell_candidate and price is not None and rec_shares is not None and rec_shares > 0:
            sell_shares = min(float(rec_shares), qty) if qty > 0.0 else float(rec_shares)
            added = pos.get("added_on")
            fallback_acq = (
                added.date()
                if isinstance(added, datetime)
                else (added if isinstance(added, date) else None)
            )
            fifo_sim = simulate_fifo_sell_lots(
                sell_qty=sell_shares,
                price_inr=price,
                open_lots=open_lots_by_ticker.get(tk, []),
                as_of_date=today,
                fallback_buy_price=pos["buy_price"],
                fallback_acquired_date=fallback_acq,
            )
            est_tax_now = fifo_sim["total_estimated_tax_inr"]
            if fifo_sim["cliff_lots"]:
                has_cliff = True
                cliff_days = fifo_sim["min_days_to_ltcg"]
                tax_saved_waiting = fifo_sim["tax_saved_by_waiting_inr"]

        if pos["unpriced"]:
            delta_inr = 0.0
            rec_shares = None
            action, priority = "HOLD", "low"
        else:
            action, priority = classify_action_ticket(
                current_weight_pct=curr_w_pct,
                target_weight_pct=tgt_w_pct,
                current_quantity=qty,
                max_single_weight_pct=u_eff * 100.0,
                rebalance_band_pct=req.rebalance_band_pct,
                tax_aware=req.tax_aware,
                has_ltcg_cliff=has_cliff,
                tax_saved_by_waiting_inr=tax_saved_waiting,
                has_inflow_allocation=inflow_row is not None,
                is_top3_inflow=tk in top3_inflow_tickers,
            )

        # Quote statutory delivery cost
        if action == "HOLD":
            stat_cost = 0.0
            est_tax = 0.0
            rec_shares_out = 0 if not pos["unpriced"] else None
        elif action == "WAIT_FOR_LTCG":
            trade_notional = (
                round(rec_shares * price, 2)
                if (rec_shares is not None and price is not None)
                else abs(delta_inr)
            )
            cost_q = quote_indian_leg_cost(
                is_buy=False,
                amount_inr=trade_notional,
                trade_date=today,
                brokerage_pct=req.brokerage_pct,
            )
            stat_cost = cost_q["total_inr"]
            est_tax = 0.0  # Deferred — not executed today
            rec_shares_out = rec_shares
            total_potential_tax_saved_inr += tax_saved_waiting
        elif action in {"TRIM", "SELL"}:
            trade_notional = (
                round(rec_shares * price, 2)
                if (rec_shares is not None and price is not None)
                else abs(delta_inr)
            )
            cost_q = quote_indian_leg_cost(
                is_buy=False,
                amount_inr=trade_notional,
                trade_date=today,
                brokerage_pct=req.brokerage_pct,
            )
            stat_cost = cost_q["total_inr"]
            est_tax = est_tax_now
            rec_shares_out = rec_shares
            total_sell_inr += trade_notional
            total_est_tax_inr += est_tax
            total_est_stat_cost_inr += stat_cost
            after_values[tk] = max(0.0, after_values[tk] - trade_notional)
        else:  # BUY or ADD
            trade_notional = (
                round(rec_shares * price, 2)
                if (rec_shares is not None and price is not None)
                else abs(delta_inr)
            )
            if inflow_row is not None:
                stat_cost = float(inflow_row["statutory_cost_inr"])
            else:
                cost_q = quote_indian_leg_cost(
                    is_buy=True,
                    amount_inr=trade_notional,
                    trade_date=today,
                    brokerage_pct=req.brokerage_pct,
                )
                stat_cost = cost_q["total_inr"]
            est_tax = 0.0
            rec_shares_out = rec_shares
            total_buy_inr += trade_notional
            total_est_stat_cost_inr += stat_cost
            after_values[tk] = after_values[tk] + trade_notional

        adv_val = adv_by_ticker.get(tk)
        days_to_liq = (
            round(abs(delta_inr) / (0.10 * adv_val), 2)
            if adv_val is not None and adv_val > 0.0 and abs(delta_inr) > 0.0
            else None
        )
        tech = tech_by_ticker.get(tk, {})

        timing_signal = build_timing_signal(
            action=action,
            delta_inr=delta_inr,
            adv_20d_inr=adv_val,
            regime_state=regime_state,
            include_technicals=req.include_technicals,
            rsi_14=tech.get("rsi_14"),
            ltcg_cliff_days=cliff_days if action == "WAIT_FOR_LTCG" else None,
            tax_saved_by_waiting_inr=tax_saved_waiting if action == "WAIT_FOR_LTCG" else None,
        )

        # Plain-English headline & net benefit rationale
        display_notional = (
            round(rec_shares_out * price, 2)
            if (rec_shares_out is not None and price is not None and rec_shares_out > 0)
            else abs(delta_inr)
        )
        if action == "WAIT_FOR_LTCG":
            headline = (
                f"Trim {tk} by {rec_shares_out} shares ({_format_inr(display_notional)}) — "
                f"Wait {cliff_days} day{'s' if cliff_days != 1 else ''} to save "
                f"{_format_inr(tax_saved_waiting)} in STCG tax"
            )
            rationale = (
                f"Current weight ({curr_w_pct:.1f}%) exceeds target ({tgt_w_pct:.1f}%), "
                f"but waiting {cliff_days} day{'s' if cliff_days != 1 else ''} shifts FIFO "
                f"lot(s) from 20% STCG to 12.5% LTCG, saving {_format_inr(tax_saved_waiting)}."
            )
        elif action in {"TRIM", "SELL"}:
            shares_txt = f"{rec_shares_out} shares " if rec_shares_out is not None else ""
            headline = (
                f"{'Exit' if action == 'SELL' else 'Trim'} {tk} by {shares_txt}"
                f"({_format_inr(display_notional)}) toward {tgt_w_pct:.1f}% target"
            )
            rationale = (
                f"Reduces weight from {curr_w_pct:.1f}% to {tgt_w_pct:.1f}% "
                f"(cap {u_eff * 100:.1f}%); est. tax {_format_inr(est_tax)} + "
                f"statutory cost {_format_inr(stat_cost)}."
            )
        elif action in {"BUY", "ADD"}:
            shares_txt = f"{rec_shares_out} shares " if rec_shares_out is not None else ""
            via_txt = " via fresh cash (₹0 tax)" if inflow_row is not None else ""
            headline = (
                f"{'Buy' if action == 'BUY' else 'Add'} {tk}: {shares_txt}"
                f"({_format_inr(display_notional)}){via_txt}"
            )
            rationale = (
                f"Closes underweight gap ({curr_w_pct:.1f}% → {tgt_w_pct:.1f}%) "
                f"with statutory delivery cost {_format_inr(stat_cost)}."
            )
        else:
            headline = f"Hold {tk} at {curr_w_pct:.1f}% (within ±{req.rebalance_band_pct:.1f}% band)"
            rationale = (
                f"Drift ({delta_w_pct:+.1f}%) is within the {req.rebalance_band_pct:.1f}% "
                "rebalance deadband; no trade needed."
            )

        tickets.append(
            {
                "ticker": tk,
                "action": action,
                "priority": priority,
                "current_weight_pct": curr_w_pct,
                "target_weight_pct": tgt_w_pct,
                "delta_weight_pct": delta_w_pct,
                "delta_inr": delta_inr,
                "current_price_inr": round(price, 2) if price is not None else None,
                "recommended_shares": rec_shares_out,
                "timing_signal": timing_signal,
                "estimated_tax_inr": round(est_tax, 2),
                "estimated_tax_if_executed_now_inr": (
                    round(est_tax_now, 2) if action == "WAIT_FOR_LTCG" else None
                ),
                "estimated_statutory_cost_inr": round(stat_cost, 2),
                "net_benefit_rationale": rationale,
                "plain_english_headline": headline,
                "quantitative_drivers": {
                    "weight_breach_pct": round(max(0.0, curr_w_pct - u_eff * 100.0), 2),
                    "euler_risk_contribution_pct": euler_rc_by_ticker.get(tk),
                    "hhi_contribution": round(curr_w * curr_w, 4),
                    "ltcg_cliff_days": cliff_days,
                    "rsi_14": tech.get("rsi_14"),
                    "trend_vs_200sma": tech.get("trend_vs_200sma"),
                    "adv_20d_inr": adv_val,
                    "days_to_liquidate_at_10pct_adv": days_to_liq,
                    "regime_state": regime_state,
                },
            }
        )

    # Append Tax Harvest Tickets (HARVEST_LTCG & HARVEST_STCL), reconciled
    # against rebalance tickets on the same ticker (SELL / WAIT_FOR_LTCG / TRIM).
    rebalance_by_ticker: Dict[str, Dict[str, Any]] = {t["ticker"]: t for t in tickets}
    remaining_trim_by_ticker: Dict[str, int] = {
        tk: int(t.get("recommended_shares") or 0)
        for tk, t in rebalance_by_ticker.items()
        if t.get("action") == "TRIM" and int(t.get("recommended_shares") or 0) > 0
    }
    remaining_held_by_ticker: Dict[str, int] = {
        tk: max(
            0,
            int(math.floor(float(pos_by_ticker[tk]["quantity"])))
            - remaining_trim_by_ticker.get(tk, 0),
        )
        for tk in pos_by_ticker
    }

    def _preview_harvest_shares(ticker: str, orig_qty: int) -> Tuple[int, int]:
        if orig_qty <= 0:
            return 0, 0
        reb = rebalance_by_ticker.get(ticker)
        if reb is not None and reb.get("action") in {"SELL", "WAIT_FOR_LTCG"}:
            return 0, 0
        trim_left = remaining_trim_by_ticker.get(ticker, 0)
        consumed = min(orig_qty, trim_left)
        net_qty = orig_qty - consumed
        if ticker in remaining_held_by_ticker:
            net_qty = min(net_qty, remaining_held_by_ticker[ticker])
        return max(0, net_qty), consumed

    def _commit_harvest_shares(ticker: str, net_qty: int, trim_consumed: int) -> None:
        if trim_consumed > 0:
            remaining_trim_by_ticker[ticker] = max(
                0, remaining_trim_by_ticker.get(ticker, 0) - trim_consumed
            )
        if ticker in remaining_held_by_ticker and net_qty > 0:
            remaining_held_by_ticker[ticker] = max(
                0, remaining_held_by_ticker[ticker] - net_qty
            )

    harvest_count = 0
    if harvest_data is not None:
        for h_item in harvest_data.get("ltcg_125k_harvest_plan") or []:
            net_ben = float(h_item.get("net_benefit_inr") or 0.0)
            if net_ben <= 0.0:
                continue
            tk = h_item["ticker"]
            orig_qty_h = int(math.floor(float(h_item.get("quantity_to_harvest") or 0.0)))
            qty_h, trim_consumed_h = _preview_harvest_shares(tk, orig_qty_h)
            if qty_h <= 0:
                continue
            trade_val = float(h_item.get("trade_value_inr") or 0.0)
            rt_cost = float(h_item.get("round_trip_statutory_cost_inr") or 0.0)
            tax_saved = float(h_item.get("estimated_tax_saved_inr") or 0.0)
            harvested_gain = float(h_item.get("harvested_gain_inr") or 0.0)
            price_h = _finite_pos(h_item.get("current_price_inr"))
            if qty_h < orig_qty_h:
                ratio = qty_h / orig_qty_h
                unit_px = price_h or (trade_val / orig_qty_h if orig_qty_h > 0 else 0.0)
                if unit_px <= 0.0:
                    continue
                trade_val = round(qty_h * unit_px, 2)
                harvested_gain = round(harvested_gain * ratio, 2)
                tax_saved = round(tax_saved * ratio, 2)
                buy_c = quote_indian_leg_cost(True, trade_val, today, req.brokerage_pct)["total_inr"]
                sell_c = quote_indian_leg_cost(False, trade_val, today, req.brokerage_pct)["total_inr"]
                rt_cost = round(buy_c + sell_c, 2)
                net_ben = round(tax_saved - rt_cost, 2)
                if net_ben <= 0.0:
                    continue
            _commit_harvest_shares(tk, qty_h, trim_consumed_h)
            curr_w_pct = round(current_weights.get(tk, 0.0) * 100.0, 2)
            tgt_w_pct = round(target_weights.get(tk, 0.0) * 100.0, 2)
            priority = "high" if is_final_fy_quarter else "medium"
            harvest_count += 1
            total_potential_tax_saved_inr += net_ben
            tickets.append(
                {
                    "ticker": tk,
                    "action": "HARVEST_LTCG",
                    "priority": priority,
                    "current_weight_pct": curr_w_pct,
                    "target_weight_pct": tgt_w_pct,
                    "delta_weight_pct": 0.0,
                    "delta_inr": round(trade_val, 2),
                    "current_price_inr": _finite(h_item.get("current_price_inr")),
                    "recommended_shares": qty_h,
                    "timing_signal": (
                        "Execute before March 31 FY cutoff"
                        if is_final_fy_quarter
                        else "Execute now"
                    ),
                    "estimated_tax_inr": 0.0,
                    "estimated_tax_if_executed_now_inr": None,
                    "estimated_statutory_cost_inr": round(rt_cost, 2),
                    "net_benefit_rationale": (
                        f"Harvests {_format_inr(harvested_gain)} within "
                        f"₹1.25L Sec 112A exemption: saves {_format_inr(tax_saved)} tax "
                        f"vs {_format_inr(rt_cost)} round-trip cost (net {_format_inr(net_ben)})."
                    ),
                    "plain_english_headline": (
                        f"Harvest LTCG on {tk} ({qty_h} shares) — Net tax benefit {_format_inr(net_ben)}"
                    ),
                    "quantitative_drivers": {
                        "weight_breach_pct": 0.0,
                        "euler_risk_contribution_pct": euler_rc_by_ticker.get(tk),
                        "hhi_contribution": round(current_weights.get(tk, 0.0) ** 2, 4),
                        "ltcg_cliff_days": None,
                        "rsi_14": tech_by_ticker.get(tk, {}).get("rsi_14"),
                        "trend_vs_200sma": tech_by_ticker.get(tk, {}).get("trend_vs_200sma"),
                        "adv_20d_inr": adv_by_ticker.get(tk),
                        "days_to_liquidate_at_10pct_adv": None,
                        "regime_state": regime_state,
                    },
                }
            )

        fy_realized_ltcg = float(harvest_data.get("ltcg_exemption_used_inr") or 0.0)
        for loss_item in harvest_data.get("tax_loss_harvest_candidates") or []:
            loss_cls = str(loss_item.get("loss_class") or "")
            if loss_cls != "STCL" and not (
                loss_cls == "LTCL" and fy_realized_ltcg >= _INDIAN_LTCG_EXEMPTION_INR
            ):
                continue
            abs_loss = abs(float(loss_item.get("unrealized_loss_inr") or 0.0))
            if abs_loss < 2500.0:
                continue
            tk = loss_item["ticker"]
            orig_qty_l = int(math.floor(float(loss_item.get("quantity") or 0.0)))
            qty_l, trim_consumed_l = _preview_harvest_shares(tk, orig_qty_l)
            price_l = _finite_pos(loss_item.get("current_price_inr"))
            if qty_l <= 0 or price_l is None:
                continue
            tax_saved = float(loss_item.get("estimated_tax_saved_inr") or 0.0)
            if qty_l < orig_qty_l:
                ratio = qty_l / orig_qty_l
                abs_loss = round(abs_loss * ratio, 2)
                tax_saved = round(tax_saved * ratio, 2)
                if abs_loss < 2500.0:
                    continue
            trade_val = round(qty_l * price_l, 2)
            buy_c = quote_indian_leg_cost(True, trade_val, today, req.brokerage_pct)["total_inr"]
            sell_c = quote_indian_leg_cost(False, trade_val, today, req.brokerage_pct)["total_inr"]
            rt_cost = round(buy_c + sell_c, 2)
            if tax_saved <= rt_cost:
                continue
            _commit_harvest_shares(tk, qty_l, trim_consumed_l)
            net_ben = round(tax_saved - rt_cost, 2)
            priority = "high" if is_final_fy_quarter else "medium"
            harvest_count += 1
            total_potential_tax_saved_inr += net_ben
            curr_w_pct = round(current_weights.get(tk, 0.0) * 100.0, 2)
            tgt_w_pct = round(target_weights.get(tk, 0.0) * 100.0, 2)
            tickets.append(
                {
                    "ticker": tk,
                    "action": "HARVEST_STCL",
                    "priority": priority,
                    "current_weight_pct": curr_w_pct,
                    "target_weight_pct": tgt_w_pct,
                    "delta_weight_pct": 0.0,
                    "delta_inr": -trade_val,
                    "current_price_inr": round(price_l, 2),
                    "recommended_shares": qty_l,
                    "timing_signal": (
                        "Execute before March 31 FY cutoff"
                        if is_final_fy_quarter
                        else "Execute now"
                    ),
                    "estimated_tax_inr": 0.0,
                    "estimated_tax_if_executed_now_inr": None,
                    "estimated_statutory_cost_inr": rt_cost,
                    "net_benefit_rationale": (
                        f"Realizes {_format_inr(abs_loss)} {loss_cls} for tax set-off: "
                        f"est. tax offset {_format_inr(tax_saved)} vs {_format_inr(rt_cost)} "
                        f"round-trip cost (net {_format_inr(net_ben)})."
                    ),
                    "plain_english_headline": (
                        f"Harvest {loss_cls} on {tk} ({qty_l} shares) — Est. tax offset {_format_inr(net_ben)}"
                    ),
                    "quantitative_drivers": {
                        "weight_breach_pct": 0.0,
                        "euler_risk_contribution_pct": euler_rc_by_ticker.get(tk),
                        "hhi_contribution": round(current_weights.get(tk, 0.0) ** 2, 4),
                        "ltcg_cliff_days": None,
                        "rsi_14": tech_by_ticker.get(tk, {}).get("rsi_14"),
                        "trend_vs_200sma": tech_by_ticker.get(tk, {}).get("trend_vs_200sma"),
                        "adv_20d_inr": adv_by_ticker.get(tk),
                        "days_to_liquidate_at_10pct_adv": None,
                        "regime_state": regime_state,
                    },
                }
            )

    tickets.sort(
        key=lambda t: (
            _PRIORITY_ORDER.get(t["priority"], 99),
            _ACTION_ORDER.get(t["action"], 99),
            -abs(float(t["delta_inr"])),
        )
    )

    # Before vs. After Projection on IDENTICAL aligned return sample (PA-2)
    after_total_val = sum(after_values.values())
    after_capital_denom = max(
        after_total_val,
        portfolio_value_inr + max(0.0, float(req.fresh_cash_inr)),
    )
    if after_capital_denom > 0.0 and after_total_val > 0.0:
        after_weights = {tk: after_values[tk] / after_capital_denom for tk in tickers}
    else:
        after_weights = dict(current_weights)

    before_stats = await _estimate_portfolio_stats(
        current_weights, sectors_map, mu_vec, cov_mat, cov_assets, analytics_engine
    )
    after_stats = await _estimate_portfolio_stats(
        after_weights, sectors_map, mu_vec, cov_mat, cov_assets, analytics_engine
    )

    def _diff(key: str, decimals: int = 2) -> Optional[float]:
        b = before_stats.get(key)
        a = after_stats.get(key)
        if b is None or a is None:
            return None
        return round(float(a) - float(b), decimals)

    before_after_projection = {
        "before": before_stats,
        "after": after_stats,
        "deltas": {
            "herfindahl_index": _diff("herfindahl_index", 4),
            "effective_positions": _diff("effective_positions", 2),
            "max_single_weight_pct": _diff("max_single_weight_pct", 2),
            "top_sector_weight_pct": _diff("top_sector_weight_pct", 2),
            "annualized_volatility_pct": _diff("annualized_volatility_pct", 2),
            "expected_sharpe": _diff("expected_sharpe", 2),
            "max_risk_contribution_pct": _diff("max_risk_contribution_pct", 2),
        },
        "total_tax_and_cost_drag_inr": round(total_est_tax_inr + total_est_stat_cost_inr, 2),
        "basis_note": (
            f"Before/After scored on identical aligned return sample "
            f"({len(clean_returns)} sessions) and {cov_estimator_used or 'no'} covariance (PA-2)."
        ),
    }

    actionable_count = sum(1 for t in tickets if t["action"] != "HOLD")
    wait_for_ltcg_count = sum(1 for t in tickets if t["action"] == "WAIT_FOR_LTCG")

    return {
        "status": "ok",
        "as_of": as_of_iso,
        "portfolio_id": req.portfolio_id,
        "portfolio_value_inr": portfolio_value_inr,
        "fresh_cash_inr": round(req.fresh_cash_inr, 2),
        "target_method": effective_method,
        "cov_estimator": cov_estimator_used,
        "fallback_reason": fallback_reason,
        "regime_context": regime_ctx,
        "onboarding_note": None,
        "summary": {
            "actionable_count": actionable_count,
            "wait_for_ltcg_count": wait_for_ltcg_count,
            "harvest_count": harvest_count,
            "total_buy_inr": round(total_buy_inr, 2),
            "total_sell_inr": round(total_sell_inr, 2),
            "estimated_tax_inr": round(total_est_tax_inr, 2),
            "estimated_statutory_cost_inr": round(total_est_stat_cost_inr, 2),
            "potential_tax_saved_inr": round(total_potential_tax_saved_inr, 2),
            "recommended_cash_reserve_pct": recommended_cash_reserve_pct,
        },
        "tickets": tickets,
        "fresh_cash_plan": fresh_cash_plan,
        "before_after_projection": before_after_projection,
        "data_quality_warnings": data_quality_warnings,
        "model_disclosure": MODEL_DISCLOSURE,
    }


# ---------------------------------------------------------------------------
# Endpoint 2 Service: POST /api/v1/decisions/evaluate-trade
# ---------------------------------------------------------------------------


async def evaluate_trade(
    db: AsyncSession,
    req: EvaluateTradeRequest,
    *,
    data_service: Optional[DataService] = None,
    as_of_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Evaluate a proposed BUY/SELL trade with 4-Cap Sizing, Fit Score, Marginal Impact & Tax."""
    now_utc = datetime.now(timezone.utc)
    as_of_iso = now_utc.isoformat().replace("+00:00", "Z")
    today = as_of_date or now_utc.date()
    data_svc = data_service if data_service is not None else DataService(db)
    analytics_engine = AnalyticsEngine()

    tk = canonical_ticker(req.ticker)
    positions = await _load_positions(db, req.portfolio_id)
    pos_by_ticker = {p["ticker"]: p for p in positions}
    existing_pos = pos_by_ticker.get(tk)

    end_str = today.isoformat()
    start_str = (today - timedelta(days=365)).isoformat()
    all_tickers = list(dict.fromkeys([p["ticker"] for p in positions] + [tk]))

    ohlcv_map = await _fetch_ohlcv_map(data_svc, all_tickers, start_str, end_str)
    regime_ctx = await _safe_detect_regime(db)
    open_lots_map = await _load_open_tax_lots(db, ticker=tk) if req.side == "SELL" else {}

    # Resolve latest verified price
    ticker_df = ohlcv_map.get(tk)
    close_s, _ = _extract_close_and_volume(ticker_df)
    price: Optional[float] = (
        _finite_pos(close_s.iloc[-1]) if close_s is not None and not close_s.empty else None
    )
    if price is None:
        try:
            quote = await data_svc.fetch_quote(tk)
            if isinstance(quote, dict):
                price = _finite_pos(quote.get("price") or quote.get("last_price") or quote.get("close"))
        except Exception:  # noqa: BLE001
            price = None
    if price is None and existing_pos is not None:
        price = existing_pos["last_price"]

    if price is None:
        return {
            "status": "price_unavailable",
            "as_of": as_of_iso,
            "ticker": tk,
            "side": req.side,
            "current_price_inr": None,
            "message": f"Verified price for {tk} is unavailable; cannot evaluate trade.",
            "fo_ban_status": FO_BAN_STATUS_UNAVAILABLE,
            "fo_ban_reason": FO_BAN_REASON_UNAVAILABLE,
            "model_disclosure": MODEL_DISCLOSURE,
        }

    # Portfolio baseline
    portfolio_value_inr = round(sum(p["value_inr"] for p in positions), 2)
    current_weights = (
        {p["ticker"]: p["value_inr"] / portfolio_value_inr for p in positions}
        if portfolio_value_inr > 0.0
        else {}
    )
    sectors_map = {p["ticker"]: p["sector"] for p in positions}
    ticker_sector = (existing_pos["sector"] if existing_pos else "Unknown")
    sectors_map[tk] = ticker_sector

    current_ticker_weight = current_weights.get(tk, 0.0)
    current_sector_weight = sum(
        w for t, w in current_weights.items() if sectors_map.get(t, "Unknown") == ticker_sector
    )
    conc_before = (
        await analytics_engine.concentration_analysis(
            {k: v for k, v in current_weights.items() if v > 1e-12}
        )
        if current_weights
        else {}
    )
    effective_positions = float(conc_before.get("effective_positions") or max(len(positions), 1))

    # Return statistics for asset and portfolio
    returns_df = _build_returns_frame(all_tickers, ohlcv_map)
    asset_ret = returns_df[tk].dropna() if tk in returns_df.columns else pd.Series(dtype=float)
    obs_count = int(len(asset_ret))
    asset_mu = (
        float(asset_ret.mean() * TRADING_DAYS) if obs_count >= 20 else None
    )
    asset_vol = (
        float(asset_ret.std(ddof=1) * math.sqrt(TRADING_DAYS))
        if obs_count >= 20
        else None
    )

    # Portfolio historical vol & average pairwise correlation
    existing_in_ret = [p["ticker"] for p in positions if p["ticker"] in returns_df.columns]
    portfolio_vol: Optional[float] = None
    if existing_in_ret:
        sub_ret = returns_df[existing_in_ret].dropna(how="any")
        if len(sub_ret) >= 20:
            w_sub = np.array([current_weights.get(t, 0.0) for t in existing_in_ret], dtype=float)
            w_sum = float(np.sum(w_sub))
            if w_sum > 0.0:
                w_sub = w_sub / w_sum
                cov_sub, _ = _estimate_covariance(sub_ret, cov_estimator="sample")
                var_sub = float(w_sub @ cov_sub @ w_sub)
                if math.isfinite(var_sub) and var_sub > 0.0:
                    portfolio_vol = math.sqrt(var_sub)

    # Pairwise-complete Pearson correlation to existing holdings (null if < 2 shared rows)
    pair_corrs: List[float] = []
    if tk in returns_df.columns:
        for h_tk in existing_in_ret:
            if h_tk == tk:
                continue
            pair = returns_df[[tk, h_tk]].dropna(how="any")
            if len(pair) >= 2:
                c_val = _finite(pair[tk].corr(pair[h_tk]))
                if c_val is not None:
                    pair_corrs.append(c_val)
    avg_corr: Optional[float] = (
        round(float(np.mean(pair_corrs)), 4) if pair_corrs else None
    )

    adv_20d_inr = _compute_adv_20d_inr(ticker_df)
    technicals = await _fetch_technicals_for_ticker(db, tk, ticker_df)

    # 4-Cap Sizing Engine (always computed for BUY; None for SELL)
    sizing_engine: Optional[Dict[str, Any]] = None
    if req.side == "BUY":
        sizing_engine = compute_four_cap_sizing(
            price_inr=price,
            portfolio_value_inr=portfolio_value_inr,
            current_ticker_weight=current_ticker_weight,
            current_sector_weight=current_sector_weight,
            max_single_weight=req.max_single_weight,
            max_sector_weight=req.max_sector_weight,
            effective_positions=effective_positions,
            portfolio_vol=portfolio_vol,
            asset_vol=asset_vol,
            asset_mu=asset_mu,
            obs_count=obs_count,
            adv_20d_inr=adv_20d_inr,
            risk_budget_pct=req.risk_budget_pct,
        )

    # Resolve proposed shares & amount (supporting pure sizing mode when both omitted on BUY)
    sizing_mode_auto = False
    warnings: List[str] = []
    if req.amount_inr is not None:
        proposed_shares = int(math.floor(req.amount_inr / price))
        proposed_amount_inr = round(proposed_shares * price, 2) if proposed_shares > 0 else round(req.amount_inr, 2)
        if proposed_shares == 0:
            warnings.append(
                f"Proposed amount {_format_inr(req.amount_inr)} is below 1 share price ({_format_inr(price)})."
            )
    elif req.shares is not None:
        proposed_shares = int(req.shares)
        proposed_amount_inr = round(proposed_shares * price, 2)
    else:
        # Pure "How much should I buy?" mode
        sizing_mode_auto = True
        opt_shares = sizing_engine["optimal_shares"] if sizing_engine else None
        opt_amt = sizing_engine["optimal_amount_inr"] if sizing_engine else None
        if opt_shares is not None and opt_shares > 0:
            proposed_shares = int(opt_shares)
            proposed_amount_inr = round(proposed_shares * price, 2)
        elif opt_amt is not None:
            proposed_shares = 0
            proposed_amount_inr = round(opt_amt, 2)
            warnings.append(
                "Optimal 4-cap size is below 1 share or constrained to ₹0 by concentration/sector caps."
            )
        else:
            proposed_shares = 0
            proposed_amount_inr = 0.0
            warnings.append(
                "Could not compute an automatic optimal size (insufficient portfolio capital base or market history)."
            )

    # Oversell validation for SELL
    oversell_flag = False
    held_quantity = existing_pos["quantity"] if existing_pos is not None else 0.0
    if req.side == "SELL":
        if existing_pos is None or held_quantity <= _QTY_EPS:
            oversell_flag = True
            warnings.append(f"No open holding found for {tk}; proposed SELL exceeds held quantity (0).")
        elif proposed_shares > held_quantity + _QTY_EPS:
            oversell_flag = True
            warnings.append(
                f"Proposed SELL ({proposed_shares} shares) exceeds held quantity ({held_quantity:g} shares)."
            )

    # Compute post-trade weights (fresh_cash vs pro_rata_trim)
    if req.side == "BUY":
        if req.funding == "fresh_cash":
            new_total = portfolio_value_inr + proposed_amount_inr
            after_values = {p["ticker"]: p["value_inr"] for p in positions}
            after_values[tk] = after_values.get(tk, 0.0) + proposed_amount_inr
            after_weights = (
                {k: v / new_total for k, v in after_values.items()}
                if new_total > 0.0
                else {tk: 1.0}
            )
        else:
            # pro_rata_trim of other holdings to fund BUY
            after_values = {p["ticker"]: p["value_inr"] for p in positions}
            other_total = sum(v for k, v in after_values.items() if k != tk)
            if other_total > 0.0 and portfolio_value_inr > 0.0:
                trim_ratio = min(1.0, proposed_amount_inr / other_total)
                for k in list(after_values.keys()):
                    if k != tk:
                        after_values[k] = max(0.0, after_values[k] * (1.0 - trim_ratio))
                after_values[tk] = after_values.get(tk, 0.0) + min(proposed_amount_inr, other_total)
                new_total = sum(after_values.values())
                after_weights = {k: v / new_total for k, v in after_values.items()} if new_total > 0 else {}
            else:
                after_weights = {tk: 1.0}
    else:
        after_values = {p["ticker"]: p["value_inr"] for p in positions}
        sell_eff_val = min(after_values.get(tk, 0.0), proposed_amount_inr)
        after_values[tk] = max(0.0, after_values.get(tk, 0.0) - sell_eff_val)
        new_total = sum(after_values.values())
        after_weights = (
            {k: v / new_total for k, v in after_values.items() if v > 1e-9}
            if new_total > 0.0
            else {}
        )

    post_trade_weight_pct = round(after_weights.get(tk, 0.0) * 100.0, 2)
    post_trade_sector_weight_pct = round(
        sum(w for k, w in after_weights.items() if sectors_map.get(k, "Unknown") == ticker_sector)
        * 100.0,
        2,
    )
    sector_cap_breached = post_trade_sector_weight_pct > req.max_sector_weight * 100.0 + 1e-6

    # Marginal Portfolio Risk & Concentration Impact on identical aligned sample
    conc_after = (
        await analytics_engine.concentration_analysis(
            {k: v for k, v in after_weights.items() if v > 1e-12}
        )
        if after_weights
        else {}
    )
    hhi_before = _finite(conc_before.get("herfindahl_index"))
    hhi_after = _finite(conc_after.get("herfindahl_index"))
    marginal_hhi_delta = (
        round(hhi_after - hhi_before, 4)
        if hhi_before is not None and hhi_after is not None
        else None
    )

    marginal_vol_delta_pct: Optional[float] = None
    marginal_var_95_delta_pct: Optional[float] = None
    marginal_cvar_95_delta_pct: Optional[float] = None
    marginal_sharpe_delta: Optional[float] = None

    union_assets = [t for t in all_tickers if t in returns_df.columns]
    if union_assets and current_weights and after_weights:
        aligned_r = returns_df[union_assets].dropna(how="any")
        if len(aligned_r) >= 20:
            w_b = np.array([current_weights.get(t, 0.0) for t in union_assets], dtype=float)
            w_a = np.array([after_weights.get(t, 0.0) for t in union_assets], dtype=float)
            if float(np.sum(w_b)) > 0.0 and float(np.sum(w_a)) > 0.0:
                w_b = w_b / float(np.sum(w_b))
                w_a = w_a / float(np.sum(w_a))
                r_b = aligned_r.to_numpy(dtype=float) @ w_b
                r_a = aligned_r.to_numpy(dtype=float) @ w_a

                vol_b = float(np.std(r_b, ddof=1) * math.sqrt(TRADING_DAYS))
                vol_a = float(np.std(r_a, ddof=1) * math.sqrt(TRADING_DAYS))
                marginal_vol_delta_pct = round((vol_a - vol_b) * 100.0, 2)

                # Historical 95% daily VaR & CVaR (positive loss %)
                q_b = float(np.percentile(r_b, 5))
                q_a = float(np.percentile(r_a, 5))
                var_b = -q_b * 100.0
                var_a = -q_a * 100.0
                marginal_var_95_delta_pct = round(var_a - var_b, 2)

                tail_b = r_b[r_b <= q_b]
                tail_a = r_a[r_a <= q_a]
                cvar_b = -float(np.mean(tail_b)) * 100.0 if tail_b.size > 0 else var_b
                cvar_a = -float(np.mean(tail_a)) * 100.0 if tail_a.size > 0 else var_a
                marginal_cvar_95_delta_pct = round(cvar_a - cvar_b, 2)

                mu_b = float(np.mean(r_b) * TRADING_DAYS)
                mu_a = float(np.mean(r_a) * TRADING_DAYS)
                sh_b = (mu_b - DEFAULT_RISK_FREE_RATE) / vol_b if vol_b > 1e-9 else None
                sh_a = (mu_a - DEFAULT_RISK_FREE_RATE) / vol_a if vol_a > 1e-9 else None
                if sh_b is not None and sh_a is not None:
                    marginal_sharpe_delta = round(sh_a - sh_b, 3)

    # Tax & Statutory Cost Preview
    cost_breakdown = quote_indian_leg_cost(
        is_buy=(req.side == "BUY"),
        amount_inr=proposed_amount_inr,
        trade_date=today,
        brokerage_pct=req.brokerage_pct,
    )

    tax_preview: Optional[Dict[str, Any]] = None
    ltcg_cliff_warning: Optional[Dict[str, Any]] = None
    if req.side == "SELL" and proposed_shares > 0:
        added = existing_pos.get("added_on") if existing_pos else None
        fallback_acq = (
            added.date()
            if isinstance(added, datetime)
            else (added if isinstance(added, date) else None)
        )
        fifo = simulate_fifo_sell_lots(
            sell_qty=min(float(proposed_shares), held_quantity) if held_quantity > 0 else float(proposed_shares),
            price_inr=price,
            open_lots=open_lots_map.get(tk, []),
            as_of_date=today,
            fallback_buy_price=existing_pos["buy_price"] if existing_pos else None,
            fallback_acquired_date=fallback_acq,
        )
        tax_preview = {
            "stcg_gain_inr": fifo["stcg_gain_inr"],
            "ltcg_gain_inr": fifo["ltcg_gain_inr"],
            "estimated_stcg_tax_inr": fifo["estimated_stcg_tax_inr"],
            "estimated_ltcg_tax_inr": fifo["estimated_ltcg_tax_inr"],
            "total_estimated_tax_inr": fifo["total_estimated_tax_inr"],
            "lots_consumed": fifo["lots_consumed"],
        }
        if fifo["cliff_lots"]:
            ltcg_cliff_warning = {
                "days_to_ltcg": fifo["min_days_to_ltcg"],
                "tax_saved_by_waiting_inr": fifo["tax_saved_by_waiting_inr"],
                "affected_lots": fifo["cliff_lots"],
                "message": (
                    f"Waiting {fifo['min_days_to_ltcg']} day"
                    f"{'s' if fifo['min_days_to_ltcg'] != 1 else ''} converts FIFO lot(s) "
                    f"from 20% STCG to 12.5% LTCG, saving "
                    f"{_format_inr(fifo['tax_saved_by_waiting_inr'])}."
                ),
            }

    # Timing Check & Portfolio Fit Score
    timing_signal = build_timing_signal(
        action=req.side,
        delta_inr=proposed_amount_inr if req.side == "BUY" else -proposed_amount_inr,
        adv_20d_inr=adv_20d_inr,
        regime_state=regime_ctx["current_regime"],
        include_technicals=True,
        rsi_14=technicals.get("rsi_14"),
        ltcg_cliff_days=ltcg_cliff_warning["days_to_ltcg"] if ltcg_cliff_warning else None,
        tax_saved_by_waiting_inr=(
            ltcg_cliff_warning["tax_saved_by_waiting_inr"] if ltcg_cliff_warning else None
        ),
    )

    fit_score = compute_portfolio_fit_score(
        side=req.side,
        avg_correlation=avg_corr,
        post_trade_weight_pct=post_trade_weight_pct,
        max_single_weight_pct=req.max_single_weight * 100.0,
        post_trade_sector_weight_pct=post_trade_sector_weight_pct,
        max_sector_weight_pct=req.max_sector_weight * 100.0,
        marginal_vol_delta_pct=marginal_vol_delta_pct,
        marginal_sharpe_delta=marginal_sharpe_delta,
        trade_amount_inr=proposed_amount_inr,
        adv_20d_inr=adv_20d_inr,
        has_ltcg_cliff_violation=ltcg_cliff_warning is not None,
        rsi_14=technicals.get("rsi_14"),
        regime_state=regime_ctx["current_regime"],
        oversell_warning=oversell_flag,
    )

    return {
        "status": "ok",
        "as_of": as_of_iso,
        "ticker": tk,
        "side": req.side,
        "sizing_mode": "auto_optimal_4cap" if sizing_mode_auto else "user_specified",
        "current_price_inr": round(price, 2),
        "proposed_amount_inr": proposed_amount_inr,
        "proposed_shares": proposed_shares,
        "held_quantity": round(held_quantity, 4),
        "oversell_warning": oversell_flag,
        "fit_score": fit_score,
        "sizing_caps": sizing_engine,
        "marginal_impact": {
            "avg_correlation_to_portfolio": avg_corr,
            "marginal_vol_delta_pct": marginal_vol_delta_pct,
            "marginal_var_95_delta_pct": marginal_var_95_delta_pct,
            "marginal_cvar_95_delta_pct": marginal_cvar_95_delta_pct,
            "marginal_sharpe_delta": marginal_sharpe_delta,
            "marginal_hhi_delta": marginal_hhi_delta,
            "post_trade_weight_pct": post_trade_weight_pct,
            "post_trade_sector_weight_pct": post_trade_sector_weight_pct,
            "sector_cap_breached": sector_cap_breached,
        },
        "timing_check": {
            "timing_signal": timing_signal,
            "rsi_14": technicals.get("rsi_14"),
            "close_vs_50sma_pct": technicals.get("close_vs_50sma_pct"),
            "close_vs_200sma_pct": technicals.get("close_vs_200sma_pct"),
            "atr_14_pct": technicals.get("atr_14_pct"),
            "adv_20d_inr": adv_20d_inr,
            "regime_state": regime_ctx["current_regime"],
            "ltcg_cliff_warning": ltcg_cliff_warning,
            "fo_ban_status": FO_BAN_STATUS_UNAVAILABLE,
            "fo_ban_reason": FO_BAN_REASON_UNAVAILABLE,
        },
        "statutory_costs": cost_breakdown,
        "tax_preview": tax_preview,
        "warnings": warnings,
        "fo_ban_status": FO_BAN_STATUS_UNAVAILABLE,
        "fo_ban_reason": FO_BAN_REASON_UNAVAILABLE,
        "model_disclosure": MODEL_DISCLOSURE,
    }
