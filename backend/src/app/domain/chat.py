"""Conversational routing and read-only tools for the job-search agent."""

import asyncio
import logging
from collections import Counter
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import contact_batches
from app.domain.schemas import Input, MessageInput, TaskInput
from app.infra.db import Quota, boss_account_key, get, items, now, put, require

if TYPE_CHECKING:
    from app.domain.service import JobService


class ChatDecision(Input):
    action: Literal["search", "resume_task", "read_status", "reply"]
    sections: list[Literal["applications", "contact_batches", "tasks", "capabilities"]] = Field(
        default_factory=list, max_length=4
    )
    period: Literal["all", "today"] = "all"
    scope: Literal["account", "conversation", "task"] = "account"
    text: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def valid_action(self) -> "ChatDecision":
        if self.action == "read_status" and not self.sections:
            raise ValueError("查询状态必须选择工具")
        if self.action == "reply" and not self.text.strip():
            raise ValueError("回复内容不能为空")
        return self


CAPABILITIES = (
    "这是一个求职 Agent。搜索使用 LangGraph：模型选择搜索词和批次，"
    "后端读取 BOSS 岗位与 JD、按条件筛选并保存进度，再把结果交给模型决定下一步。"
    "聊天入口也会识别搜索、统计查询和普通问答；投递数量与任务进度由本地记录查询，"
    "不由模型猜测。招呼和简历可结合 JD 与已确认项目经历生成，"
    "联系招聘方与简历投递通过页面中的操作按钮发起。"
)


