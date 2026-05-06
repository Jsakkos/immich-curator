"""End-to-end run orchestrator.

Loads the persisted ``Run``, re-resolves people candidates, drives
Stage 1 → Stage 2 → Stage 3 against Anthropic, persists the resulting
``judgments`` rows, and marks the run ``complete`` (or ``failed``).
Emits progress events on ``ProgressBroker`` throughout for the SSE
endpoint to relay to the browser.

Three architectural rules from CLAUDE.md to keep top-of-mind while
reading this file:

1. **Privacy**: every text we send to Anthropic flows through
   ``PersonLabelMap``. The addenda + ``people_tech_line`` already
   produce neutral labels; ``_assert_no_uuids`` is a defense-in-depth
   check before persisting prompts to ``prompt_log``.
2. **Cost ceiling** is a M3b concern; M3a accumulates cost per call so
   the running total is visible mid-run.
3. **Drop reasons are first-class**: every dropped asset has a
   ``judgments`` row (via M1's missing-timestamp path or Stage 2's
   exclude/violation classification) that the M4 Excluded panel
   renders.

D-future-1 resolution: M3a uses ``asyncio.create_task`` (in
``scheduler.py``) rather than an ``anyio`` queue. Single-process,
single-user; the structured-concurrency surface of the async session
factory + the task tracker on ``app.state`` is sufficient.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Callable

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.curator import DEFAULT_MODEL
from app.curator.anthropic_client import (
    AnthropicAPIError,
    AnthropicCuratorClient,
    BriefResult,
    JudgmentBatch,
)
from app.curator.cost import stage2_estimate_cents
from app.curator.people_prompts import (
    PersonLabelMap,
    people_tech_line,
    stage1_people_addendum,
    stage2_people_addendum,
)
from app.curator.prompts import (
    CURRENT_PROMPT_VERSION,
    stage1_system,
    stage1_user_text,
    stage2_system,
    stage2_user_text,
)
from app.models.people import CandidateAsset, PeopleSpec
from app.models.runs import (
    Judgment,
    PromptLog,
    Run,
    SubEvent,
    SubEventAsset,
    SubEventDomain,
)
from app.services import progress as progress_mod
from app.services.cost_tracker import (
    CostCeilingExceeded,
    check_ceiling,
    record_call,
)
from app.services.db import session_scope
from app.services.immich import open_client
from app.services.people_resolver import resolve_people_candidates
from app.services.thumbnails import (
    DEFAULT_CACHE_ROOT,
    gc_run_cache,
    prefetch_stage1,
    prefetch_stage2,
    run_cache_dir,
)
from app.services.assembler import assemble

log = logging.getLogger(__name__)

# Stage 2 fan-out limit. Lower than the partitioner's
# ``MAX_STAGE2_FRAMES_PER_CALL`` for a different reason: Anthropic has
# rate limits, and sequential cache writes only help if the second
# call sees the first one's cache. Sem=2 lets the cache amortize while
# keeping concurrency bounded.
STAGE2_CONCURRENCY: int = 2


# Type alias for the Anthropic-client factory the pipeline depends on.
# Production passes ``AnthropicCuratorClient``; tests pass a fake.
AnthropicClientFactory = Callable[
    [str, str], "_AnthropicClientCtx"  # forward ref for type checkers
]


class _AnthropicClientCtx:
    """Marker protocol for the async-context-managed client. Not
    enforced at runtime; here so the type hint reads."""


async def run_pipeline(
    run_id: int,
    immich_creds: tuple[str, str],
    anthropic_api_key: str,
    *,
    anthropic_client_factory: AnthropicClientFactory | None = None,
    cache_root: Path = DEFAULT_CACHE_ROOT,
) -> None:
    """Run the Stage 1 → 2 → 3 pipeline for a single persisted run.

    Designed to be fired as ``asyncio.create_task(run_pipeline(...))``
    by the scheduler. Errors don't propagate — they're persisted to
    ``Run.error`` and broadcast on the progress channel as ``failed``.
    """
    factory = anthropic_client_factory or AnthropicCuratorClient
    broker = progress_mod.get_broker()
    cache_dir = run_cache_dir(run_id, root=cache_root)

    try:
        # ---- Phase 0: load run, mark running ----
        async with session_scope() as session:
            run, sub_events_domain, label_map, asset_to_subevent_id = (
                await _load_run_for_pipeline(session, run_id)
            )
            spec = PeopleSpec.model_validate_json(run.spec_json)
            await session.execute(
                update(Run).where(Run.id == run_id).values(status="running")
            )

        if not sub_events_domain:
            await _fail_run(
                run_id,
                "no sub-events to process — partition produced none",
                broker,
            )
            return

        # ---- Phase 1: re-resolve candidates from Immich ----
        base_url, api_key = immich_creds
        async with open_client(base_url, api_key) as immich:
            resolve_result = await resolve_people_candidates(immich, spec)
            candidates_by_id: dict[str, CandidateAsset] = {
                c.asset_id: c for c in resolve_result.candidates
            }

            # Group candidates by their persisted sub_event_id. Any
            # asset that no longer matches the spec (e.g. moved out
            # of Immich between create_run and the pipeline) is
            # silently dropped from Stage 2 — its M1 judgment row
            # (if any) stays.
            candidates_by_sub_event: dict[int, list[CandidateAsset]] = {}
            for asset_id, c in candidates_by_id.items():
                sub_id = asset_to_subevent_id.get(asset_id)
                if sub_id is None:
                    continue
                candidates_by_sub_event.setdefault(sub_id, []).append(c)

            # Restore the partition's intra-sub-event order so
            # ``tech_lines`` align with thumb_paths.
            for sid, cs in candidates_by_sub_event.items():
                # Order by partition's stored asset_ids (preserves
                # SubEventAsset.position).
                ordered_ids = next(
                    (
                        d.asset_ids
                        for d in sub_events_domain
                        if id(d) and _matches_sid(d, sid, asset_to_subevent_id)
                    ),
                    [],
                )
                lookup = {c.asset_id: c for c in cs}
                candidates_by_sub_event[sid] = [
                    lookup[aid] for aid in ordered_ids if aid in lookup
                ]

            # ---- Phase 2: Stage 1 ----
            await broker.publish(
                run_id,
                progress_mod.ProgressEvent(progress_mod.STAGE1_STARTED),
            )

            # Stratified prefetch (k=24 default, tuned in thumbnails.py).
            stage1_paths = await prefetch_stage1(
                immich, sub_events_domain, cache_dir
            )

            stage1_addendum = stage1_people_addendum(spec, label_map)
            async with factory(anthropic_api_key, run.model) as client:
                brief_result: BriefResult = await client.run_stage1(
                    candidate_count=sum(
                        len(d.asset_ids) for d in sub_events_domain
                    ),
                    sub_event_count=len(sub_events_domain),
                    thumb_paths=stage1_paths,
                    addendum=stage1_addendum,
                )

                # Persist brief usage + prompt log. The addendum + brief
                # are both label-only; ``_assert_no_uuids`` is the
                # belt-and-suspenders privacy check. ``brief_json`` is
                # also stashed on the run so M4 has access to
                # ``target_album_size`` + the proposed title without
                # rerunning Stage 1.
                async with session_scope() as session:
                    rendered_stage1_system = (
                        f"{stage1_system()}\n\n{stage1_addendum}"
                    )
                    _assert_no_uuids(rendered_stage1_system, spec.person_ids)
                    session.add(
                        PromptLog(
                            run_id=run_id,
                            stage="stage1",
                            sub_event_id=None,
                            system_text=rendered_stage1_system,
                            user_text_preview=stage1_user_text(
                                sum(
                                    len(d.asset_ids)
                                    for d in sub_events_domain
                                ),
                                len(sub_events_domain),
                            )[:500],
                            prompt_version=CURRENT_PROMPT_VERSION,
                        )
                    )
                    await session.execute(
                        update(Run)
                        .where(Run.id == run_id)
                        .values(brief_json=brief_result.brief.model_dump_json())
                    )
                    await record_call(
                        session,
                        run_id,
                        run.model,
                        brief_result.usage,
                        stage="stage1",
                    )

                await broker.publish(
                    run_id,
                    progress_mod.ProgressEvent(
                        progress_mod.STAGE1_COMPLETE,
                        {"brief_set_type": brief_result.brief.set_type},
                    ),
                )

                # M3b call site #1: check the projected Stage 2 fan-out
                # against the run's ceiling. Stage 1's cost has already
                # landed via record_call above, so the SELECT here sees
                # the up-to-date current. Stage 2 estimate is per-call
                # × number of sub-events.
                async with session_scope() as session:
                    projected = (
                        len(sub_events_domain)
                        * stage2_estimate_cents(run.model)
                    )
                    await check_ceiling(session, run_id, projected)

                # ---- Phase 3: Stage 2 fan-out ----
                stage2_addendum = stage2_people_addendum()
                # Build the (sub_event_id, domain) pairs in temporal order.
                ordered_sub_events: list[tuple[int, SubEventDomain]] = []
                for d in sub_events_domain:
                    sid = _domain_to_sub_event_id(
                        d, asset_to_subevent_id
                    )
                    if sid is not None:
                        ordered_sub_events.append((sid, d))

                # Fire the first Stage 2 call alone so it writes the
                # cache; subsequent calls read it. Then fan out the
                # rest with sem=STAGE2_CONCURRENCY.
                progress_state = {"completed": 0, "total": len(ordered_sub_events)}

                async def _one_stage2(
                    sub_id: int, domain: SubEventDomain
                ) -> None:
                    cs = candidates_by_sub_event.get(sub_id, [])
                    if not cs:
                        return
                    paths = await prefetch_stage2(immich, domain, cache_dir)
                    tech_lines = [
                        people_tech_line(c, label_map) for c in cs
                    ]

                    # M3b call site #2: ceiling check before the call
                    # fires. Project for all sub-events not yet
                    # completed — this one plus the rest. Concurrent
                    # callers may both pass the same check; the
                    # worst-case overshoot is bounded by one Stage 2
                    # call (D11 in DECISIONS.md).
                    async with session_scope() as session:
                        remaining = (
                            progress_state["total"]
                            - progress_state["completed"]
                        )
                        projected = remaining * stage2_estimate_cents(
                            run.model
                        )
                        await check_ceiling(session, run_id, projected)

                    expected = len(paths)
                    batch: JudgmentBatch = await client.run_stage2_subevent(
                        brief=brief_result.brief,
                        thumb_paths=paths,
                        tech_lines=tech_lines,
                        addendum=stage2_addendum,
                    )

                    # M3b: wrong-shape retry. SPEC §12 — Stage 2
                    # occasionally returns a judgments array that
                    # doesn't match the frame count. Retry once with
                    # an explicit reminder appended to the user
                    # message; the cached system block is unchanged so
                    # the cache hit is preserved (D9).
                    if len(batch.judgments) != expected:
                        log.warning(
                            "run %d sub_event %d: shape mismatch "
                            "(got %d, expected %d) — retrying once",
                            run_id,
                            sub_id,
                            len(batch.judgments),
                            expected,
                        )
                        reminder = (
                            f"Reminder: the judgments array MUST have "
                            f"exactly {expected} entries, one per frame, "
                            "in the same order as the thumbnails above."
                        )
                        batch = await client.run_stage2_subevent(
                            brief=brief_result.brief,
                            thumb_paths=paths,
                            tech_lines=tech_lines,
                            addendum=stage2_addendum,
                            extra_user_text=reminder,
                        )

                    if len(batch.judgments) != expected:
                        # Second mismatch — give up on this sub-event
                        # but keep the run going (D10 / D16). The M4
                        # review UI uses ``SubEvent.failure_reason`` to
                        # render "Section ranking unavailable; review
                        # manually" without false-positiving on
                        # all-violator sub-events (which legitimately
                        # have zero kept judgments).
                        log.error(
                            "run %d sub_event %d: shape mismatch on "
                            "retry (got %d, expected %d) — skipping",
                            run_id,
                            sub_id,
                            len(batch.judgments),
                            expected,
                        )
                        async with session_scope() as session:
                            await session.execute(
                                update(SubEvent)
                                .where(SubEvent.id == sub_id)
                                .values(
                                    failure_reason="stage2_retry_exhausted"
                                )
                            )
                        progress_state["completed"] += 1
                        await broker.publish(
                            run_id,
                            progress_mod.ProgressEvent(
                                progress_mod.STAGE2_PROGRESS,
                                {
                                    "completed": progress_state["completed"],
                                    "total": progress_state["total"],
                                    "failed_sub_event_id": sub_id,
                                },
                            ),
                        )
                        return

                    await _persist_stage2_batch(
                        run_id=run_id,
                        sub_event_id=sub_id,
                        domain=domain,
                        brief_set_type=brief_result.brief.set_type,
                        batch=batch,
                        addendum=stage2_addendum,
                        spec=spec,
                        model=run.model,
                    )
                    progress_state["completed"] += 1
                    await broker.publish(
                        run_id,
                        progress_mod.ProgressEvent(
                            progress_mod.STAGE2_PROGRESS,
                            {
                                "completed": progress_state["completed"],
                                "total": progress_state["total"],
                            },
                        ),
                    )

                if ordered_sub_events:
                    first_sid, first_domain = ordered_sub_events[0]
                    await _one_stage2(first_sid, first_domain)
                    sem = asyncio.Semaphore(STAGE2_CONCURRENCY)

                    async def _bounded(sid: int, dom: SubEventDomain):
                        async with sem:
                            await _one_stage2(sid, dom)

                    await asyncio.gather(
                        *(
                            _bounded(sid, dom)
                            for sid, dom in ordered_sub_events[1:]
                        )
                    )

        # ---- Phase 4: Stage 3 (deterministic assembly) ----
        async with session_scope() as session:
            judgments_by_sub_event = await _load_judgments_by_sub_event(
                session, run_id
            )
            assembly = assemble(
                judgments_by_sub_event=judgments_by_sub_event,
                target_album_size=brief_result.brief.target_album_size,
                sub_event_order=[sid for sid, _ in ordered_sub_events],
            )
            await broker.publish(
                run_id,
                progress_mod.ProgressEvent(
                    progress_mod.STAGE3_COMPLETE,
                    {
                        "album_size": len(assembly.album),
                        "excluded_by_action": assembly.excluded_by_action,
                        "excluded_by_violation": assembly.excluded_by_violation,
                        "excluded_by_score": assembly.excluded_by_score,
                        "excluded_by_dedup": assembly.excluded_by_dedup,
                    },
                ),
            )

            await session.execute(
                update(Run).where(Run.id == run_id).values(status="complete")
            )

        await broker.publish(
            run_id,
            progress_mod.ProgressEvent(progress_mod.DONE, {}),
        )

    except CostCeilingExceeded as e:
        # Mid-run hard stop per CLAUDE.md. Partial state (Stage 1
        # brief, any Stage 2 sub-events that completed before the
        # check fired) stays persisted — the run row flips to
        # ``failed`` so the M4 UI can render what was salvaged.
        # Mark every sub-event that didn't get to run with the
        # specific failure reason (D16) so the review UI can
        # distinguish "halted by budget" from "ran but had no
        # keepers" from "stage2_retry_exhausted".
        log.warning("run %d: cost ceiling exceeded: %s", run_id, e)
        await _mark_unprocessed_subevents_halted(run_id)
        await _fail_run(run_id, str(e), broker)
    except AnthropicAPIError as e:
        log.exception("run %d: Anthropic error", run_id)
        await _fail_run(run_id, f"Anthropic API error: {e}", broker)
    except Exception as e:
        log.exception("run %d: pipeline crashed", run_id)
        await _fail_run(run_id, f"pipeline error: {e}", broker)
    finally:
        gc_run_cache(cache_dir)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


async def _load_run_for_pipeline(
    session: AsyncSession, run_id: int
) -> tuple[
    Run,
    list[SubEventDomain],
    PersonLabelMap,
    dict[str, int],
]:
    """Hydrate everything the pipeline needs in one transaction.

    Returns the ``Run`` row, the partition's sub-events as
    ``SubEventDomain`` objects (with their asset-id lists in stored
    order), the per-run ``PersonLabelMap``, and an ``asset_id ->
    sub_event_id`` map for grouping candidates by sub-event later.
    """
    run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
    spec = PeopleSpec.model_validate_json(run.spec_json)
    label_map = PersonLabelMap.build(spec.person_ids)

    sub_events = (
        (
            await session.execute(
                select(SubEvent)
                .where(SubEvent.run_id == run_id)
                .order_by(SubEvent.ordinal)
            )
        )
        .scalars()
        .all()
    )
    if not sub_events:
        return run, [], label_map, {}

    sub_event_ids = [se.id for se in sub_events]
    join_rows = (
        (
            await session.execute(
                select(SubEventAsset)
                .where(SubEventAsset.sub_event_id.in_(sub_event_ids))
                .order_by(
                    SubEventAsset.sub_event_id, SubEventAsset.position
                )
            )
        )
        .scalars()
        .all()
    )
    asset_ids_by_sub: dict[int, list[str]] = {sid: [] for sid in sub_event_ids}
    asset_to_sub: dict[str, int] = {}
    for jr in join_rows:
        asset_ids_by_sub[jr.sub_event_id].append(jr.asset_id)
        asset_to_sub[jr.asset_id] = jr.sub_event_id

    sub_events_domain: list[SubEventDomain] = []
    for se in sub_events:
        ids = asset_ids_by_sub.get(se.id, [])
        if not ids:
            continue
        sub_events_domain.append(
            SubEventDomain(
                asset_ids=ids,
                start_time=se.start_time,
                end_time=se.end_time,
                centroid_gps=(
                    (se.centroid_lat, se.centroid_lon)
                    if se.centroid_lat is not None
                    and se.centroid_lon is not None
                    else None
                ),
                title=se.title,
                summary=se.summary,
            )
        )
    return run, sub_events_domain, label_map, asset_to_sub


def _domain_to_sub_event_id(
    domain: SubEventDomain, asset_to_sub: dict[str, int]
) -> int | None:
    """Map a partitioner-output ``SubEventDomain`` back to its
    persisted ``sub_event_id`` via any of its asset ids."""
    for aid in domain.asset_ids:
        sid = asset_to_sub.get(aid)
        if sid is not None:
            return sid
    return None


def _matches_sid(
    domain: SubEventDomain,
    sid: int,
    asset_to_sub: dict[str, int],
) -> bool:
    return _domain_to_sub_event_id(domain, asset_to_sub) == sid


async def _persist_stage2_batch(
    *,
    run_id: int,
    sub_event_id: int,
    domain: SubEventDomain,
    brief_set_type: str,
    batch: JudgmentBatch,
    addendum: str,
    spec: PeopleSpec,
    model: str,
) -> None:
    """Persist Stage 2 results: judgments, prompt_log, cost. One short
    session per sub-event so failures in later sub-events don't roll
    back earlier successful work."""
    async with session_scope() as session:
        # Render the cached system text for prompt_log. We don't have
        # the brief inline here so reconstruct by querying the run
        # would be wasteful — store a marker that points back at
        # stage1's prompt_log entry for the brief.
        rendered_system = (
            f"<stage2 cached prefix; brief.set_type={brief_set_type}>"
            f"\n\n{addendum}"
        )
        _assert_no_uuids(rendered_system, spec.person_ids)
        session.add(
            PromptLog(
                run_id=run_id,
                stage="stage2",
                sub_event_id=sub_event_id,
                system_text=rendered_system,
                user_text_preview=stage2_user_text(
                    len(domain.asset_ids), []
                )[:500],
                prompt_version=CURRENT_PROMPT_VERSION,
            )
        )

        for j in batch.judgments:
            session.add(
                Judgment(
                    run_id=run_id,
                    sub_event_id=sub_event_id,
                    asset_id=j.asset_id,
                    composition=j.composition,
                    aesthetic=j.aesthetic,
                    subject_quality=j.subject_quality,
                    album_inclusion_score=j.album_inclusion_score,
                    is_keeper=bool(j.is_keeper),
                    violates_constraint=j.violates_constraint,
                    suggested_action=j.suggested_action.value,
                    reason=j.reason,
                )
            )
        await record_call(
            session,
            run_id,
            model,
            batch.usage,
            stage="stage2",
            sub_event_id=sub_event_id,
        )


async def _load_judgments_by_sub_event(
    session: AsyncSession, run_id: int
) -> dict[int, list]:
    from app.curator.types import CuratorJudgment, SuggestedAction

    rows = (
        (
            await session.execute(
                select(Judgment)
                .where(Judgment.run_id == run_id)
                .where(Judgment.sub_event_id.is_not(None))
            )
        )
        .scalars()
        .all()
    )
    out: dict[int, list[CuratorJudgment]] = {}
    for r in rows:
        if r.suggested_action not in {"include", "runner_up", "exclude"}:
            continue
        out.setdefault(r.sub_event_id, []).append(
            CuratorJudgment(
                asset_id=r.asset_id,
                composition=r.composition or 0,
                aesthetic=r.aesthetic or 0,
                subject_quality=r.subject_quality or 0,
                album_inclusion_score=r.album_inclusion_score or 0,
                is_keeper=bool(r.is_keeper),
                violates_constraint=r.violates_constraint,
                suggested_action=SuggestedAction(r.suggested_action),
                reason=r.reason or "",
                cluster_rank=None,
            )
        )
    return out


async def _mark_unprocessed_subevents_halted(run_id: int) -> None:
    """Set ``failure_reason='cost_ceiling_during_stage2'`` on every
    sub-event of ``run_id`` that has neither a prior failure_reason nor
    any persisted judgments. M2 / D16.

    "No persisted judgments" is the right discriminant because Stage 2's
    persist path writes *all* judgments returned by the model — including
    excludes and violators. So a sub-event with zero rows in
    ``judgments`` was definitely never reached.

    The retry-exhaustion path in ``_one_stage2`` writes its own
    ``failure_reason`` first, so the ``IS NULL`` filter avoids
    overwriting it. Any sub-event that already failed Stage 2 in a
    different way keeps its specific reason.
    """
    try:
        async with session_scope() as session:
            sub_events = list(
                (
                    await session.execute(
                        select(SubEvent).where(SubEvent.run_id == run_id)
                    )
                ).scalars()
            )
            for se in sub_events:
                if se.failure_reason is not None:
                    continue
                has_judgments = (
                    await session.execute(
                        select(Judgment.id)
                        .where(Judgment.sub_event_id == se.id)
                        .limit(1)
                    )
                ).scalar_one_or_none() is not None
                if not has_judgments:
                    se.failure_reason = "cost_ceiling_during_stage2"
    except Exception:
        log.exception(
            "run %d: failed to mark cost-ceiling-halted sub-events", run_id
        )


async def _fail_run(
    run_id: int, message: str, broker: progress_mod.ProgressBroker
) -> None:
    try:
        async with session_scope() as session:
            await session.execute(
                update(Run)
                .where(Run.id == run_id)
                .values(status="failed", error=message[:1000])
            )
    except Exception:
        log.exception("run %d: also failed to mark run failed", run_id)
    await broker.publish(
        run_id,
        progress_mod.ProgressEvent(
            progress_mod.FAILED, {"error": message}
        ),
    )


def _assert_no_uuids(text: str, person_uuids: list[str]) -> None:
    """Privacy invariant: prompts about to be persisted must not
    contain raw target-person UUIDs. The addenda + tech_lines should
    have already mapped through ``PersonLabelMap``; this is a
    belt-and-suspenders check."""
    for uuid in person_uuids:
        if uuid in text:
            raise RuntimeError(
                f"prompt text contains a raw person UUID — privacy violation"
            )
