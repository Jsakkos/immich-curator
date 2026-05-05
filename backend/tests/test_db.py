"""Schema-bring-up tests.

The SQLModel metadata source-of-truth approach (D1) means ``init_db``
is the only schema migration we run for v0.1. These tests verify it
materializes every expected table, is idempotent, and that foreign-key
enforcement is wired up so D1's CASCADE declarations are real.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.services.db import init_db


_EXPECTED_TABLES = {
    "runs",
    "sub_events",
    "sub_event_assets",
    "judgments",
    "person_presence",
    "prompt_log",
}


@pytest.mark.asyncio
async def test_init_db_materializes_all_tables(test_engine: AsyncEngine):
    async with test_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        )
        names = {row[0] for row in result.all()}
    assert _EXPECTED_TABLES.issubset(names)


@pytest.mark.asyncio
async def test_init_db_is_idempotent(test_engine: AsyncEngine):
    # Already called once by the fixture. Calling again should not raise
    # and should not duplicate tables.
    await init_db(test_engine)
    async with test_engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "GROUP BY name HAVING COUNT(*) > 1"
            )
        )
        duplicates = result.all()
    assert duplicates == []


@pytest.mark.asyncio
async def test_foreign_keys_are_enforced(test_engine: AsyncEngine):
    """SQLite defaults FK enforcement OFF; ``db._enable_sqlite_pragmas``
    is what flips it on. If this regresses, our CASCADE declarations
    silently no-op and run-deletion would orphan ``sub_events`` and
    ``judgments`` rows."""
    async with test_engine.connect() as conn:
        result = await conn.execute(text("PRAGMA foreign_keys"))
        value = result.scalar_one()
    assert value == 1
