"""Execute model-authored search plans with durable quotas and bounded batch reads."""

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.boss_filters import boss_filters
from app.domain.matching import (
    ai_application_roles,
    company_size_floor,
    job_id,
    literal_role_match,
    rank,
    recipient,
    role_matches,
    salary_range,
    search_filter,
)
from app.domain.schemas import Criteria, JobInput, SearchGroup, SearchPlan
from app.domain.search_cache import (
    DETAIL_TTL,
    LIST_TTL,
    cursor_key,
    detail_snapshot,
    fresh,
    reusable_detail,
)
from app.domain.search_queries import search_query
from app.domain.search_review import request_review
from app.infra.db import (
    boss_account_key,
    command_items,
    event,
    get,
    items,
    now,
    put,
    require,
    trace,
)
from app.infra.diagnostics import error_details

if TYPE_CHECKING:
    from app.domain.service import JobService

AI_TITLE_RULE_VERSION = 2


def job_criteria(task: dict[str, Any], job: dict[str, Any]) -> Criteria:
    raw_plan = task.get("searchPlan") or task.get("liepinSearch", {}).get("plan")
    if raw_plan:
        plan = SearchPlan.model_validate(raw_plan)
        group_id = job.get("searchGroups", {}).get(task["id"])
        group = next((g for g in plan.groups if g.id == group_id), None)
        return plan.criteria(group)
    return Criteria.model_validate(task["criteria"])


def plan_summary(plan: SearchPlan) -> str:
    groups = "；".join(
        f"{g.name} {g.salaryMin:g}–{g.salaryMax:g}K，优先 {g.count} 个" for g in plan.groups
    )
    strategy = "分组轮换收集" if PlannedSearch.rotates(plan) else "优先续读，连续低产出时换词或方向"
    history = "，排除历史岗位" if plan.excludeSeen else "，包含历史岗位"
    company = f"，公司规模至少 {plan.companySizeMin} 人" if plan.companySizeMin else ""
    verification = "，仅列表初筛，完整 JD 未核实" if plan.listOnly else ""
    return (
        f"{plan.city}：{groups}。共 {plan.total} 个，{strategy}{history}{company}{verification}。"
    )


def list_matches(row: dict[str, Any], criteria: Criteria) -> bool:
    return (
        search_filter(row, criteria)
        and (criteria.city == "远程" or criteria.city in row["city"])
        and salary_range(row["salaryText"]) is not None
        and (
            criteria.companySizeMin is None
            or (company_size_floor(row.get("companySizeText", "")) or 0) >= criteria.companySizeMin
        )
    )


