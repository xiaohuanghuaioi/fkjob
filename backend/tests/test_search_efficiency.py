"""Efficiency gains must preserve filters, recovery and the no-send boundary."""

import copy
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from test_search_plans import job_row, model_plan, plan_output

from app.composition import build_container
from app.core.config import Settings
from app.domain.matching import job_id
from app.domain.schemas import JobInput, SearchPlan, TaskInput
from app.domain.search import PlannedSearch
from app.domain.search_cache import cursor_key
from app.infra.db import get, items, now, put, require

JD = "负责 React TypeScript 前端开发、组件设计、接口集成和自动化测试。" * 6


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    jobs.bridge.update(lastSeen=now(), ready=True, armed=False)
    output = plan_output(4)
    output["groups"] = output["groups"][:1]
    output["total"] = 4
    await model_plan(container, monkeypatch, output)
    task = await jobs.create_task(TaskInput(prompt="继续补找上海前端"))
    await jobs.agent.step(task["id"])
    command = await jobs.next_command()
    yield container, task, command
    await container.db.close()


async def complete_search(jobs, cmd, rows, **meta):
    await jobs.command_result(
        cmd["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": rows,
            "meta": {"stopReason": "target_reached", **meta},
        },
    )


@pytest.mark.parametrize("next_query", [None, "React前端"])
async def test_sparse_batches_expand_and_keep_the_active_keyword(setup, next_query):
    container, task, command = setup
    jobs = container.jobs
    rows = [job_row("good")] + [job_row(f"low{i}", salaryText="5-8K") for i in range(9)]
    original = command["args"]["query"]
    cursor = {
        "url": f"https://www.zhipin.com/web/geek/jobs?query={original}&city=101020100",
        "scrollTop": 1800,
        "tailIds": [rows[-1]["externalId"]],
    }
    await complete_search(jobs, command, rows, observed=30, duplicateCount=20, cursor=cursor)
    detail = await jobs.next_command()
    assert detail["type"] == "detail"
    await jobs.command_result(
        detail["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": {"description": JD},
        },
    )
    async with jobs.db.transaction() as s:
        current = await require(s, "task", task["id"])
        state = await require(s, "search_state", task["id"])
        assert jobs.search.continuation(state, "frontend")["query"] == original
        selected = next_query or original
        next_cmd = await jobs.search.schedule_selected(
            s, current, "frontend", selected, "select-keyword"
        )
        assert next_cmd["args"]["query"] == original
        assert next_cmd["args"]["maxJobs"] == 30
        read_plan = await jobs.search.read_plan(s, current, next_cmd)
        assert read_plan["cursor"] == cursor
        assert state["queries"]["frontend"][0]["lastBatch"]["verified"] == 1
        assert current["searchProgress"]["found"] == 1
        assert not [c for c in await items(s, "command") if c["type"] == "greet"]
        assert not jobs.bridge["armed"]
    if next_query:
        await jobs.task_action(task["id"], "pause")
        await jobs.resume_task(task["id"])
        async with jobs.db.read() as s:
            retried = await require(s, "command", next_cmd["id"])
            assert retried["status"] == "queued"
            assert retried["args"]["query"] == original


async def test_search_progress_exposes_scroll_and_load_telemetry(setup):
    container, task, command = setup
    jobs = container.jobs
    cursor = {
        "url": "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100",
        "scrollTop": 2400,
        "tailIds": ["/job_detail/good.html"],
    }
    await complete_search(
        jobs,
        command,
        [job_row("good")],
        observed=18,
        uniqueObserved=7,
        duplicateCount=11,
        newCards=1,
        loadActions=3,
        successfulLoads=2,
        failedLoads=1,
        scrollTopBefore=1800,
        scrollTopAfter=2400,
        bottomRetry={"attempted": True, "from": 1800, "to": 2400, "loadedNew": True},
        cursor=cursor,
    )
    detail = await jobs.next_command()
    assert detail["type"] == "detail"
    await jobs.command_result(
        detail["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": {"description": JD},
        },
    )
    async with jobs.db.read() as s:
        current = await require(s, "task", task["id"])
        latest = current["searchProgress"]["groups"][0]["latestBatch"]
        assert latest["query"] == command["args"]["query"]
        assert latest["observed"] == 18
        assert latest["uniqueObserved"] == 7
        assert latest["duplicates"] == 11
        assert latest["newCards"] == 1
        assert latest["loadActions"] == 3
        assert latest["successfulLoads"] == 2
        assert latest["failedLoads"] == 1
        assert latest["scrollTopBefore"] == 1800
        assert latest["scrollTopAfter"] == 2400
        assert latest["bottomRetry"]["loadedNew"] is True


