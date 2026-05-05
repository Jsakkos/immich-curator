"""People-mode candidate resolver.

Takes a `PeopleSpec` and an `ImmichClient` and produces a
`PeopleResolveResult` — the list of assets surviving the boolean +
scope filter, plus drop counts for the UI's excluded panel.

This is also what backs the live preview: the expensive step (asset
hydration) is the one that gives us bbox-area data, and we need that
data anyway to render the preview correctly. So preview = real run
without thumbnail download.
"""
from __future__ import annotations

from app.models.people import (
    CandidateAsset,
    PeopleBoolean,
    PeopleResolveResult,
    PeopleScope,
    PeopleSpec,
    PersonPresence,
)
from app.services.immich import ImmichAsset, ImmichClient


async def resolve_people_candidates(
    immich: ImmichClient, spec: PeopleSpec
) -> PeopleResolveResult:
    """Resolve a people-mode spec to candidate assets.

    Pipeline:
      1. Per-person ID lists from Immich search (cheap).
      2. Apply boolean to get candidate ID set.
      3. Hydrate candidates (expensive — bbox data).
      4. Apply scope, building per-asset CandidateAsset records.
    """
    target_ids = set(spec.person_ids)
    date_range = (
        (spec.start_date, spec.end_date)
        if spec.start_date and spec.end_date
        else None
    )

    # 1. Per-person ID lists.
    per_person: dict[str, set[str]] = {}
    for pid in spec.person_ids:
        ids = await immich.list_assets_for_person(pid, date_range)
        per_person[pid] = set(ids)

    # 2. Boolean combination.
    candidate_ids = _apply_boolean(per_person, spec.boolean)
    if not candidate_ids:
        return PeopleResolveResult(spec=spec, candidates=[])

    # 3. Hydrate. This pulls bbox + EXIF for every candidate. The
    #    hydration is the bottleneck for large queries; we cap
    #    concurrency in the client to avoid hammering Immich.
    hydrated = await immich.get_assets(sorted(candidate_ids))

    # 4. Scope filter, in one pass.
    candidates: list[CandidateAsset] = []
    drops_strict = 0
    drops_primary = 0
    drops_no_target = 0

    for asset in hydrated:
        result = _evaluate_scope(asset, target_ids, spec)
        if result is None:
            # Unrecoverable — asset is missing dimensions, can't compute
            # area ratios, drop silently. Rare; usually pre-EXIF imports.
            drops_no_target += 1
            continue

        candidate, drop_reason = result
        if drop_reason == "strict":
            drops_strict += 1
        elif drop_reason == "not_primary":
            drops_primary += 1
        elif drop_reason == "no_target":
            drops_no_target += 1
        else:
            candidates.append(candidate)

    return PeopleResolveResult(
        spec=spec,
        candidates=candidates,
        dropped_strict_violation=drops_strict,
        dropped_not_primary=drops_primary,
        dropped_no_target=drops_no_target,
    )


def _apply_boolean(
    per_person: dict[str, set[str]], boolean: PeopleBoolean
) -> set[str]:
    """Combine per-person asset ID sets per the boolean rule.

    Single-person specs are normalized to OR_ANY upstream, so the
    intersect/union both reduce to that one set."""
    if not per_person:
        return set()
    sets = list(per_person.values())
    if boolean == PeopleBoolean.AND_TOGETHER:
        # Frame must contain all targets. Set intersection over all.
        return set.intersection(*sets) if len(sets) > 1 else set(sets[0])
    # AND_ANYWHERE and OR_ANY both produce the union at this stage.
    # The difference is what Stage 2 / the assembler enforce later:
    # AND_ANYWHERE adds a coverage post-check.
    return set.union(*sets)


# Result of scope evaluation. Either ("kept", CandidateAsset) or
# ("dropped:reason", None). Encoded as a tuple to stay simple.
_ScopeResult = tuple[CandidateAsset, str]


def _evaluate_scope(
    asset: ImmichAsset, target_ids: set[str], spec: PeopleSpec
) -> _ScopeResult | None:
    """Apply scope rules to one asset. Returns (candidate, reason) where
    reason is '' for kept assets and one of {'strict', 'not_primary',
    'no_target'} for drops. Returns None if the asset can't be evaluated
    (missing dimensions)."""

    if not asset.width or not asset.height:
        # No dimensions = no area math. Can happen for assets imported
        # before Immich extracted EXIF. Treat as undecidable.
        return None

    # Bucket faces into target / non-target. A face with no person_id
    # is a recognized-but-unclustered face — count as bystander unless
    # we want to be strict. Default: count as bystander.
    target_faces = [f for f in asset.people if f.person_id in target_ids]
    # An unclustered face (person_id is None) is "Immich detected a face it
    # hasn't grouped yet." Counted as a bystander: under strict scope the
    # user wants ONLY the targets, period — a stranger's face that hasn't
    # been clustered shouldn't sneak through. False positives from poster
    # faces / reflections are the cost; mitigated by the user being able to
    # mark such faces hidden in Immich.
    bystander_faces = [
        f for f in asset.people if f.person_id not in target_ids
    ]
    bystander_count = len(bystander_faces)

    # Build the per-target presence list. Only includes target people
    # actually present in the frame. For AND_TOGETHER queries every
    # target should be present; for AND_ANYWHERE / OR_ANY a subset is
    # expected and fine.
    presences: list[PersonPresence] = []
    seen_targets: set[str] = set()
    for face in target_faces:
        if face.person_id in seen_targets:
            # Same person, two face detections (Immich rarely does
            # this but it can happen with profile + frontal). Keep the
            # larger bbox.
            existing = next(
                p for p in presences if p.person_id == face.person_id
            )
            if face.area_ratio > existing.bbox_area_ratio:
                existing.bbox_area_ratio = face.area_ratio
                existing.is_primary = (
                    face.area_ratio >= spec.primary_threshold
                )
            continue
        seen_targets.add(face.person_id)  # type: ignore[arg-type]
        presences.append(
            PersonPresence(
                asset_id=asset.id,
                person_id=face.person_id,  # type: ignore[arg-type]
                bbox_area_ratio=face.area_ratio,
                is_primary=face.area_ratio >= spec.primary_threshold,
            )
        )

    candidate = CandidateAsset(
        asset_id=asset.id,
        captured_at=asset.captured_at.isoformat() if asset.captured_at else None,
        width=asset.width,
        height=asset.height,
        gps_lat=asset.gps_lat,
        gps_lon=asset.gps_lon,
        target_presences=presences,
        bystander_face_count=bystander_count,
    )

    # Apply scope.
    if not presences:
        # No target detected. Should be rare given upstream filtering by
        # personId, but Immich face data drifts: a face that *was* tagged
        # may have been re-clustered. Drop.
        return (candidate, "no_target")

    if spec.scope == PeopleScope.STRICT and bystander_count > 0:
        return (candidate, "strict")

    if spec.scope == PeopleScope.PRIMARY:
        # AND_TOGETHER: ALL targets must be primary. Otherwise any-target.
        if spec.boolean == PeopleBoolean.AND_TOGETHER:
            primary_ok = all(p.is_primary for p in presences)
        else:
            primary_ok = any(p.is_primary for p in presences)
        if not primary_ok:
            return (candidate, "not_primary")

    return (candidate, "")  # empty reason = kept
