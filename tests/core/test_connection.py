import asyncio
import gc
import json
from collections.abc import AsyncIterator
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
import websockets

import zendriver as zd
from zendriver import cdp
from zendriver.core.connection import Connection

VERSION = {
    "protocolVersion": "1.3",
    "product": "Chrome/130.0.0.0",
    "revision": "@abc",
    "userAgent": "Mozilla/5.0",
    "jsVersion": "13.0",
}


class FakeChrome:
    def __init__(self, connection: zd.Connection):
        self.connection = connection
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        websocket = MagicMock()
        websocket.send = AsyncMock(
            side_effect=lambda message: self.sent.put_nowait(json.loads(message))
        )
        connection.websocket = websocket
        connection._inbox = self.inbox

    async def get_command(self) -> dict[str, Any]:
        return await asyncio.wait_for(self.sent.get(), timeout=5)

    def send_response(self, command: dict[str, Any]) -> None:
        self.inbox.put_nowait({"id": command["id"], "result": VERSION})


@pytest.fixture
async def chrome() -> AsyncIterator[FakeChrome]:
    connection = zd.Connection("ws://127.0.0.1:1/devtools/browser/test")
    yield FakeChrome(connection)
    if connection.listener is not None:
        connection.listener.cancel()


async def test_send_timeout_raises(chrome: FakeChrome) -> None:
    with pytest.raises(asyncio.TimeoutError, match="Browser.getVersion"):
        await chrome.connection.send(cdp.browser.get_version(), timeout=0.1)


async def test_send_timeout_removes_pending_command(chrome: FakeChrome) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await chrome.connection.send(cdp.browser.get_version(), timeout=0.1)

    assert chrome.connection.mapper == {}


async def test_send_ignores_late_response_after_timeout(chrome: FakeChrome) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await chrome.connection.send(cdp.browser.get_version(), timeout=0.1)
    timed_out_command = await chrome.get_command()

    command = asyncio.create_task(
        chrome.connection.send(cdp.browser.get_version(), timeout=5)
    )
    next_command = await chrome.get_command()
    chrome.send_response(timed_out_command)
    chrome.send_response(next_command)

    protocol_version, product, *_ = await command
    assert (protocol_version, product) == ("1.3", "Chrome/130.0.0.0")
    assert chrome.connection.mapper == {}
    assert chrome.connection.listener is not None
    assert chrome.connection.listener.running


async def test_send_without_timeout_waits_for_response(chrome: FakeChrome) -> None:
    command = asyncio.create_task(chrome.connection.send(cdp.browser.get_version()))
    sent_command = await chrome.get_command()
    await asyncio.sleep(0.3)
    assert not command.done()
    assert list(chrome.connection.mapper) == [sent_command["id"]]

    chrome.send_response(sent_command)

    protocol_version, *_ = await asyncio.wait_for(command, timeout=5)
    assert protocol_version == "1.3"
    assert chrome.connection.mapper == {}


async def test_send_cancel_removes_pending_command(chrome: FakeChrome) -> None:
    command = asyncio.create_task(chrome.connection.send(cdp.browser.get_version()))
    await chrome.get_command()

    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command

    assert chrome.connection.mapper == {}


Command = dict[str, Any]


class FakeWebSocket:
    """Replies to every command with an empty result (``results[method]`` if
    given), after the frames ``before_reply(command)`` returns and before those
    ``after_reply(command)`` returns: a dict frame is sent as json, a str frame
    as is, and an exception is raised from recv()."""

    def __init__(
        self,
        results: dict[str, dict[str, Any]] | None = None,
        before_reply: Callable[[Command], list[Any]] | None = None,
        after_reply: Callable[[Command], list[Any]] | None = None,
    ) -> None:
        self.closed = False
        self._results = results or {}
        self._before_reply = before_reply
        self._after_reply = after_reply
        self._frames: asyncio.Queue[Any] = asyncio.Queue()

    async def send(self, message: str) -> None:
        command: Command = json.loads(message)
        if self._before_reply is not None:
            for frame in self._before_reply(command):
                self._frames.put_nowait(frame)
        reply = {
            "id": command["id"],
            "result": self._results.get(command["method"], {}),
        }
        if "sessionId" in command:
            reply["sessionId"] = command["sessionId"]
        self._frames.put_nowait(reply)
        if self._after_reply is not None:
            for frame in self._after_reply(command):
                self._frames.put_nowait(frame)

    async def recv(self) -> str:
        frame = await self._frames.get()
        if isinstance(frame, BaseException):
            raise frame
        return frame if isinstance(frame, str) else json.dumps(frame)

    async def close(self) -> None:
        self.closed = True


