"""Durable send receipts; queue exhaustion and confirmed delivery are distinct."""

import hashlib
from collections import defaultdict
from copy import deepcopy
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.matching import recipient
from app.infra.db import event, get, items, now, put


def public(batch: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in batch.items() if key != "accountKey"}


def account_key(batch: dict[str, Any], commands: list[dict[str, Any]]) -> str:
    """Legacy batches can be attributed only when their commands agree on the account."""
    if "accountKey" in batch:
        return str(batch["accountKey"])
    ids = {row.get("commandId") for row in batch["items"]} - {None}
    keys = {c.get("accountKey", "") for c in commands if c["id"] in ids}
    return keys.pop() if len(keys) == 1 else ""


def duplicate_reason(related: dict[str, Any], *, same_batch: bool = False) -> tuple[str, str]:
    title = related["title"]
    if same_batch:
        return "same_batch_recipient", f"同一招聘方已在本批通过「{title}」安排联系，避免重复发送"
    if related["status"] == "uncertain":
        return "recipient_uncertain", f"同一招聘方的「{title}」沟通结果仍待核实，核实前不重复发送"
    if related["status"] in {"contacted", "replied", "resume_ready", "submitted", "completed"}:
        return "recipient_contacted", f"同一招聘方已通过「{title}」确认联系，避免重复发送"
    return "recipient_pending", f"同一招聘方的「{title}」已有排队或处理中的招呼，避免重复发送"


def explain_skips(
    batch: dict[str, Any], jobs: list[dict[str, Any]], commands: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Explain old generic receipts from evidence, without rewriting historical outcomes."""
    job_map = {j["id"]: j for j in jobs}
    rows = deepcopy([row for row in batch["items"] if row["status"] == "skipped"])
    for row in rows:
        if row.get("reasonCode"):
            continue
        job = job_map.get(row["jobId"])
        related = [
            (c, job_map[c["jobId"]])
            for c in commands
            if c["type"] == "greet"
            and c.get("jobId") in job_map
            and job
            and job_map[c["jobId"]].get("mode") == batch["mode"]
            and recipient(job_map[c["jobId"]]) == recipient(job)
            and c["createdAt"] <= batch["createdAt"]
            and c["status"] in {"completed", "uncertain", "queued", "leased"}
        ]
        if not related:
            row.update(reasonCode="unknown", message="历史回执未保存具体原因，现有记录不足以确定")
            continue
        command, other = max(related, key=lambda pair: pair[0]["createdAt"])
        code, message = duplicate_reason(
            {**other, "status": command["status"]},
            same_batch=command.get("contactBatchId") == batch["id"],
        )
        row.update(reasonCode=code, message=message, reasonSource="historical_records")
    return rows


def summarize(batch: dict[str, Any]) -> None:
    rows = batch["items"]
    counts = {
        status: sum(row["status"] == status for row in rows)
        for status in ("completed", "failed", "uncertain", "canceled", "skipped")
    }
    counts.update(
        total=len(rows),
        pending=sum(row["status"] == "queued" for row in rows),
        active=sum(row["status"] == "leased" for row in rows),
    )
    batch["counts"] = counts
    batch["status"] = (
        "in_progress"
        if counts["pending"] or counts["active"]
        else "required_action"
        if counts["uncertain"]
        else "completed"
    )
    batch["updatedAt"] = now()
    if batch["status"] != "in_progress" and not batch.get("finishedAt"):
        batch["finishedAt"] = now()


def receipt_status(command: dict[str, Any]) -> str:
    if (
        command["status"] == "failed"
        and not command.get("leasedAt")
        and (command.get("result") or {}).get("code") == "BOSS_CONTACT_LIMIT"
    ):
        return "canceled"  # The platform limit stopped this item before execution.
    return str(command["status"])


def receipt(job: dict[str, Any], command: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "jobId": job["id"],
        "title": job["title"],
        "company": job["company"],
        "commandId": command["id"] if command else None,
        "status": receipt_status(command) if command else "skipped",
        "message": (command.get("result") or {}).get("message", "") if command else "",
    }


async def update_command(session: AsyncSession, command: dict[str, Any]) -> None:
    if command["type"] != "greet" or not command.get("contactBatchId"):
        return
    batch = await get(session, "contact_batch", command["contactBatchId"])
    if not batch:
        return
    row = next((item for item in batch["items"] if item["commandId"] == command["id"]), None)
    if not row:
        return
    previous = (row["status"], row["message"])
    row.update(
        status=receipt_status(command), message=(command.get("result") or {}).get("message", "")
    )
    if previous == (row["status"], row["message"]):
        return
    was_running = batch["status"] == "in_progress"
    summarize(batch)
    await put(session, "contact_batch", batch)
    if was_running and batch["status"] != "in_progress":
        counts = batch["counts"]
        event(
            session,
            batch["taskId"],
            "contact.batch_finished",
            f"本批发送已结束：确认成功 {counts['completed']}、失败 {counts['failed']}、"
            f"待核实 {counts['uncertain']}、已停止 {counts['canceled']}、跳过 {counts['skipped']}",
        )


async def recover(session: AsyncSession) -> None:
    """Old commands have no request boundary; show them explicitly as historical records."""
    commands = [
        command for command in await items(session, "command") if command["type"] == "greet"
    ]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for command in commands:
        if command.get("contactBatchId"):
            await update_command(session, command)
        else:
            groups[(command["taskId"], command.get("accountKey", ""))].append(command)
    for (task_id, account), group in groups.items():
        task = await get(session, "task", task_id)
        if not task or task.get("conversationDeletedAt"):
            continue
        group.sort(key=lambda command: command["createdAt"])
        batch_id = (
            "contact_history_" + hashlib.sha256((task_id + account).encode()).hexdigest()[:20]
        )
        rows = []
        for command in group:
            job = await get(session, "job", command["jobId"])
            if not job:
                continue
            rows.append(receipt(job, command))
            command["contactBatchId"] = batch_id
            await put(session, "command", command)
        if not rows:
            continue
        batch = {
            "id": batch_id,
            "taskId": task_id,
            "mode": task["mode"],
            "source": "history",
            "createdAt": group[0]["createdAt"],
            "items": rows,
        }
        summarize(batch)
        await put(session, "contact_batch", batch)
