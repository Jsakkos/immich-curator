"""Stage 3 — deterministic album assembly.

Given the Stage 2 judgments per sub-event and the brief's target album
size, pick the final asset list. Pure function over data; no DB / no
HTTP — the pipeline persists the result.

SPEC §7.3 spells out the policy this implements:

1. **Hard drops.** Any judgment with ``suggested_action == "exclude"``
   or ``violates_constraint != null`` is removed up front. Counts go
   into ``excluded_by_action`` / ``excluded_by_violation``.

2. **Slot allocation.** Surviving ``include`` rows per sub-event give
   each sub-event a "richness" score. The brief's
   ``target_album_size`` is allocated proportionally, with a floor of
   1 (every sub-event gets at least one slot if it has any include)
   and a ceiling of 10 (no single sub-event dominates).

3. **Top-N per sub-event.** Within a sub-event, the highest
   ``album_inclusion_score`` rows fill the allocated slots. Anything
   not picked goes to ``excluded_by_score``.

4. **Runner-up overflow.** If a sub-event has fewer ``include`` rows
   than its allocation, fill from ``runner_up`` rows by score until
   the slot count is met (or runner_ups run out).

5. **Cross-sub-event dedupe.** If the same ``asset_id`` lands in more
   than one sub-event (rare but possible if the partitioner split a
   sub-event), keep the highest-scoring instance and count the rest
   in ``excluded_by_dedup``. v0.1 dedupe is asset_id only — phash
   pruning is deferred to v0.3.

Returns a typed ``AssemblyResult`` that the M4 Excluded panel renders
via the per-reason counters; M3a's pipeline persists the album
ordering by writing back to ``judgments.user_override`` / a new
``album_position`` column (this last bit lands in M4 — for M3a we
just persist the assembler's pick set).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from app.curator.types import CuratorJudgment, SuggestedAction


# Allocation bounds per SPEC §7.3.
_FLOOR_PER_SUBEVENT: int = 1
_CEILING_PER_SUBEVENT: int = 10


@dataclass
class AlbumEntry:
    """One frame in the final album proposal, with the metadata M4
    needs to render and persist."""

    sub_event_id: int
    asset_id: str
    album_inclusion_score: int
    suggested_action: SuggestedAction
    cluster_rank: int | None = None


@dataclass
class AssemblyResult:
    """Outcome of Stage 3. Per-reason drop counters surface directly in
    M4's Excluded panel."""

    album: list[AlbumEntry]
    excluded_by_action: int = 0
    excluded_by_violation: int = 0
    excluded_by_score: int = 0
    excluded_by_dedup: int = 0
    # Per-sub-event allocation, useful for telemetry + debugging.
    allocation_by_sub_event: dict[int, int] = field(default_factory=dict)


