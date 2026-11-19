"""Read committed field changes for both live push and disconnect recovery."""

from typing import Any

from sqlalchemy import func, select

from app.infra.db import Database, StateChange


async def changes_after(db: Database, after: int) -> dict[str, Any]:
    async with db.read() as session:
        first, latest = (
            await session.execute(select(func.min(StateChange.seq), func.max(StateChange.seq)))
        ).one()
        latest = latest or 0
        if after > latest or (first and after < first - 1):
            return {"from": after, "cursor": latest, "reset": True}
        rows = (
            await session.scalars(
                select(StateChange)
                .where(StateChange.seq > after)
                .order_by(StateChange.seq)
                .limit(100)
            )
        ).all()
        patches: dict[tuple[str, str], dict[str, Any]] = {}
        events = []
        quota = None
        for row in rows:
            for patch in row.data["changes"]:
                key = patch["kind"], patch["id"]
                previous = patches.get(key)
                if previous and not patch["replace"]:
                    previous["data"].update(patch["data"])
                    for field in patch["unset"]:
                        previous["data"].pop(field, None)
                    previous["unset"] = list(
                        (set(previous["unset"]) | set(patch["unset"])) - set(patch["data"])
                    )
                    previous["scope"].update(patch["scope"])
                else:
                    patches[key] = patch
            events.extend(row.data["events"])
            if "quota" in row.data:
                quota = row.data["quota"]
        result = {
            "from": after,
            "cursor": rows[-1].seq if rows else after,
            "more": bool(rows and rows[-1].seq < latest),
            "changes": list(patches.values()),
            "events": events[-80:],
        }
        if quota is not None:
            result["quota"] = quota
        return result
