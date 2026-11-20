import asyncio
import ctypes
import ipaddress
import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from traceback import format_exc
from typing import Collection, Literal, Coroutine, Callable, Optional
from urllib.parse import urlsplit

import aiohttp
from bs4 import BeautifulSoup
from ezmm import MultimodalSequence, Image
from ezmm.common.registry import item_registry
from playwright._impl._errors import TargetClosedError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError

from scrapemm.common import (ScrapingResponse, ScrapedContent, OutputFormat, OUTPUT_FORMATS,
                             RateLimitError)
from scrapemm.common.exceptions import RetrievalFailed, UnsupportedDomainError, \
    DomainBlacklistedError, DiskFull, TargetUnavailableError, QuotaExceededError, \
    AccessBlockedError, CaptchaEncounteredError, PaywallError, RegionBlockedError
from scrapemm.server import challenges, reachability, chain, proxy, slots, timing
from scrapemm.server.download.documents import (document_extension, is_document_content_type,
                                                to_content as documents_to_content)
from scrapemm.server import screenshot as screenshot_module
from scrapemm.server.blacklist import blacklist
from scrapemm.server.cache import cache, cache_key
from scrapemm.server.captcha_detect import detect_captcha
from scrapemm.server.paywall_detect import detect_paywall
from scrapemm.server.config import get_config_var, get_setting
from scrapemm.server.download import download_image, download_video
from scrapemm.server.download.common import HEADERS, site_cookies
from scrapemm.server.download.util import collecting_omitted
from scrapemm.server.published import published_from_html
from scrapemm.server.wall_detect import age_gate, login_wall, no_content_notice, raw_document
from scrapemm.server.download.videos import downscale_requested
from scrapemm.server.download.util import (looks_like_image_file_url, looks_like_video_file_url,
                                           looks_like_hls_url)
from scrapemm.server.integrations import (retrieve_via_integration, fire, decodo, browser,
                                          INTEGRATION_NAMES,
                                          DOMAIN_TO_INTEGRATION)
from scrapemm.server.integrations.firecrawl.firecrawl import configured_firecrawl_urls
from scrapemm.server.integrations import proxy_browser
from scrapemm.server.toggles import is_enabled
from scrapemm.server.workers import run_light
from scrapemm.server.util import (run_with_semaphore, get_domain, normalize_video, preprocess_url,
                                  strip_content, to_scraped_content)

logger = logging.getLogger("scrapeMM")

# Hedging duplicates work to save latency, so it stays opt-in: None disables it.
DEFAULT_HEDGING_DELAY = None

# The order of the methods, the domain routes and which methods run at all are the
# retrieval chain's business (see `chain.py`); the engine executes its plan.
BROWSER = "browser"
PLAIN_HTTP_KEY = "plain_http"
PLAIN_HTTP = chain.label(PLAIN_HTTP_KEY)

UNSUPPORTED_DOMAINS = []


async def retrieve(
        urls: str | Collection[str],
        show_progress: bool = True,
        actions: list[dict] | None = None,
        methods: Literal["auto"] | list[str] | list[Literal["auto"] | list[str]] = "auto",
        output_format: OutputFormat = "multimodal",
        include_media: bool = True,
        max_video_size: int | None = None,
        prioritize: Literal["completeness", "speed"] = "completeness",
        use_cache: bool = True,
        hedging_delay: float | None = None,
        strip: bool = False,
        screenshot: bool = False,
        enable_archives_fallback: bool | None = None,
        downscale_videos: bool = False,
) -> ScrapingResponse | list[ScrapingResponse]:
    """Main function of this repository. Downloads the contents present at the given URL(s).
    For each URL, returns a ScrapingResponse containing the retrieved content, error, and method.

    :param urls: The URL(s) to retrieve.
    :param show_progress: Whether to show a progress bar while retrieving URLs.
    :param actions: A list of actions to perform with Firecrawl on the webpage before scraping.
        The actions will be ignored if an API integration (e.g., TikTok) is used to retrieve the content.
        As of Nov 2025, self-hosted Firecrawl instances do not support actions.
    :param methods: List of retrieval methods to use in order. Available methods:
        - "integrations" (API integrations for Twitter, Instagram, etc.)
        - "browser" (scrapeMM's own browser, a real Chromium on the server)
        - "firecrawl" (Firecrawl scraping service)
        - "decodo" (Decodo Web Scraping API)
        You can specify any subset in any order, e.g., ["decodo", "firecrawl"] or ["integrations"]. If provided
        a list of strings, that order of methods will be applied to all submitted URLs. In contrast, if provided
        a list of lists, each list will be applied to the corresponding URL in the batch. If provided "auto",
        will determine the best method based on the URL's domain. If "auto", will use the default order.
    :param output_format: The format the content is needed in. Retrieval counts as successful
        only if this format could be produced (see ScrapingResponse.success). Available formats:
        - "multimodal" (response.content.multimodal: MultimodalSequence containing the Markdown
          text of the page along with the media downloaded from it)
        - "markdown" (response.content.markdown: string containing the scraped text in Markdown
          format, media referenced by hyperlink, nothing downloaded)
        - "html" (response.content.html: string containing the raw HTML code of the page. Not
          available for sources that have no HTML page, e.g. the X API.)
        The formats preceding the requested one are populated along the way, i.e., the raw HTML
        is kept whenever the used method had access to it. No format is produced beyond the
        requested one.
    :param include_media: Deprecated, use output_format instead. If False, the "multimodal"
        output format is downgraded to "markdown", i.e., no media gets downloaded.
    :param max_video_size: Maximum size of videos to download, in bytes. If None, no limit is applied.
    :param prioritize: Prioritization strategy for retrieval. Available options:
        - "completeness": Higher timeout limits and more retries.
        - "speed": Lower timeout limits and fewer retries.
    :param use_cache: If True, successful retrievals from the last 24 hours (see
        `set_cache_ttl()` to change that duration) are re-used instead of scraping
        the URL again. The cache is in-memory only, i.e., not persisted.
    :param hedging_delay: Seconds of head start each retrieval method gets before the
        next one is launched alongside it instead of after it. The first method to
        succeed wins and the others are cancelled, so a merely slow method no longer
        makes every later method wait for its full timeout budget. Costs duplicated
        work (and, for paid methods, duplicated requests), hence disabled by default.
        Pass a number to enable it for this call, or set it process-wide via
        `update_config(hedging_delay=5)`. None or 0 runs the methods one after another.
    :param strip: If True, the page's UI elements (navigation, headers, footers,
        sidebars, cookie banners, etc.) are removed from every output format, the HTML
        included, keeping only the main content. Done by scrapeMM alike for every method,
        on the retrieved page as cached: stripped and unstripped requests share the cache.
        See `ScrapedContent.stripped`.
    :param screenshot: If True, each retrieved page is also captured as it looks to a
        visitor: `ScrapingResponse.screenshot`. Taken in the same session by the method
        that renders the page (the browser, the archives retrieved in it, Firecrawl), never
        by loading it again; methods that do not render it (plain HTTP, Decodo, API
        integrations) yield none. See `scrapemm.server.screenshot`.
    :param enable_archives_fallback: Whether to fall back to archiving services (Perma.cc, the Wayback Machine)
        when the live page cannot be retrieved. None (the default) decides by `prioritize`: on for
        "completeness", off for "speed". Archives named in an explicit `methods` list are tried
        regardless. The result is then a copy of the page as it was captured, which may be old.
    :param downscale_videos: If True, a video larger than `max_video_size` is downloaded in
        the highest lower resolution that fits, instead of being left out. Only for videos
        downloaded with yt-dlp (YouTube, TikTok, Instagram, Facebook, embedded players).
    """
    # Ensure URLs are string or list
    assert isinstance(urls, (str, list)), "'urls' must be a string or a list of strings."

    assert output_format in OUTPUT_FORMATS, \
        f"Unknown output format '{output_format}'. Allowed: {list(OUTPUT_FORMATS)}"

    if hedging_delay is None:
        hedging_delay = get_config_var("hedging_delay", DEFAULT_HEDGING_DELAY)
    if enable_archives_fallback is None:
        enable_archives_fallback = prioritize != "speed"

    if not include_media:
        logger.warning("The 'include_media' parameter is deprecated. Use output_format='markdown' instead.")
        if output_format == "multimodal":
            output_format = "markdown"

    single_url = isinstance(urls, str)
    urls_to_retrieve: list[str] = [urls] if single_url else urls

    if len(urls_to_retrieve) == 0:
        return []

    if actions:
        raise NotImplementedError("Actions are not supported yet.")

    if methods == "auto":
        methods = len(urls_to_retrieve) * ["auto"]
    elif methods is None:
        methods = len(urls_to_retrieve) * ["auto"]
    elif isinstance(methods, list):
        assert len(methods) >= 1, "'methods' cannot be an empty list."

    # Unfold methods list to build per-URL method dict according to the provided 'methods'
    if isinstance(methods[0], str) and methods[0] != "auto":
        # methods: list[str] → apply same order to all URLs
        url_to_methods = {url: methods[:] for url in urls_to_retrieve}
    elif isinstance(methods[0], list) or methods[0] == "auto":
        # methods: list[list[str] | "auto"] → each inner list corresponds to the URL at the same index
        url_to_methods = dict(zip(urls_to_retrieve, methods))
    else:
        raise AssertionError("'methods' must be either None, 'auto', list[str] or a list[list[str] | 'auto'].")

    urls_unique = set(urls_to_retrieve)

    async with aiohttp.ClientSession(headers=HEADERS, trace_configs=[timing.request_trace()]) as session:
        # Retrieve URLs concurrently
        tasks = [_retrieve_single(url, session, url_to_methods[url], actions,
                                  output_format, max_video_size, prioritize, use_cache,
                                  hedging_delay, screenshot, enable_archives_fallback,
                                  downscale_videos) for url in
                 urls_unique]
        results = await run_with_semaphore(tasks, limit=40, show_progress=show_progress and len(urls_unique) > 1,
                                           progress_description="Retrieving URLs...")
        if strip:
            results = [await _strip(response) for response in results]
        results = [_with_capture_note(response) for response in results]
        _release_media_memory()

        # Reconstruct output list, each result under the URL as requested, not as
        # preprocessed (percent-decoded, or its host fixed)
        results = {url: replace(response, url=url) for url, response in zip(urls_unique, results)}
        if single_url:
            return results[urls]
        else:
            return [results[url] for url in urls_to_retrieve]