def use_websocket(monkeypatch: pytest.MonkeyPatch, websocket: FakeWebSocket) -> None:
    async def connect(*args: Any, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr(websockets, "connect", connect)


class StalledEnableWebSocket(FakeWebSocket):
    """
    never answers Network.enable, like a page whose renderer is busy or blocked
    by an alert(). with ``hold_send`` the enable does not even leave the socket.
    the first ``rejected_enables`` are rejected instead, like chrome rejects
    CSS.enable until DOM is enabled
    """

    def __init__(self, hold_send: bool = False, rejected_enables: int = 0) -> None:
        super().__init__()
        self.hold_send = hold_send
        self.rejected_enables = rejected_enables
        self.stall_enable = True
        self.enable_stalled = asyncio.Event()
        self.delivered: list[str] = []
        self.stalled_ids: list[int] = []

    async def send(self, message: str) -> None:
        command = json.loads(message)
        method = command["method"]
        if method == "Network.enable" and self.rejected_enables:
            self.rejected_enables -= 1
            self.delivered.append(method)
            self._frames.put_nowait(
                {"id": command["id"], "error": {"code": -32000, "message": "no"}}
            )
            return
        if method == "Network.enable" and self.stall_enable:
            self.enable_stalled.set()
            if self.hold_send:
                await asyncio.Event().wait()
            self.delivered.append(method)
            self.stalled_ids.append(command["id"])
            return
        self.delivered.append(method)
        await super().send(message)


def connection_with_network_handler(
    monkeypatch: pytest.MonkeyPatch, websocket: FakeWebSocket
) -> Connection:
    async def connect(*args: Any, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr(websockets, "connect", connect)
    connection = Connection("ws://fake/devtools/browser/fake")
    # Network is not enabled yet, so the next send enables it first
    connection.add_handler(zd.cdp.network.RequestWillBeSent, lambda event: None)
    return connection


async def close_and_finish(connection: Connection, task: asyncio.Task[Any]) -> None:
    await connection.aclose()
    for _ in range(3):
        if task.done():
            break
        task.cancel()
        await asyncio.wait({task}, timeout=1)
    if task.done() and not task.cancelled():
        task.exception()


async def test_cancelled_domain_enable_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = StalledEnableWebSocket(hold_send=True)
    connection = connection_with_network_handler(monkeypatch, websocket)
    task = asyncio.create_task(
        connection.send(zd.cdp.target.set_discover_targets(discover=True))
    )
    try:
        await asyncio.wait_for(websocket.enable_stalled.wait(), timeout=5)
        task.cancel()
        await asyncio.wait({task}, timeout=5)

        assert task.cancelled(), "send() ignored the cancellation"
        assert websocket.delivered == []

        # the cancelled enable never reached the browser, so the next send
        # must enable the domain, or its events are never delivered
        websocket.stall_enable = False
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=5,
        )
        assert websocket.delivered == ["Network.enable", "Target.setDiscoverTargets"]
        assert zd.cdp.network in connection.enabled_domains
    finally:
        await close_and_finish(connection, task)


async def test_timed_out_domain_enable_that_was_sent_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = StalledEnableWebSocket()
    connection = connection_with_network_handler(monkeypatch, websocket)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                connection.send(zd.cdp.target.set_discover_targets(discover=True)),
                timeout=0.5,
            )
        assert websocket.delivered == ["Network.enable"]

        # the enable reached the browser and is still pending, e.g. while a
        # dialog blocks the page. enabling the domain again before every
        # command would make each one wait behind it, the one that handles
        # the dialog too
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=2,
        )
        assert websocket.delivered == ["Network.enable", "Target.setDiscoverTargets"]
        assert zd.cdp.network in connection.enabled_domains
    finally:
        await connection.aclose()


async def test_rejected_domain_enable_whose_send_timed_out_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = StalledEnableWebSocket()
    connection = connection_with_network_handler(monkeypatch, websocket)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                connection.send(zd.cdp.target.set_discover_targets(discover=True)),
                timeout=0.5,
            )

        # the browser answers the enable after its send was given up on
        (enable_id,) = websocket.stalled_ids
        websocket._frames.put_nowait(
            {"id": enable_id, "error": {"code": -32000, "message": "rejected"}}
        )
        for _ in range(100):
            if zd.cdp.network not in connection.enabled_domains:
                break
            await asyncio.sleep(0.01)
        assert zd.cdp.network not in connection.enabled_domains

        websocket.stall_enable = False
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=2,
        )
        assert websocket.delivered == [
            "Network.enable",
            "Network.enable",
            "Target.setDiscoverTargets",
        ]
        assert zd.cdp.network in connection.enabled_domains
    finally:
        await connection.aclose()


