"""Browser connector for search, job review, and user-triggered Liepin greetings."""

import asyncio
import logging
import math
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.resources import EXTENSION_DIR
from app.domain.connectors import LIEPIN_CITY_CODES, search_city_error
from app.domain.greetings import model_draft_current
from app.domain.matching import rank, salary_range, search_filter
from app.domain.schemas import Criteria, JobInput, SearchPlan
from app.domain.search import job_criteria
from app.domain.search_queries import search_query
from app.domain.search_workflow import liepin_paths, search_summary
from app.domain.service import JobService
from app.infra.chrome import ChromeContext, ChromeError, ChromePage, launch_chrome
from app.infra.db import command_items, event, get, items, now, put

HOME = "https://www.liepin.com/zhaopin/?init=1"
READ_INTERVAL = 20
PROBE = r"""(() => {
  const visible = selector => [...document.querySelectorAll(selector)].some(e => e.getClientRects().length);
  const title = document.title + ' ' + (document.querySelector('h1')?.innerText || '');
  if (/访问受限|安全验证|访问异常|账号异常|验证码/.test(title) ||
      visible('#captcha, .geetest_panel, .verify-wrap')) return 'verification_required';
  if (visible('.header-quick-menu-user-info, .header-quick-menu-user-photo, .header-quick-menu-username')) return 'connected';
  if (visible('.header-quick-menu-not-login, a.header-quick-menu-login') ||
      /\/login\b|\/passport\b/.test(location.pathname)) return 'waiting_login';
  return 'page_unavailable';
})()"""
SEND_GREETING = (
    (EXTENSION_DIR / "liepin-greeting.js").read_text(encoding="utf-8").rstrip().removesuffix(";")
)
MESSAGES = {
    "disconnected": "请点击一键连接，打开猎聘窗口。",
    "waiting_login": "请在猎聘窗口登录，登录完成后会更新连接状态。",
    "page_unavailable": "暂时无法确认猎聘页面状态，请在专用窗口查看页面。",
    "verification_required": "猎聘要求验证或限制了访问，请在原窗口处理，再继续任务。",
    "connected": "猎聘已连接，可以在对话中搜索岗位。",
}
CONNECTION_WAITS = {"disconnected", "waiting_login"}
PAGINATION = """(() => {
  const box = document.querySelector('.list-pagination-box');
  const active = box?.querySelector('.ant-pagination-item-active');
  const next = box?.querySelector('.ant-pagination-next');
  return {
    page: active ? Number(active.title || active.innerText) - 1 : null,
    hasNext: next ? !(next.classList.contains('ant-pagination-disabled') ||
      next.getAttribute('aria-disabled') === 'true' || next.querySelector('button')?.disabled) : null
  };
})()"""


class FiltersNotApplied(ValueError):
    pass


class JobUnavailable(ValueError):
    pass


def salary_code(criteria: Criteria, *, annual: bool = False) -> str:
    # The interactive page uses annual salary in 10,000 yuan. The initial
    # HTML uses monthly K. Round outwards and keep exact criteria for cards.
    factor = 1.2 if annual else 1
    low = math.floor(criteria.salaryMin * factor)
    high = 999 if criteria.salaryPolicy == "minimum" else math.ceil(criteria.salaryMax * factor)
    return f"{low}${high}"


def query_criteria(task: dict[str, Any], query: str) -> Criteria:
    search = task["liepinSearch"]
    criteria = Criteria.model_validate(task["criteria"])
    if not search.get("plan"):
        return criteria
    plan = SearchPlan.model_validate(search["plan"])
    if search.get("groupIds"):
        group_id = search["groupIds"][search["index"]]
        return plan.criteria(next(group for group in plan.groups if group.id == group_id))
    # Older saved searches only recorded the keyword. Recover its direction.
    matches = [
        group
        for group in plan.groups
        if any(search_query(term, plan.city, group) == query for term in group.queries)
    ]
    if matches:
        if len(matches) == 1:
            return plan.criteria(matches[0])
        # A historical keyword can cover several groups. Keep the union for
        # the site search and apply individual constraints after reading cards.
        return criteria.model_copy(
            update={
                "salaryMin": min(group.salaryMin for group in matches),
                "salaryMax": max(group.salaryMax for group in matches),
                "salaryPolicy": (
                    "minimum"
                    if any(group.salaryPolicy == "minimum" for group in matches)
                    else "overlap"
                ),
            }
        )
    return criteria