class PlannedSearch:
    def __init__(self, service: "JobService") -> None:
        self.service = service

    @staticmethod
    def rotates(plan: SearchPlan) -> bool:
        # Older plans used round_robin by default, without user authorization.
        return plan.strategy == "round_robin" and plan.rotationRequested

    @staticmethod
    def active_path(state: dict[str, Any], group_id: str | None = None) -> dict[str, Any] | None:
        # Derive the current path from persisted batch receipts, including older tasks.
        paths = (
            (group, path)
            for group, choices in state["queries"].items()
            if group_id is None or group == group_id
            for path in choices
            if path.get("lastBatch")
        )
        latest = max(paths, key=lambda pair: pair[1]["lastBatch"].get("at", ""), default=None)
        if latest and not latest[1]["exhausted"]:
            group_id, path = latest
            # A blocked page still needs inspection; low yield only releases
            # the keyword lock and never becomes evidence of exhaustion.
            if path.get("deferred") or not (
                path.get("yielded") or PlannedSearch.group_low_yield(state, group_id)
            ):
                return {"groupId": group_id, **path}
        return None

    async def initialize(self, s: AsyncSession, task: dict[str, Any]) -> dict[str, Any]:
        state = await get(s, "search_state", task["id"])
        if state:
            if not state.get("efficiencyVersion"):
                await self.upgrade_metrics(s, task, state)
            if not state.get("readinessVersion"):
                await self.upgrade_readiness(s, task, state)
            return state
        plan = SearchPlan.model_validate(task["searchPlan"])
        state = {
            "id": task["id"],
            "seenIds": [],
            "pending": {},
            "accepted": {},
            "nextGroup": 0,
            "efficiencyVersion": 1,
            "readinessVersion": 1,
            "aiTitleRuleVersion": AI_TITLE_RULE_VERSION,
            "nextQuery": {g.id: 0 for g in plan.groups},
            "queries": {
                g.id: [
                    {"query": q, "scanned": 0, "exhausted": False, "stopReason": ""}
                    for q in g.queries
                ]
                for g in plan.groups
            },
        }
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)
        return state

    async def upgrade_readiness(
        self, s: AsyncSession, task: dict[str, Any], state: dict[str, Any]
    ) -> None:
        """Repair an in-flight legacy search without changing completed send records."""
        plan = SearchPlan.model_validate(task["searchPlan"])
        profile = await require(s, "meta", "profile")
        blocked = await self.blocked_recipients(s, task, other_tasks_only=True)
        seen: set[str] = set()
        removed = 0
        for accepted_id in list(state["accepted"]):
            job = await get(s, "job", accepted_id)
            group = next((g for g in plan.groups if g.id == state["accepted"][accepted_id]), None)
            if job:
                match = rank(job, plan.criteria(group), profile)
                job["match"] = match
                valid = match["eligible"] and recipient(job) not in blocked | seen
            else:
                valid = False
            if valid and job:
                seen.add(recipient(job))
            else:
                state["accepted"].pop(accepted_id)
                removed += 1
                if job:
                    job["taskIds"] = [tid for tid in job["taskIds"] if tid != task["id"]]
                    job.get("searchGroups", {}).pop(task["id"], None)
                    if not job["taskIds"]:
                        job["archived"] = True
            if job:
                await put(s, "job", job)
        state["readinessVersion"] = 1
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)
        if removed:
            event(
                s,
                task["id"],
                "search.readiness_repaired",
                f"已释放 {removed} 个不合格或招聘方重复的候选名额，继续补找",
            )

    async def upgrade_metrics(
        self, s: AsyncSession, task: dict[str, Any], state: dict[str, Any]
    ) -> None:
        """Seed continuation hints from existing durable reads without rereading BOSS."""
        commands = sorted(
            await command_items(s, task_id=task["id"], types=("search", "detail")),
            key=lambda c: c["createdAt"],
        )
        last_search = None
        for cmd in commands:
            if cmd["type"] == "search":
                last_search = cmd
                if cmd["status"] != "completed":
                    continue
                args = cmd["args"]
                choices = state["queries"].get(args.get("groupId"), [])
                if args.get("queryIndex", -1) not in range(len(choices)):
                    continue
                stats = choices[args["queryIndex"]]
                stats["lastBatch"] = {
                    "commandId": cmd["id"],
                    "at": cmd["createdAt"],
                    "verified": 0,
                    "candidates": 0,
                }
            elif cmd["type"] == "detail" and last_search and cmd["status"] == "completed":
                args = last_search["args"]
                choices = state["queries"].get(args.get("groupId"), [])
                if args.get("queryIndex", -1) not in range(len(choices)):
                    continue
                stats = choices[args["queryIndex"]]
                stats["candidates"] = stats.get("candidates", 0) + 1
                batch = stats.get("lastBatch", {})
                if batch.get("commandId") == last_search["id"]:
                    batch["candidates"] += 1
                    batch["verified"] += int(cmd.get("jobId") in state["accepted"])
                job = await get(s, "job", cmd["jobId"])
                if (
                    job
                    and fresh(cmd.get("createdAt"), DETAIL_TTL)
                    and len(job.get("description", "").strip()) >= 80
                ):
                    await put(
                        s,
                        "job_detail_cache",
                        {
                            "id": job["id"],
                            "data": detail_snapshot(job),
                            "verifiedAt": cmd["createdAt"],
                        },
                    )
        state["efficiencyVersion"] = 1
        await put(s, "search_state", state)

    @staticmethod
    def occupied(state: dict[str, Any], group: SearchGroup) -> int:
        return sum(
            value == group.id
            for assignments in (state["accepted"], state["pending"])
            for value in assignments.values()
        )

    @staticmethod
    def total_occupied(state: dict[str, Any]) -> int:
        return len(state["accepted"]) + len(state["pending"])

    @staticmethod
    def has_unexhausted_query(group: SearchGroup, state: dict[str, Any]) -> bool:
        return any(
            not query["exhausted"] and not query.get("deferred")
            for query in state["queries"][group.id]
        )

    @staticmethod
    def low_yield(group: SearchGroup, state: dict[str, Any]) -> bool:
        return PlannedSearch.group_low_yield(state, group.id)

    @staticmethod
    def group_low_yield(state: dict[str, Any], group_id: str) -> bool:
        recent = (
            state.get("recentBatches", {}).get(group_id)
            or sorted(
                (q["lastBatch"] for q in state["queries"][group_id] if q.get("lastBatch")),
                key=lambda batch: batch.get("at", ""),
                reverse=True,
            )[:2]
        )
        return len(recent) == 2 and all(
            not batch.get("candidates" if batch.get("listOnly") else "verified") for batch in recent
        )

    async def blocked_recipients(
        self, s: AsyncSession, task: dict[str, Any], *, other_tasks_only: bool = False
    ) -> set[str]:
        """A new job from an already contacted recruiter is not a new contact opportunity."""
        if not task["searchPlan"].get("excludeSeen", True):
            return set()
        account = await boss_account_key(s)
        jobs = {j["id"]: j for j in await items(s, "job")}
        return {
            recipient(jobs[c["jobId"]])
            for c in await command_items(
                s, types=("greet",), statuses=("completed", "uncertain", "queued", "leased")
            )
            if (not other_tasks_only or c["taskId"] != task["id"])
            and c.get("accountKey", "") == account
            and c.get("jobId") in jobs
            and jobs[c["jobId"]]["mode"] == task["mode"]
        }

    @staticmethod
    def available_slots(plan: SearchPlan, state: dict[str, Any], group: SearchGroup) -> int:
        remaining = max(0, plan.total - PlannedSearch.total_occupied(state))
        preferred = max(0, group.count - PlannedSearch.occupied(state, group))
        if not PlannedSearch.rotates(plan):
            return min(remaining, preferred) if preferred else remaining
        if preferred:
            return min(remaining, preferred)
        reserved = sum(
            max(0, other.count - PlannedSearch.occupied(state, other))
            for other in plan.groups
            if PlannedSearch.has_unexhausted_query(other, state)
            and not PlannedSearch.low_yield(other, state)
        )
        return max(0, remaining - reserved)

    @staticmethod
    def scan_size(plan: SearchPlan, state: dict[str, Any], group: SearchGroup) -> int:
        """List rows are a scan budget; accepted jobs alone consume target slots."""
        choices = state["queries"][group.id]
        scanned = sum(q.get("scanned", 0) for q in choices)
        candidates = sum(q.get("candidates", 0) for q in choices)
        needed = PlannedSearch.available_slots(plan, state, group)
        if plan.listOnly:
            return min(50, needed * 3)
        baseline = min(plan.batchSize, needed)
        if scanned < plan.batchSize or candidates * 2 >= scanned:
            return baseline
        # Sparse directions need more list cards per model decision, while each
        # page action still obeys the shared pacing gate and bounded read time.
        return min(50, max(baseline, plan.batchSize * 3)) if needed else 0

    @staticmethod
    def continuation(state: dict[str, Any], group_id: str) -> dict[str, Any] | None:
        if PlannedSearch.group_low_yield(state, group_id):
            return None
        choices = state["queries"][group_id]
        productive = [
            q
            for q in choices
            if not q["exhausted"]
            and not q.get("deferred")
            and not q.get("yielded")
            and (
                q.get("lastBatch", {}).get("verified", 0) > 0
                or q.get("lastBatch", {}).get("advanced", False)
                or (q.get("stopReason") == "load_limit" and q.get("lastPosition"))
            )
            and q.get("stopReason") in {"target_reached", "load_limit"}
        ]
        return max(productive, key=lambda q: q["lastBatch"].get("at", ""), default=None)

    async def update_progress(
        self, s: AsyncSession, task: dict[str, Any], state: dict[str, Any]
    ) -> None:
        plan = SearchPlan.model_validate(task["searchPlan"])
        task["searchProgress"] = {
            "target": plan.total,
            "found": len(state["accepted"]),
            "groups": [
                {
                    "id": g.id,
                    "name": g.name,
                    "target": g.count,
                    "found": sum(value == g.id for value in state["accepted"].values()),
                    "pending": sum(value == g.id for value in state["pending"].values()),
                    "scanned": sum(q["scanned"] for q in state["queries"][g.id]),
                    "exhausted": all(q["exhausted"] for q in state["queries"][g.id]),
                    "latestBatch": max(
                        (
                            {
                                "query": q.get("query", ""),
                                **q.get("lastBatch", {}),
                            }
                            for q in state["queries"][g.id]
                            if q.get("lastBatch")
                        ),
                        key=lambda batch: batch.get("at", ""),
                        default=None,
                    ),
                }
                for g in plan.groups
            ],
        }
        task["counts"]["collected"] = len(state["accepted"]) + len(state["pending"])
        task["counts"]["detailed"] = task["counts"]["matched"] = (
            0 if plan.listOnly else len(state["accepted"])
        )
        await put(s, "task", task)

    async def schedule(self, s: AsyncSession, task: dict[str, Any]) -> bool:
        state = await self.initialize(s, task)
        if task["status"] not in {"queued", "in_progress"}:
            return False
        if await command_items(
            s, task_id=task["id"], types=("search", "detail"), statuses=("queued", "leased")
        ):
            return False
        plan = SearchPlan.model_validate(task["searchPlan"])
        for offset in range(len(plan.groups)):
            index = (state["nextGroup"] + offset) % len(plan.groups)
            group = plan.groups[index]
            if group not in self.allowed_groups(plan, state):
                continue
            choices = state["queries"][group.id]
            active = self.active_path(state, group.id)
            for step in range(len(choices)):
                query_index = (state["nextQuery"][group.id] + step) % len(choices)
                if active and choices[query_index]["query"] != active["query"]:
                    continue
                if choices[query_index]["exhausted"] or choices[query_index].get("deferred"):
                    continue
                await self.service.command(
                    s,
                    "search",
                    task["id"],
                    {
                        "query": choices[query_index]["query"],
                        "city": plan.city,
                        "groupId": group.id,
                        "queryIndex": query_index,
                        "maxJobs": self.scan_size(plan, state, group),
                        "maxPages": 20,
                        "allowEmpty": True,
                        "bossFilters": boss_filters(group, plan.companySizeMin),
                    },
                )
                state["nextQuery"][group.id] = (query_index + 1) % len(choices)
                state["nextGroup"] = (index + 1) % len(plan.groups) if self.rotates(plan) else index
                await put(s, "search_state", state)
                return True
        return False

    @staticmethod
    def allowed_groups(plan: SearchPlan, state: dict[str, Any]) -> list[SearchGroup]:
        if PlannedSearch.total_occupied(state) >= plan.total:
            return []
        active = PlannedSearch.active_path(state)
        if not PlannedSearch.rotates(plan):
            if active:
                return [g for g in plan.groups if g.id == active["groupId"]]
            candidates = [g for g in plan.groups if PlannedSearch.has_unexhausted_query(g, state)]
            productive = [g for g in candidates if not PlannedSearch.low_yield(g, state)]
            # Try an untested/productive direction before spending another
            # batch on one that has yielded no verified jobs twice in a row.
            if productive:
                return productive[:1]
            return sorted(
                candidates,
                key=lambda g: max(
                    (q.get("lastBatch", {}).get("at", "") for q in state["queries"][g.id]),
                    default="",
                ),
            )[:1] or list(plan.groups)
        ordered = [
            plan.groups[(state["nextGroup"] + i) % len(plan.groups)]
            for i in range(len(plan.groups))
        ]
        under_target = [g for g in ordered if PlannedSearch.occupied(state, g) < g.count]
        active_under_target = [
            g for g in under_target if PlannedSearch.has_unexhausted_query(g, state)
        ]
        # Counts are preferences, not caps. Once their current result paths
        # are exhausted, every direction can contribute to the remaining total.
        flexible = any(
            not PlannedSearch.has_unexhausted_query(g, state) or PlannedSearch.low_yield(g, state)
            for g in under_target
        )
        if not active_under_target:
            remaining = ordered
        elif flexible:
            remaining = [g for g in ordered if PlannedSearch.has_unexhausted_query(g, state)]
        else:
            remaining = active_under_target
        remaining = [g for g in remaining if PlannedSearch.available_slots(plan, state, g)]
        # Rotate fairly even when a model repeatedly asks for the same direction.
        batches = state.get("batches", {})
        lowest = min((batches.get(g.id, 0) for g in remaining), default=0)
        return [g for g in remaining if batches.get(g.id, 0) == lowest]

    async def schedule_selected(
        self, s: AsyncSession, task: dict[str, Any], group_id: str, query: str, call_id: str
    ) -> dict[str, Any]:
        state = await self.initialize(s, task)
        commands = await command_items(s, task_id=task["id"], types=("search", "detail"))
        prior = next((c for c in commands if c["args"].get("agentCallId") == call_id), None)
        if prior:
            return prior
        if any(
            c["type"] in {"search", "detail"} and c["status"] in {"queued", "leased"}
            for c in commands
        ):
            raise ValueError("已有批次正在执行，不能重复派发")
        plan = SearchPlan.model_validate(task["searchPlan"])
        locked = self.active_path(state) if not self.rotates(plan) else None
        if locked:
            group_id = locked["groupId"]
        group = next((g for g in self.allowed_groups(plan, state) if g.id == group_id), None)
        if group is None:
            raise ValueError("请遵守轮换顺序，只选择 allowedGroups 内尚未完成的分组")
        requested_query = query
        query = search_query(query, plan.city, group)
        choices = state["queries"][group.id]
        active = self.active_path(state, group.id)
        if active:
            if active.get("deferred"):
                raise ValueError("当前搜索列表加载停滞，请恢复页面后继续，或明确要求改搜其他岗位")
            query = active["query"]
        elif self.low_yield(group, state) or any(q.get("yielded") for q in choices):
            requested = next(
                (q for q in choices if q["query"].casefold() == query.casefold()), None
            )
            alternatives = [
                q
                for q in choices
                if not q["exhausted"] and not q.get("deferred") and q is not requested
            ]
            if requested and requested.get("lastBatch") and alternatives:
                query = min(
                    alternatives,
                    key=lambda q: (
                        q.get("batchCount", 0),
                        q.get("lastBatch", {}).get("at", ""),
                        q.get("scanned", 0),
                    ),
                )["query"]
        for index, choice in enumerate(choices):
            if (
                choice.get(
                    "query", group.queries[index] if index < len(group.queries) else ""
                ).casefold()
                == query.casefold()
            ):
                break
        else:
            index = len(choices)
            choices.append({"query": query, "scanned": 0, "exhausted": False, "stopReason": ""})
        if choices[index].get("deferred"):
            raise ValueError("当前搜索列表加载停滞，请恢复页面后继续，或明确要求改搜其他岗位")
        if choices[index]["exhausted"]:
            raise ValueError("此搜索词已耗尽，请换词或报告短缺")
        command = await self.service.command(
            s,
            "search",
            task["id"],
            {
                "query": query,
                "city": plan.city,
                "groupId": group.id,
                "queryIndex": index,
                "maxJobs": self.scan_size(plan, state, group),
                "maxPages": 20,
                "allowEmpty": True,
                "bossFilters": boss_filters(group, plan.companySizeMin),
                "agentCallId": call_id,
                **({"requestedQuery": requested_query} if requested_query != query else {}),
            },
        )
        state.setdefault("batches", {})[group.id] = state.get("batches", {}).get(group.id, 0) + 1
        state["nextGroup"] = (
            (plan.groups.index(group) + 1) % len(plan.groups)
            if self.rotates(plan)
            else plan.groups.index(group)
        )
        await put(s, "search_state", state)
        return command

    async def read_plan(
        self, s: AsyncSession, task: dict[str, Any], command: dict[str, Any]
    ) -> dict[str, Any]:
        plan = SearchPlan.model_validate(task["searchPlan"])
        state = await self.initialize(s, task)
        group = next(g for g in plan.groups if g.id == command["args"]["groupId"])
        excluded = set(state["seenIds"])
        blocked = await self.blocked_recipients(s, task)
        excluded.update(
            j["externalId"]
            for j in await items(s, "job")
            if j["mode"] == task["mode"] and recipient(j) in blocked
        )
        if plan.excludeSeen:
            excluded.update(
                j["externalId"]
                for j in await items(s, "job")
                if j["mode"] == task["mode"]
                and j["platform"] == "boss"
                and task["id"] not in j["taskIds"]
            )
        # Recent rejected list cards need not be fetched under another synonym.
        for cached in await items(s, "job_listing"):
            if cached["mode"] == task["mode"] and fresh(cached.get("fetchedAt"), LIST_TTL):
                row = cached["data"]
                if not any(search_filter(row, plan.criteria(g)) for g in plan.groups):
                    excluded.add(row["externalId"])
        filters = boss_filters(group, plan.companySizeMin)
        key = cursor_key(task, command["args"]["query"], await boss_account_key(s), filters)
        cached_cursor = await get(s, "search_cursor", key)
        command["args"]["cursorKey"] = key
        command["args"]["bossFilters"] = filters
        await self.service.save_command(s, command)
        read_plan = {
            "maxJobs": self.scan_size(plan, state, group),
            "excludeIds": sorted(excluded),
            "allowEmpty": True,
            "bossFilters": filters,
            "cursor": cached_cursor["cursor"]
            if cached_cursor and fresh(cached_cursor.get("updatedAt"), LIST_TTL)
            else None,
        }
        trace(
            s,
            task["id"],
            "search.read_plan",
            {"arguments": command["args"], "plan": read_plan},
            command_id=command["id"],
            attempt_id=command.get("attemptId"),
        )
        return read_plan

    async def save_cursor(
        self, s: AsyncSession, command: dict[str, Any], progress: dict[str, Any]
    ) -> None:
        cursor, key = progress.get("cursor"), command["args"].get("cursorKey")
        if key and isinstance(cursor, dict):
            existing = await get(s, "search_cursor", key)
            if not existing or existing.get("cursor") != cursor:
                await put(s, "search_cursor", {"id": key, "cursor": cursor, "updatedAt": now()})

    async def resume_stalled(self, s: AsyncSession, task: dict[str, Any]) -> None:
        state = await get(s, "search_state", task["id"])
        if not state:
            return
        plan = SearchPlan.model_validate(task["searchPlan"])
        account = await boss_account_key(s)
        changed = False
        for group in plan.groups:
            filters = boss_filters(group, plan.companySizeMin)
            for path in state["queries"][group.id]:
                if path.get("exhausted") or not path.get("deferred"):
                    continue
                changed = True
                # Resume can try another path without falsely declaring the
                # stalled list exhausted. Keep its cursor for a later return.
                path.update(
                    deferred=False,
                    exhausted=False,
                    yielded=True,
                    stalledBatches=0,
                    stopReason="loading_stalled",
                    deferReason="当前搜索路径加载停滞，保留位置并尝试其他关键词，未确认耗尽",
                )
                key = cursor_key(task, path["query"], account, filters)
                saved = await get(s, "search_cursor", key)
                if saved and saved["cursor"].get("staleLoads"):
                    saved["cursor"]["staleLoads"] = 0
                    await put(s, "search_cursor", saved)
        if changed:
            await put(s, "search_state", state)

    async def repair_retry(
        self, s: AsyncSession, task: dict[str, Any], command: dict[str, Any]
    ) -> bool:
        """Repair legacy stuffed queries before retrying, keeping accepted jobs."""
        if command["type"] != "search" or not task.get("searchPlan"):
            return False
        args = command["args"]
        plan = SearchPlan.model_validate(task["searchPlan"])
        group = next((g for g in plan.groups if g.id == args.get("groupId")), None)
        if group is None:
            return False
        state = await self.initialize(s, task)
        query = search_query(args["query"], plan.city, group)
        if query == args["query"]:
            return False
        choices = state["queries"][group.id]
        index = next(
            (
                i
                for i, choice in enumerate(choices)
                if choice["query"].casefold() == query.casefold()
            ),
            len(choices),
        )
        if index == len(choices):
            choices.append({"query": query, "scanned": 0, "exhausted": False, "stopReason": ""})
        args.setdefault("requestedQuery", args["query"])
        args.update(query=query, queryIndex=index)
        if choices[index]["exhausted"]:
            command["status"] = "canceled"
            args["searchSuperseded"] = True
        await self.service.save_command(s, command)
        await put(s, "search_state", state)
        event(s, task["id"], "search.query_repaired", f"已将拼接式搜索词改为：{query}")
        return True

    async def recover_cached_ai_titles(self, s: AsyncSession, task: dict[str, Any]) -> None:
        state = await self.initialize(s, task)
        if state.get("aiTitleRuleVersion") == AI_TITLE_RULE_VERSION:
            return
        plan = SearchPlan.model_validate(task["searchPlan"])
        criteria = [plan.criteria(g) for g in plan.groups if ai_application_roles(g.roles)]
        fit = list_matches if plan.listOnly else search_filter
        seen = set(state["seenIds"])
        remaining = plan.total - self.total_occupied(state)
        if criteria and seen and remaining > 0:
            rows = [
                entry["data"]
                for entry in sorted(
                    await items(s, "job_listing"),
                    key=lambda entry: entry["fetchedAt"],
                    reverse=True,
                )
                if entry["mode"] == task["mode"]
                and entry["data"]["externalId"] in seen
                # Only a detail read can revalidate an older listing.
                and (not plan.listOnly or fresh(entry["fetchedAt"], LIST_TTL))
                and any(
                    not literal_role_match(entry["data"]["title"], c.roles)
                    and fit(entry["data"], c)
                    for c in criteria
                )
            ]
            if rows:
                await self.ingest(s, task, None, rows)
                state = await require(s, "search_state", task["id"])
                recovered = self.total_occupied(state) - (plan.total - remaining)
                if recovered:
                    event(
                        s,
                        task["id"],
                        "search.cached_candidates_recovered",
                        f"重新筛选本任务已读列表，补回 {recovered} 个 AI 应用候选",
                    )
                    await self.schedule_pending_details(s, task, state)
                    state = await require(s, "search_state", task["id"])
                # Refill from the cache after this group of JD reads settles.
                if recovered == remaining and len(rows) > recovered:
                    state["aiTitleRecoveryPending"] = True
                    await put(s, "search_state", state)
                    return
        state["aiTitleRuleVersion"] = AI_TITLE_RULE_VERSION
        state.pop("aiTitleRecoveryPending", None)
        await put(s, "search_state", state)

    async def ingest(
        self,
        s: AsyncSession,
        task: dict[str, Any],
        command: dict[str, Any] | None,
        rows: list[dict[str, Any]],
        observation_rows: list[dict[str, Any]] | None = None,
    ) -> int:
        plan = SearchPlan.model_validate(task["searchPlan"])
        state = await self.initialize(s, task)
        seen = set(state["seenIds"])
        initially_seen = set(seen)
        if command is not None and "preexistingSeenIds" not in command:
            command["preexistingSeenIds"] = sorted(initially_seen)
        preexisting_seen = (
            set(command.get("preexistingSeenIds", [])) if command is not None else initially_seen
        )
        existing = {j["id"]: j for j in await items(s, "job")}
        buckets: dict[str, list[dict[str, Any]]] = {g.id: [] for g in plan.groups}
        staged_ids: set[str] = set()
        stored_ids: set[str] = set()
        group_id = command["args"]["groupId"] if command else None
        blocked = await self.blocked_recipients(s, task)
        groups = sorted(plan.groups, key=lambda group: group.id != group_id)
        fits = list_matches if plan.listOnly else search_filter
        invalid = scanned = 0
        observed_ids: list[str] = []
        candidate_input_ids: list[str] = []
        decisions: list[dict[str, Any]] = []
        previously_seen_ids: list[str] = []
        observation_rows = rows if observation_rows is None else observation_rows
        previously_observed = set(command.get("observedJobIds", [])) if command else set()
        for raw in observation_rows:
            try:
                observed = JobInput.model_validate(
                    {key: raw[key] for key in JobInput.model_fields if key in raw}
                ).model_dump()
            except (ValidationError, TypeError):
                continue
            if observed["platform"] != "boss" or not observed["url"]:
                continue
            observed_id = job_id(observed["platform"], observed["externalId"], task["mode"])
            observed_ids.append(observed_id)
            prior = existing.get(observed_id)
            if observed["externalId"] in preexisting_seen or (
                plan.excludeSeen
                and prior
                and not prior.get("archived")
                and task["id"] not in prior["taskIds"]
            ):
                previously_seen_ids.append(observed_id)
            if observed_id not in previously_observed:
                await put(
                    s,
                    "job_listing",
                    {"id": observed_id, "mode": task["mode"], "data": observed, "fetchedAt": now()},
                )
        # Read the clearest application/Agent matches first. Broader technical
        # titles remain candidates, but should not crowd them out of a batch.
        prioritized = sorted(
            rows,
            key=lambda row: (
                not any(role_matches(str(row.get("title", "")), group.roles) for group in groups)
                if isinstance(row, dict)
                else True
            ),
        )
        for raw in prioritized:
            try:
                row = JobInput.model_validate(
                    {key: raw[key] for key in JobInput.model_fields if key in raw}
                ).model_dump()
            except (ValidationError, TypeError) as exc:
                invalid += 1
                decisions.append({"row": raw, "outcome": "invalid", "error": error_details(exc)})
                continue
            if row["platform"] != "boss" or not row["url"]:
                invalid += 1
                decisions.append({"row": row, "outcome": "invalid_platform_or_url"})
                continue
            id = job_id(row["platform"], row["externalId"], task["mode"])
            decision = {"jobId": id, "externalId": row["externalId"], "title": row["title"]}
            decisions.append(decision)
            prior = existing.get(id)
            if command is not None:
                candidate_input_ids.append(id)
                if row["externalId"] in seen:
                    decision["outcome"] = "duplicate_seen_id"
                    continue
                seen.add(row["externalId"])
                scanned += 1
            elif prior or row["externalId"] not in seen:
                decision["outcome"] = "already_stored_or_not_seen"
                continue
            if recipient(row) in blocked:
                decision["outcome"] = "recruiter_already_contacted"
                continue
            if prior and plan.excludeSeen and task["id"] not in prior["taskIds"]:
                decision["outcome"] = "previous_task"
                continue
            preferred = [g for g in groups if self.occupied(state, g) < g.count]
            flexible = [g for g in groups if g not in preferred]
            group = next(
                (
                    g
                    for g in [*preferred, *flexible]
                    if self.total_occupied(state) < plan.total and fits(row, plan.criteria(g))
                ),
                None,
            )
            if (
                command
                and self.total_occupied(state) >= plan.total
                and any(fits(row, plan.criteria(g)) for g in groups)
            ):
                # An enlarged list batch may contain more useful cards than
                # current slots. Leave overflow replayable if a JD later fails.
                seen.discard(row["externalId"])
            if group:
                decision.update(outcome="candidate", groupId=group.id)
                state["pending"][id] = group.id
                staged_ids.add(id)
                buckets[group.id].append({**row, "description": ""} if plan.listOnly else row)
            else:
                decision["outcome"] = (
                    "target_full" if self.total_occupied(state) >= plan.total else "filter_rejected"
                )
                decision["evaluations"] = [
                    {
                        "groupId": g.id,
                        "match": rank(row, plan.criteria(g), await require(s, "meta", "profile")),
                    }
                    for g in groups
                ]
        for group in plan.groups:
            if not buckets[group.id]:
                continue
            jobs = await self.service.ingest(
                s, task, buckets[group.id], limit=plan.total, criteria_override=plan.criteria(group)
            )
            for job in jobs:
                stored_ids.add(job["id"])
                job.setdefault("searchGroups", {})[task["id"]] = group.id
                if plan.listOnly:
                    state["pending"].pop(job["id"], None)
                    state["accepted"][job["id"]] = group.id
                await put(s, "job", job)
        for id in staged_ids - stored_ids:
            state["pending"].pop(id, None)
        state["seenIds"] = sorted(seen)
        if command is not None:
            command["candidateIds"] = sorted(set(command.get("candidateIds", [])) | stored_ids)
            # Keep every recognized card from the browser, including cards
            # excluded as previously seen, so review can audit the dedupe step.
            command["observedJobIds"] = list(
                dict.fromkeys(command.get("observedJobIds", []) + observed_ids)
            )
            command["candidateInputIds"] = list(
                dict.fromkeys(command.get("candidateInputIds", []) + candidate_input_ids)
            )
            command["previouslySeenJobIds"] = list(
                dict.fromkeys(command.get("previouslySeenJobIds", []) + previously_seen_ids)
            )
            query_index = command["args"]["queryIndex"]
            for id in stored_ids:
                state.setdefault("origins", {})[id] = {
                    "groupId": group_id,
                    "queryIndex": query_index,
                    "commandId": command.get("id"),
                }
            stats = state["queries"][group_id][query_index]
            stats["scanned"] += scanned
            stats["candidates"] = stats.get("candidates", 0) + len(stored_ids)
            command["newCandidates"] = command.get("newCandidates", 0) + len(stored_ids)
            if command.get("id"):
                await self.service.save_command(s, command)
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)
        trace(
            s,
            task["id"],
            "search.ingest",
            {
                "decisions": decisions,
                "invalid": invalid,
                "scanned": scanned,
                "storedIds": sorted(stored_ids),
                "observedIds": observed_ids,
                "previouslySeenIds": previously_seen_ids,
                "progress": task["searchProgress"],
            },
            command_id=command.get("id") if command else None,
            attempt_id=command.get("attemptId") if command else None,
        )
        return invalid

    async def search_completed(
        self, s: AsyncSession, task: dict[str, Any], command: dict[str, Any]
    ) -> None:
        state = await require(s, "search_state", task["id"])
        stats = state["queries"][command["args"]["groupId"]][command["args"]["queryIndex"]]
        result = command.get("result") or {}
        meta = result.get("meta") or {}
        await self.save_cursor(s, command, meta)
        reason = meta.get("stopReason", "unknown")
        stats["stopReason"] = reason
        stats.pop("yielded", None)
        # A batch's loading/scan budget is not evidence that the whole query is exhausted.
        stats["exhausted"] = reason == "no_more_results"
        stats["lastBatch"] = {
            "commandId": command.get("id"),
            "at": now(),
            "query": stats.get("query", command["args"].get("query", "")),
            "stopReason": reason,
            "verified": 0,
            "listOnly": SearchPlan.model_validate(task["searchPlan"]).listOnly,
            "candidates": command.get("newCandidates", 0),
            "newCards": meta.get("newCards", command.get("newCandidates", 0)),
            "observed": meta.get("observed", 0),
            "uniqueObserved": meta.get("uniqueObserved", 0),
            "duplicates": meta.get("duplicateCount", 0),
            "repeatedScans": meta.get("repeatedScanCount", 0),
            "failedLoads": meta.get("failedLoads", 0),
            "loadActions": meta.get("loadActions", 0),
            "successfulLoads": meta.get("successfulLoads", 0),
            "scrollTopBefore": meta.get("scrollTopBefore"),
            "scrollTopAfter": meta.get("scrollTopAfter"),
            "bottomRetry": meta.get("bottomRetry"),
            "endEvidence": meta.get("endEvidence"),
        }
        group_id = command["args"]["groupId"]
        recent = state.setdefault("recentBatches", {}).setdefault(group_id, [])
        recent.insert(0, dict(stats["lastBatch"]))
        del recent[2:]
        stats["batchCount"] = stats.get("batchCount", 0) + 1
        cursor = meta.get("cursor") or {}
        position = {k: cursor[k] for k in ("url", "scrollTop", "tailIds") if k in cursor}
        previous = stats.get("lastPosition")
        unchanged = bool(position) and position == previous
        advanced = bool(position.get("tailIds")) and not unchanged
        stats["lastBatch"]["advanced"] = advanced
        recent[0]["advanced"] = advanced
        no_candidates = not command.get("newCandidates", 0)
        stats["stalledBatches"] = (
            stats.get("stalledBatches", 0) + 1 if no_candidates and unchanged else 0
        )
        if position:
            stats["lastPosition"] = position
        # A stalled result path is not evidence that the site's jobs are exhausted.
        stats["deferred"] = bool(
            not stats["exhausted"]
            and (
                reason == "loading_stalled"
                or (no_candidates and "staleLoads" not in cursor and stats["stalledBatches"] >= 2)
            )
        )
        if stats["deferred"]:
            stats["deferReason"] = "当前页面加载停滞，未确认岗位已耗尽"
            event(
                s, task["id"], "search.path_deferred", stats["query"] + "：" + stats["deferReason"]
            )
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)
        if await request_review(s, task, command):
            return
        await self.schedule_pending_details(s, task, state)

    async def schedule_pending_details(
        self, s: AsyncSession, task: dict[str, Any], state: dict[str, Any]
    ) -> None:
        commands = await command_items(s, task_id=task["id"], types=("detail",))
        missing = set()
        for id in list(state["pending"]):
            job = await get(s, "job", id)
            if job is None:
                # Legacy progress could reserve a slot before the job was
                # actually saved. Drop it and allow the row to be read again.
                missing.add(id)
                state["pending"].pop(id)
                continue
            cached = await get(s, "job_detail_cache", id)
            if reusable_detail(cached, job):
                assert cached is not None
                job.update(cached["data"])
                await self.detail_completed(s, task, job)
                # detail_completed persists a refreshed state. Keep this
                # scheduler's snapshot in sync before saving it below.
                state = await require(s, "search_state", task["id"])
                event(
                    s,
                    task["id"],
                    "search.detail_reused",
                    "复用近期未变化的完整JD，重新核实本轮条件",
                )
                continue
            if not any(
                c.get("jobId") == id
                and c["type"] == "detail"
                and c["status"] in {"queued", "leased", "completed"}
                for c in commands
            ):
                args = {"url": job["url"]}
                if id not in state.get("origins", {}):
                    args["recoveredListing"] = True
                await self.service.command(s, "detail", task["id"], args, id)
        if missing:
            state["seenIds"] = [
                external_id
                for external_id in state["seenIds"]
                if job_id("boss", external_id, task["mode"]) not in missing
            ]
            event(
                s,
                task["id"],
                "search.progress_repaired",
                f"已释放 {len(missing)} 个未保存候选的占位，保留已核实岗位",
            )
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)

    async def detail_completed(
        self, s: AsyncSession, task: dict[str, Any], job: dict[str, Any]
    ) -> None:
        plan = SearchPlan.model_validate(task["searchPlan"])
        state = await require(s, "search_state", task["id"])
        prior = state["pending"].pop(job["id"], None)
        profile = await require(s, "meta", "profile")
        blocked = await self.blocked_recipients(s, task)
        for accepted_id in state["accepted"]:
            if accepted_id != job["id"] and (accepted_job := await get(s, "job", accepted_id)):
                blocked.add(recipient(accepted_job))
        groups = sorted(plan.groups, key=lambda group: group.id != prior)
        preferred = [g for g in groups if self.occupied(state, g) < g.count]
        flexible = [g for g in groups if g not in preferred]
        group = next(
            (
                g
                for g in [*preferred, *flexible]
                if self.total_occupied(state) < plan.total
                and search_filter(job, plan.criteria(g), full=True)
                and rank(job, plan.criteria(g), profile)["eligible"]
                and recipient(job) not in blocked
            ),
            None,
        )
        if group:
            state["accepted"][job["id"]] = group.id
            job.setdefault("searchGroups", {})[task["id"]] = group.id
            job["match"] = rank(job, plan.criteria(group), await require(s, "meta", "profile"))
            origin = state.get("origins", {}).get(job["id"])
            if origin:
                batch = state["queries"][origin["groupId"]][origin["queryIndex"]].get(
                    "lastBatch", {}
                )
                if batch.get("commandId") == origin["commandId"]:
                    batch["verified"] = batch.get("verified", 0) + 1
                for recent in state.get("recentBatches", {}).get(origin["groupId"], []):
                    if recent.get("commandId") == origin["commandId"]:
                        recent["verified"] = recent.get("verified", 0) + 1
        else:
            job["taskIds"] = [id for id in job["taskIds"] if id != task["id"]]
            job.get("searchGroups", {}).pop(task["id"], None)
            if not job["taskIds"]:
                job["archived"] = True
        await put(s, "job", job)
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)
        trace(
            s,
            task["id"],
            "search.detail_evaluated",
            {
                "jobId": job["id"],
                "job": job,
                "accepted": bool(group),
                "groupId": group.id if group else None,
                "duplicateRecruiter": recipient(job) in blocked,
                "progress": task["searchProgress"],
            },
        )
