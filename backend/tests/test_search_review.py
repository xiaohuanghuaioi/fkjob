import copy
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from test_search_plans import job_row, model_plan, plan_output

from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import ResultInput, SettingsInput, TaskInput
from app.domain.search_review import answer_review
from app.infra.db import command_items, now, put, require
from app.main import create_app


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    jobs.bridge.update(lastSeen=now(), ready=True, armed=False)
    plan = plan_output(3)
    plan.update(groups=plan["groups"][:1], total=3)
    await model_plan(container, monkeypatch, plan)
    async with jobs.db.transaction() as s:
        settings = await require(s, "meta", "settings")
        settings["searchBatchReview"] = True
        await put(s, "meta", settings)
    task = await jobs.create_task(TaskInput(prompt="重新找一批前端岗位"))
    await jobs.agent.step(task["id"])
    command = await jobs.next_command()
    assert command
    # Repeated progress and final results must produce only one review with all candidates.
    rows = [
        job_row("one"),
        job_row("two"),
        job_row("sales", title="Agent销售经理"),
    ]
    async with jobs.db.transaction() as s:
        state = await require(s, "search_state", task["id"])
        state["seenIds"] = ["/job_detail/two.html"]
        await put(s, "search_state", state)
    await jobs.search_progress(
        command["id"],
        {"collected": 1, "uniqueObserved": 1, "data": rows[:1], "observedData": rows[:1]},
    )
    # The candidate count can stay flat while scrolling reveals previously
    # seen or filtered cards; those observations must still be persisted.
    await jobs.search_progress(
        command["id"],
        {
            "collected": 1,
            "uniqueObserved": 3,
            "data": rows[:1],
            "observedData": rows,
        },
    )
    await jobs.command_result(
        command["id"],
        {
            "ok": True,
            "uncertain": False,
            "data": rows[:1],
            "observedData": rows,
            "meta": {"uniqueObserved": 3, "duplicateCount": 1, "repeatedScanCount": 5},
        },
    )
    yield jobs, task["id"], command["id"]
    await container.db.close()


async def test_review_pauses_reads_survives_reload_and_plain_resume(setup):
    jobs, id, review_id = setup
    task = await jobs.resume_task(id)
    assert task["status"] == "required_action"
    assert task["stage"] == "review_batch"
    assert task["searchReview"]["status"] == "pending"
    assert len(task["searchReview"]["candidates"]) == 3
    assert sum(row["recommended"] for row in task["searchReview"]["candidates"]) == 1
    previously_seen = next(
        row for row in task["searchReview"]["candidates"] if row["externalId"].endswith("two.html")
    )
    assert previously_seen["recommendationReason"] == "此前已见过，按去重规则暂不推荐"
    assert task["searchReview"]["kind"] == "list_batch"
    assert task["searchReview"]["recognizedCount"] == 3
    assert task["searchReview"]["observedCount"] == 3
    assert task["searchReview"]["duplicateCount"] == 1
    assert task["searchReview"]["repeatedScanCount"] == 5
    assert await jobs.next_command() is None
    await jobs.initialize()
    await jobs.agent.step(id)
    history = await jobs.conversation(task["conversationId"])
    assert history["tasks"][0]["searchReview"] == task["searchReview"]
    async with jobs.db.read() as s:
        assert not await command_items(s, task_id=id, types=("detail", "greet"))
        assert (await require(s, "search_review", review_id))["status"] == "pending"


async def test_progress_reports_do_not_schedule_details_before_confirmation(setup):
    jobs, id, _ = setup
    async with jobs.db.read() as s:
        task = await require(s, "task", id)
        latest = task["searchProgress"]["groups"][0]["latestBatch"]
        assert latest["candidates"] == 1
        assert task["counts"]["collected"] == 1
        assert task["counts"]["detailed"] == 0


async def test_disabling_review_releases_existing_batch_and_preserves_selection(setup):
    jobs, id, review_id = setup
    async with jobs.db.read() as s:
        before = await require(s, "search_state", id)
    await jobs.save_settings(SettingsInput(searchBatchReview=False))
    async with jobs.db.read() as s:
        task = await require(s, "task", id)
        review = await require(s, "search_review", review_id)
        state = await require(s, "search_state", id)
        assert review["status"] == "answered"
        assert review["answeredBy"] == "system_review_disabled"
        assert set(review["selectedIds"]) == set(before["pending"]) | set(before["accepted"])
        assert state["seenIds"] == before["seenIds"]
        assert task["stage"] != "review_batch"
        assert len(await command_items(s, task_id=id, types=("detail",))) == 1
        assert not await command_items(s, task_id=id, types=("greet", "resume"))
    await jobs.save_settings(SettingsInput(searchBatchReview=False))
    async with jobs.db.read() as s:
        assert len(await command_items(s, task_id=id, types=("detail",))) == 1


async def test_disabling_review_preserves_explicit_pause(setup):
    jobs, id, review_id = setup
    await answer_review(jobs, id, review_id, "pause")
    await jobs.save_settings(SettingsInput(searchBatchReview=False))
    async with jobs.db.read() as s:
        task = await require(s, "task", id)
        assert task["stage"] == "paused"
        assert task["status"] == "required_action"
        assert task["searchReview"]["status"] == "answered"
        assert not await command_items(s, task_id=id, types=("detail",))


