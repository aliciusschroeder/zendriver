import asyncio
import contextlib
import gc
import http.cookiejar
import http.server
import json
import logging
import os
import pathlib
import pickle
import shutil
import socket
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Iterator
from typing import Any, AsyncGenerator, AsyncIterator, Callable
from unittest.mock import MagicMock

import psutil
import pytest
import websockets
from psutil import Process
from pytest_mock import MockerFixture
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

import zendriver as zd
from tests.conftest import BrowserMode, CreateBrowser, TestConfig
from tests.sample_data import sample_file
from zendriver import cdp
from zendriver.core import util
from zendriver.core._contradict import ContraDict
from zendriver.core.browser import HTTPApi
from zendriver.core.connection import ProtocolException, _get_connect_address
from zendriver.core.proxy import ProxyForwarder, UpstreamProxy

logger = logging.getLogger(__name__)

# these tests exercise the browser lifecycle (e.g. stopping it)
pytestmark = pytest.mark.fresh_browser


async def test_connection_error_raises_exception_and_logs_stderr(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = zd.Config(
        browser_executable_path=sys.executable,
        browser_connection_max_tries=1,
        browser_connection_timeout=0.05,
    )
    with caplog.at_level("INFO"):
        with pytest.raises(Exception, match="Failed to connect to browser"):
            await zd.start(config)
    assert "Browser stderr:" in caplog.text
    assert "No output from browser" not in caplog.text


def start_python_process(script: str) -> subprocess.Popen[bytes]:
    return util._start_process(
        sys.executable, ["-c", script], is_posix=sys.platform != "win32"
    )


async def stop_python_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.kill()
    await asyncio.to_thread(process.wait)


async def test_process_stderr_keeps_end_of_large_output_without_blocking() -> None:
    script = (
        "import sys; "
        "chunk = 'x' * (1024 * 1024); "
        "sys.stdout.write(chunk); sys.stdout.flush(); "
        "sys.stderr.write(chunk + 'last line'); sys.stderr.flush()"
    )
    process = start_python_process(script)
    assert process.stderr is not None
    stderr = util._ProcessStderr(process.stderr, logger)
    try:
        returncode = await asyncio.to_thread(process.wait, 5)
        captured = await stderr.get_text(timeout=5)
        stderr.stop_buffering()
        after_stop = await stderr.get_text()
    finally:
        await stop_python_process(process)

    assert returncode == 0
    assert len(captured) == 2**16
    assert captured.endswith("last line")
    assert after_stop == ""


async def test_process_stderr_returns_output_from_running_process() -> None:
    script = (
        "import sys, time; "
        "sys.stderr.write('fatal startup error\\n'); "
        "sys.stderr.flush(); "
        "time.sleep(30)"
    )
    process = start_python_process(script)
    assert process.stderr is not None
    stderr = util._ProcessStderr(process.stderr, logger)
    try:
        text = ""
        for _ in range(50):
            text = await stderr.get_text(timeout=0.05)
            if text:
                break
        assert process.poll() is None
        assert "fatal startup error" in text
    finally:
        await stop_python_process(process)


async def test_process_stderr_logs_each_line_at_debug_after_buffering_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    script = (
        "import sys, time; "
        "time.sleep(0.15); "
        "sys.stderr.write('first warning\\nsecond '); sys.stderr.flush(); "
        "time.sleep(0.05); "
        "sys.stderr.write('warning\\n'); sys.stderr.flush()"
    )
    with caplog.at_level("DEBUG", logger=__name__):
        process = start_python_process(script)
        assert process.stderr is not None
        stderr = util._ProcessStderr(process.stderr, logger)
        stderr.stop_buffering()
        try:
            returncode = await asyncio.to_thread(process.wait, 5)
            await stderr.get_text(timeout=5)
        finally:
            await stop_python_process(process)

    messages = [
        record.getMessage() for record in caplog.records if record.name == __name__
    ]
    assert returncode == 0
    assert messages == [
        "Browser stderr: first warning",
        "Browser stderr: second warning",
    ]


async def test_get_content_gets_html_content(browser: zd.Browser) -> None:
    page = await browser.get(sample_file("groceries.html"))
    content = await page.get_content()
    assert content.lower().startswith("<!doctype html>")


async def test_update_target_sets_target_title(browser: zd.Browser) -> None:
    page = await browser.get(sample_file("groceries.html"))
    await page.wait_for_ready_state("complete")
    await page.update_target()
    assert page.target
    assert page.target.title == "Grocery List"


async def test_browser_stop_can_be_called_on_a_closed_connection(
    browser: zd.Browser,
) -> None:
    await browser.get(sample_file("groceries.html"))

    assert browser.connection is not None
    assert not browser.connection.closed

    await browser.connection.aclose()

    assert browser.connection.closed

    await browser.stop()
    assert browser.stopped


async def test_browser_stop_can_be_called_multiple_times(browser: zd.Browser) -> None:
    await browser.get(sample_file("groceries.html"))

    await browser.stop()
    assert browser.stopped

    await browser.stop()
    assert browser.stopped


async def test_browser_stop_exits_gracefully_without_kill(
    browser: zd.Browser, mocker: MockerFixture
) -> None:
    assert browser._process is not None
    kill = mocker.spy(browser._process, "kill")

    await browser.stop(timeout=30)

    assert browser.stopped
    kill.assert_not_called()


async def test_browser_is_garbage_collected_after_stop(
    create_browser: type[CreateBrowser], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    browser = await zd.start(create_browser().config)
    await browser.get(sample_file("groceries.html"))
    await browser.stop()

    browser_ref = weakref.ref(browser)
    del browser
    gc.collect()

    assert browser_ref() is None


async def test_browser_stopped_is_true_after_calling_stop(browser: zd.Browser) -> None:
    await browser.get(sample_file("groceries.html"))
    await browser.stop()
    assert browser.stopped


async def test_browser_stopped_is_true_when_stopped_externally(
    browser: zd.Browser,
) -> None:
    await browser.get(sample_file("groceries.html"))
    assert not browser.stopped
    process = browser._process
    process_id = browser._process_pid

    # Check that we got the browser process info.
    assert process
    assert process_id

    psproc = Process(process_id)

    if browser.connection:
        # Stop the browser without using browser.stop() function to emulate a headful browser being closed by the user."
        await browser.connection.send(cdp.browser.close())
        await browser.connection.aclose()

    wait_attempts = 100
    wait_timeout = 0.2

    # "Wait up to {wait_timeout * wait_attempts} seconds for the process to terminate"
    for _ in range(wait_attempts):
        if not psproc.is_running():
            break
        try:
            psproc.wait(wait_timeout)
        except (TimeoutError, subprocess.TimeoutExpired, psutil.TimeoutExpired):
            # So many different exceptions... Why lib authors, why?
            continue

    assert not psproc.is_running()
    assert browser.stopped

    await browser.stop()


async def test_cookies_save_writes_only_the_cookies_matching_the_pattern(
    browser: zd.Browser,
    tmp_path: pathlib.Path,
) -> None:
    await browser.cookies.set_all(
        [
            cdp.network.CookieParam(
                name="wanted", value="nowsecure", domain="example.com", path="/"
            ),
            cdp.network.CookieParam(
                name="ignored", value="somethingelse", domain="example.com", path="/"
            ),
        ]
    )

    save_file = tmp_path / "cookies.dat"
    await browser.cookies.save(save_file, pattern="nowsecure")

    with save_file.open("rb") as f:
        saved = pickle.load(f)

    assert [cookie.name for cookie in saved] == ["wanted"]


async def test_cookies_save_and_load_round_trip(
    browser: zd.Browser,
    tmp_path: pathlib.Path,
) -> None:
    await browser.cookies.set_all(
        [
            cdp.network.CookieParam(
                name="kept", value="yes", domain="example.com", path="/"
            )
        ]
    )

    save_file = tmp_path / "cookies.dat"
    await browser.cookies.save(save_file)

    await browser.cookies.clear()
    assert await browser.cookies.get_all() == []

    await browser.cookies.load(save_file)

    restored = {cookie.name: cookie.value for cookie in await browser.cookies.get_all()}
    assert restored.get("kept") == "yes"


async def test_cookies_get_all_in_requests_cookie_format(
    browser: zd.Browser,
) -> None:
    await browser.cookies.set_all(
        [
            cdp.network.CookieParam(
                name="session_cookie",
                value="yes",
                domain="example.com",
                path="/",
                http_only=True,
            ),
            cdp.network.CookieParam(
                name="persistent_cookie",
                value="yes",
                domain="example.com",
                path="/",
                expires=cdp.network.TimeSinceEpoch(4102444800),
            ),
        ]
    )

    cookies = {
        cookie.name: cookie
        for cookie in await browser.cookies.get_all(requests_cookie_format=True)
    }

    session_cookie = cookies["session_cookie"]
    assert isinstance(session_cookie, http.cookiejar.Cookie)
    assert session_cookie.expires is None
    assert not session_cookie.is_expired()
    assert session_cookie.has_nonstandard_attr("HttpOnly")
    assert cookies["persistent_cookie"].expires is not None
    assert not cookies["persistent_cookie"].is_expired()
    assert not cookies["persistent_cookie"].has_nonstandard_attr("HttpOnly")


async def test_browser_starts_with_lang_option(
    create_browser: type[CreateBrowser],
) -> None:
    """Setting `lang` used to raise ValueError from Browser.start (#262)."""
    async with create_browser(lang="de-DE") as browser:
        assert "--lang=de-DE" in browser.config()
        page = await browser.get("about:blank")
        assert await page.evaluate("1 + 1") == 2


async def test_headless_browser_reports_configured_screen(
    create_browser: type[CreateBrowser],
) -> None:
    """Headless Chrome reports an 800x600 screen unless told otherwise (#294)."""
    screen = zd.Screen(
        1512,
        982,
        device_pixel_ratio=2,
        color_depth=30,
        work_area_insets=(33, 0, 0, 0),
        wide_gamut=True,
    )
    async with create_browser(headless=True, screen=screen) as browser:
        page = await browser.get("about:blank")
        reported = await page.evaluate(
            """({
                width: screen.width,
                height: screen.height,
                availWidth: screen.availWidth,
                availHeight: screen.availHeight,
                availTop: screen.availTop,
                colorDepth: screen.colorDepth,
                devicePixelRatio: window.devicePixelRatio,
                wideGamut: matchMedia('(color-gamut: p3)').matches,
                hdr: matchMedia('(dynamic-range: high)').matches,
            })"""
        )

    assert reported == {
        "width": 1512,
        "height": 982,
        "availWidth": 1512,
        "availHeight": 949,
        "availTop": 33,
        "colorDepth": 30,
        "devicePixelRatio": 2,
        "wideGamut": True,
        "hdr": False,
    }


async def test_headless_browser_reports_hdr_screen(
    create_browser: type[CreateBrowser],
) -> None:
    async with create_browser(
        headless=True, screen=zd.Screen(1920, 1080, hdr=True)
    ) as browser:
        page = await browser.get("about:blank")
        reported = await page.evaluate(
            """({
                wideGamut: matchMedia('(color-gamut: p3)').matches,
                hdr: matchMedia('(dynamic-range: high)').matches,
            })"""
        )

    assert reported == {"wideGamut": True, "hdr": True}


async def test_headless_browser_reports_exact_screen_with_fractional_scale(
    create_browser: type[CreateBrowser],
) -> None:
    screen = zd.Screen(
        1365, 768, device_pixel_ratio=1.5, work_area_insets=(24, 0, 0, 0)
    )
    async with create_browser(headless=True, screen=screen) as browser:
        page = await browser.get("about:blank")
        reported = await page.evaluate(
            "[screen.width, screen.height, screen.availHeight, screen.availTop]"
        )

    assert reported == [1365, 768, 744, 24]


async def test_iframe_target_can_be_connected_to(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    """Connecting to iframe targets used to fail with a 404 (#275)."""
    await browser.get(cross_site_iframe_url)

    iframe_target = None
    for _ in range(50):
        iframe_target = next(
            (
                t
                for t in browser.targets
                if isinstance(t, zd.Tab) and t.type_ == "iframe"
            ),
            None,
        )
        if iframe_target is not None:
            break
        await asyncio.sleep(0.1)

    assert iframe_target is not None, "no iframe target was discovered"
    assert iframe_target.websocket_url.endswith(
        f"/devtools/page/{iframe_target.target_id}"
    )

    await iframe_target.select("#child")
    text = await iframe_target.evaluate("document.getElementById('child').innerText")
    assert text == "hello from iframe"


async def test_start_waits_for_initial_tab(
    create_browser: type[CreateBrowser], mocker: MockerFixture, headless: bool
) -> None:
    get_targets = zd.Browser._get_targets
    calls = 0

    async def get_targets_without_initial_tab(
        self: zd.Browser,
    ) -> list[cdp.target.TargetInfo]:
        nonlocal calls
        calls += 1
        targets = await get_targets(self)
        return targets if calls > 1 else [t for t in targets if t.type_ != "page"]

    mocker.patch.object(zd.Browser, "_get_targets", get_targets_without_initial_tab)
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = False
    async with browser_context as browser:
        assert len(browser.tabs) == 1


async def test_pending_commands_fail_when_browser_process_dies(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    assert browser.connection is not None
    assert browser._process_pid is not None

    process = Process(browser._process_pid)
    process.suspend()
    browser_command = asyncio.create_task(
        browser.connection.send(cdp.browser.get_version())
    )
    tab_command = asyncio.create_task(tab.send(cdp.page.get_frame_tree()))
    await asyncio.sleep(0.5)
    assert not browser_command.done()
    assert not tab_command.done()

    process.kill()
    results = await asyncio.wait_for(
        asyncio.gather(browser_command, tab_command, return_exceptions=True),
        timeout=10,
    )

    assert all(isinstance(result, Exception) for result in results)


async def test_pending_commands_fail_when_connection_is_closed(
    browser: zd.Browser,
) -> None:
    await browser.get(sample_file("groceries.html"))
    assert browser.connection is not None
    assert browser._process_pid is not None

    process = Process(browser._process_pid)
    process.suspend()
    try:
        browser_command = asyncio.create_task(
            browser.connection.send(cdp.browser.get_version())
        )
        await asyncio.sleep(0.5)
        assert not browser_command.done()

        await browser.connection.aclose()

        with pytest.raises(ProtocolException):
            await asyncio.wait_for(browser_command, timeout=10)
    finally:
        process.resume()


async def test_send_timeout_when_browser_does_not_respond(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    assert browser.connection is not None
    assert browser._process_pid is not None

    browser_pending = set(browser.connection.mapper)
    tab_pending = set(tab.mapper)
    process = Process(browser._process_pid)
    process.suspend()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await browser.connection.send(cdp.browser.get_version(), timeout=0.5)
        with pytest.raises(asyncio.TimeoutError):
            await tab.send(cdp.page.get_frame_tree(), timeout=0.5)
        assert set(browser.connection.mapper) <= browser_pending
        assert set(tab.mapper) <= tab_pending
    finally:
        process.resume()

    _, product, *_ = await asyncio.wait_for(
        browser.connection.send(cdp.browser.get_version()), timeout=10
    )
    frame_tree = await asyncio.wait_for(tab.send(cdp.page.get_frame_tree()), timeout=10)
    assert product
    assert frame_tree.frame.url == sample_file("groceries.html")


async def test_get_tab_matches_url_and_title(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")

    assert await browser.get_tab("groceries.html") is tab
    assert await browser.get_tab("grocery list") is tab
    assert await browser.get_tab("does-not-exist") is None


def _exception_group() -> BaseException:
    if sys.version_info >= (3, 11):
        return ExceptionGroup("group", [ValueError("inner")])  # noqa: F821
    pytest.skip("ExceptionGroup needs Python 3.11+")


@pytest.mark.parametrize(
    "make_exception",
    [
        pytest.param(
            lambda: json.JSONDecodeError("Expecting value", "{bad", 1), id="json"
        ),
        pytest.param(
            lambda: websockets.exceptions.ConnectionClosedError(None, None),
            id="connection-closed",
        ),
        pytest.param(
            lambda: ProtocolException({"code": -32000, "message": "No node found"}),
            id="protocol",
        ),
        pytest.param(lambda: SystemExit(3), id="system-exit"),
        pytest.param(_exception_group, id="exception-group"),
    ],
)
async def test_aexit_propagates_the_original_exception(
    make_exception: Callable[[], BaseException], tmp_path: pathlib.Path
) -> None:
    # never started: the fake path skips the browser lookup and tmp_path keeps
    # Config from creating a temporary profile directory
    browser = zd.Browser(
        zd.Config(browser_executable_path="/path/to/browser", user_data_dir=tmp_path)
    )

    exception = make_exception()
    with pytest.raises(type(exception)) as exc_info:
        async with browser:
            raise exception

    assert exc_info.value is exception


class FailingWebSocket:
    """Fails every command, and records the methods it was sent."""

    def __init__(self) -> None:
        self.closed = False
        self.methods: list[str] = []
        self._replies: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, message: str) -> None:
        command = json.loads(message)
        self.methods.append(command["method"])
        error = {"code": -32000, "message": "simulated failure"}
        self._replies.put_nowait(json.dumps({"id": command["id"], "error": error}))

    async def recv(self) -> str:
        return await self._replies.get()

    async def close(self) -> None:
        # yield like a real close handshake, so the cancelled listener stops first
        await asyncio.sleep(0)
        self.closed = True


class FakeBrowser:
    """Stands in for the browser that Browser.start launches or attaches to."""

    def __init__(self) -> None:
        self.answers = True
        self.browser: zd.Browser | None = None
        self.processes: list[subprocess.Popen[bytes]] = []
        self.websocket = FailingWebSocket()

    def start_process(self, *args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        # a process that runs until it is stopped, in place of the browser
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.processes.append(process)
        return process

    async def test_connection(self, browser: zd.Browser) -> bool:
        self.browser = browser
        if self.answers:
            browser.info = ContraDict(
                {"webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/browser/fake"},
                silent=True,
            )
        return self.answers

    async def start(self, timeout: float, **kwargs: Any) -> BaseException | None:
        """returns what zd.start() raised, with a safety net that does not rely on it"""
        task = asyncio.ensure_future(
            asyncio.wait_for(
                zd.start(browser_executable_path=sys.executable, **kwargs), timeout
            )
        )
        done, _ = await asyncio.wait({task}, timeout=timeout + 20)
        if not done:
            task.cancel()
            pytest.fail("start() did not return")
        return task.exception()

    @property
    def profile(self) -> pathlib.Path:
        assert self.browser is not None
        return pathlib.Path(self.browser.config.user_data_dir)


@pytest.fixture
async def fake_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[FakeBrowser, None]:
    fake = FakeBrowser()
    registered = set(util.get_registered_instances())

    async def connect(*args: Any, **kwargs: Any) -> FailingWebSocket:
        return fake.websocket

    async def test_connection(browser: zd.Browser) -> bool:
        return await fake.test_connection(browser)

    monkeypatch.setattr(util, "_start_process", fake.start_process)
    monkeypatch.setattr(zd.Browser, "test_connection", test_connection)
    monkeypatch.setattr(websockets, "connect", connect)
    yield fake

    # never leave anything behind, whatever start() did
    for browser in util.get_registered_instances() - registered:
        util.get_registered_instances().discard(browser)
        if browser.connection:
            await browser.connection.aclose()
    for process in fake.processes:
        if process.poll() is None:
            process.kill()
            process.wait()
    if fake.browser is not None:
        shutil.rmtree(fake.profile, ignore_errors=True)


async def test_cancelled_start_stops_the_launched_browser(
    fake_browser: FakeBrowser,
) -> None:
    # the browser never answers, so start() is still retrying when it is cancelled
    fake_browser.answers = False
    error = await fake_browser.start(
        0.5, browser_connection_timeout=0.05, browser_connection_max_tries=1000
    )

    assert isinstance(error, asyncio.TimeoutError)
    assert len(fake_browser.processes) == 1
    assert fake_browser.processes[0].poll() is not None, "browser is still running"
    assert not fake_browser.profile.exists(), "temporary profile was left behind"
    assert fake_browser.browser not in util.get_registered_instances()


async def test_failed_start_stops_the_launched_browser(
    fake_browser: FakeBrowser,
) -> None:
    error = await fake_browser.start(10)

    assert isinstance(error, ProtocolException)
    assert len(fake_browser.processes) == 1
    assert fake_browser.processes[0].poll() is not None, "browser is still running"
    assert not fake_browser.profile.exists(), "temporary profile was left behind"
    assert fake_browser.browser not in util.get_registered_instances()
    assert fake_browser.websocket.closed


async def test_failed_start_does_not_close_an_attached_browser(
    fake_browser: FakeBrowser,
) -> None:
    # host and port given: start() attaches to a running browser instead of launching one
    error = await fake_browser.start(10, host="127.0.0.1", port=9222)

    assert isinstance(error, ProtocolException)
    assert fake_browser.processes == []
    assert "Browser.close" not in fake_browser.websocket.methods
    assert fake_browser.websocket.closed
    assert not fake_browser.profile.exists(), "temporary profile was left behind"
    assert fake_browser.browser not in util.get_registered_instances()


# python programs which stand in for the browser process in the stop() tests
# below, so that these need no browser. each prints "ready" once it can be stopped
EXITS_ON_SIGTERM = "import time; print('ready', flush=True); time.sleep(60)"
EXITS_A_WHILE_AFTER_SIGTERM = """
import os, signal, time
def exit_soon(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print('terminating', flush=True)
    time.sleep(0.4)
    os._exit(0)
signal.signal(signal.SIGTERM, exit_soon)
print('ready', flush=True)
time.sleep(60)
"""
IGNORES_SIGTERM = """
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('ready', flush=True)
time.sleep(60)
"""

StubBrowserFactory = Callable[..., tuple[zd.Browser, subprocess.Popen[bytes]]]


@pytest.fixture
def stub_browser() -> Iterator[StubBrowserFactory]:
    """creates browsers whose process runs one of the programs above"""
    created: list[tuple[zd.Browser, subprocess.Popen[bytes]]] = []

    def create(
        program: str = EXITS_ON_SIGTERM,
    ) -> tuple[zd.Browser, subprocess.Popen[bytes]]:
        browser = zd.Browser(zd.Config(browser_executable_path=sys.executable))
        # creates the temporary profile, as start() does
        assert os.path.isdir(browser.config.user_data_dir)
        process = subprocess.Popen(
            [sys.executable, "-c", program], stdout=subprocess.PIPE
        )
        created.append((browser, process))
        assert process.stdout is not None
        assert process.stdout.readline().strip() == b"ready"
        browser._process, browser._process_pid = process, process.pid
        return browser, process

    yield create
    for browser, process in created:
        if process.poll() is None:
            process.kill()
        process.wait()
        if process.stdout is not None:
            process.stdout.close()
        shutil.rmtree(browser.config.user_data_dir, ignore_errors=True)


@contextlib.asynccontextmanager
async def _fake_chrome(
    method: str, misbehave: Callable[[ServerConnection], None]
) -> AsyncIterator[str]:
    """
    serves a cdp peer which answers every command with an empty result, except
    `method`, on which it calls `misbehave` instead. yields its websocket url
    """

    async def handler(websocket: ServerConnection) -> None:
        with contextlib.suppress(ConnectionClosed):
            async for raw in websocket:
                message = json.loads(raw)
                if message["method"] == method:
                    misbehave(websocket)
                    continue
                result: dict[str, Any] = {}
                if message["method"] == "Target.attachToTarget":
                    target_id = message["params"]["targetId"]
                    result = {"sessionId": f"session-{target_id}"}
                reply: dict[str, Any] = {"id": message["id"], "result": result}
                if "sessionId" in message:
                    reply["sessionId"] = message["sessionId"]
                await websocket.send(json.dumps(reply))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = list(server.sockets)[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/devtools/browser/fake"


async def _attach_tabs(browser: zd.Browser, websocket_url: str, count: int) -> None:
    browser.connection = zd.Connection(websocket_url, _owner=browser)
    for i in range(count):
        target = cdp.target.TargetInfo(
            target_id=cdp.target.TargetID(f"tab-{i}"),
            type_="page",
            title="",
            url="about:blank",
            attached=False,
            can_access_opener=False,
        )
        tab = zd.Tab(websocket_url, target=target, browser=browser)
        browser.targets.append(tab)
        await tab.aopen()
        assert tab.session_id is not None


@pytest.mark.parametrize("method", ["Target.detachFromTarget", "Browser.close"])
async def test_browser_stop_terminates_a_browser_which_stopped_responding(
    method: str, stub_browser: StubBrowserFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zendriver.core.browser.STOP_COMMAND_TIMEOUT", 0.5)
    browser, process = stub_browser()
    async with _fake_chrome(method, lambda websocket: None) as websocket_url:
        await _attach_tabs(browser, websocket_url, 2)

        stop = asyncio.create_task(browser.stop())
        done, _ = await asyncio.wait({stop}, timeout=10)
        if not done:
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)
        assert done, f"stop() still waits for the {method} reply"
        await stop

    assert process.poll() is not None
    assert not os.path.exists(browser.config.user_data_dir)


async def test_browser_stop_cleans_up_when_the_connection_drops_while_detaching(
    stub_browser: StubBrowserFactory,
) -> None:
    browser, process = stub_browser()
    # like a browser which crashed: the connection ends without a close frame
    async with _fake_chrome(
        "Target.detachFromTarget", lambda websocket: websocket.transport.abort()
    ) as websocket_url:
        await _attach_tabs(browser, websocket_url, 2)

        await asyncio.wait_for(browser.stop(), timeout=10)

    assert browser._process is None
    assert process.poll() is not None
    assert not os.path.exists(browser.config.user_data_dir)


async def test_concurrent_browser_stop_calls_do_not_raise(
    stub_browser: StubBrowserFactory,
) -> None:
    # the process takes a while to exit, so that both calls wait for it
    browser, process = stub_browser(EXITS_A_WHILE_AFTER_SIGTERM)

    first = asyncio.create_task(browser.stop())
    await asyncio.sleep(0.1)
    second = asyncio.create_task(browser.stop())
    results = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True), timeout=10
    )

    assert list(results) == [None, None]
    assert process.poll() is not None
    assert not os.path.exists(browser.config.user_data_dir)


async def test_cancelled_browser_stop_leaves_no_unretrieved_exception(
    stub_browser: StubBrowserFactory,
) -> None:
    browser, process = stub_browser()
    loop = asyncio.get_running_loop()
    # so that garbage left by earlier tests does not reach the handler below
    gc.collect()
    contexts: list[dict[str, Any]] = []
    handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: contexts.append(context))
    try:
        detaching = asyncio.Event()
        async with _fake_chrome(
            "Target.detachFromTarget", lambda websocket: detaching.set()
        ) as websocket_url:
            await _attach_tabs(browser, websocket_url, 2)

            # cancelled while it waits for the detach replies, as by a ctrl+c
            # or by asyncio.wait_for(browser.stop(), timeout)
            stop = asyncio.create_task(browser.stop())
            await asyncio.wait_for(detaching.wait(), timeout=10)
            stop.cancel()
            await asyncio.wait({stop}, timeout=10)
            assert stop.cancelled()
            # python < 3.12 reports an exception which was never retrieved
            # once the futures of the cancelled stop() are collected
            del stop
            gc.collect()

            await asyncio.wait_for(browser.stop(), timeout=10)
    finally:
        loop.set_exception_handler(handler)

    assert not [
        context for context in contexts if "never retrieved" in context["message"]
    ], contexts
    assert process.poll() is not None
    assert not os.path.exists(browser.config.user_data_dir)


@pytest.mark.parametrize("closes", ["once_the_browser_is_gone", "never"])
async def test_browser_stop_closes_proxy_forwarders_once_the_browser_is_gone(
    closes: str, stub_browser: StubBrowserFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zendriver.core.browser.STOP_COMMAND_TIMEOUT", 0.5)
    browser, process = stub_browser()
    forwarder = ProxyForwarder(UpstreamProxy("http", "127.0.0.1", 1, "user", "pass"))
    closed = asyncio.Event()

    async def close() -> None:
        # as ProxyForwarder.close() does on python >= 3.12.1, which waits until
        # the browser's connections to the forwarder are closed
        while closes == "never" or process.poll() is None:
            await asyncio.sleep(0.05)
        closed.set()

    monkeypatch.setattr(forwarder, "close", close)
    browser._proxy_forwarders.append(forwarder)

    stop = asyncio.create_task(browser.stop())
    done, _ = await asyncio.wait({stop}, timeout=10)
    if not done:
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
    assert done, "stop() still waits for the proxy forwarder to close"
    await stop

    assert closed.is_set() == (closes == "once_the_browser_is_gone")
    assert not browser._proxy_forwarders
    assert process.poll() is not None
    assert not os.path.exists(browser.config.user_data_dir)


async def test_concurrent_browser_stop_calls_do_not_raise_with_a_proxy_forwarder(
    stub_browser: StubBrowserFactory,
) -> None:
    browser, process = stub_browser()
    # like a browser which crashed, so that both calls reach the forwarder at once
    process.kill()
    process.wait()
    browser.connection = zd.Connection(
        "ws://127.0.0.1:1/devtools/browser/gone", _owner=browser
    )
    forwarder = ProxyForwarder(UpstreamProxy("http", "127.0.0.1", 1, "user", "pass"))
    await forwarder.start()
    browser._proxy_forwarders.append(forwarder)
    # a connection of the browser to the forwarder, whose task close() waits for
    port = int(forwarder.proxy_server.rsplit(":", 1)[1])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)

    async def accepted() -> None:
        while not forwarder._client_tasks:
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(accepted(), timeout=10)
        results = await asyncio.wait_for(
            asyncio.gather(browser.stop(), browser.stop(), return_exceptions=True),
            timeout=10,
        )

        assert list(results) == [None, None]
        assert await asyncio.wait_for(reader.read(), timeout=10) == b""
    finally:
        writer.close()
        await forwarder.close()

    assert not browser._proxy_forwarders
    assert not os.path.exists(browser.config.user_data_dir)


async def test_browser_stop_keeps_a_process_started_while_it_ran(
    stub_browser: StubBrowserFactory,
) -> None:
    browser, process = stub_browser(EXITS_A_WHILE_AFTER_SIGTERM)
    _, new_process = stub_browser()
    assert process.stdout is not None

    stop = asyncio.create_task(browser.stop())
    # stop() has taken the old process once it terminates it. on windows,
    # terminate() kills it, which ends its output instead
    line = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 10)
    assert line.strip() == (b"" if sys.platform == "win32" else b"terminating")
    # as if the browser was started again while stop() waits for the old process
    browser._process, browser._process_pid = new_process, new_process.pid
    await asyncio.wait_for(stop, timeout=10)

    assert process.poll() is not None
    assert browser._process is new_process
    assert browser._process_pid == new_process.pid


ATEXIT_SCRIPT = """
import asyncio, subprocess, sys
import asyncio_atexit
import zendriver as zd

async def main():
    browser = zd.Browser(zd.Config(browser_executable_path=sys.executable))
    process = subprocess.Popen(
        [sys.executable, "-c", sys.argv[1]],
        stdout=subprocess.PIPE,
        # so that a process which is left running does not hold the test's pipe
        stderr=subprocess.DEVNULL,
    )
    assert process.stdout.readline().strip() == b"ready"
    browser._process, browser._process_pid = process, process.pid
    asyncio_atexit.register(browser._atexit_cleanup)  # as Browser.create does
    print(process.pid, flush=True)
    print(browser.config.user_data_dir, flush=True)
    if sys.argv[2] == "cancelled":
        try:
            await asyncio.wait_for(browser.stop(), 0.5)
        except asyncio.TimeoutError:
            pass

asyncio.run(main())
"""


@pytest.mark.parametrize(
    "program, stop",
    [(EXITS_ON_SIGTERM, "never"), (IGNORES_SIGTERM, "cancelled")],
    ids=["stop_never_called", "stop_cancelled"],
)
def test_atexit_cleanup_stops_the_browser_under_asyncio_run(
    program: str, stop: str
) -> None:
    # asyncio.run shuts the default executor down before it closes the loop,
    # which is when asyncio_atexit runs the cleanup
    result = subprocess.run(
        [sys.executable, "-c", ATEXIT_SCRIPT, program, stop],
        capture_output=True,
        text=True,
        timeout=60,
    )
    lines = result.stdout.splitlines()
    assert len(lines) == 2, result.stderr
    pid, user_data_dir = int(lines[0]), lines[1]
    try:
        assert result.returncode == 0, result.stderr
        assert "Unhandled exception" not in result.stderr, result.stderr
        assert not psutil.pid_exists(pid), "the browser process outlived python"
        assert not os.path.exists(user_data_dir)
    finally:
        with contextlib.suppress(psutil.NoSuchProcess):
            Process(pid).kill()
        shutil.rmtree(user_data_dir, ignore_errors=True)


@pytest.fixture
def navigation_edge_case_url() -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/204":
                self.send_response(204)
                self.end_headers()
                return
            if self.path == "/download":
                body = b"hello"
                self.send_response(200)
                self.send_header("Content-Disposition", "attachment; filename=test.txt")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/redirect":
                time.sleep(0.1)
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.end_headers()
                return
            if self.path == "/slow":
                time.sleep(0.25)
            if self.path == "/pushstate":
                body = (
                    b"<html><head><title>PS</title>"
                    b"<script>history.pushState({}, '', '/pushed');</script>"
                    b"</head><body><h1>PS</h1></body></html>"
                )
            elif self.path == "/redirected":
                body = (
                    b"<html><head><title>Redirected</title></head>"
                    b"<body><h1>Redirected</h1></body></html>"
                )
            else:
                body = b"<html><head><title>Page</title></head><body><h1>OK</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            logger.debug(format, *args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


async def test_tab_close_with_autodiscover_targets_disabled(
    create_browser: type[CreateBrowser], headless: bool
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = False
    async with browser_context as browser:
        assert browser.connection is not None
        target_id = await browser.connection.send(
            cdp.target.create_target("about:blank")
        )
        new_tab = await browser._get_tab(target_id)
        open_tabs = len(browser.tabs)

        await asyncio.wait_for(new_tab.close(), timeout=15)
        assert len(browser.tabs) == open_tabs - 1
        assert new_tab not in browser.tabs


async def test_browser_get_with_autodiscover_targets_disabled(
    create_browser: type[CreateBrowser], headless: bool, navigation_edge_case_url: str
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = False
    async with browser_context as browser:
        page_url = f"{navigation_edge_case_url}/page"
        tab = await asyncio.wait_for(browser.get(page_url), timeout=15)
        assert tab.url == page_url
        await tab.wait_for_ready_state("complete")
        assert await tab.evaluate("document.querySelector('h1').innerText") == "OK"

        fragment_tab = await asyncio.wait_for(
            browser.get(f"{page_url}#section"), timeout=15
        )
        assert fragment_tab is tab
        assert tab.url == f"{page_url}#section"

        new_tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/slow", new_tab=True), timeout=15
        )
        assert new_tab is not tab
        assert new_tab.url == f"{navigation_edge_case_url}/slow"
        await new_tab.wait_for_ready_state("complete")
        assert await new_tab.evaluate("document.querySelector('h1').innerText") == "OK"

        blank_tab = await asyncio.wait_for(
            browser.get("about:blank", new_tab=True), timeout=15
        )
        assert blank_tab is not new_tab

        for extra in (blank_tab, new_tab):
            await asyncio.wait_for(extra.close(), timeout=15)
            assert extra not in browser.tabs


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_new_tab_preserves_history_with_push_state(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/pushstate", new_tab=True),
            timeout=15,
        )
        await tab.wait_for_ready_state("complete", timeout=5)
        assert await tab.evaluate("location.pathname") == "/pushed"
        current, entries = await tab.send(cdp.page.get_navigation_history())
        expected_urls = ["about:blank"] if headless else []
        expected_urls += [
            f"{navigation_edge_case_url}/pushstate",
            f"{navigation_edge_case_url}/pushed",
        ]
        assert [entry.url for entry in entries] == expected_urls
        assert current == len(expected_urls) - 1


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_redirect_and_new_window(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        redirected_url = f"{navigation_edge_case_url}/redirected"
        tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/redirect"), timeout=15
        )
        await tab.wait_for_ready_state("complete")
        assert tab.url == redirected_url
        assert (
            await tab.evaluate("document.querySelector('h1').innerText") == "Redirected"
        )

        new_tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/redirect", new_tab=True),
            timeout=15,
        )
        await new_tab.wait_for_ready_state("complete")
        assert new_tab is not tab
        assert new_tab.url == redirected_url

        new_window_tab = await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}/redirect", new_window=True),
            timeout=15,
        )
        await new_window_tab.wait_for_ready_state("complete")
        assert new_window_tab not in (tab, new_tab)
        assert new_window_tab.url == redirected_url
        tab_window_id, _ = await tab.get_window()
        new_window_id, _ = await new_window_tab.get_window()
        assert new_window_id != tab_window_id


@pytest.mark.parametrize("autodiscover", [True, False])
async def test_browser_get_new_tab_raises_when_target_closes_during_open(
    create_browser: type[CreateBrowser],
    headless: bool,
    navigation_edge_case_url: str,
    autodiscover: bool,
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.autodiscover_targets = autodiscover
    async with browser_context as browser:
        assert browser.connection is not None
        await browser.connection.send(cdp.browser.set_download_behavior("deny"))
        initial_tabs = len(browser.tabs)
        with pytest.raises(RuntimeError, match="closed before navigation completed"):
            await asyncio.wait_for(
                browser.get(f"{navigation_edge_case_url}/download", new_tab=True),
                timeout=15,
            )
        assert len(browser.tabs) == initial_tabs


async def test_browser_get_does_not_hang_on_aborted_or_download_navigations(
    browser: zd.Browser, navigation_edge_case_url: str, tmp_path: pathlib.Path
) -> None:
    assert browser.connection is not None
    await browser.connection.send(
        cdp.browser.set_download_behavior("allow", download_path=str(tmp_path))
    )
    tab = await asyncio.wait_for(
        browser.get(f"{navigation_edge_case_url}/page"), timeout=15
    )
    await tab.wait_for_ready_state("complete")
    assert await tab.evaluate("document.querySelector('h1').innerText") == "OK"

    # neither of these commits a document, so TargetInfoChanged never fires for them
    for path in ("/204", "/download"):
        await asyncio.wait_for(
            browser.get(f"{navigation_edge_case_url}{path}"),
            timeout=15,
        )


async def test_browser_get_same_document_navigation_updates_url(
    browser: zd.Browser, navigation_edge_case_url: str
) -> None:
    await browser.get(f"{navigation_edge_case_url}/page")

    tab = await asyncio.wait_for(
        browser.get(f"{navigation_edge_case_url}/page#section"), timeout=15
    )

    assert tab.url == f"{navigation_edge_case_url}/page#section"


@pytest.mark.parametrize(
    "host, expected",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("192.168.1.10", True),
        ("localhost", True),
        ("LOCALHOST.", True),
        ("chrome.localhost", True),
        ("host.docker.internal", False),
        ("chrome", False),
        ("notlocalhost", False),
    ],
)
def test_is_ip_or_localhost(host: str, expected: bool) -> None:
    assert util.is_ip_or_localhost(host) is expected


@pytest.mark.parametrize(
    "reported_url",
    [
        "ws://localhost/devtools/browser/abc",
        "ws://127.0.0.1:9222/devtools/browser/abc",
        "ws://host.docker.internal:9222/devtools/browser/abc",
    ],
)
async def test_websocket_url_uses_configured_host_and_port(reported_url: str) -> None:
    browser = zd.Browser(zd.Config(host="host.docker.internal", port=9222))
    browser.info = zd.ContraDict({"webSocketDebuggerUrl": reported_url}, silent=True)

    assert (
        browser.websocket_url == "ws://host.docker.internal:9222/devtools/browser/abc"
    )


@pytest.mark.parametrize(
    "host, expected_host_header",
    [
        ("127.0.0.1", "127.0.0.1:9222"),
        ("localhost", "localhost:9222"),
        ("host.docker.internal", "localhost:9222"),
    ],
)
async def test_http_api_sends_host_header_accepted_by_chrome(
    mocker: MockerFixture, host: str, expected_host_header: str
) -> None:
    urlopen = mocker.patch(
        "urllib.request.urlopen",
        return_value=MagicMock(read=MagicMock(return_value=b"{}")),
    )

    await HTTPApi((host, 9222)).get("version")

    request = urlopen.call_args.args[0]
    assert request.full_url == f"http://{host}:9222/json/version"
    assert (request.get_header("Host") or request.host) == expected_host_header


@pytest.mark.parametrize(
    "websocket_url, expected",
    [
        (
            "ws://127.0.0.1:9222/devtools/browser/abc",
            ("ws://127.0.0.1:9222/devtools/browser/abc", {}),
        ),
        (
            "ws://localhost:9222/devtools/page/abc",
            ("ws://localhost:9222/devtools/page/abc", {}),
        ),
        (
            "ws://host.docker.internal:9222/devtools/browser/abc",
            (
                "ws://localhost:9222/devtools/browser/abc",
                {"host": "host.docker.internal", "port": 9222},
            ),
        ),
    ],
)
def test_get_connect_address(
    websocket_url: str, expected: tuple[str, dict[str, Any]]
) -> None:
    assert _get_connect_address(websocket_url) == expected


async def test_start_connects_to_existing_browser_by_host_name(
    browser: zd.Browser, mocker: MockerFixture
) -> None:
    getaddrinfo = socket.getaddrinfo

    def resolve_test_host(host: str, *args: Any, **kwargs: Any) -> Any:
        return getaddrinfo(
            "127.0.0.1" if host == "devtools.test" else host, *args, **kwargs
        )

    mocker.patch("socket.getaddrinfo", side_effect=resolve_test_host)
    port = browser.config.port
    remote = await zd.start(zd.Config(host="devtools.test", port=port))

    assert remote.websocket_url.startswith(f"ws://devtools.test:{port}/devtools/")
    tab = await remote.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    assert await tab.evaluate("document.title") == "Grocery List"
    await remote.stop()


async def _wait_for_exit(process: subprocess.Popen[bytes], seconds: float) -> bool:
    for _ in range(round(seconds / 0.1)):
        if process.poll() is not None:
            return True
        await asyncio.sleep(0.1)
    return False


async def test_stop_closes_attached_browser_by_default(browser: zd.Browser) -> None:
    process = browser._process
    assert process is not None
    remote = await zd.start(host="127.0.0.1", port=browser.config.port)

    await remote.stop()

    assert await _wait_for_exit(process, 10)


async def test_stop_can_keep_attached_browser_open(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None
    process = browser._process
    assert process is not None
    remote = await zd.start(host="127.0.0.1", port=browser.config.port)

    await remote.stop(keep_browser_open=True)

    assert remote.connection is not None and remote.connection.closed
    assert remote not in util.get_registered_instances()
    # a browser which was told to close takes a moment to exit
    assert not await _wait_for_exit(process, 1), "the attached browser was closed"
    assert await tab.evaluate("1 + 1") == 2


async def test_stop_can_keep_launched_browser_open(browser: zd.Browser) -> None:
    process = browser._process
    assert process is not None

    await browser.stop(keep_browser_open=True)

    assert not await _wait_for_exit(process, 1), "the browser was closed"
    assert os.path.isdir(browser.config.user_data_dir)

    # it can still be stopped completely
    await browser.stop()

    assert process.poll() is not None
    assert not os.path.exists(browser.config.user_data_dir)


async def test_stop_keeps_context_only_without_dispose_on_detach(
    browser: zd.Browser, caplog: pytest.LogCaptureFixture
) -> None:
    remote = await zd.start(host="127.0.0.1", port=browser.config.port)
    disposed = await remote.create_context("about:blank")
    kept = await remote.create_context(
        "about:blank",
        dispose_on_detach=False,
        proxy_server="http://user:password@127.0.0.1:1",
    )
    ids = disposed.target_id, kept.target_id

    await remote.stop(keep_browser_open=True)

    assert "authenticated proxy" in caplog.text
    for _ in range(50):
        target_ids = {target.target_id for target in await browser._get_targets()}
        if ids[0] not in target_ids:
            break
        await asyncio.sleep(0.1)
    assert ids[0] not in target_ids
    assert ids[1] in target_ids


async def test_get_navigates_first_tab_of_attached_browser(browser: zd.Browser) -> None:
    remote = await zd.start(host="127.0.0.1", port=browser.config.port)

    tab = await remote.get(sample_file("groceries.html"))

    assert remote.tabs == [tab]
    assert browser.main_tab is not None
    assert tab.target_id == browser.main_tab.target_id
    await remote.stop(keep_browser_open=True)


async def test_emulate_focus_keeps_background_tabs_running(
    create_browser: type[CreateBrowser], headless: bool
) -> None:
    ticking_page = (
        "data:text/html,<script>let ticks = 0; setInterval(() => ticks++, 50)</script>"
    )
    browser_context = create_browser(headless=headless)
    browser_context.config.emulate_focus = True
    async with browser_context as browser:
        tabs = [await browser.get(ticking_page, new_tab=True) for _ in range(3)]
        # no command is sent to the tabs in the meantime
        await asyncio.sleep(2)

        for tab in tabs:
            # chrome runs the timer of a background tab once per second
            assert await tab.evaluate("ticks > 20"), "the tab was throttled"
            assert await tab.evaluate(
                "[document.visibilityState, document.hasFocus()]"
            ) == ["visible", True]


async def test_emulate_focus_covers_popups(
    create_browser: type[CreateBrowser], headless: bool
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.emulate_focus = True
    async with browser_context as browser:
        tab = await browser.get("about:blank")
        await tab.evaluate(
            """
            const popup = window.open("about:blank")
            popup.document.write(
                "<script>let ticks = 0; setInterval(() => ticks++, 50);"
                + "window.read = () => [ticks > 20, document.visibilityState]<\\/script>"
            )
            window.read = () => popup.read()
            1"""
        )
        await browser.get("about:blank", new_tab=True)
        await asyncio.sleep(2)

        # read through the opener, so that no command is sent to the popup
        assert await tab.evaluate("read()") == [True, "visible"]


@pytest.mark.parametrize("emulate_focus", [True, False])
async def test_get_returns_when_page_opens_dialog(
    create_browser: type[CreateBrowser], emulate_focus: bool
) -> None:
    if TestConfig.BROWSER_MODE == BrowserMode.HEADLESS:
        pytest.skip("a headless tab with an open dialog can not be prepared")
    browser_context = create_browser(headless=False)
    browser_context.config.emulate_focus = emulate_focus
    async with browser_context as browser:
        tab = await asyncio.wait_for(
            browser.get("data:text/html,<script>alert(1)</script>", new_tab=True), 5
        )
        # answered by the browser rather than the page, so it must not wait for the page
        with contextlib.suppress(ProtocolException):
            await tab.send(cdp.page.handle_java_script_dialog(True), timeout=3)


async def test_add_extension_loads_extension(
    create_browser: type[CreateBrowser], headless: bool
) -> None:
    browser_context = create_browser(headless=headless)
    browser_context.config.add_extension(
        pathlib.Path(__file__).parents[1] / "sample_data" / "extension"
    )
    async with browser_context as browser:
        tab = await browser.get(sample_file("groceries.html"))
        await tab.wait_for_ready_state("complete")
        assert (
            await tab.evaluate("document.documentElement.dataset.zendriverExtension")
            == "loaded"
        )
