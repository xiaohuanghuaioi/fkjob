import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest

from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import Criteria, TaskInput
from app.infra.boss_browser import PageFailure


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


class BrowserPage:
    def __init__(self):
        self.url = "https://www.zhipin.com/web/geek/job"
        self.session = "waiting_login"
        self.closed = False
        self.focused = 0

    def is_closed(self):
        return self.closed

    async def goto(self, url, **_):
        self.url = url

    async def bring_to_front(self):
        self.focused += 1

    async def close(self):
        self.closed = True

    async def evaluate(self, _expression, args=None, **_):
        if args is None:
            return None
        if args[0] == "session":
            return {"ok": True, "data": {"state": self.session}}
        return {"ok": True, "data": None}


class BrowserContext:
    def __init__(self):
        self.pages = [BrowserPage()]

    async def close(self):
        self.pages[0].closed = True

    async def new_page(self):
        page = BrowserPage()
        page.on = lambda *_: None
        self.pages.append(page)
        return page


@pytest.mark.parametrize(
    "cursor, page",
    [
        ({"url": "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100&page=3"}, "3"),
        ({"url": "https://attacker.example/web/geek/jobs?query=前端&city=101020100&page=3"}, None),
        ({"url": "https://www.zhipin.com/web/geek/jobs?query=全栈&city=101020100&page=3"}, None),
        ({"url": "https://www.zhipin.com/web/geek/jobs?query=前端&city=101010100&page=3"}, None),
        (
            {
                "url": "https://www.zhipin.com/web/passport/zp/security?query=前端&city=101020100&page=3"
            },
            None,
        ),
    ],
)
def test_search_resume_navigation_only_reuses_matching_boss_results(cursor, page):
    from urllib.parse import parse_qs, urlparse

    from app.infra.boss_browser import BossBrowser

    url = BossBrowser._search_url({"query": "前端"}, "101020100", cursor)
    assert urlparse(url).hostname == "www.zhipin.com"
    assert parse_qs(urlparse(url).query).get("page") == ([page] if page else None)


def test_search_url_carries_native_boss_filters_and_rejects_unfiltered_cursor():
    from urllib.parse import parse_qs, urlparse

    from app.infra.boss_browser import BossBrowser

    args = {"query": "前端", "bossFilters": {"salary": "406", "scale": "304,305,306"}}
    url = BossBrowser._search_url(args, "101020100")
    query = parse_qs(urlparse(url).query)
    assert query["salary"] == ["406"]
    assert query["scale"] == ["304,305,306"]
    old = {"url": "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100&page=3"}
    assert "page=3" not in BossBrowser._search_url(args, "101020100", old)


