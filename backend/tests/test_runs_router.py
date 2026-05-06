"""Router-layer tests for runs and people endpoints.

Focused on the routing/validation surface — service-level coverage lives
in ``test_runs_service.py``. M1 covered ``narrative=true`` rejection,
pre-flight cost ceiling, GET 404, and the basic GET shape. M4 adds
coverage for the augmented GET payload (judgments + album +
excluded_counts), PATCH /judgments, and POST /commit (with mocked
Immich, since the only Immich write in the codebase lives here).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from app.curator.types import CuratorBrief
from app.main import app
from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleScope,
    PeopleSpec,
)
from app.models.runs import Judgment, Run, SubEvent
from app.routers import runs as runs_router
from app.services.config import get_immich_credentials
from app.services.db import get_session
from app.services.runs import create_run


@pytest_asyncio.fixture
async def client(test_engine: AsyncEngine) -> AsyncIterator[TestClient]:
    """A TestClient with ``get_session`` and ``get_immich_credentials``
    overridden against the in-memory engine. Lifespan is intentionally
    not triggered (no ``with`` block) so the production ``init_db`` does
    not run.
    """
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    def _override_creds() -> tuple[str, str]:
        # M1 router tests don't actually hit Immich (we reject narrative
        # before the network call, and seed the GET test directly via
        # the service). The dep just has to resolve to *something*.
        return ("http://fake-immich.local", "fake-key")

    app.dependency_overrides[get_session] = _override_get_session
    app.dependency_overrides[get_immich_credentials] = _override_creds
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# ---- /runs/people ----


def test_create_people_run_rejects_narrative_true(client: TestClient):
    """Narrative is v0.3+; 400 with a clear message rather than a silent
    skip. The Svelte form keeps the checkbox so the feature is
    visible-but-disabled."""
    response = client.post(
        "/api/v1/runs/people",
        json={
            "spec": {
                "person_ids": ["uuid-A"],
                "boolean": "or_any",
                "scope": "inclusive",
            },
            "narrative": True,
        },
    )
    assert response.status_code == 400
    assert "narrative" in response.json()["detail"].lower()


def test_create_people_run_pre_flight_rejects_when_estimate_over_ceiling(
    client: TestClient, monkeypatch
):
    """The pre-flight cost check (routers/people.py:185-193) rejects
    with 400 when the estimate exceeds the requested ceiling. M3b's
    mid-run check is the safety net; this guards the pre-flight gate
    that should catch obvious cases up front."""
    from contextlib import asynccontextmanager

    from app.models.people import CandidateAsset, PeopleResolveResult
    from app.routers import people as people_router

    async def _fake_resolve_huge(immich, spec):
        # 900 candidates on Sonnet → 4¢ stage1 + 2¢ × ceil(900/60) = 34¢.
        # Well above the 10¢ ceiling we'll request.
        cs = [
            CandidateAsset(
                asset_id=f"big{i:04d}",
                captured_at="2026-05-04T09:00:00Z",
                width=4000,
                height=3000,
            )
            for i in range(900)
        ]
        return PeopleResolveResult(spec=spec, candidates=cs)

    @asynccontextmanager
    async def _fake_open_client(_url, _key):
        yield object()

    monkeypatch.setattr(
        people_router, "resolve_people_candidates", _fake_resolve_huge
    )
    monkeypatch.setattr(people_router, "open_client", _fake_open_client)

    response = client.post(
        "/api/v1/runs/people",
        json={
            "spec": {
                "person_ids": ["uuid-A"],
                "boolean": "or_any",
                "scope": "inclusive",
            },
            "cost_ceiling_cents": 10,
        },
    )
    assert response.status_code == 400, response.text
    assert "ceiling" in response.json()["detail"].lower()


# ---- GET /runs/{id} ----


def test_get_run_404_on_missing(client: TestClient):
    response = client.get("/api/v1/runs/9999")
    assert response.status_code == 404
    assert "9999" in response.json()["detail"]


@pytest.mark.asyncio
async def test_get_run_returns_persisted_state(
    client: TestClient, test_engine: AsyncEngine
):
    """Seed a run via the service, then fetch it over HTTP. Verifies
    the response shape (RunDetail + SubEventOut) matches what the
    schema produces."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )
    t0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)
    candidates = [
        CandidateAsset(
            asset_id=f"asset{i}",
            captured_at=(t0 + timedelta(minutes=i * 5))
            .isoformat()
            .replace("+00:00", "Z"),
            width=4000,
            height=3000,
        )
        for i in range(4)
    ]
    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=candidates)

    response = client.get(f"/api/v1/runs/{run_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == run_id
    assert body["mode"] == "people"
    assert body["status"] == "pending"
    assert body["narrative"] is False
    assert body["cost_ceiling_cents"] == 200
    assert len(body["sub_events"]) == 1
    se = body["sub_events"][0]
    assert se["ordinal"] == 0
    assert se["asset_count"] == 4
    # M4 fields land on the M1 baseline payload too — empty when no
    # brief / no judgments yet.
    assert body["brief"] is None
    assert body["album"] == []
    assert body["judgments"] == []
    assert body["excluded_counts"]["missing_timestamp"] == 0
    assert body["spec"]["person_ids"] == ["uuid-A"]


# ---- M4: extended GET /runs/{id} with judgments + album + excluded_counts ----


async def _seed_complete_run_async(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[int, list[int]]:
    """Build a run that looks like a finished pipeline:

    * 4 candidates → 1 sub-event of 4 assets,
    * Stage 1 brief persisted with target_album_size=2,
    * Stage 2 judgments: 2 INCLUDE (high score), 1 RUNNER_UP, 1 EXCLUDE,
    * One D4 missing-timestamp synthetic exclude (sub_event_id IS NULL).
    """
    from sqlalchemy import select

    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )
    t0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)
    cands = [
        CandidateAsset(
            asset_id=f"asset{i}",
            captured_at=(t0 + timedelta(minutes=i * 5))
            .isoformat()
            .replace("+00:00", "Z"),
            width=4000,
            height=3000,
        )
        for i in range(4)
    ]
    # Plus a missing-timestamp candidate that will become a D4 exclude.
    cands.append(
        CandidateAsset(
            asset_id="asset_no_time",
            captured_at=None,
            width=1,
            height=1,
        )
    )

    brief = CuratorBrief(
        set_type="people_album",
        subjects=["Person A"],
        narrative_arc="Spring afternoon at the park",
        dominant_style="natural light",
        explicit_constraints=[],
        target_album_size=2,
    )

    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=cands)
    async with factory() as s:
        await s.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(brief_json=brief.model_dump_json(), status="complete")
        )
        sub_events = list(
            (
                await s.execute(
                    select(SubEvent).where(SubEvent.run_id == run_id)
                )
            ).scalars()
        )
        sub_event_ids = [se.id for se in sub_events]
        assert len(sub_event_ids) == 1, sub_event_ids
        sub_id = sub_event_ids[0]

        # Two strong includes, one runner_up, one exclude.
        judgments = [
            Judgment(
                run_id=run_id,
                sub_event_id=sub_id,
                asset_id="asset0",
                composition=8,
                aesthetic=8,
                subject_quality=8,
                album_inclusion_score=9,
                is_keeper=True,
                suggested_action="include",
                reason="lead frame",
            ),
            Judgment(
                run_id=run_id,
                sub_event_id=sub_id,
                asset_id="asset1",
                composition=7,
                aesthetic=8,
                subject_quality=7,
                album_inclusion_score=8,
                is_keeper=True,
                suggested_action="include",
                reason="solid",
            ),
            Judgment(
                run_id=run_id,
                sub_event_id=sub_id,
                asset_id="asset2",
                composition=6,
                aesthetic=6,
                subject_quality=6,
                album_inclusion_score=5,
                is_keeper=False,
                suggested_action="runner_up",
                reason="ok",
            ),
            Judgment(
                run_id=run_id,
                sub_event_id=sub_id,
                asset_id="asset3",
                composition=3,
                aesthetic=3,
                subject_quality=3,
                album_inclusion_score=2,
                is_keeper=False,
                suggested_action="exclude",
                reason="blurry",
            ),
        ]
        for j in judgments:
            s.add(j)
        await s.commit()
    return run_id, sub_event_ids


