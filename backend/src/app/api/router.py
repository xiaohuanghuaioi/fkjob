import csv
import io
import json
import secrets
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse

from app.domain import library
from app.domain.connectors import BOSS_CITY_CODES
from app.domain.diagnostics import export_run, traces
from app.domain.schemas import (
    BossAccessGuardInput,
    BossRecoveryCheckInput,
    BrowserPermissionInput,
    ContactInput,
    ConversationPatch,
    FactInput,
    GreetingBatchInput,
    HeartbeatInput,
    ImportInput,
    JobPatch,
    LiepinContactInput,
    LiepinImportInput,
    MessageInput,
    ResolveInput,
    ResultInput,
    SearchReviewInput,
    SettingsInput,
    TaskInput,
)
from app.domain.search_review import answer_review
from app.domain.service import JobService
from app.domain.sync import changes_after
from app.infra.db import require

router = APIRouter(prefix="/api")


def service(request: Request) -> JobService:
    return request.app.state.container.jobs


Service = Annotated[JobService, Depends(service)]


def bridge_auth(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    expected = "Bearer " + request.app.state.container.jobs.token
    if not secrets.compare_digest(authorization or "", expected):
        raise HTTPException(401, "执行器配对码错误")


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "backend": "Python / FastAPI", "version": "0.1.0"}


@router.get("/dashboard")
async def dashboard(s: Service, mode: Literal["live", "demo"] = "live") -> dict[str, Any]:
    return await s.dashboard(mode)


@router.post("/tasks")
async def task(body: TaskInput, s: Service) -> dict[str, Any]:
    return await s.create_task(body)


@router.post("/messages", status_code=202)
async def message(body: MessageInput, s: Service) -> dict[str, Any]:
    return await s.chat.accept(body)


@router.post("/messages/{id}/retry", status_code=202)
async def retry_message(id: str, s: Service) -> dict[str, Any]:
    return await s.chat.retry(id)


@router.get("/conversations/search")
async def search_conversations(
    s: Service,
    mode: Literal["live", "demo"] = "live",
    q: Annotated[str, Query(max_length=120)] = "",
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
) -> dict[str, Any]:
    return {"results": await s.search_conversations(mode, q, limit)}


@router.get("/conversations/{id}")
async def conversation(id: str, s: Service) -> dict[str, Any]:
    return await s.conversation(id)


@router.delete("/conversations/{id}")
async def delete_conversation(id: str, s: Service, request: Request) -> dict[str, Any]:
    result = await s.delete_conversation(id)
    await request.app.state.container.boss_browser.cancel_reads(set(result["taskIds"]))
    return result


@router.patch("/conversations/{id}")
async def rename_conversation(id: str, body: ConversationPatch, s: Service) -> dict[str, Any]:
    return await s.rename_conversation(id, body.title)


@router.post("/tasks/{id}/search-review")
async def search_review(id: str, body: SearchReviewInput, s: Service) -> dict[str, Any]:
    return await answer_review(
        s,
        id,
        body.reviewId,
        body.choice,
        body.selectedIds,
        body.autoAcceptFuture,
    )


