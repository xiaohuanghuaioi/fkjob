import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from app.composition import build_container
from app.core.config import Settings
from app.domain.matching import job_id
from app.domain.schemas import JobInput, SearchPlan, SettingsInput, TaskInput
from app.infra.db import items, now, put, require

PROMPT = (
    "帮我找50个前端工程师薪资20-30k 全栈工程师25k-30k也是50个 "
    "ai应用和ai agent开发也是50个 薪资也是25k-30k 反正总共150个岗位信息 base上海 "
    "然后不要一条一条的去找可以穿插着去找 因为boss算法也不知道把什么放在前面"
    "150个都按前面的可能有之前重复的"
)


def plan_output(count=50, **changes):
    return {
        "city": "上海",
        "total": count * 3,
        "strategy": "round_robin",
        "rotationRequested": True,
        "batchSize": 10,
        "excludeSeen": True,
        "groups": [
            {
                "id": id,
                "name": name,
                "roles": roles,
                "queries": queries,
                "count": count,
                "salaryMin": minimum,
                "salaryMax": 30,
            }
            for id, name, roles, queries, minimum in [
                ("frontend", "前端工程师", ["前端工程师"], ["前端工程师"], 20),
                ("fullstack", "全栈工程师", ["全栈工程师"], ["全栈工程师"], 25),
                ("ai", "AI应用 / AI Agent", ["AI应用", "Agent", "智能体"], ["AI应用", "Agent"], 25),
            ]
        ],
        **changes,
    }


def job_row(id, group="frontend", **changes):
    return {
        "externalId": f"/job_detail/{id}.html",
        "platform": "boss",
        "title": {"frontend": "前端工程师", "fullstack": "全栈工程师", "ai": "AI Agent开发工程师"}[
            group
        ],
        "company": "测试公司" + str(id),
        "city": "上海·浦东新区",
        "salaryText": "20-30K" if group == "frontend" else "25-30K",
        "description": "列表摘要",
        "url": f"https://www.zhipin.com/job_detail/{id}.html",
        **changes,
    }


@pytest_asyncio.fixture
async def container(tmp_path, monkeypatch):
    value = await build_container(Settings(data_dir=tmp_path))
    value.jobs.bridge.update(lastSeen=now(), ready=True, armed=False)
    original_next = value.jobs.next_command

    async def next_with_agent(**options):
        async with value.db.read() as session:
            tasks = await items(session, "task")
        for task in tasks:
            await value.jobs.agent.step(task["id"])
        return await original_next(**options)

    monkeypatch.setattr(value.jobs, "next_command", next_with_agent)
    yield value
    await value.db.close()


async def model_plan(container, monkeypatch, output=None):
    service = container.jobs
    await service.save_settings(SettingsInput(apiKey="test-key", searchBatchReview=False))
    call = AsyncMock(return_value=output or plan_output())
    monkeypatch.setattr(service.provider, "call", call)

    async def decide(settings, observation, history):
        for group in observation["allowedGroups"]:
            choices = [q for q in observation["queries"][group] if not q["exhausted"]]
            if choices:
                query = min(choices, key=lambda q: q["scanned"])["query"]
                return decision(
                    "search_jobs", {"groupId": group, "query": query, "reason": "按观察轮换搜索"}
                )
        return decision("finish_search", {"reason": "已尝试全部现有搜索词，没有更多符合条件的岗位"})

    monkeypatch.setattr(service.provider, "search_decision", AsyncMock(side_effect=decide))
    return call


def decision(name, arguments):
    import json

    return {
        "name": name,
        "arguments": arguments,
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_test",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
            ],
        },
        "usage": {"total_tokens": 123},
        "model": "test-model",
    }


async def result(service, command, rows=None, **changes):
    if command["type"] == "detail":
        payload = {
            "description": "负责 React TypeScript Python AI 应用研发，接口集成、组件设计、任务管理和自动化测试。"
            * 5
        }
    else:
        payload = rows or []
    await service.command_result(
        command["id"], {"ok": True, "uncertain": False, "data": payload, **changes}
    )
    await service.agent.step(command["taskId"])


