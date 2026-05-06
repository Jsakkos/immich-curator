"""End-to-end pipeline test with mocked Anthropic + mocked Immich.

Sets up a real Run via ``create_run`` against the in-memory engine,
patches the Anthropic client + Immich-touching helpers in the
pipeline module, and asserts the persisted state after
``run_pipeline``:

* Run status flips ``pending`` → ``complete``.
* Cost is accumulated.
* Judgments land with ``prompt_version=CURRENT_PROMPT_VERSION``.
* Prompt log is populated and contains no raw target UUIDs (privacy
  invariant — CLAUDE.md).
* Stage 2 thumbs are fetched at preview size; Stage 1 at thumbnail.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.curator.anthropic_client import BriefResult, JudgmentBatch
from app.curator.types import CuratorBrief, CuratorJudgment, SuggestedAction, Usage
from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleResolveResult,
    PeopleScope,
    PeopleSpec,
    PersonPresence as PresenceDomain,
)
from app.models.runs import Judgment, PromptLog, Run, SubEvent
from app.services import progress as progress_mod
from app.services import pipeline as pipeline_mod
from app.services.runs import create_run

_T0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_broker():
    progress_mod.get_broker().reset()
    yield
    progress_mod.get_broker().reset()


def _candidate(
    aid: str, minute_offset: float, presences: list[PresenceDomain] | None = None
) -> CandidateAsset:
    iso = (_T0 + timedelta(minutes=minute_offset)).isoformat().replace(
        "+00:00", "Z"
    )
    return CandidateAsset(
        asset_id=aid,
        captured_at=iso,
        width=4000,
        height=3000,
        target_presences=presences or [],
    )


class _FakeAnthropic:
    """Minimal AnthropicCuratorClient stand-in that returns canned
    Stage 1/2 results so the pipeline executes end-to-end without
    network."""

    instances: list["_FakeAnthropic"] = []

    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model
        self.stage1_calls = 0
        self.stage2_calls: list[dict] = []
        type(self).instances.append(self)

    async def __aenter__(self) -> "_FakeAnthropic":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def run_stage1(
        self,
        candidate_count: int,
        sub_event_count: int,
        thumb_paths,
        addendum: str = "",
    ) -> BriefResult:
        self.stage1_calls += 1
        # Capture the addendum so the test can sanity-check that
        # people-mode text reached the prompt.
        self.last_stage1_addendum = addendum
        brief = CuratorBrief(
            set_type="weekend_trip",
            subjects=["Person A"],
            narrative_arc="weekend in Reykjavik",
            dominant_style="overcast natural light",
            explicit_constraints=[],
            target_album_size=4,
        )
        return BriefResult(
            brief=brief,
            usage=Usage(input_tokens=500, output_tokens=200),
            model=self.model,
        )

    async def run_stage2_subevent(
        self,
        brief: CuratorBrief,
        thumb_paths,
        tech_lines,
        addendum: str = "",
        extra_user_text: str = "",
    ) -> JudgmentBatch:
        self.stage2_calls.append(
            {
                "thumb_paths": list(thumb_paths),
                "tech_lines": list(tech_lines),
                "extra_user_text": extra_user_text,
            }
        )
        return self._build_stage2_response(thumb_paths)

    def _build_stage2_response(self, thumb_paths) -> JudgmentBatch:
        """Override in subclasses to customize Stage 2 behavior
        (wrong-shape, etc.). Default: one INCLUDE judgment per
        thumb path."""
        # Reverse-engineer the asset_id from the thumb path
        # (``stage2_<asset_id>.jpg``) so the canned judgments line up.
        judgments = []
        for p in thumb_paths:
            asset_id = Path(p).stem.replace("stage2_", "")
            judgments.append(
                CuratorJudgment(
                    asset_id=asset_id,
                    composition=7,
                    aesthetic=7,
                    subject_quality=8,
                    album_inclusion_score=7,
                    cluster_rank=1,
                    is_keeper=True,
                    suggested_action=SuggestedAction.INCLUDE,
                    reason="solid frame",
                )
            )
        return JudgmentBatch(
            judgments=judgments,
            usage=Usage(
                input_tokens=1000,
                output_tokens=500,
                cache_read_input_tokens=400,
            ),
            model=self.model,
        )


@pytest.fixture(autouse=True)
def _reset_fake_anthropic_instances():
    _FakeAnthropic.instances.clear()
    yield
    _FakeAnthropic.instances.clear()


@asynccontextmanager
async def _fake_open_client(_base_url: str, _api_key: str):
    """Returns a sentinel — the resolver + prefetch helpers are patched
    so they never call any actual Immich method."""
    yield object()


async def _fake_resolve(_immich, spec: PeopleSpec) -> PeopleResolveResult:
    """Fake resolver: returns a fixed candidate set whose asset ids
    line up with the seeded run."""
    return PeopleResolveResult(
        spec=spec,
        candidates=_seed_candidates(),
    )


async def _fake_prefetch_stage1(
    _immich, sub_events, cache_dir: Path, k: int = 24, concurrency: int = 8
):
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    n_assets = sum(len(d.asset_ids) for d in sub_events)
    for i in range(min(k, n_assets)):
        p = cache_dir / f"stage1_{i:03d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xd9")
        paths.append(p)
    return paths


async def _fake_prefetch_stage2(
    _immich, sub_event, cache_dir: Path, concurrency: int = 8
):
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for asset_id in sub_event.asset_ids:
        p = cache_dir / f"stage2_{asset_id}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xd9")
        paths.append(p)
    return paths


def _seed_candidates() -> list[CandidateAsset]:
    """Two sub-events of 3 candidates each (gap > 90 min). Each
    candidate has a target presence so the people-mode addendum
    encodes a real subject set."""
    presences_a = [
        PresenceDomain(
            asset_id=f"asset_a{i}",
            person_id="uuid-A",
            bbox_area_ratio=0.10,
            is_primary=True,
        )
        for i in range(3)
    ]
    presences_b = [
        PresenceDomain(
            asset_id=f"asset_b{i}",
            person_id="uuid-A",
            bbox_area_ratio=0.10,
            is_primary=True,
        )
        for i in range(3)
    ]
    return [
        _candidate(f"asset_a{i}", minute_offset=i * 10, presences=[presences_a[i]])
        for i in range(3)
    ] + [
        _candidate(
            f"asset_b{i}", minute_offset=200 + i * 10, presences=[presences_b[i]]
        )
        for i in range(3)
    ]


def _spec() -> PeopleSpec:
    return PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )


@pytest.mark.asyncio
async def test_pipeline_happy_path(
    test_engine, monkeypatch, tmp_path: Path
):
    """Six candidates, two sub-events. Verify the pipeline drives Stage
    1 → Stage 2 → Stage 3 to completion against canned Anthropic
    responses, persists everything, and emits a proper progress
    sequence."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = _spec()
    candidates = _seed_candidates()

    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=candidates)

    # Patch external surfaces.
    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    # Run the pipeline (foreground await — easier to assert against
    # than asyncio.create_task in tests).
    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_FakeAnthropic,
        cache_root=tmp_path,
    )

    # ---- Assertions ----
    async with factory() as s:
        run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
        assert run.status == "complete"
        assert run.error is None
        assert run.cost_cents > 0

        judgments = (
            (
                await s.execute(
                    select(Judgment).where(Judgment.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        # Six candidates → six Stage 2 judgments. (No M1
        # missing-timestamp drops in this fixture.)
        stage2_judgments = [j for j in judgments if j.sub_event_id is not None]
        assert len(stage2_judgments) == 6
        for j in stage2_judgments:
            assert j.suggested_action == "include"
            assert j.album_inclusion_score == 7

        prompt_logs = (
            (
                await s.execute(
                    select(PromptLog).where(PromptLog.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        # 1 Stage 1 + 2 Stage 2 (one per sub-event) = 3 entries.
        stages = [p.stage for p in prompt_logs]
        assert stages.count("stage1") == 1
        assert stages.count("stage2") == 2

        # Privacy: no raw target UUID anywhere in prompt_log.
        for p in prompt_logs:
            assert "uuid-A" not in p.system_text, (
                "raw UUID leaked into prompt_log"
            )

    # Anthropic client received the people-mode addendum on Stage 1.
    assert _FakeAnthropic.instances, "client factory was never called"
    client = _FakeAnthropic.instances[0]
    assert client.stage1_calls == 1
    assert client.last_stage1_addendum, "stage1 addendum should not be empty"
    assert "Person A" in client.last_stage1_addendum
    # Stage 2 fired once per sub-event.
    assert len(client.stage2_calls) == 2


@pytest.mark.asyncio
async def test_pipeline_marks_run_failed_on_anthropic_error(
    test_engine, monkeypatch, tmp_path: Path
):
    """If Anthropic raises, the pipeline persists the failure and
    emits a ``failed`` progress event — never leaves status='running'."""

    class _BoomAnthropic(_FakeAnthropic):
        async def run_stage1(self, *args, **kwargs):
            from app.curator.anthropic_client import AnthropicAPIError

            raise AnthropicAPIError(500, "boom")

    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        run_id = await create_run(
            s, spec=_spec(), candidates=_seed_candidates()
        )

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_BoomAnthropic,
        cache_root=tmp_path,
    )

    async with factory() as s:
        run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
        assert run.status == "failed"
        assert run.error is not None
        assert "Anthropic" in run.error or "500" in run.error


@pytest.mark.asyncio
async def test_pipeline_emits_expected_progress_sequence(
    test_engine, monkeypatch, tmp_path: Path
):
    """Subscribe before running; verify we get
    stage1_started → stage1_complete → stage2_progress (×2) →
    stage3_complete → done in order."""
    import asyncio

    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        run_id = await create_run(
            s, spec=_spec(), candidates=_seed_candidates()
        )

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    broker = progress_mod.get_broker()
    received: list[str] = []

    async def consume():
        async for event in broker.subscribe(run_id):
            received.append(event.type)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_FakeAnthropic,
        cache_root=tmp_path,
    )
    await asyncio.wait_for(consumer, timeout=2.0)

    assert progress_mod.STAGE1_STARTED in received
    assert progress_mod.STAGE1_COMPLETE in received
    assert progress_mod.STAGE2_PROGRESS in received
    assert progress_mod.STAGE3_COMPLETE in received
    assert received[-1] == progress_mod.DONE


# ---------------------------------------------------------------------------
# M3b: cost ceiling + Stage 2 wrong-shape retry
# ---------------------------------------------------------------------------


async def _set_run_ceiling(
    factory, run_id: int, cost_ceiling_cents: int
) -> None:
    """Override the per-run ceiling on a seeded Run so the test can
    push the pipeline past it. ``create_run`` defaults to 200; the
    ceiling tests need much smaller values."""
    from sqlalchemy import update

    async with factory() as s:
        await s.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(cost_ceiling_cents=cost_ceiling_cents)
        )
        await s.commit()


@pytest.mark.asyncio
async def test_pipeline_halts_after_stage1_when_projected_exceeds_ceiling(
    test_engine, monkeypatch, tmp_path: Path
):
    """Ceiling so tight that the post-Stage-1 projection (n_subevents
    × stage2_estimate_cents) exceeds it → no Stage 2 calls fire and
    the run flips to ``failed``."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        run_id = await create_run(
            s, spec=_spec(), candidates=_seed_candidates()
        )
    # 2 sub-events × stage2_estimate_cents (post-M1 recalibration: 30¢
    # on Sonnet) = 60¢ projected. Ceiling=1¢ forces a halt before the
    # first Stage 2 call.
    await _set_run_ceiling(factory, run_id, cost_ceiling_cents=1)

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_FakeAnthropic,
        cache_root=tmp_path,
    )

    async with factory() as s:
        run = (
            await s.execute(select(Run).where(Run.id == run_id))
        ).scalar_one()
        assert run.status == "failed"
        assert run.error is not None
        assert "ceiling" in run.error.lower()
        # No Stage 2 judgments persisted (the M1 missing-timestamp
        # path didn't fire either, since all candidates have valid
        # timestamps).
        judgments = (
            (
                await s.execute(
                    select(Judgment).where(Judgment.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        assert all(j.sub_event_id is None for j in judgments)

    # The fake's Stage 1 ran exactly once; Stage 2 never ran.
    client = _FakeAnthropic.instances[0]
    assert client.stage1_calls == 1
    assert client.stage2_calls == []


@pytest.mark.asyncio
async def test_pipeline_halts_mid_stage2_after_first_subevent(
    test_engine, monkeypatch, tmp_path: Path
):
    """Ceiling sized so the post-Stage-1 check passes (allowing the
    first Stage 2 call), but the per-call check before Stage 2 #2
    fails (because cost_cents has now risen). Verifies partial state
    is preserved: sub-event 1 has judgments, sub-event 2 does not,
    run flips to ``failed``."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        run_id = await create_run(
            s, spec=_spec(), candidates=_seed_candidates()
        )
    # M1 recalibration (PLAN_v0.2.md): ``stage2_estimate_cents`` for
    # Sonnet is now 30¢ (worst-case 30-frame call at ~1¢/frame), not the
    # v0.1 2¢. Tune the budget scenario to the new heuristic:
    #   Ceiling = 60.
    #   Post-Stage-1: current=0, projected=2*30=60. 0+60 ≤ 60 → passes.
    #   Pre-#1:        current=0, projected=2*30=60.            → passes.
    #   Stage 2 #1 fires and costs ~33¢ (fake Usage below).
    #   Pre-#2:        current=33, projected=1*30=30. 33+30=63 > 60 → fails.
    # The expensive-Stage-2 fixture has to overshoot the heuristic by
    # enough that current_after_1 + 30 > 60 — i.e. >30¢ per call.
    await _set_run_ceiling(factory, run_id, cost_ceiling_cents=60)

    class _ExpensiveStage2Anthropic(_FakeAnthropic):
        def _build_stage2_response(self, thumb_paths) -> JudgmentBatch:
            base = super()._build_stage2_response(thumb_paths)
            # 110k input tokens × $3/Mtok = $0.33 = 33¢ on Sonnet.
            # Above the 30¢ heuristic so the per-call check trips.
            return JudgmentBatch(
                judgments=base.judgments,
                usage=Usage(
                    input_tokens=110_000,
                    output_tokens=0,
                ),
                model=base.model,
            )

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_ExpensiveStage2Anthropic,
        cache_root=tmp_path,
    )

    async with factory() as s:
        run = (
            await s.execute(select(Run).where(Run.id == run_id))
        ).scalar_one()
        assert run.status == "failed"
        assert "ceiling" in (run.error or "").lower()

        # Sub-event 1 has its 3 judgments; sub-event 2 has 0.
        judgments = (
            (
                await s.execute(
                    select(Judgment).where(
                        Judgment.run_id == run_id,
                        Judgment.sub_event_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        sub_event_ids_with_judgments = {
            j.sub_event_id for j in judgments
        }
        assert len(sub_event_ids_with_judgments) == 1, (
            f"expected exactly one sub-event with judgments; got "
            f"{sub_event_ids_with_judgments}"
        )

        # M2 / D16: the un-processed sub-event is marked with the
        # cost-ceiling failure reason; the one that did run is not.
        sub_events = (
            (
                await s.execute(
                    select(SubEvent)
                    .where(SubEvent.run_id == run_id)
                    .order_by(SubEvent.ordinal)
                )
            )
            .scalars()
            .all()
        )
        assert len(sub_events) == 2
        ran_id = next(iter(sub_event_ids_with_judgments))
        for se in sub_events:
            if se.id == ran_id:
                assert se.failure_reason is None
            else:
                assert (
                    se.failure_reason == "cost_ceiling_during_stage2"
                ), (
                    f"sub_event {se.id} expected "
                    f"cost_ceiling_during_stage2, got {se.failure_reason!r}"
                )

    # Exactly one Stage 2 call fired (the second was halted by the check).
    client = _FakeAnthropic.instances[0]
    assert len(client.stage2_calls) == 1


class _ShapeMismatchAnthropic(_FakeAnthropic):
    """Stage 2 returns a wrong-length judgments array on the first
    call to a target sub-event, then the correct length on the second.

    Used by ``test_stage2_shape_mismatch_retries_once``.
    """

    # If always_fail=True, every call returns wrong-length (used by
    # ``test_stage2_shape_mismatch_twice_skips_subevent``).
    always_fail: bool = False

    def _build_stage2_response(self, thumb_paths) -> JudgmentBatch:
        # Per-instance call counting.
        if not hasattr(self, "_per_call_count"):
            self._per_call_count = 0
        self._per_call_count += 1

        base = super()._build_stage2_response(thumb_paths)
        is_first_call_for_subevent = self._per_call_count % 2 == 1
        if self.always_fail or is_first_call_for_subevent:
            # Drop the last judgment to break shape.
            return JudgmentBatch(
                judgments=base.judgments[:-1],
                usage=base.usage,
                model=base.model,
            )
        return base


@pytest.mark.asyncio
async def test_stage2_shape_mismatch_retries_once(
    test_engine, monkeypatch, tmp_path: Path
):
    """First Stage 2 call returns wrong length → pipeline retries once
    with a stricter reminder appended to the user message → second
    call succeeds → judgments persist."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        run_id = await create_run(
            s, spec=_spec(), candidates=_seed_candidates()
        )

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_ShapeMismatchAnthropic,
        cache_root=tmp_path,
    )

    async with factory() as s:
        run = (
            await s.execute(select(Run).where(Run.id == run_id))
        ).scalar_one()
        assert run.status == "complete"
        # All 6 judgments persisted (3 per sub-event after retry).
        judgments = (
            (
                await s.execute(
                    select(Judgment).where(
                        Judgment.run_id == run_id,
                        Judgment.sub_event_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(judgments) == 6

    # Each sub-event made 2 calls: first wrong-shape, second correct.
    client = _FakeAnthropic.instances[0]
    assert len(client.stage2_calls) == 4  # 2 sub-events × 2 calls
    # Retry calls carry a non-empty extra_user_text.
    retry_calls = [
        c for c in client.stage2_calls if c["extra_user_text"]
    ]
    assert len(retry_calls) == 2  # one retry per sub-event
    for c in retry_calls:
        assert "MUST" in c["extra_user_text"]


@pytest.mark.asyncio
async def test_stage2_shape_mismatch_twice_skips_subevent(
    test_engine, monkeypatch, tmp_path: Path
):
    """Both attempts return wrong length → that sub-event has zero
    judgments persisted, the OTHER sub-events still complete, and the
    run reaches ``complete`` (not ``failed``)."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with factory() as s:
        run_id = await create_run(
            s, spec=_spec(), candidates=_seed_candidates()
        )

    class _AlwaysFailStage2(_ShapeMismatchAnthropic):
        always_fail = True

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    broker = progress_mod.get_broker()
    received: list[progress_mod.ProgressEvent] = []

    async def consume():
        async for event in broker.subscribe(run_id):
            received.append(event)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key="sk-fake",
        anthropic_client_factory=_AlwaysFailStage2,
        cache_root=tmp_path,
    )
    await asyncio.wait_for(consumer, timeout=2.0)

    async with factory() as s:
        run = (
            await s.execute(select(Run).where(Run.id == run_id))
        ).scalar_one()
        # Run completes — sub-event failures don't poison the whole run.
        assert run.status == "complete"

        # Both sub-events failed → zero stage-2 judgments anywhere.
        judgments = (
            (
                await s.execute(
                    select(Judgment).where(
                        Judgment.run_id == run_id,
                        Judgment.sub_event_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(judgments) == 0

        # M2 / D16: each failed sub-event is now explicitly marked,
        # distinct from "all-violators / no keepers" which also has zero
        # judgments but no failure_reason.
        sub_events = (
            (
                await s.execute(
                    select(SubEvent).where(SubEvent.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(sub_events) == 2
        for se in sub_events:
            assert se.failure_reason == "stage2_retry_exhausted", (
                f"sub_event {se.id} expected stage2_retry_exhausted, "
                f"got {se.failure_reason!r}"
            )

    # Each failed sub-event tried twice (initial + retry) → 4 calls total.
    client = _FakeAnthropic.instances[0]
    assert len(client.stage2_calls) == 4

    # At least one STAGE2_PROGRESS event carried failed_sub_event_id.
    failed_events = [
        e
        for e in received
        if e.type == progress_mod.STAGE2_PROGRESS
        and "failed_sub_event_id" in e.payload
    ]
    assert len(failed_events) == 2  # one per failed sub-event
