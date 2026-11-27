import asyncio
from unittest.mock import patch

import pytest


@pytest.mark.asyncio
async def test_a_solve_url_that_downloads_shows_the_site():
    """The first URL that ran into the check may serve a file (a PDF): the human is then
    shown the site's start page instead of an error, and without a check there the
    challenge is passed."""
    from aiohttp import web
    from playwright.async_api import async_playwright
    from scrapemm.server import challenges
    from scrapemm.server.integrations import headed_browser as hb

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="<h1>Start page</h1>",
                                                   content_type="text/html"))
    app.router.add_get("/paper.pdf", lambda r: web.Response(body=b"%PDF-1.4 x", headers={
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="paper.pdf"'}))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with async_playwright() as p:
            chromium = await p.chromium.launch()
            try:
                page = await (await chromium.new_context(accept_downloads=True)).new_page()

                class Browser:
                    async def _new_page(self):
                        return page, None

                challenge = challenges.Challenge(
                    domain="127.0.0.1", captcha="Cloudflare challenge",
                    solve_url=f"http://127.0.0.1:{port}/paper.pdf")
                with patch.object(challenges, "_browser_for", return_value=Browser()), \
                        patch.object(hb, "keep_in_front", side_effect=lambda *a, **k: asyncio.sleep(0)), \
                        patch.object(hb, "release_page_soon"):
                    passed = await challenges._await_human(challenge, 30, asyncio.Event())
                assert passed
                assert page.url == f"http://127.0.0.1:{port}/"
            finally:
                await chromium.close()
    finally:
        await runner.cleanup()