async def test_keep_resumes_details_once_and_rejects_conflicting_answer(setup):
    jobs, id, review_id = setup
    async with jobs.db.read() as s:
        before = await require(s, "task", id)
        selected = [row["id"] for row in before["searchReview"]["candidates"] if row["recommended"]]
    task = await answer_review(jobs, id, review_id, "keep", selected)
    assert task["searchReview"]["choice"] == "keep"
    async with jobs.db.read() as s:
        commands = await command_items(s, task_id=id, types=("detail",))
        assert len(commands) == 1
    assert await answer_review(jobs, id, review_id, "keep", selected) == task
    with pytest.raises(ValueError, match="已确认"):
        await answer_review(jobs, id, review_id, "skip")
    detail = await jobs.next_command()
    assert detail and detail["type"] == "detail"


async def test_review_can_select_a_list_false_negative_and_auto_confirm_matching_filter(setup):
    jobs, id, review_id = setup
    async with jobs.db.read() as s:
        task = await require(s, "task", id)
        review = task["searchReview"]
        recommended = {row["id"] for row in review["candidates"] if row["recommended"]}
        false_negative = next(row["id"] for row in review["candidates"] if not row["recommended"])
    task = await answer_review(
        jobs,
        id,
        review_id,
        "keep",
        [*recommended, false_negative],
        auto_accept_future=False,
    )
    assert task["searchReview"]["selectedIds"] == sorted([*recommended, false_negative])
    assert not task["searchReview"]["autoAcceptFuture"]
    async with jobs.db.read() as s:
        state = await require(s, "search_state", id)
        job = await require(s, "job", false_negative)
        assert false_negative in state["pending"]
        assert id in job["taskIds"]


async def test_auto_review_requires_exact_agreement_with_recommendations(setup):
    jobs, id, review_id = setup
    async with jobs.db.read() as s:
        task = await require(s, "task", id)
        selected = [row["id"] for row in task["searchReview"]["candidates"] if row["recommended"]]
    task = await answer_review(jobs, id, review_id, "keep", selected, auto_accept_future=True)
    assert task["searchReview"]["autoAcceptFuture"] is True
    async with jobs.db.read() as s:
        state = await require(s, "search_state", id)
        assert state["autoReviewApproved"] is True


async def test_auto_review_cannot_be_enabled_when_system_recommends_nothing(setup):
    jobs, id, review_id = setup
    async with jobs.db.transaction() as s:
        review = await require(s, "search_review", review_id)
        for row in review["candidates"]:
            row["recommended"] = False
        await put(s, "search_review", review)
        task = await require(s, "task", id)
        task["searchReview"] = review
        await put(s, "task", task)
    with pytest.raises(ValueError, match="完全按系统建议"):
        await answer_review(jobs, id, review_id, "keep", [], auto_accept_future=True)


async def test_skip_frees_slots_preserves_cursor_seen_and_unrelated_job_history(setup):
    jobs, id, review_id = setup
    async with jobs.db.transaction() as s:
        before = copy.deepcopy(await require(s, "search_state", id))
        task = await require(s, "task", id)
        row_id = task["searchReview"]["candidates"][0]["id"]
        job = await require(s, "job", row_id)
        job["taskIds"].append("earlier_task")
        await put(s, "job", job)
    task = await answer_review(jobs, id, review_id, "skip")
    assert task["counts"]["collected"] == 0
    async with jobs.db.read() as s:
        state = await require(s, "search_state", id)
        reviewed_ids = {row["externalId"] for row in task["searchReview"]["candidates"]}
        assert state["seenIds"] == sorted(set(before["seenIds"]) | reviewed_ids)
        assert not state["pending"] and not state["accepted"]
        assert not await command_items(s, task_id=id, types=("detail", "greet"))
        job = await require(s, "job", row_id)
        assert job["taskIds"] == ["earlier_task"]
        assert not job.get("archived")
    await jobs.agent.step(id)
    command = await jobs.next_command()
    assert command and command["type"] == "search"
    assert set(before["seenIds"]) <= set(command["args"]["excludeIds"])


async def test_pause_keeps_question_answerable_and_cancel_cannot_resurrect(setup):
    jobs, id, review_id = setup
    task = await answer_review(jobs, id, review_id, "pause")
    assert task["stage"] == "paused"
    assert task["searchReview"]["status"] == "pending"
    assert (await jobs.resume_task(id))["stage"] == "paused"
    await jobs.task_action(id, "cancel")
    with pytest.raises(ValueError, match="已取消"):
        await answer_review(jobs, id, review_id, "keep")


async def test_question_cannot_answer_another_task(setup):
    jobs, id, review_id = setup
    async with jobs.db.transaction() as s:
        other = copy.deepcopy(await require(s, "task", id))
        other["id"] = "other"
        await put(s, "task", other)
    with pytest.raises(ValueError, match="不属于"):
        await answer_review(jobs, "other", review_id, "keep")


async def test_review_api_validates_options_and_routes_before_generic_task_action(setup):
    jobs, id, review_id = setup
    app = create_app(jobs.config)
    app.state.container = SimpleNamespace(jobs=jobs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        invalid = await client.post(
            f"/api/tasks/{id}/search-review", json={"reviewId": review_id, "choice": "send"}
        )
        assert invalid.status_code == 422
        response = await client.post(
            f"/api/tasks/{id}/search-review", json={"reviewId": review_id, "choice": "keep"}
        )
        assert response.status_code == 200
        assert response.json()["searchReview"]["choice"] == "keep"


def test_bridge_result_schema_preserves_observed_list_cards():
    row = job_row("one")
    result = ResultInput.model_validate({"ok": True, "data": [row], "observedData": [row]})
    assert result.observedData == [row]
