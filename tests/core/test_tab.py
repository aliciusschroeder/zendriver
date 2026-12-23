import asyncio
import base64
import gc
import pathlib
import urllib.parse
from collections.abc import Awaitable, Callable, Coroutine, Generator
from typing import Any

import pytest

import zendriver as zd
from tests.sample_data import sample_file
from zendriver.cdp.fetch import RequestStage
from zendriver.cdp.network import ResourceType
from zendriver.core.connection import ProtocolException


def make_node(
    node_id: int,
    node_name: str,
    *,
    children: list[zd.cdp.dom.Node] | None = None,
    content_document: zd.cdp.dom.Node | None = None,
    attributes: list[str] | None = None,
    parent_id: int | None = None,
) -> zd.cdp.dom.Node:
    return zd.cdp.dom.Node(
        node_id=zd.cdp.dom.NodeId(node_id),
        backend_node_id=zd.cdp.dom.BackendNodeId(node_id),
        node_type=9 if node_name == "#document" else 1,
        node_name=node_name,
        local_name="" if node_name == "#document" else node_name.lower(),
        node_value="",
        parent_id=zd.cdp.dom.NodeId(parent_id) if parent_id is not None else None,
        child_node_count=len(children) if children is not None else None,
        children=children,
        attributes=attributes,
        content_document=content_document,
    )


