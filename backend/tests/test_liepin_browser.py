import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio

from app.composition import build_container
from app.core.config import Settings
from app.domain.chat import ChatDecision
from app.domain.schemas import Criteria, JobInput, SearchPlan, SettingsInput, TaskInput
from app.domain.search import job_criteria
from app.infra.db import items, put, require
from app.infra.liepin_browser import HOME, MESSAGES, PAGINATION, PROBE, SEND_GREETING


def liepin_plan(**changes):
    return {
        "city": "上海",
        "total": 150,
        "groups": [
            {
                "id": "fullstack",
                "name": "全栈工程师",
                "roles": ["全栈工程师"],
                "queries": ["全栈工程师", "全栈开发"],
                "count": 75,
                "salaryMin": 25,
                "salaryMax": 40,
            },
            {
                "id": "ai",
                "name": "AI应用工程师",
                "roles": ["AI应用", "Agent", "智能体", "大模型应用"],
                "queries": ["AI应用", "AI Agent", "智能体", "大模型应用"],
                "count": 75,
                "salaryMin": 25,
                "salaryMax": 40,
            },
        ],
        **changes,
    }


@pytest_asyncio.fixture
async def liepin_container(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    await container.jobs.save_settings(SettingsInput(apiKey="fixture-key"))
    yield container
    await container.db.close()


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("waiting_login", "queued"),
        ("disconnected", "queued"),
        ("legacy_login", "queued"),
        ("verification_required", "required_action"),
        ("page_unavailable", "required_action"),
        ("manual_pause", "required_action"),
        ("restart", "required_action"),
        ("deleted_conversation", "required_action"),
        ("cancel", "canceled"),
    ],
)
async def test_confirmed_login_resumes_only_connection_waits_in_the_original_conversation(
    liepin_container, reason, expected
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(prompt="找50个AI应用岗位", connector="liepin", criteria=Criteria())
    )
    async with jobs.db.transaction() as session:
        current = await require(session, "task", task["id"])
        current.update(status="required_action", stage="liepin")
        if reason == "legacy_login":
            current["message"] = MESSAGES["waiting_login"]
        elif reason == "restart":
            current["message"] = "服务已重启。连接猎聘后可以继续原任务。"
        else:
            current["liepinSearch"]["waitingFor"] = reason
        if reason == "manual_pause":
            current["stage"] = "paused"
            current["liepinSearch"]["waitingFor"] = "waiting_login"
        elif reason == "cancel":
            current.update(status="canceled", stage="canceled")
        elif reason == "deleted_conversation":
            current["conversationDeletedAt"] = "2026-11-25T12:00:00+08:00"
            current["liepinSearch"]["waitingFor"] = "waiting_login"
        await put(session, "task", current)
        before = json.loads(json.dumps(current))

    browser.page = SimpleNamespace(
        url=HOME, is_closed=lambda: False, evaluate=AsyncMock(return_value="connected")
    )
    await browser.probe()
    await browser.probe()  # Polling again must not repeat the resume or reset progress.
    async with jobs.db.read() as session:
        after = await require(session, "task", task["id"])
        assert len(await items(session, "task")) == 1
    assert after["status"] == expected
    for key in ("conversationId", "source", "criteria", "counts"):
        assert after[key] == before[key]
    assert after["liepinSearch"]["index"] == before["liepinSearch"]["index"]
    assert after["liepinSearch"]["queries"] == before["liepinSearch"]["queries"]
    if expected == "queued":
        assert after["agentEpoch"] == before.get("agentEpoch", 0) + 1
        assert "waitingFor" not in after["liepinSearch"]
    else:
        assert after == before
    assert not await jobs.commands()


async def test_login_recovery_wakes_waiting_task_without_plugin_page_polling(liepin_container):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(prompt="找AI应用岗位", connector="liepin", criteria=Criteria())
    )
    await browser.step(task)
    async with jobs.db.read() as session:
        paused = await require(session, "task", task["id"])
    assert paused["liepinSearch"]["waitingFor"] == "disconnected"
    browser.page = SimpleNamespace(
        url=HOME, is_closed=lambda: False, evaluate=AsyncMock(return_value="connected")
    )
    browser.next_read = time.monotonic() + 60
    worker = asyncio.create_task(browser.loop())
    try:
        async with asyncio.timeout(3):
            while True:
                async with jobs.db.read() as session:
                    resumed = await require(session, "task", task["id"])
                if resumed["status"] == "queued":
                    break
                await asyncio.sleep(0.01)
        assert resumed["conversationId"] == task["conversationId"]
        assert resumed["liepinSearch"]["index"] == 0
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


