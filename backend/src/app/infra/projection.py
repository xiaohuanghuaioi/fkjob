"""Public state sent to the local UI; credentials and document bodies stay server-side."""

import copy
from typing import Any

from app.domain.search_workflow import search_plan, search_summary


def can_continue_search(value: dict[str, Any]) -> bool:
    if value.get("status") != "completed" or value.get("conversationDeletedAt"):
        return False
    if value.get("liepinSearch"):
        summary = search_summary(value)
        return bool(
            summary["pendingDetails"] or (summary["remaining"] and not summary["exhausted"])
        )
    progress = value.get("searchProgress") or {}
    return bool(
        value.get("agentRuntime") == "langgraph"
        and value.get("agentConclusion") == "已达到本轮60批读取上限"
        and progress.get("found", 0) < progress.get("target", 0)
    )


def public_record(kind: str, value: dict[str, Any]) -> dict[str, Any] | None:
    if kind == "meta":
        if value["id"] == "settings":
            return {
                **{k: v for k, v in value.items() if k != "encryptedKey"},
                "hasApiKey": bool(value.get("encryptedKey")),
            }
        if value["id"] not in {"profile", "boss_contact_limit", "reply_monitor", "boss_quota"}:
            return None
    elif kind == "command":
        return {
            **{
                k: value[k]
                for k in ("id", "taskId", "jobId", "type", "status", "createdAt", "leasedAt")
                if k in value
            },
            "args": {},
            "result": {
                k: copy.deepcopy(v)
                for k, v in (value.get("result") or {}).items()
                if k in {"ok", "uncertain", "code", "message"}
            },
        }
    elif kind == "resume":
        return {k: copy.deepcopy(v) for k, v in value.items() if k not in {"html", "content"}}
    elif kind not in {
        "conversation",
        "task",
        "message",
        "job",
        "greeting_batch",
        "contact_batch",
        "thread",
    }:
        return None
    result = copy.deepcopy(value)
    if kind == "contact_batch":
        result.pop("accountKey", None)
    if kind == "task":
        result["canContinueSearch"] = can_continue_search(value)
        result["searchSummary"] = search_summary(value)
        if plan := search_plan(value):
            result["searchPlan"] = copy.deepcopy(plan)
    return result
