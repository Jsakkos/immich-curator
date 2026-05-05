"""Tests for the M5a settings/config service + router.

Two layers of coverage here:

* **Service layer** (``app.services.config``): keyring-with-env-fallback
  read path, keyring-only write path. Monkey-patches ``keyring.get_password``
  / ``keyring.set_password`` to simulate both a working backend (in-memory
  dict) and a headless deploy (``NoKeyringError``).
* **Router layer** (``app.routers.config``): the four config endpoints.
  POSTs against a no-backend deploy surface 503 with the expected hint.
  ``GET /config`` never returns secret bodies. ``POST /config/test``
  surfaces 401s as user-meaningful errors rather than 500s.
  ``GET /config/disclosure`` reads the freshest ``PromptLog`` row.

DB-bound tests use the shared ``test_engine`` fixture from
``conftest.py`` plus a ``get_session`` override (matching the pattern
in ``test_runs_router.py``).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import AsyncIterator
from unittest.mock import AsyncMock

import keyring.errors
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from app.curator.anthropic_client import AnthropicAuthError
from app.main import app
from app.models.runs import PromptLog
from app.routers import config as config_router
from app.services import config as config_svc
from app.services.db import get_session
from app.services.immich import ImmichClientError


# ---------------------------------------------------------------------------
# Keyring fakes
# ---------------------------------------------------------------------------


class _FakeKeyring:
    """In-memory stand-in. Mirrors ``keyring.get_password`` /
    ``set_password`` semantics: missing keys return None, set is
    idempotent, no backend errors. Used for the "keyring is healthy"
    branch."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.store.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        self.store[(service, account)] = value


def _install_fake_keyring(monkeypatch) -> _FakeKeyring:
    fake = _FakeKeyring()
    # Service module reads ``keyring.get_password`` / ``set_password``
    # by attribute, so patching the bound names there is sufficient.
    monkeypatch.setattr(config_svc.keyring, "get_password", fake.get_password)
    monkeypatch.setattr(config_svc.keyring, "set_password", fake.set_password)
    return fake


def _install_no_keyring(monkeypatch) -> None:
    """Both reads and writes raise ``NoKeyringError`` — the headless
    Docker shape."""

    def _raise_get(_service: str, _account: str) -> str | None:
        raise keyring.errors.NoKeyringError("no backend")

    def _raise_set(_service: str, _account: str, _value: str) -> None:
        raise keyring.errors.NoKeyringError("no backend")

    monkeypatch.setattr(config_svc.keyring, "get_password", _raise_get)
    monkeypatch.setattr(config_svc.keyring, "set_password", _raise_set)


# ---------------------------------------------------------------------------
# FastAPI test client fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def client_no_db() -> AsyncIterator[TestClient]:
    """No DB override — for the routes that don't touch ``prompt_log``."""
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client_with_db(
    test_engine: AsyncEngine,
) -> AsyncIterator[TestClient]:
    """``GET /config/disclosure`` reads ``prompt_log`` — needs the
    in-memory engine wired through ``get_session``."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[get_session] = _override_get_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Service-layer tests
# ---------------------------------------------------------------------------


def test_keyring_read_returns_stored_value(monkeypatch):
    fake = _install_fake_keyring(monkeypatch)
    fake.set_password(
        config_svc.KEYRING_SERVICE,
        config_svc.KEYRING_ACCOUNT_ANTHROPIC,
        "sk-ant-stored",
    )
    assert config_svc.get_anthropic_key() == "sk-ant-stored"


def test_keyring_read_falls_through_to_env_when_backend_missing(monkeypatch):
    """The Docker shape: no backend, but ``ANTHROPIC_API_KEY`` is in
    the environment from the homelab's decrypted ``.env``."""
    _install_no_keyring(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-env")
    assert config_svc.get_anthropic_key() == "sk-ant-from-env"


def test_keyring_read_returns_default_when_neither_set(monkeypatch):
    _install_fake_keyring(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert config_svc.get_anthropic_key() == ""


def test_get_immich_credentials_uses_default_url_when_unset(monkeypatch):
    """Mirrors the prior stub's behaviour — Immich's localhost port
    is the dev-mode default so a fresh checkout is usable without
    manual config."""
    _install_fake_keyring(monkeypatch)
    monkeypatch.delenv("IMMICH_URL", raising=False)
    monkeypatch.delenv("IMMICH_API_KEY", raising=False)
    url, key = config_svc.get_immich_credentials()
    assert url == "http://localhost:2283"
    assert key == ""


def test_set_anthropic_key_writes_to_keyring(monkeypatch):
    fake = _install_fake_keyring(monkeypatch)
    config_svc.set_anthropic_key("sk-ant-new")
    stored = fake.get_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_ANTHROPIC
    )
    assert stored == "sk-ant-new"


def test_set_anthropic_key_raises_no_keyring_in_headless_deploy(monkeypatch):
    _install_no_keyring(monkeypatch)
    with pytest.raises(keyring.errors.NoKeyringError):
        config_svc.set_anthropic_key("sk-ant-new")


def test_credential_status_keyring_source(monkeypatch):
    fake = _install_fake_keyring(monkeypatch)
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_ANTHROPIC, "k1"
    )
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_URL,
        "https://immich.example",
    )
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_KEY, "k2"
    )
    status = config_svc.credential_status()
    assert status["immich_url"] == "https://immich.example"
    assert status["immich_key_present"] is True
    assert status["anthropic_key_present"] is True
    assert status["source"] == "keyring"


