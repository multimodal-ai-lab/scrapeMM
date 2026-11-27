import asyncio
from unittest.mock import MagicMock, patch

import pytest
from playwright._impl._errors import TargetClosedError
from playwright.async_api import Error as PlaywrightError

from scrapemm.server.integrations.headed_browser import HeadedBrowser
from scrapemm.server.integrations.perma_cc import PermaCC


pytestmark = pytest.mark.server

@pytest.fixture(autouse=True)
def reset_headed_browser():
    HeadedBrowser._browser = None
    HeadedBrowser._generation = 0
    HeadedBrowser._lock = asyncio.Lock()
    yield
    if HeadedBrowser._browser:
        try:
            HeadedBrowser._browser.quit()
        except Exception:
            pass
    HeadedBrowser._browser = None
    HeadedBrowser._generation = 0


def make_mock_browser(stopped: bool = False):
    browser = MagicMock()
    browser.stopped = stopped
    browser.get_endpoint_url.return_value = "ws://127.0.0.1:9222"
    return browser


@pytest.mark.asyncio
async def test_concurrent_connect_opens_one_browser():
    """Many concurrent _connect() calls must only start the shared browser once."""
    integration = PermaCC()
    integration.connected = None
    mock_browser = make_mock_browser()
    start_calls = 0

    async def fake_start_async(**_kwargs):
        nonlocal start_calls
        start_calls += 1
        await asyncio.sleep(0.05)
        return mock_browser

    with patch(
        "scrapemm.server.integrations.headed_browser.cdp_driver.start_async",
        side_effect=fake_start_async,
    ):
        await asyncio.gather(*[integration._connect() for _ in range(13)])

    assert start_calls == 1
    assert HeadedBrowser._browser is mock_browser
    assert HeadedBrowser._generation == 1
    assert integration.connected is True


@pytest.mark.asyncio
async def test_ensure_browser_single_flight_recovery_on_crash():
    """When many concurrent tasks report the same dead generation, the browser is
    restarted exactly once, and everyone ends up on the fresh instance."""
    integration = PermaCC()

    browsers = [make_mock_browser() for _ in range(2)]
    start_calls = 0

    async def fake_start_async(**_kwargs):
        nonlocal start_calls
        browser = browsers[start_calls]
        start_calls += 1
        await asyncio.sleep(0.02)
        return browser

    with patch(
        "scrapemm.server.integrations.headed_browser.cdp_driver.start_async",
        side_effect=fake_start_async,
    ):
        # Establish the initial shared browser (generation 0 -> 1).
        browser0, gen0 = await integration._ensure_browser()
        assert browser0 is browsers[0]
        assert gen0 == 1

        # Simulate several concurrent tasks all discovering that generation 1 is dead
        # at roughly the same time.
        results = await asyncio.gather(
            *[integration._ensure_browser(bad_generation=gen0) for _ in range(10)]
        )

    # Only one restart should have happened, despite 10 concurrent crash reports.
    assert start_calls == 2
    assert HeadedBrowser._generation == 2
    for browser, generation in results:
        assert browser is browsers[1]
        assert generation == 2


@pytest.mark.asyncio
async def test_ensure_browser_restarts_when_stopped():
    """A browser whose underlying process died (stopped=True) is proactively restarted
    even without an explicit bad_generation report."""
    integration = PermaCC()

    dead_browser = make_mock_browser(stopped=True)
    fresh_browser = make_mock_browser()
    HeadedBrowser._browser = dead_browser
    HeadedBrowser._generation = 3

    with patch(
        "scrapemm.server.integrations.headed_browser.cdp_driver.start_async",
        return_value=fresh_browser,
    ):
        browser, generation = await integration._ensure_browser()

    assert browser is fresh_browser
    assert generation == 4


