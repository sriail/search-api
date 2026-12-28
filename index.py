"""Bing search JSON API for Cloudflare Python Workers.

GET /api/search/q=<query>&results=<n>     (parameters in the path)
GET /api/search?q=<query>&results=<n>     (standard form)
"""

import asyncio
import base64
import binascii
import html
import ipaddress
import json
import re
import time
import traceback
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from js import AbortSignal, HTMLRewriter, Object, fetch as js_fetch
from js import Response as JsResponse
from pyodide.ffi import JsException, create_proxy, to_js
from workers import Response, WorkerEntrypoint

# --------------------------------------------------------------------------------------
# Bing markup. When Bing changes its pages, this is the part to update.
# Where a field lists alternatives, the first match in the page that yields a value wins.
# --------------------------------------------------------------------------------------
RESULT = "#b_results > li.b_algo"  # organic results only: ads and answer boxes use other classes
TITLE_SELECTORS = ("h2",)
LINK_SELECTORS = ("h2 a[href]",)
DESCRIPTION_SELECTORS = (".b_caption p", "p.b_algoSlug", ".b_caption .acf-link__label")
DESCRIPTION_END_SELECTORS = ("a.b_algoReadMore",)  # "Read more" link inside the description
PATHWAY_SELECTORS = ("cite",)
FAVICON_SELECTORS = (".tpic [data-src]", ".tpic img[src]")
NO_RESULTS_SELECTORS = ("#b_results > li.b_no",)

# Bing's grey globe, served when it has no icon for a site.
GENERIC_ICON_IDS = ("ODLS.A2450BEC-5595-40BA-9F13-D9EC6AB74B9F",)

# Regex fallbacks, applied to one result's HTML for fields the selectors missed.
RESULT_START_RE = re.compile(r'<li\b[^>]*\bclass="b_algo\b')
FALLBACK_RES = {
    "href": re.compile(r'<a\b[^>]*\bhref="([^"]*(?:/ck/a\?|://)[^"]*)"', re.S),
    "title": re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.S),
    "pathway": re.compile(r"<cite\b[^>]*>(.*?)</cite>", re.S),
    "description": re.compile(r"<p\b[^>]*>(.*?)(?:<a\b[^>]*b_algoReadMore|</p>)", re.S),
}
# The page number Bing highlights in its pager. Only "1" is meaningful to us: further in, the
# number does not follow `first` exactly (first=31 and first=41 can both say page 4).
ACTIVE_PAGE_RE = re.compile(rb'aria-label="Page (\d+)"\s+class="sb_pagS')
# Id of the page 1 response, which Bing puts in its own links to later pages.
PAGE_ONE_ID_RE = re.compile(rb"[?&;]FPIG=(\w+)")
# Click id that Bing adds to some destinations. It is new on every request, so leaving it in would
# make the same result look like a different URL on each page.
TRACKING_RE = re.compile(r"(?<=[?&])msockid=[^&#]*&?")
CHALLENGE_RE = re.compile(r"captcha|verify you are (?:a )?human|unusual traffic|one last step", re.I)

# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------
BING_URL = "https://www.bing.com/search"
# `first` is a 1-based result offset. Bing's own "Page 2" link is first=11, so starting at 11
# would skip the top ten.
FIRST_START = 1
PAGE_SIZE = 10
MAX_PAGES = 15
MAX_IN_FLIGHT = 6
FETCH_TIMEOUT_MS = 8000
DEFAULT_RESULTS = 10
MAX_RESULTS = 100
MAX_QUERY_LENGTH = 500

# The user agent matters. Measured in December 2026: with Chrome's or Firefox's, Bing repeats page 1
# for some pages, and with Edge 156 page 1 holds only 2-8 results. Edge 143 gives a steady 10.
BING_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
# From page 2 on, Bing adds "DS=1" to this cookie. Sending that back makes the next request return
# page 1 again (measured December 2026), so the value set by page 1 is kept.
KEEP_FIRST_COOKIES = ("SRCHUSR",)
ROUTE = "/api/search"


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------------------
# Text and links
# --------------------------------------------------------------------------------------
def clean(raw):
    """Unescape entities and collapse whitespace."""
    return " ".join(html.unescape(raw).split())