def test_credential_status_env_source_when_no_backend(monkeypatch):
    _install_no_keyring(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "via-env")
    monkeypatch.setenv("IMMICH_API_KEY", "via-env")
    monkeypatch.setenv("IMMICH_URL", "http://immich.docker:2283")
    status = config_svc.credential_status()
    assert status["source"] == "env"
    assert status["anthropic_key_present"] is True
    assert status["immich_key_present"] is True
    assert status["immich_url"] == "http://immich.docker:2283"


# ---------------------------------------------------------------------------
# Router-layer tests
# ---------------------------------------------------------------------------


def test_get_config_omits_secret_bodies(client_no_db: TestClient, monkeypatch):
    """SPEC §13 / privacy rule — the API may admit "yes a key is set"
    but must not echo the key back. Asserts the response keys explicitly."""
    fake = _install_fake_keyring(monkeypatch)
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_ANTHROPIC,
        "sk-ant-secret-do-not-leak",
    )
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_KEY,
        "immich-secret-do-not-leak",
    )

    response = client_no_db.get("/api/v1/config")
    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {
        "immich_url",
        "immich_key_present",
        "anthropic_key_present",
        "source",
    }
    # Belt + suspenders — even if a future field accidentally echoes the
    # secret, the substring check fails the test loudly.
    assert "sk-ant-secret-do-not-leak" not in response.text
    assert "immich-secret-do-not-leak" not in response.text


def test_post_anthropic_returns_503_in_headless_deploy(
    client_no_db: TestClient, monkeypatch
):
    """Headless Docker has no keyring backend. The 503 message must
    point the user at the ``.env`` workaround rather than failing
    silently or surfacing a generic 500."""
    _install_no_keyring(monkeypatch)
    response = client_no_db.post(
        "/api/v1/config/anthropic", json={"api_key": "sk-ant-x"}
    )
    assert response.status_code == 503
    assert ".env" in response.json()["detail"]


def test_post_immich_returns_503_in_headless_deploy(
    client_no_db: TestClient, monkeypatch
):
    _install_no_keyring(monkeypatch)
    response = client_no_db.post(
        "/api/v1/config/immich",
        json={"url": "http://immich:2283", "api_key": "k"},
    )
    assert response.status_code == 503


def test_post_anthropic_persists_when_keyring_available(
    client_no_db: TestClient, monkeypatch
):
    fake = _install_fake_keyring(monkeypatch)
    response = client_no_db.post(
        "/api/v1/config/anthropic", json={"api_key": "sk-ant-fresh"}
    )
    assert response.status_code == 204
    assert (
        fake.get_password(
            config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_ANTHROPIC
        )
        == "sk-ant-fresh"
    )


def test_test_connection_no_credentials_returns_clear_messages(
    client_no_db: TestClient, monkeypatch
):
    """Empty keyring + empty env. Both sides should report
    "no … configured" rather than 500-ing on construction."""
    _install_fake_keyring(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("IMMICH_API_KEY", raising=False)
    monkeypatch.delenv("IMMICH_URL", raising=False)

    response = client_no_db.post("/api/v1/config/test")
    assert response.status_code == 200
    body = response.json()
    assert body["anthropic"]["ok"] is False
    assert "no Anthropic key configured" in body["anthropic"]["error"]
    assert body["immich"]["ok"] is False
    assert "no Immich URL/key configured" in body["immich"]["error"]


def test_test_connection_anthropic_401_surfaces_clearly(
    client_no_db: TestClient, monkeypatch
):
    fake = _install_fake_keyring(monkeypatch)
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_ANTHROPIC, "bad"
    )

    async def _raise_auth(self) -> None:
        raise AnthropicAuthError(401, "bad key")

    monkeypatch.setattr(
        "app.curator.anthropic_client.AnthropicCuratorClient.test_connection",
        _raise_auth,
    )

    response = client_no_db.post("/api/v1/config/test")
    body = response.json()
    assert body["anthropic"]["ok"] is False
    assert "401" in body["anthropic"]["error"]
    assert "Anthropic" in body["anthropic"]["error"]


