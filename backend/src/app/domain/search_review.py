"""Durable batch decisions; a plain resume must never answer for the user."""

from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.schemas import SearchPlan
from app.infra.db import event, get, now, put, require

if TYPE_CHECKING:
    from app.domain.service import JobService


async def request_review(s: AsyncSession, task: dict[str, Any], command: dict[str, Any]) -> bool:
    if task["mode"] != "live" or task["status"] == "canceled" or task.get("conversationDeletedAt"):
        return False
    state = await get(s, "search_state", task["id"])
    if state and state.get("autoReviewApproved"):
        return False
    settings = await require(s, "meta", "settings")
    if not settings.get("searchBatchReview", False):
        return False
    if await get(s, "search_review", command["id"]):
        return True
    recommended_ids = set(command.get("candidateIds", []))
    observed_ids = command.get("observedJobIds", [])
    meta = (command.get("result") or {}).get("meta") or {}
    previously_seen_ids = set(command.get("previouslySeenJobIds", []))
    candidate_input_ids = set(command.get("candidateInputIds", []))
    candidates = []
    if observed_ids:
        for id in observed_ids:
            listing = await get(s, "job_listing", id)
            row = (listing or {}).get("data")
            if row:
                prior = await get(s, "job", id)
                if id in recommended_ids:
                    reason = "符合系统列表初筛"
                elif id in previously_seen_ids or (
                    prior and task["id"] not in prior.get("taskIds", [])
                ):
                    reason = "此前已见过，按去重规则暂不推荐"
                elif id in candidate_input_ids:
                    reason = "浏览器已提交此卡片，但未通过系统列表初筛或剩余名额限制"
                else:
                    reason = "页面观察到，但未进入本批新增候选"
                candidates.append(
                    {
                        "id": id,
                        "externalId": row["externalId"],
                        "title": row["title"],
                        "company": row["company"],
                        "city": row["city"],
                        "salaryText": row["salaryText"],
                        "url": row["url"],
                        "recommended": id in recommended_ids,
                        "recommendationReason": reason,
                    }
                )
    else:
        # Keep old durable review records answerable after upgrading.
        for id in command.get("candidateIds", []):
            job = await get(s, "job", id)
            if job and task["id"] in job["taskIds"] and not job.get("archived"):
                candidates.append(
                    {
                        key: job[key]
                        for key in ("id", "externalId", "title", "company", "salaryText", "url")
                    }
                    | {"recommended": True}
                )
    if not candidates:
        return False
    review = {
        "id": command["id"],
        "taskId": task["id"],
        "kind": "list_batch" if observed_ids else "candidate_batch",
        "status": "pending",
        "query": command["args"]["query"],
        "groupId": command["args"].get("groupId"),
        "observedCount": int(meta.get("uniqueObserved") or len(observed_ids)),
        "recognizedCount": len(candidates),
        "unreadableCount": max(
            int(meta.get("unreadableCards") or 0),
            max(0, int(meta.get("uniqueObserved") or len(observed_ids)) - len(candidates)),
        ),
        "duplicateCount": int(meta.get("duplicateCount") or 0),
        "repeatedScanCount": int(meta.get("repeatedScanCount") or 0),
        "loadActions": int(meta.get("loadActions") or 0),
        "failedLoads": int(meta.get("failedLoads") or 0),
        "scrollTopBefore": meta.get("scrollTopBefore"),
        "scrollTopAfter": meta.get("scrollTopAfter"),
        "candidates": candidates,
        "createdAt": now(),
    }
    await put(s, "search_review", review)
    task.update(
        searchReview=review,
        status="required_action",
        stage="review_batch",
        agentEpoch=task.get("agentEpoch", 0) + 1,
        message=f"本批页面观测到 {len(candidates)} 个可核对职位卡片，请确认筛选结果后再继续。",
        updatedAt=now(),
    )
    await put(s, "task", task)
    event(s, task["id"], "search.review_requested", task["message"])
    return True


async def continue_without_review(service: "JobService", s: AsyncSession) -> None:
    """Release batch review gates without changing matches or manual pauses."""
    from app.infra.db import items

    for task in await items(s, "task"):
        review = task.get("searchReview") or {}
        if (
            review.get("status") != "pending"
            or task["status"] in {"canceled", "completed"}
            or task.get("conversationDeletedAt")
        ):
            continue
        state = await require(s, "search_state", task["id"])
        retained = set(state["pending"]) | set(state["accepted"])
        review.update(
            status="answered",
            choice="keep",
            selectedIds=sorted(row["id"] for row in review["candidates"] if row["id"] in retained),
            autoAcceptFuture=False,
            answeredAt=now(),
            answeredBy="system_review_disabled",
        )
        await put(s, "search_review", review)
        task["searchReview"] = review
        if task["stage"] == "review_batch":
            task.update(
                status="queued",
                stage="search",
                agentEpoch=task.get("agentEpoch", 0) + 1,
                message="已关闭列表人工确认，按系统筛选结果读取完整 JD 并继续搜索。",
                updatedAt=now(),
            )
            await put(s, "task", task)
            await service.search.schedule_pending_details(s, task, state)
            await service.advance(s, task)
        await put(s, "task", task)
        event(
            s,
            task["id"],
            "search.review_disabled",
            "已关闭列表人工确认，保留系统筛选结果和执行日志",
        )


