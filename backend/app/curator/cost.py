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


# Per-stage cost anchors, calibrated against the v0.1 acceptance run
# (~$0.60 actual for ~70 photos / 2 sub-events on Sonnet 4.6).
#
# **Why we moved off the SPEC §7.4 numbers:** the original heuristic
# (4¢ Stage 1 + 2¢ × ceil(N/60) Stage 2) under-projected by ~7× at v0.1
# ship. Image-input tokens dominate Stage 2 cost — at 1440px per frame,
# Anthropic counts each image as ~1500–2500 vision tokens, so a 30-frame
# call costs ~25–30¢ on Sonnet, not 2¢. The cached system prefix is
# small relative to per-call image input, so the cache discount on
# subsequent calls is rounding error against the dominant fresh-image
# cost. Per-frame is a cleaner unit than per-call for that reason.
#
# Re-derive these constants when CallUsage telemetry has ≥10 real-run
# data points (M1 / D15) — see `docs/PLAN_v0.2.md` §7 verification.
_STAGE1_BASE_CENTS_SONNET = 4  # one call per run, mostly low-res thumbs
_STAGE2_PER_FRAME_CENTS_SONNET = 1  # ~1¢ per Stage 2 frame on Sonnet 4.6
_STAGE3_NARRATIVE_BASE_CENTS_SONNET = 8  # one call per narrative run

# Used by the per-call ceiling check below: a sub-event in the worst
# case carries ``MAX_STAGE2_FRAMES_PER_CALL`` frames after the
# partitioner's cap. Conservative — a smaller call costs less, and we'd
# rather over-project here than let a runaway sub-event slip past.
_STAGE2_MAX_FRAMES_PER_CALL = 30


def estimate_cents_for_run(
    candidate_count: int, model: str, narrative: bool = False
) -> int:
    """Pre-flight cost estimate in cents.

    Linear in candidate count: 4¢ Stage 1 + 1¢/frame Stage 2 + 8¢
    narrative on Sonnet, scaled by the model's input-price ratio so
    Haiku estimates cheaper and Opus more expensive. Coarse on purpose
    — the exact cost is computed per-call via
    ``actual_cost_cents_for_usage``; this estimate exists to surface a
    pre-Generate price tag and to gate runs that would obviously blow
    the per-run ceiling."""
    if candidate_count <= 0:
        return 0
    sonnet_cents = (
        _STAGE1_BASE_CENTS_SONNET
        + _STAGE2_PER_FRAME_CENTS_SONNET * candidate_count
        + (_STAGE3_NARRATIVE_BASE_CENTS_SONNET if narrative else 0)
    )
    return _scale_to_model(sonnet_cents, model)


def stage2_estimate_cents(model: str) -> int:
    """Per-call Stage 2 cost estimate. Used by the M3b mid-run ceiling
    check (``cost_tracker.check_ceiling``).

    Conservatively assumes a max-size sub-event: a Stage 2 call after
    the partitioner's cap carries ≤ ``_STAGE2_MAX_FRAMES_PER_CALL``
    frames, so the worst-case per-call cost is that many × the per-
    frame baseline. Smaller sub-events cost less; over-projecting here
    is the right failure mode for a budget guard."""
    sonnet_cents = _STAGE2_PER_FRAME_CENTS_SONNET * _STAGE2_MAX_FRAMES_PER_CALL
    return _scale_to_model(sonnet_cents, model)


def _scale_to_model(sonnet_cents: int, model: str) -> int:
    """Scale a Sonnet-baseline cents figure to ``model`` via input-price
    ratio. Round up — users prefer a slightly pessimistic estimate to a
    surprise overshoot."""
    target = prices_for_model(model)
    return math.ceil(
        sonnet_cents
        * target.input_per_mtok_micro_usd
        / _SONNET_PRICES.input_per_mtok_micro_usd
    )
