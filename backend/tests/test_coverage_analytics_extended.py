"""
Unit test suite for app.api.analytics helper methods.
"""

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete

from app.models.database import PortfolioPosition
from app.api.analytics import (
    resolve_allocation,
    _q,
    _price_series,
    _assign_price,
    _load_portfolio_allocation,
)


@pytest.mark.api
class TestAnalyticsHelpersAndEdgeCases:
    @pytest.mark.asyncio
    async def test_resolve_allocation_branches(self, test_db: AsyncSession):
        # 1. Explicit tickers param
        tickers, weights = await resolve_allocation("AAPL,MSFT,GOOGL", test_db)
        assert tickers == ["AAPL", "MSFT", "GOOGL"]
        assert round(weights["AAPL"], 4) == round(1.0 / 3.0, 4)

        # 2. Empty tickers param with empty DB -> raises ValueError
        await test_db.execute(delete(PortfolioPosition))
        await test_db.commit()
        with pytest.raises(ValueError, match="No portfolio positions found"):
            await resolve_allocation(None, test_db)

        # 3. Empty tickers param with populated DB
        pos = PortfolioPosition(
            ticker="TCS.NS",
            weight=0.5,
            quantity=10.0,
            buy_price=3000.0,
            last_price=3200.0,
            market_value=32000.0
        )
        test_db.add(pos)
        await test_db.commit()

        tickers_db, weights_db = await resolve_allocation(None, test_db)
        assert "TCS.NS" in tickers_db
        assert weights_db["TCS.NS"] == 1.0

        # Clean up
        await test_db.execute(delete(PortfolioPosition))
        await test_db.commit()

    def test_q_metric_guard(self):
        # Standard function
        assert _q(lambda x: x + 1.0, 2.5) == 3.5

        # Numpy item function
        assert _q(lambda: np.float64(4.12345678)) == 4.123457

        # Exception raising function
        def raise_err():
            raise RuntimeError("Unavailable")
        assert _q(raise_err) is None

        # Non-finite results must not reach JSONResponse (allow_nan=False)
        assert _q(lambda: float("nan")) is None
        assert _q(lambda: float("inf")) is None

    def test_price_series_extraction(self):
        # None or empty
        assert _price_series(None) is None
        assert _price_series(pd.DataFrame()) is None

        # Missing price column
        assert _price_series(pd.DataFrame({"Volume": [100]})) is None

        # Date column present
        dates = ["2025-01-01", "2025-01-02"]
        df_date = pd.DataFrame({"date": dates, "adj_close": [100.0, 105.0]})
        s_date = _price_series(df_date)
        assert s_date is not None
        assert len(s_date) == 2

        # DatetimeIndex
        df_idx = pd.DataFrame({"close": [100.0, 105.0]}, index=pd.to_datetime(dates))
        s_idx = _price_series(df_idx)
        assert s_idx is not None
        assert len(s_idx) == 2

        # RangeIndex fallback
        df_range = pd.DataFrame({"close": [100.0, 105.0]})
        s_range = _price_series(df_range)
        assert s_range is not None

        # _assign_price helper
        store = {}
        _assign_price(store, "TEST", df_date)
        assert "TEST" in store

    @pytest.mark.asyncio
    async def test_load_portfolio_allocation_branches(self, test_db: AsyncSession):
        # Empty DB
        await test_db.execute(delete(PortfolioPosition))
        await test_db.commit()
        assert await _load_portfolio_allocation(test_db) is None

        # DB with market values > 0
        pos1 = PortfolioPosition(ticker="A", quantity=10, last_price=100, market_value=1000, weight=0.0)
        pos2 = PortfolioPosition(ticker="B", quantity=10, last_price=100, market_value=1000, weight=0.0)
        test_db.add_all([pos1, pos2])
        await test_db.commit()

        alloc = await _load_portfolio_allocation(test_db)
        assert alloc["A"] == 0.5
        assert alloc["B"] == 0.5

        # Clean up
        await test_db.execute(delete(PortfolioPosition))
        await test_db.commit()

        # DB with market_value 0 but weight > 0
        pos3 = PortfolioPosition(ticker="C", quantity=0, last_price=0, market_value=0, weight=0.6)
        pos4 = PortfolioPosition(ticker="D", quantity=0, last_price=0, market_value=0, weight=0.4)
        test_db.add_all([pos3, pos4])
        await test_db.commit()

        alloc2 = await _load_portfolio_allocation(test_db)
        assert alloc2["C"] == 0.6
        assert alloc2["D"] == 0.4

        # Clean up
        await test_db.execute(delete(PortfolioPosition))
        await test_db.commit()

        # DB with all zeros -> no active allocation
        pos5 = PortfolioPosition(ticker="E", quantity=0, last_price=0, market_value=0, weight=0.0)
        pos6 = PortfolioPosition(ticker="F", quantity=0, last_price=0, market_value=0, weight=0.0)
        test_db.add_all([pos5, pos6])
        await test_db.commit()

        alloc3 = await _load_portfolio_allocation(test_db)
        assert alloc3 == {}

        # Clean up
        await test_db.execute(delete(PortfolioPosition))
        await test_db.commit()