def strip_tags(raw):
    return clean(re.sub(r"<[^>]+>", "", raw))


def is_http(url):
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def decode_link(href):
    """Return the real destination of a result link, or "" if there is none."""
    try:
        url = urljoin(BING_URL, html.unescape(href).strip())
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (host == "bing.com" or host.endswith(".bing.com")) and parts.path.startswith("/ck/"):
            token = parse_qs(parts.query).get("u", [""])[0]
            if not token.startswith("a1"):
                return ""
            token = token[2:]
            url = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
    except (ValueError, binascii.Error):  # UnicodeDecodeError is a ValueError
        return ""
    url, removed = TRACKING_RE.subn("", url)
    if removed:
        url = re.sub(r"[?&](?=#|$)", "", url, count=1)
    return url if is_http(url) else ""


def pick_favicon(src, page_url):
    """Bing's icon if it is a real one, otherwise Google's favicon service."""
    icon = html.unescape(src).strip()
    if icon.startswith("//"):
        icon = "https:" + icon
    if is_http(icon) and not any(generic in icon for generic in GENERIC_ICON_IDS):
        return icon
    return "https://www.google.com/s2/favicons?" + urlencode(
        {"domain": urlsplit(page_url).hostname, "sz": 64}
    )


# --------------------------------------------------------------------------------------
# Parsing. Everything here is created per page, so concurrent pages never share state.
# --------------------------------------------------------------------------------------
class PageState:
    def __init__(self):
        self.records = []
        self.no_results = False

    def open_record(self, _element):
        self.records.append(
            {"href": "", "icon": "", "title": [], "description": [], "pathway": [], "owner": {}}
        )

    def mark_no_results(self, _element):
        self.no_results = True


class ElementHandler:
    def __init__(self, callback):
        self.element = callback


class AttributeHandler:
    """Stores the first non-empty attribute among `names`."""

    def __init__(self, state, field, names):
        self.state, self.field, self.names = state, field, names

    def element(self, element):
        record = self.state.records[-1]
        if not record[self.field]:
            for name in self.names:
                value = element.getAttribute(name)
                if value:
                    record[self.field] = value
                    return


class TextHandler:
    """Collects an element's text, nested tags included.

    Text arrives in arbitrary chunks that can even split an entity such as `&amp;`, so the raw
    chunks are only joined and unescaped once the page is complete. When several selectors match,
    "owner" makes sure only one of them writes to the field.
    """

    def __init__(self, state, field):
        self.state, self.field = state, field

    def element(self, _element):
        record = self.state.records[-1]
        if not "".join(record[self.field]).strip():
            record["owner"][self.field] = self
        elif record["owner"].get(self.field) is self:
            record["owner"][self.field] = None  # a second match: keep only the first

    def text(self, chunk):
        record = self.state.records[-1]
        if record["owner"].get(self.field) is self:
            record[self.field].append(chunk.text)


