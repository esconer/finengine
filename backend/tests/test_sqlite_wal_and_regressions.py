"""SQLite local-first WAL hardening & concurrency regression tests."""

import asyncio
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import set_sqlite_pragma
from app.models.database import Base, PortfolioPosition


def _attach_pragma_listener(async_engine):
    @event.listens_for(async_engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, connection_record):
        set_sqlite_pragma(dbapi_connection, connection_record)


@pytest.mark.asyncio
async def test_file_backed_sqlite_enables_wal_busy_timeout_and_foreign_keys(tmp_path: Path):
    """File-backed SQLite engines must enable WAL, NORMAL sync, 30s busy_timeout, and foreign_keys."""
    db_file = tmp_path / "wal_check.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        echo=False,
        connect_args={"timeout": 30},
    )
    _attach_pragma_listener(engine)
    try:
        async with engine.connect() as conn:
            journal_mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
            synchronous = (await conn.execute(text("PRAGMA synchronous"))).scalar()
            busy_timeout = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
            foreign_keys = (await conn.execute(text("PRAGMA foreign_keys"))).scalar()

        assert str(journal_mode).lower() == "wal"
        # SQLite PRAGMA synchronous=NORMAL reports 1.
        assert int(synchronous) == 1
        assert int(busy_timeout) == 30000
        assert int(foreign_keys) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_in_memory_sqlite_handles_pragmas_gracefully():
    """In-memory SQLite keeps journal_mode=memory while still setting busy_timeout and foreign_keys."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        connect_args={"timeout": 30},
    )
    _attach_pragma_listener(engine)
    try:
        async with engine.connect() as conn:
            journal_mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
            busy_timeout = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
            foreign_keys = (await conn.execute(text("PRAGMA foreign_keys"))).scalar()

        assert str(journal_mode).lower() == "memory"
        assert int(busy_timeout) == 30000
        assert int(foreign_keys) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_wal_handles_concurrent_reads_and_writes_without_database_locked(tmp_path: Path):
    """Concurrent readers and writers on a WAL-hardened file DB must succeed without lock errors."""
    db_file = tmp_path / "concurrent_wal.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        echo=False,
        connect_args={"timeout": 30},
    )
    _attach_pragma_listener(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def _writer(idx: int) -> None:
            async with session_factory() as session:
                session.add(
                    PortfolioPosition(
                        ticker=f"WAL{idx:02d}.NS",
                        weight=0.05,
                        quantity=float(idx + 1),
                        buy_price=100.0 + idx,
                        last_price=105.0 + idx,
                        market_value=(idx + 1) * (105.0 + idx),
                        added_on=datetime(2025, 1, 1),
                    )
                )
                await session.commit()

        async def _reader() -> int:
            async with session_factory() as session:
                rows = (await session.execute(select(PortfolioPosition))).scalars().all()
                return len(rows)

        tasks = [_writer(i) for i in range(15)] + [_reader() for _ in range(15)]
        results = await asyncio.gather(*tasks)
        assert len(results) == 30

        async with session_factory() as session:
            final_tickers = sorted(
                (await session.execute(select(PortfolioPosition.ticker))).scalars().all()
            )
        assert len(final_tickers) == 15
        assert final_tickers[0] == "WAL00.NS"
        assert final_tickers[-1] == "WAL14.NS"
    finally:
        await engine.dispose()
