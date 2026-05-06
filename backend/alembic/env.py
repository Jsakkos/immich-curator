"""Alembic environment for immich-curator.

Two invocation modes:

* CLI (``alembic revision --autogenerate``, ``alembic upgrade head``):
  env.py builds its own sync sqlite engine from the resolved DB path.
  Async drivers are unnecessary for migrations.
* Programmatic (``services.db.init_db`` and tests): the caller bridges
  the async engine via ``connection.run_sync(...)`` and passes the
  resulting sync ``Connection`` through ``config.attributes["connection"]``.
  This is what allows ``:memory:`` SQLite databases to survive — the
  migration runs against the same connection that already holds the DB.

Why both modes share env.py: a single source of truth for
``target_metadata`` and the configuration call. Forks would let
autogenerate and runtime drift.
"""
from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool

# Make the app package importable so ``target_metadata`` picks up every
# table. env.py runs in its own process during CLI usage; sys.path needs
# the backend/ root.
_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# Importing the models registers all tables on SQLModel.metadata as a
# side-effect. Without this, autogenerate would emit empty migrations.
from app.models import runs as _runs  # noqa: E402, F401
from sqlmodel import SQLModel  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = SQLModel.metadata


def _resolve_db_path() -> str:
    """Mirror ``services.db._default_db_path`` without importing it.

    Importing ``services.db`` here would also instantiate its module-level
    engine, which is wasted work during a CLI migration run.
    """
    override = os.environ.get("CURATOR_DB_PATH")
    if override:
        return override
    return str(Path.home() / ".local" / "share" / "immich-curator" / "curator.db")


_INI_PLACEHOLDER = "sqlite:///placeholder.db"


def _resolve_url() -> str:
    """Resolve the URL for CLI invocations.

    Priority: ``-x url=...`` CLI override > programmatically-set
    ``sqlalchemy.url`` (via ``cfg.set_main_option``) > ``CURATOR_DB_PATH``
    env var > default DB_PATH. The literal placeholder value from
    ``alembic.ini`` is treated as "unset" so its only purpose is
    satisfying Alembic's schema requirement.

    Always returns a *sync* sqlite URL — Alembic does not need aiosqlite.
    """
    x_args = context.get_x_argument(as_dictionary=True)
    if "url" in x_args:
        return x_args["url"]
    cli_url = config.get_main_option("sqlalchemy.url", "")
    if cli_url and cli_url != _INI_PLACEHOLDER:
        return cli_url
    return f"sqlite:///{_resolve_db_path()}"


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # SQLite cannot ALTER columns in place; batch mode rebuilds the
        # table for additive/destructive column ops. Cheap on baselines
        # (no ALTERs) but essential for future migrations.
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Generate SQL without connecting (``alembic upgrade head --sql``)."""
    context.configure(
        url=_resolve_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Execute migrations against a real connection.

    For programmatic invocations the caller already owns a transaction —
    we just thread the connection through. For CLI invocations we open
    our own connection and use ``engine.begin()`` so SA 2.0 auto-commits
    on success; ``engine.connect()`` would leave the DDL pending and
    SQLite would discard it on close.
    """
    connectable = config.attributes.get("connection", None)
    if connectable is not None:
        do_run_migrations(connectable)
        return
    engine = create_engine(_resolve_url(), poolclass=pool.NullPool)
    with engine.begin() as connection:
        do_run_migrations(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