async def retrieve_one(
        url: str,
        session: aiohttp.ClientSession,
        methods: Literal["auto"] | list[str] | None = "auto",
        actions: list[dict] | None = None,
        output_format: OutputFormat = "multimodal",
        max_video_size: int | None = None,
        prioritize: Literal["completeness", "speed"] = "completeness",
        use_cache: bool = True,
        hedging_delay: float | None = None,
        strip: bool = False,
        screenshot: bool = False,
        enable_archives_fallback: bool | None = None,
        downscale_videos: bool = False,
) -> ScrapingResponse:
    """Retrieves a single URL. This is what the API streams over: it needs results one
    at a time, as they finish, rather than the whole batch at once. How many run at once
    is up to each method's slots (see `slots`): ten concurrent API calls of fifty URLs
    each launch five hundred retrievals, which then wait for their methods' slots."""
    if methods is None:
        methods = "auto"
    if hedging_delay is None:
        hedging_delay = get_config_var("hedging_delay", DEFAULT_HEDGING_DELAY)
    if enable_archives_fallback is None:
        enable_archives_fallback = prioritize != "speed"

    # Identical requests in flight at the same time -- from concurrent jobs, typically --
    # share one retrieval instead of each scraping the same page. The cache only helps
    # once the first of them has finished. Stripping is not part of the key: it is done
    # per caller, on the shared result. A screenshot is: it is taken during the retrieval.
    key = (preprocess_url(url), output_format, json.dumps(methods, default=str),
           json.dumps(actions, sort_keys=True, default=str), max_video_size, prioritize,
           use_cache, hedging_delay, screenshot, enable_archives_fallback, downscale_videos)
    shared = _in_flight.get(key)
    joined = shared is not None
    if shared is None:
        shared = _InFlight(asyncio.create_task(_shared_retrieve(
            url, session, methods, actions, output_format, max_video_size, prioritize,
            use_cache, hedging_delay, screenshot, enable_archives_fallback, downscale_videos)))
        _in_flight[key] = shared
        shared.task.add_done_callback(lambda _, k=key, s=shared: _forget(k, s))
    else:
        logger.info(f"🔗 Joining the retrieval of {url} that is already under way.")

    shared.waiters += 1
    try:
        # Shielded: one caller going away must not cancel the others' result
        response = await asyncio.shield(shared.task)
    except asyncio.CancelledError:
        if not shared.task.done():
            shared.waiters -= 1
            if shared.waiters == 0:
                shared.task.cancel()  # Nobody is left waiting for it
        raise
    shared.waiters -= 1

    if joined and response.success:
        # Answered without a scrape of its own, which is what a cache hit means
        response = replace(response, from_cache=True)
    if strip:
        response = await _strip(response)
    response = _with_capture_note(response)
    # Report under the URL as requested, not as preprocessed (e.g. percent-decoded):
    # the client maps results back onto its request by URL
    return replace(response, url=url)


async def _strip(response: ScrapingResponse) -> ScrapingResponse:
    """The response with its content stripped of UI elements. Never alters the given
    response's content, which may be the one held in the cache."""
    if response.content is None:
        return response
    return replace(response, content=await strip_content(response.content, url=response.url))


def _with_capture_note(response: ScrapingResponse) -> ScrapingResponse:
    """An archive's capture with its facts stated before the text (see `Capture.note()`):
    which archive, when, and of which page. Added as the response is handed out, after
    stripping (which rebuilds the text from the HTML), to a copy: the cached content
    stays as retrieved. The HTML stays as captured."""
    content = response.content
    if content is None or content.capture is None:
        return response
    return replace(response, content=content.prefixed(content.capture.note()))


@dataclass
class _InFlight:
    task: asyncio.Task
    waiters: int = 0


_in_flight: dict[tuple, _InFlight] = {}


def _forget(key: tuple, shared: _InFlight) -> None:
    # Only if it is still this retrieval: a new one for the same key may have started
    if _in_flight.get(key) is shared:
        del _in_flight[key]


async def _shared_retrieve(url, session, methods, actions, output_format, max_video_size,
                           prioritize, use_cache, hedging_delay, screenshot,
                           enable_archives_fallback, downscale_videos) -> ScrapingResponse:
    # Its own HTTP session rather than the first caller's: that one closes when its job
    # ends or its client disconnects, while others may still be waiting on this result
    clock = timing.start_clock()  # Queue time starts here, see `timing`
    _retrievals.add(clock)
    try:
        async with aiohttp.ClientSession(headers=HEADERS,
                                         trace_configs=[timing.request_trace()]) as own:
            return await _retrieve_single(url, own, methods, actions, output_format,
                                          max_video_size, prioritize, use_cache, hedging_delay,
                                          screenshot, enable_archives_fallback, downscale_videos)
    finally:
        _retrievals.discard(clock)
        _release_media_memory()


# The clocks of the retrievals under way (see `_shared_retrieve()`): those not yet
# admitted and waiting for a slot are the URLs waiting in line (see `status._queue()`)
_retrievals: set[timing.RetrievalClock] = set()


def _release_media_memory() -> None:
    """Frees the decoded pixels of every image retrieved so far.

    An ezMM Image made from bytes keeps its decoded pixels (up to 2048 x 2048 x 3 bytes,
    12 MB) for as long as the object lives, and ezMM's registry keeps every item it ever
    made. One batch of 40 URLs thereby held 1,350 images and 4 GB of pixels, and the
    process 10 GB, for good. The file on disk has it all: `Image.image` loads the pixels
    again should anybody ask. Once nothing is running, the freed memory is handed back
    to the OS too, which glibc does not do by itself for memory freed in fragments."""
    for item in list(item_registry.cache.values()):
        if isinstance(item, Image) and item._image is not None:
            item._image = None
    if not _retrievals and _libc is not None:
        _libc.malloc_trim(0)


try:
    _libc = ctypes.CDLL("libc.so.6")  # glibc, i.e. the server's Linux; None elsewhere
except OSError:
    _libc = None


async def _retrieve_single(url: str, session: aiohttp.ClientSession, *args) -> ScrapingResponse:
    """Retrieves the URL, its response timed from its first outgoing request on (see
    `timing`). The URL is admitted once its first method has a slot (see `slots`)."""
    clock = timing.current()
    if clock is None:  # In a batch of `retrieve()`
        clock = timing.start_clock()
    return clock.stamp(await _retrieve(url, session, *args))


