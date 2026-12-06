"""Regression tests for Track A accuracy & usability fixes:
- POST /api/v1/portfolio/seed-demo (1-click Indian large-cap demo portfolio)
- Optional weight auto-derivation on POST /api/v1/portfolio/bulk_add
- OptimizeRequest `method` alias and `min_volatility` -> `min_vol` normalization
"""

import pytest
from httpx import AsyncClient

from app.api.analytics import OptimizeRequest
from app.models.schemas import BulkAddRequest


def test_optimize_request_accepts_method_alias_and_normalizes_min_volatility():
    req_alias = OptimizeRequest(method="min_volatility")
    assert req_alias.method == "min_vol"

    req_strat = OptimizeRequest(strategy="Minimum_Volatility")
    assert req_strat.strategy == "min_vol"

    req_hrp = OptimizeRequest(method="hierarchical_risk_parity")
    assert req_hrp.method == "hrp"


def test_bulk_add_request_allows_omitted_weight():
    req = BulkAddRequest(
        positions=[
            {"ticker": "RELIANCE.NS", "quantity": 100, "buy_price": 1200.0},
            {"ticker": "TCS.NS", "quantity": 50, "buy_price": 3600.0},
        ]
    )
    assert req.positions[0].weight is None
    assert req.positions[1].weight is None


@pytest.mark.asyncio
async def test_seed_demo_portfolio_is_idempotent_and_populates_positions_and_txns(
    async_client: AsyncClient, test_db
):
    r1 = await async_client.post("/api/v1/portfolio/seed-demo")
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["status"] == "seeded"
    assert body1["positions_added"] == 5
    assert body1["transactions_added"] == 7

    # Second call without replace=true must be a safe no-op
    r2 = await async_client.post("/api/v1/portfolio/seed-demo")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["status"] == "already_populated"
    assert body2["positions_added"] == 0

    # With replace=true it cleanly resets to the 5 demo positions + 7 transactions
    r3 = await async_client.post("/api/v1/portfolio/seed-demo?replace=true")
    assert r3.status_code == 200
    body3 = r3.json()
    assert body3["status"] == "seeded"
    assert body3["positions_added"] == 5
    assert body3["transactions_added"] == 7

    # Tax report should immediately compute Indian LTCG + STCG on FY2026-27
    tax = await async_client.get("/api/v1/portfolio/portfolios/1/tax-report?financial_year=2026-27")
    assert tax.status_code == 200, tax.text
    summary = tax.json()["summary"]
    assert summary["ltcg_net"] == 7125.0
    assert summary["taxable_ltcg"] == 0.0
    assert summary["stcg_net"] == 5480.0
    assert summary["estimated_stcg_tax"] == 1096.0