@pytest.mark.asyncio
async def test_get_recovers_from_browser_crash_and_retries_once():
    """A crash detected during page.goto() triggers exactly one recovery + retry, and
    the call ultimately succeeds on the fresh browser."""
    integration = PermaCC()

    good_browser = make_mock_browser()
    start_calls = 0

    async def fake_start_async(**_kwargs):
        nonlocal start_calls
        start_calls += 1
        return good_browser

    class FakePage:
        def __init__(self, should_crash: bool):
            self.should_crash = should_crash
            self.context = MagicMock(request=MagicMock())
            self.closed = False

        async def set_viewport_size(self, *_a, **_kw):
            return None

        async def goto(self, *_a, **_kw):
            if self.should_crash:
                raise TargetClosedError("Target page, context or browser has been closed")
            return None

        async def close(self):
            self.closed = True

    pages = [FakePage(should_crash=True), FakePage(should_crash=False)]
    new_page_calls = 0

    async def fake_new_page(_p, attempts: int = 3):
        nonlocal new_page_calls
        page = pages[new_page_calls]
        generation = new_page_calls
        new_page_calls += 1
        return page, generation

    async def fake_extract_content(_page):
        return _page

    async def fake_html_and_source(_target, _page):
        return "<html>ok</html>", _page

    async def fake_to_multimodal_and_markdown(html, **_kwargs):
        return html, None

    with patch(
        "scrapemm.server.integrations.headed_browser.cdp_driver.start_async",
        side_effect=fake_start_async,
    ), patch.object(HeadedBrowser, "_new_page", side_effect=fake_new_page), \
         patch.object(PermaCC, "_extract_content", side_effect=fake_extract_content), \
         patch.object(HeadedBrowser, "_html_and_source", side_effect=fake_html_and_source), \
         patch("scrapemm.server.util._to_multimodal_and_markdown", side_effect=fake_to_multimodal_and_markdown):
        result = await integration._get("https://perma.cc/AAAA-BBBB")

    assert result.html == "<html>ok</html>"
    assert result.multimodal == "<html>ok</html>"
    assert new_page_calls == 2  # one crashed attempt + one successful retry
    assert pages[0].closed
    assert pages[1].closed


@pytest.mark.asyncio
async def test_get_raises_instead_of_returning_none_when_browser_unavailable():
    """A HeadedBrowser subclass's get() must never return None; if the shared browser
    cannot be started at all, it must raise an informative exception instead."""
    integration = PermaCC()

    with patch(
        "scrapemm.server.integrations.headed_browser.cdp_driver.start_async",
        return_value=None,
    ):
        with pytest.raises(RuntimeError):
            await integration.get("https://perma.cc/AAAA-BBBB")


@pytest.mark.asyncio
async def test_transient_connect_failure_does_not_permanently_block_future_calls():
    """A failed shared-browser startup must not be cached forever: get() bypasses the
    generic connected-cache, so a later, successful attempt must still work."""
    integration = PermaCC()

    call_count = 0

    async def flaky_start_async(**_kwargs):
        nonlocal call_count
        call_count += 1
        # Fail for all 3 internal attempts of the first get() call, then recover.
        if call_count <= 3:
            return None
        return make_mock_browser()

    class FakePage:
        def __init__(self):
            self.context = MagicMock(request=MagicMock())

        async def set_viewport_size(self, *_a, **_kw):
            return None

        async def goto(self, *_a, **_kw):
            return None

        async def close(self):
            return None

    with patch(
        "scrapemm.server.integrations.headed_browser.cdp_driver.start_async",
        side_effect=flaky_start_async,
    ):
        # First call: browser fails to start on every attempt -> informative error, not None.
        with pytest.raises(RuntimeError):
            await integration.get("https://perma.cc/AAAA-BBBB")

        # Second call: browser starts fine now. Must succeed, proving the earlier failure
        # (which left self.connected as None, not False) did not permanently disable retries.
        with patch.object(PermaCC, "_extract_content", side_effect=lambda page: page), \
             patch.object(HeadedBrowser, "_html_and_source", side_effect=lambda _t, _p: ("<html>ok</html>", _t)), \
             patch("scrapemm.server.util._to_multimodal_and_markdown", side_effect=lambda html, **_kw: (html, None)), \
             patch.object(HeadedBrowser, "_new_page", side_effect=lambda _p, attempts=3: (FakePage(), 1)):
            result = await integration.get("https://perma.cc/AAAA-BBBB")
            assert result.html == "<html>ok</html>"