async def test_model_receives_full_request_and_150_jobs_obey_independent_quotas(
    container, monkeypatch
):
    service = container.jobs
    call = await model_plan(container, monkeypatch)
    task = await service.create_task(TaskInput(prompt=PROMPT))
    assert task["parser"] == "model"
    assert call.await_args.args[2]["request"] == PROMPT
    assert task["searchPlan"]["total"] == 150
    searches, delivered = [], {"frontend": 0, "fullstack": 0, "ai": 0}
    for _ in range(220):
        command = await service.next_command()
        if not command:
            break
        if command["type"] == "search":
            group = command["args"]["groupId"]
            searches.append((group, command["args"]["query"]))
            count = command["args"]["maxJobs"]
            rows = [job_row(f"{group}-{delivered[group] + i}", group) for i in range(count)]
            delivered[group] += count
            # Progress + final result must not count the same row twice.
            assert await service.search_progress(command["id"], {"data": rows, "collected": count})
            await result(service, command, rows, meta={"stopReason": "target_reached"})
        else:
            await result(service, command)
    current = (await service.conversation(task["conversationId"]))["tasks"][0]
    assert current["status"] == "completed"
    assert current["counts"]["collected"] == current["counts"]["detailed"] == 150
    assert [g["found"] for g in current["searchProgress"]["groups"]] == [50, 50, 50]
    assert [g for g, _ in searches] == ["frontend", "fullstack", "ai"] * 5
    # Explicit rotation changes directions, but returns to the same keyword within each direction.
    assert {query for group, query in searches if group == "ai"} == {"AI应用"}
    jobs = (await service.dashboard("live"))["jobs"]
    assert len(jobs) == len({job["externalId"] for job in jobs}) == 150
    assert sum(j["searchGroups"][task["id"]] == "ai" for j in jobs) == 50
    # Fifteen batch decisions, no per-job model call and no redundant final call.
    assert service.provider.search_decision.await_count == 15


async def test_default_continues_one_empty_batch_then_tries_another_direction(
    container, monkeypatch
):
    jobs = container.jobs
    output = plan_output(1, rotationRequested=False)
    output["groups"][0]["queries"].append("React前端")
    await model_plan(container, monkeypatch, output)
    await jobs.create_task(TaskInput(prompt="上海前端、全栈和 AI 应用找3个，数量不限"))
    first = await jobs.next_command()
    cursor = {"scrollTop": 500, "tailIds": ["old"], "staleLoads": 0}
    await result(jobs, first, [], meta={"stopReason": "load_limit", "cursor": cursor})
    second = await jobs.next_command()
    assert second["args"]["groupId"] == first["args"]["groupId"] == "frontend"
    assert second["args"]["query"] == first["args"]["query"] == "前端工程师"
    assert second["args"]["cursor"] == cursor
    assert jobs.provider.search_decision.await_count == 1

    await result(jobs, second, [], meta={"stopReason": "no_more_results"})
    third = await jobs.next_command()
    assert third["args"]["groupId"] == "fullstack"
    await result(jobs, third, [], meta={"stopReason": "no_more_results"})
    fourth = await jobs.next_command()
    assert fourth["args"]["groupId"] == "ai"


async def test_list_only_search_keeps_hard_card_filters_without_reading_details(
    container, monkeypatch
):
    jobs = container.jobs
    output = plan_output(2, total=2, listOnly=True, companySizeMin=500)
    output["groups"] = output["groups"][:1]
    await model_plan(container, monkeypatch, output)
    task = await jobs.create_task(TaskInput(prompt="只收集岗位列表，不逐条核实 JD"))
    batch = await jobs.next_command()
    rows = [
        job_row("no-size"),
        job_row("no-pay", salaryText="", companySizeText="500-999人"),
        job_row("no-city", city="", companySizeText="500-999人"),
        job_row("small", companySizeText="100-499人"),
        job_row("valid-1", companySizeText="500-999人", description="这是列表摘要。" * 20),
        job_row("valid-2", companySizeText="1000-9999人"),
    ]
    await result(jobs, batch, rows, meta={"stopReason": "target_reached"})
    data = await jobs.dashboard("live")
    current = next(t for t in data["tasks"] if t["id"] == task["id"])
    assert current["status"] == "completed"
    assert current["counts"] == {"collected": 2, "detailed": 0, "matched": 0}
    assert "列表初筛 2/2" in current["message"]
    assert {job["externalId"] for job in data["jobs"]} == {
        "/job_detail/valid-1.html",
        "/job_detail/valid-2.html",
    }
    assert all(not job["match"]["eligible"] for job in data["jobs"])
    ids = [job["id"] for job in data["jobs"]]
    jobs.bridge["armed"] = True
    receipt = await jobs.contact(ids, task["id"])
    assert receipt["accepted"] == []
    assert receipt["skipped"] == ids
    assert {item["message"] for item in receipt["batch"]["items"]} == {
        "这个任务仅初筛了列表，完整 JD 未核实"
    }
    assert {c["type"] for c in await jobs.commands()} == {"search"}


