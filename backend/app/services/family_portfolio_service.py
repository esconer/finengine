"""
Local SQLite Multi-Portfolio / Family Consolidated View Service.

FinEngine is strictly local-first (SQLite WAL + DuckDB/Parquet, zero auth/RBAC).
This service lets Indian households track multiple local demat portfolios
(e.g. Self, Spouse, HUF, Parents) in SQLite and compute a unified family view:

- Per-portfolio cost basis, market value, unrealized P&L, and family weight %
- Consolidated holdings merged by canonical ticker with weighted-average cost
- Overlapping tickers held across >= 2 portfolios (hidden concentration check)
- Consolidated sector allocation (missing/unknown labeled "Unclassified")
- Honest ``None`` for any unpriced or missing valuation fields (never ``0.0``)
"""

from __future__ import annotations

import math
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import relationship, selectinload

from app.db.database import Base
from app.models.database import PortfolioPosition
from app.services.data_service import canonical_ticker

_MAX_IEEE754 = "1.7976931348623157e308"
_UNCLASSIFIED_SECTOR = "Unclassified"
_UNKNOWN_SECTOR_TOKENS = frozenset({"", "unknown", "none", "n/a", "na", "unclassified"})

_CREATE_FAMILY_PORTFOLIOS_SQL = """
CREATE TABLE IF NOT EXISTS family_portfolios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name VARCHAR(100) NOT NULL UNIQUE,
    member_type VARCHAR(32),
    notes VARCHAR(250),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
)
"""

_CREATE_FAMILY_POSITIONS_SQL = """
CREATE TABLE IF NOT EXISTS family_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio_id INTEGER NOT NULL REFERENCES family_portfolios(id) ON DELETE CASCADE,
    ticker VARCHAR(20) NOT NULL COLLATE NOCASE,
    quantity REAL NOT NULL DEFAULT 0.0,
    buy_price REAL,
    last_price REAL,
    market_value REAL,
    sector VARCHAR(50),
    industry VARCHAR(50),
    currency VARCHAR(10) NOT NULL DEFAULT 'INR',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_family_positions_portfolio_ticker UNIQUE (portfolio_id, ticker)
)
"""

_CREATE_FAMILY_POSITIONS_IDX_SQL = """
CREATE INDEX IF NOT EXISTS ix_family_positions_portfolio_id
ON family_positions (portfolio_id)
"""


