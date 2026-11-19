import asyncio
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.composition import build_container
from app.core.config import Settings
from app.domain.profile import load_profile
from app.domain.schemas import Criteria, JobInput, SearchPlan, SettingsInput, TaskInput
from app.domain.service import BossActionRequired, ConversationBusy, ConversationNotFound
from app.infra.db import Event, items, now, put, require


@pytest_asyncio.fixture
async def container(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    yield c
    await c.db.close()


async def seed(s):
    task = await s.create_task(TaskInput(prompt="上海22-30K前端或全栈", mode="demo"))
    data = await s.dashboard("demo")
    return task, [j for j in data["jobs"] if j["match"]["eligible"]]


async def seed_live(s):
    _, jobs = await seed(s)
    rows = [JobInput.model_validate({k: j[k] for k in JobInput.model_fields}) for j in jobs[:3]]
    for i, r in enumerate(rows):
        r.url = f"https://www.zhipin.com/job_detail/test-{i}.html"
        r.externalId = f"live-{i}"
    await s.import_jobs(rows, None)
    s.bridge.update(lastSeen=now(), armed=True)
    live_jobs = (await s.dashboard("live"))["jobs"]
    return [await s.patch_job(job["id"], {"greeting": job["greeting"]}) for job in live_jobs]


async def test_demo_roundtrip_persists_and_doesnt_spend_quota(container):
    s = container.jobs
    task, jobs = await seed(s)
    assert task["status"] == "completed" and len(jobs) > 3
    result = await s.contact([jobs[0]["id"], jobs[0]["id"]])
    assert len(result["accepted"]) == 1 and result["simulated"]
    assert await s.demo_reply(jobs[0]["id"])
    data = await s.dashboard("demo")
    assert data["threads"][0]["intent"] == "resume_request"
    assert data["quota"]["used"] == 0 and data["quota"]["reserved"] == 0
    assert (await s.contact([jobs[0]["id"]]))["accepted"] == []
    async with s.db.transaction() as session:
        seq = (await session.scalars(select(Event.seq).order_by(Event.seq))).all()
        assert len(seq) == len(set(seq)) and len(seq) > 2


async def test_conversation_followup_retains_criteria_and_persisted_turns(container):
    s = container.jobs
    first = await s.create_task(
        TaskInput(prompt="杭州25-35K前端或全栈，不要外包，最多12位招聘方", mode="demo")
    )
    second = await s.create_task(
        TaskInput(prompt="只看全栈", mode="demo", conversationId=first["conversationId"])
    )
    assert second["criteria"]["roles"] == ["全栈工程师"]
    assert second["criteria"]["city"] == "杭州"
    assert second["criteria"]["salaryMin"] == 25
    assert second["criteria"]["salaryMax"] == 35
    assert second["criteria"]["budget"] == 12
    assert second["criteria"]["excludes"] == ["外包"]
    history = await s.conversation(first["conversationId"])
    assert len(history["tasks"]) == 2
    assert [m["role"] for m in history["messages"]] == ["user", "assistant", "user", "assistant"]
    assert {m["runId"] for m in history["messages"]} == {first["id"], second["id"]}
    assert len((await s.dashboard("demo"))["conversations"]) == 1
    with pytest.raises(ValueError, match="独立会话"):
        await s.create_task(
            TaskInput(
                prompt="只看前端", conversationId=first["conversationId"], criteria=Criteria()
            )
        )


async def test_concurrent_quota_and_retry_released(container):
    s = container.jobs
    jobs = await seed_live(s)
    await s.save_settings(SettingsInput(dailyBudget=1))
    results = await asyncio.gather(*(s.contact([j["id"]]) for j in jobs))
    assert sum(len(r["accepted"]) for r in results) == 1
    command = await s.next_command()
    assert command and command["type"] == "greet"
    await s.command_result(command["id"], {"ok": False, "uncertain": False, "message": "no button"})
    assert (await s.dashboard("live"))["quota"]["reserved"] == 0
    assert len((await s.contact([command["jobId"]]))["accepted"]) == 1
    second = await s.next_command()
    assert second and second["id"] != command["id"]
    await s.command_result(second["id"], {"ok": True, "uncertain": False, "message": "sent"})
    await s.command_result(
        second["id"], {"ok": False, "uncertain": False, "message": "duplicate callback"}
    )
    assert (await s.dashboard("live"))["quota"]["used"] == 1


@pytest.mark.parametrize(
    ("bridge", "code", "message"),
    [
        ({"lastSeen": None}, "BOSS_CONNECTION_REQUIRED", "尚未连接"),
        (
            {"transport": "browser", "ready": False},
            "BOSS_PAGE_UNAVAILABLE",
            "操作页面尚未就绪",
        ),
        (
            {"transport": "browser", "ready": True, "armed": False},
            "BOSS_SEND_PERMISSION_REQUIRED",
            "允许发送招呼和投递简历",
        ),
        (
            {"transport": "extension", "armed": False},
            "BOSS_SEND_PERMISSION_REQUIRED",
            "浏览器扩展中开启发送",
        ),
    ],
)
async def test_contact_distinguishes_connection_page_and_send_permission(
    container, bridge, code, message
):
    s = container.jobs
    jobs = await seed_live(s)
    s.bridge.update(bridge)
    with pytest.raises(BossActionRequired, match=message) as error:
        await s.contact([jobs[0]["id"]])
    assert error.value.code == code
    if bridge.get("transport") == "browser":
        assert "扩展" not in str(error.value)
    data = await s.dashboard("live")
    assert data["quota"]["used"] == data["quota"]["reserved"] == 0
    assert not [c for c in await s.commands() if c["type"] == "greet"]
    s.bridge.update(lastSeen=now(), ready=True, armed=True)
    assert (await s.contact([jobs[0]["id"]]))["accepted"] == [jobs[0]["id"]]


async def test_restart_uncertain_requires_explicit_resolution(container):
    s = container.jobs
    jobs = await seed_live(s)
    await s.contact([jobs[0]["id"]])
    cmd = await s.next_command()
    assert cmd
    async with s.db.transaction() as session:
        await s.recover(session, restart=True)
    assert (await s.dashboard("live"))["jobs"][0]["status"] == "uncertain"
    assert not (await s.contact([jobs[0]["id"]]))["accepted"]
    await s.resolve(cmd["id"], False)
    assert (await s.dashboard("live"))["quota"]["used"] == 0
    assert (await s.contact([jobs[0]["id"]]))["accepted"]


async def test_cancel_releases_queued_quota(container):
    s = container.jobs
    jobs = await seed_live(s)
    await s.contact([jobs[0]["id"]])
    task_id = jobs[0]["taskIds"][-1]
    async with s.db.transaction() as session:
        task = await require(session, "task", task_id)
        task["status"] = "in_progress"
        await put(session, "task", task)
    await s.task_action(task_id, "cancel")
    assert (await s.dashboard("live"))["quota"]["reserved"] == 0
    assert await s.next_command() is None


async def test_unknown_recruiter_grouped_conservatively(container):
    s = container.jobs
    jobs = await seed_live(s)
    async with s.db.transaction() as session:
        for j in jobs:
            j["company"] = "同一家公司"
            j["recruiter"] = ""
            j["recruiterId"] = ""
            await put(session, "job", j)
    result = await s.contact([j["id"] for j in jobs])
    assert len(result["accepted"]) == 1


async def test_no_bridge_and_resume_pause_recover(container):
    s = container.jobs
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    assert task["status"] == "required_action"
    s.bridge.update(lastSeen=now(), armed=False)
    task = await s.task_action(task["id"], "resume")
    assert task["status"] == "queued"
    assert "排队" in task["message"]
    await s.task_action(task["id"], "pause")
    assert await s.next_command() is None
    await s.task_action(task["id"], "resume")
    assert await s.next_command()


async def test_confirmed_login_without_readable_page_does_not_start_search(container):
    s = container.jobs
    s.bridge.update(
        lastSeen=now(),
        transport="browser",
        ready=False,
        message="已确认登录，但连接标签页是空白页",
    )
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    assert task["status"] == "required_action" and task["stage"] == "browser"
    assert "空白页" in task["message"]
    assert task["parser"] == "rules" and not (await s.settings())["hasApiKey"]
    assert await s.commands() == []
    # Repeated clicks while unavailable must not create commands or claim progress.
    for _ in range(2):
        assert (await s.task_action(task["id"], "resume"))["status"] == "required_action"
    assert await s.commands() == []
    s.bridge.update(ready=True)
    resumed = await s.task_action(task["id"], "resume")
    assert resumed["status"] == "queued" and "排队" in resumed["message"]
    assert len(await s.commands()) == 1
    command = await s.next_command()
    assert command and command["type"] == "search"
    running = (await s.dashboard("live"))["tasks"][0]
    assert running["status"] == "in_progress" and "正在收集岗位（0/150）" in running["message"]


async def test_resume_live_task_rechecks_managed_boss_account_first(container):
    s = container.jobs
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    s.bridge.update(
        lastSeen=now(),
        transport="browser",
        ready=True,
        message="BOSS 已连接",
    )
    checked = []

    async def recheck():
        checked.append(True)
        return {"connected": True, "ready": True}

    s.account_recheck = recheck
    resumed = await s.resume_task(task["id"])

    assert checked == [True]
    assert resumed["status"] == "queued"
    same_task = await s.resume_task(task["id"])
    assert same_task["id"] == resumed["id"]
    assert checked == [True]


async def test_explicit_resume_restores_failed_search_after_old_retry_limit(container):
    s = container.jobs
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    async with s.db.transaction() as session:
        current = await require(session, "task", task["id"])
        current["readResumeAttempts"] = 3
        await put(session, "task", current)
        await put(
            session,
            "command",
            {
                "id": "failed-search",
                "taskId": task["id"],
                "type": "search",
                "status": "failed",
                "createdAt": now(),
                "args": {},
            },
        )
    s.bridge.update(lastSeen=now(), transport="extension", ready=True)

    resumed = await s.resume_task(task["id"])
    assert resumed["status"] == "queued"
    assert (await s.resume_task(task["id"]))["id"] == task["id"]

    saved = (await s.dashboard("live"))["tasks"][0]
    assert "readResumeAttempts" not in saved
    command = next(c for c in await s.commands() if c["id"] == "failed-search")
    assert command["status"] == "queued" and command["args"]["restoreSearchPage"]
    assert len(await s.commands()) == 1
    command = await s.next_command()
    await s.command_result(
        command["id"],
        {"ok": False, "uncertain": False, "code": "PAGE_NOT_READY", "message": "岗位页未就绪"},
    )
    saved = (await s.dashboard("live"))["tasks"][0]
    assert saved["status"] == "required_action"
    # A failure pauses again. Neither the old limit nor this resume enables a loop.
    assert await s.next_command() is None


async def test_page_loss_pauses_existing_queue_and_resume_reuses_commands(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), transport="browser", ready=True)
    task = await s.create_task(
        TaskInput(
            prompt="上海22-30K前端或全栈", criteria=Criteria(roles=["前端工程师", "全栈工程师"])
        )
    )
    ids = {c["id"] for c in await s.commands()}
    s.bridge.update(ready=False, message="连接标签页已关闭")
    await s.refresh_browser_tasks()
    waiting = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert waiting["status"] == "required_action" and "已关闭" in waiting["message"]
    assert await s.next_command() is None
    await s.refresh_browser_tasks()
    data = await s.dashboard("live")
    assert len([e for e in data["events"] if e["type"] == "task.browser_required"]) == 1
    s.bridge.update(ready=True)
    # Page recovery alone never silently retries a paused read.
    assert await s.next_command() is None
    assert "页面已恢复" in (await s.conversation(task["conversationId"]))["tasks"][0]["message"]
    for _ in range(2):
        await s.task_action(task["id"], "resume")
    assert {c["id"] for c in await s.commands()} == ids
    assert await s.next_command()


