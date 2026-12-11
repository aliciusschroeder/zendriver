import asyncio
import json
import logging
import types
from collections.abc import AsyncIterator
from typing import Any, Callable, cast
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
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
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


def flat_session_tab(browser_connection: Connection) -> Connection:
    """A page target connection that talks through a flat session of
    ``browser_connection``."""
    browser = cast(
        zd.Browser, types.SimpleNamespace(connection=browser_connection, config=None)
    )
    return Connection(
        "ws://fake/devtools/page/T1",
        target=zd.cdp.target.TargetInfo(
            target_id=zd.cdp.target.TargetID("T1"),
            type_="page",
            title="",
            url="about:blank",
            attached=False,
            can_access_opener=False,
        ),
        _owner=browser,
    )


async def test_handler_that_fails_when_called_does_not_stop_the_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_info = {
        "targetId": "T1",
        "type": "page",
        "title": "",
        "url": "about:blank",
        "attached": False,
        "canAccessOpener": False,
    }

    def target_created_first(command: Command) -> list[Any]:
        return [
            {"method": "Target.targetCreated", "params": {"targetInfo": target_info}}
        ]

    use_websocket(monkeypatch, FakeWebSocket(before_reply=target_created_first))
    handled = asyncio.Event()

    async def takes_no_event() -> None:
        pass

    async def takes_the_event(event: zd.cdp.target.TargetCreated) -> None:
        handled.set()

    connection = Connection("ws://fake/devtools/browser/fake")
    connection.add_handler(zd.cdp.target.TargetCreated, takes_no_event)
    connection.add_handler(zd.cdp.target.TargetCreated, takes_the_event)
    try:
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=2,
        )
        await asyncio.wait_for(handled.wait(), timeout=2)
        assert connection.listener is not None and connection.listener.running
    finally:
        await connection.aclose()


@pytest.mark.parametrize(
    "bad_frame, error",
    [
        ("not json", json.JSONDecodeError),
        (RuntimeError("cannot receive"), RuntimeError),
    ],
    ids=["not-json", "recv-raises"],
)
async def test_unexpected_receive_error_fails_pending_commands(
    monkeypatch: pytest.MonkeyPatch, bad_frame: Any, error: type[Exception]
) -> None:
    sent: list[Command] = []

    def bad_frame_once(command: Command) -> list[Any]:
        sent.append(command)
        return [bad_frame] if len(sent) == 1 else []

    use_websocket(monkeypatch, FakeWebSocket(before_reply=bad_frame_once))
    connection = Connection("ws://fake/devtools/browser/fake")
    try:
        with pytest.raises(error):
            await asyncio.wait_for(
                connection.send(zd.cdp.target.set_discover_targets(discover=True)),
                timeout=2,
            )

        # the listener stops instead of retrying an error that may persist,
        # and the next command starts a new one
        listener = connection.listener
        assert listener is not None and listener.task is not None
        await asyncio.wait({listener.task}, timeout=1)
        assert not listener.running
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=2,
        )
        assert connection.listener is not None
        assert connection.listener is not listener and connection.listener.running
    finally:
        await connection.aclose()


async def test_flat_session_send_restarts_the_browser_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail_next_session_command = False

    def receive_error(command: Command) -> list[Any]:
        nonlocal fail_next_session_command
        if "sessionId" in command and fail_next_session_command:
            fail_next_session_command = False
            return [RuntimeError("cannot receive")]
        return []

    use_websocket(
        monkeypatch,
        FakeWebSocket(
            results={"Target.attachToTarget": {"sessionId": "S1"}},
            before_reply=receive_error,
        ),
    )
    browser_connection = Connection("ws://fake/devtools/browser/fake")
    tab = flat_session_tab(browser_connection)
    try:
        await asyncio.wait_for(tab.send(zd.cdp.page.bring_to_front()), timeout=2)
        assert tab.session_id == "S1"

        # the browser connection's listener, which reads the websocket for the
        # tab, stops while a tab command waits for its response
        fail_next_session_command = True
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(tab.send(zd.cdp.page.bring_to_front()), timeout=2)

        await asyncio.wait_for(tab.send(zd.cdp.page.bring_to_front()), timeout=2)
        assert browser_connection.listener is not None
        assert browser_connection.listener.running
    finally:
        await tab.aclose()
        await browser_connection.aclose()


async def test_receive_error_spares_responses_routed_to_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail_after_next_session_reply = False

    def receive_error_after_reply(command: Command) -> list[Any]:
        nonlocal fail_after_next_session_reply
        if "sessionId" in command and fail_after_next_session_reply:
            fail_after_next_session_reply = False
            return ["not json"]
        return []

    use_websocket(
        monkeypatch,
        FakeWebSocket(
            results={
                "Target.attachToTarget": {"sessionId": "S1"},
                "Runtime.evaluate": {"result": {"type": "number", "value": 2}},
            },
            after_reply=receive_error_after_reply,
        ),
    )
    browser_connection = Connection("ws://fake/devtools/browser/fake")
    tab = flat_session_tab(browser_connection)
    try:
        await asyncio.wait_for(tab.send(zd.cdp.page.bring_to_front()), timeout=2)

        # the response is routed to the tab before the browser connection's
        # listener reads a frame it cannot parse. the command has its answer
        fail_after_next_session_reply = True
        remote_object, _ = await asyncio.wait_for(
            tab.send(zd.cdp.runtime.evaluate("1 + 1")), timeout=2
        )
        assert remote_object.value == 2
    finally:
        await tab.aclose()
        await browser_connection.aclose()


async def test_detaching_a_session_stops_its_listener_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    use_websocket(
        monkeypatch,
        FakeWebSocket(results={"Target.attachToTarget": {"sessionId": "S1"}}),
    )
    browser_connection = Connection("ws://fake/devtools/browser/fake")
    tab = flat_session_tab(browser_connection)

    async def send_then_close() -> None:
        # close right after a response, like browser.stop() after the last
        # command, before the tab listener started its next receive
        await tab.send(zd.cdp.page.bring_to_front())
        await tab.aclose()

    try:
        await asyncio.wait_for(send_then_close(), timeout=2)
        listener = tab.listener
        assert listener is not None and listener.task is not None
        await asyncio.wait({listener.task}, timeout=1)
        assert listener.task.done() and listener.task.exception() is None
        assert not [
            record
            for record in caplog.records
            if record.name == "uc.connection" and record.levelno >= logging.WARNING
        ]
    finally:
        await browser_connection.aclose()
