"""Plain-English Portfolio Health Brief service for everyday investors."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import math
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import PortfolioPosition
from app.services.benchmark_service import (
    BENCHMARK_BASIS_PRICE,
    BenchmarkService,
)

_SEVERITY_ORDER = {"high": 0, "medium": 1, "info": 2}
_SINGLE_STOCK_HIGH_THRESHOLD = 0.25
_SINGLE_STOCK_MEDIUM_THRESHOLD = 0.15
_MIN_DIVERSIFIED_HOLDINGS = 5
_SECTOR_CONCENTRATION_THRESHOLD = 0.40
_SECTOR_HIGH_THRESHOLD = 0.60
_MAX_BRIEF_ITEMS = 5


def _finite_positive(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and numeric > 0 else None


def _position_value_inr(pos: PortfolioPosition) -> float:
    mv = _finite_positive(pos.market_value)
    if mv is not None:
        return mv
    price = _finite_positive(pos.last_price)
    qty = _finite_positive(pos.quantity)
    if price is not None and qty is not None:
        return price * qty
    return 0.0


def _is_unpriced(pos: PortfolioPosition) -> bool:
    return _finite_positive(pos.last_price) is None


async def _resolve_benchmark_basis(
    db: AsyncSession,
    benchmark_service: Optional[BenchmarkService] = None,
) -> str:
    svc = benchmark_service if benchmark_service is not None else BenchmarkService(db)
    try:
        return await svc.resolve_active_basis(days=30)
    except Exception:  # noqa: BLE001
        return BENCHMARK_BASIS_PRICE


def _item(
    *,
    item_id: str,
    severity: str,
    category: str,
    title: str,
    detail: str,
    metric_value: Optional[str],
    impact_inr: Optional[float],
    action_label: str,
    action_route: str,
) -> Dict[str, Any]:
    clean_impact = (
        round(float(impact_inr), 2)
        if impact_inr is not None and math.isfinite(float(impact_inr))
        else None
    )
    return {
        "id": item_id,
        "severity": severity,
        "category": category,
        "title": title,
        "detail": detail,
        "metric_value": metric_value,
        "impact_inr": clean_impact,
        "action_label": action_label,
        "action_route": action_route,
    }


async def build_portfolio_health_brief(
    db: AsyncSession,
    benchmark_service: Optional[BenchmarkService] = None,
) -> Dict[str, Any]:
    """Build a prioritized plain-English health brief from current SQLite holdings."""
    as_of = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    result = await db.execute(select(PortfolioPosition))
    positions: List[PortfolioPosition] = list(result.scalars().all())
    benchmark_basis = await _resolve_benchmark_basis(db, benchmark_service=benchmark_service)

    holdings_count = len(positions)
    if holdings_count == 0:
        return {
            "as_of": as_of,
            "portfolio_value_inr": 0.0,
            "holdings_count": 0,
            "benchmark_basis": benchmark_basis,
            "items": [
                _item(
                    item_id="empty_portfolio_onboarding",
                    severity="info",
                    category="onboarding",
                    title="Add your first holdings to generate a health brief",
                    detail=(
                        "Your portfolio currently has no holdings. Add positions or import a "
                        "broker tradebook to unlock concentration, sector, and benchmark checks."
                    ),
                    metric_value="0 holdings",
                    impact_inr=None,
                    action_label="Add holdings",
                    action_route="/portfolio/manage",
                )
            ],
        }

    values = [_position_value_inr(pos) for pos in positions]
    portfolio_value_inr = round(sum(values), 2)

    if portfolio_value_inr > 0:
        weights = [val / portfolio_value_inr for val in values]
    else:
        raw_weights = [
            float(pos.weight)
            if pos.weight is not None and math.isfinite(float(pos.weight)) and float(pos.weight) > 0
            else 0.0
            for pos in positions
        ]
        total_raw = sum(raw_weights)
        if total_raw > 0:
            weights = [w / total_raw for w in raw_weights]
        else:
            weights = [1.0 / holdings_count for _ in positions]

    items: List[Dict[str, Any]] = []

    # 1. Single-stock concentration (>25% high, >15% medium)
    top_idx = max(range(holdings_count), key=lambda idx: weights[idx])
    top_pos = positions[top_idx]
    top_weight = weights[top_idx]
    top_value = values[top_idx] if portfolio_value_inr > 0 else None
    if top_weight > _SINGLE_STOCK_HIGH_THRESHOLD:
        items.append(
            _item(
                item_id="single_stock_concentration_high",
                severity="high",
                category="concentration",
                title=f"{top_pos.ticker} makes up {top_weight * 100:.1f}% of your portfolio",
                detail=(
                    f"Holding more than 25% in a single stock ({top_pos.ticker}) exposes your "
                    "portfolio to sharp company-specific drawdowns."
                ),
                metric_value=f"{top_weight * 100:.1f}%",
                impact_inr=top_value,
                action_label="Review concentration",
                action_route="/dashboard/concentration",
            )
        )
    elif top_weight > _SINGLE_STOCK_MEDIUM_THRESHOLD:
        items.append(
            _item(
                item_id="single_stock_concentration_medium",
                severity="medium",
                category="concentration",
                title=f"{top_pos.ticker} is above 15% of your portfolio",
                detail=(
                    f"{top_pos.ticker} currently represents {top_weight * 100:.1f}% of your book. "
                    "Consider whether this sizing matches your conviction and risk tolerance."
                ),
                metric_value=f"{top_weight * 100:.1f}%",
                impact_inr=top_value,
                action_label="Review concentration",
                action_route="/dashboard/concentration",
            )
        )

    # 2. Missing / unpriced holdings (last_price <= 0 or None)
    unpriced = [pos for pos in positions if _is_unpriced(pos)]
    if unpriced:
        tickers_preview = ", ".join(p.ticker for p in unpriced[:3])
        if len(unpriced) > 3:
            tickers_preview += f" (+{len(unpriced) - 3} more)"
        items.append(
            _item(
                item_id="unpriced_holdings",
                severity="high",
                category="data_quality",
                title=f"{len(unpriced)} holding{'s' if len(unpriced) != 1 else ''} missing a live price",
                detail=(
                    f"{tickers_preview} ha{'ve' if len(unpriced) != 1 else 's'} no positive "
                    "last price, so portfolio value and weights may understate true exposure."
                ),
                metric_value=f"{len(unpriced)} of {holdings_count} unpriced",
                impact_inr=None,
                action_label="Fix holdings prices",
                action_route="/portfolio/manage",
            )
        )

    # 3. Portfolio size / diversification (<5 holdings)
    if holdings_count < _MIN_DIVERSIFIED_HOLDINGS:
        items.append(
            _item(
                item_id="low_holdings_diversification",
                severity="high" if holdings_count == 1 else "medium",
                category="diversification",
                title=f"Portfolio holds only {holdings_count} stock{'s' if holdings_count != 1 else ''}",
                detail=(
                    "Portfolios with fewer than 5 holdings carry elevated idiosyncratic risk. "
                    "Adding uncorrelated names or index funds can smooth volatility."
                ),
                metric_value=f"{holdings_count} holding{'s' if holdings_count != 1 else ''}",
                impact_inr=portfolio_value_inr if portfolio_value_inr > 0 else None,
                action_label="Explore diversification",
                action_route="/dashboard/optimize",
            )
        )

    # 4. Sector concentration (>40% in one sector, flagging Unknown/unclassified)
    sector_weights: Dict[str, float] = defaultdict(float)
    sector_values: Dict[str, float] = defaultdict(float)
    for pos, weight, val in zip(positions, weights, values):
        sector_name = (pos.sector or "Unknown").strip() or "Unknown"
        sector_weights[sector_name] += weight
        sector_values[sector_name] += val

    top_sector, top_sector_weight = max(sector_weights.items(), key=lambda kv: kv[1])
    if top_sector_weight > _SECTOR_CONCENTRATION_THRESHOLD:
        is_unknown = top_sector.lower() in {"unknown", "unclassified", "n/a", "other"}
        sector_severity = "high" if top_sector_weight > _SECTOR_HIGH_THRESHOLD else "medium"
        title = (
            f"{top_sector_weight * 100:.1f}% of your portfolio has an unclassified sector"
            if is_unknown
            else f"{top_sector} makes up {top_sector_weight * 100:.1f}% of your portfolio"
        )
        detail = (
            "Over 40% of your holdings lack a sector classification, masking true sector overlap."
            if is_unknown
            else (
                f"More than 40% of your portfolio sits in {top_sector}. "
                "A sector-wide downturn could hit multiple holdings at once."
            )
        )
        items.append(
            _item(
                item_id="sector_concentration",
                severity=sector_severity,
                category="sector",
                title=title,
                detail=detail,
                metric_value=f"{top_sector_weight * 100:.1f}% ({top_sector})",
                impact_inr=sector_values[top_sector] if portfolio_value_inr > 0 else None,
                action_label="Inspect sector mix",
                action_route="/dashboard/concentration",
            )
        )

    # 5. Benchmark basis notice (if falling back to price-only ^NSEI)
    if benchmark_basis == BENCHMARK_BASIS_PRICE:
        items.append(
            _item(
                item_id="benchmark_price_only_notice",
                severity="info",
                category="benchmark",
                title="Benchmark uses NIFTY 50 price index (dividends excluded)",
                detail=(
                    "NIFTY 50 Total Return Index (TRI) data is currently unavailable in the "
                    "local lake, so relative metrics use ^NSEI price returns without reinvested "
                    "dividends."
                ),
                metric_value="Price-only (^NSEI)",
                impact_inr=None,
                action_label="Benchmark settings",
                action_route="/dashboard/settings",
            )
        )

    # Ensure healthy non-empty portfolios still receive 3–5 concrete plain-English items
    if len(items) < 3:
        existing_ids = {it["id"] for it in items}
        fallback_infos = [
            _item(
                item_id="concentration_healthy",
                severity="info",
                category="concentration",
                title=f"Largest position ({top_pos.ticker}) is within the 15% guardrail",
                detail=(
                    f"No single stock dominates your book; {top_pos.ticker} is your largest "
                    f"position at {top_weight * 100:.1f}%."
                ),
                metric_value=f"{top_weight * 100:.1f}%",
                impact_inr=top_value,
                action_label="View concentration",
                action_route="/dashboard/concentration",
            ),
            _item(
                item_id="diversification_healthy",
                severity="info",
                category="diversification",
                title=f"Portfolio spans {holdings_count} holdings across {len(sector_weights)} sectors",
                detail=(
                    "Your holding count and sector spread are within everyday diversification "
                    "guardrails."
                ),
                metric_value=f"{holdings_count} holdings / {len(sector_weights)} sectors",
                impact_inr=portfolio_value_inr if portfolio_value_inr > 0 else None,
                action_label="Explore optimizer",
                action_route="/dashboard/optimize",
            ),
            _item(
                item_id="benchmark_tri_active",
                severity="info",
                category="benchmark",
                title="Comparisons use NIFTY 50 Total Return Index (TRI)",
                detail=(
                    "Benchmark analytics include reinvested NIFTY 50 dividends for an "
                    "apples-to-apples total-return comparison."
                ),
                metric_value="NIFTY 50 TRI",
                impact_inr=None,
                action_label="Benchmark settings",
                action_route="/dashboard/settings",
            ),
        ]
        for info_item in fallback_infos:
            if len(items) >= 3:
                break
            if info_item["id"] not in existing_ids:
                items.append(info_item)

    items.sort(key=lambda it: _SEVERITY_ORDER.get(it["severity"], 99))
    items = items[:_MAX_BRIEF_ITEMS]

    return {
        "as_of": as_of,
        "portfolio_value_inr": portfolio_value_inr,
        "holdings_count": holdings_count,
        "benchmark_basis": benchmark_basis,
        "items": items,
    }
