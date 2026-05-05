"""Background-task scheduler for run pipelines.

Single-process, in-memory: ``asyncio.create_task`` wrapping the
``run_pipeline`` coroutine. The task reference is held in
``_in_flight`` (a set) so the FastAPI shutdown hook can mark unfinished
runs ``failed`` instead of leaving them in ``running`` forever.

D-future-1 resolution (see ``docs/DECISIONS.md``): ``asyncio.create_task``
is sufficient for v0.1's single-user / single-worker deployment.
``anyio.create_memory_object_stream`` would buy multi-producer fan-out
we don't need; ``TaskGroup`` would couple task lifetime to a request
boundary, which is the wrong shape — we want fire-and-forget.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from app.services.pipeline import run_pipeline

log = logging.getLogger(__name__)


# The set is module-level so the lifespan hook + the request handler
# share it. Each enqueued task removes itself from the set on
# completion (success or failure) via the done-callback below.
_in_flight: set[asyncio.Task] = set()


def enqueue_pipeline(
    run_id: int,
    immich_creds: tuple[str, str],
    anthropic_api_key: str,
) -> asyncio.Task:
    """Fire-and-forget: schedule a pipeline run on the current event
    loop. Returns the task so callers can ``await`` it in tests, but
    in production the FastAPI handler ignores it."""
    task = asyncio.create_task(
        run_pipeline(run_id, immich_creds, anthropic_api_key),
        name=f"pipeline-run-{run_id}",
    )
    _in_flight.add(task)

    def _done(t: asyncio.Task) -> None:
        _in_flight.discard(t)
        if t.cancelled():
            log.warning("pipeline task for run cancelled: %s", t.get_name())
            return
        if (exc := t.exception()) is not None:
            # ``run_pipeline`` already catches and persists, so this
            # path should be unreachable in practice.
            log.exception(
                "pipeline task %s exited with unhandled exception",
                t.get_name(),
                exc_info=exc,
            )

    task.add_done_callback(_done)
    return task


def in_flight_tasks() -> set[asyncio.Task]:
    """Returns a snapshot of currently-running pipeline tasks. The
    lifespan shutdown hook uses this to cancel + await them."""
    return set(_in_flight)


async def cancel_all_in_flight(timeout: float = 5.0) -> None:
    """Best-effort shutdown helper: cancel every in-flight pipeline
    and wait up to ``timeout`` seconds. Pipelines persist their own
    failure state on cancellation — see ``run_pipeline``'s except/finally."""
    tasks = list(_in_flight)
    if not tasks:
        return
    for t in tasks:
        t.cancel()
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
        )
    except asyncio.TimeoutError:
        log.warning(
            "scheduler: %d pipeline task(s) still alive after %.1fs",
            sum(1 for t in tasks if not t.done()),
            timeout,
        )