@router.get("/tasks/{id}/diagnostics")
async def task_diagnostics(
    id: str,
    s: Service,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    return await traces(s.db, id, after, limit)


@router.get("/tasks/{id}/diagnostics/export")
async def export_task_diagnostics(id: str, s: Service) -> StreamingResponse:
    async with s.db.read() as session:
        task = await require(session, "task", id)
    return StreamingResponse(
        export_run(s.db, task["id"]),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="fkjob-run-diagnostics.ndjson"'},
    )


@router.post("/tasks/{id}/{action}")
async def task_action(
    id: str, action: Literal["pause", "resume", "cancel"], s: Service
) -> dict[str, Any]:
    if action == "resume":
        return await s.resume_task(id)
    return await s.task_action(id, action)


@router.post("/jobs/import")
async def import_jobs(body: ImportInput, s: Service) -> dict[str, Any]:
    return await s.import_jobs(body.jobs, body.taskId)


@router.patch("/jobs/{id}")
async def patch_job(id: str, body: JobPatch, s: Service) -> dict[str, Any]:
    return await s.patch_job(id, body.model_dump())


@router.post("/jobs/{id}/analyze")
async def analyze(id: str, s: Service) -> dict[str, Any]:
    return await s.analyze(id)


@router.post("/contact")
async def contact(body: ContactInput, s: Service) -> dict[str, Any]:
    return await s.contact(body.jobIds, body.taskId)


@router.post("/jobs/{id}/greeting")
async def generate_greeting(id: str, s: Service) -> dict[str, Any]:
    return await s.generate_greeting(id)


@router.post("/greetings/batches")
async def greeting_batch(body: GreetingBatchInput, s: Service) -> dict[str, Any]:
    return await s.greetings.create(body.taskId, body.force)


@router.post("/greetings/batches/{id}/{action}")
async def greeting_batch_action(
    id: str, action: Literal["cancel", "retry"], s: Service
) -> dict[str, Any]:
    return await s.greetings.action(id, action)


@router.post("/jobs/{id}/demo-reply")
async def demo_reply(id: str, s: Service, background: BackgroundTasks) -> dict[str, Any]:
    prepare = await s.demo_reply(id)
    if prepare:
        background.add_task(s.prepare_resume, id)
    return {"ok": True, "autoPreparingResume": prepare}


@router.post("/jobs/{id}/resume")
async def resume(id: str, s: Service) -> dict[str, Any]:
    return await s.prepare_resume(id)


@router.get("/resumes/{id}/{format}")
async def resume_file(id: str, format: Literal["html", "pdf", "markdown"], s: Service) -> Any:
    async with s.db.read() as session:
        row = await require(session, "resume", id)
    if format == "html":
        return HTMLResponse(
            row["html"],
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"
            },
        )
    if format == "markdown":
        return PlainTextResponse(
            row["content"], headers={"Content-Disposition": f'attachment; filename="{id}.md"'}
        )
    if not row["pdfPath"]:
        raise ValueError("PDF 尚未就绪，可打开预览或下载 Markdown")
    return FileResponse(row["pdfPath"], media_type="application/pdf", filename=id + ".pdf")


@router.post("/resumes/{id}/submit")
async def submit(id: str, s: Service) -> dict[str, Any]:
    return await s.submit_resume(id)


@router.get("/settings")
async def settings(s: Service) -> dict[str, Any]:
    return await s.settings()


@router.post("/settings")
async def save_settings(body: SettingsInput, s: Service) -> dict[str, Any]:
    return await s.save_settings(body)


@router.post("/settings/test")
async def test_settings(s: Service) -> dict[str, Any]:
    settings = await s.settings(True)
    try:
        await s.provider.check_connection(settings)
    except httpx.HTTPError as exc:
        # Never expose provider request headers or credentials.
        raise ValueError("模型连接失败：" + type(exc).__name__) from exc
    return {"ok": True, "message": "JSON 输出与工具调用测试通过"}


@router.post("/profile/facts")
async def fact(body: FactInput, s: Service) -> dict[str, Any]:
    return await s.update_fact(body.id, body.status)


@router.get("/library")
async def library_documents(s: Service) -> dict[str, Any]:
    return {"documents": await library.documents(s)}


@router.post("/library")
async def import_library_document(body: library.DocumentInput, s: Service) -> dict[str, Any]:
    return await library.import_document(s, body)


@router.post("/library/{id}/evidence")
async def library_evidence(id: str, body: library.EvidenceInput, s: Service) -> dict[str, Any]:
    return await library.add_evidence(s, id, body)


@router.delete("/library/{id}")
async def remove_library_document(id: str, s: Service) -> dict[str, bool]:
    return await library.delete_document(s, id)


@router.get("/commands")
async def commands(s: Service, writesOnly: bool = False) -> dict[str, Any]:
    return {"commands": await s.commands(writes_only=writesOnly)}


@router.post("/commands/{id}/resolve")
async def resolve(id: str, body: ResolveInput, s: Service) -> dict[str, bool]:
    await s.resolve(id, body.outcome == "sent")
    return {"ok": True}


