"""Async Anthropic Messages API client.

Ported from PhotoSift's ``docs/photosift_reference/api.rs`` but adapted
for our types and async-httpx style. Two structural correctness rules
that this module exists to enforce:

1. **Stage 2 system block carries ``cache_control: ephemeral``.** Stage
   2 is called once per sub-event within a run and the system spine
   (Stage 1 brief inlined into the prompt) is identical across those
   calls. Without the cache marker, every call pays full input price.
   The ``stage2_system_request`` builder is the one chokepoint that sets
   this; the regression test in ``tests/test_anthropic_client.py``
   asserts it.

2. **Stage 1 system block does NOT carry ``cache_control``.** Stage 1
   runs once per run; there's nothing to amortize. PhotoSift's reference
   left it off; we do too.

Per ``docs/DECISIONS.md`` D-future-2, prompt caching went GA in 2026 —
the historical ``anthropic-beta: prompt-caching-2024-07-31`` header is
no longer required and we don't send it.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
from pydantic import ValidationError

from app.curator.prompts import (
    BRIEF_TOOL_NAME,
    CURRENT_PROMPT_VERSION,
    JUDGMENTS_TOOL_NAME,
    stage1_system,
    stage1_user_text,
    stage2_system,
    stage2_user_text,
)
from app.curator.types import (
    CacheControl,
    CuratorBrief,
    CuratorJudgment,
    ImageContent,
    ImageSource,
    Message,
    MessagesRequest,
    MessagesResponse,
    SystemBlock,
    TextContent,
    Tool,
    ToolChoice,
    ToolUseResponseContent,
    Usage,
    brief_tool_schema,
    judgments_tool_schema,
)

log = logging.getLogger(__name__)

API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_TIMEOUT_S = 120.0

# Backoff schedule on 429 / 5xx, in seconds. ``retry-after`` overrides
# when present.
_BACKOFF_SECS: tuple[float, ...] = (1.0, 4.0, 16.0)

# Stage 2 max_tokens budget per frame. PhotoSift's reference uses
# ``220 * cluster_size`` (``api.rs:178``); the partitioner caps cluster
# size at 30 (D2), so peak Stage 2 max_tokens ≈ 6,600 — well under
# Sonnet's output cap.
_STAGE2_TOKENS_PER_FRAME = 220
# Stage 1 budget — one shot, no per-frame scaling needed.
_STAGE1_MAX_TOKENS = 1500


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class BriefResult:
    """One Stage 1 call result. Used by the orchestrator to persist the
    brief and feed it into Stage 2 calls."""

    brief: CuratorBrief
    usage: Usage
    model: str
    prompt_version: int = CURRENT_PROMPT_VERSION


@dataclass
class JudgmentBatch:
    """One Stage 2 call result for one sub-event."""

    judgments: list[CuratorJudgment]
    usage: Usage
    model: str
    prompt_version: int = CURRENT_PROMPT_VERSION


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AnthropicAPIError(Exception):
    """Raised when Anthropic returns a non-success status that retry
    can't fix (or when retries are exhausted). ``status`` is None on
    pure network errors."""

    def __init__(self, status: Optional[int], message: str):
        super().__init__(message)
        self.status = status


class AnthropicAuthError(AnthropicAPIError):
    """401 specifically. We never retry these — they're a config issue."""