async def _retrieve(
        url: str,
        session: aiohttp.ClientSession,
        methods: Literal["auto"] | list[str] = "auto",
        actions: list[dict] | None = None,
        output_format: OutputFormat = "multimodal",
        max_video_size: int | None = None,
        prioritize: Literal["completeness", "speed"] = "completeness",
        use_cache: bool = True,
        hedging_delay: float | None = None,
        screenshot: bool = False,
        enable_archives_fallback: bool | None = None,
        downscale_videos: bool = False,
) -> ScrapingResponse:
    logger.debug(f"Retrieving {url}")
    start_time = time.time()
    # The methods that render the page capture it while they have it open
    screenshot_module.requested(screenshot)
    downscale_requested(downscale_videos)

    if get_domain(url) in UNSUPPORTED_DOMAINS:
        return _failure(url, output_format, dict(scrapemm=UnsupportedDomainError("Unsupported domain.")),
                        start_time)

    # Ensure URL is a string and remove unwanted symbols
    url = preprocess_url(url)

    # Refuse blacklisted domains, e.g., domains that are protected by a CAPTCHA
    domain = get_domain(url)
    # Not for a domain an integration serves: the integration does not go where the
    # blacklisted CAPTCHA was (researchgate.net's DataDome; its integration asks OpenAlex)
    if (reason := blacklist.reason(domain)) and domain not in DOMAIN_TO_INTEGRATION:
        e = DomainBlacklistedError(
            f"Domain '{domain}' is blacklisted: {reason}\nRemove it under Settings in "
            f"the server's web UI to allow it again.")
        return _failure(url, output_format, dict(scrapemm=e), start_time)

    # The retrieval chain's plan for this URL: its methods in order, live and archive
    plan = chain.resolve(url, methods)
    if enable_archives_fallback is None:
        enable_archives_fallback = prioritize != "speed"
    if not enable_archives_fallback and methods == "auto":
        # No fallback to archives; archives a client names itself are still tried
        plan.order = list(plan.live)
        plan.archive = []
    methods: list[str] = [chain.label(m) for m in plan.live]
    archives: list[str] = plan.archive

    if not methods and not archives:
        # Distinguish "nothing here can do this" from "you switched off the things that
        # could". The second is a setting somebody can undo, and saying so saves the
        # confusion of a domain that worked yesterday reporting itself unsupported.
        turned_off = [m for m, why in plan.skipped if why == "switched off"]
        e = UnsupportedDomainError(
            f"Every retrieval method for this URL is switched off "
            f"({', '.join(turned_off)}). Switch one on in the retrieval chain (Settings)."
            if turned_off else
            "scrapeMM does not support that URL at this time.")
        return _failure(url, output_format, dict(scrapeMM=e), start_time)

    # Re-use a recent, successful retrieval of the same URL, if there is any
    key = cache_key(url, output_format, [chain.label(m) for m in plan.order],
                    max_video_size, downscale_videos)
    if use_cache:
        cached = cache.get(key)
        # Without a screenshot, it cannot answer for one: retrieved again, with one, the
        # result then serves either kind of request
        if cached is not None and not (screenshot and cached.screenshot is None):
            logger.info(f"📎 Serving {url} from cache.")
            return replace(cached, from_cache=True, retrieval_time=time.time() - start_time,
                           screenshot=cached.screenshot if screenshot else None)

    # A domain behind an open CAPTCHA challenge would only gate this URL too: queue it
    # with the challenge, to be retrieved once somebody solves it
    if challenges.store.holds(domain):
        e = CaptchaEncounteredError(
            f"{domain} is behind a CAPTCHA that is waiting for a human. The URL is queued: "
            f"solve the challenge on the CAPTCHA page of the web UI, then request it again "
            f"to get the result.")
        errors = dict(scrapemm=e)
        # An archived copy beats waiting for a human, who may never come
        if winner := await _run_archives(archives, url, session, errors, output_format,
                                         max_video_size):
            return await _success(url, key, *winner, errors, output_format, start_time)
        challenges.store.record(domain, url, challenges.store.captcha_for(domain),
                                output_format, methods, max_video_size)
        return _failure(url, output_format, errors, start_time)

    # A host that is down fails every method only after its full timeout, minutes in
    # all: find out cheaply first. Integrations' domains are up by definition.
    unreachable: Optional[str] = None  # Why the host cannot be reached from here
    skipped: list[str] = []
    # Set once a method found the page withheld from this server's region (HTTP 451):
    # the other methods fetching from here would be too, the others may not
    region_blocked: list[RegionBlockedError] = []
    # Set once a method fetching from here was refused by the site (access denied, HTTP
    # 403): the other methods fetching from here would be too -- the self-hosted Firecrawl
    # got the same 403 after the browser had (nbcnewyork.com, Akamai)
    refused_here: list[AccessBlockedError] = []
    # The methods that go through the proxy right away (see `scrapemm.server.proxy`)
    proxy_first: set[str] = set()
    if domain not in DOMAIN_TO_INTEGRATION:
        timing.work_started()
        verdict, reason = await reachability.check(url)
        if verdict == "dead":
            errors = dict(scrapemm=TargetUnavailableError(reason))
            return await _last_resort(url, key, session, errors, output_format,
                                      max_video_size, start_time, archives)
        if verdict == "unreachable":
            # Only from this server, maybe (e.g. its IP is blocked): services that fetch
            # from elsewhere still get their chance, the local methods are skipped
            local = _local_methods()
            if proxy.available():
                # ...unless they can go through a proxy: from its address, the host may
                # well answer
                proxy_first = {m for m in methods if m in local and m in proxy.PROXY_METHODS
                               and proxy.available(m, domain)}
                local = local - proxy_first
                if proxy_first:
                    logger.info(f"🔀 {url} is unreachable from this server; trying "
                                f"{', '.join(sorted(proxy_first))} through the proxy.")
            skipped = [m for m in methods if m in local]
            methods = [m for m in methods if m not in local]
            unreachable = reason
            if not methods:
                if not skipped:  # The plan had archives only
                    return await _last_resort(url, key, session, dict(), output_format,
                                              max_video_size, start_time, archives)
                errors = dict(scrapemm=AccessBlockedError(
                    f"{reason} No enabled method fetches from elsewhere."))
                return await _last_resort(url, key, session, errors, output_format,
                                          max_video_size, start_time, archives)
            logger.info(f"Skipping {', '.join(skipped) or 'no method'} for {url}: the host "
                        f"is unreachable from this server. Trying {', '.join(methods)}.")

    try:
        # Validate methods
        known = {chain.label(k) for k in chain.METHOD_INFO} | set(INTEGRATION_NAMES)
        for method in methods:
            assert method in known, f"Unknown method '{method}'. Allowed: {sorted(known)}"

        # Shortcut to download as medium
        if output_format == "multimodal":
            medium = None
            if looks_like_image_file_url(url) or looks_like_video_file_url(url) or looks_like_hls_url(url):
                # A plain request of the file, in one of that method's slots
                async with slots.hold(PLAIN_HTTP_KEY):
                    timing.work_started()
                    if looks_like_image_file_url(url):
                        medium = await download_image(url, session=session)
                    else:
                        medium = await download_video(url, session=session,
                                                      max_video_size=max_video_size)
            if medium:
                content = ScrapedContent(multimodal=MultimodalSequence(medium))
                response = ScrapingResponse(url=url, content=content, method="Direct download",
                                            output_format=output_format,
                                            retrieval_time=time.time() - start_time)
                cache.put(key, response)
                return response

        def map_method_to_retrieval_routine(m: str) -> Coroutine:
            if m.lower() == "firecrawl":
                return fire.scrape(url, session=session, output_format=output_format,
                                   actions=actions, max_video_size=max_video_size)
            elif m.lower() == BROWSER:
                # Through the proxy, in a context of its own, if the attempt goes through it
                via = proxy_browser.browser if proxy.route() else browser
                return via._get(url, output_format=output_format,
                                max_video_size=max_video_size)
            elif m == PLAIN_HTTP:
                return _plain_http(url, session, output_format, max_video_size)
            elif m.lower() == "decodo":
                # Tight when the host is unreachable from here: a proxy getting through
                # does so quickly, and otherwise the host is most likely down
                return decodo.scrape(url, session, output_format=output_format,
                                     timeout=15 if prioritize == "speed" else 30 if unreachable else 60,
                                     max_retries=1 if prioritize == "speed" or unreachable else 5,
                                     max_video_size=max_video_size,
                                     # Through a proxy outside the region that blocks
                                     geo=decodo.UNBLOCKED_GEO if region_blocked else None)
            else:
                return retrieve_via_integration(url, integration_name=m, session=session,
                                                max_video_size=max_video_size,
                                                output_format=output_format)

    except Exception as e:
        logger.error(f"Error while preparing retrieval for '{url}'.\n" + format_exc())
        return _failure(url, output_format, dict(scrapemm=e), start_time)

    # Try the methods until one succeeds
    logger.debug(f"Trying methods in order: {', '.join(methods)}")

    # The methods whose (last) attempt went through the proxy, and the errors of their
    # direct attempts before (see `scrapemm.server.proxy`)
    proxied: set[str] = set()
    direct_errors: dict[str, Exception] = {}

    async def run_attempt(method_name: str, via: Optional[proxy.Proxy]
                          ) -> tuple[tuple[str, object], proxy.Attempt]:
        """Runs the method once, through `via` if given, and classifies its outcome. Also
        returns the attempt: whether, and through which proxy, it went."""
        with proxy.attempt(via) as current:
            content = await _execute(url, map_method_to_retrieval_routine, method_name, session)
        if isinstance(content, Exception):
            outcome = ("error", content)
        else:
            # In a thread: the checks parse the whole page (BeautifulSoup for the paywall
            # check), which for a large page held the event loop -- every request -- for
            # seconds. In a thread, the loop keeps getting its turns.
            outcome = await run_light(_classify, url, method_name, content, output_format)
        if current.used:  # Its record: how this proxy fares with this method
            proxy.learn(current.proxy, method_name,
                        outcome[1] if outcome[0] == "error" else None, site=domain)
        return outcome, current

    async def evaluate(method_name: str) -> tuple[str, object]:
        """Runs one method and classifies its outcome. A method that failed because of
        this server's address is retried through a proxy, if one is usable for it -- and
        refused there too, through the next, up to `proxy_tries` proxies."""
        local = method_name in _local_methods()
        proxy_ok = method_name in proxy.PROXY_METHODS and proxy.available(method_name, domain)
        # Where the site turned out to be blocked: the next proxy exits elsewhere
        avoid: set = {proxy.region_of(None)} if region_blocked else set()
        via_proxy = method_name in proxy_first
        if region_blocked and local:
            if not proxy_ok:
                return "error", RegionBlockedError(f"Skipped: {region_blocked[0]}")
            via_proxy = True  # From the proxy's region instead
        if refused_here and local and not via_proxy:
            if not proxy_ok:
                return "error", AccessBlockedError(f"Skipped: {refused_here[0]}")
            via_proxy = True  # From the proxy's address instead
        logger.debug(f"Now executing {method_name}{' through a proxy' if via_proxy else ''}...")
        outcome, current = await run_attempt(
            method_name, proxy.pick(method_name, site=domain, avoid_regions=avoid)
            if via_proxy else None)
        if (local and not current.used and isinstance(outcome[1], AccessBlockedError)
                and proxy.ip_blocked(outcome[1])):
            if not refused_here:
                logger.info(f"⛔ {url} refuses this server; skipping the other methods that "
                            f"fetch from here"
                            f"{' (or going through a proxy)' if proxy_ok else ''}.")
            refused_here.append(outcome[1])
        tried = [current.proxy.url] if current.used else []

        def note_region() -> None:
            if isinstance(outcome[1], RegionBlockedError):
                avoid.add(proxy.region_of(current.proxy if current.used else None))
        note_region()
        while (outcome[0] == "error" and method_name in proxy.PROXY_METHODS
               and proxy.worth_another_route(outcome[1]) and len(tried) < proxy.tries()
               and (via := proxy.pick(method_name, exclude=tried, site=domain,
                                      avoid_regions=avoid))):
            logger.info(f"🔀 Retrying {method_name} for {url} through the proxy {via.url}: "
                        f"{(str(outcome[1]).splitlines() or [''])[0][:200]}")
            if not current.used:
                direct_errors[method_name] = outcome[1]
            outcome, current = await run_attempt(method_name, via)
            note_region()
            if current.used:
                tried.append(current.proxy.url)
            else:
                break  # The method did not go through it after all: another would not either
        if tried:
            proxied.add(method_name)
        elif isinstance(outcome[1], RegionBlockedError) and local:
            if not region_blocked:
                logger.info(f"🌍 {url} is withheld from this server's region; skipping the "
                            f"other methods that fetch from here"
                            f"{' (or going through a proxy)' if proxy_ok else ''}.")
            region_blocked.append(outcome[1])
        return outcome

    # The chain in its order: consecutive live methods as one group (hedged if so
    # configured), archive methods one after another, until one gets the page
    winner, errors, partial = None, {}, None
    live_over = False  # A live method found the page missing: the others would too
    segments = _segments(plan.order)
    last_live = max((i for i, (stage, _) in enumerate(segments) if stage == chain.LIVE),
                    default=-1)
    archive_deadline = _archive_deadline(url)
    for i, (stage, keys) in enumerate(segments):
        if stage == chain.ARCHIVE:
            winner = await _run_archives(keys, url, session, errors, output_format,
                                         max_video_size, deadline=archive_deadline)
        else:
            group = [chain.label(k) for k in keys if chain.label(k) in methods]
            if group and not live_over:
                if hedging_delay and hedging_delay > 0 and len(group) > 1:
                    winner, found, part = await _run_methods_hedged(group, evaluate,
                                                                    hedging_delay, output_format)
                else:
                    winner, found, part = await _run_methods_sequentially(group, evaluate,
                                                                          output_format)
                errors.update(found)
                partial = partial or part
                live_over = any(isinstance(e, TargetUnavailableError) for e in found.values())
            # The browser also steps in for a Cloudflare-challenged page routed to other
            # methods, once the last live method failed
            if (winner is None and i == last_live and unreachable is None and methods
                    and BROWSER not in methods
                    and (content := await _cloudflare_fallback(url, domain, session, errors,
                                                               output_format, max_video_size))):
                winner = (BROWSER, content)
        if winner is not None:
            break

    # Which attempts went through the proxy: "<method> (via proxy)" for the winner and
    # the errors, the direct attempt's error under the method's own name
    if proxied:
        for m in proxied:
            if m in errors:
                errors[f"{m} (via proxy)"] = errors.pop(m)
        if winner is not None and winner[0] in proxied:
            winner = (f"{winner[0]} (via proxy)", winner[1])
    errors.update(direct_errors)

    if unreachable:
        tried = [errors[m] for m in methods if m in errors]
        down = winner is None and tried and all(
            isinstance(e, (TimeoutError, asyncio.TimeoutError, aiohttp.ClientConnectorError))
            for e in tried)
        if down:
            # Nobody got through from elsewhere either: the host is down. Its other
            # URLs need not try again.
            reachability.mark_dead(url, f"{unreachable} Remote services timed out on it too.")
        for m in skipped:
            # Not reachable from here says nothing about the page, unless no one got
            # through from elsewhere either: a firewall that ignores this server is a
            # block, not a missing page (the proxy then often gets it)
            errors[m] = (TargetUnavailableError if down else AccessBlockedError)(
                f"Skipped: {unreachable}")

    if winner is not None:
        return await _success(url, key, *winner, errors, output_format, start_time)

    # An archive's capture of a platform's post that holds nothing usable: the live post
    if live := await _live_instead(url, session, errors, output_format, max_video_size):
        return await _success(url, key, *live, errors, output_format, start_time)

    # All methods failed
    logger.warning(f"All retrieval methods failed for URL: {url}")

    # Queue the URL with a CAPTCHA challenge for a human to decide on
    _record_challenge(domain, url, errors, output_format, methods, max_video_size)

    if partial is not None and partial.multimodal is not None:
        await postprocess_media(partial.multimodal)
    return _failure(url, output_format, errors, start_time, content=partial)


