"""FastAPI router for corporate filings wire, local alert rules, lake scheduler, backups, and broker WS status."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.services.broker_ws_adapter import get_broker_ws_status
from app.services.filings_alerts_service import (
    FilingsAlertsService,
    get_filings_alerts_service,
)
from app.services.lake_scheduler import LakeRefreshScheduler, get_lake_scheduler
from app.services.sqlite_backup_service import (
    SQLiteBackupService,
    get_sqlite_backup_service,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter()


class AlertRuleCreateRequest(BaseModel):
    ticker: str = Field(..., min_length=1, max_length=32)
    rule_type: str = Field(..., min_length=1, max_length=32)
    threshold: float = Field(..., allow_inf_nan=False)
    enabled: bool = Field(default=True)
    label: Optional[str] = Field(default=None, max_length=160)


class AlertRuleToggleRequest(BaseModel):
    enabled: bool


class AlertEvaluateRequest(BaseModel):
    metrics_by_ticker: Optional[Dict[str, Dict[str, Any]]] = None


class LakeRefreshRequest(BaseModel):
    datasets: Optional[List[str]] = None


class BackupRunRequest(BaseModel):
    label: Optional[str] = Field(default=None, max_length=64)


# ---- Corporate Filings & Bulk/Block Deals ----------------------------------


_FILING_KEY_FALLBACKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("filing_timestamp", ("filing_timestamp", "FilingTimestamp", "date", "Date", "timestamp")),
    ("company_name", ("company_name", "CompanyName", "company", "Company")),
    ("scrip_code", ("scrip_code", "ScripCode", "scrip", "symbol")),
    ("headline", ("headline", "Headline", "title", "Title", "subject")),
    ("category", ("category", "Category")),
    ("document_type", ("document_type", "DocumentType", "doc_type", "type")),
    ("pdf_url", ("pdf_url", "PDFUrl", "pdfUrl", "url", "URL")),
    ("news_id", ("news_id", "NewsId", "newsId", "id", "ID")),
)


def _normalize_filing_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of a filing row with canonical lowercase keys populated.

    Preserves all original PascalCase/BSE keys intact for backward compatibility.
    """
    normalized: Dict[str, Any] = dict(item)
    for canonical_key, candidates in _FILING_KEY_FALLBACKS:
        resolved: Any = None
        for key in candidates:
            if key not in normalized:
                continue
            val = normalized[key]
            if val is None:
                continue
            if isinstance(val, str) and not val.strip():
                continue
            resolved = val
            break
        normalized[canonical_key] = resolved
    return normalized