@pytest_asyncio.fixture
async def seeded_run(test_engine: AsyncEngine) -> tuple[int, list[int]]:
    """Async-fixture wrapper around ``_seed_complete_run_async``. Tests
    that need a fully populated 'complete' run consume this rather than
    re-seeding inline."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    return await _seed_complete_run_async(factory)


def test_get_run_returns_album_and_drop_counts_when_complete(
    client: TestClient, seeded_run: tuple[int, list[int]]
):
    """End-to-end: a 'complete' run with a brief + judgments produces a
    populated album (top-N by score), an Excluded panel with non-zero
    drop counts, and the D4 missing-timestamp synthetic exclude
    counted separately."""
    run_id, _ = seeded_run

    response = client.get(f"/api/v1/runs/{run_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "complete"
    assert body["brief"] is not None
    assert body["brief"]["target_album_size"] == 2

    # Album = top-2 INCLUDE by score → asset0 (9), asset1 (8).
    album = body["album"]
    assert [e["asset_id"] for e in album] == ["asset0", "asset1"]
    assert all(e["suggested_action"] == "include" for e in album)

    # Judgments = 4 stage-2 + 1 D4 missing-timestamp = 5 rows.
    assert len(body["judgments"]) == 5
    by_action = {j["asset_id"]: j["suggested_action"] for j in body["judgments"]}
    assert by_action["asset0"] == "include"
    assert by_action["asset3"] == "exclude"
    assert by_action["asset_no_time"] == "exclude"

    # Drop counters: 1 model exclude (asset3), runner_up wasn't picked
    # so it's a score drop, missing_timestamp == 1.
    counts = body["excluded_counts"]
    assert counts["by_action"] == 1  # asset3 (suggested=exclude)
    assert counts["by_score"] == 1  # asset2 (runner_up not picked)
    assert counts["missing_timestamp"] == 1
    assert counts["failed_sub_event_count"] == 0

    # M2: every sub-event in this seeded happy-path run has
    # failure_reason=None (it ran to completion).
    for se in body["sub_events"]:
        assert se["failure_reason"] is None


@pytest.mark.asyncio
async def test_get_run_distinguishes_failed_from_all_violators(
    client: TestClient, test_engine: AsyncEngine
):
    """**M2 / D16 regression test.**

    Two sub-events, each producing zero kept judgments — but for very
    different reasons. The pre-M2 endpoint inferred "failed" from
    ``len(judgments) == 0``, which is ambiguous: an all-violators
    sub-event (Stage 2 ranked everything but flagged each as a
    constraint violation) legitimately has zero rows but is *not*
    failed. With ``failure_reason`` as an explicit column, the GET
    endpoint can tell the two apart.
    """
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )
    t0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)
    # Two clusters far enough apart in time (gap > 90min, SPEC §6.1)
    # AND each ≥ 3 assets so the partitioner's merge-small pass leaves
    # them alone.
    se1_assets = [
        ("se1_a", t0),
        ("se1_b", t0 + timedelta(minutes=5)),
        ("se1_c", t0 + timedelta(minutes=10)),
    ]
    se2_assets = [
        ("se2_a", t0 + timedelta(hours=4)),
        ("se2_b", t0 + timedelta(hours=4, minutes=5)),
        ("se2_c", t0 + timedelta(hours=4, minutes=10)),
    ]
    cands = [
        CandidateAsset(
            asset_id=aid,
            captured_at=ts.isoformat().replace("+00:00", "Z"),
            width=4000,
            height=3000,
        )
        for aid, ts in se1_assets + se2_assets
    ]
    brief = CuratorBrief(
        set_type="people_album",
        subjects=["Person A"],
        narrative_arc="Two-section run",
        dominant_style="documentary",
        explicit_constraints=[],
        target_album_size=2,
    )
    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=cands)
    async with factory() as s:
        from sqlalchemy import select as _select
        await s.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(brief_json=brief.model_dump_json(), status="complete")
        )
        sub_events = list(
            (
                await s.execute(
                    _select(SubEvent)
                    .where(SubEvent.run_id == run_id)
                    .order_by(SubEvent.ordinal)
                )
            ).scalars()
        )
        assert len(sub_events) == 2, [
            (se.id, se.ordinal, se.start_time) for se in sub_events
        ]
        all_violators_sub = sub_events[0]
        failed_sub = sub_events[1]

        # Sub-event #1: all-violators. Stage 2 ran and produced
        # judgments, but every one is a violation. Zero kept frames,
        # but no failure — ranking succeeded.
        for asset_id in ("se1_a", "se1_b", "se1_c"):
            s.add(
                Judgment(
                    run_id=run_id,
                    sub_event_id=all_violators_sub.id,
                    asset_id=asset_id,
                    composition=5,
                    aesthetic=5,
                    subject_quality=5,
                    album_inclusion_score=2,
                    is_keeper=False,
                    violates_constraint="off-target subject",
                    suggested_action="exclude",
                    reason="violates explicit constraint",
                )
            )

        # Sub-event #2: stage2_retry_exhausted. No judgments at all,
        # ``failure_reason`` set by the pipeline's retry-exhaustion path.
        await s.execute(
            update(SubEvent)
            .where(SubEvent.id == failed_sub.id)
            .values(failure_reason="stage2_retry_exhausted")
        )
        await s.commit()

    response = client.get(f"/api/v1/runs/{run_id}")
    assert response.status_code == 200, response.text
    body = response.json()

    # Only the truly failed sub-event surfaces in the count + ids.
    assert body["excluded_counts"]["failed_sub_event_count"] == 1
    assert body["failed_sub_event_ids"] == [failed_sub.id]

    # SubEventOut exposes failure_reason directly so the UI banner can
    # render reason-specific text without re-querying.
    by_id = {se["id"]: se for se in body["sub_events"]}
    assert by_id[all_violators_sub.id]["failure_reason"] is None
    assert (
        by_id[failed_sub.id]["failure_reason"] == "stage2_retry_exhausted"
    )


# ---- M4: PATCH /runs/{id}/judgments/{asset_id} ----


def test_patch_judgment_persists_user_override(
    client: TestClient, seeded_run: tuple[int, list[int]]
):
    run_id, _ = seeded_run

    response = client.patch(
        f"/api/v1/runs/{run_id}/judgments/asset3",
        json={"user_override": "include"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["user_override"] == "include"

    # GET the run; the override should be reflected on the judgment row.
    follow = client.get(f"/api/v1/runs/{run_id}")
    by_id = {j["asset_id"]: j for j in follow.json()["judgments"]}
    assert by_id["asset3"]["user_override"] == "include"


def test_patch_judgment_clears_override_with_null(
    client: TestClient, seeded_run: tuple[int, list[int]]
):
    run_id, _ = seeded_run

    # Set, then clear.
    client.patch(
        f"/api/v1/runs/{run_id}/judgments/asset0",
        json={"user_override": "exclude"},
    )
    response = client.patch(
        f"/api/v1/runs/{run_id}/judgments/asset0",
        json={"user_override": None},
    )
    assert response.status_code == 200
    assert response.json()["user_override"] is None


def test_patch_judgment_404_on_missing_asset(
    client: TestClient, seeded_run: tuple[int, list[int]]
):
    run_id, _ = seeded_run

    response = client.patch(
        f"/api/v1/runs/{run_id}/judgments/nonexistent",
        json={"user_override": "include"},
    )
    assert response.status_code == 404


def test_patch_judgment_rejects_bad_value(
    client: TestClient, seeded_run: tuple[int, list[int]]
):
    run_id, _ = seeded_run

    response = client.patch(
        f"/api/v1/runs/{run_id}/judgments/asset0",
        json={"user_override": "maybe"},
    )
    assert response.status_code == 422


# ---- M4: POST /runs/{id}/commit ----


class _FakeImmich:
    """Mock for ImmichClient — async-context-manageable, records the
    commit call so tests can assert on payloads. Tracks state across
    create_album → add_assets_to_album so the idempotent re-commit
    path can be verified."""

    def __init__(self):
        self.created_albums: list[dict] = []
        self.added: list[tuple[str, list[str]]] = []
        self.next_album_id = "album-uuid-1"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def create_album(
        self, name: str, asset_ids: list[str], description: str = ""
    ) -> str:
        album_id = self.next_album_id
        self.created_albums.append(
            {
                "id": album_id,
                "name": name,
                "asset_ids": list(asset_ids),
                "description": description,
            }
        )
        return album_id

    async def add_assets_to_album(
        self, album_id: str, asset_ids: list[str]
    ) -> None:
        self.added.append((album_id, list(asset_ids)))


@pytest_asyncio.fixture
async def fake_immich(monkeypatch):
    """Patch ``open_client`` in routers.runs to yield a single shared
    ``_FakeImmich`` instance. Tests assert on the same instance the
    handler used."""
    fake = _FakeImmich()

    @asynccontextmanager
    async def _open(_url, _key):
        yield fake

    monkeypatch.setattr(runs_router, "open_client", _open)
    return fake


def test_commit_creates_immich_album_first_time(
    client: TestClient,
    seeded_run: tuple[int, list[int]],
    fake_immich: _FakeImmich,
):
    run_id, _ = seeded_run

    response = client.post(
        f"/api/v1/runs/{run_id}/commit",
        json={"album_name": "Park Day", "description": "test album"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True
    assert body["immich_album_id"] == "album-uuid-1"
    # Album = top-2 includes (asset0 highest score, then asset1).
    assert body["asset_ids"] == ["asset0", "asset1"]

    # Run row updated to status='committed' with album id pinned.
    follow = client.get(f"/api/v1/runs/{run_id}")
    assert follow.json()["status"] == "committed"
    assert follow.json()["immich_album_id"] == "album-uuid-1"

    assert len(fake_immich.created_albums) == 1
    assert fake_immich.created_albums[0]["name"] == "Park Day"


def test_commit_idempotent_on_recommit(
    client: TestClient,
    seeded_run: tuple[int, list[int]],
    fake_immich: _FakeImmich,
):
    """Second call to commit must update the existing album (PUT
    /albums/{id}/assets), not create a duplicate. The frontend may hit
    this on every Save click; the user shouldn't end up with N copies
    of the same album."""
    run_id, _ = seeded_run

    first = client.post(
        f"/api/v1/runs/{run_id}/commit",
        json={"album_name": "Park Day"},
    )
    assert first.status_code == 200

    second = client.post(
        f"/api/v1/runs/{run_id}/commit",
        json={"album_name": "Park Day (renamed)"},
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["created"] is False
    assert body["immich_album_id"] == "album-uuid-1"

    assert len(fake_immich.created_albums) == 1, "no duplicate album"
    # add_assets_to_album was the second-call path.
    assert len(fake_immich.added) == 1
    assert fake_immich.added[0][0] == "album-uuid-1"


def test_commit_respects_user_override(
    client: TestClient,
    seeded_run: tuple[int, list[int]],
    fake_immich: _FakeImmich,
):
    """user_override='include' on a model-excluded frame must include
    it; user_override='exclude' on an included frame must drop it.
    The Excluded panel's whole point is letting the user veto the
    model — commit time has to honor those vetoes."""
    run_id, _ = seeded_run

    # Override: pull asset3 (model said exclude) into the album, push
    # asset0 (model said include, top score) out.
    client.patch(
        f"/api/v1/runs/{run_id}/judgments/asset3",
        json={"user_override": "include"},
    )
    client.patch(
        f"/api/v1/runs/{run_id}/judgments/asset0",
        json={"user_override": "exclude"},
    )

    response = client.post(
        f"/api/v1/runs/{run_id}/commit",
        json={"album_name": "User Picks"},
    )
    assert response.status_code == 200, response.text
    asset_ids = response.json()["asset_ids"]
    assert "asset0" not in asset_ids  # excluded by user
    assert "asset1" in asset_ids  # still included
    assert "asset3" in asset_ids  # forced in by user


def test_commit_400_when_no_includes_after_overrides(
    client: TestClient,
    seeded_run: tuple[int, list[int]],
    fake_immich: _FakeImmich,
):
    """If the user vetoes every include, the album would be empty.
    Block at commit time so we don't POST a zero-asset album to Immich."""
    run_id, _ = seeded_run

    for asset in ("asset0", "asset1"):
        client.patch(
            f"/api/v1/runs/{run_id}/judgments/{asset}",
            json={"user_override": "exclude"},
        )

    response = client.post(
        f"/api/v1/runs/{run_id}/commit",
        json={"album_name": "Empty"},
    )
    assert response.status_code == 400
    assert "include" in response.json()["detail"].lower()