def _classify(url: str, method_name: str, content: Optional[ScrapedContent],
              output_format: OutputFormat) -> tuple[str, object]:
    """Judges what a method returned: "success", "partial" (content, but not in the
    requested format) or "error", along with the content or the exception."""
    if not content:
        # Methods are expected to raise instead of returning empty-handed
        logger.info(f"Method {method_name} returned no content for url: {url}.")
        return "error", RetrievalFailed(f"Method {method_name} returned no content.")

    _derive_markdown(content)

    # ...nor a document's raw bytes passed off as its text (Decodo hands a PDF on as is):
    # the methods that read documents come next
    if raw_document(content):
        logger.info(f"Method {method_name} returned the raw bytes of the document {url}.")
        return "error", RetrievalFailed(f"Method {method_name} returned the document's raw "
                                        f"bytes, not its text.")

    # ...nor a notice that the page is withheld from this region (a 451 page). It may
    # carry a CAPTCHA widget too, and is no CAPTCHA anybody could solve
    if notice := _region_block_notice(content):
        logger.info(f"🌍 Method {method_name} got a regional block notice for {url}.")
        return "error", RegionBlockedError(f"Method {method_name}: the page is blocked in "
                                            f"this region (\"{notice}\").")

    # ...nor a CDN's or firewall's "access denied" page: the site refused this server
    # (an AccessBlockedError, so the method is retried through the proxy, if one is in
    # use, and the chain goes on to the methods that fetch from elsewhere)
    if blocker := _access_denied_page(content):
        logger.info(f"⛔ Method {method_name} got {blocker}'s \"access denied\" page for {url}.")
        return "error", AccessBlockedError(
            f"Method {method_name}: access denied -- {blocker} refused to serve this "
            f"server the page.")

    # Ensure the method returned the actual content and not a CAPTCHA challenge
    if captcha := detect_captcha(content):
        if document_extension(url):
            # A bot check in front of a file: the browser waits it out and downloads the
            # file (see `HeadedBrowser._document()`); for any other method it is a wall,
            # not a CAPTCHA a human could usefully solve for the queue
            logger.info(f"Method {method_name} got a bot check ({captcha}) in front of the "
                        f"document {url}.")
            return "error", RetrievalFailed(f"Method {method_name} got a bot check in front "
                                            f"of the document, not the file.")
        logger.warning(f"🤖 Method {method_name} encountered a {captcha} at {url}.")
        return "error", CaptchaEncounteredError(f"Method {method_name} encountered a {captcha}.")

    # ...nor a login page or an age check in place of the content (worded without an IP
    # marker: logging in from elsewhere would not help, see `proxy.ip_blocked()`)
    if heading := login_wall(url, content):
        logger.info(f"🔒 Method {method_name} got a login page for {url}: \"{heading}\".")
        return "error", AccessBlockedError(f"Method {method_name} got a login page instead of "
                                           f"the content (\"{heading}\").")
    if phrase := age_gate(content):
        logger.info(f"🔒 Method {method_name} got an age check for {url}: \"{phrase}\".")
        return "error", AccessBlockedError(f"Method {method_name} got an age check instead of "
                                           f"the content (\"{phrase}\").")

    # ...nor only the teaser of a paywalled article
    if reason := detect_paywall(content):
        logger.info(f"💰 Method {method_name} got only the paywalled teaser of {url}: {reason}.")
        return "error", PaywallError(f"Method {method_name} could not get around the "
                                     f"paywall: {reason}.")

    # ...nor an empty page: it would count as a success and be cached, so that
    # asking again returned nothing too (seen with archive replays that never loaded)
    if _is_empty(content, output_format):
        logger.info(f"Method {method_name} returned an empty page for {url}.")
        return "error", RetrievalFailed(f"Method {method_name} returned an empty page "
                                        f"without any text or media.")

    # ...nor a page that only says it needs JavaScript, or an app's error screen (as in
    # archive captures of script-rendered pages)
    if phrase := no_content_notice(content):
        logger.info(f"Method {method_name} got a page without its content for {url}: \"{phrase}\".")
        return "error", RetrievalFailed(f"Method {method_name} got a page without its content, "
                                        f"only the notice \"{phrase}\".")

    # ...nor an archive's own "no such capture" page (Perma.cc's and the Wayback
    # Machine's replayers answer a miss with a page of their own, which scraped fine).
    # Not for the Perma.cc integration: its replay shows that page for a while also for
    # records that do have the capture (under load), so the integration judges it itself,
    # on the capture's frame, after waiting and reloading (see `PermaCC._extract_content`)
    if method_name not in ("Perma.cc", chain.label("perma_cc")) and (marker := _replay_miss(content)):
        logger.info(f"Method {method_name} got the archive's \"not archived\" page for {url}.")
        return "error", TargetUnavailableError(
            f"The archive has no capture of this page: its replay says \"{marker}\".")

    # ...nor a "not found" page served with HTTP 200 (a soft 404), live or captured by an
    # archive at a time when the page was already gone
    if title := _soft_not_found(content):
        logger.info(f"Method {method_name} got a \"not found\" page for {url}: \"{title}\".")
        return "error", TargetUnavailableError(
            f"{url} does not exist: the page that came back is titled \"{title}\".")

    if content.get(output_format) is not None:
        return "success", content

    # The method retrieved something, just not in the requested format (e.g. the X API
    # has no HTML page to offer). Keep it, but continue with the remaining methods.
    logger.info(f"Method {method_name} could not provide the content of {url} as {output_format}.")
    return "partial", content


# What sites show visitors from a region they withhold their pages from (HTTP 451),
# typically US news sites for the EU over the GDPR
REGION_BLOCK_MARKERS = (
    "451: unavailable due to legal reasons",
    "451 unavailable for legal reasons",
    "unavailable for legal reasons",
    "unavailable due to legal reasons",
    "not available in your country",
    "not available in your region",
    "is currently unavailable in most european countries",
    "from a country belonging to the european economic area",
)


def _region_block_notice(content: ScrapedContent) -> Optional[str]:
    """The marker of a regional block notice, if the content is one: a short page that
    says so. Articles quoting the phrase are long, and left alone."""
    text = (content.markdown or (str(content.multimodal) if content.multimodal else "")
            or _TAGS.sub(" ", content.html or "")).lower()
    if len(text) > 3000:
        return None
    text = " ".join(text.split())
    return next((m for m in REGION_BLOCK_MARKERS if m in text), None)


# What CDNs and web application firewalls show a visitor they refuse, by who shows it:
# each a set of phrases that must all be there. Only short pages count (see
# `_access_denied_page()`): an article about blocking quotes them in a long text.
ACCESS_DENIED_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # nbcnewyork.com: "Access Denied ... You don't have permission to access ... on this
    # server. Reference #18.d4b31402... https://errors.edgesuite.net/..."
    ("Akamai", ("you don't have permission to access", "reference #")),
    ("Akamai", ("errors.edgesuite.net",)),
    ("Imperva", ("request unsuccessful", "incapsula incident id")),
    ("Sucuri", ("sucuri website firewall", "access denied")),
    ("CloudFront", ("the request could not be satisfied", "cloudfront")),
    ("Cloudflare", ("sorry, you have been blocked", "cloudflare")),
    ("the server", ("403 forbidden",)),
    # eci.gov.in's firewall: "406 - Not Acceptable ... Request was blocked due to
    # suspicious behavior."
    ("the server", ("request was blocked due to suspicious behavior",)),
    ("the server", ("406 - not acceptable",)),
)
ACCESS_DENIED_MAX_CHARS = 2000