async def test_resume_recovers_cached_ai_candidates_before_reading_more_listings(
    container, monkeypatch
):
    jobs = container.jobs
    output = plan_output(1, total=1, strategy="sequential", rotationRequested=False)
    group = output["groups"][2]
    group.update(roles=["AI应用工程师"], queries=["LLM应用"])
    output["groups"] = [group]
    await model_plan(container, monkeypatch, output)
    task = await jobs.create_task(TaskInput(prompt="上海 AI 应用开发找两个岗位"))
    search = await jobs.next_command()
    await jobs.command_result(
        search["id"], {"ok": False, "uncertain": False, "code": "PAGE_NOT_ACTIVE"}
    )

    rows = [
        job_row("valid", "ai", title="大模型应用开发工程师"),
        job_row("spare", "ai", title="AI应用架构师"),
        job_row("sales", "ai", title="AI应用开发销售顾问"),
        job_row("unseen", "ai", title="AI应用架构师"),
        job_row("low", "ai", title="AI应用架构师", salaryText="10-15K"),
    ]
    async with jobs.db.transaction() as s:
        state = await require(s, "search_state", task["id"])
        state.pop("aiTitleRuleVersion")
        state["seenIds"] = sorted(r["externalId"] for r in rows if "unseen" not in r["url"])
        old_query_stats = copy.deepcopy(state["queries"])
        await put(s, "search_state", state)
        for index, row in enumerate(rows):
            await put(
                s,
                "job_listing",
                {
                    "id": job_id("boss", row["externalId"], "live"),
                    "mode": "live",
                    "fetchedAt": f"2026-01-01T10:00:{59 - index:02}+08:00",
                    "data": JobInput.model_validate(row).model_dump(),
                },
            )

    await jobs.resume_task(task["id"])
    await jobs.resume_task(task["id"])
    async with jobs.db.read() as s:
        state = await require(s, "search_state", task["id"])
        assert state["queries"] == old_query_stats
        assert state["accepted"] == {}
        assert state["pending"] == {job_id("boss", rows[0]["externalId"], "live"): "ai"}
    detail = await jobs.next_command()
    assert detail["type"] == "detail" and detail["args"]["url"] == rows[0]["url"]
    assert [c["type"] for c in await jobs.commands()].count("detail") == 1
    assert {c["type"] for c in await jobs.commands()} == {"search", "detail"}
    await result(jobs, detail, data={"salaryText": "10-15K", "description": "职位职责" * 40})
    detail = await jobs.next_command()
    assert detail["type"] == "detail" and detail["args"]["url"] == rows[1]["url"]
    await result(jobs, detail)
    assert await jobs.next_command() is None
    assert (await jobs.dashboard("live"))["tasks"][0]["searchProgress"]["found"] == 1


