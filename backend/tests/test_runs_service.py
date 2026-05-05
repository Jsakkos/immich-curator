"""Tests for ``app.services.runs.create_run``.

Drives the persistence layer directly against an in-memory SQLModel
session (via the ``session`` fixture in ``conftest.py``). Verifies:

- the ``Run`` row lands with the spec round-tripping cleanly,
- ``SubEvent`` + ``SubEventAsset`` rows match the partitioner output,
- ``PersonPresence`` rows match candidate target presences,
- D4: missing-timestamp candidates land in ``judgments`` with
  ``reason='missing_timestamp'``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleScope,
    PeopleSpec,
    PersonPresence as PresenceDomain,
)
from app.models.runs import (
    Judgment,
    PersonPresence as PresenceRow,
    Run,
    SubEvent,
    SubEventAsset,
)
from app.services.runs import create_run


_T0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)


def _candidate(
    aid: str,
    captured_at: Optional[datetime] = _T0,
    presences: list[PresenceDomain] | None = None,
) -> CandidateAsset:
    iso: Optional[str] = None
    if captured_at is not None:
        iso = captured_at.isoformat().replace("+00:00", "Z")
    return CandidateAsset(
        asset_id=aid,
        captured_at=iso,
        width=4000,
        height=3000,
        target_presences=presences or [],
    )


def _spec(person_ids: list[str] | None = None) -> PeopleSpec:
    return PeopleSpec(
        person_ids=person_ids or ["person-uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )


@pytest.mark.asyncio
async def test_create_run_persists_row_with_spec_round_trip(
    session: AsyncSession,
):
    spec = _spec(["uuid-A", "uuid-B"])
    candidates = [
        _candidate(f"asset{i}", _T0 + timedelta(minutes=i * 5))
        for i in range(5)
    ]
    run_id = await create_run(
        session,
        spec=spec,
        candidates=candidates,
        intent="trip to Iceland",
        narrative=False,
        cost_ceiling_cents=300,
    )

    run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert run.mode == "people"
    assert run.status == "pending"
    assert run.cost_cents == 0
    assert run.cost_ceiling_cents == 300
    assert run.intent == "trip to Iceland"
    assert run.narrative is False

    # Spec round-trips cleanly via PeopleSpec.model_validate_json.
    round_tripped = PeopleSpec.model_validate_json(run.spec_json)
    assert round_tripped.person_ids == ["uuid-A", "uuid-B"]
    # boolean defaults rewrite is per the spec validator; we set OR_ANY.
    assert round_tripped.boolean == PeopleBoolean.OR_ANY


@pytest.mark.asyncio
async def test_create_run_persists_sub_events_and_join_rows(
    session: AsyncSession,
):
    candidates = [
        _candidate(f"asset{i}", _T0 + timedelta(minutes=i * 5))
        for i in range(6)
    ]
    run_id = await create_run(
        session, spec=_spec(), candidates=candidates
    )

    sub_events = (
        (await session.execute(select(SubEvent).where(SubEvent.run_id == run_id)))
        .scalars()
        .all()
    )
    # 6 assets in a tight time window → one sub-event.
    assert len(sub_events) == 1
    se = sub_events[0]
    assert se.ordinal == 0
    assert se.asset_count == 6

    join_rows = (
        (
            await session.execute(
                select(SubEventAsset).where(SubEventAsset.sub_event_id == se.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(join_rows) == 6
    # Join rows are ordered by position, mirroring the partitioner's
    # time-sorted output.
    by_position = sorted(join_rows, key=lambda r: r.position)
    assert [r.asset_id for r in by_position] == [f"asset{i}" for i in range(6)]


@pytest.mark.asyncio
async def test_create_run_persists_target_person_presence(
    session: AsyncSession,
):
    presences_a = [
        PresenceDomain(
            asset_id="asset0",
            person_id="uuid-A",
            bbox_area_ratio=0.25,
            is_primary=True,
        ),
        PresenceDomain(
            asset_id="asset0",
            person_id="uuid-B",
            bbox_area_ratio=0.10,
            is_primary=False,
        ),
    ]
    candidates = [
        _candidate("asset0", _T0, presences=presences_a),
        _candidate("asset1", _T0 + timedelta(minutes=5)),
    ]
    run_id = await create_run(
        session, spec=_spec(["uuid-A", "uuid-B"]), candidates=candidates
    )

    rows = (
        (
            await session.execute(
                select(PresenceRow).where(PresenceRow.run_id == run_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2
    by_person = {r.person_id: r for r in rows}
    assert by_person["uuid-A"].bbox_area_ratio == 0.25
    assert by_person["uuid-A"].is_primary is True
    assert by_person["uuid-B"].is_primary is False


@pytest.mark.asyncio
async def test_create_run_persists_missing_timestamp_as_exclude_judgment(
    session: AsyncSession,
):
    candidates = [
        _candidate("good", _T0),
        _candidate("missing_a", captured_at=None),
        _candidate("missing_b", captured_at=None),
    ]
    run_id = await create_run(
        session, spec=_spec(), candidates=candidates
    )

    judgments = (
        (
            await session.execute(
                select(Judgment).where(Judgment.run_id == run_id)
            )
        )
        .scalars()
        .all()
    )
    by_asset = {j.asset_id: j for j in judgments}
    assert set(by_asset.keys()) == {"missing_a", "missing_b"}
    for j in judgments:
        assert j.suggested_action == "exclude"
        assert j.reason == "missing_timestamp"
        assert j.is_keeper is False
        assert j.composition is None
        assert j.album_inclusion_score is None
        assert j.sub_event_id is None


@pytest.mark.asyncio
async def test_create_run_with_no_candidates_persists_run_only(
    session: AsyncSession,
):
    """Edge: empty candidate list. The run row lands; no derived rows.
    The router-level pre-flight already rejects empty candidate sets,
    but the service shouldn't crash if it ever sees one."""
    run_id = await create_run(
        session, spec=_spec(), candidates=[]
    )
    sub_events = (
        (await session.execute(select(SubEvent).where(SubEvent.run_id == run_id)))
        .scalars()
        .all()
    )
    assert sub_events == []
    judgments = (
        (await session.execute(select(Judgment).where(Judgment.run_id == run_id)))
        .scalars()
        .all()
    )
    assert judgments == []
