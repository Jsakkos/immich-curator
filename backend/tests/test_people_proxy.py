"""Tests for the M5c person thumbnail proxy at GET /api/v1/people/{id}/thumbnail.

Mirrors ``test_assets_proxy.py`` — same proxy pattern, different upstream
URL. The proxy hands the browser a person cover-face thumbnail without
leaking the Immich API key; without it the picker UI can't render
thumbnails because (a) the browser has no key and (b) it can't resolve
Immich's Docker-internal hostname.

The 5 cases mirror the asset proxy tests one-for-one.
"""
from __future__ import annotations

from typing import AsyncIterator

import httpx
import pytest_asyncio
from fastapi.testclient import TestClient

from app.main import app
from app.routers import people as people_router
from app.services.config import get_immich_credentials


@pytest_asyncio.fixture
async def client() -> AsyncIterator[TestClient]:
    def _override_creds() -> tuple[str, str]:
        return ("http://immich.fake", "secret-key")

    app.dependency_overrides[get_immich_credentials] = _override_creds
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _make_handler(status: int, body: bytes = b"", content_type: str = "image/jpeg"):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            status, content=body, headers={"content-type": content_type}
        )

    return handler, captured


def _patch_async_client(monkeypatch, handler) -> None:
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class _Patched(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(people_router.httpx, "AsyncClient", _Patched)


def test_person_thumbnail_proxy_forwards_body_and_api_key(
    client: TestClient, monkeypatch
):
    handler, captured = _make_handler(200, body=b"\xff\xd8\xff\xd9JPEG")
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/people/abc-123/thumbnail")
    assert response.status_code == 200
    assert response.content == b"\xff\xd8\xff\xd9JPEG"
    assert response.headers["content-type"].startswith("image/jpeg")

    # Server-side x-api-key — the secret never reached the test client.
    assert captured["headers"]["x-api-key"] == "secret-key"
    assert "/api/people/abc-123/thumbnail" in captured["url"]


def test_person_thumbnail_proxy_translates_immich_401_to_502(
    client: TestClient, monkeypatch
):
    """If Immich rejects our key, surface 502 with a settings hint —
    not 401 (which would imply the user wasn't authenticated to the
    curator). Same shape as the asset proxy."""
    handler, _ = _make_handler(401)
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/people/abc/thumbnail")
    assert response.status_code == 502
    assert "settings" in response.json()["detail"].lower()


def test_person_thumbnail_proxy_passes_through_404(
    client: TestClient, monkeypatch
):
    handler, _ = _make_handler(404)
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/people/ghost/thumbnail")
    assert response.status_code == 404


def test_person_thumbnail_proxy_translates_other_errors_to_502(
    client: TestClient, monkeypatch
):
    handler, _ = _make_handler(500)
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/people/abc/thumbnail")
    assert response.status_code == 502
    assert "500" in response.json()["detail"]


def test_person_picker_emits_proxy_url_not_direct_immich_url(
    client: TestClient, monkeypatch
):
    """Regression guard: the picker JSON must point at our proxy
    endpoint, not the upstream Immich URL. A direct Immich URL would
    leak the API key (browser would need it) AND fail to resolve the
    Docker-internal hostname from outside the Docker network. This is
    the bug the homelab smoke surfaced on 2026-05-05."""

    # Mock Immich's /api/people response so list_people returns one card.
    def list_people_handler(request: httpx.Request) -> httpx.Response:
        assert "/api/people" in str(request.url)
        return httpx.Response(
            200,
            json=[
                {
                    "id": "ruth-uuid",
                    "name": "Ruth Hargreaves",
                    "isHidden": False,
                    "thumbnailPath": "/whatever",
                }
            ],
        )

    transport = httpx.MockTransport(list_people_handler)
    real_async_client = httpx.AsyncClient

    class _Patched(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    # The list_people path lives in services.immich, not the router.
    import app.services.immich as immich_mod

    monkeypatch.setattr(immich_mod.httpx, "AsyncClient", _Patched)

    response = client.get("/api/v1/people")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    card = body["people"][0]
    # The picker URL is now relative — points at our proxy. Crucially
    # NOT ``http://immich.fake/api/people/...``.
    assert card["thumbnail_url"] == "/api/v1/people/ruth-uuid/thumbnail"
    assert "immich.fake" not in card["thumbnail_url"]