class AnthropicResponseError(AnthropicAPIError):
    """The API returned 200 but the response shape was wrong for our
    usage (no tool_use block, judgment count mismatch, etc.). The caller
    decides whether to retry once with a stricter reminder (M3b)."""


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class AnthropicCuratorClient:
    """One client per run. Use as an async context manager so the
    underlying httpx pool is reused across Stage 1 + every Stage 2 call.

    Usage:

        async with AnthropicCuratorClient(api_key, model) as client:
            brief_result = await client.run_stage1(...)
            for sub_event in sub_events:
                batch = await client.run_stage2_subevent(brief_result.brief, ...)
    """

    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model
        self._http: Optional[httpx.AsyncClient] = None

    async def __aenter__(self) -> "AnthropicCuratorClient":
        self._http = httpx.AsyncClient(
            base_url="https://api.anthropic.com",
            timeout=DEFAULT_TIMEOUT_S,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
        )
        return self

    async def __aexit__(self, *_exc) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ---- Probes ----

    async def test_connection(self) -> None:
        """Single-token probe for the Settings page. Distinguishes 401
        (bad key — surface to the user) from other failures (network /
        500). The probe is a regular Messages request — Anthropic has no
        cheaper "auth check" endpoint."""
        if self._http is None:
            raise RuntimeError("Use AnthropicCuratorClient as a context manager")
        req = MessagesRequest(
            model=self.model,
            max_tokens=8,
            system=[SystemBlock(text="You ping. The user pongs.")],
            messages=[
                Message(role="user", content=[TextContent(text="ping")])
            ],
        )
        await self._send_with_retries(req)

    # ---- Stage 1 ----

    async def run_stage1(
        self,
        candidate_count: int,
        sub_event_count: int,
        thumb_paths: list[Path],
        addendum: str = "",
    ) -> BriefResult:
        """One-shot brief call. ``addendum`` is the per-mode text
        appended to the generic Stage 1 system spine — for people-mode
        runs that's ``stage1_people_addendum(spec, label_map)`` from
        ``app.curator.people_prompts``."""
        if self._http is None:
            raise RuntimeError("Use AnthropicCuratorClient as a context manager")

        system_text = stage1_system()
        if addendum:
            system_text = f"{system_text}\n\n{addendum}"

        user_content: list = [
            TextContent(text=stage1_user_text(candidate_count, sub_event_count))
        ]
        user_content.extend(_thumbs_to_image_blocks(thumb_paths))

        # Stage 1: NO cache_control. Runs once per run; nothing to
        # amortize.
        req = MessagesRequest(
            model=self.model,
            max_tokens=_STAGE1_MAX_TOKENS,
            system=[SystemBlock(text=system_text)],
            messages=[Message(role="user", content=user_content)],
            tools=[
                Tool(
                    name=BRIEF_TOOL_NAME,
                    description="Persist the run characterization.",
                    input_schema=brief_tool_schema(),
                )
            ],
            tool_choice=ToolChoice(name=BRIEF_TOOL_NAME),
        )

        resp = await self._send_with_retries(req)
        brief = _parse_tool_use_brief(resp)
        return BriefResult(brief=brief, usage=resp.usage, model=resp.model)

    # ---- Stage 2 ----

    async def run_stage2_subevent(
        self,
        brief: CuratorBrief,
        thumb_paths: list[Path],
        tech_lines: list[str],
        addendum: str = "",
        extra_user_text: str = "",
    ) -> JudgmentBatch:
        """One Stage 2 call for one sub-event. The system block carries
        ``cache_control: ephemeral`` so subsequent Stage 2 calls in this
        run hit the prompt cache (5-minute TTL).

        ``addendum`` is the per-mode rubric text appended to the cached
        prefix — for people-mode runs that's
        ``stage2_people_addendum()``. The addendum sits *inside* the
        cached block so it's part of the cache prefix.

        ``extra_user_text`` is appended to the user message (NOT the
        cached system block) — used by the pipeline's wrong-shape
        retry to inject a stricter reminder without busting the cache.
        Empty by default. See ``docs/DECISIONS.md`` D9.
        """
        if self._http is None:
            raise RuntimeError("Use AnthropicCuratorClient as a context manager")

        if len(thumb_paths) != len(tech_lines):
            raise ValueError(
                f"thumb_paths ({len(thumb_paths)}) and tech_lines "
                f"({len(tech_lines)}) length mismatch"
            )

        system_text = stage2_system(brief)
        if addendum:
            system_text = f"{system_text}\n\n{addendum}"

        user_text = stage2_user_text(len(thumb_paths), tech_lines)
        if extra_user_text:
            user_text = f"{user_text}\n\n{extra_user_text}"
        user_content: list = [TextContent(text=user_text)]
        user_content.extend(_thumbs_to_image_blocks(thumb_paths))

        # Stage 2: cache_control: ephemeral on the single system block.
        # This is the structural cache invocation — getting it wrong
        # silently makes every Stage 2 call full-price.
        req = MessagesRequest(
            model=self.model,
            max_tokens=_STAGE2_TOKENS_PER_FRAME * len(thumb_paths),
            system=[
                SystemBlock(text=system_text, cache_control=CacheControl())
            ],
            messages=[Message(role="user", content=user_content)],
            tools=[
                Tool(
                    name=JUDGMENTS_TOOL_NAME,
                    description="Persist per-frame judgments for this sub-event.",
                    input_schema=judgments_tool_schema(),
                )
            ],
            tool_choice=ToolChoice(name=JUDGMENTS_TOOL_NAME),
        )

        resp = await self._send_with_retries(req)
        judgments = _parse_tool_use_judgments(resp)
        return JudgmentBatch(
            judgments=judgments, usage=resp.usage, model=resp.model
        )

    # ---- Internals ----

    async def _send_with_retries(
        self, req: MessagesRequest
    ) -> MessagesResponse:
        """POST /v1/messages with backoff on 429/5xx. Honors
        ``retry-after`` when present; never retries 401."""
        assert self._http is not None
        body = req.model_dump(mode="json", exclude_none=True)

        last_err: Optional[Exception] = None
        for attempt in range(len(_BACKOFF_SECS) + 1):
            try:
                resp = await self._http.post("/v1/messages", json=body)
            except httpx.HTTPError as e:
                if attempt == len(_BACKOFF_SECS):
                    raise AnthropicAPIError(None, f"network error: {e}") from e
                log.warning(
                    "Anthropic network error (attempt %d): %s", attempt, e
                )
                last_err = e
                await asyncio.sleep(_BACKOFF_SECS[attempt])
                continue

            status = resp.status_code
            if status == 401:
                raise AnthropicAuthError(401, _short_body(resp))
            if status == 200:
                try:
                    return MessagesResponse.model_validate(resp.json())
                except ValidationError as e:
                    raise AnthropicResponseError(
                        200, f"could not parse 200 response: {e}"
                    ) from e

            retryable = status == 429 or 500 <= status < 600
            if not retryable or attempt == len(_BACKOFF_SECS):
                raise AnthropicAPIError(status, _short_body(resp))

            wait = _retry_after_seconds(resp) or _BACKOFF_SECS[attempt]
            log.warning(
                "Anthropic %d (attempt %d), sleeping %.1fs", status, attempt, wait
            )
            last_err = AnthropicAPIError(status, _short_body(resp))
            await asyncio.sleep(wait)

        # Unreachable in practice — the loop either returns or raises.
        raise AnthropicAPIError(None, f"retry loop exhausted: {last_err}")


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _short_body(resp: httpx.Response) -> str:
    """Truncated body for error messages — Anthropic responses can be
    large and unhelpful; the first 400 chars are usually enough to
    diagnose."""
    try:
        body = resp.text
    except Exception:
        body = "<unreadable>"
    return body[:400]


