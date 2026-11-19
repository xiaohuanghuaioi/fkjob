import asyncio
import time
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.composition import build_container
from app.core.config import Settings
from app.domain.chat import ChatDecision
from app.domain.schemas import MessageInput, SearchPlan, SettingsInput, TaskInput
from app.infra.db import Quota, items, now, put
from app.main import create_app


@pytest_asyncio.fixture
async def service(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    await container.jobs.save_settings(SettingsInput(apiKey="fixture-key"))
    yield container.jobs
    await container.db.close()


async def seed_sends(service):
    async with service.db.transaction() as session:
        await put(session, "meta", {"id": "boss_account", "key": "current"})
        for task_id, cid in (("one", "conversation-one"), ("two", "conversation-two")):
            await put(
                session,
                "conversation",
                {"id": cid, "mode": "live", "title": cid, "createdAt": now()},
            )
            await put(
                session,
                "task",
                {
                    "id": task_id,
                    "conversationId": cid,
                    "mode": "live",
                    "createdAt": now(),
                    "status": "required_action",
                    "stage": "agent_error",
                    "message": "搜索词已耗尽",
                    "prompt": "找前端",
                    "criteria": {},
                    "counts": {},
                },
            )
        for index, (account, status, kind, day, task_id, mode) in enumerate(
            [
                ("current", "completed", "greet", now()[:10], "one", "live"),
                ("current", "uncertain", "greet", now()[:10], "one", "live"),
                ("current", "failed", "greet", now()[:10], "one", "live"),
                ("current", "queued", "greet", now()[:10], "one", "live"),
                ("current", "completed", "resume", now()[:10], "one", "live"),
                ("current", "completed", "greet", "2001-01-01", "two", "live"),
                ("other", "completed", "greet", now()[:10], "one", "live"),
                ("", "completed", "greet", now()[:10], "one", "live"),
                ("current", "completed", "greet", now()[:10], "one", "demo"),
            ]
        ):
            job_id, command_id = f"job{index}", f"command{index}"
            await put(
                session, "job", {"id": job_id, "mode": mode, "archived": True, "taskIds": [task_id]}
            )
            await put(
                session,
                "command",
                {
                    "id": command_id,
                    "type": kind,
                    "status": status,
                    "accountKey": account,
                    "jobId": job_id,
                    "taskId": task_id,
                    "createdAt": day + "T09:00:00+08:00",
                    "args": {},
                },
            )
            session.add(
                Quota(
                    id=f"quota{index}",
                    day=day,
                    recipient=f"account:{account}:person{index}",
                    command_id=command_id,
                    status="used",
                )
            )


async def test_question_reads_current_account_and_persists_without_starting_search(
    service, monkeypatch
):
    await seed_sends(service)
    routing = AsyncMock(
        return_value={
            "action": "read_status",
            "sections": ["applications", "tasks", "capabilities"],
        }
    )
    monkeypatch.setattr(service.provider, "call", routing)
    plan = AsyncMock(side_effect=AssertionError("A question must never become a search"))
    monkeypatch.setattr(service.provider, "intent", plan)
    async with service.db.read() as session:
        before = await items(session, "command")
    result = await service.chat.send(
        TaskInput(prompt="你这是agent么？这个号总共投递多少？为什么报错？")
    )
    assert result["kind"] == "reply"
    assert "已确认成功 2 条，结果待核实 1 条，失败 1 条，排队 1 条" in result["text"]
    assert "简历附件投递：已确认成功 1 条" in result["text"]
    assert "LangGraph" in result["text"] and "搜索词已耗尽" in result["text"]
    transcript = await service.conversation(result["conversationId"])
    assert transcript["tasks"] == []
    assert [m["role"] for m in transcript["messages"]] == ["user", "assistant"]
    counts = transcript["messages"][1]["toolResults"][0]["counts"]
    assert counts["greet"]["completed"] == 2
    assert "current" not in str(transcript["messages"])
    assert "fixture-key" not in str(routing.await_args)
    async with service.db.read() as session:
        assert await items(session, "command") == before
    plan.assert_not_called()


async def test_today_and_task_scopes_do_not_mix_other_accounts_dates_or_conversations(service):
    await seed_sends(service)
    for scope, period, expected in [
        ("account", "today", 1),
        ("conversation", "all", 1),
        ("task", "all", 1),
    ]:
        _, tools = await service.chat.read_status(
            ChatDecision(
                action="read_status", sections=["applications"], scope=scope, period=period
            ),
            TaskInput(prompt="多少", conversationId="conversation-one"),
        )
        assert tools[0]["counts"]["greet"]["completed"] == expected
    async with service.db.transaction() as session:
        await put(session, "meta", {"id": "boss_account", "key": "other"})
    text, tools = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["applications"]), TaskInput(prompt="多少")
    )
    assert tools[0]["counts"]["greet"]["completed"] == 1
    assert tools[0]["counts"]["greet"]["uncertain"] == 0
    assert "已确认成功 1 条" in text


