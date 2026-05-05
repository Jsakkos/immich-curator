"""Tests for thumbnail prefetch + GC.

Stratification is a pure function — direct table-driven coverage. The
``prefetch_*`` helpers are exercised against an ``AsyncMock`` of the
Immich client; the tests assert which sizes were requested (so the SPEC
§13 disclosure ("Thumbnails sent to Anthropic are 1440px (Stage 2) or
250px (Stage 1)") stays auditable from one chokepoint).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.models.runs import SubEventDomain
from app.services.thumbnails import (
    DEFAULT_STAGE1_K,
    gc_run_cache,
    prefetch_stage1,
    prefetch_stage2,
    run_cache_dir,
    stratified_asset_ids,
)


_T0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)


def _se(asset_ids: list[str], offset_min: float = 0.0) -> SubEventDomain:
    return SubEventDomain(
        asset_ids=asset_ids,
        start_time=_T0 + timedelta(minutes=offset_min),
        end_time=_T0 + timedelta(minutes=offset_min + len(asset_ids)),
    )


# ---- stratification (pure) ----


def test_stratified_empty_input():
    assert stratified_asset_ids([], k=24) == []
    assert stratified_asset_ids([_se(["a"])], k=0) == []


def test_stratified_single_subevent_under_k():
    out = stratified_asset_ids([_se(["a", "b", "c"])], k=24)
    assert out == ["a", "b", "c"]


def test_stratified_single_subevent_capped_at_k():
    out = stratified_asset_ids(
        [_se([f"a{i:03d}" for i in range(50)])], k=10
    )
    assert len(out) == 10
    # Sequential within the (only) sub-event.
    assert out == [f"a{i:03d}" for i in range(10)]


def test_stratified_round_robin_across_subevents():
    """5 sub-events of varying sizes → every sub-event represented and
    total ≤ k. This is the test case the prior plan called out."""
    sub_events = [
        _se([f"e0_{i}" for i in range(2)], offset_min=0),
        _se([f"e1_{i}" for i in range(10)], offset_min=200),
        _se([f"e2_{i}" for i in range(20)], offset_min=400),
        _se([f"e3_{i}" for i in range(30)], offset_min=600),
        _se([f"e4_{i}" for i in range(40)], offset_min=800),
    ]
    out = stratified_asset_ids(sub_events, k=24)
    assert len(out) <= 24
    # Every sub-event contributed at least one asset.
    represented = {a.split("_")[0] for a in out}
    assert represented == {f"e{i}" for i in range(5)}


def test_stratified_yields_at_most_k_when_oversupplied():
    sub_events = [_se([f"a{i}" for i in range(100)]) for _ in range(5)]
    out = stratified_asset_ids(sub_events, k=DEFAULT_STAGE1_K)
    assert len(out) == DEFAULT_STAGE1_K


# ---- prefetch_stage1 ----


@pytest.mark.asyncio
async def test_prefetch_stage1_writes_thumbnail_files(tmp_path: Path):
    immich = AsyncMock()
    written: list[Path] = []

    async def fake_fetch(asset_id: str, *, size: str, dest: Path):
        assert size == "thumbnail", "stage 1 must request 250px size"
        dest.write_bytes(b"\xff\xd8\xff\xd9")
        written.append(dest)
        return b"\xff\xd8\xff\xd9"

    immich.fetch_thumbnail.side_effect = fake_fetch

    sub_events = [_se(["a0", "a1"]), _se(["b0", "b1", "b2"])]
    paths = await prefetch_stage1(immich, sub_events, tmp_path, k=4)

    assert len(paths) == 4
    for p in paths:
        assert p.exists()
        assert p.parent == tmp_path
        # File-name convention: stage1_<asset_id>.jpg
        assert p.name.startswith("stage1_")


@pytest.mark.asyncio
async def test_prefetch_stage1_skips_already_cached(tmp_path: Path):
    """Idempotent: a second prefetch for the same run reuses files."""
    immich = AsyncMock()
    call_count = {"n": 0}

    async def fake_fetch(asset_id: str, *, size: str, dest: Path):
        call_count["n"] += 1
        dest.write_bytes(b"\xff\xd8\xff\xd9")

    immich.fetch_thumbnail.side_effect = fake_fetch

    sub_events = [_se(["a0", "a1"])]
    await prefetch_stage1(immich, sub_events, tmp_path, k=4)
    first = call_count["n"]
    await prefetch_stage1(immich, sub_events, tmp_path, k=4)
    # Second call shouldn't re-fetch anything.
    assert call_count["n"] == first


# ---- prefetch_stage2 ----


@pytest.mark.asyncio
async def test_prefetch_stage2_uses_preview_size_and_full_set(tmp_path: Path):
    """Stage 2 must request the larger preview (~1440px) for every
    asset in the sub-event — no stratification."""
    immich = AsyncMock()
    sizes: list[str] = []

    async def fake_fetch(asset_id: str, *, size: str, dest: Path):
        sizes.append(size)
        dest.write_bytes(b"\xff\xd8\xff\xd9")

    immich.fetch_thumbnail.side_effect = fake_fetch

    sub_event = _se(["a0", "a1", "a2", "a3", "a4"])
    paths = await prefetch_stage2(immich, sub_event, tmp_path)
    assert len(paths) == 5
    assert all(s == "preview" for s in sizes), (
        "stage 2 must request preview (~1440px), got: " + str(sizes)
    )


@pytest.mark.asyncio
async def test_prefetch_stage2_path_order_matches_asset_order(tmp_path: Path):
    """The Stage 2 caller zips paths with tech_lines — ordering MUST
    match ``sub_event.asset_ids``."""
    immich = AsyncMock()

    async def fake_fetch(asset_id: str, *, size: str, dest: Path):
        dest.write_bytes(b"\xff\xd8\xff\xd9")

    immich.fetch_thumbnail.side_effect = fake_fetch

    asset_ids = ["zzz", "aaa", "mmm"]
    sub_event = _se(asset_ids)
    paths = await prefetch_stage2(immich, sub_event, tmp_path)
    # File names embed the asset id; verify positional alignment.
    for asset_id, path in zip(asset_ids, paths):
        assert asset_id in path.name


# ---- gc_run_cache ----


def test_gc_run_cache_removes_only_target_dir(tmp_path: Path):
    target = tmp_path / "42"
    sibling = tmp_path / "43"
    target.mkdir()
    (target / "stage1_a.jpg").write_bytes(b"x")
    sibling.mkdir()
    (sibling / "stage1_b.jpg").write_bytes(b"y")

    gc_run_cache(target)

    assert not target.exists()
    assert sibling.exists()
    assert (sibling / "stage1_b.jpg").exists()


def test_gc_run_cache_noop_when_missing(tmp_path: Path):
    """No-op (no exception) when the dir doesn't exist — important for
    the pipeline's ``finally`` block."""
    gc_run_cache(tmp_path / "missing")
    assert not (tmp_path / "missing").exists()


def test_run_cache_dir_uses_run_id_as_subdir(tmp_path: Path):
    out = run_cache_dir(42, root=tmp_path)
    assert out == tmp_path / "42"