async def test_cursor_survives_restart_but_isolated_from_account_and_filter_changes(setup):
    container, task, command = setup
    jobs = container.jobs
    cursor = {
        "url": "https://www.zhipin.com/web/geek/jobs?query=前端工程师&city=101020100&page=3",
        "scrollTop": 2400,
    }
    assert await jobs.search_progress(command["id"], {"data": [], "collected": 0, "cursor": cursor})
    restarted = await build_container(jobs.config)
    try:
        async with restarted.db.transaction() as s:
            current = await require(s, "task", task["id"])
            cmd = await require(s, "command", command["id"])
            assert (await restarted.jobs.search.read_plan(s, current, cmd))["cursor"] == cursor
            await put(s, "meta", {"id": "boss_account", "key": "other-account"})
            assert (await restarted.jobs.search.read_plan(s, current, cmd))["cursor"] is None
            await put(s, "meta", {"id": "boss_account", "key": ""})
            changed = copy.deepcopy(current)
            changed["searchPlan"]["groups"][0]["salaryMin"] = 25
            assert (await restarted.jobs.search.read_plan(s, changed, cmd))["cursor"] is None
            old = await get(s, "search_cursor", cursor_key(current, cmd["args"]["query"], ""))
            assert old["cursor"] == cursor
    finally:
        await restarted.db.close()


@pytest.mark.parametrize("changed", [None, "salary", "expired", "excluded_jd"])
async def test_jd_cache_reuse_revalidates_identity_freshness_and_full_conditions(setup, changed):
    container, task, command = setup
    jobs = container.jobs
    row = JobInput.model_validate(job_row("cached")).model_dump()
    cached = {**row, "description": JD + (" 外包" if changed == "excluded_jd" else "")}
    stamp = now()
    if changed == "salary":
        cached["salaryText"] = "25-35K"
    if changed == "expired":
        stamp = (datetime.fromisoformat(stamp) - timedelta(hours=7)).isoformat()
    async with jobs.db.transaction() as s:
        if changed == "excluded_jd":
            task["searchPlan"]["excludes"] = ["外包"]
            await put(s, "task", task)
        await put(
            s,
            "job_detail_cache",
            {
                "id": job_id("boss", row["externalId"], "live"),
                "data": cached,
                "verifiedAt": stamp,
            },
        )
    await complete_search(jobs, command, [row])
    async with jobs.db.read() as s:
        state = await require(s, "search_state", task["id"])
        details = [c for c in await items(s, "command") if c["type"] == "detail"]
        if changed in {"salary", "expired"}:
            assert len(details) == 1 and state["pending"] and not state["accepted"]
        elif changed == "excluded_jd":
            assert not details and not state["accepted"] and not state["pending"]
        else:
            assert not details and len(state["accepted"]) == 1 and not state["pending"]
            assert state["queries"]["frontend"][0]["lastBatch"]["verified"] == 1


async def test_rejected_list_cache_uses_current_filters_and_expires(setup):
    container, task, command = setup
    jobs = container.jobs
    row = JobInput.model_validate(job_row("cached-list", salaryText="10-15K")).model_dump()
    async with jobs.db.transaction() as s:
        await put(s, "job_listing", {"id": "list", "mode": "live", "data": row, "fetchedAt": now()})
        plan = await jobs.search.read_plan(s, task, command)
        assert row["externalId"] in plan["excludeIds"]
        changed = copy.deepcopy(task)
        changed["searchPlan"]["groups"][0]["salaryMin"] = 10
        assert (
            row["externalId"]
            not in (await jobs.search.read_plan(s, changed, command))["excludeIds"]
        )
        await put(
            s,
            "job_listing",
            {"id": "list", "mode": "live", "data": row, "fetchedAt": "2001-01-01T00:00:00+08:00"},
        )
        assert (
            row["externalId"] not in (await jobs.search.read_plan(s, task, command))["excludeIds"]
        )