@pytest.mark.parametrize("read_kind", ["list", "detail"])
@pytest.mark.parametrize("recovers", [True, False])
async def test_navigation_waits_for_account_header_before_deciding_login_is_required(
    liepin_container, read_kind, recovers
):
    browser = liepin_container.liepin_browser
    row = {
        "platform": "liepin",
        "externalId": "123",
        "url": "https://www.liepin.com/job/123.shtml",
        "title": "AI应用开发工程师",
        "company": "测试公司",
        "city": "上海",
        "salaryText": "25–40K",
        "description": "开发大模型应用，负责 RAG 检索与 Agent 工具调用。" * 5,
    }
    path = "/city-sh/zhaopin/"
    page = SimpleNamespace(
        url=(
            row["url"]
            if read_kind == "detail"
            else "https://www.liepin.com/city-sh/zhaopin/?key=AI&dq=020&salary=25%2440"
        )
    )
    probes = 0

    async def evaluate(script, *_):
        nonlocal probes
        if script == PROBE:
            probes += 1
            return "connected" if recovers and probes > 1 else "waiting_login"
        return {"jobs": [row]}

    page.evaluate = AsyncMock(side_effect=evaluate)
    if read_kind == "detail":
        result = await browser.read_detail(page, "123")
    else:
        result = await browser.read_results(page, "AI", path, "020", "25$40", "30$48")
    if recovers:
        assert result is not None
        assert probes == 2
    else:
        assert result is None
        assert browser.status == "waiting_login"
        assert probes == 5
        assert all(call.args[0] == PROBE for call in page.evaluate.await_args_list)


@pytest.mark.parametrize("with_failed_history", [False, True])
async def test_live_liepin_chat_receives_capabilities_and_creates_multirole_search(
    liepin_container, monkeypatch, with_failed_history
):
    jobs = liepin_container.jobs
    cid = None
    if with_failed_history:
        # Reproduce the stale assistant conclusion in the reported conversation.
        monkeypatch.setattr(
            jobs.provider,
            "route_message",
            AsyncMock(
                return_value=ChatDecision(action="reply", text="猎聘暂不支持这些条件的组合筛选")
            ),
        )
        previous = await jobs.chat.send(
            TaskInput(prompt="在猎聘找上海25–40K的全栈和AI应用岗位", connector="liepin")
        )
        cid = previous["conversationId"]

    from app.ai.provider import Provider

    monkeypatch.setattr(
        jobs.provider, "route_message", Provider.route_message.__get__(jobs.provider)
    )
    call = AsyncMock(return_value=liepin_plan())
    monkeypatch.setattr(jobs.provider, "call", call)
    selection = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "search1",
                "type": "function",
                "function": {"name": "search_jobs", "arguments": "{}"},
            }
        ],
    }
    transport = AsyncMock(
        side_effect=[
            {"choices": [{"message": selection}]},
            {"choices": [{"message": {"role": "assistant", "content": "猎聘搜索已创建。"}}]},
        ]
    )
    monkeypatch.setattr(jobs.provider, "request", transport)
    prompt = "找上海 25–40K 的全栈和 AI 应用工程师岗位"
    result = await jobs.chat.send(TaskInput(prompt=prompt, connector="liepin", conversationId=cid))
    assert result["kind"] == "search"
    task = result["task"]
    assert task["source"] == "liepin"
    assert task["status"] == "queued"
    assert task["parser"] == "model"
    assert task["criteria"]["city"] == "上海"
    assert (task["criteria"]["salaryMin"], task["criteria"]["salaryMax"]) == (25, 40)
    assert "全栈工程师" in task["criteria"]["roles"]
    assert "AI应用" in task["criteria"]["roles"]
    assert task["liepinSearch"]["queries"] == [
        "全栈工程师",
        "全栈开发",
        "AI应用",
        "AI Agent",
        "智能体",
        "大模型应用",
    ]
    assert task["liepinSearch"]["plan"] == SearchPlan.model_validate(liepin_plan()).model_dump()
    assert "agentRuntime" not in task
    assert not await jobs.commands()
    routing = json.loads(transport.await_args_list[0].args[1]["messages"][1]["content"])
    planning = call.await_args.args[2]
    for data in (routing, planning):
        assert data["capabilities"]["connector"] == "liepin"
        assert "上海" in data["capabilities"]["cities"]
        assert "合肥" in data["capabilities"]["cities"]
        assert "salaryMin" in data["capabilities"]["filters"]
        assert data["capabilities"]["multipleRoles"] is True
    assert routing["context"]["connector"] == planning["connector"] == "liepin"
    assert planning["request"] == prompt
    if with_failed_history:
        assert any(
            "暂不支持" in (message.get("content") or "")
            for message in transport.await_args_list[0].args[1]["messages"]
        )
    assert (await jobs.conversation(result["conversationId"]))["tasks"][0]["id"] == task["id"]


