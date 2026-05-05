"""Persistence service for run creation.

Replaces the M0 ``_enqueue_run`` stub in ``routers/people.py``. Splits
out from the router so unit tests can drive ``create_run`` directly
against an in-memory SQLModel session — exercising the full DB write
path without spinning up a FastAPI ``TestClient``.

Per D4, missing-timestamp candidates are persisted as ``judgments`` rows
with ``suggested_action='exclude'`` and ``reason='missing_timestamp'``.
This is the universal "Excluded" surface; M3a's assembler counts these
the same as constraint-violators, and M4 renders them via one path.
"""
from __future__ import annotations

from typing import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from app.curator import DEFAULT_MODEL
from app.models.people import CandidateAsset, PeopleSpec
from app.models.runs import (
    Judgment,
    PersonPresence,
    Run,
    SubEvent,
    SubEventAsset,
    subevent_domain_to_table,
)
from app.services.partitioner import partition

# Placeholder for the prompt-version constant. M2 ports
# ``docs/photosift_reference/prompts.rs`` and defines the real
# ``CURRENT_PROMPT_VERSION``; until then runs land with version 0 so the
# DB column is non-NULL but the M2 PR can backfill the right value.
_PROMPT_VERSION_PLACEHOLDER: int = 0


async def create_run(
    session: AsyncSession,
    *,
    spec: PeopleSpec,
    candidates: list[CandidateAsset],
    intent: str | None = None,
    narrative: bool = False,
    cost_ceiling_cents: int = 200,
    model: str = DEFAULT_MODEL,
) -> int:
    """Persist a new run plus its derived state. Returns the new run id.

    Caller is responsible for the request-level cost-ceiling pre-flight
    check (already in ``routers/people.py``); this function unconditionally
    persists, on the assumption the candidate set has already been judged
    sane.
    """
    run = Run(
        mode="people",
        spec_json=spec.model_dump_json(),
        intent=intent,
        narrative=narrative,
        model=model,
        prompt_version=_PROMPT_VERSION_PLACEHOLDER,
        status="pending",
        cost_cents=0,
        cost_ceiling_cents=cost_ceiling_cents,
    )
    session.add(run)
    await session.flush()
    assert run.id is not None  # populated by flush

    partition_result = await partition(candidates)

    # Sub-events + their asset-list join rows.
    sub_events: list[SubEvent] = []
    join_groups: list[list[SubEventAsset]] = []
    for ordinal, domain in enumerate(partition_result.sub_events):
        se, join_rows = subevent_domain_to_table(
            domain, run_id=run.id, ordinal=ordinal
        )
        sub_events.append(se)
        join_groups.append(join_rows)
    if sub_events:
        session.add_all(sub_events)
        await session.flush()  # populates each se.id
        flat_join: list[SubEventAsset] = []
        for se, join_rows in zip(sub_events, join_groups):
            for jr in join_rows:
                jr.sub_event_id = se.id  # type: ignore[assignment]
                flat_join.append(jr)
        if flat_join:
            session.add_all(flat_join)

    # Per-(asset, target person) presence rows. Bystander counts are
    # summarized in tech-line strings later; not persisted as rows.
    presence_rows = list(_build_presence_rows(run.id, candidates))
    if presence_rows:
        session.add_all(presence_rows)

    # D4: missing-timestamp drops persist as exclude judgments so M4's
    # Excluded panel renders them via the same path as Stage-2 excludes.
    missing = partition_result.dropped.get("missing_timestamp", [])
    if missing:
        session.add_all(
            Judgment(
                run_id=run.id,
                sub_event_id=None,
                asset_id=asset_id,
                is_keeper=False,
                suggested_action="exclude",
                reason="missing_timestamp",
            )
            for asset_id in missing
        )

    await session.commit()
    return run.id


def _build_presence_rows(
    run_id: int, candidates: Iterable[CandidateAsset]
) -> Iterable[PersonPresence]:
    """One row per (asset, target person). Composite PK guards against
    duplicates if the same presence ever shows up twice (defensive)."""
    seen: set[tuple[str, str]] = set()
    for c in candidates:
        for p in c.target_presences:
            key = (p.asset_id, p.person_id)
            if key in seen:
                continue
            seen.add(key)
            yield PersonPresence(
                run_id=run_id,
                asset_id=p.asset_id,
                person_id=p.person_id,
                bbox_area_ratio=p.bbox_area_ratio,
                is_primary=p.is_primary,
            )
