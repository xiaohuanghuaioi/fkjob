import asyncio
import copy
import json
import time
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.composition import build_container
from app.core.config import Settings
from app.domain.chat import ChatDecision
from app.domain.schemas import Criteria, MessageInput, SearchPlan, SettingsInput, TaskInput
from app.infra.db import Quota, items, now, put, require
from app.main import create_app


def native_tools(*calls):
    return ChatDecision(
        action="tools",
        tool_message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for i, (name, args) in enumerate(calls)
            ],
        },
    )


def native_route(route):
    """Script a tool selection and a model-authored final response for workflow tests."""

    async def respond(*args, **kwargs):
        context = args[-1]
        receipts = [
            json.loads(m["content"]) for m in context.get("toolHistory", []) if m["role"] == "tool"
        ]
        if receipts and all(r.get("ok") for r in receipts[-1:]):
            lines = []
            for r in receipts:
                if "counts" in r and "greet" in r["counts"]:
                    for kind, label in (("greet", "招呼"), ("resume", "简历附件投递")):
                        c = r["counts"][kind]
                        lines.append(
                            f"{label}：已确认成功 {c['completed']} 条，结果待核实 {c['uncertain']} 条，失败 {c['failed']} 条，排队 {c['queued']} 条"
                        )
                for task in r.get("tasks", []):
                    lines.append(str(task.get("message") or task.get("status")))
                    if task.get("status") == "in_progress":
                        lines.append("执行中")
                if "task" in r:
                    task = r["task"]
                    status = {
                        "queued": "搜索已排队，等待执行",
                        "in_progress": "搜索正在执行",
                        "required_action": "搜索仍处于暂停状态",
                        "completed": "搜索已结束",
                    }.get(task["status"], task["status"])
                    progress = task.get("searchProgress", {})
                    lines.append(f"{status} {progress.get('found', 0)}/{progress.get('target', 0)}")
                if "skippedItems" in r:
                    lines.append(f"跳过 {r['counts']['skipped']}")
                    lines.extend(row["message"] for row in r["skippedItems"])
                if "capabilities" in r:
                    lines.append("LangGraph 求职 Agent")
            return ChatDecision(action="reply", text="\n".join(lines) or "已查询。")
        if receipts and "message" in receipts[-1]:
            return ChatDecision(action="reply", text=receipts[-1]["message"])
        if receipts and receipts[-1].get("error") and "不可执行" not in receipts[-1]["error"]:
            return ChatDecision(action="reply", text=receipts[-1]["error"])
        decision = await route(*args)
        if isinstance(decision, dict):
            decision = ChatDecision.model_validate(decision)
        if decision.action == "reply":
            return decision
        if decision.action == "read_status":
            names = {
                "applications": "get_application_status",
                "tasks": "get_task_status",
                "contact_batches": "get_contact_batch",
                "capabilities": "get_capabilities",
            }
            return native_tools(
                *[
                    (
                        names[section],
                        {}
                        if section == "capabilities"
                        else {
                            "period": decision.period,
                            "scope": decision.scope,
                        },
                    )
                    for section in decision.sections
                ]
            )
        return native_tools(("search_jobs" if decision.action == "search" else decision.action, {}))

    return respond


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
    monkeypatch.setattr(service.provider, "route_message", native_route(routing))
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
    assert "accountKey" not in str(transcript["messages"])
    assert "fixture-key" not in str(routing.await_args.args[1:])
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
    assert text == ""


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
    monkeypatch.setattr(service.provider, "route_message", native_route(routing))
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
    context = routing.await_args.args[2]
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
    assert tools[0]["batchId"] == "ours" and tools[0]["createdAt"].startswith("2001-01-01")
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
        service.provider,
        "route_message",
        native_route(AsyncMock(side_effect=ValueError("API Key 无效或已过期"))),
    )
    result = await service.chat.send(TaskInput(prompt="这个号投了多少"))
    assert result["kind"] == "error"
    transcript = await service.conversation(result["conversationId"])
    assert "API Key 无效" in transcript["messages"][1]["text"]
    monkeypatch.setattr(
        service.provider,
        "route_message",
        native_route(AsyncMock(return_value=ChatDecision(action="search"))),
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
        service.provider,
        "route_message",
        native_route(AsyncMock(return_value=ChatDecision(action="search"))),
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
        native_route(
            AsyncMock(
                return_value=ChatDecision(action="read_status", sections=["tasks"], scope="task")
            )
        ),
    )
    query = await service.chat.send(
        TaskInput(prompt="目前进度呢", conversationId=result["conversationId"])
    )
    assert "执行中" in query["text"]
    assert len((await service.conversation(result["conversationId"]))["tasks"]) == 1


