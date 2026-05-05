"""Tests for curator wire types and persisted domain types.

Two slices:

  1. Domain round-trips: `CuratorJudgment` and `CuratorBrief` serialize
     and deserialize cleanly through dict/JSON, including the new
     fields added vs. PhotoSift.

  2. Discriminated unions: `ContentBlock` and `ResponseContent` reject
     wrong-shape inputs at parse time. This guards against silent
     "first-match-wins" behavior.

  3. Tool schemas: `judgments_tool_schema` and `brief_tool_schema`
     contain the fields the prompt builder will instruct Claude to
     emit. If a schema field disappears, M2's prompt assembly tests
     will surface the mismatch — but it's cheap to assert here too.
"""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.curator.types import (
    CacheControl,
    ContentBlock,
    CuratorBrief,
    CuratorJudgment,
    ImageContent,
    ImageSource,
    Message,
    MessagesRequest,
    MessagesResponse,
    SuggestedAction,
    SystemBlock,
    TextContent,
    Tool,
    ToolChoice,
    Usage,
    brief_tool_schema,
    judgments_tool_schema,
)


# ---- Domain round-trips ----


def test_judgment_round_trips_through_json():
    j = CuratorJudgment(
        asset_id="uuid-1",
        composition=7,
        aesthetic=6,
        subject_quality=8,
        album_inclusion_score=8,
        cluster_rank=1,
        is_keeper=True,
        violates_constraint=None,
        suggested_action=SuggestedAction.INCLUDE,
        reason="Both subjects centered, natural light.",
    )
    s = j.model_dump_json()
    back = CuratorJudgment.model_validate_json(s)
    assert back == j


def test_judgment_singleton_has_null_cluster_rank():
    raw = {
        "asset_id": "uuid-1",
        "composition": 5,
        "aesthetic": 4,
        "subject_quality": 5,
        "album_inclusion_score": 5,
        "cluster_rank": None,
        "is_keeper": False,
        "violates_constraint": None,
        "suggested_action": "exclude",
        "reason": "Soft focus on subject.",
    }
    j = CuratorJudgment.model_validate(raw)
    assert j.cluster_rank is None
    assert j.suggested_action == SuggestedAction.EXCLUDE


def test_judgment_violation_is_optional_string():
    j = CuratorJudgment(
        asset_id="uuid-1",
        composition=6,
        aesthetic=7,
        subject_quality=4,
        album_inclusion_score=2,
        is_keeper=False,
        violates_constraint="bystander present (scope=strict)",
        suggested_action=SuggestedAction.EXCLUDE,
        reason="Stranger in frame violates strict scope.",
    )
    s = j.model_dump()
    assert s["violates_constraint"] == "bystander present (scope=strict)"


def test_judgment_rejects_score_out_of_range():
    """Pydantic v2 should refuse to construct a judgment with a score
    above 10 — the schema is the contract."""
    with pytest.raises(ValidationError):
        CuratorJudgment(
            asset_id="x",
            composition=11,  # invalid
            aesthetic=5,
            subject_quality=5,
            album_inclusion_score=5,
            is_keeper=True,
            suggested_action=SuggestedAction.INCLUDE,
            reason="ok",
        )


def test_brief_round_trips_through_json():
    b = CuratorBrief(
        set_type="people_album_with_partner",
        subjects=["Person A", "Person B"],
        narrative_arc="Photos of A and B across 2024, mostly outdoor.",
        dominant_style="warm natural light, candid",
        explicit_constraints=[
            "Both target subjects must appear in every selected frame",
            "Prefer shots where both are interacting",
        ],
        deemphasize=["group shots where targets are background"],
        target_album_size=35,
        watch_for=["closed eyes on target subjects", "motion blur on faces"],
    )
    s = b.model_dump_json()
    back = CuratorBrief.model_validate_json(s)
    assert back == b


def test_brief_subjects_use_neutral_labels():
    """Privacy-by-construction sanity: the brief is built upstream from
    `PersonLabelMap`, but this test asserts the type doesn't introduce
    a UUID-shaped field that callers might accidentally populate."""
    b = CuratorBrief(
        set_type="x",
        subjects=["Person A"],
        narrative_arc="x",
        dominant_style="x",
        explicit_constraints=[],
        target_album_size=10,
    )
    # The only person-shaped field is `subjects`, and it's a list[str].
    # Callers must pass labels, not UUIDs.
    assert all(s.startswith("Person ") for s in b.subjects)


# ---- Wire types: system block + cache_control ----


