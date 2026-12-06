"""FastAPI router for the Plain-English Portfolio Health Brief endpoint."""

from __future__ import annotations

from typing import List, Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.services.health_brief_service import build_portfolio_health_brief

router = APIRouter()


class HealthBriefItem(BaseModel):
    id: str
    severity: Literal["high", "medium", "info"]
    category: str
    title: str
    detail: str
    metric_value: Optional[str] = None
    impact_inr: Optional[float] = None
    action_label: str
    action_route: str


class PortfolioHealthBriefResponse(BaseModel):
    as_of: str
    portfolio_value_inr: float
    holdings_count: int
    benchmark_basis: Literal["total_return_index", "price_return_index"]
    items: List[HealthBriefItem]


@router.get("/health-brief", response_model=PortfolioHealthBriefResponse)
async def get_portfolio_health_brief(
    db: AsyncSession = Depends(get_db_session),
) -> PortfolioHealthBriefResponse:
    """Return a prioritized plain-English health brief for the current portfolio."""
    payload = await build_portfolio_health_brief(db)
    return PortfolioHealthBriefResponse(**payload)
