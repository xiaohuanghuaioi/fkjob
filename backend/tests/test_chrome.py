import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.infra.chrome as chrome
from app.infra.chrome import ChromeContext, ChromeError, ChromePage, Connection


class Socket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return json.dumps(message)

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        await self.incoming.put(None)

    async def respond(self, result):
        await self.incoming.put({"id": self.sent[-1]["id"], "result": result})


async def sent(socket, count):
    async with asyncio.timeout(2):
        while len(socket.sent) < count:
            await asyncio.sleep(0)


async def test_cdp_cancellation_cleans_pending_call_and_late_reply_cannot_break_next_call():
    socket = Socket()
    connection = Connection(socket)
    try:
        canceled = asyncio.create_task(connection.call("Runtime.evaluate"))
        await sent(socket, 1)
        canceled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await canceled
        assert connection.pending == {}
        await socket.incoming.put({"id": 1, "result": {"ignored": True}})
        next_call = asyncio.create_task(connection.call("Storage.getCookies"))
        await sent(socket, 2)
        await socket.respond({"cookies": []})
        assert await next_call == {"cookies": []}
        assert not connection.reader.done()
    finally:
        await connection.close()


async def test_cdp_lost_socket_fails_pending_action_instead_of_waiting_forever():
    socket = Socket()
    connection = Connection(socket)
    task = asyncio.create_task(connection.call("Runtime.evaluate"))
    await sent(socket, 1)
    await socket.close()
    with pytest.raises(ChromeError, match="连接已关闭"):
        await task
    with pytest.raises(ChromeError, match="连接已关闭"):
        await connection.call("Page.navigate")
    await connection.close()


async def test_page_eval_preserves_arguments_across_navigation_without_console_subscription():
    socket = Socket()
    connection = Connection(socket)
    context = ChromeContext(connection)
    page = ChromePage(context, "page", "session", "about:blank")
    context.targets[page.id] = page
    context.sessions[page.session] = page
    navigations = []
    page.on("framenavigated", lambda frame: navigations.append(frame.url))
    try:
        task = asyncio.create_task(page.goto("https://www.zhipin.com/"))
        await sent(socket, 1)
        await socket.respond({"frameId": "main"})
        await socket.incoming.put(
            {
                "method": "Page.frameNavigated",
                "sessionId": "session",
                "params": {"frame": {"url": "https://www.zhipin.com/shanghai/"}},
            }
        )
        await socket.incoming.put(
            {
                "method": "Page.domContentEventFired",
                "sessionId": "session",
                "params": {},
            }
        )
        await task
        assert page.url == navigations[0] == "https://www.zhipin.com/shanghai/"
        value = ['引号"', "${value}", "`text`", "换\n行"]
        evaluation = asyncio.create_task(page.evaluate("args => args", value))
        await sent(socket, 2)
        assert (
            json.loads(socket.sent[-1]["params"]["expression"].removeprefix("(args => args)(")[:-1])
            == value
        )
        await socket.respond({"result": {"value": value}})
        assert await evaluation == value
        assert not any(c["method"] in {"Runtime.enable", "Debugger.enable"} for c in socket.sent)
        await socket.incoming.put(
            {"method": "Target.targetDestroyed", "params": {"targetId": "page"}}
        )
        await asyncio.sleep(0)
        assert page.is_closed() and context.pages == []
    finally:
        await connection.close()


@pytest.mark.parametrize("failure", ["process_exited", "foreign_endpoint"])
async def test_launch_failure_stops_owned_process_and_preserves_profile(
    tmp_path, monkeypatch, failure
):
    profile = tmp_path / "profile"
    profile.mkdir()
    saved = profile / "native-state"
    saved.write_text("keep existing login")
    reservation = MagicMock()
    reservation.__enter__.return_value = reservation
    reservation.getsockname.return_value = ("127.0.0.1", 49173)
    monkeypatch.setattr(chrome, "socket", SimpleNamespace(socket=lambda: reservation))
    process = SimpleNamespace(
        returncode=1 if failure == "process_exited" else None,
        terminate=MagicMock(),
        kill=MagicMock(),
        wait=AsyncMock(return_value=0),
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(chrome.asyncio, "create_subprocess_exec", spawn)
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"webSocketDebuggerUrl": "ws://example.org:49173/devtools/browser/test"},
            request=httpx.Request("GET", "http://127.0.0.1:49173/json/version"),
        )
    )
    monkeypatch.setattr(chrome.httpx, "AsyncClient", lambda **_: client)
    websocket = AsyncMock()
    monkeypatch.setattr(chrome, "connect", websocket)
    expected = "无法启动" if failure == "process_exited" else "本机控制地址无效"
    async with asyncio.timeout(1):
        with pytest.raises(ChromeError, match=expected):
            async with chrome.launch_chrome(str(profile), executable_path="chrome"):
                pytest.fail("Failed startup must never yield a usable browser")
    websocket.assert_not_called()
    assert saved.read_text() == "keep existing login"
    if failure == "foreign_endpoint":
        process.terminate.assert_called_once()
        process.wait.assert_awaited_once()


