"""Read/export a run without the 80-event dashboard or 2000-change sync limits."""

import json
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select

from app.infra.db import (
    Database,
    Event,
    RunTrace,
    command_items,
    event_json,
    get,
    items,
    require,
    trace_json,
)
from app.infra.diagnostics import redact


async def traces(db: Database, run_id: str, after: int, limit: int) -> dict[str, Any]:
    async with db.read() as session:
        await require(session, "task", run_id)
        rows = list(
            await session.scalars(
                select(RunTrace)
                .where(RunTrace.run_id == run_id, RunTrace.seq > after)
                .order_by(RunTrace.seq)
                .limit(limit + 1)
            )
        )
        selected = rows[:limit]
        return {
            "runId": run_id,
            "traces": [trace_json(row) for row in selected],
            "cursor": selected[-1].seq if selected else after,
            "more": len(rows) > limit,
        }


async def export_run(db: Database, run_id: str) -> AsyncIterator[str]:
    def line(kind: str, data: Any) -> str:
        return json.dumps({"kind": kind, "data": redact(data)}, ensure_ascii=False) + "\n"

    # A consistent snapshot also retains legacy records that predate traces.
    async with db.read() as session:
        task = await require(session, "task", run_id)
        yield line(
            "manifest",
            {
                "version": 1,
                "runId": run_id,
                "task": task,
                "historicalTraceAvailable": "Only steps recorded after tracing was enabled have full payloads.",
            },
        )
        for command in await command_items(session, task_id=run_id):
            yield line("command", command)
        if search := await get(session, "search_state", run_id):
            yield line("search_state", search)
        for call in await items(session, "agent_call"):
            if call.get("taskId") == run_id:
                yield line("agent_call", call)
        for review in await items(session, "search_review"):
            if review.get("taskId") == run_id:
                yield line("search_review", review)
        for row in await session.scalars(
            select(Event).where(Event.run_id == run_id).order_by(Event.seq)
        ):
            yield line("event", event_json(row))
        cursor = 0
        while True:
            rows = list(
                await session.scalars(
                    select(RunTrace)
                    .where(RunTrace.run_id == run_id, RunTrace.seq > cursor)
                    .order_by(RunTrace.seq)
                    .limit(100)
                )
            )
            if not rows:
                break
            for receipt in rows:
                yield line("trace", trace_json(receipt))
            cursor = rows[-1].seq