def test_test_connection_immich_401_surfaces_clearly(
    client_no_db: TestClient, monkeypatch
):
    fake = _install_fake_keyring(monkeypatch)
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_URL,
        "http://immich.test",
    )
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_KEY,
        "wrong-key",
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    async def _raise_401(self) -> None:
        raise ImmichClientError("unauth", status=401)

    monkeypatch.setattr(
        "app.services.immich.ImmichClient.ping", _raise_401
    )

    response = client_no_db.post("/api/v1/config/test")
    body = response.json()
    assert body["immich"]["ok"] is False
    assert "401" in body["immich"]["error"]
    assert "Immich" in body["immich"]["error"]


def test_test_connection_both_ok_returns_version(
    client_no_db: TestClient, monkeypatch
):
    """Happy path. Anthropic + Immich both probe-clean; the response
    surfaces the Immich version (a useful "you pasted a working URL"
    confirmation for the settings UI)."""
    fake = _install_fake_keyring(monkeypatch)
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_ANTHROPIC, "k"
    )
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_URL,
        "http://immich.test",
    )
    fake.set_password(
        config_svc.KEYRING_SERVICE, config_svc.KEYRING_ACCOUNT_IMMICH_KEY, "k"
    )

    async def _ok_anthropic(self) -> None:
        return None

    async def _ok_ping(self) -> None:
        return None

    async def _ok_version(self) -> tuple[int, int, int]:
        return (1, 110, 5)

    monkeypatch.setattr(
        "app.curator.anthropic_client.AnthropicCuratorClient.test_connection",
        _ok_anthropic,
    )
    monkeypatch.setattr(
        "app.services.immich.ImmichClient.ping", _ok_ping
    )
    monkeypatch.setattr(
        "app.services.immich.ImmichClient.server_version", _ok_version
    )

    response = client_no_db.post("/api/v1/config/test")
    body = response.json()
    assert body["anthropic"]["ok"] is True
    assert body["immich"]["ok"] is True
    assert body["immich"]["version"] == "1.110.5"


def test_disclosure_returns_unavailable_when_no_prompt_log(
    client_with_db: TestClient,
):
    """Fresh deployment with no runs yet. The settings page renders a
    placeholder rather than a blank box — the API signals that with
    ``available=False``."""
    response = client_with_db.get("/api/v1/config/disclosure")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["system_text"] is None


@pytest.mark.asyncio
async def test_disclosure_returns_latest_prompt_log_row(
    test_engine: AsyncEngine,
):
    """Insert two PromptLog rows with different ``created_at`` and
    confirm the GET returns the newer one. Uses the engine fixture
    directly (vs. the TestClient) for the seed step so we control
    the timestamps."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )

    # Seed: a Run plus two PromptLog rows.
    from app.models.runs import Run
    older = datetime.now(timezone.utc) - timedelta(hours=2)
    newer = datetime.now(timezone.utc)
    async with factory() as s:
        run = Run(
            mode="people",
            spec_json="{}",
            intent=None,
            narrative=False,
            model="claude-sonnet-4-6",
            prompt_version=2,
            status="complete",
            cost_cents=0,
            cost_ceiling_cents=200,
        )
        s.add(run)
        await s.flush()
        s.add(
            PromptLog(
                run_id=run.id,
                stage="stage1",
                sub_event_id=None,
                system_text="OLD system text",
                user_text_preview="OLD user preview",
                prompt_version=2,
                created_at=older,
            )
        )
        s.add(
            PromptLog(
                run_id=run.id,
                stage="stage2",
                sub_event_id=None,
                system_text="NEW system text — Person A in primary scope",
                user_text_preview="NEW user preview",
                prompt_version=2,
                created_at=newer,
            )
        )
        await s.commit()

    # GET via TestClient with the same engine wired through.
    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_session] = _override_get_session
    try:
        with TestClient(app) as tc:
            response = tc.get("/api/v1/config/disclosure")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["stage"] == "stage2"
    assert "NEW system text" in body["system_text"]
    assert body["prompt_version"] == 2


def test_post_anthropic_validates_min_length(
    client_no_db: TestClient, monkeypatch
):
    """Empty string is a common form-submit accident; reject at 422
    rather than persisting it (which would later test-fail with a
    misleading 401 from Anthropic)."""
    _install_fake_keyring(monkeypatch)
    response = client_no_db.post(
        "/api/v1/config/anthropic", json={"api_key": ""}
    )
    assert response.status_code == 422