async def test_skip_question_reads_receipts_instead_of_paused_search(service, monkeypatch):
    await seed_sends(service)
    batch = {
        "id": "batch-skips",
        "taskId": "one",
        "mode": "live",
        "accountKey": "current",
        "source": "request",
        "status": "completed",
        "createdAt": now(),
        "counts": {
            "total": 11,
            "skipped": 11,
            "completed": 0,
            "failed": 0,
            "uncertain": 0,
            "pending": 0,
            "active": 0,
            "canceled": 0,
        },
        "items": [
            {
                "jobId": f"skip{i}",
                "commandId": None,
                "company": "公司",
                "title": f"前端{i}",
                "status": "skipped",
                "reasonCode": "recipient_contacted",
                "message": "同一招聘方此前已联系",
            }
            for i in range(11)
        ],
    }
    async with service.db.transaction() as session:
        await put(session, "contact_batch", batch)
    routing = AsyncMock(
        return_value={
            "action": "read_status",
            "sections": ["contact_batches"],
            "scope": "conversation",
        }
    )
    monkeypatch.setattr(service.provider, "call", routing)
    search = AsyncMock(side_effect=AssertionError("question must not create a search"))
    resume = AsyncMock(side_effect=AssertionError("question must not resume a search"))
    monkeypatch.setattr(service, "create_task", search)
    monkeypatch.setattr(service, "resume_task", resume)
    result = await service.chat.send(
        TaskInput(prompt="为什么跳过11个？", conversationId="conversation-one")
    )
    assert "跳过 11" in result["text"]
    assert result["text"].count("同一招聘方此前已联系") == 11
    assert "最近搜索任务" not in result["text"] and "搜索词已耗尽" not in result["text"]
    context = routing.await_args.args[2]["history"]
    assert context["latestContactBatch"]["counts"]["skipped"] == 11
    transcript = await service.conversation("conversation-one")
    tool = transcript["messages"][-1]["toolResults"][0]
    assert tool["tool"] == "get_contact_batch" and tool["skipReasons"] == {
        "recipient_contacted": 11
    }
    assert "accountKey" not in str(tool)
    search.assert_not_called()
    resume.assert_not_called()


async def test_contact_receipts_do_not_mix_accounts_conversations_or_dates(service):
    await seed_sends(service)
    async with service.db.transaction() as session:
        for bid, account, task_id, at in [
            ("ours", "current", "one", "2001-01-01T09:00:00+08:00"),
            ("other-conversation", "current", "two", now()),
            ("other-account", "other", "one", now()),
        ]:
            await put(
                session,
                "contact_batch",
                {
                    "id": bid,
                    "mode": "live",
                    "taskId": task_id,
                    "accountKey": account,
                    "createdAt": at,
                    "items": [],
                    "counts": {
                        "total": 0,
                        "skipped": 0,
                        "completed": 0,
                        "failed": 0,
                        "uncertain": 0,
                        "pending": 0,
                        "active": 0,
                        "canceled": 0,
                    },
                },
            )
    value = TaskInput(prompt="跳过原因", conversationId="conversation-one")
    text, tools = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["contact_batches"], scope="conversation"),
        value,
    )
    assert tools[0]["batchId"] == "ours" and "2001-01-01" in text
    text, tools = await service.chat.read_status(
        ChatDecision(
            action="read_status", sections=["contact_batches"], scope="conversation", period="today"
        ),
        value,
    )
    assert tools == [] and "没有可归属" in text


