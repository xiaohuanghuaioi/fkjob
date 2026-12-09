import asyncio
import shutil
from collections import Counter

import httpx
import pytest
import pytest_asyncio

from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import JobInput, SettingsInput, TaskInput
from app.infra.db import get, items, put, require


@pytest_asyncio.fixture
async def draft_queue(tmp_path, sample_reports):
    container = await build_container(Settings(data_dir=tmp_path / "data"))
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海22-30K前端或全栈", mode="demo"))
    jobs.config.reports_dir = tmp_path / "reports"
    root = jobs.config.reports_dir / "projects"
    root.mkdir(parents=True)
    shutil.copy2(sample_reports / "fact-reports.json", root.parent)
    (root / "build.md").write_text(
        "# PDF2App\n本人负责 Python 后端构建任务管理。\n## 模块\nCelery、Redis、阶段日志与失败续跑。"
    )
    await jobs.save_settings(SettingsInput(apiKey="test-key"))
    yield jobs, task
    await container.db.close()


def result(data):
    return {
        "text": f"您好，看到贵司的{data['jd']['title']}。我负责 PDF2App 的 Python 后端构建任务管理，通过 Celery、Redis 执行异步构建，提供阶段日志和失败续跑，希望进一步沟通。",
        "factIds": ["fact_pdfapp_backend"],
        "sourceIds": [data["reports"][0]["id"]],
    }


async def batch_row(jobs, id):
    async with jobs.db.transaction() as s:
        return await require(s, "greeting_batch", id)


async def test_batch_deduplicates_limits_concurrency_and_preserves_manual_draft(
    draft_queue, monkeypatch
):
    jobs, task = draft_queue
    candidates = [j for j in (await jobs.dashboard("demo"))["jobs"] if j["match"]["eligible"]]
    manual = candidates[0]
    await jobs.patch_job(manual["id"], {"greeting": "已保存的手动招呼，不要被整批生成覆盖。"})
    calls, active, maximum = [], 0, 0

    async def fake(settings, system, data):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        calls.append(data["jd"])
        assert "不要写‘参与’" in system
        assert all(not f["text"].startswith("参与") for f in data["facts"])
        await asyncio.sleep(0.01)
        active -= 1
        return result(data)

    monkeypatch.setattr(jobs.provider, "call", fake)
    batch = await jobs.greetings.create(task["id"])
    assert (await jobs.greetings.create(task["id"]))["id"] == batch["id"]
    assert await jobs.greetings.run_next()
    saved = await batch_row(jobs, batch["id"])
    assert saved["status"] == "completed" and maximum == 2
    assert saved["counts"]["completed"] == len(candidates) - 1 == len(calls)
    assert saved["counts"]["skipped"] == 1 and saved["counts"]["failed"] == 0
    data = await jobs.dashboard("demo")
    assert next(j for j in data["jobs"] if j["id"] == manual["id"])["greeting"].startswith("已保存")
    assert not await jobs.commands() and data["quota"]["used"] == data["quota"]["reserved"] == 0
    assert not await jobs.greetings.run_next()
    # A prompt change alone must not force regenerated content or block old drafts.
    async with jobs.db.transaction() as session:
        for job in data["jobs"]:
            if job.get("greetingMeta", {}).get("method") == "model":
                job["greetingMeta"]["promptVersion"] = 1
                await put(session, "job", job)
    again = await jobs.greetings.create(task["id"])
    assert again["status"] == "completed" and again["counts"]["skipped"] == len(candidates)


async def test_failed_items_retry_without_regenerating_successes(draft_queue, monkeypatch):
    jobs, task = draft_queue
    calls = Counter()
    failure_company = None

    async def fake(settings, system, data):
        nonlocal failure_company
        company = data["jd"]["company"]
        calls[company] += 1
        if failure_company is None:
            failure_company = company
        if company == failure_company and calls[company] == 1:
            raise httpx.ConnectError("test unavailable")
        return result(data)

    monkeypatch.setattr(jobs.provider, "call", fake)
    batch = await jobs.greetings.create(task["id"])
    await jobs.greetings.run_next()
    failed = await batch_row(jobs, batch["id"])
    assert failed["counts"]["failed"] == 1
    assert failed["status"] == "completed"
    before_calls = sum(calls.values())
    retry = await jobs.greetings.action(batch["id"], "retry")
    assert retry["counts"]["pending"] == 1
    await jobs.greetings.run_next()
    final = await batch_row(jobs, batch["id"])
    assert sum(calls.values()) == before_calls + 1
    assert final["counts"]["completed"] == final["counts"]["total"]


