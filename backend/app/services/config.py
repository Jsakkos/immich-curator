"""Credential storage. Reads keyring-first, env-fallback. Writes
keyring-only.

Local dev (Windows Credential Manager, Linux libsecret) gets the
convenience of UI write-through; headless Docker (no dbus, no
keyring backend) falls through cleanly to the env vars set in the
homelab's ``.env`` file. The two paths share a getter signature so
the six FastAPI ``Depends()`` call sites don't change.

See ``docs/DECISIONS.md`` D12.
"""
from __future__ import annotations

import os
from typing import Final

import keyring
import keyring.errors

from app.curator import (
    KEYRING_ACCOUNT_ANTHROPIC,
    KEYRING_ACCOUNT_IMMICH_KEY,
    KEYRING_ACCOUNT_IMMICH_URL,
    KEYRING_SERVICE,
)

# Mirrors the prior stub. Keeps the dev-mode default consistent with
# Immich's own out-of-the-box port.
_DEFAULT_IMMICH_URL: Final = "http://localhost:2283"


def _get(account: str, env_var: str, default: str = "") -> str:
    """Read keyring; on ``NoKeyringError`` (Docker without a backend)
    fall back to env. Returns ``default`` for both missing-key and
    missing-backend cases so callers don't need to handle the
    distinction."""
    try:
        v = keyring.get_password(KEYRING_SERVICE, account)
        if v:
            return v
    except keyring.errors.NoKeyringError:
        pass
    return os.environ.get(env_var, default)


def get_immich_credentials() -> tuple[str, str]:
    """Returns ``(base_url, api_key)``. Stable signature — every
    existing ``Depends(get_immich_credentials)`` call site keeps
    working without edits."""
    url = _get(KEYRING_ACCOUNT_IMMICH_URL, "IMMICH_URL", _DEFAULT_IMMICH_URL)
    key = _get(KEYRING_ACCOUNT_IMMICH_KEY, "IMMICH_API_KEY", "")
    return (url, key)


def get_anthropic_key() -> str:
    return _get(KEYRING_ACCOUNT_ANTHROPIC, "ANTHROPIC_API_KEY", "")


def set_anthropic_key(key: str) -> None:
    """Writes always go to keyring. Raises ``NoKeyringError`` on
    headless deploys; the router translates that into a 503 with a
    "set via .env" hint rather than letting the user see a generic
    500."""
    keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT_ANTHROPIC, key)


def set_immich_credentials(url: str, key: str) -> None:
    keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT_IMMICH_URL, url)
    keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT_IMMICH_KEY, key)


def credential_status() -> dict[str, object]:
    """For ``GET /config``. Never returns secret bodies — the URL is
    safe (it's the Immich hostname, not a key) but the API keys
    surface only as presence-bools. ``source`` lets the UI badge
    "managed via .env" when the deployment can't accept writes."""
    url, immich_key = get_immich_credentials()
    anthropic_key = get_anthropic_key()
    return {
        "immich_url": url,
        "immich_key_present": bool(immich_key),
        "anthropic_key_present": bool(anthropic_key),
        "source": _detect_source(),
    }


def _detect_source() -> str:
    """``"keyring"`` if the OS keyring is reachable, else ``"env"``.
    Probed by attempting a get on a sentinel name — if no backend is
    installed, ``keyring`` raises ``NoKeyringError``."""
    try:
        keyring.get_password(KEYRING_SERVICE, "_probe")
        return "keyring"
    except keyring.errors.NoKeyringError:
        return "env"