async def test_unknown_account_and_demo_never_report_real_send_totals(service):
    for value in (TaskInput(prompt="投递多少"), TaskInput(prompt="投递多少", mode="demo")):
        text, tools = await service.chat.read_status(
            ChatDecision(action="read_status", sections=["applications"]), value
        )
        assert tools == []
        assert "已确认成功" not in text
    await seed_sends(service)
    text, tools = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["applications"], scope="task"),
        TaskInput(prompt="这批投递多少"),
    )
    assert tools == []
    assert "还没有搜索任务" in text


async def test_model_and_search_planning_errors_are_visible_in_conversation(service, monkeypatch):
    monkeypatch.setattr(
        service.provider, "route_message", AsyncMock(side_effect=ValueError("API Key 无效或已过期"))
    )
    result = await service.chat.send(TaskInput(prompt="这个号投了多少"))
    assert result["kind"] == "error"
    transcript = await service.conversation(result["conversationId"])
    assert "API Key 无效" in transcript["messages"][1]["text"]
    monkeypatch.setattr(
        service.provider, "route_message", AsyncMock(return_value=ChatDecision(action="search"))
    )
    monkeypatch.setattr(
        service.provider, "intent", AsyncMock(side_effect=ValueError("请明确搜索要求：数量"))
    )
    result = await service.chat.send(
        TaskInput(prompt="找工作", conversationId=result["conversationId"])
    )
    transcript = await service.conversation(result["conversationId"])
    assert len(transcript["messages"]) == 4
    assert "数量" in transcript["messages"][-1]["text"]
    assert transcript["tasks"] == []
    async with service.db.read() as session:
        assert await items(session, "command") == []


async def test_search_still_uses_langgraph_and_queries_work_while_it_runs(service, monkeypatch):
    monkeypatch.setattr(
        service.provider, "route_message", AsyncMock(return_value=ChatDecision(action="search"))
    )
    plan = SearchPlan.model_validate(
        {
            "city": "上海",
            "total": 50,
            "groups": [
                {
                    "id": "frontend",
                    "name": "前端",
                    "roles": ["前端工程师"],
                    "queries": ["前端工程师"],
                    "count": 50,
                    "salaryMin": 20,
                    "salaryMax": 30,
                }
            ],
        }
    )
    monkeypatch.setattr(service.provider, "intent", AsyncMock(return_value=plan))
    result = await service.chat.send(TaskInput(prompt="帮我找50个上海前端20-30k"))
    assert result["kind"] == "search"
    assert result["task"]["agentRuntime"] == "langgraph"
    async with service.db.transaction() as session:
        await put(session, "task", {**result["task"], "status": "in_progress"})
    again = await service.chat.send(
        TaskInput(prompt="再找50个", conversationId=result["conversationId"])
    )
    assert again["kind"] == "reply" and "搜索仍在执行" in again["text"]
    monkeypatch.setattr(
        service.provider,
        "route_message",
        AsyncMock(
            return_value=ChatDecision(action="read_status", sections=["tasks"], scope="task")
        ),
    )
    query = await service.chat.send(
        TaskInput(prompt="目前进度呢", conversationId=result["conversationId"])
    )
    assert "执行中" in query["text"]
    assert len((await service.conversation(result["conversationId"]))["tasks"]) == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("queued", "搜索已排队，等待执行"),
        ("in_progress", "搜索正在执行"),
        ("required_action", "搜索仍处于暂停状态"),
        ("completed", "搜索已结束"),
    ],
)
async def test_continue_intent_uses_model_context_and_resumes_latest_paused_search(
    service, monkeypatch, status, expected
):
    await seed_sends(service)
    decision = AsyncMock(return_value=ChatDecision(action="resume_task"))
    monkeypatch.setattr(service.provider, "route_message", decision)
    paused = {
        "id": "one",
        "mode": "live",
        "status": status,
        "stage": "search",
        "message": "读取已排队，等待浏览器执行",
        "searchProgress": {"found": 53, "target": 150},
    }
    resume = AsyncMock(return_value=paused)
    monkeypatch.setattr(service, "resume_task", resume)

    result = await service.chat.send(TaskInput(prompt="继续", conversationId="conversation-one"))

    assert result["kind"] == "reply"
    decision.assert_awaited_once()
    assert decision.await_args.args[1] == "继续"
    context = decision.await_args.args[2]
    assert context["latestSearch"]["status"] == "required_action"
    assert context["latestSearch"]["message"] == "搜索词已耗尽"
    resume.assert_awaited_once_with("one")
    assert expected in result["text"]
    assert "53/150" in result["text"]
    transcript = await service.conversation("conversation-one")
    answer = transcript["messages"][-1]
    assert answer["taskId"] == "one"
    assert answer["toolResults"] == [{"tool": "resume_task", "taskId": "one"}]
    assert "runId" not in transcript["messages"][-2]


