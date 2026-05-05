"""Tests for Stage 3 deterministic album assembly.

Pure-function tests over synthetic ``CuratorJudgment`` lists. Verifies
the four hard rules from SPEC §7.3:

* ``suggested_action='exclude'`` → drop, count in ``excluded_by_action``
* ``violates_constraint != null`` → drop, count in ``excluded_by_violation``
* per-sub-event allocation respects floor=1, ceiling=10
* runner_up overflow fills under-allocated sub-events
* cross-sub-event asset_id dedupe preserves the highest-scoring instance
"""
from __future__ import annotations

from app.curator.types import CuratorJudgment, SuggestedAction
from app.services.assembler import assemble


def _j(
    asset_id: str,
    *,
    score: int = 7,
    action: SuggestedAction = SuggestedAction.INCLUDE,
    violates: str | None = None,
    cluster_rank: int | None = None,
    composition: int = 7,
    aesthetic: int = 7,
    subject_quality: int = 7,
) -> CuratorJudgment:
    return CuratorJudgment(
        asset_id=asset_id,
        composition=composition,
        aesthetic=aesthetic,
        subject_quality=subject_quality,
        album_inclusion_score=score,
        cluster_rank=cluster_rank,
        is_keeper=action == SuggestedAction.INCLUDE,
        violates_constraint=violates,
        suggested_action=action,
        reason=f"reason for {asset_id}",
    )


def test_empty_input_returns_empty_album():
    result = assemble({}, target_album_size=10)
    assert result.album == []
    assert result.excluded_by_action == 0
    assert result.excluded_by_violation == 0


def test_excludes_are_counted_and_dropped():
    judgments = {
        1: [
            _j("a", action=SuggestedAction.INCLUDE),
            _j("b", action=SuggestedAction.EXCLUDE),
            _j("c", action=SuggestedAction.EXCLUDE),
        ]
    }
    result = assemble(judgments, target_album_size=5)
    asset_ids = {e.asset_id for e in result.album}
    assert "a" in asset_ids
    assert "b" not in asset_ids
    assert "c" not in asset_ids
    assert result.excluded_by_action == 2


def test_violators_are_dropped_even_when_action_is_include():
    """Constraint trumps action — a frame the model said to include
    but that violates a brief constraint MUST be dropped, with the
    drop counted in ``excluded_by_violation``."""
    judgments = {
        1: [
            _j("good", action=SuggestedAction.INCLUDE),
            _j(
                "bad",
                action=SuggestedAction.INCLUDE,  # model said include
                violates="bystander present",  # but violates constraint
            ),
        ]
    }
    result = assemble(judgments, target_album_size=5)
    asset_ids = {e.asset_id for e in result.album}
    assert "good" in asset_ids
    assert "bad" not in asset_ids
    assert result.excluded_by_violation == 1
    assert result.excluded_by_action == 0


def test_top_n_by_score_within_subevent():
    """When a sub-event has more includes than slots, the highest
    ``album_inclusion_score`` wins."""
    judgments = {
        1: [
            _j("low", score=4),
            _j("high", score=9),
            _j("mid", score=6),
        ]
    }
    # target=1 forces a single slot.
    result = assemble(judgments, target_album_size=1)
    assert {e.asset_id for e in result.album} == {"high"}
    # Two unscored-survivors → counted in excluded_by_score.
    assert result.excluded_by_score == 2


def test_runner_up_overflow_fills_underallocated_subevent():
    """If a sub-event's slot count exceeds its include count, fill
    from runner_ups by score."""
    judgments = {
        1: [
            _j("inc1", score=8, action=SuggestedAction.INCLUDE),
            _j("ru_high", score=7, action=SuggestedAction.RUNNER_UP),
            _j("ru_low", score=4, action=SuggestedAction.RUNNER_UP),
        ]
    }
    # Allocation gets everything (small target on the sole sub-event with
    # 1 include — but with floor=1 and richness fixed). Force the
    # condition by making the target large.
    result = assemble(judgments, target_album_size=2)
    asset_ids = [e.asset_id for e in result.album]
    assert asset_ids[0] == "inc1"
    # Second slot fills from the highest-scoring runner_up.
    assert "ru_high" in asset_ids
    assert "ru_low" not in asset_ids


def test_cross_subevent_dedupe_keeps_highest_score():
    """Same asset_id appears in two sub-events → one wins (highest
    score), the other counts in ``excluded_by_dedup``."""
    judgments = {
        1: [_j("shared", score=5, action=SuggestedAction.INCLUDE)],
        2: [_j("shared", score=9, action=SuggestedAction.INCLUDE)],
    }
    result = assemble(judgments, target_album_size=2)
    asset_ids = [e.asset_id for e in result.album]
    assert asset_ids.count("shared") == 1
    # The kept instance has the higher score.
    kept = next(e for e in result.album if e.asset_id == "shared")
    assert kept.album_inclusion_score == 9
    assert kept.sub_event_id == 2
    assert result.excluded_by_dedup == 1


def test_allocation_respects_ceiling_per_subevent():
    """No single sub-event consumes more than the ceiling (10)."""
    judgments = {
        1: [_j(f"a{i}", score=10) for i in range(50)],
        2: [_j("b", score=10)],
    }
    result = assemble(judgments, target_album_size=30)
    # Sub-event 1 saturated all 50 includes but capped at 10.
    by_sub = {e.sub_event_id for e in result.album}
    assert by_sub == {1, 2}
    sub1_count = sum(1 for e in result.album if e.sub_event_id == 1)
    assert sub1_count <= 10


def test_allocation_respects_floor_per_subevent_when_includes_exist():
    """Every sub-event with at least one include is guaranteed at
    least one slot (floor=1)."""
    judgments = {
        1: [_j(f"a{i}", score=10) for i in range(20)],
        2: [_j("b", score=5)],  # tiny but eligible
        3: [_j("c", score=3)],
    }
    result = assemble(judgments, target_album_size=10)
    sub_ids_in_album = {e.sub_event_id for e in result.album}
    assert {1, 2, 3}.issubset(sub_ids_in_album)


def test_album_orders_by_sub_event_order():
    """Output album follows the supplied ``sub_event_order``."""
    judgments = {
        2: [_j("from_2", score=7)],
        1: [_j("from_1", score=7)],
    }
    result = assemble(judgments, target_album_size=2, sub_event_order=[1, 2])
    assert [e.asset_id for e in result.album] == ["from_1", "from_2"]
