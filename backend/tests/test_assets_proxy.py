"""Tests for the M4 thumbnail proxy at GET /api/v1/assets/{id}/thumbnail.

The proxy hands the browser a thumbnail without leaking the Immich API
key. Tests verify:

* Body + content-type forwarded from Immich.
* ``x-api-key`` header is added to the upstream request (so the curator
  authenticates *for* the user — the browser never sees this key).
* 401 from Immich → 502 ("our key is bad"), not 401 (which would
  imply the user wasn't authenticated to the curator).
* 404 from Immich → 404 (the asset really is missing).
* Bad ``size`` query param rejected at 400 before any network call.
"""
from __future__ import annotations

from typing import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.main import app
from app.routers import assets as assets_router
from app.services.config import get_immich_credentials


@pytest_asyncio.fixture
async def client() -> AsyncIterator[TestClient]:
    """TestClient with credentials overridden. The proxy doesn't touch
    the DB, so no engine override is required."""
    def _override_creds() -> tuple[str, str]:
        return ("http://immich.fake", "secret-key")

    app.dependency_overrides[get_immich_credentials] = _override_creds
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _make_handler(status: int, body: bytes = b"", content_type: str = "image/jpeg"):
    """Build a httpx MockTransport handler that returns a fixed response
    and records every request the proxy made (so the test can assert
    on the upstream URL + headers)."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            status,
            content=body,
            headers={"content-type": content_type},
        )

    return handler, captured


def _patch_async_client(monkeypatch, handler) -> None:
    """Swap ``httpx.AsyncClient`` inside the assets router with one
    backed by a MockTransport. Done at module scope (rather than at
    construction) because the router builds the client inline per
    request."""
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class _Patched(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(assets_router.httpx, "AsyncClient", _Patched)


def test_thumbnail_proxy_forwards_body_and_api_key(
    client: TestClient, monkeypatch
):
    handler, captured = _make_handler(200, body=b"\xff\xd8\xff\xd9JPEG")
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/assets/abc-123/thumbnail?size=preview")
    assert response.status_code == 200
    assert response.content == b"\xff\xd8\xff\xd9JPEG"
    assert response.headers["content-type"].startswith("image/jpeg")

    # The proxy added our server-side x-api-key — the secret never
    # reached the test client (it's not in the response headers
    # either).
    assert captured["headers"]["x-api-key"] == "secret-key"
    assert "/api/assets/abc-123/thumbnail" in captured["url"]
    assert "size=preview" in captured["url"]


def test_thumbnail_proxy_rejects_bad_size_before_network(
    client: TestClient, monkeypatch
):
    """``size=foo`` is a typo (or a probe). Reject at 400 without
    spending an Immich round-trip on it."""
    called = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        called["count"] += 1
        return httpx.Response(200, content=b"")

    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/assets/abc/thumbnail?size=enormous")
    assert response.status_code == 400
    assert called["count"] == 0


def test_thumbnail_proxy_translates_immich_401_to_502(
    client: TestClient, monkeypatch
):
    """If Immich rejects our key, the user should see 502 with a clear
    'update settings' hint — not a 401 implying *they* are unauthenticated
    to the curator."""
    handler, _ = _make_handler(401)
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/assets/abc/thumbnail")
    assert response.status_code == 502
    assert "settings" in response.json()["detail"].lower()


def test_thumbnail_proxy_passes_through_404(
    client: TestClient, monkeypatch
):
    """Genuinely-missing asset → 404. Distinct from 502 ('Immich is
    broken') so the UI can render a 'this thumbnail no longer exists'
    placeholder vs. a 'reload' banner."""
    handler, _ = _make_handler(404)
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/assets/ghost/thumbnail")
    assert response.status_code == 404


def test_thumbnail_proxy_translates_other_errors_to_502(
    client: TestClient, monkeypatch
):
    handler, _ = _make_handler(500)
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/assets/abc/thumbnail")
    assert response.status_code == 502
    assert "500" in response.json()["detail"]


def test_thumbnail_proxy_default_size_is_thumbnail(
    client: TestClient, monkeypatch
):
    """Most callers (the review UI grid) want small thumbs by default.
    Verify the default query param hits Immich as ``size=thumbnail``
    rather than something arbitrary."""
    handler, captured = _make_handler(200, body=b"img")
    _patch_async_client(monkeypatch, handler)

    response = client.get("/api/v1/assets/abc/thumbnail")
    assert response.status_code == 200
    assert "size=thumbnail" in captured["url"]
