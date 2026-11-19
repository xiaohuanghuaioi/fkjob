import pytest
from test_contact_limits import NOTICE, seed_live

from app.composition import build_container
from app.core.config import Settings
from app.domain.sync import changes_after
from app.infra.db import Quota, scoped_recipient, today


def evidence(used=120, remaining=30, account="a", day=None):
    return {
        "used": used,
        "remaining": remaining,
        "accountId": account,
        "day": day or today(),
        "message": f"您今天已与{used}位BOSS沟通，还可沟通{remaining}位",
    }


async def test_platform_count_and_local_receipts_remain_distinct_and_push_identically(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("a")
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets[:2]])
        for result in (
            {"ok": True, "uncertain": False, "message": "sent"},
            {"ok": False, "uncertain": True, "message": "unknown"},
        ):
            command = await jobs.next_command()
            assert command
            await jobs.command_result(command["id"], result)
        before = container.db.revision
        await jobs.observe_communication_quota(evidence())
        data = await jobs.dashboard("live")
        quota = data["quota"]
        assert (quota["used"], quota["confirmed"], quota["uncertain"]) == (2, 1, 1)
        assert quota["localRemaining"] == 148
        assert quota["platform"]["used"] == 120
        assert quota["platform"]["remaining"] == quota["remaining"] == 30
        assert (await changes_after(container.db, before))["quota"] == quota
        await jobs.contact([targets[2]["id"]])
        command = await jobs.next_command()
        assert command
        await jobs.command_result(command["id"], {"ok": True, "uncertain": False})
        quota = (await jobs.dashboard("live"))["quota"]
        assert quota["remaining"] == 29
        assert quota["platform"]["used"] == 120  # Never invent a new platform observation.
        assert quota["platform"]["localUsedSinceObservation"] == 1
        cursor = container.db.revision
        await jobs.observe_communication_quota(evidence())
        assert container.db.revision == cursor  # A still-open old notice is not a fresh balance.
        await jobs.observe_communication_quota(
            {**evidence(), "message": "相同计数，弹窗按钮文字变化"}
        )
        assert container.db.revision == cursor
        assert (await jobs.dashboard("live"))["quota"]["remaining"] == 29
    finally:
        await container.db.close()
    restarted = await build_container(Settings(data_dir=tmp_path))
    try:
        assert (await restarted.jobs.dashboard("live"))["quota"]["remaining"] == 29
    finally:
        await restarted.db.close()


async def test_lower_platform_count_is_not_overwritten_by_local_message_receipts(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("a")
        async with jobs.db.transaction() as session:
            for index in range(137):
                session.add(
                    Quota(
                        id=f"quota-{index}",
                        day=today(),
                        recipient=scoped_recipient(jobs.account_key("a"), f"recipient-{index}"),
                        command_id=f"command-{index}",
                        status="used" if index < 129 else "uncertain",
                    )
                )
        await jobs.observe_communication_quota(evidence())
        quota = (await jobs.dashboard("live"))["quota"]
        assert quota["confirmed"] == 129 and quota["uncertain"] == 8
        assert quota["localRemaining"] == 13 and quota["remaining"] == 30
        assert quota["platform"]["used"] == 120
        # Resolving an older uncertain send cannot hide a later new send.
        async with jobs.db.transaction() as session:
            row = await session.get(Quota, "quota-136")
            row.status = "released"
            session.add(
                Quota(
                    id="new-quota",
                    day=today(),
                    recipient=scoped_recipient(jobs.account_key("a"), "new-recipient"),
                    command_id="new-command",
                    status="used",
                )
            )
        assert (await jobs.dashboard("live"))["quota"]["remaining"] == 29
    finally:
        await container.db.close()


async def test_platform_observations_are_scoped_to_verified_account_and_shanghai_day(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("a")
        await jobs.observe_communication_quota(evidence(account="b"))
        await jobs.observe_communication_quota(evidence(day="2000-01-01"))
        assert (await jobs.dashboard("live"))["quota"]["platform"] is None
        await jobs.observe_communication_quota(evidence())
        await jobs.observe_boss_account("b")
        assert (await jobs.dashboard("live"))["quota"]["platform"] is None
        await jobs.observe_boss_account("a")
        assert (await jobs.dashboard("live"))["quota"]["remaining"] == 30
        monkeypatch.setattr("app.infra.db.today", lambda: "2099-01-02")
        monkeypatch.setattr("app.domain.service.today", lambda: "2099-01-02")
        assert (await jobs.dashboard("live"))["quota"]["platform"] is None
    finally:
        await container.db.close()


@pytest.mark.parametrize(("used", "remaining", "expected"), [(148, None, 2), (None, 7, 7)])
async def test_does_not_fabricate_missing_platform_counts(tmp_path, used, remaining, expected):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("a")
        await jobs.observe_communication_quota(evidence(used=used, remaining=remaining))
        quota = (await jobs.dashboard("live"))["quota"]
        assert quota["remaining"] == expected
        assert quota["platform"]["used"] == used
        assert quota["platform"]["remaining"] == remaining
    finally:
        await container.db.close()


async def test_platform_zero_stops_queued_sends_and_real_limit_overrides_available_balance(
    tmp_path,
):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("a")
        targets = await seed_live(jobs)
        await jobs.contact([j["id"] for j in targets])
        await jobs.observe_communication_quota(evidence(used=150, remaining=0))
        quota = (await jobs.dashboard("live"))["quota"]
        assert quota["confirmed"] == quota["uncertain"] == quota["remaining"] == 0
        assert quota["platform"]["used"] == 150
        assert await jobs.next_command() is None
        await jobs.observe_communication_quota(evidence())
        await jobs.observe_contact_limit(NOTICE)
        assert (await jobs.dashboard("live"))["quota"]["remaining"] == 0
    finally:
        await container.db.close()


async def test_managed_browser_collects_platform_quota_from_session_probe(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        browser = container.boss_browser
        await browser._sync_account_probe(
            {
                "data": {
                    "state": "connected",
                    "accountId": "a",
                    "communicationQuota": evidence(),
                }
            }
        )
        quota = (await container.jobs.dashboard("live"))["quota"]
        assert quota["platform"]["used"] == 120 and quota["remaining"] == 30
        await browser._observe_current_quota(evidence(used=150, remaining=0, account="old"))
        assert (await container.jobs.dashboard("live"))["quota"]["remaining"] == 30
    finally:
        await container.db.close()
