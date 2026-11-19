import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app.api.router import router
from app.composition import build_container
from app.core.config import Settings
from app.domain.service import BossActionRequired, ConversationBusy, ConversationNotFound

LOCAL_ORIGINS = {
    "http://127.0.0.1:5178",
    "http://localhost:5178",
    "http://127.0.0.1:4318",
    "http://localhost:4318",
}
logger = logging.getLogger("fkjob")


def create_app(config: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        container = await build_container(config or Settings())
        app.state.container = container

        async def monitor_loop() -> None:
            while True:
                await asyncio.sleep(60)
                try:
                    settings = await container.jobs.settings()
                    if settings["monitorReplies"] and container.jobs.bridge_state()["connected"]:
                        await container.jobs.monitor(auto=True)
                except Exception:
                    logger.warning("Reply monitor deferred")

        task = asyncio.create_task(monitor_loop())
        greetings_task = asyncio.create_task(container.jobs.greetings.loop())
        agent_task = asyncio.create_task(container.jobs.agent.loop())
        chat_task = asyncio.create_task(container.jobs.chat.loop())

        async def maintenance_loop() -> None:
            while True:
                await asyncio.sleep(5)
                try:
                    await container.jobs.maintain()
                except Exception:
                    logger.exception("Runtime maintenance deferred")

        maintenance_task = asyncio.create_task(maintenance_loop())
        try:
            yield
        finally:
            task.cancel()
            greetings_task.cancel()
            agent_task.cancel()
            chat_task.cancel()
            maintenance_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            with contextlib.suppress(asyncio.CancelledError):
                await greetings_task
            with contextlib.suppress(asyncio.CancelledError):
                await maintenance_task
            with contextlib.suppress(asyncio.CancelledError):
                await agent_task
            with contextlib.suppress(asyncio.CancelledError):
                await chat_task
            await container.boss_browser.disconnect()
            await container.db.close()

    app = FastAPI(title="FKJOB · Python API", version="0.1.0", lifespan=lifespan)
    app.include_router(router)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(LOCAL_ORIGINS),
        allow_origin_regex=r"chrome-extension://[a-p]{32}",
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "Last-Event-ID"],
    )

    @app.middleware("http")
    async def context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        origin = request.headers.get("origin", "")
        extension = origin.startswith("chrome-extension://")
        is_bridge = request.url.path in {
            "/api/bridge/access",
            "/api/bridge/heartbeat",
            "/api/bridge/next",
        } or request.url.path.startswith("/api/bridge/commands/")
        if origin and origin not in LOCAL_ORIGINS and not (extension and is_bridge):
            return JSONResponse({"error": "不允许此来源访问本地工作台"}, status_code=403)
        request_id = uuid4().hex[:12]
        start = time.monotonic()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        logger.info(
            "%s %s %s %.0fms",
            request_id,
            request.method,
            request.url.path,
            (time.monotonic() - start) * 1000,
        )
        return response

    @app.exception_handler(ValueError)
    async def value_error(request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(BossActionRequired)
    async def boss_action_required(request: Request, exc: BossActionRequired) -> JSONResponse:
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=400)

    @app.exception_handler(ConversationNotFound)
    async def conversation_missing(request: Request, exc: ConversationNotFound) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(ConversationBusy)
    async def conversation_busy(request: Request, exc: ConversationBusy) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(httpx.HTTPError)
    async def provider_error(request: Request, exc: httpx.HTTPError) -> JSONResponse:
        return JSONResponse({"error": "模型服务请求失败：" + type(exc).__name__}, status_code=502)

    return app


app = create_app()
