"""Versioned, idempotent SQLite schema migration runner for local-first FinEngine.

Maintains a ``schema_migrations`` ledger table:
    schema_migrations(
        version TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL,
        checksum TEXT NOT NULL
    )

Before applying any pending migration against an existing file-backed SQLite
database, automatically captures a verified safety snapshot via
``SQLiteBackupService.create_backup()`` (non-fatal if the database file does
not exist yet).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.engine import make_url

from app.config import settings
from app.services.sqlite_backup_service import SQLiteBackupService
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})

_CREATE_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    checksum TEXT NOT NULL
)
""".strip()

# Baseline composite performance indexes on existing tables (applied only when
# the target table exists so partial or freshly bootstrapped DBs never fail).
_PERFORMANCE_INDEX_SPECS: Tuple[Tuple[str, str], ...] = (
    (
        "portfolio_positions",
        "CREATE INDEX IF NOT EXISTS ix_portfolio_positions_sector ON portfolio_positions (sector)",
    ),
    (
        "stock_timeseries",
        "CREATE INDEX IF NOT EXISTS ix_stock_timeseries_ticker_date_desc ON stock_timeseries (ticker, date DESC)",
    ),
    (
        "fetch_logs",
        "CREATE INDEX IF NOT EXISTS ix_fetch_logs_source_timestamp ON fetch_logs (source_used, timestamp)",
    ),
    (
        "portfolio_transactions",
        "CREATE INDEX IF NOT EXISTS ix_portfolio_transactions_type_date ON portfolio_transactions (txn_type, trade_date)",
    ),
    (
        "tax_lots",
        "CREATE INDEX IF NOT EXISTS ix_tax_lots_status_acquired ON tax_lots (status, acquired_date)",
    ),
    (
        "realized_lot_disposals",
        "CREATE INDEX IF NOT EXISTS ix_realized_lot_disposals_ticker_date ON realized_lot_disposals (ticker, disposal_date)",
    ),
)


@dataclass(frozen=True)
class SQLiteMigration:
    """Immutable definition of a versioned SQLite migration."""

    version: str
    name: str
    statements: Tuple[str, ...] = ()
    apply_fn: Optional[Callable[[sqlite3.Connection], None]] = None
    checksum_seed: str = ""

    @property
    def checksum(self) -> str:
        hasher = hashlib.sha256()
        hasher.update(self.version.encode("utf-8"))
        hasher.update(b":")
        hasher.update(self.name.encode("utf-8"))
        hasher.update(b":")
        for stmt in self.statements:
            hasher.update(stmt.strip().encode("utf-8"))
            hasher.update(b";")
        if self.checksum_seed:
            hasher.update(self.checksum_seed.encode("utf-8"))
        return hasher.hexdigest()


def _apply_performance_indexes(conn: sqlite3.Connection) -> None:
    """Create performance indexes on whichever baseline tables exist."""
    existing_tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    for table_name, create_sql in _PERFORMANCE_INDEX_SPECS:
        if table_name in existing_tables:
            conn.execute(create_sql)


BASELINE_MIGRATIONS: Tuple[SQLiteMigration, ...] = (
    SQLiteMigration(
        version="0001",
        name="0001_schema_migrations_bootstrap",
        statements=(_CREATE_SCHEMA_MIGRATIONS_SQL,),
    ),
    SQLiteMigration(
        version="0002",
        name="0002_performance_indexes",
        apply_fn=_apply_performance_indexes,
        checksum_seed=";".join(sql for _, sql in _PERFORMANCE_INDEX_SPECS),
    ),
)


def _is_memory_path(db_path: str | Path) -> bool:
    raw = str(db_path).strip()
    return not raw or raw == ":memory:" or "mode=memory" in raw