async def test_explicitly_changing_direction_preserves_the_previous_search(service, monkeypatch):
    def plan(group_id, title):
        return SearchPlan.model_validate(
            {
                "city": "上海",
                "total": 3,
                "groups": [
                    {
                        "id": group_id,
                        "name": title,
                        "roles": [title],
                        "queries": [title],
                        "count": 3,
                        "salaryMin": 25,
                        "salaryMax": 40,
                    }
                ],
            }
        )

    service.bridge.update(lastSeen=now(), ready=True)
    route = AsyncMock(
        side_effect=[{"action": "search"}, {"action": "switch_search"}, {"action": "switch_search"}]
    )
    monkeypatch.setattr(service.provider, "route_message", native_route(route))
    monkeypatch.setattr(
        service.provider,
        "intent",
        AsyncMock(
            side_effect=[
                plan("frontend", "前端工程师"),
                ValueError("未解析"),
                plan("fullstack", "全栈工程师"),
            ]
        ),
    )
    first = await service.chat.send(TaskInput(prompt="找上海前端工程师3个"))
    async with service.db.transaction() as session:
        original = await require(session, "task", first["id"])
        queued = await service.command(session, "search", original["id"], {"query": "前端工程师"})
        search = await require(session, "search_state", original["id"])
        search["seenIds"] = ["/job_detail/seen.html"]
        await put(session, "search_state", search)
    prompt = TaskInput(prompt="先别找前端了，改搜全栈", conversationId=first["conversationId"])
    assert (await service.chat.send(prompt))["kind"] == "reply"
    async with service.db.read() as session:
        assert (await require(session, "command", queued["id"]))["status"] == "queued"

    switched = await service.chat.send(prompt)
    assert "switch_search" in route.await_args.args[2]["allowedActions"]
    assert switched["kind"] == "search"
    assert switched["task"]["searchPlan"]["groups"][0]["id"] == "fullstack"
    async with service.db.read() as session:
        assert (await require(session, "task", first["id"]))["stage"] == "paused"
        assert (await require(session, "search_state", first["id"]))["seenIds"] == search["seenIds"]
        assert (await require(session, "command", queued["id"]))["status"] == "canceled"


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
    monkeypatch.setattr(service.provider, "route_message", native_route(decision))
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
    assert answer["toolResults"][0]["tool"] == "resume_task"
    assert answer["toolResults"][0]["task"]["id"] == "one"
    assert "runId" not in transcript["messages"][-2]


async def test_invalid_native_response_retries_before_any_tool_execution(service, monkeypatch):
    call = AsyncMock(
        side_effect=[
            {"choices": [{"message": {"tool_calls": [{"type": "function"}]}}]},
            {"choices": [{"message": native_tools(("get_application_status", {})).tool_message}]},
        ]
    )
    monkeypatch.setattr(service.provider, "request", call)
    result = await service.provider.route_message(await service.settings(True), "投了多少", {})
    assert result.action == "tools"
    assert result.tool_message["tool_calls"][0]["function"]["name"] == "get_application_status"
    assert call.await_count == 2
    async with service.db.read() as session:
        assert await items(session, "command") == []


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
    monkeypatch.setattr(service.provider, "route_message", native_route(call))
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
    assert "resume_task" not in call.await_args.args[2]["allowedActions"]
    assert "不可执行" in call.await_args.args[2]["toolHistory"][-1]["content"]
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
    _, records = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["applications"], period="today"),
        TaskInput(prompt="今天成功几个了"),
    )
    assert records[0]["counts"]["greet"]["completed"] == 1
    assert records[0]["source"] == "local_tool_records_only"
    assert records[0]["platformRemainingKnown"] is False
    assert records[0]["platformQuota"] is None