async def test_platform_name_in_unsupported_gets_capability_correction(
    liepin_container, monkeypatch
):
    jobs = liepin_container.jobs
    call = AsyncMock(side_effect=[liepin_plan(unsupported=["猎聘"]), liepin_plan()])
    monkeypatch.setattr(jobs.provider, "call", call)
    task = await jobs.create_task(
        TaskInput(prompt="在猎聘找上海25–40K的全栈和AI应用岗位", connector="liepin")
    )
    assert task["source"] == "liepin" and task["status"] == "queued"
    assert call.await_count == 2
    feedback = call.await_args.args[2]["validationFeedback"]
    assert "平台本身不是筛选条件" in feedback
    assert "组合已支持" in feedback


async def test_true_unsupported_liepin_condition_is_not_silently_dropped(
    liepin_container, monkeypatch
):
    jobs = liepin_container.jobs
    call = AsyncMock(return_value=liepin_plan(unsupported=["公司规模500人以上"]))
    monkeypatch.setattr(jobs.provider, "call", call)
    with pytest.raises(ValueError, match="暂不支持.*公司规模"):
        await jobs.create_task(
            TaskInput(prompt="在猎聘找上海全栈，公司规模500人以上", connector="liepin")
        )
    assert not (await jobs.dashboard("live"))["tasks"]