async def test_enlarged_batch_never_consumes_overflow_candidates_or_exceeds_target(setup):
    container, task, command = setup
    jobs = container.jobs
    rows = [job_row(f"overflow{i}") for i in range(10)]
    await complete_search(jobs, command, rows)
    async with jobs.db.read() as s:
        state = await require(s, "search_state", task["id"])
        assert len(state["pending"]) == 4
        assert rows[3]["externalId"] in state["seenIds"]
        assert all(r["externalId"] not in state["seenIds"] for r in rows[4:])
        assert not state["accepted"]
        assert not [c for c in await items(s, "command") if c["type"] == "greet"]


def test_explicit_history_reread_does_not_inherit_another_tasks_position():
    plan = plan_output(2, excludeSeen=False)
    one = {"id": "one", "mode": "live", "searchPlan": SearchPlan.model_validate(plan).model_dump()}
    two = {**one, "id": "two"}
    assert cursor_key(one, "前端", "account") != cursor_key(two, "前端", "account")


async def test_repeated_unchanged_legacy_position_cannot_switch_keywords(setup):
    container, task, command = setup
    jobs = container.jobs
    cursor = {
        "url": "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100",
        "scrollTop": 500,
        "tailIds": ["old-result"],
    }
    await complete_search(jobs, command, [], stopReason="load_limit", cursor=cursor)
    async with jobs.db.transaction() as session:
        current = await require(session, "task", task["id"])
        for index in range(2):
            replay = {
                **command,
                "id": f"same-position-{index}",
                "newCandidates": 0,
                "result": {"meta": {"stopReason": "load_limit", "cursor": cursor}},
            }
            await jobs.search.search_completed(session, current, replay)
        state = await require(session, "search_state", task["id"])
        choice = state["queries"]["frontend"][0]
        assert choice["deferred"] and not choice["exhausted"]
        assert "未确认岗位已耗尽" in choice["deferReason"]
        state["queries"]["frontend"].append(
            {"query": "React前端", "scanned": 0, "exhausted": False, "stopReason": ""}
        )
        await put(session, "search_state", state)
        with pytest.raises(ValueError, match="列表加载停滞"):
            await jobs.search.schedule_selected(
                session, current, "frontend", "React前端", "avoid-stalled-query"
            )
        assert not [c for c in await items(session, "command") if c["type"] == "greet"]


async def test_duplicate_heavy_advancing_pages_release_lock_without_claiming_exhaustion(setup):
    container, task, command = setup
    jobs = container.jobs
    await complete_search(jobs, command, [], stopReason="load_limit")
    async with jobs.db.transaction() as session:
        current = await require(session, "task", task["id"])
        for index in range(4):
            cmd = {
                **command,
                "id": f"advancing-{index}",
                "newCandidates": 0,
                "result": {
                    "meta": {
                        "stopReason": "load_limit",
                        "observed": 90,
                        "duplicateCount": 90,
                        "cursor": {
                            "url": f"https://www.zhipin.com/web/geek/jobs?page={index}",
                            "scrollTop": 500,
                            "tailIds": [str(index)],
                        },
                    }
                },
            }
            await jobs.search.search_completed(session, current, cmd)
        state = await require(session, "search_state", task["id"])
        choice = state["queries"]["frontend"][0]
        assert not choice["deferred"] and not choice["exhausted"]
        assert choice["lastBatch"]["advanced"]
        assert jobs.search.continuation(state, "frontend") is None
        assert jobs.search.active_path(state) is None


