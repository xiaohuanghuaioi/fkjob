"""Persisted, bounded waits shared by all local BOSS executors."""

import math
import random
from datetime import datetime, timedelta
from typing import Any

from app.core.config import Settings


def policy(config: Settings) -> dict[str, Any]:
    return {
        "readIntervalSeconds": config.boss_read_interval_seconds,
        "sendIntervalSeconds": config.boss_send_interval_seconds,
        "restEvery": config.boss_rest_every,
        "restSeconds": config.boss_rest_seconds,
        "scrollIntervalMs": int(config.boss_read_step_seconds * 1000),
        "waitVariationRatio": config.boss_wait_variation_ratio,
        # One queued read may consume at most one additional list load. A
        # batch's internal pagination must not bypass persisted rest accounting.
        "maxSearchLoadActions": 1,
    }


def enabled(config: Settings) -> bool:
    return any(
        (
            config.boss_read_interval_seconds,
            config.boss_send_interval_seconds,
            config.boss_rest_seconds,
        )
    )


def remaining(state: dict[str, Any] | None, clock: str) -> float:
    if not state or not state.get("nextAllowedAt"):
        return 0
    return max(
        0,
        (
            datetime.fromisoformat(state["nextAllowedAt"]) - datetime.fromisoformat(clock)
        ).total_seconds(),
    )


def window(
    saved: dict[str, Any] | None, action: str, clock: str, config: Settings, *, finished: bool
) -> dict[str, Any]:
    state = dict(saved or {})
    stamp = datetime.fromisoformat(clock)
    count = state.get("burstCount", 0)
    if not finished:
        # An actual break already taken counts as a rest; account switches and
        # task switches do not reset this device-wide counter.
        previous = state.get("lastCompletedAt")
        if (
            previous
            and (stamp - datetime.fromisoformat(previous)).total_seconds()
            >= config.boss_rest_seconds
        ):
            count = 0
        count += 1
    rest_due = count >= config.boss_rest_every and config.boss_rest_seconds > 0
    base = (
        config.boss_send_interval_seconds
        if action in {"greet", "resume"}
        else config.boss_read_interval_seconds
    )

    # Choose once per operation and persist the choice. Reading the countdown,
    # duplicate receipts and restart recovery cannot reroll the waiting period.
    def choose(seconds: float) -> float:
        if not seconds or not config.boss_wait_variation_ratio:
            return seconds
        return round(random.uniform(seconds, seconds * (1 + config.boss_wait_variation_ratio)), 3)

    if not finished or "operationIntervalSeconds" not in state:
        state["operationIntervalSeconds"] = choose(base)
        state["operationRestSeconds"] = choose(config.boss_rest_seconds) if rest_due else 0
    gap = max(base, state["operationIntervalSeconds"])
    # Set a minimum at lease time too, so a process restart cannot erase it.
    # The complete rest starts after the operation has actually finished.
    if finished and rest_due:
        gap = max(gap, config.boss_rest_seconds, state.get("operationRestSeconds", 0))
    after = (stamp + timedelta(seconds=gap)).isoformat()
    if state.get("nextAllowedAt") and datetime.fromisoformat(
        state["nextAllowedAt"]
    ) > datetime.fromisoformat(after):
        after = state["nextAllowedAt"]
    state.update(
        id="boss_pacing",
        nextAllowedAt=after,
        burstCount=0 if finished and rest_due else count,
        reason="rest" if finished and rest_due else "interval",
    )
    if finished:
        state["lastCompletedAt"] = clock
    return state


def snapshot(state: dict[str, Any] | None, clock: str, config: Settings) -> dict[str, Any]:
    wait = math.ceil(remaining(state, clock))
    rest = (state or {}).get("reason") == "rest"
    return {
        **policy(config),
        "waitSeconds": wait,
        "nextAllowedAt": (state or {}).get("nextAllowedAt") if wait else None,
        "reason": ("rest" if rest else "interval") if wait else None,
        "message": ("连续操作后休息" if rest else "慢速访问间隔") + f"，约 {wait} 秒后继续"
        if wait
        else "慢速访问已启用",
    }
