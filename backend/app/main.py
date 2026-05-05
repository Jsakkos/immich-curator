"""FastAPI application entry point.

Mounts all v1 routers and runs ``init_db`` on startup so the SQLite
schema exists before the first request lands. Tests bypass the lifespan
(see ``tests/conftest.py``) and use the in-memory engine directly.

In Docker the SvelteKit static bundle lives at ``../static`` (resolved
to ``/app/static`` in the container, ``backend/static`` if a developer
manually copies a build there). The static mount is *last* — every API
route is registered first, then ``StaticFiles(html=True)`` catches the
remainder so SvelteKit's SPA router can take over for arbitrary
client-side paths. The directory presence guard means dev mode (where
``npm run dev`` serves the frontend on :5173 with the Vite proxy) and
the test suite (where the directory is absent) both keep working.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.routers import assets, config, people, runs
from app.services.db import init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    yield


app = FastAPI(title="Immich Curator", version="0.1.0.dev0", lifespan=lifespan)
app.include_router(people.router)
app.include_router(runs.router)
app.include_router(assets.router)
app.include_router(config.router)


# Static SPA mount. ``html=True`` makes ``StaticFiles`` serve
# ``index.html`` for every unmatched path — that's the SPA fallback
# SvelteKit's client router relies on. The conditional keeps the test
# suite (no ``static/`` dir) and ``npm run dev`` workflows working.
_STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
if _STATIC_DIR.is_dir():
    app.mount(
        "/",
        StaticFiles(directory=_STATIC_DIR, html=True),
        name="static",
    )
