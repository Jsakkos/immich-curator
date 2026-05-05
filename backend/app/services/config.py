"""Config service — Immich + Anthropic credentials.

Real implementation reads from the OS keyring (libsecret on Linux) with
a `.env` fallback for headless deploys. This stub is enough for the
router to import; replaced before v0.1 ships.
"""
from __future__ import annotations

import os
from functools import lru_cache


@lru_cache
def get_immich_credentials() -> tuple[str, str]:
    """Returns (base_url, api_key)."""
    url = os.environ.get("IMMICH_URL", "http://localhost:2283")
    key = os.environ.get("IMMICH_API_KEY", "")
    return (url, key)


@lru_cache
def get_anthropic_key() -> str:
    return os.environ.get("ANTHROPIC_API_KEY", "")