class LiepinBrowser:
    def __init__(self, jobs: JobService, config: Settings) -> None:
        self.jobs = jobs
        self.config = config
        self.stack = AsyncExitStack()
        self.context: ChromeContext | None = None
        self.page: ChromePage | None = None
        self.lock = asyncio.Lock()
        self.adapter = (EXTENSION_DIR / "liepin.js").read_text(encoding="utf-8")
        self.filtered_results = """({city, monthly, annual}) => {
          const selected = [...document.querySelectorAll('.selected-options-list-box .selected-item')];
          const has = (keys, code) => selected.some(item =>
            keys.includes(item.dataset.key) && item.dataset.code?.replace(',', '$') === code &&
            item.getClientRects().length > 0);
          if (!has(['dq', 'city'], city) ||
              !(has(['salaryCode'], annual) || has(['salary'], monthly))) return null;
          const list = document.querySelector('.content-left-section');
          if (/没有找到符合条件的职位|暂时没有合适的职位/.test(list?.innerText || '')) {
            return {jobs: [], empty: true};
          }
          return ADAPTER;
        }""".replace("ADAPTER", self.adapter.rstrip().removesuffix(";"))
        self.next_read = 0.0
        self.status = "disconnected"
        self.worker: asyncio.Task[None] | None = None

    @staticmethod
    def allowed(url: str) -> bool:
        parts = urlparse(url)
        return parts.scheme == "https" and parts.netloc in {"www.liepin.com", "liepin.com"}

    @classmethod
    def detail_id(cls, url: str) -> str | None:
        match = re.fullmatch(r"/job/([0-9]{1,30})\.shtml", urlparse(url).path)
        return match[1] if match and cls.allowed(url) else None

    def state(self) -> dict[str, Any]:
        status = self.status
        if not self.page or self.page.is_closed():
            status = "disconnected"
        error = (
            self.worker.exception()
            if self.worker and self.worker.done() and not self.worker.cancelled()
            else None
        )
        return {
            "status": status,
            "connected": status == "connected",
            "message": MESSAGES[status],
            "diagnostics": {
                "workerStatus": (
                    "not_started"
                    if not self.worker
                    else "stopped"
                    if self.worker.done()
                    else "running"
                ),
                "workerError": type(error).__name__ if error else None,
                "nextReadSeconds": max(0, round(self.next_read - time.monotonic())),
            },
        }

    async def probe(self) -> dict[str, Any]:
        if self.lock.locked():
            return self.state()
        async with self.lock:
            await self._probe()
            return self.state()

    async def _probe(self) -> None:
        if self.context:
            self.page = next(
                (p for p in self.context.pages if not p.is_closed() and self.allowed(p.url)),
                self.page,
            )
        page = self.page
        if not page or page.is_closed():
            self.status = "disconnected"
        elif not self.allowed(page.url):
            self.status = "page_unavailable"
        else:
            try:
                status = await asyncio.wait_for(self.page_status(page), timeout=3)
                self.status = status if status in MESSAGES else "page_unavailable"
            except (ChromeError, TimeoutError, OSError):
                self.status = "page_unavailable"
        if self.status == "connected":
            await self.resume_connection_waits()

    async def page_status(self, page: ChromePage) -> str:
        # Search/detail navigation can briefly render a logged-out header
        # before mounting the saved account. Observe DOM only; never reload.
        status = await page.evaluate(PROBE)
        for _ in range(4):
            if status != "waiting_login":
                break
            await asyncio.sleep(0.5)
            status = await page.evaluate(PROBE)
        return str(status)

    @staticmethod
    def waiting_for_connection(task: dict[str, Any]) -> bool:
        search = task.get("liepinSearch")
        return bool(
            search
            and task.get("source") == "liepin"
            and task["status"] == "required_action"
            and task["stage"] == "liepin"
            and not task.get("conversationDeletedAt")
            and (
                search.get("waitingFor") in CONNECTION_WAITS
                # Resume older login waits too, without relying on arbitrary
                # assistant wording or reviving user-paused/error tasks.
                or (
                    not search.get("waitingFor")
                    and task.get("message") in {MESSAGES[key] for key in CONNECTION_WAITS}
                )
            )
        )

    async def resume_connection_waits(self) -> None:
        if self.status != "connected":
            return
        async with self.jobs.db.transaction() as session:
            for task in await items(session, "task"):
                if not self.waiting_for_connection(task):
                    continue
                task["liepinSearch"].pop("waitingFor", None)
                task.update(
                    status="queued",
                    stage="liepin",
                    agentEpoch=task.get("agentEpoch", 0) + 1,
                    message="猎聘登录已确认，原任务已继续排队，保留已收集的岗位和搜索进度。",
                    updatedAt=now(),
                )
                await put(session, "task", task)
                event(session, task["id"], "task.resume", task["message"])

    async def pause_for_connection(self, task: dict[str, Any]) -> None:
        status = self.state()["status"]
        await self.settle(task, problem=MESSAGES[status], waiting_for=status)

    async def connect(self) -> dict[str, Any]:
        if not Path(self.config.chrome_path).is_file():
            raise ValueError("没有找到 Chrome，请先安装 Google Chrome 后再连接")
        async with self.lock:
            await self._probe()
            try:
                if not self.page or self.page.is_closed():
                    await self.stack.aclose()
                    self.context = await self.stack.enter_async_context(
                        launch_chrome(
                            str(self.config.data_dir / "browser" / "liepin"),
                            executable_path=self.config.chrome_path,
                            headless=self.config.browser_headless,
                        )
                    )
                    self.page = (
                        next(iter(self.context.pages), None) or await self.context.new_page()
                    )
                    await self.page.goto(HOME, timeout=15000)
                elif self.page.url == "about:blank":
                    await self.page.goto(HOME, timeout=15000)
                await self.page.bring_to_front()
                await self._probe()
                return self.state()
            except (ChromeError, TimeoutError, OSError) as exc:
                if not self.page or self.page.is_closed():
                    await self.stack.aclose()
                    self.context = self.page = None
                self.status = "page_unavailable"
                raise ValueError("猎聘窗口暂时打不开，请检查本机 Chrome 或现有猎聘窗口。") from exc

    async def disconnect(self) -> dict[str, Any]:
        async with self.lock:
            await self.stack.aclose()
            self.context = self.page = None
            self.status = "disconnected"
            return self.state()

    async def recover(self) -> None:
        async with self.jobs.db.transaction() as session:
            for task in await items(session, "task"):
                if task.get("liepinSearch") and task["status"] in {"queued", "in_progress"}:
                    task.update(
                        status="required_action",
                        stage="liepin",
                        updatedAt=now(),
                        message="服务已重启。连接猎聘后可以继续原任务。",
                    )
                    await put(session, "task", task)

    async def loop(self) -> None:
        self.worker = asyncio.current_task()
        while True:
            generation = self.jobs.db.generation
            async with self.jobs.db.read() as session:
                command = next(
                    (
                        c
                        for c in await command_items(
                            session, statuses=("queued",), types=("greet",)
                        )
                        if c.get("args", {}).get("source") == "liepin"
                    ),
                    None,
                )
            if command and time.monotonic() >= self.next_read:
                try:
                    await self.step_command(command)
                except Exception:
                    logging.getLogger("fkjob").exception("Liepin greeting deferred")
                    await self.jobs.command_result(
                        command["id"],
                        {
                            "ok": False,
                            "uncertain": True,
                            "code": "LIEPIN_SEND_UNCERTAIN",
                            "message": "猎聘发送过程被中断，请在猎聘聊天中核实后处理",
                        },
                    )
                continue
            # A finished read can publish local results immediately. Navigation is paced separately.
            async with self.jobs.db.read() as session:
                tasks = await items(session, "task")
                task = next(
                    (t for t in tasks if t.get("liepinSearch") and t["status"] == "queued"),
                    None,
                )
            if (
                task is None
                and self.page
                and not self.page.is_closed()
                and any(self.waiting_for_connection(t) for t in tasks)
            ):
                async with self.lock:
                    await self._probe()
                if self.status == "connected":
                    continue
            if task and time.monotonic() >= self.next_read:
                try:
                    await self.step(task)
                except Exception:
                    logging.getLogger("fkjob").exception("Liepin task deferred")
                    await self.settle(task, problem="猎聘读取暂时失败，检查页面后点击继续任务。")
                continue
            delay = min(5.0, max(0.1, self.next_read - time.monotonic())) if task else 5.0
            await self.jobs.db.wait_for_change(generation, timeout=delay)

    async def step_command(self, command: dict[str, Any]) -> None:
        args = command["args"]
        async with self.jobs.db.transaction() as session:
            current = await get(session, "command", command["id"])
            job = await get(session, "job", command.get("jobId", ""))
            if not current or current["status"] != "queued":
                return
            task = await get(session, "task", current["taskId"])
            if task and task["stage"] == "paused":
                return
            profile = await get(session, "meta", "profile")
            if (
                not job
                or not profile
                or job.get("archived")
                or job["status"] != "queued"
                or job["greeting"] != args.get("text")
                or job["url"] != args.get("url")
                or not job["match"].get("eligible")
                or len(job["description"].strip()) < 80
                or not model_draft_current(job, profile)
                or (task and (task["status"] == "canceled" or task.get("conversationDeletedAt")))
            ):
                current.update(
                    status="canceled",
                    result={
                        "ok": False,
                        "uncertain": False,
                        "code": "DRAFT_CHANGED",
                        "message": "岗位、任务或招呼依据已改变，已停止旧招呼发送。",
                    },
                )
                await self.jobs.save_command(session, current)
                await self.jobs.release(session, current)
                return
            current.update(status="leased", leasedAt=now())
            await self.jobs.save_command(session, current)
            command = current
        async with self.lock:
            await self._probe()
            page = self.page
            if self.status != "connected" or not page:
                await self.jobs.command_result(
                    command["id"],
                    {
                        "ok": False,
                        "uncertain": False,
                        "code": "LIEPIN_CONNECTION_REQUIRED",
                        "message": MESSAGES[self.state()["status"]],
                    },
                )
                return
            if self.detail_id(page.url) != self.detail_id(args["url"]):
                await page.goto(args["url"], timeout=15000)
            result = await page.evaluate(
                SEND_GREETING,
                {"text": args["text"], "title": args["title"], "company": args["company"]},
            )
            self.next_read = time.monotonic() + READ_INTERVAL
        await self.jobs.command_result(command["id"], result)

    async def step(self, task: dict[str, Any]) -> None:
        search = task["liepinSearch"]
        paths = liepin_paths(task)
        async with self.jobs.db.read() as session:
            jobs = await self.task_jobs(session, task)
        summary = search_summary(task)
        if (not summary["listOnly"] and any(self.pending_detail(job) for job in jobs)) or summary[
            "targetReached"
        ]:
            await self.step_detail(task)
            return
        index = search["index"]
        if index >= len(search["queries"]) or paths[str(index)]["exhausted"]:
            index = next(
                (int(key) for key, path in paths.items() if not path["exhausted"]),
                len(search["queries"]),
            )
        search["index"] = index
        if index >= len(search["queries"]):
            await self.settle(task)
            return
        page_number = paths[str(index)]["page"]
        query = search["queries"][index]
        criteria = query_criteria(task, query)
        city = LIEPIN_CITY_CODES.get(criteria.city)
        if not city:
            await self.settle(task, problem=search_city_error("liepin", criteria.city))
            return
        slug, city_code = city
        monthly, annual = salary_code(criteria), salary_code(criteria, annual=True)
        salary_label = (
            f"{criteria.salaryMin:g}K 以上"
            if criteria.salaryPolicy == "minimum"
            else f"{criteria.salaryMin:g}–{criteria.salaryMax:g}K"
        )
        path = f"/city-{slug}/zhaopin/"
        # The server-rendered page uses salary; the interactive page uses salaryCode.
        filters = {"dq": city_code, "salary": monthly, "salaryCode": annual}
        if page_number:
            filters["currentPage"] = str(page_number)
        url = "https://www.liepin.com" + path + "?" + urlencode({"key": query, **filters})
        async with self.lock:
            await self._probe()
            page = self.page
            if self.status != "connected" or not page:
                await self.pause_for_connection(task)
                return
            if not await self.start_read(
                task,
                f"正在猎聘搜索「{query}」第 {page_number + 1} 页（{criteria.city} · {salary_label}）",
            ):
                return
            try:
                if page.url != url:
                    await page.goto(url, timeout=15000)
                rows = await self.read_results(page, query, path, city_code, monthly, annual)
                pagination = await page.evaluate(PAGINATION) if rows else None
                if rows and (
                    not isinstance(pagination, dict)
                    or pagination.get("page") != page_number
                    or not isinstance(pagination.get("hasNext"), bool)
                ):
                    await self.settle(
                        task,
                        problem="猎聘列表页码或下一页状态未能核实，已保留进度。请检查原页面后继续搜索。",
                    )
                    return
            except FiltersNotApplied:
                await self.settle(
                    task,
                    problem="猎聘页面未确认所选城市和薪资，已暂停。请检查「已选条件」后继续任务。",
                )
                return
            except (ChromeError, TimeoutError, OSError):
                await self.settle(
                    task, problem="猎聘搜索页未返回可核实的结果，请查看原窗口后继续任务。"
                )
                return
            finally:
                self.next_read = time.monotonic() + READ_INTERVAL
        if rows is None:
            await self.pause_for_connection(task)
        else:
            await self.settle(task, rows=rows, pagination=pagination)

    async def start_read(self, task: dict[str, Any], message: str) -> bool:
        async with self.jobs.db.transaction() as session:
            current = await get(session, "task", task["id"])
            if (
                not current
                or current["status"] != "queued"
                or current.get("conversationDeletedAt")
                or current.get("agentEpoch") != task.get("agentEpoch")
            ):
                return False
            current.update(status="in_progress", stage="liepin", message=message, updatedAt=now())
            liepin_paths(current)
            current["liepinSearch"]["index"] = task["liepinSearch"]["index"]
            current["liepinSearch"].pop("waitingFor", None)
            await put(session, "task", current)
            event(session, task["id"], "task.searching", message)
            return True

    async def task_jobs(self, session: AsyncSession, task: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            job
            for job in await items(session, "job")
            if job["platform"] == "liepin"
            and task["id"] in job["taskIds"]
            and not job.get("archived")
        ]

    def pending_detail(self, job: dict[str, Any]) -> bool:
        return (
            job.get("detailStatus") != "unavailable"
            and len(job["description"].strip()) < 80
            and self.detail_id(job["url"]) == job["externalId"]
        )

    async def step_detail(self, task: dict[str, Any]) -> None:
        async with self.jobs.db.read() as session:
            jobs = await self.task_jobs(session, task)
        job = next((job for job in jobs if self.pending_detail(job)), None)
        if not job:
            await self.settle(task)
            return
        async with self.lock:
            await self._probe()
            page = self.page
            if self.status != "connected" or not page:
                await self.pause_for_connection(task)
                return
            title = job["title"]
            if not await self.start_read(task, f"正在猎聘读取「{title}」的职位介绍"):
                return
            external_id = job["externalId"]
            try:
                if self.detail_id(page.url) != external_id:
                    await page.goto(
                        f"https://www.liepin.com/job/{external_id}.shtml", timeout=15000
                    )
                detail = await self.read_detail(page, external_id)
            except JobUnavailable as exc:
                await self.settle(task, unavailable=(job["id"], str(exc)))
                return
            except (ChromeError, TimeoutError, OSError):
                await self.settle(
                    task,
                    problem=f"猎聘未能读取「{title}」的职位介绍，请检查原页面后继续任务。",
                )
                return
            finally:
                self.next_read = time.monotonic() + READ_INTERVAL
        if detail is None:
            await self.pause_for_connection(task)
        else:
            await self.settle(task, detail=(job["id"], detail))

    async def read_detail(self, page: ChromePage, external_id: str) -> JobInput | None:
        async with asyncio.timeout(12):
            while True:
                if not self.allowed(page.url):
                    self.status = "page_unavailable"
                    return None
                status = await self.page_status(page)
                if status in {"waiting_login", "verification_required"}:
                    self.status = status
                    return None
                if self.detail_id(page.url) != external_id:
                    raise ChromeError("Unexpected Liepin detail URL")
                result = await page.evaluate(self.adapter)
                if isinstance(result, dict):
                    unavailable = result.get("unavailable") or {}
                    if unavailable.get("externalId") == external_id and unavailable.get("reason"):
                        raise JobUnavailable(unavailable["reason"])
                    for row in result.get("jobs") or []:
                        try:
                            job = JobInput.model_validate(row)
                        except ValidationError:
                            continue
                        if (
                            job.platform == "liepin"
                            and job.externalId == self.detail_id(job.url) == external_id
                            and len(job.description.strip()) >= 80
                        ):
                            return job
                await asyncio.sleep(0.75)

    async def read_results(
        self, page: ChromePage, query: str, path: str, city: str, monthly: str, annual: str
    ) -> list[dict[str, Any]] | None:
        # Wait for the rendered list without refreshing or triggering another site request.
        filters_confirmed = False
        try:
            async with asyncio.timeout(12):
                while True:
                    if not self.allowed(page.url):
                        self.status = "page_unavailable"
                        return None
                    status = await self.page_status(page)
                    if status in {"waiting_login", "verification_required"}:
                        self.status = status
                        return None
                    url = urlparse(page.url)
                    params = parse_qs(url.query)
                    if (
                        url.path != path
                        or params.get("key") != [query]
                        or params.get("dq") != [city]
                        or ("salaryCode" in params and params["salaryCode"] != [annual])
                        or ("salary" in params and params["salary"] != [monthly])
                        or not {"salary", "salaryCode"}.intersection(params)
                    ):
                        raise FiltersNotApplied
                    page_data = await page.evaluate(
                        self.filtered_results, {"city": city, "monthly": monthly, "annual": annual}
                    )
                    filters_confirmed = isinstance(page_data, dict)
                    if filters_confirmed and (page_data.get("jobs") or page_data.get("empty")):
                        return page_data["jobs"]
                    await asyncio.sleep(0.75)
        except TimeoutError:
            if not filters_confirmed:
                raise FiltersNotApplied from None
            raise

    async def settle(
        self,
        task: dict[str, Any],
        *,
        problem: str = "",
        waiting_for: str = "",
        rows: list[dict[str, Any]] | None = None,
        pagination: dict[str, Any] | None = None,
        detail: tuple[str, JobInput] | None = None,
        unavailable: tuple[str, str] | None = None,
    ) -> None:
        async with self.jobs.db.transaction() as session:
            current = await get(session, "task", task["id"])
            if (
                not current
                or current["status"] not in {"queued", "in_progress"}
                or current.get("conversationDeletedAt")
                or current.get("agentEpoch") != task.get("agentEpoch")
            ):
                return
            if problem:
                if waiting_for:
                    current["liepinSearch"]["waitingFor"] = waiting_for
                else:
                    current["liepinSearch"].pop("waitingFor", None)
                current.update(
                    status="required_action", stage="liepin", message=problem, updatedAt=now()
                )
                await put(session, "task", current)
                event(session, task["id"], "task.browser_required", problem)
                return
            if rows is not None:
                search = current["liepinSearch"]
                paths = liepin_paths(current)
                path = paths[str(search["index"])]
                seen_ids = set(path["seenIds"])
                criteria = Criteria.model_validate(current["criteria"])
                raw_plan = current["liepinSearch"].get("plan")
                plan = SearchPlan.model_validate(raw_plan) if raw_plan else None
                groups = (
                    [(group.id, plan.criteria(group)) for group in plan.groups]
                    if plan
                    else [("", criteria)]
                )
                valid: dict[str, list[dict[str, Any]]] = {id: [] for id, _ in groups}
                existing = await items(session, "job")
                closed_ids = {
                    job["externalId"]
                    for job in existing
                    if job["platform"] == "liepin" and job.get("detailStatus") == "unavailable"
                }
                historical = (
                    {
                        job["externalId"]
                        for job in existing
                        if job["platform"] == "liepin"
                        and job["mode"] == current["mode"]
                        and current["id"] not in job["taskIds"]
                    }
                    if plan and plan.excludeSeen
                    else set()
                )
                for row in rows:
                    try:
                        job = JobInput.model_validate(row)
                    except ValidationError:
                        continue
                    data = job.model_dump()
                    if job.externalId in seen_ids:
                        continue
                    seen_ids.add(job.externalId)
                    if (
                        job.platform != "liepin"
                        or job.externalId in historical
                        or job.externalId in closed_ids
                        or self.detail_id(job.url) != job.externalId
                        or not job.city
                        or salary_range(job.salaryText) is None
                    ):
                        continue
                    for group_id, group_criteria in groups:
                        if search_filter(data, group_criteria):
                            valid[group_id].append(data)
                            break
                for group_id, group_criteria in groups:
                    if not valid[group_id]:
                        continue
                    saved = await self.jobs.ingest(
                        session,
                        current,
                        valid[group_id],
                        criteria_override=group_criteria,
                    )
                    if group_id:
                        for job_data in saved:
                            job_data.setdefault("searchGroups", {})[current["id"]] = group_id
                            await put(session, "job", job_data)
                path["seenIds"] = sorted(seen_ids)
                if not rows or (pagination and pagination.get("hasNext") is False):
                    path["exhausted"] = True
                    search["index"] = next(
                        (int(key) for key, value in paths.items() if not value["exhausted"]),
                        len(search["queries"]),
                    )
                elif pagination and pagination.get("hasNext") is True:
                    path["page"] += 1
                else:
                    current.update(
                        status="required_action",
                        stage="liepin",
                        updatedAt=now(),
                        message="已保存本页岗位，但未能核实是否还有下一页。检查页面后继续搜索。",
                    )
                    await put(session, "task", current)
                    return
            if detail:
                job_id, detail_data = detail
                saved_job = await get(session, "job", job_id)
                if (
                    saved_job
                    and current["id"] in saved_job["taskIds"]
                    and not saved_job.get("archived")
                    and self.pending_detail(saved_job)
                    and saved_job["externalId"] == detail_data.externalId
                ):
                    row = {**saved_job, "description": detail_data.description.strip()}
                    for field, value in detail_data.model_dump().items():
                        if field not in {"description", "url", "platform", "externalId"} and value:
                            row[field] = value
                    await self.jobs.ingest(
                        session, current, [row], criteria_override=job_criteria(current, row)
                    )
            if unavailable:
                job_id, reason = unavailable
                closed_job = await get(session, "job", job_id)
                if (
                    closed_job
                    and current["id"] in closed_job["taskIds"]
                    and self.pending_detail(closed_job)
                ):
                    profile = await get(session, "meta", "profile")
                    if profile:
                        closed_job.update(
                            detailStatus="unavailable",
                            detailMessage=reason,
                            activeText="暂停招聘：" + reason,
                        )
                        closed_job["match"] = rank(
                            closed_job, job_criteria(current, closed_job), profile
                        )
                        await put(session, "job", closed_job)
                        event(
                            session,
                            current["id"],
                            "job.unavailable",
                            f"{closed_job['title']}：{reason}，继续下一条。",
                        )
            jobs = await self.task_jobs(session, current)
            current["counts"]["detailed"] = sum(
                len(job["description"].strip()) >= 80 for job in jobs
            )
            current["counts"]["matched"] = sum(
                bool(job["match"]["eligible"]) and not self.pending_detail(job) for job in jobs
            )
            unavailable_count = sum(job.get("detailStatus") == "unavailable" for job in jobs)
            if unavailable_count:
                current["counts"]["unavailable"] = unavailable_count
            summary = search_summary(current)
            if (summary["listOnly"] or not any(self.pending_detail(job) for job in jobs)) and (
                summary["targetReached"] or summary["exhausted"]
            ):
                current["liepinSearch"]["detailsSettled"] = True
                await self.jobs.finish_task(session, current)
                return
            message = (
                f"已收集 {len(jobs)} 个猎聘岗位，完整 JD {current['counts']['detailed']}/{len(jobs)} 份，"
                f"符合条件 {summary['found']}/{summary['target']} 个。"
                + ("继续读取职位介绍。" if summary["pendingDetails"] else "继续搜索下一页。")
            )
            current.update(status="queued", stage="liepin", updatedAt=now(), message=message)
            await put(session, "task", current)
