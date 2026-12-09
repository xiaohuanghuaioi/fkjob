import asyncio
import copy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON,
    Index,
    Integer,
    String,
    UniqueConstraint,
    delete,
    func,
    literal_column,
    select,
    text,
)
from sqlalchemy import (
    event as sa_event,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.schema import CreateIndex

from app.infra.diagnostics import redact
from app.infra.projection import public_record


def now() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()


def today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def uid(prefix: str) -> str:
    return prefix + "_" + uuid4().hex[:20]


class Base(DeclarativeBase):
    pass


class Record(Base):
    __tablename__ = "records"
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


# Keep the JSON paths literal so SQLite can use the expression indexes.
COMMAND_STATUS = func.json_extract(Record.data, literal_column("'$.status'"))
COMMAND_TASK = func.json_extract(Record.data, literal_column("'$.taskId'"))
COMMAND_TYPE = func.json_extract(Record.data, literal_column("'$.type'"))
COMMAND_INDEXES = (
    Index("ix_records_kind_type", Record.kind, COMMAND_TYPE),
    Index("ix_records_kind_status_type", Record.kind, COMMAND_STATUS, COMMAND_TYPE),
    Index("ix_records_kind_task_type", Record.kind, COMMAND_TASK, COMMAND_TYPE),
)


class Event(Base):
    __tablename__ = "run_events"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String, index=True)
    type: Mapped[str] = mapped_column(String)
    message: Mapped[str] = mapped_column(String)
    at: Mapped[str] = mapped_column(String)


