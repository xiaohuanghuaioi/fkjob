"""Conversational routing and read-only tools for the job-search agent."""

import asyncio
import json
import logging
import time
from collections import Counter
from contextlib import suppress
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.chat_tools import SPECS
from app.domain import contact_batches
from app.domain.contact_status import contact_reply_error
from app.domain.schemas import Input, MessageInput, TaskInput
from app.domain.search_status import resumable_search, search_reply_error
from app.infra.db import Quota, boss_account_key, command_items, get, items, now, put, require

if TYPE_CHECKING:
    from app.domain.service import JobService


class ChatDecision(Input):
    action: Literal["search", "switch_search", "resume_task", "read_status", "reply", "tools"]
    sections: list[Literal["applications", "contact_batches", "tasks", "capabilities"]] = Field(
        default_factory=list, max_length=4
    )
    period: Literal["all", "today"] = "all"
    scope: Literal["account", "conversation", "task"] = "account"
    text: str = Field(default="", max_length=16000)
    tool_message: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_action(self) -> "ChatDecision":
        if self.action == "read_status" and not self.sections:
            raise ValueError("查询状态必须选择工具")
        if self.action == "reply" and not self.text.strip():
            raise ValueError("回复内容不能为空")
        return self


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
            connector = value.connector or conversation.get("connector")
            if not connector:
                previous = sorted(
                    (
                        task
                        for task in await items(session, "task")
                        if task.get("conversationId", task["id"]) == cid
                        and task["mode"] == value.mode
                    ),
                    key=lambda task: task["createdAt"],
                )
                connector = (previous[-1].get("source") if previous else None) or "boss"
            conversation["connector"] = connector
            conversation["updatedAt"] = at
            await put(session, "conversation", conversation)
            turn = {
                "id": tid,
                "conversationId": cid,
                "input": value.model_dump(),
                "connector": connector,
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
                for k, v in {
                    **turn["input"],
                    "connector": turn.get("connector", turn["input"].get("connector")),
                    "conversationId": turn["conversationId"],
                }.items()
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
        assert value.conversationId is not None
        conversation_id = value.conversationId
        history = await self.service.conversation(value.conversationId or "")
        settings = await self.service.settings(True)
        if not settings.get("encryptedKey"):
            raise ValueError("请先在设置中配置模型 API Key，再发送消息")
        turn_at = next(m["at"] for m in history["messages"] if m.get("turnId") == tid)
        previous_task = next(
            (task for task in reversed(history["tasks"]) if task["mode"] == value.mode), None
        )
        connector = (
            value.connector
            or history.get("connector")
            or (previous_task.get("source") if previous_task else None)
            or "boss"
        )
        value = value.model_copy(update={"connector": connector})
        platform_tasks = [
            task
            for task in history["tasks"]
            if task["mode"] == value.mode and task.get("source", "boss") == connector
        ]
        latest_task = platform_tasks[-1] if platform_tasks else None
        resumable = resumable_search(platform_tasks)
        async with self.service.db.read() as session:
            account = await boss_account_key(session)
            commands = await command_items(session, types=("greet",))
            task_ids = {t["id"] for t in platform_tasks}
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
        context: dict[str, Any] = {
            "connector": connector,
            "allowedActions": ["search", "read_status", "reply"]
            + (["resume_task"] if resumable else [])
            + (["switch_search"] if connector == "boss" and resumable else []),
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
        }
        async with self.service.db.read() as session:
            turn = await require(session, "chat_turn", tid)
            tool_history = list(turn.get("toolHistory", []))
            tool_results = list(turn.get("toolResults", []))
        operation_done = any(
            r["tool"] in {"search_jobs", "schedule_search", "switch_search", "resume_task"}
            and r.get("ok")
            for r in tool_results
        )
        task_result = next(
            (
                {
                    "kind": "search",
                    "id": r["task"]["id"],
                    "conversationId": value.conversationId,
                    "task": r["task"],
                }
                for r in reversed(tool_results)
                if r["tool"] in {"search_jobs", "schedule_search", "switch_search"} and r.get("ok")
            ),
            None,
        )
        task_id = next(
            (r["task"]["id"] for r in reversed(tool_results) if r.get("ok") and r.get("task")),
            None,
        )
        reply_rejections = 0
        for _ in range(8):
            # Refresh authoritative search state as well as contact totals. A previous
            # assistant message is never proof that a search exists or was resumed.
            fresh_history = await self.service.conversation(conversation_id)
            platform_tasks = [
                task
                for task in fresh_history["tasks"]
                if task["mode"] == value.mode and task.get("source", "boss") == connector
            ]
            latest_task = platform_tasks[-1] if platform_tasks else None
            resumable = resumable_search(platform_tasks)
            context["latestSearch"] = latest_task
            context["currentTime"] = {"at": now(), "timezone": "Asia/Shanghai"}
            context["resumableSearchId"] = resumable["id"] if resumable else None
            context["toolHistory"] = tool_history
            if operation_done:
                context["allowedActions"] = ["read_status", "reply"]
            else:
                context["allowedActions"] = ["search", "read_status", "reply"] + (
                    ["resume_task"] + (["switch_search"] if connector == "boss" else [])
                    if resumable
                    else []
                )
            # Refresh on every model step, including retries and short follow-ups
            # such as "还是78个吗".  This reads local records, never the BOSS page.
            # Do not infer whether a live query is needed from user keywords.
            if connector == "boss" and value.mode == "live":
                error, records = await self.read_status(
                    ChatDecision(
                        action="read_status",
                        sections=["applications", "contact_batches"],
                        period="today",
                        scope="account",
                    ),
                    value,
                )
                context["currentContactStatus"] = {
                    "asOf": now(),
                    "timezone": "Asia/Shanghai",
                    "records": records,
                    "unavailable": error,
                }
                async with self.service.db.transaction() as session:
                    turn = await require(session, "chat_turn", tid)
                    turn["contactStatusSnapshot"] = context["currentContactStatus"]
                    await put(session, "chat_turn", turn)
            last_publish = 0.0

            async def publish(text: str) -> None:
                nonlocal last_publish
                if contact_reply_error(
                    text, context.get("currentContactStatus"), tool_results
                ) or search_reply_error(text, context.get("latestSearch"), tool_results):
                    return
                # First text is immediate; coalesce very fast model chunks to
                # at most 20 persisted UI updates per second.
                clock = time.monotonic()
                if text and clock - last_publish < 0.05:
                    return
                await self.stream_reply(tid, text)
                last_publish = clock if text else 0.0

            decision = await self.service.provider.route_message(
                settings, value.prompt, deepcopy(context), on_text=publish
            )
            if decision.action == "reply":
                search_feedback = search_reply_error(decision.text, latest_task, tool_results)
                feedback = search_feedback or contact_reply_error(
                    decision.text, context.get("currentContactStatus"), tool_results
                )
                if feedback:
                    await publish("")
                    reply_rejections += 1
                    if reply_rejections >= 2:
                        raise ValueError(
                            "回复没有真实搜索执行记录支持，已拦截虚假执行结果，请重试"
                            if search_feedback
                            else "统计回复与本轮发送记录不一致，已拦截错误数字，请重试"
                        )
                    context[
                        "searchStatusFeedback" if search_feedback else "contactStatusFeedback"
                    ] = feedback
                    context["requireTool"] = bool(search_feedback)
                    continue
                result = await self.save_reply(
                    tid, decision.text, tool_results=tool_results, task_id=task_id
                )
                if task_result:
                    async with self.service.db.transaction() as session:
                        turn = await require(session, "chat_turn", tid)
                        turn["result"] = task_result
                        await put(session, "chat_turn", turn)
                    return task_result
                return result
            if decision.action != "tools":
                raise ValueError("模型必须返回回复或原生工具调用")
            await publish("")
            context["requireTool"] = False
            message = decision.tool_message
            tool_history.append(message)
            for call in message["tool_calls"]:
                name = call["function"]["name"]
                try:
                    async with self.service.db.read() as session:
                        await self.service._conversation(session, conversation_id)
                    arguments = json.loads(call["function"]["arguments"])
                    if name not in SPECS:
                        raise ValueError("未知工具")
                    args = SPECS[name][1].model_validate(arguments).model_dump()
                    if name in {"search_jobs", "schedule_search", "switch_search", "resume_task"}:
                        action = "search" if name in {"search_jobs", "schedule_search"} else name
                        if operation_done or action not in context["allowedActions"]:
                            raise ValueError(
                                "该操作当前不可执行；请查询进度或按用户的新要求选择其他工具"
                            )
                        output = await self.execute_search_tool(
                            name, value, tid, resumable, platform_tasks, args
                        )
                        if output.get("ok"):
                            operation_done = True
                            task_id = output["task"]["id"]
                            if name != "resume_task":
                                task_result = {
                                    "kind": "search",
                                    "id": task_id,
                                    "conversationId": value.conversationId,
                                    "task": output["task"],
                                }
                    else:
                        output = await self.read_tool(name, args, value, connector)
                except ValueError as exc:
                    output = {"ok": False, "error": str(exc)}
                receipt = {"tool": name, **output}
                tool_results.append(receipt)
                tool_history.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(output, ensure_ascii=False),
                    }
                )
            async with self.service.db.transaction() as session:
                turn = await require(session, "chat_turn", tid)
                turn.update(toolHistory=tool_history, toolResults=tool_results)
                await put(session, "chat_turn", turn)
                answer = await get(session, "message", "assistant_" + tid)
                if answer:
                    answer["toolResults"] = tool_results
                    await put(session, "message", answer)
        raise ValueError("本轮已达到 8 轮工具调用上限，已保留查询和操作记录，请缩小问题后重试")

    async def stream_reply(self, tid: str, text: str) -> None:
        """Persist a cumulative snapshot for the existing resumable SSE channel."""
        async with self.service.db.transaction() as session:
            answer = await get(session, "message", "assistant_" + tid)
            if not answer:
                raise ValueError("对话已删除，停止生成回复")
            if answer.get("status") != "in_progress":
                raise ValueError("消息已停止，停止生成回复")
            answer["text"] = text
            await put(session, "message", answer)

    async def execute_search_tool(
        self,
        name: str,
        value: TaskInput,
        tid: str,
        resumable: dict[str, Any] | None,
        platform_tasks: list[dict[str, Any]],
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if name == "schedule_search":
            value = value.model_copy(update={"scheduledAt": (arguments or {})["startAt"]})
        if name == "resume_task":
            if not resumable:
                raise ValueError("当前对话没有可继续的搜索任务")
            task = await self.service.resume_task(resumable["id"])
        else:
            switching = name == "switch_search"
            # A search and its user-message linkage commit together. Retrying a
            # failed model reply must never create a second search for this turn.
            async with self.service.db.read() as session:
                user = await require(session, "message", "user_" + tid)
                existing_task = (
                    await get(session, "task", user["runId"]) if user.get("runId") else None
                )
            if existing_task:
                task = existing_task
            else:
                if (
                    name != "schedule_search"
                    and not switching
                    and any(t["status"] in {"queued", "in_progress"} for t in platform_tasks)
                ):
                    return {"ok": False, "message": "当前对话的搜索仍在执行，请先查询进度"}
                if switching and not resumable:
                    raise ValueError("当前对话没有可切换的搜索")
                task = await self.service.create_task(
                    value,
                    chat_turn=tid,
                    source=value.connector or "boss",
                    replace_search_id=resumable["id"] if switching and resumable else None,
                )
        return {"ok": True, "task": task}

    async def read_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        value: TaskInput,
        connector: str,
    ) -> dict[str, Any]:
        if name == "get_current_time":
            at = now()
            return {"ok": True, "date": at[:10], "at": at, "timezone": "Asia/Shanghai"}
        if name == "get_capabilities":
            from app.domain.connectors import search_capabilities

            return {
                "ok": True,
                "capabilities": search_capabilities(connector),
                "connection": {
                    k: self.service.bridge_state().get(k)
                    for k in ("connected", "ready", "armed", "message")
                }
                if connector == "boss"
                else None,
                "pacing": self.service.pacing_state() if connector == "boss" else None,
                "sending": "需要在界面明确授权，聊天工具不会发送或重发",
            }
        if connector != "boss" and name in {"get_application_status", "get_contact_batch"}:
            return {
                "ok": False,
                "error": "当前选中猎聘，本工具仅提供 BOSS 发送统计，不能当作猎聘结果",
            }
        section_by_tool: dict[
            str, Literal["applications", "tasks", "contact_batches", "capabilities"]
        ] = {
            "get_application_status": "applications",
            "get_task_status": "tasks",
            "get_contact_batch": "contact_batches",
        }
        text, records = await self.read_status(
            ChatDecision(action="read_status", sections=[section_by_tool[name]], **arguments), value
        )
        if not records:
            return {"ok": False, "error": text}
        return {"ok": True, **{k: v for k, v in records[0].items() if k != "tool"}}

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
            if error and answer.get("text"):
                text = answer["text"] + "\n\n" + text
            answer.update(
                text=text,
                status=turn["status"],
                error=error,
                toolResults=tool_results
                if tool_results is not None
                else turn.get("toolResults", []),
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
        answer["runId"] = task["id"]
        await put(session, "message", answer)
        turn.update(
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
        """Return facts to the model. The error string is used only when facts are unavailable."""
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        async with self.service.db.read() as session:
            tasks = await items(session, "task")
            jobs = await items(session, "job")
            current = await boss_account_key(session)
            scoped_tasks = [
                t
                for t in tasks
                if t["mode"] == value.mode
                and t.get("source", "boss") == (value.connector or "boss")
                and not t.get("conversationDeletedAt")
                and (
                    decision.scope == "account"
                    or t.get("conversationId", t["id"]) == value.conversationId
                )
            ]
            if decision.scope == "task":
                scoped_tasks = sorted(scoped_tasks, key=lambda t: t["createdAt"])[-1:]
            scoped_ids = {t["id"] for t in scoped_tasks}
            for section in dict.fromkeys(decision.sections):
                if section == "capabilities":
                    from app.domain.connectors import search_capabilities

                    results.append(
                        {
                            "tool": "get_capabilities",
                            "capabilities": search_capabilities(value.connector or "boss"),
                        }
                    )
                    continue
                if section == "tasks":
                    recent = sorted(scoped_tasks, key=lambda t: t["createdAt"], reverse=True)[:3]
                    facts = []
                    for task in recent:
                        related = [
                            j
                            for j in jobs
                            if task["id"] in j.get("taskIds", []) and not j.get("archived")
                        ]
                        facts.append(
                            {
                                **{
                                    k: task.get(k)
                                    for k in (
                                        "id",
                                        "prompt",
                                        "status",
                                        "stage",
                                        "error",
                                        "createdAt",
                                        "updatedAt",
                                        "scheduledAt",
                                        "scheduleTriggeredAt",
                                        "searchPlan",
                                        "criteria",
                                    )
                                },
                                "collected": len(related),
                                "eligible": sum(
                                    bool(j.get("match", {}).get("eligible")) for j in related
                                ),
                                # Completed summaries can predate exclusions; use the counts above.
                                "message": task.get("message")
                                if task["status"] != "completed"
                                else None,
                            }
                        )
                    results.append(
                        {
                            "tool": "get_task_status",
                            "taskIds": [t["id"] for t in recent],
                            "tasks": facts,
                            "asOf": now(),
                        }
                    )
                    continue
                if value.mode != "live":
                    errors.append("当前是演示会话，演示数据不计入 BOSS 真实发送统计。")
                    continue
                if not current:
                    errors.append(
                        "尚未识别当前 BOSS 账号，请连接并登录后查询。无法归属账号的记录不会计入。"
                    )
                    continue
                if decision.scope != "account" and not scoped_tasks:
                    errors.append("当前对话还没有搜索任务，无法查询这一批的发送记录。")
                    continue
                if section == "contact_batches":
                    commands = await command_items(session, types=("greet",))
                    batches = [
                        b
                        for b in await items(session, "contact_batch")
                        if b["mode"] == value.mode
                        and contact_batches.account_key(b, commands) == current
                        and (decision.scope == "account" or b["taskId"] in scoped_ids)
                        and (decision.period != "today" or b["createdAt"][:10] == now()[:10])
                    ]
                    if not batches:
                        errors.append("当前范围没有可归属的发送批次记录。")
                        continue
                    batch = max(batches, key=lambda b: b["createdAt"])
                    rows = contact_batches.explain_skips(batch, jobs, commands)
                    results.append(
                        {
                            "tool": "get_contact_batch",
                            "batchId": batch["id"],
                            "counts": batch["counts"],
                            "status": batch.get("status"),
                            "createdAt": batch["createdAt"],
                            "updatedAt": batch.get("updatedAt"),
                            "skipReasons": dict(Counter(row["reasonCode"] for row in rows)),
                            "skippedItems": rows,
                            "unsuccessfulItems": [
                                {
                                    k: row.get(k)
                                    for k in ("jobId", "company", "title", "status", "message")
                                }
                                for row in batch["items"]
                                if row["status"] in {"failed", "uncertain", "canceled"}
                            ],
                            "asOf": now(),
                        }
                    )
                    continue
                job_map = {j["id"]: j for j in jobs}
                task_map = {t["id"]: t for t in tasks}
                quota_days = {
                    q.command_id: q.day for q in (await session.scalars(select(Quota))).all()
                }
                commands = []
                for cmd in await command_items(session, types=("greet", "resume")):
                    source = job_map.get(cmd.get("jobId")) or task_map.get(cmd.get("taskId"))
                    if (
                        cmd.get("accountKey") != current
                        or not source
                        or source.get("mode") != "live"
                    ):
                        continue
                    if decision.scope != "account" and cmd.get("taskId") not in scoped_ids:
                        continue
                    day = quota_days.get(cmd["id"], (cmd.get("leasedAt") or cmd["createdAt"])[:10])
                    if decision.period == "today" and day != now()[:10]:
                        continue
                    commands.append(cmd)
                stats = {
                    kind: {
                        status: sum(c["type"] == kind and c["status"] == status for c in commands)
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
                quota = await self.service.quota(session)
                platform = quota.get("platform")
                results.append(
                    {
                        "tool": "get_application_status",
                        "period": decision.period,
                        "scope": decision.scope,
                        "asOf": now(),
                        "timezone": "Asia/Shanghai",
                        "counts": stats,
                        "localQuota": {
                            "day": now()[:10],
                            **{k: quota.get(k) for k in ("confirmed", "limit", "uncertain")},
                        },
                        "source": "local_tool_records_only",
                        "platformRemainingKnown": bool(
                            platform and platform.get("remaining") is not None
                        ),
                        "platformQuota": platform,
                    }
                )
        return "；".join(errors), results