def _access_denied_page(content: ScrapedContent) -> Optional[str]:
    """Who refused this server the page, if the content is a CDN's or firewall's "access
    denied" page: a short page with that one's phrases (see ACCESS_DENIED_MARKERS)."""
    text = content.markdown or (str(content.multimodal) if content.multimodal else "")
    if content.html:
        text += " " + content.html[:20_000]  # The reference link may be in the markup only
    text = " ".join(text.lower().replace("\u2019", "'").split())
    visible = content.markdown or (str(content.multimodal) if content.multimodal else "") \
        or _TAGS.sub(" ", content.html or "")
    if len(" ".join(visible.split())) > ACCESS_DENIED_MAX_CHARS:
        return None
    return next((who for who, phrases in ACCESS_DENIED_MARKERS
                 if all(phrase in text for phrase in phrases)), None)


# What the replayers show for a capture they do not have: pywb (Perma.cc, and archives
# built on it) and the Wayback Machine
REPLAY_MISS_MARKERS = (
    "sorry, this page was not found in this archive",
    "archived page not found",
    "the wayback machine has not archived that url",
    "hrm. the wayback machine",
)


def _replay_miss(content: ScrapedContent) -> Optional[str]:
    """The marker of an archive's "no such capture" page, if the content is one: a short
    page without media that says so. Real pages quoting the phrase are long, or have
    media, and are left alone."""
    if content.multimodal is not None and (content.multimodal.images or content.multimodal.videos):
        return None
    text = (content.markdown or (str(content.multimodal) if content.multimodal else "")
            or _TAGS.sub(" ", content.html or "")).lower()
    if len(text) > 2000:
        return None
    return next((m for m in REPLAY_MISS_MARKERS if m in text), None)


# A page title that says the page does not exist: "Page Not Found - First Check", "404",
# "Error 404: ...", "Seite nicht gefunden", ...
_NOT_FOUND_TITLE = re.compile(
    r"^\W*(?:(?:error|fehler|erreur|errore|erro|b[łl][ąa]d)?\s*:?\s*404\b|(?:page|article|content|story)?\s*(?:could\s*not|couldn.t|cannot|can.t)"
    r"\s*be\s*found|(?:page|article|content|story)\s*(?:not\s*found|does(?:\s*not|n.t)\s*exist)|not\s*found\b"
    r"|p[aá]gina\s*(?:no\s*encontrada|n[aã]o\s*encontrada)|seite\s*nicht\s*gefunden|page\s*introuvable"
    r"|pagina\s*non\s*trovata)", re.IGNORECASE)
SOFT_404_MAX_CHARS = 6000  # A real article is longer than the page that says it is gone


def _soft_not_found(content: ScrapedContent) -> Optional[str]:
    """The title of the content if it is a "not found" page: titled so, short, and with
    next to no media. Pages that merely mention a 404 are articles, long or illustrated."""
    if content.multimodal is not None and len(content.multimodal.images) + len(content.multimodal.videos) > 2:
        return None
    if content.html:
        match = re.search(r"<title[^>]*>(.*?)</title>", content.html, re.DOTALL | re.IGNORECASE)
        title = match.group(1) if match else ""
        text = _TAGS.sub(" ", content.html)
    else:
        text = content.markdown or (str(content.multimodal) if content.multimodal else "")
        title = next((line for line in text.splitlines() if line.strip()), "")
    title = " ".join(title.replace("#", " ").split())
    if not title or len(" ".join(text.split())) > SOFT_404_MAX_CHARS or not _NOT_FOUND_TITLE.match(title):
        return None
    return title[:120]


def _derive_markdown(content: ScrapedContent) -> None:
    """Fills in the Markdown of content that only came as a multimodal sequence, as the
    integrations (TikTok, X, Telegram, ...) deliver it: the sequence's text with every
    medium referenced by hyperlink to where it came from, as in the Markdown of a web
    page, or by its ezMM reference where there is no web address to link to. So every
    method provides the "markdown" format, not just those that scrape HTML."""
    if content.markdown is not None or content.multimodal is None:
        return
    parts = []
    for element in content.multimodal:
        if isinstance(element, str):
            parts.append(element)
            continue
        source = getattr(element, "source_url", None) or ""
        if not source.startswith(("http://", "https://")):
            parts.append(element.reference)  # E.g. a file:// URI: meaningless elsewhere
        elif isinstance(element, Image):
            parts.append(f"![{element.reference}]({source})")
        else:
            parts.append(f"[{element.kind}: {element.reference}]({source})")
    content.markdown = " ".join(parts)


async def _live_instead(url: str, session: aiohttp.ClientSession, errors: dict,
                        output_format: OutputFormat, max_video_size: Optional[int]
                        ) -> Optional[tuple[str, ScrapedContent]]:
    """For an archive's URL whose capture of a platform's post held nothing usable: the
    live post, by the platform's integration, marked as such (`Capture.live`). None if
    the capture is of no platform's post, the live post cannot be had either, or the
    setting `archive_live_fallback` is off."""
    if not get_setting("archive_live_fallback", True):
        return None
    archive = DOMAIN_TO_INTEGRATION.get(get_domain(url))
    if archive is None or archive.name.lower() not in chain.ARCHIVE_INTEGRATIONS:
        return None
    try:
        capture = await archive._capture(url, session=session)
    except Exception as e:
        logger.debug(f"Could not tell what {url} captures: {type(e).__name__}: {e}")
        return None
    original = capture.original_url if capture else None
    platform = chain.platform_of(original) if original else None
    if not platform:
        return None
    logger.info(f"🔁 {archive.name} holds nothing usable at {url}; retrieving the live post "
                f"{original} with {platform} instead.")
    label = f"{platform} (live post, not the capture)"
    try:
        content = await retrieve_via_integration(preprocess_url(original), platform, session=session,
                                                 output_format=output_format,
                                                 max_video_size=max_video_size)
    except Exception as e:
        errors[label] = e
        return None
    status, result = await run_light(_classify, original, platform, content, output_format)
    if status != "success":
        errors[label] = result if status == "error" else RetrievalFailed(
            f"The live post did not provide the content as {output_format}.")
        return None
    reason = next((str(e).splitlines()[0][:200] for e in errors.values() if e and str(e)), None)
    result.capture = replace(capture, live="post",
                             remark=f"the capture failed: {reason}" if reason else None)
    return label, result


def _max_video_size_of(key) -> Optional[int]:
    """The video size limit of a retrieval, from its cache key (see `cache.cache_key`)."""
    return key[3] if key else None


async def _with_live_video(content: ScrapedContent, max_video_size: Optional[int]) -> None:
    """Adds the live video to an archive's capture of a video page that holds none
    (Archive.today never keeps videos; YouTube's streams expire), marked as such
    (`Capture.live`). Nothing if the setting `archive_live_fallback` is off."""
    capture, sequence = content.capture, content.multimodal
    if (capture is None or capture.live or sequence is None or sequence.videos
            or not capture.original_url or not chain.is_video_url(capture.original_url)
            or not get_setting("archive_live_fallback", True)):
        return
    from scrapemm.server.integrations.ytdlp import download_video_with_ytdlp
    try:
        async with aiohttp.ClientSession(headers=HEADERS) as own:
            video, _, _ = await download_video_with_ytdlp(capture.original_url, own,
                                                          max_video_size=max_video_size)
    except Exception as e:
        logger.info(f"No live video for the capture of {capture.original_url}: {type(e).__name__}: {e}")
        return
    if video is None:
        return
    logger.info(f"🔁 Added the live video of {capture.original_url} to its capture, which holds none.")
    content.multimodal = MultimodalSequence([*sequence, "\n\nThe video, from the live page now "
                                                        "(the capture holds none):", video])
    content.capture = replace(capture, live="video",
                              remark="the capture holds no video; the video is the live one, "
                                     "retrieved now from its platform.")


async def _success(url: str, key, method_name: str, content: ScrapedContent,
                   errors: dict, output_format: OutputFormat,
                   start_time: float) -> ScrapingResponse:
    logger.info(f"🎉 Successfully retrieved with method: {method_name}")
    if output_format == "multimodal":
        await _with_live_video(content, _max_video_size_of(key))
    if content.published_at is None:
        # The page's own declaration, where the source said nothing; in an archive's
        # capture, the archived page's
        content.published_at = published_from_html(content.html)
    if content.multimodal is not None:
        await postprocess_media(content.multimodal)
    # What the method captured of the page, if asked to (see `screenshot`)
    png = screenshot_module.take(content)
    image = await screenshot_module.to_image(png, url) if png and screenshot_module.wanted() else None
    response = ScrapingResponse(url=url, content=content, method=method_name, errors=errors,
                                output_format=output_format,
                                retrieval_time=time.time() - start_time, screenshot=image)
    cache.put(key, response)
    return response


async def _last_resort(url: str, key, session: aiohttp.ClientSession,
                       errors: dict, output_format: OutputFormat,
                       max_video_size: Optional[int], start_time: float,
                       archives: list[str]) -> ScrapingResponse:
    """For a URL that no live method can even try (its host is down or refuses this
    server): the archived copy, if there is one, or else the failure."""
    if winner := await _run_archives(archives, url, session, errors, output_format,
                                     max_video_size):
        return await _success(url, key, *winner, errors, output_format, start_time)
    return _failure(url, output_format, errors, start_time)


ARCHIVE_ORG = "Internet Archive"


def _segments(order: list[str]) -> list[tuple[str, list[str]]]:
    """The plan's methods as runs of the same stage, in order:
    [browser, decodo, wayback, plain_http] -> [(live, [browser, decodo]), (archive,
    [wayback]), (live, [plain_http])]."""
    segments: list[tuple[str, list[str]]] = []
    for key in order:
        stage = chain.stage_of(key)
        if segments and segments[-1][0] == stage:
            segments[-1][1].append(key)
        else:
            segments.append((stage, [key]))
    return segments


def _archive_deadline(url: str) -> Optional[float]:
    """When the archive methods of a platform URL must be done, all together (see
    PLATFORM_ARCHIVE_BUDGET); None for the open web."""
    return time.monotonic() + _platform_archive_budget() if chain.platform_of(url) else None