async def test_liepin_resumes_legacy_search_with_native_filters_per_group(
    liepin_container, monkeypatch
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    plan = liepin_plan()
    plan["groups"][1].update(salaryMin=30, salaryMax=45)
    monkeypatch.setattr(jobs.provider, "call", AsyncMock(return_value=plan))
    task = await jobs.create_task(
        TaskInput(prompt="找上海全栈25–40K，AI应用30–45K", connector="liepin")
    )
    # Simulate a saved task created before the browser stored a group per keyword.
    async with jobs.db.transaction() as session:
        del task["liepinSearch"]["groupIds"]
        await put(session, "task", task)
    page = SimpleNamespace(url=HOME, is_closed=lambda: False)

    async def navigate(url, **_kwargs):
        assert urlparse(url).path == "/city-sh/zhaopin/"
        page.url = url

    page.goto = AsyncMock(side_effect=navigate)
    page.evaluate = AsyncMock(return_value="connected")
    browser.page = page
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(browser, "read_results", read)
    expected_queries = task["liepinSearch"]["queries"]
    for _query in expected_queries:
        await browser.step(task)
        task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert [args.args[1] for args in read.await_args_list] == expected_queries
    assert [parse_qs(urlparse(args.args[0]).query) for args in page.goto.await_args_list] == [
        {"key": [query], "dq": ["020"], "salary": [monthly], "salaryCode": [annual]}
        for query, (monthly, annual) in zip(
            expected_queries, [("25$40", "30$48")] * 2 + [("30$45", "36$54")] * 4, strict=True
        )
    ]
    assert task["status"] == "completed"
    assert not await jobs.commands()


async def test_liepin_searches_hefei_with_native_city_and_salary_filters(
    liepin_container, monkeypatch
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    plan = {
        "city": "合肥",
        "total": 1,
        "excludes": ["外包", "中科贵专"],
        "groups": [
            {
                "id": "qa",
                "name": "测试工程师",
                "roles": ["测试工程师"],
                "queries": ["测试工程师"],
                "count": 1,
                "salaryMin": 8,
                "salaryMax": 12,
            }
        ],
    }
    monkeypatch.setattr(jobs.provider, "call", AsyncMock(return_value=plan))
    task = await jobs.create_task(
        TaskInput(
            prompt="帮我找猎聘合肥的测试岗位，8-12K，不要外包，也不要中科贵专",
            connector="liepin",
        )
    )
    assert task["criteria"]["city"] == "合肥"
    assert task["criteria"]["excludes"] == ["外包", "中科贵专"]

    page = SimpleNamespace(url=HOME, is_closed=lambda: False)
    page.goto = AsyncMock(side_effect=lambda url, **_: setattr(page, "url", url))
    page.evaluate = AsyncMock(return_value="connected")
    browser.page = page
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(browser, "read_results", read)

    await browser.step(task)

    requested_url = page.goto.await_args.args[0]
    assert urlparse(requested_url).path == "/city-hf/zhaopin/"
    assert parse_qs(urlparse(requested_url).query) == {
        "key": ["测试工程师"],
        "dq": ["080020"],
        "salary": ["8$12"],
        "salaryCode": ["9$15"],
    }
    read.assert_awaited_once_with(
        page,
        "测试工程师",
        "/city-hf/zhaopin/",
        "080020",
        "8$12",
        "9$15",
    )


async def test_liepin_applies_salary_for_each_role_and_keeps_plan_for_followups(
    liepin_container, monkeypatch
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    plan = liepin_plan()
    plan["groups"][0].update(salaryMin=20, salaryMax=30)
    plan["groups"][1].update(salaryMin=35, salaryMax=40)
    call = AsyncMock(return_value=plan)
    monkeypatch.setattr(jobs.provider, "call", call)
    task = await jobs.create_task(
        TaskInput(prompt="上海全栈20–30K，AI应用35–40K", connector="liepin")
    )
    row = {"platform": "liepin", "company": "测试公司", "city": "上海", "salaryText": "25–30K"}
    rows = [
        {
            **row,
            "externalId": id,
            "url": f"https://www.liepin.com/job/{id}.shtml",
            "title": title,
            "city": city,
            "salaryText": salary,
        }
        for id, title, city, salary in [
            ("1", "全栈工程师", "上海", "20–30K"),
            ("2", "AI应用开发工程师", "上海", "35–40K"),
            ("3", "AI应用开发工程师", "上海", "25–30K"),
            ("4", "全栈工程师", "上海", "35–40K"),
            ("5", "前端工程师", "上海", "25–30K"),
            ("6", "全栈工程师", "北京", "25–30K"),
            ("7", "全栈工程师", "上海", "面议"),
            ("8", "全栈工程师", "", "25–30K"),
        ]
    ]
    await browser.settle(task, rows=rows)
    dashboard = await jobs.dashboard("live")
    saved = {job["externalId"]: job for job in dashboard["jobs"]}
    assert set(saved) == {"1", "2"}
    task = dashboard["tasks"][0]
    assert task["counts"]["collected"] == 2
    assert job_criteria(task, saved["1"]).salaryMax == 30
    assert job_criteria(task, saved["2"]).salaryMin == 35
    await jobs.task_action(task["id"], "cancel")
    await jobs.create_task(
        TaskInput(
            prompt="继续按上面的条件找", connector="liepin", conversationId=task["conversationId"]
        )
    )
    request = call.await_args.args[2]["request"]
    assert "已有搜索计划" in request
    assert '"salaryMin":35' in request
    assert '"全栈工程师"' in request


@pytest.mark.asyncio
async def test_liepin_chat_pauses_for_connection_then_saves_results_in_same_conversation(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.liepin_browser
    try:
        await jobs.save_settings(SettingsInput(apiKey="fixture-key"))
        monkeypatch.setattr(
            jobs.provider,
            "route_message",
            AsyncMock(
                side_effect=[
                    ChatDecision(
                        action="tools",
                        tool_message={
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "search1",
                                    "type": "function",
                                    "function": {"name": "search_jobs", "arguments": "{}"},
                                }
                            ],
                        },
                    ),
                    ChatDecision(action="reply", text="猎聘搜索已排队。"),
                ]
            ),
        )
        result = await jobs.chat.send(
            TaskInput(
                prompt="在猎聘找上海前端岗位",
                connector="liepin",
                criteria=Criteria(roles=["前端工程师"], salaryMin=25, salaryMax=40, budget=1),
            )
        )
        task = result["task"]
        await browser.step(task)
        cid = result["conversationId"]
        assert (await jobs.conversation(cid))["tasks"][0]["status"] == "required_action"

        page = SimpleNamespace(url=HOME, is_closed=lambda: False)

        async def navigate(url, **_kwargs):
            page.url = url
            if url == row["url"]:
                return
            assert urlparse(url).path == "/city-sh/zhaopin/"
            assert parse_qs(urlparse(url).query) == {
                "key": ["前端工程师"],
                "dq": ["020"],
                "salary": ["25$40"],
                "salaryCode": ["30$48"],
            }

        row = {
            "platform": "liepin",
            "externalId": "123",
            "url": "https://www.liepin.com/job/123.shtml",
            "title": "前端工程师",
            "company": "测试公司",
            "city": "上海",
            "salaryText": "25-40k",
        }
        description = "负责 React 和 TypeScript 应用开发，参与产品功能设计与开发。" * 4
        require_login_on_detail = True

        async def evaluate(script, args=None):
            if script == PROBE:
                if page.url == row["url"] and require_login_on_detail:
                    return "waiting_login"
                return "connected"
            if script == browser.filtered_results:
                assert args == {"city": "020", "monthly": "25$40", "annual": "30$48"}
                return {"jobs": [row, {**row, "externalId": "124", "city": "北京"}]}
            if script == browser.adapter:
                return {"jobs": [{**row, "description": description, "education": "本科"}]}
            if script == PAGINATION:
                return {"page": 0, "hasNext": True}
            return False

        page.goto = AsyncMock(side_effect=navigate)
        page.evaluate = AsyncMock(side_effect=evaluate)
        browser.page = page
        await jobs.refresh_browser_tasks()
        resumed = await jobs.resume_task(task["id"])
        # A redirect that drops the native salary filter must not read any cards.
        page.goto.side_effect = lambda *_args, **_kwargs: setattr(
            page, "url", "https://www.liepin.com/city-sh/zhaopin/?key=前端工程师&dq=020"
        )
        await browser.step(resumed)
        paused = (await jobs.conversation(cid))["tasks"][0]
        assert paused["status"] == "required_action"
        assert "未确认所选城市和薪资" in paused["message"]
        assert paused["liepinSearch"]["index"] == 0
        assert paused["counts"]["collected"] == 0
        assert all(call.args[0] == PROBE for call in page.evaluate.await_args_list)

        page.goto.side_effect = navigate
        resumed = await jobs.resume_task(task["id"])
        await browser.step(resumed)
        reading = (await jobs.conversation(cid))["tasks"][0]
        assert reading["status"] == "queued"
        assert reading["counts"] == {"collected": 1, "detailed": 0, "matched": 0}
        assert "0/1" in reading["message"]

        await browser.step(reading)
        paused = (await jobs.conversation(cid))["tasks"][0]
        assert paused["status"] == "required_action"
        assert "登录" in paused["message"]
        assert paused["counts"]["detailed"] == 0
        assert not any(call.args[0] == browser.adapter for call in page.evaluate.await_args_list)

        require_login_on_detail = False
        resumed = await jobs.resume_task(task["id"])
        await browser.step(resumed)
        completed = (await jobs.conversation(cid))["tasks"][0]
        assert completed["id"] == task["id"]
        assert completed["status"] == "completed"
        assert completed["counts"] == {"collected": 1, "detailed": 1, "matched": 1}
        assert "1/1" in completed["message"]
        assert not completed["canContinueSearch"]
        dashboard = await jobs.dashboard("live")
        assert len(dashboard["jobs"]) == 1
        assert dashboard["jobs"][0]["platform"] == "liepin"
        assert dashboard["jobs"][0]["description"] == description
        assert dashboard["jobs"][0]["education"] == "本科"
        assert dashboard["jobs"][0]["taskIds"] == [task["id"]]
        assert sum(call.args[0] == row["url"] for call in page.goto.await_args_list) == 1
        assert not await jobs.commands()
    finally:
        await container.db.close()


async def test_liepin_backfill_existing_task_preserves_results_and_rejects_stale_reads(
    liepin_container,
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(
            prompt="找上海前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"], salaryMin=25, salaryMax=40, budget=2),
        )
    )
    row = {
        "platform": "liepin",
        "externalId": "123",
        "url": "https://www.liepin.com/job/123.shtml",
        "title": "前端工程师",
        "company": "测试公司",
        "city": "上海",
        "salaryText": "25-40k",
    }
    cached = {**row, "externalId": "456", "url": "https://www.liepin.com/job/456.shtml"}
    cached["description"] = "维护 React 应用与组件库，参与设计和评审。" * 5
    async with jobs.db.transaction() as session:
        saved = await jobs.ingest(session, task, [row, cached])
        # A legacy task could finish when it reached its budget, with keywords left over.
        await jobs.finish_task(session, task)
    assert (await jobs.conversation(task["conversationId"]))["tasks"][0]["canContinueSearch"]

    resumed = await jobs.resume_task(task["id"])
    assert resumed["liepinSearch"]["index"] == 0
    assert resumed["liepinSearch"]["paths"]["0"]["exhausted"] is False
    assert "职位介绍" in resumed["message"]
    assert await browser.start_read(resumed, "读取职位介绍")
    await jobs.task_action(task["id"], "pause")
    replay = await jobs.resume_task(task["id"])
    detail = JobInput.model_validate(
        {**row, "description": "开发前端组件，参与页面性能优化和代码评审。" * 4}
    )
    await browser.settle(resumed, detail=(saved[0]["id"], detail))
    async with jobs.db.read() as session:
        assert not (await require(session, "job", saved[0]["id"]))["description"]

    page = SimpleNamespace(url=HOME, is_closed=lambda: False)

    async def navigate(url, **_kwargs):
        page.url = url

    async def evaluate(script):
        if script == PROBE:
            return "connected"
        assert script == browser.adapter
        return {"jobs": [detail.model_dump()]}

    page.goto = AsyncMock(side_effect=navigate)
    page.evaluate = AsyncMock(side_effect=evaluate)
    browser.page = page
    await browser.step(replay)
    page.goto.assert_awaited_once_with(row["url"], timeout=15000)
    dashboard = await jobs.dashboard("live")
    completed = dashboard["tasks"][0]
    assert completed["status"] == "completed"
    assert completed["counts"]["detailed"] == 2
    assert not completed["canContinueSearch"]
    assert {j["id"]: j["description"] for j in dashboard["jobs"]} == {
        saved[0]["id"]: detail.description,
        saved[1]["id"]: cached["description"],
    }