async def test_expired_executor_heartbeat_pauses_task_instead_of_spinning(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), ready=True)
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    s.bridge["lastSeen"] = (datetime.fromisoformat(now()) - timedelta(seconds=100)).isoformat()
    await s.maintain()
    data = await s.dashboard("live")
    assert not data["bridge"]["ready"]
    assert data["tasks"][0]["status"] == "required_action"
    assert data["tasks"][0]["stage"] == "connect"
    assert "连接已中断" in data["tasks"][0]["message"]
    assert (await s.task_action(task["id"], "resume"))["status"] == "required_action"
    assert len(await s.commands()) == 1


async def test_process_restart_recovers_pending_read_to_actionable_wait(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), transport="browser", ready=True)
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    leased = await s.next_command()
    assert leased
    # A new process has no browser heartbeat, even though the DB retains the run.
    s.bridge.update(lastSeen=None, ready=False)
    await s.initialize()
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["status"] == "required_action" and current["stage"] == "connect"
    assert (await s.commands())[0]["status"] == "queued"
    s.bridge.update(lastSeen=now(), ready=True)
    assert await s.next_command() is None
    await s.task_action(task["id"], "resume")
    assert (await s.next_command())["id"] == leased["id"]


async def test_failed_worker_result_keeps_reason_if_login_page_also_became_unknown(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), transport="browser", ready=True)
    await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    command = await s.next_command()
    s.bridge.update(ready=False)
    await s.refresh_browser_tasks()
    await s.command_result(
        command["id"],
        {
            "ok": False,
            "uncertain": False,
            "code": "SECURITY_CHECK_LOOP",
            "message": "BOSS 岗位页反复进入安全检查",
        },
    )
    current = (await s.dashboard("live"))["tasks"][0]
    assert current["stage"] == "inspect" and "反复进入安全检查" in current["message"]