async def test_completed_task_does_not_repeat_summary_from_before_results_were_excluded(service):
    await seed_sends(service)
    async with service.db.transaction() as session:
        task = next(t for t in await items(session, "task") if t["id"] == "one")
        task.update(status="completed", message="已找到30/30个岗位", criteria={"budget": 30})
        await put(session, "task", task)
    _, records = await service.chat.read_status(
        ChatDecision(action="read_status", sections=["tasks"], scope="task"),
        TaskInput(prompt="进度多少", conversationId="conversation-one"),
    )
    task = records[0]["tasks"][0]
    assert task["message"] is None
    assert task["eligible"] == 0 and task["criteria"]["budget"] == 30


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
    monkeypatch.setattr(service.provider, "route_message", native_route(route))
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

    monkeypatch.setattr(service.provider, "route_message", native_route(route))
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

    monkeypatch.setattr(service.provider, "route_message", native_route(slow))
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
        native_route(AsyncMock(return_value=ChatDecision(action="reply", text="恢复成功"))),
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

    monkeypatch.setattr(service.provider, "route_message", native_route(slow))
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
        service.provider,
        "route_message",
        native_route(AsyncMock(return_value=ChatDecision(action="search"))),
    )
    result = await service.chat.send(TaskInput(prompt="找上海前端工作", mode="demo"))
    rows = await service.conversation(result["conversationId"])
    assert len(rows["tasks"]) == 1
    users = [m for m in rows["messages"] if m["role"] == "user"]
    assert len(users) == 1 and users[0]["runId"] == result["id"]
    assert rows["tasks"][0]["turnId"] == users[0]["turnId"]


@pytest.mark.parametrize(
    ("connector", "prompt", "expected"),
    [
        ("boss", "在猎聘帮我找上海前端岗位", "boss"),
        ("liepin", "帮我找上海前端岗位", "liepin"),
        ("liepin", "在 BOSS 找前端岗位", "liepin"),
        (None, "在猎聘找上海前端岗位", "boss"),
    ],
)
async def test_selected_connector_overrides_platform_words_in_prompt(
    service, monkeypatch, connector, prompt, expected
):
    route = AsyncMock(return_value=ChatDecision(action="search"))
    monkeypatch.setattr(service.provider, "route_message", native_route(route))
    ack = await service.chat.accept(
        MessageInput(
            prompt=prompt,
            criteria=Criteria(),
            connector=connector,
            requestId="connector_search_request",
        )
    )
    result = await service.chat.process(ack["id"])
    assert result["task"].get("source", "boss") == expected
    assert route.await_args.args[2]["connector"] == expected
    assert (await service.conversation(ack["conversationId"]))["connector"] == expected


async def test_connector_survives_chat_before_search_and_later_platform_selection(
    service, monkeypatch
):
    route = AsyncMock(return_value=ChatDecision(action="reply", text="可以，告诉我求职条件。"))
    monkeypatch.setattr(service.provider, "route_message", native_route(route))
    first = await service.chat.accept(
        MessageInput(
            prompt="先聊聊找工作的要求",
            connector="liepin",
            requestId="connector_chat_request",
        )
    )
    await service.chat.process(first["id"])
    second = await service.chat.accept(
        MessageInput(
            prompt="帮我找上海前端岗位",
            criteria=Criteria(),
            conversationId=first["conversationId"],
            requestId="connector_followup_request",
        )
    )
    # A queued turn retains its own platform even if the user selects another
    # plugin before the worker processes it.
    third = await service.chat.accept(
        MessageInput(
            prompt="后面我想用 BOSS",
            connector="boss",
            conversationId=first["conversationId"],
            requestId="connector_switch_request",
        )
    )
    route.return_value = ChatDecision(action="search")
    result = await service.chat.process(second["id"])
    assert result["task"]["source"] == "liepin"
    assert route.await_args.args[2]["connector"] == "liepin"
    assert (await service.conversation(first["conversationId"]))["connector"] == "boss"
    route.return_value = ChatDecision(action="reply", text="后续使用 BOSS。")
    await service.chat.process(third["id"])
    assert route.await_args.args[2]["connector"] == "boss"


