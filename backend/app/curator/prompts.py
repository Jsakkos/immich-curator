"""Generic Stage 1 / Stage 2 prompt spine.

Ported from PhotoSift's ``docs/photosift_reference/prompts.rs`` but
extended for the SPEC §7 schema:

* Stage 1 emits a ``CuratorBrief`` (set_type, subjects, narrative_arc,
  dominant_style, explicit_constraints, deemphasize, target_album_size,
  watch_for) — see ``backend/app/curator/types.py``.
* Stage 2 emits ``CuratorJudgment`` rows with ``composition``,
  ``aesthetic``, ``subject_quality``, ``album_inclusion_score``,
  ``violates_constraint``, ``suggested_action`` (``include`` /
  ``runner_up`` / ``exclude``).

Per-mode addenda compose with these spines. People-mode lives at
``backend/app/curator/people_prompts.py``; trip / period / lasso modes
in v0.2+ will land alongside.

The Stage 2 system block is the **prompt-cache prefix** — every Stage 2
call within a run hits the cache (5-minute TTL). Anthropic prompt
caching went GA in 2026; no beta header is required (see
``docs/DECISIONS.md`` D-future-2).
"""
from __future__ import annotations

from app.curator.types import CuratorBrief

# Bumped from PhotoSift's reference value of 1: the Stage 1 tool name
# changed (``record_shoot_summary`` → ``record_brief``) and the Stage 2
# rubric carries three new fields (``subject_quality``,
# ``album_inclusion_score``, ``violates_constraint``) plus a renamed
# action enum (``include``/``runner_up``/``exclude`` vs.
# ``pick``/``keep``/``reject``). Persisted on every judgment so the UI
# can offer a "rerun (prompts updated)" CTA later. See DECISIONS.md
# D-future-3.
CURRENT_PROMPT_VERSION: int = 2

# Tool names — the prompt body references these by name, so changing
# the constant here without also bumping CURRENT_PROMPT_VERSION is a
# silent regression.
BRIEF_TOOL_NAME: str = "record_brief"
JUDGMENTS_TOOL_NAME: str = "record_judgments"


# ---------------------------------------------------------------------------
# Stage 1 — brief
# ---------------------------------------------------------------------------

_STAGE1_ROLE = (
    "You are a senior photo editor characterizing a photo set before "
    "detailed culling begins. You will see a stratified sample of "
    "thumbnails. Produce a brief that downstream Stage 2 calls will use "
    "as shared context. Always call the `record_brief` tool. Never "
    "respond with prose."
)


def stage1_system() -> str:
    """Generic Stage 1 system spine.

    Per-mode addenda (e.g. ``stage1_people_addendum``) append constraint
    text after this. No ``cache_control`` — Stage 1 runs once per run,
    nothing to amortize.
    """
    return (
        f"{_STAGE1_ROLE}\n\n"
        "Output schema (call `record_brief` with):\n"
        "- set_type: short kebab/snake string, e.g. 'family_trip', "
        "'birthday_party', 'urban_street'\n"
        "- subjects: array of short neutral-label strings naming who or "
        "what is depicted (e.g. 'Person A', 'dog', 'mountain landscape'). "
        "Never names, never UUIDs.\n"
        "- narrative_arc: 1-2 sentences. What story does the set tell?\n"
        "- dominant_style: one phrase capturing light / mood / style\n"
        "- explicit_constraints: array of hard rules a Stage 2 culler "
        "must enforce (e.g. 'no eyes-closed frames', 'one image per "
        "occasion').\n"
        "- deemphasize: array of subjects/themes to underweight (e.g. "
        "'parking lots', 'duplicates of the food shot').\n"
        "- target_album_size: integer estimate of how many frames the "
        "final album should contain (typically 12-50).\n"
        "- watch_for: array of 2-5 specific things a culler should "
        "reject when they see them in this set.\n"
    )


def stage1_user_text(candidate_count: int, sub_event_count: int) -> str:
    """Stage 1 user-message text. Image blocks are appended by the caller."""
    return (
        f"This run has {candidate_count} candidate photos partitioned "
        f"into {sub_event_count} sub-events. The thumbnails below are a "
        f"stratified sample across those sub-events. Call "
        f"`record_brief`."
    )


