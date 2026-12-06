"""
Local SQLite Online Backup, Retention Rotation & Daily Scheduler Service.

Uses Python stdlib ``sqlite3.Connection.backup()`` so backups are safe while
WAL-mode writers are active. Each backup is written to a temporary file on the
same filesystem, verified via ``PRAGMA integrity_check``, atomically promoted
with ``os.replace()``, and rotated to keep only the latest ``max_backups``
snapshots.
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import tempfile
import threading
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy.engine import make_url

from app.config import settings
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_BACKUP_DIR = _BACKEND_ROOT / "data" / "backups"
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9_-]+")
_BACKUP_EXTENSIONS = frozenset({".sqlite", ".db"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _resolve_default_db_path() -> Path:
    url = make_url(settings.database_url)
    raw_db = url.database or "./data/daisy.db"
    if raw_db == ":memory:":
        return Path(":memory:")
    candidate = Path(raw_db).expanduser()
    if not candidate.is_absolute():
        candidate = (_BACKEND_ROOT / candidate).resolve()
    return candidate


def is_backup_scheduler_disabled_by_env() -> bool:
    """Return True during pytest runs or when background schedulers are disabled via env."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return True
    for env_name in ("FINENGINE_DISABLE_LAKE_SCHEDULER", "FINENGINE_DISABLE_BACKUP_SCHEDULER"):
        if os.getenv(env_name, "").strip().lower() in _TRUTHY_ENV_VALUES:
            return True
    return False


def _default_backup_interval_seconds() -> float:
    raw = os.getenv("FINENGINE_BACKUP_INTERVAL_HOURS", "24").strip()
    try:
        hours = float(raw)
        if hours > 0:
            return max(60.0, hours * 3600.0)
    except ValueError:
        pass
    return 24.0 * 3600.0


