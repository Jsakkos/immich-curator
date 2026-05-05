"""Shared pytest fixtures.

The DB-bound fixtures here override the app's module-level engine with a
fresh ``:memory:`` engine per test, then put back the production engine
on teardown. Tests can either request ``session`` (a single session
bound to that engine) or ``test_engine`` (the engine itself).
"""
from __future__ import annotations

from typing import AsyncIterator

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from app.services import db as db_module


@pytest_asyncio.fixture
async def test_engine() -> AsyncIterator[AsyncEngine]:
    """A fresh ``sqlite+aiosqlite:///:memory:`` engine with the schema
    materialized. The app's module-level engine is swapped for the
    duration of the test."""
    saved_engine = db_module.get_engine()
    saved_factory = db_module.get_session_factory()

    engine = db_module.make_engine("sqlite+aiosqlite:///:memory:")
    db_module.override_engine(engine)
    await db_module.init_db(engine)

    try:
        yield engine
    finally:
        await engine.dispose()
        # Restore production engine + factory.
        db_module.override_engine(saved_engine)
        # ``override_engine`` rebuilt the factory; restore the saved one
        # in case anything held a reference.
        db_module._session_factory = saved_factory  # type: ignore[attr-defined]


@pytest_asyncio.fixture
async def session(test_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A single AsyncSession bound to the in-memory engine."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        yield s
