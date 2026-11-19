import asyncio
import contextlib
from unittest.mock import AsyncMock

import pytest
from test_runtime import seed_live as seed_jobs

from app.composition import build_container
from app.core.config import Settings
from app.domain.service import BossActionRequired
from app.domain.sync import changes_after
from app.infra.db import items, put, require

NOTICE = "您已达到沟通上限。您今天已与150位BOSS沟通，休息一下，明天再来吧～"


async def seed_live(service):
    targets = await seed_jobs(service)
    # Queue processing is independent of ranking. Make all fixture jobs
    # eligible so reaching a platform limit has multiple unsent jobs to stop.
    async with service.db.transaction() as session:
        for job in targets:
            job["match"]["eligible"] = True
            await put(session, "job", job)
    return targets


@pytest.mark.parametrize("count", [120, 150])
async def test_bare_communication_count_does_not_block_the_greeting_queue(tmp_path, count):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        before = await jobs.dashboard("live")
        await jobs.observe_contact_limit(f"您今天已与{count}位BOSS沟通，")
        data = await jobs.dashboard("live")
        assert data["contactLimit"] is None
        assert data["quota"] == before["quota"]
        assert await jobs.next_command() is not None
    finally:
        await container.db.close()


@pytest.mark.parametrize("restart", [False, True])
async def test_repairs_persisted_count_only_limits_without_requeueing_sends(tmp_path, restart):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("account-a")
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        await jobs.observe_contact_limit(NOTICE)
        before = await jobs.dashboard("live")
        async with jobs.db.transaction() as session:
            for id in ("boss_contact_limit", "boss_contact_limit:" + jobs.account_key("account-a")):
                limit = await require(session, "meta", id)
                limit["message"] = "您今天已与120位BOSS沟通，"
                await put(session, "meta", limit)
        if restart:
            await container.db.close()
            container = await build_container(Settings(data_dir=tmp_path))
            jobs = container.jobs
        else:
            await jobs.maintain()
        data = await jobs.dashboard("live")
        assert data["contactLimit"] is None
        assert data["quota"]["remaining"] == 150
        assert data["quota"]["used"] == before["quota"]["used"]
        assert await jobs.next_command() is None
        async with jobs.db.read() as session:
            saved = await require(
                session, "meta", "boss_contact_limit:" + jobs.account_key("account-a")
            )
            assert not saved["active"]
        await jobs.observe_boss_account("account-b")
        await jobs.observe_boss_account("account-a")
        assert (await jobs.dashboard("live"))["contactLimit"] is None
    finally:
        await container.db.close()


@pytest.mark.parametrize("uncertain", [False, True])
async def test_platform_limit_stops_entire_greeting_queue_and_publishes_notice(tmp_path, uncertain):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        targets = await seed_live(jobs)
        assert len(targets) > 1
        await jobs.contact([j["id"] for j in targets])
        command = await jobs.next_command()
        assert command
        before = container.db.revision
        await jobs.command_result(
            command["id"],
            {
                "ok": False,
                "uncertain": uncertain,
                "code": "BOSS_CONTACT_LIMIT",
                "message": NOTICE,
            },
        )
        data = await jobs.dashboard("live")
        assert data["contactLimit"]["message"] == NOTICE
        assert data["quota"]["remaining"] == data["quota"]["reserved"] == 0
        assert data["quota"]["used"] == int(uncertain)  # Never invent 150 local sends.
        commands = await jobs.commands()
        assert not [
            c for c in commands if c["type"] == "greet" and c["status"] in {"queued", "leased"}
        ]
        assert all(
            c["result"]["code"] == "BOSS_CONTACT_LIMIT" for c in commands if c["type"] == "greet"
        )
        assert {j["id"]: j["greeting"] for j in data["jobs"]} == {
            j["id"]: j["greeting"] for j in targets
        }
        for job in data["jobs"]:
            assert job["status"] == (
                "uncertain" if uncertain and job["id"] == command["jobId"] else "shortlisted"
            )
        update = await changes_after(container.db, before)
        assert update["quota"]["remaining"] == 0
        assert any(
            p["id"] == "boss_contact_limit" and p["data"]["message"] == NOTICE
            for p in update["changes"]
        )
        assert await jobs.next_command() is None
        unattempted = next(j for j in targets if j["id"] != command["jobId"])
        with pytest.raises(BossActionRequired, match="沟通上限") as error:
            await jobs.contact([unattempted["id"]])
        assert error.value.code == "BOSS_CONTACT_LIMIT"
        jobs.bridge.update(lastSeen=None)
        assert (await jobs.dashboard("live"))["quota"]["remaining"] == 0
    finally:
        await container.db.close()
    restarted = await build_container(Settings(data_dir=tmp_path))
    try:
        data = await restarted.jobs.dashboard("live")
        assert data["contactLimit"]["message"] == NOTICE and data["quota"]["remaining"] == 0
    finally:
        await restarted.db.close()


