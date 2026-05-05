"""Anthropic Messages API wire types + persisted curator domain types.

Pydantic v2 port of `docs/photosift_reference/types.rs`. The wire types
mirror the Anthropic API exactly (kept narrow — only the fields we send
or read). The domain types (`CuratorBrief`, `CuratorJudgment`) extend
PhotoSift's equivalents per `docs/SPEC.md` §7.1 (brief) and §7.2
(judgment).

Two structural decisions worth re-stating:

  1. The system field on `MessagesRequest` is a *list* of `SystemBlock`,
     not a plain string. This is required for `cache_control` to attach.
     If a future refactor flattens system to a string, prompt caching
     silently disables and every Stage 2 call goes full price.
     `CLAUDE.md` flags this; `tests/test_curator_anthropic_client.py`
     in M2 will assert the structure.

  2. `ContentBlock` and `ResponseContent` are discriminated unions on
     the `type` field. Wrong-shape responses fail at parse time with a
     specific error rather than silently picking the wrong branch.
"""
from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, Field


# ---- Persisted domain types (extended from PhotoSift's per SPEC §7) ----


class SuggestedAction(str, Enum):
    """Per-frame action recommendation from Stage 2.

    Renamed from PhotoSift's `pick / keep / reject` triad because the
    user's terminal action in Immich Curator is "is this in my album or
    not?" — there's no Lightroom-style three-way flag system to mirror.
    """

    INCLUDE = "include"  # ≈ PhotoSift `pick`
    RUNNER_UP = "runner_up"  # ≈ PhotoSift `keep`
    EXCLUDE = "exclude"  # ≈ PhotoSift `reject`


class CuratorJudgment(BaseModel):
    """One Stage 2 judgment for one asset. Extended from PhotoSift's
    `CuratorJudgment` per `SPEC.md` §7.2."""

    asset_id: str
    composition: int = Field(ge=0, le=10)
    aesthetic: int = Field(ge=0, le=10)
    # NEW vs PhotoSift: how well the *target* is rendered (people-mode
    # focus). In other modes collapses into composition.
    subject_quality: int = Field(ge=0, le=10)
    # NEW vs PhotoSift: fitness for *this album given intent and
    # constraints*, distinct from `is_keeper` which is "good photo
    # standalone."
    album_inclusion_score: int = Field(ge=0, le=10)
    # 1-based rank within the sub-event, 1=best. None for sub-events of 1.
    cluster_rank: Optional[int] = Field(default=None, ge=1)
    is_keeper: bool
    # Non-null string if a hard constraint is violated (e.g. "scope=strict
    # but bystander present"). Stage 3 drops these regardless of score.
    violates_constraint: Optional[str] = None
    suggested_action: SuggestedAction
    # One short sentence from Stage 2; surfaced verbatim in the review UI.
    reason: str = Field(max_length=220)


class CuratorBrief(BaseModel):
    """Stage 1 output. Renamed from PhotoSift's `ShootSummary` and
    extended per `SPEC.md` §7.1 with `narrative_arc`,
    `explicit_constraints`, `deemphasize`, `target_album_size`.

    Inlined into the Stage 2 system prompt (the cached prefix). Subjects
    are named via `PersonLabelMap` labels ("Person A") in people mode —
    never UUIDs, never display names.
    """

    set_type: str  # short snake/kebab token, e.g. "people_album_with_partner"
    subjects: list[str]  # neutral labels in people mode
    narrative_arc: str  # 1–2 sentences
    dominant_style: str  # 1 phrase
    # The hard rules Stage 2 must obey. People-mode boolean + scope are
    # injected here so Stage 2 sees them as constraints, not config.
    explicit_constraints: list[str]
    deemphasize: list[str] = Field(default_factory=list)
    target_album_size: int = Field(ge=1)
    watch_for: list[str] = Field(default_factory=list)


# ---- Anthropic Messages API request/response wire types ----


class CacheControl(BaseModel):
    """Marks a content block as cacheable. The only kind we use is
    'ephemeral' (5-minute TTL). Stage 2's system block carries this so
    per-sub-event Stage 2 calls share the cached prefix."""

    type: Literal["ephemeral"] = "ephemeral"


class SystemBlock(BaseModel):
    """One block of the system prompt. Anthropic accepts both a plain
    string and an array of these; we always send the array form because
    `cache_control` requires the array structure."""

    type: Literal["text"] = "text"
    text: str
    cache_control: Optional[CacheControl] = None


class TextContent(BaseModel):
    """User/assistant text content block."""

    type: Literal["text"] = "text"
    text: str


