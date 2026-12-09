"""Dedicated local Chrome, using only the CDP events needed by the page executor.

Runtime.evaluate works without Runtime.enable. Avoid subscribing to console and
debugger events: they change console timing and can disrupt the page being read.
Chrome retains its native profile; the transport never changes site scripts.
"""

import asyncio
import contextlib
import json
import socket
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from websockets.asyncio.client import ClientConnection, connect


class ChromeError(RuntimeError):
    pass


class Connection:
    def __init__(self, socket: ClientConnection) -> None:
        self.socket = socket
        self.counter = 0
        self.pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.listener: Callable[[dict[str, Any]], None] = lambda _: None
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.socket:
                message = json.loads(raw)
                future = self.pending.get(message.get("id"))
                if future and not future.done():
                    if "error" in message:
                        future.set_exception(ChromeError(message["error"]["message"]))
                    else:
                        future.set_result(message.get("result", {}))
                elif "method" in message:
                    self.listener(message)
        except Exception:
            pass
        finally:
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(ChromeError("BOSS 浏览器控制连接已关闭"))

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        session: str | None = None,
        timeout: float = 10,
    ) -> dict[str, Any]:
        if self.reader.done():
            raise ChromeError("BOSS 浏览器控制连接已关闭")
        self.counter += 1
        id = self.counter
        future = asyncio.get_running_loop().create_future()
        self.pending[id] = future
        message = {"id": id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        try:
            await self.socket.send(json.dumps(message, ensure_ascii=False))
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(id, None)

    async def close(self) -> None:
        await self.socket.close()
        await self.reader


@dataclass
class ChromeFrame:
    url: str = "about:blank"


class ChromePage:
    def __init__(self, context: "ChromeContext", id: str, session: str, url: str) -> None:
        self.context, self.id, self.session = context, id, session
        self.main_frame = ChromeFrame(url)
        self.closed = False
        self.loaded = asyncio.Event()
        self.listeners: dict[str, list[Callable[[ChromeFrame], None]]] = {}

    @property
    def url(self) -> str:
        return self.main_frame.url

    def is_closed(self) -> bool:
        return self.closed or self.context.connection.reader.done()

    def on(self, event: str, callback: Callable[[ChromeFrame], None]) -> None:
        self.listeners.setdefault(event, []).append(callback)

    def observe(self, method: str, params: dict[str, Any]) -> None:
        if method == "Page.frameNavigated" and not params["frame"].get("parentId"):
            self.main_frame.url = params["frame"]["url"]
            for callback in self.listeners.get("framenavigated", []):
                callback(self.main_frame)
        elif method == "Page.navigatedWithinDocument":
            if params.get("frameId") == self.context.main_frames.get(self.id):
                self.main_frame.url = params["url"]
        elif method == "Page.domContentEventFired":
            self.loaded.set()

    async def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 10
    ) -> dict[str, Any]:
        if self.is_closed():
            raise ChromeError("BOSS 操作标签页已关闭")
        return await self.context.connection.call(method, params, self.session, timeout)

    async def goto(
        self, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 30000
    ) -> None:
        self.loaded.clear()
        async with asyncio.timeout(timeout / 1000):
            result = await self.call("Page.navigate", {"url": url}, timeout=timeout / 1000)
            if result.get("errorText"):
                raise ChromeError("BOSS 页面加载失败：" + result["errorText"])
            if result.get("frameId"):
                self.context.main_frames[self.id] = result["frameId"]
            await self.loaded.wait()

    async def evaluate(self, expression: str, arg: Any = None, *, timeout: float = 150) -> Any:
        if arg is not None:
            expression = f"({expression})({json.dumps(arg, ensure_ascii=False)})"
        result = await self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            raise ChromeError("BOSS 页面脚本执行失败或正在跳转")
        return result.get("result", {}).get("value")

    async def is_visible(self, selector: str) -> bool:
        return bool(
            await self.evaluate(
                """selector => [...document.querySelectorAll(selector)].some(e => {
            const r=e.getBoundingClientRect(); return r.width>0 && r.height>0 && getComputedStyle(e).visibility!=='hidden';
        })""",
                selector,
            )
        )

    async def bring_to_front(self) -> None:
        await self.context.connection.call("Target.activateTarget", {"targetId": self.id})

    async def close(self) -> None:
        if not self.is_closed():
            await self.context.connection.call("Target.closeTarget", {"targetId": self.id})
            self.closed = True