def assemble(
    judgments_by_sub_event: dict[int, list[CuratorJudgment]],
    target_album_size: int,
    sub_event_order: list[int] | None = None,
) -> AssemblyResult:
    """Deterministic album builder.

    Parameters
    ----------
    judgments_by_sub_event
        Map from sub_event_id to its Stage 2 judgments. Sub-events
        with no judgments may be omitted or supplied as empty lists —
        either form is fine.
    target_album_size
        From the Stage 1 brief. Lower bound of 1 (the assembler
        clamps).
    sub_event_order
        Temporal order of sub-events. The output album is ordered
        by this; if ``None``, falls back to sorted sub_event_id
        (stable for tests).
    """
    target_album_size = max(1, target_album_size)
    order = sub_event_order or sorted(judgments_by_sub_event.keys())

    # ---- Step 1: hard drops ----
    excluded_action = 0
    excluded_violation = 0
    surviving: dict[int, list[CuratorJudgment]] = {}
    for sub_id, js in judgments_by_sub_event.items():
        kept: list[CuratorJudgment] = []
        for j in js:
            if j.violates_constraint is not None:
                # Constraint violators MUST be dropped regardless of
                # what the model suggested — model output that violates
                # this is a model error, but the rubric is the source of
                # truth.
                excluded_violation += 1
                continue
            if j.suggested_action == SuggestedAction.EXCLUDE:
                excluded_action += 1
                continue
            kept.append(j)
        surviving[sub_id] = kept

    # ---- Step 2: per-sub-event slot allocation ----
    include_counts = {
        sid: sum(
            1 for j in js if j.suggested_action == SuggestedAction.INCLUDE
        )
        for sid, js in surviving.items()
    }
    total_richness = sum(include_counts.values())

    allocation: dict[int, int] = {}
    if total_richness == 0:
        # No includes anywhere — fall back to splitting target evenly
        # across sub-events that have any survivors at all so M4 still
        # shows runners-up if the user wants.
        survivors_with_any = [
            sid for sid, js in surviving.items() if js
        ]
        per = (
            max(1, target_album_size // len(survivors_with_any))
            if survivors_with_any
            else 0
        )
        for sid in survivors_with_any:
            allocation[sid] = min(per, _CEILING_PER_SUBEVENT)
    else:
        for sid in order:
            if sid not in surviving:
                continue
            richness = include_counts.get(sid, 0)
            raw = target_album_size * richness / total_richness
            n = max(_FLOOR_PER_SUBEVENT, math.ceil(raw)) if richness > 0 else 0
            allocation[sid] = min(n, _CEILING_PER_SUBEVENT)

        # Trim to target_album_size if rounding overshot.
        overshoot = sum(allocation.values()) - target_album_size
        while overshoot > 0:
            # Take from the sub-event with the most slots first; ties
            # broken by lowest sub-event ordinal for determinism.
            sid = max(
                allocation,
                key=lambda s: (allocation[s], -order.index(s) if s in order else 0),
            )
            if allocation[sid] <= _FLOOR_PER_SUBEVENT:
                break
            allocation[sid] -= 1
            overshoot -= 1

    # ---- Step 3 + 4: pick top-N by score, fill from runner_ups ----
    album: list[AlbumEntry] = []
    excluded_score = 0

    for sid in order:
        if sid not in surviving:
            continue
        n_slots = allocation.get(sid, 0)
        if n_slots == 0:
            # Everything in this sub-event is unpicked; count as score-drop.
            excluded_score += len(surviving[sid])
            continue

        includes = sorted(
            (j for j in surviving[sid]
             if j.suggested_action == SuggestedAction.INCLUDE),
            key=lambda j: (
                -(j.album_inclusion_score or 0),
                j.cluster_rank if j.cluster_rank is not None else 999,
                j.asset_id,
            ),
        )
        runner_ups = sorted(
            (j for j in surviving[sid]
             if j.suggested_action == SuggestedAction.RUNNER_UP),
            key=lambda j: (
                -(j.album_inclusion_score or 0),
                j.cluster_rank if j.cluster_rank is not None else 999,
                j.asset_id,
            ),
        )

        chosen = includes[:n_slots]
        if len(chosen) < n_slots:
            chosen = chosen + runner_ups[: n_slots - len(chosen)]

        chosen_ids = {j.asset_id for j in chosen}
        excluded_score += sum(
            1
            for j in surviving[sid]
            if j.asset_id not in chosen_ids
        )

        for j in chosen:
            album.append(
                AlbumEntry(
                    sub_event_id=sid,
                    asset_id=j.asset_id,
                    album_inclusion_score=j.album_inclusion_score or 0,
                    suggested_action=j.suggested_action,
                    cluster_rank=j.cluster_rank,
                )
            )

    # ---- Step 5: cross-sub-event dedupe ----
    seen: dict[str, AlbumEntry] = {}
    excluded_dedup = 0
    deduped: list[AlbumEntry] = []
    for entry in album:
        prior = seen.get(entry.asset_id)
        if prior is None:
            seen[entry.asset_id] = entry
            deduped.append(entry)
            continue
        # Same asset already in the album — keep the higher score.
        if entry.album_inclusion_score > prior.album_inclusion_score:
            deduped[deduped.index(prior)] = entry
            seen[entry.asset_id] = entry
        excluded_dedup += 1

    return AssemblyResult(
        album=deduped,
        excluded_by_action=excluded_action,
        excluded_by_violation=excluded_violation,
        excluded_by_score=excluded_score,
        excluded_by_dedup=excluded_dedup,
        allocation_by_sub_event=allocation,
    )
