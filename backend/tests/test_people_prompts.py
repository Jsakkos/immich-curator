"""Tests for people-mode prompt construction."""
from __future__ import annotations

from app.curator.people_prompts import (
    PersonLabelMap,
    people_tech_line,
    stage1_people_addendum,
    stage2_people_addendum,
)
from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleScope,
    PeopleSpec,
    PersonPresence,
)


def test_label_map_anonymizes():
    m = PersonLabelMap.build(["uuid-1", "uuid-2", "uuid-3"])
    assert m.label("uuid-1") == "Person A"
    assert m.label("uuid-3") == "Person C"
    assert m.by_label["Person B"] == "uuid-2"


def test_stage1_includes_targets_and_rules():
    spec = PeopleSpec(
        person_ids=["uuid-1", "uuid-2"],
        boolean=PeopleBoolean.AND_TOGETHER,
        scope=PeopleScope.PRIMARY,
        primary_threshold=0.08,
    )
    label_map = PersonLabelMap.build(spec.person_ids)
    out = stage1_people_addendum(spec, label_map)
    assert "Person A" in out and "Person B" in out
    assert "uuid-1" not in out and "uuid-2" not in out
    assert "ALL target subjects" in out
    assert "8%" in out  # threshold rendered as percent


def test_stage1_strict_inclusive_clauses_differ():
    label_map = PersonLabelMap.build(["x"])
    strict_spec = PeopleSpec(person_ids=["x"], scope=PeopleScope.STRICT)
    inclusive_spec = PeopleSpec(person_ids=["x"], scope=PeopleScope.INCLUSIVE)
    s = stage1_people_addendum(strict_spec, label_map)
    i = stage1_people_addendum(inclusive_spec, label_map)
    assert "ONLY target subjects" in s
    assert "bystanders are allowed" in i


def test_stage2_addendum_explains_violation_actions():
    out = stage2_people_addendum()
    assert "violates_constraint" in out
    assert "subject_quality" in out
    assert "Person A" in out


def test_tech_line_no_target():
    asset = CandidateAsset(
        asset_id="abc",
        width=4000,
        height=3000,
        target_presences=[],
        bystander_face_count=2,
    )
    label_map = PersonLabelMap.build(["x"])
    line = people_tech_line(asset, label_map, sharpness_1_10=5)
    assert "target_present=false" in line
    assert "bystanders=2" in line
    # No target_face_area or targets_present when target absent
    assert "target_face_area" not in line
    assert "targets_present" not in line


def test_tech_line_with_targets():
    asset = CandidateAsset(
        asset_id="abc",
        width=4000,
        height=3000,
        target_presences=[
            PersonPresence(
                asset_id="abc", person_id="x", bbox_area_ratio=0.08, is_primary=True
            ),
            PersonPresence(
                asset_id="abc", person_id="y", bbox_area_ratio=0.05, is_primary=True
            ),
        ],
        bystander_face_count=1,
    )
    label_map = PersonLabelMap.build(["x", "y"])
    line = people_tech_line(asset, label_map, sharpness_1_10=8)
    assert "target_present=true" in line
    assert "target_face_area=0.130" in line
    assert "targets_present=A,B" in line
    assert "bystanders=1" in line


def test_tech_line_orders_target_labels_alphabetically():
    asset = CandidateAsset(
        asset_id="abc",
        width=4000,
        height=3000,
        target_presences=[
            PersonPresence(
                asset_id="abc", person_id="z", bbox_area_ratio=0.05, is_primary=True
            ),
            PersonPresence(
                asset_id="abc", person_id="a", bbox_area_ratio=0.05, is_primary=True
            ),
        ],
    )
    label_map = PersonLabelMap.build(["a", "z"])  # a -> A, z -> B
    line = people_tech_line(asset, label_map)
    # Sorted alphabetically by label: A,B
    assert "targets_present=A,B" in line