async def _run_archives(archives: list[str], url: str, session: aiohttp.ClientSession,
                        errors: dict, output_format: OutputFormat,
                        max_video_size: Optional[int],
                        deadline: Optional[float] | str = "new") -> Optional[tuple[str, ScrapedContent]]:
    """Archive methods, strictly one after another, until one yields the page. Returns
    (method label, content), or None; failures are filed into `errors`. Each outcome is
    judged like a live method's, so an archived CAPTCHA or paywall teaser does not count
    either. `deadline` is the platform budget's end (shared by all archive methods of a
    retrieval), by default one starting now."""
    platform = chain.platform_of(url)
    if deadline == "new":
        deadline = _archive_deadline(url)
    for key in archives:
        name = chain.label(key)
        if key == "wayback":
            archive = _wayback
        elif key == "perma_cc":
            archive = _perma_cc
        else:
            errors[name] = NotImplementedError(f"No archive method '{key}'.")
            continue
        # In one of the archive method's slots; waiting for it counts against the deadline
        routine = _in_slot(key, archive, url, session, errors, output_format, max_video_size)
        try:
            if deadline is None:
                content = await routine
            elif (remaining := deadline - time.monotonic()) <= 0:
                routine.close()
                errors[name] = RetrievalFailed(
                    f"Not tried: the {_platform_archive_budget():.0f} s for archived copies of "
                    f"{platform} URLs were used up.")
                continue
            else:
                content = await asyncio.wait_for(routine, remaining)
        except asyncio.TimeoutError:
            errors[name] = RetrievalFailed(
                f"{name} did not deliver within the {_platform_archive_budget():.0f} s allowed "
                f"for archived copies of {platform} URLs.")
            continue
        except Exception as e:
            logger.warning(f"Archive method {name} failed for {url}: {type(e).__name__}: {e}")
            errors[name] = e
            continue
        if content is None:
            continue
        if title := _soft_not_found(content):
            # The capture is of the page's "not found" page (recorded with HTTP 200)
            logger.info(f"Rejected {name}'s copy of {url}: it is a \"not found\" page, \"{title}\".")
            errors[name] = TargetUnavailableError(
                f"{name}'s capture of {url} is a \"not found\" page (\"{title}\").")
            continue
        if platform and (problem := _unusable_platform_copy(url, platform, content)):
            logger.info(f"Rejected {name}'s copy of {url}: {problem}")
            errors[name] = _rejection(problem, errors)
            continue
        return name, content
    return None


async def _in_slot(key: str, routine: Callable[..., Coroutine], *args, **kwargs):
    """`routine(*args, **kwargs)`, run in one of the method's slots (see `slots`). Takes
    the function rather than its coroutine: a coroutine whose task is cancelled while
    waiting for the slot would never be awaited."""
    async with slots.hold(key):
        with collecting_omitted() as omitted:
            return _with_omitted(await routine(*args, **kwargs), omitted)


def _with_omitted(content, omitted: list):
    """The content, with the media its attempt left out (see `report_omitted()`)."""
    if omitted and isinstance(content, ScrapedContent):
        content.omitted_media = [*content.omitted_media,
                                 *(m for m in omitted if m not in content.omitted_media)]
    return content


# Seconds the archive stage may take for a platform URL, all archives together. Its
# integration has already failed, mostly for good (a removed post, a bot check), and an
# archive of a platform page seldom holds the content: better an answer in under a minute
# than a replay of a YouTube page for minutes.
PLATFORM_ARCHIVE_BUDGET = 45.0


def _platform_archive_budget() -> float:
    return float(get_setting("platform_archive_budget", PLATFORM_ARCHIVE_BUDGET))


# Visible text of a platform's login or consent page, lower case. Checked in archived
# copies of platform URLs only, where such a page is what the archive captured instead of
# the content.
LOGIN_WALL_MARKERS = (
    "you must log in to continue", "log in to continue", "log into facebook",
    "log in or sign up to view", "see more on facebook",
    "before you continue to youtube", "consent.youtube.com",
    "confirm you're not a bot", "confirm you\u2019re not a bot",
    "log in to instagram", "sign up to see photos and videos",
    "log in to tiktok", "don't miss what's happening",
)


def _unusable_platform_copy(url: str, platform: str,
                            content: ScrapedContent) -> Optional[str]:
    """Why an archived copy of a platform URL is not the platform's content, or None if it
    is: it must carry a video for a video URL, some image or video otherwise, and must not
    be a login or consent page."""
    images, videos = _media_counts(content)
    text = (content.markdown or (str(content.multimodal) if content.multimodal else "")).lower()
    if marker := next((m for m in LOGIN_WALL_MARKERS if m in text), None):
        return f"the archived copy shows {platform}'s login or consent page (\"{marker}\")."
    if chain.is_video_url(url):
        if not videos:
            return f"the archived copy of this {platform} video lacks the video."
    elif not images and not videos:
        return (f"the archived copy carries none of the {platform} post's media, so it is "
                f"most likely a login wall.")
    return None


def _media_counts(content: ScrapedContent) -> tuple[int, int]:
    """(images, videos) in the content: the downloaded media for multimodal output, the
    media referenced in the HTML or Markdown otherwise."""
    if content.multimodal is not None:
        return len(content.multimodal.images), len(content.multimodal.videos)
    markup = content.html or content.markdown or ""
    videos = len(re.findall(r"<video\b|\.mp4\b|\[video:", markup, re.I))
    images = len(re.findall(r"<img\b|!\[", markup, re.I))
    return images, videos


def _rejection(problem: str, errors: dict) -> Exception:
    """The error that records a rejected archived copy. Unavailable ("yellow") when nothing
    else explains the failure; a mere RetrievalFailed when a method already found the
    target unavailable, so that finding -- the integration's own, typically -- stays the
    decisive one (see `scrapemm.common.outcome`)."""
    from scrapemm.common.outcome import UNAVAILABLE_KINDS, _error_type
    message = problem[0].upper() + problem[1:]
    if any(_error_type(e) in UNAVAILABLE_KINDS for e in errors.values()):
        return RetrievalFailed(message)
    return AccessBlockedError(message)


async def _wayback(url: str, session: aiohttp.ClientSession, errors: dict,
                   output_format: OutputFormat,
                   max_video_size: Optional[int]) -> Optional[ScrapedContent]:
    """The newest capture of the URL in the Wayback Machine, retrieved through the
    Internet Archive integration. A failure is filed into `errors`; no capture at all is
    None without an error, as nothing went wrong."""
    name = chain.label("wayback")
    snapshot = await _latest_wayback_snapshot(url, session)
    if snapshot is None:
        return None
    logger.info(f"Trying the Wayback Machine's capture of {url}: {snapshot}.")
    try:
        content = await retrieve_via_integration(snapshot, integration_name=ARCHIVE_ORG,
                                                 session=session, output_format=output_format,
                                                 max_video_size=max_video_size)
    except Exception as e:
        errors[name] = e
        return None
    status, result = await run_light(_classify, snapshot, name, content, output_format)
    if status == "success":
        return result
    errors[name] = result if status == "error" else RetrievalFailed(
        f"The snapshot {snapshot} did not provide the content as {output_format}.")
    return None


async def _perma_cc(url: str, session: aiohttp.ClientSession, errors: dict,
                    output_format: OutputFormat,
                    max_video_size: Optional[int]) -> Optional[ScrapedContent]:
    """The newest existing Perma.cc archive of the URL, found through Perma.cc's Memento
    TimeMap and retrieved through the Perma.cc integration (see
    `integrations.perma_cc.retrieve_archived_copy()`). No archive is None without an error:
    it says nothing about the page, so the chain simply moves on to the next archive.
    Other failures (a rate limit, an archive that would not load) go into `errors`."""
    from scrapemm.server.integrations.perma_cc import retrieve_archived_copy
    name = chain.label("perma_cc")
    try:
        content = await retrieve_archived_copy(url, session, output_format=output_format,
                                               max_video_size=max_video_size)
    except TargetUnavailableError:
        return None  # Perma.cc has no archive of this URL
    except Exception as e:
        errors[name] = e
        return None
    status, result = await run_light(_classify, url, name, content, output_format)
    if status == "success":
        return result
    errors[name] = result if status == "error" else RetrievalFailed(
        f"The Perma.cc archive did not provide the content as {output_format}.")
    return None


async def _latest_wayback_snapshot(url: str, session: aiohttp.ClientSession) -> Optional[str]:
    """The URL of the most recent successful (HTTP 200) capture of `url`, if any.

    Asks both of the Wayback Machine's indexes at once, as each misses what the other
    finds: the availability API had no capture of a thip.media page that CDX listed,
    and CDX regularly takes longer than half a minute to answer, or answers with its
    "Temporarily Offline" page. CDX matches the URL regardless of scheme, `www.` and a
    trailing slash; the availability API does not, so it is asked for the other `www.`
    form too if nothing turned up. Answers are cached for a while, and only a couple of
    lookups run at once, so a batch of failing URLs does not flood archive.org (which
    rate-limits with HTTP 429) or crowd out the Internet Archive integration."""
    query = re.sub(r"^https?://", "", url)  # With the scheme, the API often finds nothing
    key = _wayback_key(query)
    if (cached := _wayback_cache.get(key)) and cached[0] > time.monotonic():
        return cached[1]
    if time.monotonic() < _wayback_backoff[0]:
        return None  # Rate-limited a moment ago: give archive.org a rest

    async with _wayback_gate:
        found, answered = [], True
        for result in await asyncio.gather(_wayback_available(query, session),
                                           _wayback_cdx(query, session)):
            answered &= result is not _FAILED
            if result and result is not _FAILED:
                found.append(result)
        if not found:
            other = query[4:] if query.startswith("www.") else f"www.{query}"
            result = await _wayback_available(other, session)
            answered &= result is not _FAILED
            if result and result is not _FAILED:
                found.append(result)

    snapshot = None
    if found:
        timestamp, original = max(found)  # The newest
        snapshot = f"https://web.archive.org/web/{timestamp}/{original}"
    if snapshot or answered:  # Not a lookup that failed: that one is worth repeating
        ttl = (get_setting("wayback_hit_ttl", WAYBACK_HIT_TTL) if snapshot
               else get_setting("wayback_miss_ttl", WAYBACK_MISS_TTL))
        _wayback_cache[key] = (time.monotonic() + ttl, snapshot)
    return snapshot


WAYBACK_TIMEOUT = aiohttp.ClientTimeout(total=20)
WAYBACK_HIT_TTL = 60 * 60
WAYBACK_MISS_TTL = 10 * 60
WAYBACK_BACKOFF = 60  # Seconds without lookups after archive.org answered HTTP 429
_wayback_gate = asyncio.Semaphore(2)
_wayback_cache: dict[str, tuple[float, Optional[str]]] = {}
_wayback_backoff = [0.0]
_FAILED = object()  # A lookup that got no valid answer, as opposed to "no capture"


