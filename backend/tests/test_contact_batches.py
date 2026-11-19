import copy

import pytest
from test_contact_limits import seed_live

from app.composition import build_container
from app.core.config import Settings
from app.domain import contact_batches
from app.domain.sync import changes_after
from app.infra.db import items, put, require


async def test_uncertain_requires_account_and_resolution_before_retry(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        await jobs.observe_boss_account("account-one")
        targets = await seed_live(jobs)
        result = await jobs.contact([targets[0]["id"]])
        command = await jobs.next_command()
        await jobs.command_result(command["id"], {"ok": False, "uncertain": True})
        assert not (await jobs.contact([targets[0]["id"]]))["accepted"]
        await jobs.observe_boss_account("account-two")
        with pytest.raises(ValueError, match="其他 BOSS 账号"):
            await jobs.resolve(command["id"], False)
        await jobs.observe_boss_account("account-one")
        await jobs.resolve(command["id"], False)
        jobs.bridge.update(lastSeen=command["createdAt"], armed=True)
        again = await jobs.contact([targets[0]["id"]])
        assert again["accepted"] == [targets[0]["id"]]
        assert again["batch"]["id"] != result["batch"]["id"]
        assert not (await jobs.contact([targets[0]["id"]]))["accepted"]
    finally:
        await container.db.close()


async def test_batch_receipt_tracks_mixed_results_and_manual_resolution_across_restart(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    targets = await seed_live(jobs)
    assert len(targets) == 3
    result = await jobs.contact([job["id"] for job in targets])
    batch_id = result["batch"]["id"]
    assert result["batch"]["counts"]["pending"] == 3
    before = container.db.revision
    uncertain = None
    for status in ["completed", "failed", "uncertain"]:
        command = await jobs.next_command()
        assert command and command["contactBatchId"] == batch_id
        current = (await jobs.dashboard("live"))["contactBatches"][0]
        assert current["counts"]["active"] == 1
        await jobs.command_result(
            command["id"],
            {
                "ok": status == "completed",
                "uncertain": status == "uncertain",
                "message": status,
            },
        )
        if status == "uncertain":
            uncertain = command
    batch = (await jobs.dashboard("live"))["contactBatches"][0]
    assert batch["status"] == "required_action"
    assert batch["counts"] == {
        "total": 3,
        "pending": 0,
        "active": 0,
        "completed": 1,
        "failed": 1,
        "uncertain": 1,
        "canceled": 0,
        "skipped": 0,
    }
    assert batch["finishedAt"]
    update = await changes_after(container.db, before)
    assert any(
        p["kind"] == "contact_batch" and p["data"]["counts"]["uncertain"] == 1
        for p in update["changes"]
    )
    assert len([e for e in update["events"] if e["type"] == "contact.batch_finished"]) == 1
    await jobs.command_result(uncertain["id"], {"ok": True, "uncertain": False})
    assert (await jobs.dashboard("live"))["contactBatches"][0] == batch
    await container.db.close()
    restarted = await build_container(Settings(data_dir=tmp_path))
    try:
        assert (await restarted.jobs.dashboard("live"))["contactBatches"][0] == batch
        await restarted.jobs.resolve(uncertain["id"], True)
        resolved = (await restarted.jobs.dashboard("live"))["contactBatches"][0]
        assert resolved["status"] == "completed"
        assert resolved["counts"]["completed"] == 2 and resolved["counts"]["uncertain"] == 0
        assert resolved["counts"]["failed"] == 1
        assert (
            next(item for item in resolved["items"] if item["commandId"] == uncertain["id"])[
                "message"
            ]
            == "已人工核实为已发送"
        )
    finally:
        await restarted.db.close()


async def test_distinct_requests_do_not_merge_and_skipped_jobs_do_not_count_as_sent(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        targets = await seed_live(jobs)
        first = await jobs.contact([targets[0]["id"]])
        second = await jobs.contact([targets[0]["id"], targets[1]["id"]])
        assert first["batch"]["id"] != second["batch"]["id"]
        assert second["batch"]["counts"]["skipped"] == 1
        skipped = next(row for row in second["batch"]["items"] if row["status"] == "skipped")
        assert skipped["reasonCode"] == "job_queued"
        assert skipped["message"]
        command = await jobs.next_command()
        await jobs.command_result(command["id"], {"ok": True, "uncertain": False})
        batches = {b["id"]: b for b in (await jobs.dashboard("live"))["contactBatches"]}
        assert batches[first["batch"]["id"]]["counts"]["completed"] == 1
        assert batches[second["batch"]["id"]]["counts"]["completed"] == 0
        assert batches[second["batch"]["id"]]["status"] == "in_progress"
    finally:
        await container.db.close()


async def test_duplicate_recruiters_record_distinct_batch_and_uncertain_reasons(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        service = container.jobs
        await service.observe_boss_account("receipt-account")
        targets = await seed_live(service)
        async with container.db.transaction() as session:
            for job in targets[1:]:
                job["recruiterId"] = targets[0]["recruiterId"]
                await put(session, "job", job)
        result = await service.contact([j["id"] for j in targets[:2]])
        assert len(result["accepted"]) == 1
        assert result["batch"]["items"][1]["reasonCode"] == "same_batch_recipient"
        assert targets[0]["title"] in result["batch"]["items"][1]["message"]
        assert "accountKey" not in result["batch"]
        command = await service.next_command()
        await service.command_result(command["id"], {"ok": False, "uncertain": True})
        result = await service.contact([targets[2]["id"]])
        row = result["batch"]["items"][0]
        assert row["reasonCode"] == "recipient_uncertain"
        assert "待核实" in row["message"]
        assert not result["accepted"]
        async with container.db.read() as session:
            persisted = await require(session, "contact_batch", result["batch"]["id"])
            assert persisted["accountKey"] == service.account_key("receipt-account")
            assert contact_batches.account_key(persisted, []) == persisted["accountKey"]
        assert all(
            "accountKey" not in b for b in (await service.dashboard("live"))["contactBatches"]
        )
    finally:
        await container.db.close()


async def test_legacy_skip_explanations_use_evidence_without_changing_receipts(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        service = container.jobs
        targets = await seed_live(service)
        targets[1]["recruiterId"] = targets[0]["recruiterId"]
        async with container.db.transaction() as session:
            await put(session, "job", targets[1])
        first = await service.contact([j["id"] for j in targets[:2]])
        batch = copy.deepcopy(first["batch"])
        row = batch["items"][1]
        row.pop("reasonCode")
        row["message"] = "已联系、条件或名额限制，本次未发送"
        original = copy.deepcopy(batch)
        async with container.db.read() as session:
            explained = contact_batches.explain_skips(
                batch, await items(session, "job"), await items(session, "command")
            )
        assert explained[0]["reasonCode"] == "same_batch_recipient"
        assert explained[0]["reasonSource"] == "historical_records"
        assert batch == original
        # Evidence from later attempts must never be used to explain an older skip.
        batch["createdAt"] = "2000-01-01T00:00:00+08:00"
        async with container.db.read() as session:
            explained = contact_batches.explain_skips(
                batch, await items(session, "job"), await items(session, "command")
            )
        assert explained[0]["reasonCode"] == "unknown"
    finally:
        await container.db.close()


async def test_limit_cancellation_is_reflected_and_never_reported_as_success(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        targets = await seed_live(jobs)
        await jobs.contact([job["id"] for job in targets])
        command = await jobs.next_command()
        await jobs.command_result(
            command["id"],
            {
                "ok": False,
                "uncertain": False,
                "code": "BOSS_CONTACT_LIMIT",
                "message": "今日沟通已达上限",
            },
        )
        batch = (await jobs.dashboard("live"))["contactBatches"][0]
        assert batch["status"] == "completed"
        assert batch["counts"]["completed"] == 0
        assert batch["counts"]["failed"] == 1
        assert batch["counts"]["canceled"] == len(targets) - 1
        assert batch["counts"]["pending"] == batch["counts"]["active"] == 0
    finally:
        await container.db.close()


async def test_restart_exposes_old_records_without_inventing_original_batch_boundaries(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    targets = await seed_live(jobs)
    async with container.db.transaction() as session:
        command = await jobs.command(
            session, "greet", targets[0]["taskIds"][-1], {}, targets[0]["id"]
        )
        command.update(status="uncertain", result={"message": "已点击发送，尚未确认"})
        await put(session, "command", command)
    await container.db.close()
    restarted = await build_container(Settings(data_dir=tmp_path))
    try:
        batch = (await restarted.jobs.dashboard("live"))["contactBatches"][0]
        assert batch["source"] == "history" and batch["status"] == "required_action"
        assert batch["counts"]["uncertain"] == 1 and batch["counts"]["completed"] == 0
        async with restarted.db.read() as session:
            persisted = await require(session, "command", command["id"])
            assert persisted["status"] == "uncertain"
            assert persisted["contactBatchId"] == batch["id"]
        assert await restarted.jobs.next_command() is None
    finally:
        await restarted.db.close()


async def test_account_switch_and_recovery_update_existing_receipts(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.observe_boss_account("first")
        targets = await seed_live(jobs)
        await jobs.contact([job["id"] for job in targets])
        command = await jobs.next_command()
        await jobs.observe_boss_account("second")
        async with container.db.transaction() as session:
            await jobs.recover(session, restart=True)
        batch = (await jobs.dashboard("live"))["contactBatches"][0]
        assert batch["counts"]["uncertain"] == 1
        assert batch["counts"]["canceled"] == len(targets) - 1
        assert batch["counts"]["completed"] == 0
        assert batch["status"] == "required_action"
        assert command["id"] in {item["commandId"] for item in batch["items"]}
    finally:
        await container.db.close()


async def test_invalid_task_context_does_not_create_commands_or_batch(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        targets = await seed_live(jobs)
        async with container.db.transaction() as session:
            task = copy.deepcopy(await require(session, "task", targets[0]["taskIds"][-1]))
            task["id"] = "unrelated"
            await put(session, "task", task)
        with pytest.raises(ValueError, match="当前求职任务"):
            await jobs.contact([targets[0]["id"]], "unrelated")
        async with container.db.read() as session:
            assert await items(session, "contact_batch") == []
            assert not [c for c in await items(session, "command") if c["type"] == "greet"]
    finally:
        await container.db.close()


@pytest.mark.parametrize("invalid", [None, "account", "body", "receipt", "title", "company"])
async def test_automatic_delivery_confirmation_requires_original_account_body_and_receipt(
    tmp_path, invalid
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        targets = await seed_live(jobs)
        await jobs.observe_boss_account("account-1")
        jobs.bridge.update(connected=True, ready=True, armed=True)
        result = await jobs.contact([targets[0]["id"]])
        command = await jobs.next_command()
        assert command
        await jobs.command_result(
            command["id"],
            {"ok": False, "uncertain": True, "code": "CHAT_SEND_UNCONFIRMED"},
        )
        account = jobs.account_key("account-1")
        text = command["args"]["text"]
        evidence = {
            "messageId": "server123",
            "status": "delivery",
            "title": command["args"]["title"],
            "company": command["args"]["company"],
        }
        if invalid == "account":
            await jobs.observe_boss_account("account-2")
        elif invalid == "body":
            text = "different"
        elif invalid == "receipt":
            evidence["status"] = "loading"
        elif invalid in {"title", "company"}:
            evidence[invalid] = "different"
        assert await jobs.confirm_greeting_delivery(command["id"], account, text, evidence) is (
            invalid is None
        )
        batch = next(
            b
            for b in (await jobs.dashboard("live"))["contactBatches"]
            if b["id"] == result["batch"]["id"]
        )
        assert batch["counts"]["completed"] == int(invalid is None)
        assert batch["counts"]["uncertain"] == int(invalid is not None)
        if invalid is None:
            assert not await jobs.confirm_greeting_delivery(command["id"], account, text, evidence)
            data = await jobs.dashboard("live")
            assert data["quota"]["used"] == 1
            assert (
                next(j for j in data["jobs"] if j["id"] == command["jobId"])["status"]
                == "contacted"
            )
    finally:
        await container.db.close()


@pytest.mark.parametrize(
    "title", ["课程顾问 前端（徐汇 ）", "带薪培训的前端接待-助贷新人保底15000", "前端接待 无责7000"]
)
async def test_wrong_occupation_repair_cancels_unsent_and_preserves_confirmed_send_history(
    tmp_path, title
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        targets = await seed_live(jobs)
        receipt = await jobs.contact([j["id"] for j in targets[:2]])
        sent = await jobs.next_command()
        assert sent
        await jobs.command_result(
            sent["id"], {"ok": True, "uncertain": False, "message": "delivered"}
        )
        async with jobs.db.transaction() as s:
            for job in targets[:2]:
                current = await require(s, "job", job["id"])
                current["title"] = title
                await put(s, "job", current)
            assert await jobs.exclude_wrong_occupations(s) == 2
            assert await jobs.exclude_wrong_occupations(s) == 0
        async with jobs.db.read() as s:
            for target in targets[:2]:
                job = await require(s, "job", target["id"])
                assert not job["match"]["eligible"] and job["archived"]
            command = await require(s, "command", sent["id"])
            assert command["status"] == "completed" and command["result"]["message"] == "delivered"
            batch = await require(s, "contact_batch", receipt["batch"]["id"])
            assert batch["counts"]["completed"] == 1 and batch["counts"]["canceled"] == 1
        assert await jobs.next_command() is None
    finally:
        await container.db.close()


@pytest.mark.parametrize("phase", ["contact", "execute"])
async def test_front_desk_sales_never_enters_or_executes_the_greeting_queue(tmp_path, phase):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        target = (await seed_live(jobs))[0]
        receipt = await jobs.contact([target["id"]]) if phase == "execute" else None
        async with jobs.db.transaction() as session:
            current = await require(session, "job", target["id"])
            current["title"] = "带薪培训的前端接待-助贷新人保底15000"
            # Simulate a stale cached eligible match from before the repair.
            current["match"]["eligible"] = True
            await put(session, "job", current)
        if phase == "contact":
            receipt = await jobs.contact([target["id"]])
            assert receipt["accepted"] == [] and receipt["skipped"] == [target["id"]]
        assert await jobs.next_command() is None
        data = await jobs.dashboard("live")
        assert data["quota"]["used"] == data["quota"]["reserved"] == 0
        if phase == "execute":
            batch = next(b for b in data["contactBatches"] if b["id"] == receipt["batch"]["id"])
            assert batch["counts"]["canceled"] == 1
            command = next(c for c in await jobs.commands() if c["jobId"] == target["id"])
            assert command["result"]["code"] == "OCCUPATION_MISMATCH"
    finally:
        await container.db.close()


async def test_occupation_repair_archives_ineligible_job_without_erasing_uncertain_delivery(
    tmp_path,
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    try:
        target = (await seed_live(jobs))[0]
        receipt = await jobs.contact([target["id"]])
        command = await jobs.next_command()
        assert command
        await jobs.command_result(
            command["id"],
            {"ok": False, "uncertain": True, "code": "CHAT_TARGET_UNCONFIRMED"},
        )
        async with jobs.db.transaction() as session:
            job = await require(session, "job", target["id"])
            job["title"] = "前端接待 无责7000"
            job["match"]["eligible"] = False
            await put(session, "job", job)
            assert await jobs.exclude_wrong_occupations(session) == 1
            assert await jobs.exclude_wrong_occupations(session) == 0
        async with jobs.db.read() as session:
            job = await require(session, "job", target["id"])
            saved = await require(session, "command", command["id"])
            batch = await require(session, "contact_batch", receipt["batch"]["id"])
            assert job["archived"] and not job["match"]["eligible"]
            assert job["status"] == saved["status"] == "uncertain"
            assert batch["counts"]["uncertain"] == 1
        assert (await jobs.dashboard("live"))["quota"]["uncertain"] == 1
    finally:
        await container.db.close()