async def parse_page(buffer):
    """Parse one Bing page. Returns (results, no_results_marker_seen)."""
    state = PageState()

    def end_description(_element):
        state.records[-1]["owner"]["description"] = None

    handlers = [(RESULT, ElementHandler(state.open_record))]
    handlers += [(s, ElementHandler(state.mark_no_results)) for s in NO_RESULTS_SELECTORS]
    for selectors, make in (
        (LINK_SELECTORS, lambda: AttributeHandler(state, "href", ("href",))),
        (FAVICON_SELECTORS, lambda: AttributeHandler(state, "icon", ("data-src", "src"))),
        (TITLE_SELECTORS, lambda: TextHandler(state, "title")),
        (PATHWAY_SELECTORS, lambda: TextHandler(state, "pathway")),
        (DESCRIPTION_SELECTORS, lambda: TextHandler(state, "description")),
        (DESCRIPTION_END_SELECTORS, lambda: ElementHandler(end_description)),
    ):
        handlers += [(f"{RESULT} {selector}", make()) for selector in selectors]

    proxies = []
    try:
        rewriter = HTMLRewriter.new()
        for selector, handler in handlers:
            proxy = create_proxy(handler)
            proxies.append(proxy)
            rewriter.on(selector, proxy)
        # The output must be consumed or the handlers do not run to the end. arrayBuffer() does
        # that without copying the page into Python.
        await rewriter.transform(JsResponse.new(buffer)).arrayBuffer()
    finally:
        for proxy in proxies:
            proxy.destroy()

    records = [
        {
            "href": r["href"],
            "icon": r["icon"],
            "title": clean("".join(r["title"])),
            "description": clean("".join(r["description"])),
            "pathway": clean("".join(r["pathway"])),
        }
        for r in state.records
    ]
    if any(not r[field] for r in records for field in FALLBACK_RES):
        apply_fallbacks(records, decode_buffer(buffer))

    results = []
    for r in records:
        url = decode_link(r["href"])
        if url:
            results.append(
                {
                    "favicon": pick_favicon(r["icon"], url),
                    "url": url,
                    "pathway": r["pathway"],
                    "title": r["title"],
                    "description": r["description"],
                }
            )
    return results, state.no_results


def decode_buffer(buffer):
    return buffer.to_bytes().decode("utf-8", "replace")


def apply_fallbacks(records, page):
    """Fill fields the selectors missed, using regexes on each result's own HTML."""
    starts = [m.start() for m in RESULT_START_RE.finditer(page)]
    if len(starts) != len(records):
        return  # cannot tell which block belongs to which record
    for record, start, end in zip(records, starts, starts[1:] + [len(page)]):
        for field, pattern in FALLBACK_RES.items():
            if not record[field]:
                match = pattern.search(page, start, end)
                if match:
                    raw = match.group(1)
                    record[field] = raw if field == "href" else strip_tags(raw)


# --------------------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------------------
class BingClient:
    """One per API request: owns the queue and Bing's cookies, and remembers if Bing said stop.

    Bing only serves later pages to a client that returns the session cookies it set on page 1.
    The cookies live and die with one API request; the caller's own cookies are never used.
    """

    def __init__(self, query, caller_ip):
        self.query = query
        self.headers = dict(BING_HEADERS)
        # Without the caller's IP, Bing answers every page with page 1 (about 10 results in total).
        # Cloudflare sets this value, so callers cannot fake it. Privacy: Microsoft sees the IP
        # address of everyone who uses this API. Nothing else from the caller is passed on.
        if caller_ip:
            self.headers["CF-Connecting-IP"] = caller_ip
        self.cookies = {}
        self.page_one_id = None
        self.slots = asyncio.Semaphore(MAX_IN_FLIGHT)
        self.refused = None

    async def get_page(self, index):
        """Return one page's raw HTML, or the ApiError that explains why there is none."""
        try:
            async with self.slots:
                return await self._download(index)
        except ApiError as error:
            return error

    async def start_pages(self, count):
        """Return page 1 and the downloads still running for the other pages, in order.

        Page 1 goes first because it sets the cookies. The rest are queued together.
        """
        first = await self.get_page(0)
        if not isinstance(first, ApiError):
            found = PAGE_ONE_ID_RE.search(first.to_bytes())
            self.page_one_id = found and found.group(1).decode()
        rest = [asyncio.ensure_future(self.get_page(i)) for i in range(1, count)]
        return first, rest

    async def _download(self, index):
        params = {"q": self.query, "webscp": 1}
        first = FIRST_START + index * PAGE_SIZE
        if first > 1:  # an explicit first=1 makes Bing repeat page 1 for the rest of the session
            # Same form as Bing's own "Next" link. With only `first`, Bing often answers with page 1
            # again (measured December 2026).
            if self.page_one_id:
                params["FPIG"] = self.page_one_id
            params["first"] = first
            params["FORM"] = "PORE"
        url = f"{BING_URL}?{urlencode(params)}"
        for last_try in (False, True):
            if self.refused:
                raise self.refused
            headers = dict(self.headers)
            if self.cookies:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            try:
                options = {"headers": headers, "signal": AbortSignal.timeout(FETCH_TIMEOUT_MS)}
                response = await js_fetch(url, to_js(options, dict_converter=Object.fromEntries))
                if response.status == 200:
                    self._store_cookies(response)
                    return await response.arrayBuffer()
                if response.body:
                    await response.body.cancel()
            except JsException as error:
                if getattr(error, "name", "") in ("TimeoutError", "AbortError"):
                    raise ApiError(504, "Bing timed out") from None
                if last_try:
                    raise ApiError(502, "Could not reach Bing") from None
                continue
            if response.status == 429:
                self.refused = ApiError(429, "Bing rate limited this service")
                raise self.refused
            if response.status == 403:
                self.refused = ApiError(502, "Bing refused the request")
                raise self.refused
            if response.status < 500 or last_try:
                raise ApiError(502, f"Bing returned HTTP {response.status}")

    def _store_cookies(self, response):
        for cookie in response.headers.getSetCookie():
            name, separator, value = cookie.split(";", 1)[0].partition("=")
            name = name.strip()
            if separator and name and not (name in KEEP_FIRST_COOKIES and name in self.cookies):
                self.cookies[name] = value.strip()