async def test_security_failure_keeps_reason_and_cannot_resume_without_access_check(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), armed=False)
    task = await s.create_task(
        TaskInput(
            prompt="上海22-30K前端或全栈", criteria=Criteria(roles=["前端工程师", "全栈工程师"])
        )
    )
    first = await s.next_command()
    assert first and len(await s.commands()) == 2
    await s.command_result(
        first["id"],
        {
            "ok": False,
            "uncertain": False,
            "code": "SECURITY_CHECK_LOOP",
            "message": "BOSS 岗位页反复进入安全检查，账号仍已登录",
        },
    )
    current = (await s.dashboard("live"))["tasks"][0]
    assert current["stage"] == "inspect" and "反复进入安全检查" in current["message"]
    failed = next(c for c in await s.commands() if c["id"] == first["id"])
    assert failed["result"]["code"] == "SECURITY_CHECK_LOOP"
    assert await s.next_command() is None
    assert not s.bridge_state()["connected"]
    assert s.access_guard["code"] == "SECURITY_CHECK_LOOP"
    await s.task_action(task["id"], "resume")
    assert await s.next_command() is None


async def test_nonempty_but_invalid_search_is_paused_instead_of_successful_zero_jobs(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), ready=True, armed=False)
    task = await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    command = await s.next_command()
    row = {
        "externalId": "/job_detail/modern.html",
        "platform": "boss",
        "title": "前端工程师",
        "company": "",
        "city": "上海·黄浦区",
        "salaryText": "22-30K",
        "url": "https://www.zhipin.com/job_detail/modern.html",
    }
    await s.command_result(command["id"], {"ok": True, "uncertain": False, "data": [row]})
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["status"] == "required_action" and current["stage"] == "inspect"
    assert "字段" in current["message"] and current["counts"]["collected"] == 0
    failed = next(c for c in await s.commands() if c["id"] == command["id"])
    assert failed["status"] == "failed" and failed["result"]["code"] == "JOB_FIELDS_MISSING"
    failure_events = [
        e for e in (await s.dashboard("live"))["events"] if e["type"] == "command.failed"
    ]
    assert failure_events and "字段" in failure_events[-1]["message"]
    assert await s.next_command() is None
    await s.task_action(task["id"], "resume")
    assert (await s.next_command())["id"] == command["id"]
    row["company"] = "测试公司"
    await s.command_result(command["id"], {"ok": True, "uncertain": False, "data": [row]})
    detail = await s.next_command()
    assert detail["type"] == "detail"
    await s.command_result(
        detail["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": {
                "description": "负责 React TypeScript 前端研发，组件抽象、接口联调与测试。" * 5
            },
        },
    )
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["status"] == "completed"
    assert current["counts"]["collected"] == current["counts"]["detailed"] == 1


