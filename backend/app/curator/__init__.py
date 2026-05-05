"""Curator package — Anthropic client, prompt builders, cost tracking.

Re-exports a few small constants used across the package and by callers
in `app/services` and `app/routers`. Larger surfaces (the client, prompt
spine) are imported directly from their modules to keep this file small.
"""
from __future__ import annotations

# Default model used when none is configured. Must match a key in
# `app.curator.cost.prices_for_model`. Stored on every `runs` row so
# re-runs use the same model.
DEFAULT_MODEL = "claude-sonnet-4-6"

# OS keychain identifiers (libsecret on Linux, Credential Manager on
# Windows). M5's keyring-backed config service uses these. Defined
# here so they're a single source of truth across config + tests.
KEYRING_SERVICE = "immich-curator"
KEYRING_ACCOUNT_ANTHROPIC = "anthropic_api_key"
KEYRING_ACCOUNT_IMMICH_KEY = "immich_api_key"
KEYRING_ACCOUNT_IMMICH_URL = "immich_url"