class ChromeContext:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.targets: dict[str, ChromePage] = {}
        self.sessions: dict[str, ChromePage] = {}
        self.main_frames: dict[str, str] = {}
        self.attaching: dict[str, asyncio.Task[ChromePage]] = {}
        self.connection.listener = self.observe

    @property
    def pages(self) -> list[ChromePage]:
        return [page for page in self.targets.values() if not page.is_closed()]

    def observe(self, message: dict[str, Any]) -> None:
        method, params = message["method"], message.get("params", {})
        page = self.sessions.get(message.get("sessionId", ""))
        if page:
            page.observe(method, params)
        if method == "Target.targetCreated" and params["targetInfo"]["type"] == "page":
            info = params["targetInfo"]
            self.attach(info["targetId"], info.get("url", "about:blank"))
        elif method == "Target.targetDestroyed" and (
            closed := self.targets.get(params["targetId"])
        ):
            closed.closed = True
            self.sessions.pop(closed.session, None)

    def attach(self, id: str, url: str) -> asyncio.Task[ChromePage]:
        if id not in self.attaching:
            self.attaching[id] = asyncio.create_task(self._attach(id, url))
        return self.attaching[id]

    async def _attach(self, id: str, url: str) -> ChromePage:
        attached = await self.connection.call(
            "Target.attachToTarget", {"targetId": id, "flatten": True}
        )
        page = ChromePage(self, id, attached["sessionId"], url)
        self.targets[id] = page
        self.sessions[page.session] = page
        await page.call("Page.enable")
        frame = (await page.call("Page.getFrameTree"))["frameTree"]["frame"]
        page.main_frame.url = frame["url"]
        self.main_frames[id] = frame["id"]
        return page

    async def initialize(self) -> None:
        await self.connection.call("Target.setDiscoverTargets", {"discover": True})
        targets = (await self.connection.call("Target.getTargets"))["targetInfos"]
        await asyncio.gather(
            *[
                self.attach(t["targetId"], t.get("url", "about:blank"))
                for t in targets
                if t["type"] == "page"
            ]
        )

    async def new_page(self) -> ChromePage:
        result = await self.connection.call("Target.createTarget", {"url": "about:blank"})
        return await self.attach(result["targetId"], "about:blank")

    async def cookies(self) -> list[dict[str, Any]]:
        return (await self.connection.call("Storage.getCookies"))["cookies"]

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        await self.connection.call("Storage.setCookies", {"cookies": cookies})

    async def storage_state(self) -> dict[str, Any]:
        # Native Chrome persists local storage. Our fallback snapshot only
        # restores missing cookies and never visits origins or opens tabs.
        return {"cookies": await self.cookies(), "origins": []}

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.connection.call("Browser.close", timeout=3)
        await self.connection.close()
        await asyncio.gather(*self.attaching.values(), return_exceptions=True)


def _valid_endpoint(endpoint: str, port: int) -> bool:
    try:
        parsed = urlparse(endpoint)
        return (
            parsed.scheme == "ws"
            and parsed.hostname == "127.0.0.1"
            and parsed.port == port
            and 0 < port < 65536
            and parsed.path.startswith("/devtools/browser/")
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


async def _browser_context(endpoint: str) -> ChromeContext:
    browser_socket = await connect(endpoint, max_size=16 * 1024 * 1024, proxy=None, open_timeout=3)
    context = ChromeContext(Connection(browser_socket))
    try:
        await context.initialize()
    except BaseException:
        await context.connection.close()
        raise
    return context


async def _resume_chrome(directory: Path) -> ChromeContext | None:
    """Only reconnect to the exact browser previously launched for this profile."""
    try:
        endpoint = json.loads((directory / "fkjob-control.json").read_text())["endpoint"]
        if not isinstance(endpoint, str):
            return None
        port = urlparse(endpoint).port
        if port is None or not _valid_endpoint(endpoint, port):
            return None
        async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
            response = await client.get(f"http://127.0.0.1:{port}/json/version")
            response.raise_for_status()
            # A recycled port may belong to a different Chrome/profile. Never
            # attach unless the browser's unique endpoint also matches.
            if response.json().get("webSocketDebuggerUrl") != endpoint:
                return None
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
        return None
    try:
        return await _browser_context(endpoint)
    except Exception as exc:
        raise ChromeError(
            "专用 Chrome 仍在运行但暂时无法连接，请关闭 FKJOB 专用窗口后重试"
        ) from exc


@asynccontextmanager
async def launch_chrome(
    profile: str, *, executable_path: str, headless: bool = False, **_: Any
) -> AsyncIterator[ChromeContext]:
    directory = Path(profile)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Reloading/crashing the backend can leave native Chrome alive, retaining
    # its profile lock. Reattach before launching: a second Chrome process
    # otherwise forwards about:blank to the first process and immediately exits.
    existing = await _resume_chrome(directory)
    if existing is not None:
        try:
            yield existing
        finally:
            await existing.close()
        return
    # Chrome's special --remote-debugging-port=0 mode enables its WebDriver
    # indicator, even without a WebDriver client. Choose an available loopback
    # port explicitly so native Chrome keeps its ordinary browser environment.
    # Do not override navigator properties or change website verification code.
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    args = [
        executable_path,
        "--user-data-dir=" + str(directory),
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        # Keep keychain behavior compatible with the existing dedicated profile.
        "--use-mock-keychain",
        "--password-store=basic",
    ]
    if headless:
        args.append("--headless=new")
    process = await asyncio.create_subprocess_exec(
        *args, "about:blank", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    context = None
    try:
        async with asyncio.timeout(15), httpx.AsyncClient(trust_env=False, timeout=1) as client:
            while True:
                if process.returncode is not None:
                    raise ChromeError("无法启动专用 Chrome，请关闭旧的连接窗口后重试")
                try:
                    response = await client.get(f"http://127.0.0.1:{port}/json/version")
                    response.raise_for_status()
                    endpoint = str(response.json()["webSocketDebuggerUrl"])
                    break
                except (httpx.HTTPError, ValueError, KeyError):
                    await asyncio.sleep(0.1)
        if not _valid_endpoint(endpoint, port):
            raise ChromeError("Chrome 本机控制地址无效")
        # Persist before CDP initialization so a reload during attachment can
        # recover the same browser. The file contains only a local endpoint.
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as file:
            json.dump({"endpoint": endpoint}, file)
            snapshot = Path(file.name)
        snapshot.replace(directory / "fkjob-control.json")
        context = await _browser_context(endpoint)
        yield context
    finally:
        if context:
            with contextlib.suppress(Exception):
                await context.close()
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