class FamilyPortfolio(Base):
    """Local SQLite named household/family portfolio (e.g. Self, Spouse, HUF)."""

    __tablename__ = "family_portfolios"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)
    member_type = Column(String(32), nullable=True)
    notes = Column(String(250), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    positions = relationship(
        "FamilyPosition",
        back_populates="portfolio",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<FamilyPortfolio(id={self.id}, name='{self.name}')>"


class FamilyPosition(Base):
    """Holding belonging to a specific local FamilyPortfolio."""

    __tablename__ = "family_positions"

    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(
        Integer,
        ForeignKey("family_portfolios.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ticker = Column(String(20, collation="NOCASE"), nullable=False, index=True)
    quantity = Column(Float, nullable=False, default=0.0)
    buy_price = Column(Float, nullable=True)
    last_price = Column(Float, nullable=True)
    market_value = Column(Float, nullable=True)
    sector = Column(String(50), nullable=True)
    industry = Column(String(50), nullable=True)
    currency = Column(String(10), nullable=False, default="INR")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    portfolio = relationship("FamilyPortfolio", back_populates="positions")

    __table_args__ = (
        UniqueConstraint(
            "portfolio_id",
            "ticker",
            name="uq_family_positions_portfolio_ticker",
        ),
        CheckConstraint(
            f"quantity >= 0 AND quantity <= {_MAX_IEEE754}",
            name="ck_family_positions_quantity",
        ),
        CheckConstraint(
            f"buy_price IS NULL OR (buy_price >= 0 AND buy_price <= {_MAX_IEEE754})",
            name="ck_family_positions_buy_price",
        ),
        CheckConstraint(
            f"last_price IS NULL OR (last_price >= 0 AND last_price <= {_MAX_IEEE754})",
            name="ck_family_positions_last_price",
        ),
        CheckConstraint(
            f"market_value IS NULL OR (market_value >= 0 AND market_value <= {_MAX_IEEE754})",
            name="ck_family_positions_market_value",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<FamilyPosition(id={self.id}, portfolio_id={self.portfolio_id}, "
            f"ticker='{self.ticker}', qty={self.quantity})>"
        )


def _finite_positive(value: Any) -> float | None:
    """Return finite float > 0, or None when missing/zero/non-finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric <= 0.0:
        return None
    return numeric


def _normalize_sector(raw_sector: Any) -> str:
    """Normalize sector label; missing or 'Unknown' becomes 'Unclassified'."""
    if not isinstance(raw_sector, str):
        return _UNCLASSIFIED_SECTOR
    cleaned = raw_sector.strip()
    if cleaned.lower() in _UNKNOWN_SECTOR_TOKENS:
        return _UNCLASSIFIED_SECTOR
    return cleaned


async def ensure_family_portfolio_tables(db: AsyncSession) -> None:
    """Idempotently ensure local family portfolio SQLite tables exist."""
    await db.execute(text(_CREATE_FAMILY_PORTFOLIOS_SQL))
    await db.execute(text(_CREATE_FAMILY_POSITIONS_SQL))
    await db.execute(text(_CREATE_FAMILY_POSITIONS_IDX_SQL))


async def create_family_portfolio(
    db: AsyncSession,
    name: str,
    *,
    member_type: str | None = None,
    notes: str | None = None,
) -> FamilyPortfolio:
    """Create a local SQLite family portfolio record and flush to assign an ID."""
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ValueError("Portfolio name must be non-empty")
    await ensure_family_portfolio_tables(db)
    portfolio = FamilyPortfolio(
        name=cleaned_name,
        member_type=member_type.strip() if isinstance(member_type, str) and member_type.strip() else None,
        notes=notes.strip() if isinstance(notes, str) and notes.strip() else None,
    )
    db.add(portfolio)
    await db.flush()
    return portfolio


async def add_family_position(
    db: AsyncSession,
    portfolio_id: int,
    ticker: str,
    quantity: float,
    *,
    buy_price: float | None = None,
    last_price: float | None = None,
    market_value: float | None = None,
    sector: str | None = None,
    industry: str | None = None,
    currency: str = "INR",
) -> FamilyPosition:
    """Insert a position into a local family portfolio using canonical ticker identity."""
    await ensure_family_portfolio_tables(db)
    canonical = canonical_ticker(ticker)
    position = FamilyPosition(
        portfolio_id=portfolio_id,
        ticker=canonical,
        quantity=float(quantity),
        buy_price=buy_price,
        last_price=last_price,
        market_value=market_value,
        sector=sector,
        industry=industry,
        currency=currency.strip().upper() if currency else "INR",
    )
    db.add(position)
    await db.flush()
    return position


def _extract_position_metrics(pos: Any) -> dict[str, Any] | None:
    """Extract normalized valuation metrics for one active position.

    Returns ``None`` if quantity is missing or non-positive (exited position).
    Unpriced or missing cost fields stay ``None`` (never fabricated as ``0.0``).
    """
    qty = _finite_positive(getattr(pos, "quantity", None))
    if qty is None:
        return None

    raw_ticker = str(getattr(pos, "ticker", "") or "").strip()
    if not raw_ticker:
        return None
    ticker = canonical_ticker(raw_ticker)

    buy_price = _finite_positive(getattr(pos, "buy_price", None))
    cost_basis = qty * buy_price if buy_price is not None else None

    last_price = _finite_positive(getattr(pos, "last_price", None))
    stored_mv = _finite_positive(getattr(pos, "market_value", None))

    if last_price is not None:
        unit_price: float | None = last_price
        mv: float | None = qty * last_price
    elif stored_mv is not None:
        mv = stored_mv
        unit_price = stored_mv / qty
    else:
        unit_price = None
        mv = None

    pnl = (mv - cost_basis) if (mv is not None and cost_basis is not None) else None
    sector = _normalize_sector(getattr(pos, "sector", None))

    return {
        "ticker": ticker,
        "quantity": qty,
        "buy_price": buy_price,
        "cost_basis": cost_basis,
        "unit_price": unit_price,
        "market_value": mv,
        "unrealized_pnl": pnl,
        "sector": sector,
    }


def _empty_family_view() -> dict[str, Any]:
    return {
        "portfolio_count": 0,
        "total_positions": 0,
        "unique_ticker_count": 0,
        "overlapping_ticker_count": 0,
        "total_cost_basis": None,
        "total_market_value": None,
        "unrealized_pnl": None,
        "unrealized_pnl_pct": None,
        "unpriced_position_count": 0,
        "valuation_complete": False,
        "portfolios": [],
        "consolidated_holdings": [],
        "overlapping_tickers": [],
        "sector_allocation": [],
    }


async def build_family_consolidated_view(
    db: AsyncSession,
    portfolio_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Aggregate all (or selected) local SQLite portfolios into a unified family view.

    Parameters
    ----------
    db:
        Active SQLAlchemy ``AsyncSession``.
    portfolio_ids:
        Optional list of ``FamilyPortfolio.id`` values to include. When ``None``,
        all local family portfolios are consolidated.

    Returns
    -------
    dict[str, Any]
        Structured family portfolio consolidation with honest ``None`` values
        whenever pricing or cost basis is missing.
    """
    await ensure_family_portfolio_tables(db)

    total_family_rows = int(
        (await db.execute(select(func.count(FamilyPortfolio.id)))).scalar_one() or 0
    )

    selected_id_set = set(portfolio_ids) if portfolio_ids is not None else None

    # Pair each portfolio with its extracted active positions.
    portfolio_bundles: list[tuple[int, str, list[dict[str, Any]]]] = []

    if total_family_rows > 0:
        stmt = (
            select(FamilyPortfolio)
            .options(selectinload(FamilyPortfolio.positions))
            .order_by(FamilyPortfolio.id.asc())
        )
        if selected_id_set is not None:
            if not selected_id_set:
                return _empty_family_view()
            stmt = stmt.where(FamilyPortfolio.id.in_(selected_id_set))

        family_portfolios = list((await db.execute(stmt)).scalars().all())
        for pf in family_portfolios:
            extracted = [
                m
                for m in (_extract_position_metrics(p) for p in (pf.positions or []))
                if m is not None
            ]
            portfolio_bundles.append((int(pf.id), str(pf.name), extracted))
    else:
        # Fallback for single-portfolio FinEngine databases that only populate
        # ``portfolio_positions``: expose it as id=1 ("Primary Portfolio").
        primary_rows = list(
            (
                await db.execute(
                    select(PortfolioPosition).order_by(PortfolioPosition.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if primary_rows and (selected_id_set is None or 1 in selected_id_set):
            extracted = [
                m
                for m in (_extract_position_metrics(p) for p in primary_rows)
                if m is not None
            ]
            if extracted:
                portfolio_bundles.append((1, "Primary Portfolio", extracted))

    if not portfolio_bundles:
        return _empty_family_view()

    # Propagate known per-ticker unit prices across legs of the same canonical
    # ticker so mixed priced/unpriced overlapping holdings stay consistent
    # across portfolios, consolidated_holdings, and sector_allocation.
    priced_legs_acc: dict[str, dict[str, list[float]]] = {}
    for _, _, positions in portfolio_bundles:
        for m in positions:
            unit_px = m["unit_price"]
            if unit_px is None:
                continue
            acc = priced_legs_acc.setdefault(
                m["ticker"],
                {"weighted": [], "qtys": [], "prices": []},
            )
            qty = float(m["quantity"])
            if qty > 0.0:
                acc["weighted"].append(qty * unit_px)
                acc["qtys"].append(qty)
            acc["prices"].append(unit_px)

    known_unit_price: dict[str, float] = {}
    for tkr, acc in priced_legs_acc.items():
        total_qty = math.fsum(acc["qtys"])
        if total_qty > 0.0:
            known_unit_price[tkr] = math.fsum(acc["weighted"]) / total_qty
        elif acc["prices"]:
            known_unit_price[tkr] = math.fsum(acc["prices"]) / float(len(acc["prices"]))

    for _, _, positions in portfolio_bundles:
        for m in positions:
            if m["unit_price"] is None:
                inferred_px = known_unit_price.get(m["ticker"])
                if inferred_px is not None:
                    m["unit_price"] = inferred_px
                    m["market_value"] = m["quantity"] * inferred_px
                    m["unrealized_pnl"] = (
                        m["market_value"] - m["cost_basis"]
                        if m["cost_basis"] is not None
                        else None
                    )

    # First pass: compute per-portfolio rollups and accumulate consolidated tickers.
    portfolio_rows: list[dict[str, Any]] = []
    ticker_acc: dict[str, dict[str, Any]] = {}

    total_positions = 0
    total_unpriced_positions = 0
    family_mv_sum = 0.0
    family_has_mv = False
    family_cost_sum = 0.0
    family_has_cost = False
    family_priced_cost_sum = 0.0
    family_pnl_sum = 0.0
    family_has_pnl = False

    for pf_id, pf_name, positions in portfolio_bundles:
        pos_count = len(positions)
        total_positions += pos_count

        pf_mv_sum = 0.0
        pf_priced_count = 0
        pf_unpriced_count = 0
        pf_cost_sum = 0.0
        pf_cost_count = 0
        pf_priced_cost_sum = 0.0
        pf_pnl_sum = 0.0
        pf_pnl_count = 0

        for m in positions:
            tkr = m["ticker"]
            qty = m["quantity"]
            mv = m["market_value"]
            cost = m["cost_basis"]
            pnl = m["unrealized_pnl"]

            if mv is not None:
                pf_mv_sum += mv
                pf_priced_count += 1
            else:
                pf_unpriced_count += 1
                total_unpriced_positions += 1

            if cost is not None:
                pf_cost_sum += cost
                pf_cost_count += 1

            if pnl is not None:
                pf_pnl_sum += pnl
                pf_pnl_count += 1
                if cost is not None:
                    pf_priced_cost_sum += cost

            bucket = ticker_acc.get(tkr)
            if bucket is None:
                bucket = {
                    "ticker": tkr,
                    "total_quantity": 0.0,
                    "cost_basis_sum": 0.0,
                    "all_legs_have_cost": True,
                    "market_value_sum": 0.0,
                    "all_legs_priced": True,
                    "any_leg_priced": False,
                    "sector": m["sector"],
                    "held_in_portfolios": [],
                }
                ticker_acc[tkr] = bucket

            bucket["total_quantity"] += qty
            if cost is not None:
                bucket["cost_basis_sum"] += cost
            else:
                bucket["all_legs_have_cost"] = False

            if mv is not None:
                bucket["market_value_sum"] += mv
                bucket["any_leg_priced"] = True
            else:
                bucket["all_legs_priced"] = False

            # Prefer a classified sector over "Unclassified" if another leg has it.
            if bucket["sector"] == _UNCLASSIFIED_SECTOR and m["sector"] != _UNCLASSIFIED_SECTOR:
                bucket["sector"] = m["sector"]

            if pf_name not in bucket["held_in_portfolios"]:
                bucket["held_in_portfolios"].append(pf_name)

        pf_total_mv = round(pf_mv_sum, 2) if pf_priced_count > 0 else None
        pf_total_cost = round(pf_cost_sum, 2) if pf_cost_count > 0 else None
        pf_unrealized_pnl = round(pf_pnl_sum, 2) if pf_pnl_count > 0 else None
        pf_unrealized_pnl_pct = (
            round((pf_pnl_sum / pf_priced_cost_sum) * 100.0, 2)
            if (pf_pnl_count > 0 and pf_priced_cost_sum > 0.0)
            else None
        )

        if pf_priced_count > 0:
            family_mv_sum += pf_mv_sum
            family_has_mv = True
        if pf_cost_count > 0:
            family_cost_sum += pf_cost_sum
            family_has_cost = True
        if pf_pnl_count > 0:
            family_pnl_sum += pf_pnl_sum
            family_has_pnl = True
            family_priced_cost_sum += pf_priced_cost_sum

        portfolio_rows.append(
            {
                "id": pf_id,
                "name": pf_name,
                "position_count": pos_count,
                "priced_position_count": pf_priced_count,
                "unpriced_position_count": pf_unpriced_count,
                "total_cost_basis": pf_total_cost,
                "total_market_value": pf_total_mv,
                "unrealized_pnl": pf_unrealized_pnl,
                "unrealized_pnl_pct": pf_unrealized_pnl_pct,
                "weight_in_family_pct": None,  # Populated once family total MV is known.
                "_raw_mv": pf_mv_sum if pf_priced_count > 0 else None,
            }
        )

    # Populate per-portfolio weights in family.
    for row in portfolio_rows:
        raw_mv = row.pop("_raw_mv")
        if family_has_mv and family_mv_sum > 0.0 and raw_mv is not None:
            row["weight_in_family_pct"] = round((raw_mv / family_mv_sum) * 100.0, 4)
        else:
            row["weight_in_family_pct"] = None

    # Build consolidated holdings list.
    consolidated_holdings: list[dict[str, Any]] = []
    sector_acc: dict[str, dict[str, Any]] = {}

    for tkr, bucket in ticker_acc.items():
        qty = bucket["total_quantity"]
        if bucket["all_legs_have_cost"] and qty > 0.0:
            total_cost: float | None = round(bucket["cost_basis_sum"], 2)
            weighted_avg_cost: float | None = round(bucket["cost_basis_sum"] / qty, 4)
        else:
            total_cost = None
            weighted_avg_cost = None

        if bucket["all_legs_priced"] and bucket["any_leg_priced"]:
            raw_mv = bucket["market_value_sum"]
            combined_mv: float | None = round(raw_mv, 2)
            implied_price: float | None = round(raw_mv / qty, 4) if qty > 0.0 else None
            weight_pct: float | None = (
                round((raw_mv / family_mv_sum) * 100.0, 4)
                if (family_has_mv and family_mv_sum > 0.0)
                else None
            )
            holding_pnl: float | None = (
                round(raw_mv - bucket["cost_basis_sum"], 2)
                if bucket["all_legs_have_cost"]
                else None
            )
        else:
            raw_mv = None
            combined_mv = None
            implied_price = None
            weight_pct = None
            holding_pnl = None

        sector_name = bucket["sector"]
        holding_entry = {
            "ticker": tkr,
            "sector": sector_name,
            "total_quantity": round(qty, 6),
            "weighted_avg_cost": weighted_avg_cost,
            "total_cost_basis": total_cost,
            "last_price": implied_price,
            "market_value": combined_mv,
            "unrealized_pnl": holding_pnl,
            "weight_pct": weight_pct,
            "held_in_portfolios": list(bucket["held_in_portfolios"]),
            "portfolio_count": len(bucket["held_in_portfolios"]),
        }
        consolidated_holdings.append(holding_entry)

        sec_bucket = sector_acc.get(sector_name)
        if sec_bucket is None:
            sec_bucket = {
                "sector": sector_name,
                "holding_count": 0,
                "tickers": [],
                "raw_mv": 0.0,
                "has_priced": False,
            }
            sector_acc[sector_name] = sec_bucket
        sec_bucket["holding_count"] += 1
        sec_bucket["tickers"].append(tkr)
        if raw_mv is not None:
            sec_bucket["raw_mv"] += raw_mv
            sec_bucket["has_priced"] = True

    consolidated_holdings.sort(
        key=lambda h: (
            h["weight_pct"] is None,
            -(h["weight_pct"] or 0.0),
            h["ticker"],
        )
    )

    overlapping_tickers = [
        {
            "ticker": h["ticker"],
            "sector": h["sector"],
            "portfolio_count": h["portfolio_count"],
            "held_in_portfolios": h["held_in_portfolios"],
            "total_quantity": h["total_quantity"],
            "market_value": h["market_value"],
            "combined_weight_pct": h["weight_pct"],
        }
        for h in consolidated_holdings
        if h["portfolio_count"] >= 2
    ]

    sector_allocation: list[dict[str, Any]] = []
    for sec_name, sec in sector_acc.items():
        if sec["has_priced"] and family_has_mv and family_mv_sum > 0.0:
            sec_mv: float | None = round(sec["raw_mv"], 2)
            sec_weight: float | None = round((sec["raw_mv"] / family_mv_sum) * 100.0, 4)
        else:
            sec_mv = None
            sec_weight = None
        sector_allocation.append(
            {
                "sector": sec_name,
                "holding_count": sec["holding_count"],
                "tickers": sorted(sec["tickers"]),
                "market_value": sec_mv,
                "weight_pct": sec_weight,
            }
        )
    sector_allocation.sort(
        key=lambda s: (
            s["weight_pct"] is None,
            -(s["weight_pct"] or 0.0),
            s["sector"],
        )
    )

    family_total_cost = round(family_cost_sum, 2) if family_has_cost else None
    family_total_mv = round(family_mv_sum, 2) if family_has_mv else None
    family_unrealized_pnl = round(family_pnl_sum, 2) if family_has_pnl else None
    family_unrealized_pnl_pct = (
        round((family_pnl_sum / family_priced_cost_sum) * 100.0, 4)
        if (family_has_pnl and family_priced_cost_sum > 0.0)
        else None
    )

    return {
        "portfolio_count": len(portfolio_rows),
        "total_positions": total_positions,
        "unique_ticker_count": len(consolidated_holdings),
        "overlapping_ticker_count": len(overlapping_tickers),
        "total_cost_basis": family_total_cost,
        "total_market_value": family_total_mv,
        "unrealized_pnl": family_unrealized_pnl,
        "unrealized_pnl_pct": family_unrealized_pnl_pct,
        "unpriced_position_count": total_unpriced_positions,
        "valuation_complete": total_unpriced_positions == 0 and len(portfolio_rows) > 0,
        "portfolios": portfolio_rows,
        "consolidated_holdings": consolidated_holdings,
        "overlapping_tickers": overlapping_tickers,
        "sector_allocation": sector_allocation,
    }