async def test_reload_reconnects_to_same_profile_browser_without_opening_another_blank_tab(
    tmp_path, monkeypatch
):
    endpoint = "ws://127.0.0.1:49173/devtools/browser/existing"
    (tmp_path / "fkjob-control.json").write_text(json.dumps({"endpoint": endpoint}))
    saved = tmp_path / "fkjob-session.json"
    saved.write_text("keep existing login")
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"webSocketDebuggerUrl": endpoint},
            request=httpx.Request("GET", "http://127.0.0.1:49173/json/version"),
        )
    )
    monkeypatch.setattr(chrome.httpx, "AsyncClient", lambda **_: client)
    context = SimpleNamespace(close=AsyncMock())
    attach = AsyncMock(return_value=context)
    spawn = AsyncMock()
    monkeypatch.setattr(chrome, "_browser_context", attach)
    monkeypatch.setattr(chrome.asyncio, "create_subprocess_exec", spawn)
    async with chrome.launch_chrome(str(tmp_path), executable_path="chrome") as reused:
        assert reused is context
        context.close.assert_not_awaited()
    spawn.assert_not_awaited()
    attach.assert_awaited_once_with(endpoint)
    context.close.assert_awaited_once()
    assert saved.read_text() == "keep existing login"


@pytest.mark.parametrize(
    "endpoint",
    [
        "ws://example.org:49173/devtools/browser/foreign",
        "ws://127.0.0.1:49173/devtools/page/foreign",
        "ws://user:password@127.0.0.1:49173/devtools/browser/foreign",
        "ws://127.0.0.1:invalid/devtools/browser/foreign",
        "ws://127.0.0.1:49173/devtools/browser/old",
    ],
)
async def test_resume_rejects_foreign_endpoints_and_recycled_ports(tmp_path, monkeypatch, endpoint):
    (tmp_path / "fkjob-control.json").write_text(json.dumps({"endpoint": endpoint}))
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"webSocketDebuggerUrl": "ws://127.0.0.1:49173/devtools/browser/other-profile"},
            request=httpx.Request("GET", "http://127.0.0.1:49173/json/version"),
        )
    )
    monkeypatch.setattr(chrome.httpx, "AsyncClient", lambda **_: client)
    attach = AsyncMock()
    monkeypatch.setattr(chrome, "_browser_context", attach)
    assert await chrome._resume_chrome(tmp_path) is None
    attach.assert_not_awaited()
    if endpoint.endswith("/old"):
        client.get.assert_awaited_once()
    else:
        client.get.assert_not_awaited()


async def test_fresh_launch_saves_control_endpoint_before_attachment(tmp_path, monkeypatch):
    reservation = MagicMock()
    reservation.__enter__.return_value = reservation
    reservation.getsockname.return_value = ("127.0.0.1", 49173)
    monkeypatch.setattr(chrome, "socket", SimpleNamespace(socket=lambda: reservation))
    process = SimpleNamespace(
        returncode=None, terminate=MagicMock(), kill=MagicMock(), wait=AsyncMock(return_value=0)
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(chrome.asyncio, "create_subprocess_exec", spawn)
    endpoint = "ws://127.0.0.1:49173/devtools/browser/fresh"
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"webSocketDebuggerUrl": endpoint},
            request=httpx.Request("GET", "http://127.0.0.1:49173/json/version"),
        )
    )
    monkeypatch.setattr(chrome.httpx, "AsyncClient", lambda **_: client)

    async def interrupted_attachment(value):
        control = tmp_path / "fkjob-control.json"
        assert json.loads(control.read_text()) == {"endpoint": value}
        assert control.stat().st_mode & 0o077 == 0
        raise asyncio.CancelledError

    monkeypatch.setattr(chrome, "_browser_context", interrupted_attachment)
    with pytest.raises(asyncio.CancelledError):
        async with chrome.launch_chrome(str(tmp_path), executable_path="chrome"):
            pytest.fail("Interrupted startup must not yield a browser")
    process.terminate.assert_called_once()
    process.wait.assert_awaited_once()