def is_page_one(buffer):
    """True if Bing's pager highlights page 1. Much cheaper than parsing the page."""
    active = ACTIVE_PAGE_RE.search(buffer.to_bytes())
    return bool(active) and active.group(1) == b"1"


async def read_page(buffer):
    """Parse a page and make sure an empty result list really means "no results"."""
    results, no_results = await parse_page(buffer)
    if not results and not no_results:
        if CHALLENGE_RE.search(decode_buffer(buffer)):
            raise ApiError(502, "Bing returned a challenge page")
        raise ApiError(502, "Bing returned a page that could not be parsed")
    return results


async def search(query, wanted, caller_ip):
    """Return (results, warnings). Raises ApiError when no page could be used."""
    client = BingClient(query, caller_ip)
    results, warnings, errors = [], [], []
    seen = set()
    any_page_ok = exhausted = repeated = False

    async def merge(index, page):
        nonlocal any_page_ok, exhausted, repeated
        try:
            if isinstance(page, ApiError):
                raise page
            if index and results and is_page_one(page):
                exhausted = repeated = True
                return
            parsed = await read_page(page)
        except ApiError as error:
            errors.append(error)
            warnings.append(f"Page {index + 1}: {error.message}")
            return
        any_page_ok = True
        fresh = [r for r in parsed if r["url"] not in seen and not seen.add(r["url"])]
        results.extend(fresh)
        exhausted = exhausted or not fresh

    next_page = min(MAX_PAGES, -(-wanted // PAGE_SIZE))
    first, downloads = await client.start_pages(next_page)
    try:
        # Pages are merged in order, but parsing overlaps with the downloads still running.
        await merge(0, first)
        for index, download in enumerate(downloads, 1):
            page = await download
            if len(results) < wanted:
                await merge(index, page)
    except Exception:
        await asyncio.gather(*downloads)  # never abandon a request that was already queued
        raise

    # Pages overlap and can hold fewer than ten results, so keep going while still short.
    while len(results) < wanted and next_page < MAX_PAGES and not (exhausted or errors):
        await merge(next_page, await client.get_page(next_page))
        next_page += 1

    if not any_page_ok:
        raise next((e for code in (429, 504) for e in errors if e.code == code), errors[0])
    if repeated and len(results) < wanted:
        warnings.append("Bing repeated page 1 instead of serving further pages")
    return results[:wanted], warnings


# --------------------------------------------------------------------------------------
# Request handling
# --------------------------------------------------------------------------------------
def parse_params(url):
    """Return (query, wanted) from either URL form."""
    parts = urlsplit(url)
    if parts.path.rstrip("/") == ROUTE:
        raw = parts.query
    elif parts.path.startswith(ROUTE + "/"):
        # Parameters in the path. Anything after a stray "?" still belongs to them.
        raw = parts.path[len(ROUTE) + 1 :] + ("&" + parts.query if parts.query else "")
    else:
        raise ApiError(404, "Not found. Use /api/search/q=<query>&results=<n>")

    params = parse_qs(raw, keep_blank_values=True)
    query = params.get("q", [""])[0].strip()
    if not query:
        raise ApiError(400, "Missing or empty parameter: q")
    if len(query) > MAX_QUERY_LENGTH:
        raise ApiError(400, f"q must be at most {MAX_QUERY_LENGTH} characters")

    value = params.get("results", [str(DEFAULT_RESULTS)])[0].strip()
    if not re.fullmatch(r"-?[0-9]{1,20}", value):
        raise ApiError(400, "results must be an integer")
    wanted = int(value)
    if wanted < 1:
        raise ApiError(400, "results must be at least 1")
    return query, min(wanted, MAX_RESULTS)


def check_access(setting, origin, ip):
    """Return (allowed, origin_allowed) for the ALLOWED_ORIGINS setting.

    This is not authentication: any non-browser client can send whatever Origin header it likes.
    Only the IP entries are hard to forge, because Cloudflare sets CF-Connecting-IP itself.
    """
    entries = [entry.strip() for entry in setting.split(",") if entry.strip()]
    if "*" in entries:
        return True, True
    if origin and origin in (entry.rstrip("/") for entry in entries):
        return True, True
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False, False
    for entry in entries:
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True, False
        except ValueError:
            pass  # an origin, not an IP or CIDR
    return False, False


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        # The Workers clock only advances on I/O, so this is effectively time spent on Bing.
        started = time.time()
        origin = request.headers.get("Origin") or ""
        caller_ip = request.headers.get("CF-Connecting-IP") or ""
        headers = {"Content-Type": "application/json; charset=utf-8", "Vary": "Origin"}
        body = {
            "time_ms": 0,
            "status": {"code": 200, "message": "OK"},
            "query": "",
            "results_requested": None,
            "results_count": 0,
            "results": [],
        }
        try:
            allowed, origin_allowed = check_access(
                getattr(self.env, "ALLOWED_ORIGINS", "*"), origin, caller_ip
            )
            if origin_allowed:
                headers["Access-Control-Allow-Origin"] = origin or "*"
            if not allowed:
                raise ApiError(403, "Caller not allowed")
            if request.method == "OPTIONS":
                headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
                headers["Access-Control-Allow-Headers"] = "Content-Type"
                headers["Access-Control-Max-Age"] = "86400"
                del headers["Content-Type"]
                return Response(None, status=204, headers=headers)
            if request.method != "GET":
                headers["Allow"] = "GET, OPTIONS"
                raise ApiError(405, "Method not allowed")

            query, wanted = parse_params(request.url)
            body["query"], body["results_requested"] = query, wanted
            results, warnings = await search(query, wanted, caller_ip)
            body["results_count"], body["results"] = len(results), results
            if warnings:
                body["warnings"] = warnings
        except ApiError as error:
            body["status"] = {"code": error.code, "message": error.message}
        except Exception:
            print(traceback.format_exc())  # visible in the Worker's logs only
            body["status"] = {"code": 500, "message": "Internal error"}

        body["time_ms"] = round((time.time() - started) * 1000)
        return Response(
            json.dumps(body, ensure_ascii=False), status=body["status"]["code"], headers=headers
        )
