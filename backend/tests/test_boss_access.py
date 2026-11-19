import asyncio
import contextlib
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from test_boss_browser import BrowserContext, BrowserPage
from test_contact_limits import seed_live

from app.composition import build_container
from app.core.config import Settings
from app.domain.boss_access import can_check, recovery_time
from app.domain.schemas import Criteria, TaskInput
from app.domain.service import BossActionRequired
from app.infra.boss_browser import PageFailure
from app.infra.db import now
from app.main import create_app

NOTICE = "您的账户存在异常行为，已暂时被限制访问！将于 2099-11-19 14:40 恢复正常"


def test_recovery_date_is_not_an_automatic_expiry():
    after = recovery_time(NOTICE)
    assert after == "2099-11-19T14:40:00+08:00"
    assert not can_check({"resumeAfter": after}, "2099-11-19T14:39:59+08:00")
    assert can_check({"resumeAfter": after}, "2099-11-19T14:40:00+08:00")
    assert recovery_time("将于 2099-99-19 14:40 恢复正常") is None


@pytest.mark.parametrize("uncertain", [False, True])
async def test_restriction_cancels_only_unsent_writes_preserving_receipts_and_restart(
    tmp_path, uncertain
):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        targets = await seed_live(jobs)
        batch = (await jobs.contact([j["id"] for j in targets]))["batch"]
        cmd = await jobs.next_command()
        assert cmd
        await jobs.command_result(
            cmd["id"],
            {
                "ok": False,
                "uncertain": uncertain,
                "code": "BOSS_ACCESS_RESTRICTED",
                "message": NOTICE,
            },
        )
        data = await jobs.dashboard("live")
        assert data["quota"]["uncertain"] == int(uncertain)
        assert data["quota"]["reserved"] == 0
        receipts = next(b for b in data["contactBatches"] if b["id"] == batch["id"])
        assert receipts["counts"]["canceled"] == len(targets) - 1
        assert receipts["counts"]["uncertain"] == int(uncertain)
        assert await jobs.next_command() is None
        with pytest.raises(BossActionRequired) as exc:
            await jobs.contact([targets[-1]["id"]])
        assert exc.value.code == "BOSS_ACCESS_RESTRICTED"
        # A different account and an optimistic heartbeat cannot override an
        # environment-level restriction whose platform scope is unknown.
        await jobs.observe_boss_account("other-account")
        jobs.bridge.update(lastSeen=now(), ready=True, armed=True)
        assert not jobs.bridge_state()["ready"]
        assert await jobs.next_command() is None
        await container.db.close()
        container = await build_container(Settings(data_dir=tmp_path))
        assert container.boss_browser.state()["status"] == "access_paused"
        assert not container.boss_browser.state()["canRecheck"]
        assert await container.jobs.next_command() is None
    finally:
        await container.db.close()