async def test_observed_limit_is_idempotent_and_does_not_stop_read_commands(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        await jobs.observe_contact_limit(NOTICE)
        revision = container.db.revision
        await jobs.observe_contact_limit(NOTICE)
        assert container.db.revision == revision
        async with jobs.db.transaction() as s:
            read = await jobs.command(
                s, "detail", "monitor", {"url": targets[0]["url"]}, targets[0]["id"]
            )
        assert (await jobs.next_command())["id"] == read["id"]
    finally:
        await container.db.close()


async def test_midnight_clears_day_limit_without_automatically_requeueing_greetings(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        await jobs.observe_contact_limit(NOTICE)
        before = container.db.revision
        monkeypatch.setattr("app.domain.service.today", lambda: "2099-01-02")
        monkeypatch.setattr("app.infra.db.today", lambda: "2099-01-02")
        await jobs.maintain()
        data = await jobs.dashboard("live")
        assert data["contactLimit"] is None and data["quota"]["remaining"] == 150
        update = await changes_after(container.db, before)
        assert any(
            p["id"] == "boss_contact_limit" and p["data"]["active"] is False
            for p in update["changes"]
        )
        assert await jobs.next_command() is None
        await jobs.observe_contact_limit(NOTICE, "2026-11-12")
        assert (await jobs.dashboard("live"))["contactLimit"] is None
        # User explicitly selects the preserved jobs again on the new day.
        assert (await jobs.contact([targets[0]["id"]]))["accepted"] == [targets[0]["id"]]
    finally:
        await container.db.close()


async def test_limit_observation_does_not_resolve_an_inflight_send(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        command = await jobs.next_command()
        await jobs.observe_contact_limit(NOTICE)
        async with jobs.db.read() as s:
            current = await require(s, "command", command["id"])
            assert current["status"] == "leased"
            assert not [
                c
                for c in await items(s, "command")
                if c["status"] == "queued" and c["type"] == "greet"
            ]
        await jobs.command_result(
            command["id"], {"ok": True, "uncertain": False, "message": "已核实送达"}
        )
        data = await jobs.dashboard("live")
        assert data["quota"]["used"] == 1 and data["quota"]["remaining"] == 0
    finally:
        await container.db.close()


async def test_greeting_returns_platform_limit_before_custom_send_without_uncertainty(
    tmp_path, monkeypatch
):
    from test_boss_browser import BrowserContext

    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    page = browser._context.pages[0]
    invoke = AsyncMock(
        side_effect=[
            {"ok": True, "data": {"chatTarget": {"recruiter": "招聘方"}, "chatReady": False}},
            {"ok": True},
            {"ok": False, "uncertain": False, "code": "BOSS_CONTACT_LIMIT", "message": NOTICE},
        ]
    )
    monkeypatch.setattr(browser, "_invoke", invoke)
    try:
        result = await browser._greet({"text": "招呼"}, page)
        assert result["code"] == "BOSS_CONTACT_LIMIT" and not result["uncertain"]
        assert [c.args[0] for c in invoke.await_args_list] == [
            "greet_prepare",
            "greet_open",
            "greet_status",
        ]
    finally:
        await container.db.close()


async def test_account_switch_loads_own_limit_and_quota_and_does_not_requeue(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        await jobs.observe_boss_account("account-a")
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        command = await jobs.next_command()
        assert command
        await jobs.command_result(
            command["id"],
            {
                "ok": False,
                "uncertain": True,
                "code": "BOSS_CONTACT_LIMIT",
                "message": NOTICE,
            },
        )
        assert (await jobs.dashboard("live"))["quota"]["remaining"] == 0
        before = container.db.revision
        assert await jobs.observe_boss_account("account-b")
        data = await jobs.dashboard("live")
        assert data["contactLimit"] is None
        assert data["quota"] == {
            "used": 0,
            "confirmed": 0,
            "uncertain": 0,
            "reserved": 0,
            "remaining": 150,
            "limit": 150,
            "localRemaining": 150,
            "platform": None,
        }
        update = await changes_after(container.db, before)
        assert update["quota"]["remaining"] == 150
        assert any(
            p["id"] == "boss_contact_limit" and p["data"]["active"] is False
            for p in update["changes"]
        )
        assert await jobs.next_command() is None
        # An old account's still-open popup does not poison the new account.
        await jobs.observe_contact_limit(NOTICE, account_id="account-a")
        assert (await jobs.dashboard("live"))["contactLimit"] is None
        assert not await jobs.observe_boss_account("account-b")
        assert await jobs.observe_boss_account("account-a")
        data = await jobs.dashboard("live")
        assert data["contactLimit"]["message"] == NOTICE
        assert data["quota"]["used"] == 1 and data["quota"]["remaining"] == 0
    finally:
        await container.db.close()


async def test_account_switch_cancels_old_queued_writes_and_late_result_is_scoped(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        await jobs.observe_boss_account("account-a")
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        command = await jobs.next_command()
        assert command
        await jobs.observe_boss_account("account-b")
        assert not [c for c in await jobs.commands() if c["status"] == "queued"]
        await jobs.command_result(
            command["id"],
            {
                "ok": False,
                "uncertain": True,
                "code": "BOSS_CONTACT_LIMIT",
                "message": NOTICE,
            },
        )
        data = await jobs.dashboard("live")
        assert data["contactLimit"] is None and data["quota"]["used"] == 0
        await jobs.observe_boss_account("account-a")
        data = await jobs.dashboard("live")
        assert data["contactLimit"] and data["quota"]["used"] == 1
    finally:
        await container.db.close()


async def test_recheck_uses_fresh_document_and_does_not_clear_same_account_limit(
    tmp_path, monkeypatch
):
    from test_boss_browser import BrowserContext

    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    browser._task = asyncio.create_task(asyncio.sleep(10))
    probe = AsyncMock(return_value={"ok": True, "data": {"state": "connected", "accountId": "a"}})
    monkeypatch.setattr(browser, "_invoke", probe)
    try:
        await jobs.observe_boss_account("a")
        await jobs.observe_contact_limit(NOTICE, account_id="a")
        result = await browser.recheck()
        assert result["contactLimitDetected"]
        assert browser._verification_page is not browser._context.pages[0]
        assert [c.args[0] for c in probe.await_args_list] == ["session"]
        probe.return_value = {"ok": True, "data": {"state": "connected", "accountId": "b"}}
        result = await browser.recheck()
        assert not result["contactLimitDetected"]
        assert (await jobs.dashboard("live"))["contactLimit"] is None
    finally:
        browser._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await browser._task
        await container.db.close()


async def test_login_cookie_changes_trigger_only_one_refresh_and_never_identify_accounts(tmp_path):
    from test_boss_browser import BrowserContext

    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._context.cookies = AsyncMock(
        return_value=[
            {
                "name": "wt2",
                "domain": ".zhipin.com",
                "path": "/",
                "value": "first-token",
            }
        ]
    )
    try:
        assert not await browser._authentication_changed()
        assert not await browser._authentication_changed()
        browser._context.cookies.return_value[0]["value"] = "second-token"
        assert await browser._authentication_changed()
        assert not await browser._authentication_changed()
        assert (await container.jobs.dashboard("live"))["contactLimit"] is None
        assert browser._account_id == ""  # Only the verified page user id identifies an account.
        browser._context.cookies.return_value = []
        assert await browser._authentication_changed()
    finally:
        await container.db.close()


async def test_migrates_old_unscoped_limit_once_and_preserves_known_account_after_restart(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        await container.jobs.observe_contact_limit(NOTICE)
        await container.jobs.observe_boss_account("newly-verified")
        assert (await container.jobs.dashboard("live"))["contactLimit"] is None
        await container.jobs.observe_contact_limit(NOTICE, account_id="newly-verified")
    finally:
        await container.db.close()
    restarted = await build_container(Settings(data_dir=tmp_path))
    try:
        assert not await restarted.jobs.observe_boss_account("newly-verified")
        assert (await restarted.jobs.dashboard("live"))["contactLimit"]
    finally:
        await restarted.db.close()


async def test_leased_write_cannot_execute_under_a_new_account(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.boss_browser
    try:
        await jobs.observe_boss_account("account-a")
        targets = await seed_live(jobs)
        await jobs.contact([targets[0]["id"]])
        command = await jobs.next_command()
        assert command
        browser._account_id = "account-b"
        navigate = AsyncMock()
        monkeypatch.setattr(browser, "_navigate", navigate)
        await browser._execute(command)
        navigate.assert_not_awaited()
        stored = next(c for c in await jobs.commands() if c["id"] == command["id"])
        assert stored["status"] == "failed"
        assert stored["result"]["code"] == "BOSS_ACCOUNT_CHANGED"
        assert stored["result"]["uncertain"] is False
    finally:
        await container.db.close()


async def test_browser_ignores_old_account_popup_after_new_account_is_verified(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.boss_browser
    try:
        await browser._sync_account_probe({"data": {"state": "connected", "accountId": "new"}})
        await browser._observe_current_limit(
            {"code": "BOSS_CONTACT_LIMIT", "message": NOTICE, "accountId": "old"}
        )
        assert (await jobs.dashboard("live"))["contactLimit"] is None
        await browser._observe_current_limit(
            {"code": "BOSS_CONTACT_LIMIT", "message": NOTICE, "accountId": "new"}
        )
        assert (await jobs.dashboard("live"))["contactLimit"]
    finally:
        await container.db.close()
