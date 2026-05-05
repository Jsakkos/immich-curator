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

import logging
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.curator import DEFAULT_MODEL
from app.curator.cost import estimate_cents_for_run
from app.models.people import (
    PeopleResolveResult,
    PeopleSpec,
)
from app.services.config import get_anthropic_key, get_immich_credentials
from app.services.db import get_session
from app.services.immich import ImmichClientError, open_client
from app.services.people_resolver import resolve_people_candidates
from app.services.runs import create_run
from app.services.scheduler import enqueue_pipeline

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
                # Server-side proxy: the browser hits us, we forward
                # to Immich with the ``x-api-key`` header. Direct Immich
                # URLs would (a) leak the key and (b) point at a
                # Docker-internal hostname the browser can't resolve.
                thumbnail_url=f"/api/v1/people/{p.id}/thumbnail",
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
        # Preview is pre-form-submission — narrative isn't known here,
        # so estimate without it. The run-create endpoint re-estimates
        # with the actual narrative flag.
        estimated_cost_cents=estimate_cents_for_run(
            len(result.candidates), DEFAULT_MODEL, narrative=False
        ),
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
    anthropic_key: Annotated[str, Depends(get_anthropic_key)],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    """Kick off a people-mode curation run. Persists the run + derived
    state synchronously and returns the new run id. The Stage 1/2/3
    pipeline lands in M3a; for now ``status`` stays ``pending`` until
    the orchestrator picks it up."""
    if body.narrative:
        # The Stage-3 narrative path arrives in v0.3. Reject explicitly so
        # the user sees a clear error rather than a silent unimplemented
        # branch later. Form keeps the checkbox so the feature is
        # visible-but-disabled.
        raise HTTPException(
            status_code=400,
            detail="narrative path not yet supported in v0.1",
        )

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

    estimate = estimate_cents_for_run(
        len(result.candidates), DEFAULT_MODEL, narrative=body.narrative
    )
    if estimate > body.cost_ceiling_cents:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Estimated cost {estimate}¢ exceeds ceiling "
                f"{body.cost_ceiling_cents}¢. Raise the ceiling or "
                "narrow the candidate set."
            ),
        )

    run_id = await create_run(
        session,
        spec=body.spec,
        candidates=result.candidates,
        intent=body.intent,
        narrative=body.narrative,
        cost_ceiling_cents=body.cost_ceiling_cents,
    )

    # Hand off to the background pipeline. Persistence above already
    # committed (create_run calls session.commit) so the pipeline's
    # fresh session sees the row.
    enqueue_pipeline(
        run_id=run_id,
        immich_creds=creds,
        anthropic_api_key=anthropic_key,
    )

    return RunCreatedResponse(
        run_id=run_id,
        candidate_count=len(result.candidates),
        estimated_cost_cents=estimate,
    )


# ---- Person thumbnail proxy ----
#
# Mirrors ``backend/app/routers/assets.py``'s asset thumbnail proxy.
# The picker UI hits this for every PersonCard; the browser never sees
# the Immich API key. Path verified against Immich v2.7.5 — same
# ``/api/people/{id}/thumbnail`` URL as v1.


@router.get("/people/{person_id}/thumbnail")
async def proxy_person_thumbnail(
    person_id: str,
    creds: Annotated[tuple[str, str], Depends(get_immich_credentials)],
):
    """Stream a person's cover-face thumbnail back to the browser."""
    base_url, api_key = creds
    url = f"{base_url.rstrip('/')}/api/people/{person_id}/thumbnail"

    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            r = await http.get(url, headers={"x-api-key": api_key})
    except httpx.HTTPError as e:
        log.warning(
            "person thumbnail proxy: transport error for %s: %s", person_id, e
        )
        raise HTTPException(status_code=502, detail="Immich unreachable")

    if r.status_code == 401:
        raise HTTPException(
            status_code=502,
            detail="Immich rejected our API key. Update it in settings.",
        )
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="Person not found")
    if r.status_code >= 400:
        raise HTTPException(
            status_code=502, detail=f"Immich returned {r.status_code}"
        )

    content_type = r.headers.get("content-type", "image/jpeg")
    cache_control = r.headers.get("cache-control") or "private, max-age=300"
    return Response(
        content=r.content,
        media_type=content_type,
        headers={"Cache-Control": cache_control},
    )


# ---- Helpers ----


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
