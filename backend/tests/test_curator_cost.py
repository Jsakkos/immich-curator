"""Tests for the curator cost module.

Mirrors the test patterns from `docs/photosift_reference/cost.rs`
(`estimate_scales_linearly`, `sonnet_typical_cluster_call_in_expected_range`,
`haiku_is_cheaper_than_sonnet`). Adds two extra checks the Python port
needs: unknown-model fallthrough and the per-run estimate's narrative
behavior.
"""
from __future__ import annotations

from app.curator.cost import (
    actual_cost_cents_for_usage,
    estimate_cents_for_run,
    prices_for_model,
)
from app.curator.types import Usage


# ---- prices_for_model lookup ----


def test_unknown_model_falls_through_to_sonnet():
    """An unknown model name must not crash the cost calc — it falls
    through to Sonnet pricing. Otherwise a model rename in production
    panics mid-run."""
    sonnet = prices_for_model("claude-sonnet-4-6")
    unknown = prices_for_model("claude-future-model-99")
    assert sonnet == unknown


def test_model_prefix_matches_dated_releases():
    """Anthropic occasionally publishes dated point releases. Matching
    by prefix means the price table doesn't need every variant."""
    base = prices_for_model("claude-haiku-4-5")
    dated = prices_for_model("claude-haiku-4-5-20251001")
    assert base == dated


# ---- actual_cost_cents_for_usage ----


def test_empty_usage_costs_nothing():
    assert actual_cost_cents_for_usage("claude-sonnet-4-6", Usage()) == 0


def test_sonnet_typical_cluster_call_in_expected_range():
    """Calibration anchor (mirror of PhotoSift's same-named test).

    A typical Stage 2 cache-hit call: ~1500 fresh input + ~800 output +
    ~800 cached input. At Sonnet pricing this should land in the 1–3¢
    band. If this fails after a pricing update, the constants in
    cost.py need updating, not the test."""
    u = Usage(
        input_tokens=1500,
        output_tokens=800,
        cache_read_input_tokens=800,
        cache_creation_input_tokens=0,
    )
    cents = actual_cost_cents_for_usage("claude-sonnet-4-6", u)
    assert 1 <= cents <= 3, f"got {cents} cents"


def test_haiku_is_cheaper_than_sonnet():
    u = Usage(
        input_tokens=1500,
        output_tokens=800,
        cache_read_input_tokens=800,
    )
    sonnet = actual_cost_cents_for_usage("claude-sonnet-4-6", u)
    haiku = actual_cost_cents_for_usage("claude-haiku-4-5", u)
    assert haiku <= sonnet


def test_opus_is_more_expensive_than_sonnet():
    u = Usage(
        input_tokens=1500,
        output_tokens=800,
        cache_read_input_tokens=800,
    )
    sonnet = actual_cost_cents_for_usage("claude-sonnet-4-6", u)
    opus = actual_cost_cents_for_usage("claude-opus-4-7", u)
    assert opus >= sonnet * 4  # Opus input is 5x Sonnet


def test_cache_creation_costs_more_than_cache_read():
    """Cache writes are billed at 125% of input price; cache reads at
    10%. A run that's all cache writes should cost ~12.5x what an
    equivalent all-cache-reads run does."""
    write_only = Usage(cache_creation_input_tokens=10000)
    read_only = Usage(cache_read_input_tokens=10000)
    write_cents = actual_cost_cents_for_usage("claude-sonnet-4-6", write_only)
    read_cents = actual_cost_cents_for_usage("claude-sonnet-4-6", read_only)
    assert write_cents > read_cents


# ---- estimate_cents_for_run ----


def test_estimate_zero_for_empty_set():
    assert estimate_cents_for_run(0, "claude-sonnet-4-6") == 0
    assert estimate_cents_for_run(-5, "claude-sonnet-4-6") == 0


def test_estimate_scales_with_candidate_count():
    small = estimate_cents_for_run(60, "claude-sonnet-4-6")
    large = estimate_cents_for_run(600, "claude-sonnet-4-6")
    assert large > small


def test_estimate_narrative_is_more_expensive():
    without = estimate_cents_for_run(120, "claude-sonnet-4-6", narrative=False)
    with_ = estimate_cents_for_run(120, "claude-sonnet-4-6", narrative=True)
    assert with_ > without


def test_estimate_haiku_cheaper_than_sonnet():
    sonnet = estimate_cents_for_run(300, "claude-sonnet-4-6")
    haiku = estimate_cents_for_run(300, "claude-haiku-4-5")
    assert haiku < sonnet


def test_estimate_calibration_anchor_sonnet_300_assets():
    """A 300-asset run on Sonnet under the M1 recalibration: 4¢ Stage 1
    + 1¢/frame × 300 frames Stage 2 = 304¢ ($3.04). Sanity check that
    the heuristic isn't wildly off after the v0.2 recalibration; if
    the per-frame baseline shifts (e.g. Anthropic re-prices vision
    input), this test points at the constants that need updating in
    ``cost.py``."""
    cents = estimate_cents_for_run(300, "claude-sonnet-4-6")
    # 4 + 1*300 = 304
    assert cents == 304


def test_estimate_within_2x_of_actual_for_v0_1_fixture():
    """**M1 calibration regression test.**

    v0.1 acceptance run logged ~$0.60 actual for ~70 candidates on
    Sonnet 4.6. The pre-M1 estimator projected ~8¢, off by ~7×. After
    M1 recalibration the estimate must land within 2× of actual so
    the user-facing pre-Generate price is meaningful. If this fails,
    the constants in ``cost.py`` drifted; recalibrate from the
    ``call_usage`` table (``GET /runs/{id}/usage``) and update."""
    actual_cents = 60
    estimate = estimate_cents_for_run(70, "claude-sonnet-4-6")
    assert actual_cents / 2 <= estimate <= actual_cents * 2, (
        f"estimate {estimate}c not within 2x of actual {actual_cents}c — "
        "recalibrate cost.py from CallUsage telemetry"
    )