@pytest_asyncio.fixture
async def pending_run(test_engine: AsyncEngine) -> int:
    """Run in status='pending' (the create_run default). Used by the
    not-yet-complete commit check."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )
    t0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)
    async with factory() as s:
        return await create_run(
            s,
            spec=spec,
            candidates=[
                CandidateAsset(
                    asset_id=f"a{i}",
                    captured_at=(t0 + timedelta(minutes=i))
                    .isoformat()
                    .replace("+00:00", "Z"),
                    width=4,
                    height=3,
                )
                for i in range(2)
            ],
        )


def test_commit_400_when_run_not_complete(
    client: TestClient, pending_run: int, fake_immich: _FakeImmich
):
    """Pre-flight: a run still in status='pending' or 'running' or
    'failed' shouldn't be committable. Avoids partial-album commits
    and matches the SPEC §10 implication that commit is the terminal
    review action."""
    response = client.post(
        f"/api/v1/runs/{pending_run}/commit",
        json={"album_name": "Premature"},
    )
    assert response.status_code == 400
    assert "complete" in response.json()["detail"].lower()
    assert fake_immich.created_albums == []


def test_commit_404_on_missing_run(
    client: TestClient, fake_immich: _FakeImmich
):
    response = client.post(
        "/api/v1/runs/9999/commit",
        json={"album_name": "Ghost"},
    )
    assert response.status_code == 404


# ---- GET /runs/{id}/usage  (M1) ----


def test_get_run_usage_404_on_missing(client: TestClient):
    response = client.get("/api/v1/runs/9999/usage")
    assert response.status_code == 404
    assert "9999" in response.json()["detail"]


@pytest.mark.asyncio
async def test_get_run_usage_returns_temporal_order(
    client: TestClient, test_engine: AsyncEngine
):
    """Three ``record_call`` invocations seeded directly should come
    back from the endpoint in the order they were written, with token
    fields and cost faithfully round-tripped."""
    from app.curator.types import Usage
    from app.services.cost_tracker import record_call

    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )
    t0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)
    candidates = [
        CandidateAsset(
            asset_id=f"asset{i}",
            captured_at=(t0 + timedelta(minutes=i * 5))
            .isoformat()
            .replace("+00:00", "Z"),
            width=4000,
            height=3000,
        )
        for i in range(4)
    ]
    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=candidates)
        await record_call(
            s,
            run_id,
            "claude-sonnet-4-6",
            Usage(input_tokens=8_000, output_tokens=400),
            stage="stage1",
        )
        await record_call(
            s,
            run_id,
            "claude-sonnet-4-6",
            Usage(
                input_tokens=60_000,
                output_tokens=2_000,
                cache_creation_input_tokens=2_000,
            ),
            stage="stage2",
        )
        await record_call(
            s,
            run_id,
            "claude-sonnet-4-6",
            Usage(
                input_tokens=60_000,
                output_tokens=2_000,
                cache_read_input_tokens=2_000,
            ),
            stage="stage2",
        )
        await s.commit()

    response = client.get(f"/api/v1/runs/{run_id}/usage")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 3
    assert [r["stage"] for r in rows] == ["stage1", "stage2", "stage2"]
    assert rows[0]["input_tokens"] == 8_000
    assert rows[1]["cache_creation_input_tokens"] == 2_000
    assert rows[2]["cache_read_input_tokens"] == 2_000
    # Sum of per-row cents equals Run.cost_cents — the M1 invariant.
    body = client.get(f"/api/v1/runs/{run_id}").json()
    assert sum(r["cost_cents"] for r in rows) == body["cost_cents"]


@pytest.mark.asyncio
async def test_get_run_usage_empty_for_run_with_no_calls(
    client: TestClient, test_engine: AsyncEngine
):
    """A pending run with no Anthropic calls yet returns an empty list,
    not a 404 — the run exists, telemetry just hasn't accumulated."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )
    t0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)
    candidates = [
        CandidateAsset(
            asset_id="x",
            captured_at=t0.isoformat().replace("+00:00", "Z"),
            width=4000,
            height=3000,
        )
    ]
    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=candidates)

    response = client.get(f"/api/v1/runs/{run_id}/usage")
    assert response.status_code == 200
    assert response.json() == []
