"""Persistent BOSS login window and a separate, sequential page executor."""

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from pydantic import ValidationError

from app.core.config import Settings
from app.core.resources import EXTENSION_DIR
from app.domain.boss_access import STOP_CODES, can_check, stop_message
from app.domain.boss_pacing import policy
from app.domain.connectors import BOSS_CITY_CODES, search_city_error
from app.domain.schemas import ResultInput
from app.domain.service import WRITES, JobService
from app.infra.chrome import ChromeContext, ChromeError, ChromeFrame, ChromePage, launch_chrome
from app.infra.db import boss_account_key, event, items, now, put, require
from app.infra.diagnostics import error_details

logger = logging.getLogger("fkjob.browser")
CITY_CODES = BOSS_CITY_CODES
ADAPTER = EXTENSION_DIR / "page.js"
CHECK_TIMEOUT = 20


class PageFailure(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class BossBrowser:
    def __init__(self, jobs: JobService, config: Settings) -> None:
        self.jobs, self.config = jobs, config
        # The adapter and the imported Python schemas must have the same
        # lifetime. Reading page.js on every action mixed newly edited JS with
        # an old long-running backend and caused extra-field validation errors.
        self._adapter_source = ADAPTER.read_text(encoding="utf-8")
        self._adapter_hash = hashlib.sha256(self._adapter_source.encode()).hexdigest()[:16]
        self.profile = config.data_dir / "browser" / "boss"
        self._task: asyncio.Task[None] | None = None
        self._command: asyncio.Task[None] | None = None
        self._running: dict[str, Any] | None = None
        self._context: ChromeContext | None = None
        self._page: ChromePage | None = None
        self._work_page: ChromePage | None = None
        self._detail_page: ChromePage | None = None
        self._search_pages: dict[tuple[str, str, int], ChromePage] = {}
        self._lock = asyncio.Lock()
        self._status = "disconnected"
        self._message = "点击连接，将自动打开 BOSS 登录窗口"
        self._armed = False
        self._last_saved = 0.0
        self._last_account = 0.0
        self._login_samples = 0
        self._session_ready = False
        self._page_problem: dict[str, str] | None = None
        self._security_visits = 0
        self._probe_error: str | None = None
        self._checking_since: float | None = None
        self._account_id = ""
        self._auth_epoch: str | None = None
        self._verification_page: ChromePage | None = None
        self._manual_access_check = False
        self._last_recovery_check: float | None = None

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def state(self) -> dict[str, Any]:
        bridge = self.jobs.bridge_state()
        guard = self.jobs.access_guard
        if guard:
            return {
                "status": "access_paused",
                "message": stop_message(guard),
                "connected": False,
                "ready": False,
                "armed": False,
                "transport": "browser",
                "accessGuard": guard,
                "canRecheck": can_check(guard, now()),
                "pageProblem": self._page_problem,
                "pacing": bridge["pacing"],
                "recoveryCheck": {
                    "status": self._status,
                    "message": self._message,
                    "active": self.active,
                    "probeError": self._probe_error,
                }
                if self._last_recovery_check is not None
                else None,
            }
        managed = self.active or bridge.get("transport") == "browser"
        connected = bool(
            bridge["connected"]
            and (
                not managed
                or self._status == "connected"
                or (self._status == "page_unavailable" and self._last_account)
            )
        )
        message = self._message if managed or not connected else "BOSS 已连接，可以回到对话使用"
        if connected and bridge["pacing"]["waitSeconds"]:
            message = bridge["message"]
        return {
            "status": self._status if managed or not connected else "connected",
            "message": message,
            "connected": connected,
            "ready": connected and (not managed or self._session_ready),
            "armed": bridge["armed"] if connected else False,
            "transport": bridge.get("transport", "extension") if connected else "browser",
            "pageProblem": self._page_problem,
            "pacing": bridge["pacing"],
            "diagnostics": {
                "pagePath": urlparse(self._page.url).path if self._page else None,
                "probeError": self._probe_error,
                "pages": [
                    {"path": urlparse(p.url).path, "boss": self._boss_url(p.url)}
                    for p in self._context.pages
                    if not p.is_closed()
                ]
                if self._context
                else [],
            },
        }

    async def connect(self, *, user_confirmed_restored: bool = False) -> dict[str, Any]:
        async with self._lock:
            if self._task and self.active and self._status in {"error", "closed"}:
                # The visible failure can precede asynchronous queue cleanup.
                # Finish that cleanup before deciding an old worker is still usable.
                await self._task
            # An explicit report of early recovery allows one check; it does
            # not clear the guard. Polling and task resumes cannot opt into it.
            if self.jobs.access_guard and (
                (not user_confirmed_restored and not can_check(self.jobs.access_guard, now()))
                or self.active
            ):
                return self.state()
            if self.active:
                if self._context and (
                    not self._usable_page() or self._status == "page_unavailable"
                ):
                    self._begin_check()
                    try:
                        probe = await asyncio.wait_for(self._session_probe(), timeout=8)
                        if not self._usable_page():
                            # An explicit recovery reuses a blank tab instead
                            # of leaving another abandoned tab on every click.
                            self._page = (
                                next(
                                    (
                                        p
                                        for p in self._context.pages
                                        if not p.is_closed() and p.url == "about:blank"
                                    ),
                                    None,
                                )
                                or await self._context.new_page()
                            )
                            await self._navigate(self._page, "https://www.zhipin.com/")
                            probe = await asyncio.wait_for(self._session_probe(), timeout=8)
                        await self._sync_account_probe(probe)
                    except Exception as exc:
                        self._probe_error = type(exc).__name__
                        self._observe("loading")
                    await self.jobs.refresh_browser_tasks()
                await self.focus()
                return self.state()
            if self.jobs.bridge_state()["connected"]:
                return self.state()
            if not Path(self.config.chrome_path).is_file():
                raise ValueError("没有找到 Chrome，请先安装 Google Chrome 后再连接")
            if not ADAPTER.is_file():
                raise ValueError("BOSS 页面适配文件缺失，请检查项目的 extension/page.js")
            self._status, self._message = "opening", "正在打开 BOSS 登录窗口…"
            self._armed = False
            self._last_account = 0.0
            self._login_samples = 0
            self._page_problem = None
            self._task = asyncio.create_task(self._run())
            return self.state()

    def _usable_page(self) -> bool:
        return bool(self._page and not self._page.is_closed() and self._boss_url(self._page.url))

    def _begin_check(self) -> None:
        self._checking_since = time.monotonic()
        self._status, self._message = "checking", "正在核实本机 BOSS 登录状态"

    async def focus(self) -> None:
        target = self._work_page if self._page_problem and self._work_page else self._page
        if target and not target.is_closed():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(target.bring_to_front(), timeout=3)

    def permission(self, armed: bool) -> dict[str, Any]:
        if not self.active or not self.state()["connected"]:
            raise ValueError("请先连接 BOSS")
        if self.jobs.bridge.get("transport") != "browser":
            raise ValueError("扩展连接请在浏览器扩展中设置发送权限")
        self._armed = armed
        self.jobs.bridge["armed"] = armed
        return self.state()

    def _clear_bridge(self) -> None:
        self._armed = False
        self._session_ready = False
        self._last_account = 0.0
        self._checking_since = None
        if self.jobs.bridge.get("transport") == "browser":
            self.jobs.bridge.update(lastSeen=None, connected=False, ready=False, armed=False)

    async def disconnect(self) -> dict[str, Any]:
        async with self._lock:
            self._clear_bridge()
            self._status = "disconnected"
            self._message = "已断开连接，登录状态保留在本机"
            if self._task and not self._task.done():
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            self.jobs.bridge["message"] = self._message
            await self.jobs.refresh_browser_tasks()
            return self.state()

    async def cancel_reads(self, task_ids: set[str]) -> None:
        if (
            self._running
            and self._running["taskId"] in task_ids
            and self._running["type"] not in WRITES
            and self._command
            and not self._command.done()
        ):
            command = self._command
            self._command, self._running = None, None
            command.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await command
        for key, page in list(self._search_pages.items()):
            if key[0] in task_ids:
                self._search_pages.pop(key)
                with contextlib.suppress(Exception):
                    await page.close()

    async def _invoke(
        self, action: str, args: dict[str, Any], page: ChromePage | None = None
    ) -> dict[str, Any]:
        if self.jobs.access_guard and not (self._manual_access_check and action == "session"):
            raise PageFailure(self.jobs.access_guard["code"], stop_message(self.jobs.access_guard))
        target = page or self._page
        if not target or target.is_closed():
            raise PageFailure("PAGE_CLOSED", "BOSS 操作窗口已关闭，请重新打开")
        if not self._boss_url(target.url):
            raise PageFailure("WRONG_PAGE", "请在连接窗口中打开 BOSS 网站")
        await target.evaluate(self._adapter_source)
        args = {**args, "_pacing": policy(self.config)}
        if (action.startswith("greet") or action == "resume") and self._account_id:
            args = {"_accountId": self._account_id, **args}
        result: dict[str, Any] = await target.evaluate(
            """async ([action, args]) => {
                const result = await window.FKJOBPage.execute(action, args);
                const quota = await window.FKJOBPage.execute('communication_quota', {});
                return {...result, _communicationQuota: quota.data};
            }""",
            [action, args],
            **({"timeout": self._search_eval_timeout(args)} if action == "search" else {}),
        )
        await self._observe_current_quota(result.pop("_communicationQuota", None))
        data = result.get("data") or {}
        guard = data.get("accessGuard") if isinstance(data, dict) else None
        if isinstance(guard, dict) and guard.get("code") in STOP_CODES:
            await self.jobs.observe_access_guard(guard["code"], guard.get("message", ""), guard)
            self._clear_bridge()
        elif result.get("code") in STOP_CODES:
            await self.jobs.observe_access_guard(
                result["code"], result.get("message", ""), result.get("meta")
            )
            self._clear_bridge()
        return result

    def _search_eval_timeout(self, args: dict[str, Any]) -> float:
        requested = int(args.get("maxPages") or self.config.boss_search_max_load_actions)
        actions = min(self.config.boss_search_max_load_actions, max(1, requested))
        max_step = self.config.boss_read_step_seconds * (1 + self.config.boss_wait_variation_ratio)
        # Each paced action can also wait up to five seconds for the list to settle.
        return max(60, 15 + actions * (max_step + 5))

    async def _fresh_account_probe(self) -> dict[str, Any]:
        if not self._context:
            raise PageFailure("BOSS_CONNECTION_REQUIRED", "请先连接 BOSS 后重新检测")
        page = self._verification_page
        if not page or page.is_closed():
            page = self._verification_page = await self._context.new_page()
        # A new document reflects current cookies; an old tab can retain the previous user's DOM.
        self._page = page
        await self._navigate(page, "https://www.zhipin.com/")
        for _ in range(12):
            probe = await self._invoke("session", {}, page)
            if (probe.get("data") or {}).get("state") != "loading":
                return probe
            await asyncio.sleep(0.25)
        return probe

    async def _authentication_changed(self) -> bool:
        if not self._context or not hasattr(self._context, "cookies"):
            return False
        cookies = await self._context.cookies()
        tokens = sorted(
            (c.get("domain", ""), c.get("path", "/"), c["value"])
            for c in cookies
            if c["name"] == "wt2"
            and c.get("domain", "").lstrip(".") in {"zhipin.com", "www.zhipin.com"}
        )
        epoch = hashlib.sha256(json.dumps(tokens).encode()).hexdigest()
        changed = self._auth_epoch is not None and epoch != self._auth_epoch
        self._auth_epoch = epoch
        return changed

    async def _sync_account_probe(self, probe: dict[str, Any]) -> None:
        data = probe.get("data") or {}
        state = data.get("state", "loading")
        guard = data.get("accessGuard")
        if isinstance(guard, dict) and guard.get("code") in STOP_CODES:
            await self.jobs.observe_access_guard(guard["code"], guard.get("message", ""), guard)
        elif state == "verification_required":
            await self.jobs.observe_access_guard(
                "VERIFICATION_REQUIRED", "BOSS 页面要求安全验证，请在原窗口完成验证"
            )
        elif self.jobs.access_guard:
            if self._manual_access_check and state == "connected" and data.get("accountId"):
                await self.jobs.clear_access_guard()
                self._armed = False
            else:
                self._clear_bridge()
                return
        if data.get("state") == "connected" and data.get("accountId"):
            account_id = str(data["accountId"])
            if account_id != self._account_id:
                await self.jobs.observe_boss_account(account_id)
                self._account_id = account_id
        self._observe(data.get("state", "loading"))
        await self._observe_current_quota(data.get("communicationQuota"))
        await self._observe_current_limit(data.get("contactLimit"))

    async def _observe_current_quota(self, quota: Any) -> None:
        if not isinstance(quota, dict) or not self._account_id:
            return
        if quota.get("accountId") != self._account_id:
            return
        await self.jobs.observe_communication_quota(quota)

    async def _observe_current_limit(self, limit: Any) -> None:
        if not isinstance(limit, dict) or limit.get("code") != "BOSS_CONTACT_LIMIT":
            return
        if self._account_id and limit.get("accountId") != self._account_id:
            return
        await self.jobs.observe_contact_limit(
            limit.get("message", ""), limit.get("day"), limit.get("accountId")
        )

    async def recheck(self, *, user_confirmed_restored: bool = False) -> dict[str, Any]:
        if self.jobs.access_guard:
            if not user_confirmed_restored and not can_check(self.jobs.access_guard, now()):
                return self.state()
            clock = time.monotonic()
            if (
                self._last_recovery_check is not None
                and clock - self._last_recovery_check < self.config.boss_read_interval_seconds
            ):
                return {**self.state(), "checkMessage": "刚刚已检测，请稍后再试；不会连续刷新页面"}
            self._last_recovery_check = clock
            if user_confirmed_restored:
                async with self.jobs.db.transaction() as session:
                    event(
                        session,
                        "boss",
                        "access.recheck_requested",
                        "用户确认平台已恢复，发起一次页面核实",
                    )
            if not self.active or not self._context:
                return await self.connect(user_confirmed_restored=user_confirmed_restored)
            async with self._lock:
                self._manual_access_check = True
                try:
                    probe = await asyncio.wait_for(self._fresh_account_probe(), timeout=15)
                    await self._sync_account_probe(probe)
                finally:
                    self._manual_access_check = False
                await self.jobs.refresh_browser_tasks()
                return self.state()
        async with self._lock:
            self._session_ready = False
            self.jobs.bridge["ready"] = False
            probe = await asyncio.wait_for(self._fresh_account_probe(), timeout=15)
            await self._sync_account_probe(probe)
            data = probe.get("data") or {}
            if data.get("state") != "connected" or not data.get("accountId"):
                raise PageFailure(
                    "BOSS_ACCOUNT_UNCONFIRMED",
                    "暂时无法核实当前账号，请在 BOSS 窗口完成登录或验证后重新检测",
                )
            await self._authentication_changed()
            if self._work_page and self._work_page is not self._page:
                with contextlib.suppress(Exception):
                    work = await asyncio.wait_for(
                        self._invoke("contact_limit", {}, self._work_page), timeout=3
                    )
                    await self._observe_current_quota(work.get("communicationQuota"))
                    await self._observe_current_limit(work.get("data"))
            await self.jobs.refresh_browser_tasks()
            async with self.jobs.db.read() as session:
                limited = bool(await self.jobs.contact_limit(session))
            return {
                **self.state(),
                "contactLimitDetected": limited,
                "checkMessage": "当前账号今日已记录沟通上限，请明天再试"
                if limited
                else "已核实当前账号，当前页面未出现沟通上限提示；实际剩余次数以 BOSS 为准",
            }

    async def _session_probe(self) -> dict[str, Any]:
        # Login may finish in a new tab, leaving the initial tab blank. Adopt
        # an authenticated site tab without navigating or reloading either tab.
        if self._page and not self._page.is_closed() and self._boss_url(self._page.url):
            return await self._invoke("session", {})
        fallback: tuple[ChromePage, dict[str, Any]] | None = None
        if self._context:
            for candidate in self._context.pages:
                if (
                    candidate == self._work_page
                    or candidate == self._detail_page
                    or candidate in self._search_pages.values()
                    or candidate.is_closed()
                    or not self._boss_url(candidate.url)
                ):
                    continue
                with contextlib.suppress(Exception):
                    result = await self._invoke("session", {}, candidate)
                    if (result.get("data") or {}).get("state") == "connected":
                        self._page = candidate
                        return result
                    if fallback is None:
                        fallback = candidate, result
        if fallback:
            self._page, result = fallback
            return result
        return {"ok": True, "data": {"state": "loading"}}

    @staticmethod
    def _boss_url(url: str) -> bool:
        parsed = urlparse(url)
        return parsed.scheme == "https" and parsed.hostname in {"www.zhipin.com", "zhipin.com"}

    async def _navigate(self, page: ChromePage, url: str) -> None:
        if self.jobs.access_guard and not self._manual_access_check:
            raise PageFailure(self.jobs.access_guard["code"], stop_message(self.jobs.access_guard))
        if not self._boss_url(url):
            raise PageFailure("WRONG_PAGE", "浏览器只接受 BOSS 的 HTTPS 页面")
        if urlparse(url).path.startswith(("/gongsi/", "/gongsir/")):
            raise PageFailure(
                "COMPANY_DETAIL_DISABLED",
                "已关闭公司详情自动访问；筛选仅使用列表与职位 JD 中已有的信息",
            )
        self._security_visits = 0
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except TimeoutError as exc:
            self._check_security_loop()
            raise PageFailure(
                "NAVIGATION_TIMEOUT", "BOSS 页面加载超时；登录状态未因此判为失效"
            ) from exc
        except Exception:
            self._check_security_loop()
            raise

    def _record_navigation(self, frame: ChromeFrame) -> None:
        if self._work_page and frame == self._work_page.main_frame:
            parsed = urlparse(frame.url)
            if self._boss_url(frame.url) and parsed.path.startswith("/web/passport/zp/security"):
                self._security_visits += 1

    def _check_security_loop(self) -> None:
        if self._security_visits >= 2:
            raise PageFailure(
                "SECURITY_CHECK_LOOP",
                "BOSS 岗位页反复进入安全检查，读取已暂停；账号登录状态单独核实，请查看操作标签页",
            )

    async def _save_login(self) -> None:
        if not self._context:
            return
        with contextlib.suppress(Exception):
            state = await self._context.storage_state()
            with tempfile.NamedTemporaryFile(mode="w", dir=self.profile, delete=False) as file:
                json.dump(state, file)
                snapshot = Path(file.name)
            snapshot.replace(self.profile / "fkjob-session.json")
            self._last_saved = time.monotonic()

    async def _restore_login(self) -> None:
        snapshot = self.profile / "fkjob-session.json"
        if self._context and snapshot.is_file():
            with contextlib.suppress(Exception):
                state = json.loads(snapshot.read_text())
                existing = {
                    (c["name"], c["domain"], c["path"]) for c in await self._context.cookies()
                }
                cookies = [
                    c
                    for c in state.get("cookies", [])
                    if c.get("domain", "").lstrip(".") in {"zhipin.com", "www.zhipin.com"}
                    and (c["name"], c["domain"], c["path"]) not in existing
                    and (c.get("expires", -1) == -1 or c["expires"] > time.time())
                ]
                if cookies:
                    await self._context.add_cookies(cookies)

    def _observe(self, status: str) -> None:
        if self.jobs.access_guard:
            self._clear_bridge()
            self._message = stop_message(self.jobs.access_guard)
            self.jobs.bridge["message"] = self._message
            return
        self._observe_session(status)
        self.jobs.bridge.update(ready=self._session_ready, message=self._message)

    def _observe_session(self, status: str) -> None:
        """A missing DOM marker is unknown, never proof of logout."""
        clock = time.monotonic()
        if status == "connected":
            self._checking_since = None
            self._last_account = clock
            self._login_samples = 0
            self._session_ready = True
            self._status, self._message = "connected", "BOSS 已连接，可以回到对话使用"
            self.jobs.bridge.update(
                lastSeen=now(),
                connected=True,
                tabUrl=self._page.url if self._page else "",
                version="browser-0.2",
                armed=self._armed,
                transport="browser",
                ready=True,
            )
            return
        self._session_ready = False
        if status == "verification_required":
            self._clear_bridge()
            self._status, self._message = (
                status,
                "BOSS 正在要求安全验证；任务已暂停，完成验证后手动继续",
            )
            return
        self._login_samples = self._login_samples + 1 if status == "waiting_login" else 0
        if status == "waiting_login" and self._login_samples >= 2:
            self._clear_bridge()
            self._status, self._message = (
                "waiting_login",
                "当前窗口显示登录表单，请在 BOSS 窗口登录",
            )
            return
        if not self._usable_page():
            self._status = "page_unavailable"
            self._checking_since = None
            self._message = (
                "已确认 BOSS 登录；" if self._last_account else ""
            ) + "连接标签页已关闭或离开网站，请点击打开 BOSS 窗口恢复页面；本机登录资料仍保留"
        elif self._last_account:
            self._status = "connected"
            self._message = "已确认 BOSS 登录；当前页面尚未就绪，任务已暂停执行，等待页面恢复"
        else:
            if self._checking_since is None:
                self._checking_since = clock
            if clock - self._checking_since >= CHECK_TIMEOUT:
                self._status = "page_unavailable"
                self._message = (
                    "页面状态核实超时，暂时无法确认登录；请打开 BOSS 窗口检查页面或验证提示，"
                    "本机登录资料仍保留"
                )
            else:
                self._status = "checking"
                self._message = "正在核实当前页面，尚未判断为退出登录；不会刷新或跳转登录页"
        if self._last_account:
            self.jobs.bridge.update(lastSeen=now(), connected=True)
            return
        # Stop new commands while the page is unknown, without discarding a
        # user's sending preference on a brief navigation/hydration gap.
        if self.jobs.bridge.get("transport") == "browser":
            self.jobs.bridge.update(lastSeen=None, connected=False)

    async def _execution_page(self, action: str) -> ChromePage:
        assert self._context is not None and self._page is not None
        if action == "messages":
            chats = [
                p
                for p in self._context.pages
                if not p.is_closed()
                and self._boss_url(p.url)
                and urlparse(p.url).path == "/web/geek/chat"
            ]
            # Reading replies can use any chat tab. The DOM adapter verifies
            # the company, recruiter and job before accepting each conversation.
            if chats:
                return chats[0]
            page = await self._context.new_page()
            page.on("framenavigated", self._record_navigation)
            await self._navigate(page, "https://www.zhipin.com/web/geek/chat")
            return page
        if action == "resume":
            chats = [
                p
                for p in self._context.pages
                if not p.is_closed() and self._boss_url(p.url) and "/chat" in p.url
            ]
            if len(chats) != 1:
                raise PageFailure(
                    "CHAT_REQUIRED", "请在 BOSS 窗口打开唯一的目标招聘方消息会话，再检查回复或投递"
                )
            return chats[0]
        if self._work_page in self._search_pages.values():
            self._work_page = self._detail_page
        if not self._work_page or self._work_page.is_closed():
            self._work_page = await self._context.new_page()
            self._work_page.on("framenavigated", self._record_navigation)
            await self.focus()
        self._detail_page = self._work_page
        return self._work_page

    async def _search_execution_page(self, command: dict[str, Any]) -> tuple[ChromePage, bool]:
        assert self._context is not None
        args = command["args"]
        key = (command["taskId"], args["groupId"], args["queryIndex"])
        page = self._search_pages.pop(key, None)
        missing = page is None or page.is_closed() or not self._boss_url(page.url)
        navigate = missing or bool(args.get("restoreSearchPage"))
        if missing:
            page = await self._context.new_page()
            page.on("framenavigated", self._record_navigation)
        assert page is not None
        # A BOSS tab may have redirected home or changed its search filters.
        parsed = urlparse(page.url)
        params = parse_qs(parsed.query)
        filters = args.get("bossFilters") or {}
        if (
            parsed.path != "/web/geek/jobs"
            or params.get("query") != [args["query"]]
            or params.get("city") != [CITY_CODES.get(args["city"])]
            or params.get("salary", []) != ([filters["salary"]] if filters.get("salary") else [])
            or params.get("scale", []) != ([filters["scale"]] if filters.get("scale") else [])
        ):
            navigate = True
        self._search_pages[key] = page
        while len(self._search_pages) > 6:
            old = self._search_pages.pop(next(iter(self._search_pages)))
            with contextlib.suppress(Exception):
                await old.close()
        self._work_page = page
        return page, navigate

    @staticmethod
    def _search_url(args: dict[str, Any], city: str, cursor: Any = None) -> str:
        values = {"query": args["query"], "city": city}
        filters = args.get("bossFilters") or {}
        values.update({k: v for k, v in filters.items() if v})
        if isinstance(cursor, dict):
            parsed = urlparse(str(cursor.get("url", "")))
            params = parse_qs(parsed.query)
            if (
                parsed.scheme == "https"
                and parsed.hostname in {"www.zhipin.com", "zhipin.com"}
                and parsed.path == "/web/geek/jobs"
                and params.get("query") == [args["query"]]
                and params.get("city") == [city]
                and params.get("salary", [])
                == ([filters["salary"]] if filters.get("salary") else [])
                and params.get("scale", []) == ([filters["scale"]] if filters.get("scale") else [])
                and len(params.get("page", [])) == 1
                and params["page"][0].isdigit()
            ):
                values["page"] = params["page"][0]
        return "https://www.zhipin.com/web/geek/jobs?" + urlencode(values)

    async def _wait_content(self, page: ChromePage, action: str) -> None:
        selector = (
            '.job-card-wrapper,.job-card-box,.job-card-wrap,.job-list-box a[href*="job_detail"],.job-list-container a[href*="job_detail"]'
            if action == "search"
            else ".job-sec-text,.job-detail-section,.job-detail-description"
        )
        if action not in {"search", "detail", "greet"}:
            return
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self._check_security_loop()
            try:
                session = (await self._invoke("session", {}, page)).get("data") or {}
                if session.get("state") == "access_restricted":
                    problem = session.get("accessGuard") or {}
                    raise PageFailure(
                        "BOSS_ACCESS_RESTRICTED",
                        problem.get("message", "BOSS 暂时限制访问，已停止操作"),
                    )
                if session.get("state") == "verification_required":
                    raise PageFailure("VERIFICATION_REQUIRED", "当前操作页需要安全验证，已暂停读取")
                if session.get("state") == "waiting_login":
                    raise PageFailure(
                        "LOGIN_REQUIRED", "操作页显示登录入口，已暂停读取；请核实这个标签页"
                    )
                on_target = action != "search" or urlparse(page.url).path == "/web/geek/jobs"
                if on_target and await page.is_visible(selector):
                    return
                if action == "search" and on_target:
                    empty = await self._invoke("search_empty", {}, page)
                    if empty.get("data") is True:
                        return
            except PageFailure:
                raise
            except Exception:
                # A redirect can replace the JS context between two reads.
                if page.is_closed():
                    raise PageFailure("PAGE_CLOSED", "BOSS 操作标签页已关闭，读取已暂停") from None
            await asyncio.sleep(0.5)
        self._check_security_loop()
        path = urlparse(page.url).path
        if (action == "search" and path != "/web/geek/jobs") or path == "/":
            raise PageFailure(
                "UNEXPECTED_REDIRECT",
                f"当前操作标签页停在 {path}，没有读到目标岗位内容；"
                "账号连接与此读取结果分别核实。点击继续会重新打开对应岗位页并保留已收集进度",
            )
        raise PageFailure(
            "PAGE_NOT_READY",
            f"操作标签页 {path} 未出现可读取的岗位内容，可能仍在加载或页面结构已变化；"
            "点击继续会重新打开对应岗位页",
        )

    async def _execute(self, command: dict[str, Any]) -> None:
        action, args = command["type"], command["args"]
        run_id = command.get("taskId", "browser")
        attempt_id = command.get("attemptId")
        started = time.monotonic()
        stage = "prepare"
        page = None
        city = None
        raw_result = None

        async def record(step: str, **data: Any) -> None:
            await self.jobs.db.trace(
                run_id, step, data, command_id=command["id"], attempt_id=attempt_id
            )

        await record(
            "browser.started",
            action=action,
            arguments=args,
            adapterHash=self._adapter_hash,
            resultFields=list(ResultInput.model_fields),
        )
        if action in WRITES and self._account_id:
            if command.get("accountKey", "") != self.jobs.account_key(self._account_id):
                await self.jobs.command_result(
                    command["id"],
                    {
                        "ok": False,
                        "uncertain": False,
                        "code": "BOSS_ACCOUNT_CHANGED",
                        "message": "BOSS 账号已切换，已停止旧账号发送；请重新选择联系",
                    },
                )
                return
            # Keep the leased command bound to its account across every await/navigation.
            args = {**args, "_accountId": self._account_id}
        try:
            # The outer deadline also covers navigation and initial content readiness.
            command_timeout = (
                max(240, 70 + self._search_eval_timeout(args)) if action == "search" else 150
            )
            async with asyncio.timeout(command_timeout):
                stage = "select_page"
                navigate = True
                if action == "search" and args.get("groupId"):
                    page, navigate = await self._search_execution_page(command)
                else:
                    page = await self._execution_page(action)
                if action != "search":
                    # Keep the actual operation visible rather than loading
                    # detail pages in a background tab.
                    await page.bring_to_front()
                if action == "search":
                    city = CITY_CODES.get(args["city"])
                    if not city:
                        raise PageFailure(
                            "UNSUPPORTED_CITY", search_city_error("boss", args["city"])
                        )
                    stage = "read_plan"
                    read_plan = await self.jobs.search_plan(command["taskId"], command)
                    await record("browser.read_plan", plan=read_plan)
                    command["args"].setdefault("bossFilters", read_plan.get("bossFilters", {}))
                    if navigate:
                        stage = "navigate"
                        await record(
                            "browser.navigation",
                            url=self._search_url(args, city, read_plan.get("cursor")),
                        )
                        await self._navigate(
                            page,
                            self._search_url(args, city, read_plan.get("cursor")),
                        )
                if action in {"detail", "greet"} and page.url != args["url"]:
                    stage = "navigate"
                    await record("browser.navigation", url=args["url"])
                    await self._navigate(page, args["url"])
                stage = "wait_content"
                await self._wait_content(page, action)
                if action == "search" and (
                    not self._boss_url(page.url)
                    or parse_qs(urlparse(page.url).query).get("city") != [city]
                ):
                    raise PageFailure(
                        "SEARCH_CITY_NOT_APPLIED",
                        f"BOSS 页面未保留「{args['city']}」筛选，已暂停，未读取其他城市的岗位。",
                    )
                await record("browser.content_ready", url=page.url)
                stage = "collect" if action == "search" else "invoke"
                raw_result = (
                    await self._collect_search(command, page, read_plan)
                    if action == "search"
                    else await self._greet(args, page)
                    if action == "greet"
                    else await self._invoke(action, args, page)
                )
                await record("browser.raw_result", output=raw_result)
                stage = "validate_result"
                result = ResultInput.model_validate(raw_result).model_dump()
        except asyncio.CancelledError:
            await record(
                "browser.cancelled",
                stage=stage,
                durationMs=round((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:
            diagnostic = error_details(exc)
            code = (
                exc.code
                if isinstance(exc, PageFailure)
                else (
                    "RESULT_VALIDATION_ERROR"
                    if isinstance(exc, ValidationError)
                    else "PAGE_CLOSED"
                    if self._work_page and self._work_page.is_closed()
                    else "PAGE_READ_ERROR"
                )
            )
            logger.warning("BOSS %s failed: code=%s stage=%s", action, code, stage)
            validation = diagnostic.get("validationErrors", [])
            fields = ", ".join(".".join(map(str, e["loc"])) + ": " + e["msg"] for e in validation)
            await record(
                "browser.error",
                stage=stage,
                error=diagnostic,
                rawResult=raw_result,
                pageUrl=page.url if page else None,
                durationMs=round((time.monotonic() - started) * 1000),
            )
            result = {
                "ok": False,
                "uncertain": action in WRITES,
                "code": code,
                "message": str(exc)
                if isinstance(exc, PageFailure)
                else (
                    f"读取结果校验失败（{diagnostic.get('schema', '')}：{fields[:700]}）；"
                    "进度已保留，详细日志已保存"
                )
                if validation
                else "页面读取发生异常，任务已暂停；连接状态单独核实",
                "meta": {**diagnostic, "action": action, "stage": stage, "attemptId": attempt_id},
            }
        if not result["ok"]:
            self._page_problem = {
                "code": result.get("code") or "PAGE_READ_ERROR",
                "message": result["message"],
            }
            # Show the actual failed page; never navigate the login tab away.
            if (
                result.get("code") != "PAGE_NOT_ACTIVE"
                and self._work_page
                and not self._work_page.is_closed()
            ):
                with contextlib.suppress(Exception):
                    await self._work_page.bring_to_front()
        else:
            self._page_problem = None
        await record(
            "browser.finished", result=result, durationMs=round((time.monotonic() - started) * 1000)
        )
        prepare = await self.jobs.command_result(command["id"], result)
        for job_id in prepare:
            await self.jobs.prepare_resume(job_id)

    async def _greet(self, args: dict[str, Any], page: ChromePage) -> dict[str, Any]:
        """Open once, follow the site's navigation, then verify and send.

        Opening communication can itself create a platform greeting. Never
        repeat that click after a context replacement, or retry a custom send.
        Follow new tabs and BOSS's reuse of an existing chat tab. Every chat
        must still match the target captured from the exact detail page.
        """
        prepared = await self._invoke("greet_prepare", args, page)
        if not prepared.get("ok"):
            return prepared
        args = {**args, "_chatTarget": prepared["data"]["chatTarget"]}

        async def finish(current: ChromePage) -> dict[str, Any]:
            result = await self._invoke("greet_finish", args, current)
            return {
                **result,
                "meta": {
                    **(result.get("meta") or {}),
                    "chatTarget": args["_chatTarget"],
                },
            }

        if prepared["data"].get("chatReady"):
            return await finish(page)
        target = args["_chatTarget"]
        can_reuse_chat = bool(
            target.get("recruiterId")
            and target.get("jobId")
            and target.get("recruiter")
            and target.get("company") == args.get("company")
            and target.get("title") == args.get("title")
        )
        existing = set(self._context.pages) if self._context else {page}
        try:
            opened = await self._invoke("greet_open", args, page)
            if not opened.get("ok"):
                return opened
        except ChromeError:
            # A successful site click may replace the old document before
            # Runtime.evaluate returns. Follow it; do not click a second time.
            pass
        continued = False
        observed: list[dict[str, Any]] = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            candidates = [page] + (
                [p for p in self._context.pages if p not in existing] if self._context else []
            )
            if can_reuse_chat and self._context:
                # BOSS can focus/reuse its named chat window instead of opening
                # a new target. Never navigate it ourselves or bypass the
                # adapter's exact recruiter/company/job validation.
                candidates.extend(
                    p
                    for p in self._context.pages
                    if p not in candidates
                    and not p.is_closed()
                    and self._boss_url(p.url)
                    and urlparse(p.url).path == "/web/geek/chat"
                )
            ready: list[ChromePage] = []
            observed = []
            for candidate in candidates:
                if candidate.is_closed() or not self._boss_url(candidate.url):
                    continue
                try:
                    status = await self._invoke("greet_status", args, candidate)
                    if not status.get("ok"):
                        if status.get("code") == "BOSS_CONTACT_LIMIT":
                            return {**status, "uncertain": False}
                        if status.get("code") in STOP_CODES | {"LOGIN_REQUIRED"}:
                            return {**status, "uncertain": True}
                        continue
                    data = status.get("data") or {}
                    observed.append(
                        {
                            "path": urlparse(candidate.url).path,
                            **{
                                key: bool(data.get(key))
                                for key in ("chatReady", "sendControlPresent", "alreadySent")
                            },
                        }
                    )
                    if data.get("chatReady"):
                        ready.append(candidate)
                    elif candidate is page and data.get("continuationReady") and not continued:
                        continued = True
                        try:
                            result = await self._invoke("greet_continue", args, candidate)
                            if not result.get("ok"):
                                return {**result, "uncertain": True}
                        except ChromeError:
                            pass
                except ChromeError:
                    continue
            if len(ready) > 1:
                break
            if ready:
                self._work_page = self._detail_page = ready[0]
                result = await finish(ready[0])
                # The opening may have sent BOSS's own default greeting even
                # when our custom text could not be sent. Preserve uncertainty.
                return (
                    result
                    if result.get("ok") or result.get("code") == "BOSS_CONTACT_LIMIT"
                    else {**result, "uncertain": True}
                )
            await asyncio.sleep(0.4)
        return {
            "ok": False,
            "uncertain": True,
            "code": "CHAT_TARGET_UNCONFIRMED",
            "message": "沟通入口已打开，但未能唯一核实目标招聘方、公司、岗位和输入框；"
            "自定义招呼未发送，请查看 BOSS 页面，系统不会自动重试",
            "meta": {"chatTarget": target, "observedPages": observed},
        }

    async def recheck_contact_batch(self, batch_id: str) -> dict[str, Any]:
        async with self._lock:
            if self.jobs.access_guard:
                raise PageFailure(
                    self.jobs.access_guard["code"], stop_message(self.jobs.access_guard)
                )
            if not self._context or not self._session_ready or not self._account_id:
                raise ValueError("请先连接 BOSS 并核实当前账号")
            if self._command and not self._command.done():
                raise ValueError("请等待当前 BOSS 操作结束后自动核实")
            async with self.jobs.db.read() as session:
                batch = await require(session, "contact_batch", batch_id)
                if batch["mode"] != "live":
                    raise ValueError("演示记录无需核实")
                if batch["status"] == "in_progress":
                    raise ValueError("请等待本批发送结束后核实")
                account = await boss_account_key(session)
                ids = {
                    item["commandId"] for item in batch["items"] if item["status"] == "uncertain"
                }
                commands = [
                    c
                    for c in await items(session, "command")
                    if c["id"] in ids and c["status"] == "uncertain" and c["type"] == "greet"
                ]
                if (
                    not account
                    or self.jobs.account_key(self._account_id) != account
                    or any(c.get("accountKey") != account for c in commands)
                ):
                    raise ValueError("这些招呼属于其他 BOSS 账号，请切回发送时的账号后核实")
                jobs = {j["id"]: j for j in await items(session, "job")}
            # Check the least recently inspected records first. Unknown results
            # must not monopolize every bounded request and starve later items.
            commands.sort(key=lambda c: (c.get("lastRecheckedAt", ""), c["createdAt"]))
            confirmed = 0
            attempted = 0
            if not commands:
                return {
                    "confirmed": 0,
                    "attempted": 0,
                    "remaining": batch["counts"]["uncertain"],
                    "batch": batch,
                }
            page = None
            reading = False
            deadline = time.monotonic() + 45
            try:
                for cmd in commands:
                    target = (cmd.get("result", {}).get("meta") or {}).get("chatTarget")
                    # Legacy commands predate target snapshots. Use the recorded
                    # recruiter, removing only BOSS's known activity suffix.
                    recruiter = (target or {}).get("recruiter") or re.sub(
                        r"\s+(?:在线|刚刚活跃|今日活跃|本周活跃|本月活跃|近期活跃|\d+(?:分钟|小时|天|日|周|月)(?:前|内)活跃).*$",
                        "",
                        jobs.get(cmd["jobId"], {}).get("recruiter", ""),
                    ).strip()
                    if not recruiter:
                        continue
                    # History checks share the command queue's gate. Keep this
                    # HTTP request bounded and preserve all remaining unknowns.
                    while time.monotonic() < deadline:
                        if self.jobs.access_guard:
                            break
                        if self.jobs.pacing_state()["waitSeconds"] >= deadline - time.monotonic():
                            break
                        self.jobs.bridge["lastSeen"] = now()
                        reading = await self.jobs.begin_history_read()
                        if reading:
                            break
                        await asyncio.sleep(0.5)
                    if not reading:
                        break
                    async with self.jobs.db.transaction() as session:
                        current = await require(session, "command", cmd["id"])
                        current["lastRecheckedAt"] = now()
                        await put(session, "command", current)
                    attempted += 1
                    try:
                        async with asyncio.timeout(max(0.1, min(45, deadline - time.monotonic()))):
                            if page is None:
                                page = await self._context.new_page()
                                await self._navigate(page, "https://www.zhipin.com/web/geek/chat")
                                await page.bring_to_front()
                                for _ in range(30):
                                    if await page.is_visible(".user-list li .friend-content"):
                                        break
                                    await asyncio.sleep(0.3)
                            result = await self._invoke(
                                "greet_recheck",
                                {**cmd["args"], "recruiter": recruiter, "_chatTarget": target},
                                page,
                            )
                    except TimeoutError:
                        break  # Preserve unknown outcomes; do not leave a long-running request.
                    finally:
                        await self.jobs.finish_history_read()
                        reading = False

                    if result.get("ok"):
                        confirmed += int(
                            await self.jobs.confirm_greeting_delivery(
                                cmd["id"],
                                account,
                                cmd["args"]["text"],
                                result.get("meta", {}).get("delivery", {}),
                            )
                        )
                    elif result.get("code") in {
                        "BOSS_ACCOUNT_CHANGED",
                        "LOGIN_REQUIRED",
                        "VERIFICATION_REQUIRED",
                        "BOSS_ACCESS_RESTRICTED",
                        "SECURITY_CHECK_LOOP",
                    }:
                        break
            finally:
                if reading:
                    await self.jobs.finish_history_read()
                if page is not None:
                    with contextlib.suppress(Exception):
                        await page.close()
            async with self.jobs.db.read() as session:
                updated = await require(session, "contact_batch", batch_id)
            return {
                "confirmed": confirmed,
                "attempted": attempted,
                "remaining": updated["counts"]["uncertain"],
                "batch": updated,
            }

    async def _collect_search(
        self, command: dict[str, Any], page: ChromePage, plan: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if plan is None:
            plan = await self.jobs.search_plan(command["taskId"], command)
        if not plan["maxJobs"]:
            return {
                "ok": True,
                "data": [],
                "message": "本批待核实岗位已达到目标",
                "meta": {"stopReason": "target_reached", "target": 0, "loads": 0},
            }
        # Lazy loading relies on layout/scroll events in the operation tab.
        # Bring this tab forward once rather than repeatedly focusing login.
        await page.bring_to_front()
        pending = asyncio.create_task(self._invoke("search", {**command["args"], **plan}, page))
        try:
            while not pending.done():
                done, _ = await asyncio.wait({pending}, timeout=1)
                if done:
                    break
                self._check_security_loop()
                progress = await page.evaluate("window.FKJOBPage?.searchProgress")
                if progress and not await self.jobs.search_progress(command["id"], progress):
                    raise PageFailure("READ_PAUSED", "岗位收集已暂停，已读取的岗位保留")
            result = await pending
            # A fast final scroll may finish between progress polls. Persist its
            # receipt too, before validating the adapter's final response.
            progress = await page.evaluate("window.FKJOBPage?.searchProgress")
            if progress:
                await self.jobs.search_progress(command["id"], progress)
            return result
        finally:
            if not pending.done():
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        page.evaluate(
                            "if(window.FKJOBPage?.searchProgress)window.FKJOBPage.searchProgress.cancelled=true"
                        ),
                        timeout=1,
                    )
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pending

    async def _poll(self) -> None:
        assert self._page is not None
        while self._context and self._context.pages:
            try:
                if self.jobs.access_guard:
                    # Local wait only: no page reads, reloads, account probes or
                    # queued operations while a security stop is latched.
                    self._clear_bridge()
                    if self._command:
                        running, pending_execution = self._running, self._command
                        self._command, self._running = None, None
                        if not pending_execution.done():
                            pending_execution.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await pending_execution
                            if running:
                                guard = self.jobs.access_guard
                                await self.jobs.command_result(
                                    running["id"],
                                    {
                                        "ok": False,
                                        "uncertain": running["type"] in WRITES,
                                        "code": guard["code"],
                                        "message": guard["message"],
                                        "meta": {"resumeAfter": guard.get("resumeAfter")},
                                    },
                                )
                        else:
                            with contextlib.suppress(Exception):
                                pending_execution.result()
                    await asyncio.sleep(2)
                    continue
                async with self._lock:
                    probe = await asyncio.wait_for(
                        self._fresh_account_probe()
                        if await self._authentication_changed()
                        else self._session_probe(),
                        timeout=15,
                    )
                    self._probe_error = None
                    previous = self._status
                    await self._sync_account_probe(probe)
                limit = None
                if self._work_page and self._work_page is not self._page:
                    with contextlib.suppress(Exception):
                        work = await asyncio.wait_for(
                            self._invoke("contact_limit", {}, self._work_page), timeout=3
                        )
                        await self._observe_current_quota(work.get("communicationQuota"))
                        limit = limit or work.get("data")
                await self._observe_current_limit(limit)
                await self.jobs.refresh_browser_tasks()
                if self._command and self._command.done():
                    finished, self._command = self._command, None
                    running = self._running
                    self._running = None
                    try:
                        finished.result()
                    except Exception as exc:
                        logger.exception("BOSS command completion failed")
                        if running:
                            await self.jobs.db.trace(
                                running["taskId"],
                                "command.processing_error",
                                {"error": error_details(exc)},
                                command_id=running["id"],
                                attempt_id=running.get("attemptId"),
                            )
                            await self.jobs.command_result(
                                running["id"],
                                {
                                    "ok": False,
                                    "uncertain": running["type"] in WRITES,
                                    "code": "RESULT_PROCESSING_ERROR",
                                    "message": "执行结果保存失败，任务已暂停；已保存进度保留，请处理后继续",
                                    "meta": error_details(exc),
                                },
                            )
                if self._session_ready:
                    if previous != "connected" or time.monotonic() - self._last_saved > 60:
                        await self._save_login()
                    if not self._command:
                        # Managed Chrome prepares the search plan once, immediately before reading.
                        command = await self.jobs.next_command(prepare_search_plan=False)
                        if command:
                            self._running = command
                            self._command = asyncio.create_task(self._execute(command))
            except Exception as exc:
                # Navigation/evaluation/network errors never become logout.
                logger.debug("BOSS session probe deferred: %s", type(exc).__name__)
                self._probe_error = exc.code if isinstance(exc, PageFailure) else type(exc).__name__
                if isinstance(exc, PageFailure) and exc.code in STOP_CODES:
                    await self.jobs.observe_access_guard(exc.code, str(exc))
                    self._clear_bridge()
                self._observe("loading")
                await self.jobs.refresh_browser_tasks()
            await asyncio.sleep(2)

    async def _run(self) -> None:
        try:
            self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.profile.chmod(0o700)
            async with launch_chrome(
                str(self.profile.resolve()),
                executable_path=self.config.chrome_path,
                headless=self.config.browser_headless,
            ) as context:
                self._context = context
                try:
                    await self._restore_login()
                    self._page = (
                        self._context.pages[0]
                        if self._context.pages
                        else await self._context.new_page()
                    )
                    self._begin_check()
                    try:
                        self._manual_access_check = bool(self.jobs.access_guard)
                        # Existing sessions open the stable homepage. There is
                        # no login redirect or page reload inside the poll loop.
                        entry = (
                            "/" if (self.profile / "fkjob-session.json").exists() else "/web/user/"
                        )
                        await self._navigate(self._page, "https://www.zhipin.com" + entry)
                        if self._manual_access_check:
                            # A fresh document can mount its account UI after
                            # DOMContentLoaded. Wait on DOM state, never reload.
                            async with asyncio.timeout(15):
                                for _ in range(40):
                                    probe = await self._session_probe()
                                    if (probe.get("data") or {}).get("state") != "loading":
                                        break
                                    await asyncio.sleep(0.25)
                            await self._sync_account_probe(probe)
                    except Exception as exc:
                        self._probe_error = (
                            exc.code if isinstance(exc, PageFailure) else type(exc).__name__
                        )
                        self._message = "BOSS 页面尚未加载完成，正在等待；不会要求重复登录"
                    finally:
                        self._manual_access_check = False
                    await self._poll()
                    self._status, self._message = "closed", "BOSS 登录窗口已关闭，点击重新连接"
                finally:
                    if self._command and not self._command.done():
                        self._command.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await self._command
                    await self._save_login()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("BOSS browser stopped: %s", type(exc).__name__)
            self._probe_error = type(exc).__name__
            self._status, self._message = (
                "error",
                str(exc)
                if isinstance(exc, ChromeError)
                else "无法打开 BOSS 浏览器，请关闭旧的连接窗口后重试，并确认 Chrome 已安装",
            )
        finally:
            self._clear_bridge()
            self.jobs.bridge["message"] = self._message
            await self.jobs.refresh_browser_tasks()
            self._page, self._work_page, self._context = None, None, None
            self._verification_page = None
            self._auth_epoch = None
            self._account_id = ""
            self._detail_page = None
            self._search_pages.clear()
            if self._command:
                async with self.jobs.db.transaction() as session:
                    await self.jobs.recover(session, restart=True)
                self._command = None
            self._running = None
