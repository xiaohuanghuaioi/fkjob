"""Checkpointed ReAct loop around durable, batched browser commands.

Graph: observe -> decide -> act -> interrupt(batch + JD) -> observe.
Browser execution and checkpoints use separate databases. An idempotent tool-call
key makes replay safe across a crash between command commit and graph checkpoint.
"""

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.ai.search_tools import FinishSearch, SearchBatch
from app.ai.tool_responses import ToolResponseError, trim_tool_history
from app.domain.schemas import SearchPlan
from app.infra.db import command_items, event, get, items, now, put, require, trace
from app.infra.diagnostics import error_details

if TYPE_CHECKING:
    from app.domain.service import JobService

logger = logging.getLogger("fkjob.agent")
ACTIVE = {"queued", "in_progress"}
MAX_ROUNDS = 60
MAX_CORRECTIONS = 3


class AgentState(TypedDict, total=False):
    taskId: str
    round: int
    cycleStartSearchCount: int
    cycleNotice: str
    attempts: int
    observation: dict[str, Any]
    history: list[dict[str, Any]]
    decision: dict[str, Any]
    phase: str
    commandId: str
    reason: str


class AgentStopped(Exception):
    """Task paused, canceled, deleted or browser disconnected during a model call."""


class SearchAgent:
    def __init__(self, jobs: "JobService") -> None:
        self.jobs = jobs
        self.checkpoints = jobs.config.data_dir / "agent-checkpoints.sqlite3"
        self.locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def managed(task: dict[str, Any]) -> bool:
        return task.get("agentRuntime") == "langgraph"

    async def observe(self, state: AgentState) -> AgentState:
        async with self.jobs.db.read() as s:
            task = await require(s, "task", state["taskId"])
            if task["status"] not in ACTIVE or not self.jobs.bridge_state()["ready"]:
                raise AgentStopped()
            plan = SearchPlan.model_validate(task["searchPlan"])
            search = await require(s, "search_state", task["id"])
            commands = await command_items(s, task_id=task["id"], types=("search", "detail"))
            searches = sorted(
                (c for c in commands if c["type"] == "search"), key=lambda c: c["createdAt"]
            )
            last = searches[-1] if searches else None
            progress = task["searchProgress"]
            prior = state.get("observation", {}).get("progress", {}).get("found", 0)
            verified = max(0, progress["found"] - prior)
            details = [
                c
                for c in commands
                if last
                and c["type"] == "detail"
                and c["createdAt"] >= last["createdAt"]
                and c["status"] == "completed"
            ]
            all_jobs = {j["id"]: j for j in await items(s, "job")} if details else {}
            rejected = [
                all_jobs[c["jobId"]]
                for c in details
                if c.get("jobId") in all_jobs and c["jobId"] not in search["accepted"]
            ]
            cycle_start = state.get("cycleStartSearchCount", 0)
            cycle_batches = max(0, len(searches) - cycle_start)
            active = self.jobs.search.active_path(search)
            observation = {
                "request": task["prompt"],
                "hardPlan": task["searchPlan"],
                "epoch": task.get("agentEpoch", 0),
                "progress": progress,
                "allowedGroups": [g.id for g in self.jobs.search.allowed_groups(plan, search)],
                "lockedPath": (
                    {"groupId": active["groupId"], "query": active["query"]}
                    if active and not active.get("deferred") and not self.jobs.search.rotates(plan)
                    else None
                ),
                "recommendedQueries": {
                    g.id: choice["query"]
                    for g in plan.groups
                    if (choice := self.jobs.search.continuation(search, g.id))
                },
                "cycleNotice": "",
                "queries": {
                    g.id: [
                        {**q, "query": q.get("query", g.queries[i] if i < len(g.queries) else "")}
                        for i, q in enumerate(search["queries"][g.id])
                    ]
                    for g in plan.groups
                },
                "lastBatch": (
                    {
                        "query": last["args"]["query"],
                        "groupId": last["args"]["groupId"],
                        "newVerified": verified,
                        "detailsRead": len(details),
                        "detailsRejected": len(rejected),
                        "rejectedSamples": [
                            {k: j[k][:160] for k in ("title", "city", "salaryText", "description")}
                            for j in rejected[:3]
                        ],
                        "pageResult": (last.get("result") or {}).get("meta") or {},
                        "totalExaminedUnique": len(search["seenIds"]),
                    }
                    if last
                    else None
                ),
                "batchesRemaining": max(0, MAX_ROUNDS - cycle_batches),
            }
        history = list(state.get("history", []))
        await self.jobs.db.trace(task["id"], "agent.observation", {"observation": observation})
        if state.get("phase") == "waiting":
            decision = state["decision"]
            history.extend(self.tool_result(decision, observation["lastBatch"]))
        complete = progress["found"] >= progress["target"]
        limited = cycle_batches >= MAX_ROUNDS and not complete
        cycle_notice = (
            f"上一轮已读取{MAX_ROUNDS}批，进度已保存；现在自动继续下一轮，保留现有分组、关键词和去重状态。"
            if limited
            else ""
        )
        if cycle_notice:
            observation["cycleNotice"] = cycle_notice
            observation["batchesRemaining"] = MAX_ROUNDS
        return {
            "observation": observation,
            "history": trim_tool_history(history),
            "round": len(searches) + 1,
            "cycleStartSearchCount": len(searches) if limited else cycle_start,
            "cycleNotice": cycle_notice,
            "attempts": 0,
            "phase": "finish" if complete else "decide",
            "reason": "已收齐全部分组" if complete else cycle_notice,
        }

    async def decide(self, state: AgentState) -> AgentState:
        task_id = state["taskId"]
        async with self.jobs.db.transaction() as s:
            task = await require(s, "task", task_id)
            self.check_current(task, state)
            if path := state["observation"].get("lockedPath"):
                arguments = {**path, "reason": "从已保存的位置继续读取当前搜索结果"}
                call_id = f"continue-{task_id}-{state['round']}"
                trace(
                    s,
                    task_id,
                    "agent.decision",
                    {
                        "source": "saved_path",
                        "arguments": arguments,
                        "round": state["round"],
                        "epoch": task.get("agentEpoch", 0),
                    },
                )
                return {
                    "attempts": state.get("attempts", 0) + 1,
                    "phase": "act",
                    "decision": {
                        "name": "search_jobs",
                        "arguments": arguments,
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {
                                        "name": "search_jobs",
                                        "arguments": json.dumps(arguments, ensure_ascii=False),
                                    },
                                }
                            ],
                        },
                    },
                }
            task.update(
                status="in_progress",
                stage="agent",
                message="正在根据上一批结果决定下一步搜索",
                updatedAt=now(),
            )
            await put(s, "task", task)
            settings = await require(s, "meta", "settings")
            trace(
                s,
                task_id,
                "agent.model_input",
                {
                    "model": settings["model"],
                    "observation": state["observation"],
                    "history": state.get("history", []),
                    "round": state["round"],
                    "epoch": task.get("agentEpoch", 0),
                },
            )
        # Never await a remote model while holding the serialized SQLite writer.
        start = time.monotonic()
        try:
            decision = await self.jobs.provider.search_decision(
                settings, state["observation"], state.get("history", [])
            )
        except ToolResponseError as exc:
            async with self.jobs.db.transaction() as s:
                task = await require(s, "task", task_id)
                self.check_current(task, state)
                await put(
                    s,
                    "agent_call",
                    {
                        "id": f"{task_id}:{task.get('agentEpoch', 0)}:{state['round']}:failed:{now()}",
                        "taskId": task_id,
                        "round": state["round"],
                        "at": now(),
                        "status": "failed",
                        "errorCode": "MODEL_TOOL_RESPONSE_INVALID",
                        "durationMs": round((time.monotonic() - start) * 1000),
                        "model": settings["model"],
                        "diagnostics": exc.diagnostics,
                    },
                )
            raise
        duration = round((time.monotonic() - start) * 1000)
        attempt = state.get("attempts", 0) + 1
        async with self.jobs.db.transaction() as s:
            task = await require(s, "task", task_id)
            self.check_current(task, state)
            trace(
                s,
                task_id,
                "agent.decision",
                {
                    "source": "model",
                    "output": decision,
                    "durationMs": duration,
                    "round": state["round"],
                    "attempt": attempt,
                    "epoch": task.get("agentEpoch", 0),
                },
            )
            await put(
                s,
                "agent_call",
                {
                    "id": f"{task_id}:{state['round']}:{attempt}",
                    "taskId": task_id,
                    "round": state["round"],
                    "at": now(),
                    "durationMs": duration,
                    "model": decision.get("model", settings["model"]),
                    "usage": decision.get("usage", {}),
                    "output": decision,
                },
            )
            task["agent"] = {
                "framework": "langgraph",
                "round": state["round"],
                "model": settings["model"],
                "lastDecisionMs": duration,
                "usage": decision.get("usage", {}),
            }
            await put(s, "task", task)
        return {"decision": decision, "attempts": attempt, "phase": "act"}

    def check_current(self, task: dict[str, Any], state: AgentState) -> None:
        if (
            task["status"] not in ACTIVE
            or task.get("conversationDeletedAt")
            or not self.jobs.bridge_state()["ready"]
            or task.get("agentEpoch", 0) != state["observation"]["epoch"]
        ):
            raise AgentStopped()

    @staticmethod
    def tool_result(decision: dict[str, Any], output: Any) -> list[dict[str, Any]]:
        message = decision["message"]
        calls = message["tool_calls"]
        selected = decision.get("selectedToolCallId", calls[0]["id"])
        return [
            message,
            *[
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(
                        output
                        if call["id"] == selected
                        else {
                            "status": "deferred",
                            "executed": False,
                            "reason": "浏览器按批串行读取；本调用尚未执行。下一轮根据最新缺口和轮换规则重新选择。",
                        },
                        ensure_ascii=False,
                    ),
                }
                for call in calls
            ],
        ]

    async def act(self, state: AgentState) -> AgentState:
        decision = state["decision"]
        async with self.jobs.db.transaction() as s:
            task = await require(s, "task", state["taskId"])
            self.check_current(task, state)
            try:
                if decision["name"] == "search_jobs":
                    arguments = SearchBatch.model_validate(decision["arguments"])
                    call_id = f"{task['id']}:{state['round']}:{state['attempts']}"
                    command = await self.jobs.search.schedule_selected(
                        s, task, arguments.groupId, arguments.query, call_id
                    )
                    task.update(
                        stage="search",
                        message=f"下一批搜索：{command['args']['query']}。{arguments.reason}",
                        updatedAt=now(),
                    )
                    await put(s, "task", task)
                    event(s, task["id"], "agent.tool", task["message"])
                    return {"phase": "waiting", "commandId": command["id"]}
                if decision["name"] != "finish_search":
                    raise ValueError("只允许 search_jobs 和 finish_search 工具")
                finish = FinishSearch.model_validate(decision["arguments"])
                plan = SearchPlan.model_validate(task["searchPlan"])
                search = await require(s, "search_state", task["id"])
                if any(
                    q.get("deferred") and not q["exhausted"]
                    for choices in search["queries"].values()
                    for q in choices
                ):
                    raise ValueError(
                        "部分搜索页无法继续推进，只能说明当前路径受阻，不能认定没有岗位；"
                        "请等待页面恢复或用户明确要求切换"
                    )
                if any(
                    self.jobs.search.has_unexhausted_query(group, search)
                    for group in self.jobs.search.allowed_groups(plan, search)
                ):
                    raise ValueError("仍有可用搜索方向或关键词，请继续搜索，不能提前结束")
                return {"phase": "finish", "reason": finish.reason}
            except ValueError as exc:
                trace(
                    s,
                    task["id"],
                    "agent.tool_validation_error",
                    {
                        "decision": decision,
                        "error": error_details(exc),
                        "round": state["round"],
                        "attempt": state["attempts"],
                    },
                )
                feedback = str(exc)[:800]
                event(s, task["id"], "agent.tool_rejected", feedback)
                if state["attempts"] >= MAX_CORRECTIONS:
                    # Leave the graph at this node; explicit resume reruns observation.
                    task.update(
                        status="required_action",
                        stage="agent_error",
                        message="模型连续选择了无效行动，已暂停：" + feedback,
                        updatedAt=now(),
                    )
                    await put(s, "task", task)
                    return {"phase": "paused"}
                history = state.get("history", []) + self.tool_result(decision, {"error": feedback})
                return {"phase": "decide", "history": trim_tool_history(history)}

    async def wait(self, state: AgentState) -> AgentState:
        interrupt({"type": "browser_batch", "commandId": state.get("commandId")})
        return {}

    async def finish(self, state: AgentState) -> AgentState:
        async with self.jobs.db.transaction() as s:
            task = await require(s, "task", state["taskId"])
            if task["status"] == "completed":
                return {"phase": "done"}
            self.check_current(task, state)
            task["agentConclusion"] = state["reason"]
            event(s, task["id"], "agent.finished", state["reason"])
            await self.jobs.finish_task(s, task)
        return {"phase": "done"}

    def graph(self, saver: AsyncSqliteSaver) -> Any:
        graph = StateGraph(AgentState)
        graph.add_node("observe", self.observe)
        graph.add_node("decide", self.decide)
        graph.add_node("act", self.act)
        graph.add_node("wait", self.wait)
        graph.add_node("finish", self.finish)
        graph.add_edge(START, "observe")
        graph.add_conditional_edges(
            "observe", lambda s: s["phase"], {"decide": "decide", "finish": "finish"}
        )
        graph.add_edge("decide", "act")
        graph.add_conditional_edges(
            "act",
            lambda s: s["phase"],
            {"waiting": "wait", "decide": "decide", "finish": "finish", "paused": "wait"},
        )
        graph.add_edge("wait", "observe")
        graph.add_edge("finish", END)
        return graph.compile(checkpointer=saver)

    async def step(self, task_id: str) -> None:
        lock = self.locks.setdefault(task_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            async with self.jobs.db.read() as s:
                task = await get(s, "task", task_id)
                if (
                    not task
                    or not self.managed(task)
                    or task["status"] not in ACTIVE
                    or not self.jobs.bridge_state()["ready"]
                ):
                    return
                if await command_items(
                    s,
                    task_id=task_id,
                    types=("search", "detail"),
                    statuses=("queued", "leased", "failed"),
                ):
                    return
            try:
                async with AsyncSqliteSaver.from_conn_string(str(self.checkpoints)) as saver:
                    graph = self.graph(saver)
                    config = {"configurable": {"thread_id": task_id}, "recursion_limit": 32}
                    snapshot = await graph.aget_state(config)
                    if snapshot.values and snapshot.values.get("observation", {}).get(
                        "epoch"
                    ) != task.get("agentEpoch", 0):
                        # Re-observe after pause/resume instead of replaying a stale model action.
                        await graph.aupdate_state(config, {"phase": "reset"}, as_node="wait")
                        snapshot = await graph.aget_state(config)
                    if snapshot.interrupts:
                        value: Any = Command(resume=True)
                    elif snapshot.values:
                        value = None
                    else:
                        value = {"taskId": task_id, "history": [], "round": 0}
                    await graph.ainvoke(value, config)
            except AgentStopped:
                return
            except Exception as exc:
                logger.warning("Agent %s paused (%s)", task_id, type(exc).__name__)
                await self.jobs.db.trace(
                    task_id, "agent.error_detail", {"error": error_details(exc)}
                )
                async with self.jobs.db.transaction() as s:
                    current = await get(s, "task", task_id)
                    if current and current["status"] in ACTIVE:
                        message = (
                            str(exc)[:500] if isinstance(exc, ValueError) else type(exc).__name__
                        )
                        current.update(
                            status="required_action",
                            stage="agent_error",
                            message="Agent决策失败，进度已保留；检查模型设置后点击继续：" + message,
                            updatedAt=now(),
                        )
                        await put(s, "task", current)
                        event(s, task_id, "agent.error", current["message"])

    async def loop(self) -> None:
        """Wake on database commits; no remote calls or periodic dashboard polling at idle."""
        running: dict[str, asyncio.Task[None]] = {}
        try:
            while True:
                generation = self.jobs.db.generation
                async with self.jobs.db.read() as s:
                    tasks = {t["id"]: t for t in await items(s, "task") if self.managed(t)}
                    commands = await command_items(
                        s, types=("search", "detail"), statuses=("queued", "leased", "failed")
                    )
                busy = {c["taskId"] for c in commands}
                for id, worker in list(running.items()):
                    if worker.done():
                        del running[id]
                    elif tasks.get(id, {}).get("status") not in ACTIVE:
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)
                        del running[id]
                if self.jobs.bridge_state()["ready"]:
                    for id, task in tasks.items():
                        if (
                            task["status"] in ACTIVE
                            and id not in busy
                            and id not in running
                            and len(running) < 3
                        ):
                            worker = asyncio.create_task(self.step(id))
                            worker.add_done_callback(lambda _: self.jobs.db.notify())
                            running[id] = worker
                await self.jobs.db.wait_for_change(generation, timeout=30)
        finally:
            for worker in running.values():
                worker.cancel()
            await asyncio.gather(*running.values(), return_exceptions=True)