async def test_invalid_route_retries_without_any_tool_or_search_execution(service, monkeypatch):
    call = AsyncMock(
        side_effect=[
            {"action": "send_all"},
            {"action": "read_status", "sections": ["applications"]},
        ]
    )
    monkeypatch.setattr(service.provider, "call", call)
    result = await service.provider.route_message(await service.settings(True), "投了多少", {})
    assert result.action == "read_status"
    assert call.await_count == 2


async def test_append_after_completed_search_repairs_invalid_resume_and_keeps_new_count(
    service, monkeypatch
):
    await seed_sends(service)
    plan = SearchPlan.model_validate(
        {
            "city": "上海",
            "total": 77,
            "groups": [
                {
                    "id": "frontend",
                    "name": "前端",
                    "roles": ["前端工程师"],
                    "queries": ["前端"],
                    "count": 77,
                    "salaryMin": 20,
                    "salaryMax": 30,
                }
            ],
        }
    )
    async with service.db.transaction() as session:
        task = next(t for t in await items(session, "task") if t["id"] == "one")
        task.update(status="completed", stage="completed", searchPlan=plan.model_dump())
        await put(session, "task", task)
    call = AsyncMock(side_effect=[{"action": "resume_task"}, {"action": "search"}])
    intent = AsyncMock(return_value=plan)
    monkeypatch.setattr(service.provider, "call", call)
    monkeypatch.setattr(service.provider, "intent", intent)
    ack = await service.chat.accept(
        MessageInput(
            requestId="append77-regression",
            prompt="再找77个岗位",
            conversationId="conversation-one",
        )
    )
    result = await service.chat.process(ack["id"])
    assert result["kind"] == "search"
    assert result["task"]["searchPlan"]["total"] == 77
    assert result["task"]["searchPlan"]["excludeSeen"] is True
    assert "已有搜索计划" in intent.await_args.args[1]
    assert "resume_task" not in call.await_args.args[2]["history"]["allowedActions"]
    assert "当前没有可恢复搜索" in call.await_args.args[2]["validationFeedback"]
    assert await service.chat.process(ack["id"]) == result
    assert len((await service.conversation("conversation-one"))["tasks"]) == 2
    async with service.db.read() as session:
        assert not [
            c
            for c in await items(session, "command")
            if c.get("taskId") == result["id"] and c["type"] == "greet"
        ]


async def test_daily_contact_goal_counts_confirmed_recipients_not_collected_jobs(service):
    await seed_sends(service)
    text, _ = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["applications"], period="today"),
        TaskInput(prompt="今天成功几个了"),
    )
    assert "本工具今日已确认沟通" in text
    assert "找到岗位不计为沟通成功" in text
    assert "这个差额不是平台剩余额度" in text