async def test_underfilled_direction_falls_back_and_another_direction_can_exceed_its_target(
    container, monkeypatch
):
    from app.domain.schemas import SearchPlan

    service = container.jobs
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    plan = SearchPlan.model_validate(task["searchPlan"])
    state = {
        "accepted": {"front-existing": "frontend", "full-existing": "fullstack"},
        "pending": {},
        "queries": {
            "frontend": [
                {"query": "前端", "scanned": 1, "exhausted": True, "stopReason": "no_more_results"}
            ],
            "fullstack": [{"query": "全栈", "scanned": 1, "exhausted": False, "stopReason": ""}],
            "ai": [
                {
                    "query": "AI应用",
                    "scanned": 0,
                    "exhausted": True,
                    "stopReason": "no_more_results",
                }
            ],
        },
        "nextGroup": 0,
        "batches": {},
    }
    allowed = service.search.allowed_groups(plan, state)
    assert {group.id for group in allowed} == {"frontend", "fullstack", "ai"}

    row = job_row("overflow-frontend", "frontend")
    async with service.db.transaction() as session:
        stored = await require(session, "search_state", task["id"])
        stored.update(state)
        await put(session, "search_state", stored)
        await service.search.update_progress(session, task, stored)
        await service.search.ingest(
            session,
            task,
            {"args": {"groupId": "fullstack", "queryIndex": 0}},
            [row],
        )
    async with service.db.read() as session:
        updated = await require(session, "search_state", task["id"])
        job = next(j for j in await items(session, "job") if j["externalId"] == row["externalId"])
    assert updated["pending"][job["id"]] == "frontend"

    job["description"] = (
        "负责 React TypeScript 前端工程、组件设计、性能优化、接口联调和自动化测试。" * 5
    )
    async with service.db.transaction() as session:
        await put(session, "job", job)
        await service.search.detail_completed(session, task, job)
        updated = await require(session, "search_state", task["id"])
    assert updated["accepted"][job["id"]] == "frontend"
    assert sum(group == "frontend" for group in updated["accepted"].values()) == 2
    assert len(updated["accepted"]) == plan.total


async def test_empty_frontend_search_is_filled_by_fullstack_until_total_is_met(
    container, monkeypatch
):
    service = container.jobs
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    delivered = {"frontend": 0, "fullstack": 0, "ai": 0}
    for _ in range(20):
        command = await service.next_command()
        if not command:
            break
        if command["type"] == "detail":
            await result(service, command)
            continue
        group = command["args"]["groupId"]
        if group == "frontend":
            await result(service, command, [], meta={"stopReason": "no_more_results"})
        else:
            count = command["args"]["maxJobs"]
            rows = [job_row(f"flex-{group}-{delivered[group] + i}", group) for i in range(count)]
            delivered[group] += count
            await result(service, command, rows, meta={"stopReason": "target_reached"})
    final = (await service.conversation(task["conversationId"]))["tasks"][0]
    assert final["status"] == "completed"
    assert final["searchProgress"]["found"] == 3
    assert [group["found"] for group in final["searchProgress"]["groups"]] == [0, 2, 1]


async def test_no_model_or_model_failure_never_starts_a_rule_based_search(container, monkeypatch):
    service = container.jobs
    with pytest.raises(ValueError, match="配置模型"):
        await service.create_task(TaskInput(prompt=PROMPT))
    await service.save_settings(SettingsInput(apiKey="test-key"))
    monkeypatch.setattr(
        service.provider, "intent", AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    )
    with pytest.raises(ValueError, match="未启动采集"):
        await service.create_task(TaskInput(prompt=PROMPT))
    data = await service.dashboard("live")
    assert data["tasks"] == data["conversations"] == []
    assert await service.commands() == []


async def test_invalid_model_plan_gets_one_schema_correction_and_cannot_drop_quotas(
    container, monkeypatch
):
    service = container.jobs
    await model_plan(container, monkeypatch)
    bad = plan_output(total=50)
    call = AsyncMock(side_effect=[bad, plan_output()])
    monkeypatch.setattr(service.provider, "call", call)
    task = await service.create_task(TaskInput(prompt=PROMPT))
    assert task["searchPlan"]["total"] == 150
    assert call.await_count == 2
    assert "validationFeedback" in call.await_args.args[2]
    await service.task_action(task["id"], "cancel")
    monkeypatch.setattr(service.provider, "call", AsyncMock(return_value=bad))
    with pytest.raises(ValueError, match="未通过校验"):
        await service.create_task(TaskInput(prompt=PROMPT))
    assert len((await service.dashboard("live"))["tasks"]) == 1