def _wayback_key(query: str) -> str:
    """The form under which a URL's lookup is cached: variants CDX treats as one."""
    query = query.lower()
    return (query[4:] if query.startswith("www.") else query).rstrip("/")


async def _wayback_json(endpoint: str, params: dict, session: aiohttp.ClientSession):
    """GETs a JSON answer from archive.org, or `_FAILED`. A rate limit (429), a server
    error or a non-JSON body (the "Temporarily Offline" page) is retried once, after a
    short pause (a timeout is not); a second 429 suspends all lookups for WAYBACK_BACKOFF seconds."""
    for attempt in range(2):
        try:
            async with session.get(endpoint, params=params, timeout=WAYBACK_TIMEOUT) as response:
                if response.status == 200:
                    try:
                        return await response.json(content_type=None)
                    except ValueError:
                        problem = "a page that is not JSON (archive.org offline?)"
                else:
                    problem = f"HTTP {response.status}"
                    if response.status == 429 and attempt:
                        _wayback_backoff[0] = (time.monotonic()
                                               + get_setting("wayback_backoff", WAYBACK_BACKOFF))
                    elif 400 <= response.status < 500 and response.status != 429:
                        break  # Asking again will not change that
        except asyncio.TimeoutError:
            # Already cost the full timeout: another go would only double that
            logger.debug(f"Wayback lookup {endpoint} for {params.get('url')} timed out.")
            break
        except Exception as e:
            problem = f"{type(e).__name__}: {e}"
        logger.debug(f"Wayback lookup {endpoint} for {params.get('url')} got {problem}.")
        if not attempt:
            await asyncio.sleep(3)
    return _FAILED


async def _wayback_available(query: str, session: aiohttp.ClientSession):
    """(timestamp, original URL) of the capture the availability API names, None if it
    names none, or `_FAILED`."""
    data = await _wayback_json("https://archive.org/wayback/available", {"url": query}, session)
    if data is _FAILED or not isinstance(data, dict):
        return _FAILED
    closest = (data.get("archived_snapshots") or {}).get("closest") or {}
    match = re.match(r"https?://web\.archive\.org/web/(\d+)/(.+)", closest.get("url") or "")
    if closest.get("available") and str(closest.get("status")) == "200" and match:
        return match.group(1), match.group(2)
    return None


async def _wayback_cdx(query: str, session: aiohttp.ClientSession):
    """(timestamp, original URL) of the newest HTTP 200 capture in the CDX index, None if
    there is none, or `_FAILED`. Filtered here rather than by the server: its `filter`
    makes it scan far more slowly."""
    params = {"url": query, "limit": "-10", "output": "json", "fl": "timestamp,original,statuscode"}
    rows = await _wayback_json("https://web.archive.org/cdx/search/cdx", params, session)
    if rows is _FAILED or not isinstance(rows, list):
        return _FAILED
    captures = [(row[0], row[1]) for row in rows[1:] if len(row) == 3 and row[2] == "200"]
    return max(captures) if captures else None


def _record_outcome(method_name: str, status: str, payload, errors: dict, partial,
                    output_format: OutputFormat):
    """Files one method's outcome into the error dict / partial content.
    Returns the (possibly updated) partial content."""
    if status == "partial":
        if output_format == "html":
            # The only format a method can lack: Markdown is derived from the sequence
            message = (f"Method {method_name} has no HTML page to offer (it retrieves the "
                       f"content through an API or a player); request 'markdown' or "
                       f"'multimodal' instead.")
        else:
            message = f"Method {method_name} did not provide the content as {output_format}."
        errors[method_name] = RetrievalFailed(message)
        return partial or payload
    errors[method_name] = payload
    return partial


async def _run_methods_sequentially(
        methods: list[str],
        evaluate: Callable[[str], Coroutine],
        output_format: OutputFormat,
) -> tuple[Optional[tuple[str, ScrapedContent]], dict, Optional[ScrapedContent]]:
    """Runs the methods strictly one after another, stopping at the first success."""
    errors: dict[str, Optional[Exception]] = {}
    partial = None

    for method_name in methods:
        status, payload = await evaluate(method_name)
        if status == "success":
            return (method_name, payload), errors, partial
        partial = _record_outcome(method_name, status, payload, errors, partial, output_format)
        if isinstance(payload, TargetUnavailableError):
            break  # Not worth trying other methods

    return None, errors, partial


async def _run_methods_hedged(
        methods: list[str],
        evaluate: Callable[[str], Coroutine],
        delay: float,
        output_format: OutputFormat,
) -> tuple[Optional[tuple[str, ScrapedContent]], dict, Optional[ScrapedContent]]:
    """Runs the methods with hedging: each method gets `delay` seconds of head start
    before the next one is launched alongside it, and a method that fails early hands
    over immediately. The first success wins and the remaining methods are cancelled.

    This trades duplicated work for latency: a method that is merely slow no longer
    forces every later method to wait for its full timeout budget.
    """
    errors: dict[str, Optional[Exception]] = {}
    partial = None
    winner = None
    remaining = list(methods)
    pending: dict[asyncio.Task, str] = {}

    try:
        while remaining or pending:
            if remaining:
                method_name = remaining.pop(0)
                pending[asyncio.create_task(evaluate(method_name))] = method_name

            # Wait for the head start to elapse, or indefinitely once everything is running
            done, _ = await asyncio.wait(
                pending, timeout=delay if remaining else None,
                return_when=asyncio.FIRST_COMPLETED,
            )

            for task in done:
                method_name = pending.pop(task)
                try:
                    status, payload = task.result()
                except asyncio.CancelledError:
                    continue
                except (DiskFull, sqlite3.OperationalError):
                    raise  # Fatal, just as it is when the methods run sequentially
                except Exception as e:  # Should not happen: evaluate() catches its own
                    errors[method_name] = e
                    continue

                if status == "success":
                    winner = (method_name, payload)
                    break

                partial = _record_outcome(method_name, status, payload, errors, partial,
                                          output_format)
                if isinstance(payload, TargetUnavailableError):
                    remaining.clear()  # Not worth launching further methods

            if winner is not None:
                break

    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    return winner, errors, partial


_TAGS = re.compile(r"<(script|style|noscript)\b.*?</\1>|<[^>]+>", re.DOTALL | re.IGNORECASE)


def _is_empty(content: ScrapedContent, output_format: OutputFormat) -> bool:
    """Whether the content in the requested format carries neither text nor media."""
    value = content.get(output_format)
    if value is None:
        return False  # Not provided at all: judged as "partial" elsewhere
    if output_format == "html":
        html = str(value)
        return not _TAGS.sub(" ", html).strip() and not re.search(r"<(img|video)\b", html, re.I)
    # Media items render as references like <image:12>, so they count as content
    return not str(value).strip()


PLAIN_HTTP = "Plain HTTP"


async def _plain_http(url: str, session: aiohttp.ClientSession, output_format: OutputFormat,
                      max_video_size: Optional[int]) -> ScrapedContent:
    """GETs the page directly, as static HTML. The last resort for the open web: scraping
    services refuse some domains outright (Decodo: gov.ru) or fail where a plain request
    goes through (archive.premier.gov.ru, which Firecrawl could not load). Its result goes
    through the same checks as any method's, so a bot page or an empty JavaScript shell
    does not count as content."""
    status, content_type, data, final_url, encoding = await _plain_get(url, session)
    if status in (404, 410):
        raise TargetUnavailableError(f"{url} does not exist on the live site "
                                     f"(HTTP {status}).")
    if status != 200:
        if status == 451:
            raise RegionBlockedError(f"{url} is blocked in this server's region "
                                     f"(HTTP 451).")
        raise RetrievalFailed(f"A plain request got HTTP {status}.")
    if is_document_content_type(content_type):
        # A PDF, a spreadsheet: read into text (see `download.documents`)
        name = urlsplit(final_url).path.rstrip("/").rsplit("/", 1)[-1]
        if content := await asyncio.to_thread(documents_to_content, data, name, content_type, url):
            logger.info(f"📄 {url} is a {content_type.split(';')[0]} document; read it into text.")
            return content
        raise UnsupportedDomainError(f"{url} is a {content_type.split(';')[0]} document, "
                                     f"a type scrapeMM does not extract text from.")
    if "html" not in content_type:
        raise RetrievalFailed(f"A plain request got {content_type}, not a web page.")
    html = data.decode(encoding or "utf-8", errors="replace")
    if _is_javascript_shell(html):
        raise RetrievalFailed(f"A plain request got an empty page: {url} builds its content "
                              f"with JavaScript.")
    return await to_scraped_content(html, session=session, output_format=output_format,
                                    url=final_url, max_video_size=max_video_size)


def _is_javascript_shell(html: str) -> bool:
    """Whether the page's body carries no text or media: a single-page app's shell, whose
    content only a browser builds. Its <title> alone would otherwise count as the page's
    text (youturn.in came back as "Youturn | fact check")."""
    soup = BeautifulSoup(html, "html.parser")
    if soup.body is None:
        return False
    for element in soup.body(["script", "style", "noscript"]):
        element.decompose()
    return not soup.body.get_text(strip=True) and soup.body.find(["img", "video", "iframe"]) is None


async def _plain_get(url: str, session: aiohttp.ClientSession
                     ) -> tuple[int, str, bytes, str, Optional[str]]:
    """GETs the URL: status, content type, body (only of a 200), final URL and encoding.
    Through the attempt's proxy, if any: aiohttp for an HTTP proxy, curl_cffi for a SOCKS
    one, which aiohttp cannot use."""
    if proxy.wants_curl():
        from scrapemm.server.download.requests import curl_get
        response = await curl_get(url, headers=HEADERS, impersonate="chrome124", timeout=30,
                                  allow_redirects=True, cookies=site_cookies(url))
        return (response.status_code, response.headers.get("content-type", "text/html"),
                response.content if response.status_code == 200 else b"", str(response.url),
                getattr(response, "encoding", None))
    async with session.get(url, headers=HEADERS, allow_redirects=True,
                           timeout=aiohttp.ClientTimeout(total=30), cookies=site_cookies(url),
                           proxy=proxy.aiohttp_proxy()) as response:
        content_type = response.headers.get("content-type", "text/html")
        data = await response.read() if response.status == 200 else b""
        encoding = None
        if data and "html" in content_type:
            try:
                encoding = response.get_encoding()
            except Exception:  # No charset to tell: decoded as UTF-8
                pass
        return response.status, content_type, data, str(response.url), encoding