@pytest.mark.asyncio
async def test_dead_playwright_driver_is_replaced():
    """A Playwright driver process that died is replaced. Playwright itself does not
    notice the death, so the dead one was otherwise used for good, failing every call
    with "the handler is closed"."""
    from scrapemm.server.integrations import headed_browser as hb
    first = await hb._shared_playwright()
    transport = first._impl_obj._connection._transport
    transport._proc.kill()
    await asyncio.wait_for(asyncio.shield(transport._stopped_future), timeout=10)
    assert not hb._driver_alive(first)

    second = await hb._shared_playwright()
    try:
        assert second is not first
        assert hb._driver_alive(second)
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_get_survives_client_side_redirect_abort():
    """A page.goto() failing with net::ERR_ABORTED (the page redirected itself before our
    wait_until condition fired, e.g. Wayback SPA snapshots) must not be treated as a crash
    or bubble up as a failure — the retrieval should continue on the redirected page."""
    integration = PermaCC()

    class FakePage:
        def __init__(self):
            self.context = MagicMock(request=MagicMock())
            self.url = "https://web.archive.org/web/redirected-target"
            self.settled = False

        async def set_viewport_size(self, *_a, **_kw):
            return None

        async def goto(self, *_a, **_kw):
            raise PlaywrightError(
                'Page.goto: net::ERR_ABORTED at "https://example.com"\n'
                'Call log:\n  - navigating to "https://example.com", waiting until "domcontentloaded"'
            )

        async def wait_for_load_state(self, *_a, **_kw):
            self.settled = True

        async def close(self):
            return None

    page = FakePage()

    with patch.object(HeadedBrowser, "_new_page", side_effect=lambda _p, attempts=3: (page, 1)), \
         patch.object(PermaCC, "_extract_content", side_effect=lambda _page: _page), \
         patch.object(HeadedBrowser, "_html_and_source", side_effect=lambda _t, _p: ("<html>ok</html>", _t)), \
         patch("scrapemm.server.util._to_multimodal_and_markdown", side_effect=lambda html, **_kw: (html, None)):
        result = await integration.get("https://perma.cc/AAAA-BBBB")

    assert result.html == "<html>ok</html>"
    assert page.settled is True


@pytest.mark.asyncio
async def test_remove_consent_dialogs_keeps_the_article():
    """A known platform's consent dialog and its scroll lock go (as on borkenerzeitung.de,
    whose Cookiebot dialog was 4.9 of its 5 MB); the article and look-alikes stay."""
    from playwright.async_api import async_playwright
    from scrapemm.server.integrations.headed_browser import remove_consent_dialogs
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except Exception as e:
            pytest.skip(f"No Chromium for Playwright: {e}")
        page = await browser.new_page()
        await page.set_content(
            '<html><body style="overflow: hidden;">'
            '<div id="CybotCookiebotDialog" class="CybotCookiebotDialogActive">Wir verwenden Cookies'
            '<img src="data:,"></div><div id="CybotCookiebotDialogBodyUnderlay"></div>'
            '<div id="sp_message_container_123">Sourcepoint</div>'
            '<div class="cookie-recipe">Chocolate cookies</div>'
            '<article><h1>Headline</h1><p>Checkpoint Charlie</p></article></body></html>')
        await remove_consent_dialogs(page)
        html = await page.content()
        overflow = await page.evaluate("document.body.style.overflow")
        await browser.close()
    for gone in ("CybotCookiebotDialog", "Wir verwenden Cookies", "sp_message_container"):
        assert gone not in html
    for kept in ("Headline", "Checkpoint Charlie", "Chocolate cookies"):
        assert kept in html
    assert overflow == ""


def test_reap_orphaned_browsers_kills_only_orphans_on_throwaway_profiles(monkeypatch, tmp_path):
    """A browser whose process is gone (reparented to PID 1) on a throwaway profile is
    killed and its profile deleted. A browser whose process still runs, the server's own
    one and one on a persistent profile stay."""
    import tempfile
    from types import SimpleNamespace
    from scrapemm.server.integrations import headed_browser

    throwaway = tmp_path / "uc_orphan"
    throwaway.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    def browser(pid, ppid, profile, *extra):
        return SimpleNamespace(info={"pid": pid, "ppid": ppid, "cmdline": [
            "chrome", "--remote-debugging-port=9222", f"--user-data-dir={profile}", *extra]})

    processes = [
        browser(10, 1, throwaway),  # Orphaned: reaped
        browser(11, 1, throwaway, "--type=renderer"),  # Its renderer: goes with it
        browser(20, 4242, tmp_path / "uc_alive"),  # Its process still runs
        browser(30, 1, "/data/config/browser_profile"),  # Persistent profile
        browser(40, 1, tmp_path / "uc_own"),  # The server's own browser
    ]
    monkeypatch.setattr(headed_browser.psutil, "process_iter", lambda attrs: processes)
    monkeypatch.setattr(HeadedBrowser, "_browser", SimpleNamespace(_process_pid=40))
    killed = []
    monkeypatch.setattr(headed_browser, "_kill_process_tree", killed.append)

    assert headed_browser._reap_orphaned_browsers() == 1
    assert killed == [10]
    assert not throwaway.exists()


