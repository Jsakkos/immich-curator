"""Tests for the Immich client coercion + transport adapters.

Focus on response-shape coverage for the v1→v2 path migration. The
bulk of the client surface is exercised through higher-level tests
(``test_people_resolver.py`` mocks the client; ``test_assets_proxy.py``
covers the proxy router) — this file fills the small remaining gap
where v2's response shape differs from v1's in ways that broke real
runs (M5c on-server smoke, 2026-05-05).
"""
from __future__ import annotations

from app.services.immich import _coerce_asset


def test_coerce_asset_reads_top_level_width_height_in_v2():
    """Immich v2 surfaces ``width``/``height`` at the top level of the
    asset response and leaves ``exifInfo.imageWidth/imageHeight`` empty.
    Verified against v2.7.5 in the homelab smoke. The resolver bails on
    missing dimensions (``_evaluate_scope`` returns None → drops_no_target),
    so this is the single load-bearing field for candidate counting."""
    raw = {
        "id": "asset-v2",
        "fileCreatedAt": "2026-04-25T02:42:30.786Z",
        "width": 4192,
        "height": 2795,
        "exifInfo": {},  # v2 leaves this empty by default
        "people": [],
    }
    asset = _coerce_asset(raw)
    assert asset.width == 4192
    assert asset.height == 2795


def test_coerce_asset_falls_back_to_exif_info_in_v1():
    """Backwards compat — older Immich servers (v1.x) populated only
    ``exifInfo.imageWidth/imageHeight``. The v2 fix must not regress
    that path."""
    raw = {
        "id": "asset-v1",
        "fileCreatedAt": "2026-04-25T02:42:30.786Z",
        "exifInfo": {"imageWidth": 3000, "imageHeight": 2000},
        "people": [],
    }
    asset = _coerce_asset(raw)
    assert asset.width == 3000
    assert asset.height == 2000


def test_coerce_asset_prefers_top_level_when_both_present():
    """If both surfaces exist (a transitional Immich server) the
    top-level value wins — that's the canonical v2 location and the
    one we'd want to track when calibration drifts."""
    raw = {
        "id": "asset-mixed",
        "fileCreatedAt": "2026-04-25T02:42:30.786Z",
        "width": 4000,
        "height": 3000,
        "exifInfo": {"imageWidth": 9999, "imageHeight": 8888},
        "people": [],
    }
    asset = _coerce_asset(raw)
    assert asset.width == 4000
    assert asset.height == 3000


def test_coerce_asset_extracts_face_bboxes_from_v2_people_field():
    """v2's ``people`` field shape (verified against v2.7.5) — list of
    person objects each with a ``faces`` array carrying boundingBox*
    coordinates and per-face ``imageWidth``/``imageHeight``. Same shape
    as v1; this test guards against future drift."""
    raw = {
        "id": "asset-faces",
        "fileCreatedAt": "2026-04-25T02:42:30.786Z",
        "width": 2160,
        "height": 1440,
        "exifInfo": {},
        "people": [
            {
                "id": "person-A",
                "name": "Ruth Hargreaves",
                "faces": [
                    {
                        "id": "face-1",
                        "boundingBoxX1": 1141,
                        "boundingBoxY1": 448,
                        "boundingBoxX2": 1580,
                        "boundingBoxY2": 1013,
                        "imageWidth": 2160,
                        "imageHeight": 1440,
                    }
                ],
            }
        ],
    }
    asset = _coerce_asset(raw)
    assert len(asset.people) == 1
    f = asset.people[0]
    assert f.person_id == "person-A"
    # Spot-check area ratio: 439×565 face on 2160×1440 frame ≈ 0.080.
    assert 0.07 < f.area_ratio < 0.09


def test_coerce_asset_handles_no_gps_gracefully():
    """v2's empty ``exifInfo`` means GPS may also be absent on assets
    that historically had it. The resolver and partitioner both tolerate
    None GPS, so we just need to not crash on the missing-key path."""
    raw = {
        "id": "asset-no-gps",
        "fileCreatedAt": "2026-04-25T02:42:30.786Z",
        "width": 1000,
        "height": 800,
        "exifInfo": {},
        "people": [],
    }
    asset = _coerce_asset(raw)
    assert asset.gps_lat is None
    assert asset.gps_lon is None
