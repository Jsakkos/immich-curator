"""Thumbnail prefetch + cache GC.

The pipeline (M3a) fans out thumbnail fetches in two waves:

* **Stage 1** — a *stratified* sample across all sub-events, capped at
  ``k`` thumbnails (default 24) at Immich's ``thumbnail`` size (~250px).
  This is what the brief is built from. Stratification is round-robin
  across sub-events so every sub-event is represented even if one is
  huge.
* **Stage 2** — every asset in the sub-event currently being judged, at
  Immich's ``preview`` size (~1440px). Stage 2 calls happen one
  sub-event at a time, so this fetches per-call.

This module is the single chokepoint for "what gets sent to Anthropic"
imagery. SPEC §13 ("Thumbnails sent to Anthropic are 1440px (Stage 2)
or 250px (Stage 1)") is auditable from this file alone.

Cache layout:

    ~/.cache/immich-curator/<run_id>/stage1_<asset_id>.jpg
    ~/.cache/immich-curator/<run_id>/stage2_<asset_id>.jpg

The pipeline calls ``gc_run_cache(run_dir)`` from a ``finally`` so
artifacts don't pile up across runs.
"""
from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Iterable, Optional

from app.models.runs import SubEventDomain
from app.services.immich import ImmichClient

DEFAULT_CACHE_ROOT = Path.home() / ".cache" / "immich-curator"

# Stage 1 thumbnail count budget. PhotoSift used 24 — Anthropic's
# context tolerates more, but every additional image is real input
# tokens, so we keep the brief lean.
DEFAULT_STAGE1_K = 24
# Mirrors the bound in services/immich.py:222 — Immich's a
# self-hosted server, hammering it with concurrent thumbnail GETs is
# unkind.
DEFAULT_FETCH_CONCURRENCY = 8


def run_cache_dir(run_id: int, root: Path = DEFAULT_CACHE_ROOT) -> Path:
    """Convention for where one run's thumbnails live. Returns a Path
    that may not yet exist on disk — fetch helpers create parents on
    write."""
    return root / str(run_id)


# ---------------------------------------------------------------------------
# Stage 1
# ---------------------------------------------------------------------------


def stratified_asset_ids(
    sub_events: list[SubEventDomain], k: int = DEFAULT_STAGE1_K
) -> list[str]:
    """Pick up to ``k`` asset ids spread across sub-events, round-robin.

    Round-robin guarantees every sub-event is represented even if one
    sub-event is much larger than the others. Within a sub-event the
    selection is sequential (asset_ids[0], [1], …), which is good
    enough for a stratified brief sample — the partitioner already has
    them in time order. Pure function; no I/O.
    """
    if not sub_events or k <= 0:
        return []
    selected: list[str] = []
    cursors = [0] * len(sub_events)
    while len(selected) < k:
        progressed = False
        for i, se in enumerate(sub_events):
            if cursors[i] < len(se.asset_ids):
                selected.append(se.asset_ids[cursors[i]])
                cursors[i] += 1
                progressed = True
                if len(selected) >= k:
                    return selected
        if not progressed:
            break
    return selected


async def prefetch_stage1(
    immich: ImmichClient,
    sub_events: list[SubEventDomain],
    cache_dir: Path,
    k: int = DEFAULT_STAGE1_K,
    concurrency: int = DEFAULT_FETCH_CONCURRENCY,
) -> list[Path]:
    """Fetch a stratified stage-1 sample to disk; return the paths.

    Idempotent: if a thumbnail file already exists at the target path
    it is reused, not re-fetched. Useful for retrying a failed run.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    asset_ids = stratified_asset_ids(sub_events, k=k)
    return await _fetch_many(
        immich,
        asset_ids,
        cache_dir,
        size="thumbnail",
        prefix="stage1",
        concurrency=concurrency,
    )


# ---------------------------------------------------------------------------
# Stage 2
# ---------------------------------------------------------------------------


async def prefetch_stage2(
    immich: ImmichClient,
    sub_event: SubEventDomain,
    cache_dir: Path,
    concurrency: int = DEFAULT_FETCH_CONCURRENCY,
) -> list[Path]:
    """Fetch every asset in one sub-event at preview (~1440px) size.

    Returned paths are in the same order as ``sub_event.asset_ids`` so
    the Stage 2 caller can zip with its tech_lines.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    return await _fetch_many(
        immich,
        sub_event.asset_ids,
        cache_dir,
        size="preview",
        prefix="stage2",
        concurrency=concurrency,
    )


# ---------------------------------------------------------------------------
# GC
# ---------------------------------------------------------------------------


def gc_run_cache(cache_dir: Path) -> None:
    """Remove a run's cache directory if it exists. No-op if not.

    Sibling runs' directories are NOT touched — caller passes the
    specific run dir (typically from ``run_cache_dir(run_id)``).
    """
    if cache_dir.exists():
        shutil.rmtree(cache_dir)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


async def _fetch_many(
    immich: ImmichClient,
    asset_ids: Iterable[str],
    cache_dir: Path,
    *,
    size: str,
    prefix: str,
    concurrency: int,
) -> list[Path]:
    sem = asyncio.Semaphore(concurrency)
    asset_id_list = list(asset_ids)

    async def _one(asset_id: str) -> Optional[Path]:
        # Strip path-traversal characters — Immich asset IDs are UUIDs
        # so this should be a no-op, but cheap insurance against a
        # malicious response.
        safe_id = os.path.basename(asset_id)
        target = cache_dir / f"{prefix}_{safe_id}.jpg"
        if target.exists() and target.stat().st_size > 0:
            return target
        async with sem:
            await immich.fetch_thumbnail(asset_id, size=size, dest=target)
        return target

    results = await asyncio.gather(
        *(_one(a) for a in asset_id_list), return_exceptions=False
    )
    return [p for p in results if p is not None]
