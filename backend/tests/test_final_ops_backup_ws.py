"""
Offline tests for FINAL-OPS-BACKUP-WS:
- SQLite backup API endpoints (GET /api/v1/system/backups, POST /api/v1/system/backups/run)
- Daily SQLite backup scheduler + FastAPI lifespan guard (PYTEST_CURRENT_TEST / FINENGINE_DISABLE_LAKE_SCHEDULER)
- Zerodha Kite big-endian binary decoder (8B LTP, 44B quote, 184B full with OI & depth)
- Upstox V3 zero-dependency protobuf wire-type decoder + UTF-8 JSON fallback
- Broker WebSocket status API (GET /api/v1/system/broker-ws/status)
- Edge-case bug hunt regressions (truncated frames, NaN/Inf doubles, missing DB, URI paths)
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import struct
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as main_module
from app.services.broker_ws_adapter import (
    KiteTickAdapter,
    MockTickAdapter,
    UpstoxTickAdapter,
    decode_kite_binary_packet,
    decode_upstox_protobuf_frame,
    get_broker_ws_status,
)
from app.services.sqlite_backup_service import (
    DailySQLiteBackupScheduler,
    SQLiteBackupService,
    get_sqlite_backup_service,
    is_backup_scheduler_disabled_by_env,
)


# ---------------------------------------------------------------------------
# Protobuf wire-encoding test helpers (zero-dependency)
# ---------------------------------------------------------------------------


def _pb_varint(val: int) -> bytes:
    out = bytearray()
    v = int(val)
    while True:
        byte = v & 0x7F
        v >>= 7
        if v:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _pb_field_varint(field_num: int, val: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def _pb_field_double(field_num: int, val: float) -> bytes:
    return _pb_varint((field_num << 3) | 1) + struct.pack("<d", val)


def _pb_field_bytes(field_num: int, data: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


def _build_upstox_full_feed_response(
    instrument_key: str,
    *,
    ltp: float,
    ltt_ms: int,
    volume: int,
    bid: float,
    ask: float,
    oi: float,
    current_ts_ms: int = 1733389200000,
) -> bytes:
    ltpc = _pb_field_double(1, ltp) + _pb_field_varint(2, ltt_ms)
    quote = (
        _pb_field_varint(1, 500)
        + _pb_field_double(2, bid)
        + _pb_field_varint(3, 400)
        + _pb_field_double(4, ask)
    )
    market_level = _pb_field_bytes(1, quote)
    market_ff = (
        _pb_field_bytes(1, ltpc)
        + _pb_field_bytes(2, market_level)
        + _pb_field_varint(6, volume)
        + _pb_field_double(7, oi)
    )
    full_feed = _pb_field_bytes(1, market_ff)
    feed = _pb_field_bytes(2, full_feed)
    map_entry = _pb_field_bytes(1, instrument_key.encode("utf-8")) + _pb_field_bytes(2, feed)
    return (
        _pb_field_varint(1, 1)  # type = live_feed
        + _pb_field_bytes(2, map_entry)
        + _pb_field_varint(3, current_ts_ms)
    )


# ---------------------------------------------------------------------------
# Kite binary packet test helpers
# ---------------------------------------------------------------------------


def _build_kite_frame(packets: list[bytes]) -> bytes:
    parts = [struct.pack(">H", len(packets))]
    for pkt in packets:
        parts.append(struct.pack(">H", len(pkt)))
        parts.append(pkt)
    return b"".join(parts)


def _build_kite_ltp_packet(token: int, ltp_paise: int) -> bytes:
    return struct.pack(">II", token, ltp_paise)


def _build_kite_quote_packet(token: int, ltp_paise: int, volume: int) -> bytes:
    # 11 unsigned 32-bit ints (44 bytes)
    return struct.pack(
        ">11I",
        token,
        ltp_paise,
        25,  # last_traded_quantity
        ltp_paise,  # average_traded_price
        volume,
        5000,  # total_buy_quantity
        4500,  # total_sell_quantity
        ltp_paise - 100,  # open
        ltp_paise + 200,  # high
        ltp_paise - 150,  # low
        ltp_paise - 50,  # close
    )


def _build_kite_full_packet(
    token: int,
    ltp_paise: int,
    volume: int,
    oi: int,
    bid_paise: int,
    ask_paise: int,
    exch_ts: int,
) -> bytes:
    quote_part = _build_kite_quote_packet(token, ltp_paise, volume)
    ext_part = struct.pack(">IIIII", exch_ts - 1, oi, oi + 100, max(0, oi - 100), exch_ts)
    # 5 buy depth entries (60B) + 5 sell depth entries (60B)
    buy_top = struct.pack(">IIH2x", 100, bid_paise, 3)
    buy_rest = b"\x00" * (12 * 4)
    sell_top = struct.pack(">IIH2x", 120, ask_paise, 4)
    sell_rest = b"\x00" * (12 * 4)
    full = quote_part + ext_part + buy_top + buy_rest + sell_top + sell_rest
    assert len(full) == 184
    return full


# ---------------------------------------------------------------------------
# 1. SQLite Backup API Endpoints & Edge Cases
# ---------------------------------------------------------------------------


def _init_sample_wal_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY, symbol TEXT, qty REAL)")
        conn.execute("INSERT INTO ledger VALUES (1, 'TCS.NS', 15.0)")
        conn.commit()
    finally:
        conn.close()


def test_sqlite_backup_api_list_run_rotation_and_integrity(tmp_path: Path):
    db_path = tmp_path / "daisy test #1.db"
    backup_dir = tmp_path / "backups dir"
    _init_sample_wal_db(db_path)

    svc = SQLiteBackupService(db_path=db_path, backup_dir=backup_dir, max_backups=2)
    app = main_module.app
    app.dependency_overrides[get_sqlite_backup_service] = lambda: svc
    try:
        client = TestClient(app)

        # Initially empty
        r0 = client.get("/api/v1/system/backups")
        assert r0.status_code == 200
        body0 = r0.json()
        assert body0["count"] == 0
        assert body0["backups"] == []
        assert body0["max_backups"] == 2

        # Run 3 backups -> retention keeps latest 2
        for idx in range(3):
            r_run = client.post("/api/v1/system/backups/run", json={"label": f"manual_{idx}"})
            assert r_run.status_code == 200
            run_body = r_run.json()
            assert run_body["status"] == "ok"
            assert run_body["integrity_ok"] is True
            assert run_body["size_bytes"] > 0
            assert run_body["filename"].endswith(f"_manual_{idx}.sqlite")
            assert run_body["retained_count"] <= 2

        r_list = client.get("/api/v1/system/backups")
        assert r_list.status_code == 200
        listed = r_list.json()
        assert listed["count"] == 2
        assert all(item["integrity_ok"] is True for item in listed["backups"])
        assert all(item["size_bytes"] > 0 for item in listed["backups"])
        assert all(isinstance(item["created_at"], str) and item["created_at"] for item in listed["backups"])

        # Corrupt snapshot in backup_dir is reported with integrity_ok=False
        corrupt = backup_dir / "corrupt_snapshot.sqlite"
        corrupt.write_bytes(b"corrupt-bytes-not-sqlite")
        r_list2 = client.get("/api/v1/system/backups")
        assert r_list2.status_code == 200
        by_name = {item["filename"]: item for item in r_list2.json()["backups"]}
        assert by_name["corrupt_snapshot.sqlite"]["integrity_ok"] is False
    finally:
        app.dependency_overrides.pop(get_sqlite_backup_service, None)


def test_sqlite_backup_api_missing_db_returns_404(tmp_path: Path):
    svc = SQLiteBackupService(
        db_path=tmp_path / "nonexistent.db",
        backup_dir=tmp_path / "backups",
        max_backups=3,
    )
    app = main_module.app
    app.dependency_overrides[get_sqlite_backup_service] = lambda: svc
    try:
        client = TestClient(app)
        resp = client.post("/api/v1/system/backups/run")
        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"].lower()
    finally:
        app.dependency_overrides.pop(get_sqlite_backup_service, None)


def test_sqlite_backup_rejects_in_memory_db_and_bool_max_backups(tmp_path: Path):
    with pytest.raises(ValueError):
        SQLiteBackupService(db_path=tmp_path / "a.db", max_backups=True)  # type: ignore[arg-type]

    mem_svc = SQLiteBackupService(db_path=":memory:", backup_dir=tmp_path / "b")
    with pytest.raises(FileNotFoundError):
        mem_svc.create_backup()


# ---------------------------------------------------------------------------
# 2. Daily SQLite Backup Scheduler & Lifespan Guards
# ---------------------------------------------------------------------------


def test_backup_scheduler_disabled_under_pytest_and_env(monkeypatch):
    assert is_backup_scheduler_disabled_by_env() is True
    sched = DailySQLiteBackupScheduler()
    assert sched.enabled is False

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("FINENGINE_DISABLE_LAKE_SCHEDULER", "1")
    assert is_backup_scheduler_disabled_by_env() is True
    assert sched.enabled is False

    monkeypatch.delenv("FINENGINE_DISABLE_LAKE_SCHEDULER", raising=False)
    monkeypatch.setenv("FINENGINE_DISABLE_BACKUP_SCHEDULER", "true")
    assert is_backup_scheduler_disabled_by_env() is True

    monkeypatch.delenv("FINENGINE_DISABLE_BACKUP_SCHEDULER", raising=False)
    assert is_backup_scheduler_disabled_by_env() is False


@pytest.mark.asyncio
async def test_backup_scheduler_lifecycle_and_cancellation(tmp_path: Path):
    db_path = tmp_path / "sched.db"
    backup_dir = tmp_path / "sched_backups"
    _init_sample_wal_db(db_path)

    svc = SQLiteBackupService(db_path=db_path, backup_dir=backup_dir, max_backups=3)

    # Default under pytest refuses to start
    guarded = DailySQLiteBackupScheduler(service=svc, interval_seconds=0.02)
    assert await guarded.start() is False
    assert guarded.is_running is False

    # Explicit enabled=True runs periodic backup and stops cleanly on cancel
    active = DailySQLiteBackupScheduler(service=svc, interval_seconds=0.02, enabled=True)
    assert await active.start() is True
    assert active.is_running is True
    await asyncio.sleep(0.08)
    await active.stop()
    assert active.is_running is False
    assert len(svc.list_backups()) >= 1
    assert active.last_backup_filename is not None
    assert active.last_error is None


def test_lifespan_starts_and_stops_cleanly_with_schedulers_disabled():
    with TestClient(main_module.app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert main_module.backup_scheduler.is_running is False


# ---------------------------------------------------------------------------
# 3. Zerodha Kite Binary Packet Decoder & Adapter Wiring
# ---------------------------------------------------------------------------


def test_decode_kite_binary_ltp_quote_and_full_packets():
    token_map = {
        738561: "RELIANCE.NS",
        2953217: "TCS.NS",
        408065: "INFY.NS",
    }
    p_ltp = _build_kite_ltp_packet(738561, 295050)  # 2950.50
    p_quote = _build_kite_quote_packet(2953217, 389025, 125000)  # 3890.25, vol 125000
    p_full = _build_kite_full_packet(
        408065,
        182575,  # 1825.75
        84200,
        42000,  # oi
        182550,  # bid 1825.50
        182600,  # ask 1826.00
        1733389200,
    )
    frame = _build_kite_frame([p_ltp, p_quote, p_full])

    ticks = decode_kite_binary_packet(frame, token_map)
    assert len(ticks) == 3

    t_ltp, t_quote, t_full = ticks
    assert t_ltp.symbol == "RELIANCE.NS"
    assert t_ltp.ltp == 2950.50
    assert t_ltp.volume is None
    assert t_ltp.provider == "kite"

    assert t_quote.symbol == "TCS.NS"
    assert t_quote.ltp == 3890.25
    assert t_quote.volume == 125000
    assert t_quote.oi is None

    assert t_full.symbol == "INFY.NS"
    assert t_full.ltp == 1825.75
    assert t_full.volume == 84200
    assert t_full.oi == 42000
    assert t_full.bid == 1825.50
    assert t_full.ask == 1826.00
    assert t_full.ts.startswith("2024-12-05T09:00:00")
    json.dumps([t.to_dict() for t in ticks], allow_nan=False)

    # Adapter decode_frame wires bytes to binary decoder and str to JSON decoder
    adapter = KiteTickAdapter(token="tok", token_map=token_map)
    assert len(adapter.decode_frame(frame)) == 3
    json_ticks = adapter.decode_frame(json.dumps({"tradingsymbol": "SBIN.NS", "last_price": 840.5}))
    assert len(json_ticks) == 1
    assert json_ticks[0].symbol == "SBIN.NS"
    assert json_ticks[0].ltp == 840.5


def test_decode_kite_binary_handles_heartbeats_and_truncation_safely():
    assert decode_kite_binary_packet(b"", {}) == []
    assert decode_kite_binary_packet(b"\x00", {}) == []  # 1-byte heartbeat
    # Claims 3 packets, but only 1 complete 8-byte packet + truncated second packet
    valid_pkt = _build_kite_ltp_packet(12345, 10050)
    truncated = struct.pack(">H", 3) + struct.pack(">H", 8) + valid_pkt + struct.pack(">H", 44) + b"\x01\x02"
    ticks = decode_kite_binary_packet(truncated, {})
    assert len(ticks) == 1
    assert ticks[0].symbol == "12345"
    assert ticks[0].ltp == 100.50

    # Unknown packet length (16 bytes) skipped cleanly
    unknown_frame = _build_kite_frame([b"\x00" * 16])
    assert decode_kite_binary_packet(unknown_frame, {}) == []


# ---------------------------------------------------------------------------
# 4. Upstox V3 Protobuf Wire-Type Decoder & JSON Fallback
# ---------------------------------------------------------------------------


def test_decode_upstox_protobuf_full_feed_and_nan_scrubbing():
    frame = _build_upstox_full_feed_response(
        "NSE_EQ|INE467B01029",
        ltp=3890.5,
        ltt_ms=1733389200000,
        volume=125000,
        bid=3890.0,
        ask=3891.0,
        oi=54000.0,
    )
    ticks = decode_upstox_protobuf_frame(frame)
    assert len(ticks) == 1
    t = ticks[0]
    assert t.provider == "upstox"
    assert t.symbol == "NSE_EQ|INE467B01029"
    assert t.ltp == 3890.5
    assert t.volume == 125000
    assert t.bid == 3890.0
    assert t.ask == 3891.0
    assert t.oi == 54000
    assert t.ts.startswith("2024-12-05T09:00:00")
    json.dumps(t.to_dict(), allow_nan=False)

    # NaN/Inf IEEE-754 doubles inside protobuf are scrubbed to None
    nan_frame = _build_upstox_full_feed_response(
        "NSE_EQ|INE002A01018",
        ltp=2950.0,
        ltt_ms=1733389200000,
        volume=91000,
        bid=float("nan"),
        ask=float("inf"),
        oi=float("-inf"),
    )
    nan_ticks = decode_upstox_protobuf_frame(nan_frame)
    assert len(nan_ticks) == 1
    assert nan_ticks[0].ltp == 2950.0
    assert nan_ticks[0].bid is None
    assert nan_ticks[0].ask is None
    assert nan_ticks[0].oi is None
    json.dumps(nan_ticks[0].to_dict(), allow_nan=False)

    # UpstoxTickAdapter.decode_frame dispatches bytes to protobuf decoder
    adapter = UpstoxTickAdapter(token="tok")
    assert len(adapter.decode_frame(frame)) == 1


def test_decode_upstox_json_fallback_and_corrupt_frames():
    json_payload = json.dumps(
        {
            "feeds": {
                "NSE_EQ|TCS": {"ltp": 3910.0, "volume": 50000},
                "NSE_EQ|INFY": {"ltp": 1820.5, "volume": 30000},
            }
        }
    ).encode("utf-8")
    ticks = decode_upstox_protobuf_frame(json_payload)
    assert len(ticks) == 2
    assert {t.symbol for t in ticks} == {"NSE_EQ|TCS", "NSE_EQ|INFY"}

    # Symbol hint fallback on JSON without symbol
    hint_ticks = decode_upstox_protobuf_frame(b'{"ltp": 512.25}', symbol_hint="SBIN.NS")
    assert len(hint_ticks) == 1
    assert hint_ticks[0].symbol == "SBIN.NS"
    assert hint_ticks[0].ltp == 512.25

    # Standalone LTPC protobuf submessage with symbol_hint
    ltpc_only = _pb_field_double(1, 1450.75) + _pb_field_varint(2, 1733389200000)
    ltpc_ticks = decode_upstox_protobuf_frame(ltpc_only, symbol_hint="HDFCBANK.NS")
    assert len(ltpc_ticks) == 1
    assert ltpc_ticks[0].symbol == "HDFCBANK.NS"
    assert ltpc_ticks[0].ltp == 1450.75

    # Truncated / invalid wire bytes never raise
    assert decode_upstox_protobuf_frame(b"") == []
    assert decode_upstox_protobuf_frame(b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff") == []
    assert decode_upstox_protobuf_frame(b"\x12\x50abc") == []  # length-delimited truncated


# ---------------------------------------------------------------------------
# 5. Broker WS Status API & MockTickAdapter Guard
# ---------------------------------------------------------------------------


def test_broker_ws_status_api_and_env_states(monkeypatch):
    client = TestClient(main_module.app)

    monkeypatch.delenv("BROKER_WS_PROVIDER", raising=False)
    monkeypatch.delenv("BROKER_WS_TOKEN", raising=False)
    r_off = client.get("/api/v1/system/broker-ws/status")
    assert r_off.status_code == 200
    body_off = r_off.json()
    assert body_off["provider"] is None
    assert body_off["enabled"] is False
    assert "kite" in body_off["supported_modes"]
    assert "upstox" in body_off["supported_modes"]

    monkeypatch.setenv("BROKER_WS_PROVIDER", "kite")
    r_no_tok = client.get("/api/v1/system/broker-ws/status")
    assert r_no_tok.status_code == 200
    assert r_no_tok.json()["provider"] == "kite"
    assert r_no_tok.json()["enabled"] is False
    assert r_no_tok.json()["token_configured"] is False

    monkeypatch.setenv("BROKER_WS_TOKEN", "super-secret-value")
    r_live = client.get("/api/v1/system/broker-ws/status")
    assert r_live.status_code == 200
    live_body = r_live.json()
    assert live_body["provider"] == "kite"
    assert live_body["enabled"] is True
    assert live_body["token_configured"] is True
    assert "super-secret-value" not in json.dumps(live_body)

    monkeypatch.setenv("BROKER_WS_PROVIDER", "mock")
    monkeypatch.delenv("BROKER_WS_TOKEN", raising=False)
    mock_status = get_broker_ws_status()
    assert mock_status["provider"] == "mock"
    assert mock_status["enabled"] is True


def test_mock_adapter_guards_non_finite_interval():
    adapter_nan = MockTickAdapter(interval_seconds=float("nan"))
    assert adapter_nan.interval_seconds == 0.05
    adapter_inf = MockTickAdapter(interval_seconds=float("inf"))
    assert adapter_inf.interval_seconds == 0.05
