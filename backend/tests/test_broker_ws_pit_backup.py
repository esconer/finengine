"""
Offline tests for PROD-WS-PIT-OPS:
- Optional local broker WebSocket tick adapter & ConnectionManager prices:{symbol} broadcast
- Point-in-Time (PIT) backtesting universe masking, filing lag, and metadata integrity
- WAL-safe SQLite online backup, PRAGMA integrity_check, and retention rotation
- One-command local launcher (run.sh syntax/executable + Makefile targets)
"""

from __future__ import annotations

import json
import math
import stat
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest

from app.api.websocket import (
    ConnectionManager,
    broadcast_broker_tick,
    run_broker_tick_stream,
    subscribed_price_symbols,
)
from app.services.backtest_service import (
    BacktestService,
    apply_filing_lag,
    filter_pit_universe,
    run_walk_forward_backtest,
)
from app.services.broker_ws_adapter import (
    DhanTickAdapter,
    KiteTickAdapter,
    MockTickAdapter,
    NormalizedTick,
    UpstoxTickAdapter,
    create_broker_adapter,
)
from app.services.sqlite_backup_service import SQLiteBackupService

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 1. Broker WebSocket Adapter & prices:{symbol} Broadcast
# ---------------------------------------------------------------------------


class TestBrokerWsAdapter:
    def test_normalized_tick_scrubs_nan_and_inf(self):
        tick = NormalizedTick(
            symbol="  tcs.ns ",
            ltp=float("nan"),
            volume=float("inf"),  # type: ignore[arg-type]
            bid=float("-inf"),
            ask=3450.25,
            oi=float("nan"),  # type: ignore[arg-type]
            ts="2026-12-05T09:15:00+00:00",
            provider="MOCK",
        )
        assert tick.symbol == "TCS.NS"
        assert tick.ltp is None
        assert tick.volume is None
        assert tick.bid is None
        assert tick.ask == 3450.25
        assert tick.oi is None
        assert tick.provider == "mock"
        # Must serialize cleanly under strict JSON (allow_nan=False)
        serialized = json.dumps(tick.to_dict(), allow_nan=False)
        parsed = json.loads(serialized)
        assert parsed["symbol"] == "TCS.NS"
        assert parsed["ltp"] is None
        assert parsed["ask"] == 3450.25

    def test_provider_normalizers_upstox_kite_dhan(self):
        upstox = UpstoxTickAdapter(token="tok").normalize_raw_tick(
            {
                "feeds": {
                    "NSE_EQ|INE467B01029": {
                        "ff": {
                            "marketFF": {
                                "ltpc": {"ltp": 3890.5, "ltt": 1733389200000},
                                "vtt": "125000",
                                "oi": 0,
                                "marketLevel": {
                                    "bidAskQuote": [{"bp": 3890.0, "ap": 3891.0}]
                                },
                            }
                        }
                    }
                }
            }
        )
        assert upstox is not None
        assert upstox.provider == "upstox"
        assert upstox.symbol == "NSE_EQ|INE467B01029"
        assert upstox.ltp == 3890.5
        assert upstox.volume == 125000
        assert upstox.bid == 3890.0
        assert upstox.ask == 3891.0

        kite = KiteTickAdapter(token="tok").normalize_raw_tick(
            {
                "tradingsymbol": "INFY.NS",
                "last_price": 1825.75,
                "volume_traded": 84200,
                "oi": 1500,
                "depth": {
                    "buy": [{"price": 1825.5}],
                    "sell": [{"price": 1826.0}],
                },
                "exchange_timestamp": "2026-12-05T04:00:00+00:00",
            }
        )
        assert kite is not None
        assert kite.provider == "kite"
        assert kite.symbol == "INFY.NS"
        assert kite.ltp == 1825.75
        assert kite.volume == 84200
        assert kite.bid == 1825.5
        assert kite.ask == 1826.0
        assert kite.oi == 1500

        dhan = DhanTickAdapter(token="tok").normalize_raw_tick(
            {
                "symbol": "RELIANCE.NS",
                "LTP": 2950.0,
                "volume": 91000,
                "best_bid_price": 2949.5,
                "best_ask_price": float("inf"),
                "open_interest": 42000,
                "LTT": 1733389200,
            }
        )
        assert dhan is not None
        assert dhan.provider == "dhan"
        assert dhan.symbol == "RELIANCE.NS"
        assert dhan.ltp == 2950.0
        assert dhan.bid == 2949.5
        assert dhan.ask is None  # Inf scrubbed
        assert dhan.oi == 42000

    def test_factory_env_selection_and_clean_noop(self, monkeypatch):
        monkeypatch.delenv("BROKER_WS_PROVIDER", raising=False)
        monkeypatch.delenv("BROKER_WS_TOKEN", raising=False)
        assert create_broker_adapter() is None

        # Live provider without token -> clean no-op
        monkeypatch.setenv("BROKER_WS_PROVIDER", "upstox")
        assert create_broker_adapter() is None

        # Live provider with token -> instantiated
        monkeypatch.setenv("BROKER_WS_TOKEN", "secret-token")
        adapter = create_broker_adapter()
        assert isinstance(adapter, UpstoxTickAdapter)

        # Mock provider works without token
        monkeypatch.setenv("BROKER_WS_PROVIDER", "mock")
        monkeypatch.delenv("BROKER_WS_TOKEN", raising=False)
        mock_adapter = create_broker_adapter()
        assert isinstance(mock_adapter, MockTickAdapter)

        # Unknown provider fails explicitly
        with pytest.raises(ValueError, match="Unsupported BROKER_WS_PROVIDER"):
            create_broker_adapter(provider="nonexistent_broker")

    @pytest.mark.asyncio
    async def test_mock_adapter_stream_and_ws_topic_broadcast(self):
        cm = ConnectionManager()
        ws_tcs = AsyncMock()
        ws_infy = AsyncMock()
        await cm.connect(ws_tcs, "c_tcs")
        await cm.connect(ws_infy, "c_infy")
        cm.subscribe("c_tcs", "prices:TCS.NS")
        cm.subscribe("c_infy", "prices:INFY.NS")

        assert subscribed_price_symbols(cm) == ["INFY.NS", "TCS.NS"]

        adapter = MockTickAdapter(
            seed=7,
            interval_seconds=0.0,
            max_ticks=4,
            base_prices={"TCS.NS": 3900.0, "INFY.NS": 1800.0},
        )
        await run_broker_tick_stream(adapter=adapter, conn_manager=cm)

        assert ws_tcs.send_text.await_count == 2
        assert ws_infy.send_text.await_count == 2

        tcs_payload = json.loads(ws_tcs.send_text.await_args_list[0].args[0])
        assert tcs_payload["type"] == "price_tick"
        assert tcs_payload["topic"] == "prices:TCS.NS"
        assert tcs_payload["data"]["symbol"] == "TCS.NS"
        assert tcs_payload["data"]["provider"] == "mock"
        assert math.isfinite(tcs_payload["data"]["ltp"])

    @pytest.mark.asyncio
    async def test_broadcast_broker_tick_direct(self):
        cm = ConnectionManager()
        ws_sub = AsyncMock()
        ws_other = AsyncMock()
        await cm.connect(ws_sub, "sub")
        await cm.connect(ws_other, "other")
        cm.subscribe("sub", "prices:HDFCBANK.NS")
        cm.subscribe("other", "portfolio")

        tick = NormalizedTick(
            symbol="HDFCBANK.NS",
            ltp=1650.0,
            volume=5000,
            bid=1649.5,
            ask=float("nan"),
            oi=None,
            provider="kite",
        )
        topic = await broadcast_broker_tick(tick, conn_manager=cm)
        assert topic == "prices:HDFCBANK.NS"
        assert ws_sub.send_text.await_count == 1
        assert ws_other.send_text.await_count == 0
        sent = json.loads(ws_sub.send_text.await_args.args[0])
        assert sent["data"]["ask"] is None


