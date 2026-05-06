"""Schema for the curator's persistent state.

Tables here are the single source of truth for v0.1 (Alembic deferred to
v0.2 — see ``docs/DECISIONS.md`` D1). ``init_db()`` materializes them via
``SQLModel.metadata.create_all``.

Every row that derives from a run sets its ``run_id`` foreign key with
``ON DELETE CASCADE`` so a single ``DELETE FROM runs WHERE id=?`` removes
the entire derived state. ``judgments.sub_event_id`` is ``ON DELETE SET
NULL`` so judgments survive a sub-event being re-partitioned.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel
from sqlalchemy import Column, ForeignKey, Index, Integer, UniqueConstraint
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Run(SQLModel, table=True):
    """One curation run. SPEC §8."""

    __tablename__ = "runs"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=_utcnow, nullable=False)
    mode: str = Field(nullable=False)  # trip|period|lasso|people
    spec_json: str = Field(nullable=False)  # full mode-specific spec
    intent: Optional[str] = None
    narrative: bool = Field(default=False, nullable=False)
    model: str = Field(nullable=False)
    prompt_version: int = Field(nullable=False)
    status: str = Field(nullable=False)  # pending|running|complete|failed|committed
    cost_cents: int = Field(default=0, nullable=False)
    # Mid-run halt budget (added vs SPEC §8). Per-request override flows in
    # via PeopleRunRequest; persisted so M3b's mid-Stage-2 check has a value
    # to compare against without re-loading the request body.
    cost_ceiling_cents: int = Field(default=200, nullable=False)
    error: Optional[str] = None
    immich_album_id: Optional[str] = None
    # Stage 1 output, dumped via ``CuratorBrief.model_dump_json``. Lives on
    # the run row so the M4 review UI can render the proposed album title
    # (from ``narrative_arc``), the per-section subtitles (from
    # ``set_type`` / ``dominant_style``), and so the on-the-fly Stage 3
    # assembler invocation in ``GET /runs/{id}`` has access to
    # ``target_album_size``. Null until Stage 1 succeeds.
    brief_json: Optional[str] = None


class SubEvent(SQLModel, table=True):
    """A temporal cluster within a run. SPEC §6.2 / §8.

    GPS is stored as two flat columns (D5) for query ergonomics; the
    ``centroid_gps`` property gives a tuple form for domain code.
    """

    __tablename__ = "sub_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    ordinal: int = Field(nullable=False)
    start_time: datetime = Field(nullable=False)
    end_time: datetime = Field(nullable=False)
    centroid_lat: Optional[float] = None
    centroid_lon: Optional[float] = None
    title: Optional[str] = None
    summary: Optional[str] = None
    asset_count: int = Field(nullable=False)
    # Free-text vocabulary (D16). Populated by the pipeline when Stage 2
    # gives up on this sub-event:
    #   - ``"stage2_retry_exhausted"`` — wrong-shape response twice in a
    #     row (D10).
    #   - ``"cost_ceiling_during_stage2"`` — mid-run halt before this
    #     sub-event ran (M3b).
    # Null while the run is in flight or successfully complete. The M4
    # review UI uses this column instead of inferring failure from
    # ``len(judgments) == 0`` (a sub-event with all violators also has
    # zero kept judgments, but is not failed).
    failure_reason: Optional[str] = None

    @property
    def centroid_gps(self) -> Optional[tuple[float, float]]:
        if self.centroid_lat is None or self.centroid_lon is None:
            return None
        return (self.centroid_lat, self.centroid_lon)


class SubEventAsset(SQLModel, table=True):
    """Many-to-many between sub_events and Immich asset ids.

    Not in SPEC §8, but the cleanest place to store the ordered list of
    asset ids per sub-event without stuffing JSON into a TEXT column.
    """

    __tablename__ = "sub_event_assets"

    sub_event_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("sub_events.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    asset_id: str = Field(primary_key=True)
    # Position within the sub-event's temporal sort order. Stable across
    # reads so M4 can render frames in the same order each time.
    position: int = Field(nullable=False)


class Judgment(SQLModel, table=True):
    """One Stage-2 judgment (or a synthetic exclude row, e.g. for
    missing-timestamp drops — see D4). SPEC §7.2 / §8."""

    __tablename__ = "judgments"
    __table_args__ = (UniqueConstraint("run_id", "asset_id"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    sub_event_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("sub_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    asset_id: str = Field(nullable=False)
    composition: Optional[int] = None
    aesthetic: Optional[int] = None
    subject_quality: Optional[int] = None
    album_inclusion_score: Optional[int] = None
    is_keeper: bool = Field(default=False, nullable=False)
    violates_constraint: Optional[str] = None
    suggested_action: str = Field(nullable=False)  # include|runner_up|exclude
    reason: Optional[str] = None
    user_override: Optional[str] = None  # include|exclude on user edit


class PersonPresence(SQLModel, table=True):
    """Per-(run, asset, person) presence record. SPEC §8."""

    __tablename__ = "person_presence"

    run_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("runs.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    asset_id: str = Field(primary_key=True)
    person_id: str = Field(primary_key=True)
    bbox_area_ratio: float = Field(nullable=False)
    is_primary: bool = Field(nullable=False)


class PromptLog(SQLModel, table=True):
    """Audit trail of what was sent to Anthropic. SPEC §13.

    Populated by M3a after PersonLabelMap substitution — never write a row
    here that contains a real person UUID or display name.
    """

    __tablename__ = "prompt_log"

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    stage: str = Field(nullable=False)  # stage1|stage2|stage3_narrative
    sub_event_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("sub_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    system_text: str = Field(nullable=False)
    user_text_preview: str = Field(nullable=False)
    prompt_version: int = Field(nullable=False)
    created_at: datetime = Field(default_factory=_utcnow, nullable=False)


class CallUsage(SQLModel, table=True):
    """Per-Anthropic-call telemetry. M1 / D15.

    Distinct from ``PromptLog`` (which is the SPEC §13 privacy-disclosure
    surface — it stores prompt text). ``CallUsage`` stores token counts
    and derived cents only — no prompt or response text. Telemetry and
    disclosure are kept separate so the §13 settings panel can't
    accidentally surface telemetry, and the cost-breakdown UI can't
    accidentally surface prompt text.

    Written inside the same ``session_scope`` as the matching
    ``Run.cost_cents`` update so the per-row sum and the aggregate can
    never disagree.
    """

    __tablename__ = "call_usage"
    # (run_id, created_at) supports the ``GET /runs/{id}/usage`` endpoint
    # which returns per-call rows in temporal order; also useful for
    # offline calibration queries.
    __table_args__ = (
        Index("ix_call_usage_run_id_created_at", "run_id", "created_at"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    stage: str = Field(nullable=False)  # "stage1" | "stage2"
    sub_event_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("sub_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    model: str = Field(nullable=False)
    input_tokens: int = Field(nullable=False)
    output_tokens: int = Field(nullable=False)
    cache_read_input_tokens: int = Field(nullable=False)
    cache_creation_input_tokens: int = Field(nullable=False)
    cost_cents: int = Field(nullable=False)
    created_at: datetime = Field(default_factory=_utcnow, nullable=False)


# ---------------------------------------------------------------------------
# Domain (non-table) types
# ---------------------------------------------------------------------------


class SubEventDomain(BaseModel):
    """The partitioner's output. Carries the ordered asset id list (which
    becomes ``SubEventAsset`` rows on persist) and the GPS centroid as a
    tuple (which gets split across ``centroid_lat`` / ``centroid_lon`` on
    persist — D5)."""

    asset_ids: list[str]
    start_time: datetime
    end_time: datetime
    centroid_gps: Optional[tuple[float, float]] = None
    title: Optional[str] = None
    summary: Optional[str] = None

    @property
    def asset_count(self) -> int:
        return len(self.asset_ids)


def subevent_domain_to_table(
    domain: SubEventDomain, run_id: int, ordinal: int
) -> tuple[SubEvent, list[SubEventAsset]]:
    """Persistence boundary: tuple → two columns; asset list → join rows.

    Returned ``SubEventAsset`` rows have ``sub_event_id=0`` as a placeholder.
    The caller must flush the ``SubEvent`` to obtain its assigned id, then
    re-bind the join rows before adding them.
    """
    centroid_lat = domain.centroid_gps[0] if domain.centroid_gps else None
    centroid_lon = domain.centroid_gps[1] if domain.centroid_gps else None
    sub_event = SubEvent(
        run_id=run_id,
        ordinal=ordinal,
        start_time=domain.start_time,
        end_time=domain.end_time,
        centroid_lat=centroid_lat,
        centroid_lon=centroid_lon,
        title=domain.title,
        summary=domain.summary,
        asset_count=domain.asset_count,
    )
    join_rows = [
        SubEventAsset(sub_event_id=0, asset_id=asset_id, position=position)
        for position, asset_id in enumerate(domain.asset_ids)
    ]
    return sub_event, join_rows
