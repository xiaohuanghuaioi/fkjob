import asyncio
import json

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import Criteria, SettingsInput, TaskInput
from app.domain.sync import changes_after
from app.infra.db import StateChange, put, require


@pytest_asyncio.fixture
async def container(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    yield c
    await c.db.close()


async def test_publish_is_atomic_rollback_does_not_change_cursor_or_wake_readers(container):
    db = container.db
    cursor, generation = db.revision, db.generation
    with pytest.raises(ValueError):
        async with db.transaction() as session:
            await put(
                session,
                "conversation",
                {"id": "rollback", "title": "not committed", "mode": "live"},
            )
            assert (await changes_after(db, cursor))["changes"] == []
            raise ValueError("rollback")
    assert db.revision == cursor and db.generation == generation
    async with db.transaction() as session:
        await put(
            session, "conversation", {"id": "committed", "title": "committed", "mode": "live"}
        )
        assert db.revision == cursor
    data = await changes_after(db, cursor)
    assert data["changes"][0]["data"]["title"] == "committed"
    assert db.revision > cursor and db.generation > generation


async def test_updates_send_changed_fields_and_coalesce_repeated_writes(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    cursor = container.db.revision
    await jobs.rename_conversation(task["conversationId"], "第一次修改")
    await jobs.rename_conversation(task["conversationId"], "最后一次修改")
    data = await changes_after(container.db, cursor)
    assert len(data["changes"]) == 1
    patch = data["changes"][0]
    assert patch["data"]["title"] == "最后一次修改"
    assert set(patch["data"]) == {"title", "updatedAt"}
    assert patch["replace"] is False
    # A status-only change must not resend a large JD/greeting/evidence.
    async with container.db.transaction() as session:
        await put(
            session,
            "job",
            {"id": "job", "mode": "live", "description": "JD" * 10000, "status": "new"},
        )
    cursor = container.db.revision
    async with container.db.transaction() as session:
        job = await require(session, "job", "job")
        job["status"] = "shortlisted"
        await put(session, "job", job)
    data = await changes_after(container.db, cursor)
    assert data["changes"][0]["data"] == {"status": "shortlisted"}
    assert len(json.dumps(data)) < 500


async def test_noop_writes_do_not_produce_changes_or_wake_streams(container):
    cursor = container.db.revision
    generation = container.db.generation
    async with container.db.transaction() as session:
        settings = await require(session, "meta", "settings")
        await put(session, "meta", settings)
    assert container.db.revision == cursor and container.db.generation == generation


async def test_mutating_nested_input_after_put_is_not_mistaken_for_a_noop(container):
    async with container.db.transaction() as session:
        row = {"id": "nested", "mode": "live", "counts": {"collected": 0}}
        await put(session, "task", row)
        row["counts"]["collected"] = 10
        await put(session, "task", row)
    async with container.db.read() as session:
        assert (await require(session, "task", "nested"))["counts"]["collected"] == 10
    data = await changes_after(container.db, container.db.revision - 1)
    assert data["changes"][0]["data"]["counts"]["collected"] == 10


async def test_public_changes_exclude_credentials_command_arguments_and_resume_bodies(container):
    cursor = container.db.revision
    await container.jobs.save_settings(SettingsInput(apiKey="secret-must-not-leak"))
    async with container.db.transaction() as session:
        await put(
            session,
            "command",
            {
                "id": "cmd",
                "type": "resume",
                "taskId": "run",
                "status": "queued",
                "args": {"base64": "private-attachment", "token": "private-token"},
                "result": {
                    "ok": False,
                    "uncertain": True,
                    "code": "CHAT_INPUT_MISSING",
                    "message": "目标聊天框未识别",
                    "data": {"token": "private-result-token"},
                },
            },
        )
        await put(
            session,
            "resume",
            {
                "id": "resume",
                "jobId": "job",
                "mode": "live",
                "state": "ready",
                "html": "large-private-html",
                "content": "large-private-markdown",
            },
        )
    data = await changes_after(container.db, cursor)
    raw = json.dumps(data)
    for private in (
        "encryptedKey",
        "secret-must-not-leak",
        "private-attachment",
        "private-token",
        "private-result-token",
        "large-private-html",
        "large-private-markdown",
    ):
        assert private not in raw
    assert any(p["data"].get("hasApiKey") for p in data["changes"])
    command = next(p["data"] for p in data["changes"] if p["kind"] == "command")
    assert command["result"] == {
        "ok": False,
        "uncertain": True,
        "code": "CHAT_INPUT_MISSING",
        "message": "目标聊天框未识别",
    }


async def test_changes_survive_restart_and_old_cursor_requires_reset(container):
    task = await container.jobs.create_task(TaskInput(prompt="上海前端22-30K", criteria=Criteria()))
    cursor = container.db.revision
    await container.jobs.rename_conversation(task["conversationId"], "重启后补发")
    other = await build_container(container.config)
    try:
        data = await changes_after(other.db, cursor)
        assert data["changes"][0]["data"]["title"] == "重启后补发"
        async with other.db.transaction() as session:
            await session.execute(delete(StateChange).where(StateChange.seq < other.db.revision))
        assert (await changes_after(other.db, 0))["reset"]
        assert (await changes_after(other.db, other.db.revision + 10))["reset"]
    finally:
        await other.db.close()


async def test_commit_wakes_multiple_subscribers_without_poll_interval(container):
    db = container.db
    generation = db.generation
    listeners = [asyncio.create_task(db.wait_for_change(generation)) for _ in range(3)]
    await asyncio.sleep(0)
    async with db.transaction() as session:
        await put(session, "conversation", {"id": "wake", "title": "wake", "mode": "live"})
    await asyncio.wait_for(asyncio.gather(*listeners), timeout=0.5)
    # A subscriber that starts after a commit must not miss the notification.
    await asyncio.wait_for(db.wait_for_change(generation), timeout=0.5)


async def test_snapshot_omits_resume_documents_but_file_storage_is_intact(container):
    jobs = container.jobs
    task = await jobs.create_task(TaskInput(prompt="上海前端22-30K", mode="demo"))
    snapshot = await jobs.dashboard("demo")
    job = snapshot["jobs"][0]
    async with container.db.transaction() as session:
        await put(
            session,
            "resume",
            {
                "id": "test_resume",
                "jobId": job["id"],
                "mode": "demo",
                "createdAt": task["createdAt"],
                "html": "html content",
                "content": "markdown content",
                "state": "ready",
            },
        )
    snapshot = await jobs.dashboard("demo")
    assert "html" not in snapshot["resumes"][0] and "content" not in snapshot["resumes"][0]
    assert snapshot["syncCursor"] == container.db.revision
    async with container.db.read() as session:
        assert (await require(session, "resume", "test_resume"))["html"] == "html content"
        assert (
            await session.scalar(select(StateChange.seq).order_by(StateChange.seq.desc()))
            == snapshot["syncCursor"]
        )
