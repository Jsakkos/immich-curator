"""Anthropic per-call cost computation and per-run cost estimation.

Port of `docs/photosift_reference/cost.rs`. Two functions:

  - `actual_cost_cents_for_usage(model, usage)` — exact cost of one API
    call from the Usage block returned by Anthropic. Used to accumulate
    `runs.cost_cents` after each call (M3a's cost_tracker).

  - `estimate_cents_for_run(candidate_count, model, narrative)` —
    pre-flight estimate. Used in the picker UI to surface "this run
    will cost ≈ X¢" before the user clicks Generate.

Pricing is stored as integer micro-USD per million tokens so all
arithmetic stays in integer-land. Floating-point would drift over
thousands of calls.

**Pricing source:** `docs/photosift_reference/cost.rs` (Anthropic
pricing page, January 2026). Re-verify against the current pricing
page before merging M2 (live calls). The fallthrough behavior
(unknown model → Sonnet pricing) means a model rename never crashes
in production; cost might be slightly off until the table updates.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from app.curator.types import Usage


@dataclass(frozen=True)
class ModelPrices:
    """All values in micro-USD per million tokens. So a $3/Mtok input
    price stores as 3_000_000."""

    input_per_mtok_micro_usd: int
    output_per_mtok_micro_usd: int
    # Ephemeral cache reads at 10% of input price. Cache writes (the
    # first call that establishes the cache) at 125% of input price.
    cache_read_per_mtok_micro_usd: int
    cache_write_per_mtok_micro_usd: int


# Source: Anthropic pricing page Jan 2026 (per PhotoSift's cost.rs).
# Re-verify before M2.
_SONNET_PRICES = ModelPrices(
    input_per_mtok_micro_usd=3_000_000,
    output_per_mtok_micro_usd=15_000_000,
    cache_read_per_mtok_micro_usd=300_000,
    cache_write_per_mtok_micro_usd=3_750_000,
)

_HAIKU_PRICES = ModelPrices(
    input_per_mtok_micro_usd=1_000_000,
    output_per_mtok_micro_usd=5_000_000,
    cache_read_per_mtok_micro_usd=100_000,
    cache_write_per_mtok_micro_usd=1_250_000,
)

_OPUS_PRICES = ModelPrices(
    input_per_mtok_micro_usd=15_000_000,
    output_per_mtok_micro_usd=75_000_000,
    cache_read_per_mtok_micro_usd=1_500_000,
    cache_write_per_mtok_micro_usd=18_750_000,
)


def prices_for_model(model: str) -> ModelPrices:
    """Look up a model's price table. Unknown models fall through to
    Sonnet — a model rename in production should never crash; cost
    estimates may be slightly off until the table is updated."""
    # Match prefix so future point releases (claude-sonnet-4-6-20250115
    # etc.) still resolve correctly.
    if model.startswith("claude-haiku-4-5"):
        return _HAIKU_PRICES
    if model.startswith("claude-opus-4-7"):
        return _OPUS_PRICES
    # Sonnet 4-6 is the default; unknown models also land here.
    return _SONNET_PRICES


def actual_cost_cents_for_usage(model: str, usage: Usage) -> int:
    """Compute the exact cost in cents for one API call.

    Mirrors `docs/photosift_reference/cost.rs:63-72` integer math
    formula. Rounds to the nearest cent (the `+ 5_000` term is the
    rounding offset since 10_000 micro-USD = 1 cent)."""
    p = prices_for_model(model)
    micro_usd = (
        usage.input_tokens * p.input_per_mtok_micro_usd // 1_000_000
        + usage.output_tokens * p.output_per_mtok_micro_usd // 1_000_000
        + usage.cache_read_input_tokens
        * p.cache_read_per_mtok_micro_usd
        // 1_000_000
        + usage.cache_creation_input_tokens
        * p.cache_write_per_mtok_micro_usd
        // 1_000_000
    )
    # micro_usd / 10_000 = cents. +5_000 rounds to nearest cent.
    return (micro_usd + 5_000) // 10_000


# Per-stage cost anchors, calibrated for Sonnet 4.6 at Jan 2026 pricing.
# These are the "approx cents per call" values from `SPEC.md` §7.4.
# Refine empirically once we have ≥10 real-run data points.
_STAGE1_BASE_CENTS_SONNET = 4  # one call per run; thumbs + brief
_STAGE2_BASE_CENTS_SONNET = 2  # one call per sub-event with cache hit
_STAGE3_NARRATIVE_BASE_CENTS_SONNET = 8  # one call per narrative run

# Roughly one Stage 2 call per 60 candidate assets, given the
# partitioner's targeting (sub-events of 30–80 assets, with the Stage 2
# frame cap chunking large ones).
_ASSETS_PER_STAGE2_CALL = 60


def estimate_cents_for_run(
    candidate_count: int, model: str, narrative: bool = False
) -> int:
    """Pre-flight cost estimate in cents.

    Combines the SPEC §7.4 heuristic (4¢ Stage 1 + 2¢ × ceil(N/60) Stage 2
    + 8¢ narrative) with the model's price ratio vs. Sonnet so Haiku
    runs estimate cheaper and Opus runs estimate more expensive.

    Coarse on purpose. The exact cost is computed per-call via
    `actual_cost_cents_for_usage`; this estimate exists to surface a
    pre-Generate price tag and to gate runs that would obviously blow
    the per-run ceiling."""
    if candidate_count <= 0:
        return 0
    # Sonnet baseline.
    stage2_calls = math.ceil(candidate_count / _ASSETS_PER_STAGE2_CALL)
    sonnet_cents = (
        _STAGE1_BASE_CENTS_SONNET
        + _STAGE2_BASE_CENTS_SONNET * stage2_calls
        + (_STAGE3_NARRATIVE_BASE_CENTS_SONNET if narrative else 0)
    )
    # Scale by input-price ratio. Reasonable proxy: input is the
    # dominant cost component for Stage 2 (where most of the spend is)
    # given prompt caching halves output dominance.
    target = prices_for_model(model)
    scale_num = target.input_per_mtok_micro_usd
    scale_den = _SONNET_PRICES.input_per_mtok_micro_usd
    # Round up so we don't under-estimate; users prefer an overestimate
    # they can absorb to a surprise that breaks the ceiling.
    return math.ceil(sonnet_cents * scale_num / scale_den)


def stage2_estimate_cents(model: str) -> int:
    """Per-call Stage 2 cost estimate. Used by the M3b mid-run halt
    check (`cost_tracker.check_ceiling`). Reuses the SPEC §7.4 anchor
    of 2¢ per cached Stage 2 call on Sonnet, scaled by the model's
    input-price ratio so Haiku checks cheaper and Opus checks more
    expensive.

    Round up — same rationale as `estimate_cents_for_run`: a slightly
    pessimistic budget check is preferable to one that lets a run
    overshoot."""
    target = prices_for_model(model)
    return math.ceil(
        _STAGE2_BASE_CENTS_SONNET
        * target.input_per_mtok_micro_usd
        / _SONNET_PRICES.input_per_mtok_micro_usd
    )
