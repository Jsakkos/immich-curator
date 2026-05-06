"""Verify Alembic migration tooling tracks the SQLModel state (D14).

These tests catch the failure mode where someone modifies
``app/models/runs.py`` without adding a corresponding migration. The
existing ``tests/test_db.py`` exercises the async runtime path
(``init_db`` calls Alembic via ``run_sync``); this module exercises the
CLI-style sync path so both invocation modes are covered.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlmodel import SQLModel

# Side-effect: registers all tables on SQLModel.metadata.
from app.models import runs as _runs  # noqa: F401


_BACKEND_DIR = Path(__file__).resolve().parent.parent
_ALEMBIC_INI = _BACKEND_DIR / "alembic.ini"
_ALEMBIC_DIR = _BACKEND_DIR / "alembic"


def _alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("script_location", str(_ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _table_names(db_path: Path) -> list[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            return sorted(inspect(conn).get_table_names())
    finally:
        engine.dispose()


def _column_names(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            return {col["name"] for col in inspect(conn).get_columns(table)}
    finally:
        engine.dispose()


def test_baseline_matches_current_schema(tmp_path: Path) -> None:
    """``alembic upgrade head`` against an empty DB must produce the same
    tables and columns that ``SQLModel.metadata`` describes.

    Failure mode this catches: someone adds a column to ``models/runs.py``
    but forgets to autogenerate a migration. The runtime would still work
    on a fresh install (because ``init_db`` runs Alembic against the new
    metadata) — wait, no: ``init_db`` runs Alembic, which has no record
    of the new column, so the column would be **missing** at runtime and
    the next query touching it would fail. This test fails first, at PR
    time, with a clear message.
    """
    db_path = tmp_path / "schema-match.db"
    cfg = _alembic_cfg(db_path)
    command.upgrade(cfg, "head")

    actual_tables = _table_names(db_path)
    expected_tables = sorted(
        list(SQLModel.metadata.tables.keys()) + ["alembic_version"]
    )
    assert actual_tables == expected_tables, (
        "Tables drift between Alembic and SQLModel.metadata.\n"
        f"  In DB but not metadata: {set(actual_tables) - set(expected_tables)}\n"
        f"  In metadata but not DB: {set(expected_tables) - set(actual_tables)}\n"
        "If you added a model class without a migration, run:\n"
        "  cd backend && alembic revision --autogenerate -m '<change>'"
    )

    for table_name in SQLModel.metadata.tables.keys():
        sql_cols = {c.name for c in SQLModel.metadata.tables[table_name].columns}
        actual_cols = _column_names(db_path, table_name)
        assert sql_cols == actual_cols, (
            f"Column drift in '{table_name}'.\n"
            f"  In DB but not metadata: {actual_cols - sql_cols}\n"
            f"  In metadata but not DB: {sql_cols - actual_cols}\n"
            "Add a migration with:\n"
            "  cd backend && alembic revision --autogenerate -m '<change>'"
        )


def test_downgrade_roundtrip(tmp_path: Path) -> None:
    """``upgrade head`` → ``downgrade base`` → ``upgrade head`` is a no-op.

    Catches migrations whose ``downgrade()`` doesn't fully reverse
    ``upgrade()`` — the second upgrade would either fail (table already
    exists) or leave the schema in a different shape.
    """
    db_path = tmp_path / "roundtrip.db"
    cfg = _alembic_cfg(db_path)

    command.upgrade(cfg, "head")
    after_first_up = _table_names(db_path)
    assert "runs" in after_first_up

    command.downgrade(cfg, "base")
    after_down = _table_names(db_path)
    # After downgrade base, only ``alembic_version`` (which Alembic keeps
    # to track that we're at "no revisions") should remain.
    assert after_down == ["alembic_version"], after_down

    command.upgrade(cfg, "head")
    after_second_up = _table_names(db_path)
    assert after_second_up == after_first_up, (
        "Schema differs after downgrade/upgrade roundtrip.\n"
        f"  After 1st upgrade: {after_first_up}\n"
        f"  After 2nd upgrade: {after_second_up}"
    )
