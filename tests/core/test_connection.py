import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Callable, Generator
from unittest.mock import AsyncMock, MagicMock

import pytest
import websockets

import zendriver as zd
from zendriver import cdp
from zendriver.core.connection import Connection, ProtocolException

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


def _custom_command_that_raises() -> Generator[Command, Command, Any]:
    response = yield {"method": "Runtime.evaluate", "params": {"expression": "1"}}
    return response["notThere"]


def _custom_command_that_does_not_stop() -> Generator[Command, Command, Any]:
    yield {"method": "Runtime.evaluate", "params": {"expression": "1"}}
    yield {"method": "Runtime.evaluate", "params": {"expression": "2"}}


@pytest.mark.parametrize(
    "command, cause",
    [
        # the empty result of FakeWebSocket misses the key the parser requires
        (zd.cdp.target.get_target_info, "KeyError('targetInfo')"),
        (_custom_command_that_raises, "KeyError('notThere')"),
        (_custom_command_that_does_not_stop, "None"),
    ],
    ids=["generated-parser", "custom-raises", "custom-does-not-stop"],
)
async def test_unparsable_response_fails_only_its_command(
    monkeypatch: pytest.MonkeyPatch,
    command: Callable[[], Generator[Command, Command, Any]],
    cause: str,
) -> None:
    use_websocket(monkeypatch, FakeWebSocket())
    connection = Connection("ws://fake/devtools/browser/fake")
    try:
        await connection.aopen()
        listener = connection.listener
        assert listener is not None

        with pytest.raises(ProtocolException, match="could not parse") as exc_info:
            await asyncio.wait_for(connection.send(command()), timeout=2)
        assert repr(exc_info.value.__cause__) == cause

        assert connection.listener is listener and listener.running
        await asyncio.wait_for(
            connection.send(zd.cdp.target.set_discover_targets(discover=True)),
            timeout=2,
        )

    finally:
        await connection.aclose()
