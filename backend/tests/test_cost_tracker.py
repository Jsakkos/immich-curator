"""Tests for the per-run cost accumulator.

Verifies that ``record_call`` round-trips a ``Usage`` into actual
cents (via ``cost.actual_cost_cents_for_usage``) and that the
``UPDATE … SET cost_cents = cost_cents + ?`` semantics compose across
multiple calls without a read-modify-write race.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.curator.types import Usage
from app.models.runs import CallUsage, Run
from app.services.cost_tracker import (
    CostCeilingExceeded,
    check_ceiling,
    record_call,
)


async def _seed_run(session: AsyncSession, model: str = "claude-sonnet-4-6") -> int:
    run = Run(
        mode="people",
        spec_json="{}",
        narrative=False,
        model=model,
        prompt_version=2,
        status="pending",
    )
    session.add(run)
    await session.flush()
    return run.id  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_record_call_accumulates_cents(session: AsyncSession):
    run_id = await _seed_run(session)
    # 1k input + 1k output Sonnet = 0.003 + 0.015 = 0.018 USD = ~2 cents
    # but the rounding-to-cents formula may give 1 or 2.
    usage_a = Usage(input_tokens=1000, output_tokens=1000)
    cents_a = await record_call(
        session, run_id, "claude-sonnet-4-6", usage_a, stage="stage1"
    )
    assert cents_a >= 1

    usage_b = Usage(input_tokens=2000, output_tokens=500)
    cents_b = await record_call(
        session, run_id, "claude-sonnet-4-6", usage_b, stage="stage2"
    )
    assert cents_b >= 1

    # Reload the row and check the persisted total.
    await session.commit()
    run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert run.cost_cents == cents_a + cents_b


@pytest.mark.asyncio
async def test_record_call_zero_usage_is_noop(session: AsyncSession):
    run_id = await _seed_run(session)
    usage = Usage()  # all zero
    cents = await record_call(
        session, run_id, "claude-sonnet-4-6", usage, stage="stage1"
    )
    assert cents == 0
    await session.commit()
    run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert run.cost_cents == 0


@pytest.mark.asyncio
async def test_record_call_unknown_model_falls_through_to_sonnet(
    session: AsyncSession,
):
    """Plays nicely with the cost.py prefix-matching fallthrough — an
    unrecognized model still produces a cents number, doesn't blow up."""
    run_id = await _seed_run(session, model="some-unreleased-model")
    usage = Usage(input_tokens=1000, output_tokens=1000)
    cents = await record_call(
        session, run_id, "some-unreleased-model", usage, stage="stage1"
    )
    # We don't assert exact cents — just that the call computed a
    # non-negative result rather than raising on the unknown model.
    assert cents >= 0


# ---- CallUsage persistence (M1 / D15) ----


@pytest.mark.asyncio
async def test_record_call_persists_call_usage(session: AsyncSession):
    """Each ``record_call`` writes a ``CallUsage`` row with the same
    ``cost_cents`` it added to ``Run.cost_cents``. Sum of per-row
    ``cost_cents`` must equal ``Run.cost_cents`` exactly — the M1
    invariant that powers the calibration feedback loop."""
    run_id = await _seed_run(session)
    usage_a = Usage(input_tokens=1000, output_tokens=1000)
    cents_a = await record_call(
        session, run_id, "claude-sonnet-4-6", usage_a, stage="stage1"
    )
    usage_b = Usage(
        input_tokens=2000,
        output_tokens=500,
        cache_read_input_tokens=800,
    )
    cents_b = await record_call(
        session, run_id, "claude-sonnet-4-6", usage_b, stage="stage2"
    )
    await session.commit()

    rows = list(
        (
            await session.execute(
                select(CallUsage)
                .where(CallUsage.run_id == run_id)
                .order_by(CallUsage.created_at, CallUsage.id)
            )
        ).scalars()
    )
    assert len(rows) == 2
    assert rows[0].stage == "stage1"
    assert rows[0].sub_event_id is None
    assert rows[0].input_tokens == 1000
    assert rows[0].output_tokens == 1000
    assert rows[0].cost_cents == cents_a
    assert rows[1].stage == "stage2"
    assert rows[1].input_tokens == 2000
    assert rows[1].cache_read_input_tokens == 800
    assert rows[1].cost_cents == cents_b

    # Aggregate equals sum of rows.
    run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert run.cost_cents == cents_a + cents_b
    assert run.cost_cents == sum(r.cost_cents for r in rows)


