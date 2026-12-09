import asyncio
import base64
import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError
from sqlalchemy import JSON, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.provider import Provider
from app.core.config import Settings
from app.domain import boss_pacing, contact_batches
from app.domain.boss_access import STOP_CODES, recovery_time, stop_message
from app.domain.chat import AgentChat
from app.domain.demo import demo_jobs
from app.domain.greeting_batches import GreetingBatches, summarize
from app.domain.greetings import (
    PROMPT_VERSION,
    GreetingSuperseded,
    draft_revision,
    fingerprint,
    greeting_ready,
    job_context,
    model_draft_current,
    refresh_template,
    report_context,
)
from app.domain.library import generation_materials, library_source_current, material_facts
from app.domain.matching import (
    classify_thread,
    greeting,
    is_recruiter_text,
    job_id,
    occupation_mismatch,
    parse_intent,
    rank,
    recipient,
)
from app.domain.profile import load_profile, sync_report_facts
from app.domain.resume import content_hash, render_template_pdf
from app.domain.resume_template import (
    BASE_NAME,
    LIBRARY_TEMPLATE_VERSION,
    TEMPLATE_VERSION,
    ResumeTemplate,
    resume_generation_current,
    resume_html,
    resume_template_current,
    rule_selection,
)
from app.domain.schemas import Criteria, JobInput, SearchPlan, SettingsInput, TaskInput
from app.domain.search import PlannedSearch, job_criteria, plan_summary
from app.domain.search_agent import SearchAgent
from app.domain.search_cache import detail_snapshot
from app.domain.search_queries import search_query
from app.domain.search_workflow import liepin_paths, result_message, search_plan
from app.domain.tailoring import job_focus
from app.infra.db import (
    Database,
    Event,
    Quota,
    Record,
    StateChange,
    account_quota_rows,
    boss_account_key,
    command_items,
    event,
    event_json,
    get,
    items,
    now,
    put,
    quota_snapshot,
    require,
    scoped_recipient,
    today,
    trace,
    uid,
)
from app.infra.projection import can_continue_search, public_record

WRITES = {"greet", "resume"}
COUNT_ONLY_LIMIT = re.compile(
    r"(?:您|你)?(?:今天|今日)已与\s*\d+\s*位\s*BOSS\s*沟通[，,。.!！\s]*", re.IGNORECASE
)
DEFAULTS = {
    "id": "settings",
    "dailyBudget": 150,
    "monitorReplies": False,
    "autoPrepareResume": True,
    "searchBatchReview": False,
    "baseUrl": "https://api.deepseek.com/v1",
    "model": "deepseek-flash",
    "encryptedKey": "",
}


class ConversationNotFound(ValueError):
    pass


class ConversationBusy(ValueError):
    pass