class SQLiteBackupService:
    """WAL-safe online SQLite backup manager with integrity verification and rotation."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        backup_dir: str | Path | None = None,
        max_backups: int = 7,
    ) -> None:
        if isinstance(max_backups, bool) or int(max_backups) < 1:
            raise ValueError(f"max_backups must be >= 1, got {max_backups}")
        if db_path is not None:
            raw_str = str(db_path)
            self.db_path = (
                Path(":memory:")
                if raw_str == ":memory:"
                else Path(db_path).expanduser().resolve()
            )
        else:
            self.db_path = _resolve_default_db_path()
        self.backup_dir = (
            Path(backup_dir).expanduser().resolve()
            if backup_dir is not None
            else _DEFAULT_BACKUP_DIR
        )
        self.max_backups = int(max_backups)
        self._lock = threading.Lock()

    def create_backup(self, *, label: str | None = None) -> Path:
        """Create an atomic, verified online backup and prune snapshots beyond ``max_backups``."""
        with self._lock:
            if str(self.db_path) == ":memory:" or not self.db_path.is_file():
                raise FileNotFoundError(f"SQLite database not found: {self.db_path}")

            self.backup_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
            suffix = ""
            if label:
                cleaned = _SAFE_LABEL_RE.sub("_", label.strip()).strip("_")
                if cleaned:
                    suffix = f"_{cleaned}"
            final_path = self.backup_dir / f"{self.db_path.stem}_{ts}{suffix}.sqlite"

            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.backup_dir),
                prefix=f".{self.db_path.stem}_",
                suffix=".tmp",
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            src_conn: sqlite3.Connection | None = None
            dst_conn: sqlite3.Connection | None = None
            try:
                src_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
                dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
                src_conn.backup(dst_conn)
                # Collapse WAL sidecars into a self-contained single-file snapshot.
                dst_conn.execute("PRAGMA journal_mode=DELETE")
                dst_conn.commit()
            except Exception:
                if dst_conn is not None:
                    dst_conn.close()
                    dst_conn = None
                if src_conn is not None:
                    src_conn.close()
                    src_conn = None
                for sidecar in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
                    sidecar.unlink(missing_ok=True)
                raise
            finally:
                if dst_conn is not None:
                    dst_conn.close()
                if src_conn is not None:
                    src_conn.close()
                for sidecar in (Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
                    sidecar.unlink(missing_ok=True)

            if not self.verify_backup(tmp_path):
                tmp_path.unlink(missing_ok=True)
                raise RuntimeError(f"SQLite backup failed PRAGMA integrity_check: {tmp_path}")

            try:
                os.replace(tmp_path, final_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            self._rotate_backups_unlocked()
            logger.info("Created verified SQLite backup: %s", final_path)
            return final_path

    def list_backups(self) -> list[Path]:
        """Return existing backup snapshots sorted newest-first."""
        if not self.backup_dir.is_dir():
            return []
        entries: list[tuple[int, str, Path]] = []
        for p in self.backup_dir.iterdir():
            if p.name.startswith(".") or p.suffix.lower() not in _BACKUP_EXTENSIONS:
                continue
            try:
                if not p.is_file():
                    continue
                mtime_ns = p.stat().st_mtime_ns
            except OSError:
                continue
            entries.append((mtime_ns, p.name, p))
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in entries]

    def list_backup_metadata(self, *, verify: bool = True) -> list[dict[str, Any]]:
        """Return JSON-safe metadata for existing backup snapshots sorted newest-first."""
        snapshots: list[dict[str, Any]] = []
        for path in self.list_backups():
            try:
                st = path.stat()
            except OSError:
                continue
            created_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
            integrity_ok = self.verify_backup(path) if verify else True
            snapshots.append(
                {
                    "filename": path.name,
                    "size_bytes": int(st.st_size),
                    "created_at": created_at,
                    "integrity_ok": bool(integrity_ok),
                }
            )
        return snapshots

    def verify_backup(self, path: str | Path) -> bool:
        """Run ``PRAGMA integrity_check`` on ``path`` and return ``True`` iff intact."""
        target = Path(path).expanduser().resolve()
        try:
            if not target.is_file() or target.stat().st_size == 0:
                return False
        except OSError:
            return False

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True, timeout=10.0)
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            return rows == [("ok",)]
        except (sqlite3.DatabaseError, ValueError, OSError):
            return False
        finally:
            if conn is not None:
                conn.close()

    def _rotate_backups_unlocked(self) -> list[Path]:
        backups = self.list_backups()
        removed: list[Path] = []
        for stale in backups[self.max_backups :]:
            stale.unlink(missing_ok=True)
            removed.append(stale)
        return removed

    def rotate_backups(self) -> list[Path]:
        """Delete oldest snapshots so at most ``self.max_backups`` remain."""
        with self._lock:
            return self._rotate_backups_unlocked()


class DailySQLiteBackupScheduler:
    """Lightweight asyncio background scheduler for periodic SQLite backups."""

    def __init__(
        self,
        service: SQLiteBackupService | None = None,
        *,
        interval_seconds: float | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.service = service or SQLiteBackupService()
        self._explicit_enabled = enabled
        resolved_interval = (
            float(interval_seconds)
            if interval_seconds is not None
            else _default_backup_interval_seconds()
        )
        self.interval_seconds = max(0.01, resolved_interval)
        self._loop_task: asyncio.Task[None] | None = None
        self._lock: asyncio.Lock | None = None
        self.last_run_at: str | None = None
        self.last_backup_filename: str | None = None
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return bool(self._explicit_enabled)
        return not is_backup_scheduler_disabled_by_env()

    @property
    def is_running(self) -> bool:
        return bool(self._loop_task is not None and not self._loop_task.done())

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def run_once(self, *, label: str | None = "daily") -> Path:
        """Execute a single non-blocking online backup under an asyncio lock."""
        async with self._get_lock():
            created = await asyncio.to_thread(self.service.create_backup, label=label)
            self.last_run_at = datetime.now(timezone.utc).isoformat()
            self.last_backup_filename = created.name
            self.last_error = None
            return created

    async def _run_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.interval_seconds)
                try:
                    await self.run_once(label="daily")
                except asyncio.CancelledError:
                    raise
                except FileNotFoundError as exc:
                    self.last_error = str(exc)
                    logger.info("Scheduled SQLite backup skipped: %s", exc)
                except Exception as exc:  # noqa: BLE001
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning("Scheduled SQLite backup failed: %s", exc)
        except asyncio.CancelledError:
            raise

    async def start(self) -> bool:
        """Start the daily backup loop unless disabled by environment or config."""
        if not self.enabled:
            logger.info("DailySQLiteBackupScheduler disabled by configuration or test environment")
            return False
        if self._loop_task is not None and not self._loop_task.done():
            return True
        self._loop_task = asyncio.create_task(self._run_loop())
        logger.info("DailySQLiteBackupScheduler started (interval=%.1fs)", self.interval_seconds)
        return True

    async def stop(self) -> None:
        """Cancel the daily backup loop cleanly."""
        if self._loop_task is not None:
            if not self._loop_task.done():
                self._loop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._loop_task
            self._loop_task = None


_default_backup_service = SQLiteBackupService()
backup_scheduler = DailySQLiteBackupScheduler(service=_default_backup_service)


def get_sqlite_backup_service() -> SQLiteBackupService:
    """FastAPI dependency returning the process-wide SQLiteBackupService."""
    return _default_backup_service


def run_sqlite_maintenance(db_path: str | Path | None = None) -> dict[str, Any]:
    """Run SQLite ``PRAGMA optimize``, ``wal_checkpoint(PASSIVE)``, and ``quick_check``.

    Safe to execute while WAL readers/writers are active; uses a 30s busy timeout
    and returns a structured operational report without mutating application data.
    """
    if db_path is not None:
        raw_str = str(db_path)
        target = Path(":memory:") if raw_str == ":memory:" else Path(db_path).expanduser().resolve()
    else:
        target = _resolve_default_db_path()

    if str(target) == ":memory:" or not target.is_file():
        raise FileNotFoundError(f"SQLite database not found: {target}")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(target), timeout=30.0)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA optimize;")
        wal_row = conn.execute("PRAGMA wal_checkpoint(PASSIVE);").fetchone()
        quick_rows = conn.execute("PRAGMA quick_check;").fetchall()
    finally:
        if conn is not None:
            conn.close()

    quick_check_result = [str(row[0]) for row in quick_rows]
    integrity_ok = quick_check_result == ["ok"]
    wal_checkpoint = {
        "mode": "PASSIVE",
        "busy": int(wal_row[0]) if wal_row and len(wal_row) >= 3 else 0,
        "log_frames": int(wal_row[1]) if wal_row and len(wal_row) >= 3 else 0,
        "checkpointed_frames": int(wal_row[2]) if wal_row and len(wal_row) >= 3 else 0,
    }
    db_size_bytes = int(target.stat().st_size)
    wal_path = Path(f"{target}-wal")
    wal_size_bytes = int(wal_path.stat().st_size) if wal_path.is_file() else 0

    return {
        "db_path": str(target),
        "integrity_ok": integrity_ok,
        "quick_check_result": quick_check_result,
        "wal_checkpoint": wal_checkpoint,
        "db_size_bytes": db_size_bytes,
        "wal_size_bytes": wal_size_bytes,
        "optimized": True,
        "ran_at": datetime.now(timezone.utc).isoformat(),
    }


def run_backup_cli(args: Iterable[str] | None = None) -> int:
    """Minimal CLI entrypoint for ``make backup-db``."""
    del args
    service = SQLiteBackupService()
    created = service.create_backup()
    print(f"Backup created and verified: {created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_backup_cli())