class AgentChat:
    def __init__(self, service: "JobService") -> None:
        self.service = service

    async def accept(self, value: MessageInput) -> dict[str, Any]:
        """Persist the turn before any model call. Repeated submissions are idempotent."""
        tid, at = "turn_" + value.requestId, now()
        cid = value.conversationId or "chat_" + value.requestId
        async with self.service.db.transaction() as session:
            existing = await get(session, "chat_turn", tid)
            if existing:
                if existing["input"] != value.model_dump():
                    raise ValueError("消息标识已用于其他内容，请重新发送")
                await self.service._conversation(session, existing["conversationId"])
                return self.ack(existing)
            conversation = (
                await self.service._conversation(session, cid)
                if value.conversationId
                else {"id": cid, "title": value.prompt[:60], "mode": value.mode, "createdAt": at}
            )
            if conversation["mode"] != value.mode:
                raise ValueError("演示与真实求职使用独立会话")
            conversation["updatedAt"] = at
            await put(session, "conversation", conversation)
            turn = {
                "id": tid,
                "conversationId": cid,
                "input": value.model_dump(),
                "status": "queued",
                "createdAt": at,
            }
            await put(session, "chat_turn", turn)
            for role in ("user", "assistant"):
                await put(
                    session,
                    "message",
                    {
                        "id": role + "_" + tid,
                        "conversationId": cid,
                        "turnId": tid,
                        "role": role,
                        "text": value.prompt if role == "user" else "",
                        "at": at if role == "user" else now(),
                        "mode": value.mode,
                        "status": "sent" if role == "user" else "queued",
                    },
                )
        return self.ack(turn)

    @staticmethod
    def ack(turn: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": "accepted",
            "id": turn["id"],
            "conversationId": turn["conversationId"],
            "status": turn["status"],
        }

    async def retry(self, tid: str) -> dict[str, Any]:
        async with self.service.db.transaction() as session:
            turn = await require(session, "chat_turn", tid)
            await self.service._conversation(session, turn["conversationId"])
            if turn["status"] == "failed":
                turn["status"] = "queued"
                turn.pop("result", None)
                answer = await require(session, "message", "assistant_" + tid)
                answer.update(status="queued", text="", error=False)
                await put(session, "message", answer)
                await put(session, "chat_turn", turn)
        return self.ack(turn)

    async def recover(self, session: AsyncSession) -> None:
        for turn in await items(session, "chat_turn"):
            if turn["status"] == "in_progress":
                await self._reply(
                    session,
                    turn,
                    "本次处理被服务重启中断，请点击重试。消息和已有任务进度已保留。",
                    error=True,
                )

    async def loop(self) -> None:
        active: dict[str, asyncio.Task[Any]] = {}
        try:
            while True:
                generation = self.service.db.generation
                for cid, work in list(active.items()):
                    if work.done():
                        if not work.cancelled() and work.exception():
                            logging.getLogger("fkjob").error(
                                "Chat worker failed", exc_info=work.exception()
                            )
                        del active[cid]
                async with self.service.db.read() as session:
                    queued = sorted(
                        (t for t in await items(session, "chat_turn") if t["status"] == "queued"),
                        key=lambda t: t["createdAt"],
                    )
                for turn in queued:
                    cid = turn["conversationId"]
                    if cid not in active and len(active) < 4:
                        active[cid] = asyncio.create_task(self.process(turn["id"]))
                        active[cid].add_done_callback(lambda _: self.service.db.notify())
                await self.service.db.wait_for_change(generation, timeout=5)
        finally:
            for work in active.values():
                work.cancel()
            for work in active.values():
                with suppress(asyncio.CancelledError):
                    await work

    async def send(self, value: TaskInput) -> dict[str, Any]:
        """Synchronous helper for internal callers; HTTP uses accept instead."""
        ack = await self.accept(MessageInput(**value.model_dump()))
        return await self.process(ack["id"])

    async def process(self, tid: str) -> dict[str, Any]:
        async with self.service.db.transaction() as session:
            turn = await require(session, "chat_turn", tid)
            if turn["status"] != "queued":
                return turn.get("result", self.ack(turn))
            conversation = await get(session, "conversation", turn["conversationId"])
            if not conversation or conversation.get("deletedAt"):
                turn["status"] = "canceled"
                await put(session, "chat_turn", turn)
                return self.ack(turn)
            turn["status"] = "in_progress"
            await put(session, "chat_turn", turn)
            answer = await require(session, "message", "assistant_" + tid)
            answer["status"] = "in_progress"
            await put(session, "message", answer)
        value = TaskInput.model_validate(
            {
                k: v
                for k, v in {**turn["input"], "conversationId": turn["conversationId"]}.items()
                if k != "requestId"
            }
        )
        try:
            async with asyncio.timeout(120):
                return await self._route(value, tid)
        except asyncio.CancelledError:
            await self.save_reply(
                tid, "本次处理已中断，请点击重试。已有任务进度已保留。", error=True
            )
            raise
        except ValueError as exc:
            return await self.save_reply(tid, "本次消息未能完成：" + str(exc), error=True)
        except Exception as exc:
            return await self.save_reply(
                tid,
                "模型连接或响应异常，请检查模型设置后重试（"
                + type(exc).__name__
                + "）。消息和已有任务进度已保留。",
                error=True,
            )

    async def _route(self, value: TaskInput, tid: str) -> dict[str, Any]:
        history = await self.service.conversation(value.conversationId or "")
        settings = await self.service.settings(True)
        if not settings.get("encryptedKey"):
            raise ValueError("请先在设置中配置模型 API Key，再发送消息")
        turn_at = next(m["at"] for m in history["messages"] if m.get("turnId") == tid)
        latest_task = next(
            (task for task in reversed(history["tasks"]) if task["mode"] == value.mode), None
        )
        resumable = next(
            (
                task
                for task in reversed(history["tasks"])
                if task["mode"] == value.mode
                and (
                    task["status"] in {"required_action", "queued", "in_progress"}
                    or task.get("canContinueSearch")
                )
            ),
            None,
        )
        async with self.service.db.read() as session:
            account = await boss_account_key(session)
            commands = await items(session, "command")
            task_ids = {t["id"] for t in history["tasks"]}
            batches = [
                b
                for b in await items(session, "contact_batch")
                if b["taskId"] in task_ids
                and b["mode"] == value.mode
                and (
                    value.mode != "live"
                    or account
                    and contact_batches.account_key(b, commands) == account
                )
            ]
            latest_batch = max(batches, key=lambda b: b["createdAt"]) if batches else None
        decision = await self.service.provider.route_message(
            settings,
            value.prompt,
            {
                "allowedActions": ["search", "read_status", "reply"]
                + (["resume_task"] if resumable else []),
                "resumableSearchId": resumable["id"] if resumable else None,
                "latestContactBatch": (
                    {k: latest_batch[k] for k in ("createdAt", "counts", "status")}
                    if latest_batch
                    else None
                ),
                "messages": [
                    {"role": m["role"], "text": m["text"][:2000]}
                    for m in history["messages"]
                    if m.get("turnId") != tid and m.get("text") and m["at"] <= turn_at
                ][-10:],
                "latestSearch": (
                    {
                        k: latest_task.get(k)
                        for k in (
                            "id",
                            "prompt",
                            "searchPlan",
                            "criteria",
                            "status",
                            "stage",
                            "message",
                            "searchProgress",
                            "canContinueSearch",
                        )
                    }
                    if latest_task
                    else None
                ),
            },
        )
        if decision.action == "search":
            if any(t["status"] in {"queued", "in_progress"} for t in history["tasks"]):
                return await self.save_reply(
                    tid,
                    "当前对话的搜索仍在执行。可以继续询问进度；如需修改条件，请先停止当前任务。",
                )
            task = await self.service.create_task(value, chat_turn=tid)
            return {
                "kind": "search",
                "id": task["id"],
                "conversationId": task["conversationId"],
                "task": task,
            }
        if decision.action == "resume_task":
            if not resumable:
                return await self.save_reply(tid, "当前对话没有可继续的搜索任务。")
            task = await self.service.resume_task(resumable["id"])
            return await self.save_reply(
                tid,
                self.search_status_reply(task),
                task_id=task["id"],
                tool_results=[{"tool": "resume_task", "taskId": task["id"]}],
            )
        if decision.action == "read_status":
            text, results = await self.read_status(decision, value)
            return await self.save_reply(tid, text, tool_results=results)
        return await self.save_reply(tid, decision.text)

    @staticmethod
    def search_status_reply(task: dict[str, Any]) -> str:
        status = {
            "queued": "搜索已排队，等待执行",
            "in_progress": "搜索正在执行",
            "required_action": "搜索仍处于暂停状态",
            "failed": "搜索执行失败",
            "completed": "搜索已结束",
            "canceled": "搜索已取消",
        }.get(task["status"], "搜索状态已更新")
        progress = task.get("searchProgress") or {}
        found = progress.get("found", task.get("counts", {}).get("collected", 0))
        target = progress.get("target", (task.get("searchPlan") or {}).get("total"))
        if target is None:
            target = task.get("criteria", {}).get("budget")
        count = f"已找到 {found}/{target} 个岗位" if target else f"已收集 {found} 个岗位"
        return f"{status}，{count}。\n\n{task['message']}"

    async def _reply(
        self,
        session: AsyncSession,
        turn: dict[str, Any],
        text: str,
        *,
        tool_results: list[dict[str, Any]] | None = None,
        error: bool = False,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        answer = await get(session, "message", "assistant_" + turn["id"])
        # Deleted conversations must never be resurrected by a late model reply.
        if not answer:
            turn["status"] = "canceled"
        else:
            turn["status"] = "failed" if error else "completed"
            answer.update(
                text=text, status=turn["status"], error=error, toolResults=tool_results or []
            )
            if task_id:
                answer["taskId"] = task_id
            await put(session, "message", answer)
        result = {
            "kind": "error" if error else "reply",
            "id": turn["id"],
            "conversationId": turn["conversationId"],
            "text": text,
        }
        turn["result"] = result
        await put(session, "chat_turn", turn)
        return result

    async def save_reply(
        self,
        tid: str,
        text: str,
        *,
        tool_results: list[dict[str, Any]] | None = None,
        error: bool = False,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.service.db.transaction() as session:
            turn = await require(session, "chat_turn", tid)
            return await self._reply(
                session, turn, text, tool_results=tool_results, error=error, task_id=task_id
            )

    async def complete_search(self, session: AsyncSession, tid: str, task: dict[str, Any]) -> None:
        turn = await require(session, "chat_turn", tid)
        user = await require(session, "message", "user_" + tid)
        user["runId"] = task["id"]
        await put(session, "message", user)
        answer = await require(session, "message", "assistant_" + tid)
        answer["status"] = "completed"
        await put(session, "message", answer)
        turn.update(
            status="completed",
            result={
                "kind": "search",
                "id": task["id"],
                "conversationId": turn["conversationId"],
                "task": task,
            },
        )
        await put(session, "chat_turn", turn)

    async def read_status(
        self, decision: ChatDecision, value: TaskInput
    ) -> tuple[str, list[dict[str, Any]]]:
        text: list[str] = []
        results: list[dict[str, Any]] = []
        async with self.service.db.read() as session:
            # One snapshot; deleting a conversation never erases actual send history.
            tasks = await items(session, "task")
            jobs = await items(session, "job")
            current = await boss_account_key(session)
            scoped_tasks = [
                t
                for t in tasks
                if t["mode"] == value.mode
                and not t.get("conversationDeletedAt")
                and (
                    decision.scope == "account"
                    or t.get("conversationId", t["id"]) == value.conversationId
                )
            ]
            if decision.scope == "task":
                scoped_tasks = sorted(scoped_tasks, key=lambda t: t["createdAt"])[-1:]
            conversation_tasks = {
                t["id"] for t in tasks if t.get("conversationId", t["id"]) == value.conversationId
            }
            for section in dict.fromkeys(decision.sections):
                if section == "capabilities":
                    text.append(CAPABILITIES)
                    results.append({"tool": "get_capabilities", "runtime": "langgraph"})
                elif section == "tasks":
                    recent = sorted(scoped_tasks, key=lambda t: t["createdAt"], reverse=True)[:3]
                    lines = []
                    for task in recent:
                        related = [
                            j
                            for j in jobs
                            if task["id"] in j.get("taskIds", []) and not j.get("archived")
                        ]
                        count = sum(bool(j.get("match", {}).get("eligible")) for j in related)
                        status = {
                            "queued": "排队中",
                            "in_progress": "执行中",
                            "required_action": "已暂停，等待处理",
                            "completed": "已结束",
                            "canceled": "已取消",
                            "failed": "失败",
                        }.get(task["status"], task["status"])
                        detail = task.get("error") or task.get("message", "")
                        if task["status"] == "completed":
                            target = (task.get("searchPlan") or {}).get(
                                "total", task.get("criteria", {}).get("budget")
                            )
                            # A later JD check or occupation repair can remove a
                            # result. Never repeat a stale "30/30 found" claim.
                            detail = f"目标 {target} 个。" if target else ""
                        lines.append(
                            f"“{task['prompt']}”：{status}，已收集 {len(related)} 个岗位，当前符合条件 {count} 个。{detail}"
                        )
                    text.append(
                        "最近搜索任务：\n" + "\n".join(lines) if lines else "当前范围没有搜索任务。"
                    )
                    results.append(
                        {
                            "tool": "get_task_status",
                            "taskIds": [t["id"] for t in recent],
                            "asOf": now(),
                        }
                    )
                elif section == "contact_batches":
                    commands = await items(session, "command")
                    if value.mode == "live" and not current:
                        text.append("尚未识别当前 BOSS 账号，无法归属这一批发送记录。")
                        continue
                    task_ids = {t["id"] for t in scoped_tasks}
                    batches = [
                        b
                        for b in await items(session, "contact_batch")
                        if b["mode"] == value.mode
                        and (
                            value.mode != "live"
                            or contact_batches.account_key(b, commands) == current
                        )
                        and (decision.scope == "account" or b["taskId"] in task_ids)
                        and (decision.period != "today" or b["createdAt"][:10] == now()[:10])
                    ]
                    if not batches:
                        text.append("当前范围没有可归属的发送批次记录。")
                        continue
                    batch = max(batches, key=lambda b: b["createdAt"])
                    counts = batch["counts"]
                    rows = contact_batches.explain_skips(batch, jobs, commands)
                    reasons = dict(Counter(row["reasonCode"] for row in rows))
                    lines = [
                        f"最近一批招呼（{batch['createdAt'][:19].replace('T', ' ')}）："
                        f"共 {counts['total']} 个岗位，确认成功 {counts['completed']}、"
                        f"失败 {counts['failed']}、待核实 {counts['uncertain']}、"
                        f"排队 {counts['pending']}、执行中 {counts['active']}、"
                        f"已停止 {counts['canceled']}、跳过 {counts['skipped']}。"
                    ]
                    if rows:
                        lines.append("跳过表示本次没有为这个岗位发送新招呼。逐条原因：")
                        lines.extend(
                            f"- {row['company']} · {row['title']}：{row['message']}" for row in rows
                        )
                    if any(row.get("reasonSource") == "historical_records" for row in rows):
                        lines.append(
                            "这批历史回执未保存细分原因，以上标注依据关联的历史沟通记录补充；"
                            "关联记录的当前结果不代表发送批次创建时的状态。"
                        )
                    if counts["failed"] or counts["uncertain"] or counts["canceled"]:
                        lines.append("其他未成功记录：")
                        lines.extend(
                            f"- {row['company']} · {row['title']}："
                            + (row.get("message") or row["status"])
                            for row in batch["items"]
                            if row["status"] in {"failed", "uncertain", "canceled"}
                        )
                    text.append("\n".join(lines))
                    results.append(
                        {
                            "tool": "get_contact_batch",
                            "batchId": batch["id"],
                            "counts": counts,
                            "skipReasons": reasons,
                            "skippedItems": rows,
                            "asOf": now(),
                        }
                    )
                else:
                    if value.mode != "live":
                        text.append(
                            "当前是演示会话，演示数据不计入 BOSS 真实投递统计。请在真实会话中查询。"
                        )
                        continue
                    if not current:
                        text.append(
                            "尚未识别当前 BOSS 账号。请连接并登录 BOSS 后查询，无法归属账号的历史记录不会计入。"
                        )
                        continue
                    if decision.scope != "account" and not scoped_tasks:
                        text.append(
                            "当前对话还没有搜索任务，无法查询这一批的发送记录。可以询问当前账号的总数。"
                        )
                        continue
                    job_map = {j["id"]: j for j in jobs}
                    task_map = {t["id"]: t for t in tasks}
                    quota_days = {
                        q.command_id: q.day for q in (await session.scalars(select(Quota))).all()
                    }
                    commands = []
                    date = now()[:10]
                    for command in await items(session, "command"):
                        if (
                            command["type"] not in {"greet", "resume"}
                            or command.get("accountKey") != current
                        ):
                            continue
                        source = job_map.get(command.get("jobId")) or task_map.get(
                            command.get("taskId")
                        )
                        if not source or source.get("mode") != "live":
                            continue
                        if (
                            decision.scope == "conversation"
                            and command.get("taskId") not in conversation_tasks
                        ):
                            continue
                        if decision.scope == "task" and command.get("taskId") not in {
                            t["id"] for t in scoped_tasks
                        }:
                            continue
                        day = quota_days.get(
                            command["id"], (command.get("leasedAt") or command["createdAt"])[:10]
                        )
                        if decision.period == "today" and day != date:
                            continue
                        commands.append(command)
                    stats = {
                        kind: {
                            status: sum(
                                c["type"] == kind and c["status"] == status for c in commands
                            )
                            for status in (
                                "completed",
                                "uncertain",
                                "failed",
                                "queued",
                                "leased",
                                "canceled",
                            )
                        }
                        for kind in ("greet", "resume")
                    }
                    period = "今天" if decision.period == "today" else "本地全部历史"
                    scope = {"account": "", "conversation": "、当前对话", "task": "、当前搜索任务"}[
                        decision.scope
                    ]
                    as_of = now()
                    lines = [
                        f"当前 BOSS 账号（{period}{scope}，截至 {as_of[:19].replace('T', ' ')}）："
                    ]
                    for kind, label in (("greet", "招呼"), ("resume", "简历附件投递")):
                        counts = stats[kind]
                        lines.append(
                            f"{label}：已确认成功 {counts['completed']} 条，结果待核实 {counts['uncertain']} 条，失败 {counts['failed']} 条，排队 {counts['queued']} 条，执行中 {counts['leased']} 条。"
                        )
                    lines.append(
                        "招呼成功与简历附件投递分别统计；待核实不计为成功。以上仅包含本工具记录，BOSS 站内手动操作及其他账号不计入。"
                    )
                    quota = await self.service.quota(session)
                    if decision.period == "today" and decision.scope == "account":
                        lines.append(
                            f"本工具今日已确认沟通 {quota['confirmed']}/{quota['limit']} 位，"
                            f"距离确认目标还差 {max(0, quota['limit'] - quota['confirmed'])} 位。"
                            "找到岗位不计为沟通成功；待核实可能已触发平台默认招呼，"
                            "这个差额不是平台剩余额度。"
                        )
                    platform = quota.get("platform")
                    if platform:
                        lines.append(
                            f"BOSS 站内今日计数（账号全局，上次读取 {platform['observedAt']}）："
                            f"已沟通 {platform['used'] if platform['used'] is not None else '未知'} 位，"
                            f"剩余 {platform['remaining'] if platform['remaining'] is not None else '未知'} 位。"
                            "这是页面上次读取值，不是实时核实；与本工具发送记录分别统计。"
                        )
                    else:
                        lines.append(
                            "尚未读取到 BOSS 站内今日计数，无法根据本地记录确认平台剩余额度。"
                        )
                    text.append("\n".join(lines))
                    results.append(
                        {
                            "tool": "get_application_status",
                            "period": decision.period,
                            "scope": decision.scope,
                            "asOf": as_of,
                            "counts": stats,
                            "platformQuota": platform,
                        }
                    )
        return "\n\n".join(text), results
