import asyncio

import pytest

import zendriver as zd


async def get_frames(tab: zd.Tab, count: int) -> list[zd.Tab]:
    frames: list[zd.Tab] = []
    for _ in range(50):
        frames = await tab.get_frames()
        if len(frames) >= count:
            return frames
        await asyncio.sleep(0.1)
    raise AssertionError(f"expected {count} frames, found {len(frames)}")


async def test_tab_uses_session_on_browser_websocket(browser: zd.Browser) -> None:
    tab = await browser.get("about:blank")

    assert await tab.evaluate("1 + 1") == 2
    assert tab.session_id is not None
    assert browser.connection is not None
    assert tab.websocket is browser.connection.websocket


async def test_tab_session_is_detached_when_tab_closes(browser: zd.Browser) -> None:
    tab = await browser.get("about:blank", new_tab=True)
    await tab.evaluate("1 + 1")

    await tab.close()
    for _ in range(50):
        if tab.closed:
            break
        await asyncio.sleep(0.1)

    assert tab.closed
    assert tab.session_id is None


async def test_get_frames_returns_nested_cross_site_frames(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)

    frames = await get_frames(tab, 2)
    child = next(frame for frame in frames if (frame.url or "").endswith("/child"))
    grandchild = next(
        frame for frame in frames if (frame.url or "").endswith("/grandchild")
    )
    await child.select("#child")
    await grandchild.select("#grandchild")

    assert (
        await child.evaluate("document.getElementById('child').innerText")
        == "hello from iframe"
    )
    assert (
        await grandchild.evaluate("document.getElementById('grandchild').innerText")
        == "hello from nested iframe"
    )


async def test_targets_of_frames_removed_by_navigation_are_dropped(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)
    old_frames = await get_frames(tab, 2)

    old_target_ids = {frame.target_id for frame in old_frames}
    await tab.get(f"{cross_site_iframe_url}?navigated")

    new_frames: list[zd.Tab] = []
    target_ids: set[str | None] = set()
    for _ in range(50):
        new_frames = await tab.get_frames()
        target_ids = {target.target_id for target in browser.targets}
        if len(new_frames) >= 2 and not old_target_ids & target_ids:
            break
        await asyncio.sleep(0.1)

    assert not old_target_ids & target_ids
    assert len(new_frames) == 2
    assert {frame.target_id for frame in new_frames} <= target_ids


async def get_announced_frames(browser: zd.Browser, count: int) -> list[zd.Tab]:
    """the iframe targets known from target events alone, without update_targets()"""
    frames: list[zd.Tab] = []
    for _ in range(500):
        frames = [
            target
            for target in browser.targets
            if isinstance(target, zd.Tab) and target.type_ == "iframe" and target.url
        ]
        if len(frames) >= count:
            return frames
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {count} frames, found {len(frames)}")


async def test_targets_of_never_listed_nested_frames_are_dropped_on_navigation(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    if not browser.config.headless:
        pytest.skip("frames are only attached automatically in headless mode")
    tab = await browser.get(cross_site_iframe_url)
    # Target.getTargets has not listed the frames yet: chrome reports the detach of
    # the child only, and never the destruction of the grandchild
    old_frames = await get_announced_frames(browser, 2)
    old_target_ids = {frame.target_id for frame in old_frames}
    assert len(old_target_ids) == 2

    await tab.get(f"{cross_site_iframe_url}?navigated")

    new_frames: list[zd.Tab] = []
    target_ids: set[str | None] = set()
    for _ in range(50):
        new_frames = await tab.get_frames()
        target_ids = {target.target_id for target in browser.targets}
        if len(new_frames) >= 2 and not old_target_ids & target_ids:
            break
        await asyncio.sleep(0.1)

    assert not old_target_ids & {t.target_id for t in await browser._get_targets()}
    assert not old_target_ids & target_ids
    assert not old_target_ids & browser._unlisted_target_ids
    assert len(new_frames) == 2


async def test_target_of_nested_frame_is_kept_when_parent_frame_is_detached(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)
    frames = await get_announced_frames(browser, 2)
    child = next(frame for frame in frames if (frame.url or "").endswith("/child"))
    grandchild = next(
        frame for frame in frames if (frame.url or "").endswith("/grandchild")
    )

    # detaching from a frame ends the session of the frame inside it as well, but
    # both targets live on
    await child.aclose()
    await asyncio.sleep(0.2)

    assert child in browser.targets
    assert grandchild in browser.targets
    assert {frame.target_id for frame in await tab.get_frames()} == {
        child.target_id,
        grandchild.target_id,
    }
    assert (
        await grandchild.evaluate("document.getElementById('grandchild').innerText")
        == "hello from nested iframe"
    )


async def test_select_with_include_frames_clicks_element_in_cross_site_frame(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)

    button = await tab.select("#button", include_frames=True)
    await button.mouse_click()

    for _ in range(50):
        text = await button.tab.evaluate("document.getElementById('button').innerText")
        if text == "clicked":
            break
        await asyncio.sleep(0.1)
    assert text == "clicked"


async def test_select_all_with_include_frames_searches_nested_cross_site_frames(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)
    await tab.select("#grandchild", include_frames=True)

    paragraphs = await tab.select_all("p", include_frames=True)

    assert sorted(str(p.get("id")) for p in paragraphs) == ["child", "grandchild"]


async def test_is_visible_considers_cross_site_iframe(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)
    grandchild = await tab.select("#grandchild", include_frames=True, visible=True)
    assert await grandchild.is_visible()

    await tab.evaluate(
        "document.getElementById('child-frame').style.visibility = 'hidden'"
    )

    assert not await grandchild.is_visible()
    with pytest.raises(asyncio.TimeoutError):
        await tab.select("#child", timeout=0.5, include_frames=True, visible=True)


async def test_find_with_include_frames_searches_cross_site_frames(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)

    paragraph = await tab.find("hello from nested iframe", include_frames=True)

    assert paragraph.get("id") == "grandchild"
    assert paragraph.tab.type_ == "iframe"


async def test_element_get_frame_returns_frame_of_cross_site_iframe(
    browser: zd.Browser, cross_site_iframe_url: str
) -> None:
    tab = await browser.get(cross_site_iframe_url)
    iframe = await tab.select("#child-frame")

    frame = None
    for _ in range(50):
        frame = await iframe.get_frame()
        if frame is not None:
            break
        await asyncio.sleep(0.1)

    assert frame is not None
    await frame.select("#child")
    assert (
        await frame.evaluate("document.getElementById('child').innerText")
        == "hello from iframe"
    )