class RunTrace(Base):
    __tablename__ = "run_traces"
    __table_args__ = (Index("ix_run_traces_run_seq", "run_id", "seq"),)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String)
    command_id: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String, nullable=True)
    step: Mapped[str] = mapped_column(String)
    at: Mapped[str] = mapped_column(String)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class Quota(Base):
    __tablename__ = "contact_quota"
    __table_args__ = (UniqueConstraint("day", "recipient"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    day: Mapped[str] = mapped_column(String, index=True)
    recipient: Mapped[str] = mapped_column(String)
    command_id: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String)  # reserved/used/uncertain/released


async def boss_account_key(session: AsyncSession) -> str:
    account = await get(session, "meta", "boss_account")
    return account.get("key", "") if account else ""


def scoped_recipient(account: str, recipient: str) -> str:
    return f"account:{account}:{recipient}" if account else recipient


async def account_quota_rows(session: AsyncSession, day: str | None = None) -> list[Quota]:
    account = await boss_account_key(session)
    rows = (await session.scalars(select(Quota).where(Quota.day == (day or today())))).all()
    prefix = f"account:{account}:"
    return (
        [q for q in rows if q.recipient.startswith(prefix)]
        if account
        else [q for q in rows if not q.recipient.startswith("account:")]
    )


async def quota_snapshot(session: AsyncSession, day: str | None = None) -> dict[str, Any]:
    day = day or today()
    settings = await require(session, "meta", "settings")
    rows = await account_quota_rows(session, day)
    confirmed = sum(q.status == "used" for q in rows)
    uncertain = sum(q.status == "uncertain" for q in rows)
    used = confirmed + uncertain
    reserved = sum(q.status == "reserved" for q in rows)
    local_remaining = max(0, settings["dailyBudget"] - used - reserved)
    remaining = local_remaining
    platform = None
    observed = await get(session, "meta", "boss_quota")
    account = await boss_account_key(session)
    if (
        observed
        and observed.get("active")
        and observed.get("day") == day
        and account
        and observed.get("accountKey") == account
    ):
        if "localCommandsAtObservation" in observed:
            counted = set(observed["localCommandsAtObservation"])
            since = sum(
                q.status in {"used", "uncertain"} and q.command_id not in counted for q in rows
            )
        else:
            since = max(0, used - observed["localUsedAtObservation"])
        platform = {
            k: observed.get(k) for k in ("used", "remaining", "message", "observedAt", "day")
        }
        platform["localUsedSinceObservation"] = since
        # A verified platform count covers manual activity too. It is not the
        # number of custom messages confirmed by this tool.
        if platform["used"] is not None:
            remaining = max(0, settings["dailyBudget"] - platform["used"] - since - reserved)
        if platform["remaining"] is not None:
            remaining = min(remaining, max(0, platform["remaining"] - since - reserved))
    limit = await get(session, "meta", "boss_contact_limit")
    if (
        limit
        and limit.get("active")
        and limit.get("day") == day
        and limit.get("accountKey", "") == account
    ):
        remaining = 0
    return {
        "used": used,
        "confirmed": confirmed,
        "uncertain": uncertain,
        "reserved": reserved,
        "limit": settings["dailyBudget"],
        "localRemaining": local_remaining,
        "remaining": remaining,
        "platform": platform,
    }


class StateChange(Base):
    __tablename__ = "state_changes"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


@sa_event.listens_for(Session, "before_flush")
def collect_changes(session: Session, _context: Any, _instances: Any) -> None:
    if not session.info.get("publish_changes"):
        return
    for row in session.new | session.dirty | session.deleted:
        if isinstance(row, Quota):
            session.info["quota_changed"] = True
        elif isinstance(row, Event) and row in session.new:
            session.info.setdefault("events", {})[id(row)] = row


class Database:
    """One local process/worker; serialize writes, commit action + quota + events together."""

    def __init__(self, url: str) -> None:
        self.engine = create_async_engine(url, connect_args={"timeout": 30})
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.revision = 0
        self.generation = 0

    async def initialize(self) -> None:
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(Base.metadata.create_all)
            for index in COMMAND_INDEXES:
                await conn.execute(CreateIndex(index, if_not_exists=True))
        async with self.read() as session:
            self.revision = await session.scalar(select(func.max(StateChange.seq))) or 0

    def notify(self) -> None:
        self.generation += 1
        self.changed.set()

    async def wait_for_change(self, generation: int, timeout: float = 15) -> None:
        # Clear before comparing so a commit between comparison and wait is retained.
        self.changed.clear()
        if self.generation != generation:
            return
        with suppress(TimeoutError):
            await asyncio.wait_for(self.changed.wait(), timeout)

    @asynccontextmanager
    async def read(self) -> AsyncIterator[AsyncSession]:
        # WAL lets a consistent read snapshot coexist with the serialized writer.
        async with self.sessions() as session, session.begin():
            await session.execute(text("BEGIN"))
            yield session

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self.lock, self.sessions() as session:
            session.info["publish_changes"] = True
            async with session.begin():
                yield session
                await session.flush()
                patches = []
                for (kind, id), (previous, current) in session.info.get("records", {}).items():
                    if previous == current:
                        continue
                    fields = (
                        current
                        if previous is None
                        else {
                            k: v
                            for k, v in current.items()
                            if k not in previous or previous[k] != v
                        }
                    )
                    patches.append(
                        {
                            "kind": kind,
                            "id": id,
                            "replace": previous is None,
                            "data": fields,
                            "unset": [k for k in previous or {} if k not in current],
                            "scope": {
                                k: current[k]
                                for k in ("mode", "conversationId", "jobId", "taskId")
                                if k in current
                            },
                        }
                    )
                events = [event_json(e) for e in session.info.get("events", {}).values()]
                data: dict[str, Any] = {"changes": patches, "events": events}
                if session.info.get("quota_changed") or any(
                    p["kind"] == "meta"
                    and p["id"] in {"settings", "boss_contact_limit", "boss_account", "boss_quota"}
                    for p in patches
                ):
                    data["quota"] = await quota_snapshot(session)
                change = None
                if patches or events or "quota" in data:
                    change = StateChange(data=data)
                    session.add(change)
                    await session.flush()
                    if change.seq % 100 == 0:
                        await session.execute(
                            delete(StateChange).where(StateChange.seq < change.seq - 2000)
                        )
            # Notify only after commit: subscribers can never observe rolled-back writes.
            if change:
                self.revision = change.seq
                self.notify()

    async def close(self) -> None:
        await self.engine.dispose()

    async def trace(
        self,
        run_id: str,
        step: str,
        data: dict[str, Any],
        *,
        command_id: str | None = None,
        attempt_id: str | None = None,
    ) -> None:
        async with self.transaction() as session:
            trace(session, run_id, step, data, command_id=command_id, attempt_id=attempt_id)


async def get(s: AsyncSession, kind: str, id: str) -> dict[str, Any] | None:
    row = await s.get(Record, (kind, id))
    return copy.deepcopy(row.data) if row else None


async def require(s: AsyncSession, kind: str, id: str) -> dict[str, Any]:
    row = await get(s, kind, id)
    if row is None:
        raise ValueError("记录不存在：" + kind)
    return row


async def items(s: AsyncSession, kind: str) -> list[dict[str, Any]]:
    return [
        copy.deepcopy(row.data)
        for row in (await s.scalars(select(Record).where(Record.kind == kind))).all()
    ]


async def command_items(
    s: AsyncSession,
    *,
    task_id: str | None = None,
    statuses: tuple[str, ...] | None = None,
    types: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Keep unrelated command history out of queue and search processing."""
    stmt = select(Record.data).where(Record.kind == "command")
    if task_id is not None:
        stmt = stmt.where(COMMAND_TASK == task_id)  # noqa: SIM300 - typed SQL expression
    if statuses is not None:
        stmt = stmt.where(COMMAND_STATUS.in_(statuses))
    if types is not None:
        stmt = stmt.where(COMMAND_TYPE.in_(types))
    # Keep the previous record order without making SQLite scan the primary
    # index just to satisfy ORDER BY before it has filtered the history.
    return sorted((await s.scalars(stmt)).all(), key=lambda command: command["id"])


async def put(s: AsyncSession, kind: str, value: dict[str, Any]) -> None:
    row = await s.get(Record, (kind, value["id"]))
    if row and row.data == value:
        return
    current = public_record(kind, value)
    if current is not None and s.info.get("publish_changes"):
        key = (kind, value["id"])
        records = s.info.setdefault("records", {})
        previous = (
            records[key][0] if key in records else public_record(kind, row.data) if row else None
        )
        if previous and previous.get("archived") and not current.get("archived"):
            previous = None
        records[key] = (previous, current)
    if row:
        row.data = copy.deepcopy(value)
    else:
        s.add(Record(kind=kind, id=value["id"], data=copy.deepcopy(value)))
    await s.flush()


def event(s: AsyncSession, run: str, type: str, message: str) -> None:
    s.add(Event(run_id=run, type=type, message=message, at=now()))
    trace(s, run, type, {"message": message})


def trace(
    s: AsyncSession,
    run: str,
    step: str,
    data: dict[str, Any],
    *,
    command_id: str | None = None,
    attempt_id: str | None = None,
) -> None:
    s.add(
        RunTrace(
            run_id=run,
            command_id=command_id,
            attempt_id=attempt_id,
            step=step,
            at=now(),
            data=redact(data),
        )
    )


def trace_json(row: RunTrace) -> dict[str, Any]:
    return {
        "seq": row.seq,
        "runId": row.run_id,
        "commandId": row.command_id,
        "attemptId": row.attempt_id,
        "step": row.step,
        "at": row.at,
        "data": row.data,
    }


def event_json(e: Event) -> dict[str, Any]:
    return {"seq": e.seq, "runId": e.run_id, "type": e.type, "message": e.message, "at": e.at}
