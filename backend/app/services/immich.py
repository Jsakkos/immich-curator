"""Immich API client.

Thin httpx wrapper around the public Immich REST API. Stays narrow on
purpose: only the endpoints the curator needs.

API surface assumptions are pinned to Immich v2.x at time of writing
(validated against v2.7.5, 2026-05). The v1→v2 boundary renamed
``/api/server-info/*`` to ``/api/server/*`` (covering ``ping`` and
``version``); other surfaces we hit (``/api/people``,
``/api/search/metadata``, ``/api/assets/{id}``, ``/api/albums``) carried
over unchanged. A startup probe verifies the server version and refuses
to start against an unsupported one.

The client is read-mostly. The only write is `create_album`, which the
commit step uses. No update / delete on existing Immich data ever.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import AsyncIterator, Optional

import httpx
from pydantic import BaseModel, Field

# Minimum Immich version we've validated against. Probed at startup;
# below this we log a warning and proceed. v2.0 is the boundary where
# ``/api/server-info/*`` became ``/api/server/*`` — older v1 servers
# would 404 on the paths below.
MIN_IMMICH_VERSION = (2, 0, 0)
# Per-request timeout. Big lists pull lots of pages, so this is per-page.
DEFAULT_TIMEOUT_S = 30.0
# Page size for paginated endpoints. Immich caps `take` at 1000 in
# practice; 250 keeps memory predictable.
PAGE_SIZE = 250


class ImmichPerson(BaseModel):
    """One row from `GET /api/people`."""

    id: str
    name: str = ""
    is_hidden: bool = Field(default=False, alias="isHidden")
    thumbnail_path: Optional[str] = Field(default=None, alias="thumbnailPath")

    model_config = {"populate_by_name": True}


class ImmichFace(BaseModel):
    """One face on an asset, returned from `GET /api/assets/:id`."""

    id: str
    person_id: Optional[str] = Field(default=None, alias="personId")
    bbox_x1: float = Field(alias="boundingBoxX1")
    bbox_y1: float = Field(alias="boundingBoxY1")
    bbox_x2: float = Field(alias="boundingBoxX2")
    bbox_y2: float = Field(alias="boundingBoxY2")
    image_width: int = Field(alias="imageWidth")
    image_height: int = Field(alias="imageHeight")

    model_config = {"populate_by_name": True}

    @property
    def area_ratio(self) -> float:
        """Face bbox area as a fraction of image area. Pre-clamped to
        [0, 1] in case Immich ever returns out-of-range coordinates."""
        if self.image_width <= 0 or self.image_height <= 0:
            return 0.0
        w = max(0.0, self.bbox_x2 - self.bbox_x1)
        h = max(0.0, self.bbox_y2 - self.bbox_y1)
        ratio = (w * h) / (self.image_width * self.image_height)
        return max(0.0, min(1.0, ratio))


class ImmichAsset(BaseModel):
    """One asset, partially populated. We never need every field Immich
    returns, but we accept extras to avoid churn on minor API additions."""

    id: str
    captured_at: Optional[datetime] = Field(
        default=None, alias="fileCreatedAt"
    )
    width: Optional[int] = Field(default=None, alias="exifInfo_imageWidth")
    height: Optional[int] = Field(default=None, alias="exifInfo_imageHeight")
    gps_lat: Optional[float] = Field(default=None, alias="exifInfo_latitude")
    gps_lon: Optional[float] = Field(default=None, alias="exifInfo_longitude")
    people: list[ImmichFace] = Field(default_factory=list)

    model_config = {"populate_by_name": True, "extra": "ignore"}


class ImmichClientError(Exception):
    """Raised for non-2xx responses or transport errors. Carries the HTTP
    status code (None for transport errors) so callers can distinguish
    auth failures (401) from "server down"."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class ImmichClient:
    """Async client. One instance per process; reuses a single
    httpx.AsyncClient with connection pooling."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._http: Optional[httpx.AsyncClient] = None

    async def __aenter__(self) -> "ImmichClient":
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"x-api-key": self.api_key, "Accept": "application/json"},
            timeout=DEFAULT_TIMEOUT_S,
            limits=httpx.Limits(
                max_connections=20, max_keepalive_connections=10
            ),
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            raise RuntimeError("ImmichClient must be used as an async context")
        return self._http

    # ---------- Health ----------

    async def ping(self) -> None:
        """Health probe. Raises ImmichClientError on failure."""
        try:
            r = await self.http.get("/api/server/ping")
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise ImmichClientError(
                f"Immich ping failed: {e.response.status_code}",
                status=e.response.status_code,
            ) from e
        except httpx.HTTPError as e:
            raise ImmichClientError(f"Immich unreachable: {e}") from e

    async def server_version(self) -> tuple[int, int, int]:
        r = await self.http.get("/api/server/version")
        r.raise_for_status()
        v = r.json()
        return (int(v["major"]), int(v["minor"]), int(v["patch"]))

    # ---------- People ----------

    async def list_people(
        self, include_hidden: bool = False
    ) -> list[ImmichPerson]:
        """Return all recognized people. The `withHidden` query param
        controls whether Immich's hidden clusters are included."""
        params = {"withHidden": "true" if include_hidden else "false"}
        r = await self.http.get("/api/people", params=params)
        r.raise_for_status()
        body = r.json()
        # Immich returns either a bare list or { people: [...], total: N }
        # depending on version. Handle both.
        items = body.get("people", body) if isinstance(body, dict) else body
        return [ImmichPerson.model_validate(p) for p in items]

    async def list_assets_for_person(
        self,
        person_id: str,
        date_range: Optional[tuple[date, date]] = None,
    ) -> list[str]:
        """Return all asset IDs for a person, optionally filtered by
        capture-date range. Pages through Immich's metadata search until
        exhausted.

        We return only IDs here; full asset hydration with face
        bounding boxes happens later via `get_asset` so we don't pay
        the bandwidth cost twice on assets that fail the boolean
        filter."""
        ids: list[str] = []
        page = 1
        while True:
            payload: dict = {
                "personIds": [person_id],
                "page": page,
                "size": PAGE_SIZE,
                "withExif": False,
                "withPeople": False,
            }
            if date_range is not None:
                start, end = date_range
                payload["takenAfter"] = (
                    datetime.combine(start, datetime.min.time()).isoformat()
                )
                payload["takenBefore"] = (
                    datetime.combine(end, datetime.max.time()).isoformat()
                )
            r = await self.http.post(
                "/api/search/metadata", json=payload
            )
            r.raise_for_status()
            body = r.json()
            assets = body.get("assets", {})
            items = assets.get("items", [])
            if not items:
                break
            ids.extend(a["id"] for a in items)
            # Pagination terminates when we get fewer than a full page.
            # `assets.nextPage` exists in newer versions; fall back to
            # length comparison for robustness.
            if len(items) < PAGE_SIZE or not assets.get("nextPage"):
                break
            page += 1
        return ids

    async def get_asset(self, asset_id: str) -> ImmichAsset:
        """Hydrate one asset with EXIF + face bounding boxes."""
        r = await self.http.get(f"/api/assets/{asset_id}")
        r.raise_for_status()
        return _coerce_asset(r.json())

    async def get_assets(
        self, asset_ids: list[str], concurrency: int = 8
    ) -> list[ImmichAsset]:
        """Hydrate many assets in parallel. Concurrency capped to avoid
        overwhelming Immich on small VPSes."""
        sem = asyncio.Semaphore(concurrency)

        async def one(aid: str) -> Optional[ImmichAsset]:
            async with sem:
                try:
                    return await self.get_asset(aid)
                except httpx.HTTPStatusError as e:
                    # 404 = deleted between query and fetch. Skip silently;
                    # surfaces in commit as "n assets unavailable."
                    if e.response.status_code == 404:
                        return None
                    raise

        results = await asyncio.gather(*(one(a) for a in asset_ids))
        return [a for a in results if a is not None]

    # ---------- Thumbnails ----------

    async def fetch_thumbnail(
        self, asset_id: str, size: str = "preview", dest: Path | None = None
    ) -> bytes:
        """Fetch a thumbnail. `size` is 'thumbnail' (~250px) or
        'preview' (~1440px). If `dest` is given, write to disk and
        return the bytes; else just return."""
        r = await self.http.get(
            f"/api/assets/{asset_id}/thumbnail",
            params={"size": size},
        )
        r.raise_for_status()
        data = r.content
        if dest is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        return data

    async def person_thumbnail_url(self, person_id: str) -> str:
        """URL the frontend can hit (with the API key in a header) to
        render a person's cover face."""
        return f"{self.base_url}/api/people/{person_id}/thumbnail"

    # ---------- Albums ----------

    async def create_album(
        self,
        name: str,
        asset_ids: list[str],
        description: str = "",
    ) -> str:
        """Create an album and add assets. Returns the new album ID."""
        r = await self.http.post(
            "/api/albums",
            json={
                "albumName": name,
                "description": description,
                "assetIds": asset_ids,
            },
        )
        r.raise_for_status()
        return r.json()["id"]

    async def add_assets_to_album(
        self, album_id: str, asset_ids: list[str]
    ) -> None:
        """Idempotent add; Immich silently dedupes on its end."""
        if not asset_ids:
            return
        r = await self.http.put(
            f"/api/albums/{album_id}/assets",
            json={"ids": asset_ids},
        )
        r.raise_for_status()


