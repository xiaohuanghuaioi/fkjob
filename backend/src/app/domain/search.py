"""Execute model-authored search plans with durable quotas and bounded batch reads."""

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.matching import job_id, rank, recipient, search_filter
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
from app.infra.db import boss_account_key, event, get, items, now, put, require

if TYPE_CHECKING:
    from app.domain.service import JobService


def job_criteria(task: dict[str, Any], job: dict[str, Any]) -> Criteria:
    if task.get("searchPlan"):
        plan = SearchPlan.model_validate(task["searchPlan"])
        group_id = job.get("searchGroups", {}).get(task["id"])
        group = next((g for g in plan.groups if g.id == group_id), None)
        return plan.criteria(group)
    return Criteria.model_validate(task["criteria"])


def plan_summary(plan: SearchPlan) -> str:
    groups = "；".join(
        f"{g.name} {g.salaryMin:g}–{g.salaryMax:g}K，优先 {g.count} 个" for g in plan.groups
    )
    strategy = "分组轮换收集" if plan.strategy == "round_robin" else "按分组顺序收集"
    history = "，排除历史岗位" if plan.excludeSeen else "，包含历史岗位"
    return f"{plan.city}：{groups}。共 {plan.total} 个，{strategy}{history}。"


class PlannedSearch:
    def __init__(self, service: "JobService") -> None:
        self.service = service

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
            (c for c in await items(s, "command") if c["taskId"] == task["id"]),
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
        recent = (
            state.get("recentBatches", {}).get(group.id)
            or sorted(
                (q["lastBatch"] for q in state["queries"][group.id] if q.get("lastBatch")),
                key=lambda batch: batch.get("at", ""),
                reverse=True,
            )[:2]
        )
        return len(recent) == 2 and all(not batch.get("verified") for batch in recent)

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
            for c in await items(s, "command")
            if c["type"] == "greet"
            and (not other_tasks_only or c["taskId"] != task["id"])
            and c.get("accountKey", "") == account
            and c["status"] in {"completed", "uncertain", "queued", "leased"}
            and c.get("jobId") in jobs
            and jobs[c["jobId"]]["mode"] == task["mode"]
        }

    @staticmethod
    def available_slots(plan: SearchPlan, state: dict[str, Any], group: SearchGroup) -> int:
        remaining = max(0, plan.total - PlannedSearch.total_occupied(state))
        preferred = max(0, group.count - PlannedSearch.occupied(state, group))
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
        baseline = min(plan.batchSize, needed)
        if scanned < plan.batchSize or candidates * 2 >= scanned:
            return baseline
        # Sparse directions need more list cards per model decision, while each
        # page action still obeys the shared pacing gate and bounded read time.
        return min(50, max(baseline, plan.batchSize * 3)) if needed else 0

    @staticmethod
    def continuation(state: dict[str, Any], group_id: str) -> dict[str, Any] | None:
        choices = state["queries"][group_id]
        productive = [
            q
            for q in choices
            if not q["exhausted"]
            and not q.get("deferred")
            and (
                q.get("lastBatch", {}).get("verified", 0) > 0
                or q.get("lastBatch", {}).get("advanced", False)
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
                }
                for g in plan.groups
            ],
        }
        task["counts"]["collected"] = len(state["accepted"]) + len(state["pending"])
        task["counts"]["detailed"] = len(state["accepted"])
        task["counts"]["matched"] = len(state["accepted"])
        await put(s, "task", task)

    async def schedule(self, s: AsyncSession, task: dict[str, Any]) -> bool:
        state = await self.initialize(s, task)
        if task["status"] not in {"queued", "in_progress"}:
            return False
        commands = [c for c in await items(s, "command") if c["taskId"] == task["id"]]
        if any(
            c["type"] in {"search", "detail"} and c["status"] in {"queued", "leased"}
            for c in commands
        ):
            return False
        plan = SearchPlan.model_validate(task["searchPlan"])
        for offset in range(len(plan.groups)):
            index = (state["nextGroup"] + offset) % len(plan.groups)
            group = plan.groups[index]
            if group not in self.allowed_groups(plan, state):
                continue
            choices = state["queries"][group.id]
            for step in range(len(choices)):
                query_index = (state["nextQuery"][group.id] + step) % len(choices)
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
                        "maxPages": 12,
                        "allowEmpty": True,
                    },
                )
                state["nextQuery"][group.id] = (query_index + 1) % len(choices)
                state["nextGroup"] = (
                    (index + 1) % len(plan.groups) if plan.strategy == "round_robin" else index
                )
                await put(s, "search_state", state)
                return True
        return False

    @staticmethod
    def allowed_groups(plan: SearchPlan, state: dict[str, Any]) -> list[SearchGroup]:
        if PlannedSearch.total_occupied(state) >= plan.total:
            return []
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
            not PlannedSearch.has_unexhausted_query(g, state)
            or PlannedSearch.low_yield(g, state)
            for g in under_target
        )
        if not active_under_target:
            remaining = ordered
        elif flexible:
            remaining = [g for g in ordered if PlannedSearch.has_unexhausted_query(g, state)]
        else:
            remaining = active_under_target
        remaining = [g for g in remaining if PlannedSearch.available_slots(plan, state, g)]
        if plan.strategy == "sequential":
            return remaining[:1]
        # Rotate fairly even when a model repeatedly asks for the same direction.
        batches = state.get("batches", {})
        lowest = min((batches.get(g.id, 0) for g in remaining), default=0)
        return [g for g in remaining if batches.get(g.id, 0) == lowest]

    async def schedule_selected(
        self, s: AsyncSession, task: dict[str, Any], group_id: str, query: str, call_id: str
    ) -> dict[str, Any]:
        state = await self.initialize(s, task)
        commands = [c for c in await items(s, "command") if c["taskId"] == task["id"]]
        prior = next((c for c in commands if c["args"].get("agentCallId") == call_id), None)
        if prior:
            return prior
        if any(
            c["type"] in {"search", "detail"} and c["status"] in {"queued", "leased"}
            for c in commands
        ):
            raise ValueError("已有批次正在执行，不能重复派发")
        plan = SearchPlan.model_validate(task["searchPlan"])
        group = next((g for g in self.allowed_groups(plan, state) if g.id == group_id), None)
        if group is None:
            raise ValueError("请遵守轮换顺序，只选择 allowedGroups 内尚未完成的分组")
        requested_query = query
        query = search_query(query, plan.city, group)
        choices = state["queries"][group.id]
        if continued := self.continuation(state, group.id):
            query = continued["query"]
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
            alternatives = [
                (i, q)
                for i, q in enumerate(choices)
                if not q["exhausted"] and not q.get("deferred")
            ]
            if not alternatives:
                raise ValueError(
                    "此方向当前页面无法继续推进，请换一个有实际区别的新搜索词或其他方向；尚不能认定没有岗位"
                )
            index, choice = min(
                alternatives,
                key=lambda pair: (pair[1].get("batchCount", 0), pair[1].get("scanned", 0)),
            )
            query = choice["query"]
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
                "maxPages": 12,
                "allowEmpty": True,
                "agentCallId": call_id,
                **({"requestedQuery": requested_query} if requested_query != query else {}),
            },
        )
        state.setdefault("batches", {})[group.id] = state.get("batches", {}).get(group.id, 0) + 1
        state["nextGroup"] = (
            (plan.groups.index(group) + 1) % len(plan.groups)
            if plan.strategy == "round_robin"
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
        key = cursor_key(task, command["args"]["query"], await boss_account_key(s))
        cached_cursor = await get(s, "search_cursor", key)
        command["args"]["cursorKey"] = key
        await self.service.save_command(s, command)
        return {
            "maxJobs": self.scan_size(plan, state, group),
            "excludeIds": sorted(excluded),
            "allowEmpty": True,
            "cursor": cached_cursor["cursor"]
            if cached_cursor and fresh(cached_cursor.get("updatedAt"), LIST_TTL)
            else None,
        }

    async def save_cursor(
        self, s: AsyncSession, command: dict[str, Any], progress: dict[str, Any]
    ) -> None:
        cursor, key = progress.get("cursor"), command["args"].get("cursorKey")
        if key and isinstance(cursor, dict):
            existing = await get(s, "search_cursor", key)
            if not existing or existing.get("cursor") != cursor:
                await put(s, "search_cursor", {"id": key, "cursor": cursor, "updatedAt": now()})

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
        continued = self.continuation(state, group.id)
        query = continued["query"] if continued else search_query(args["query"], plan.city, group)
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
        event(
            s,
            task["id"],
            "search.query_repaired",
            f"已恢复有效搜索词续读：{query}" if continued else f"已将拼接式搜索词改为：{query}",
        )
        return True

    async def ingest(
        self,
        s: AsyncSession,
        task: dict[str, Any],
        command: dict[str, Any],
        rows: list[dict[str, Any]],
    ) -> int:
        plan = SearchPlan.model_validate(task["searchPlan"])
        state = await self.initialize(s, task)
        seen = set(state["seenIds"])
        existing = {j["id"]: j for j in await items(s, "job")}
        buckets: dict[str, list[dict[str, Any]]] = {g.id: [] for g in plan.groups}
        staged_ids: set[str] = set()
        stored_ids: set[str] = set()
        group_id = command["args"]["groupId"]
        blocked = await self.blocked_recipients(s, task)
        groups = sorted(plan.groups, key=lambda group: group.id != group_id)
        invalid = scanned = 0
        for raw in rows:
            try:
                row = JobInput.model_validate(
                    {key: raw[key] for key in JobInput.model_fields if key in raw}
                ).model_dump()
            except (ValidationError, TypeError):
                invalid += 1
                continue
            if row["platform"] != "boss" or not row["url"]:
                invalid += 1
                continue
            if row["externalId"] in seen:
                continue
            seen.add(row["externalId"])
            scanned += 1
            id = job_id(row["platform"], row["externalId"], task["mode"])
            await put(
                s,
                "job_listing",
                {
                    "id": id,
                    "mode": task["mode"],
                    "data": row,
                    "fetchedAt": now(),
                },
            )
            prior = existing.get(id)
            if recipient(row) in blocked:
                continue
            if prior and plan.excludeSeen and task["id"] not in prior["taskIds"]:
                continue
            preferred = [g for g in groups if self.occupied(state, g) < g.count]
            flexible = [g for g in groups if g not in preferred]
            group = next(
                (
                    g
                    for g in [*preferred, *flexible]
                    if self.total_occupied(state) < plan.total
                    and search_filter(row, plan.criteria(g))
                ),
                None,
            )
            if self.total_occupied(state) >= plan.total and any(
                search_filter(row, plan.criteria(g)) for g in groups
            ):
                # An enlarged list batch may contain more useful cards than
                # current slots. Leave overflow replayable if a JD later fails.
                seen.discard(row["externalId"])
            if group:
                state["pending"][id] = group.id
                staged_ids.add(id)
                buckets[group.id].append(row)
        for group in plan.groups:
            if not buckets[group.id]:
                continue
            jobs = await self.service.ingest(
                s, task, buckets[group.id], limit=plan.total, criteria_override=plan.criteria(group)
            )
            for job in jobs:
                stored_ids.add(job["id"])
                job.setdefault("searchGroups", {})[task["id"]] = group.id
                await put(s, "job", job)
        for id in staged_ids - stored_ids:
            state["pending"].pop(id, None)
        for id in stored_ids:
            state.setdefault("origins", {})[id] = {
                "groupId": group_id,
                "queryIndex": command["args"]["queryIndex"],
                "commandId": command.get("id"),
            }
        state["seenIds"] = sorted(seen)
        stats = state["queries"][group_id][command["args"]["queryIndex"]]
        stats["scanned"] += scanned
        stats["candidates"] = stats.get("candidates", 0) + len(stored_ids)
        command["newCandidates"] = command.get("newCandidates", 0) + len(stored_ids)
        if command.get("id"):
            await self.service.save_command(s, command)
        await put(s, "search_state", state)
        await self.update_progress(s, task, state)
        return invalid

    async def search_completed(
        self, s: AsyncSession, task: dict[str, Any], command: dict[str, Any]
    ) -> None:
        state = await require(s, "search_state", task["id"])
        stats = state["queries"][command["args"]["groupId"]][command["args"]["queryIndex"]]
        result = command.get("result") or {}
        meta = result.get("meta") or {}
        await self.save_cursor(s, command, meta)
        reason = meta.get("stopReason", "no_more_results")
        stats["stopReason"] = reason
        # A batch's loading/scan budget is not evidence that the whole query is exhausted.
        stats["exhausted"] = reason == "no_more_results"
        stats["lastBatch"] = {
            "commandId": command.get("id"),
            "at": now(),
            "verified": 0,
            "candidates": command.get("newCandidates", 0),
            "observed": meta.get("observed", 0),
            "duplicates": meta.get("duplicateCount", 0),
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
            no_candidates and (reason == "loading_stalled" or stats["stalledBatches"] >= 2)
        )
        if stats["deferred"]:
            stats["deferReason"] = "当前页面没有推进，换词或换方向；未确认岗位已耗尽"
            event(
                s, task["id"], "search.path_deferred", stats["query"] + "：" + stats["deferReason"]
            )
        await put(s, "search_state", state)
        commands = [c for c in await items(s, "command") if c["taskId"] == task["id"]]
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
                await self.service.command(s, "detail", task["id"], {"url": job["url"]}, id)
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