async def test_group_search_tabs_preserve_position_across_rotation_and_detail_reads(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    try:
        a = {
            "taskId": "run",
            "args": {"groupId": "frontend", "queryIndex": 0, "query": "前端", "city": "上海"},
        }
        b = {
            "taskId": "run",
            "args": {"groupId": "ai", "queryIndex": 0, "query": "AI应用", "city": "上海"},
        }
        frontend, first_navigation = await browser._search_execution_page(a)
        frontend.url = browser._search_url(a["args"], "101020100")
        ai, second_navigation = await browser._search_execution_page(b)
        detail = await browser._execution_page("detail")
        again, repeat_navigation = await browser._search_execution_page(a)
        assert frontend is again and frontend is not ai and frontend is not detail
        assert first_navigation and second_navigation and not repeat_navigation
        assert browser._detail_page is detail
        await browser.cancel_reads({"run"})
        assert frontend.closed and ai.closed and not detail.closed
    finally:
        await container.db.close()


@pytest.mark.parametrize(
    "navigate, landing_city",
    [(False, "101220100"), (True, "101220100"), (True, "101020100")],
)
async def test_search_reads_only_when_requested_city_is_applied(
    tmp_path, monkeypatch, navigate, landing_city
):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    page = BrowserPage()
    command = {
        "id": "fixture-command",
        "taskId": "fixture-task",
        "type": "search",
        "args": {"groupId": "qa", "queryIndex": 0, "query": "测试工程师", "city": "合肥"},
    }
    page.url = browser._search_url(command["args"], landing_city)
    collect = AsyncMock(return_value={"ok": True, "data": [], "meta": {"loadActions": 0}})
    nav = AsyncMock()
    monkeypatch.setattr(browser, "_search_execution_page", AsyncMock(return_value=(page, navigate)))
    monkeypatch.setattr(browser, "_navigate", nav)
    monkeypatch.setattr(browser, "_wait_content", AsyncMock())
    monkeypatch.setattr(browser, "_collect_search", collect)
    monkeypatch.setattr(
        container.jobs,
        "search_plan",
        AsyncMock(return_value={"maxJobs": 30, "bossFilters": {"salary": "406"}}),
    )
    receipt = AsyncMock(return_value=[])
    monkeypatch.setattr(container.jobs, "command_result", receipt)
    try:
        await browser._execute(command)
        assert nav.await_count == int(navigate)
        if navigate:
            params = parse_qs(urlparse(nav.await_args.args[1]).query)
            assert params["city"] == ["101220100"] and params["salary"] == ["406"]
        if landing_city == "101220100":
            assert collect.await_args.args[2].get("maxPages") is None
        else:
            collect.assert_not_awaited()
            assert receipt.await_args.args[1]["code"] == "SEARCH_CITY_NOT_APPLIED"
    finally:
        await container.db.close()


async def test_search_budget_reaches_chrome_evaluation_without_changing_other_actions(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    page = BrowserPage()
    page.evaluate = AsyncMock(side_effect=[None, {"ok": True}, None, {"ok": True}])
    try:
        await browser._invoke("search", {"maxPages": 20}, page)
        await browser._invoke("detail", {}, page)
        search_eval, detail_eval = page.evaluate.await_args_list[1::2]
        assert search_eval.kwargs["timeout"] >= 20 * (40 + 5)
        assert "timeout" not in detail_eval.kwargs
    finally:
        await container.db.close()


async def test_reading_the_current_detail_page_does_not_reload_it(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    page = BrowserPage()
    page.url = "https://www.zhipin.com/job_detail/fixture.html"
    nav = AsyncMock()
    monkeypatch.setattr(browser, "_execution_page", AsyncMock(return_value=page))
    monkeypatch.setattr(browser, "_navigate", nav)
    monkeypatch.setattr(browser, "_wait_content", AsyncMock())
    monkeypatch.setattr(browser, "_invoke", AsyncMock(return_value={"ok": True, "data": {}}))
    monkeypatch.setattr(container.jobs, "command_result", AsyncMock(return_value=[]))
    try:
        await browser._execute(
            {"id": "fixture-command", "type": "detail", "args": {"url": page.url}}
        )
        nav.assert_not_awaited()
        assert page.focused == 1
    finally:
        await container.db.close()


async def test_company_detail_navigation_is_disabled_before_any_site_request(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    page = AsyncMock()
    try:
        with pytest.raises(PageFailure, match="已关闭公司详情自动访问"):
            await container.boss_browser._navigate(
                page, "https://www.zhipin.com/gongsi/fixture.html"
            )
        page.goto.assert_not_awaited()
    finally:
        await container.db.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://www.zhipin.com/shanghai/",
        "https://www.zhipin.com/web/geek/chat",
        "https://www.zhipin.com/web/geek/jobs?query=全栈&city=101020100",
        "https://www.zhipin.com/web/geek/jobs?query=前端&city=101010100",
        "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100&page=3",
    ],
)
async def test_search_tab_reuse_requires_matching_search_city_and_query(tmp_path, url):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    command = {
        "taskId": "run",
        "args": {"groupId": "frontend", "queryIndex": 0, "query": "前端", "city": "上海"},
    }
    try:
        page, _ = await browser._search_execution_page(command)
        page.url = url
        reused, navigate = await browser._search_execution_page(command)
        assert reused is page
        assert navigate is ("page=3" not in url)
        command["args"]["restoreSearchPage"] = True
        reused, navigate = await browser._search_execution_page(command)
        assert reused is page and navigate
        assert len(browser._context.pages) == 2
    finally:
        await container.db.close()


async def test_search_tab_reuse_requires_requested_salary_and_scale_filters(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    command = {
        "taskId": "run",
        "args": {
            "groupId": "frontend",
            "queryIndex": 0,
            "query": "前端",
            "city": "上海",
            "bossFilters": {"salary": "406", "scale": "304,305,306"},
        },
    }
    try:
        page, navigate = await browser._search_execution_page(command)
        assert navigate
        page.url = browser._search_url(command["args"], "101020100")
        _, navigate = await browser._search_execution_page(command)
        assert not navigate
        page.url += "&salary=405"
        _, navigate = await browser._search_execution_page(command)
        assert navigate
    finally:
        await container.db.close()


async def test_city_homepage_redirect_is_reported_without_claiming_logout(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        browser = container.boss_browser
        page = BrowserPage()
        page.url = "https://www.zhipin.com/shanghai/"
        page.is_visible = AsyncMock(return_value=False)
        invoke = AsyncMock(return_value={"data": {"state": "connected"}})
        monkeypatch.setattr(browser, "_invoke", invoke)
        clock = iter([0, 0, 21])
        monkeypatch.setattr("app.infra.boss_browser.time.monotonic", lambda: next(clock, 21))
        monkeypatch.setattr("app.infra.boss_browser.asyncio.sleep", AsyncMock())
        with pytest.raises(PageFailure) as exc:
            await browser._wait_content(page, "search")
        assert exc.value.code == "UNEXPECTED_REDIRECT"
        assert "/shanghai/" in str(exc.value) and "保留已收集进度" in str(exc.value)
        assert [call.args[0] for call in invoke.await_args_list] == ["session"]
    finally:
        await container.db.close()


async def test_search_tab_cache_has_a_bounded_size_and_evicts_oldest_pages(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    try:
        pages = []
        for index in range(8):
            page, _ = await browser._search_execution_page(
                {"taskId": "run", "args": {"groupId": "frontend", "queryIndex": index}}
            )
            pages.append(page)
        assert len(browser._search_pages) == 6
        assert pages[0].closed and pages[1].closed
        assert all(not page.closed for page in pages[2:])
    finally:
        await container.db.close()


async def test_explicitly_empty_search_can_finish_without_being_a_broken_page(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        browser = container.boss_browser
        page = BrowserPage()
        page.url = "https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100"
        page.is_visible = AsyncMock(return_value=False)
        page.evaluate = AsyncMock(side_effect=AssertionError("use the invoked adapter action"))
        invoke = AsyncMock(side_effect=[{"data": {"state": "connected"}}, {"data": True}])
        monkeypatch.setattr(browser, "_invoke", invoke)
        await browser._wait_content(page, "search")
        assert [call.args[0] for call in invoke.await_args_list] == ["session", "search_empty"]
        page.evaluate.assert_not_awaited()
    finally:
        await container.db.close()


async def test_result_processing_failure_pauses_instead_of_requeueing_forever(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.boss_browser
    jobs.bridge.update(lastSeen="2099-01-01T00:00:00+08:00", ready=True)
    await jobs.create_task(TaskInput(prompt="上海前端", criteria=Criteria()))
    command = await jobs.next_command()
    assert command
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    browser._running = command

    async def failed_completion():
        raise ValueError("result storage failed")

    browser._command = asyncio.create_task(failed_completion())
    await until(browser._command.done)
    monkeypatch.setattr(browser, "_session_probe", AsyncMock(return_value={"data": {}}))
    monkeypatch.setattr(browser, "_sync_account_probe", AsyncMock())
    monkeypatch.setattr(browser, "_save_login", AsyncMock())
    recover = AsyncMock(wraps=jobs.recover)
    monkeypatch.setattr(jobs, "recover", recover)
    polling = asyncio.create_task(browser._poll())
    try:
        await until(lambda: browser._command is None)
        # The branch may still be committing the failure after clearing the handle.
        for _ in range(100):
            saved = next(c for c in await jobs.commands() if c["id"] == command["id"])
            if saved["status"] == "failed":
                break
            await asyncio.sleep(0.01)
        assert saved["status"] == "failed"
        assert saved["result"]["code"] == "RESULT_PROCESSING_ERROR"
        assert (await jobs.dashboard("live"))["tasks"][0]["status"] == "required_action"
        assert recover.await_count == 0
    finally:
        polling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await polling
        await container.db.close()


async def test_one_click_login_gate_reconnect_and_permissions(tmp_path, monkeypatch):
    chrome = tmp_path / "chrome"
    chrome.touch()
    container = await build_container(Settings(data_dir=tmp_path, chrome_path=str(chrome)))
    contexts, profiles = [], []

    async def launch(profile, **options):
        assert options["headless"] is False
        context = BrowserContext()
        contexts.append(context)
        profiles.append(profile)
        return context

    @asynccontextmanager
    async def driver(profile, **options):
        context = await launch(profile, **options)
        try:
            yield context
        finally:
            await context.close()

    monkeypatch.setattr("app.infra.boss_browser.launch_chrome", driver)
    browser = container.boss_browser
    next_command = AsyncMock(wraps=container.jobs.next_command)
    monkeypatch.setattr(container.jobs, "next_command", next_command)
    try:
        results = await asyncio.gather(browser.connect(), browser.connect())
        assert all(not r["connected"] for r in results)
        await until(lambda: browser.state()["status"] == "waiting_login")
        assert len(contexts) == 1
        assert not browser.state()["connected"]
        assert next_command.call_count == 0
        with pytest.raises(ValueError, match="请先连接"):
            browser.permission(True)
        await browser.connect()
        assert contexts[0].pages[0].focused == 1
        contexts[0].pages[0].session = "connected"
        await until(lambda: browser.state()["connected"])
        assert browser.state()["armed"] is False
        await until(lambda: next_command.call_count > 0)
        assert browser.permission(True)["armed"] is True
        contexts[0].pages[0].session = "verification_required"
        await until(lambda: browser.state()["status"] == "access_paused")
        assert browser.state()["accessGuard"]["code"] == "VERIFICATION_REQUIRED"
        assert not browser.state()["connected"]
        assert not browser.state()["armed"]
        await browser.disconnect()
        assert contexts[0].pages[0].closed
        assert browser.state()["status"] == "access_paused"
        await browser.connect()
        await until(lambda: len(contexts) == 2)
        assert profiles[0] == profiles[1]
        assert not browser.state()["armed"]
    finally:
        await browser.disconnect()
        await container.db.close()


async def test_failed_launch_never_marks_connected_and_can_retry(tmp_path, monkeypatch):
    chrome = tmp_path / "chrome"
    chrome.touch()
    container = await build_container(Settings(data_dir=tmp_path, chrome_path=str(chrome)))
    launch = AsyncMock(side_effect=RuntimeError("browser unavailable"))

    @asynccontextmanager
    async def driver(profile, **options):
        yield await launch(profile, **options)

    monkeypatch.setattr("app.infra.boss_browser.launch_chrome", driver)
    try:
        await container.boss_browser.connect()
        await until(lambda: container.boss_browser.state()["status"] == "error")
        assert not container.boss_browser.state()["connected"]
        assert not container.jobs.bridge_state()["connected"]
        await container.boss_browser.connect()
        await until(lambda: launch.call_count == 2)
    finally:
        await container.boss_browser.disconnect()
        await container.db.close()


async def test_reconnect_waits_for_failed_worker_cleanup_instead_of_reusing_it(
    tmp_path, monkeypatch
):
    chrome = tmp_path / "chrome"
    chrome.touch()
    container = await build_container(Settings(data_dir=tmp_path, chrome_path=str(chrome)))
    launch = AsyncMock(side_effect=RuntimeError("browser unavailable"))
    cleaning, release = asyncio.Event(), asyncio.Event()
    original = container.jobs.refresh_browser_tasks

    @asynccontextmanager
    async def driver(profile, **options):
        yield await launch(profile, **options)

    async def cleanup():
        cleaning.set()
        await release.wait()
        await original()

    monkeypatch.setattr("app.infra.boss_browser.launch_chrome", driver)
    monkeypatch.setattr(container.jobs, "refresh_browser_tasks", cleanup)
    try:
        await container.boss_browser.connect()
        await asyncio.wait_for(cleaning.wait(), timeout=3)
        reconnect = asyncio.create_task(container.boss_browser.connect())
        await asyncio.sleep(0)
        assert launch.call_count == 1
        assert not reconnect.done()
        release.set()
        await asyncio.wait_for(reconnect, timeout=3)
        await until(lambda: launch.call_count == 2)
    finally:
        release.set()
        await container.boss_browser.disconnect()
        await container.db.close()


async def test_launch_error_preserves_actionable_chrome_reason(tmp_path, monkeypatch):
    from app.infra.chrome import ChromeError

    chrome = tmp_path / "chrome"
    chrome.touch()
    container = await build_container(Settings(data_dir=tmp_path, chrome_path=str(chrome)))
    message = "专用 Chrome 仍在运行但暂时无法连接，请关闭 FKJOB 专用窗口后重试"

    @asynccontextmanager
    async def driver(*_, **__):
        raise ChromeError(message)
        yield

    monkeypatch.setattr("app.infra.boss_browser.launch_chrome", driver)
    try:
        await container.boss_browser.connect()
        await until(lambda: container.boss_browser.state()["status"] == "error")
        state = container.boss_browser.state()
        assert state["message"] == message
        assert state["diagnostics"]["probeError"] == "ChromeError"
        assert not state["connected"]
    finally:
        await container.boss_browser.disconnect()
        await container.db.close()


async def test_missing_chrome_has_actionable_error_without_starting(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path, chrome_path="/missing/chrome"))
    try:
        with pytest.raises(ValueError, match="安装 Google Chrome"):
            await container.boss_browser.connect()
        assert not container.boss_browser.active
        assert not container.boss_browser.state()["connected"]
    finally:
        await container.db.close()


async def test_loading_and_probe_errors_do_not_logout_or_lease_commands(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    clock = [100.0]
    monkeypatch.setattr("app.infra.boss_browser.time.monotonic", lambda: clock[0])
    try:
        browser._page = BrowserPage()
        browser._observe("connected")
        browser._armed = True
        container.jobs.bridge["armed"] = True
        browser._observe("loading")
        assert browser.state()["connected"]
        assert browser.state()["armed"]
        assert not browser.state()["ready"]
        assert not browser._session_ready
        assert not container.jobs.bridge_state()["ready"]
        clock[0] += 21
        browser._observe("loading")
        assert browser.state()["connected"]
        assert not browser.state()["ready"]
        assert browser._armed
        browser._observe("connected")
        assert browser.state()["connected"] and browser.state()["armed"]
        assert browser.state()["ready"]
        browser._observe("waiting_login")
        assert browser.state()["connected"]
        browser._observe("waiting_login")
        assert browser.state()["status"] == "waiting_login"
        assert not browser._armed
        browser._observe("loading")
        assert not browser.state()["connected"]
    finally:
        await container.db.close()


async def test_browser_page_observation_pauses_persisted_task_without_forgetting_login(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser, jobs = container.boss_browser, container.jobs
    try:
        browser._page = BrowserPage()
        browser._observe("connected")
        task = await jobs.create_task(TaskInput(prompt="上海22-30K前端", criteria=Criteria()))
        browser._page.url = "about:blank"
        browser._observe("loading")
        await jobs.refresh_browser_tasks()
        assert browser.state()["status"] == "page_unavailable"
        assert browser.state()["connected"] and not browser.state()["ready"]
        current = (await jobs.conversation(task["conversationId"]))["tasks"][0]
        assert current["status"] == "required_action" and current["stage"] == "browser"
        assert "离开网站" in current["message"]
        assert jobs.bridge_state()["connected"] and not jobs.bridge_state()["ready"]
        assert await jobs.next_command() is None
        browser._page.url = "https://www.zhipin.com/"
        browser._observe("connected")
        assert await jobs.next_command() is None
        await jobs.task_action(task["id"], "resume")
        assert await jobs.next_command()
    finally:
        await container.db.close()


@pytest.mark.parametrize("page_state", ["blank", "offsite", "closed", "missing"])
async def test_unavailable_page_never_remains_checking(tmp_path, page_state):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    try:
        page = BrowserPage()
        page.goto = AsyncMock()
        browser._page = page
        if page_state == "blank":
            page.url = "about:blank"
        elif page_state == "offsite":
            page.url = "https://example.org/"
        elif page_state == "closed":
            page.closed = True
        else:
            browser._page = None
        for _ in range(3):
            browser._observe("loading")
            state = browser.state()
            assert state["status"] == "page_unavailable"
            assert not state["connected"] and not state["ready"]
            assert "本机登录资料仍保留" in state["message"]
        page.goto.assert_not_awaited()
    finally:
        await container.db.close()


async def test_unknown_site_page_has_bounded_check_and_can_recover(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    clock = [100.0]
    monkeypatch.setattr("app.infra.boss_browser.time.monotonic", lambda: clock[0])
    try:
        browser._page = BrowserPage()
        browser._observe("loading")
        assert browser.state()["status"] == "checking"
        clock[0] += 21
        browser._observe("loading")
        assert browser.state()["status"] == "page_unavailable"
        assert "核实超时" in browser.state()["message"]
        assert "登录表单" not in browser.state()["message"]
        clock[0] += 200
        browser._observe("loading")
        assert browser.state()["status"] == "page_unavailable"
        browser._observe("connected")
        assert browser.state()["connected"] and browser.state()["ready"]
    finally:
        await container.db.close()


@pytest.mark.parametrize("navigation_ok", [True, False])
async def test_explicit_page_recovery_reuses_blank_tab_and_reports_failure(tmp_path, navigation_ok):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser._context = BrowserContext()
    browser._page = browser._context.pages[0]
    browser._page.url = "about:blank"
    page = browser._page
    browser._task = asyncio.create_task(asyncio.Event().wait())

    async def navigate(url, **_):
        if not navigation_ok:
            raise RuntimeError("navigation failed")
        page.url = url
        page.session = "connected"

    page.goto = AsyncMock(side_effect=navigate)
    try:
        browser._observe("loading")
        state = await browser.connect()
        assert len(browser._context.pages) == 1
        assert browser._page is page
        page.goto.assert_awaited_once()
        if navigation_ok:
            assert state["connected"] and state["ready"]
            await browser.connect()
            page.goto.assert_awaited_once()
        else:
            assert state["status"] == "page_unavailable"
            assert not state["ready"]
    finally:
        await browser.disconnect()
        await container.db.close()


async def test_work_navigation_does_not_replace_login_page(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    try:
        context = BrowserContext()
        browser._context = context
        browser._page = context.pages[0]
        original = browser._page.url
        worker = await browser._execution_page("search")
        assert worker is not browser._page
        await browser._navigate(worker, "https://www.zhipin.com/web/geek/jobs?query=test")
        assert browser._page.url == original
        assert await browser._execution_page("detail") is worker
        browser._security_visits = 2
        with pytest.raises(PageFailure, match="反复进入安全检查") as exc:
            await browser._wait_content(worker, "search")
        assert exc.value.code == "SECURITY_CHECK_LOOP"
    finally:
        await container.db.close()


async def test_restoring_snapshot_preserves_newer_native_cookies(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    browser.profile.mkdir(parents=True)
    cookie = {"name": "session", "domain": ".zhipin.com", "path": "/", "expires": -1}
    snapshot = [
        {**cookie, "value": "old"},
        {**cookie, "name": "missing", "value": "restore"},
        {**cookie, "name": "expired", "expires": 1, "value": "skip"},
    ]
    (browser.profile / "fkjob-session.json").write_text(json.dumps({"cookies": snapshot}))
    browser._context = SimpleNamespace(
        cookies=AsyncMock(return_value=[{**cookie, "value": "new"}]), add_cookies=AsyncMock()
    )
    try:
        await browser._restore_login()
        browser._context.add_cookies.assert_awaited_once_with([snapshot[1]])
    finally:
        await container.db.close()


async def test_login_tab_replacement_adopts_authenticated_page_without_navigation(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    try:
        browser._context = BrowserContext()
        browser._page = browser._context.pages[0]
        browser._page.url = "about:blank"
        browser._page.goto = AsyncMock()
        account = await browser._context.new_page()
        account.session = "connected"
        account.goto = AsyncMock()
        result = await browser._session_probe()
        assert result["data"]["state"] == "connected"
        assert browser._page is account
        account.goto.assert_not_awaited()
        browser._context.pages[0].goto.assert_not_awaited()
        account.closed = True
        # The task's own tab must never become the stable login probe.
        worker = await browser._context.new_page()
        worker.session = "connected"
        browser._work_page = worker
        assert (await browser._session_probe())["data"]["state"] == "loading"
    finally:
        await container.db.close()


async def test_delete_stops_only_matching_managed_read(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    command = asyncio.create_task(asyncio.Event().wait())
    try:
        browser._command = command
        browser._running = {"taskId": "run_1", "type": "search"}
        await browser.cancel_reads({"run_other"})
        assert not command.done()
        await browser.cancel_reads({"run_1"})
        assert command.cancelled() and browser._command is None
        assert browser._running is None
    finally:
        command.cancel()
        await container.db.close()


@pytest.mark.parametrize(
    "flow", ["inline", "same_tab", "new_tab", "existing_tab", "default_greeting"]
)
async def test_greeting_follows_site_once_and_passes_verified_target(tmp_path, monkeypatch, flow):
    from app.infra.chrome import ChromeError

    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    context = BrowserContext()
    browser._context = context
    page = context.pages[0]
    page.url = "https://www.zhipin.com/job_detail/target.html"
    target = {
        "recruiter": "招聘方",
        "company": "公司",
        "title": "前端",
        "recruiterId": "boss1",
        "jobId": "job1",
    }
    actions = []
    destination = [page]
    if flow == "existing_tab":
        destination[0] = await context.new_page()
        destination[0].url = "https://www.zhipin.com/web/geek/chat"
    continuation = [False]

    async def invoke(action, args, current):
        actions.append(action)
        if action == "greet_prepare":
            return {"ok": True, "data": {"chatTarget": target, "chatReady": False}}
        assert args["_chatTarget"] == target
        if action == "greet_open":
            if flow == "new_tab":
                destination[0] = await context.new_page()
            if flow in {"same_tab", "new_tab"}:
                destination[0].url = "https://www.zhipin.com/web/geek/chat"
                raise ChromeError("Execution context was destroyed")
            return {"ok": True}
        if action == "greet_status":
            return {
                "ok": True,
                "data": {
                    "chatReady": current is destination[0]
                    and (flow != "default_greeting" or continuation[0]),
                    "continuationReady": flow == "default_greeting" and not continuation[0],
                },
            }
        if action == "greet_continue":
            continuation[0] = True
            page.url = "https://www.zhipin.com/web/geek/chat"
            raise ChromeError("Execution context was destroyed")
        assert action == "greet_finish" and current is destination[0]
        return {"ok": True, "message": "已核实送达"}

    monkeypatch.setattr(browser, "_invoke", invoke)
    try:
        result = await browser._greet({"text": "招呼", "title": "前端", "company": "公司"}, page)
        assert result["ok"]
        assert actions.count("greet_open") == actions.count("greet_finish") == 1
        assert actions.count("greet_continue") == (1 if flow == "default_greeting" else 0)
        assert browser._work_page is destination[0]
    finally:
        await container.db.close()


@pytest.mark.parametrize("failure", ["target", "verification", "draft", "ambiguous"])
async def test_greeting_does_not_repeat_opening_or_send_to_unverified_chat(
    tmp_path, monkeypatch, failure
):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    context = BrowserContext()
    browser._context = context
    page = context.pages[0]
    page.url = "https://www.zhipin.com/job_detail/target.html"
    unrelated = await context.new_page()
    unrelated.url = "https://www.zhipin.com/web/geek/chat"
    actions, inspected = [], []
    clock = [100.0]
    monkeypatch.setattr("app.infra.boss_browser.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.infra.boss_browser.asyncio.sleep", AsyncMock())

    async def invoke(action, args, current):
        actions.append(action)
        if action == "greet_prepare":
            return {"ok": True, "data": {"chatTarget": {"recruiter": "招聘方"}, "chatReady": False}}
        if action == "greet_open":
            if failure == "ambiguous":
                await context.new_page()
            return {"ok": True}
        if action == "greet_status":
            inspected.append(current)
            clock[0] += 31
            if failure == "verification":
                return {"ok": False, "code": "VERIFICATION_REQUIRED", "message": "请验证"}
            return {"ok": True, "data": {"chatReady": failure in {"draft", "ambiguous"}}}
        assert action == "greet_finish" and failure == "draft"
        return {
            "ok": False,
            "uncertain": False,
            "code": "CHAT_DRAFT_PRESENT",
            "message": "已有草稿",
        }

    monkeypatch.setattr(browser, "_invoke", invoke)
    try:
        result = await browser._greet({"text": "招呼"}, page)
        assert not result["ok"] and result["uncertain"]
        assert unrelated not in inspected
        if failure in {"target", "ambiguous"}:
            assert result["meta"]["chatTarget"] == {"recruiter": "招聘方"}
            assert result["meta"]["observedPages"]
        assert actions.count("greet_open") == 1
        assert actions.count("greet_finish") == (1 if failure == "draft" else 0)
    finally:
        await container.db.close()


@pytest.mark.parametrize("matches", [False, True])
async def test_reused_chat_still_requires_unique_exact_target_and_preserves_diagnostics(
    tmp_path, monkeypatch, matches
):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    context = BrowserContext()
    browser._context = context
    page = context.pages[0]
    page.url = "https://www.zhipin.com/job_detail/target.html"
    chats = [await context.new_page(), await context.new_page()]
    for chat in chats:
        chat.url = "https://www.zhipin.com/web/geek/chat"
    target = {
        "recruiter": "招聘方",
        "title": "前端",
        "company": "公司",
        "recruiterId": "boss1",
        "jobId": "job1",
    }
    actions = []
    clock = [100.0]
    monkeypatch.setattr("app.infra.boss_browser.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.infra.boss_browser.asyncio.sleep", AsyncMock())

    async def invoke(action, args, current):
        actions.append(action)
        if action == "greet_prepare":
            return {"ok": True, "data": {"chatTarget": target, "chatReady": False}}
        assert args["_chatTarget"] == target
        if action == "greet_open":
            return {"ok": True}
        if action == "greet_status":
            clock[0] += 11
            return {"ok": True, "data": {"chatReady": matches and current in chats}}
        raise AssertionError("Unmatched or ambiguous chats must never receive input or sends")

    monkeypatch.setattr(browser, "_invoke", invoke)
    try:
        result = await browser._greet({"text": "招呼", "title": "前端", "company": "公司"}, page)
        assert result["code"] == "CHAT_TARGET_UNCONFIRMED" and result["uncertain"]
        assert result["meta"]["chatTarget"] == target
        assert len(result["meta"]["observedPages"]) == 3
        assert actions.count("greet_open") == 1
        assert "greet_finish" not in actions
    finally:
        await container.db.close()


async def test_contact_history_recheck_never_invokes_send_and_uses_original_text(
    tmp_path, monkeypatch
):
    from test_contact_limits import seed_live

    from app.infra.db import put

    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.boss_browser
    try:
        targets = await seed_live(jobs)
        await jobs.observe_boss_account("account1")
        jobs.bridge.update(connected=True, ready=True, armed=True)
        async with jobs.db.transaction() as session:
            targets[0]["recruiter"] = "张女士 2周内活跃"
            await put(session, "job", targets[0])
        result = await jobs.contact([targets[0]["id"]])
        command = await jobs.next_command()
        assert command
        await jobs.command_result(
            command["id"],
            {"ok": False, "uncertain": True, "code": "CHAT_SEND_UNCONFIRMED"},
        )
        async with jobs.db.transaction() as session:
            targets[0]["greeting"] = "edited draft must not be used for verification"
            await put(session, "job", targets[0])
        browser._context = BrowserContext()
        browser._account_id = "account1"
        browser._session_ready = True
        actions = []

        async def invoke(action, args, page):
            actions.append(action)
            assert action == "greet_recheck"
            assert args["text"] == command["args"]["text"]
            assert args["recruiter"] == "张女士"
            return {
                "ok": True,
                "meta": {
                    "delivery": {
                        "messageId": "server123",
                        "status": "read",
                        "title": args["title"],
                        "company": args["company"],
                    }
                },
            }

        async def navigate(page, url):
            assert url == "https://www.zhipin.com/web/geek/chat"
            page.url = url
            page.is_visible = AsyncMock(return_value=True)

        monkeypatch.setattr(browser, "_invoke", invoke)
        monkeypatch.setattr(browser, "_navigate", navigate)
        checked = await browser.recheck_contact_batch(result["batch"]["id"])
        assert checked["confirmed"] == 1 and checked["remaining"] == 0
        assert actions == ["greet_recheck"]
        assert browser._context.pages[-1].closed
        assert await jobs.next_command() is None
    finally:
        await container.db.close()


async def test_history_recheck_rotates_past_unknown_receipts_across_requests(tmp_path, monkeypatch):
    from test_contact_limits import seed_live

    container = await build_container(Settings(data_dir=tmp_path))
    jobs, browser = container.jobs, container.boss_browser
    try:
        await jobs.observe_boss_account("account1")
        targets = await seed_live(jobs)
        result = await jobs.contact([j["id"] for j in targets[:2]])
        for _ in range(2):
            command = await jobs.next_command()
            await jobs.command_result(command["id"], {"ok": False, "uncertain": True})
        browser._context = BrowserContext()
        browser._account_id = "account1"
        browser._session_ready = True
        inspected = []

        async def invoke(action, args, page):
            assert action == "greet_recheck"
            inspected.append(args["url"])
            raise TimeoutError  # One slow unknown exhausts this request's budget.

        async def navigate(page, url):
            page.is_visible = AsyncMock(return_value=True)

        monkeypatch.setattr(browser, "_invoke", invoke)
        monkeypatch.setattr(browser, "_navigate", navigate)
        monkeypatch.setattr(jobs, "begin_history_read", AsyncMock(return_value=True))
        monkeypatch.setattr(jobs, "finish_history_read", AsyncMock())
        monkeypatch.setattr(jobs, "pacing_state", lambda: {"waitSeconds": 0})
        for _ in range(2):
            check = await browser.recheck_contact_batch(result["batch"]["id"])
            assert check["attempted"] == 1 and check["confirmed"] == 0
            assert check["remaining"] == 2
        assert len(set(inspected)) == 2
    finally:
        await container.db.close()
