"""Tests for ``app.curator.anthropic_client``.

Two flavors:

1. **Pure-function parser tests** — synthetic ``MessagesResponse``
   objects, exercise ``_parse_tool_use_brief`` /
   ``_parse_tool_use_judgments`` directly without HTTP.

2. **MockTransport tests** — drive the full client through
   ``httpx.MockTransport`` so we assert on the exact request body that
   would land at Anthropic. The cache-control assertions
   (``stage2_request_has_ephemeral_cache_control``,
   ``stage1_request_has_no_cache_control``) live here because they
   guard a *structural* invariant (CLAUDE.md "Prompt caching is
   structural, not optional") — getting the request body wrong
   silently makes every Stage 2 call full-price.
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.curator import anthropic_client as ac
from app.curator.anthropic_client import (
    AnthropicAuthError,
    AnthropicCuratorClient,
    AnthropicResponseError,
    _parse_tool_use_brief,
    _parse_tool_use_judgments,
)
from app.curator.types import (
    CuratorBrief,
    MessagesResponse,
    ToolUseResponseContent,
    Usage,
)

# ---- helpers ----


def _brief() -> CuratorBrief:
    return CuratorBrief(
        set_type="family_trip",
        subjects=["Person A"],
        narrative_arc="weekend in Reykjavik",
        dominant_style="overcast natural light",
        explicit_constraints=[],
        target_album_size=12,
    )


def _brief_dict() -> dict[str, Any]:
    return {
        "set_type": "family_trip",
        "subjects": ["Person A"],
        "narrative_arc": "weekend in Reykjavik",
        "dominant_style": "overcast natural light",
        "explicit_constraints": [],
        "deemphasize": [],
        "target_album_size": 12,
        "watch_for": [],
    }


def _judgment_dict(asset_id: str, action: str = "include") -> dict[str, Any]:
    return {
        "asset_id": asset_id,
        "composition": 7,
        "aesthetic": 6,
        "subject_quality": 8,
        "album_inclusion_score": 7,
        "is_keeper": True,
        "violates_constraint": None,
        "suggested_action": action,
        "reason": "good frame",
        "cluster_rank": 1,
    }


def _make_brief_response() -> MessagesResponse:
    return MessagesResponse.model_validate(
        {
            "id": "msg_1",
            "model": "claude-sonnet-4-6",
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_1",
                    "name": "record_brief",
                    "input": _brief_dict(),
                }
            ],
        }
    )


def _make_judgments_response(asset_ids: list[str]) -> MessagesResponse:
    return MessagesResponse.model_validate(
        {
            "id": "msg_2",
            "model": "claude-sonnet-4-6",
            "stop_reason": "tool_use",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 200,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_2",
                    "name": "record_judgments",
                    "input": {
                        "judgments": [_judgment_dict(a) for a in asset_ids]
                    },
                }
            ],
        }
    )


def _make_tiny_thumbs(tmp_path: Path, n: int) -> list[Path]:
    """A real on-disk JPEG isn't required — the client just base64s the
    bytes. A 1-byte file is enough to exercise the read+encode path."""
    paths: list[Path] = []
    for i in range(n):
        p = tmp_path / f"thumb_{i:02d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xd9")  # tiniest valid JPEG marker pair
        paths.append(p)
    return paths


# ---- parser tests (pure) ----


def test_parse_brief_returns_typed_model():
    brief = _parse_tool_use_brief(_make_brief_response())
    assert brief.set_type == "family_trip"
    assert brief.target_album_size == 12


def test_parse_brief_errors_when_no_tool_use():
    """Mirrors PhotoSift's `parse_judgments_errors_when_no_tool_use`."""
    resp = MessagesResponse.model_validate(
        {
            "id": "m",
            "model": "claude-sonnet-4-6",
            "stop_reason": "end_turn",
            "usage": {},
            "content": [{"type": "text", "text": "I cannot do that."}],
        }
    )
    with pytest.raises(AnthropicResponseError):
        _parse_tool_use_brief(resp)