async def test_paced_chunks_skip_a_stalled_path_on_resume(setup):
    container, task, command = setup
    jobs = container.jobs
    cursor = {
        "url": "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100",
        "scrollTop": 500,
        "tailIds": ["old-result"],
    }
    await complete_search(jobs, command, [], stopReason="load_limit", cursor=cursor)
    async with jobs.db.transaction() as session:
        current = await require(session, "task", task["id"])
        for count in (5, 10, 15, 20):
            reason = "loading_stalled" if count == 20 else "load_limit"
            batch = {
                **command,
                "id": f"stale-{count}",
                "result": {
                    "meta": {"stopReason": reason, "cursor": {**cursor, "staleLoads": count}}
                },
            }
            await jobs.search.search_completed(session, current, batch)
            state = await require(session, "search_state", task["id"])
            choice = state["queries"]["frontend"][0]
            assert not choice["exhausted"]
            assert choice["deferred"] == (count == 20)
            assert jobs.search.continuation(state, "frontend") is None
    await jobs.task_action(task["id"], "pause")
    await jobs.resume_task(task["id"])
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        choice = state["queries"]["frontend"][0]
        assert not choice["exhausted"] and not choice["deferred"]
        assert choice["yielded"] and choice["stopReason"] == "loading_stalled"
        record = await require(session, "search_cursor", command["args"]["cursorKey"])
        assert record["cursor"] == {**cursor, "staleLoads": 0}


def test_low_yield_direction_releases_other_directions_without_declaring_exhaustion():
    plan = SearchPlan.model_validate(plan_output(2))
    state = {
        "accepted": {"f1": "fullstack", "f2": "fullstack", "a1": "ai", "a2": "ai"},
        "pending": {},
        "nextGroup": 0,
        "batches": {},
        "queries": {g.id: [{"query": g.queries[0], "exhausted": False}] for g in plan.groups},
        "recentBatches": {"frontend": [{"verified": 0}, {"verified": 0}]},
    }
    assert {g.id for g in PlannedSearch.allowed_groups(plan, state)} == {
        "frontend",
        "fullstack",
        "ai",
    }
    assert PlannedSearch.available_slots(plan, state, plan.groups[1]) == 2
    assert not state["queries"]["frontend"][0]["exhausted"]
    # A useful frontend batch restores its priority without changing hard filters.
    state["recentBatches"]["frontend"][0]["verified"] = 1
    assert [g.id for g in PlannedSearch.allowed_groups(plan, state)] == ["frontend"]


@pytest.mark.parametrize("deferred", [False, True])
def test_reallocation_reserves_productive_direction_and_uses_stalled_direction_slots(deferred):
    plan = SearchPlan.model_validate(plan_output(2))
    state = {
        "accepted": {"a1": "ai", "a2": "ai"},
        "pending": {},
        "nextGroup": 0,
        "batches": {},
        "queries": {g.id: [{"query": g.queries[0], "exhausted": False}] for g in plan.groups},
        "recentBatches": {
            "frontend": [{"verified": 0}, {"verified": 0}],
            "fullstack": [{"verified": 1}, {"verified": 0}],
        },
    }
    if deferred:
        state["queries"]["frontend"][0]["deferred"] = True
        state["recentBatches"].pop("frontend")
    allowed = {g.id for g in PlannedSearch.allowed_groups(plan, state)}
    assert "ai" in allowed and "fullstack" in allowed
    assert PlannedSearch.available_slots(plan, state, plan.groups[2]) == 2
    assert PlannedSearch.available_slots(plan, state, plan.groups[1]) == 2
    state["accepted"].update({"a3": "ai", "a4": "ai"})
    assert PlannedSearch.available_slots(plan, state, plan.groups[2]) == 0
    assert PlannedSearch.available_slots(plan, state, plan.groups[1]) == 2
    assert "ai" not in {g.id for g in PlannedSearch.allowed_groups(plan, state)}


