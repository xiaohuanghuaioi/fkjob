"""Recent public job data and account-scoped search positions, never send outcomes."""

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any

from app.domain.boss_filters import boss_filters
from app.domain.schemas import JobInput, SearchGroup
from app.infra.db import now

DETAIL_TTL = timedelta(hours=6)
LIST_TTL = timedelta(hours=2)


def fresh(at: str | None, ttl: timedelta) -> bool:
    try:
        age = datetime.fromisoformat(now()) - datetime.fromisoformat(at or "")
        return timedelta(0) <= age <= ttl
    except (ValueError, TypeError):
        return False


def cursor_key(
    task: dict[str, Any], query: str, account: str, filters: dict[str, str] | None = None
) -> str:
    plan = task["searchPlan"]
    # Different filters or accounts can expose a different result order.
    signature = {
        "account": account,
        "mode": task["mode"],
        "query": query.casefold(),
        "city": plan["city"],
        "groups": [
            {k: g.get(k) for k in ("roles", "salaryMin", "salaryMax", "salaryPolicy")}
            for g in plan["groups"]
        ],
        "excludes": plan.get("excludes", []),
        "excludeSeen": plan.get("excludeSeen", True),
        "taskId": task["id"] if not plan.get("excludeSeen", True) else None,
    }
    if filters is None and plan.get("groups"):
        group = SearchGroup.model_validate(plan["groups"][0])
        filters = boss_filters(group, plan.get("companySizeMin"))
    if filters:
        signature["bossFilters"] = filters
    if plan.get("companySizeMin") is not None:
        signature["companySizeMin"] = plan["companySizeMin"]
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()


def detail_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return {k: job[k] for k in JobInput.model_fields if k in job}


def reusable_detail(cached: dict[str, Any] | None, job: dict[str, Any]) -> bool:
    if not cached or not fresh(cached.get("verifiedAt"), DETAIL_TTL):
        return False
    row = cached["data"]
    if len(row.get("description", "").strip()) < 80:
        return False
    # A changed list card invalidates the old detail, including salary/location.
    return all(
        not job.get(k) or job.get(k) == row.get(k)
        for k in ("externalId", "title", "company", "companySizeText", "city", "salaryText")
    )