def test_parse_brief_errors_when_validation_fails():
    """Tool input that doesn't satisfy CuratorBrief raises a typed
    error, not a Pydantic ValidationError."""
    bad = MessagesResponse.model_validate(
        {
            "id": "m",
            "model": "claude-sonnet-4-6",
            "stop_reason": "tool_use",
            "usage": {},
            "content": [
                {
                    "type": "tool_use",
                    "id": "t",
                    "name": "record_brief",
                    "input": {"set_type": "x"},  # missing required fields
                }
            ],
        }
    )
    with pytest.raises(AnthropicResponseError):
        _parse_tool_use_brief(bad)


def test_parse_judgments_extracts_array():
    """Mirrors PhotoSift's `parse_judgments_extracts_array`."""
    resp = _make_judgments_response(["asset-A", "asset-B"])
    judgments = _parse_tool_use_judgments(resp)
    assert len(judgments) == 2
    assert judgments[0].asset_id == "asset-A"
    assert judgments[1].suggested_action.value == "include"


def test_parse_judgments_errors_when_missing_judgments_key():
    bad = MessagesResponse.model_validate(
        {
            "id": "m",
            "model": "claude-sonnet-4-6",
            "stop_reason": "tool_use",
            "usage": {},
            "content": [
                {
                    "type": "tool_use",
                    "id": "t",
                    "name": "record_judgments",
                    "input": {"not_judgments": []},
                }
            ],
        }
    )
    with pytest.raises(AnthropicResponseError):
        _parse_tool_use_judgments(bad)


# ---- MockTransport-driven tests ----


def _record_handler(captured: list[httpx.Request], response):
    """Build an httpx MockTransport handler that records the request
    and returns ``response`` (or calls a per-call function)."""
    if callable(response):
        def handler(req: httpx.Request) -> httpx.Response:
            captured.append(req)
            return response(req)
    else:
        def handler(req: httpx.Request) -> httpx.Response:
            captured.append(req)
            return response

    return handler


async def _run_with_mock_transport(
    transport: httpx.MockTransport, fn
):
    """Construct an AnthropicCuratorClient bound to the mock transport.

    The class normally builds its own httpx.AsyncClient on
    ``__aenter__``; we substitute one wired to the transport.
    """
    client = AnthropicCuratorClient(api_key="test-key", model="claude-sonnet-4-6")
    client._http = httpx.AsyncClient(  # type: ignore[attr-defined]
        base_url="https://api.anthropic.com",
        transport=transport,
        headers={
            "x-api-key": "test-key",
            "anthropic-version": ac.ANTHROPIC_VERSION,
            "content-type": "application/json",
        },
    )
    try:
        return await fn(client)
    finally:
        if client._http is not None:  # type: ignore[attr-defined]
            await client._http.aclose()  # type: ignore[attr-defined]
            client._http = None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_stage1_request_has_no_cache_control(tmp_path: Path):
    """Stage 1 runs once per run — no reuse to amortize, so no
    cache_control. PhotoSift's reference left it off; we do too."""
    captured: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _record_handler(captured, httpx.Response(200, json=_make_brief_response().model_dump()))
    )
    thumbs = _make_tiny_thumbs(tmp_path, 3)

    async def _go(client):
        return await client.run_stage1(
            candidate_count=10, sub_event_count=2, thumb_paths=thumbs
        )

    await _run_with_mock_transport(transport, _go)

    assert len(captured) == 1
    body = json.loads(captured[0].content)
    assert body["system"][0].get("cache_control") in (None, ...) or "cache_control" not in body["system"][0]


