"""People-mode FastAPI routes.

Three endpoints:
  GET  /api/v1/people                      — picker list
  POST /api/v1/people/preview              — live preview (cheap; no thumbs)
  POST /api/v1/runs/people                 — kick off a run

The preview endpoint is what powers the live preview in the UI: every
toggle of boolean / scope / date triggers a debounced call here. We
trade a little Immich load for the UX of seeing the count change in
real time.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.models.people import (
    PeopleResolveResult,
    PeopleSpec,
)
from app.services.config import get_immich_credentials  # placeholder
from app.services.immich import ImmichClientError, open_client
from app.services.people_resolver import resolve_people_candidates

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["people"])


# ---- Request / response shapes ----


class PersonCard(BaseModel):
    """One row in the person picker."""

    id: str
    name: str
    asset_count: int | None = None  # None when Immich doesn't surface it
    thumbnail_url: str
    is_named: bool


class PeoplePickerResponse(BaseModel):
    people: list[PersonCard]
    total: int


class PeoplePreviewResponse(BaseModel):
    """Light-weight summary for the live preview. No thumbnails fetched
    here — the UI uses Immich-direct thumbnail URLs and the API key
    proxy."""

    candidate_count: int
    sample_asset_ids: list[str]  # first 12, for the preview strip
    dropped: dict[str, int]
    estimated_cost_cents: int


class RunCreatedResponse(BaseModel):
    run_id: int
    candidate_count: int
    estimated_cost_cents: int


# ---- Routes ----


@router.get("/people", response_model=PeoplePickerResponse)
async def list_people(
    creds: Annotated[tuple[str, str], Depends(get_immich_credentials)],
    include_unnamed: bool = Query(default=False),
    search: str | None = Query(default=None),
    sort: str = Query(default="count", pattern="^(count|name|recent)$"),
):
    """Person picker. The UI hits this once on /curate/people load and
    again only when filters change."""
    base_url, api_key = creds
    async with open_client(base_url, api_key) as immich:
        try:
            people = await immich.list_people()
        except ImmichClientError as e:
            raise _to_http(e)

    cards: list[PersonCard] = []
    for p in people:
        if p.is_hidden:
            continue
        is_named = bool(p.name.strip())
        if not is_named and not include_unnamed:
            continue
        if search and search.lower() not in p.name.lower():
            continue
        cards.append(
            PersonCard(
                id=p.id,
                name=p.name or f"Unnamed {p.id[:8]}",
                # Immich exposes asset count on some endpoints but not on
                # /api/people consistently. Leaving as None is honest.
                asset_count=None,
                thumbnail_url=f"{base_url}/api/people/{p.id}/thumbnail",
                is_named=is_named,
            )
        )

    if sort == "name":
        cards.sort(key=lambda c: c.name.lower())
    # 'count' and 'recent' would need data we don't have on this endpoint.
    # Stub: leave Immich's order. Refine when we add a per-person
    # asset_count cache.

    return PeoplePickerResponse(people=cards, total=len(cards))


@router.post("/people/preview", response_model=PeoplePreviewResponse)
async def preview_people_query(
    spec: PeopleSpec,
    creds: Annotated[tuple[str, str], Depends(get_immich_credentials)],
):
    """Live preview. Resolves the spec but does NOT fetch thumbnails
    or queue the run. Returns counts and a sample for the UI strip."""
    base_url, api_key = creds
    async with open_client(base_url, api_key) as immich:
        try:
            result = await resolve_people_candidates(immich, spec)
        except ImmichClientError as e:
            raise _to_http(e)

    sample = [c.asset_id for c in result.candidates[:12]]
    return PeoplePreviewResponse(
        candidate_count=len(result.candidates),
        sample_asset_ids=sample,
        dropped={
            "strict_violation": result.dropped_strict_violation,
            "not_primary": result.dropped_not_primary,
            "no_target": result.dropped_no_target,
        },
        estimated_cost_cents=_estimate_cost(len(result.candidates)),
    )


class CreatePeopleRunRequest(BaseModel):
    spec: PeopleSpec
    intent: str | None = Field(default=None, max_length=500)
    narrative: bool = False
    # Hard cost ceiling per spec; UI should pre-warn if estimate exceeds it.
    cost_ceiling_cents: int = Field(default=200, ge=10, le=2000)


@router.post("/runs/people", response_model=RunCreatedResponse)
async def create_people_run(
    body: CreatePeopleRunRequest,
    creds: Annotated[tuple[str, str], Depends(get_immich_credentials)],
):
    """Kick off a people-mode curation run. Returns immediately; the
    actual LLM work happens on a background task. UI subscribes to
    /runs/{id}/stream for progress."""
    base_url, api_key = creds
    async with open_client(base_url, api_key) as immich:
        try:
            result = await resolve_people_candidates(immich, body.spec)
        except ImmichClientError as e:
            raise _to_http(e)

    if not result.candidates:
        raise HTTPException(
            status_code=400,
            detail="No assets matched. Adjust scope or boolean and try again.",
        )

    estimate = _estimate_cost(len(result.candidates))
    if estimate > body.cost_ceiling_cents:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Estimated cost {estimate}¢ exceeds ceiling "
                f"{body.cost_ceiling_cents}¢. Raise the ceiling or "
                "narrow the candidate set."
            ),
        )

    # TODO: persist to runs table, schedule background task. Stubbed.
    run_id = await _enqueue_run(body, result)

    return RunCreatedResponse(
        run_id=run_id,
        candidate_count=len(result.candidates),
        estimated_cost_cents=estimate,
    )


# ---- Helpers ----


def _estimate_cost(candidate_count: int) -> int:
    """Rough pre-run cost estimate in cents. Calibrated for Sonnet 4.6
    Jan 2026 pricing — see spec §7.4. Refine empirically once we have
    real-run data."""
    # 1 Stage 1 call (≈ 4¢) + ceil(N/60) Stage 2 calls (≈ 2¢ each, cache hit).
    import math

    stage1 = 4
    stage2 = math.ceil(max(candidate_count, 1) / 60) * 2
    return stage1 + stage2


def _to_http(e: ImmichClientError) -> HTTPException:
    """Map Immich client errors to user-meaningful HTTP responses.
    401 from Immich means the curator's stored API key is bad — surface
    that as a 502 with a clear hint, not a 401 (which would imply
    *the user* is unauthenticated to the curator)."""
    if e.status == 401:
        return HTTPException(
            status_code=502,
            detail="Immich rejected our API key. Update it in settings.",
        )
    if e.status is None:
        return HTTPException(
            status_code=502,
            detail="Immich is unreachable. Check the configured URL.",
        )
    return HTTPException(status_code=502, detail=str(e))


async def _enqueue_run(*_args, **_kwargs) -> int:
    """Stub. Real implementation persists a `runs` row in `pending` state
    and schedules an asyncio task that runs the partitioner + Stage 1 +
    Stage 2 + Stage 3 pipeline. SSE endpoint streams progress."""
    await asyncio.sleep(0)  # prove it's awaitable
    return 1
