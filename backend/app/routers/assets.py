"""Server-side thumbnail proxy for Immich assets.

Why this exists: the M4 review UI renders a grid of thumbnails per
sub-event, and each ``<img src>`` needs to authenticate to Immich. The
two alternatives are:

1. Hand the browser the Immich URL + API key and let it call directly.
   That leaks the key into the page (XHR Authorization headers, dev
   tools, browser cache). Hard veto per CLAUDE.md privacy rules.
2. This module: the browser hits ``/api/v1/assets/{id}/thumbnail``,
   the curator forwards to Immich with the server-side ``x-api-key``
   header, streams the bytes back. Key never reaches the client.

Caching: Immich serves thumbnails with reasonable Cache-Control already;
we relay both the body and the upstream content-type. We don't cache on
disk here — that's M3a's pre-fetch mechanism, scoped per-run. This
proxy is for the live review UI only.

Failure modes mirror ``ImmichClient.fetch_thumbnail``: 401 maps to a
502 ("our key is bad"), 404 passes through, network errors map to 502.
"""
from __future__ import annotations

import logging
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from app.services.config import get_immich_credentials

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["assets"])

# Whitelist of values to forward to Immich. ``thumbnail`` ≈ 250px,
# ``preview`` ≈ 1440px (per services/immich.py:244-249). Anything else
# would be a typo or a probe; reject up front rather than letting Immich
# 400.
_ALLOWED_SIZES = {"thumbnail", "preview"}


@router.get("/assets/{asset_id}/thumbnail")
async def proxy_thumbnail(
    asset_id: str,
    creds: Annotated[tuple[str, str], Depends(get_immich_credentials)],
    size: str = Query(default="thumbnail"),
):
    """Stream an Immich thumbnail back to the browser. The api-key never
    reaches the client.

    A fresh ``httpx.AsyncClient`` per request is fine here — thumbnails
    are small, the latency is dominated by Immich itself, and connection
    pooling for an interactive grid load doesn't pay back the
    complexity of holding a long-lived shared client at module scope.
    The single-process app shares an event loop so concurrency stays
    bounded by FastAPI's worker count.
    """
    if size not in _ALLOWED_SIZES:
        raise HTTPException(
            status_code=400,
            detail=f"size must be one of {sorted(_ALLOWED_SIZES)}",
        )

    base_url, api_key = creds
    url = f"{base_url.rstrip('/')}/api/assets/{asset_id}/thumbnail"

    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            r = await http.get(
                url,
                params={"size": size},
                headers={"x-api-key": api_key},
            )
    except httpx.HTTPError as e:
        log.warning("thumbnail proxy: transport error for %s: %s", asset_id, e)
        raise HTTPException(status_code=502, detail="Immich unreachable")

    if r.status_code == 401:
        raise HTTPException(
            status_code=502,
            detail="Immich rejected our API key. Update it in settings.",
        )
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="Asset not found")
    if r.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"Immich returned {r.status_code}",
        )

    content_type = r.headers.get("content-type", "image/jpeg")
    # Mirror Immich's cache-control if present; otherwise opt into a
    # short browser cache so re-renders within the review UI don't
    # round-trip every thumbnail.
    cache_control = r.headers.get("cache-control") or "private, max-age=300"
    return Response(
        content=r.content,
        media_type=content_type,
        headers={"Cache-Control": cache_control},
    )