@router.post("/contact-batches/{id}/recheck")
async def recheck_contact_batch(id: str, request: Request) -> dict[str, Any]:
    return await request.app.state.container.boss_browser.recheck_contact_batch(id)


@router.get("/bridge/pairing")
async def pairing(s: Service) -> dict[str, str]:
    return {"token": s.token}


@router.post("/bridge/liepin/import", dependencies=[Depends(bridge_auth)])
async def import_liepin(body: LiepinImportInput, s: Service) -> dict[str, Any]:
    return await s.import_liepin_jobs(body.jobs)


@router.post("/bridge/heartbeat", dependencies=[Depends(bridge_auth)])
async def heartbeat(body: HeartbeatInput, s: Service, request: Request) -> dict[str, Any]:
    from app.infra.db import now

    if request.app.state.container.boss_browser.active:
        raise HTTPException(409, "正在使用一键连接的 BOSS 窗口，请在该窗口操作")
    if body.accessGuard:
        await s.observe_access_guard(
            body.accessGuard.code, body.accessGuard.message, body.accessGuard.model_dump()
        )
    if s.access_guard:
        return {"ok": True, "accessGuard": s.access_guard, "message": s.bridge_state()["message"]}
    if body.accountId:
        await s.observe_boss_account(body.accountId)
    if body.contactLimit and body.accountId and body.contactLimit.accountId == body.accountId:
        await s.observe_contact_limit(
            body.contactLimit.message, body.contactLimit.day, body.accountId
        )
    if body.communicationQuota and body.communicationQuota.accountId == body.accountId:
        await s.observe_communication_quota(body.communicationQuota.model_dump())
    s.bridge.update(
        body.model_dump(exclude={"accountId", "contactLimit", "communicationQuota", "accessGuard"}),
        lastSeen=now(),
        connected=True,
        ready=True,
        transport="extension",
        message="BOSS 浏览器扩展已连接",
    )
    s.db.notify()
    return {"ok": True}


@router.get("/bridge/access", dependencies=[Depends(bridge_auth)])
async def bridge_access(s: Service) -> dict[str, Any]:
    return {
        "accessGuard": s.access_guard,
        "message": s.bridge_state().get("message", ""),
        "pacing": s.pacing_state(),
    }


@router.get("/connectors/boss")
async def boss_connection(request: Request) -> dict[str, Any]:
    return request.app.state.container.boss_browser.state()


@router.get("/connectors/liepin")
async def liepin_connection(request: Request) -> dict[str, Any]:
    return await request.app.state.container.liepin_browser.probe()


@router.post("/connectors/liepin/connect")
async def connect_liepin(request: Request) -> dict[str, Any]:
    return await request.app.state.container.liepin_browser.connect()


@router.post("/connectors/liepin/disconnect")
async def disconnect_liepin(request: Request) -> dict[str, Any]:
    return await request.app.state.container.liepin_browser.disconnect()


@router.post("/connectors/boss/pause-access")
async def pause_boss_access(
    body: BossAccessGuardInput, s: Service, request: Request
) -> dict[str, Any]:
    # A user can report the platform's displayed restriction without making
    # another request to BOSS just to rediscover it.
    await s.observe_access_guard(body.code, body.message, body.model_dump())
    return request.app.state.container.boss_browser.state()


@router.post("/connectors/boss/connect")
async def connect_boss(request: Request) -> dict[str, Any]:
    result = await request.app.state.container.boss_browser.connect()
    request.app.state.container.db.notify()
    return result


@router.post("/connectors/liepin/contact")
async def contact_liepin(body: LiepinContactInput, request: Request) -> dict[str, Any]:
    result = await request.app.state.container.jobs.contact_liepin(body.jobId)
    request.app.state.container.db.notify()
    return result


@router.post("/connectors/boss/recheck")
async def recheck_boss(
    request: Request, body: BossRecoveryCheckInput | None = None
) -> dict[str, Any]:
    browser = request.app.state.container.boss_browser
    result = (
        await browser.recheck(user_confirmed_restored=True)
        if body and body.userConfirmedRestored
        else await browser.recheck()
    )
    request.app.state.container.db.notify()
    return result