def _retry_after_seconds(resp: httpx.Response) -> Optional[float]:
    """Parse the ``retry-after`` header (seconds form). HTTP also
    allows an HTTP-date form; Anthropic uses seconds."""
    raw = resp.headers.get("retry-after")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _thumbs_to_image_blocks(paths: list[Path]) -> list[ImageContent]:
    """Read each thumbnail from disk and wrap as an Anthropic image
    content block. Media type is detected from the file's magic bytes
    — Immich v2 serves WebP from the thumbnail/preview endpoints
    regardless of the saved-with extension, and Anthropic rejects the
    request with a clear "image was specified using image/jpeg media
    type, but the image appears to be image/webp" if we mis-declare."""
    out: list[ImageContent] = []
    for p in paths:
        raw = p.read_bytes()
        media_type = _media_type_for_bytes(raw)
        data = base64.standard_b64encode(raw).decode("ascii")
        out.append(
            ImageContent(source=ImageSource(media_type=media_type, data=data))
        )
    return out


def _media_type_for_bytes(data: bytes) -> str:
    """Detect media type from the first 12 bytes — enough to
    disambiguate every format Anthropic's image content block accepts.

    Why magic-byte rather than extension: Immich v2's thumbnail and
    preview endpoints emit WebP by default but the prefetcher writes
    them with a ``.jpg`` suffix (`services/thumbnails.py`). An
    extension-based check mis-declared every Stage 1 / Stage 2 image
    as JPEG and the Anthropic API rejected the call before the model
    ever saw a frame. Bug surfaced on the homelab smoke 2026-05-05."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    # Unknown header. JPEG is the widest-compat fallback among
    # Anthropic's accepted set; if Immich ever ships another format
    # this is the place to add it.
    return "image/jpeg"


def _parse_tool_use_brief(resp: MessagesResponse) -> CuratorBrief:
    """Find the ``record_brief`` tool_use block and validate its input
    against ``CuratorBrief``."""
    for block in resp.content:
        if (
            isinstance(block, ToolUseResponseContent)
            and block.name == BRIEF_TOOL_NAME
        ):
            try:
                return CuratorBrief.model_validate(block.input)
            except ValidationError as e:
                raise AnthropicResponseError(
                    200,
                    f"Stage 1 tool input failed CuratorBrief validation: {e}",
                ) from e
    raise AnthropicResponseError(
        200,
        f"Stage 1 response had no `{BRIEF_TOOL_NAME}` tool_use block",
    )


def _parse_tool_use_judgments(
    resp: MessagesResponse,
) -> list[CuratorJudgment]:
    """Find the ``record_judgments`` tool_use block and validate the
    ``judgments`` array against ``CuratorJudgment``."""
    for block in resp.content:
        if (
            isinstance(block, ToolUseResponseContent)
            and block.name == JUDGMENTS_TOOL_NAME
        ):
            raw = block.input.get("judgments")
            if not isinstance(raw, list):
                raise AnthropicResponseError(
                    200,
                    "Stage 2 tool input missing `judgments` list",
                )
            try:
                return [CuratorJudgment.model_validate(j) for j in raw]
            except ValidationError as e:
                raise AnthropicResponseError(
                    200,
                    f"Stage 2 tool input failed CuratorJudgment validation: {e}",
                ) from e
    raise AnthropicResponseError(
        200,
        f"Stage 2 response had no `{JUDGMENTS_TOOL_NAME}` tool_use block",
    )


# Re-export for tests that want to assert on these names without
# importing from prompts.py.
__all__ = [
    "AnthropicAPIError",
    "AnthropicAuthError",
    "AnthropicCuratorClient",
    "AnthropicResponseError",
    "BRIEF_TOOL_NAME",
    "BriefResult",
    "JUDGMENTS_TOOL_NAME",
    "JudgmentBatch",
]