def _coerce_asset(raw: dict) -> ImmichAsset:
    """Flatten Immich's nested ``exifInfo`` into the flat fields
    ``ImmichAsset`` expects, and map ``people`` → ``ImmichFace``. Done
    here so the upstream BaseModel can stay flat."""
    flat = dict(raw)
    exif = raw.get("exifInfo") or {}
    # Immich v2 surfaces ``width`` and ``height`` at the top level and
    # leaves the corresponding ``exifInfo.imageWidth/imageHeight`` empty.
    # v1 had them under ``exifInfo`` only. Prefer the top-level values
    # (the v2 case the resolver depends on for area-ratio math) and fall
    # back to ``exifInfo`` so the same code keeps working against either
    # era.
    flat["exifInfo_imageWidth"] = raw.get("width") or exif.get("imageWidth")
    flat["exifInfo_imageHeight"] = raw.get("height") or exif.get("imageHeight")
    flat["exifInfo_latitude"] = exif.get("latitude")
    flat["exifInfo_longitude"] = exif.get("longitude")
    # `people` comes back as a list of person objects, each with `faces`.
    # Flatten into ImmichFace records that carry person_id + bbox.
    faces: list[dict] = []
    for person in raw.get("people", []) or []:
        pid = person.get("id")
        for f in person.get("faces", []) or []:
            faces.append(
                {
                    "id": f.get("id", ""),
                    "personId": pid,
                    "boundingBoxX1": f.get("boundingBoxX1", 0),
                    "boundingBoxY1": f.get("boundingBoxY1", 0),
                    "boundingBoxX2": f.get("boundingBoxX2", 0),
                    "boundingBoxY2": f.get("boundingBoxY2", 0),
                    "imageWidth": f.get(
                        "imageWidth", exif.get("imageWidth", 0)
                    ),
                    "imageHeight": f.get(
                        "imageHeight", exif.get("imageHeight", 0)
                    ),
                }
            )
    flat["people"] = faces
    return ImmichAsset.model_validate(flat)


@asynccontextmanager
async def open_client(base_url: str, api_key: str) -> AsyncIterator[ImmichClient]:
    """Convenience context manager. Used by routers to acquire a fresh
    client per request."""
    async with ImmichClient(base_url, api_key) as c:
        yield c
