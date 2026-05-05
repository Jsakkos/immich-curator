"""People-mode domain types.

Kept separate from the generic candidate types so the people-specific
vocabulary (boolean / scope / presence) lives in one place. Imported
from `models.candidates` for the union with other modes.
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class PeopleBoolean(str, Enum):
    """How multiple selected people combine into the candidate query."""

    # All selected people must appear in the same frame. Default for >=2 people.
    AND_TOGETHER = "and_together"
    # Each selected person appears somewhere in the album, not necessarily
    # together. The album-assembler enforces per-person coverage post-hoc.
    AND_ANYWHERE = "and_anywhere"
    # Any selected person may appear. Broadest possible filter.
    OR_ANY = "or_any"


class PeopleScope(str, Enum):
    """Whether non-target people are allowed in the frame, and how strictly
    target presence is required."""

    # Frame may contain only the selected target people.
    STRICT = "strict"
    # Selected targets must be present; bystanders allowed. Default.
    INCLUSIVE = "inclusive"
    # Targets must be primary subjects (face area >= threshold, in focus).
    PRIMARY = "primary"


# Default face-area-ratio threshold for `primary` scope. Empirical: 5% of
# frame area corresponds roughly to a half-body portrait at typical aspect
# ratios. Tunable per run.
DEFAULT_PRIMARY_THRESHOLD: float = 0.05


class PeopleSpec(BaseModel):
    """Full configuration for a people-mode candidate query."""

    person_ids: list[str] = Field(min_length=1, max_length=10)
    boolean: PeopleBoolean = PeopleBoolean.AND_TOGETHER
    scope: PeopleScope = PeopleScope.INCLUSIVE
    primary_threshold: float = Field(
        default=DEFAULT_PRIMARY_THRESHOLD, ge=0.01, le=0.30
    )
    # Optional date filter. Both bounds inclusive. None on either end means
    # unbounded.
    start_date: Optional[date] = None
    end_date: Optional[date] = None

    @field_validator("end_date")
    @classmethod
    def _end_after_start(cls, v: Optional[date], info) -> Optional[date]:
        start = info.data.get("start_date")
        if v is not None and start is not None and v < start:
            raise ValueError("end_date must be >= start_date")
        return v

    @field_validator("boolean")
    @classmethod
    def _single_person_boolean(
        cls, v: PeopleBoolean, info
    ) -> PeopleBoolean:
        # Single-person selection: boolean is meaningless. Force OR_ANY so the
        # downstream resolver doesn't intersect a single set with itself.
        people = info.data.get("person_ids", [])
        if len(people) == 1 and v != PeopleBoolean.OR_ANY:
            return PeopleBoolean.OR_ANY
        return v


class PersonPresence(BaseModel):
    """Per-(asset, person) presence record. Computed once per run from
    Immich's face bounding boxes; cached in `person_presence` table.

    Stored for *target* people only — the bystander count is summarized
    elsewhere and doesn't need per-bystander rows."""

    asset_id: str
    person_id: str
    bbox_area_ratio: float = Field(ge=0.0, le=1.0)
    is_primary: bool


class CandidateAsset(BaseModel):
    """One asset surviving the people-mode filter, with the metadata
    Stage 2 needs in scope. Hydrated from Immich; not persisted as-is —
    we persist Immich asset IDs and re-fetch on demand."""

    asset_id: str
    captured_at: Optional[str] = None  # ISO8601; None for assets missing EXIF
    width: int
    height: int
    gps_lat: Optional[float] = None
    gps_lon: Optional[float] = None
    # Per-target presences (target people only).
    target_presences: list[PersonPresence] = Field(default_factory=list)
    # Count of recognized non-target faces. Used for `strict` scope check
    # and as a Stage 2 tech-line input ("bystanders=N").
    bystander_face_count: int = 0
    # Path to the cached Stage 2 thumbnail, set by the thumbnail-cacher.
    thumb_path: Optional[str] = None


class PeopleResolveResult(BaseModel):
    """Returned by the resolver pre-run, used both for the live preview
    (no thumbnail download) and for the actual Stage 2 input
    (thumbnails populated)."""

    spec: PeopleSpec
    candidates: list[CandidateAsset]
    # Counts by drop reason, surfaced to the UI's "excluded" panel.
    dropped_strict_violation: int = 0
    dropped_not_primary: int = 0
    dropped_no_target: int = 0