@pytest.mark.asyncio
async def test_stage2_request_has_ephemeral_cache_control(tmp_path: Path):
    """Structural invariant: Stage 2's cached prefix MUST carry
    ``cache_control: {"type": "ephemeral"}`` so subsequent Stage 2
    calls in the same run hit the cache. CLAUDE.md flags this as
    'structural, not optional'. Regressing it makes every call
    full-price."""
    captured: list[httpx.Request] = []
    asset_ids = ["asset-A", "asset-B", "asset-C"]
    transport = httpx.MockTransport(
        _record_handler(
            captured,
            httpx.Response(200, json=_make_judgments_response(asset_ids).model_dump()),
        )
    )
    thumbs = _make_tiny_thumbs(tmp_path, len(asset_ids))

    async def _go(client):
        return await client.run_stage2_subevent(
            brief=_brief(),
            thumb_paths=thumbs,
            tech_lines=[f"[{a}] sharpness=8/10" for a in asset_ids],
        )

    await _run_with_mock_transport(transport, _go)

    assert len(captured) == 1
    body = json.loads(captured[0].content)
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.asyncio
async def test_stage2_request_max_tokens_scales_per_frame(tmp_path: Path):
    """``max_tokens = 220 * len`` per PhotoSift's api.rs:178. Catches
    accidentally fixing max_tokens to a constant."""
    captured: list[httpx.Request] = []
    asset_ids = [f"asset-{i:02d}" for i in range(5)]
    transport = httpx.MockTransport(
        _record_handler(
            captured,
            httpx.Response(200, json=_make_judgments_response(asset_ids).model_dump()),
        )
    )
    thumbs = _make_tiny_thumbs(tmp_path, len(asset_ids))

    async def _go(client):
        return await client.run_stage2_subevent(
            brief=_brief(),
            thumb_paths=thumbs,
            tech_lines=[f"[{a}]" for a in asset_ids],
        )

    await _run_with_mock_transport(transport, _go)
    body = json.loads(captured[0].content)
    assert body["max_tokens"] == 220 * len(asset_ids)


@pytest.mark.asyncio
async def test_stage1_thumbnails_are_base64_image_blocks(tmp_path: Path):
    """Image content blocks must include base64 data — if we forget
    the encode, Anthropic 400s with 'invalid base64'."""
    captured: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _record_handler(
            captured, httpx.Response(200, json=_make_brief_response().model_dump())
        )
    )
    thumbs = _make_tiny_thumbs(tmp_path, 2)

    async def _go(client):
        return await client.run_stage1(
            candidate_count=4, sub_event_count=1, thumb_paths=thumbs
        )

    await _run_with_mock_transport(transport, _go)
    body = json.loads(captured[0].content)
    image_blocks = [
        b for b in body["messages"][0]["content"] if b.get("type") == "image"
    ]
    assert len(image_blocks) == 2
    for ib in image_blocks:
        assert ib["source"]["type"] == "base64"
        assert ib["source"]["media_type"] == "image/jpeg"
        # Round-trips cleanly: every char is valid base64.
        base64.b64decode(ib["source"]["data"], validate=True)


# ---- retry semantics ----


@pytest.mark.asyncio
async def test_does_not_retry_401(tmp_path: Path, monkeypatch):
    """401 is a config error — retry would just burn budget."""
    captured: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _record_handler(captured, httpx.Response(401, json={"error": "bad key"}))
    )

    sleeps: list[float] = []

    async def _no_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    thumbs = _make_tiny_thumbs(tmp_path, 1)

    async def _go(client):
        return await client.run_stage1(
            candidate_count=1, sub_event_count=1, thumb_paths=thumbs
        )

    with pytest.raises(AnthropicAuthError):
        await _run_with_mock_transport(transport, _go)

    assert len(captured) == 1
    assert sleeps == []  # no backoff fired


@pytest.mark.asyncio
async def test_retry_honors_retry_after(tmp_path: Path, monkeypatch):
    """429 with retry-after: 2 → sleep 2s, then succeed on second
    attempt. The default backoff for attempt 0 is 1.0s, so a non-1.0
    sleep proves we honored the header."""
    asset_ids = ["asset-A"]
    success_resp = httpx.Response(
        200, json=_make_judgments_response(asset_ids).model_dump()
    )
    rate_limited = httpx.Response(
        429,
        headers={"retry-after": "2"},
        json={"error": "slow down"},
    )
    call_count = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return rate_limited if call_count["n"] == 1 else success_resp

    transport = httpx.MockTransport(handler)

    sleeps: list[float] = []

    async def _no_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    thumbs = _make_tiny_thumbs(tmp_path, len(asset_ids))

    async def _go(client):
        return await client.run_stage2_subevent(
            brief=_brief(),
            thumb_paths=thumbs,
            tech_lines=[f"[{a}]" for a in asset_ids],
        )

    await _run_with_mock_transport(transport, _go)

    assert call_count["n"] == 2
    assert sleeps == [2.0]  # retry-after honored, not the default 1.0