class ImageSource(BaseModel):
    """Base64-inlined image. Other source types (url, file_id) exist in
    Anthropic's API but we only send local thumbnails."""

    type: Literal["base64"] = "base64"
    media_type: Literal["image/jpeg", "image/png", "image/webp", "image/gif"]
    data: str  # base64-encoded


class ImageContent(BaseModel):
    type: Literal["image"] = "image"
    source: ImageSource


# Discriminated union — wrong shape fails loudly at parse time.
ContentBlock = Annotated[
    Union[TextContent, ImageContent], Field(discriminator="type")
]


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: list[ContentBlock]


class Tool(BaseModel):
    """Tool declaration. The schema is built once and reused across calls."""

    name: str
    description: str
    input_schema: dict[str, Any]


class ToolChoice(BaseModel):
    """Force a specific tool to be called. We always force, never let the
    model respond with prose — the JSON schema is the contract."""

    type: Literal["tool"] = "tool"
    name: str


class MessagesRequest(BaseModel):
    """Outbound Messages API request body. `system` is always a list (see
    module docstring)."""

    model: str
    max_tokens: int = Field(ge=1)
    system: list[SystemBlock]
    messages: list[Message]
    tools: Optional[list[Tool]] = None
    tool_choice: Optional[ToolChoice] = None

    model_config = {"protected_namespaces": ()}  # `model` is API-defined


# ---- Response side ----


class TextResponseContent(BaseModel):
    type: Literal["text"] = "text"
    text: str


class ToolUseResponseContent(BaseModel):
    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


ResponseContent = Annotated[
    Union[TextResponseContent, ToolUseResponseContent],
    Field(discriminator="type"),
]


class Usage(BaseModel):
    """Token accounting from one API call. Cache fields are reported only
    when prompt caching is active. Cost computation in `cost.py` uses all
    four."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


class MessagesResponse(BaseModel):
    """Inbound response. Extra fields (id, model, stop_reason) are kept
    so callers can log them; the parser in M2 only needs `content` and
    `usage`."""

    id: str
    model: str
    content: list[ResponseContent]
    usage: Usage
    stop_reason: Optional[str] = None

    model_config = {"protected_namespaces": ()}


# ---- Tool schemas ----


def judgments_tool_schema() -> dict[str, Any]:
    """JSON schema for the `record_judgments` tool input. Built once and
    reused across every Stage 2 call. Extended from PhotoSift's schema
    per `SPEC.md` §7.2: `subject_quality`, `album_inclusion_score`,
    `violates_constraint`, and the renamed `suggested_action` enum."""
    return {
        "type": "object",
        "properties": {
            "judgments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "asset_id": {"type": "string"},
                        "composition": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 10,
                        },
                        "aesthetic": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 10,
                        },
                        "subject_quality": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 10,
                        },
                        "album_inclusion_score": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 10,
                        },
                        "cluster_rank": {
                            "type": ["integer", "null"],
                            "minimum": 1,
                        },
                        "is_keeper": {"type": "boolean"},
                        "violates_constraint": {
                            "type": ["string", "null"],
                        },
                        "suggested_action": {
                            "type": "string",
                            "enum": ["include", "runner_up", "exclude"],
                        },
                        "reason": {"type": "string", "maxLength": 220},
                    },
                    "required": [
                        "asset_id",
                        "composition",
                        "aesthetic",
                        "subject_quality",
                        "album_inclusion_score",
                        "is_keeper",
                        "suggested_action",
                        "reason",
                    ],
                },
            }
        },
        "required": ["judgments"],
    }


def brief_tool_schema() -> dict[str, Any]:
    """JSON schema for the `record_brief` tool input. Renamed from
    PhotoSift's `record_shoot_summary`; the rename forces a
    `CURRENT_PROMPT_VERSION` bump in M2 because the prompt body
    references the tool by name."""
    return {
        "type": "object",
        "properties": {
            "set_type": {"type": "string"},
            "subjects": {"type": "array", "items": {"type": "string"}},
            "narrative_arc": {"type": "string"},
            "dominant_style": {"type": "string"},
            "explicit_constraints": {
                "type": "array",
                "items": {"type": "string"},
            },
            "deemphasize": {"type": "array", "items": {"type": "string"}},
            "target_album_size": {"type": "integer", "minimum": 1},
            "watch_for": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "set_type",
            "subjects",
            "narrative_arc",
            "dominant_style",
            "explicit_constraints",
            "target_album_size",
        ],
    }