@pytest.mark.asyncio
async def test_record_call_writes_row_when_tokens_present_even_if_zero_cents(
    session: AsyncSession,
):
    """Calibration cares about token counts as much as cents. A call
    with non-zero tokens but cents that round to 0 still produces a
    telemetry row — otherwise tiny calls disappear from the calibration
    dataset and the heuristic stays uncalibrated for short prompts."""
    run_id = await _seed_run(session)
    # 1 token at 3 USD/Mtok = 3 micro_USD = 0.0003¢ → rounds to 0¢.
    usage = Usage(input_tokens=1)
    cents = await record_call(
        session, run_id, "claude-sonnet-4-6", usage, stage="stage1"
    )
    assert cents == 0
    await session.commit()

    rows = list(
        (
            await session.execute(
                select(CallUsage).where(CallUsage.run_id == run_id)
            )
        ).scalars()
    )
    assert len(rows) == 1
    assert rows[0].input_tokens == 1
    assert rows[0].cost_cents == 0


@pytest.mark.asyncio
async def test_record_call_fully_zero_usage_writes_no_row(
    session: AsyncSession,
):
    """A fully-empty Usage (no tokens at all) is the test-fixture shape;
    it should remain a no-op so test seeds don't pollute telemetry."""
    run_id = await _seed_run(session)
    usage = Usage()
    await record_call(
        session, run_id, "claude-sonnet-4-6", usage, stage="stage1"
    )
    await session.commit()

    rows = list(
        (
            await session.execute(
                select(CallUsage).where(CallUsage.run_id == run_id)
            )
        ).scalars()
    )
    assert rows == []


# ---- check_ceiling (M3b) ----


async def _seed_run_with_cost(
    session: AsyncSession,
    *,
    cost_cents: int,
    cost_ceiling_cents: int,
) -> int:
    """Seed a Run with explicit cost + ceiling for ceiling-check tests."""
    run = Run(
        mode="people",
        spec_json="{}",
        narrative=False,
        model="claude-sonnet-4-6",
        prompt_version=2,
        status="running",
        cost_cents=cost_cents,
        cost_ceiling_cents=cost_ceiling_cents,
    )
    session.add(run)
    await session.flush()
    await session.commit()
    return run.id  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_check_ceiling_passes_under_budget(session: AsyncSession):
    """current=50, projected=100, ceiling=200 → no raise (150 < 200)."""
    run_id = await _seed_run_with_cost(
        session, cost_cents=50, cost_ceiling_cents=200
    )
    # Should not raise.
    await check_ceiling(session, run_id, projected_remaining_cents=100)


@pytest.mark.asyncio
async def test_check_ceiling_raises_when_projected_exceeds(
    session: AsyncSession,
):
    """current=150, projected=100, ceiling=200 → raise (250 > 200)."""
    run_id = await _seed_run_with_cost(
        session, cost_cents=150, cost_ceiling_cents=200
    )
    with pytest.raises(CostCeilingExceeded) as exc_info:
        await check_ceiling(session, run_id, projected_remaining_cents=100)
    e = exc_info.value
    assert e.current == 150
    assert e.projected == 100
    assert e.ceiling == 200
    # Error message includes all three for the _fail_run write.
    assert "150" in str(e)
    assert "100" in str(e)
    assert "200" in str(e)


@pytest.mark.asyncio
async def test_check_ceiling_uses_runs_persisted_ceiling(
    session: AsyncSession,
):
    """Two runs with different ceilings are gated independently —
    confirms check_ceiling reads `Run.cost_ceiling_cents`, not a
    constant."""
    tight_id = await _seed_run_with_cost(
        session, cost_cents=0, cost_ceiling_cents=10
    )
    loose_id = await _seed_run_with_cost(
        session, cost_cents=0, cost_ceiling_cents=1000
    )
    # 50 cents projected: violates tight, fits loose.
    with pytest.raises(CostCeilingExceeded):
        await check_ceiling(session, tight_id, projected_remaining_cents=50)
    await check_ceiling(session, loose_id, projected_remaining_cents=50)
