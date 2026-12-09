"""Validate execution claims against task records, never infer user intent from keywords."""

import re
from typing import Any

OPERATIONS = {"search_jobs", "schedule_search", "switch_search", "resume_task"}
TASK_ID = re.compile(r"\brun_[a-zA-Z0-9_-]+\b")
EXECUTED = re.compile(
    r"(?:已(?:经)?|刚才|刚刚).{0,18}(?:新建|创建|建立|建好|启动|恢复|触发|继续了)"
    r"|(?:继续|搜索|任务).{0,8}已(?:经)?.{0,4}(?:触发|建立|创建|恢复|启动)"
)
NEGATED = re.compile(r"未|没|尚未|不能|无法|不曾|不存在|无效|编造|错误|查无")
ACTIVE_STATE = re.compile(
    r"(?:当前|目前|现在|任务).{0,16}(?:排队中|排队准备|还在排队|正在执行|正在搜索|正在采集)"
)


def resumable_search(tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Never silently fall back from a newer finished search to an unrelated older one."""
    latest = max(tasks, key=lambda task: task["createdAt"], default=None)
    return (
        latest
        if latest
        and (
            latest["status"] in {"queued", "in_progress", "required_action"}
            or latest.get("canContinueSearch")
        )
        else None
    )


def search_reply_error(
    text: str, latest: dict[str, Any] | None, results: list[dict[str, Any]]
) -> str:
    known = {latest["id"]: latest} if latest else {}
    operations = []
    for result in results:
        if not result.get("ok", True):
            continue
        if task := result.get("task"):
            known[task["id"]] = task
            if result.get("tool") in OPERATIONS:
                operations.append(task)
        for task in result.get("tasks", []):
            known[task["id"]] = task
    for sentence in re.split(r"[。！？，,；;\n]", text):
        if NEGATED.search(sentence):
            continue
        for id in TASK_ID.findall(sentence):
            if id not in known:
                return (
                    f"任务号 {id} 不在本轮真实任务记录或工具结果中。不得编造任务或沿用历史回复中的假任务。"
                    "请按用户要求实际调用 search_jobs、switch_search 或 resume_task，再根据返回结果回答。"
                )
        if EXECUTED.search(sentence) and not operations:
            return (
                "本轮没有成功的创建或恢复搜索工具回执，不能声称已建立、已启动或已触发继续。"
                "历史 assistant 回复不是执行证据。用户要求执行时请实际调用相应工具；"
                "仅查询历史任务时须明确是在报告已有状态，不得声称本轮已操作。"
            )
        current = operations[-1] if operations else latest
        if ACTIVE_STATE.search(sentence) and (
            not current or current.get("status") not in {"queued", "in_progress"}
        ):
            return (
                "真实搜索任务未在排队或执行，不能沿用历史回复声称正在运行。"
                "请查询当前状态；需要继续时实际调用恢复工具，需要新条件时创建或改搜。"
            )
    return ""