async def _cloudflare_fallback(url: str, domain: str, session: aiohttp.ClientSession,
                               errors: dict[str, Optional[Exception]],
                               output_format: OutputFormat,
                               max_video_size: Optional[int]) -> Optional[ScrapedContent]:
    """Last resort for a URL behind a Cloudflare challenge when the Browser method was not
    among the methods tried (e.g. a domain routed to Firecrawl or Decodo only): the
    browser gets past the challenge where scraping services cannot (see
    `HeadedBrowser._pass_cloudflare()`). Those services do not even report the challenge
    as one -- Firecrawl fails with a 500, Decodo with a 400 -- so whether it is one is
    asked of Cloudflare itself. Its failure is filed into `errors`; a challenge it could
    not pass then goes to the CAPTCHA queue like any other."""
    if domain in DOMAIN_TO_INTEGRATION or not is_enabled(BROWSER):
        return None  # Integrations handle their domains' checks themselves
    if not await _behind_cloudflare_challenge(url, session, errors):
        return None

    logger.info(f"☁️ {url} is behind a Cloudflare challenge; trying the browser.")
    try:
        content = await _in_slot(BROWSER, browser._get, url, output_format=output_format,
                                 max_video_size=max_video_size)
    except Exception as e:
        errors[BROWSER] = e
        return None
    if captcha := await run_light(detect_captcha, content):
        errors[BROWSER] = CaptchaEncounteredError(
            f"Method {BROWSER} encountered a {captcha}.")
        return None
    if content.get(output_format) is None:
        errors[BROWSER] = RetrievalFailed(
            f"Method {BROWSER} did not provide the content as {output_format}.")
        return None
    return content


async def _behind_cloudflare_challenge(url: str, session: aiohttp.ClientSession,
                                       errors: dict[str, Optional[Exception]]) -> bool:
    """Whether a method saw a Cloudflare challenge, or Cloudflare answers with one now:
    it marks its challenge responses with `cf-mitigated: challenge`."""
    if any(isinstance(e, CaptchaEncounteredError) and "cloudflare" in str(e).lower()
           for e in errors.values()):
        return True
    try:
        async with session.get(url, headers=HEADERS, allow_redirects=True,
                               timeout=aiohttp.ClientTimeout(total=10)) as response:
            return response.headers.get("cf-mitigated", "").lower() == "challenge"
    except Exception:
        return False


def _record_challenge(domain: str, url: str, errors: dict[str, Optional[Exception]],
                      output_format: OutputFormat, methods: list[str],
                      max_video_size: Optional[int]) -> None:
    """Opens (or joins) a CAPTCHA challenge for the domain if a method ran into one.
    A human decides on it in the web UI: solve it, or discard it -- which blacklists the
    domain, as used to happen straight away. Integrations that queue their own gated
    requests (Archive.today) are left to do so.

    Only a CAPTCHA the shared browser met counts (the Browser method's, or a browser-
    based integration's): a human solves it in that browser, and the clearance helps
    nothing else. Firecrawl's or Decodo's CAPTCHAs used to queue domains that the
    browser's own Cloudflare solver passes -- thip.media, after the browser merely timed
    out once -- and every later URL of those domains then failed at once, for hours."""
    error = next((e for m, e in errors.items() if isinstance(e, CaptchaEncounteredError)
                  and (m == BROWSER or m in INTEGRATION_NAMES)), None)
    if error is None:
        return
    integration = DOMAIN_TO_INTEGRATION.get(domain)
    if getattr(integration, "handles_captchas", False):
        return
    challenges.store.record(domain, url, _captcha_name(error), output_format, methods,
                            max_video_size)


def _captcha_name(error: Exception) -> str:
    """"Method X encountered a Cloudflare challenge." -> "Cloudflare challenge"."""
    message = str(error)
    if " encountered a " in message:
        return message.split(" encountered a ", 1)[1].split(" at ")[0].rstrip(".")
    return "CAPTCHA"


def _local_methods() -> set[str]:
    """The methods that fetch pages from this server's own network, so that a host this
    server cannot connect to is out of their reach: the browser, plain requests, and
    Firecrawl when it is self-hosted (on this machine or its private network)."""
    local = {BROWSER, PLAIN_HTTP}
    instances = fire.firecrawl_urls or configured_firecrawl_urls()
    if all(_is_private_host(urlsplit(u).hostname or "") for u in instances):
        local.add("firecrawl")
    return local


def _is_private_host(host: str) -> bool:
    if host == "localhost" or "." not in host:  # Also Docker service names
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def _failure(url: str, output_format: OutputFormat, errors: dict[str, Optional[Exception]],
             start_time: float, content: ScrapedContent | None = None) -> ScrapingResponse:
    """Constructs the ScrapingResponse for a URL that could not be retrieved in the
    requested format. Any content that was retrieved nevertheless is kept."""
    return ScrapingResponse(url=url, content=content, errors=errors, output_format=output_format,
                            retrieval_time=time.time() - start_time)


async def _execute(
        url: str, method_to_routine: Callable[[str], Coroutine], method_name: str,
        session: aiohttp.ClientSession, attempts_remaining: int = 1,
) -> ScrapedContent | Exception | None:
    """Executes a retrieval routine in one of its method's slots (see `slots`) and
    handles exceptions. If an error occurred, returns the exception object in place of
    the result."""
    try:
        async with slots.hold(slot_key(method_name)):
            # The factory is applied only now: its coroutine would never be awaited if
            # the task were cancelled while waiting for the slot. The media it leaves out
            # are its own: a method running beside it reports into a list of its own.
            with collecting_omitted() as omitted:
                return _with_omitted(await method_to_routine(method_name), omitted)

    except NotImplementedError as e:
        logger.info("Reached a method that is not implemented.", exc_info=True)
        return e

    except sqlite3.OperationalError as e:
        if str(e) == "attempt to write a readonly database":
            logger.error("ezMM database is read-only! Please check the database.")
            raise
        else:
            logger.warning(f"DB error while retrieving with method {method_name}.", exc_info=True)
            return e

    except (TimeoutError, PlaywrightTimeoutError) as e:
        logger.warning(f"Timeout while retrieving with method {method_name}: {e}")
        # asyncio's timeouts say nothing: the response's error must say what timed out
        return e if str(e) else TimeoutError(f"{method_name} got no answer from the site in time.")

    except OSError as e:
        if "Disk is full" in str(e):
            logger.critical("❌ Disk is full! Please free up space and try again. Aborting.")
            raise DiskFull()
        return e

    except RetrievalFailed as e:
        logger.debug(f"Retrieval of {url} with method '{method_name}' failed with {e}.")
        return e

    except AccessBlockedError as e:
        logger.debug(f"Method '{method_name}' was prevented from accessing {url}: {e}")
        return e

    except CaptchaEncounteredError as e:
        logger.warning(f"🤖 Method '{method_name}' encountered a CAPTCHA at {url}: {e}")
        return e

    except TargetUnavailableError as e:
        logger.debug(f"Method '{method_name}' cannot reach target {url}: {e}")
        return e

    except RateLimitError as e:
        logger.warning(f"⚠️ Rate limit reached for {method_name}: {e}")
        return e

    except QuotaExceededError as e:
        logger.error(f"❌ Quota exceeded for {method_name}! {e}")
        return e

    except PlaywrightError as e:
        if attempts_remaining > 0 and (
                "ERR_NETWORK_CHANGED" in str(e)
                or "ECONNREFUSED" in str(e)
                or isinstance(e, TargetClosedError)
        ):
            return await _execute(url, method_to_routine, method_name, session, attempts_remaining - 1)
        else:
            return e

    except Exception as e:
        from scrapemm.common.outcome import UNAVAILABLE_KINDS, _error_type
        if _error_type(e) in UNAVAILABLE_KINDS:
            # A known verdict about the target (e.g. Decodo refusing a domain as
            # unsupported): one line says it all, a traceback would be noise
            logger.info(f"Method {method_name} for {url}: {type(e).__name__}: {e}")
        else:
            logger.warning(f"Error while retrieving with method {method_name}.", exc_info=True)
        return e


def slot_key(method_name: str) -> str:
    """The slots' key of a method named as responses name it: "Plain HTTP" ->
    "plain_http", "Facebook" -> "facebook" (see `slots`)."""
    return chain.key_of(method_name).lower()


def resolve_best_methods(url: str, allowed_methods: Literal["auto"] | list[str]) -> list[str]:
    """The methods that will be tried for this URL, live ones first, by the names
    responses give them (see `chain.resolve()`)."""
    return [chain.label(m) for m in chain.resolve(url, allowed_methods).methods]


async def postprocess_media(result: MultimodalSequence):
    """Ensure all media are located in the default ezmm directory (no temp files)
    and transcode all videos into a format suitable for browser playback.

    Both steps touch the file system and run FFmpeg, so they are kept off the event
    loop: otherwise one video would stall every retrieval running concurrently.
    """
    await asyncio.to_thread(_relocate_items, result)
    from scrapemm.server.environment import ffmpeg_available
    if ffmpeg_available:
        await asyncio.gather(*(normalize_video(video) for video in result.videos))


# Relocations one at a time: the same item may be on several pages retrieved at once,
# and two threads moving its file both found it at its old path -- the second failed its
# whole retrieval (perma.cc/N8MR-NS96, in a test run). They are renames, so this is cheap.
_relocate_lock = threading.Lock()


def _relocate_items(result: MultimodalSequence):
    """Moves every item into the ezmm registry directory."""
    with _relocate_lock:
        for item in result.unique_items():
            try:
                item.relocate(move_not_copy=True)
            except FileNotFoundError:
                # Moved already, by another instance of the item (or another process)
                target = item._default_file_path()
                if not target.exists():
                    raise
                item.file_path = target
                item_registry.update_file_path(item)