@pytest.mark.parametrize("source_account", ["current", "other"])
async def test_already_contacted_recruiter_is_excluded_only_for_current_account(
    setup, source_account
):
    container, task, command = setup
    jobs = container.jobs
    row = JobInput.model_validate(job_row("old-recruiter", recruiterId="known-boss")).model_dump()
    async with jobs.db.transaction() as session:
        await put(session, "meta", {"id": "boss_account", "key": "current"})
        await put(
            session, "job", {**row, "id": "historical-job", "mode": "live", "taskIds": ["old-task"]}
        )
        await put(
            session,
            "command",
            {
                "id": "historical-greet",
                "taskId": "old-task",
                "jobId": "historical-job",
                "type": "greet",
                "status": "completed",
                "args": {},
                "accountKey": source_account,
                "createdAt": now(),
            },
        )
    await complete_search(jobs, command, [job_row("new-job-same-boss", recruiterId="known-boss")])
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        assert bool(state["pending"]) is (source_account == "other")
        if source_account == "current":
            assert not [c for c in await items(session, "command") if c["type"] == "detail"]


async def test_same_recruiter_counts_once_and_unqualified_jd_does_not_fill_target(setup):
    container, task, command = setup
    jobs = container.jobs
    await complete_search(
        jobs,
        command,
        [
            job_row("one", recruiterId="same-boss"),
            job_row("two", recruiterId="same-boss"),
            job_row("wrong-tech", recruiterId="different-boss"),
        ],
    )
    async with jobs.db.read() as session:
        current = await require(session, "task", task["id"])
        assert current["counts"]["collected"] == 3
        assert current["counts"]["matched"] == 0
    for _ in range(3):
        detail = await jobs.next_command()
        assert detail["type"] == "detail"
        description = (
            JD
            if "wrong-tech" not in detail["args"]["url"]
            else "负责前端开发，必须精通 Java。" * 12
        )
        await jobs.command_result(
            detail["id"], {"ok": True, "uncertain": False, "data": {"description": description}}
        )
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        assert len(state["accepted"]) == 1 and not state["pending"]
        current = await require(session, "task", task["id"])
        assert current["searchProgress"]["found"] == 1
        assert current["counts"]["matched"] == 1
        assert not [c for c in await items(session, "command") if c["type"] == "greet"]


async def test_existing_progress_is_revalidated_once_without_erasing_read_history(setup):
    container, task, command = setup
    jobs = container.jobs
    await complete_search(jobs, command, [job_row("legacy-one"), job_row("legacy-two")])
    for _ in range(2):
        detail = await jobs.next_command()
        await jobs.command_result(
            detail["id"], {"ok": True, "uncertain": False, "data": {"description": JD}}
        )
    async with jobs.db.transaction() as session:
        state = await require(session, "search_state", task["id"])
        assert len(state["accepted"]) == 2
        state.pop("readinessVersion")
        await put(session, "search_state", state)
        rejected_id = next(iter(state["accepted"]))
        job = await require(session, "job", rejected_id)
        job["description"] = "负责前端开发，必须精通 Java。" * 12
        await put(session, "job", job)
        current = await require(session, "task", task["id"])
        migrated = await jobs.search.initialize(session, current)
        assert len(migrated["accepted"]) == 1 and migrated["readinessVersion"] == 1
        assert current["searchProgress"]["found"] == 1
        assert current["counts"]["matched"] == 1
        assert (await require(session, "command", command["id"]))["status"] == "completed"
        assert (await jobs.search.initialize(session, current)) == migrated


async def test_stalled_paths_require_resume_before_advancing(setup):
    container, task, command = setup
    jobs = container.jobs
    await complete_search(jobs, command, [], stopReason="loading_stalled")
    async with jobs.db.read() as session:
        current = await require(session, "task", task["id"])
        search = await require(session, "search_state", task["id"])
    assert current["status"] == "required_action"
    assert "尚未读完" in current["message"]
    assert not jobs.search.active_path(search)["exhausted"]
    await jobs.agent.step(task["id"])
    assert await jobs.next_command() is None

    await jobs.resume_task(task["id"])
    await jobs.agent.step(task["id"])
    async with jobs.db.read() as session:
        resumed = await require(session, "search_state", task["id"])
        assert not resumed["queries"]["frontend"][0]["exhausted"]
    retried = await jobs.next_command()
    assert retried and retried["type"] == "search"