# ---------------------------------------------------------------------------
# 2. Point-in-Time (PIT) Backtesting Integrity
# ---------------------------------------------------------------------------


def _synthetic_returns(n_days: int = 120) -> pd.DataFrame:
    rng = np.random.default_rng(1234)
    dates = pd.bdate_range("2025-01-01", periods=n_days)
    data = {
        "TCS.NS": rng.normal(0.0005, 0.01, size=n_days),
        "INFY.NS": rng.normal(0.0004, 0.011, size=n_days),
        "NEWCO.NS": rng.normal(0.0012, 0.012, size=n_days),
    }
    return pd.DataFrame(data, index=dates)


class TestPointInTimeBacktesting:
    def test_filter_pit_universe_tuple_windows(self):
        rets = _synthetic_returns(60)
        entry_dt = rets.index[30]
        exit_dt = rets.index[49]
        masked, meta = filter_pit_universe(
            rets,
            {
                "TCS.NS": (rets.index[0], None),
                "INFY.NS": (rets.index[0], exit_dt),
                "NEWCO.NS": (entry_dt, None),
            },
        )
        assert meta["pit_filtered"] is True
        assert meta["excluded_pre_entry_bars"] == 30
        assert meta["excluded_post_exit_bars"] == 10
        assert meta["survivorship_warning"] is None
        assert masked["NEWCO.NS"].iloc[:30].isna().all()
        assert masked["NEWCO.NS"].iloc[30:].notna().all()
        assert masked["INFY.NS"].iloc[50:].isna().all()

    def test_filter_pit_universe_snapshot_schedule(self):
        rets = _synthetic_returns(40)
        masked, meta = filter_pit_universe(
            rets,
            {
                rets.index[0]: ["TCS.NS", "INFY.NS"],
                rets.index[20]: ["TCS.NS", "NEWCO.NS"],
            },
        )
        assert meta["pit_filtered"] is True
        assert meta["excluded_pre_entry_bars"] == 20
        assert meta["excluded_post_exit_bars"] == 20
        assert masked["NEWCO.NS"].iloc[:20].isna().all()
        assert masked["NEWCO.NS"].iloc[20:].notna().all()
        assert masked["INFY.NS"].iloc[20:].isna().all()

    def test_apply_filing_lag_column_and_as_of_filter(self):
        fundamentals = pd.DataFrame(
            {
                "ticker": ["TCS.NS", "TCS.NS"],
                "period_end": ["2025-03-31", "2025-06-30"],
                "eps": [32.5, 34.0],
            }
        )
        # Q4 FY25 (2025-03-31) + 45d = 2025-05-15; Q1 FY26 (2025-06-30) + 45d = 2025-08-14
        filtered = apply_filing_lag(
            fundamentals,
            filing_lag_days=45,
            as_of_date="2025-07-01",
        )
        assert len(filtered) == 1
        assert filtered.iloc[0]["eps"] == 32.5
        assert filtered.iloc[0]["available_date"] == pd.Timestamp("2025-05-15")

        with pytest.raises(ValueError, match="filing_lag_days"):
            apply_filing_lag(fundamentals, filing_lag_days=-1)

    def test_backtest_service_pit_integrity_metadata_and_weight_masking(self):
        rets = _synthetic_returns(100)
        # Without PIT constituents -> survivorship_warning present
        res_unfiltered = run_walk_forward_backtest(
            rets, strategy="equal_weight", lookback_days=20, rebalance_freq_days=20
        )
        pit_unfiltered = res_unfiltered["pit_integrity"]
        assert pit_unfiltered["pit_filtered"] is False
        assert pit_unfiltered["filing_lag_days"] == 45
        assert pit_unfiltered["excluded_pre_entry_bars"] == 0
        assert isinstance(pit_unfiltered["survivorship_warning"], str)

        # With PIT constituents: NEWCO.NS enters on bar 55
        entry_date = rets.index[55]
        svc = BacktestService(
            pit_constituents={
                "TCS.NS": (rets.index[0], None),
                "INFY.NS": (rets.index[0], None),
                "NEWCO.NS": (entry_date, None),
            },
            filing_lag_days=60,
        )
        res_pit = svc.run_walk_forward_backtest(
            rets, strategy="equal_weight", lookback_days=20, rebalance_freq_days=20
        )
        pit_meta = res_pit["pit_integrity"]
        assert pit_meta["pit_filtered"] is True
        assert pit_meta["filing_lag_days"] == 60
        assert pit_meta["excluded_pre_entry_bars"] == 55
        assert pit_meta["survivorship_warning"] is None

        # Rebalance events at day 20 and day 40 must assign 0.0 weight to NEWCO.NS
        events = res_pit["rebalance_events"]
        assert events[0]["weights"]["NEWCO.NS"] == 0.0
        assert events[1]["weights"]["NEWCO.NS"] == 0.0
        # Rebalance at day 60 (after entry_date at day 55) includes NEWCO.NS
        assert events[2]["weights"]["NEWCO.NS"] > 0.0