@pytest.mark.parametrize(
    "output,reason",
    [
        ({"clarification": "总数是150还是每类150？"}, "请明确"),
        (plan_output(unsupported=["只招聘年龄30岁以下"]), "暂不支持"),
    ],
)
async def test_unhandled_constraints_are_visible_and_do_not_start_search(
    container, monkeypatch, output, reason
):
    await model_plan(container, monkeypatch, output)
    with pytest.raises(ValueError, match=reason):
        await container.jobs.create_task(TaskInput(prompt=PROMPT))
    assert await container.jobs.commands() == []


async def test_hefei_search_keeps_city_salary_and_exclusions(container, monkeypatch):
    await model_plan(
        container,
        monkeypatch,
        {
            "city": "合肥市",
            "total": 2,
            "excludes": ["外包", "中科贵专"],
            "groups": [
                {
                    "id": "qa",
                    "name": "测试工程师",
                    "roles": ["测试工程师"],
                    "queries": ["测试工程师"],
                    "count": 2,
                    "salaryMin": 8,
                    "salaryMax": 12,
                }
            ],
        },
    )
    jobs = container.jobs
    task = await jobs.create_task(
        TaskInput(prompt="帮我找合肥的测试岗位，8-12K，不要外包，也不要中科贵专")
    )
    criteria = task["criteria"]
    assert criteria["city"] == "合肥"
    assert (criteria["salaryMin"], criteria["salaryMax"]) == (8, 12)
    assert criteria["excludes"] == ["外包", "中科贵专"]
    from app.api.router import next_command

    bridge_command = await next_command(jobs)
    assert bridge_command["command"]["args"]["city"] == "合肥"
    assert bridge_command["command"]["args"]["query"] == "测试工程师"
    assert bridge_command["command"]["args"]["cityCode"] == "101220100"


@pytest.mark.parametrize("managed_browser", [False, True])
async def test_history_including_archived_jobs_is_excluded_and_does_not_consume_a_slot(
    container, monkeypatch, managed_browser
):
    service = container.jobs
    old = job_row("old", description="旧版完整JD" * 30)
    await service.import_jobs([JobInput.model_validate(old)], None)
    async with service.db.transaction() as session:
        prior = (await items(session, "job"))[0]
        prior["archived"] = True
        await put(session, "job", prior)
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    command = await service.next_command(prepare_search_plan=not managed_browser)
    if managed_browser:
        assert "excludeIds" not in command["args"]
        read_args = await service.search_plan(task["id"], command)
    else:
        read_args = command["args"]
    assert old["externalId"] in read_args["excludeIds"]
    async with service.db.read() as session:
        stored = await require(session, "command", command["id"])
        assert "excludeIds" not in stored["args"] and "cursor" not in stored["args"]
        assert stored["args"]["cursorKey"]
    await result(service, command, [old, job_row("fresh")], meta={"stopReason": "target_reached"})
    await result(service, await service.next_command())
    data = await service.dashboard("live")
    assert [j["externalId"] for j in data["jobs"]] == ["/job_detail/fresh.html"]
    assert data["tasks"][0]["searchProgress"]["groups"][0]["found"] == 1
    assert data["tasks"][0]["searchProgress"]["found"] == 1
    assert task["id"] != prior["taskIds"][0]


async def test_occupation_repair_removes_stale_accepted_jobs_from_search_totals(
    container, monkeypatch
):
    service = container.jobs
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    command = await service.next_command()
    await result(
        service, command, [job_row("previously-accepted")], meta={"stopReason": "target_reached"}
    )
    await result(service, await service.next_command())
    async with service.db.transaction() as session:
        state = await require(session, "search_state", task["id"])
        assert len(state["accepted"]) == 1
        job_id = next(iter(state["accepted"]))
        job = await require(session, "job", job_id)
        job["title"] = "前端接待 无责7000"
        job["match"]["eligible"] = False
        await put(session, "job", job)
        assert await service.exclude_wrong_occupations(session) == 1
        state = await require(session, "search_state", task["id"])
        repaired = await require(session, "task", task["id"])
        assert job_id not in state["accepted"] and job_id not in state["pending"]
        assert repaired["searchProgress"]["found"] == 0
        assert repaired["counts"] == {"collected": 0, "detailed": 0, "matched": 0}
        assert await service.exclude_wrong_occupations(session) == 0