async def test_liepin_one_click_greeting_queues_native_send_and_confirms_delivery(
    liepin_container, monkeypatch
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(
            prompt="找上海前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"], salaryMin=25, salaryMax=40),
        )
    )
    row = {
        "platform": "liepin",
        "externalId": "321",
        "url": "https://www.liepin.com/job/321.shtml",
        "title": "前端工程师",
        "company": "测试公司",
        "city": "上海",
        "salaryText": "25-40k",
        "description": "负责 React 和 TypeScript 页面开发，参与产品功能建设、代码评审与性能优化。"
        * 4,
    }
    async with jobs.db.transaction() as session:
        saved = await jobs.ingest(session, task, [row])
    await jobs.patch_job(
        saved[0]["id"], {"greeting": "您好，我有相关 React 项目经验，希望进一步沟通。"}
    )

    queued = await jobs.contact_liepin(saved[0]["id"])
    assert queued["accepted"] == [saved[0]["id"]]
    command = (await jobs.commands())[0]
    assert command["type"] == "greet" and command["args"]["source"] == "liepin"
    assert command["status"] == "queued"
    with pytest.raises(ValueError, match="避免重复发送"):
        await jobs.contact_liepin(saved[0]["id"])

    page = SimpleNamespace(url=HOME, is_closed=lambda: False)
    page.goto = AsyncMock(side_effect=lambda url, **_: setattr(page, "url", url))
    page.bring_to_front = AsyncMock()

    async def evaluate(script, args=None):
        if script == PROBE:
            return "connected"
        assert script == SEND_GREETING
        assert args == {
            "text": command["args"]["text"],
            "title": row["title"],
            "company": row["company"],
        }
        return {"ok": True, "status": "sent", "message": "猎聘招呼已发送"}

    page.evaluate = AsyncMock(side_effect=evaluate)
    browser.page = page
    await browser.step_command(command)

    sent = (await jobs.commands())[0]
    dashboard = await jobs.dashboard("live")
    assert sent["status"] == "completed"
    assert sent["result"]["message"] == "猎聘招呼已发送"
    assert dashboard["jobs"][0]["status"] == "contacted"
    assert dashboard["contactBatches"][0]["counts"]["completed"] == 1
    assert page.goto.await_args.args[0] == row["url"]