def test_phases_count_each_step_until_the_next_one(monkeypatch):
    """The step a retrieval is in when it ends -- cut off, say -- is counted as well."""
    from scrapemm.server.integrations import headed_browser
    now = [100.0]
    monkeypatch.setattr(headed_browser.time, "monotonic", lambda: now[0])
    phases = headed_browser._Phases()
    phases.enter("load")
    now[0] += 4
    phases.enter("media")
    now[0] += 110.5
    assert phases.summary() == "load 4.0 s, media 110.5 s"


@pytest.fixture
async def fake_devtools():
    """A browser's DevTools endpoint serving the targets the test puts into `targets`;
    the ids of those it was asked to close end up in `closed`."""
    from aiohttp import web
    state = {"targets": [], "closed": []}

    async def version(request):
        return web.json_response({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser"})

    async def devtools(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            call = message.json()
            if call["method"] == "Target.getTargets":
                await ws.send_json({"id": call["id"], "result": {"targetInfos": state["targets"]}})
            elif call["method"] == "Target.closeTarget":
                state["closed"].append(call["params"]["targetId"])
                await ws.send_json({"id": call["id"], "result": {"success": True}})
        return ws

    app = web.Application()
    app.router.add_get("/json/version", version)
    app.router.add_get("/devtools/browser", devtools)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    browser = make_mock_browser()
    browser.get_endpoint_url.return_value = f"ws://127.0.0.1:{port}/devtools/browser"
    state["browser"] = browser
    yield state
    await runner.cleanup()


@pytest.mark.asyncio
async def test_targets_without_a_browser_context_are_closed(fake_devtools):
    """A target without a browser context (a stray service worker) kills every
    Playwright driver that connects. It is closed before connecting; the others stay."""
    from scrapemm.server.integrations import headed_browser as hb
    fake_devtools["targets"] = [
        {"targetId": "SW", "type": "service_worker", "url": "https://a.example/sw.js"},
        {"targetId": "P", "type": "page", "url": "https://b.example", "browserContextId": "C"},
        {"targetId": "W", "type": "worker", "url": "blob:x", "browserContextId": "C"},
    ]
    assert await hb._close_contextless_targets(fake_devtools["browser"]) == 1
    assert fake_devtools["closed"] == ["SW"]


@pytest.mark.asyncio
async def test_stray_tabs_are_closed(fake_devtools, monkeypatch):
    """Popups no retrieval owns are closed at once, other unowned tabs once they are
    older than any retrieval; owned, blank and browser tabs stay."""
    from scrapemm.server.integrations import headed_browser as hb
    monkeypatch.setattr(hb, "_owned_tabs", {"OWNED", "OWNED_POPUP"})
    monkeypatch.setattr(hb, "_unowned_since", {})
    page = {"type": "page", "browserContextId": "C"}
    fake_devtools["targets"] = [
        {**page, "targetId": "OWNED", "url": "https://a.example"},
        {**page, "targetId": "OWNED_POPUP", "url": "https://a.example", "openerFrameId": "F"},
        {**page, "targetId": "POPUP", "url": "https://ad.example", "openerFrameId": "F"},
        {**page, "targetId": "LEFT", "url": "https://b.example"},
        {**page, "targetId": "BLANK", "url": "about:blank"},
        {**page, "targetId": "NEWTAB", "url": "chrome://newtab/"},
        {**page, "targetId": "BG", "url": hb._BACKGROUND_TAB_PREFIX + "x"},
        {"type": "iframe", "targetId": "FRAME", "url": "https://c.example", "browserContextId": "C"},
    ]
    assert await hb._close_stray_tabs(fake_devtools["browser"]) == 1
    assert fake_devtools["closed"] == ["POPUP"]

    # Five minutes on, the left-over page is closed too
    hb._unowned_since["LEFT"] -= hb.STRAY_TAB_AGE
    fake_devtools["targets"] = [t for t in fake_devtools["targets"] if t["targetId"] != "POPUP"]
    assert await hb._close_stray_tabs(fake_devtools["browser"]) == 1
    assert fake_devtools["closed"] == ["POPUP", "LEFT"]


@pytest.mark.asyncio
async def test_popups_of_a_real_page_are_closed():
    """In a real Chromium: the popup a page opens is closed, the page itself is not."""
    from aiohttp import web
    from playwright.async_api import async_playwright
    from scrapemm.server.integrations import headed_browser as hb

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(
        text="<script>window.open('/ad', '_blank', 'noopener')</script>", content_type="text/html"))
    app.router.add_get("/ad", lambda r: web.Response(text="ad", content_type="text/html"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    debugging_port = 9400 + port % 500
    try:
        async with async_playwright() as p:
            chromium = await p.chromium.launch(args=[f"--remote-debugging-port={debugging_port}"])
            try:
                context = await chromium.new_context()
                page = await context.new_page()
                async with context.expect_page() as popup_info:
                    await page.goto(f"http://127.0.0.1:{port}/")
                popup = await popup_info.value
                await popup.wait_for_load_state()
                await hb._own(page)
                browser = make_mock_browser()
                browser.get_endpoint_url.return_value = f"ws://127.0.0.1:{debugging_port}/devtools/browser/x"
                assert await hb._close_stray_tabs(browser) == 1
                await popup.wait_for_event("close", timeout=5000)
                assert not page.is_closed()
            finally:
                hb._owned_tabs.discard(getattr(page, "_scrapemm_target_id", None))
                await chromium.close()
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_browser_is_restarted_when_every_new_driver_dies():
    """When the driver dies while connecting twice in a row, the browser holds something
    that kills every driver: the third attempt restarts the browser rather than fail."""
    from scrapemm.server.integrations import headed_browser as hb
    integration = PermaCC()
    reported = []

    async def fake_ensure_browser(bad_generation=None, playwright=None):
        reported.append(bad_generation)
        return make_mock_browser(), 7

    async def dying_connect(_browser, _generation):
        raise Exception("BrowserType.connect_over_cdp: Connection closed while reading from the driver")

    with patch.object(HeadedBrowser, "_ensure_browser", side_effect=fake_ensure_browser), \
         patch.object(hb, "_shared_playwright", side_effect=lambda: asyncio.sleep(0)), \
         patch.object(hb, "_shared_context", side_effect=dying_connect), \
         patch.object(hb, "_driver_alive", return_value=False):
        with pytest.raises(RuntimeError):
            await integration._new_page(MagicMock())

    assert reported == [None, None, 7]


@pytest.mark.asyncio
async def test_file_dialogs_are_cancelled():
    """A file dialog of the browser blocks every click into its window: it is sent the
    close request, other windows are left alone. Needs an X display (the container's)."""
    import os
    if not os.environ.get("DISPLAY"):
        pytest.skip("No X display")
    pytest.importorskip("Xlib")
    from Xlib import X, Xatom, display
    from scrapemm.server.integrations import headed_browser as hb

    screen = display.Display()
    root = screen.screen().root
    windows = {}
    for role in ("GtkFileChooserDialog", "browser"):
        window = root.create_window(0, 0, 10, 10, 0, screen.screen().root_depth,
                                    event_mask=X.StructureNotifyMask)
        window.change_property(screen.intern_atom("WM_WINDOW_ROLE"), Xatom.STRING, 8,
                               role.encode())
        window.map()
        windows[role] = window
    screen.sync()
    try:
        assert await hb._dismiss_file_dialogs() == 1
        delete = screen.intern_atom("WM_DELETE_WINDOW")
        asked = set()
        for _ in range(20):
            while screen.pending_events():
                event = screen.next_event()
                if event.type == X.ClientMessage and event.data[1][0] == delete:
                    asked.add(event.window.id)
            if asked:
                break
            await asyncio.sleep(0.05)
        assert asked == {windows["GtkFileChooserDialog"].id}
    finally:
        for window in windows.values():
            window.destroy()
        screen.close()
