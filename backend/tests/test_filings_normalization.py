"""Tests for corporate filings key normalization and demo portfolio history bootstrap (T-03)."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import main as main_module
from app.api import filings_alerts as filings_api
from app.api import portfolio as portfolio_api
from app.services.filings_alerts_service import get_filings_alerts_service


CANONICAL_FILING_KEYS = (
    "filing_timestamp",
    "company_name",
    "scrip_code",
    "headline",
    "category",
    "document_type",
    "pdf_url",
    "news_id",
)


def test_normalize_filing_item_maps_pascalcase_and_preserves_originals():
    raw = {
        "FilingTimestamp": "2026-12-29T10:15:00+05:30",
        "CompanyName": "Tata Consultancy Services Limited",
        "ScripCode": "532540",
        "Headline": "Outcome of Board Meeting",
        "Category": "Board Meeting",
        "DocumentType": "PDF",
        "PDFUrl": "https://www.bseindia.com/xml-data/corpfiling/AttachLive/example.pdf",
        "NewsId": "news-12345",
        "ticker": "TCS.NS",
        "extra_field": 42,
    }
    raw_snapshot = dict(raw)

    normalized = filings_api._normalize_filing_item(raw)

    # Original input must not be mutated
    assert raw == raw_snapshot

    # Canonical lowercase keys populated
    assert normalized["filing_timestamp"] == "2026-12-29T10:15:00+05:30"
    assert normalized["company_name"] == "Tata Consultancy Services Limited"
    assert normalized["scrip_code"] == "532540"
    assert normalized["headline"] == "Outcome of Board Meeting"
    assert normalized["category"] == "Board Meeting"
    assert normalized["document_type"] == "PDF"
    assert normalized["pdf_url"] == "https://www.bseindia.com/xml-data/corpfiling/AttachLive/example.pdf"
    assert normalized["news_id"] == "news-12345"

    # Original PascalCase & extra keys preserved for backward compatibility
    for key, val in raw_snapshot.items():
        assert normalized[key] == val


def test_normalize_filing_item_prefers_existing_canonical_and_handles_missing():
    raw = {
        "headline": "Canonical Headline",
        "Headline": "PascalCase Headline",
        "CompanyName": "  ",
        "ScripCode": None,
    }
    normalized = filings_api._normalize_filing_item(raw)

    assert normalized["headline"] == "Canonical Headline"
    assert normalized["Headline"] == "PascalCase Headline"
    assert normalized["company_name"] is None
    assert normalized["scrip_code"] is None
    for key in CANONICAL_FILING_KEYS:
        assert key in normalized


def test_list_corporate_filings_endpoint_returns_normalized_and_original_keys():
    sample_row = {
        "FilingTimestamp": "2026-12-30T09:00:00Z",
        "CompanyName": "Reliance Industries Ltd",
        "ScripCode": "500325",
        "Headline": "Quarterly Earnings Release",
        "Category": "Result",
        "DocumentType": "Announcement",
        "PDFUrl": "https://example.com/ril.pdf",
        "NewsId": "ril-99",
    }

    class _StubFilingsService:
        async def get_corporate_filings_async(self, ticker=None, limit=50):
            return [dict(sample_row)]

    main_module.app.dependency_overrides[get_filings_alerts_service] = lambda: _StubFilingsService()
    try:
        client = TestClient(main_module.app)
        resp = client.get("/api/v1/filings?ticker=RELIANCE.NS&limit=10")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["count"] == 1
        item = body["items"][0]
        assert item["filing_timestamp"] == "2026-12-30T09:00:00Z"
        assert item["company_name"] == "Reliance Industries Ltd"
        assert item["scrip_code"] == "500325"
        assert item["headline"] == "Quarterly Earnings Release"
        assert item["category"] == "Result"
        assert item["document_type"] == "Announcement"
        assert item["pdf_url"] == "https://example.com/ril.pdf"
        assert item["news_id"] == "ril-99"
        # Backward compatibility
        for key, val in sample_row.items():
            assert item[key] == val
    finally:
        main_module.app.dependency_overrides.pop(get_filings_alerts_service, None)


@pytest.mark.asyncio
async def test_seed_demo_portfolio_bootstraps_history_for_demo_tickers_and_benchmark(
    async_client, test_db, monkeypatch
):
    captured_calls = []
    sample_df = pd.DataFrame(
        {"Close": [100.0, 101.5]},
        index=pd.date_range("2026-01-01", periods=2, freq="B"),
    )

    fake_service = MagicMock()

    async def _fake_fetch(ticker: str, start: str, end: str, *args, **kwargs):
        captured_calls.append((ticker, start, end))
        return sample_df

    fake_service.fetch_historical_data = AsyncMock(side_effect=_fake_fetch)

    class _FakeGlobalDataService:
        def __init__(self, _db):
            pass

        def get_service(self):
            return fake_service

    monkeypatch.setattr(portfolio_api, "GlobalDataService", _FakeGlobalDataService)

    resp = await async_client.post("/api/v1/portfolio/seed-demo?replace=true")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["status"] == "seeded"
    assert body["positions_added"] == 5
    assert body["transactions_added"] == 7
    assert body["history_warmed"] is True
    assert body["history_bootstrap"]["warmed"] is True
    assert body["history_bootstrap"]["tickers_requested"] == 6
    assert body["history_bootstrap"]["tickers_warmed"] == 6

    called_tickers = {c[0] for c in captured_calls}
    expected_tickers = {p["ticker"] for p in portfolio_api._DEMO_INDIAN_POSITIONS} | {"^NSEI"}
    assert called_tickers == expected_tickers

    # Verify lookback spans >= 365 calendar days (~400d / >=252 trading days)
    for _ticker, start_str, end_str in captured_calls:
        delta_days = (date.fromisoformat(end_str) - date.fromisoformat(start_str)).days
        assert delta_days >= 365


@pytest.mark.asyncio
async def test_seed_demo_portfolio_handles_history_fetch_failure_and_timeout_gracefully(
    async_client, test_db, monkeypatch
):
    fake_service = MagicMock()
    fake_service.fetch_historical_data = AsyncMock(side_effect=RuntimeError("offline provider"))

    class _FakeGlobalDataService:
        def __init__(self, _db):
            pass

        def get_service(self):
            return fake_service

    monkeypatch.setattr(portfolio_api, "GlobalDataService", _FakeGlobalDataService)

    resp = await async_client.post("/api/v1/portfolio/seed-demo?replace=true")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "seeded"
    assert body["positions_added"] == 5
    assert body["transactions_added"] == 7
    assert body["history_warmed"] is False
    assert body["history_bootstrap"]["tickers_warmed"] == 0

    # Timeout case must also succeed cleanly without hanging
    async def _slow_fetch(*_args, **_kwargs):
        await asyncio.sleep(5.0)
        return None

    fake_service.fetch_historical_data = AsyncMock(side_effect=_slow_fetch)
    monkeypatch.setattr(portfolio_api, "_DEMO_HISTORY_BOOTSTRAP_TIMEOUT_S", 0.05)

    resp_timeout = await async_client.post("/api/v1/portfolio/seed-demo?replace=true")
    assert resp_timeout.status_code == 200, resp_timeout.text
    body_timeout = resp_timeout.json()
    assert body_timeout["status"] == "seeded"
    assert body_timeout["history_warmed"] is False