def listing(external_id, *, full=False):
    return {
        "platform": "liepin",
        "externalId": str(external_id),
        "url": f"https://www.liepin.com/job/{external_id}.shtml",
        "title": "前端工程师",
        "company": f"测试公司{external_id}",
        "city": "上海",
        "salaryText": "25–40K",
        "description": "负责 React 和 TypeScript 应用开发，参与组件库开发、产品设计和性能优化。" * 4
        if full
        else "",
    }


async def test_liepin_paginates_until_verified_matches_reach_goal_and_preserves_resume_cursor(
    liepin_container,
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(
            prompt="找2个前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"], budget=2),
        )
    )
    page = SimpleNamespace(url=HOME, is_closed=lambda: False)
    page.goto = AsyncMock(side_effect=lambda url, **_: setattr(page, "url", url))
    read_pages = []

    async def evaluate(script, _args=None):
        if script == PROBE:
            return "connected"
        if script == browser.adapter:
            # The first JD fails the exact salary requirement. It must not fill the target.
            return {"jobs": [{**listing(1, full=True), "salaryText": "10–15K"}]}
        number = int(parse_qs(urlparse(page.url).query).get("currentPage", ["0"])[0])
        if script == PAGINATION:
            return {"page": number, "hasNext": True}
        assert script == browser.filtered_results
        read_pages.append(number)
        return {
            "jobs": [listing(1)] if number == 0 else [listing(1), listing(number + 1, full=True)]
        }

    page.evaluate = AsyncMock(side_effect=evaluate)
    browser.page = page
    await browser.step(task)
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["liepinSearch"]["paths"]["0"]["page"] == 1
    assert task["counts"] == {"collected": 1, "detailed": 0, "matched": 0}
    await browser.step(task)
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["status"] == "queued"
    assert task["counts"] == {"collected": 1, "detailed": 1, "matched": 0}
    assert task["searchSummary"]["remaining"] == 2
    await jobs.task_action(task["id"], "pause")
    resumed = await jobs.resume_task(task["id"])
    assert resumed["liepinSearch"]["paths"] == task["liepinSearch"]["paths"]
    await browser.step(resumed)
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["status"] == "queued"
    assert task["counts"]["matched"] == 1
    await browser.step(task)
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert read_pages == [0, 1, 2]
    assert task["status"] == "completed"
    assert task["counts"] == {"collected": 3, "detailed": 3, "matched": 2}
    assert task["searchSummary"]["targetReached"]
    assert "搜索目标已完成" in task["message"]
    assert not task["canContinueSearch"]
    assert not await jobs.commands()  # Search and draft generation never authorize sending.


