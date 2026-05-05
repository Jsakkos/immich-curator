"""Settings router.

Endpoints:

* ``GET    /api/v1/config``               — credential presence + source
* ``POST   /api/v1/config/anthropic``     — store Anthropic API key
* ``POST   /api/v1/config/immich``        — store Immich URL + API key
* ``POST   /api/v1/config/test``          — round-trip both APIs
* ``GET    /api/v1/config/disclosure``    — most recent rendered prompt

Writes always target the OS keyring. On a headless deploy
(``NoKeyringError``) the POSTs surface a 503 with a clear message —
the user is expected to set credentials via the homelab's ``.env``
file in that shape. See ``docs/DECISIONS.md`` D12.

The disclosure endpoint reads ``prompt_log`` so the settings page can
render the SPEC §13 "what gets sent to Anthropic" panel with the
actual rendered prompt (post ``PersonLabelMap`` substitution).
"""
from __future__ import annotations

from typing import Annotated, Any

import keyring.errors
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.curator import DEFAULT_MODEL
from app.curator.anthropic_client import (
    AnthropicAPIError,
    AnthropicAuthError,
    AnthropicCuratorClient,
)
from app.models.runs import PromptLog
from app.services import config as config_svc
from app.services.db import get_session
from app.services.immich import ImmichClient, ImmichClientError

router = APIRouter(prefix="/api/v1/config", tags=["config"])


# ---------------------------------------------------------------------------
# Wire types
# ---------------------------------------------------------------------------


class ConfigStatus(BaseModel):
    immich_url: str
    immich_key_present: bool
    anthropic_key_present: bool
    source: str  # "keyring" | "env"


class AnthropicConfigRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=300)


class ImmichConfigRequest(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    api_key: str = Field(min_length=1, max_length=300)


class SideResult(BaseModel):
    ok: bool
    error: str | None = None


class ImmichSideResult(SideResult):
    version: str | None = None


class TestConnectionResponse(BaseModel):
    anthropic: SideResult
    immich: ImmichSideResult


class PromptDisclosure(BaseModel):
    """SPEC §13 auditability bar — most recent prompt, post-PersonLabelMap.

    ``available`` is False before any run has produced a PromptLog row,
    in which case the UI renders an explanatory placeholder rather than
    an empty box.
    """

    available: bool
    stage: str | None
    prompt_version: int | None
    system_text: str | None
    user_text_preview: str | None
    created_at: str | None


_NO_KEYRING_MSG = (
    "This deployment has no OS keyring (typical for Docker). "
    "Set credentials via the .env file and restart the container."
)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("", response_model=ConfigStatus)
async def get_config() -> ConfigStatus:
    return ConfigStatus(**config_svc.credential_status())  # type: ignore[arg-type]


@router.post("/anthropic", status_code=204)
async def set_anthropic(body: AnthropicConfigRequest) -> None:
    try:
        config_svc.set_anthropic_key(body.api_key)
    except keyring.errors.NoKeyringError:
        raise HTTPException(status_code=503, detail=_NO_KEYRING_MSG)


@router.post("/immich", status_code=204)
async def set_immich(body: ImmichConfigRequest) -> None:
    try:
        config_svc.set_immich_credentials(body.url, body.api_key)
    except keyring.errors.NoKeyringError:
        raise HTTPException(status_code=503, detail=_NO_KEYRING_MSG)


@router.post("/test", response_model=TestConnectionResponse)
async def test_connection() -> TestConnectionResponse:
    """Probe both APIs with whatever credentials are currently active
    (keyring or env). Returns per-side status so the UI can badge
    each independently — a good Anthropic key with a bad Immich URL
    shouldn't read as "everything is broken"."""
    url, immich_key = config_svc.get_immich_credentials()
    anthropic_key = config_svc.get_anthropic_key()

    anthropic = await _probe_anthropic(anthropic_key)
    immich = await _probe_immich(url, immich_key)
    return TestConnectionResponse(anthropic=anthropic, immich=immich)


@router.get("/disclosure", response_model=PromptDisclosure)
async def get_prompt_disclosure(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PromptDisclosure:
    row = (
        await session.execute(
            select(PromptLog).order_by(PromptLog.created_at.desc()).limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return PromptDisclosure(
            available=False,
            stage=None,
            prompt_version=None,
            system_text=None,
            user_text_preview=None,
            created_at=None,
        )
    return PromptDisclosure(
        available=True,
        stage=row.stage,
        prompt_version=row.prompt_version,
        system_text=row.system_text,
        user_text_preview=row.user_text_preview,
        created_at=row.created_at.isoformat(),
    )


# ---------------------------------------------------------------------------
# Probe helpers
# ---------------------------------------------------------------------------


async def _probe_anthropic(anthropic_key: str) -> SideResult:
    """Reuse ``AnthropicCuratorClient.test_connection()`` from M2 —
    that's a single-token probe that distinguishes 401 from
    network/5xx. Anything beyond auth failures gets surfaced verbatim
    so the user sees what to fix."""
    if not anthropic_key:
        return SideResult(ok=False, error="no Anthropic key configured")
    try:
        async with AnthropicCuratorClient(anthropic_key, DEFAULT_MODEL) as client:
            await client.test_connection()
        return SideResult(ok=True)
    except AnthropicAuthError:
        return SideResult(ok=False, error="401 — Anthropic rejected the key")
    except AnthropicAPIError as e:
        return SideResult(ok=False, error=str(e) or type(e).__name__)
    except Exception as e:  # pragma: no cover — defensive
        return SideResult(ok=False, error=f"{type(e).__name__}: {e}")


async def _probe_immich(url: str, immich_key: str) -> ImmichSideResult:
    """``ping`` + ``server_version`` — the version readout is useful
    feedback that the user pasted a working URL, not just an
    auth-passing one."""
    if not immich_key or not url:
        return ImmichSideResult(ok=False, error="no Immich URL/key configured")
    try:
        async with ImmichClient(url, immich_key) as immich:
            await immich.ping()
            v = await immich.server_version()
        return ImmichSideResult(
            ok=True, version=".".join(str(x) for x in v)
        )
    except ImmichClientError as e:
        if e.status == 401:
            return ImmichSideResult(
                ok=False, error="401 — Immich rejected the key"
            )
        return ImmichSideResult(ok=False, error=str(e))
    except Exception as e:  # pragma: no cover — defensive
        return ImmichSideResult(ok=False, error=f"{type(e).__name__}: {e}")