async def test_completed_task_does_not_repeat_summary_from_before_results_were_excluded(service):
    await seed_sends(service)
    async with service.db.transaction() as session:
        task = next(t for t in await items(session, "task") if t["id"] == "one")
        task.update(status="completed", message="已找到30/30个岗位", criteria={"budget": 30})
        await put(session, "task", task)
    text, _ = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["tasks"], scope="task"),
        TaskInput(prompt="进度多少", conversationId="conversation-one"),
    )
    assert "已找到30/30" not in text
    assert "当前符合条件 0 个" in text and "目标 30 个" in text


def test_messages_api_keeps_configuration_error_and_can_be_read_after_restart(tmp_path):
    config = Settings(data_dir=tmp_path)
    with TestClient(create_app(config)) as client:
        response = client.post("/api/messages", json={"prompt": "这个号投递多少"})
        assert response.status_code == 202
        result = response.json()
        assert result["kind"] == "accepted"
        for _ in range(200):
            rows = client.get("/api/conversations/" + result["conversationId"]).json()["messages"]
            if rows[1]["status"] == "failed":
                break
            time.sleep(0.01)
        assert "API Key" in rows[1]["text"]
        assert client.get("/api/dashboard").json()["tasks"] == []
    with TestClient(create_app(config)) as client:
        transcript = client.get("/api/conversations/" + result["conversationId"]).json()
        assert len(transcript["messages"]) == 2
        assert transcript["messages"][1]["error"]


async def test_ack_persists_before_slow_model_and_deduplicates_retries(service, monkeypatch):
    gate, started = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        await gate.wait()
        return ChatDecision(action="reply", text="稍后回复")

    route = AsyncMock(side_effect=slow)
    monkeypatch.setattr(service.provider, "route_message", route)
    value = MessageInput(prompt="现在进度呢", requestId="fixture_request_01")
    ack = await asyncio.wait_for(service.chat.accept(value), timeout=0.5)
    assert ack["kind"] == "accepted"
    route.assert_not_called()
    rows = (await service.conversation(ack["conversationId"]))["messages"]
    assert rows[0]["text"] == value.prompt and rows[1]["status"] == "queued"
    processing = asyncio.create_task(service.chat.process(ack["id"]))
    await asyncio.wait_for(started.wait(), timeout=1)
    duplicate = await asyncio.wait_for(service.chat.accept(value), timeout=0.5)
    assert duplicate["id"] == ack["id"]
    assert duplicate["status"] == "in_progress"
    assert len((await service.conversation(ack["conversationId"]))["messages"]) == 2
    gate.set()
    await processing
    route.assert_awaited_once()
    assert (await service.conversation(ack["conversationId"]))["messages"][1]["text"] == "稍后回复"


