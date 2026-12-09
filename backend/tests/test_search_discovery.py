"""Discovery recall, low-yield recovery and request pacing remain separate."""

import copy

import pytest
import pytest_asyncio
from test_search_plans import job_row, model_plan, plan_output

from app.composition import build_container
from app.core.config import Settings
from app.domain.matching import job_id, rank, search_filter
from app.domain.schemas import Criteria, JobInput, TaskInput
from app.domain.search import AI_TITLE_RULE_VERSION
from app.infra.db import command_items, now, put, require

APPLICATION_JD = (
    "负责基于 Python 开发大模型应用，构建 RAG 知识库和 Agent 工具调用，"
    "使用 LangGraph 编排任务，开发接口并优化文档检索效果。"
) * 3
TRAINING_JD = "负责视觉算法训练，优化图像分类和目标检测模型，研究损失函数，分析训练数据。" * 5


@pytest.mark.parametrize(
    "title", ["AI开发工程师", "AI架构师", "大模型开发工程师", "RAG工程师", "AI应用/解决方案方向"]
)
def test_ambiguous_ai_titles_need_a_jd_before_the_application_direction_is_decided(title):
    criteria = Criteria(roles=["AI应用开发工程师"], salaryMin=20, salaryMax=40)
    job = JobInput.model_validate(job_row("broad", title=title)).model_dump()
    assert search_filter(job, criteria)
    assert not search_filter(job, criteria, full=True)
    assert not rank(job, criteria, {"facts": []})["eligible"]
    job["description"] = APPLICATION_JD
    assert search_filter(job, criteria, full=True)
    assert rank(job, criteria, {"facts": []})["eligible"]
    job["description"] = TRAINING_JD
    assert not search_filter(job, criteria, full=True)
    assert not rank(job, criteria, {"facts": []})["eligible"]


@pytest.mark.parametrize(
    "changes",
    [
        {"salaryText": "5-8K"},
        {"city": "北京"},
        {"title": "AI开发销售顾问"},
        {"title": "AI眼镜摄像头模组开发工程师"},
        {"title": "AI大模型测试开发工程师"},
        {"title": "AI资深产品专家-开发者服务"},
    ],
)
def test_more_recall_does_not_relax_hard_filters(changes):
    job = JobInput.model_validate(
        job_row("hard", title="AI开发工程师", description=APPLICATION_JD, **changes)
        if "title" not in changes
        else job_row("hard", description=APPLICATION_JD, **changes)
    ).model_dump()
    criteria = Criteria(roles=["AI应用开发工程师"], salaryMin=20, salaryMax=40)
    assert not search_filter(job, criteria)
    assert not rank(job, criteria, {"facts": []})["eligible"]


@pytest_asyncio.fixture
async def discovery(tmp_path, monkeypatch):
    value = await build_container(Settings(data_dir=tmp_path))
    value.jobs.bridge.update(lastSeen=now(), ready=True, armed=False)
    output = plan_output(3, strategy="sequential", rotationRequested=False)
    output["groups"] = [output["groups"][2]]
    output["groups"][0].update(
        roles=["AI应用开发工程师"], queries=["AI应用", "大模型应用", "AI Agent"]
    )
    output["total"] = 3
    await model_plan(value, monkeypatch, output)
    task = await value.jobs.create_task(TaskInput(prompt="上海找3个AI应用开发岗位"))
    await value.jobs.agent.step(task["id"])
    command = await value.jobs.next_command()
    yield value.jobs, task, command
    await value.db.close()


async def finish_search(jobs, cmd, rows, *, cursor=None):
    await jobs.command_result(
        cmd["id"],
        {
            "ok": True,
            "data": rows,
            "meta": {"stopReason": "target_reached", **({"cursor": cursor} if cursor else {})},
        },
    )


async def test_generic_titles_are_actually_read_but_unrelated_jds_never_fill_the_target(discovery):
    jobs, task, command = discovery
    await finish_search(
        jobs,
        command,
        [job_row("application", title="AI开发工程师"), job_row("training", title="AI架构师")],
    )
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        assert len(state["pending"]) == 2 and not state["accepted"]
    for _ in range(2):
        detail = await jobs.next_command()
        assert detail["type"] == "detail"
        await jobs.command_result(
            detail["id"],
            {
                "ok": True,
                "data": {
                    "description": APPLICATION_JD
                    if "/application.html" in detail["args"]["url"]
                    else TRAINING_JD
                },
            },
        )
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        assert len(state["accepted"]) == 1 and not state["pending"]
        assert (await require(session, "task", task["id"]))["searchProgress"]["found"] == 1
        assert not await command_items(session, types=("greet", "resume"))


