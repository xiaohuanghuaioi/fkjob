"""Local, persistent stop signals; none of these authorize automatic recovery."""

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

STOP_CODES = {"BOSS_ACCESS_RESTRICTED", "VERIFICATION_REQUIRED", "SECURITY_CHECK_LOOP"}


def recovery_time(message: str, meta: dict[str, Any] | None = None) -> str | None:
    value = (meta or {}).get("resumeAfter")
    if not isinstance(value, str):
        match = re.search(
            r"(?:将于|恢复时间[：:]?)\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)",
            message,
        )
        value = "T".join(match.groups()) if match else ""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return parsed.astimezone(ZoneInfo("Asia/Shanghai")).isoformat()


def can_check(guard: dict[str, Any], clock: str) -> bool:
    after = recovery_time("", guard)
    return not after or datetime.fromisoformat(clock) >= datetime.fromisoformat(after)


def stop_message(guard: dict[str, Any]) -> str:
    reason = guard["message"]
    after = recovery_time("", guard)
    date = (
        "平台提示恢复时间："
        + datetime.fromisoformat(after)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .strftime("%Y-%m-%d %H:%M")
        + "（北京时间）。"
        if after
        else ""
    )
    return (
        f"BOSS 访问保护已暂停全部自动读取和发送：{reason}。{date}"
        "请勿频繁刷新；处理后需在连接设置中手动检测，不会自动恢复任务或补发招呼。"
    )