# ---------------------------------------------------------------------------
# 3. Local SQLite Online Backup Rotation
# ---------------------------------------------------------------------------


class TestSQLiteBackupService:
    def test_online_wal_backup_verify_and_rotation(self, tmp_path: Path):
        db_path = tmp_path / "daisy_test.db"
        backup_dir = tmp_path / "backups"

        # Open a live WAL-mode connection and commit rows while keeping writer open
        writer = sqlite3.connect(str(db_path))
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE positions (ticker TEXT PRIMARY KEY, qty REAL)")
            writer.execute("INSERT INTO positions VALUES ('TCS.NS', 10.0)")
            writer.commit()

            svc = SQLiteBackupService(
                db_path=db_path,
                backup_dir=backup_dir,
                max_backups=3,
            )

            created_paths: list[Path] = []
            for idx in range(5):
                writer.execute(
                    "INSERT OR REPLACE INTO positions VALUES (?, ?)",
                    (f"SYM{idx}.NS", float(idx + 1)),
                )
                writer.commit()
                created_paths.append(svc.create_backup(label=f"snap{idx}"))

            backups = svc.list_backups()
            assert len(backups) == 3
            # Latest 3 snapshots survive; oldest 2 were pruned
            assert not created_paths[0].exists()
            assert not created_paths[1].exists()
            assert created_paths[-1] in backups

            # Verify PRAGMA integrity_check and data fidelity on latest snapshot
            latest = backups[0]
            assert svc.verify_backup(latest) is True
            ro = sqlite3.connect(f"file:{latest}?mode=ro", uri=True)
            try:
                count = ro.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
                assert count == 6  # TCS.NS + SYM0..SYM4
            finally:
                ro.close()

            # No temporary files left behind
            leftover_tmp = [p for p in backup_dir.iterdir() if p.name.startswith(".")]
            assert leftover_tmp == []
        finally:
            writer.close()

    def test_verify_backup_rejects_corrupt_or_missing_file(self, tmp_path: Path):
        svc = SQLiteBackupService(
            db_path=tmp_path / "missing.db",
            backup_dir=tmp_path / "backups",
            max_backups=2,
        )
        assert svc.verify_backup(tmp_path / "does_not_exist.sqlite") is False

        corrupt = tmp_path / "corrupt.sqlite"
        corrupt.write_bytes(b"not-a-valid-sqlite-database-header")
        assert svc.verify_backup(corrupt) is False


# ---------------------------------------------------------------------------
# 4. One-Command Local Launcher (run.sh + Makefile)
# ---------------------------------------------------------------------------


class TestLocalLauncherOps:
    def test_run_sh_syntax_and_executable(self):
        run_sh = REPO_ROOT / "run.sh"
        assert run_sh.is_file()
        assert bool(run_sh.stat().st_mode & stat.S_IXUSR), "run.sh must be executable"
        proc = subprocess.run(
            ["bash", "-n", str(run_sh)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n run.sh failed: {proc.stderr}"

    def test_makefile_contains_required_targets(self):
        makefile = REPO_ROOT / "Makefile"
        assert makefile.is_file()
        content = makefile.read_text(encoding="utf-8")
        for target in ("up:", "build-rust:", "test-backend:", "test-frontend:", "backup-db:", "lint:"):
            assert target in content, f"Missing Makefile target {target}"