async def test_continue_connect_and_recheck_make_no_site_requests_before_recovery(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs, browser = container.jobs, container.boss_browser
        task = await jobs.create_task(TaskInput(prompt="上海前端", criteria=Criteria()))
        await jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", NOTICE)
        probe = AsyncMock(side_effect=AssertionError("must not probe BOSS"))
        monkeypatch.setattr(browser, "_fresh_account_probe", probe)
        jobs.account_recheck = probe
        resumed = await jobs.resume_task(task["id"])
        assert resumed["status"] == "required_action"
        assert (await browser.connect())["status"] == "access_paused"
        assert (await browser.recheck())["status"] == "access_paused"
        assert not browser.active
        probe.assert_not_awaited()
        page = BrowserPage()
        page.goto = AsyncMock()
        with pytest.raises(PageFailure, match="访问保护"):
            await browser._navigate(page, "https://www.zhipin.com/")
        page.goto.assert_not_awaited()
        with pytest.raises(PageFailure):
            await browser.recheck_contact_batch("anything")
    finally:
        await container.db.close()


async def test_poll_is_inert_after_a_security_stop(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    probe = AsyncMock(side_effect=AssertionError("must not probe BOSS"))
    monkeypatch.setattr(browser, "_authentication_changed", probe)
    await container.jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", NOTICE)
    polling = asyncio.create_task(browser._poll())
    try:
        await asyncio.sleep(0.02)
        assert not polling.done()
        probe.assert_not_awaited()
        browser._observe("connected")
        assert not browser._session_ready
        assert not container.jobs.bridge_state()["ready"]
    finally:
        polling.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await polling
        await container.db.close()


async def test_past_date_needs_explicit_check_and_does_not_restart_tasks_or_sends(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    browser, jobs = container.boss_browser, container.jobs
    idle = asyncio.create_task(asyncio.Event().wait())
    browser._task = idle
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    try:
        task = await jobs.create_task(TaskInput(prompt="上海前端", criteria=Criteria()))
        await jobs.observe_access_guard(
            "BOSS_ACCESS_RESTRICTED", "访问受限", {"resumeAfter": "2000-01-01T00:00:00+08:00"}
        )
        assert browser.state()["status"] == "access_paused"
        assert browser.state()["canRecheck"]
        await browser._sync_account_probe({"data": {"state": "connected", "accountId": "a"}})
        assert jobs.access_guard  # Passive observations do not clear the latch.
        monkeypatch.setattr(
            browser,
            "_fresh_account_probe",
            AsyncMock(
                return_value={
                    "ok": True,
                    "data": {"state": "connected", "accountId": "a"},
                }
            ),
        )
        result = await browser.recheck()
        assert not jobs.access_guard
        assert result["connected"] and not result["armed"]
        saved = (await jobs.conversation(task["conversationId"]))["tasks"][0]
        assert saved["status"] == "required_action"
        assert await jobs.next_command() is None
    finally:
        idle.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await idle
        await container.db.close()


async def test_captcha_and_security_redirect_cannot_downgrade_a_dated_restriction(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", NOTICE)
        before = jobs.access_guard.copy()
        await jobs.observe_access_guard("VERIFICATION_REQUIRED", "需要验证")
        assert jobs.access_guard == before
        await jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", "仍然限制访问")
        assert jobs.access_guard["resumeAfter"] == before["resumeAfter"]
    finally:
        await container.db.close()


@pytest.mark.parametrize("restored", [False, True])
async def test_explicit_report_can_check_before_old_date_but_only_verified_login_clears_it(
    tmp_path, monkeypatch, restored
):
    container = await build_container(Settings(data_dir=tmp_path))
    browser, jobs = container.boss_browser, container.jobs
    idle = asyncio.create_task(asyncio.Event().wait())
    browser._task = idle
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    try:
        task = await jobs.create_task(TaskInput(prompt="上海前端", criteria=Criteria()))
        await jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", NOTICE)
        probe = AsyncMock(
            return_value={
                "ok": True,
                "data": {"state": "connected", "accountId": "fixture"}
                if restored
                else {
                    "state": "access_restricted",
                    "accessGuard": {"code": "BOSS_ACCESS_RESTRICTED", "message": NOTICE},
                },
            }
        )
        monkeypatch.setattr(browser, "_fresh_account_probe", probe)
        # An ordinary resume/check still honors the old restriction.
        assert (await browser.recheck())["status"] == "access_paused"
        probe.assert_not_awaited()
        result = await browser.recheck(user_confirmed_restored=True)
        probe.assert_awaited_once()
        assert bool(jobs.access_guard) is not restored
        assert result["connected"] is restored
        assert not result["armed"]
        saved = (await jobs.conversation(task["conversationId"]))["tasks"][0]
        assert saved["status"] == "required_action"
        assert await jobs.next_command() is None
    finally:
        idle.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await idle
        await container.db.close()


async def test_repeated_early_recovery_clicks_do_not_repeat_page_requests(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path, boss_read_interval_seconds=10))
    browser = container.boss_browser
    idle = asyncio.create_task(asyncio.Event().wait())
    browser._task = idle
    browser._context = BrowserContext()
    try:
        await container.jobs.observe_access_guard("BOSS_ACCESS_RESTRICTED", NOTICE)
        probe = AsyncMock(return_value={"ok": True, "data": {"state": "waiting_login"}})
        monkeypatch.setattr(browser, "_fresh_account_probe", probe)
        await browser.recheck(user_confirmed_restored=True)
        result = await browser.recheck(user_confirmed_restored=True)
        assert "刚刚已检测" in result["checkMessage"]
        assert container.jobs.access_guard
        probe.assert_awaited_once()
    finally:
        idle.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await idle
        await container.db.close()


def test_recovery_report_api_routes_explicit_confirmation_and_keeps_plain_checks_blocked(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        browser = client.app.state.container.boss_browser
        probe = AsyncMock(return_value={"status": "access_paused"})
        browser.recheck = probe
        assert client.post("/api/connectors/boss/recheck").status_code == 200
        probe.assert_awaited_once_with()
        probe.reset_mock()
        assert (
            client.post(
                "/api/connectors/boss/recheck", json={"userConfirmedRestored": True}
            ).status_code
            == 200
        )
        probe.assert_awaited_once_with(user_confirmed_restored=True)
        assert (
            client.post(
                "/api/connectors/boss/recheck",
                json={"userConfirmedRestored": True},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )


def test_extension_security_heartbeat_blocks_all_transports_and_is_authenticated(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path, chrome_path="/missing"))) as client:
        assert client.get("/api/bridge/access").status_code == 401
        token = client.get("/api/bridge/pairing").json()["token"]
        auth = {"Authorization": "Bearer " + token, "Origin": "chrome-extension://" + "a" * 32}
        heartbeat = {"tabUrl": "https://www.zhipin.com/", "version": "test", "armed": True}
        result = client.post(
            "/api/bridge/heartbeat",
            headers=auth,
            json={
                **heartbeat,
                "accessGuard": {"code": "BOSS_ACCESS_RESTRICTED", "message": NOTICE},
            },
        )
        assert result.status_code == 200 and result.json()["accessGuard"]
        assert client.get("/api/bridge/access", headers=auth).json()["accessGuard"]
        client.post("/api/bridge/heartbeat", headers=auth, json=heartbeat)
        assert not client.get("/api/dashboard").json()["bridge"]["ready"]
        assert client.get("/api/bridge/next", headers=auth).json()["command"] is None
        assert (
            client.post("/api/connectors/boss/connect", json={}).json()["status"] == "access_paused"
        )
