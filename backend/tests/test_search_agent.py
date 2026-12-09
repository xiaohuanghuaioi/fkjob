import asyncio
import copy
import json
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_search_plans import decision, job_row, model_plan, plan_output

from app.ai.provider import Provider
from app.ai.search_tools import SearchBatch
from app.ai.tool_responses import ToolResponseError, trim_tool_history
from app.composition import build_container
from app.core.config import Settings
from app.domain.matching import job_id
from app.domain.schemas import SearchGroup, TaskInput
from app.domain.search_queries import search_query
from app.infra.db import items, now, put, require


def test_search_batch_accepts_snake_case_but_keeps_public_schema_camel_case():
    parsed = SearchBatch.model_validate(
        {"group_id": "ai_agent", "query": "Agent开发", "reason": "继续补充岗位"}
    )
    assert parsed.groupId == "ai_agent"
    assert SearchBatch.model_json_schema()["required"][0] == "groupId"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("AI Agent 智能体 应用开发 上海 25-30K 招聘 新岗 团队", "AI Agent"),
        ("AI Agent 招聘 新岗 2026", "AI Agent"),
        ("智能体开发 上海 25k-30k 直招", "智能体开发"),
        ("AI Agent Python", "AI Agent Python"),
        ("LangGraph开发", "LangGraph开发"),
    ],
)
def test_site_query_separates_role_from_filters_and_recruitment_filler(query, expected):
    group = SearchGroup(
        id="ai",
        name="AI应用",
        roles=["AI Agent开发工程师", "智能体开发"],
        queries=["AI Agent", "智能体开发"],
        count=50,
        salaryMin=25,
        salaryMax=30,
    )
    assert search_query(query, "上海", group) == expected


