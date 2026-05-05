"""People-mode prompt construction.

Three pieces, mirroring PhotoSift's `curator/prompts.rs`:

  1. Stage 1 system addendum — appended to the generic Stage 1 system
     prompt when the run is people-mode. Tells Claude about the scope/
     boolean rules.
  2. Stage 2 system addendum — appended to the cached Stage 2 prefix.
     Tells Claude how to weight subject_quality and when to set
     violates_constraint.
  3. Per-frame tech-line builder — extends the PhotoSift tech-line
     format with target_present / target_face_area / bystanders.

All three operate on neutral labels ("Person A", "Person B"). The
PersonLabelMap is built once per run and lives only in memory.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleScope,
    PeopleSpec,
)


# ---- Label mapping ----


@dataclass
class PersonLabelMap:
    """Bidirectional name mapping for the duration of one run.

    Keeps person identities out of LLM prompts. The LLM sees "Person A"
    consistently across Stage 1 and Stage 2 calls; we translate back when
    surfacing reasons in the UI.
    """

    by_id: dict[str, str]  # person_id -> "Person A"
    by_label: dict[str, str]  # "Person A" -> person_id

    @classmethod
    def build(cls, person_ids: list[str]) -> "PersonLabelMap":
        # 'A'..'Z'. PeopleSpec caps at 10, so we never need beyond 'J'.
        labels = [f"Person {chr(65 + i)}" for i in range(len(person_ids))]
        by_id = dict(zip(person_ids, labels, strict=True))
        by_label = {v: k for k, v in by_id.items()}
        return cls(by_id=by_id, by_label=by_label)

    def label(self, person_id: str) -> str:
        return self.by_id.get(person_id, "Person ?")

    def labels(self) -> list[str]:
        return list(self.by_id.values())


# ---- Stage 1 system addendum ----


def stage1_people_addendum(spec: PeopleSpec, label_map: PersonLabelMap) -> str:
    """Appended to the generic Stage 1 system prompt (see PhotoSift's
    `stage1_system`) for people-mode runs."""
    targets = ", ".join(label_map.labels())
    boolean_clause = _boolean_clause_for_brief(spec.boolean)
    scope_clause = _scope_clause_for_brief(spec.scope, spec.primary_threshold)

    return (
        "PEOPLE ALBUM MODE.\n"
        f"Target subjects: {targets}\n"
        f"Boolean rule: {boolean_clause}\n"
        f"Scope rule: {scope_clause}\n\n"
        "Your `explicit_constraints` array MUST contain a constraint that "
        "encodes both the boolean and scope rules above, written so a "
        "downstream culler reading just that constraint would apply the "
        "same filter. Always refer to subjects by their neutral label "
        "(Person A, Person B, etc.); never invent names."
    )


def _boolean_clause_for_brief(b: PeopleBoolean) -> str:
    return {
        PeopleBoolean.AND_TOGETHER: (
            "every selected frame must contain ALL target subjects in the same image"
        ),
        PeopleBoolean.AND_ANYWHERE: (
            "every target subject must be represented across the album, but "
            "individual frames may contain only a subset of them"
        ),
        PeopleBoolean.OR_ANY: (
            "any selected frame may contain any subset (>=1) of target subjects"
        ),
    }[b]


def _scope_clause_for_brief(s: PeopleScope, threshold: float) -> str:
    return {
        PeopleScope.STRICT: (
            "frames must contain ONLY target subjects among recognized people; "
            "any bystander disqualifies the frame"
        ),
        PeopleScope.INCLUSIVE: (
            "bystanders are allowed; targets must still be present per the boolean rule"
        ),
        PeopleScope.PRIMARY: (
            f"target subjects must be PRIMARY — face area >= {threshold:.0%} of "
            f"frame, in focus, recognisable expression. Background appearances do "
            f"not satisfy presence."
        ),
    }[s]


# ---- Stage 2 system addendum ----


STAGE2_PEOPLE_RUBRIC = """\
PEOPLE-MODE PER-FRAME RULES:

The technical line for each frame is extended:
  target_present=<bool>   — at least one target subject detected
  target_face_area=<0..1> — sum of target face areas / image area
  bystanders=<int>        — count of recognized non-target faces

Apply these strictly:

1. If `target_present=false`, set suggested_action="exclude" and
   violates_constraint="target absent". Score everything 0.

2. If scope is "strict" and `bystanders > 0`, set
   suggested_action="exclude" and violates_constraint="bystander present".
   Do not include this frame regardless of how strong it is.

3. If scope is "primary" and `target_face_area` is below the threshold
   the brief specifies, set violates_constraint="target not primary".

4. `subject_quality` (0–10) is "how well the TARGET is rendered":
   target's face sharpness, eyes-open, expression. A pin-sharp bystander
   with a blurred target is LOW subject_quality. This is independent of
   composition and aesthetic.

5. `album_inclusion_score` (0–10) for people albums weights:
     subject_quality  ~50%
     composition      ~25%
     aesthetic        ~25%

6. `reason` should reference the target subjects by their neutral label
   (Person A, etc.), never by name.
"""


def stage2_people_addendum() -> str:
    """Appended to the cached Stage 2 system prefix for people-mode runs.
    Static (no per-run substitution needed) which means it benefits from
    prompt caching the same as the rest of the prefix."""
    return STAGE2_PEOPLE_RUBRIC


# ---- Per-frame tech line ----


def people_tech_line(
    asset: CandidateAsset,
    label_map: PersonLabelMap,
    sharpness_1_10: int | None = None,
    smile_score: float | None = None,
) -> str:
    """One-line technical context for one frame, emitted as part of the
    Stage 2 user message. Format chosen to be terse — every byte costs
    tokens and the LLM doesn't need prose here.

    Example:
      [asset_id_uuid] sharpness=8/10 target_present=true
      target_face_area=0.08 bystanders=0 targets_present=A,B
    """
    parts: list[str] = [f"[{asset.asset_id}]"]
    if sharpness_1_10 is not None:
        parts.append(f"sharpness={sharpness_1_10}/10")

    target_present = bool(asset.target_presences)
    parts.append(f"target_present={'true' if target_present else 'false'}")

    if target_present:
        total_area = sum(p.bbox_area_ratio for p in asset.target_presences)
        parts.append(f"target_face_area={total_area:.3f}")
        labels_present = sorted(
            label_map.label(p.person_id).removeprefix("Person ")
            for p in asset.target_presences
        )
        parts.append(f"targets_present={','.join(labels_present)}")

    parts.append(f"bystanders={asset.bystander_face_count}")

    if smile_score is not None:
        parts.append(f"smile={smile_score:.2f}")

    return " ".join(parts)