async def test_queued_turns_process_in_order_without_future_messages_in_model_context(
    service, monkeypatch
):
    gate, started = asyncio.Event(), asyncio.Event()
    calls = []

    async def route(settings, prompt, context):
        calls.append((prompt, context))
        if prompt == "第一条问题":
            started.set()
            await gate.wait()
        return ChatDecision(action="reply", text=prompt + "的回复")

    monkeypatch.setattr(service.provider, "route_message", route)
    first = await service.chat.accept(
        MessageInput(prompt="第一条问题", requestId="fixture_request_02")
    )
    second = await service.chat.accept(
        MessageInput(
            prompt="第二条问题",
            conversationId=first["conversationId"],
            requestId="fixture_request_03",
        )
    )
    worker = asyncio.create_task(service.chat.loop())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert len(calls) == 1 and calls[0][1]["messages"] == []
        gate.set()
        for _ in range(200):
            rows = (await service.conversation(second["conversationId"]))["messages"]
            if rows[-1]["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        assert len(calls) == 2 and rows[-1]["text"] == "第二条问题的回复"
        assert calls[1][1]["messages"][-1]["text"] == "第一条问题的回复"
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


async def test_interrupted_turn_is_retryable_without_duplicate_user_message(service, monkeypatch):
    entered = asyncio.Event()

    async def slow(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service.provider, "route_message", slow)
    ack = await service.chat.accept(
        MessageInput(prompt="查一下进度", requestId="fixture_request_04")
    )
    work = asyncio.create_task(service.chat.process(ack["id"]))
    await entered.wait()
    work.cancel()
    with suppress(asyncio.CancelledError):
        await work
    rows = (await service.conversation(ack["conversationId"]))["messages"]
    assert rows[1]["status"] == "failed" and "重试" in rows[1]["text"]
    await service.chat.retry(ack["id"])
    monkeypatch.setattr(
        service.provider,
        "route_message",
        AsyncMock(return_value=ChatDecision(action="reply", text="恢复成功")),
    )
    await service.chat.process(ack["id"])
    rows = (await service.conversation(ack["conversationId"]))["messages"]
    assert len(rows) == 2 and rows[1]["text"] == "恢复成功"
    # Abrupt process termination follows the same explicit retry path at startup.
    async with service.db.transaction() as session:
        from app.infra.db import require

        turn = await require(session, "chat_turn", ack["id"])
        turn["status"] = "in_progress"
        await put(session, "chat_turn", turn)
        await service.chat.recover(session)
    assert (await service.conversation(ack["conversationId"]))["messages"][1]["status"] == "failed"


async def test_late_search_result_cannot_resurrect_deleted_conversation(service, monkeypatch):
    entered, gate = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        entered.set()
        await gate.wait()
        return ChatDecision(action="search")

    monkeypatch.setattr(service.provider, "route_message", slow)
    ack = await service.chat.accept(
        MessageInput(prompt="找工作前端", mode="demo", requestId="fixture_request_05")
    )
    processing = asyncio.create_task(service.chat.process(ack["id"]))
    await entered.wait()
    await service.delete_conversation(ack["conversationId"])
    gate.set()
    await processing
    async with service.db.read() as session:
        assert await items(session, "task") == []
        assert await items(session, "message") == []
        assert (await items(session, "chat_turn"))[0]["status"] == "canceled"


async def test_search_reuses_accepted_user_turn_instead_of_duplicating_it(service, monkeypatch):
    monkeypatch.setattr(
        service.provider, "route_message", AsyncMock(return_value=ChatDecision(action="search"))
    )
    result = await service.chat.send(TaskInput(prompt="找上海前端工作", mode="demo"))
    rows = await service.conversation(result["conversationId"])
    assert len(rows["tasks"]) == 1
    users = [m for m in rows["messages"] if m["role"] == "user"]
    assert len(users) == 1 and users[0]["runId"] == result["id"]
    assert rows["tasks"][0]["turnId"] == users[0]["turnId"]


def test_messages_http_ack_does_not_wait_for_delayed_model(tmp_path, monkeypatch):
    import threading

    from app.ai.provider import Provider

    gate, started = threading.Event(), threading.Event()

    async def slow(*args):
        started.set()
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return ChatDecision(action="reply", text="慢模型回复")

    monkeypatch.setattr(Provider, "route_message", slow)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.post("/api/settings", json={"apiKey": "fixture-key"})
        start = time.monotonic()
        response = client.post(
            "/api/messages", json={"prompt": "你好请回复", "requestId": "fixture_http_request"}
        )
        assert response.status_code == 202 and time.monotonic() - start < 0.5
        ack = response.json()
        assert started.wait(timeout=1)
        rows = client.get("/api/conversations/" + ack["conversationId"]).json()["messages"]
        assert rows[0]["text"] == "你好请回复" and rows[1]["status"] == "in_progress"
        gate.set()
        for _ in range(200):
            rows = client.get("/api/conversations/" + ack["conversationId"]).json()["messages"]
            if rows[1]["status"] == "completed":
                break
            time.sleep(0.01)
        assert rows[1]["text"] == "慢模型回复"
