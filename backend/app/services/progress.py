"""In-memory pubsub for run-progress events.

Pipeline emits; SSE handlers subscribe. One channel per ``run_id``.

Late subscribers receive a snapshot of every event published so far,
then get the live tail. This is the simplest way to make the SSE
endpoint robust against the inevitable race where the browser opens
the stream a few hundred milliseconds after the pipeline started — no
event is silently dropped just because the subscriber wasn't ready.

Single-process scope: this module's state is module-level. v0.2+ may
re-implement against Redis or memory_object_stream queues if we ever
go multi-worker.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional


@dataclass
class ProgressEvent:
    """One event on a run's progress channel.

    ``type`` is the discriminator; ``payload`` is event-specific. Kept
    flexible because the surface evolves through M3a → M4 (e.g., M4
    will add ``judgment_committed`` events for the review UI).
    """

    type: str  # e.g. "stage1_started", "stage2_progress", "done", "failed"
    payload: dict[str, Any] = field(default_factory=dict)


# Event-type constants. Defined as module-level strings so callers
# don't typo (silent breakage on misspelled event names).
STAGE1_STARTED = "stage1_started"
STAGE1_COMPLETE = "stage1_complete"
STAGE2_PROGRESS = "stage2_progress"
STAGE3_COMPLETE = "stage3_complete"
DONE = "done"
FAILED = "failed"
TERMINAL_TYPES = frozenset({DONE, FAILED})


@dataclass
class _Channel:
    history: list[ProgressEvent] = field(default_factory=list)
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    closed: bool = False


class ProgressBroker:
    """Per-run pubsub. One ``ProgressBroker`` per process; the pipeline
    grabs the singleton via ``get_broker()``."""

    def __init__(self) -> None:
        self._channels: dict[int, _Channel] = {}
        self._lock = asyncio.Lock()

    async def publish(self, run_id: int, event: ProgressEvent) -> None:
        """Broadcast an event to every current subscriber and append to
        history. Cheap (a few queue puts); called many times per run."""
        async with self._lock:
            chan = self._channels.setdefault(run_id, _Channel())
            chan.history.append(event)
            for q in chan.subscribers:
                # Channels are unbounded — losing events on a slow
                # consumer is worse than ballooning memory for a run
                # that emits at most ~hundreds of events.
                q.put_nowait(event)
            if event.type in TERMINAL_TYPES:
                chan.closed = True

    async def subscribe(
        self, run_id: int
    ) -> AsyncIterator[ProgressEvent]:
        """Yield every event for ``run_id``: history first, then live.

        If the run already finished (``done`` / ``failed`` already
        published), the iterator drains the snapshot and exits. The SSE
        handler treats that as "stream complete on connect".
        """
        queue: asyncio.Queue[ProgressEvent] = asyncio.Queue()
        async with self._lock:
            chan = self._channels.setdefault(run_id, _Channel())
            snapshot = list(chan.history)
            already_closed = chan.closed
            if not already_closed:
                chan.subscribers.append(queue)

        try:
            for event in snapshot:
                yield event
            if already_closed:
                return
            while True:
                event = await queue.get()
                yield event
                if event.type in TERMINAL_TYPES:
                    return
        finally:
            async with self._lock:
                chan = self._channels.get(run_id)
                if chan is not None and queue in chan.subscribers:
                    chan.subscribers.remove(queue)

    def reset(self, run_id: Optional[int] = None) -> None:
        """Drop history for one run (or all). Tests use this between
        cases; production never calls it."""
        if run_id is None:
            self._channels.clear()
        else:
            self._channels.pop(run_id, None)


_broker: Optional[ProgressBroker] = None


def get_broker() -> ProgressBroker:
    global _broker
    if _broker is None:
        _broker = ProgressBroker()
    return _broker