async def test_keyword_suffix_cannot_bypass_exhausted_query(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    async with jobs.db.transaction() as s:
        search = await require(s, "search_state", task["id"])
        search["queries"]["frontend"][0]["exhausted"] = True
        await put(s, "search_state", search)
        with pytest.raises(ValueError, match="此搜索词已耗尽"):
            await jobs.search.schedule_selected(
                s, task, "frontend", "前端工程师 上海 20-30K 招聘 新岗 团队", "test"
            )
        assert len(search["queries"]["frontend"]) == 1
        assert not await items(s, "command")


@pytest.mark.parametrize(
    ("code", "restore_page"),
    [("PAGE_NOT_READY", True), ("PAGE_NOT_ACTIVE", False), ("READ_PAUSED", False)],
)
async def test_resume_repairs_legacy_query_at_same_progress_even_after_old_retry_limit(
    container, code, restore_page
):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    original_plan = copy.deepcopy(task["searchPlan"])
    async with jobs.db.transaction() as s:
        task.update(status="required_action", stage="inspect", readResumeAttempts=3)
        await put(s, "task", task)
        await put(
            s,
            "command",
            {
                "id": "legacy-query",
                "taskId": task["id"],
                "type": "search",
                "status": "failed",
                "createdAt": now(),
                "args": {
                    "groupId": "frontend",
                    "queryIndex": 1,
                    "query": "前端工程师 上海 20-30K 招聘 新岗 团队",
                    "city": "上海",
                    "restoreSearchPage": True,
                },
                "result": {"ok": False, "code": code},
            },
        )
    resumed = await jobs.resume_task(task["id"])
    assert resumed["status"] == "queued"
    assert resumed["searchPlan"] == original_plan
    assert "readResumeAttempts" not in resumed
    commands = await jobs.commands()
    assert len(commands) == 1
    assert commands[0]["id"] == "legacy-query"
    assert commands[0]["args"]["query"] == "前端工程师"
    assert commands[0]["args"]["queryIndex"] == 0
    assert commands[0]["args"].get("restoreSearchPage", False) is restore_page
    assert commands[0]["status"] == "queued"


async def test_repaired_legacy_query_already_exhausted_returns_to_agent(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    async with jobs.db.transaction() as s:
        search = await require(s, "search_state", task["id"])
        search["queries"]["frontend"][0]["exhausted"] = True
        await put(s, "search_state", search)
        task.update(status="required_action", stage="inspect")
        await put(s, "task", task)
        await put(
            s,
            "command",
            {
                "id": "legacy-query",
                "taskId": task["id"],
                "type": "search",
                "status": "failed",
                "createdAt": now(),
                "args": {
                    "groupId": "frontend",
                    "queryIndex": 1,
                    "query": "前端工程师 招聘 新岗",
                },
            },
        )
    resumed = await jobs.resume_task(task["id"])
    assert resumed["stage"] == "agent"
    assert (await jobs.commands())[0]["status"] == "canceled"
    # Repeated explicit resume cannot requeue the obsolete query.
    await jobs.task_action(task["id"], "pause")
    await jobs.resume_task(task["id"])
    assert (await jobs.commands())[0]["status"] == "canceled"


async def test_archived_contact_history_does_not_occupy_search_slots(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    async with jobs.db.transaction() as s:
        old, accepted = await jobs.ingest(s, task, [job_row("archived"), job_row("accepted")])
        old["archived"] = True
        old["status"] = "uncertain"
        await put(s, "job", old)
        search = await require(s, "search_state", task["id"])
        search["accepted"][accepted["id"]] = "frontend"
        await put(s, "search_state", search)
        command = {"args": {"groupId": "frontend", "queryIndex": 0}}
        row = job_row("new-candidate")
        await jobs.search.ingest(s, task, command, [row])
        new_id = job_id("boss", row["externalId"], "live")
        assert await require(s, "job", new_id)
        search = await require(s, "search_state", task["id"])
        assert search["pending"] == {new_id: "frontend"}
        assert task["counts"]["collected"] == 2
        # Contact history remains available with its original outcome.
        assert (await require(s, "job", old["id"]))["status"] == "uncertain"
        assert task["id"] in (await require(s, "job", old["id"]))["taskIds"]


async def test_unsaved_candidate_never_becomes_a_pending_slot(container, monkeypatch):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    monkeypatch.setattr(jobs, "ingest", AsyncMock(return_value=[]))
    async with jobs.db.transaction() as s:
        await jobs.search.ingest(
            s, task, {"args": {"groupId": "frontend", "queryIndex": 0}}, [job_row("not-saved")]
        )
        assert not (await require(s, "search_state", task["id"]))["pending"]
        assert task["counts"]["collected"] == 0


async def test_completion_repairs_legacy_pending_slots_missing_the_job(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    row = job_row("missing")
    missing_id = job_id("boss", row["externalId"], "live")
    async with jobs.db.transaction() as s:
        search = await require(s, "search_state", task["id"])
        search["pending"][missing_id] = "frontend"
        search["seenIds"] = [row["externalId"], "/job_detail/keep.html"]
        await put(s, "search_state", search)
        await jobs.search.search_completed(
            s,
            task,
            {
                "args": {"groupId": "frontend", "queryIndex": 0},
                "result": {"meta": {"stopReason": "load_limit"}},
            },
        )
        saved = await require(s, "search_state", task["id"])
        assert not saved["pending"]
        assert saved["seenIds"] == ["/job_detail/keep.html"]
        assert not saved["queries"]["frontend"][0]["exhausted"]
        assert task["searchProgress"]["found"] == 0


@pytest_asyncio.fixture
async def container(tmp_path, monkeypatch):
    value = await build_container(Settings(data_dir=tmp_path))
    value.jobs.bridge.update(lastSeen=now(), ready=True)
    plan = plan_output(2)
    plan["groups"] = plan["groups"][:1]
    plan["total"] = 2
    await model_plan(value, monkeypatch, plan)
    yield value
    await value.db.close()


async def empty_batch(jobs, command):
    await jobs.command_result(
        command["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": [],
            "meta": {"stopReason": "no_more_results", "observed": 40, "duplicateCount": 35},
        },
    )


async def current(jobs, id):
    async with jobs.db.read() as s:
        return await require(s, "task", id)


async def test_sixty_batch_limit_starts_another_cycle_without_completing_task(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    async with jobs.db.transaction() as s:
        for index in range(60):
            await put(
                s,
                "command",
                {
                    "id": f"search-cycle-{index}",
                    "taskId": task["id"],
                    "type": "search",
                    "status": "completed",
                    "createdAt": f"2026-11-15T12:{index // 60:02d}:{index % 60:02d}+08:00",
                    "args": {"groupId": "frontend", "query": "前端工程师"},
                    "result": {"ok": True, "meta": {}},
                },
            )
    next_state = await jobs.agent.observe(
        {
            "taskId": task["id"],
            "phase": "decide",
            "cycleStartSearchCount": 0,
            "history": [],
        }
    )
    assert next_state["phase"] == "decide"
    assert next_state["cycleStartSearchCount"] == 60
    assert "自动继续下一轮" in next_state["observation"]["cycleNotice"]
    assert next_state["observation"]["batchesRemaining"] == 60
    assert (await current(jobs, task["id"]))["status"] != "completed"


async def test_old_sixty_batch_completion_can_be_resumed(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    async with jobs.db.transaction() as s:
        task = await require(s, "task", task["id"])
        task.update(
            status="completed",
            stage="done",
            agentConclusion="已达到本轮60批读取上限",
            searchProgress={
                "target": 2,
                "found": 1,
                "groups": [{"id": "frontend", "name": "前端", "target": 2, "found": 1}],
            },
        )
        await put(s, "task", task)
        await put(
            s,
            "command",
            {
                "id": "prior-search",
                "taskId": task["id"],
                "type": "search",
                "status": "completed",
                "createdAt": now(),
                "args": {"groupId": "frontend", "query": "前端工程师"},
                "result": {"ok": True, "meta": {}},
            },
        )
    dashboard = await jobs.dashboard("live")
    assert next(value for value in dashboard["tasks"] if value["id"] == task["id"])[
        "canContinueSearch"
    ]
    resumed = await jobs.task_action(task["id"], "resume")
    assert resumed["status"] == "in_progress"
    assert resumed["agentEpoch"] == task["agentEpoch"] + 1


async def test_real_graph_checkpoints_tool_output_and_model_changes_query(container, monkeypatch):
    jobs = container.jobs
    actions = AsyncMock(
        side_effect=[
            decision(
                "search_jobs",
                {"groupId": "frontend", "query": "前端工程师", "reason": "先读取首批"},
            ),
            decision(
                "search_jobs",
                {
                    "groupId": "frontend",
                    "query": "Web前端",
                    "reason": "首批多数重复且无新增，换相关词",
                },
            ),
        ]
    )
    monkeypatch.setattr(jobs.provider, "search_decision", actions)
    task = await jobs.create_task(TaskInput(prompt="上海前端20-30K找2个，注意换词去重"))
    immutable_plan = copy.deepcopy(task["searchPlan"])
    await jobs.agent.step(task["id"])
    first = await jobs.next_command()
    async with AsyncSqliteSaver.from_conn_string(str(jobs.agent.checkpoints)) as saver:
        snapshot = await jobs.agent.graph(saver).aget_state(
            {"configurable": {"thread_id": task["id"]}}
        )
        assert snapshot.interrupts[0].value["commandId"] == first["id"]
    await empty_batch(jobs, first)
    await jobs.agent.step(task["id"])
    second = await jobs.next_command()
    assert second["args"]["query"] == "Web前端"
    observed = actions.await_args.args[1]
    assert observed["lastBatch"]["newVerified"] == 0
    assert observed["lastBatch"]["pageResult"]["duplicateCount"] == 35
    assert observed["queries"]["frontend"][0]["exhausted"]
    history = actions.await_args.args[2]
    assert history[-1]["role"] == "tool"
    assert history[-1]["tool_call_id"] == history[-2]["tool_calls"][0]["id"]
    assert json.loads(history[-1]["content"])["query"] == "前端工程师"
    assert (await current(jobs, task["id"]))["searchPlan"] == immutable_plan
    async with jobs.db.read() as s:
        assert len(await items(s, "agent_call")) == 2
    # Calling the scheduler again while a batch is leased cannot call the model again.
    await jobs.agent.step(task["id"])
    assert actions.await_count == 2
    actions.side_effect = [
        decision(
            "search_jobs",
            {
                "groupId": "frontend",
                "query": "React开发",
                "reason": "第二批也读完，继续换词",
            },
        )
    ]
    await empty_batch(jobs, second)
    await jobs.agent.step(task["id"])
    assert actions.await_args.args[1]["lastBatch"]["query"] == "Web前端"


async def test_restart_resumes_graph_with_saved_tool_observation(container, monkeypatch):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    await jobs.agent.step(task["id"])
    first = await jobs.next_command()
    await empty_batch(jobs, first)
    restarted = await build_container(jobs.config)
    try:
        restarted.jobs.bridge.update(lastSeen=now(), ready=True)
        await restarted.jobs.task_action(task["id"], "resume")
        actions = AsyncMock(
            return_value=decision(
                "search_jobs",
                {
                    "groupId": "frontend",
                    "query": "React前端",
                    "reason": "原搜索词已读完，换关键词",
                },
            )
        )
        monkeypatch.setattr(restarted.jobs.provider, "search_decision", actions)
        await restarted.jobs.agent.step(task["id"])
        second = await restarted.jobs.next_command()
        assert second["args"]["query"] == "React前端"
        assert actions.await_args.args[1]["lastBatch"]["query"] == "前端工程师"
        commands = await restarted.jobs.commands()
        assert len([c for c in commands if c["type"] == "search"]) == 2
    finally:
        await restarted.db.close()


async def test_model_call_does_not_lock_rename_and_canceled_decision_cannot_dispatch(
    container, monkeypatch
):
    jobs = container.jobs
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(*args):
        entered.set()
        await release.wait()
        return decision("search_jobs", {"groupId": "frontend", "query": "前端", "reason": "测试"})

    monkeypatch.setattr(jobs.provider, "search_decision", blocked)
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    worker = asyncio.create_task(jobs.agent.step(task["id"]))
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.wait_for(jobs.rename_conversation(task["conversationId"], "快速改名"), 0.5)
    await asyncio.wait_for(jobs.task_action(task["id"], "cancel"), 0.5)
    release.set()
    await worker
    assert (await current(jobs, task["id"]))["status"] == "canceled"
    assert await jobs.commands() == []


async def test_invalid_tools_cannot_lower_salary_skip_rotation_or_finish_early(
    container, monkeypatch
):
    jobs = container.jobs
    invalid = decision(
        "search_jobs",
        {
            "groupId": "frontend",
            "query": "前端",
            "reason": "放宽薪资",
            "salaryMin": 0,
        },
    )
    monkeypatch.setattr(
        jobs.provider,
        "search_decision",
        AsyncMock(
            side_effect=[
                invalid,
                decision("search_jobs", {"groupId": "other", "query": "前端", "reason": "换组"}),
                decision("finish_search", {"reason": "不找了"}),
            ]
        ),
    )
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    await jobs.agent.step(task["id"])
    status = await current(jobs, task["id"])
    assert status["status"] == "required_action" and status["stage"] == "agent_error"
    assert status["searchPlan"]["groups"][0]["salaryMin"] == 20
    assert await jobs.commands() == []


async def test_failed_model_pauses_without_retry_and_explicit_resume_recovers(
    container, monkeypatch
):
    jobs = container.jobs
    fail = AsyncMock(side_effect=ValueError("模型不支持工具"))
    monkeypatch.setattr(jobs.provider, "search_decision", fail)
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    await jobs.agent.step(task["id"])
    await jobs.agent.step(task["id"])
    assert fail.await_count == 1
    assert (await current(jobs, task["id"]))["stage"] == "agent_error"
    action = AsyncMock(
        return_value=decision(
            "search_jobs",
            {
                "groupId": "frontend",
                "query": "前端",
                "reason": "已恢复工具调用",
            },
        )
    )
    monkeypatch.setattr(jobs.provider, "search_decision", action)
    await jobs.task_action(task["id"], "resume")
    await jobs.agent.step(task["id"])
    assert (await jobs.next_command())["args"]["query"] == "前端"


async def test_tool_commit_replay_does_not_duplicate_browser_commands(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    state = {"taskId": task["id"]}
    state.update(await jobs.agent.observe(state))
    state.update(await jobs.agent.decide(state))
    first = await jobs.agent.act(state)
    replay = await jobs.agent.act(state)
    assert first["commandId"] == replay["commandId"]
    assert len(await jobs.commands()) == 1


async def test_native_provider_sends_tools_and_preserves_protocol_history(container, monkeypatch):
    jobs = container.jobs
    monkeypatch.setattr(
        jobs.provider, "search_decision", Provider.search_decision.__get__(jobs.provider)
    )
    requested = decision("search_jobs", {"groupId": "frontend", "query": "前端", "reason": "首批"})
    transport = AsyncMock(
        return_value={"choices": [{"message": requested["message"]}], "usage": {"total_tokens": 20}}
    )
    monkeypatch.setattr(jobs.provider, "request", transport)
    observation = {"request": "上海前端", "hardPlan": {}, "allowedGroups": ["frontend"]}
    result = await jobs.provider.search_decision(await jobs.settings(True), observation, [])
    assert result["name"] == "search_jobs" and result["usage"]["total_tokens"] == 20
    payload = transport.await_args.args[1]
    assert payload["tool_choice"] == "required" and "response_format" not in payload
    assert [tool["function"]["name"] for tool in payload["tools"]] == [
        "search_jobs",
        "finish_search",
    ]
    history = jobs.agent.tool_result(result, {"newVerified": 0})
    await jobs.provider.search_decision(await jobs.settings(True), observation, history)
    assert transport.await_args.args[1]["messages"][2:4] == history
    transport.return_value = {"choices": [{"message": {"content": "随便搜索一下"}}]}
    with pytest.raises(ValueError, match="连续两次.*未返回搜索工具调用"):
        await jobs.provider.search_decision(await jobs.settings(True), observation, [])


async def test_worker_wakes_on_commit_and_stays_idle_between_batches(container):
    jobs = container.jobs
    worker = asyncio.create_task(jobs.agent.loop())
    try:
        task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
        for _ in range(100):
            if await jobs.commands():
                break
            await asyncio.sleep(0.02)
        assert len(await jobs.commands()) == 1
        assert jobs.provider.search_decision.await_count == 1
        await asyncio.sleep(0.1)
        assert jobs.provider.search_decision.await_count == 1
        search = await jobs.next_command()
        await jobs.command_result(
            search["id"],
            {
                "ok": True,
                "uncertain": False,
                "data": [job_row("one")],
                "meta": {"stopReason": "target_reached"},
            },
        )
        detail = await jobs.next_command()
        assert detail["type"] == "detail"
        assert jobs.provider.search_decision.await_count == 1
        assert task["agentRuntime"] == "langgraph"
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def native_response(calls, finish_reason="tool_calls", content=None):
    return {
        "id": "response-test",
        "model": "deepseek-flash",
        "choices": [
            {
                "message": {"role": "assistant", "content": content, "tool_calls": calls},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"total_tokens": 100},
    }


def native_call(id, group="frontend", query="前端工程师"):
    call = decision(
        "search_jobs", {"groupId": group, "query": query, "reason": "按分组轮换批量搜索"}
    )["message"]["tool_calls"][0]
    call["id"] = id
    return call


async def test_three_valid_native_tools_are_not_misreported_as_unsupported(container, monkeypatch):
    jobs = container.jobs
    monkeypatch.setattr(
        jobs.provider, "search_decision", Provider.search_decision.__get__(jobs.provider)
    )
    calls = [
        native_call("front"),
        native_call("full", "fullstack", "全栈工程师"),
        native_call("ai", "ai", "AI应用开发"),
    ]
    transport = AsyncMock(return_value=native_response(calls))
    monkeypatch.setattr(jobs.provider, "request", transport)
    task = await jobs.create_task(TaskInput(prompt="上海前端、全栈、AI各50个，穿插着批量找"))
    await jobs.agent.step(task["id"])
    first = await jobs.next_command()
    assert first["args"]["groupId"] == "frontend"
    assert transport.await_count == 1
    assert len(await jobs.commands()) == 1
    await empty_batch(jobs, first)
    transport.return_value = native_response([native_call("next", query="Web前端")])
    await jobs.agent.step(task["id"])
    next_command = await jobs.next_command()
    assert next_command["args"]["query"] == "Web前端"
    messages = transport.await_args.args[1]["messages"]
    previous = next(i for i, row in enumerate(messages) if row["role"] == "assistant")
    replies = messages[previous + 1 : previous + 4]
    assert [row["tool_call_id"] for row in replies] == ["front", "full", "ai"]
    assert json.loads(replies[0]["content"])["pageResult"]["duplicateCount"] == 35
    assert all(json.loads(row["content"])["executed"] is False for row in replies[1:])
    assert (await current(jobs, task["id"]))["status"] != "required_action"


async def test_missing_native_tool_retries_once_and_accounts_for_usage(container, monkeypatch):
    jobs = container.jobs
    monkeypatch.setattr(
        jobs.provider, "search_decision", Provider.search_decision.__get__(jobs.provider)
    )
    transport = AsyncMock(
        side_effect=[
            native_response([], "stop", "我会帮您寻找符合条件的岗位"),
            native_response([native_call("repaired")]),
        ]
    )
    monkeypatch.setattr(jobs.provider, "request", transport)
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    await jobs.agent.step(task["id"])
    assert (await jobs.next_command())["args"]["groupId"] == "frontend"
    assert transport.await_count == 2
    async with jobs.db.read() as s:
        call = (await items(s, "agent_call"))[0]
    assert call["usage"]["total_tokens"] == 200
    assert [d["toolCount"] for d in call["output"]["responseDiagnostics"]] == [0, 1]
    assert "没有执行任何工具" in transport.await_args.args[1]["messages"][-1]["content"]


async def test_two_bad_native_responses_pause_and_save_diagnostics_then_resume(
    container, monkeypatch
):
    jobs = container.jobs
    monkeypatch.setattr(
        jobs.provider, "search_decision", Provider.search_decision.__get__(jobs.provider)
    )
    transport = AsyncMock(return_value=native_response([], "stop", "稍等"))
    monkeypatch.setattr(jobs.provider, "request", transport)
    task = await jobs.create_task(TaskInput(prompt="上海前端找2个"))
    await jobs.agent.step(task["id"])
    assert transport.await_count == 2
    assert await jobs.commands() == []
    paused = await current(jobs, task["id"])
    assert paused["stage"] == "agent_error" and "模型是否支持" not in paused["message"]
    async with jobs.db.read() as s:
        audit = (await items(s, "agent_call"))[0]
    assert audit["status"] == "failed" and len(audit["diagnostics"]) == 2
    assert [d["finishReason"] for d in audit["diagnostics"]] == ["stop", "stop"]
    transport.return_value = native_response([native_call("after-resume")])
    await jobs.task_action(task["id"], "resume")
    await jobs.agent.step(task["id"])
    assert await jobs.next_command()
    assert transport.await_count == 3


async def test_truncated_call_is_never_executed_and_retry_has_more_output_budget(
    container, monkeypatch
):
    jobs = container.jobs
    transport = AsyncMock(
        side_effect=[
            native_response([native_call("truncated")], "length"),
            native_response([native_call("complete")]),
        ]
    )
    monkeypatch.setattr(jobs.provider, "request", transport)
    output = await Provider.search_decision(
        jobs.provider, await jobs.settings(True), {"request": "上海前端", "hardPlan": {}}, []
    )
    assert output["selectedToolCallId"] == "complete"
    assert transport.await_args_list[0].args[1]["max_tokens"] == 1000
    assert transport.await_args_list[1].args[1]["max_tokens"] == 2000


@pytest.mark.parametrize("bad", ["bad-json", "duplicate-ids"])
async def test_invalid_multi_tool_protocol_is_bounded_and_never_silently_dropped(
    container, monkeypatch, bad
):
    jobs = container.jobs
    calls = [native_call("one"), native_call("two")]
    if bad == "bad-json":
        calls[1]["function"]["arguments"] = '{"groupId":'
    else:
        calls[1]["id"] = "one"
    transport = AsyncMock(return_value=native_response(calls))
    monkeypatch.setattr(jobs.provider, "request", transport)
    with pytest.raises(ToolResponseError) as caught:
        await Provider.search_decision(
            jobs.provider, await jobs.settings(True), {"request": "上海前端", "hardPlan": {}}, []
        )
    assert transport.await_count == 2 and len(caught.value.diagnostics) == 2


def test_history_keeps_all_tool_replies_together_after_mixed_single_and_multi_turns():
    history = []
    for turn, count in enumerate([3, 1, 2, 1, 3, 1]):
        calls = [native_call(f"{turn}-{index}") for index in range(count)]
        action = {"message": {"role": "assistant", "content": None, "tool_calls": calls}}
        from app.domain.search_agent import SearchAgent

        history += SearchAgent.tool_result(action, {"newVerified": 2})
        history = trim_tool_history(history)
    assert len([row for row in history if row["role"] == "assistant"]) == 4
    expected = []
    for row in history:
        if row["role"] == "assistant":
            assert not expected
            expected = [c["id"] for c in row["tool_calls"]]
        else:
            assert row["tool_call_id"] == expected.pop(0)
    assert not expected
