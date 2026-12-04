"""Offline tests for corporate filings wire, SQLite alert rules engine, and lake refresh scheduler."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import main as main_module
from app.services.filings_alerts_service import (
    FilingsAlertsService,
    get_filings_alerts_service,
)
from app.services.lake_scheduler import (
    LakeRefreshScheduler,
    get_lake_scheduler,
    is_scheduler_disabled_by_env,
)


# ---- Alert Rules CRUD & Evaluation -----------------------------------------


def test_alert_rules_crud_and_persistence(tmp_path):
    db_file = tmp_path / "alerts.db"
    svc = FilingsAlertsService(db_path=db_file, bfinance_loader=lambda: None)

    assert svc.list_rules() == []

    r1 = svc.create_rule(
        ticker="  tcs.ns ",
        rule_type="price_above",
        threshold=4200.5,
        label="TCS breakout",
    )
    assert r1["id"] == 1
    assert r1["ticker"] == "TCS.NS"
    assert r1["rule_type"] == "price_above"
    assert r1["threshold"] == 4200.5
    assert r1["enabled"] is True
    assert r1["label"] == "TCS breakout"
    assert r1["last_triggered_at"] is None
    assert r1["last_value"] is None

    # Re-open from same SQLite path to verify zero-migration persistence
    svc2 = FilingsAlertsService(db_path=db_file, bfinance_loader=lambda: None)
    assert len(svc2.list_rules()) == 1

    toggled = svc2.toggle_rule(r1["id"], False)
    assert toggled is not None
    assert toggled["enabled"] is False
    assert svc2.list_rules(enabled_only=True) == []
    assert svc2.toggle_rule(99999, True) is None

    assert svc2.delete_rule(r1["id"]) is True
    assert svc2.delete_rule(r1["id"]) is False
    assert svc2.list_rules() == []


def test_alert_rules_evaluate_all_four_types(tmp_path):
    svc = FilingsAlertsService(db_path=tmp_path / "alerts.db", bfinance_loader=lambda: None)

    r_above = svc.create_rule(ticker="RELIANCE.NS", rule_type="price_above", threshold=3000.0)
    r_below = svc.create_rule(ticker="INFY.NS", rule_type="price_below", threshold=1500.0)
    r_dd_pos = svc.create_rule(ticker="HDFCBANK.NS", rule_type="drawdown_pct", threshold=10.0)
    r_dd_neg = svc.create_rule(ticker="ICICIBANK.NS", rule_type="drawdown_pct", threshold=12.0)
    r_pledge = svc.create_rule(ticker="ADANIENT.NS", rule_type="promoter_pledge_gt", threshold=5.0)
    r_disabled = svc.create_rule(
        ticker="RELIANCE.NS",
        rule_type="price_above",
        threshold=100.0,
        enabled=False,
    )

    report = svc.evaluate_rules(
        metrics_by_ticker={
            "RELIANCE.NS": {"price": 3125.0},
            "INFY.NS": {"price": 1450.0},
            "HDFCBANK.NS": {"drawdown_pct": 14.5},
            "ICICIBANK.NS": {"drawdown_pct": -15.0},
            "ADANIENT.NS": {"promoter_pledge_pct": 7.2},
        }
    )

    assert report["evaluated_count"] == 5
    assert report["triggered_count"] == 5
    triggered_ids = {item["rule_id"] for item in report["triggered"]}
    assert triggered_ids == {
        r_above["id"],
        r_below["id"],
        r_dd_pos["id"],
        r_dd_neg["id"],
        r_pledge["id"],
    }
    assert r_disabled["id"] not in triggered_ids

    persisted = svc.get_rule(r_above["id"])
    assert persisted is not None
    assert persisted["last_value"] == 3125.0
    assert persisted["last_triggered_at"] is not None

    # Non-triggering pass updates last_value without triggering
    report2 = svc.evaluate_rules(
        metrics_by_ticker={
            "RELIANCE.NS": {"price": 2900.0},
            "INFY.NS": {"price": 1600.0},
            "HDFCBANK.NS": {"drawdown_pct": 4.0},
            "ICICIBANK.NS": {"drawdown_pct": -3.0},
            "ADANIENT.NS": {"promoter_pledge_pct": 2.0},
        }
    )
    assert report2["triggered_count"] == 0
    assert svc.get_rule(r_above["id"])["last_value"] == 2900.0


def test_alert_rules_reject_nan_inf_and_invalid_inputs(tmp_path):
    svc = FilingsAlertsService(db_path=tmp_path / "alerts.db", bfinance_loader=lambda: None)

    for bad_threshold in (float("nan"), float("inf"), float("-inf"), True, "not-a-num"):
        with pytest.raises(ValueError):
            svc.create_rule(ticker="TCS.NS", rule_type="price_above", threshold=bad_threshold)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        svc.create_rule(ticker="TCS.NS", rule_type="unknown_rule", threshold=100.0)

    with pytest.raises(ValueError):
        svc.create_rule(ticker="   ", rule_type="price_above", threshold=100.0)

    # NaN/Inf in injected metrics must be skipped safely, never crash or leak into JSON
    rule = svc.create_rule(ticker="TCS.NS", rule_type="price_above", threshold=100.0)
    report = svc.evaluate_rules(
        metrics_by_ticker={"TCS.NS": {"price": float("nan")}}
    )
    assert report["triggered_count"] == 0
    assert report["results"][0]["status"] == "skipped_invalid_metric"
    assert report["results"][0]["value"] is None
    assert svc.get_rule(rule["id"])["last_value"] is None
    json.dumps(report, allow_nan=False)


# ---- Corporate Filings & Bulk/Block Deals ----------------------------------


def test_filings_and_deals_offline_fallback(tmp_path):
    svc_none = FilingsAlertsService(db_path=tmp_path / "a.db", bfinance_loader=lambda: None)
    assert svc_none.get_corporate_filings(ticker="TCS.NS", limit=10) == []
    assert svc_none.get_bulk_block_deals(ticker="TCS.NS", limit=10) == []

    class _ExplodingTicker:
        def __init__(self, _ticker: str):
            raise RuntimeError("offline network error")

    class _ExplodingLake:
        def bulk_deals(self, *_args, **_kwargs):
            raise RuntimeError("lake unreachable")

        def block_deals(self, *_args, **_kwargs):
            raise RuntimeError("lake unreachable")

        def deals(self, *_args, **_kwargs):
            raise RuntimeError("lake unreachable")

    fake_bf = SimpleNamespace(
        Ticker=_ExplodingTicker,
        lake=SimpleNamespace(default_lake=lambda: _ExplodingLake()),
    )
    svc_err = FilingsAlertsService(db_path=tmp_path / "b.db", bfinance_loader=lambda: fake_bf)
    assert svc_err.get_corporate_filings(ticker="TCS.NS", limit=10) == []
    assert svc_err.get_bulk_block_deals(ticker="TCS.NS", limit=10) == []


def test_filings_and_deals_scrub_nan_inf_and_timestamps(tmp_path):
    ann_df = pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-11-30"),
                "title": "Board Meeting Outcome",
                "impact_score": float("nan"),
                "price_delta": float("inf"),
            }
        ]
    )
    bulk_df = pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-11-29"),
                "symbol": "TCS.NS",
                "client": "Alpha Fund",
                "price": 4120.0,
                "qty": float("-inf"),
            }
        ]
    )
    block_df = pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-11-28"),
                "symbol": "TCS.NS",
                "client": "Beta Institutional",
                "price": float("nan"),
                "qty": 50000,
            }
        ]
    )

    class _FakeTicker:
        def __init__(self, _ticker: str):
            self.announcements = ann_df

    class _FakeLake:
        def bulk_deals(self, _ticker=None):
            return bulk_df

        def block_deals(self, _ticker=None):
            return block_df

    fake_bf = SimpleNamespace(
        Ticker=_FakeTicker,
        lake=SimpleNamespace(default_lake=lambda: _FakeLake()),
    )
    svc = FilingsAlertsService(db_path=tmp_path / "c.db", bfinance_loader=lambda: fake_bf)

    filings = svc.get_corporate_filings(ticker="TCS.NS", limit=10)
    assert len(filings) == 1
    assert filings[0]["ticker"] == "TCS.NS"
    assert filings[0]["impact_score"] is None
    assert filings[0]["price_delta"] is None
    json.dumps(filings, allow_nan=False)

    deals = svc.get_bulk_block_deals(ticker="TCS.NS", limit=10)
    assert len(deals) == 2
    assert {d["deal_type"] for d in deals} == {"bulk", "block"}
    assert deals[0]["qty"] is None
    assert deals[1]["price"] is None
    json.dumps(deals, allow_nan=False)


# ---- LakeRefreshScheduler --------------------------------------------------


def test_scheduler_disabled_under_pytest_and_env_flag(monkeypatch):
    # PYTEST_CURRENT_TEST is set automatically during pytest execution
    assert is_scheduler_disabled_by_env() is True
    sched = LakeRefreshScheduler(interval_minutes=15)
    assert sched.enabled is False

    # Even if PYTEST_CURRENT_TEST is cleared, FINENGINE_DISABLE_LAKE_SCHEDULER=1 disables it
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("FINENGINE_DISABLE_LAKE_SCHEDULER", "1")
    assert is_scheduler_disabled_by_env() is True
    assert sched.enabled is False


@pytest.mark.asyncio
async def test_scheduler_start_guard_and_refresh_coalescing():
    # Default scheduler refuses to start background loop under pytest
    guarded = LakeRefreshScheduler(interval_minutes=5)
    started = await guarded.start()
    assert started is False
    assert guarded.get_status()["loop_active"] is False

    # Concurrent trigger_refresh calls coalesce into a single execution
    call_count = 0
    gate = asyncio.Event()

    async def slow_refresh(datasets):
        nonlocal call_count
        call_count += 1
        await gate.wait()
        return {
            "lake_ready": True,
            "datasets_refreshed": datasets or ["equities", "deals"],
            "status": "ok",
            "error": None,
        }

    sched = LakeRefreshScheduler(interval_minutes=5, refresh_fn=slow_refresh, enabled=True)
    t1 = asyncio.create_task(sched.trigger_refresh(datasets=["equities"]))
    await asyncio.sleep(0.02)
    assert sched.is_running is True

    t2 = asyncio.create_task(sched.trigger_refresh(datasets=["equities"]))
    await asyncio.sleep(0.02)
    gate.set()

    res1, res2 = await asyncio.gather(t1, t2)
    assert call_count == 1
    assert {res1["coalesced"], res2["coalesced"]} == {False, True}
    assert res1["lake_ready"] is True
    assert res1["last_status"] == "ok"
    assert res1["datasets_refreshed"] == ["equities"]
    assert sched.is_running is False

    # Explicit enabled start/stop lifecycle works cleanly
    assert await sched.start() is True
    assert sched.get_status()["loop_active"] is True
    await sched.stop()
    assert sched.get_status()["loop_active"] is False


@pytest.mark.asyncio
async def test_scheduler_error_handling():
    def failing_hook(_datasets):
        raise RuntimeError("disk full")

    sched = LakeRefreshScheduler(refresh_fn=failing_hook, enabled=False)
    result = await sched.trigger_refresh()
    assert result["last_status"] == "error"
    assert result["lake_ready"] is False
    assert "disk full" in (result["last_error"] or "")
    assert result["is_running"] is False


# ---- FastAPI Router Integration --------------------------------------------


def test_api_routes_end_to_end(tmp_path):
    svc = FilingsAlertsService(db_path=tmp_path / "api_alerts.db", bfinance_loader=lambda: None)
    sched = LakeRefreshScheduler(
        interval_minutes=30,
        refresh_fn=lambda ds: {
            "lake_ready": True,
            "datasets_refreshed": ds or ["filings", "deals"],
            "status": "ok",
            "error": None,
        },
        enabled=False,
    )

    app = main_module.app
    app.dependency_overrides[get_filings_alerts_service] = lambda: svc
    app.dependency_overrides[get_lake_scheduler] = lambda: sched
    try:
        client = TestClient(app)

        # Filings & deals offline fallback
        r_filings = client.get("/api/v1/filings", params={"ticker": "TCS.NS", "limit": 10})
        assert r_filings.status_code == 200
        assert r_filings.json() == {"ticker": "TCS.NS", "count": 0, "items": []}

        r_deals = client.get("/api/v1/filings/deals", params={"ticker": "TCS.NS", "limit": 10})
        assert r_deals.status_code == 200
        assert r_deals.json() == {"ticker": "TCS.NS", "count": 0, "items": []}

        # Alert CRUD + NaN rejection
        r_bad = client.post(
            "/api/v1/alerts",
            content='{"ticker":"TCS.NS","rule_type":"price_above","threshold":NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert r_bad.status_code == 422

        r_create = client.post(
            "/api/v1/alerts",
            json={
                "ticker": "TCS.NS",
                "rule_type": "price_above",
                "threshold": 4000.0,
                "label": "Breakout",
            },
        )
        assert r_create.status_code == 201
        created = r_create.json()
        rule_id = created["id"]

        r_list = client.get("/api/v1/alerts")
        assert r_list.status_code == 200
        assert r_list.json()["count"] == 1

        r_eval = client.post(
            "/api/v1/alerts/evaluate",
            json={"metrics_by_ticker": {"TCS.NS": {"price": 4150.0}}},
        )
        assert r_eval.status_code == 200
        assert r_eval.json()["triggered_count"] == 1

        r_patch = client.patch(f"/api/v1/alerts/{rule_id}", json={"enabled": False})
        assert r_patch.status_code == 200
        assert r_patch.json()["enabled"] is False

        r_del = client.delete(f"/api/v1/alerts/{rule_id}")
        assert r_del.status_code == 200
        assert r_del.json() == {"deleted": True, "id": rule_id}

        assert client.delete(f"/api/v1/alerts/{rule_id}").status_code == 404

        # Lake status & refresh
        r_status = client.get("/api/v1/system/lake/status")
        assert r_status.status_code == 200
        assert r_status.json()["last_status"] == "idle"

        r_refresh = client.post("/api/v1/system/lake/refresh", json={"datasets": ["deals"]})
        assert r_refresh.status_code == 200
        body = r_refresh.json()
        assert body["lake_ready"] is True
        assert body["datasets_refreshed"] == ["deals"]
        assert body["last_status"] == "ok"
    finally:
        app.dependency_overrides.pop(get_filings_alerts_service, None)
        app.dependency_overrides.pop(get_lake_scheduler, None)