class BossActionRequired(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class JobService:
    def __init__(self, db: Database, settings: Settings, provider: Provider) -> None:
        self.db, self.config, self.provider = db, settings, provider
        self.greetings = GreetingBatches(self)
        self.search = PlannedSearch(self)
        self.agent = SearchAgent(self)
        self.chat = AgentChat(self)
        self.account_recheck: Callable[[], Awaitable[dict[str, Any]]] | None = None
        self._resume_locks: dict[str, asyncio.Lock] = {}
        self._quota_date = today()
        self.access_guard: dict[str, Any] | None = None
        self._boss_pacing: dict[str, Any] | None = None
        self._history_reading = False
        token_path = settings.data_dir / "bridge.token"
        if not token_path.exists():
            token_path.write_text(secrets.token_urlsafe(32))
            token_path.chmod(0o600)
        self.token = token_path.read_text().strip()
        self.bridge: dict[str, Any] = {
            "lastSeen": None,
            "connected": False,
            "tabUrl": "",
            "version": "",
            "availableQuota": None,
            "armed": False,
        }

    async def initialize(self) -> None:
        async with self.db.transaction() as s:
            guard = await get(s, "meta", "boss_access_guard")
            self.access_guard = guard if guard and guard.get("active") else None
            self._boss_pacing = await get(s, "meta", "boss_pacing")
            settings = await get(s, "meta", "settings")
            if not settings:
                await put(s, "meta", DEFAULTS)
            elif settings.get("monitorReplies"):
                settings["monitorReplies"] = False
                await put(s, "meta", settings)
            if not await get(s, "meta", "profile"):
                await put(s, "meta", load_profile(self.config.reports_dir))
            else:
                profile = await require(s, "meta", "profile")
                sync_report_facts(profile, self.config.reports_dir)
                await put(s, "meta", profile)
            # A write leased to the previous process might already have happened.
            await self.recover(s, restart=True)
            await contact_batches.recover(s)
            await self.greetings.recover(s)
            await self.chat.recover(s)
            await self.expire_contact_limit(s)
            await self.exclude_wrong_occupations(s)
            for thread in await items(s, "thread"):
                thread["messages"] = [
                    m
                    for m in thread.get("messages", [])
                    if m["role"] != "recruiter" or is_recruiter_text(m["text"])
                ]
                thread["intent"] = classify_thread(thread.get("messages", []))
                await put(s, "thread", thread)
            for resume in await items(s, "resume"):
                if resume["state"] == "rendering":
                    resume.update(state="failed", error="排版被服务重启中断，请重新生成")
                    await put(s, "resume", resume)

    async def exclude_wrong_occupations(self, s: AsyncSession) -> int:
        """Repair existing matches while retaining truthful send history."""
        excluded = 0
        tasks = {task["id"]: task for task in await items(s, "task")}
        profile = await require(s, "meta", "profile")
        commands = await command_items(s, types=("greet",), statuses=("queued",))
        affected_tasks: set[str] = set()
        for job in await items(s, "job"):
            if job["platform"] == "liepin":
                continue  # Keep explicitly imported records available even when they do not match.
            task = next((tasks[id] for id in reversed(job["taskIds"]) if id in tasks), None)
            if not task:
                continue
            criteria = job_criteria(task, job)
            reason = occupation_mismatch(job, criteria.roles)
            if not reason:
                continue
            match = rank(job, criteria, profile)
            changed = job["match"] != match
            job["match"] = match
            if all(
                occupation_mismatch(job, job_criteria(tasks[id], job).roles)
                for id in job["taskIds"]
                if id in tasks
            ):
                changed = changed or not job.get("archived")
                job["archived"] = True
            if job["status"] in {"new", "shortlisted", "queued"}:
                job["status"] = "skipped"
                changed = True
            if changed:
                await put(s, "job", job)
            for command in commands:
                if (
                    command.get("jobId") == job["id"]
                    and command["type"] == "greet"
                    and command["status"] == "queued"
                ):
                    command.update(
                        status="canceled",
                        result={
                            "ok": False,
                            "uncertain": False,
                            "code": "OCCUPATION_MISMATCH",
                            "message": reason,
                        },
                    )
                    await self.save_command(s, command)
                    await self.release(s, command)
                    changed = True
            for task_id in job["taskIds"]:
                if task_id not in tasks:
                    continue
                state = await get(s, "search_state", task_id)
                if state and (job["id"] in state["accepted"] or job["id"] in state["pending"]):
                    state["accepted"].pop(job["id"], None)
                    state["pending"].pop(job["id"], None)
                    await put(s, "search_state", state)
                    await self.search.update_progress(s, tasks[task_id], state)
                    changed = True
            if changed:
                for task_id in job["taskIds"]:
                    if task_id in tasks:
                        affected_tasks.add(task_id)
                        event(s, task_id, "job.excluded", job["title"] + "：" + reason)
                excluded += 1
        if affected_tasks:
            remaining = await items(s, "job")
            for task_id in affected_tasks:
                task = tasks[task_id]
                task["counts"]["matched"] = min(
                    task["criteria"]["budget"],
                    len(
                        {
                            recipient(job)
                            for job in remaining
                            if task_id in job["taskIds"]
                            and not job.get("archived")
                            and job["match"]["eligible"]
                        }
                    ),
                )
                if task.get("searchPlan") and task["status"] == "completed":
                    progress = task["searchProgress"]
                    task["message"] = (
                        f"已找到 {progress['found']}/{progress['target']} 个岗位；"
                        + "，".join(
                            f"{g['name']} {g['found']}/{g['target']}" for g in progress["groups"]
                        )
                    )
                    if progress["found"] < progress["target"]:
                        task["message"] += "。已剔除不符合软件研发方向的岗位，尚未补满目标。"
                await put(s, "task", task)
        return excluded

    def bridge_state(self) -> dict[str, Any]:
        state = dict(self.bridge)
        pacing = self.pacing_state()
        state["pacing"] = pacing
        heartbeat_timeout = 95.0
        # An extension deliberately leaves the tab alone during a scheduled
        # break. Keep that existing session through its next alarm; a fresh
        # account check still precedes every subsequent leased operation.
        if state.get("transport") == "extension" and state["lastSeen"] and self._boss_pacing:
            until = self._boss_pacing.get("nextAllowedAt")
            if until:
                heartbeat_timeout = max(
                    heartbeat_timeout,
                    (
                        datetime.fromisoformat(until) - datetime.fromisoformat(state["lastSeen"])
                    ).total_seconds()
                    + 60,
                )
        state["connected"] = bool(
            state["lastSeen"]
            and (
                datetime.fromisoformat(now()) - datetime.fromisoformat(state["lastSeen"])
            ).total_seconds()
            < heartbeat_timeout
        )
        if not state["connected"]:
            state["armed"] = False
            if state["lastSeen"]:
                state["message"] = "BOSS 连接已中断，请重新打开 BOSS 窗口"
        state["ready"] = state["connected"] and state.get(
            "ready", state.get("transport") != "browser"
        )
        if state["connected"] and pacing["waitSeconds"]:
            state["message"] = "BOSS 已连接；" + pacing["message"]
        if self.access_guard:
            state.update(
                connected=False,
                ready=False,
                armed=False,
                message=stop_message(self.access_guard),
                accessGuard=self.access_guard,
            )
        return state

    def pacing_state(self) -> dict[str, Any]:
        return boss_pacing.snapshot(self._boss_pacing, now(), self.config)

    async def record_pacing(self, s: AsyncSession, action: str, *, finished: bool) -> None:
        if not boss_pacing.enabled(self.config):
            return
        state = await get(s, "meta", "boss_pacing")
        self._boss_pacing = boss_pacing.window(state, action, now(), self.config, finished=finished)
        await put(s, "meta", self._boss_pacing)

    async def begin_history_read(self) -> bool:
        async with self.db.transaction() as s:
            if self.access_guard or not self.bridge_state()["ready"]:
                return False
            if self._history_reading or await command_items(s, statuses=("leased",)):
                return False
            if boss_pacing.remaining(self._boss_pacing, now()):
                return False
            await self.record_pacing(s, "messages", finished=False)
            self._history_reading = True
            return True

    async def finish_history_read(self) -> None:
        async with self.db.transaction() as s:
            await self.record_pacing(s, "messages", finished=True)
            self._history_reading = False
        self.db.notify()

    def require_boss_sending(self) -> None:
        if self.access_guard:
            raise BossActionRequired(self.access_guard["code"], stop_message(self.access_guard))
        bridge = self.bridge_state()
        if not bridge["connected"]:
            raise BossActionRequired(
                "BOSS_CONNECTION_REQUIRED", "BOSS 尚未连接，请打开 BOSS 连接设置并完成登录。"
            )
        if not bridge["ready"]:
            raise BossActionRequired(
                "BOSS_PAGE_UNAVAILABLE",
                "BOSS 已登录，但操作页面尚未就绪。请打开 BOSS 窗口恢复页面后，再点击发送。",
            )
        if not bridge["armed"]:
            message = (
                "BOSS 已连接，但发送权限未开启。请在连接设置中开启"
                "「允许发送招呼和投递简历」，再点击发送。"
                if bridge.get("transport") == "browser"
                else "BOSS 扩展已连接，但发送权限未开启。请在浏览器扩展中开启发送后，再点击发送。"
            )
            raise BossActionRequired("BOSS_SEND_PERMISSION_REQUIRED", message)

    async def record_access_guard(
        self, s: AsyncSession, code: str, message: str, meta: dict[str, Any] | None = None
    ) -> None:
        if code not in STOP_CODES:
            return
        saved = await get(s, "meta", "boss_access_guard")
        after = recovery_time(message, meta)
        if saved and saved.get("active"):
            # A stale login/captcha observation cannot erase an access restriction
            # or shorten a recovery date already reported by the platform.
            if saved["code"] == "BOSS_ACCESS_RESTRICTED" and code != saved["code"]:
                self.access_guard = saved
                return
            if saved.get("resumeAfter") and (not after or saved["resumeAfter"] > after):
                after = saved["resumeAfter"]
        guard = {
            "id": "boss_access_guard",
            "active": True,
            "code": code,
            "message": message[:500] or "BOSS 要求停止访问并完成安全检查",
            "detectedAt": (saved or {}).get("detectedAt", now())
            if saved and saved.get("active")
            else now(),
            "resumeAfter": after,
        }
        self.access_guard = guard
        self.bridge.update(connected=False, ready=False, armed=False, lastSeen=None)
        if saved != guard:
            await put(s, "meta", guard)
            event(s, "boss", "access.paused", stop_message(guard))
        # Keep unknown/confirmed outcomes intact. Only cancel writes that have
        # never been leased, so recovery cannot silently drain an old send queue.
        for cmd in await command_items(s, statuses=("queued",), types=tuple(WRITES)):
            if cmd["status"] == "queued" and cmd["args"].get("source") != "liepin":
                cmd.update(
                    status="canceled",
                    result={
                        "ok": False,
                        "uncertain": False,
                        "code": code,
                        "message": "访问保护已停止这条尚未执行的操作；岗位和草稿已保留，恢复后需重新选择发送",
                    },
                )
                await self.save_command(s, cmd)
                await self.release(s, cmd)
        await self.reconcile_tasks(s)

    async def observe_access_guard(
        self, code: str, message: str, meta: dict[str, Any] | None = None
    ) -> None:
        async with self.db.transaction() as s:
            await self.record_access_guard(s, code, message, meta)
        self.db.notify()

    async def clear_access_guard(self) -> None:
        """Called only after an explicit user check observes an authenticated page."""
        async with self.db.transaction() as s:
            saved = await get(s, "meta", "boss_access_guard")
            if saved and saved.get("active"):
                await put(s, "meta", {**saved, "active": False, "verifiedAt": now()})
                event(s, "boss", "access.checked", "手动检测已通过；任务与发送权限需手动恢复")
            self.access_guard = None
            self.bridge.update(armed=False, ready=False, lastSeen=None)
        self.db.notify()

    async def wait_for_browser(self, s: AsyncSession, task: dict[str, Any]) -> bool:
        bridge = self.bridge_state()
        if bridge["ready"]:
            return False
        stage = "browser" if bridge["connected"] else "connect"
        reason = bridge.get("message") or "请连接 BOSS 并确认页面可正常打开"
        message = (
            reason if self.access_guard else f"岗位读取已暂停：{reason}。页面恢复后点击继续任务。"
        )
        if (task["status"], task["stage"], task["message"]) != ("required_action", stage, message):
            task.update(status="required_action", stage=stage, message=message, updatedAt=now())
            await put(s, "task", task)
            event(s, task["id"], "task.browser_required", message)
        return True

    async def reconcile_tasks(self, s: AsyncSession) -> None:
        for task in await items(s, "task"):
            if (
                task["mode"] != "live"
                or task.get("conversationDeletedAt")
                or task.get("source") == "liepin"
            ):
                continue
            waiting = task["status"] == "required_action" and task["stage"] in {
                "browser",
                "connect",
            }
            if waiting and self.bridge_state()["ready"]:
                message = "BOSS 页面已恢复，点击「继续任务」从原进度继续读取岗位。"
                if task["message"] != message:
                    task.update(stage="browser", message=message, updatedAt=now())
                    await put(s, "task", task)
                    event(s, task["id"], "task.browser_ready", message)
            elif waiting or task["status"] in {"queued", "in_progress"}:
                await self.wait_for_browser(s, task)

    async def refresh_browser_tasks(self) -> None:
        async with self.db.transaction() as s:
            await self.reconcile_tasks(s)
        self.db.notify()

    async def profile(self) -> dict[str, Any]:
        async with self.db.read() as s:
            return await require(s, "meta", "profile")

    async def settings(self, private: bool = False) -> dict[str, Any]:
        async with self.db.read() as s:
            row = await require(s, "meta", "settings")
        return row if private else self.public_settings(row)

    @staticmethod
    def public_settings(row: dict[str, Any]) -> dict[str, Any]:
        return {
            **{k: v for k, v in row.items() if k not in {"encryptedKey", "id"}},
            "hasApiKey": bool(row.get("encryptedKey")),
        }

    async def save_settings(self, value: SettingsInput) -> dict[str, Any]:
        url = urlparse(value.baseUrl)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("模型地址格式错误")
        async with self.db.transaction() as s:
            row = await require(s, "meta", "settings")
            changed_host = url.hostname != urlparse(row["baseUrl"]).hostname
            row.update(value.model_dump(exclude={"apiKey"}))
            row["monitorReplies"] = False
            if value.apiKey is not None:
                row["encryptedKey"] = self.provider.encrypt(value.apiKey)
            elif changed_host:
                row["encryptedKey"] = ""
            await put(s, "meta", row)
            if not row.get("searchBatchReview", False):
                from app.domain.search_review import continue_without_review

                await continue_without_review(self, s)
            return self.public_settings(row)

    async def quota(self, s: AsyncSession) -> dict[str, Any]:
        quota = await quota_snapshot(s, today())
        platform = self.bridge_state()["availableQuota"]
        if platform is not None and self.bridge_state()["connected"]:
            # Platform remaining already accounts for sent messages; only subtract outstanding reservations.
            quota["remaining"] = min(quota["remaining"], max(0, platform - quota["reserved"]))
        return quota

    async def observe_communication_quota(self, value: dict[str, Any]) -> None:
        if not value.get("accountId") or value.get("day") != today():
            return
        used, remaining = value.get("used"), value.get("remaining")
        if used is None and remaining is None:
            return
        if any(
            type(n) is not int or not 0 <= n <= 10000 for n in (used, remaining) if n is not None
        ):
            return
        key = self.account_key(value["accountId"])
        async with self.db.transaction() as s:
            if key != await boss_account_key(s):
                return
            previous = await get(s, "meta", "boss_quota:" + key)
            evidence = {
                "accountKey": key,
                "day": value["day"],
                "used": used,
                "remaining": remaining,
                "message": str(value.get("message", ""))[:500],
            }
            if (
                previous
                and previous.get("active")
                and all(previous.get(k) == v for k, v in evidence.items() if k != "message")
            ):
                return  # The same still-open notice must not reset the local-send anchor.
            rows = await account_quota_rows(s)
            observation = {
                **evidence,
                "id": "boss_quota",
                "active": True,
                "observedAt": now(),
                "localUsedAtObservation": sum(q.status in {"used", "uncertain"} for q in rows),
                "localCommandsAtObservation": [
                    q.command_id for q in rows if q.status in {"used", "uncertain"}
                ],
            }
            await put(s, "meta", {**observation, "id": "boss_quota:" + key})
            await put(s, "meta", observation)
            if remaining == 0:
                await self.record_contact_limit(
                    s, observation["message"] or "BOSS 提示今日剩余沟通次数为 0"
                )

    @staticmethod
    def account_key(account_id: str) -> str:
        return hashlib.sha256(("boss:" + account_id).encode()).hexdigest()[:32]

    async def observe_boss_account(self, account_id: str) -> bool:
        """A verified site user id, never a nickname or rotating login token."""
        if not account_id:
            return False
        key = self.account_key(account_id)
        async with self.db.transaction() as s:
            previous = await boss_account_key(s)
            if previous == key:
                return False
            legacy = await get(s, "meta", "boss_contact_limit")
            if legacy and legacy.get("active") and not legacy.get("accountKey"):
                await put(s, "meta", {**legacy, "id": "boss_contact_limit:legacy"})
            await put(s, "meta", {"id": "boss_account", "key": key, "updatedAt": now()})
            s.info["quota_changed"] = True
            quota = await get(s, "meta", "boss_quota:" + key)
            await put(
                s,
                "meta",
                {
                    **(quota or {}),
                    "id": "boss_quota",
                    "accountKey": key,
                    "active": bool(quota and quota.get("active") and quota.get("day") == today()),
                },
            )
            saved = await get(s, "meta", "boss_contact_limit:" + key)
            await put(
                s,
                "meta",
                {
                    **(saved or {}),
                    "id": "boss_contact_limit",
                    "accountKey": key,
                    "active": bool(saved and saved.get("active") and saved.get("day") == today()),
                },
            )
            # Old queues must not start using the newly authenticated account.
            for cmd in await command_items(s, statuses=("queued",), types=tuple(WRITES)):
                if cmd["status"] == "queued" and cmd["args"].get("source") != "liepin":
                    cmd.update(
                        status="canceled",
                        result={
                            "ok": False,
                            "uncertain": False,
                            "code": "BOSS_ACCOUNT_CHANGED",
                            "message": "BOSS 账号已切换，已停止旧账号尚未执行的发送；请重新选择联系",
                        },
                    )
                    await self.save_command(s, cmd)
                    await self.release(s, cmd)
            event(
                s,
                "boss",
                "account.changed",
                "已核实当前 BOSS 账号，沟通上限与今日用量已按账号重新加载",
            )
        self.bridge["availableQuota"] = None
        return True

    async def contact_limit(self, s: AsyncSession) -> dict[str, Any] | None:
        limit = await get(s, "meta", "boss_contact_limit")
        return (
            limit
            if (
                limit
                and limit.get("active")
                and limit.get("day") == today()
                and limit.get("accountKey", "") == await boss_account_key(s)
            )
            else None
        )

    async def expire_contact_limit(self, s: AsyncSession) -> None:
        quota = await get(s, "meta", "boss_quota")
        if quota and quota.get("active") and quota.get("day") != today():
            await put(s, "meta", {**quota, "active": False})
        records = await s.scalars(
            select(Record).where(
                Record.kind == "meta", Record.id.startswith("boss_contact_limit", autoescape=True)
            )
        )
        for record in records.all():
            limit = record.data
            if limit.get("active") and (
                limit["day"] != today()
                or COUNT_ONLY_LIMIT.fullmatch(limit.get("message", "").strip())
            ):
                # Older adapters persisted plain count reminders as day-long blocks.
                # Preserve the evidence and send history, but do not requeue any sends.
                await put(s, "meta", {**limit, "active": False})

    async def record_contact_limit(
        self, s: AsyncSession, message: str, account_key: str | None = None
    ) -> None:
        if COUNT_ONLY_LIMIT.fullmatch(message.strip()):
            return
        current = await boss_account_key(s)
        key = current if account_key is None else account_key
        saved = await get(s, "meta", "boss_contact_limit:" + (key or "legacy"))
        if saved and saved.get("active") and saved.get("day") == today():
            return
        reset = datetime.fromisoformat(now()).replace(hour=0, minute=0, second=0, microsecond=0)
        limit = {
            "id": "boss_contact_limit",
            "accountKey": key,
            "active": True,
            "day": today(),
            "code": "BOSS_CONTACT_LIMIT",
            "message": message[:500] or "BOSS 提示今日沟通已达上限，请明天再试",
            "detectedAt": now(),
            "resetAt": (reset + timedelta(days=1)).isoformat(),
        }
        await put(s, "meta", {**limit, "id": "boss_contact_limit:" + (key or "legacy")})
        if key != current:
            return  # A late result from the previous account must not block the new account.
        await put(s, "meta", limit)
        # Unexecuted greetings can be selected again tomorrow. Do not leave
        # a live queue that could resume sending without a fresh user action.
        for cmd in await command_items(s, statuses=("queued",), types=("greet",)):
            if cmd["status"] == "queued" and cmd["args"].get("source") != "liepin":
                cmd.update(
                    status="failed",
                    result={
                        "ok": False,
                        "uncertain": False,
                        "code": "BOSS_CONTACT_LIMIT",
                        "message": "BOSS 今日沟通已达上限，已停止这条尚未执行的招呼；岗位和草稿已保留，明天可重新选择联系",
                    },
                )
                await self.save_command(s, cmd)
                await self.release(s, cmd)
                event(s, cmd["taskId"], "contact.limit_reached", cmd["result"]["message"])
        event(s, "boss", "contact.limit_reached", message[:500])

    async def observe_contact_limit(
        self, message: str, day: str | None = None, account_id: str | None = None
    ) -> None:
        if day and day != today():
            return  # A dialog left open overnight is yesterday's evidence.
        async with self.db.transaction() as s:
            key = self.account_key(account_id) if account_id else None
            if key is not None and key != await boss_account_key(s):
                return  # Stale tab belonging to a different account.
            await self.record_contact_limit(s, message)

    async def dashboard(self, mode: str) -> dict[str, Any]:
        async with self.db.read() as s:
            conversations = [
                c
                for c in await items(s, "conversation")
                if c["mode"] == mode and not c.get("deletedAt")
            ]
            jobs = [j for j in await items(s, "job") if j["mode"] == mode and not j.get("archived")]
            job_ids = {j["id"] for j in jobs}
            jobs.sort(key=lambda j: -j["match"].get("score", 0))
            tasks = [
                t
                for t in await items(s, "task")
                if t["mode"] == mode and not t.get("conversationDeletedAt")
            ]
            for task in tasks:
                task.update(public_record("task", task) or {})
            task_ids = {t["id"] for t in tasks}
            events = (await s.scalars(select(Event).order_by(Event.seq.desc()).limit(80))).all()
            # The preview/download endpoints fetch document bodies on demand.
            # Remove them in SQLite so a list request does not deserialize large documents.
            resumes = (
                list(
                    await s.scalars(
                        select(
                            func.json_remove(Record.data, "$.html", "$.content", type_=JSON)
                        ).where(
                            Record.kind == "resume", Record.data["jobId"].as_string().in_(job_ids)
                        )
                    )
                )
                if job_ids
                else []
            )
            return {
                "syncCursor": await s.scalar(select(func.max(StateChange.seq))) or 0,
                "eventCursor": events[0].seq if events else 0,
                "conversations": sorted(
                    conversations,
                    key=lambda c: c.get("updatedAt", c["createdAt"]),
                    reverse=True,
                ),
                "profile": await require(s, "meta", "profile"),
                "settings": self.public_settings(await require(s, "meta", "settings")),
                "bridge": self.bridge_state(),
                "tasks": sorted(tasks, key=lambda t: t["createdAt"], reverse=True),
                "jobs": jobs,
                "greetingBatches": sorted(
                    [
                        b
                        for b in await items(s, "greeting_batch")
                        if b["mode"] == mode and b["taskId"] in task_ids
                    ],
                    key=lambda b: b["createdAt"],
                    reverse=True,
                ),
                "contactBatches": sorted(
                    [
                        contact_batches.public(b)
                        for b in await items(s, "contact_batch")
                        if b["mode"] == mode and b["taskId"] in task_ids
                    ],
                    key=lambda b: b["createdAt"],
                    reverse=True,
                ),
                "threads": [t for t in await items(s, "thread") if t["jobId"] in job_ids],
                "replyMonitor": await get(s, "meta", "reply_monitor") if mode == "live" else None,
                "resumes": sorted(resumes, key=lambda r: r["createdAt"], reverse=True),
                "events": [event_json(e) for e in reversed(events)],
                "quota": await self.quota(s),
                "contactLimit": await self.contact_limit(s),
                "stats": {
                    "jobs": len(jobs),
                    "matched": sum(j["match"].get("eligible", False) for j in jobs),
                    "contacted": sum(
                        j["status"] in {"contacted", "replied", "resume_ready", "submitted"}
                        for j in jobs
                    ),
                    "replies": sum(
                        j["status"] in {"replied", "resume_ready", "submitted"} for j in jobs
                    ),
                },
            }

    async def save_command(self, s: AsyncSession, cmd: dict[str, Any]) -> None:
        await put(s, "command", cmd)
        await contact_batches.update_command(s, cmd)
        if cmd["type"] == "messages":
            previous = await get(s, "meta", "reply_monitor") or {}
            result = cmd.get("result") or {}
            meta = result.get("meta") or {}
            await put(
                s,
                "meta",
                {
                    "id": "reply_monitor",
                    "commandId": cmd["id"],
                    "status": cmd["status"],
                    "createdAt": cmd["createdAt"],
                    "updatedAt": now(),
                    "message": result.get("message")
                    or (
                        "正在读取 BOSS 聊天记录"
                        if cmd["status"] == "leased"
                        else "等待浏览器检查回复"
                    ),
                    "total": len(cmd["args"].get("jobs", [])),
                    "checked": meta.get("checked", 0),
                    "skipped": meta.get("skipped", []),
                    "lastCompletedAt": now()
                    if cmd["status"] == "completed"
                    else previous.get("lastCompletedAt"),
                },
            )

    async def command(
        self, s: AsyncSession, type: str, task: str, args: dict[str, Any], job: str | None = None
    ) -> dict[str, Any]:
        cmd = {
            "id": uid("cmd"),
            "accountKey": "" if args.get("source") == "liepin" else await boss_account_key(s),
            "taskId": task,
            "jobId": job,
            "type": type,
            "args": args,
            "status": "queued",
            "createdAt": now(),
        }
        await self.save_command(s, cmd)
        return cmd

    async def conversation(self, id: str) -> dict[str, Any]:
        async with self.db.read() as s:
            conversation = await self._conversation(s, id)
            tasks = [t for t in await items(s, "task") if t.get("conversationId", t["id"]) == id]
            for task in tasks:
                task.update(public_record("task", task) or {})
            messages = [m for m in await items(s, "message") if m["conversationId"] == id]
            return {
                **conversation,
                "syncCursor": await s.scalar(select(func.max(StateChange.seq))) or 0,
                "tasks": sorted(tasks, key=lambda t: t["createdAt"]),
                "messages": sorted(messages, key=lambda m: m["at"]),
            }

    async def rename_conversation(self, id: str, title: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            conversation = await self._conversation(s, id)
            conversation.update(title=title, updatedAt=now())
            await put(s, "conversation", conversation)
            event(s, id, "conversation.renamed", "对话标题已更新")
            return conversation

    async def search_conversations(
        self, mode: str, query: str = "", limit: int = 30
    ) -> list[dict[str, Any]]:
        """Search visible conversation metadata and message text in one snapshot."""
        needle = " ".join(query.split()).casefold()
        async with self.db.read() as s:
            conversations = [
                c
                for c in await items(s, "conversation")
                if c.get("mode") == mode and not c.get("deletedAt")
            ]
            tasks = await items(s, "task")
            messages = await items(s, "message")
        task_by_conversation: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            task_by_conversation.setdefault(task.get("conversationId", task["id"]), []).append(task)
        message_by_conversation: dict[str, list[dict[str, Any]]] = {}
        for message in messages:
            message_by_conversation.setdefault(message["conversationId"], []).append(message)

        results: list[dict[str, Any]] = []
        for conversation in conversations:
            cid = conversation["id"]
            related_tasks = task_by_conversation.get(cid, [])
            title = conversation.get("title") or next(
                (t["prompt"] for t in related_tasks if t.get("prompt")), "求职会话"
            )
            texts = [title]
            texts.extend(t.get("prompt", "") for t in related_tasks)
            texts.extend(m.get("text", "") for m in message_by_conversation.get(cid, []))
            normalized = [" ".join(text.split()) for text in texts]
            matched = next(
                (text for text in normalized if needle and needle in text.casefold()), ""
            )
            if needle and not matched:
                continue
            snippet = matched or next((text for text in normalized if text), title)
            if len(snippet) > 180:
                folded_hit = snippet.casefold().find(needle) if needle else 0
                offset = 0
                hit = 0
                # casefold can expand characters (e.g. ß), so keep original text offsets.
                for hit in range(len(snippet)):
                    if offset >= folded_hit:
                        break
                    offset += len(snippet[hit].casefold())
                start = max(0, hit - 30)
                end = min(len(snippet), start + 180)
                snippet = (
                    ("…" if start else "")
                    + snippet[start:end].strip()
                    + ("…" if end < len(snippet) else "")
                )
            title_match = bool(needle and needle in normalized[0].casefold())
            results.append(
                {
                    "id": cid,
                    "title": title,
                    "mode": conversation["mode"],
                    "createdAt": conversation.get("createdAt"),
                    "updatedAt": conversation.get("updatedAt", conversation.get("createdAt")),
                    "snippet": snippet,
                    "titleMatch": title_match,
                }
            )
        results.sort(key=lambda result: result.get("updatedAt") or "", reverse=True)
        # Stable sorting preserves recency within title and message hits.
        results.sort(key=lambda result: not result["titleMatch"])
        return results[:limit]

    async def _conversation(self, s: AsyncSession, id: str) -> dict[str, Any]:
        row = await get(s, "conversation", id)
        if not row or row.get("deletedAt"):
            raise ConversationNotFound("对话不存在或已删除")
        return row

    async def delete_conversation(self, id: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            conversation = await get(s, "conversation", id)
            if not conversation:
                raise ConversationNotFound("对话不存在或已删除")
            tasks = [t for t in await items(s, "task") if t.get("conversationId", t["id"]) == id]
            task_ids = {t["id"] for t in tasks}
            if conversation.get("deletedAt"):
                return {"ok": True, "taskIds": sorted(task_ids)}
            commands = [c for task_id in task_ids for c in await command_items(s, task_id=task_id)]
            if any(c["status"] == "leased" and c["type"] in WRITES for c in commands):
                raise ConversationBusy("此对话有正在发送的操作，请等待本次操作结束后再删除")
            deleted_at = now()
            conversation["deletedAt"] = deleted_at
            await put(s, "conversation", conversation)
            await s.execute(
                delete(Record).where(
                    Record.kind == "message",
                    Record.data["conversationId"].as_string() == id,
                )
            )
            for task in tasks:
                task["conversationDeletedAt"] = deleted_at
                if task["status"] not in {"completed", "canceled"}:
                    task.update(
                        status="canceled",
                        stage="canceled",
                        message="对话已删除，任务已取消",
                        updatedAt=deleted_at,
                    )
                await put(s, "task", task)
            for cmd in commands:
                if cmd["status"] in {"queued", "leased"}:
                    cmd.update(status="canceled", result={"message": "对话已删除，操作已取消"})
                    await self.save_command(s, cmd)
                    await self.release(s, cmd)
            for job in await items(s, "job"):
                if not task_ids.intersection(job["taskIds"]):
                    continue
                remaining = [tid for tid in job["taskIds"] if tid not in task_ids]
                if remaining:
                    job["taskIds"] = remaining
                else:
                    # Preserve contact history and quota so rediscovery cannot
                    # send a duplicate greeting after deleting a conversation.
                    job["archived"] = True
                await put(s, "job", job)
            event(s, id, "conversation.deleted", "对话已删除，未完成任务已取消")
            return {"ok": True, "taskIds": sorted(task_ids)}

    async def create_task(
        self,
        value: TaskInput,
        *,
        chat_turn: str | None = None,
        source: str = "boss",
        replace_search_id: str | None = None,
    ) -> dict[str, Any]:
        source = value.connector or source
        from app.domain.scheduling import scheduled_time

        scheduled_at = scheduled_time(value.scheduledAt) if value.scheduledAt else None
        if scheduled_at and value.mode != "live":
            raise ValueError("演示模式不支持定时搜索")
        previous = None
        previous_plan = None
        if value.conversationId:
            history = await self.conversation(value.conversationId)
            if history["mode"] != value.mode:
                raise ValueError("演示与真实求职使用独立会话")
            platform_tasks = [
                task for task in history["tasks"] if task.get("source", "boss") == source
            ]
            if platform_tasks:
                latest = platform_tasks[-1]
                previous = Criteria.model_validate(latest["criteria"])
                previous_plan = latest.get("searchPlan") or latest.get("liepinSearch", {}).get(
                    "plan"
                )
        criteria = value.criteria
        plan: SearchPlan | None = None
        parser = "rules"
        settings = await self.settings(True)
        if criteria is None and value.mode == "live":
            if not settings.get("encryptedKey"):
                raise ValueError("请先在设置中配置模型，真实求职需要模型理解需求并生成搜索计划")
            try:
                context = (
                    "已有搜索计划："
                    + (
                        SearchPlan.model_validate(previous_plan).model_dump_json()
                        if previous_plan
                        else previous.model_dump_json()
                    )
                    + "\n本轮调整："
                    if previous
                    else ""
                )
                plan = await self.provider.intent(settings, context + value.prompt, source)
                criteria = plan.criteria()
                parser = "model"
            except (ValueError, ValidationError):
                raise
            except Exception as exc:
                raise ValueError(
                    "模型需求解析失败，未启动采集，请重试或检查模型设置：" + type(exc).__name__
                ) from exc
        if criteria is None:
            # Offline fixtures and explicit API criteria keep their deterministic path.
            criteria = parse_intent(value.prompt, previous)
        task: dict[str, Any] = {
            "id": uid("run"),
            "prompt": value.prompt,
            "mode": value.mode,
            "criteria": criteria.model_dump(),
            "status": "queued",
            "stage": "parse",
            "message": "已解析筛选条件",
            "createdAt": now(),
            "updatedAt": now(),
            "counts": {"collected": 0, "detailed": 0, "matched": 0},
            "parser": parser,
        }
        if source == "liepin":
            searches = (
                list(
                    dict.fromkeys(
                        (search_query(query, plan.city, group), group.id)
                        for group in plan.groups
                        for query in group.queries
                    )
                )
                if plan
                else []
            )
            task.update(
                source="liepin",
                liepinSearch={
                    "queries": [query for query, _ in searches]
                    if plan
                    else list(dict.fromkeys(criteria.roles)),
                    "index": 0,
                    **(
                        {
                            "groupIds": [group_id for _, group_id in searches],
                            "plan": plan.model_dump(),
                        }
                        if plan
                        else {}
                    ),
                },
                stage="liepin",
                message="猎聘搜索已排队",
            )
            liepin_paths(task)
        elif plan:
            task["searchPlan"] = plan.model_dump()
            task["agentRuntime"] = "langgraph"
            task["agentEpoch"] = 0
        task["conversationId"] = value.conversationId or task["id"]
        async with self.db.transaction() as s:
            if chat_turn:
                accepted = await require(s, "chat_turn", chat_turn)
                task.update(turnId=chat_turn, createdAt=accepted["createdAt"])
            if replace_search_id:
                previous_task = await require(s, "task", replace_search_id)
                if (
                    previous_task.get("conversationId") != task["conversationId"]
                    or previous_task["mode"] != task["mode"]
                    or previous_task.get("source", "boss") != source
                ):
                    raise ValueError("只能更改当前对话和平台的搜索")
                if previous_task["status"] in {"queued", "in_progress", "required_action"}:
                    previous_task.update(
                        status="required_action",
                        stage="paused",
                        message="按你的要求改搜，原搜索已暂停，结果已保留。",
                        agentEpoch=previous_task.get("agentEpoch", 0) + 1,
                        updatedAt=now(),
                    )
                    await put(s, "task", previous_task)
                    for cmd in await command_items(
                        s,
                        task_id=replace_search_id,
                        types=("search", "detail"),
                        statuses=("queued",),
                    ):
                        cmd["status"] = "canceled"
                        await self.save_command(s, cmd)
                    event(s, replace_search_id, "search.user_switched", previous_task["message"])
            await put(s, "task", task)
            event(s, task["id"], "task.created", "求职任务已创建")
            # Task is the run; prompt and results retain a conversation/message boundary.
            conversation = (
                await self._conversation(s, value.conversationId)
                if value.conversationId
                else {
                    "id": task["conversationId"],
                    "title": value.prompt[:60],
                    "mode": value.mode,
                    "createdAt": now(),
                }
            )
            if not chat_turn:
                conversation["connector"] = source
            conversation["updatedAt"] = now()
            await put(s, "conversation", conversation)
            if not chat_turn:
                await put(
                    s,
                    "message",
                    {
                        "id": uid("msg"),
                        "conversationId": task["conversationId"],
                        "runId": task["id"],
                        "role": "user",
                        "text": value.prompt,
                        "at": now(),
                    },
                )
            if plan:
                event(s, task["id"], "task.planned", plan_summary(plan))
            if scheduled_at:
                task.update(
                    status="required_action",
                    stage="scheduled",
                    scheduledAt=scheduled_at,
                    message=f"定时搜索已保存，将于 {scheduled_at}（北京时间）自动启动。",
                )
                if task.get("searchPlan"):
                    await self.search.initialize(s, task)
                await put(s, "task", task)
                event(s, task["id"], "task.scheduled", task["message"])
            elif value.mode == "demo":
                await self.ingest(s, task, demo_jobs(task["id"]))
                await self.finish_task(s, task)
            elif source != "liepin":
                await self.start_search(s, task)
            if chat_turn:
                await self.chat.complete_search(s, chat_turn, task)
            return task

    async def start_search(self, s: AsyncSession, task: dict[str, Any]) -> None:
        if task.get("searchPlan"):
            await self.search.initialize(s, task)
        if await self.wait_for_browser(s, task):
            return
        task.update(status="queued", stage="search", message="搜索已排队，等待浏览器开始读取岗位")
        if self.agent.managed(task):
            task.update(stage="agent", message="Agent已排队，准备选择首批搜索")
            task["updatedAt"] = now()
            await put(s, "task", task)
            return
        if task.get("searchPlan"):
            await self.search.schedule(s, task)
            task["updatedAt"] = now()
            await put(s, "task", task)
            return
        for role in task["criteria"]["roles"]:
            await self.command(
                s,
                "search",
                task["id"],
                {
                    "query": role,
                    "city": task["criteria"]["city"],
                    "maxJobs": task["criteria"]["budget"],
                    "maxPages": 20,
                },
            )
        task["updatedAt"] = now()
        await put(s, "task", task)

    async def ingest(
        self,
        s: AsyncSession,
        task: dict[str, Any],
        rows: list[dict[str, Any]],
        limit: int | None = None,
        criteria_override: Criteria | None = None,
    ) -> list[dict[str, Any]]:
        profile = await require(s, "meta", "profile")
        criteria = criteria_override or Criteria.model_validate(task["criteria"])
        result = []
        known = {
            j["id"]
            for j in await items(s, "job")
            if task["id"] in j["taskIds"] and not j.get("archived")
        }
        for raw in rows:
            try:
                data = JobInput.model_validate(
                    {k: raw[k] for k in JobInput.model_fields if k in raw}
                ).model_dump()
            except (ValidationError, TypeError):
                event(s, task["id"], "job.skipped", "忽略未能核实岗位名称或公司的列表项")
                continue
            id = job_id(data["platform"], data["externalId"], task["mode"])
            if limit is not None and id not in known and len(known) >= limit:
                continue
            known.add(id)
            existing = await get(s, "job", id)
            prior_ids = (
                (existing or {}).get("taskIds", []) if not (existing or {}).get("archived") else []
            )
            job = {
                **data,
                "id": id,
                "mode": task["mode"],
                "fetchedAt": now(),
                "taskIds": list(dict.fromkeys(prior_ids + [task["id"]])),
                "status": (existing or {}).get("status", "new"),
            }
            if existing:
                if existing.get("searchGroups"):
                    job["searchGroups"] = existing["searchGroups"]
                for field in ["description", "recruiterId", "recruiter", "salaryText", "city"]:
                    if not job[field]:
                        job[field] = existing[field]
                if len(existing["description"]) >= 80 > len(job["description"]):
                    job["description"] = existing["description"]
            job["match"] = rank(job, criteria, profile)
            job["greeting"] = existing["greeting"] if existing else greeting(job, profile)
            job["greetingMeta"] = (existing or {}).get("greetingMeta", {"method": "rules"})
            if task["mode"] == "live" and job["platform"] == "boss" and job["url"]:
                parsed = urlparse(job["url"])
                if parsed.scheme != "https" or parsed.hostname not in {
                    "www.zhipin.com",
                    "zhipin.com",
                }:
                    raise ValueError("BOSS 岗位链接必须来自 zhipin.com HTTPS 页面")
            await put(s, "job", job)
            result.append(job)
        task["counts"]["collected"] = len(
            [
                j
                for j in await items(s, "job")
                if task["id"] in j["taskIds"] and not j.get("archived")
            ]
        )
        await put(s, "task", task)
        return result

    async def search_plan(
        self, task_id: str, command: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        async with self.db.transaction() as s:
            task = await require(s, "task", task_id)
            if task.get("searchPlan") and command:
                return await self.search.read_plan(s, task, command)
            jobs = [j for j in await items(s, "job") if task_id in j["taskIds"]]
            return {
                "maxJobs": max(0, task["criteria"]["budget"] - len(jobs)),
                "excludeIds": [j["externalId"] for j in jobs],
            }

    async def search_progress(self, command_id: str, progress: dict[str, Any]) -> bool:
        async with self.db.transaction() as s:
            command = await require(s, "command", command_id)
            task = await require(s, "task", command["taskId"])
            if (
                command["status"] != "leased"
                or task["status"] not in {"queued", "in_progress"}
                or task.get("conversationDeletedAt")
            ):
                return False
            command["leasedAt"] = now()
            rows = progress.get("data") or []
            attempt_id = command.get("attemptId")
            trace_step = int(command.get("traceStep", 0))
            for receipt in progress.get("steps") or []:
                if receipt.get("seq", 0) > trace_step:
                    trace(
                        s,
                        task["id"],
                        "search.page_step",
                        receipt,
                        command_id=command_id,
                        attempt_id=attempt_id,
                    )
                    trace_step = max(trace_step, receipt["seq"])
            command["traceStep"] = trace_step
            diagnostic = {
                key: progress.get(key)
                for key in (
                    "loads",
                    "collected",
                    "uniqueObserved",
                    "recognizedCards",
                    "unreadableCards",
                    "successfulLoads",
                    "failedLoads",
                    "cursor",
                    "stopReason",
                )
            }
            if diagnostic != command.get("lastReadProgress"):
                trace(
                    s,
                    task["id"],
                    "search.progress",
                    {**diagnostic, "data": rows, "observedData": progress.get("observedData")},
                    command_id=command_id,
                    attempt_id=attempt_id,
                )
                command["lastReadProgress"] = diagnostic
            if task.get("searchPlan"):
                await self.search.save_cursor(s, command, progress)
            collected_changed = progress.get("collected") != command.get("progressCount")
            observed_changed = progress.get("uniqueObserved") != command.get(
                "progressObservedCount"
            )
            recognized_changed = progress.get("recognizedCards") != command.get(
                "progressRecognizedCount"
            )
            if collected_changed or observed_changed or recognized_changed:
                if task.get("searchPlan"):
                    await self.search.ingest(
                        s,
                        task,
                        command,
                        rows,
                        observation_rows=progress.get("observedData") or rows,
                    )
                else:
                    await self.ingest(s, task, rows, limit=task["criteria"]["budget"])
                command["progressCount"] = progress.get("collected", 0)
                command["progressObservedCount"] = progress.get("uniqueObserved")
                command["progressRecognizedCount"] = progress.get("recognizedCards")
                task.update(
                    status="in_progress",
                    stage="search",
                    message=(
                        f"正在收集岗位（{task['counts']['collected']}/{task['criteria']['budget']}），"
                        + self.search_verification_message(task)
                    ),
                    updatedAt=now(),
                )
                await put(s, "task", task)
                event(s, task["id"], "task.collection_progress", task["message"])
            await self.save_command(s, command)
            return True

    async def finish_task(self, s: AsyncSession, task: dict[str, Any]) -> None:
        jobs = [
            j for j in await items(s, "job") if task["id"] in j["taskIds"] and not j.get("archived")
        ]
        list_only = search_plan(task).get("listOnly", False)
        candidates = (
            []
            if list_only
            else sorted(
                [j for j in jobs if j["match"]["eligible"]], key=lambda j: -j["match"]["score"]
            )
        )
        seen = set()
        count = 0
        liepin_import = task.get("source") == "liepin"
        for job in candidates:
            key = job["id"] if job["platform"] == "liepin" else recipient(job)
            if key in seen or (not liepin_import and count >= task["criteria"]["budget"]):
                continue
            seen.add(key)
            count += 1
            if job["status"] == "new":
                job["status"] = "shortlisted"
                await put(s, "job", job)
        task.update(
            status="completed",
            stage="done",
            message=f"已收集 {len(jobs)} 个岗位，选出 {count} 位匹配招聘方",
            updatedAt=now(),
            counts={
                "collected": len(jobs),
                "detailed": 0
                if list_only
                else sum(len(j["description"].strip()) >= 80 for j in jobs),
                "matched": count,
            },
        )
        if liepin_import:
            unavailable = sum(j.get("detailStatus") == "unavailable" for j in jobs)
            if unavailable:
                task["counts"]["unavailable"] = unavailable
            task["message"] = result_message(task)
        if task.get("searchPlan") and not liepin_import:
            progress = task["searchProgress"]
            label = "列表初筛" if list_only else "已找到"
            task["message"] = (
                f"{label} {progress['found']}/{progress['target']} 个岗位；"
                + "，".join(f"{g['name']} {g['found']}/{g['target']}" for g in progress["groups"])
            )
            if list_only:
                task["message"] += "。本任务未核实完整 JD，也未发送招呼。"
            if progress["found"] < progress["target"]:
                search_state = await get(s, "search_state", task["id"])
                queries = [
                    query
                    for group in (search_state or {}).get("queries", {}).values()
                    for query in group
                ]
                task["message"] += (
                    "。本次关键词的结果已读完，符合条件的岗位未收齐。"
                    if queries and all(query.get("exhausted") for query in queries)
                    else "。本次搜索未收齐，尚未确认当前关键词的结果已读完。"
                )
        elif (
            not liepin_import and task["mode"] == "live" and len(jobs) < task["criteria"]["budget"]
        ):
            commands = await command_items(s, task_id=task["id"], types=("search",))
            reasons = {
                ((c.get("result") or {}).get("meta") or {}).get("stopReason") for c in commands
            }
            if "no_more_results" in reasons:
                task["message"] += (
                    f"；当前搜索结果已读完，未达到目标 {task['criteria']['budget']} 个"
                )
            elif "loading_stalled" in reasons:
                task["message"] += f"；页面未继续加载，尚未达到目标 {task['criteria']['budget']} 个"
            elif "load_limit" in reasons:
                task["message"] += "；本轮已到加载上限，尚未收齐目标数量"
        if (
            task.get("agentConclusion")
            and task.get("searchProgress", {}).get("found", 0) < task["criteria"]["budget"]
        ):
            task["message"] += " Agent说明：" + task["agentConclusion"]
        await put(s, "task", task)
        event(s, task["id"], "task.completed", task["message"])
        if (
            task["mode"] == "live"
            and candidates
            and (await require(s, "meta", "settings")).get("encryptedKey")
            and any(
                j["status"] in {"new", "shortlisted"} and not j.get("archived") for j in candidates
            )
        ):
            await self.greetings.enqueue(s, task)
        if task.get("turnId"):
            # The conversational agent owns this turn's answer. Search progress
            # is already represented by the task and its UI card.
            return
        await put(
            s,
            "message",
            {
                "id": uid("msg"),
                "conversationId": task.get("conversationId", task["id"]),
                "runId": task["id"],
                "role": "assistant",
                "text": task["message"],
                "at": now(),
            },
        )

    async def task_action(self, id: str, action: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            task = await require(s, "task", id)
            if task.get("conversationDeletedAt"):
                raise ConversationNotFound("对话已删除，不能继续原任务")
            if action == "resume" and task["stage"] == "scheduled":
                return task
            if (
                action == "resume"
                and task.get("scheduledAt")
                and not task.get("scheduleTriggeredAt")
            ):
                task.update(
                    status="required_action",
                    stage="scheduled",
                    message=f"定时搜索已恢复，将于 {task['scheduledAt']}（北京时间）启动；已过时则尽快执行。",
                    updatedAt=now(),
                )
                await put(s, "task", task)
                event(s, id, "task.schedule_resumed", task["message"])
                return task
            if action == "resume" and (task.get("searchReview") or {}).get("status") == "pending":
                return task
            resumable_search = action == "resume" and can_continue_search(task)
            if task["status"] == "canceled" or (
                task["status"] == "completed" and not resumable_search
            ):
                return task
            task["agentEpoch"] = task.get("agentEpoch", 0) + 1
            if action in {"pause", "cancel"}:
                task.update(
                    status="canceled" if action == "cancel" else "required_action",
                    stage="canceled" if action == "cancel" else "paused",
                    message="任务已取消"
                    if action == "cancel"
                    else "任务已暂停；正在执行的动作完成后停止",
                    updatedAt=now(),
                )
                for cmd in await command_items(s, task_id=id, statuses=("queued",)):
                    cmd["status"] = "canceled"
                    await self.save_command(s, cmd)
                    await self.release(s, cmd)
            elif action == "resume" and task.get("liepinSearch"):
                task["liepinSearch"].pop("waitingFor", None)
                paths = liepin_paths(task)
                task["liepinSearch"]["index"] = next(
                    (int(key) for key, path in paths.items() if not path["exhausted"]),
                    len(task["liepinSearch"]["queries"]),
                )
                task.update(
                    status="queued",
                    stage="liepin",
                    message="猎聘搜索已继续排队：保留原进度，先补全职位介绍，再继续收集符合条件的岗位。",
                    updatedAt=now(),
                )
            elif action == "resume" and not await self.wait_for_browser(s, task):
                if task.get("searchPlan"):
                    await self.search.resume_stalled(s, task)
                reads = await command_items(s, task_id=id, types=("search", "detail"))
                if not reads:
                    await self.start_search(s, task)
                for cmd in await command_items(s, task_id=id, statuses=("failed", "canceled")):
                    if cmd["type"] not in WRITES and not cmd["args"].get("searchSuperseded"):
                        await self.search.repair_retry(s, task, cmd)
                        if cmd["args"].get("searchSuperseded"):
                            continue
                        if cmd["type"] == "search" and cmd["status"] == "failed":
                            # A valid list can still be open at the previous scroll position.
                            result = cmd.get("result") or {}
                            if result.get("code") in {"PAGE_NOT_ACTIVE", "READ_PAUSED"}:
                                cmd["args"].pop("restoreSearchPage", None)
                            else:
                                cmd["args"]["restoreSearchPage"] = True
                        cmd["status"] = "queued"
                        await self.save_command(s, cmd)
                task.update(
                    status="queued",
                    stage="search",
                    message="读取已排队，等待浏览器执行",
                    updatedAt=now(),
                )
                await put(s, "task", task)
                if task.get("searchPlan"):
                    await self.search.recover_cached_ai_titles(s, task)
                await self.advance(s, task)
            await put(s, "task", task)
            event(s, id, "task." + action, task["message"])
            return task

    async def resume_task(self, id: str) -> dict[str, Any]:
        """Idempotently resume a search after checking the managed BOSS identity."""
        lock = self._resume_locks.setdefault(id, asyncio.Lock())
        async with lock:
            async with self.db.read() as s:
                task = await require(s, "task", id)
            if task["status"] in {"queued", "in_progress"}:
                return task
            if task["status"] == "canceled":
                return task
            if task["status"] == "completed" and not can_continue_search(task):
                return task

            if task.get("scheduledAt") and not task.get("scheduleTriggeredAt"):
                return await self.task_action(id, "resume")

            if task.get("liepinSearch"):
                return await self.task_action(id, "resume")

            if task["mode"] == "live" and self.access_guard:
                return await self.task_action(id, "resume")
            if (
                task["mode"] == "live"
                and self.bridge_state().get("transport") == "browser"
                and self.account_recheck
            ):
                await self.account_recheck()

            bridge = self.bridge_state()
            if task["mode"] == "live" and not bridge["ready"]:
                return await self.task_action(id, "resume")

            # Each explicit resume permits one attempt. A failed read pauses
            # again; historical failures must not permanently lock the task.
            async with self.db.transaction() as s:
                current = await require(s, "task", id)
                current.pop("readResumeAttempts", None)
                await put(s, "task", current)
            return await self.task_action(id, "resume")

    async def advance(self, s: AsyncSession, task: dict[str, Any]) -> None:
        jobs = [
            j for j in await items(s, "job") if task["id"] in j["taskIds"] and not j.get("archived")
        ]
        if not (task.get("searchPlan") or {}).get("listOnly"):
            task["counts"]["detailed"] = sum(len(j["description"]) >= 80 for j in jobs)
        await put(s, "task", task)
        cmds = await command_items(
            s,
            task_id=task["id"],
            types=("search", "detail", "messages"),
            statuses=("failed", "queued", "leased"),
        )
        failed = next((c for c in cmds if c["status"] == "failed"), None)
        active = task["status"] in {"queued", "in_progress"}
        if failed and (active or task["stage"] in {"browser", "connect"}):
            result = failed.get("result") or {}
            reason = result.get("message") or "未能读取岗位页面，请查看 BOSS 操作窗口"
            task.update(
                status="required_action",
                stage="inspect",
                message=f"读取已暂停：{reason}。处理后点击继续，系统不会自动重试。",
                updatedAt=now(),
            )
            task["readError"] = {
                "commandId": failed["id"],
                "attemptId": failed.get("attemptId"),
                "code": result.get("code"),
                "message": reason,
                "stage": (result.get("meta") or {}).get("stage"),
                "validationErrors": (result.get("meta") or {}).get("validationErrors", []),
            }
            await put(s, "task", task)
            event(s, task["id"], "task.read_paused", task["message"])
            return
        if not active:
            return
        if await self.wait_for_browser(s, task):
            return
        path = None
        if task.get("searchPlan"):
            state = await require(s, "search_state", task["id"])
            if state.get("aiTitleRecoveryPending") and not any(
                c["status"] == "leased" or c["type"] == "detail" for c in cmds
            ):
                await self.search.recover_cached_ai_titles(s, task)
                state = await require(s, "search_state", task["id"])
                cmds = await command_items(
                    s,
                    task_id=task["id"],
                    types=("search", "detail", "messages"),
                    statuses=("queued", "leased"),
                )
            path = self.search.active_path(state)
            if len(state["accepted"]) >= task["searchProgress"]["target"] and not any(
                c["status"] == "leased" for c in cmds
            ):
                for cmd in cmds:
                    if cmd["type"] == "search":
                        cmd["status"] = "canceled"
                        cmd["args"]["searchSuperseded"] = True
                        await self.save_command(s, cmd)
                cmds = [cmd for cmd in cmds if cmd["type"] != "search"]
        if any(c["status"] in {"queued", "leased"} for c in cmds):
            running = next((c for c in cmds if c["status"] == "leased"), None)
            pending = running or next(
                (c for c in cmds if c["type"] == "detail" and c["args"].get("recoveredListing")),
                cmds[0],
            )
            detail = pending["type"] == "detail"
            if detail:
                message = (
                    f"正在读取完整 JD（{task['counts']['detailed']}/{len(jobs)}），随后排名"
                    if running
                    else f"完整 JD 读取已排队（{task['counts']['detailed']}/{len(jobs)}）"
                )
            elif running:
                message = (
                    f"正在收集岗位（{task['counts']['collected']}/{task['criteria']['budget']}），"
                    + self.search_verification_message(task)
                )
            else:
                message = "搜索已排队，等待浏览器开始读取岗位"
            task.update(
                status="in_progress" if running else "queued",
                stage="detail" if detail else "search",
                message=message,
                updatedAt=now(),
            )
            await put(s, "task", task)
            return
        if (
            path
            and path.get("deferred")
            and len(state["accepted"]) < task["searchProgress"]["target"]
        ):
            batch = path.get("lastBatch", {})
            loads = batch.get("failedLoads", 0)
            unchanged = f"（{loads} 次加载没有新卡片）" if loads else ""
            task.update(
                status="required_action",
                stage="inspect",
                message=(
                    f"「{path['query']}」列表加载停滞{unchanged}，尚未读完。"
                    "可检查页面后继续，或告诉我改搜哪个岗位。"
                ),
                updatedAt=now(),
            )
            await put(s, "task", task)
            event(s, task["id"], "task.read_paused", task["message"])
            return
        if self.agent.managed(task):
            task.update(
                stage="agent",
                status="in_progress",
                message="本批读取完成，Agent正在评估结果并选择下一步",
                updatedAt=now(),
            )
            await put(s, "task", task)
            return
        if task.get("searchPlan") and await self.search.schedule(s, task):
            await self.advance(s, task)
            return
        if await command_items(s, task_id=task["id"], types=("search", "detail", "messages")):
            await self.finish_task(s, task)

    @staticmethod
    def search_verification_message(task: dict[str, Any]) -> str:
        if (task.get("searchPlan") or {}).get("listOnly"):
            return "仅列表初筛，完整 JD 未核实"
        return "完成后逐条读取完整 JD 并排名"

    async def import_liepin_jobs(self, rows: list[JobInput]) -> dict[str, Any]:
        jobs: dict[str, JobInput] = {}
        for row in rows:
            try:
                url = urlparse(row.url)
            except ValueError:
                raise ValueError("猎聘职位链接格式无效") from None
            match = re.fullmatch(r"/job/([0-9]{1,30})\.shtml", url.path)
            if (
                row.platform != "liepin"
                or not match
                or url.scheme != "https"
                or url.netloc.lower() not in {"liepin.com", "www.liepin.com"}
            ):
                raise ValueError("猎聘职位链接必须是 liepin.com 的 HTTPS 职位详情页")
            if not row.title.strip() or not row.company.strip():
                raise ValueError("猎聘职位必须有岗位名称和公司")
            external_id = match[1]
            previous = jobs.get(external_id)
            if previous and len(previous.description) >= len(row.description):
                continue
            jobs[external_id] = row.model_copy(
                update={
                    "externalId": external_id,
                    "url": f"https://www.liepin.com/job/{external_id}.shtml",
                }
            )
        return await self.import_jobs(list(jobs.values()), None, liepin=True)

    async def import_jobs(
        self, rows: list[JobInput], task_id: str | None, *, liepin: bool = False
    ) -> dict[str, Any]:
        async with self.db.transaction() as s:
            task = (
                await require(s, "task", task_id)
                if task_id
                else {
                    "id": uid("run"),
                    "prompt": "手动导入岗位",
                    "mode": "live",
                    "criteria": Criteria().model_dump(),
                    "status": "in_progress",
                    "stage": "import",
                    "message": "导入岗位",
                    "createdAt": now(),
                    "updatedAt": now(),
                    "counts": {"collected": 0, "detailed": 0, "matched": 0},
                    "parser": "rules",
                }
            )
            if task["mode"] != "live" or task["status"] == "canceled":
                raise ValueError("只能导入真实任务")
            if task.get("conversationDeletedAt"):
                raise ConversationNotFound("对话已删除，不能导入原任务")
            if liepin:
                criteria = Criteria(
                    roles=["前端工程师", "全栈工程师", "AI应用", "Agent", "智能体", "大模型应用"],
                    salaryMin=25,
                    salaryMax=40,
                )
                task.update(
                    source="liepin",
                    prompt="导入猎聘岗位",
                    conversationId=task["id"],
                    criteria=criteria.model_dump(),
                )
                await put(
                    s,
                    "conversation",
                    {
                        "id": task["id"],
                        "title": task["prompt"],
                        "mode": "live",
                        "createdAt": task["createdAt"],
                        "updatedAt": task["updatedAt"],
                    },
                )
            await put(s, "task", task)
            result = await self.ingest(s, task, [r.model_dump() for r in rows])
            await self.finish_task(s, task)
            return {"imported": len(result), "task": task}

    async def patch_job(self, id: str, patch: dict[str, Any]) -> dict[str, Any]:
        async with self.db.transaction() as s:
            job = await require(s, "job", id)
            if job["status"] in {"queued", "uncertain"}:
                raise ValueError("岗位仍有待执行或待核实的操作")
            job.update({k: v for k, v in patch.items() if v is not None})
            if patch.get("greeting") is not None:
                job["greetingMeta"] = {
                    "method": "manual",
                    "factIds": job.get("greetingMeta", {}).get("factIds", job["match"]["factIds"]),
                    "updatedAt": now(),
                }
            await put(s, "job", job)
            return job

    async def generate_greeting(
        self, id: str, expected_revision: str | None = None, batch_id: str | None = None
    ) -> dict[str, Any]:
        async with self.db.transaction() as s:
            job = await require(s, "job", id)
            profile = await require(s, "meta", "profile")
            documents = await items(s, "library_document")
            use_library = bool(documents) or job["mode"] == "live"
            if not use_library:
                sync_report_facts(profile, self.config.reports_dir)
                await put(s, "meta", profile)
            settings = await require(s, "meta", "settings")
            if batch_id:
                batch = await require(s, "greeting_batch", batch_id)
                if batch["status"] not in {"queued", "in_progress"}:
                    raise GreetingSuperseded("批量生成已停止")
        if expected_revision and draft_revision(job) != expected_revision:
            raise GreetingSuperseded("招呼或岗位已有新修改，已保留现有内容")
        if job["status"] not in {"new", "shortlisted", "skipped"} or job.get("archived"):
            raise ValueError("只能为尚未联系的岗位生成招呼")
        if len(job["description"].strip()) < 80:
            raise ValueError("请先读取完整岗位 JD，再生成招呼")
        if not settings.get("encryptedKey"):
            raise ValueError("请先在设置中配置模型；当前招呼仍是规则模板")
        if use_library:
            reports = generation_materials(documents, profile, job)
            if not reports:
                raise ValueError("请先在资料库导入简历或项目资料，再生成招呼")
            facts = material_facts(reports)
        else:
            reports = report_context(self.config.reports_dir, job, profile["facts"])
            if not reports:
                raise ValueError("没有可用的个人项目报告，请检查报告目录及已确认经历")
            supported = {id for report in reports for id in report["factIds"]}
            facts = [
                f
                for f in profile["facts"]
                if f["id"] in supported
                and f["status"] == "confirmed"
                and not f["text"].startswith("参与")
            ]
        result = await self.provider.greeting(settings, job, facts, reports)
        sources = [r for r in reports if r["id"] in result.sourceIds]
        fact_hashes = (
            {}
            if use_library
            else {f["id"]: fingerprint(f) for f in facts if f["id"] in result.factIds}
        )
        async with self.db.transaction() as s:
            current = await require(s, "job", id)
            current_profile = await require(s, "meta", "profile")
            if batch_id:
                batch = await require(s, "greeting_batch", batch_id)
                task = await require(s, "task", batch["taskId"])
                if (
                    batch["status"] not in {"queued", "in_progress"}
                    or task.get("conversationDeletedAt")
                    or task["status"] == "canceled"
                ):
                    raise GreetingSuperseded("批量生成已停止或任务已取消")
            if (
                current["status"] not in {"new", "shortlisted", "skipped"}
                or current.get("archived")
                or job_context(current) != job_context(job)
                or current["greeting"] != job["greeting"]
                or current.get("greetingMeta") != job.get("greetingMeta")
            ):
                raise GreetingSuperseded("岗位或招呼在生成期间已改变，未覆盖现有内容，请重试")
            current_hashes = {
                f["id"]: fingerprint(f)
                for f in current_profile["facts"]
                if f["status"] == "confirmed" and f["id"] in fact_hashes
            }
            if (
                current_hashes != fact_hashes
                or (
                    use_library
                    and current_profile.get("libraryRevision") != profile.get("libraryRevision")
                )
                or not all(library_source_current(r) for r in sources)
            ):
                raise ValueError("经历或报告在生成期间已改变，未保存旧版本招呼，请重试")
            current["greeting"] = result.text
            current["greetingMeta"] = {
                "method": "model",
                "promptVersion": PROMPT_VERSION,
                "batchId": batch_id,
                "model": settings["model"],
                "generatedAt": now(),
                "factIds": [] if use_library else list(dict.fromkeys(result.factIds)),
                "factHashes": fact_hashes,
                "jdHash": fingerprint(job_context(job)),
                "positioning": job_focus(job),
                "sources": sources,
            }
            if use_library:
                current["greetingMeta"]["libraryRevision"] = profile.get("libraryRevision")
            await put(s, "job", current)
            if batch_id:
                row = next(r for r in batch["items"] if r["jobId"] == id)
                row.update(status="completed", message="")
                summarize(batch)
                if not batch["counts"]["pending"] and not batch["counts"]["active"]:
                    batch["status"] = "completed"
                await put(s, "greeting_batch", batch)
            event(s, current["taskIds"][-1], "greeting.generated", "已结合 JD 与资料生成招呼草稿")
            return current

    async def analyze(self, id: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            job = await require(s, "job", id)
            profile = await require(s, "meta", "profile")
            settings = await require(s, "meta", "settings")
            documents = await items(s, "library_document")
        use_library = bool(documents) or job["mode"] == "live"
        materials = generation_materials(documents, profile, job) if use_library else []
        if use_library and not materials:
            raise ValueError("请先在资料库导入简历或项目资料，再分析岗位")
        facts = (
            material_facts(materials)
            if use_library
            else [f for f in profile["facts"] if f["status"] == "confirmed"]
        )
        result = await self.provider.analyze(settings, job, facts)
        sources = [row for row in materials if row["factIds"][0] in result.factIds]
        async with self.db.transaction() as s:
            current = await require(s, "job", id)
            current_profile = await require(s, "meta", "profile")
            if use_library:
                if (
                    current_profile.get("libraryRevision") != profile.get("libraryRevision")
                    or not all(library_source_current(row) for row in sources)
                    or job_context(current) != job_context(job)
                ):
                    raise ValueError("岗位或资料库在分析期间发生改变，请重试")
            elif set(result.factIds) - {
                f["id"] for f in current_profile["facts"] if f["status"] == "confirmed"
            }:
                raise ValueError("经历状态在分析期间发生改变，请重试")
            current["match"] = {
                **current["match"],
                "reasons": result.reasons,
                "gaps": list(dict.fromkeys(current["match"]["gaps"] + result.gaps)),
                "factIds": [] if use_library else result.factIds,
                "method": "model",
            }
            if use_library:
                current["match"]["sources"] = sources
            await put(s, "job", current)
            event(s, "model", "match.analyzed", "已生成岗位解释；硬筛选条件与分数保留规则结果")
            return current

    async def release(self, s: AsyncSession, cmd: dict[str, Any]) -> None:
        q = await s.scalar(select(Quota).where(Quota.command_id == cmd["id"]))
        if q and q.status == "reserved":
            q.status = "released"
        if cmd.get("jobId"):
            job = await require(s, "job", cmd["jobId"])
            if job["status"] == "queued":
                job["status"] = "shortlisted"
                await put(s, "job", job)

    async def contact(self, ids: list[str], task_id: str | None = None) -> dict[str, Any]:
        async with self.db.transaction() as s:
            jobs = [await require(s, "job", id) for id in dict.fromkeys(ids)]
            if task_id:
                context = await require(s, "task", task_id)
                if context.get("conversationDeletedAt") or any(
                    task_id not in j["taskIds"] for j in jobs
                ):
                    raise ValueError("发送岗位必须属于当前求职任务")
            modes = {j["mode"] for j in jobs}
            if len(modes) != 1:
                raise ValueError("演示岗位与真实岗位不能混合操作")
            mode = jobs[0]["mode"]
            if mode == "live" and any(j["platform"] == "liepin" for j in jobs):
                if any(j["platform"] != "liepin" for j in jobs):
                    raise ValueError("不同平台的岗位请分别发送招呼")
                return await self._contact_liepin(s, jobs, task_id)
            if mode == "live" and any(
                j["status"] in {"new", "shortlisted"}
                and j["match"]["eligible"]
                and not greeting_ready(j)
                for j in jobs
            ):
                raise ValueError("请先根据 JD 与项目报告生成招呼，或保存招呼内容，再联系招聘方")
            profile = await require(s, "meta", "profile")
            if any(not model_draft_current(job, profile) for job in jobs):
                raise ValueError("招呼所依据的 JD、经历或报告已改变，请重新生成招呼")
            if mode == "live":
                self.require_boss_sending()
                if limit := await self.contact_limit(s):
                    raise BossActionRequired("BOSS_CONTACT_LIMIT", limit["message"])
            quota = await self.quota(s)
            remaining = quota["remaining"]
            seen = {
                recipient(j): j
                for j in await items(s, "job")
                if j["mode"] == mode
                and j["status"]
                in {"queued", "contacted", "replied", "resume_ready", "submitted", "uncertain"}
            }
            accepted = []
            skipped = []
            batch_id = uid("contact")
            batch_items = []
            for job in jobs:
                item = contact_batches.receipt(job)
                batch_items.append(item)
                reason = ""
                message = ""
                if job.get("archived"):
                    reason, message = "archived", "岗位已归档，不再联系"
                task = await get(s, "task", task_id or job["taskIds"][-1])
                mismatch = occupation_mismatch(
                    job, job_criteria(task, job).roles if task else Criteria().roles
                )
                if not reason:
                    if task and (task["status"] == "canceled" or task["stage"] == "paused"):
                        reason, message = "task_stopped", "所属任务已暂停或取消，本次未发送"
                    elif task and (task.get("searchPlan") or {}).get("listOnly"):
                        reason, message = "ineligible", "这个任务仅初筛了列表，完整 JD 未核实"
                    elif mismatch or not job["match"]["eligible"]:
                        reason = "ineligible"
                        message = (
                            mismatch
                            or "；".join(job["match"].get("gaps", []))
                            or "岗位不符合筛选条件"
                        )
                    elif job["status"] not in {"new", "shortlisted"}:
                        reason = "job_" + job["status"]
                        state = {
                            "queued": "招呼已排队",
                            "uncertain": "上次沟通结果仍待核实",
                            "contacted": "已确认联系",
                            "replied": "招聘方已回复",
                            "resume_ready": "已联系并准备了简历",
                            "submitted": "已投递简历",
                            "skipped": "此前已排除",
                        }.get(job["status"], "已有处理记录")
                        message = state + "，本次未重复发送"
                    elif recipient(job) in seen:
                        other = seen[recipient(job)]
                        reason, message = contact_batches.duplicate_reason(
                            other, same_batch=other["id"] in accepted
                        )
                    elif mode == "live" and remaining <= 0:
                        reason, message = (
                            "quota_exhausted",
                            "当前账号今日可用沟通额度不足，本次未发送",
                        )
                    elif mode == "live" and (job["platform"] != "boss" or not job["url"]):
                        reason, message = "missing_boss_url", "缺少可用的 BOSS 岗位链接，本次未发送"
                if reason:
                    item.update(reasonCode=reason, message=message)
                    skipped.append(job["id"])
                    continue
                seen[recipient(job)] = job
                if mode == "demo":
                    job["status"] = "contacted"
                    item.update(status="completed", message="演示操作，未向 BOSS 发送")
                else:
                    cmd = await self.command(
                        s,
                        "greet",
                        task_id or job["taskIds"][-1],
                        {
                            "url": job["url"],
                            "title": job["title"],
                            "company": job["company"],
                            "text": job["greeting"],
                            "factIds": job.get("greetingMeta", {}).get(
                                "factIds", job["match"]["factIds"]
                            ),
                        },
                        job["id"],
                    )
                    q = await s.scalar(
                        select(Quota).where(
                            Quota.day == today(),
                            Quota.recipient
                            == scoped_recipient(await boss_account_key(s), recipient(job)),
                        )
                    )
                    if q and q.status != "released":
                        skipped.append(job["id"])
                        item.update(
                            reasonCode="recipient_reserved",
                            message="当前账号今天已为这位招聘方发送或预留沟通额度，本次未重复发送",
                        )
                        cmd["status"] = "canceled"
                        await self.save_command(s, cmd)
                        continue
                    if q:
                        q.status = "reserved"
                        q.command_id = cmd["id"]
                    else:
                        s.add(
                            Quota(
                                id=uid("quota"),
                                day=today(),
                                recipient=scoped_recipient(
                                    await boss_account_key(s), recipient(job)
                                ),
                                command_id=cmd["id"],
                                status="reserved",
                            )
                        )
                    job["status"] = "queued"
                    cmd["contactBatchId"] = batch_id
                    await self.save_command(s, cmd)
                    item.update(contact_batches.receipt(job, cmd))
                    remaining -= 1
                await put(s, "job", job)
                accepted.append(job["id"])
                event(
                    s,
                    job["taskIds"][-1],
                    "contact.simulated" if mode == "demo" else "contact.queued",
                    job["company"] + " · " + job["title"],
                )
            # One receipt per explicit user request; retries remain separate batches.
            batch = {
                "id": batch_id,
                "taskId": task_id or jobs[0]["taskIds"][-1],
                "mode": mode,
                "platform": "boss",
                "accountKey": await boss_account_key(s) if mode == "live" else "",
                "source": "request",
                "createdAt": now(),
                "items": batch_items,
            }
            contact_batches.summarize(batch)
            await put(s, "contact_batch", batch)
            return {
                "accepted": accepted,
                "skipped": skipped,
                "simulated": mode == "demo",
                "batch": contact_batches.public(batch),
            }

    async def contact_liepin(self, job_id: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            job = await require(s, "job", job_id)
            if job["platform"] != "liepin" or job["mode"] != "live":
                raise ValueError("一键发送仅适用于真实猎聘岗位")
            return await self._contact_liepin(s, [job], strict=True)

    async def _contact_liepin(
        self,
        s: AsyncSession,
        jobs: list[dict[str, Any]],
        task_id: str | None = None,
        *,
        strict: bool = False,
    ) -> dict[str, Any]:
        profile = await require(s, "meta", "profile")
        prior_ids = {
            cmd.get("jobId")
            for cmd in await command_items(s, types=("greet",))
            if cmd["status"] in {"queued", "leased", "completed", "uncertain"}
        }
        batch_id = uid("contact")
        accepted, skipped, receipts = [], [], []
        for job in jobs:
            context_id = task_id or job["taskIds"][-1]
            task = await get(s, "task", context_id)
            mismatch = occupation_mismatch(
                job, job_criteria(task, job).roles if task else Criteria().roles
            )
            reason, message = "", ""
            if job["id"] in prior_ids or job["status"] not in {"new", "shortlisted"}:
                reason, message = (
                    "already_processed",
                    "此岗位已有招呼发送或待核实记录，避免重复发送",
                )
            elif job.get("archived"):
                reason, message = "archived", "岗位已归档，不再发送"
            elif task and (
                task.get("conversationDeletedAt")
                or task["status"] == "canceled"
                or task["stage"] == "paused"
            ):
                reason, message = "task_stopped", "所属任务已暂停、取消或删除，本次未发送"
            elif len(job["description"].strip()) < 80 or (
                task and search_plan(task).get("listOnly")
            ):
                reason, message = "missing_detail", "请先读取完整 JD，再发送招呼"
            elif mismatch or not job["match"].get("eligible"):
                reason, message = "ineligible", mismatch or "此岗位尚未通过匹配条件，不能发送招呼"
            elif not greeting_ready(job):
                reason, message = "missing_greeting", "请先生成或保存招呼内容"
            elif not model_draft_current(job, profile):
                reason, message = (
                    "stale_greeting",
                    "招呼所依据的 JD、经历或报告已改变，请重新生成招呼",
                )
            receipt = contact_batches.receipt(job)
            receipts.append(receipt)
            if reason:
                if strict:
                    raise ValueError(message)
                receipt.update(reasonCode=reason, message=message)
                skipped.append(job["id"])
                continue
            command = await self.command(
                s,
                "greet",
                context_id,
                {
                    "source": "liepin",
                    "url": job["url"],
                    "title": job["title"],
                    "company": job["company"],
                    "text": job["greeting"],
                },
                job["id"],
            )
            command["contactBatchId"] = batch_id
            job["status"] = "queued"
            receipt.update(contact_batches.receipt(job, command))
            await self.save_command(s, command)
            await put(s, "job", job)
            accepted.append(job["id"])
            event(s, context_id, "contact.queued", job["company"] + " · " + job["title"])
        batch = {
            "id": batch_id,
            "taskId": task_id or jobs[0]["taskIds"][-1],
            "mode": "live",
            "platform": "liepin",
            "source": "request",
            "createdAt": now(),
            "items": receipts,
        }
        contact_batches.summarize(batch)
        await put(s, "contact_batch", batch)
        return {"accepted": accepted, "skipped": skipped, "simulated": False, "batch": batch}

    async def ingest_thread(
        self, s: AsyncSession, job: dict[str, Any], messages: list[dict[str, Any]]
    ) -> bool:
        id = "thread_" + job["id"]
        thread = await get(s, "thread", id)
        thread = thread or {
            "id": id,
            "jobId": job["id"],
            "mode": job["mode"],
            "recruiter": job["recruiter"],
            "company": job["company"],
            "title": job["title"],
            "messages": [],
            "intent": "unknown",
            "suggestedReply": "",
            "updatedAt": now(),
            "unread": False,
        }
        known = {m["id"] for m in thread["messages"]}
        fresh = []
        for msg in messages:
            if msg.get("role") not in {"recruiter", "candidate"} or not isinstance(
                msg.get("text"), str
            ):
                continue
            if msg["role"] == "recruiter" and not is_recruiter_text(msg["text"]):
                continue
            mid = str(
                msg.get("id") or hashlib.sha256((msg["role"] + msg["text"]).encode()).hexdigest()
            )
            if mid not in known:
                known.add(mid)
                fresh.append(
                    {
                        "id": mid,
                        "role": msg["role"],
                        "text": msg["text"][:15000],
                        "at": str(msg.get("at") or now()),
                    }
                )
        thread["messages"] = thread["messages"] + fresh
        thread["checkedAt"] = now()
        incoming = [m for m in fresh if m["role"] == "recruiter"]
        if incoming:
            # Classify consecutive HR messages together: a trailing “谢谢” must not
            # hide a resume request or rejection in the same response.
            thread.update(intent=classify_thread(thread["messages"]), unread=True, updatedAt=now())
            thread["suggestedReply"] = (
                "您好，我可以提供一份结合岗位方向整理的项目简历，期待进一步沟通。"
                if thread["intent"] == "resume_request"
                else "请结合实际情况回复招聘方；到岗、薪资和面试时间需要本人确认。"
            )
            job["status"] = "replied"
            await put(s, "job", job)
            event(
                s, job["taskIds"][-1], "reply.received", job["company"] + " · " + thread["intent"]
            )
        await put(s, "thread", thread)
        settings = await require(s, "meta", "settings")
        return bool(
            incoming and thread["intent"] == "resume_request" and settings["autoPrepareResume"]
        )

    async def demo_reply(self, id: str) -> bool:
        async with self.db.transaction() as s:
            job = await require(s, "job", id)
            if job["mode"] != "demo" or job["status"] not in {
                "contacted",
                "replied",
                "resume_ready",
            }:
                raise ValueError("请先模拟联系该演示岗位")
            return await self.ingest_thread(
                s,
                job,
                [
                    {
                        "id": "demo-request-" + id,
                        "role": "recruiter",
                        "text": "您好，项目经历和我们的方向比较接近，方便发一份详细简历看看吗？",
                        "at": now(),
                    }
                ],
            )

    async def prepare_resume(self, id: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            job = await require(s, "job", id)
            if job.get("archived"):
                raise ConversationNotFound("岗位所属对话已删除，请重新搜索岗位")
            profile = await require(s, "meta", "profile")
            settings = await require(s, "meta", "settings")
            documents = await items(s, "library_document")
            use_library = bool(documents) or job["mode"] == "live"
            use_model = bool(settings.get("encryptedKey"))
            if use_library and not use_model:
                raise ValueError("请先在设置中配置模型，再根据 JD 和资料库生成简历")
            if use_model and len(job["description"].strip()) < 80:
                raise ValueError("请先读取完整岗位 JD，再生成简历")
            materials = generation_materials(documents, profile, job) if use_library else []
            if use_library and not materials:
                raise ValueError("请先在资料库导入简历或项目资料，再生成简历")
            template = None if use_library else ResumeTemplate.load(self.config.reports_dir)
            version = TEMPLATE_VERSION if template else LIBRARY_TEMPLATE_VERSION
            template_name = BASE_NAME if template else "资料库"
            identity_hash = fingerprint(
                {k: v for k, v in profile.items() if k not in {"facts", "libraryRevision"}}
            )
            input_hash = fingerprint(
                [
                    version,
                    job_context(job),
                    identity_hash if template else profile.get("libraryRevision"),
                    template.sources if template else materials,
                    [settings["baseUrl"], settings["model"]] if use_model else "rules",
                ]
            )
            existing = next(
                (
                    r
                    for r in await items(s, "resume")
                    if r["jobId"] == id
                    and r.get("inputHash") == input_hash
                    and resume_template_current(r)
                    and r["state"] in {"ready", "rendering"}
                ),
                None,
            )
            if existing:
                return existing
            resume = {
                "id": uid("resume"),
                "jobId": id,
                "mode": job["mode"],
                "title": job["company"] + " · " + job["title"],
                "createdAt": now(),
                "factIds": [],
                "content": "",
                "html": "",
                "pdfPath": None,
                "hash": "",
                "inputHash": input_hash,
                "state": "rendering",
                "generation": {"templateVersion": version, "templateName": template_name},
            }
            await put(s, "resume", resume)
            event(
                s,
                job["taskIds"][-1],
                "resume.generating",
                "正在结合岗位 JD 和资料生成简历",
            )
        # Model and PDF work must not hold the database's write lock.
        try:
            generation = {
                "method": "model" if use_model else "rules",
                "templateVersion": version,
                "templateName": template_name,
                "model": settings["model"] if use_model else None,
                "generatedAt": now(),
                "jdHash": fingerprint(job_context(job)),
            }
            if template:
                selection = (
                    await self.provider.select_resume_projects(
                        settings, job, template.markdown, template.additions
                    )
                    if use_model
                    else rule_selection(job)
                )
                selection.validate_jd(job)
                content = template.compose(selection)
                generation.update(sources=template.sources, selection=selection.model_dump())
            else:
                draft = await self.provider.resume_from_library(settings, job, materials)
                content = draft.markdown.strip() + "\n"
                generation.update(
                    libraryRevision=profile.get("libraryRevision"),
                    sources=[
                        {k: row[k] for k in ("id", "source", "section", "hash")}
                        for row in materials
                        if row["id"] in draft.sourceIds
                    ],
                )
            html = resume_html(content)
            resume.update(
                content=content,
                html=html,
                hash=content_hash(content),
                identityHash=identity_hash,
                generation=generation,
            )
        except Exception:
            async with self.db.transaction() as s:
                resume.update(state="failed", error="岗位简历生成失败，请重试；此前的简历仍保留。")
                await put(s, "resume", resume)
                event(s, job["taskIds"][-1], "resume.failed", resume["error"])
            raise
        path = self.config.data_dir / "resumes" / (resume["id"] + ".pdf")
        path.parent.mkdir(exist_ok=True)
        try:
            html, pages = await render_template_pdf(content, path, self.config.chrome_path)
            resume.update(state="ready", html=html, pdfPath=str(path.resolve()), pageCount=pages)
        except Exception as exc:
            resume.update(
                state="failed",
                error="PDF 生成失败："
                + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                + "。可下载 Markdown 查看保留的全文。",
            )
        async with self.db.transaction() as s:
            current = await require(s, "job", id)
            current_profile = await require(s, "meta", "profile")
            if current.get("archived") or not resume_generation_current(
                current, current_profile, resume
            ):
                resume.update(
                    state="failed",
                    pdfPath=None,
                    error="岗位或简历资料在生成期间已改变，请重新生成简历",
                )
            await put(s, "resume", resume)
            if resume["state"] == "ready" and current["status"] in {"contacted", "replied"}:
                current["status"] = "resume_ready"
                await put(s, "job", current)
            event(s, job["taskIds"][-1], "resume." + resume["state"], resume["title"])
        return resume

    async def submit_resume(self, id: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            resume = await require(s, "resume", id)
            job = await require(s, "job", resume["jobId"])
            if job.get("archived"):
                raise ConversationNotFound("岗位所属对话已删除，不能投递原简历")
            if job["mode"] == "live" and job["platform"] == "liepin":
                raise ValueError("请下载岗位简历后，在猎聘职位页面投递")
            if resume["state"] != "ready" or not resume["pdfPath"]:
                raise ValueError("PDF 尚未生成成功")
            if job["status"] == "submitted":
                raise ValueError("该岗位已投递")
            if not resume_template_current(resume):
                raise ValueError("这是旧版简历，请重新生成后投递")
            if any(
                c["jobId"] == job["id"]
                and c["type"] == "resume"
                and c["status"] in {"queued", "leased", "uncertain"}
                for c in await command_items(
                    s, types=("resume",), statuses=("queued", "leased", "uncertain")
                )
            ):
                raise ValueError("该岗位已有附件待执行或待核实")
            profile = await require(s, "meta", "profile")
            allowed = {f["id"] for f in profile["facts"] if f["status"] == "confirmed"}
            if set(resume["factIds"]) - allowed:
                raise ValueError("简历引用的经历状态已改变，请重新生成")
            if not resume_generation_current(job, profile, resume) or (
                job["mode"] == "live" and resume.get("generation", {}).get("method") != "model"
            ):
                raise ValueError("简历与当前 JD、个人资料或底稿不一致，请重新生成")
            if job["mode"] == "demo":
                job["status"] = "submitted"
                await put(s, "job", job)
                return {"simulated": True}
            self.require_boss_sending()
            has_contact = any(
                c.get("jobId") == job["id"] and c["type"] == "greet" and c["status"] == "completed"
                for c in await command_items(s, types=("greet",), statuses=("completed",))
            )
            if not has_contact and not await get(s, "thread", "thread_" + job["id"]):
                raise ValueError("请先建立并核实聊天会话")
            cmd = await self.command(
                s,
                "resume",
                job["taskIds"][-1],
                {
                    "company": job["company"],
                    "title": job["title"],
                    "filename": resume["id"] + ".pdf",
                    "resumeId": resume["id"],
                    "factIds": resume["factIds"],
                    "base64": base64.b64encode(Path(resume["pdfPath"]).read_bytes()).decode(),
                },
                job["id"],
            )
            event(s, cmd["taskId"], "resume.queued", job["company"] + " 的简历已进入执行队列")
            return {"commandId": cmd["id"], "simulated": False}

    async def update_fact(self, id: str, status: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            profile = await require(s, "meta", "profile")
            fact = next((f for f in profile["facts"] if f["id"] == id), None)
            if not fact:
                raise ValueError("经历不存在")
            if (
                status == "confirmed"
                and fact.get("libraryDocumentId")
                and not library_source_current(fact)
            ):
                raise ValueError("资料原文已变化，请重新导入并选取经历依据")
            if fact.get("libraryDocumentId") and (status == "excluded") != (
                fact["status"] == "excluded"
            ):
                profile["libraryRevision"] = uid("library")
            fact["status"] = status
            await put(s, "meta", profile)
            for job in await items(s, "job"):
                task = await get(s, "task", job["taskIds"][-1]) if job["taskIds"] else None
                job["match"] = rank(job, job_criteria(task, job) if task else Criteria(), profile)
                if job["status"] in {"new", "shortlisted"}:
                    refresh_template(job, profile)
                await put(s, "job", job)
            event(s, "profile", "profile.updated", "经历状态更新；岗位匹配已重算")
            return profile

    async def maintain(self) -> None:
        from app.domain.scheduling import dispatch_due

        async with self.db.transaction() as s:
            await dispatch_due(self, s)
            await self.recover(s)
            await self.expire_contact_limit(s)
            day = today()
            if day != self._quota_date:
                s.info["quota_changed"] = True
                self._quota_date = day

    async def recover(self, s: AsyncSession, restart: bool = False) -> None:
        for cmd in await command_items(s, statuses=("leased",)):
            if not restart and datetime.fromisoformat(cmd["leasedAt"]) + timedelta(
                seconds=240
            ) > datetime.fromisoformat(now()):
                continue
            cmd["status"] = "uncertain" if cmd["type"] in WRITES else "queued"
            if cmd.get("args", {}).get("source") != "liepin":
                await self.record_pacing(s, cmd["type"], finished=True)
            cmd["result"] = {
                "message": "执行器中断，发送结果需要人工核实"
                if cmd["type"] in WRITES
                else "读取任务重新排队"
            }
            await self.save_command(s, cmd)
            if cmd["type"] in WRITES:
                q = await s.scalar(select(Quota).where(Quota.command_id == cmd["id"]))
                if q:
                    q.status = "uncertain"
                if cmd.get("jobId"):
                    job = await require(s, "job", cmd["jobId"])
                    job["status"] = "uncertain"
                    await put(s, "job", job)
            event(s, cmd["taskId"], "command." + cmd["status"], cmd["result"]["message"])
        await self.reconcile_tasks(s)

    async def next_command(self, *, prepare_search_plan: bool = True) -> dict[str, Any] | None:
        async with self.db.transaction() as s:
            await self.recover(s)
            if self.access_guard:
                return None
            if self._history_reading:
                return None
            if boss_pacing.remaining(self._boss_pacing, now()):
                return None
            commands = [
                command
                for command in await command_items(s, statuses=("queued", "leased"))
                if command.get("args", {}).get("source") != "liepin"
            ]
            if any(c["status"] == "leased" for c in commands):
                return None
            recovering_tasks = {
                c["taskId"]
                for c in commands
                if c["type"] == "detail" and c["args"].get("recoveredListing")
            }
            for cmd in sorted(commands, key=lambda c: c["createdAt"]):
                if cmd["status"] != "queued":
                    continue
                if cmd["type"] == "search" and cmd["taskId"] in recovering_tasks:
                    continue
                task = await get(s, "task", cmd["taskId"])
                if task and (task["status"] == "canceled" or task["stage"] == "paused"):
                    continue
                if task and task["status"] == "required_action" and cmd["type"] not in WRITES:
                    continue
                if cmd["type"] in WRITES and not self.bridge_state()["armed"]:
                    continue
                if cmd["type"] == "greet" and await self.contact_limit(s):
                    continue
                if not self.bridge_state()["ready"]:
                    return None
                if cmd["type"] in WRITES:
                    profile = await require(s, "meta", "profile")
                    confirmed = {f["id"] for f in profile["facts"] if f["status"] == "confirmed"}
                    stale_draft = False
                    if cmd["type"] == "greet":
                        target = await require(s, "job", cmd["jobId"])
                        task = await get(s, "task", cmd["taskId"])
                        reason = occupation_mismatch(
                            target, job_criteria(task, target).roles if task else Criteria().roles
                        )
                        if reason:
                            cmd.update(
                                status="canceled",
                                result={
                                    "ok": False,
                                    "uncertain": False,
                                    "code": "OCCUPATION_MISMATCH",
                                    "message": reason,
                                },
                            )
                            await self.save_command(s, cmd)
                            await self.release(s, cmd)
                            continue
                        stale_draft = not model_draft_current(target, profile)
                    else:
                        target = await require(s, "job", cmd["jobId"])
                        resume_id = cmd["args"].get("resumeId") or str(
                            cmd["args"].get("filename", "")
                        ).removesuffix(".pdf")
                        attachment = await get(s, "resume", resume_id)
                        stale_draft = not attachment or not resume_generation_current(
                            target, profile, attachment
                        )
                    if set(cmd["args"].get("factIds", [])) - confirmed or stale_draft:
                        cmd["status"] = "canceled"
                        cmd["result"] = {
                            "ok": False,
                            "uncertain": False,
                            "code": "DRAFT_CHANGED",
                            "message": "招呼依据已变化，已撤销旧稿发送"
                            if cmd["type"] == "greet"
                            else "简历资料或 JD 已变化，请重新生成后投递",
                        }
                        await self.save_command(s, cmd)
                        await self.release(s, cmd)
                        if cmd["type"] == "greet":
                            job = await require(s, "job", cmd["jobId"])
                            job["greeting"] = greeting(job, profile)
                            job["greetingMeta"] = {"method": "rules"}
                            await put(s, "job", job)
                        event(
                            s,
                            cmd["taskId"],
                            "command.canceled",
                            cmd["result"]["message"],
                        )
                        continue
                # Crossing Shanghai midnight must reserve against the new day's budget.
                if cmd["type"] == "greet":
                    q = await s.scalar(select(Quota).where(Quota.command_id == cmd["id"]))
                    if q and q.day != today():
                        q.status = "released"
                        q.command_id += ":expired"
                        await s.flush()
                        if (await self.quota(s))["remaining"] <= 0:
                            cmd["status"] = "canceled"
                            await self.save_command(s, cmd)
                            await self.release(s, cmd)
                            continue
                        existing = await s.scalar(
                            select(Quota).where(
                                Quota.day == today(), Quota.recipient == q.recipient
                            )
                        )
                        if existing and existing.status != "released":
                            cmd["status"] = "canceled"
                            await self.save_command(s, cmd)
                            await self.release(s, cmd)
                            continue
                        if existing:
                            existing.status = "reserved"
                            existing.command_id = cmd["id"]
                        else:
                            s.add(
                                Quota(
                                    id=uid("quota"),
                                    day=today(),
                                    recipient=q.recipient,
                                    command_id=cmd["id"],
                                    status="reserved",
                                )
                            )
                read_plan = None
                if task and task.get("searchPlan") and cmd["type"] == "search":
                    # These execution inputs are derived again at each lease.
                    # Older commands carried a copy of the entire exclusion list.
                    cmd["args"].pop("excludeIds", None)
                    cmd["args"].pop("cursor", None)
                    if prepare_search_plan:
                        read_plan = await self.search.read_plan(s, task, cmd)
                cmd.update(status="leased", leasedAt=now(), attemptId=uid("attempt"))
                cmd.pop("traceStep", None)
                cmd.pop("lastReadProgress", None)
                trace(
                    s,
                    cmd["taskId"],
                    "command.started",
                    {"type": cmd["type"], "args": cmd["args"]},
                    command_id=cmd["id"],
                    attempt_id=cmd["attemptId"],
                )
                await self.record_pacing(s, cmd["type"], finished=False)
                await self.save_command(s, cmd)
                if task and cmd["type"] in {"search", "detail"}:
                    await self.advance(s, task)
                event(s, cmd["taskId"], "command.leased", cmd["type"] + " 开始执行")
                return {**cmd, "args": {**cmd["args"], **read_plan}} if read_plan else cmd
            return None

    async def command_result(self, id: str, result: dict[str, Any]) -> list[str]:
        prepare = []
        async with self.db.transaction() as s:
            cmd = await require(s, "command", id)
            if cmd["status"] != "leased":
                return []  # Idempotent; stale results can't overwrite a resolved action.
            trace(
                s,
                cmd["taskId"],
                "command.result",
                {"type": cmd["type"], "result": result},
                command_id=id,
                attempt_id=cmd.get("attemptId"),
            )
            is_boss = cmd.get("args", {}).get("source") != "liepin"
            if is_boss:
                await self.record_pacing(s, cmd["type"], finished=True)
            cmd["status"] = (
                "completed" if result["ok"] else "uncertain" if result["uncertain"] else "failed"
            )
            cmd["result"] = {k: v for k, v in result.items() if k not in {"data", "observedData"}}
            await self.save_command(s, cmd)
            if is_boss and not result["ok"] and result.get("code") in STOP_CODES:
                await self.record_access_guard(
                    s, result["code"], result.get("message", ""), result.get("meta")
                )
            if (
                is_boss
                and not result["ok"]
                and result.get("code") == "BOSS_CONTACT_LIMIT"
                and (result.get("meta") or {}).get("day", today()) == today()
            ):
                await self.record_contact_limit(
                    s, result.get("message", ""), cmd.get("accountKey", "")
                )
            task = await get(s, "task", cmd["taskId"])
            job = await get(s, "job", cmd["jobId"]) if cmd.get("jobId") else None
            if result["ok"] and cmd["type"] in {"search", "detail"} and task:
                task.pop("readResumeAttempts", None)
                task.pop("readError", None)
                await put(s, "task", task)
            if cmd["type"] in WRITES:
                q = await s.scalar(select(Quota).where(Quota.command_id == id))
                if q:
                    q.status = (
                        "used"
                        if result["ok"]
                        else "uncertain"
                        if result["uncertain"]
                        else "released"
                    )
                if job:
                    job["status"] = (
                        ("contacted" if cmd["type"] == "greet" else "submitted")
                        if result["ok"]
                        else "uncertain"
                        if result["uncertain"]
                        else "shortlisted"
                        if cmd["type"] == "greet"
                        else "resume_ready"
                    )
                    await put(s, "job", job)
            elif result["ok"] and cmd["type"] == "search" and task and task.get("searchPlan"):
                rows = result.get("data") or []
                invalid = await self.search.ingest(
                    s,
                    task,
                    cmd,
                    rows,
                    observation_rows=result.get("observedData") or rows,
                )
                if rows and invalid == len(rows):
                    cmd.update(
                        status="failed",
                        result={
                            "ok": False,
                            "uncertain": False,
                            "code": "JOB_FIELDS_MISSING",
                            "message": "岗位列表的名称、公司或链接字段未通过校验，请检查页面适配后继续",
                        },
                    )
                    await self.save_command(s, cmd)
                else:
                    await self.search.search_completed(s, task, cmd)
            elif result["ok"] and cmd["type"] == "search" and task:
                rows = result.get("data") or []
                jobs = await self.ingest(s, task, rows, limit=task["criteria"]["budget"])
                if rows and not jobs:
                    cmd.update(
                        status="failed",
                        result={
                            "ok": False,
                            "uncertain": False,
                            "code": "JOB_FIELDS_MISSING",
                            "message": "已读取岗位列表，但岗位名称或公司字段均未通过校验；请检查页面适配后继续",
                        },
                    )
                    await self.save_command(s, cmd)
                else:
                    # A resumed search excludes rows saved by prior progress
                    # reports; all collected rows still need detail scheduling.
                    jobs = [j for j in await items(s, "job") if task["id"] in j["taskIds"]]
                for j in jobs:
                    if task["status"] == "canceled" or not j["url"]:
                        continue
                    if not any(
                        c.get("jobId") == j["id"]
                        and c["taskId"] == task["id"]
                        and c["type"] == "detail"
                        and c["status"] in {"queued", "leased", "completed"}
                        for c in await command_items(s, task_id=task["id"], types=("detail",))
                    ):
                        await self.command(s, "detail", task["id"], {"url": j["url"]}, j["id"])
            elif result["ok"] and cmd["type"] == "detail" and task and job:
                updates = {
                    k: v
                    for k, v in (result.get("data") or {}).items()
                    if k in JobInput.model_fields and isinstance(v, str) and v
                }
                job.update(updates)
                if len(job.get("description", "").strip()) >= 80:
                    await put(
                        s,
                        "job_detail_cache",
                        {
                            "id": job["id"],
                            "data": detail_snapshot(job),
                            "verifiedAt": now(),
                        },
                    )
                profile = await require(s, "meta", "profile")
                job["match"] = rank(job, job_criteria(task, job), profile)
                refresh_template(job, profile)
                if task.get("searchPlan"):
                    await self.search.detail_completed(s, task, job)
                else:
                    await put(s, "job", job)
            elif result["ok"] and cmd["type"] == "messages":
                allowed = {j["id"] for j in cmd["args"]["jobs"]}
                for row in result.get("data") or []:
                    if row.get("jobId") not in allowed:
                        continue
                    j = await require(s, "job", row["jobId"])
                    if j.get("archived"):
                        continue
                    if await self.ingest_thread(s, j, row.get("messages", [])):
                        prepare.append(j["id"])
            event(
                s,
                cmd["taskId"],
                "command." + cmd["status"],
                cmd["result"].get("message") or cmd["type"],
            )
            if task and cmd["type"] in {"search", "detail"}:
                await self.advance(s, task)
        return prepare

    async def confirm_greeting_delivery(
        self, id: str, account: str, original_text: str, evidence: dict[str, Any]
    ) -> bool:
        if not evidence.get("messageId") or evidence.get("status") not in {
            "delivery",
            "read",
            "success",
        }:
            return False
        async with self.db.transaction() as s:
            cmd = await require(s, "command", id)
            if (
                cmd["type"] != "greet"
                or cmd["status"] != "uncertain"
                or not account
                or cmd.get("accountKey") != account
                or await boss_account_key(s) != account
                or cmd["args"]["text"] != original_text
                or evidence.get("title") != cmd["args"]["title"]
                or evidence.get("company") != cmd["args"]["company"]
            ):
                return False
            cmd["status"] = "completed"
            cmd["result"] = {
                **cmd.get("result", {}),
                "ok": True,
                "uncertain": False,
                "code": "BOSS_DELIVERY_CONFIRMED",
                "message": "已自动核实原招呼的 BOSS 送达/已读记录",
                "meta": {
                    **(cmd.get("result", {}).get("meta") or {}),
                    "delivery": evidence,
                    "verifiedAt": now(),
                },
            }
            await self.save_command(s, cmd)
            quota = await s.scalar(select(Quota).where(Quota.command_id == id))
            if quota:
                quota.status = "used"
            job = await require(s, "job", cmd["jobId"])
            if job["status"] == "uncertain":
                job["status"] = "contacted"
                await put(s, "job", job)
            event(
                s,
                cmd["taskId"],
                "command.delivery_confirmed",
                "已自动核实 BOSS 送达/已读记录",
            )
            return True

    async def resolve(self, id: str, sent: bool) -> None:
        async with self.db.transaction() as s:
            cmd = await require(s, "command", id)
            if cmd["status"] != "uncertain":
                raise ValueError("此操作不需要核实")
            if cmd.get("args", {}).get("source") != "liepin" and cmd.get("accountKey") != (
                await boss_account_key(s) or ""
            ):
                raise ValueError("此记录属于其他 BOSS 账号，请切回发送时的账号后核实")
            cmd["status"] = "completed" if sent else "failed"
            cmd["result"] = {
                **cmd.get("result", {}),
                "ok": sent,
                "uncertain": False,
                "code": "MANUALLY_CONFIRMED",
                "message": "已人工核实为" + ("已发送" if sent else "未发送"),
            }
            await self.save_command(s, cmd)
            q = await s.scalar(select(Quota).where(Quota.command_id == id))
            if q:
                q.status = "used" if sent else "released"
            job = await require(s, "job", cmd["jobId"])
            job["status"] = (
                ("contacted" if cmd["type"] == "greet" else "submitted")
                if sent
                else "shortlisted"
                if cmd["type"] == "greet"
                else "resume_ready"
            )
            await put(s, "job", job)
            event(
                s,
                cmd["taskId"],
                "command.resolved",
                "已人工核实为" + ("已发送" if sent else "未发送"),
            )

    async def mark_thread_read(self, id: str) -> dict[str, Any]:
        async with self.db.transaction() as s:
            thread = await require(s, "thread", id)
            job = await require(s, "job", thread["jobId"])
            if job.get("archived"):
                raise ValueError("岗位已归档")
            thread["unread"] = False
            await put(s, "thread", thread)
            return thread

    async def monitor(self, *, auto: bool = False) -> dict[str, Any]:
        if not self.bridge_state()["connected"]:
            raise ValueError("请先连接 BOSS 浏览器，再检查 HR 回复")
        async with self.db.transaction() as s:
            previous = await get(s, "meta", "reply_monitor")
            # A failed page needs user attention. Do not repeat the same failed
            # scan every minute while the page remains unavailable.
            if auto and previous and previous["status"] in {"failed", "canceled"}:
                return {"queued": False, "message": "上次检查未完成，请在 HR 回复页面重新检查"}
            if await command_items(s, types=("messages",), statuses=("queued", "leased")):
                return {"queued": False, "message": "消息读取已排队"}
            jobs = [
                j
                for j in await items(s, "job")
                if j["mode"] == "live"
                and not j.get("archived")
                and j["status"] in {"contacted", "replied", "resume_ready", "submitted"}
            ]
            if not jobs:
                return {"queued": False, "message": "暂无已联系的真实岗位"}
            threads = {t["jobId"]: t for t in await items(s, "thread")}
            jobs.sort(key=lambda j: threads.get(j["id"], {}).get("checkedAt", ""))
            await self.command(
                s,
                "messages",
                "monitor",
                {
                    "jobs": [
                        {
                            k: j.get(k, "")
                            for k in ["id", "company", "title", "recruiter", "recruiterId", "url"]
                        }
                        for j in jobs
                    ]
                },
            )
            return {"queued": True, "message": "已排队检查 HR 回复，结果会自动更新"}

    async def reload_profile(self) -> dict[str, Any]:
        fresh = load_profile(self.config.reports_dir)
        async with self.db.transaction() as s:
            old = await require(s, "meta", "profile")
            if "libraryRevision" in old:
                fresh["libraryRevision"] = old["libraryRevision"]
            previous = {f["id"]: f for f in old["facts"]}
            # Use the same per-project confirmation rules as startup/generation.
            # Adding a report to the ownership manifest must not revoke every
            # unchanged project's confirmation because the manifest hash changed.
            sync_report_facts(old, self.config.reports_dir)
            fresh["facts"] = (
                [f for f in fresh["facts"] if not f.get("reportFile")]
                + [f for f in old["facts"] if f.get("reportFile")]
                + [f for f in old["facts"] if f.get("libraryDocumentId")]
            )
            for fact in fresh["facts"]:
                if fact.get("reportFile") or fact.get("libraryDocumentId"):
                    continue
                prior = previous.get(fact["id"])
                if prior:
                    unchanged = all(prior.get(k) == fact.get(k) for k in ("hash", "ownershipHash"))
                    fact["status"] = prior["status"] if unchanged else "review"
                else:
                    fact["status"] = "review"
            await put(s, "meta", fresh)
            for job in await items(s, "job"):
                task = await get(s, "task", job["taskIds"][-1]) if job["taskIds"] else None
                criteria = job_criteria(task, job) if task else Criteria()
                job["match"] = rank(job, criteria, fresh)
                if job["status"] in {"new", "shortlisted"}:
                    refresh_template(job, fresh)
                await put(s, "job", job)
            event(
                s, "profile", "profile.reloaded", "已重新读取来源文件；发生变化的经历需要重新确认"
            )
            return fresh

    async def cancel_command(self, id: str) -> None:
        async with self.db.transaction() as s:
            cmd = await require(s, "command", id)
            if cmd["status"] != "queued":
                raise ValueError("只能撤销尚未开始的操作")
            cmd["status"] = "canceled"
            await self.save_command(s, cmd)
            await self.release(s, cmd)
            event(s, cmd["taskId"], "command.canceled", "已撤销排队中的 " + cmd["type"])

    async def commands(self, *, writes_only: bool = False) -> list[dict[str, Any]]:
        async with self.db.read() as s:
            return [
                {**c, "args": {k: v for k, v in c["args"].items() if k != "base64"}}
                for c in await command_items(s, types=tuple(WRITES) if writes_only else None)
            ]
