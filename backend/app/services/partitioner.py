"""Sub-event partitioner — SPEC §6.1.

Pure function over ``CandidateAsset`` lists; no DB, no HTTP. Output is a
``PartitionResult`` carrying both the sub-events and per-reason drop
buckets so the caller can persist excludes (``runs.create_run`` writes
``judgments`` rows for ``dropped['missing_timestamp']`` per D4).

Algorithm:
1. Drop assets with missing ``captured_at`` (D4).
2. Sort surviving assets by capture time.
3. Walk consecutive pairs; break on
   - ``gap > 90 min``, OR
   - ``gap > 30 min`` AND haversine GPS distance > 500 m (both with GPS), OR
   - calendar-date change AND ``gap > 6 h``.
4. Merge any sub-event with <3 assets into its temporal neighbor.
5. Recursively time-bisect any sub-event with > ``MAX_STAGE2_FRAMES_PER_CALL``
   assets. This single pass covers both SPEC §6.1's >80 rule (phash split
   deferred to v0.3) and D2's Stage-2 cap.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from app.models.people import CandidateAsset
from app.models.runs import SubEventDomain

# Stage 2's ``max_tokens`` is allocated as ``220 * cluster_size`` (PhotoSift
# api.rs:178). 30 leaves headroom under typical Sonnet output caps. See
# docs/DECISIONS.md D2.
MAX_STAGE2_FRAMES_PER_CALL: int = 30

# SPEC §6.1 thresholds.
_GAP_BREAK_MIN: float = 90.0
_GPS_GAP_MIN: float = 30.0
_GPS_DISTANCE_M: float = 500.0
_DATE_ROLLOVER_MIN: float = 6.0 * 60.0
_MERGE_SMALL_THRESHOLD: int = 3

_EARTH_RADIUS_M: float = 6_371_000.0


@dataclass
class PartitionResult:
    sub_events: list[SubEventDomain]
    # Drop reason → list of asset ids. The caller persists these.
    dropped: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class _Item:
    """Internal: parsed candidate keyed by datetime so we don't re-parse."""

    asset_id: str
    captured_at: datetime
    gps: Optional[tuple[float, float]]


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(
        dlon / 2
    ) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(h))


def _parse_iso(s: str) -> Optional[datetime]:
    """Parse Immich's ISO8601 strings; tolerate trailing ``Z``."""
    try:
        # Python 3.11+ accepts trailing ``Z`` natively, but older inputs may
        # carry millisecond precision without timezone — reject those by
        # returning None so they land in dropped[missing_timestamp]. The
        # candidate resolver upstream is the one place we'd fix bad data.
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _should_break(prev: _Item, cur: _Item) -> bool:
    gap_min = (cur.captured_at - prev.captured_at).total_seconds() / 60.0
    if gap_min > _GAP_BREAK_MIN:
        return True
    if (
        gap_min > _GPS_GAP_MIN
        and prev.gps is not None
        and cur.gps is not None
        and _haversine_m(prev.gps, cur.gps) > _GPS_DISTANCE_M
    ):
        return True
    if (
        cur.captured_at.date() != prev.captured_at.date()
        and gap_min > _DATE_ROLLOVER_MIN
    ):
        return True
    return False


def _build_initial(items: list[_Item]) -> list[list[_Item]]:
    if not items:
        return []
    groups: list[list[_Item]] = [[items[0]]]
    for prev, cur in zip(items, items[1:]):
        if _should_break(prev, cur):
            groups.append([cur])
        else:
            groups[-1].append(cur)
    return groups


def _merge_small(groups: list[list[_Item]]) -> list[list[_Item]]:
    """Fold sub-events with < ``_MERGE_SMALL_THRESHOLD`` items into the
    closer temporal neighbor.

    With only one group total, leave it alone — a tiny dataset shouldn't be
    inflated artificially. Otherwise, iterate to a fixed point: each pass
    finds one small group and merges it; repeat until no small group
    remains (or only one group is left). O(n²) in the number of groups,
    which is fine — groups are typically <50 even on large libraries.
    """
    if len(groups) <= 1:
        return groups
    groups = [list(g) for g in groups]
    while True:
        if len(groups) <= 1:
            break
        small_idx: Optional[int] = None
        for i, g in enumerate(groups):
            if len(g) < _MERGE_SMALL_THRESHOLD:
                small_idx = i
                break
        if small_idx is None:
            break
        g = groups[small_idx]
        if small_idx == 0:
            groups[1] = g + groups[1]
            del groups[0]
        elif small_idx == len(groups) - 1:
            groups[-2] = groups[-2] + g
            del groups[-1]
        else:
            prev_g = groups[small_idx - 1]
            next_g = groups[small_idx + 1]
            gap_prev = (
                g[0].captured_at - prev_g[-1].captured_at
            ).total_seconds()
            gap_next = (
                next_g[0].captured_at - g[-1].captured_at
            ).total_seconds()
            if gap_prev <= gap_next:
                groups[small_idx - 1] = prev_g + g
            else:
                groups[small_idx + 1] = g + next_g
            del groups[small_idx]
    return groups


def _split_until_capped(
    groups: list[list[_Item]], max_size: int
) -> list[list[_Item]]:
    """Recursively bisect any group with > ``max_size`` items.

    Bisection is by index on the time-sorted list — deterministic and
    avoids the degenerate "all items at one timestamp" case a time-based
    bisect would mishandle. Phash-aware splitting is deferred to v0.3
    (SPEC §6.1).
    """
    out: list[list[_Item]] = []
    for g in groups:
        if len(g) <= max_size:
            out.append(g)
            continue
        # Recursive bisect.
        stack = [g]
        while stack:
            cur = stack.pop()
            if len(cur) <= max_size:
                out.append(cur)
                continue
            mid = len(cur) // 2
            stack.append(cur[mid:])
            stack.append(cur[:mid])
    # The stack-based bisect reverses temporal order locally; sort by
    # start time to restore it.
    out.sort(key=lambda g: g[0].captured_at)
    return out


def _to_domain(group: list[_Item]) -> SubEventDomain:
    gps_points = [it.gps for it in group if it.gps is not None]
    centroid: Optional[tuple[float, float]]
    if gps_points:
        lat = sum(p[0] for p in gps_points) / len(gps_points)
        lon = sum(p[1] for p in gps_points) / len(gps_points)
        centroid = (lat, lon)
    else:
        centroid = None
    return SubEventDomain(
        asset_ids=[it.asset_id for it in group],
        start_time=group[0].captured_at,
        end_time=group[-1].captured_at,
        centroid_gps=centroid,
    )


async def partition(candidates: list[CandidateAsset]) -> PartitionResult:
    """SPEC §6.1 partitioner. Async to fit the rest of the service layer
    even though the body is CPU-bound and synchronous."""
    dropped: dict[str, list[str]] = {}
    items: list[_Item] = []
    for c in candidates:
        ts = _parse_iso(c.captured_at) if c.captured_at else None
        if ts is None:
            dropped.setdefault("missing_timestamp", []).append(c.asset_id)
            continue
        gps: Optional[tuple[float, float]] = None
        if c.gps_lat is not None and c.gps_lon is not None:
            gps = (c.gps_lat, c.gps_lon)
        items.append(_Item(asset_id=c.asset_id, captured_at=ts, gps=gps))

    items.sort(key=lambda it: it.captured_at)
    groups = _build_initial(items)
    groups = _merge_small(groups)
    groups = _split_until_capped(groups, MAX_STAGE2_FRAMES_PER_CALL)

    return PartitionResult(
        sub_events=[_to_domain(g) for g in groups],
        dropped=dropped,
    )