# ---------------------------------------------------------------------------
# Stage 2 — per-sub-event judgments
# ---------------------------------------------------------------------------

_STAGE2_ROLE = (
    "You are a senior photo editor culling a curated album. You see one "
    "sub-event at a time and emit a structured judgment per frame. You "
    "are ranking frames within their sub-event AND scoring them for "
    "album inclusion. The user trusts you to be decisive but never "
    "punitive: when in doubt, prefer `runner_up` over `exclude`. Always "
    "call the `record_judgments` tool. Never respond with prose."
)

_STAGE2_RUBRIC = """\
RUBRIC (every frame gets all four scores, 0-10):

- composition: subject framing, leading lines, balance, distractions in
  frame. Independent of aesthetic.
- aesthetic: light quality, color, mood, overall keeper-worthiness as a
  standalone photograph.
- subject_quality: how well the intended subject is rendered. Mode
  addenda may sharpen this with mode-specific rules; if no addendum
  speaks to it, use sharpness + expression + emphasis on the apparent
  primary subject.
- album_inclusion_score: how strongly this frame deserves a slot in
  the final album. NOT a simple average — incorporates redundancy
  with neighboring frames in the same sub-event. The strongest
  representation of a moment scores high; near-duplicates score lower.

PER-FRAME OUTPUT FIELDS:

- cluster_rank: integer 1..=N within this sub-event where 1 is the
  strongest frame. Resolve ties by composition + aesthetic sum. NULL
  when the sub-event has only one frame.
- violates_constraint: short string naming the brief constraint this
  frame violates, or NULL. Mode addenda enumerate specific
  constraint strings.
- suggested_action:
    `include`    — strong candidate for the final album
    `runner_up`  — solid frame; backup if the sub-event under-fills
    `exclude`    — drop. Use for clear culls and any frame where
                   `violates_constraint` is non-null.
- reason: ONE short sentence (≤ 22 words). Reference the specific image.

CONSTRAINT HANDLING: any frame with `violates_constraint != null` MUST
have `suggested_action = "exclude"`. Do not promote a constraint
violator even if otherwise strong.

The `judgments` array length MUST equal the number of photos in the
user message, in the same order.
"""


def stage2_system(brief: CuratorBrief) -> str:
    """Stage 2 system spine. Inlines the Stage 1 brief so every
    sub-event call shares run context.

    The caller wraps this string in a ``SystemBlock`` with
    ``cache_control: ephemeral`` so subsequent Stage 2 calls in the
    same run hit the prompt cache. This is the structural cache prefix
    — getting the wrapping wrong silently makes every Stage 2 call
    full-price.
    """
    constraints = (
        ", ".join(brief.explicit_constraints)
        if brief.explicit_constraints
        else "(none)"
    )
    deemphasize = (
        ", ".join(brief.deemphasize) if brief.deemphasize else "(none)"
    )
    watch_for = (
        "; ".join(brief.watch_for) if brief.watch_for else "(none)"
    )
    return (
        f"{_STAGE2_ROLE}\n\n"
        f"RUN CONTEXT (apply to every sub-event you evaluate):\n"
        f"- Set type: {brief.set_type}\n"
        f"- Subjects: {', '.join(brief.subjects)}\n"
        f"- Narrative: {brief.narrative_arc}\n"
        f"- Style: {brief.dominant_style}\n"
        f"- Explicit constraints: {constraints}\n"
        f"- Deemphasize: {deemphasize}\n"
        f"- Target album size: {brief.target_album_size}\n"
        f"- Watch for: {watch_for}\n\n"
        f"{_STAGE2_RUBRIC}"
    )


def stage2_user_text(cluster_size: int, tech_lines: list[str]) -> str:
    """Stage 2 user-message text. Image blocks are appended by the caller,
    one per frame, in the same order as ``tech_lines``."""
    return (
        f"Sub-event of {cluster_size} frames. Per-frame technical "
        f"signals (from local processing):\n"
        f"{chr(10).join(tech_lines)}\n\n"
        f"Evaluate every frame. Call `record_judgments` with one entry "
        f"per frame, in the same order as the tech lines above."
    )