@router.get("/filings")
async def list_corporate_filings(
    ticker: Optional[str] = Query(default=None, description="Optional stock ticker filter"),
    limit: int = Query(default=50, ge=1, le=500, description="Max filings to return"),
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """Return corporate filings/announcements from local bfinance wire with offline fallback."""
    items = await service.get_corporate_filings_async(ticker=ticker, limit=limit)
    normalized_items = [
        _normalize_filing_item(item) if isinstance(item, dict) else item
        for item in items
    ]
    return {
        "ticker": ticker.strip().upper() if ticker and ticker.strip() else None,
        "count": len(normalized_items),
        "items": normalized_items,
    }


@router.get("/filings/deals")
async def list_bulk_block_deals(
    ticker: Optional[str] = Query(default=None, description="Optional stock ticker filter"),
    limit: int = Query(default=50, ge=1, le=500, description="Max deals to return"),
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """Return bulk and block deals from local bfinance lake with offline fallback."""
    items = await service.get_bulk_block_deals_async(ticker=ticker, limit=limit)
    return {
        "ticker": ticker.strip().upper() if ticker and ticker.strip() else None,
        "count": len(items),
        "items": items,
    }


# ---- Local SQLite Alert Rules ----------------------------------------------


@router.get("/alerts")
async def list_alert_rules(
    ticker: Optional[str] = Query(default=None, description="Optional ticker filter"),
    enabled_only: bool = Query(default=False, description="Return only enabled rules"),
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """List local alert rules stored in SQLite."""
    rules = await asyncio.to_thread(
        service.list_rules, ticker=ticker, enabled_only=enabled_only
    )
    return {
        "count": len(rules),
        "rules": rules,
    }


@router.post("/alerts", status_code=status.HTTP_201_CREATED)
async def create_alert_rule(
    payload: AlertRuleCreateRequest,
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """Create a new local alert rule."""
    try:
        return await asyncio.to_thread(
            service.create_rule,
            ticker=payload.ticker,
            rule_type=payload.rule_type,
            threshold=payload.threshold,
            enabled=payload.enabled,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/alerts/{rule_id}")
async def toggle_alert_rule(
    rule_id: int,
    payload: AlertRuleToggleRequest,
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """Enable or disable an existing local alert rule."""
    updated = await asyncio.to_thread(service.toggle_rule, rule_id, payload.enabled)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")
    return updated


@router.delete("/alerts/{rule_id}")
async def delete_alert_rule(
    rule_id: int,
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """Delete a local alert rule by ID."""
    deleted = await asyncio.to_thread(service.delete_rule, rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")
    return {"deleted": True, "id": rule_id}


@router.post("/alerts/evaluate")
async def evaluate_alert_rules(
    payload: Optional[AlertEvaluateRequest] = Body(default=None),
    service: FilingsAlertsService = Depends(get_filings_alerts_service),
) -> Dict[str, Any]:
    """Evaluate all enabled alert rules against injected or live metrics."""
    metrics = payload.metrics_by_ticker if payload is not None else None
    return await service.evaluate_rules_async(metrics_by_ticker=metrics)


# ---- Local Data-Lake Scheduler ---------------------------------------------


@router.get("/system/lake/status")
async def get_lake_status(
    scheduler: LakeRefreshScheduler = Depends(get_lake_scheduler),
) -> Dict[str, Any]:
    """Return current status of the in-process local data-lake refresh scheduler."""
    return scheduler.get_status()


@router.post("/system/lake/refresh")
async def trigger_lake_refresh(
    payload: Optional[LakeRefreshRequest] = Body(default=None),
    scheduler: LakeRefreshScheduler = Depends(get_lake_scheduler),
) -> Dict[str, Any]:
    """Trigger an on-demand non-blocking lake refresh (coalesces concurrent triggers)."""
    datasets = payload.datasets if payload is not None else None
    return await scheduler.trigger_refresh(datasets=datasets)


# ---- Local SQLite Backup Management ----------------------------------------


@router.get("/system/backups")
async def list_sqlite_backups(
    backup_service: SQLiteBackupService = Depends(get_sqlite_backup_service),
) -> Dict[str, Any]:
    """List verified local SQLite backup snapshots sorted newest-first."""
    snapshots = await asyncio.to_thread(backup_service.list_backup_metadata)
    return {
        "backup_dir": str(backup_service.backup_dir),
        "max_backups": backup_service.max_backups,
        "count": len(snapshots),
        "backups": snapshots,
    }


@router.post("/system/backups/run")
async def run_sqlite_backup(
    payload: Optional[BackupRunRequest] = Body(default=None),
    backup_service: SQLiteBackupService = Depends(get_sqlite_backup_service),
) -> Dict[str, Any]:
    """Trigger a WAL-safe online SQLite backup with integrity verification and rotation."""
    label = payload.label if payload is not None else None
    try:
        created = await asyncio.to_thread(backup_service.create_backup, label=label)
        st = created.stat()
        retained = await asyncio.to_thread(backup_service.list_backups)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, sqlite3.DatabaseError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "status": "ok",
        "filename": created.name,
        "size_bytes": int(st.st_size),
        "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
        "integrity_ok": True,
        "retained_count": len(retained),
        "max_backups": backup_service.max_backups,
    }


# ---- Broker WebSocket Status -----------------------------------------------


@router.get("/system/broker-ws/status")
async def broker_ws_status() -> Dict[str, Any]:
    """Return configured broker WebSocket provider, enabled state, and supported modes."""
    return get_broker_ws_status()