async def test_cancel_rejects_inflight_outputs_and_leaves_old_drafts(draft_queue, monkeypatch):
    jobs, task = draft_queue
    started, release = asyncio.Event(), asyncio.Event()

    async def fake(settings, system, data):
        started.set()
        await release.wait()
        return result(data)

    monkeypatch.setattr(jobs.provider, "call", fake)
    before = {j["id"]: j["greeting"] for j in (await jobs.dashboard("demo"))["jobs"]}
    batch = await jobs.greetings.create(task["id"])
    runner = asyncio.create_task(jobs.greetings.run_next())
    await asyncio.wait_for(started.wait(), 3)
    await jobs.greetings.action(batch["id"], "cancel")
    release.set()
    await runner
    saved = await batch_row(jobs, batch["id"])
    assert saved["status"] == "canceled" and saved["counts"]["skipped"] == saved["counts"]["total"]
    assert {j["id"]: j["greeting"] for j in (await jobs.dashboard("demo"))["jobs"]} == before


async def test_user_edit_during_generation_wins(draft_queue, monkeypatch):
    jobs, task = draft_queue
    batch = await jobs.greetings.create(task["id"])
    target = batch["items"][0]

    async def fake(settings, system, data):
        if data["jd"]["company"] == target["company"]:
            await jobs.patch_job(
                target["jobId"], {"greeting": "批量生成期间手动修改，保留这份招呼。"}
            )
        return result(data)

    monkeypatch.setattr(jobs.provider, "call", fake)
    await jobs.greetings.run_next()
    saved = await batch_row(jobs, batch["id"])
    assert next(r for r in saved["items"] if r["jobId"] == target["jobId"])["status"] == "skipped"
    async with jobs.db.transaction() as s:
        assert (await require(s, "job", target["jobId"]))["greeting"].startswith("批量生成期间手动")


async def test_restart_resumes_pending_and_preserves_completed(draft_queue, monkeypatch):
    jobs, task = draft_queue

    async def fake(settings, system, data):
        return result(data)

    monkeypatch.setattr(jobs.provider, "call", fake)
    batch = await jobs.greetings.create(task["id"])
    first = await jobs.greetings.claim(batch["id"])
    await jobs.generate_greeting(
        first["jobId"], expected_revision=first["revision"], batch_id=batch["id"]
    )
    await jobs.greetings.claim(batch["id"])
    restarted = await build_container(jobs.config)
    try:
        calls = []

        async def after_restart(settings, system, data):
            calls.append(data["jd"]["company"])
            return result(data)

        monkeypatch.setattr(restarted.jobs.provider, "call", after_restart)
        recovered = await batch_row(restarted.jobs, batch["id"])
        assert recovered["status"] == "queued" and recovered["counts"]["completed"] == 1
        assert recovered["counts"]["active"] == 0
        await restarted.jobs.greetings.run_next()
        final = await batch_row(restarted.jobs, batch["id"])
        assert final["counts"]["completed"] == final["counts"]["total"]
        assert first["company"] not in calls
    finally:
        await restarted.db.close()


async def test_live_collection_completion_automatically_enqueues_and_templates_cannot_send(
    draft_queue,
):
    jobs, _ = draft_queue
    demo = next(
        j
        for j in (await jobs.dashboard("demo"))["jobs"]
        if "前端" in j["title"] and j["match"]["eligible"]
    )
    row = JobInput.model_validate({k: demo[k] for k in JobInput.model_fields})
    imported = await jobs.import_jobs([row], None)
    batch = (await jobs.dashboard("live"))["greetingBatches"][0]
    assert batch["taskId"] == imported["task"]["id"] and batch["counts"]["total"] == 1
    async with jobs.db.transaction() as s:
        target = next(j for j in await items(s, "job") if j["mode"] == "live")
    with pytest.raises(ValueError, match="生成招呼"):
        await jobs.contact([target["id"]])
    # A deleted task cannot accept or finish new batch work.
    async with jobs.db.transaction() as s:
        task = await get(s, "task", batch["taskId"])
        task["conversationDeletedAt"] = "deleted"
        await put(s, "task", task)
    await jobs.greetings.run_next()
    assert (await batch_row(jobs, batch["id"]))["status"] == "canceled"


async def test_participation_word_is_rejected(draft_queue, monkeypatch):
    jobs, task = draft_queue

    async def fake(settings, system, data):
        output = result(data)
        output["text"] += "参与相关开发。"
        return output

    monkeypatch.setattr(jobs.provider, "call", fake)
    batch = await jobs.greetings.create(task["id"])
    await jobs.greetings.run_next()
    saved = await batch_row(jobs, batch["id"])
    assert saved["counts"]["failed"] == saved["counts"]["total"]
    assert all("具体工作" in r["message"] for r in saved["items"])