async def test_mixed_feed_assigns_to_correct_group_and_checks_each_salary(container, monkeypatch):
    service = container.jobs
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    first = await service.next_command()
    # BOSS may return AI jobs in a frontend search; give them their actual group.
    await result(
        service,
        first,
        [job_row("mixed-ai", "ai"), job_row("low-full", "fullstack", salaryText="20-23K")],
        meta={"stopReason": "target_reached"},
    )
    await result(service, await service.next_command())
    second = await service.next_command()
    assert second["args"]["groupId"] == "fullstack"
    await result(service, second, [job_row("mixed-front")], meta={"stopReason": "target_reached"})
    await result(service, await service.next_command())
    third = await service.next_command()
    assert third["args"]["groupId"] == "fullstack"
    await result(
        service, third, [job_row("full", "fullstack")], meta={"stopReason": "target_reached"}
    )
    await result(service, await service.next_command())
    data = await service.dashboard("live")
    current = next(t for t in data["tasks"] if t["id"] == task["id"])
    assert current["status"] == "completed"
    assert [g["found"] for g in current["searchProgress"]["groups"]] == [1, 1, 1]
    assert len(data["jobs"]) == 3


async def test_bad_details_release_slot_then_next_batch_replenishes_without_repeats(
    container, monkeypatch
):
    service = container.jobs
    output = plan_output(1)
    output["groups"] = output["groups"][:1]
    output["total"] = 1
    await model_plan(container, monkeypatch, output)
    task = await service.create_task(TaskInput(prompt="上海前端20-30K找1个"))
    search = await service.next_command()
    await result(service, search, [job_row("bad-detail")], meta={"stopReason": "target_reached"})
    detail = await service.next_command()
    await result(
        service, detail, data={"salaryText": "10-15K", "description": "完整岗位介绍。" * 20}
    )
    next_search = await service.next_command()
    assert next_search["type"] == "search"
    assert "/job_detail/bad-detail.html" in next_search["args"]["excludeIds"]
    await result(
        service, next_search, [job_row("good-detail")], meta={"stopReason": "target_reached"}
    )
    await result(service, await service.next_command())
    data = await service.dashboard("live")
    assert len(data["jobs"]) == 1 and data["jobs"][0]["externalId"].endswith("good-detail.html")
    assert next(t for t in data["tasks"] if t["id"] == task["id"])["status"] == "completed"


async def test_insufficient_results_report_each_shortfall_and_cannot_fill_with_another_group(
    container, monkeypatch
):
    service = container.jobs
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    seen = []
    for _ in range(10):
        command = await service.next_command()
        if not command:
            break
        seen.append(command["args"]["query"])
        await result(service, command, [], meta={"stopReason": "no_more_results"})
    current = (await service.conversation(task["conversationId"]))["tasks"][0]
    assert current["status"] == "completed" and current["searchProgress"]["found"] == 0
    assert "0/3" in current["message"] and "未收齐" in current["message"]
    assert len(seen) == 4  # frontend, fullstack, and both AI queries


async def test_followup_sends_previous_full_plan_and_preserves_context(container, monkeypatch):
    service = container.jobs
    call = await model_plan(container, monkeypatch, plan_output(1))
    first = await service.create_task(TaskInput(prompt=PROMPT))
    await service.task_action(first["id"], "cancel")
    await service.create_task(
        TaskInput(prompt="薪资下限提高到28K，其余不变", conversationId=first["conversationId"])
    )
    request = call.await_args.args[2]["request"]
    assert "已有搜索计划" in request and '"groups"' in request
    assert '"excludeSeen":true' in request and '"count":1' in request