async def test_liepin_only_marks_exhausted_with_explicit_last_page_evidence(liepin_container):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(
            prompt="找50个前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"], budget=50),
        )
    )
    await browser.settle(task, rows=[listing(1, full=True)])
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["status"] == "required_action"
    assert not task["searchSummary"]["exhausted"]
    task = await jobs.resume_task(task["id"])
    await browser.settle(
        task, rows=[listing(1, full=True)], pagination={"page": 0, "hasNext": False}
    )
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["status"] == "completed"
    assert task["searchSummary"] == {
        "target": 50,
        "found": 1,
        "remaining": 49,
        "pendingDetails": 0,
        "targetReached": False,
        "exhausted": True,
        "listOnly": False,
    }
    assert "还差 49" in task["message"]
    assert "目标已完成" not in task["message"]
    assert not task["canContinueSearch"]


async def test_legacy_short_search_can_resume_even_after_all_saved_jds_were_read(liepin_container):
    jobs = liepin_container.jobs
    task = await jobs.create_task(
        TaskInput(
            prompt="找50个前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"], budget=50),
        )
    )
    async with jobs.db.transaction() as session:
        await jobs.ingest(session, task, [listing(1, full=True)])
        task["liepinSearch"].pop("paths")
        task["liepinSearch"].update(index=1, detailsSettled=True)
        await jobs.finish_task(session, task)
    view = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert view["canContinueSearch"]
    resumed = await jobs.resume_task(task["id"])
    assert resumed["status"] == "queued"
    assert resumed["counts"] == {"collected": 1, "detailed": 1, "matched": 1}
    assert resumed["liepinSearch"]["index"] == 0
    assert resumed["liepinSearch"]["paths"] == {
        "0": {"page": 0, "exhausted": False, "seenIds": []},
    }


