"""Shared search outcome contract, independent of the website's page controls."""

from typing import Any


def liepin_paths(task: dict[str, Any]) -> dict[str, Any]:
    """Upgrade legacy one-page searches without claiming unvisited pages are exhausted."""
    search = task["liepinSearch"]
    paths = search.setdefault("paths", {})
    for index, _ in enumerate(search["queries"]):
        paths.setdefault(str(index), {"page": 0, "exhausted": False, "seenIds": []})
    return paths


def search_plan(task: dict[str, Any]) -> dict[str, Any]:
    return task.get("searchPlan") or (task.get("liepinSearch") or {}).get("plan") or {}


def search_summary(task: dict[str, Any]) -> dict[str, Any]:
    counts = task.get("counts", {})
    plan = search_plan(task)
    target = plan.get("total", task.get("criteria", {}).get("budget", 0))
    list_only = bool(plan.get("listOnly"))
    found = (task.get("searchProgress") or {}).get(
        "found", counts.get("collected" if list_only else "matched", 0)
    )
    paths = (task.get("liepinSearch") or {}).get("paths", {})
    groups = (task.get("searchProgress") or {}).get("groups", [])
    exhausted = (
        all(path.get("exhausted") for path in paths.values())
        if paths
        else bool(groups) and all(group.get("exhausted") for group in groups)
    )
    pending = max(
        0, counts.get("collected", 0) - counts.get("detailed", 0) - counts.get("unavailable", 0)
    )
    return {
        "target": target,
        "found": found,
        "remaining": max(0, target - found),
        "pendingDetails": 0 if list_only else pending,
        "listOnly": list_only,
        "targetReached": bool(target) and found >= target and (list_only or pending == 0),
        "exhausted": exhausted,
    }


def result_message(task: dict[str, Any]) -> str:
    summary = search_summary(task)
    counts = task["counts"]
    label = "列表初筛通过" if summary["listOnly"] else "符合条件"
    text = (
        f"已收集 {counts['collected']} 个岗位，已读完整 JD {counts['detailed']} 份，"
        f"{label} {summary['found']}/{summary['target']} 个。"
    )
    if counts.get("unavailable"):
        text += f"其中 {counts['unavailable']} 个已停止招聘，不计入符合条件的目标。"
    if summary["targetReached"]:
        text += "搜索目标已完成。"
    elif summary["pendingDetails"]:
        text += f"还有 {summary['pendingDetails']} 份 JD 待读取，目标尚未完成。"
    elif summary["exhausted"]:
        text += f"已核实本次搜索词的可用结果已读完，还差 {summary['remaining']} 个。"
    else:
        text += f"目标尚未完成，还差 {summary['remaining']} 个，可从原进度继续搜索。"
    return text + "找到岗位不代表已发送招呼。"
