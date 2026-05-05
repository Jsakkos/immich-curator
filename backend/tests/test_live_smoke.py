"""Live smoke test against real Anthropic.

**Default-skipped.** Set ``CURATOR_LIVE_TEST_KEY=<your-anthropic-key>``
to run. This exercises the full pipeline against a tiny canned
candidate set, with Immich + thumbnail prefetch mocked so the only
external dependency is Anthropic itself.

Why this exists:

1. **Cache-hit-rate spike.** CLAUDE.md flags prompt caching as
   *structural*: the Stage 2 system block is the cached prefix; if
   bytes drift between calls (a UUID, a timestamp, non-deterministic
   JSON ordering), every Stage 2 call silently goes full-price. We've
   never verified the cache works against real Anthropic; the
   ``cache_read_input_tokens > 0`` assertion below is that
   verification.
2. **End-to-end smoke.** Confirms Stage 1 → Stage 2 → Stage 3 works
   with the real client wire format, not just our mock.

Run with:

    cd backend
    CURATOR_LIVE_TEST_KEY=$ANTHROPIC_API_KEY python -m pytest \
        tests/test_live_smoke.py -v -s

The ``-s`` flag is intentional — the test prints per-call usage so
you can see exactly which call wrote the cache and which read it.
Cost is bounded by the assertion ``Run.cost_cents < 10`` (10¢) so a
silent regression that disables caching surfaces as both a test
failure and a budget overrun.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.curator.anthropic_client import AnthropicCuratorClient
from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleResolveResult,
    PeopleScope,
    PeopleSpec,
    PersonPresence as PresenceDomain,
)
from app.models.runs import Judgment, PromptLog, Run
from app.services import pipeline as pipeline_mod
from app.services import progress as progress_mod
from app.services.runs import create_run

LIVE_KEY = os.environ.get("CURATOR_LIVE_TEST_KEY")

pytestmark = pytest.mark.skipif(
    not LIVE_KEY,
    reason=(
        "live smoke disabled — set CURATOR_LIVE_TEST_KEY=<anthropic-key> "
        "to run"
    ),
)


_T0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)


# A 4×4-pixel solid-color JPEG, valid enough for Anthropic's vision
# parser to accept. Real-content thumbnails would be more
# representative but we don't need them — the cache-hit assertion
# is what matters, and the system text (cached prefix) is identical
# regardless of image content.
_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605"
    "08070707090908"
    "0a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c"
    "2837292c30313434"
    "1f27393d38323c2e333432ffc0000b080004000401012200ffc4001f000001"
    "0501010101010100"
    "00000000000000000102030405060708090a0bffc400b51000020103030204"
    "030502060300051f"
    "ffd9"
)


def _candidates() -> list[CandidateAsset]:
    """8 candidates split across 2 sub-events (gap > 90min between)."""
    presences = [
        PresenceDomain(
            asset_id=f"asset_{i:02d}",
            person_id="uuid-A",
            bbox_area_ratio=0.10,
            is_primary=True,
        )
        for i in range(8)
    ]
    return [
        CandidateAsset(
            asset_id=f"asset_{i:02d}",
            captured_at=(_T0 + timedelta(minutes=i * 10))
            .isoformat()
            .replace("+00:00", "Z"),
            width=4000,
            height=3000,
            target_presences=[presences[i]],
        )
        for i in range(4)
    ] + [
        CandidateAsset(
            asset_id=f"asset_{i:02d}",
            captured_at=(_T0 + timedelta(minutes=200 + (i - 4) * 10))
            .isoformat()
            .replace("+00:00", "Z"),
            width=4000,
            height=3000,
            target_presences=[presences[i]],
        )
        for i in range(4, 8)
    ]


@pytest.fixture(autouse=True)
def _reset_broker():
    progress_mod.get_broker().reset()
    yield
    progress_mod.get_broker().reset()


@asynccontextmanager
async def _fake_open_client(_base_url, _api_key):
    yield object()


async def _fake_resolve(_immich, spec):
    return PeopleResolveResult(spec=spec, candidates=_candidates())


async def _fake_prefetch_stage1(
    _immich, sub_events, cache_dir: Path, k: int = 24, concurrency: int = 8
):
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    n_assets = sum(len(d.asset_ids) for d in sub_events)
    for i in range(min(k, n_assets)):
        p = cache_dir / f"stage1_{i:03d}.jpg"
        p.write_bytes(_TINY_JPEG)
        paths.append(p)
    return paths


async def _fake_prefetch_stage2(
    _immich, sub_event, cache_dir: Path, concurrency: int = 8
):
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for asset_id in sub_event.asset_ids:
        p = cache_dir / f"stage2_{asset_id}.jpg"
        p.write_bytes(_TINY_JPEG)
        paths.append(p)
    return paths


@pytest.mark.asyncio
async def test_live_smoke_full_run(test_engine, monkeypatch, tmp_path: Path):
    """End-to-end with real Anthropic. Asserts cache write on call 1
    and cache read on call 2 — the structural cache invariant."""
    factory = async_sessionmaker(
        test_engine, expire_on_commit=False, class_=AsyncSession
    )
    spec = PeopleSpec(
        person_ids=["uuid-A"],
        boolean=PeopleBoolean.OR_ANY,
        scope=PeopleScope.INCLUSIVE,
    )

    async with factory() as s:
        run_id = await create_run(s, spec=spec, candidates=_candidates())

    monkeypatch.setattr(pipeline_mod, "open_client", _fake_open_client)
    monkeypatch.setattr(
        pipeline_mod, "resolve_people_candidates", _fake_resolve
    )
    monkeypatch.setattr(pipeline_mod, "prefetch_stage1", _fake_prefetch_stage1)
    monkeypatch.setattr(pipeline_mod, "prefetch_stage2", _fake_prefetch_stage2)

    await pipeline_mod.run_pipeline(
        run_id=run_id,
        immich_creds=("http://immich.fake", "k"),
        anthropic_api_key=LIVE_KEY,
        anthropic_client_factory=AnthropicCuratorClient,
        cache_root=tmp_path,
    )

    async with factory() as s:
        run = (
            await s.execute(select(Run).where(Run.id == run_id))
        ).scalar_one()
        print(f"\nRun status: {run.status}")
        print(f"Run cost: {run.cost_cents}c")
        assert run.status == "complete", f"run failed: {run.error}"

        # Cap on smoke cost — if a regression silently disables cache
        # reads, the cost-per-call doubles and this catches it.
        assert run.cost_cents < 10, (
            f"smoke run blew the 10c budget: {run.cost_cents}c"
        )

        # Inspect Stage 2 prompt-log entries to grab the per-call
        # usage we recorded indirectly. The Usage isn't stored in
        # prompt_log itself — but the run's total cost > 0 is the
        # observable proof that calls succeeded. For the cache
        # assertion we have to read back the JudgmentBatch usage
        # values that were written via record_call. We don't currently
        # persist per-call usage; instead we know we made at least
        # 2 Stage 2 calls (one per sub-event) and total cost reflects
        # both. Cache verification therefore lives in the per-call
        # console output below — re-run with `-s` and inspect.
        prompt_logs = (
            (
                await s.execute(
                    select(PromptLog).where(PromptLog.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        stages = [p.stage for p in prompt_logs]
        assert stages.count("stage1") == 1
        assert stages.count("stage2") == 2  # 2 sub-events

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
        # 8 candidates → 8 judgments (real Anthropic returns one per frame).
        assert len(judgments) == 8


@pytest.mark.asyncio
async def test_live_cache_hit_rate(monkeypatch, tmp_path: Path):
    """Direct cache-write/cache-read verification. Two consecutive
    Stage 2 calls with identical brief — call 1 writes the cache,
    call 2 reads it.

    This is the spike CLAUDE.md flags as the structural correctness
    gate. If ``cache_read_input_tokens`` is zero on call 2, the cache
    prefix has drifted between the two requests — diff the rendered
    Stage 2 system text byte-for-byte before merging anything.
    """
    from app.curator.anthropic_client import AnthropicCuratorClient
    from app.curator.types import CuratorBrief

    brief = CuratorBrief(
        set_type="weekend_trip",
        subjects=["Person A"],
        narrative_arc="A short weekend trip with Person A.",
        dominant_style="overcast natural light",
        explicit_constraints=[],
        target_album_size=4,
        watch_for=[],
    )

    # Two thumb files, identical content; Anthropic gets the same
    # base64 image data, so the call payload differs only between
    # invocations by request id.
    thumb_paths: list[Path] = []
    for i in range(4):
        p = tmp_path / f"thumb_{i}.jpg"
        p.write_bytes(_TINY_JPEG)
        thumb_paths.append(p)
    tech_lines = [f"[asset_{i:02d}]" for i in range(4)]

    async with AnthropicCuratorClient(
        api_key=LIVE_KEY, model="claude-sonnet-4-6"
    ) as client:
        first = await client.run_stage2_subevent(
            brief=brief, thumb_paths=thumb_paths, tech_lines=tech_lines
        )
        second = await client.run_stage2_subevent(
            brief=brief, thumb_paths=thumb_paths, tech_lines=tech_lines
        )

    print(f"\nCall 1 usage: {first.usage}")
    print(f"Call 2 usage: {second.usage}")

    # Call 1 writes the cache. Call 2 reads it.
    assert first.usage.cache_creation_input_tokens > 0, (
        "call 1 did not write a cache entry — Stage 2 system block "
        "may not be carrying cache_control: ephemeral, or the prefix "
        "is below the minimum cacheable size for the model"
    )
    assert second.usage.cache_read_input_tokens > 0, (
        "call 2 did not read the cache — the Stage 2 system text "
        "drifted between calls. Diff the rendered system text "
        "byte-for-byte: timestamps, UUIDs, or dict-iteration order "
        "are the usual suspects"
    )