async def test_cancelled_send_leaves_no_command_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unhandled: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: unhandled.append(context))
    # the enable is rejected while send() opens the connection, and stalls when
    # send() tries again for its own command, which is then already registered
    websocket = StalledEnableWebSocket(hold_send=True, rejected_enables=1)
    connection = connection_with_network_handler(monkeypatch, websocket)
    task = asyncio.create_task(
        connection.send(zd.cdp.target.set_discover_targets(discover=True))
    )
    try:
        await asyncio.wait_for(websocket.enable_stalled.wait(), timeout=5)
        task.cancel()
        await asyncio.wait({task}, timeout=5)
        assert task.cancelled(), "send() ignored the cancellation"

        # the command never left, so nothing waits for its response
        assert connection.mapper == {}
        await connection.aclose()
        del task
        gc.collect()
        assert not unhandled
    finally:
        loop.set_exception_handler(None)
        await connection.aclose()


class ClosingWebSocket(FakeWebSocket):
    """a write waits for ``fail_write`` and then fails, like one that meets the
    close of the connection"""

    def __init__(self) -> None:
        super().__init__()
        self.writing = asyncio.Event()
        self.fail_write = asyncio.Event()

    async def send(self, message: str) -> None:
        self.writing.set()
        await self.fail_write.wait()
        raise websockets.exceptions.ConnectionClosedOK(None, None)


async def test_close_during_a_failing_write_leaves_no_unretrieved_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unhandled: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: unhandled.append(context))
    websocket = ClosingWebSocket()
    use_websocket(monkeypatch, websocket)
    connection = Connection("ws://fake/devtools/browser/fake")
    task = asyncio.create_task(connection.send(zd.cdp.browser.close()))
    try:
        await asyncio.wait_for(websocket.writing.wait(), timeout=5)
        # like a concurrent Browser.stop(): the close fails the pending command
        # and then its write
        await connection.aclose()
        websocket.fail_write.set()
        await asyncio.wait({task}, timeout=5)
        assert isinstance(
            task.exception(), websockets.exceptions.ConnectionClosedOK
        ), "send() did not raise the error of its write"

        del task
        gc.collect()
        assert not unhandled
    finally:
        loop.set_exception_handler(None)
        await connection.aclose()


async def test_cancelled_manual_enable_is_enabled_for_handlers_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the stall hits send()'s own domain enables, after Page counts as enabled
    websocket = StalledEnableWebSocket(hold_send=True, rejected_enables=1)
    connection = connection_with_network_handler(monkeypatch, websocket)
    task = asyncio.create_task(connection.send(zd.cdp.page.enable()))
    try:
        await asyncio.wait_for(websocket.enable_stalled.wait(), timeout=5)
        task.cancel()
        await asyncio.wait({task}, timeout=5)
        assert task.cancelled(), "send() ignored the cancellation"
        assert websocket.delivered == ["Network.enable"]

        # Page.enable was never sent, so a Page handler must still enable it
        assert zd.cdp.page not in connection.manually_enabled_domains
        websocket.stall_enable = False
        connection.add_handler(zd.cdp.page.LoadEventFired, lambda event: None)
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=5,
        )
        assert "Page.enable" in websocket.delivered
        assert zd.cdp.page in connection.enabled_domains
    finally:
        await close_and_finish(connection, task)


async def test_command_that_failed_while_enabling_domains_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    def close_before_enable_reply(command: Command) -> list[Any]:
        sent.append(command["method"])
        if command["method"] == "Network.enable":
            return [websockets.exceptions.ConnectionClosedError(None, None)]
        return []

    connection = connection_with_network_handler(
        monkeypatch, FakeWebSocket(before_reply=close_before_enable_reply)
    )
    try:
        # the closed connection fails the command while its send() still
        # enables the domain. it must not be written after the caller is told
        # that it failed
        with pytest.raises(websockets.exceptions.ConnectionClosedError):
            await asyncio.wait_for(
                connection.send(zd.cdp.target.set_discover_targets(discover=True)),
                timeout=2,
            )
        assert "Network.enable" in sent
        assert "Target.setDiscoverTargets" not in sent
    finally:
        await connection.aclose()
