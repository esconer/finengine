"""
SQLAlchemy ORM models for the FIFO Transaction & Tax-Lot Ledger subsystem.

Additive tables inheriting from ``app.models.database.Base``:
- ``portfolio_transactions``: immutable event log of buys, sells, dividends,
  corporate actions (splits/bonuses), fees, taxes, and opening balances.
- ``tax_lots``: FIFO inventory lots derived from BUY / OPENING_BALANCE events.
- ``realized_lot_disposals``: FIFO lot-level disposal records with Indian
  STCG/LTCG classification (<= 365 days = STCG, > 365 days = LTCG).
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.models.database import Base

TXN_TYPES = (
    "BUY",
    "SELL",
    "DIVIDEND",
    "SPLIT",
    "BONUS",
    "FEE",
    "TAX",
    "OPENING_BALANCE",
)

SUPPORTED_LEDGER_CURRENCIES = ("INR", "USD")
LOT_STATUSES = ("OPEN", "PARTIAL", "CLOSED")
TERM_CLASSES = ("STCG", "LTCG")

_MAX_IEEE754 = "1.7976931348623157e308"


class PortfolioTransaction(Base):
    """Canonical transaction ledger entry for portfolio holdings."""

    __tablename__ = "portfolio_transactions"

    id = Column(Integer, primary_key=True, index=True)
    ticker = Column(String(20, collation="NOCASE"), nullable=False, index=True)
    position_id = Column(
        Integer,
        ForeignKey("portfolio_positions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    txn_type = Column(String(20), nullable=False, index=True)
    trade_date = Column(DateTime, nullable=False, index=True)
    trade_sequence = Column(Integer, default=0, nullable=False)
    quantity = Column(Float, default=0.0, nullable=False)
    price = Column(Float, default=0.0, nullable=False)
    fees = Column(Float, default=0.0, nullable=False)
    taxes = Column(Float, default=0.0, nullable=False)
    currency = Column(String(10), default="INR", nullable=False)
    fx_rate_to_base = Column(Float, nullable=True)
    split_ratio = Column(Float, nullable=True)
    source = Column(String(32), default="manual", nullable=False)
    idempotency_key = Column(String(64), unique=True, nullable=True, index=True)
    notes = Column(String(250), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    tax_lot = relationship(
        "TaxLot",
        back_populates="buy_transaction",
        uselist=False,
        cascade="all, delete-orphan",
    )
    disposals = relationship(
        "RealizedLotDisposal",
        back_populates="sell_transaction",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "txn_type IN ('BUY','SELL','DIVIDEND','SPLIT','BONUS','FEE','TAX','OPENING_BALANCE')",
            name="ck_portfolio_transactions_txn_type",
        ),
        CheckConstraint(
            "currency IN ('INR','USD')",
            name="ck_portfolio_transactions_currency",
        ),
        CheckConstraint(
            f"quantity >= 0 AND quantity <= {_MAX_IEEE754}",
            name="ck_portfolio_transactions_quantity",
        ),
        CheckConstraint(
            f"price >= 0 AND price <= {_MAX_IEEE754}",
            name="ck_portfolio_transactions_price",
        ),
        CheckConstraint(
            f"fees >= 0 AND fees <= {_MAX_IEEE754}",
            name="ck_portfolio_transactions_fees",
        ),
        CheckConstraint(
            f"taxes >= 0 AND taxes <= {_MAX_IEEE754}",
            name="ck_portfolio_transactions_taxes",
        ),
        CheckConstraint(
            f"fx_rate_to_base IS NULL OR (fx_rate_to_base > 0 AND fx_rate_to_base <= {_MAX_IEEE754})",
            name="ck_portfolio_transactions_fx_rate",
        ),
        CheckConstraint(
            f"split_ratio IS NULL OR (split_ratio > 0 AND split_ratio <= {_MAX_IEEE754})",
            name="ck_portfolio_transactions_split_ratio",
        ),
        Index(
            "ix_portfolio_transactions_ticker_date_seq",
            "ticker",
            "trade_date",
            "trade_sequence",
        ),
        Index(
            "ix_portfolio_transactions_position_date",
            "position_id",
            "trade_date",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<PortfolioTransaction(id={self.id}, ticker='{self.ticker}', "
            f"txn_type='{self.txn_type}', qty={self.quantity}, price={self.price})>"
        )


class TaxLot(Base):
    """FIFO tax lot created by a BUY or OPENING_BALANCE transaction."""

    __tablename__ = "tax_lots"

    id = Column(Integer, primary_key=True, index=True)
    ticker = Column(String(20, collation="NOCASE"), nullable=False, index=True)
    buy_transaction_id = Column(
        Integer,
        ForeignKey("portfolio_transactions.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    acquired_date = Column(DateTime, nullable=False, index=True)
    original_quantity = Column(Float, nullable=False)
    remaining_quantity = Column(Float, nullable=False)
    unit_cost = Column(Float, nullable=False)
    unit_cost_net = Column(Float, nullable=False)
    currency = Column(String(10), default="INR", nullable=False)
    status = Column(String(16), default="OPEN", nullable=False, index=True)

    # Relationships
    buy_transaction = relationship("PortfolioTransaction", back_populates="tax_lot")
    disposals = relationship(
        "RealizedLotDisposal",
        back_populates="tax_lot",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('OPEN','PARTIAL','CLOSED')",
            name="ck_tax_lots_status",
        ),
        CheckConstraint(
            "currency IN ('INR','USD')",
            name="ck_tax_lots_currency",
        ),
        CheckConstraint(
            f"original_quantity >= 0 AND original_quantity <= {_MAX_IEEE754}",
            name="ck_tax_lots_original_quantity",
        ),
        CheckConstraint(
            f"remaining_quantity >= 0 AND remaining_quantity <= {_MAX_IEEE754}",
            name="ck_tax_lots_remaining_quantity",
        ),
        CheckConstraint(
            f"unit_cost >= 0 AND unit_cost <= {_MAX_IEEE754}",
            name="ck_tax_lots_unit_cost",
        ),
        CheckConstraint(
            f"unit_cost_net >= 0 AND unit_cost_net <= {_MAX_IEEE754}",
            name="ck_tax_lots_unit_cost_net",
        ),
        Index("ix_tax_lots_ticker_status_acquired", "ticker", "status", "acquired_date"),
    )

    def __repr__(self) -> str:
        return (
            f"<TaxLot(id={self.id}, ticker='{self.ticker}', "
            f"rem={self.remaining_quantity}/{self.original_quantity}, status='{self.status}')>"
        )


class RealizedLotDisposal(Base):
    """FIFO lot disposal produced when a SELL consumes an open TaxLot."""

    __tablename__ = "realized_lot_disposals"

    id = Column(Integer, primary_key=True, index=True)
    sell_transaction_id = Column(
        Integer,
        ForeignKey("portfolio_transactions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tax_lot_id = Column(
        Integer,
        ForeignKey("tax_lots.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ticker = Column(String(20, collation="NOCASE"), nullable=False, index=True)
    disposal_date = Column(DateTime, nullable=False, index=True)
    quantity_disposed = Column(Float, nullable=False)
    cost_basis_unit = Column(Float, nullable=False)
    proceeds_unit = Column(Float, nullable=False)
    allocated_fees = Column(Float, default=0.0, nullable=False)
    realized_pnl_gross = Column(Float, nullable=False)
    realized_pnl_net = Column(Float, nullable=False)
    holding_period_days = Column(Integer, nullable=False)
    term_class = Column(String(8), nullable=False, index=True)
    currency = Column(String(10), default="INR", nullable=False)

    # Relationships
    sell_transaction = relationship("PortfolioTransaction", back_populates="disposals")
    tax_lot = relationship("TaxLot", back_populates="disposals")

    __table_args__ = (
        CheckConstraint(
            "term_class IN ('STCG','LTCG')",
            name="ck_realized_lot_disposals_term_class",
        ),
        CheckConstraint(
            "currency IN ('INR','USD')",
            name="ck_realized_lot_disposals_currency",
        ),
        CheckConstraint(
            f"quantity_disposed > 0 AND quantity_disposed <= {_MAX_IEEE754}",
            name="ck_realized_lot_disposals_quantity_disposed",
        ),
        CheckConstraint(
            "holding_period_days >= 0",
            name="ck_realized_lot_disposals_holding_period_days",
        ),
        Index(
            "ix_realized_lot_disposals_ticker_date",
            "ticker",
            "disposal_date",
        ),
        Index(
            "ix_realized_lot_disposals_term_date",
            "term_class",
            "disposal_date",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<RealizedLotDisposal(id={self.id}, ticker='{self.ticker}', "
            f"qty={self.quantity_disposed}, net_pnl={self.realized_pnl_net}, term='{self.term_class}')>"
        )