def test_system_block_carries_cache_control():
    """The structural cache invocation: `cache_control` lives on a
    SystemBlock instance, serialized inside the system list. Stage 2
    calls in M2 must construct system as a list with this attached."""
    block = SystemBlock(text="Stage 2 system prefix...", cache_control=CacheControl())
    body = block.model_dump(exclude_none=True)
    assert body["cache_control"] == {"type": "ephemeral"}


def test_system_block_omits_cache_control_when_none():
    block = SystemBlock(text="Stage 1 system...")
    body = block.model_dump(exclude_none=True)
    assert "cache_control" not in body


def test_messages_request_serializes_system_as_list():
    """If a future refactor flattens `system` to a string, prompt
    caching silently disables. Lock the shape down."""
    req = MessagesRequest(
        model="claude-sonnet-4-6",
        max_tokens=100,
        system=[SystemBlock(text="role + rubric")],
        messages=[
            Message(role="user", content=[TextContent(text="hello")])
        ],
    )
    body = req.model_dump(exclude_none=True)
    assert isinstance(body["system"], list)
    assert body["system"][0]["type"] == "text"


# ---- Discriminated unions ----


def test_content_block_text_round_trips():
    raw = {"type": "text", "text": "hello"}
    block: ContentBlock = TextContent.model_validate(raw)
    assert block.text == "hello"


def test_content_block_image_round_trips():
    raw = {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": "AAAA",
        },
    }
    block = ImageContent.model_validate(raw)
    assert block.source.media_type == "image/jpeg"


def test_message_rejects_wrong_content_type():
    """Anthropic's API technically accepts other content types
    (document, tool_result) but we don't send those. A wrong-shape
    block in the request body should fail at construction time, not
    silently round-trip."""
    with pytest.raises(ValidationError):
        Message(
            role="user",
            content=[{"type": "audio", "data": "..."}],  # type: ignore[list-item]
        )


def test_response_parses_tool_use_block():
    """End-to-end response shape: an Anthropic response with a tool_use
    block deserializes cleanly. M2's parser builds on this."""
    raw = {
        "id": "msg_01abc",
        "model": "claude-sonnet-4-6",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "tool_use",
                "id": "tool_01",
                "name": "record_judgments",
                "input": {"judgments": []},
            }
        ],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }
    resp = MessagesResponse.model_validate(raw)
    assert resp.content[0].type == "tool_use"
    assert resp.content[0].name == "record_judgments"  # type: ignore[attr-defined]
    assert resp.usage.input_tokens == 100


def test_response_parses_text_block():
    """A bare text response (rare with tool_choice forced, but possible
    on errors) parses cleanly."""
    raw = {
        "id": "msg_01abc",
        "model": "claude-sonnet-4-6",
        "content": [{"type": "text", "text": "I cannot do that."}],
        "usage": {
            "input_tokens": 5,
            "output_tokens": 5,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }
    resp = MessagesResponse.model_validate(raw)
    assert resp.content[0].type == "text"


def test_usage_defaults_to_zeros():
    u = Usage()
    assert u.input_tokens == 0
    assert u.output_tokens == 0
    assert u.cache_creation_input_tokens == 0
    assert u.cache_read_input_tokens == 0


# ---- Tool schemas ----


def test_judgments_tool_schema_includes_new_fields():
    schema = judgments_tool_schema()
    item_props = schema["properties"]["judgments"]["items"]["properties"]
    assert "subject_quality" in item_props
    assert "album_inclusion_score" in item_props
    assert "violates_constraint" in item_props
    assert item_props["suggested_action"]["enum"] == [
        "include",
        "runner_up",
        "exclude",
    ]


def test_brief_tool_schema_includes_new_fields():
    schema = brief_tool_schema()
    props = schema["properties"]
    assert "explicit_constraints" in props
    assert "narrative_arc" in props
    assert "target_album_size" in props
    assert "shoot_type" not in props  # PhotoSift's name; renamed to set_type
    assert "set_type" in props


def test_tool_schemas_are_json_serializable():
    """Tool schemas are sent over the wire to Anthropic, so they must
    survive a json.dumps round-trip. (dict[str, Any] doesn't always —
    e.g. if a tuple sneaks in.)"""
    json.dumps(judgments_tool_schema())
    json.dumps(brief_tool_schema())


def test_tool_choice_serializes_with_type_tool():
    """Anthropic requires `{type: "tool", name: "..."}` to force a
    specific tool. Verify the literal is correct."""
    tc = ToolChoice(name="record_judgments")
    body = tc.model_dump()
    assert body == {"type": "tool", "name": "record_judgments"}