async def test_collection_progress_persists_deduplicates_and_preserves_full_jd_on_resume(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), ready=True, armed=False)
    task = await s.create_task(
        TaskInput(prompt="上海22-30K前端，最多2位", criteria=Criteria(budget=2))
    )
    command = await s.next_command()
    rows = [
        {
            "externalId": f"/job_detail/{i}.html",
            "title": "前端工程师",
            "company": f"公司{i}",
            "city": "上海",
            "salaryText": "22-30K",
            "description": "列表摘要",
            "url": f"https://www.zhipin.com/job_detail/{i}.html",
        }
        for i in range(3)
    ]
    assert command["args"]["maxJobs"] == 2
    assert await s.search_progress(command["id"], {"data": rows[:1], "collected": 1})
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["counts"]["collected"] == 1 and "1/2" in current["message"]
    await s.refresh_browser_tasks()
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["stage"] == "search" and "1/2" in current["message"]
    async with s.db.transaction() as session:
        job = (await items(session, "job"))[0]
        job["description"] = "原始完整 JD。\n" * 20
        await put(session, "job", job)
    assert await s.search_progress(command["id"], {"data": rows, "collected": 3})
    plan = await s.search_plan(task["id"])
    assert plan["maxJobs"] == 0 and len(plan["excludeIds"]) == 2
    jobs = (await s.dashboard("live"))["jobs"]
    assert (
        len(jobs) == 2
        and len(next(j for j in jobs if j["externalId"] == rows[0]["externalId"])["description"])
        > 80
    )
    await s.task_action(task["id"], "pause")
    assert not await s.search_progress(command["id"], {"data": rows, "collected": 3})