@pytest.mark.parametrize("connector", [None, "boss"])
async def test_connector_inherits_legacy_task_and_never_resumes_other_platform(
    service, monkeypatch, connector
):
    await seed_sends(service)
    async with service.db.transaction() as session:
        task = next(t for t in await items(session, "task") if t["id"] == "one")
        task["source"] = "liepin"
        await put(session, "task", task)
    route = AsyncMock(return_value=ChatDecision(action="resume_task"))
    resume = AsyncMock(return_value=task)
    monkeypatch.setattr(service.provider, "route_message", native_route(route))
    monkeypatch.setattr(service, "resume_task", resume)
    ack = await service.chat.accept(
        MessageInput(
            prompt="继续找",
            connector=connector,
            conversationId="conversation-one",
            requestId="connector_resume_request",
        )
    )
    await service.chat.process(ack["id"])
    context = route.await_args.args[2]
    if connector == "boss":
        assert context["connector"] == "boss"
        assert context["resumableSearchId"] is None
        assert "resume_task" not in context["allowedActions"]
        resume.assert_not_awaited()
    else:
        assert context["connector"] == "liepin"
        assert context["resumableSearchId"] == "one"
        resume.assert_awaited_once_with("one")


def test_messages_http_ack_does_not_wait_for_delayed_model(tmp_path, monkeypatch):
    import threading

    from app.ai.provider import Provider

    gate, started = threading.Event(), threading.Event()

    async def slow(*args):
        started.set()
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return ChatDecision(action="reply", text="慢模型回复")

    monkeypatch.setattr(Provider, "route_message", native_route(slow))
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


def completion(decision):
    message = (
        decision.tool_message
        if decision.action == "tools"
        else {"role": "assistant", "content": decision.text}
    )
    return {"choices": [{"message": message, "finish_reason": "stop"}]}


async def test_native_agent_reads_result_then_queries_more_before_answering(service, monkeypatch):
    await seed_sends(service)
    payloads = []

    async def model(settings, payload, *, on_text=None):
        payloads.append(copy.deepcopy(payload))
        names = {t["function"]["name"] for t in payload["tools"]}
        assert "get_application_status" in names and "get_current_time" in names
        assert "send_greeting" not in names
        observations = [
            json.loads(m["content"]) for m in payload["messages"] if m["role"] == "tool"
        ]
        if len(payloads) == 1:
            assert observations == []
            return completion(native_tools(("get_application_status", {"period": "today"})))
        if len(payloads) == 2:
            assert observations[0]["counts"]["greet"]["completed"] == 1
            assert observations[0]["counts"]["greet"]["uncertain"] == 1
            assert observations[0]["platformQuota"] is None
            assert "accountKey" not in json.dumps(observations)
            return completion(native_tools(("get_task_status", {"scope": "conversation"})))
        assert len(observations) == 2
        assert observations[1]["tasks"][0]["message"] == "搜索词已耗尽"
        return completion(
            ChatDecision(
                action="reply", text="今天确认成功 1 条，另有 1 条待核实。搜索因搜索词耗尽而暂停。"
            )
        )

    monkeypatch.setattr(service.provider, "request", model)
    create = AsyncMock(side_effect=AssertionError("A query cannot start a search"))
    monkeypatch.setattr(service, "create_task", create)
    result = await service.chat.send(
        TaskInput(prompt="今天发了几个，搜索又为什么停了？", conversationId="conversation-one")
    )
    assert result["text"] == "今天确认成功 1 条，另有 1 条待核实。搜索因搜索词耗尽而暂停。"
    assert len(payloads) == 3
    rows = (await service.conversation("conversation-one"))["messages"]
    assert [r["tool"] for r in rows[-1]["toolResults"]] == [
        "get_application_status",
        "get_task_status",
    ]
    assert "fixture-key" not in str(payloads)
    create.assert_not_awaited()