async def test_clear_application_matches_get_detail_slots_before_ambiguous_titles(discovery):
    jobs, task, command = discovery
    rows = [job_row(f"broad-{i}", title="AI开发工程师") for i in range(3)]
    exact = job_row("exact", title="大模型应用开发工程师")
    await finish_search(jobs, command, [*rows, exact])
    detail = await jobs.next_command()
    assert detail["type"] == "detail" and detail["args"]["url"] == exact["url"]
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        assert len(state["pending"]) == 3 and not state["accepted"]
        assert rows[-1]["externalId"] not in state["seenIds"]


async def test_two_unproductive_batches_change_keyword_and_preserve_original_position(discovery):
    jobs, task, first = discovery
    cursor = {
        "url": "https://www.zhipin.com/web/geek/jobs?query=AI应用&city=101020100&salary=405,406",
        "scrollTop": 9000,
        "tailIds": ["old"],
    }
    await finish_search(jobs, first, [], cursor=cursor)
    await jobs.agent.step(task["id"])
    second = await jobs.next_command()
    assert second["args"]["query"] == first["args"]["query"]
    await finish_search(jobs, second, [], cursor=cursor)
    await jobs.agent.step(task["id"])
    third = await jobs.next_command()
    assert third["args"]["query"] != first["args"]["query"]
    async with jobs.db.transaction() as session:
        state = await require(session, "search_state", task["id"])
        original = state["queries"]["ai"][0]
        assert not original["exhausted"] and not original["deferred"]
        current = await require(session, "task", task["id"])
        old_plan = await jobs.search.read_plan(session, current, copy.deepcopy(first))
        assert old_plan["cursor"] == cursor
        assert current["status"] != "completed"


async def test_resume_rechecks_previously_rejected_generic_titles_without_rereading_the_list(
    discovery,
):
    jobs, task, command = discovery
    await jobs.command_result(
        command["id"], {"ok": False, "uncertain": False, "code": "PAGE_NOT_ACTIVE"}
    )
    row = JobInput.model_validate(job_row("recover-generic", title="AI开发工程师")).model_dump()
    async with jobs.db.transaction() as session:
        state = await require(session, "search_state", task["id"])
        state["aiTitleRuleVersion"] = 1
        state["seenIds"] = [row["externalId"]]
        await put(session, "search_state", state)
        await put(
            session,
            "job_listing",
            {
                "id": job_id("boss", row["externalId"], "live"),
                "mode": "live",
                "data": row,
                "fetchedAt": now(),
            },
        )
    await jobs.resume_task(task["id"])
    await jobs.resume_task(task["id"])
    detail = await jobs.next_command()
    assert detail["type"] == "detail" and detail["args"]["url"] == row["url"]
    async with jobs.db.read() as session:
        state = await require(session, "search_state", task["id"])
        assert state["aiTitleRuleVersion"] == AI_TITLE_RULE_VERSION
        assert len(state["pending"]) == 1 and not state["accepted"]
        assert len(await command_items(session, task_id=task["id"], types=("detail",))) == 1


def test_read_pacing_stays_conservative(tmp_path, monkeypatch):
    for key in (
        "BOSS_READ_INTERVAL_SECONDS",
        "BOSS_READ_STEP_SECONDS",
        "BOSS_WAIT_VARIATION_RATIO",
    ):
        monkeypatch.delenv("FKJOB_" + key, raising=False)
    config = Settings(data_dir=tmp_path, _env_file=None)
    assert config.boss_read_interval_seconds == config.boss_read_step_seconds == 20
    assert config.boss_wait_variation_ratio == 1


async def test_low_yield_switches_direction_even_when_the_original_list_is_advancing(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    jobs.bridge.update(lastSeen=now(), ready=True, armed=False)
    output = plan_output(2, strategy="sequential", rotationRequested=False)
    output["groups"] = output["groups"][:2]
    output["total"] = 4
    await model_plan(container, monkeypatch, output)
    try:
        task = await jobs.create_task(TaskInput(prompt="上海找4个前端或全栈岗位，数量不限"))
        for index in range(2):
            await jobs.agent.step(task["id"])
            command = await jobs.next_command()
            assert command["args"]["groupId"] == "frontend"
            await finish_search(
                jobs,
                command,
                [],
                cursor={
                    "url": "https://www.zhipin.com/web/geek/jobs?query=前端工程师",
                    "scrollTop": (index + 1) * 2000,
                    "tailIds": [str(index)],
                },
            )
        await jobs.agent.step(task["id"])
        next_command = await jobs.next_command()
        assert next_command["args"]["groupId"] == "fullstack"
        async with jobs.db.read() as session:
            state = await require(session, "search_state", task["id"])
            original = state["queries"]["frontend"][0]
            assert original["lastBatch"]["advanced"]
            assert not original["exhausted"] and not original["deferred"]
            assert not await command_items(session, types=("greet", "resume"))
    finally:
        await container.db.close()
