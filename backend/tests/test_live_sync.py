import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.api.router import events
from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import Criteria, TaskInput
from app.infra.db import now, put, require


@pytest_asyncio.fixture
async def container(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    yield c
    await c.db.close()


async def test_dashboard_is_read_only_and_does_not_wait_for_writer(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    cid = task["conversationId"]
    async with container.db.transaction() as session:
        conversation = await require(session, "conversation", cid)
        conversation["title"] = "未提交标题"
        await put(session, "conversation", conversation)
        # Reading must not queue behind the global write lock or see uncommitted data.
        snapshot = await asyncio.wait_for(jobs.dashboard("live"), timeout=3)
        assert snapshot["conversations"][0]["title"] == task["prompt"]
        history = await asyncio.wait_for(jobs.conversation(cid), timeout=3)
        assert history["title"] == task["prompt"]
    assert (await jobs.dashboard("live"))["conversations"][0]["title"] == "未提交标题"


async def test_runtime_recovery_no_longer_depends_on_dashboard_reads(container):
    jobs = container.jobs
    jobs.bridge.update(lastSeen=now(), ready=True)
    await jobs.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    before = await jobs.dashboard("live")
    jobs.bridge.update(lastSeen=None, ready=False)
    snapshot = await jobs.dashboard("live")
    assert snapshot["syncCursor"] == before["syncCursor"]
    assert snapshot["tasks"][0]["status"] == "queued"
    await jobs.maintain()
    after = await jobs.dashboard("live")
    assert after["tasks"][0]["status"] == "required_action"
    assert after["eventCursor"] > before["eventCursor"]


def request_for(container, headers=None):
    async def disconnected():
        return False

    return SimpleNamespace(
        headers=headers or {},
        is_disconnected=disconnected,
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
    )


async def test_fresh_sse_starts_at_tail_and_connection_change_does_not_replay_history(container):
    jobs = container.jobs
    await jobs.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    snapshot = await jobs.dashboard("live")
    response = await events(request_for(container), jobs)
    stream = response.body_iterator
    try:
        ready = await anext(stream)
        assert f"id: {snapshot['eventCursor']}\n" in ready
        assert "event: ready" in ready
        connection = await anext(stream)
        assert "event: connection" in connection
        assert not json.loads(connection.split("data: ", 1)[1])["connection"]["connected"]
        assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()


async def test_snapshot_cursor_catches_gap_and_native_reconnect_uses_last_event_id(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    cursor = (await jobs.dashboard("live"))["syncCursor"]
    await jobs.rename_conversation(task["conversationId"], "快照之后的修改")
    response = await events(request_for(container), jobs, after=cursor)
    stream = response.body_iterator
    try:
        await anext(stream)  # ready
        await anext(stream)  # connection
        update = await anext(stream)
        payload = json.loads(update.split("data: ", 1)[1])
        assert (
            payload["events"][-1]["type"] == "conversation.renamed" and payload["cursor"] > cursor
        )
        assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()

    # EventSource retains Last-Event-ID while reconnecting to the original URL.
    response = await events(
        request_for(container, {"last-event-id": str(payload["cursor"])}), jobs, after=cursor
    )
    stream = response.body_iterator
    try:
        assert f"id: {payload['cursor']}\n" in await anext(stream)
        await anext(stream)
        assert await anext(stream) == ": heartbeat\n\n"
    finally:
        await stream.aclose()


async def test_canceling_search_does_not_wait_indefinitely_for_browser_cleanup(
    container, monkeypatch
):
    started = asyncio.Event()

    async def blocked(*_):
        started.set()
        await asyncio.Event().wait()

    browser = container.boss_browser
    monkeypatch.setattr(container.jobs, "search_plan", AsyncMock(return_value={"maxJobs": 150}))
    monkeypatch.setattr(browser, "_invoke", blocked)
    page = SimpleNamespace(bring_to_front=AsyncMock(), evaluate=blocked)
    command = asyncio.create_task(browser._collect_search({"taskId": "run", "args": {}}, page))
    await asyncio.wait_for(started.wait(), timeout=3)
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(command, timeout=2)


async def test_idle_stream_heartbeats_do_not_query_database_again(container, monkeypatch):
    from app.domain.sync import changes_after

    reader = AsyncMock(wraps=changes_after)
    monkeypatch.setattr("app.api.router.changes_after", reader)
    monkeypatch.setattr(container.db, "wait_for_change", AsyncMock())
    response = await events(request_for(container), container.jobs)
    stream = response.body_iterator
    try:
        await anext(stream)  # ready
        await anext(stream)  # connection
        for _ in range(4):
            assert await anext(stream) == ": heartbeat\n\n"
        assert reader.await_count == 1
        async with container.db.transaction() as session:
            await put(
                session, "conversation", {"id": "pushed", "mode": "live", "title": "提交后唤醒"}
            )
        assert "event: state" in await anext(stream)
        assert reader.await_count == 2
    finally:
        await stream.aclose()