@pytest.mark.parametrize(
    ("reason", "expected"),
    [("no_more_results", "未达到目标 150"), ("loading_stalled", "页面未继续加载")],
)
async def test_short_search_reports_actual_stop_reason_instead_of_claiming_target_met(
    container, reason, expected
):
    s = container.jobs
    s.bridge.update(lastSeen=now(), ready=True, armed=False)
    task = await s.create_task(TaskInput(prompt="上海22-30K前端，最多150位", criteria=Criteria()))
    command = await s.next_command()
    await s.command_result(
        command["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": [],
            "meta": {"stopReason": reason, "target": 150, "loads": 1},
        },
    )
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["status"] == "completed" and expected in current["message"]


async def test_resumed_search_schedules_details_for_previously_saved_partial_rows(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), ready=True, armed=False)
    task = await s.create_task(
        TaskInput(prompt="上海22-30K前端，最多2位", criteria=Criteria(budget=2))
    )
    command = await s.next_command()
    row = {
        "externalId": "/job_detail/partial.html",
        "title": "前端工程师",
        "company": "测试公司",
        "url": "https://www.zhipin.com/job_detail/partial.html",
    }
    await s.search_progress(command["id"], {"data": [row], "collected": 1})
    await s.command_result(command["id"], {"ok": False, "uncertain": False, "message": "读取中断"})
    await s.task_action(task["id"], "resume")
    retried = await s.next_command()
    assert retried["id"] == command["id"]
    await s.command_result(command["id"], {"ok": True, "uncertain": False, "data": []})
    current = (await s.conversation(task["conversationId"]))["tasks"][0]
    assert current["stage"] == "detail" and "完整 JD 读取已排队（0/1）" in current["message"]
    assert (await s.next_command())["type"] == "detail"


async def test_new_run_refreshes_details_even_when_an_older_run_read_the_same_job(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), ready=True, armed=False)
    first = await s.create_task(
        TaskInput(prompt="上海22-30K前端，最多1位", criteria=Criteria(budget=1))
    )
    row = {
        "externalId": "/job_detail/shared.html",
        "title": "前端工程师",
        "company": "测试公司",
        "url": "https://www.zhipin.com/job_detail/shared.html",
    }
    search = await s.next_command()
    await s.command_result(search["id"], {"ok": True, "uncertain": False, "data": [row]})
    detail = await s.next_command()
    await s.command_result(
        detail["id"],
        {"ok": True, "uncertain": False, "data": {"description": "旧版单段 JD。" * 20}},
    )
    second = await s.create_task(
        TaskInput(
            prompt="重新读取，最多1位",
            conversationId=first["conversationId"],
            criteria=Criteria(budget=1),
        )
    )
    search = await s.next_command()
    await s.command_result(search["id"], {"ok": True, "uncertain": False, "data": [row]})
    refreshed = await s.next_command()
    assert refreshed["type"] == "detail" and refreshed["taskId"] == second["id"]
    assert refreshed["id"] != detail["id"]


async def test_model_cannot_invent_fact_ids(container, monkeypatch):
    s = container.jobs
    _, jobs = await seed(s)

    async def fake(*args, **kwargs):
        return {"reasons": ["x"], "gaps": [], "factIds": ["fake-experience"]}

    monkeypatch.setattr(s.provider, "call", fake)
    with pytest.raises(ValueError, match="不存在"):
        await s.analyze(jobs[0]["id"])


