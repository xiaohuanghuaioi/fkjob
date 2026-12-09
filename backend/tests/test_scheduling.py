from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_chat import native_tools

from app.ai.chat_tools import tools
from app.composition import build_container
from app.core.config import Settings
from app.domain.chat import ChatDecision
from app.domain.scheduling import scheduled_time
from app.domain.schemas import Criteria, MessageInput, SettingsInput, TaskInput
from app.infra.db import command_items, now, put, require


@pytest.mark.parametrize("value", ["bad", "2026-12-04T00:00:00", "2000-01-01T00:00:00+08:00"])
def test_schedule_rejects_invalid_naive_or_past_times(value):
    with pytest.raises(ValueError):
        scheduled_time(value)


async def test_scheduled_search_waits_persists_dispatches_once_and_never_sends(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    clock = datetime.fromisoformat(now())
    start = (clock + timedelta(hours=1)).isoformat()
    jobs.bridge.update(lastSeen=now(), ready=True)
    task = await jobs.create_task(
        TaskInput(prompt="稍后找150个", criteria=Criteria(), scheduledAt=start)
    )
    assert task["stage"] == "scheduled"
    await jobs.maintain()
    await jobs.resume_task(task["id"])
    async with jobs.db.read() as session:
        assert not await command_items(session, task_id=task["id"])
    await container.db.close()
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        async with jobs.db.read() as session:
            saved = await require(session, "task", task["id"])
            assert saved["scheduledAt"] == start and saved["stage"] == "scheduled"
        monkeypatch.setattr(
            "app.domain.scheduling.now", lambda: (clock + timedelta(hours=2)).isoformat()
        )
        # No browser: retain the schedule and await a usable connection.
        await jobs.maintain()
        async with jobs.db.read() as session:
            waiting = await require(session, "task", task["id"])
            assert waiting["stage"] == "scheduled"
            assert waiting["scheduleWaitingForBrowser"]
            assert not await command_items(session, task_id=task["id"])
        jobs.bridge.update(lastSeen=now(), ready=True)
        await jobs.maintain()
        await jobs.maintain()
        async with jobs.db.read() as session:
            commands = await command_items(session, task_id=task["id"])
            assert len(commands) == 1 and commands[0]["type"] == "search"
            assert (await require(session, "task", task["id"]))["scheduleTriggeredAt"]
    finally:
        await container.db.close()


@pytest.mark.parametrize("action", ["cancel", "pause", "delete"])
async def test_cancel_pause_or_delete_prevents_scheduled_start(tmp_path, monkeypatch, action):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    clock = datetime.fromisoformat(now())
    try:
        task = await jobs.create_task(
            TaskInput(
                prompt="稍后找岗位",
                criteria=Criteria(),
                scheduledAt=(clock + timedelta(hours=1)).isoformat(),
            )
        )
        if action == "delete":
            await jobs.delete_conversation(task["conversationId"])
        else:
            await jobs.task_action(task["id"], action)
        monkeypatch.setattr(
            "app.domain.scheduling.now", lambda: (clock + timedelta(hours=2)).isoformat()
        )
        jobs.bridge.update(lastSeen=now(), ready=True)
        await jobs.maintain()
        async with jobs.db.read() as session:
            assert not await command_items(session, task_id=task["id"])
    finally:
        await container.db.close()


async def test_chat_schedule_tool_persists_time_and_retry_reuses_task(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    value = TaskInput(prompt="过了12点继续找150个", criteria=Criteria())
    start = (datetime.fromisoformat(now()) + timedelta(hours=1)).isoformat()
    # Chat user/run linkage ensures retry cannot create another schedule.
    async with jobs.db.transaction() as session:
        await put(
            session,
            "chat_turn",
            {"id": "turn", "createdAt": now(), "conversationId": "fixture-chat"},
        )
        await put(session, "message", {"id": "user_turn", "text": value.prompt})
        await put(session, "message", {"id": "assistant_turn", "text": ""})
    try:
        result = await jobs.chat.execute_search_tool(
            "schedule_search", value, "turn", None, [], {"startAt": start}
        )
        repeated = await jobs.chat.execute_search_tool(
            "schedule_search", value, "turn", None, [], {"startAt": start}
        )
        assert result["task"]["id"] == repeated["task"]["id"]
        assert result["task"]["scheduledAt"] == start
        assert result["task"]["stage"] == "scheduled"
        names = {tool["function"]["name"] for tool in tools(["search"])}
        assert "schedule_search" in names
        assert "schedule_search" not in {tool["function"]["name"] for tool in tools(["reply"])}
    finally:
        await container.db.close()


async def test_natural_language_turn_routes_schedule_and_reports_saved_time(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    start = (datetime.fromisoformat(now()) + timedelta(hours=1)).isoformat()
    await jobs.save_settings(SettingsInput(apiKey="fixture"))
    route = AsyncMock(
        side_effect=[
            native_tools(("get_current_time", {})),
            native_tools(("schedule_search", {"startAt": start})),
            ChatDecision(action="reply", text=f"定时搜索已保存，将于 {start} 自动开始。"),
        ]
    )
    monkeypatch.setattr(jobs.provider, "route_message", route)
    try:
        ack = await jobs.chat.accept(
            MessageInput(
                prompt="过了12点继续找150个",
                criteria=Criteria(),
                requestId="scheduled-turn-fixture",
            )
        )
        result = await jobs.chat.process(ack["id"])
        assert result["kind"] == "search"
        assert result["task"]["scheduledAt"] == start
        assert result["task"]["stage"] == "scheduled"
        async with jobs.db.read() as session:
            turn = await require(session, "chat_turn", ack["id"])
            assert [r["tool"] for r in turn["toolResults"]] == [
                "get_current_time",
                "schedule_search",
            ]
            assert not await command_items(session, task_id=result["id"])
    finally:
        await container.db.close()