async def test_restart_replays_same_batch_without_losing_assignments_or_duplicate_counts(
    container, monkeypatch
):
    service = container.jobs
    await model_plan(container, monkeypatch, plan_output(1))
    task = await service.create_task(TaskInput(prompt=PROMPT))
    command = await service.next_command()
    row = job_row("partial")
    assert await service.search_progress(command["id"], {"data": [row], "collected": 1})
    # A restart turns an interrupted read into an explicit resume, keeping its saved rows.
    service.bridge.update(lastSeen=None, ready=False)
    await service.initialize()
    service.bridge.update(lastSeen=now(), ready=True)
    await service.task_action(task["id"], "resume")
    retry = await service.next_command()
    assert retry["id"] == command["id"] and retry["args"]["maxJobs"] == 0
    saved = await container.boss_browser._collect_search(retry, SimpleNamespace())
    assert saved["meta"]["stopReason"] == "target_reached"
    await service.command_result(retry["id"], {**saved, "uncertain": False})
    detail = await service.next_command()
    assert detail["type"] == "detail"
    await result(service, detail)
    async with service.db.read() as session:
        state = await require(session, "search_state", task["id"])
    assert len(state["accepted"]) == 1 and not state["pending"]


def test_plan_rejects_duplicate_groups_and_does_not_inflate_total():
    output = plan_output(1)
    output["groups"][1]["id"] = "frontend"
    with pytest.raises(ValueError, match="ID"):
        SearchPlan.model_validate(output)
    output = copy.deepcopy(plan_output(1))
    output["groups"][0]["count"] = 150
    with pytest.raises(ValueError, match="之和"):
        SearchPlan.model_validate(output)


async def test_native_multi_tool_responses_complete_150_jobs_with_all_replies_acknowledged(
    container, monkeypatch
):
    import json

    from app.ai.provider import Provider

    jobs = container.jobs
    await model_plan(container, monkeypatch)
    monkeypatch.setattr(
        jobs.provider, "search_decision", Provider.search_decision.__get__(jobs.provider)
    )
    native_counts = []

    async def request(settings, payload):
        # Validate the native API transcript, including EVERY parallel tool ID.
        unanswered = set()
        for row in payload["messages"]:
            if row["role"] == "assistant":
                assert not unanswered
                unanswered = {call["id"] for call in row["tool_calls"]}
            elif row["role"] == "tool":
                assert row["tool_call_id"] in unanswered
                unanswered.remove(row["tool_call_id"])
            else:
                assert not unanswered
        assert not unanswered
        observation = json.loads(payload["messages"][-1]["content"])
        calls = []
        for group in observation["allowedGroups"]:
            choices = [q for q in observation["queries"][group] if not q["exhausted"]]
            query = min(choices, key=lambda q: q["scanned"])["query"]
            proposed = decision(
                "search_jobs", {"groupId": group, "query": query, "reason": "穿插批量读取"}
            )
            call = proposed["message"]["tool_calls"][0]
            call["id"] = f"call_{len(native_counts)}_{group}"
            calls.append(call)
        native_counts.append(len(calls))
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": calls,
                    },
                }
            ],
            "usage": {"total_tokens": 100},
        }

    monkeypatch.setattr(jobs.provider, "request", AsyncMock(side_effect=request))
    task = await jobs.create_task(TaskInput(prompt=PROMPT))
    delivered = {"frontend": 0, "fullstack": 0, "ai": 0}
    for _ in range(220):
        command = await jobs.next_command()
        if not command:
            break
        if command["type"] == "search":
            group = command["args"]["groupId"]
            count = command["args"]["maxJobs"]
            rows = [job_row(f"native-{group}-{delivered[group] + i}", group) for i in range(count)]
            delivered[group] += count
            await result(jobs, command, rows, meta={"stopReason": "target_reached"})
        else:
            await result(jobs, command)
    final = (await jobs.conversation(task["conversationId"]))["tasks"][0]
    assert final["status"] == "completed" and final["searchProgress"]["found"] == 150
    assert [g["found"] for g in final["searchProgress"]["groups"]] == [50, 50, 50]
    assert native_counts == [3, 2, 1] * 5
    assert jobs.provider.request.await_count == 15
    results = (await jobs.dashboard("live"))["jobs"]
    assert len({row["externalId"] for row in results}) == 150