async def answer_review(
    service: "JobService",
    task_id: str,
    review_id: str,
    choice: str,
    selected_ids: list[str] | None = None,
    auto_accept_future: bool = False,
) -> dict[str, Any]:
    async with service.db.transaction() as s:
        task = await require(s, "task", task_id)
        review = await require(s, "search_review", review_id)
        if review["taskId"] != task_id:
            raise ValueError("该确认选项不属于当前任务")
        if task.get("conversationDeletedAt") or task["status"] == "canceled":
            raise ValueError("任务已取消或对话已删除，不能提交确认")
        if review["status"] == "answered":
            if (
                review["choice"] != choice
                or (
                    selected_ids is not None
                    and sorted(set(selected_ids)) != review.get("selectedIds")
                )
                or auto_accept_future != review.get("autoAcceptFuture", False)
            ):
                raise ValueError("这批岗位已确认，请刷新查看当前批次")
            return task
        if (task.get("searchReview") or {}).get("id") != review_id:
            raise ValueError("待确认批次已改变，请刷新后重试")
        if choice == "pause":
            task.update(stage="paused", message="已暂停，待确认的这批岗位已保留。", updatedAt=now())
        else:
            state = await require(s, "search_state", task_id)
            candidate_ids = {row["id"] for row in review["candidates"]}
            if selected_ids is None:
                selected = candidate_ids if choice == "keep" else set()
            else:
                selected = set(selected_ids) if choice == "keep" else set()
                if selected - candidate_ids:
                    raise ValueError("所选岗位不属于当前批次")
            state["seenIds"] = sorted(
                set(state.get("seenIds", [])) | {row["externalId"] for row in review["candidates"]}
            )
            recommended = {
                row["id"] for row in review["candidates"] if row.get("recommended", False)
            }
            if auto_accept_future and (
                choice != "keep" or not recommended or selected != recommended
            ):
                raise ValueError("只有完全按系统建议确认本批时，才能自动处理后续批次")

            # Remove unchecked rows from this task, while keeping shared jobs
            # attached to any other task that already references them.
            for id in candidate_ids - selected:
                state["pending"].pop(id, None)
                state["accepted"].pop(id, None)
                job = await get(s, "job", id)
                if job:
                    job["taskIds"] = [tid for tid in job["taskIds"] if tid != task_id]
                    job.get("searchGroups", {}).pop(task_id, None)
                    if not job["taskIds"]:
                        job["archived"] = True
                    await put(s, "job", job)

            # User selection can recover a false negative from the list-level
            # filter. It still goes through the normal full-JD validation.
            if choice == "keep":
                plan = SearchPlan.model_validate(task["searchPlan"])
                group = next(
                    (group for group in plan.groups if group.id == review.get("groupId")),
                    None,
                )
                for row in review["candidates"]:
                    id = row["id"]
                    if id not in selected or id in state["pending"] or id in state["accepted"]:
                        continue
                    listing = await get(s, "job_listing", id)
                    if not listing:
                        continue
                    selected_group = next(
                        (
                            candidate_group
                            for candidate_group in ([group] if group else []) + plan.groups
                            if sum(
                                value == candidate_group.id for value in state["accepted"].values()
                            )
                            + sum(
                                value == candidate_group.id for value in state["pending"].values()
                            )
                            < candidate_group.count
                        ),
                        None,
                    )
                    if selected_group is None:
                        raise ValueError("所选岗位超过本任务剩余名额，请减少勾选后重试")
                    imported = await service.ingest(
                        s,
                        task,
                        [listing["data"]],
                        limit=plan.total,
                        criteria_override=plan.criteria(selected_group),
                    )
                    if not imported:
                        continue
                    job = imported[0]
                    job.setdefault("searchGroups", {})[task_id] = selected_group.id
                    state["pending"][id] = selected_group.id
                    await put(s, "job", job)

            if auto_accept_future:
                state["autoReviewApproved"] = True
            await put(s, "search_state", state)
            review.update(
                status="answered",
                choice=choice,
                selectedIds=sorted(selected),
                autoAcceptFuture=auto_accept_future,
                answeredAt=now(),
            )
            await put(s, "search_review", review)
            task["searchReview"] = review
            task.update(status="queued", stage="search", updatedAt=now())
            if auto_accept_future:
                task["message"] = (
                    f"已确认本批 {len(selected)} 个岗位，后续批次将按本批已确认的筛选结果自动处理。"
                )
            elif choice == "keep":
                task["message"] = f"已确认本批 {len(selected)} 个岗位，开始读取完整 JD 并继续搜索。"
            else:
                task["message"] = "已跳过本批列表项，继续搜索下一批。"
            await service.search.update_progress(s, task, state)
            await service.search.schedule_pending_details(s, task, state)
            await service.advance(s, task)
        await put(s, "task", task)
        event(
            s,
            task_id,
            "search.review_answered",
            {
                "keep": "已确认列表选择，保留所选岗位",
                "skip": "跳过本批岗位",
                "pause": "暂停并保留确认选项",
            }[choice],
        )
        return task