async def test_set_user_agent_sets_navigator_values(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    await tab.set_user_agent(
        "Test user agent", accept_language="testLang", platform="TestPlatform"
    )

    navigator_user_agent = await tab.evaluate("navigator.userAgent")
    navigator_language = await tab.evaluate("navigator.language")
    navigator_platform = await tab.evaluate("navigator.platform")
    assert navigator_user_agent == "Test user agent"
    assert navigator_language == "testLang"
    assert navigator_platform == "TestPlatform"


async def test_set_user_agent_defaults_existing_user_agent(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    existing_user_agent = await tab.evaluate("navigator.userAgent")

    await tab.set_user_agent(accept_language="testLang")

    navigator_user_agent = await tab.evaluate("navigator.userAgent")
    navigator_language = await tab.evaluate("navigator.language")
    assert navigator_user_agent == existing_user_agent
    assert navigator_language == "testLang"


async def test_find_finds_element_by_text(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    result = await tab.find("Apples")

    assert result is not None
    assert result.tag == "li"
    assert result.text == "Apples"


async def test_find_times_out_if_element_not_found(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    with pytest.raises(asyncio.TimeoutError):
        await tab.find("Clothes", timeout=0.2)


async def test_select(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    result = await tab.select("li[aria-label^='Apples']")

    assert result is not None
    assert result.tag == "li"
    assert result.text == "Apples"


def make_search_recording_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[zd.Tab, list[tuple[str, str]], object]:
    # both searches match anything, so `calls` shows which one wait_for used
    calls: list[tuple[str, str]] = []
    match = object()

    async def query_selector(selector: str, *args: Any, **kwargs: Any) -> object:
        calls.append(("query_selector", selector))
        return match

    async def find_element_by_text(text: str, *args: Any, **kwargs: Any) -> object:
        calls.append(("find_element_by_text", text))
        return match

    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "query_selector", query_selector)
    monkeypatch.setattr(tab, "find_element_by_text", find_element_by_text)
    return tab, calls, match


async def test_call_with_text_searches_by_text(monkeypatch: pytest.MonkeyPatch) -> None:
    tab, calls, match = make_search_recording_tab(monkeypatch)

    by_keyword = await tab(text="Apples", timeout=1)
    by_position = await tab("Apples", timeout=1)

    assert calls == [("find_element_by_text", "Apples")] * 2
    assert by_keyword is match
    assert by_position is match


async def test_call_with_selector_queries_css(monkeypatch: pytest.MonkeyPatch) -> None:
    tab, calls, match = make_search_recording_tab(monkeypatch)

    result = await tab(selector="li", timeout=1)

    assert calls == [("query_selector", "li")]
    assert result is match


async def test_query_selector_reuses_cached_document(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")

    first = await tab.select("li[aria-label^='Apples']")
    document = tab._dom_doc

    assert first is not None
    assert document is not None

    second = await tab.select("#download_file")

    assert second is not None
    assert tab._dom_doc is document


async def test_query_selector_refreshes_cached_document_when_dom_changes(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    assert await tab.select("li") is not None

    await tab.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<div id=fresh>fresh</div>')"
    )
    fresh = await tab.select("#fresh")

    assert fresh is not None
    assert fresh.text_all == "fresh"


async def test_navigation_invalidates_cached_document(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    assert await tab.select("li") is not None
    assert tab._dom_doc is not None

    await tab.get(sample_file("groceries.html"))

    assert tab._dom_doc is None


async def test_query_selector_sees_mutations_to_existing_elements(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(
        "data:text/html,<div id='target' data-state='initial'>alpha</div>"
        "<ul id='list'><li>one</li></ul>"
    )

    target = await tab.select("#target")
    assert target is not None
    assert target.text == "alpha"
    assert target.attrs.get("data-state") == "initial"

    await tab.evaluate("document.getElementById('target').textContent = 'changed'")
    target = await tab.select("#target")
    assert target is not None
    assert target.text == "changed"

    await tab.evaluate(
        "document.getElementById('target').setAttribute('data-state', 'updated')"
    )
    target = await tab.select("#target")
    assert target is not None
    assert target.attrs.get("data-state") == "updated"

    await tab.evaluate(
        "document.getElementById('target').removeAttribute('data-state')"
    )
    target = await tab.select("#target")
    assert target is not None
    assert "data-state" not in target.attrs

    listing = await tab.select("#list")
    assert listing is not None
    assert len(listing.children) == 1

    await tab.evaluate(
        "const li = document.createElement('li'); li.textContent = 'two';"
        "document.getElementById('list').appendChild(li);"
    )
    listing = await tab.select("#list")
    assert listing is not None
    assert [child.text for child in listing.children] == ["one", "two"]

    await tab.evaluate(
        "document.getElementById('list').removeChild("
        "document.getElementById('list').lastElementChild)"
    )
    listing = await tab.select("#list")
    assert listing is not None
    assert [child.text for child in listing.children] == ["one"]

    # remove_handlers() must not drop the internal DOM invalidation handler
    tab.remove_handlers()
    await tab.evaluate("document.getElementById('target').textContent = 'after-clear'")
    target = await tab.select("#target")
    assert target is not None
    assert target.text == "after-clear"


async def test_query_selector_all_include_frames_queries_nested_iframe_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    top_match = make_node(
        3,
        "SPAN",
        attributes=["class", "match", "data-location", "top"],
        parent_id=2,
    )
    inner_match = make_node(
        9,
        "SPAN",
        attributes=["class", "match", "data-location", "inner"],
        parent_id=8,
    )
    inner_doc = make_node(
        8,
        "#document",
        children=[inner_match],
    )
    inner_iframe = make_node(
        7,
        "IFRAME",
        content_document=inner_doc,
        parent_id=5,
    )
    outer_match = make_node(
        6,
        "SPAN",
        attributes=["class", "match", "data-location", "outer"],
        parent_id=5,
    )
    outer_doc = make_node(
        5,
        "#document",
        children=[outer_match, inner_iframe],
    )
    outer_iframe = make_node(
        4,
        "IFRAME",
        content_document=outer_doc,
        parent_id=2,
    )
    cross_origin_iframe = make_node(
        10,
        "IFRAME",
        content_document=None,
        parent_id=2,
    )
    body = make_node(
        2,
        "BODY",
        children=[top_match, outer_iframe, cross_origin_iframe],
        parent_id=1,
    )
    doc = make_node(1, "#document", children=[body])

    matches_by_document_id = {
        doc.node_id: [top_match.node_id],
        outer_doc.node_id: [outer_match.node_id],
        inner_doc.node_id: [inner_match.node_id],
    }
    queried_document_ids: list[zd.cdp.dom.NodeId] = []

    async def send(
        cdp_obj: Generator[dict[str, Any], dict[str, Any], Any],
        _is_update: bool = False,
    ) -> Any:
        command = next(cdp_obj)
        if command["method"] == "DOM.getDocument":
            return doc
        if command["method"] == "DOM.querySelectorAll":
            node_id = zd.cdp.dom.NodeId(command["params"]["nodeId"])
            queried_document_ids.append(node_id)
            return matches_by_document_id[node_id]
        raise AssertionError(f"Unexpected CDP command: {command['method']}")

    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "send", send)

    results = await tab.query_selector_all(".match", _include_frames=True)

    assert {result.attrs["data-location"] for result in results} == {
        "top",
        "outer",
        "inner",
    }
    assert set(queried_document_ids) == {
        doc.node_id,
        outer_doc.node_id,
        inner_doc.node_id,
    }


async def test_xpath(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    results = await tab.xpath('//li[@aria-label="Apples (42)"]')

    assert len(results) == 1
    result = results[0]

    assert result is not None
    assert result.tag == "li"
    assert result.text == "Apples"


async def test_xpath_no_results(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    results = await tab.xpath('//li[@aria-label="Nonexistent Item"]', timeout=0.5)

    assert len(results) == 0


async def test_add_handler_type_event(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    async def request_handler_1(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    async def request_handler_2(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    assert len(tab.handlers) == 0

    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler_1)

    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler_2)

    assert len(tab.handlers) == 1
    assert len(tab.handlers[zd.cdp.network.RequestWillBeSent]) == 2
    assert tab.handlers[zd.cdp.network.RequestWillBeSent] == [
        request_handler_1,
        request_handler_2,
    ]


async def test_add_handler_module_event(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    async def request_handler(event: Any) -> None:
        pass

    assert len(tab.handlers) == 0

    tab.add_handler(zd.cdp.network, request_handler)

    assert set(tab.handlers) == set(zd.cdp.util.get_event_classes(zd.cdp.network))
    assert zd.cdp.network.RequestWillBeSent in tab.handlers
    assert zd.cdp.network.ResourceType not in tab.handlers


async def test_add_handler_module_event_receives_events(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    received: list[Any] = []

    async def page_handler(event: Any) -> None:
        received.append(event)

    tab.add_handler(zd.cdp.page, page_handler)
    await tab.reload()
    await tab.wait(1)

    assert any(isinstance(event, zd.cdp.page.LoadEventFired) for event in received)


async def test_sync_handlers_are_each_called(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    first_called = asyncio.Event()
    second_called = asyncio.Event()
    loop = asyncio.get_running_loop()

    def first_handler(event: zd.cdp.page.LoadEventFired) -> None:
        loop.call_soon_threadsafe(first_called.set)

    def second_handler(event: zd.cdp.page.LoadEventFired) -> None:
        loop.call_soon_threadsafe(second_called.set)

    tab.add_handler(zd.cdp.page.LoadEventFired, first_handler)
    tab.add_handler(zd.cdp.page.LoadEventFired, second_handler)
    await tab.reload()

    await asyncio.wait_for(asyncio.gather(first_called.wait(), second_called.wait()), 5)


async def test_remove_handlers(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    async def request_handler(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler)
    assert len(tab.handlers) == 1

    tab.remove_handlers()
    assert len(tab.handlers) == 0


async def test_handler_raising_type_error_is_called_once(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    calls: list[tuple[Any, ...]] = []
    called = asyncio.Event()

    async def handler(*args: Any) -> None:
        calls.append(args)
        called.set()
        raise TypeError("raised by the handler itself")

    tab.add_handler(zd.cdp.page.LoadEventFired, handler)
    await tab.reload()
    await asyncio.wait_for(called.wait(), 5)
    await tab.wait(0.5)

    assert len(calls) == 1
    assert calls[0][1] is tab


async def test_handler_without_connection_argument_receives_event(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    received: list[Any] = []
    called = asyncio.Event()

    async def handler(event: zd.cdp.page.LoadEventFired) -> None:
        received.append(event)
        called.set()

    tab.add_handler(zd.cdp.page.LoadEventFired, handler)
    await tab.reload()
    await asyncio.wait_for(called.wait(), 5)

    assert isinstance(received[0], zd.cdp.page.LoadEventFired)


async def test_remove_handlers_for_event_without_handlers(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    tab.remove_handlers(zd.cdp.network.RequestWillBeSent)

    assert len(tab.handlers) == 0


async def test_remove_handlers_specific_event(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    async def request_handler(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler)
    assert len(tab.handlers) == 1

    tab.remove_handlers(
        zd.cdp.network.RequestWillBeSent,
    )
    assert len(tab.handlers) == 0


async def test_remove_specific_handler(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    async def request_handler_1(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    async def request_handler_2(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler_1)
    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler_2)
    assert len(tab.handlers) == 1
    assert len(tab.handlers[zd.cdp.network.RequestWillBeSent]) == 2

    tab.remove_handlers(zd.cdp.network.RequestWillBeSent, request_handler_1)
    assert len(tab.handlers) == 1
    assert len(tab.handlers[zd.cdp.network.RequestWillBeSent]) == 1


async def test_remove_handlers_without_event(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    async def request_handler(event: zd.cdp.network.RequestWillBeSent) -> None:
        pass

    tab.add_handler(zd.cdp.network.RequestWillBeSent, request_handler)
    assert len(tab.handlers) == 1

    with pytest.raises(ValueError) as e:
        tab.remove_handlers(handler=request_handler)
        assert str(e) == "if handler is provided, event_type should be provided as well"


async def test_wait_for_ready_state(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))

    await tab.wait_for_ready_state("complete")

    ready_state = await tab.evaluate("document.readyState")
    assert ready_state == "complete"


async def test_wait_for_ready_state_times_out_when_evaluate_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def evaluate(*args: Any, **kwargs: Any) -> None:
        # simulate a CDP response that never arrives
        await asyncio.Event().wait()

    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "evaluate", evaluate)

    # the outer wait_for is only a safety net so the test can't hang; its
    # TimeoutError has no message, so `match` tells the two apart
    with pytest.raises(asyncio.TimeoutError, match="until complete"):
        await asyncio.wait_for(tab.wait_for_ready_state("complete", timeout=1), 5)


def make_ready_state_tab(
    monkeypatch: pytest.MonkeyPatch, *states: str
) -> tuple[zd.Tab, list[str]]:
    """Tab whose evaluate() returns the given readyStates, repeating the last."""
    seen: list[str] = []

    async def evaluate(expression: str, *args: Any, **kwargs: Any) -> str:
        assert expression == "document.readyState"
        state = states[min(len(seen), len(states) - 1)]
        seen.append(state)
        return state

    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "evaluate", evaluate)
    return tab, seen


@pytest.mark.parametrize(
    "until, current",
    [
        ("interactive", "complete"),
        ("loading", "interactive"),
        ("loading", "complete"),
    ],
)
async def test_wait_for_ready_state_accepts_later_state(
    monkeypatch: pytest.MonkeyPatch, until: Any, current: str
) -> None:
    tab, seen = make_ready_state_tab(monkeypatch, current)

    # the outer wait_for is only a safety net; the inner timeout would raise
    # a TimeoutError with a message
    assert await asyncio.wait_for(tab.wait_for_ready_state(until, timeout=2), 5) is True
    assert seen == [current]


async def test_wait_for_ready_state_default_on_complete_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tab, seen = make_ready_state_tab(monkeypatch, "complete")

    assert await asyncio.wait_for(tab.wait_for_ready_state(timeout=2), 5) is True
    assert seen == ["complete"]


async def test_wait_for_ready_state_waits_for_earlier_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tab, seen = make_ready_state_tab(monkeypatch, "loading", "loading", "interactive")
    assert await asyncio.wait_for(tab.wait_for_ready_state(timeout=2), 5) is True
    assert seen == ["loading", "loading", "interactive"]

    tab, _ = make_ready_state_tab(monkeypatch, "loading", "interactive")
    with pytest.raises(asyncio.TimeoutError, match="until complete"):
        await asyncio.wait_for(tab.wait_for_ready_state("complete", timeout=1), 5)


async def _never_answered(*args: Any, **kwargs: Any) -> None:
    # a CDP response that never arrives, e.g. while the page shows an alert()
    await asyncio.Event().wait()


async def _no_op(*args: Any, **kwargs: Any) -> None:
    return None


@pytest.mark.parametrize(
    "call, match",
    [
        (lambda tab: tab.select("#x", timeout=1), "selector: '#x'"),
        (
            lambda tab: tab.select("#x", timeout=1, include_frames=True),
            "selector: '#x'",
        ),
        (lambda tab: tab.find("x", timeout=1), "text: 'x'"),
        (lambda tab: tab.find_all("x", timeout=1), "any element with text: 'x'"),
        (lambda tab: tab.select_all("#x", timeout=1), "any element with selector"),
        (lambda tab: tab.wait_for(selector="#x", timeout=1), "time ran out"),
        (lambda tab: tab.wait_for(text="x", timeout=1), "time ran out"),
        (lambda tab: tab(selector="#x", timeout=1), "time ran out"),
    ],
    ids=[
        "select",
        "select_include_frames",
        "find",
        "find_all",
        "select_all",
        "wait_for_selector",
        "wait_for_text",
        "call",
    ],
)
async def test_polling_methods_time_out_when_cdp_reply_never_arrives(
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[zd.Tab], Awaitable[Any]],
    match: str,
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "send", _never_answered)
    loop = asyncio.get_running_loop()
    start_time = loop.time()

    # the outer wait_for is only a safety net so the test can't hang; its
    # TimeoutError has no message, so `match` tells the two apart
    with pytest.raises(asyncio.TimeoutError, match=match):
        await asyncio.wait_for(call(tab), 5)

    # about the timeout of 1s, with a wide margin
    assert loop.time() - start_time < 2.5


@pytest.mark.parametrize("timeout", [1, 0, -1])
async def test_xpath_returns_empty_list_when_cdp_reply_never_arrives(
    monkeypatch: pytest.MonkeyPatch, timeout: float
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "send", _never_answered)
    loop = asyncio.get_running_loop()
    start_time = loop.time()

    # the outer wait_for is only a safety net so the test can't hang
    assert await asyncio.wait_for(tab.xpath("//x", timeout=timeout), 5) == []

    # about the timeout, with a wide margin
    assert loop.time() - start_time < max(timeout, 0) + 1.5


async def test_xpath_with_zero_timeout_makes_one_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    found = [object()]
    attempts = 0

    async def find_all(*args: Any, **kwargs: Any) -> list[object]:
        nonlocal attempts
        attempts += 1
        return found

    monkeypatch.setattr(tab, "send", _no_op)
    monkeypatch.setattr(tab, "find_all", find_all)

    assert await tab.xpath("//x", timeout=0) == found
    assert attempts == 1


async def test_xpath_sleeps_between_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    attempts = 0

    async def find_all(*args: Any, **kwargs: Any) -> list[object]:
        nonlocal attempts
        attempts += 1
        raise asyncio.TimeoutError()  # nothing found

    monkeypatch.setattr(tab, "send", _no_op)
    monkeypatch.setattr(tab, "find_all", find_all)

    assert await asyncio.wait_for(tab.xpath("//x", timeout=1), 5) == []
    # an attempt every half second, instead of spinning
    assert attempts <= 5


@pytest.mark.parametrize("method", ["select", "find", "wait_for"])
async def test_polling_methods_with_zero_timeout_make_one_attempt(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    element = object()

    async def lookup(*args: Any, **kwargs: Any) -> object:
        await asyncio.sleep(0.01)  # a CDP round trip
        return element

    monkeypatch.setattr(tab, "query_selector", lookup)
    monkeypatch.setattr(tab, "find_element_by_text", lookup)

    assert await getattr(tab, method)("x", timeout=0) is element


@pytest.mark.parametrize("method", ["select", "find", "wait_for"])
async def test_polling_methods_make_their_last_attempt_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "update_target", _no_op)
    loop = asyncio.get_running_loop()
    start_time = loop.time()
    element = object()

    async def lookup(*args: Any, **kwargs: Any) -> object | None:
        await asyncio.sleep(0.01)  # a CDP round trip
        # appears after the attempt at 0.5s, before the one at the deadline
        return element if loop.time() - start_time > 0.7 else None

    monkeypatch.setattr(tab, "query_selector", lookup)
    monkeypatch.setattr(tab, "find_element_by_text", lookup)

    assert await asyncio.wait_for(getattr(tab, method)("x", timeout=1), 5) is element


@pytest.mark.parametrize(
    "call, lookup",
    [
        (lambda tab: tab.select("#x", timeout=5), "query_selector"),
        (lambda tab: tab.select_all("#x", timeout=5), "query_selector_all"),
        (lambda tab: tab.find("x", timeout=5), "find_element_by_text"),
        (lambda tab: tab.find_all("x", timeout=5), "find_elements_by_text"),
        (lambda tab: tab.wait_for(selector="#x", timeout=5), "query_selector"),
        (lambda tab: tab.wait_for(text="x", timeout=5), "find_element_by_text"),
        (lambda tab: tab.xpath("//x", timeout=5), "find_all"),
    ],
    ids=[
        "select",
        "select_all",
        "find",
        "find_all",
        "wait_for_selector",
        "wait_for_text",
        "xpath",
    ],
)
@pytest.mark.parametrize("fails", [False, True], ids=["found", "failed"])
async def test_polling_methods_keep_a_cancel_that_arrives_with_the_answer(
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[zd.Tab], Coroutine[Any, Any, object]],
    lookup: str,
    fails: bool,
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    monkeypatch.setattr(tab, "send", _no_op)
    monkeypatch.setattr(tab, "disable_dom_agent", _no_op)
    attempt_started = asyncio.Event()
    answer: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    async def wait_for_answer(*args: Any, **kwargs: Any) -> Any:
        attempt_started.set()
        return await answer

    monkeypatch.setattr(tab, lookup, wait_for_answer)
    task = asyncio.create_task(call(tab))
    await asyncio.wait_for(attempt_started.wait(), 5)

    # the CDP answer arrives in the loop iteration in which the caller is
    # cancelled. before python 3.12, asyncio.wait_for then returned the
    # answer (or raised its exception) instead, and a cancelled scraping
    # loop went on
    if fails:
        answer.set_exception(ProtocolException("the attempt failed"))
    else:
        answer.set_result([object()])
    task.cancel()
    await asyncio.wait({task}, timeout=5)

    assert task.cancelled(), task.exception() or task.result()


async def test_polling_methods_retrieve_the_error_of_a_cancelled_attempt(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tab = zd.Tab.__new__(zd.Tab)
    attempt_started = asyncio.Event()

    async def fail_when_cancelled(*args: Any, **kwargs: Any) -> None:
        attempt_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ProtocolException("the cancelled attempt failed") from None

    monkeypatch.setattr(tab, "query_selector", fail_when_cancelled)
    task = asyncio.create_task(tab.select("#x", timeout=5))
    await asyncio.wait_for(attempt_started.wait(), 5)
    task.cancel()
    await asyncio.wait({task}, timeout=5)

    assert task.cancelled()
    # nobody awaits the cancelled attempt, so the bound has to retrieve its
    # error, or asyncio logs "Task exception was never retrieved" with it
    # when the attempt is garbage collected
    del task
    gc.collect()
    assert "the cancelled attempt failed" not in caplog.text


async def test_expect_request(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    async with tab.expect_request(sample_file("groceries.html")) as request_info:
        await tab.get(sample_file("groceries.html"))
        req = await asyncio.wait_for(request_info.value, timeout=3)
        assert type(req) is zd.cdp.network.RequestWillBeSent
        assert type(req.request) is zd.cdp.network.Request
        assert req.request.url == sample_file("groceries.html")
        assert req.request_id is not None

        response_body = await request_info.response_body
        assert response_body is not None
        assert type(response_body) is tuple


async def test_expect_response(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    async with tab.expect_response(sample_file("groceries.html")) as response_info:
        await tab.get(sample_file("groceries.html"))
        resp = await asyncio.wait_for(response_info.value, timeout=3)
        assert type(resp) is zd.cdp.network.ResponseReceived
        assert type(resp.response) is zd.cdp.network.Response
        assert resp.request_id is not None

        response_body = await response_info.response_body
        assert response_body is not None
        assert type(response_body) is tuple


async def test_expect_response_with_reload(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    async with tab.expect_response(sample_file("groceries.html")) as response_info:
        await tab.get(sample_file("groceries.html"))
        await tab.wait_for_ready_state("complete")
        await response_info.reset()
        await tab.reload()
        await tab.wait_for_ready_state("complete")
        resp = await asyncio.wait_for(response_info.value, timeout=3)
        assert type(resp) is zd.cdp.network.ResponseReceived
        assert type(resp.response) is zd.cdp.network.Response
        assert resp.request_id is not None

        response_body = await response_info.response_body
        assert response_body is not None
        assert type(response_body) is tuple


async def test_expect_download(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    async with tab.expect_download() as download_ex:
        await tab.get(sample_file("groceries.html"))
        await (await tab.select("#download_file")).click()
        download = await asyncio.wait_for(download_ex.value, timeout=3)
        assert type(download) is zd.cdp.browser.DownloadWillBegin
        assert download.url is not None


@pytest.mark.external
async def test_intercept(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    async with tab.intercept(
        "*/user-data.json",
        RequestStage.RESPONSE,
        ResourceType.XHR,
    ) as interception:
        await tab.get(sample_file("profile.html"))
        body, _ = await interception.response_body
        await interception.continue_request()

        assert body is not None
        # original_response = loads(body)
        # assert original_response["name"] == "Zendriver"


@pytest.mark.external
async def test_intercept_with_reload(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    async with tab.intercept(
        "*/user-data.json",
        RequestStage.RESPONSE,
        ResourceType.XHR,
    ) as interception:
        await tab.get(sample_file("profile.html"))
        await interception.response_body
        await interception.continue_request()

        await interception.reset()
        await tab.reload()
        body, _ = await interception.response_body
        await interception.continue_request()

        assert body is not None
        # original_response = loads(body)
        # assert original_response["name"] == "Zendriver"


@pytest.mark.external
async def test_handler_wont_reenable_without_params(browser: zd.Browser) -> None:
    # Test the custom enabled domains are not reenabled without params after handler is added
    tab = browser.main_tab
    assert tab is not None

    tab.add_handler(zd.cdp.fetch.RequestPaused, lambda _: None)
    # enable fetch with custom pattern
    await tab.send(
        zd.cdp.fetch.enable(
            [
                zd.cdp.fetch.RequestPattern(
                    url_pattern="*/user-data.json",
                    request_stage=RequestStage.RESPONSE,
                    resource_type=ResourceType.XHR,
                )
            ]
        )
    )
    assert zd.cdp.fetch in tab.manually_enabled_domains

    async with tab.expect_response(sample_file("profile.html")) as response_info:
        # This will hang if _register_handlers reenables fetch without params
        await tab.get(sample_file("profile.html"))
        assert zd.cdp.fetch not in tab.enabled_domains
        response_body = await response_info.response_body
        assert response_body is not None


async def test_manual_disable_send(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None
    tab.add_handler(zd.cdp.network, lambda _: None)
    # disable send will overwrite auto enabled domain from handler
    await tab.send(zd.cdp.network.disable())
    assert zd.cdp.network not in tab.manually_enabled_domains
    assert zd.cdp.network not in tab.enabled_domains


@pytest.mark.external
async def test_auto_enable_domain(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None
    tab.add_handler(zd.cdp.network, lambda _: None)
    # disable send will overwrite auto enabled domain from handler
    await tab.get(sample_file("profile.html"))
    assert zd.cdp.network not in tab.manually_enabled_domains
    assert zd.cdp.network in tab.enabled_domains


async def test_evaluate_complex_object_no_error(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("complex_object.html"))
    await tab.wait_for_ready_state("complete")

    result = await tab.evaluate(
        "document.querySelector('body:not(.no-js)')", return_by_value=False
    )
    assert result is not None

    # This is similar to the original failing case but more likely to trigger the error
    body_with_complex_refs = await tab.evaluate("document.body", return_by_value=False)
    assert body_with_complex_refs is not None


async def test_evaluate_return_by_value_complex_object(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("complex_object.html"))
    await tab.wait_for_ready_state("complete")

    expression = "document.querySelector('body:not(.no-js)')"

    # Fetching a complex object with return_by_value=True is unsupported because there is no
    # way to represent the object as a simple data structure.
    with pytest.raises(ProtocolException):
        _ = await tab.evaluate(expression, return_by_value=True)

    result_by_value_false = await tab.evaluate(expression, return_by_value=False)
    assert (
        result_by_value_false is not None
    )  # Should return the deep serialized value, not a tuple


async def test_evaluate_return_by_value_simple_json(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("simple_json.html"))
    await tab.wait_for_ready_state("complete")

    expression = "JSON.parse(document.querySelector('#obj').textContent)"

    result_by_value_true = await tab.evaluate(expression, return_by_value=True)
    assert result_by_value_true == {"a": "x", "b": 3.14159}

    result_by_value_false = await tab.evaluate(expression, return_by_value=False)
    assert result_by_value_false == [
        ["a", {"type": "string", "value": "x"}],
        ["b", {"type": "number", "value": 3.14159}],
    ]


async def test_evaluate_return_by_value_falsy(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("simple_json.html"))
    await tab.wait_for_ready_state("complete")

    expr_template = "JSON.parse(document.querySelector('%s').textContent)"

    assert await tab.evaluate(expr_template % "#zero") == 0
    assert await tab.evaluate(expr_template % "#empty_array") == []
    assert await tab.evaluate(expr_template % "#null") is None


@pytest.mark.parametrize(
    "expression",
    [
        "() => { window.called = true }",
        "window.assigned = () => { window.called = true }",
    ],
)
async def test_evaluate_does_not_call_function_without_args(
    browser: zd.Browser, expression: str
) -> None:
    tab = browser.main_tab
    assert tab is not None

    await tab.evaluate(expression)

    assert await tab.evaluate("window.called") is None


@pytest.mark.parametrize(
    "function, args, expected",
    [
        ("(a, b) => a + b.c", [1, {"c": 2}], 3),
        ("function (text) { return text }", ['it\'s "</script>"\n\u2028'], None),
        ("function named(...args) { return args }", [None, True, 1.5, []], None),
        ("() => 'no arguments'", [], "no arguments"),
    ],
)
async def test_evaluate_passes_arguments(
    browser: zd.Browser, function: str, args: list[Any], expected: Any
) -> None:
    tab = browser.main_tab
    assert tab is not None

    if expected is None:  # the function returns its arguments
        expected = args if len(args) > 1 else args[0]
    assert await tab.evaluate(function, args=args) == expected


async def test_evaluate_awaits_async_function(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    result = await tab.evaluate("async n => n + 1", await_promise=True, args=[1])

    assert result == 2


async def test_evaluate_raises_error_of_function(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    with pytest.raises(ProtocolException, match="boom"):
        await tab.evaluate("() => { throw new Error('boom') }", args=[])


def html_url(html: str) -> str:
    return "data:text/html," + urllib.parse.quote(html)


async def test_add_init_script_runs_before_the_page(browser: zd.Browser) -> None:
    url = html_url("<script>window.seen = window.early</script>")
    tab = await browser.get("about:blank", new_tab=True)

    identifier = await tab.add_init_script("window.early = 'init script'")

    assert await tab.evaluate("window.early") is None
    await tab.get(url)
    assert await tab.wait_for_function("window.seen") == "init script"

    await tab.evaluate("window.stale = true")
    await tab.reload()
    await tab.wait_for_function("!window.stale && document.readyState === 'complete'")
    assert await tab.evaluate("window.seen") == "init script"

    await tab.send(zd.cdp.page.remove_script_to_evaluate_on_new_document(identifier))
    await tab.evaluate("window.stale = true")
    await tab.reload()
    await tab.wait_for_function("!window.stale && document.readyState === 'complete'")
    assert await tab.evaluate("window.seen") is None


@pytest.mark.parametrize(
    "expression, args, expected",
    [
        ("window.ready && 'expression'", (), "expression"),
        ("() => window.ready && 'function'", (), "function"),
        ("async () => window.ready && 'async function'", (), "async function"),
        ("function (n) { return window.ready && n + 1 }", (1,), 2),
        ("(a, b) => window.ready && [a, b];", ("x", {"y": 1}), ["x", {"y": 1}]),
        # truthy in javascript, but not in python
        ("window.ready && []", (), []),
        # the names used by the implementation are not visible to the expression
        ("window.ready && value", (), "global value"),
    ],
)
async def test_wait_for_function_returns_truthy_value(
    browser: zd.Browser, expression: str, args: tuple[Any, ...], expected: Any
) -> None:
    tab = browser.main_tab
    assert tab is not None
    await tab.evaluate(
        "window.value = 'global value'; setTimeout(() => { window.ready = true }, 300)"
    )

    assert await tab.wait_for_function(expression, 5, args=args) == expected


async def test_wait_for_function_times_out(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    with pytest.raises(asyncio.TimeoutError, match="window.never"):
        await tab.wait_for_function("window.never", timeout=0.3)
    # a promise which never resolves is cut off as well
    with pytest.raises(asyncio.TimeoutError, match="Promise"):
        await tab.wait_for_function("new Promise(() => {})", timeout=0.3)


async def test_wait_for_function_raises_error_of_script(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    with pytest.raises(ProtocolException, match="boom"):
        await tab.wait_for_function("() => { throw new Error('boom') }")


async def test_wait_for_function_keeps_waiting_across_navigation(
    browser: zd.Browser,
) -> None:
    tab = browser.main_tab
    assert tab is not None
    await tab.get("about:blank")

    # the promise is still pending on the old page when it navigates away
    waiting = asyncio.create_task(
        tab.wait_for_function(
            "window.arrived || new Promise(resolve => setTimeout(resolve, 5000))"
        )
    )
    await asyncio.sleep(0.3)
    assert not waiting.done()
    await tab.send(
        zd.cdp.page.navigate(html_url("<script>window.arrived = 'yes'</script>"))
    )

    assert await asyncio.wait_for(waiting, 4) == "yes"


async def test_wait_for_function_raises_when_tab_is_closed(browser: zd.Browser) -> None:
    tab = await browser.get("about:blank", new_tab=True)

    waiting = asyncio.create_task(tab.wait_for_function("window.never", timeout=30))
    await asyncio.sleep(0.3)
    await tab.close()

    with pytest.raises(ProtocolException):
        await asyncio.wait_for(waiting, 5)


HIDDEN_COPIES = """
<input name="date" value="display" style="display: none">
<div style="display: none"><input name="date" value="parent"></div>
<input name="date" value="visibility" style="visibility: hidden">
<div style="width: 0; height: 0; overflow: hidden"><input name="date" value="size"
    style="width: 0; height: 0; padding: 0; border: 0"></div>
"""


async def test_select_visible_skips_hidden_elements(browser: zd.Browser) -> None:
    tab = await browser.get(
        html_url(
            HIDDEN_COPIES
            + '<input name="date" value="first"><input name="date" value="second">'
            # below the visible part of the page
            + '<input name="date" value="third" style="margin-top: 5000px">'
        )
    )
    await tab.wait_for_ready_state("complete")

    assert (await tab.select("[name=date]")).value == "display"
    assert (await tab.select("[name=date]", visible=True)).value == "first"
    assert [
        item.value for item in await tab.select_all("[name=date]", visible=True)
    ] == ["first", "second", "third"]
    assert [
        await item.is_visible() for item in await tab.select_all("[name=date]")
    ] == [False, False, False, False, True, True, True]


async def test_select_visible_waits_for_element_to_be_shown(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(html_url(HIDDEN_COPIES))
    await tab.wait_for_ready_state("complete")

    with pytest.raises(asyncio.TimeoutError, match="visible element"):
        await tab.select("[name=date]", timeout=0.3, visible=True)
    with pytest.raises(asyncio.TimeoutError, match="visible element"):
        await tab.select_all("[name=date]", timeout=0.3, visible=True)

    await tab.evaluate(
        """setTimeout(() => {
            document.querySelector("[value=visibility]").style.visibility = "visible"
        }, 600)"""
    )
    assert (await tab.select("[name=date]", visible=True)).value == "visibility"


async def test_select_visible_searches_frames(browser: zd.Browser) -> None:
    tab = await browser.get(
        html_url(
            """<iframe style="display: none" srcdoc="<p>hidden frame</p>"></iframe>
            <iframe srcdoc="<p hidden>hidden</p><p>visible</p>"></iframe>"""
        )
    )
    await tab.wait_for_ready_state("complete")

    item = await tab.select("p", include_frames=True, visible=True)

    assert item.text == "visible"


async def test_is_visible_considers_iframes(browser: zd.Browser) -> None:
    tab = await browser.get(
        html_url(
            """<iframe style="visibility: hidden" srcdoc="<p>hidden</p>"></iframe>
            <iframe style="visibility: hidden" sandbox srcdoc="<p>other origin</p>"></iframe>
            <iframe style="visibility: hidden" srcdoc="<iframe srcdoc='<p>nested</p>'></iframe>"></iframe>
            <iframe srcdoc="<p>visible</p>"></iframe>"""
        )
    )
    await tab.wait_for_ready_state("complete")

    items = await tab.select_all("p", include_frames=True)
    assert len(items) >= 3
    visible = await tab.select_all("p", include_frames=True, visible=True)

    assert [item.text for item in visible] == ["visible"]
    assert [item.text for item in items if await item.is_visible()] == ["visible"]


async def test_select_visible_of_many_elements(browser: zd.Browser) -> None:
    tab = await browser.get(html_url("<ul></ul>"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate(
        "document.querySelector('ul').innerHTML = '<li hidden>x</li><li>x</li>'.repeat(2000)"
    )

    assert len(await tab.select_all("li", timeout=5, visible=True)) == 2000


async def test_wait_for_function_does_not_call_function_of_page(
    browser: zd.Browser,
) -> None:
    tab = browser.main_tab
    assert tab is not None
    await tab.evaluate(
        "window.calls = 0; window.library = function () { window.calls++ }; 1"
    )

    await tab.wait_for_function("window.library", timeout=1)
    assert await tab.evaluate("window.calls") == 0

    with pytest.raises(asyncio.TimeoutError):
        await tab.wait_for_function("window.library", timeout=0, args=[])
    assert await tab.evaluate("window.calls") == 1


async def test_reading_page_state_is_no_user_gesture(browser: zd.Browser) -> None:
    tab = await browser.get(html_url("<p>page</p>"))

    await tab.wait_for_ready_state("complete")
    await tab.is_scrolled_to_bottom()
    await tab.set_user_agent(accept_language="en")
    assert await (await tab.select("p")).get_position(abs=True)

    assert not await tab.evaluate(
        "navigator.userActivation.hasBeenActive", user_gesture=False
    )


async def test_evaluate_user_gesture(browser: zd.Browser) -> None:
    activated = "navigator.userActivation.hasBeenActive"
    tab = await browser.get(html_url("<p>page</p>"))
    await tab.wait_for_function("document.readyState === 'complete'")

    assert await tab.evaluate(activated, user_gesture=False) is False
    assert await tab.evaluate(activated) is True


# records what a page can notice of zendriver, without any help of zendriver
OBSERVING_PAGE = """
<p id="hidden" style="display: none">hidden</p><p id="shown">shown</p>
<script>
    const activations = [], calls = []
    setInterval(() => activations.push(navigator.userActivation.hasBeenActive), 50)
    function observe(owner, name) {
        const original = owner[name]
        owner[name] = function (...args) {
            calls.push(name)
            return original.apply(this, args)
        }
    }
    observe(Element.prototype, "checkVisibility")
    observe(Element.prototype, "getBoundingClientRect")
    observe(window, "getComputedStyle")
</script>
"""


async def test_page_does_not_notice_waiting_and_visibility_checks(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(html_url(OBSERVING_PAGE))

    await tab.wait_for_function("activations.length > 5")
    with pytest.raises(asyncio.TimeoutError):
        await tab.select("#hidden", timeout=0.5, visible=True)
    assert await (await tab.select("#shown", visible=True)).is_visible()
    await tab.wait_for_function("n => activations.length > n", args=[6])

    # evaluate() counts as a user gesture itself, so this reads what was recorded before
    activated, calls = "activations.some(Boolean)", "calls"
    assert await tab.wait_for_function(f"[{activated}, {calls}]") == [False, []]


async def test_evaluate_stress_test_complex_objects(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("complex_object.html"))
    await tab.wait_for_ready_state("complete")

    # Test various DOM queries that could trigger reference chain issues
    # Each test case is a tuple of (expression, return_by_value, expected_type_or_validator)
    test_cases = [
        ("document.querySelector('body:not(.no-js)')", False, lambda x: x is not None),
        ("document.documentElement", False, lambda x: x is not None),
        ("document.querySelector('*')", False, lambda x: x is not None),
        ("document.body.parentElement", False, lambda x: x is not None),
        ("document.getElementById('content')", False, lambda x: x is not None),
        (
            "document.body.complexStructure ? 'has complex structure' : 'no structure'",
            True,
            str,
        ),
        ("document.readyState", True, str),
        ("navigator.userAgent", True, str),
        ("window.location.href", True, str),
        ("document.title", True, str),
    ]

    for expression, return_by_value, validator in test_cases:
        result = await tab.evaluate(expression, return_by_value=return_by_value)
        # Verify the result is usable and matches expected type/validation
        if callable(validator):
            assert validator(
                result
            ), f"Result validation failed for '{expression}': {result}"
        elif isinstance(validator, type):
            assert isinstance(
                result, validator
            ), f"Expected {validator} for '{expression}', got {type(result)}: {result}"
        else:
            raise ValueError("Validator must be a type or callable")


async def test_awaiting_new_tab_does_not_raise(browser: zd.Browser) -> None:
    """Awaiting a tab nothing was sent to yet used to raise ValueError (#186)."""
    tab = await browser.get(sample_file("groceries.html"), new_tab=True)

    await tab

    assert await tab.evaluate("1 + 1") == 2


async def test_awaiting_tab_and_element_returns_them(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    button = await tab.select("#download_file")

    assert await tab is tab
    assert await button is button


async def test_element_apply_raises_on_javascript_error(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    button = await tab.select("#download_file")

    with pytest.raises(ProtocolException):
        await button.apply("(e) => { throw new Error('apply failed') }")


async def test_element_call_escapes_method_name(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    button = await tab.select("#download_file")

    await button("focus")
    assert await tab.evaluate("document.activeElement.id") == "download_file"

    with pytest.raises(ProtocolException):
        await button("x'] || (window.injected = true) || e['blur")
    assert await tab.evaluate("window.injected") is None


async def test_clear_input_clears_textarea(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<textarea id=\"notes\">hello</textarea>')"
    )
    textarea = await tab.select("#notes")

    await textarea.clear_input()

    assert await textarea.apply("(e) => e.value") == ""


async def test_element_value_returns_value_attribute(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<input id=\"city\" value=\"Boston\">')"
    )
    city = await tab.select("#city")

    assert city.value == "Boston"


async def test_element_get_value_returns_typed_text(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<input id=\"city\">')"
    )
    city = await tab.select("#city")

    await city.send_keys("Denver")

    assert await city.get_value() == "Denver"


async def test_clear_input_by_deleting_clears_textarea(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<textarea id=\"notes\">hi</textarea>')"
    )
    textarea = await tab.select("#notes")

    await textarea.clear_input_by_deleting()

    assert await textarea.apply("(e) => e.value") == ""


async def test_response_to_cancelled_command_does_not_stop_listener(
    browser: zd.Browser,
) -> None:
    """A response arriving after its command was cancelled used to crash the listener (#89)."""
    tab = await browser.get(sample_file("groceries.html"))

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            tab.evaluate(
                "new Promise((r) => setTimeout(() => r(1), 500))", await_promise=True
            ),
            0.1,
        )
    # resolves after the cancelled command's response has been received
    assert (
        await asyncio.wait_for(
            tab.evaluate(
                "new Promise((r) => setTimeout(() => r(2), 1000))", await_promise=True
            ),
            5,
        )
        == 2
    )

    assert tab.listener is not None and tab.listener.running
    assert await tab.evaluate("1 + 1") == 2


async def test_events_are_not_retained(browser: zd.Browser) -> None:
    """Every received event used to be kept in memory for the connection's lifetime (#198)."""
    tab = await browser.get(sample_file("groceries.html"))
    tab.add_handler(zd.cdp.page.LoadEventFired, lambda _: None)
    await tab.reload()
    await tab.evaluate("1 + 1")

    assert tab.mapper == {}


async def test_set_download_path_creates_directory(
    browser: zd.Browser, tmp_path: pathlib.Path
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    download_path = tmp_path / "nested" / "downloads"

    await tab.set_download_path(download_path)

    assert download_path.is_dir()


async def test_is_scrolled_to_bottom(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate("document.body.style.height = '5000px'")

    assert not await tab.is_scrolled_to_bottom()

    await tab.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")

    assert await tab.is_scrolled_to_bottom()


async def test_shadow_children_includes_closed_shadow_root(
    browser: zd.Browser,
) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate(
        """
        const root = document.querySelector("h1").attachShadow({ mode: "closed" });
        root.innerHTML = "<button id='shadow-button'>Shadow</button>";
        """
    )

    heading = await tab.select("h1")

    assert [child.tag for child in heading.shadow_children] == ["button"]
    assert heading.shadow_children[0].attrs["id"] == "shadow-button"


async def test_get_position_abs_includes_scroll_offset(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate("document.body.style.height = '5000px'")
    button = await tab.select("#download_file")

    await tab.evaluate("window.scrollTo(0, 100)")
    position = await button.get_position(abs=True)

    assert position is not None
    assert position.abs_y == position.top + 100 + position.height / 2


async def test_element_get_only_returns_html_attributes(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    button = await tab.select("#download_file")

    assert button.get("id") == "download_file"
    assert button.get("missing") is None
    assert button.get("items") is None


async def test_element_get_returns_empty_attribute_value(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    await tab.wait_for_ready_state("complete")
    await tab.evaluate("document.querySelector('#download_file').disabled = true")
    button = await tab.select("#download_file")

    assert button.get("disabled") == ""


async def test_get_timeout_raises(browser: zd.Browser) -> None:
    tab = await browser.get("about:blank", new_tab=True)
    with pytest.raises(asyncio.TimeoutError):
        await tab.get(sample_file("groceries.html"), timeout=0)
    with pytest.raises(asyncio.TimeoutError):
        await browser.get(sample_file("groceries.html"), new_tab=True, timeout=0)


async def test_send_raises_error_data(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None
    await tab.send(zd.cdp.web_authn.enable())
    authenticator_id = await tab.send(
        zd.cdp.web_authn.add_virtual_authenticator(
            zd.cdp.web_authn.VirtualAuthenticatorOptions(
                protocol=zd.cdp.web_authn.AuthenticatorProtocol.CTAP2,
                transport=zd.cdp.web_authn.AuthenticatorTransport.INTERNAL,
                has_resident_key=True,
            )
        )
    )
    credential = zd.cdp.web_authn.Credential(
        credential_id="AAAA",
        is_resident_credential=True,
        private_key="not base64!",
        sign_count=0,
        rp_id="example.com",
        user_handle="AAAA",
    )

    with pytest.raises(ProtocolException, match="invalid base64"):
        await tab.send(zd.cdp.web_authn.add_credential(authenticator_id, credential))


async def test_send_raises_result_parse_error(browser: zd.Browser) -> None:
    tab = browser.main_tab
    assert tab is not None

    def get_missing_field() -> Generator[dict[str, Any], dict[str, Any], Any]:
        result = yield {"method": "Browser.getVersion", "params": {}}
        return result["missing"]

    with pytest.raises(ProtocolException, match="could not parse") as exc_info:
        await tab.send(get_missing_field(), timeout=5)
    assert isinstance(exc_info.value.__cause__, KeyError)


@pytest.mark.parametrize("target", ["tab", "full page", "element"])
async def test_screenshots_do_not_hang_in_a_background_tab(
    browser: zd.Browser, target: str
) -> None:
    assert browser.connection is not None
    for _ in range(3):
        # a tab which was never shown
        target_id = await browser.connection.send(
            zd.cdp.target.create_target(sample_file("groceries.html"), background=True)
        )
        await browser.update_targets()
        tab = next(t for t in browser.tabs if t.target_id == target_id)
        element = await tab.select("li")

        if target == "element":
            screenshot = element.screenshot_b64("png")
        else:
            screenshot = tab.screenshot_b64("png", full_page=target == "full page")
        data = await asyncio.wait_for(screenshot, 10)

        assert base64.b64decode(data).startswith(b"\x89PNG")
        await tab.close()


async def test_screenshot_is_requested_once_if_answered_in_time(
    browser: zd.Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zendriver.core.tab.SCREENSHOT_REPEAT_DELAYS", (10,))
    tab = await browser.get(sample_file("groceries.html"))
    await tab.bring_to_front()
    methods: list[str] = []
    send_transaction = tab._send_transaction

    async def record(tx: Any) -> None:
        methods.append(tx.method)
        await send_transaction(tx)

    monkeypatch.setattr(tab, "_send_transaction", record)

    await tab.screenshot_b64()

    assert methods.count("Page.captureScreenshot") == 1


async def test_screenshot_raises_the_error_of_the_browser(browser: zd.Browser) -> None:
    tab = await browser.get(sample_file("groceries.html"))
    element = await tab.select("li")

    with pytest.raises(ProtocolException, match="Page.captureScreenshot"):
        await element.screenshot_b64("no-such-format")
