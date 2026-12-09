"""Persistent local draft queue. Never invokes browser/message-sending commands."""

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.greetings import (
    GreetingSuperseded,
    draft_revision,
    model_draft_current,
)
from app.infra.db import event, get, items, now, put, require, uid

if TYPE_CHECKING:
    from app.domain.service import JobService

logger = logging.getLogger("fkjob.greetings")
ACTIVE = {"queued", "in_progress"}


def summarize(batch: dict[str, Any]) -> None:
    rows = batch["items"]
    batch["counts"] = {
        "total": len(rows),
        "completed": sum(r["status"] == "completed" for r in rows),
        "failed": sum(r["status"] == "failed" for r in rows),
        "skipped": sum(r["status"] in {"skipped", "canceled"} for r in rows),
        "pending": sum(r["status"] == "queued" for r in rows),
        "active": sum(r["status"] == "in_progress" for r in rows),
    }
    batch["updatedAt"] = now()


class GreetingBatches:
    def __init__(self, jobs: "JobService") -> None:
        self.jobs = jobs
        self.worker_lock = asyncio.Lock()

    async def recover(self, s: AsyncSession) -> None:
        for batch in await items(s, "greeting_batch"):
            if batch["status"] not in ACTIVE:
                continue
            for row in batch["items"]:
                if row["status"] == "in_progress":
                    row["status"] = "queued"
            batch["status"] = (
                "queued" if any(r["status"] == "queued" for r in batch["items"]) else "completed"
            )
            summarize(batch)
            await put(s, "greeting_batch", batch)

    async def enqueue(
        self, s: AsyncSession, task: dict[str, Any], force: bool = False
    ) -> dict[str, Any]:
        if task.get("conversationDeletedAt") or task["status"] == "canceled":
            raise ValueError("任务已取消或对话已删除")
        for batch in await items(s, "greeting_batch"):
            if batch["taskId"] == task["id"] and batch["status"] in ACTIVE:
                return batch
        settings = await require(s, "meta", "settings")
        if not settings.get("encryptedKey"):
            raise ValueError("请先在设置中配置模型，再整批生成招呼")
        profile = await require(s, "meta", "profile")
        jobs = sorted(
            [
                j
                for j in await items(s, "job")
                if task["id"] in j["taskIds"]
                and j["match"]["eligible"]
                and j["status"] in {"new", "shortlisted"}
                and not j.get("archived")
            ],
            key=lambda j: -j["match"]["score"],
        )[: task["criteria"]["budget"]]
        if not jobs:
            raise ValueError("当前任务没有尚未联系的匹配岗位")
        batch = {
            "id": uid("greetings"),
            "taskId": task["id"],
            "mode": task["mode"],
            "status": "queued",
            "createdAt": now(),
            "items": [],
        }
        for job in jobs:
            meta = job.get("greetingMeta", {})
            reason = ""
            if meta.get("method") == "manual":
                reason = "已保留手动编辑的招呼"
            elif len(job["description"].strip()) < 80:
                reason = "缺少完整 JD"
            elif (
                not force
                and meta.get("method") == "model"
                and (job["mode"] == "demo" or "libraryRevision" in meta)
                and model_draft_current(job, profile)
            ):
                reason = "已有当前版本的模型招呼"
            batch["items"].append(
                {
                    "jobId": job["id"],
                    "title": job["title"],
                    "company": job["company"],
                    "status": "skipped" if reason else "queued",
                    "message": reason,
                    "revision": draft_revision(job),
                    "attempts": 0,
                }
            )
        if all(r["status"] == "skipped" for r in batch["items"]):
            batch["status"] = "completed"
        summarize(batch)
        await put(s, "greeting_batch", batch)
        event(s, task["id"], "greetings.queued", f"整批招呼已排队，共 {len(jobs)} 个匹配岗位")
        return batch

    async def create(self, task_id: str, force: bool = False) -> dict[str, Any]:
        async with self.jobs.db.transaction() as s:
            return await self.enqueue(s, await require(s, "task", task_id), force)

    async def action(self, id: str, action: str) -> dict[str, Any]:
        async with self.jobs.db.transaction() as s:
            batch = await require(s, "greeting_batch", id)
            if action == "cancel":
                if batch["status"] not in ACTIVE:
                    return batch
                batch["status"] = "canceled"
                for row in batch["items"]:
                    if row["status"] in ACTIVE:
                        row.update(status="canceled", message="已停止生成")
            else:
                if batch["status"] in ACTIVE:
                    return batch
                task = await require(s, "task", batch["taskId"])
                if task.get("conversationDeletedAt") or task["status"] == "canceled":
                    raise ValueError("任务已取消或对话已删除")
                if not (await require(s, "meta", "settings")).get("encryptedKey"):
                    raise ValueError("请先配置模型")
                for row in batch["items"]:
                    if row["status"] != "failed":
                        continue
                    job = await require(s, "job", row["jobId"])
                    if job.get("greetingMeta", {}).get("method") == "manual":
                        row.update(status="skipped", message="已保留手动编辑的招呼")
                    else:
                        row.update(status="queued", message="", revision=draft_revision(job))
                batch["status"] = (
                    "queued"
                    if any(r["status"] == "queued" for r in batch["items"])
                    else "completed"
                )
            summarize(batch)
            await put(s, "greeting_batch", batch)
            event(
                s,
                batch["taskId"],
                "greetings." + action,
                "已停止批量生成" if action == "cancel" else "失败项已重新排队",
            )
            return batch

    async def claim(self, id: str) -> dict[str, Any] | None:
        async with self.jobs.db.transaction() as s:
            batch = await require(s, "greeting_batch", id)
            if batch["status"] not in ACTIVE:
                return None
            task = await get(s, "task", batch["taskId"])
            if not task or task.get("conversationDeletedAt") or task["status"] == "canceled":
                batch["status"] = "canceled"
                for row in batch["items"]:
                    if row["status"] in ACTIVE:
                        row.update(status="canceled", message="任务已取消或对话已删除")
                summarize(batch)
                await put(s, "greeting_batch", batch)
                return None
            row = next((r for r in batch["items"] if r["status"] == "queued"), None)
            if not row:
                return None
            row.update(status="in_progress", attempts=row["attempts"] + 1)
            batch["status"] = "in_progress"
            summarize(batch)
            await put(s, "greeting_batch", batch)
            event(s, batch["taskId"], "greetings.progress", f"正在为 {row['company']} 生成招呼")
            return row

    async def settle(self, id: str, job_id: str, status: str, message: str = "") -> None:
        async with self.jobs.db.transaction() as s:
            batch = await require(s, "greeting_batch", id)
            if batch["status"] == "canceled":
                return
            row = next(r for r in batch["items"] if r["jobId"] == job_id)
            if row["status"] == status and status == "completed":
                return
            row.update(status=status, message=message)
            summarize(batch)
            if not batch["counts"]["pending"] and not batch["counts"]["active"]:
                batch["status"] = "completed"
            await put(s, "greeting_batch", batch)
            counts = batch["counts"]
            event(
                s,
                batch["taskId"],
                "greetings.progress",
                f"招呼已生成 {counts['completed']}/{counts['total']}，保留 {counts['skipped']}，失败 {counts['failed']}",
            )

    async def run_next(self) -> bool:
        async with self.worker_lock:
            async with self.jobs.db.transaction() as s:
                batches = [b for b in await items(s, "greeting_batch") if b["status"] in ACTIVE]
            if not batches:
                return False
            batch = min(batches, key=lambda b: b["createdAt"])

            async def worker() -> None:
                while row := await self.claim(batch["id"]):
                    try:
                        await self.jobs.generate_greeting(
                            row["jobId"], expected_revision=row["revision"], batch_id=batch["id"]
                        )
                    except GreetingSuperseded as exc:
                        await self.settle(batch["id"], row["jobId"], "skipped", str(exc))
                    except (ValueError, httpx.HTTPError) as exc:
                        message = (
                            str(exc)
                            if isinstance(exc, ValueError)
                            else "模型服务请求失败：" + type(exc).__name__
                        )
                        await self.settle(batch["id"], row["jobId"], "failed", message)
                    except Exception:
                        logger.exception("Greeting draft failed for %s", row["jobId"])
                        await self.settle(batch["id"], row["jobId"], "failed", "生成失败，请重试")
                    else:
                        await self.settle(batch["id"], row["jobId"], "completed")

            await asyncio.gather(worker(), worker())
            return True

    async def loop(self) -> None:
        while True:
            try:
                if await self.run_next():
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Greeting queue deferred")
            await asyncio.sleep(1)
