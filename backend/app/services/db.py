"""Async database engine and session helpers.

SQLite is reached via ``aiosqlite`` and SQLAlchemy 2.0's async engine.
SQLModel models in ``app.models.runs`` are the schema source of truth
(D1 / D14); ``init_db()`` runs Alembic to ``head`` so a fresh install
materializes the schema and an upgraded install picks up any pending
migrations. The Alembic environment lives at
``backend/alembic/env.py``; see ``docs/DEV.md`` for the autogenerate
workflow.

Two SQLite-specific knobs are set on every connection:

* ``PRAGMA journal_mode=WAL`` — better concurrent-read story, set once
  per database file (it persists).
* ``PRAGMA foreign_keys=ON`` — SQLite's default is OFF, which means our
  ``ON DELETE CASCADE`` declarations would silently no-op. We enable it
  on every new connection via a SQLAlchemy event listener.

Tests override the engine via ``override_engine(test_engine)`` rather
than monkeypatching environment variables before import.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

from alembic import command
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import SQLModel

# Importing the models module registers all tables on SQLModel.metadata.
# Alembic's env.py also imports this, but the registration is needed at
# runtime so other code paths (tests, ``override_engine`` callers) can
# rely on ``SQLModel.metadata`` being populated without having gone
# through Alembic first.
from app.models import runs as _runs  # noqa: F401  (registration side-effect)


def _default_db_path() -> Path:
    """``~/.local/share/immich-curator/curator.db`` per CLAUDE.md.

    Override via ``CURATOR_DB_PATH`` for ad-hoc invocations (tests use
    ``override_engine`` instead).
    """
    override = os.environ.get("CURATOR_DB_PATH")
    if override:
        return Path(override)
    return Path.home() / ".local" / "share" / "immich-curator" / "curator.db"


DB_PATH: Path = _default_db_path()
DB_URL: str = f"sqlite+aiosqlite:///{DB_PATH}"


def make_engine(url: str = DB_URL) -> AsyncEngine:
    return create_async_engine(url, echo=False, future=True)


# Default app engine. Tests replace via ``override_engine``.
_engine: AsyncEngine = make_engine()
_session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
    _engine, expire_on_commit=False, class_=AsyncSession
)


def get_engine() -> AsyncEngine:
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    return _session_factory


def override_engine(engine: AsyncEngine) -> None:
    """Swap the module-level engine. Tests use this to bind to ``:memory:``
    or a tmp file. Resets the cached session factory accordingly."""
    global _engine, _session_factory
    _engine = engine
    _session_factory = async_sessionmaker(
        _engine, expire_on_commit=False, class_=AsyncSession
    )


@event.listens_for(Engine, "connect")
def _enable_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    """Enable foreign-key enforcement on every new SQLite connection.

    The listener fires for any SQLAlchemy engine connecting to SQLite;
    safe-by-default. Non-SQLite drivers ignore the PRAGMA.
    """
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
    except Exception:
        # Non-SQLite DBs raise here; nothing to do.
        pass


_BACKEND_DIR: Path = Path(__file__).resolve().parent.parent.parent
_ALEMBIC_INI: Path = _BACKEND_DIR / "alembic.ini"
_ALEMBIC_DIR: Path = _BACKEND_DIR / "alembic"


def _alembic_config() -> Config:
    """Build an Alembic Config pointed at this app's migration scripts.

    Resolved by absolute path so the import works regardless of the
    process cwd (uvicorn, pytest, ad-hoc scripts).
    """
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("script_location", str(_ALEMBIC_DIR))
    return cfg


def _run_alembic_upgrade(sync_connection) -> None:
    """Run ``alembic upgrade head`` against an already-open sync connection.

    Threading the existing connection through ``cfg.attributes["connection"]``
    is what allows ``:memory:`` SQLite databases to survive — if Alembic
    opened its own connection, it would land on a different in-memory DB
    than the engine the app is using.
    """
    cfg = _alembic_config()
    cfg.attributes["connection"] = sync_connection
    command.upgrade(cfg, "head")


async def init_db(engine: Optional[AsyncEngine] = None) -> None:
    """Run Alembic migrations to ``head``. Idempotent — safe on every startup.

    For file-backed SQLite, ensures the parent directory exists. The
    in-memory engine has no path so the mkdir step is a no-op there.
    """
    target = engine or _engine
    db_path = target.url.database
    is_file_backed = (
        target.url.get_backend_name() == "sqlite"
        and db_path
        and db_path != ":memory:"
    )
    if is_file_backed:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    async with target.begin() as conn:
        # WAL mode persists in the file but is cheap to re-set.
        # The :memory: engine ignores it.
        try:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        # ``run_sync`` adapts the async connection into the sync
        # Connection that Alembic's command.upgrade expects.
        await conn.run_sync(_run_alembic_upgrade)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Standalone session context manager. Commits on clean exit, rolls
    back on exception."""
    session = _session_factory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: yields a per-request session."""
    async with session_scope() as session:
        yield session
