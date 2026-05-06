"""Per-run cost accumulator + ceiling guard.

Two surfaces:

* ``record_call`` — accumulator. Each successful Anthropic call's
  ``Usage`` lands here; we convert to cents via
  ``cost.actual_cost_cents_for_usage`` and bump ``runs.cost_cents``
  via ``UPDATE runs SET cost_cents = cost_cents + ?``. The single
  UPDATE composes safely across parallel Stage 2 calls.
* ``check_ceiling`` — read-only guard. The pipeline calls this after
  Stage 1 (against the projected Stage 2 fan-out cost) and again
  before each Stage 2 call (against the remaining sub-events). On
  violation, raises ``CostCeilingExceeded``; the pipeline's outer
  ``except`` flips the run to ``failed`` with a clear error message.

CLAUDE.md flags the cost ceiling as a non-negotiable architectural
rule: "Default per-run ceiling is $2.00. Exceeding it during a run is
a hard stop, not a warning." This module is the only place that
decides whether a run is over budget.
"""
from __future__ import annotations

import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.curator.cost import actual_cost_cents_for_usage
from app.curator.types import Usage
from app.models.runs import CallUsage, Run

log = logging.getLogger(__name__)


class CostCeilingExceeded(Exception):
    """Raised by ``check_ceiling`` when the run's projected total
    would exceed its persisted ``cost_ceiling_cents``.

    Attributes are exposed so the pipeline's ``_fail_run`` writes a
    descriptive error message (e.g.
    "current=120c + projected=90c > ceiling=200c").
    """

    def __init__(self, current: int, projected: int, ceiling: int):
        super().__init__(
            f"cost ceiling exceeded: current={current}c "
            f"+ projected={projected}c > ceiling={ceiling}c"
        )
        self.current = current
        self.projected = projected
        self.ceiling = ceiling


def _has_any_tokens(usage: Usage) -> bool:
    return (
        usage.input_tokens > 0
        or usage.output_tokens > 0
        or usage.cache_read_input_tokens > 0
        or usage.cache_creation_input_tokens > 0
    )


async def record_call(
    session: AsyncSession,
    run_id: int,
    model: str,
    usage: Usage,
    *,
    stage: str,
    sub_event_id: int | None = None,
) -> int:
    """Compute the cost for one Anthropic call, add to ``runs.cost_cents``,
    and persist a ``CallUsage`` row for telemetry / calibration (M1, D15).

    Returns the cents added (useful for logging / progress events).
    Caller commits the session — we don't, so the same session can
    batch this with persisting ``judgments`` rows in one transaction.

    A row is written whenever ``usage`` carries any tokens, even if
    ``cents`` rounds to zero — calibration cares about token counts as
    much as cents. Fully-empty ``Usage`` (e.g. from a synthetic test
    fixture) is a no-op so test seeds don't pollute the telemetry.
    """
    cents = actual_cost_cents_for_usage(model, usage)
    has_tokens = _has_any_tokens(usage)
    if not has_tokens and cents <= 0:
        return 0
    if cents > 0:
        await session.execute(
            update(Run).where(Run.id == run_id).values(
                cost_cents=Run.cost_cents + cents
            )
        )
    session.add(
        CallUsage(
            run_id=run_id,
            stage=stage,
            sub_event_id=sub_event_id,
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
            cost_cents=cents,
        )
    )
    log.info(
        "run %d: +%d cents (model=%s, stage=%s, sub_event_id=%s)",
        run_id,
        cents,
        model,
        stage,
        sub_event_id,
    )
    return cents


async def check_ceiling(
    session: AsyncSession,
    run_id: int,
    projected_remaining_cents: int,
) -> None:
    """Raise ``CostCeilingExceeded`` if completing the projected
    remaining work would exceed the run's ceiling.

    Read-only — never mutates ``runs``. Single SELECT against the
    run's ``cost_cents`` and ``cost_ceiling_cents`` columns, so two
    concurrent Stage 2 calls racing past the same check is bounded:
    both pass; both pay; the next ceiling check sees the new total.
    Worst-case overshoot is one Stage 2 call's worth, well below the
    $2.00 default ceiling. See ``docs/DECISIONS.md`` D11.
    """
    row = (
        await session.execute(
            select(Run.cost_cents, Run.cost_ceiling_cents).where(
                Run.id == run_id
            )
        )
    ).one()
    current, ceiling = row
    if current + projected_remaining_cents > ceiling:
        raise CostCeilingExceeded(
            current=current,
            projected=projected_remaining_cents,
            ceiling=ceiling,
        )
