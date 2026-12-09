"""One-shot durable search schedules, using the task as the idempotency key."""

from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.db import event, items, now, put, trace

if TYPE_CHECKING:
    from app.domain.service import JobService


def scheduled_time(value: str) -> str:
    try:
        start = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("定时启动时间须为带时区的 ISO 日期时间") from exc
    if start.tzinfo is None:
        raise ValueError("定时启动时间必须带时区，例如 2026-12-04T00:00:00+08:00")
    if start <= datetime.fromisoformat(now()):
        raise ValueError("定时启动时间必须晚于当前时间，请重新查询当前时间")
    return start.astimezone(ZoneInfo("Asia/Shanghai")).isoformat()


async def dispatch_due(service: "JobService", session: AsyncSession) -> None:
    clock = datetime.fromisoformat(now())
    for task in await items(session, "task"):
        if (
            task.get("stage") != "scheduled"
            or task["status"] != "required_action"
            or task.get("conversationDeletedAt")
            or datetime.fromisoformat(task["scheduledAt"]) > clock
        ):
            continue
        if task.get("source") != "liepin" and (
            service.access_guard or not service.bridge_state()["ready"]
        ):
            if not task.get("scheduleWaitingForBrowser"):
                task.update(
                    scheduleWaitingForBrowser=True,
                    message="定时已到，等待 BOSS 连接、登录和操作页面就绪后自动开始搜索。",
                    updatedAt=now(),
                )
                await put(session, "task", task)
                event(session, task["id"], "schedule.waiting_browser", task["message"])
            continue
        task.pop("scheduleWaitingForBrowser", None)
        task.update(scheduleTriggeredAt=now(), updatedAt=now())
        # Trigger and command creation share the same transaction. Restarting
        # or calling maintenance twice cannot dispatch another search.
        if task.get("source") == "liepin":
            task.update(status="queued", stage="liepin", message="定时已到，猎聘搜索已排队")
            await put(session, "task", task)
        else:
            await service.start_search(session, task)
        trace(
            session,
            task["id"],
            "schedule.triggered",
            {
                "scheduledAt": task["scheduledAt"],
                "triggeredAt": task["scheduleTriggeredAt"],
                "status": task["status"],
                "stage": task["stage"],
            },
        )
        event(
            session,
            task["id"],
            "task.schedule_triggered",
            "定时已到，已启动搜索；浏览器未就绪时等待连接",
        )
