"""Check explicit contact-count claims against this turn's local observations.

This does not classify user intent. Every live BOSS turn gets a fresh snapshot;
these checks are a final guard for common numeric claims, not a prose generator.
"""

import re
from typing import Any

STATUS_LABELS = {
    "已确认成功": "completed",
    "确认成功": "completed",
    "已确认沟通": "completed",
    "沟通成功": "completed",
    "打了": "completed",
    "发了": "completed",
    "已发送": "completed",
    "成功发送": "completed",
    "成功发出": "completed",
    "发送成功": "completed",
    "成功": "completed",
    "结果待核实": "uncertain",
    "待核实": "uncertain",
    "失败": "failed",
    "排队中": "queued",
    "排队": "queued",
    "执行中": "leased",
    "取消": "canceled",
    "已停止": "canceled",
    "跳过": "skipped",
    "总数": "completed",
    "累计": "completed",
    "总共": "total",
    "共": "total",
    "还是": "completed",
    "仍然是": "completed",
    "打招呼": "completed",
    "招呼": "completed",
}
CLAIM = re.compile(
    r"(?P<label>" + "|".join(STATUS_LABELS) + r")\s*(?:了|是|为|有|共)?\s*[:：]?\s*"
    r"(?P<count>\d+)\s*(?P<unit>个|条|位|人)?"
)
CONTACT = re.compile(r"招呼|发送|沟通|联系|投递|简历|批次")
BATCH = re.compile(r"最近.{0,4}批|这.{0,2}批|本批|刚才|批次")
DAILY = re.compile(r"今天|今日|当天|日累计|总数")
HISTORICAL = re.compile(r"之前|此前|当时|原来|上次|旧(?:的)?(?:回复|数字|记录)|历史回复")


def contact_reply_error(
    text: str,
    snapshot: dict[str, Any] | None,
    tool_results: list[dict[str, Any]],
) -> str:
    """Return repair feedback for conflicting explicit statistics, or empty text.

    Explicit history comparisons and unrelated job/task counts are left alone.
    Daily totals, recent-batch counts, and resume sends stay separate. An explicit
    scoped/all-time tool result remains usable when the prose is not about today.
    """
    if not text or snapshot is None:
        return ""
    observations = snapshot.get("records", []) + [
        row for row in tool_results if row.get("ok", True)
    ]
    applications = [r for r in observations if r.get("tool") == "get_application_status"]
    batches = [r for r in observations if r.get("tool") == "get_contact_batch"]
    today = [r for r in applications if r.get("period") == "today" and r.get("scope") == "account"]
    daily = max(today, key=lambda r: r.get("asOf", ""), default=None)
    # An explicit non-daily/scoped query remains usable; otherwise prefer the
    # newest daily observation, including refreshes after model tool calls.
    scoped = [r for r in applications if r.get("period") != "today" or r.get("scope") != "account"]
    application = scoped[-1] if scoped else daily
    batch = max(batches, key=lambda r: r.get("asOf", ""), default=None)
    batch_scope = False
    kind = "greet"
    # Split into readable clauses but retain topic across a short statistics list.
    for clause in re.split(r"[。！？\n，,；;]", text.replace("**", "")):
        if not clause.strip():
            continue
        topic = list(re.finditer(r"简历|附件投递|招呼|沟通|联系", clause))
        if topic:
            kind = "resume" if topic[-1][0] in {"简历", "附件投递"} else "greet"
        if DAILY.search(clause):
            batch_scope = False
        elif BATCH.search(clause):
            batch_scope = True
        if HISTORICAL.search(clause):
            continue
        if re.search(r"搜索|读取|模型|构建", clause) and not CONTACT.search(clause):
            continue
        for match in CLAIM.finditer(clause):
            # A job target or search result is not a contact statistic.
            if re.match(
                r"(?:岗位|职位|方向|任务|次|秒|分钟|用户|公司|文件|附件|建议|[wWkK万千百.%％])",
                clause[match.end() :],
            ):
                continue
            label = match["label"]
            if label in {"累计", "共", "总共", "总数"} and not (
                CONTACT.search(text) or DAILY.search(clause) or batch_scope
            ):
                continue
            status = STATUS_LABELS[label]
            record = batch if batch_scope else daily if DAILY.search(text) else application
            if record is None:
                return "本轮没有可用的账号发送记录，不能给出确定的发送数量，请说明查询不可用。"
            counts = record.get("counts", {})
            if not batch_scope:
                counts = counts.get(kind, {})
                if status == "total":
                    status = "completed"
            elif status == "completed" and label in {"总数", "总共", "共"}:
                status = "total"
            if batch_scope:
                status = {"queued": "pending", "leased": "active"}.get(status, status)
            if status not in counts:
                continue
            expected = counts[status]
            actual = int(match["count"])
            if actual != expected:
                scope = "最近批次" if batch_scope else "当天" if record is daily else "所查范围"
                category = "简历投递" if kind == "resume" else "招呼"
                return (
                    f"回复中的{scope}{category}「{label} {actual}」与本轮记录不符："
                    f"{status}={expected}，查询时间 {record.get('asOf', snapshot.get('asOf'))}。"
                    "请依据 currentContactStatus 和本轮工具结果重写，历史回复不是最新事实；"
                    "最近批次和当天累计分别说明，不能猜测包含关系。"
                )
    return ""
