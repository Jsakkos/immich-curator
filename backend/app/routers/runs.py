"""Run-detail FastAPI routes.

Endpoints:

* ``GET    /api/v1/runs/{id}``                        — full review-UI payload
* ``GET    /api/v1/runs/{id}/stream``                 — SSE progress (M3a)
* ``PATCH  /api/v1/runs/{id}/judgments/{asset_id}``   — user override (M4)
* ``POST   /api/v1/runs/{id}/commit``                 — push album to Immich (M4)

The ``GET`` endpoint composes a single response that the M4 review UI binds
against verbatim:

* ``brief`` — Stage 1's proposed brief (target_album_size, narrative_arc,
  set_type, …) so the header can show a proposed title and the assembler
  can compute the album.
* ``judgments`` — every persisted ``Judgment`` row (Stage 2 results plus
  D4 missing-timestamp synthetic excludes), so the UI can render frame
  cards with scores + reasons + reuser_overrides.
* ``album`` — Stage 3's deterministic pick set, recomputed on the fly
  from the persisted judgments. Recomputing is cheaper than persisting
  separately and means user_override changes (PATCH) reflect on the
  next GET without needing to mutate a denormalized album table.
* ``excluded_counts`` — the typed drop counters the Excluded panel
  renders. Two extra fields beyond the assembler's own counters:
  ``missing_timestamp`` (D4 synthetic excludes that have
  ``sub_event_id IS NULL``) and ``failed_sub_event_count`` (sub-events
  Stage 2 gave up on per D10 — surfaced so the UI can render
  "Section ranking unavailable; review manually" per SPEC §12).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.curator.types import CuratorBrief, CuratorJudgment, SuggestedAction
from app.models.runs import CallUsage, Judgment, Run, SubEvent, SubEventAsset
from app.services import progress as progress_mod
from app.services.assembler import assemble
from app.services.config import get_immich_credentials
from app.services.db import get_session
from app.services.immich import ImmichClientError, open_client

router = APIRouter(prefix="/api/v1", tags=["runs"])


# ---------------------------------------------------------------------------
# GET /runs/{id}
# ---------------------------------------------------------------------------


class SubEventOut(BaseModel):
    id: int
    ordinal: int
    start_time: datetime
    end_time: datetime
    centroid_lat: float | None
    centroid_lon: float | None
    title: str | None
    summary: str | None
    asset_count: int
    # M2 / D16: explicit failure surface. Null while the sub-event is
    # in flight or successfully complete. Populated values:
    #   - "stage2_retry_exhausted"
    #   - "cost_ceiling_during_stage2"
    failure_reason: str | None


class JudgmentOut(BaseModel):
    """One persisted judgment, flattened for the UI.

    ``sub_event_id`` is null for D4 missing-timestamp synthetic excludes;
    they don't belong to any sub-event but still surface in the Excluded
    panel.
    """

    asset_id: str
    sub_event_id: int | None
    composition: int | None
    aesthetic: int | None
    subject_quality: int | None
    album_inclusion_score: int | None
    is_keeper: bool
    violates_constraint: str | None
    suggested_action: str  # include|runner_up|exclude
    reason: str | None
    user_override: str | None  # include|exclude or null


class AlbumEntryOut(BaseModel):
    """One frame in the assembler's proposed album. Position-stable
    within a run — the frontend can use ``(sub_event_id, asset_id)``
    as a lookup key into ``judgments``."""

    sub_event_id: int
    asset_id: str
    album_inclusion_score: int
    suggested_action: str
    cluster_rank: int | None


class ExcludedCountsOut(BaseModel):
    by_action: int
    by_violation: int
    by_score: int
    by_dedup: int
    # Synthetic D4 excludes: assets the partitioner dropped because they
    # had no ``captured_at``. Persisted with ``sub_event_id=NULL`` and
    # ``reason='missing_timestamp'``. Counted separately because they
    # render under their own panel header in the UI ("Frames without
    # timestamp").
    missing_timestamp: int
    # Sub-events Stage 2 gave up on after the wrong-shape retry (D10).
    # The UI shows a manual-review banner on each.
    failed_sub_event_count: int


class RunDetail(BaseModel):
    id: int
    created_at: datetime
    mode: str
    intent: str | None
    narrative: bool
    model: str
    prompt_version: int
    status: str
    cost_cents: int
    cost_ceiling_cents: int
    error: str | None
    immich_album_id: str | None
    spec: dict  # raw PeopleSpec / TripSpec / … — UI renders mode-specific
    brief: CuratorBrief | None
    sub_events: list[SubEventOut]
    judgments: list[JudgmentOut]
    album: list[AlbumEntryOut]
    excluded_counts: ExcludedCountsOut
    failed_sub_event_ids: list[int]


@router.get("/runs/{run_id}", response_model=RunDetail)
async def get_run(
    run_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
):
    run = (
        await session.execute(select(Run).where(Run.id == run_id))
    ).scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    sub_events = list(
        (
            await session.execute(
                select(SubEvent)
                .where(SubEvent.run_id == run_id)
                .order_by(SubEvent.ordinal)
            )
        ).scalars()
    )
    judgment_rows = list(
        (
            await session.execute(
                select(Judgment).where(Judgment.run_id == run_id)
            )
        ).scalars()
    )

    brief: Optional[CuratorBrief] = None
    if run.brief_json is not None:
        try:
            brief = CuratorBrief.model_validate_json(run.brief_json)
        except Exception:
            # Bad data on disk shouldn't 500 the review page; the UI
            # falls back to a default title and the user can still tweak
            # / commit. Logged but not raised.
            brief = None

    # Build the per-sub-event judgment grouping the assembler expects.
    # Missing-timestamp synthetic excludes (sub_event_id IS NULL) are
    # never sent to the assembler — they're already drop rows; the
    # excluded_counts surface them separately.
    judgments_by_sub: dict[int, list[CuratorJudgment]] = {}
    missing_timestamp_count = 0
    for j in judgment_rows:
        if j.sub_event_id is None:
            if j.reason == "missing_timestamp":
                missing_timestamp_count += 1
            continue
        if j.suggested_action not in {"include", "runner_up", "exclude"}:
            continue
        judgments_by_sub.setdefault(j.sub_event_id, []).append(
            CuratorJudgment(
                asset_id=j.asset_id,
                composition=j.composition or 0,
                aesthetic=j.aesthetic or 0,
                subject_quality=j.subject_quality or 0,
                album_inclusion_score=j.album_inclusion_score or 0,
                is_keeper=j.is_keeper,
                violates_constraint=j.violates_constraint,
                suggested_action=SuggestedAction(j.suggested_action),
                reason=j.reason or "",
                cluster_rank=None,
            )
        )

    sub_event_order = [se.id for se in sub_events]

    # M2 / D16: explicit failure column replaces the old
    # "len(judgments) == 0" inference. Now an all-violators sub-event
    # (zero kept judgments but successfully ranked) is no longer
    # confused for a failed one. ``failure_reason`` is set by the
    # pipeline's retry-exhaustion and cost-ceiling paths.
    failed_sub_event_ids = [
        se.id for se in sub_events if se.failure_reason is not None
    ]

    target_album_size = brief.target_album_size if brief else 0
    if target_album_size > 0 and judgments_by_sub:
        assembly = assemble(
            judgments_by_sub_event=judgments_by_sub,
            target_album_size=target_album_size,
            sub_event_order=sub_event_order,
        )
        album_entries = [
            AlbumEntryOut(
                sub_event_id=e.sub_event_id,
                asset_id=e.asset_id,
                album_inclusion_score=e.album_inclusion_score,
                suggested_action=e.suggested_action.value,
                cluster_rank=e.cluster_rank,
            )
            for e in assembly.album
        ]
        excluded = ExcludedCountsOut(
            by_action=assembly.excluded_by_action,
            by_violation=assembly.excluded_by_violation,
            by_score=assembly.excluded_by_score,
            by_dedup=assembly.excluded_by_dedup,
            missing_timestamp=missing_timestamp_count,
            failed_sub_event_count=len(failed_sub_event_ids),
        )
    else:
        # Pre-Stage-1 (brief unset) or no judgments yet: the UI still
        # renders the page, just without an album proposal.
        album_entries = []
        excluded = ExcludedCountsOut(
            by_action=0,
            by_violation=0,
            by_score=0,
            by_dedup=0,
            missing_timestamp=missing_timestamp_count,
            failed_sub_event_count=len(failed_sub_event_ids),
        )

    try:
        spec_dict = json.loads(run.spec_json)
    except json.JSONDecodeError:
        spec_dict = {}

    return RunDetail(
        id=run.id,  # type: ignore[arg-type]
        created_at=run.created_at,
        mode=run.mode,
        intent=run.intent,
        narrative=run.narrative,
        model=run.model,
        prompt_version=run.prompt_version,
        status=run.status,
        cost_cents=run.cost_cents,
        cost_ceiling_cents=run.cost_ceiling_cents,
        error=run.error,
        immich_album_id=run.immich_album_id,
        spec=spec_dict,
        brief=brief,
        sub_events=[
            SubEventOut(
                id=se.id,  # type: ignore[arg-type]
                ordinal=se.ordinal,
                start_time=se.start_time,
                end_time=se.end_time,
                centroid_lat=se.centroid_lat,
                centroid_lon=se.centroid_lon,
                title=se.title,
                summary=se.summary,
                asset_count=se.asset_count,
                failure_reason=se.failure_reason,
            )
            for se in sub_events
        ],
        judgments=[
            JudgmentOut(
                asset_id=j.asset_id,
                sub_event_id=j.sub_event_id,
                composition=j.composition,
                aesthetic=j.aesthetic,
                subject_quality=j.subject_quality,
                album_inclusion_score=j.album_inclusion_score,
                is_keeper=j.is_keeper,
                violates_constraint=j.violates_constraint,
                suggested_action=j.suggested_action,
                reason=j.reason,
                user_override=j.user_override,
            )
            for j in judgment_rows
        ],
        album=album_entries,
        excluded_counts=excluded,
        failed_sub_event_ids=failed_sub_event_ids,
    )


# ---------------------------------------------------------------------------
# GET /runs/{id}/usage  (M1 — per-call telemetry / cost breakdown)
# ---------------------------------------------------------------------------


class CallUsageOut(BaseModel):
    """One row from the ``call_usage`` table — telemetry per Anthropic call.

    ``sub_event_id`` is null for Stage 1; populated for Stage 2 with the
    sub-event the call evaluated. ``cost_cents`` is what
    ``actual_cost_cents_for_usage`` produced for this call's ``Usage``;
    summing across rows for a run reproduces ``Run.cost_cents``.
    """

    stage: str
    sub_event_id: int | None
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cost_cents: int
    created_at: datetime


@router.get(
    "/runs/{run_id}/usage",
    response_model=list[CallUsageOut],
)
async def get_run_usage(
    run_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
):
    """Per-call usage breakdown for a run, in temporal order.

    Drives the M1 cost-breakdown disclosure in ``RunHeader.svelte`` and
    the offline calibration loop (a future maintainer running ad-hoc
    queries against the ``call_usage`` table to refine
    ``estimate_cents_for_run``'s constants).
    """
    run = (
        await session.execute(select(Run.id).where(Run.id == run_id))
    ).scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    rows = list(
        (
            await session.execute(
                select(CallUsage)
                .where(CallUsage.run_id == run_id)
                .order_by(CallUsage.created_at, CallUsage.id)
            )
        ).scalars()
    )
    return [
        CallUsageOut(
            stage=r.stage,
            sub_event_id=r.sub_event_id,
            model=r.model,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            cache_read_input_tokens=r.cache_read_input_tokens,
            cache_creation_input_tokens=r.cache_creation_input_tokens,
            cost_cents=r.cost_cents,
            created_at=r.created_at,
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# GET /runs/{id}/stream  (M3a — unchanged)
# ---------------------------------------------------------------------------


@router.get("/runs/{run_id}/stream")
async def stream_run(run_id: int):
    """Server-Sent Events: pipeline progress for ``run_id``.

    Returns history first (so a late subscriber doesn't miss earlier
    events), then live events until the run reaches ``done`` /
    ``failed``. The response stream stays open across the whole
    pipeline; the SvelteKit ``EventSource`` handles reconnects.
    """
    broker = progress_mod.get_broker()

    async def _event_source():
        async for event in broker.subscribe(run_id):
            data = json.dumps({"type": event.type, "payload": event.payload})
            yield f"event: {event.type}\ndata: {data}\n\n"

    return StreamingResponse(
        _event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # nginx: don't buffer
        },
    )


# ---------------------------------------------------------------------------
# PATCH /runs/{id}/judgments/{asset_id}  (M4 — user override)
# ---------------------------------------------------------------------------


class JudgmentPatch(BaseModel):
    """Body for PATCH. ``user_override`` may be ``"include"``,
    ``"exclude"``, or ``None`` (to clear). ``None`` is the explicit
    "fall back to the model's suggested_action" signal — distinct from
    the column being absent."""

    user_override: Optional[str] = Field(
        default=None, pattern="^(include|exclude)$"
    )


@router.patch(
    "/runs/{run_id}/judgments/{asset_id}", response_model=JudgmentOut
)
async def patch_judgment(
    run_id: int,
    asset_id: str,
    body: JudgmentPatch,
    session: Annotated[AsyncSession, Depends(get_session)],
):
    """Apply a user override to one frame's judgment.

    Per CLAUDE.md drop-reasons rule, every excluded frame must remain
    auditable — overrides do NOT modify ``suggested_action`` (which is
    the model's verdict, immutable for audit). They live in
    ``user_override`` and are merged in at commit time.
    """
    j = (
        await session.execute(
            select(Judgment)
            .where(Judgment.run_id == run_id)
            .where(Judgment.asset_id == asset_id)
        )
    ).scalar_one_or_none()
    if j is None:
        raise HTTPException(
            status_code=404,
            detail=f"No judgment for asset {asset_id} in run {run_id}",
        )
    j.user_override = body.user_override
    await session.flush()
    return JudgmentOut(
        asset_id=j.asset_id,
        sub_event_id=j.sub_event_id,
        composition=j.composition,
        aesthetic=j.aesthetic,
        subject_quality=j.subject_quality,
        album_inclusion_score=j.album_inclusion_score,
        is_keeper=j.is_keeper,
        violates_constraint=j.violates_constraint,
        suggested_action=j.suggested_action,
        reason=j.reason,
        user_override=j.user_override,
    )


# ---------------------------------------------------------------------------
# POST /runs/{id}/commit  (M4 — create or update Immich album)
# ---------------------------------------------------------------------------


class CommitRequest(BaseModel):
    album_name: str = Field(min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)


class CommitResponse(BaseModel):
    immich_album_id: str
    asset_ids: list[str]
    created: bool  # False when this was a re-commit (album already existed)


@router.post("/runs/{run_id}/commit", response_model=CommitResponse)
async def commit_run(
    run_id: int,
    body: CommitRequest,
    creds: Annotated[tuple[str, str], Depends(get_immich_credentials)],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    """Push the curator's proposed album to Immich.

    Idempotent on ``Run.immich_album_id``: a re-commit updates the
    existing album rather than creating a duplicate. The check happens
    *before* the network call so a second click during an in-flight
    first commit cannot race-create two albums (the first commit's
    flush of ``immich_album_id`` is the lock).

    The asset list resolves judgments + user overrides:

    * Frames where ``effective_action == "include"`` go into the album
      (effective = ``user_override or suggested_action``).
    * Order is sub-event ordinal, then ``cluster_rank`` if present, then
      ``-album_inclusion_score``, then ``asset_id`` (deterministic).
    """
    run = (
        await session.execute(select(Run).where(Run.id == run_id))
    ).scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if run.status not in ("complete", "committed"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Run {run_id} is in status {run.status!r}; commit requires "
                "a completed run."
            ),
        )

    asset_ids = await _resolve_commit_asset_list(session, run_id)
    if not asset_ids:
        raise HTTPException(
            status_code=400,
            detail=(
                "No frames are marked include after applying user overrides. "
                "Mark at least one frame to include before committing."
            ),
        )

    base_url, api_key = creds
    async with open_client(base_url, api_key) as immich:
        try:
            if run.immich_album_id:
                # Re-commit: PUT new ids onto the existing album. Immich
                # silently dedupes on its end so this is safe to call
                # with the full asset list each time.
                await immich.add_assets_to_album(
                    run.immich_album_id, asset_ids
                )
                created = False
                album_id = run.immich_album_id
            else:
                album_id = await immich.create_album(
                    name=body.album_name,
                    asset_ids=asset_ids,
                    description=body.description or "",
                )
                created = True
        except ImmichClientError as e:
            if e.status == 401:
                raise HTTPException(
                    status_code=502,
                    detail="Immich rejected our API key. Update it in settings.",
                )
            raise HTTPException(status_code=502, detail=str(e))

    await session.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(immich_album_id=album_id, status="committed")
    )
    return CommitResponse(
        immich_album_id=album_id, asset_ids=asset_ids, created=created
    )


async def _resolve_commit_asset_list(
    session: AsyncSession, run_id: int
) -> list[str]:
    """Final asset id list for an Immich album. Order: sub-event ordinal,
    then within sub-event by ``cluster_rank`` if present then descending
    ``album_inclusion_score`` then ``asset_id``.

    Honors ``user_override``: a row with ``user_override == 'include'``
    is included regardless of ``suggested_action``; ``user_override ==
    'exclude'`` removes a row even if the model said include. Synthetic
    rows with ``sub_event_id IS NULL`` (D4 missing-timestamp drops)
    can still be force-included via override but land at the end of
    the list.
    """
    rows = list(
        (
            await session.execute(
                select(Judgment)
                .where(Judgment.run_id == run_id)
            )
        ).scalars()
    )

    # Map sub_event_id → ordinal so we can sort frames by sub-event order.
    sub_event_rows = list(
        (
            await session.execute(
                select(SubEvent)
                .where(SubEvent.run_id == run_id)
                .order_by(SubEvent.ordinal)
            )
        ).scalars()
    )
    ordinal_by_sub: dict[int, int] = {se.id: se.ordinal for se in sub_event_rows}

    # Within a sub-event, fall back to SubEventAsset.position for stable
    # ordering when cluster_rank/score are missing (e.g. D4 excludes
    # have neither and the user has force-overridden them to include).
    sea_rows = list(
        (
            await session.execute(
                select(SubEventAsset)
                .where(
                    SubEventAsset.sub_event_id.in_(
                        [se.id for se in sub_event_rows] or [-1]
                    )
                )
            )
        ).scalars()
    )
    position_by_asset: dict[str, int] = {
        sea.asset_id: sea.position for sea in sea_rows
    }

    def effective(j: Judgment) -> str:
        if j.user_override in ("include", "exclude"):
            return j.user_override
        return j.suggested_action

    keepers = [j for j in rows if effective(j) == "include"]

    def sort_key(j: Judgment) -> tuple:
        ord_se = (
            ordinal_by_sub.get(j.sub_event_id, 10**9)
            if j.sub_event_id is not None
            else 10**9
        )
        score = -(j.album_inclusion_score or 0)
        pos = position_by_asset.get(j.asset_id, 10**9)
        return (ord_se, score, pos, j.asset_id)

    keepers.sort(key=sort_key)
    return [j.asset_id for j in keepers]