async def test_fact_status_changes_ranking_and_greeting(container):
    s = container.jobs
    _, jobs = await seed(s)
    profile = await s.profile()
    id = profile["facts"][0]["id"]
    await s.update_fact(id, "excluded")
    assert all(id not in j["match"]["factIds"] for j in (await s.dashboard("demo"))["jobs"])


async def test_search_skips_malformed_cards_and_finishes_full_jd(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), armed=False)
    await s.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
    search = await s.next_command()
    assert search
    rows = [
        {"externalId": "invalid", "title": "缺公司"},
        {
            "externalId": "good",
            "platform": "boss",
            "title": "前端工程师",
            "company": "真实公司",
            "city": "上海",
            "salaryText": "22-30K",
            "description": "React",
            "url": "https://www.zhipin.com/job_detail/good.html",
        },
    ]
    await s.command_result(
        search["id"], {"ok": True, "uncertain": False, "data": rows, "message": "read"}
    )
    detail = await s.next_command()
    assert detail and detail["type"] == "detail"
    await s.command_result(
        detail["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": {
                "description": "React TypeScript Vue。负责企业工作台、文档证据核验、异步任务、SSE 流式事件与状态恢复。要求有前端页面开发和接口联调经验，熟悉复杂业务模块、测试验证、组件抽象和客户交付，能够独立定位问题并持续优化用户体验。"
            },
            "message": "full JD",
        },
    )
    data = await s.dashboard("live")
    assert data["tasks"][0]["status"] == "completed" and len(data["jobs"]) == 1
    assert data["jobs"][0]["match"]["eligible"]
    assert data["tasks"][0]["counts"]["detailed"] == 1


async def test_midnight_rollover_uses_new_day_reservation(container, monkeypatch):
    from app.domain import service as module

    s = container.jobs
    jobs = await seed_live(s)
    await s.contact([jobs[0]["id"]])
    old_day = module.today()
    monkeypatch.setattr(module, "today", lambda: "2099-01-02")
    cmd = await s.next_command()
    assert cmd
    await s.command_result(cmd["id"], {"ok": True, "uncertain": False, "message": "sent"})
    assert (await s.dashboard("live"))["quota"]["used"] == 1
    assert (await s.dashboard("live"))["quota"]["reserved"] == 0
    assert old_day != "2099-01-02"


async def test_queue_cancel_and_profile_reload(container):
    s = container.jobs
    jobs = await seed_live(s)
    await s.contact([jobs[0]["id"]])
    commands = await s.commands()
    cmd = next(c for c in commands if c["type"] == "greet")
    await s.cancel_command(cmd["id"])
    assert (await s.dashboard("live"))["quota"]["reserved"] == 0
    assert await s.next_command() is None
    profile = await s.reload_profile()
    assert len(profile["facts"]) == len(load_profile(s.config.reports_dir)["facts"])


async def test_changed_fact_cancels_stale_queued_greeting(container):
    s = container.jobs
    jobs = await seed_live(s)
    job = jobs[0]
    await s.contact([job["id"]])
    await s.update_fact(job["match"]["factIds"][0], "excluded")
    assert await s.next_command() is None
    assert (await s.dashboard("live"))["quota"]["reserved"] == 0
    assert (await s.commands())[-1]["status"] == "canceled"


async def test_delete_multiturn_conversation_preserves_other_conversation_and_shared_jobs(
    container,
):
    s = container.jobs
    first, _ = await seed(s)
    followup = await s.create_task(
        TaskInput(prompt="只看全栈", mode="demo", conversationId=first["conversationId"])
    )
    other, _ = await seed(s)
    await s.delete_conversation(first["conversationId"])
    data = await s.dashboard("demo")
    assert [c["id"] for c in data["conversations"]] == [other["conversationId"]]
    assert [t["id"] for t in data["tasks"]] == [other["id"]]
    assert data["jobs"] and all(j["taskIds"] == [other["id"]] for j in data["jobs"])
    assert len((await s.conversation(other["conversationId"]))["messages"]) == 2
    async with s.db.transaction() as session:
        assert all(
            m["conversationId"] != first["conversationId"] for m in await items(session, "message")
        )
    for task_id in [first["id"], followup["id"]]:
        with pytest.raises(ConversationNotFound):
            await s.task_action(task_id, "resume")
    with pytest.raises(ConversationNotFound):
        await s.conversation(first["conversationId"])
    assert (await s.delete_conversation(first["conversationId"]))["ok"]


