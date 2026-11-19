from unittest.mock import AsyncMock

import pytest

from app.composition import build_container
from app.core.config import Settings
from app.domain.matching import classify
from app.domain.schemas import TaskInput
from app.infra.db import now, put, require


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("你好，方便发一份简历吗？", "resume_request"),
        ("请发送附件简历，谢谢", "resume_request"),
        ("您的经历与岗位不是很匹配，祝您求职顺利", "rejection"),
        ("目前不太合适，感谢关注", "rejection"),
        ("可以安排一下面试时间吗？", "interview"),
        ("请问您期望薪资是多少？", "question"),
    ],
)
def test_reply_classification(text, intent):
    assert classify(text) == intent


async def test_reply_preserves_request_followed_by_thanks_and_read_state(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    try:
        s = c.jobs
        await s.create_task(TaskInput(prompt="上海前端22-30k", mode="demo"))
        job = (await s.dashboard("demo"))["jobs"][0]
        async with s.db.transaction() as session:
            await s.ingest_thread(
                session,
                job,
                [
                    {"id": "own", "role": "candidate", "text": "您好", "at": now()},
                    {"id": "hr1", "role": "recruiter", "text": "可以发一份简历吗？", "at": now()},
                    {"id": "hr2", "role": "recruiter", "text": "谢谢", "at": now()},
                ],
            )
        thread = (await s.dashboard("demo"))["threads"][0]
        assert thread["intent"] == "resume_request" and thread["unread"]
        assert (await s.mark_thread_read(thread["id"]))["unread"] is False
        async with s.db.transaction() as session:
            job = await require(session, "job", job["id"])
            await s.ingest_thread(
                session,
                job,
                [
                    {"id": "own2", "role": "candidate", "text": "这是简历", "at": now()},
                    {"id": "hr3", "role": "recruiter", "text": "很抱歉，目前不太合适", "at": now()},
                ],
            )
        thread = (await s.dashboard("demo"))["threads"][0]
        assert thread["intent"] == "rejection" and thread["unread"]
    finally:
        await c.db.close()


async def test_monitor_exposes_failure_stops_automatic_retries_and_allows_manual_retry(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    try:
        s = c.jobs
        await s.create_task(TaskInput(prompt="上海前端22-30k", mode="demo"))
        job = (await s.dashboard("demo"))["jobs"][0]
        async with s.db.transaction() as session:
            job.update(mode="live", status="contacted")
            await put(session, "job", job)
        s.bridge.update(lastSeen=now(), ready=True)
        assert (await s.monitor())["queued"]
        monitor = (await s.dashboard("live"))["replyMonitor"]
        assert monitor["status"] == "queued"
        command = await s.next_command()
        assert command["args"]["jobs"][0]["recruiter"] == job["recruiter"]
        await s.command_result(
            command["id"],
            {
                "ok": False,
                "uncertain": False,
                "message": "聊天页无法读取",
                "meta": {"checked": 0, "skipped": [{"jobId": job["id"], "reason": "未找到会话"}]},
            },
        )
        monitor = (await s.dashboard("live"))["replyMonitor"]
        assert monitor["status"] == "failed" and monitor["skipped"][0]["jobId"] == job["id"]
        assert not (await s.monitor(auto=True))["queued"]
        assert (await s.monitor())["queued"]
    finally:
        await c.db.close()


async def test_reply_reading_reuses_chat_when_multiple_tabs_exist_and_can_open_chat(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    try:
        browser = c.boss_browser
        from types import SimpleNamespace

        def page(url):
            return SimpleNamespace(url=url, is_closed=lambda: False, on=lambda *args: None)

        first, second = (
            page("https://www.zhipin.com/web/geek/chat"),
            page("https://www.zhipin.com/web/geek/chat?id=2"),
        )
        browser._page = page("https://www.zhipin.com/web/geek/jobs")
        browser._context = SimpleNamespace(pages=[first, second], new_page=AsyncMock())
        assert await browser._execution_page("messages") is first
        new = page("about:blank")
        browser._context = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=new))
        browser._navigate = AsyncMock()
        assert await browser._execution_page("messages") is new
        browser._navigate.assert_awaited_once_with(new, "https://www.zhipin.com/web/geek/chat")
    finally:
        await c.db.close()


async def test_platform_analysis_cards_are_not_recruiter_replies(tmp_path):
    c = await build_container(Settings(data_dir=tmp_path))
    try:
        s = c.jobs
        await s.create_task(TaskInput(prompt="上海前端22-30k", mode="demo"))
        job = (await s.dashboard("demo"))["jobs"][0]
        async with s.db.transaction() as session:
            await s.ingest_thread(
                session,
                job,
                [
                    {
                        "id": "system",
                        "role": "recruiter",
                        "text": "你与该职位竞争者PK情况 查看详细分析",
                        "at": now(),
                    },
                    {"id": "own", "role": "candidate", "text": "您好", "at": now()},
                ],
            )
        thread = (await s.dashboard("demo"))["threads"][0]
        assert not thread["unread"]
        assert [m["role"] for m in thread["messages"]] == ["candidate"]
    finally:
        await c.db.close()