class SQLiteMigrationRunner:
    """Idempotent versioned SQLite migration runner with pre-migrate backups."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        backup_dir: str | Path | None = None,
        migrations: Sequence[SQLiteMigration] | None = None,
    ) -> None:
        self._is_memory = _is_memory_path(db_path)
        self.db_path: Path = (
            Path(":memory:")
            if self._is_memory
            else Path(db_path).expanduser().resolve()
        )
        self.backup_dir: Optional[Path] = (
            Path(backup_dir).expanduser().resolve() if backup_dir is not None else None
        )
        self.migrations: Tuple[SQLiteMigration, ...] = tuple(
            sorted(
                migrations if migrations is not None else BASELINE_MIGRATIONS,
                key=lambda m: m.version,
            )
        )

    def _connect(self) -> sqlite3.Connection:
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _ensure_ledger_table(conn: sqlite3.Connection) -> None:
        conn.execute(_CREATE_SCHEMA_MIGRATIONS_SQL)

    def get_applied_migrations(
        self, conn: Optional[sqlite3.Connection] = None
    ) -> Dict[str, Dict[str, str]]:
        """Return mapping of applied version -> {name, applied_at, checksum}."""
        own_conn = conn is None
        if own_conn:
            if not self._is_memory and not self.db_path.is_file():
                return {}
            conn = self._connect()
        try:
            self._ensure_ledger_table(conn)
            rows = conn.execute(
                "SELECT version, name, applied_at, checksum "
                "FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
            return {
                str(ver): {
                    "name": str(name),
                    "applied_at": str(applied_at),
                    "checksum": str(checksum),
                }
                for ver, name, applied_at, checksum in rows
            }
        finally:
            if own_conn and conn is not None:
                conn.close()

    def get_pending_migrations(
        self, conn: Optional[sqlite3.Connection] = None
    ) -> List[SQLiteMigration]:
        """Return ordered list of migrations not yet recorded in schema_migrations."""
        applied = self.get_applied_migrations(conn=conn)
        return [m for m in self.migrations if m.version not in applied]

    def _create_pre_migrate_backup(self) -> Optional[Path]:
        """Take a safety snapshot before applying pending migrations (non-fatal if DB missing)."""
        if self._is_memory or not self.db_path.is_file():
            return None
        try:
            if self.db_path.stat().st_size == 0:
                return None
        except OSError:
            return None

        backup_service = SQLiteBackupService(
            db_path=self.db_path,
            backup_dir=self.backup_dir,
        )
        try:
            return backup_service.create_backup(label="pre_migrate")
        except FileNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Pre-migration SQLite safety backup skipped for %s: %s",
                self.db_path,
                exc,
            )
            return None

    def run_pending(self) -> Dict[str, Any]:
        """Apply all pending migrations atomically and idempotently.

        Returns a summary dict with ``applied``, ``skipped``, and ``backup_path``.
        """
        db_existed_before = (not self._is_memory) and self.db_path.is_file()
        backup_path: Optional[Path] = None

        # Check pending migrations before opening a write transaction so we can
        # capture a clean online snapshot only when work is actually pending.
        if db_existed_before:
            pending_check = self.get_pending_migrations()
            if pending_check:
                backup_path = self._create_pre_migrate_backup()

        conn = self._connect()
        applied_versions: List[str] = []
        skipped_versions: List[str] = []
        try:
            self._ensure_ledger_table(conn)
            already_applied = self.get_applied_migrations(conn=conn)

            for migration in self.migrations:
                existing = already_applied.get(migration.version)
                if existing is not None:
                    if existing["checksum"] != migration.checksum:
                        logger.warning(
                            "Migration %s (%s) checksum mismatch: recorded=%s current=%s",
                            migration.version,
                            migration.name,
                            existing["checksum"],
                            migration.checksum,
                        )
                    skipped_versions.append(migration.version)
                    continue

                conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in migration.statements:
                        conn.execute(stmt)
                    if migration.apply_fn is not None:
                        migration.apply_fn(conn)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, applied_at, checksum) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            migration.version,
                            migration.name,
                            datetime.now(timezone.utc).isoformat(),
                            migration.checksum,
                        ),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                applied_versions.append(migration.version)
                logger.info(
                    "Applied SQLite migration %s (%s) on %s",
                    migration.version,
                    migration.name,
                    self.db_path,
                )
        finally:
            conn.close()

        return {
            "applied": applied_versions,
            "skipped": skipped_versions,
            "backup_path": str(backup_path) if backup_path is not None else None,
        }


def resolve_sqlite_path_from_url(database_url: str) -> Optional[Path]:
    """Resolve a file-backed SQLite Path from a SQLAlchemy URL, or None for :memory:/non-sqlite."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return None
    raw_db = url.database or ""
    if (
        _is_memory_path(raw_db)
        or url.query.get("mode") == "memory"
        or "mode=memory" in (url.query.get("uri", "") or "")
    ):
        return None
    candidate = Path(raw_db).expanduser()
    if not candidate.is_absolute():
        candidate = (_BACKEND_ROOT / candidate).resolve()
    return candidate


def run_startup_migrations(
    database_url: Optional[str] = None,
    *,
    backup_dir: str | Path | None = None,
) -> Dict[str, Any]:
    """Run pending versioned SQLite migrations during application startup.

    Safely no-ops for ``:memory:`` databases, non-SQLite URLs, or pytest runs
    (unless explicitly opted in via ``database_url``).
    """
    if database_url is None and os.getenv("PYTEST_CURRENT_TEST"):
        return {"applied": [], "skipped": [], "backup_path": None, "status": "skipped_pytest"}
    if os.getenv("FINENGINE_DISABLE_MIGRATIONS", "").strip().lower() in _TRUTHY_ENV:
        return {"applied": [], "skipped": [], "backup_path": None, "status": "disabled"}

    resolved_url = database_url or settings.database_url
    db_path = resolve_sqlite_path_from_url(resolved_url)
    if db_path is None:
        return {"applied": [], "skipped": [], "backup_path": None, "status": "skipped_non_file"}

    runner = SQLiteMigrationRunner(db_path, backup_dir=backup_dir)
    result = runner.run_pending()
    result["status"] = "ok"
    return result