@pytest.mark.asyncio
async def test_retry_falls_back_to_backoff_when_no_header(
    tmp_path: Path, monkeypatch
):
    """500 with no retry-after → fall back to the configured backoff
    (1.0s for attempt 0)."""
    asset_ids = ["asset-A"]
    success = httpx.Response(
        200, json=_make_judgments_response(asset_ids).model_dump()
    )
    server_err = httpx.Response(500, json={"error": "boom"})
    call_count = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return server_err if call_count["n"] == 1 else success

    transport = httpx.MockTransport(handler)

    sleeps: list[float] = []

    async def _no_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    thumbs = _make_tiny_thumbs(tmp_path, len(asset_ids))

    async def _go(client):
        return await client.run_stage2_subevent(
            brief=_brief(),
            thumb_paths=thumbs,
            tech_lines=[f"[{a}]" for a in asset_ids],
        )

    await _run_with_mock_transport(transport, _go)
    assert call_count["n"] == 2
    assert sleeps == [1.0]


# ---------------------------------------------------------------------------
# Magic-byte media type detection (regression: Immich v2 thumbnail format)
# ---------------------------------------------------------------------------


def test_media_type_detects_jpeg_from_magic_bytes():
    """JPEG starts with FF D8 FF — the canonical SOI marker."""
    assert ac._media_type_for_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF") == "image/jpeg"


def test_media_type_detects_webp_from_magic_bytes():
    """WebP is RIFF + 4-byte size + 'WEBP'. This is the case that broke
    on the homelab smoke (2026-05-05) — Immich v2's ``size=thumbnail``
    endpoint serves WebP regardless of the saved-with extension. The
    extension-based detector returned ``image/jpeg`` and Anthropic
    rejected the entire Stage 1 call with a clear "image was specified
    using image/jpeg, but the image appears to be image/webp" error."""
    raw = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"VP8 " + b"\x00" * 8
    assert ac._media_type_for_bytes(raw) == "image/webp"


def test_media_type_detects_png_from_magic_bytes():
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    assert ac._media_type_for_bytes(raw) == "image/png"


def test_media_type_detects_gif_from_magic_bytes():
    assert ac._media_type_for_bytes(b"GIF89a" + b"\x00" * 16) == "image/gif"
    assert ac._media_type_for_bytes(b"GIF87a" + b"\x00" * 16) == "image/gif"


def test_media_type_unknown_falls_back_to_jpeg():
    """Defensive: if Immich ever ships a format we don't recognize the
    fallthrough should be JPEG (Anthropic's widest-compat value),
    matching the original behaviour."""
    assert ac._media_type_for_bytes(b"BMxxxxxxxxxxx") == "image/jpeg"


def test_thumbs_to_image_blocks_picks_per_file_media_type(tmp_path):
    """Mixed-format batch: a JPEG, a WebP, and a PNG in the same call.
    Each image block should declare the correct type independently —
    bug would manifest as Anthropic 400-ing the whole call."""
    jpeg = tmp_path / "a.jpg"
    jpeg.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 100)
    # WebP saved with a .jpg extension — exactly the scenario the
    # extension-based detector got wrong.
    webp = tmp_path / "b.jpg"
    webp.write_bytes(
        b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"VP8 " + b"\x00" * 100
    )
    png = tmp_path / "c.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

    blocks = ac._thumbs_to_image_blocks([jpeg, webp, png])
    assert [b.source.media_type for b in blocks] == [
        "image/jpeg",
        "image/webp",
        "image/png",
    ]
