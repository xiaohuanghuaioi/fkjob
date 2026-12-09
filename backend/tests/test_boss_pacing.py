"""Offline clock-driven checks: no sleeps and no BOSS traffic."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.composition import build_container
from app.core.config import Settings
from app.domain import boss_pacing
from app.infra.db import get, now, require
from app.main import create_app


def settings(tmp_path, **overrides):
    overrides.setdefault("boss_wait_variation_ratio", 0)
    overrides.setdefault("boss_read_rest_variation_ratio", overrides["boss_wait_variation_ratio"])
    overrides.setdefault("boss_greet_wait_variation_ratio", overrides["boss_wait_variation_ratio"])
    overrides.setdefault("boss_rest_every", 20)
    overrides.setdefault("boss_read_step_seconds", 5)
    return Settings(
        data_dir=tmp_path,
        boss_read_interval_seconds=10,
        boss_send_interval_seconds=30,
        boss_rest_seconds=180,
        **overrides,
    )


def test_load_reduction_defaults_and_policy_are_shared_with_both_executors(tmp_path, monkeypatch):
    for name in (
        "BOSS_READ_INTERVAL_SECONDS",
        "BOSS_SEND_INTERVAL_SECONDS",
        "BOSS_REST_SECONDS",
        "BOSS_READ_REST_SECONDS",
        "BOSS_READ_REST_VARIATION_RATIO",
        "BOSS_GREET_REST_SECONDS",
        "BOSS_GREET_WAIT_VARIATION_RATIO",
    ):
        monkeypatch.delenv("FKJOB_" + name, raising=False)
    config = Settings(data_dir=tmp_path, _env_file=None)
    shared = boss_pacing.policy(config)
    assert shared["readIntervalSeconds"] == 20
    assert shared["sendIntervalSeconds"] == 45
    assert shared["restEvery"] == 10
    assert shared["restSeconds"] == 600
    assert shared["readRestSeconds"] == 60
    assert shared["readRestVariationRatio"] == 0.5
    assert shared["greetRestSeconds"] == 90
    assert shared["greetWaitVariationRatio"] == 0
    assert shared["scrollIntervalMs"] == 20000
    assert shared["maxSearchLoadActions"] == 20


@pytest.mark.parametrize(
    "first_action,rest_seconds", [("search", 135), ("greet", 600), ("resume", 1200)]
)
def test_read_rest_applies_only_to_read_bursts(tmp_path, monkeypatch, first_action, rest_seconds):
    config = Settings(
        data_dir=tmp_path,
        boss_read_rest_seconds=90,
        boss_rest_seconds=600,
        boss_rest_every=10,
        boss_wait_variation_ratio=1,
    )
    monkeypatch.setattr(boss_pacing.random, "uniform", lambda low, high: high)
    clock = datetime.fromisoformat("2026-11-16T10:00:00+08:00")
    state = None
    for action in [first_action, *(["detail"] * 9)]:
        state = boss_pacing.window(state, action, clock.isoformat(), config, finished=False)
        state = boss_pacing.window(state, action, clock.isoformat(), config, finished=True)
        remaining = boss_pacing.remaining(state, clock.isoformat())
        clock += timedelta(seconds=remaining)

    assert state["reason"] == "rest"
    assert remaining == rest_seconds


@pytest.mark.parametrize("upper", [False, True])
@pytest.mark.parametrize("action", ["search", "detail"])
def test_read_burst_rests_60_to_90_seconds_without_shortening_page_intervals(
    tmp_path, monkeypatch, upper, action
):
    config = Settings(
        data_dir=tmp_path,
        boss_read_interval_seconds=20,
        boss_read_rest_seconds=60,
        boss_read_rest_variation_ratio=0.5,
        boss_rest_every=10,
        boss_wait_variation_ratio=1,
        _env_file=None,
    )
    monkeypatch.setattr(boss_pacing.random, "uniform", lambda low, high: high if upper else low)
    clock = datetime.fromisoformat("2026-11-25T10:00:00+08:00")
    state = None
    for index in range(10):
        state = boss_pacing.window(state, action, clock.isoformat(), config, finished=False)
        clock += timedelta(seconds=2)
        state = boss_pacing.window(state, action, clock.isoformat(), config, finished=True)
        wait = boss_pacing.remaining(state, clock.isoformat())
        if index < 9:
            assert state["reason"] == "interval"
            assert wait == (40 if upper else 20)
        else:
            assert state["reason"] == "rest"
            assert wait == (90 if upper else 60)
        clock += timedelta(seconds=wait)


def test_32_greetings_fit_half_an_hour_at_observed_execution_times(tmp_path):
    config = Settings(
        data_dir=tmp_path,
        boss_send_interval_seconds=45,
        boss_greet_rest_seconds=90,
        boss_greet_wait_variation_ratio=0,
        boss_rest_every=10,
    )
    start = datetime.fromisoformat("2026-11-22T18:15:10+08:00")
    clock = start
    state = None
    for index in range(32):
        state = boss_pacing.window(state, "greet", clock.isoformat(), config, finished=False)
        clock += timedelta(seconds=4)  # Rounded up from the last batch's longest operation.
        state = boss_pacing.window(state, "greet", clock.isoformat(), config, finished=True)
        if index < 31:
            clock += timedelta(seconds=boss_pacing.remaining(state, clock.isoformat()) + 2)

    assert clock - start <= timedelta(minutes=30)


@pytest.mark.parametrize("pick_upper", [False, True])
@pytest.mark.parametrize("action,minimum", [("detail", 10), ("greet", 30), ("resume", 30)])
def test_varied_wait_is_bounded_and_the_sample_survives_completion(
    tmp_path, monkeypatch, action, minimum, pick_upper
):
    config = settings(tmp_path, boss_wait_variation_ratio=1)
    draws = []

    def choose(low, high):
        draws.append((low, high))
        return high if pick_upper else low

    monkeypatch.setattr(boss_pacing.random, "uniform", choose)
    start = datetime.fromisoformat("2026-11-16T10:00:00+08:00")
    state = boss_pacing.window(None, action, start.isoformat(), config, finished=False)
    assert draws == [(minimum, minimum * 2)]
    end = start + timedelta(seconds=100)
    state = boss_pacing.window(state, action, end.isoformat(), config, finished=True)
    expected = minimum * (2 if pick_upper else 1)
    assert boss_pacing.remaining(state, end.isoformat()) == expected
    for _ in range(3):
        assert boss_pacing.snapshot(state, end.isoformat(), config)["waitSeconds"] == expected
    assert len(draws) == 1


def test_varied_rest_uses_a_saved_choice_and_never_shortens_the_minimum(tmp_path, monkeypatch):
    config = settings(tmp_path, boss_wait_variation_ratio=1, boss_rest_every=1)
    monkeypatch.setattr(boss_pacing.random, "uniform", lambda low, high: high)
    start = "2026-11-16T10:00:00+08:00"
    state = boss_pacing.window(None, "detail", start, config, finished=False)
    assert state["operationRestSeconds"] == 360
    # A restarted executor finishes using the saved sample, with no new draw.
    monkeypatch.setattr(boss_pacing.random, "uniform", lambda low, high: pytest.fail("rerolled"))
    state = boss_pacing.window(state, "detail", start, config, finished=True)
    assert boss_pacing.remaining(state, start) == 360
    assert state["reason"] == "rest"
    assert state["burstCount"] == 0


@pytest.mark.parametrize(
    "action,gap", [("detail", 10), ("search", 10), ("greet", 30), ("resume", 30)]
)
def test_interval_starts_after_operation_finishes(tmp_path, action, gap):
    config = settings(tmp_path)
    start = datetime.fromisoformat("2026-11-16T10:00:00+08:00")
    state = boss_pacing.window(None, action, start.isoformat(), config, finished=False)
    # A long-running action must still be followed by a full quiet interval.
    end = start + timedelta(seconds=100)
    state = boss_pacing.window(state, action, end.isoformat(), config, finished=True)
    assert boss_pacing.remaining(state, end.isoformat()) == gap
    assert (
        boss_pacing.snapshot(state, (end + timedelta(seconds=gap)).isoformat(), config)[
            "waitSeconds"
        ]
        == 0
    )


def test_periodic_rest_and_a_real_idle_break_reset_the_burst(tmp_path):
    config = settings(tmp_path, boss_rest_every=2)
    clock = datetime.fromisoformat("2026-11-16T10:00:00+08:00")
    state = None
    for _ in range(2):
        state = boss_pacing.window(state, "detail", clock.isoformat(), config, finished=False)
        state = boss_pacing.window(state, "detail", clock.isoformat(), config, finished=True)
        clock += timedelta(seconds=10)
    assert state["reason"] == "rest" and state["burstCount"] == 0
    assert boss_pacing.remaining(state, clock.isoformat()) == 170
    clock += timedelta(seconds=180)
    state = boss_pacing.window(state, "detail", clock.isoformat(), config, finished=False)
    assert state["burstCount"] == 1


async def queue_reads(jobs, count=3):
    async with jobs.db.transaction() as session:
        return [
            await jobs.command(
                session,
                "detail",
                f"offline-task-{i}",
                {"url": "https://www.zhipin.com/job_detail/fixture.html"},
            )
            for i in range(count)
        ]


async def test_queue_rest_auto_continues_and_duplicate_result_does_not_delay_it(
    tmp_path, monkeypatch
):
    clock = datetime.fromisoformat(now())
    monkeypatch.setattr("app.domain.service.now", lambda: clock.isoformat())
    container = await build_container(settings(tmp_path, boss_rest_every=2))
    jobs = container.jobs
    try:
        queued = await queue_reads(jobs)
        jobs.bridge.update(lastSeen=clock.isoformat(), ready=True, armed=True)
        first = await jobs.next_command()
        assert first and first["id"] in {c["id"] for c in queued}
        clock += timedelta(seconds=100)
        jobs.bridge["lastSeen"] = clock.isoformat()
        assert await jobs.next_command() is None  # Still leased, even after the start gate.
        await jobs.command_result(first["id"], {"ok": True})
        assert jobs.pacing_state()["waitSeconds"] == 10
        clock += timedelta(seconds=9)
        assert await jobs.next_command() is None
        await jobs.command_result(first["id"], {"ok": False, "uncertain": True})
        assert jobs.pacing_state()["waitSeconds"] == 1
        clock += timedelta(seconds=1)
        second = await jobs.next_command()
        assert second and second["id"] != first["id"]
        await jobs.command_result(second["id"], {"ok": True})
        assert jobs.pacing_state()["reason"] == "rest"
        assert jobs.pacing_state()["waitSeconds"] == 180
        clock += timedelta(seconds=179)
        jobs.bridge["lastSeen"] = clock.isoformat()
        assert await jobs.next_command() is None
        clock += timedelta(seconds=1)
        third = await jobs.next_command()
        assert third and {first["id"], second["id"], third["id"]} == {c["id"] for c in queued}
        # No command was dropped and no extra task/continue submission was needed.
        assert len(await jobs.commands()) == 3
    finally:
        await container.db.close()


async def test_restart_and_account_switch_preserve_the_device_gate(tmp_path, monkeypatch):
    clock = datetime.fromisoformat(now())
    monkeypatch.setattr("app.domain.service.now", lambda: clock.isoformat())
    config = settings(tmp_path)
    container = await build_container(config)
    try:
        await queue_reads(container.jobs)
        container.jobs.bridge.update(lastSeen=clock.isoformat(), ready=True)
        command = await container.jobs.next_command()
        assert command
        await container.jobs.command_result(command["id"], {"ok": True})
        await container.db.close()
        container = await build_container(config)
        jobs = container.jobs
        await jobs.observe_boss_account("fixture-switched-account")
        jobs.bridge.update(lastSeen=clock.isoformat(), ready=True)
        assert jobs.pacing_state()["waitSeconds"] == 10
        assert await jobs.next_command() is None
        clock += timedelta(seconds=10)
        assert await jobs.next_command()
    finally:
        await container.db.close()


async def test_interrupted_lease_recovery_also_preserves_a_completion_gap(tmp_path, monkeypatch):
    clock = datetime.fromisoformat(now())
    monkeypatch.setattr("app.domain.service.now", lambda: clock.isoformat())
    config = settings(tmp_path)
    container = await build_container(config)
    try:
        await queue_reads(container.jobs, count=1)
        container.jobs.bridge.update(lastSeen=clock.isoformat(), ready=True)
        command = await container.jobs.next_command()
        assert command
        await container.db.close()
        clock += timedelta(seconds=100)
        container = await build_container(config)
        jobs = container.jobs
        jobs.bridge.update(lastSeen=clock.isoformat(), ready=True)
        assert jobs.pacing_state()["waitSeconds"] == 10
        assert await jobs.next_command() is None
        async with jobs.db.read() as session:
            recovered = await require(session, "command", command["id"])
            assert recovered["status"] == "queued"
        clock += timedelta(seconds=10)
        next_read = await jobs.next_command()
        assert next_read and next_read["id"] == command["id"]
    finally:
        await container.db.close()


async def test_history_checks_share_the_serial_gate_and_security_stop_wins(tmp_path, monkeypatch):
    clock = datetime.fromisoformat(now())
    monkeypatch.setattr("app.domain.service.now", lambda: clock.isoformat())
    container = await build_container(settings(tmp_path))
    jobs = container.jobs
    try:
        await queue_reads(jobs)
        jobs.bridge.update(lastSeen=clock.isoformat(), ready=True)
        assert await jobs.begin_history_read()
        clock += timedelta(seconds=15)
        assert not await jobs.begin_history_read()
        assert await jobs.next_command() is None
        await jobs.finish_history_read()
        assert jobs.pacing_state()["waitSeconds"] == 10
        clock += timedelta(seconds=10)
        command = await jobs.next_command()
        assert command
        assert not await jobs.begin_history_read()
        await jobs.command_result(command["id"], {"ok": True})
        await jobs.observe_access_guard(
            "BOSS_ACCESS_RESTRICTED", "访问受限，将于 2099-11-19 14:40 恢复正常"
        )
        clock += timedelta(days=1)
        assert await jobs.next_command() is None
        assert not await jobs.begin_history_read()
        async with jobs.db.read() as session:
            assert await get(session, "meta", "boss_pacing")
    finally:
        await container.db.close()


async def test_invoke_supplies_the_same_read_policy_without_changing_business_args(tmp_path):
    container = await build_container(settings(tmp_path))
    try:
        page = AsyncMock()
        page.url = "https://www.zhipin.com/web/geek/job"
        page.is_closed = lambda: False
        page.evaluate.side_effect = [None, {"ok": True, "data": []}]
        await container.boss_browser._invoke("search", {"maxJobs": 150}, page)
        args = page.evaluate.call_args.args[1][1]
        assert args["maxJobs"] == 150
        assert args["_pacing"]["scrollIntervalMs"] == 5000
    finally:
        await container.db.close()


def test_extension_gets_the_same_configured_policy(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        token = client.get("/api/bridge/pairing").json()["token"]
        state = client.get(
            "/api/bridge/access", headers={"Authorization": "Bearer " + token}
        ).json()
        assert state["pacing"]["readIntervalSeconds"] == 10
        assert state["pacing"]["sendIntervalSeconds"] == 30
        assert state["pacing"]["restEvery"] == 20
        assert state["pacing"]["restSeconds"] == 180


async def test_extension_remains_connected_through_expected_rest_but_not_forever(
    tmp_path, monkeypatch
):
    clock = datetime.fromisoformat(now())
    monkeypatch.setattr("app.domain.service.now", lambda: clock.isoformat())
    container = await build_container(settings(tmp_path, boss_rest_every=1))
    jobs = container.jobs
    try:
        jobs.bridge.update(
            lastSeen=clock.isoformat(), transport="extension", ready=True, armed=True
        )
        assert await jobs.begin_history_read()
        await jobs.finish_history_read()
        clock += timedelta(seconds=181)
        assert jobs.bridge_state()["connected"]
        assert jobs.bridge_state()["armed"]
        clock += timedelta(seconds=61)
        assert not jobs.bridge_state()["connected"]
    finally:
        await container.db.close()