@router.post("/connectors/boss/disconnect")
async def disconnect_boss(request: Request) -> dict[str, Any]:
    return await request.app.state.container.boss_browser.disconnect()


@router.post("/connectors/boss/permission")
async def boss_permission(body: BrowserPermissionInput, request: Request) -> dict[str, Any]:
    result = request.app.state.container.boss_browser.permission(body.armed)
    request.app.state.container.db.notify()
    return result


@router.get("/bridge/next", dependencies=[Depends(bridge_auth)])
async def next_command(s: Service) -> dict[str, Any]:
    command = await s.next_command()
    if command and command["type"] == "search":
        command = {
            **command,
            "args": {
                **command["args"],
                "cityCode": BOSS_CITY_CODES.get(command["args"]["city"]),
            },
        }
    return {"command": command}


@router.post("/bridge/commands/{id}/result", dependencies=[Depends(bridge_auth)])
async def result(
    id: str, body: ResultInput, s: Service, background: BackgroundTasks
) -> dict[str, bool]:
    for job in await s.command_result(id, body.model_dump()):
        background.add_task(s.prepare_resume, job)
    return {"ok": True}


@router.post("/threads/{id}/read")
async def read_thread(id: str, s: Service) -> dict[str, Any]:
    return await s.mark_thread_read(id)


@router.post("/monitor")
async def monitor(s: Service) -> dict[str, Any]:
    return await s.monitor()


@router.get("/sync")
async def sync(s: Service, after: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    return await changes_after(s.db, after)


@router.get("/events")
async def events(
    request: Request, s: Service, after: Annotated[int | None, Query(ge=0)] = None
) -> StreamingResponse:
    async def stream() -> Any:
        try:
            last_id = int(request.headers.get("last-event-id", ""))
        except ValueError:
            last_id = -1
        cursor = max(after or 0, last_id) if after is not None or last_id >= 0 else s.db.revision
        yield f'retry: 3000\nid: {cursor}\nevent: ready\ndata: {{"cursor":{cursor}}}\n\n'
        previous_connection = ""
        checked = -1
        while not await request.is_disconnected():
            generation = s.db.generation
            connection = request.app.state.container.boss_browser.state()
            bridge = s.bridge_state()
            connection_key = json.dumps(
                [
                    {k: v for k, v in connection.items() if k != "diagnostics"},
                    {k: v for k, v in bridge.items() if k != "lastSeen"},
                ],
                sort_keys=True,
            )
            if connection_key != previous_connection:
                previous_connection = connection_key
                payload = json.dumps(
                    {"connection": connection, "bridge": bridge}, ensure_ascii=False
                )
                yield f"event: connection\ndata: {payload}\n\n"
            if checked != s.db.revision:
                checked = s.db.revision
                data = await changes_after(s.db, cursor)
                if data.get("reset"):
                    yield f"event: reset\ndata: {json.dumps(data)}\n\n"
                    return
                if data["cursor"] > cursor:
                    cursor = data["cursor"]
                    yield f"id: {cursor}\nevent: state\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if data["more"]:
                    checked = -1
                    continue
            yield ": heartbeat\n\n"
            await s.db.wait_for_change(generation)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/export.csv")
async def export(s: Service, mode: Literal["demo", "live"] = "live") -> PlainTextResponse:
    data = await s.dashboard(mode)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["岗位", "公司", "薪资", "城市", "匹配分", "状态", "招聘方", "链接"])

    def cell(value: Any) -> str:
        text = str(value)
        return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text

    for j in data["jobs"]:
        writer.writerow(
            [
                cell(v)
                for v in [
                    j["title"],
                    j["company"],
                    j["salaryText"],
                    j["city"],
                    j["match"]["score"],
                    j["status"],
                    j["recruiter"],
                    j["url"],
                ]
            ]
        )
    return PlainTextResponse(
        "\ufeff" + buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="fkjob.csv"'},
    )


@router.post("/profile/reload")
async def reload_profile(s: Service) -> dict[str, Any]:
    return await s.reload_profile()


@router.post("/commands/{id}/cancel")
async def cancel_command(id: str, s: Service) -> dict[str, bool]:
    await s.cancel_command(id)
    return {"ok": True}
