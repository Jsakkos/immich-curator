"""Tests for the people-mode resolver.

Synthetic assets only — no Immich roundtrip, no LLM. Just exercises
the boolean × scope decision table.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.models.people import (
    PeopleBoolean,
    PeopleScope,
    PeopleSpec,
)
from app.services.immich import ImmichAsset, ImmichFace
from app.services.people_resolver import resolve_people_candidates


# ---- helpers ----

def _face(person_id: str | None, area: float, w: int = 4000, h: int = 3000) -> ImmichFace:
    """Build a face whose bbox occupies roughly `area` fraction of the frame."""
    side = (area * w * h) ** 0.5
    return ImmichFace(
        id="f",
        personId=person_id,
        boundingBoxX1=100,
        boundingBoxY1=100,
        boundingBoxX2=100 + side,
        boundingBoxY2=100 + side,
        imageWidth=w,
        imageHeight=h,
    )


def _asset(asset_id: str, faces: list[ImmichFace]) -> ImmichAsset:
    return ImmichAsset(
        id=asset_id,
        fileCreatedAt="2024-06-15T12:00:00Z",
        exifInfo_imageWidth=4000,
        exifInfo_imageHeight=3000,
        people=faces,
    )


def _mock_immich(
    per_person: dict[str, list[str]],
    assets: dict[str, ImmichAsset],
) -> AsyncMock:
    """Build a mock client that replays canned per-person and per-asset
    responses."""
    client = AsyncMock()

    async def list_assets_for_person(pid, date_range=None):
        return per_person.get(pid, [])

    async def get_assets(ids, concurrency=8):
        return [assets[i] for i in ids if i in assets]

    client.list_assets_for_person.side_effect = list_assets_for_person
    client.get_assets.side_effect = get_assets
    return client


# ---- single-person ----

@pytest.mark.asyncio
async def test_single_person_inclusive_keeps_all():
    a1 = _asset("a1", [_face("alice", 0.10)])
    a2 = _asset("a2", [_face("alice", 0.03), _face("bob", 0.05)])
    immich = _mock_immich(
        {"alice": ["a1", "a2"]}, {"a1": a1, "a2": a2}
    )
    spec = PeopleSpec(person_ids=["alice"], scope=PeopleScope.INCLUSIVE)
    result = await resolve_people_candidates(immich, spec)
    assert len(result.candidates) == 2
    assert result.dropped_strict_violation == 0


@pytest.mark.asyncio
async def test_single_person_strict_drops_bystanders():
    a1 = _asset("a1", [_face("alice", 0.10)])
    a2 = _asset("a2", [_face("alice", 0.10), _face("bob", 0.05)])
    immich = _mock_immich(
        {"alice": ["a1", "a2"]}, {"a1": a1, "a2": a2}
    )
    spec = PeopleSpec(person_ids=["alice"], scope=PeopleScope.STRICT)
    result = await resolve_people_candidates(immich, spec)
    assert [c.asset_id for c in result.candidates] == ["a1"]
    assert result.dropped_strict_violation == 1


@pytest.mark.asyncio
async def test_single_person_primary_drops_small_faces():
    a1 = _asset("a1", [_face("alice", 0.10)])  # 10% — primary
    a2 = _asset("a2", [_face("alice", 0.02)])  # 2% — background
    immich = _mock_immich(
        {"alice": ["a1", "a2"]}, {"a1": a1, "a2": a2}
    )
    spec = PeopleSpec(
        person_ids=["alice"], scope=PeopleScope.PRIMARY, primary_threshold=0.05
    )
    result = await resolve_people_candidates(immich, spec)
    assert [c.asset_id for c in result.candidates] == ["a1"]
    assert result.dropped_not_primary == 1


# ---- multi-person boolean ----

@pytest.mark.asyncio
async def test_and_together_intersects():
    # Alice in a1, a2; Bob in a2, a3. Together => only a2.
    a1 = _asset("a1", [_face("alice", 0.08)])
    a2 = _asset("a2", [_face("alice", 0.07), _face("bob", 0.06)])
    a3 = _asset("a3", [_face("bob", 0.09)])
    immich = _mock_immich(
        {"alice": ["a1", "a2"], "bob": ["a2", "a3"]},
        {"a1": a1, "a2": a2, "a3": a3},
    )
    spec = PeopleSpec(
        person_ids=["alice", "bob"],
        boolean=PeopleBoolean.AND_TOGETHER,
        scope=PeopleScope.INCLUSIVE,
    )
    result = await resolve_people_candidates(immich, spec)
    assert [c.asset_id for c in result.candidates] == ["a2"]


@pytest.mark.asyncio
async def test_and_anywhere_unions():
    a1 = _asset("a1", [_face("alice", 0.08)])
    a2 = _asset("a2", [_face("alice", 0.07), _face("bob", 0.06)])
    a3 = _asset("a3", [_face("bob", 0.09)])
    immich = _mock_immich(
        {"alice": ["a1", "a2"], "bob": ["a2", "a3"]},
        {"a1": a1, "a2": a2, "a3": a3},
    )
    spec = PeopleSpec(
        person_ids=["alice", "bob"],
        boolean=PeopleBoolean.AND_ANYWHERE,
        scope=PeopleScope.INCLUSIVE,
    )
    result = await resolve_people_candidates(immich, spec)
    assert sorted(c.asset_id for c in result.candidates) == ["a1", "a2", "a3"]


@pytest.mark.asyncio
async def test_primary_and_together_requires_all_primary():
    # Both primary
    a1 = _asset("a1", [_face("alice", 0.08), _face("bob", 0.09)])
    # Alice primary, Bob background
    a2 = _asset("a2", [_face("alice", 0.08), _face("bob", 0.02)])
    immich = _mock_immich(
        {"alice": ["a1", "a2"], "bob": ["a1", "a2"]},
        {"a1": a1, "a2": a2},
    )
    spec = PeopleSpec(
        person_ids=["alice", "bob"],
        boolean=PeopleBoolean.AND_TOGETHER,
        scope=PeopleScope.PRIMARY,
    )
    result = await resolve_people_candidates(immich, spec)
    assert [c.asset_id for c in result.candidates] == ["a1"]
    assert result.dropped_not_primary == 1


@pytest.mark.asyncio
async def test_strict_blocks_unclustered_faces_too():
    # `bob` is unclustered (person_id=None) but recognized as a face —
    # treated as a bystander under strict.
    a1 = _asset(
        "a1",
        [_face("alice", 0.10), _face(None, 0.05)],
    )
    immich = _mock_immich({"alice": ["a1"]}, {"a1": a1})
    spec = PeopleSpec(person_ids=["alice"], scope=PeopleScope.STRICT)
    result = await resolve_people_candidates(immich, spec)
    assert result.candidates == []
    assert result.dropped_strict_violation == 1


@pytest.mark.asyncio
async def test_bystander_count_is_propagated():
    a1 = _asset(
        "a1",
        [_face("alice", 0.10), _face("bob", 0.05), _face("carol", 0.04)],
    )
    immich = _mock_immich({"alice": ["a1"]}, {"a1": a1})
    spec = PeopleSpec(person_ids=["alice"], scope=PeopleScope.INCLUSIVE)
    result = await resolve_people_candidates(immich, spec)
    assert len(result.candidates) == 1
    assert result.candidates[0].bystander_face_count == 2