async def test_liepin_batch_send_uses_one_receipt_and_isolates_boss_queue_and_pacing(
    liepin_container,
    monkeypatch,
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(
            prompt="找前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"]),
        )
    )
    async with jobs.db.transaction() as session:
        saved = await jobs.ingest(session, task, [listing(1, full=True), listing(2, full=True)])
    for job in saved:
        await jobs.patch_job(
            job["id"], {"greeting": "您好，我有 React 和 TypeScript 项目经验，希望进一步沟通。"}
        )
    jobs.bridge.update(connected=True, armed=True)
    bridge = {**jobs.bridge_state(), "connected": True, "ready": True, "armed": True}
    monkeypatch.setattr(jobs, "bridge_state", lambda: bridge)
    pacing = AsyncMock()
    monkeypatch.setattr(jobs, "record_pacing", pacing)
    accepted = await jobs.contact([job["id"] for job in saved], task["id"])
    assert len(accepted["accepted"]) == 2
    assert accepted["batch"]["platform"] == "liepin"
    assert accepted["batch"]["counts"]["pending"] == 2
    assert await jobs.next_command() is None
    command = (await jobs.commands())[0]
    page = SimpleNamespace(url=HOME, is_closed=lambda: False)
    page.goto = AsyncMock(side_effect=lambda url, **_: setattr(page, "url", url))
    page.evaluate = AsyncMock(
        side_effect=lambda script, *_: (
            "connected"
            if script == PROBE
            else {
                "ok": True,
                "uncertain": False,
                "message": "猎聘已确认发送",
            }
        )
    )
    browser.page = page
    await browser.step_command(command)
    dashboard = await jobs.dashboard("live")
    assert len(dashboard["contactBatches"]) == 1
    assert dashboard["contactBatches"][0]["counts"]["completed"] == 1
    assert dashboard["quota"]["confirmed"] == 0
    pacing.assert_not_awaited()
    repeat = await jobs.contact([job["id"] for job in saved], task["id"])
    assert not repeat["accepted"]
    assert len(repeat["skipped"]) == 2
    assert len(await jobs.commands()) == 2


@pytest.mark.parametrize("boss_change", ["limit", "account", "access"])
async def test_boss_changes_never_cancel_an_authorized_liepin_batch(liepin_container, boss_change):
    jobs = liepin_container.jobs
    task = await jobs.create_task(
        TaskInput(
            prompt="找前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"]),
        )
    )
    async with jobs.db.transaction() as session:
        saved = await jobs.ingest(session, task, [listing(1, full=True)])
    await jobs.patch_job(
        saved[0]["id"], {"greeting": "您好，我有 React 项目开发经验，希望进一步沟通。"}
    )
    await jobs.contact([saved[0]["id"]], task["id"])
    if boss_change == "account":
        await jobs.observe_boss_account("another-boss-account")
    elif boss_change == "access":
        await jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", "BOSS 访问受限")
    else:
        await jobs.observe_contact_limit("BOSS 今日沟通已达上限")
    command = (await jobs.commands())[0]
    assert command["status"] == "queued"
    assert command["args"]["source"] == "liepin"
    assert command["accountKey"] == ""


async def test_closed_liepin_detail_is_recorded_then_search_continues_without_faking_a_jd(
    liepin_container,
):
    jobs, browser = liepin_container.jobs, liepin_container.liepin_browser
    task = await jobs.create_task(
        TaskInput(
            prompt="找2个前端岗位",
            connector="liepin",
            criteria=Criteria(roles=["前端工程师"], budget=2),
        )
    )
    await browser.settle(
        task, rows=[listing(1), listing(2, full=True)], pagination={"page": 0, "hasNext": True}
    )
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    page = SimpleNamespace(url=HOME, is_closed=lambda: False)
    page.goto = AsyncMock(side_effect=lambda url, **_: setattr(page, "url", url))
    page.evaluate = AsyncMock(
        side_effect=lambda script, *_: (
            "connected"
            if script == PROBE
            else {
                "jobs": [],
                "unavailable": {"externalId": "1", "reason": "该职位已暂停招聘"},
            }
        )
    )
    browser.page = page
    await browser.step(task)
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["status"] == "queued"
    assert task["counts"] == {"collected": 2, "detailed": 1, "matched": 1, "unavailable": 1}
    assert task["searchSummary"]["pendingDetails"] == 0
    assert task["searchSummary"]["remaining"] == 1
    async with jobs.db.read() as session:
        closed = next(j for j in await browser.task_jobs(session, task) if j["externalId"] == "1")
    assert closed["description"] == ""
    assert not browser.pending_detail(closed)
    assert not closed["match"]["eligible"]
    await browser.settle(
        task, rows=[listing(3, full=True)], pagination={"page": 1, "hasNext": True}
    )
    task = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert task["status"] == "completed"
    assert task["searchSummary"]["targetReached"]
    assert task["counts"]["detailed"] == 2
    assert task["counts"]["unavailable"] == 1
    assert "1 个已停止招聘" in task["message"]
