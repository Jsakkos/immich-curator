"""Tests for the generic Stage 1/2 prompt spine.

The structural cache-control assertions live in
``test_anthropic_client.py`` (they're enforced at the request-builder
level, not in the prompt strings themselves). This file validates
content invariants — that the rubric mentions the SPEC §7.2 fields,
that brief fields land in the rendered Stage 2 system text, and that
the prompt version reflects the day-one bump from PhotoSift.
"""
from __future__ import annotations

from app.curator.prompts import (
    BRIEF_TOOL_NAME,
    CURRENT_PROMPT_VERSION,
    JUDGMENTS_TOOL_NAME,
    stage1_system,
    stage1_user_text,
    stage2_system,
    stage2_user_text,
)
from app.curator.types import CuratorBrief


def _brief() -> CuratorBrief:
    return CuratorBrief(
        set_type="family_trip",
        subjects=["Person A", "Person B"],
        narrative_arc="A weekend in Reykjavik with stops at Hallgrimskirkja and Þingvellir.",
        dominant_style="overcast moody natural light",
        explicit_constraints=["no eyes-closed frames", "one image per dish"],
        deemphasize=["parking lots", "duplicates of the food shot"],
        target_album_size=24,
        watch_for=["leash visible", "reflections of phone screens"],
    )


# ---- Versioning ----


def test_prompt_version_is_two_on_day_one():
    """D-future-3: bumped from PhotoSift's 1 because the Stage 1 tool
    name changed and the Stage 2 rubric carries new fields."""
    assert CURRENT_PROMPT_VERSION == 2


def test_tool_name_constants_match_spec():
    assert BRIEF_TOOL_NAME == "record_brief"
    assert JUDGMENTS_TOOL_NAME == "record_judgments"


# ---- Stage 1 ----


def test_stage1_system_references_brief_tool_by_name():
    text = stage1_system()
    assert "record_brief" in text
    # Should NOT reference PhotoSift's old tool name.
    assert "record_shoot_summary" not in text


def test_stage1_system_includes_all_spec_brief_fields():
    text = stage1_system()
    for field in (
        "set_type",
        "subjects",
        "narrative_arc",
        "dominant_style",
        "explicit_constraints",
        "deemphasize",
        "target_album_size",
        "watch_for",
    ):
        assert field in text, f"stage1_system missing {field}"


def test_stage1_user_text_contains_counts():
    out = stage1_user_text(247, 8)
    assert "247" in out
    assert "8" in out


# ---- Stage 2 ----


def test_stage2_system_inlines_brief():
    """Equivalent of PhotoSift's `stage2_system_inlines_summary` — the
    cached prefix MUST contain the brief fields verbatim or per-call
    Stage 2 has no run context."""
    text = stage2_system(_brief())
    assert "family_trip" in text
    assert "Person A" in text
    assert "Reykjavik" in text
    assert "overcast moody natural light" in text
    assert "no eyes-closed frames" in text
    assert "parking lots" in text
    assert "leash visible" in text


def test_stage2_system_rubric_mentions_all_spec_score_fields():
    """SPEC §7.2 added subject_quality + album_inclusion_score and
    renamed the action enum to include/runner_up/exclude. The rubric
    in the cached prefix is what teaches the model these field names —
    a regression here silently makes Stage 2 outputs invalid."""
    text = stage2_system(_brief())
    for field in (
        "composition",
        "aesthetic",
        "subject_quality",
        "album_inclusion_score",
        "violates_constraint",
        "suggested_action",
        "cluster_rank",
    ):
        assert field in text, f"stage2 rubric missing {field}"
    for action in ("include", "runner_up", "exclude"):
        assert action in text, f"stage2 rubric missing action {action}"
    # PhotoSift's old action names should NOT be present.
    for legacy in ("pick", "reject", "suggested_flag"):
        assert legacy not in text, (
            f"stage2 rubric still references legacy {legacy!r}"
        )


def test_stage2_system_uses_judgments_tool_name():
    assert "record_judgments" in stage2_system(_brief())
    assert "record_shoot_summary" not in stage2_system(_brief())


def test_stage2_user_text_contains_tech_lines_in_order():
    tech_lines = ["[asset-1] sharpness=8/10", "[asset-2] sharpness=4/10"]
    out = stage2_user_text(2, tech_lines)
    assert "asset-1" in out
    assert "asset-2" in out
    # Order preservation: asset-1 must appear before asset-2.
    assert out.index("asset-1") < out.index("asset-2")
    assert "2 frames" in out


def test_stage2_system_stable_across_calls_for_same_brief():
    """Cache prefix correctness: the same brief must produce
    byte-identical system text. If this regresses (e.g. via dict
    iteration order or a timestamp leak), every Stage 2 call will be
    a fresh cache miss and we'll silently pay full price."""
    a = stage2_system(_brief())
    b = stage2_system(_brief())
    assert a == b
