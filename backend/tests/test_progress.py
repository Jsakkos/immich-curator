"""Tests for the in-memory progress pubsub.

The broker is a module-level singleton; the ``reset_broker`` fixture
clears state between tests so they don't bleed into each other.
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import progress as progress_mod
from app.services.progress import (
    DONE,
    FAILED,
    ProgressEvent,
    STAGE1_STARTED,
    STAGE2_PROGRESS,
    get_broker,
)


@pytest.fixture(autouse=True)
def _reset_broker():
    get_broker().reset()
    yield
    get_broker().reset()


@pytest.mark.asyncio
async def test_subscriber_sees_events_in_order():
    broker = get_broker()
    received: list[ProgressEvent] = []

    async def consume():
        async for event in broker.subscribe(run_id=1):
            received.append(event)

    consumer = asyncio.create_task(consume())
    # Yield once so the subscriber registers.
    await asyncio.sleep(0)

    await broker.publish(1, ProgressEvent(STAGE1_STARTED))
    await broker.publish(1, ProgressEvent(STAGE2_PROGRESS, {"completed": 1, "total": 3}))
    await broker.publish(1, ProgressEvent(DONE))

    await asyncio.wait_for(consumer, timeout=1.0)

    assert [e.type for e in received] == [STAGE1_STARTED, STAGE2_PROGRESS, DONE]
    assert received[1].payload == {"completed": 1, "total": 3}


@pytest.mark.asyncio
async def test_late_subscriber_gets_history_then_live():
    broker = get_broker()
    await broker.publish(2, ProgressEvent(STAGE1_STARTED))

    received: list[str] = []

    async def consume():
        async for event in broker.subscribe(run_id=2):
            received.append(event.type)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)
    # Subscriber already saw the historical STAGE1_STARTED; now publish
    # one live event then close.
    await broker.publish(2, ProgressEvent(DONE))
    await asyncio.wait_for(consumer, timeout=1.0)

    assert received == [STAGE1_STARTED, DONE]


@pytest.mark.asyncio
async def test_subscribing_after_close_drains_snapshot_and_exits():
    broker = get_broker()
    await broker.publish(3, ProgressEvent(STAGE1_STARTED))
    await broker.publish(3, ProgressEvent(DONE))

    received = []
    async for event in broker.subscribe(run_id=3):
        received.append(event.type)
    # The iterator must terminate, not block, even though no live
    # publishes are coming.
    assert received == [STAGE1_STARTED, DONE]


@pytest.mark.asyncio
async def test_terminal_event_closes_stream():
    broker = get_broker()
    received = []

    async def consume():
        async for event in broker.subscribe(run_id=4):
            received.append(event.type)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)
    await broker.publish(4, ProgressEvent(FAILED, {"error": "boom"}))
    await asyncio.wait_for(consumer, timeout=1.0)
    assert received == [FAILED]


@pytest.mark.asyncio
async def test_separate_runs_are_isolated():
    broker = get_broker()

    async def collect(run_id: int) -> list[str]:
        out = []
        async for e in broker.subscribe(run_id):
            out.append(e.type)
        return out

    t1 = asyncio.create_task(collect(10))
    t2 = asyncio.create_task(collect(20))
    await asyncio.sleep(0)

    await broker.publish(10, ProgressEvent(STAGE1_STARTED))
    await broker.publish(20, ProgressEvent(STAGE2_PROGRESS))
    await broker.publish(10, ProgressEvent(DONE))
    await broker.publish(20, ProgressEvent(DONE))

    a, b = await asyncio.gather(t1, t2)
    assert a == [STAGE1_STARTED, DONE]
    assert b == [STAGE2_PROGRESS, DONE]