async def test_delete_cancels_active_read_and_ignores_late_result(container):
    s = container.jobs
    s.bridge.update(lastSeen=now(), armed=False)
    task = await s.create_task(
        TaskInput(
            prompt="上海前端或全栈22-30K", criteria=Criteria(roles=["前端工程师", "全栈工程师"])
        )
    )
    leased = await s.next_command()
    assert leased
    await s.delete_conversation(task["conversationId"])
    assert all(c["status"] == "canceled" for c in await s.commands())
    assert await s.next_command() is None
    assert (
        await s.command_result(
            leased["id"],
            {
                "ok": True,
                "uncertain": False,
                "data": [
                    {
                        "externalId": "late",
                        "title": "前端工程师",
                        "company": "迟到结果",
                        "city": "上海",
                        "salaryText": "22-30K",
                    }
                ],
            },
        )
        == []
    )
    data = await s.dashboard("live")
    assert not data["conversations"] and not data["tasks"] and not data["jobs"]


async def live_conversation(s):
    _, jobs = await seed(s)
    row = JobInput.model_validate({k: jobs[0][k] for k in JobInput.model_fields})
    row.externalId, row.url = "live-delete", "https://www.zhipin.com/job_detail/live-delete.html"
    task = await s.create_task(
        TaskInput(
            prompt="上海22-30K前端或全栈", criteria=Criteria(roles=["前端工程师", "全栈工程师"])
        )
    )
    await s.import_jobs([row], task["id"])
    s.bridge.update(lastSeen=now(), armed=True)
    job = (await s.dashboard("live"))["jobs"][0]
    return task, await s.patch_job(job["id"], {"greeting": job["greeting"]})


async def test_delete_releases_queued_contact_reservation(container):
    s = container.jobs
    task, job = await live_conversation(s)
    assert (await s.contact([job["id"]]))["accepted"]
    assert (await s.dashboard("live"))["quota"]["reserved"] == 1
    await s.delete_conversation(task["conversationId"])
    assert (await s.dashboard("live"))["quota"]["reserved"] == 0
    assert (await s.dashboard("live"))["jobs"] == []
    assert (await s.contact([job["id"]]))["accepted"] == []
    assert await s.next_command() is None


async def test_delete_waits_for_inflight_send_and_keeps_uncertain_quota(container):
    s = container.jobs
    task, job = await live_conversation(s)
    await s.contact([job["id"]])
    command = await s.next_command()
    assert command and command["type"] == "greet"
    with pytest.raises(ConversationBusy):
        await s.delete_conversation(task["conversationId"])
    assert await s.conversation(task["conversationId"])
    await s.command_result(
        command["id"], {"ok": False, "uncertain": True, "message": "发送结果待核实"}
    )
    await s.delete_conversation(task["conversationId"])
    assert (await s.dashboard("live"))["quota"]["used"] == 1
    assert next(c for c in await s.commands() if c["id"] == command["id"])["status"] == "uncertain"
    # Rediscovery retains sending history without reviving the deleted chat.
    new = await s.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    await s.import_jobs(
        [JobInput.model_validate({k: job[k] for k in JobInput.model_fields})], new["id"]
    )
    restored = (await s.dashboard("live"))["jobs"][0]
    assert restored["status"] == "uncertain" and restored["taskIds"] == [new["id"]]


async def test_delete_during_model_parse_cannot_recreate_conversation(container, monkeypatch):
    s = container.jobs
    first = await s.create_task(TaskInput(prompt="上海前端", criteria=Criteria()))
    await s.save_settings(SettingsInput(apiKey="fixture"))
    started, finish = asyncio.Event(), asyncio.Event()

    async def intent(*_):
        started.set()
        await finish.wait()
        return SearchPlan.model_validate(
            {
                "city": "上海",
                "total": 150,
                "groups": [
                    {
                        "id": "fullstack",
                        "name": "全栈",
                        "roles": ["全栈工程师"],
                        "queries": ["全栈工程师"],
                        "count": 150,
                        "salaryMin": 22,
                        "salaryMax": 30,
                    }
                ],
            }
        )

    monkeypatch.setattr(s.provider, "intent", intent)
    pending = asyncio.create_task(
        s.create_task(TaskInput(prompt="只看全栈", conversationId=first["conversationId"]))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    await s.delete_conversation(first["conversationId"])
    finish.set()
    with pytest.raises(ConversationNotFound):
        await pending
    assert (await s.dashboard("live"))["conversations"] == []