async def test_current_date_comes_from_clock_and_is_returned_to_model(service, monkeypatch):
    monkeypatch.setattr("app.domain.chat.now", lambda: "2026-11-23T00:01:02+08:00")
    requests = []

    async def model(settings, payload, *, on_text=None):
        requests.append(copy.deepcopy(payload))
        if len(requests) == 1:
            return completion(native_tools(("get_current_time", {})))
        observation = json.loads(payload["messages"][-1]["content"])
        assert observation == {
            "ok": True,
            "date": "2026-11-23",
            "at": "2026-11-23T00:01:02+08:00",
            "timezone": "Asia/Shanghai",
        }
        return completion(
            ChatDecision(action="reply", text="按上海时区，现在是 2026 年 11 月 23 日。")
        )

    monkeypatch.setattr(service.provider, "request", model)
    result = await service.chat.send(TaskInput(prompt="今天几号？"))
    assert result["text"] == "按上海时区，现在是 2026 年 11 月 23 日。"
    assert len(requests) == 2


async def test_invalid_arguments_return_to_model_for_correction(service, monkeypatch):
    await seed_sends(service)
    calls = 0

    async def model(settings, payload, *, on_text=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return completion(native_tools(("get_application_status", {"accountKey": "other"})))
        observation = json.loads(payload["messages"][-1]["content"])
        if calls == 2:
            assert observation["ok"] is False and "accountKey" in observation["error"]
            return completion(native_tools(("get_application_status", {"period": "today"})))
        assert observation["counts"]["greet"]["completed"] == 1
        return completion(ChatDecision(action="reply", text="当前账号今天成功 1 条。"))

    monkeypatch.setattr(service.provider, "request", model)
    result = await service.chat.send(TaskInput(prompt="今天发了多少"))
    assert result["text"] == "当前账号今天成功 1 条。"
    assert calls == 3


async def test_direct_reply_gets_new_account_totals_on_every_followup(service, monkeypatch):
    await seed_sends(service)
    seen = []

    async def model(settings, payload, *, on_text=None):
        context = json.loads(payload["messages"][1]["content"])["context"]
        snapshot = context["currentContactStatus"]
        current = next(r for r in snapshot["records"] if r["tool"] == "get_application_status")
        seen.append(current["counts"]["greet"]["completed"])
        return completion(
            ChatDecision(action="reply", text=f"今天成功 {seen[-1]} 个，待核实 1 个。")
        )

    monkeypatch.setattr(service.provider, "request", model)
    first = await service.chat.send(
        TaskInput(prompt="今天打招呼多少个了", conversationId="conversation-one")
    )
    assert first["text"] == "今天成功 1 个，待核实 1 个。"
    async with service.db.transaction() as session:
        command = await require(session, "command", "command2")
        command["status"] = "completed"
        await put(session, "command", command)
    second = await service.chat.send(
        TaskInput(prompt="所以还是1个么", conversationId="conversation-one")
    )
    assert second["text"] == "今天成功 2 个，待核实 1 个。"
    assert seen == [1, 2]
    async with service.db.read() as session:
        turn = await require(session, "chat_turn", second["id"])
    observation = next(
        r for r in turn["contactStatusSnapshot"]["records"] if r["tool"] == "get_application_status"
    )
    assert observation["counts"]["greet"]["completed"] == 2
    # This is a runtime read, not a model that happened to choose a query tool.
    assert not turn.get("toolResults")


async def test_stale_model_count_is_hidden_and_repaired_from_live_snapshot(service, monkeypatch):
    await seed_sends(service)
    calls = 0

    async def model(settings, payload, *, on_text):
        nonlocal calls
        calls += 1
        context = json.loads(payload["messages"][1]["content"])["context"]
        assert context["currentContactStatus"]["records"][0]["counts"]["greet"]["completed"] == 1
        if calls == 1:
            await on_text("今天成功78个，这是刚才工具返回的结果。")
            transcript = await service.conversation("conversation-one")
            assert "78" not in transcript["messages"][-1]["text"]
            return completion(ChatDecision(action="reply", text="今天成功78个。"))
        assert "completed=1" in context["contactStatusFeedback"]
        return completion(ChatDecision(action="reply", text="今天已确认成功1条，另有1条待核实。"))

    monkeypatch.setattr(service.provider, "request", model)
    result = await service.chat.send(
        TaskInput(prompt="到底发了多少", conversationId="conversation-one")
    )
    assert result["kind"] == "reply"
    assert result["text"] == "今天已确认成功1条，另有1条待核实。"
    assert calls == 2


async def test_repeated_wrong_count_fails_without_saving_a_confident_wrong_answer(
    service, monkeypatch
):
    await seed_sends(service)
    request = AsyncMock(
        return_value=completion(ChatDecision(action="reply", text="是，还是78个。"))
    )
    monkeypatch.setattr(service.provider, "request", request)
    result = await service.chat.send(
        TaskInput(prompt="所以还是78个么", conversationId="conversation-one")
    )
    assert result["kind"] == "error"
    assert "已拦截错误数字" in result["text"]
    assert "还是78个" not in result["text"]
    assert request.await_count == 2


async def test_snapshot_refreshes_after_a_batch_only_tool_call(service, monkeypatch):
    await seed_sends(service)
    calls = 0

    async def model(settings, payload, *, on_text=None):
        nonlocal calls
        calls += 1
        context = json.loads(payload["messages"][1]["content"])["context"]
        assert any(
            r["tool"] == "get_application_status"
            for r in context["currentContactStatus"]["records"]
        )
        if calls == 1:
            async with service.db.transaction() as session:
                command = await require(session, "command", "command2")
                command["status"] = "completed"
                await put(session, "command", command)
            return completion(native_tools(("get_contact_batch", {})))
        current = context["currentContactStatus"]["records"][0]
        assert current["counts"]["greet"]["completed"] == 2
        return completion(ChatDecision(action="reply", text="今天确认成功2条。"))

    monkeypatch.setattr(service.provider, "request", model)
    result = await service.chat.send(
        TaskInput(prompt="刚才打招呼的多少个", conversationId="conversation-one")
    )
    assert result["kind"] == "reply" and "成功2条" in result["text"]
    assert calls == 2


async def test_chat_cannot_invoke_send_and_every_proposal_gets_a_receipt(service, monkeypatch):
    calls = 0
    async with service.db.read() as session:
        before = await items(session, "command")

    async def model(settings, payload, *, on_text=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return completion(native_tools(("send_greeting", {}), ("get_current_time", {})))
        receipts = [json.loads(m["content"]) for m in payload["messages"] if m["role"] == "tool"]
        assert len(receipts) == 2 and receipts[0]["ok"] is False and receipts[1]["ok"] is True
        assert "未知工具" in receipts[0]["error"]
        return completion(ChatDecision(action="reply", text="可以查询记录，发送需要在界面授权。"))

    monkeypatch.setattr(service.provider, "request", model)
    await service.chat.send(TaskInput(prompt="随便聊聊"))
    async with service.db.read() as session:
        assert await items(session, "command") == before


async def test_tool_loop_limit_preserves_observations(service, monkeypatch):
    transport = AsyncMock(return_value=completion(native_tools(("unknown_tool", {}))))
    monkeypatch.setattr(service.provider, "request", transport)
    result = await service.chat.send(TaskInput(prompt="查一下"))
    assert result["kind"] == "error" and "8 轮" in result["text"]
    assert transport.await_count == 8
    transcript = await service.conversation(result["conversationId"])
    assert len(transcript["messages"][-1]["toolResults"]) == 8
    async with service.db.read() as session:
        assert await items(session, "command") == []


async def test_retry_after_synthesis_failure_does_not_create_second_search(service, monkeypatch):
    responses = AsyncMock(
        side_effect=[
            completion(native_tools(("search_jobs", {}))),
            ValueError("model temporarily unavailable"),
            completion(ChatDecision(action="reply", text="搜索已创建，沿用同一个任务。")),
        ]
    )
    monkeypatch.setattr(service.provider, "request", responses)
    ack = await service.chat.accept(
        MessageInput(prompt="找前端", mode="demo", requestId="native_search_retry")
    )
    failed = await service.chat.process(ack["id"])
    assert failed["kind"] == "error"
    async with service.db.read() as session:
        tasks = await items(session, "task")
        assert len(tasks) == 1
    await service.chat.retry(ack["id"])
    result = await service.chat.process(ack["id"])
    assert result["kind"] == "search" and result["id"] == tasks[0]["id"]
    async with service.db.read() as session:
        assert len(await items(session, "task")) == 1
    rows = (await service.conversation(ack["conversationId"]))["messages"]
    assert len(rows) == 2 and rows[-1]["status"] == "completed"
    assert rows[-1]["text"] == "搜索已创建，沿用同一个任务。"


async def test_fabricated_search_is_rejected_then_the_real_tool_runs(service, monkeypatch):
    responses = AsyncMock(
        side_effect=[
            completion(ChatDecision(action="reply", text="新搜索已建立，任务号 run_fabricated。")),
            completion(native_tools(("search_jobs", {}))),
            completion(ChatDecision(action="reply", text="搜索已创建，任务已排队。")),
        ]
    )
    monkeypatch.setattr(service.provider, "request", responses)
    result = await service.chat.send(
        TaskInput(prompt="帮我找150个ai agent 上海25-50K", mode="demo")
    )
    assert result["kind"] == "search"
    async with service.db.read() as session:
        tasks = await items(session, "task")
        assert len(tasks) == 1
    assert responses.call_args_list[1].args[1]["tool_choice"] == "required"
    history = await service.conversation(result["conversationId"])
    answer = history["messages"][-1]
    assert "run_fabricated" not in answer["text"]
    assert answer["toolResults"][0]["task"]["id"] == tasks[0]["id"]


async def test_fake_resume_does_not_count_as_a_tool_call(service, monkeypatch):
    await seed_sends(service)
    responses = AsyncMock(
        side_effect=[
            completion(ChatDecision(action="reply", text="继续找已经触发了，没有新建任务。")),
            completion(native_tools(("resume_task", {}))),
            completion(ChatDecision(action="reply", text="本轮已恢复搜索。")),
        ]
    )
    monkeypatch.setattr(service.provider, "request", responses)
    resumed = {"id": "one", "status": "queued", "searchProgress": {"target": 150, "found": 0}}
    resume = AsyncMock(return_value=resumed)
    monkeypatch.setattr(service, "resume_task", resume)
    result = await service.chat.send(TaskInput(prompt="继续找", conversationId="conversation-one"))
    assert result["kind"] == "reply"
    resume.assert_awaited_once_with("one")
    assert responses.call_args_list[1].args[1]["tool_choice"] == "required"


async def test_repeated_fabrication_fails_visibly_without_creating_a_phantom_task(
    service, monkeypatch
):
    monkeypatch.setattr(
        service.provider,
        "request",
        AsyncMock(
            return_value=completion(
                ChatDecision(action="reply", text="任务 run_fabricated 已建立。")
            )
        ),
    )
    result = await service.chat.send(TaskInput(prompt="找150个岗位", mode="demo"))
    assert result["kind"] == "error"
    assert "拦截虚假" in result["text"]
    async with service.db.read() as session:
        assert not await items(session, "task")
