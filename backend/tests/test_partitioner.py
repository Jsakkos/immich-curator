"""Tests for the sub-event partitioner.

Table-driven over the SPEC §6.1 break rules plus the v0.1 additions
(``MAX_STAGE2_FRAMES_PER_CALL`` cap, missing-timestamp drop). Synthetic
``CandidateAsset``s only — the partitioner is pure.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from app.models.people import CandidateAsset
from app.services.partitioner import (
    MAX_STAGE2_FRAMES_PER_CALL,
    partition,
)


# ---- helpers ----


def _asset(
    aid: str,
    captured_at: Optional[datetime],
    gps: Optional[tuple[float, float]] = None,
) -> CandidateAsset:
    """Synthetic candidate. Width/height arbitrary; the partitioner ignores
    them."""
    iso: Optional[str] = None
    if captured_at is not None:
        iso = captured_at.isoformat().replace("+00:00", "Z")
    return CandidateAsset(
        asset_id=aid,
        captured_at=iso,
        width=4000,
        height=3000,
        gps_lat=gps[0] if gps else None,
        gps_lon=gps[1] if gps else None,
    )


_T0 = datetime(2026, 5, 4, 9, 0, 0, tzinfo=timezone.utc)


def _at(minutes: float) -> datetime:
    return _T0 + timedelta(minutes=minutes)


# ---- empty + singleton ----


@pytest.mark.asyncio
async def test_empty_input_returns_empty():
    result = await partition([])
    assert result.sub_events == []
    assert result.dropped == {}


@pytest.mark.asyncio
async def test_single_asset_one_sub_event():
    result = await partition([_asset("a", _at(0))])
    assert len(result.sub_events) == 1
    assert result.sub_events[0].asset_ids == ["a"]
    assert result.dropped == {}


# ---- gap rules ----


@pytest.mark.asyncio
async def test_two_assets_within_gap_one_sub_event():
    # 30-min gap — well under the 90-min break threshold.
    result = await partition([_asset("a", _at(0)), _asset("b", _at(30))])
    assert len(result.sub_events) == 1
    assert result.sub_events[0].asset_ids == ["a", "b"]


@pytest.mark.asyncio
async def test_two_assets_over_90_min_break():
    # We need 3+ assets per side to clear the merge-small floor; otherwise
    # the second sub-event would fold back into the first.
    items = [_asset(f"a{i}", _at(i * 5)) for i in range(3)]  # 0..10 min
    items += [_asset(f"b{i}", _at(120 + i * 5)) for i in range(3)]  # 120..130 min
    result = await partition(items)
    assert len(result.sub_events) == 2
    assert result.sub_events[0].asset_ids == ["a0", "a1", "a2"]
    assert result.sub_events[1].asset_ids == ["b0", "b1", "b2"]


@pytest.mark.asyncio
async def test_gps_break_fires_at_35min_600m():
    # Within the 90-min hard threshold but past the (30-min, 500m) GPS rule.
    nyc = (40.7128, -74.0060)
    nyc_500m_north = (40.7173, -74.0060)  # ~500 m north
    nyc_far = (40.7228, -74.0060)  # ~1.1 km north — >500 m

    a = [_asset(f"a{i}", _at(i * 5), gps=nyc) for i in range(3)]
    b = [
        _asset(f"b{i}", _at(45 + i * 5), gps=nyc_far) for i in range(3)
    ]  # 35-min gap from a2 to b0
    # gap a2→b0: 35 min ; distance ~1.1 km → break
    _ = nyc_500m_north  # silence unused — kept for documentation

    result = await partition(a + b)
    assert len(result.sub_events) == 2


@pytest.mark.asyncio
async def test_gps_rule_no_break_when_within_500m():
    nyc = (40.7128, -74.0060)
    nyc_close = (40.7138, -74.0050)  # ~140 m — well under 500 m

    a = [_asset(f"a{i}", _at(i * 5), gps=nyc) for i in range(3)]
    b = [_asset(f"b{i}", _at(45 + i * 5), gps=nyc_close) for i in range(3)]

    result = await partition(a + b)
    # No break: gap < 90 min and GPS distance < 500 m → one sub-event.
    assert len(result.sub_events) == 1


@pytest.mark.asyncio
async def test_day_rollover_break_at_8h_gap():
    # 11pm previous day → 7am next day = 8-hour gap across midnight.
    yesterday_late = datetime(2026, 5, 3, 23, 0, 0, tzinfo=timezone.utc)
    today_early = datetime(2026, 5, 4, 7, 0, 0, tzinfo=timezone.utc)

    a = [
        _asset(
            f"a{i}",
            yesterday_late + timedelta(minutes=i * 5),
        )
        for i in range(3)
    ]
    b = [
        _asset(
            f"b{i}",
            today_early + timedelta(minutes=i * 5),
        )
        for i in range(3)
    ]
    result = await partition(a + b)
    assert len(result.sub_events) == 2


# ---- D4: missing timestamp ----


@pytest.mark.asyncio
async def test_missing_timestamp_drops_to_excluded():
    items = [
        _asset("good_a", _at(0)),
        _asset("missing", None),
        _asset("good_b", _at(10)),
    ]
    result = await partition(items)
    assert len(result.sub_events) == 1
    assert sorted(result.sub_events[0].asset_ids) == ["good_a", "good_b"]
    assert result.dropped == {"missing_timestamp": ["missing"]}


# ---- merge-small ----


@pytest.mark.asyncio
async def test_merge_small_folds_two_asset_subevent_into_neighbor():
    # 5 assets in cluster A, then a 95-min gap (forces a break), then 2
    # assets in cluster B. B has only 2 → must merge back into A.
    a = [_asset(f"a{i}", _at(i * 5)) for i in range(5)]  # 0..20
    b = [
        _asset("b0", _at(20 + 95)),  # 95-min gap from a4 → break
        _asset("b1", _at(20 + 95 + 5)),
    ]
    result = await partition(a + b)
    # B is small (2 assets). Closer neighbor: A (the only one). Result: one
    # group of 7.
    assert len(result.sub_events) == 1
    assert result.sub_events[0].asset_count == 7


# ---- Stage-2 frame cap (D2) ----


@pytest.mark.asyncio
async def test_over_30_assets_time_bisects_to_cap():
    # 31 assets within a tight time window — single initial group, must
    # bisect to satisfy MAX_STAGE2_FRAMES_PER_CALL.
    items = [_asset(f"a{i:02d}", _at(i)) for i in range(31)]
    result = await partition(items)
    assert all(
        se.asset_count <= MAX_STAGE2_FRAMES_PER_CALL
        for se in result.sub_events
    )
    total = sum(se.asset_count for se in result.sub_events)
    assert total == 31


@pytest.mark.asyncio
async def test_over_80_assets_recursively_bisects():
    # 100 assets in a tight window — must split multiple times to land all
    # groups ≤ MAX_STAGE2_FRAMES_PER_CALL.
    items = [_asset(f"a{i:03d}", _at(i)) for i in range(100)]
    result = await partition(items)
    assert all(
        se.asset_count <= MAX_STAGE2_FRAMES_PER_CALL
        for se in result.sub_events
    )
    total = sum(se.asset_count for se in result.sub_events)
    assert total == 100
    # Bisection preserves time order across resulting sub-events.
    starts = [se.start_time for se in result.sub_events]
    assert starts == sorted(starts)


# ---- centroid_gps ----


@pytest.mark.asyncio
async def test_centroid_gps_averages_present_coords_only():
    nyc = (40.7128, -74.0060)
    items = [
        _asset("a", _at(0), gps=nyc),
        _asset("b", _at(5), gps=None),
        _asset("c", _at(10), gps=(40.7228, -74.0160)),
    ]
    result = await partition(items)
    assert len(result.sub_events) == 1
    se = result.sub_events[0]
    assert se.centroid_gps is not None
    # Average of two valid points only.
    assert pytest.approx(se.centroid_gps[0]) == (nyc[0] + 40.7228) / 2
    assert pytest.approx(se.centroid_gps[1]) == (nyc[1] + -74.0160) / 2


@pytest.mark.asyncio
async def test_centroid_gps_none_when_no_asset_has_gps():
    items = [_asset(f"a{i}", _at(i * 5)) for i in range(3)]
    result = await partition(items)
    assert result.sub_events[0].centroid_gps is None
