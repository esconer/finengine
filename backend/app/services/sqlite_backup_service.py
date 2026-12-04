"""
Local SQLite Online Backup & Retention Rotation Service.

Uses Python stdlib ``sqlite3.Connection.backup()`` so backups are safe while
WAL-mode writers are active. Each backup is written to a temporary file on the
same filesystem, verified via ``PRAGMA integrity_check``, atomically promoted
with ``os.replace()``, and rotated to keep only the latest ``max_backups``
snapshots.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from sqlalchemy.engine import make_url

from app.config import settings
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_BACKUP_DIR = _BACKEND_ROOT / "data" / "backups"
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9_-]+")
_BACKUP_EXTENSIONS = frozenset({".sqlite", ".db"})


def _resolve_default_db_path() -> Path:
    url = make_url(settings.database_url)
    raw_db = url.database or "./data/daisy.db"
    candidate = Path(raw_db).expanduser()
    if not candidate.is_absolute():
        candidate = (_BACKEND_ROOT / candidate).resolve()
    return candidate


class SQLiteBackupService:
    """WAL-safe online SQLite backup manager with integrity verification and rotation."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        backup_dir: str | Path | None = None,
        max_backups: int = 7,
    ) -> None:
        if int(max_backups) < 1:
            raise ValueError(f"max_backups must be >= 1, got {max_backups}")
        self.db_path = Path(db_path).expanduser().resolve() if db_path is not None else _resolve_default_db_path()
        self.backup_dir = (
            Path(backup_dir).expanduser().resolve()
            if backup_dir is not None
            else _DEFAULT_BACKUP_DIR
        )
        self.max_backups = int(max_backups)

    def create_backup(self, *, label: str | None = None) -> Path:
        """Create an atomic, verified online backup and prune snapshots beyond ``max_backups``."""
        if not self.db_path.is_file():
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

        os.replace(tmp_path, final_path)
        self.rotate_backups()
        logger.info("Created verified SQLite backup: %s", final_path)
        return final_path

    def list_backups(self) -> list[Path]:
        """Return existing backup snapshots sorted newest-first."""
        if not self.backup_dir.is_dir():
            return []
        candidates: list[Path] = [
            p
            for p in self.backup_dir.iterdir()
            if p.is_file()
            and not p.name.startswith(".")
            and p.suffix.lower() in _BACKUP_EXTENSIONS
        ]
        candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        return candidates

    def verify_backup(self, path: str | Path) -> bool:
        """Run ``PRAGMA integrity_check`` on ``path`` and return ``True`` iff intact."""
        target = Path(path).expanduser().resolve()
        if not target.is_file() or target.stat().st_size == 0:
            return False

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=10.0)
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            return rows == [("ok",)]
        except sqlite3.DatabaseError:
            return False
        finally:
            if conn is not None:
                conn.close()

    def rotate_backups(self) -> list[Path]:
        """Delete oldest snapshots so at most ``self.max_backups`` remain."""
        backups = self.list_backups()
        removed: list[Path] = []
        for stale in backups[self.max_backups :]:
            stale.unlink(missing_ok=True)
            removed.append(stale)
        return removed


def run_backup_cli(args: Iterable[str] | None = None) -> int:
    """Minimal CLI entrypoint for ``make backup-db``."""
    del args
    service = SQLiteBackupService()
    created = service.create_backup()
    print(f"Backup created and verified: {created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_backup_cli())
