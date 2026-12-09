import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_boss_browser import BrowserPage

from app.composition import build_container
from app.core.config import Settings
from app.domain.diagnostics import export_run, traces
from app.domain.schemas import Criteria, ResultInput, TaskInput
from app.infra.db import Database, RunTrace, event, now, put, require, trace
from app.infra.diagnostics import redact
from app.main import create_app


async def test_trace_retains_all_steps_across_restart_and_sync_pruning(tmp_path):
    url = "sqlite+aiosqlite:///" + str(tmp_path / "trace.sqlite3")
    db = Database(url)
    await db.initialize()
    async with db.transaction() as session:
        await put(session, "task", {"id": "run", "status": "required_action"})
        for index in range(120):
            event(session, "run", "fixture.step", str(index))
        trace(
            session,
            "run",
            "browser.error",
            {"api_key": "do-not-save", "input": {"query": "AI Agent"}},
            command_id="cmd",
            attempt_id="first",
        )
        trace(
            session, "run", "browser.finished", {"ok": True}, command_id="cmd", attempt_id="second"
        )
    await db.close()
    db = Database(url)
    await db.initialize()
    try:
        first = await traces(db, "run", 0, 100)
        second = await traces(db, "run", first["cursor"], 100)
        assert first["more"] and not second["more"]
        all_rows = first["traces"] + second["traces"]
        assert len(all_rows) == 122
        assert all_rows[-2]["attemptId"] == "first" and all_rows[-1]["attemptId"] == "second"
        assert all_rows[-2]["data"]["api_key"] == "[redacted]"
        bundle = "".join([line async for line in export_run(db, "run")])
        assert "do-not-save" not in bundle
        lines = [json.loads(line) for line in bundle.splitlines()]
        assert sum(line["kind"] == "trace" for line in lines) == 122
        assert sum(line["kind"] == "event" for line in lines) == 120
    finally:
        await db.close()


@pytest.mark.parametrize("invalid", [{"ok": True, "unexpected": "value"}, {"ok": "not-a-boolean"}])
async def test_browser_validation_preserves_raw_input_field_error_and_stage(
    tmp_path, monkeypatch, invalid
):
    container = await build_container(Settings(data_dir=tmp_path))
    browser, jobs = container.boss_browser, container.jobs
    page = BrowserPage()
    page.url = "https://www.zhipin.com/job_detail/fixture.html"
    monkeypatch.setattr(browser, "_execution_page", AsyncMock(return_value=page))
    monkeypatch.setattr(browser, "_wait_content", AsyncMock())
    monkeypatch.setattr(browser, "_invoke", AsyncMock(return_value=invalid))
    completion = AsyncMock(return_value=[])
    monkeypatch.setattr(jobs, "command_result", completion)
    command = {
        "id": "cmd",
        "taskId": "run",
        "attemptId": "try-1",
        "type": "detail",
        "args": {"url": page.url},
    }
    try:
        await browser._execute(command)
        result = completion.await_args.args[1]
        assert result["code"] == "RESULT_VALIDATION_ERROR"
        assert result["meta"]["stage"] == "validate_result"
        assert result["meta"]["validationErrors"][0]["loc"]
        async with jobs.db.read() as session:
            rows = list(
                await session.scalars(select(RunTrace).where(RunTrace.step == "browser.error"))
            )
        assert len(rows) == 1 and rows[0].attempt_id == "try-1"
        assert rows[0].data["rawResult"] == invalid
        assert "ValidationError" in rows[0].data["error"]["traceback"]
    finally:
        await container.db.close()


async def test_adapter_source_is_pinned_to_the_imported_backend_schema(tmp_path, monkeypatch):
    container = await build_container(Settings(data_dir=tmp_path))
    browser = container.boss_browser
    source = browser._adapter_source
    page = BrowserPage()
    page.evaluate = AsyncMock(side_effect=[None, {"ok": True, "data": [], "observedData": []}])
    monkeypatch.setattr(
        "app.infra.boss_browser.ADAPTER",
        SimpleNamespace(read_text=lambda: "incompatible-edited-adapter"),
    )
    try:
        result = await browser._invoke("search", {"maxPages": 1}, page)
        assert page.evaluate.await_args_list[0].args[0] == source
        assert ResultInput.model_validate(result).observedData == []
    finally:
        await container.db.close()


async def test_failure_resume_keeps_both_attempts_and_error_clears_only_on_success(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    jobs.bridge.update(lastSeen=now(), ready=True)
    try:
        task = await jobs.create_task(TaskInput(prompt="上海前端", criteria=Criteria()))
        first = await jobs.next_command()
        await jobs.command_result(
            first["id"],
            {
                "ok": False,
                "uncertain": False,
                "code": "RESULT_VALIDATION_ERROR",
                "message": "observedData 校验失败",
                "meta": {"stage": "validate_result"},
            },
        )
        async with jobs.db.read() as session:
            saved = await require(session, "task", task["id"])
            assert saved["readError"]["attemptId"] == first["attemptId"]
        await jobs.resume_task(task["id"])
        second = await jobs.next_command()
        assert first["id"] == second["id"] and first["attemptId"] != second["attemptId"]
        await jobs.command_result(
            second["id"], {"ok": True, "uncertain": False, "data": [], "observedData": []}
        )
        async with jobs.db.read() as session:
            assert "readError" not in await require(session, "task", task["id"])
            rows = list(
                await session.scalars(select(RunTrace).where(RunTrace.step == "command.result"))
            )
        assert len(rows) == 2
        assert rows[0].data["result"]["code"] == "RESULT_VALIDATION_ERROR"
        assert rows[1].data["result"]["ok"]
    finally:
        await container.db.close()


def test_diagnostics_api_and_download_include_history_beyond_dashboard(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        task = client.post("/api/tasks", json={"prompt": "上海前端22-30k", "mode": "demo"}).json()
        endpoint = f"/api/tasks/{task['id']}/diagnostics"
        result = client.get(endpoint + "?limit=1").json()
        assert len(result["traces"]) == 1 and result["more"]
        assert client.get(endpoint + "?limit=501").status_code == 422
        download = client.get(endpoint + "/export")
        assert download.status_code == 200
        assert "attachment" in download.headers["content-disposition"]
        rows = [json.loads(line) for line in download.text.splitlines()]
        assert rows[0]["kind"] == "manifest"
        assert any(row["kind"] == "event" for row in rows)
        assert any(row["kind"] == "trace" for row in rows)


def test_sensitive_fields_are_redacted_but_replayable_queries_remain():
    result = redact(
        {
            "Authorization": "Bearer secret",
            "storage_state": {"cookies": "hidden"},
            "url": "https://example.com/?query=Agent&token=hidden",
            "query": "AI Agent",
            "apiKey": "hidden",
        }
    )
    assert "hidden" not in json.dumps(result)
    assert result["query"] == "AI Agent" and "query=Agent" in result["url"]
