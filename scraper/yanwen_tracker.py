"""Retrieve parcel tracking details from Yanwen (the YW56 tracking site, track.yw56.com.cn).

The site's search box is the way in. Typing a number and pressing search runs the page's own
JavaScript, which builds the request. That script adds a code for the number, and the site
checks it, so a plain HTTP request for the number alone lists nothing. This module therefore
does what a visitor does: a headless Chromium (Playwright) opens the front page, types the
number, presses search and returns the rendered results page. ``parse_parcel`` then reads the
status and history from the hidden fields of that page. No code is needed from the user.

Chromium runs on one worker thread, owned by ``BrowserFetcher``. Playwright's sync API has to
stay on the thread that started it, so each lookup is handed to that thread, and lookups run
one at a time. The browser starts on the first lookup.

Requirements: the ``playwright`` package and its Chromium build (see the README). The import
is done only when a lookup runs, so the rest of the server works without them.

Nothing here is an official API. The site can change its page or its script at any time.
Failures raise ``YanwenError``. A number the site does not list is a normal result
(``found: False``).

Usage from another script:

    from yanwen_tracker import track, YanwenError

    try:
        result = track("UL123456789YP")
    except YanwenError as exc:
        ...
    if result["found"]:
        print(result["shipment"]["events"][0])

Usage from the command line:

    python yanwen_tracker.py UL123456789YP
"""

from __future__ import annotations

import argparse
import json
import queue
import re
import sys
import threading
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urlsplit

__all__ = ["BrowserFetcher", "YanwenError", "YanwenTracker", "parse_parcel", "track"]

CARRIER = "yw56.com.cn"
SITE_URL = "https://track.yw56.com.cn/en/index"   # the front page, with the search box
SEARCH_BOX = "#numbers_en"
SEARCH_BUTTON = "#search"
SITE_HOST_SUFFIX = "yw56.com.cn"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_TIMEOUT_MS = 30_000

# Yanwen's standard international format (S10): two letters, nine digits, two letters.
TRACKING_NUMBER_RE = re.compile(r"^[A-Z]{2}[0-9]{9}[A-Z]{2}$")

# The site's own status word for a number it has no record of ("查询不到", Not_Found).
NOT_FOUND_STATUS = "查询不到"

# One history line as the page writes it, e.g. "2026-11-28 08:02:00 [GMT+08]  Port of departure - Departure".
_EVENT_RE = re.compile(
    r"^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[GMT(?P<gmt>[+-]\d{2}(?::?\d{2})?)\]\s*(?P<text>.*)$"
)


class YanwenError(Exception):
    """Yanwen's site, or the browser used to reach it, could not give a usable answer.

    A parcel the site does not list is *not* an error; it is reported as ``found: False``.
    Messages never contain the query string of a site URL.
    """


def _scrub(text: str) -> str:
    """Shorten error text from the browser: keep URL paths, drop query strings and long call logs."""
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    cleaned = re.sub(r"(https?://[^\s'\"?]+)\?\S*", r"\1?…", first_line)
    return cleaned[:200]


class _HiddenFields(HTMLParser):
    """Every ``<input type="hidden" name=...>`` on the page, in document order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "input":
            return
        attributes = {key: value or "" for key, value in attrs}
        if attributes.get("type") == "hidden" and attributes.get("name"):
            self.fields.append(attributes)


def _event(line: str) -> dict[str, str]:
    """One history line as ``{time, gmt, text}``. ``time`` is "" when the line has no timestamp."""
    match = _EVENT_RE.match(line.strip())
    if match is None:
        return {"time": "", "gmt": "", "text": " ".join(line.split())}
    return {"time": match["time"], "gmt": match["gmt"], "text": " ".join(match["text"].split())}


def parse_parcel(html: str, number: str) -> dict[str, Any] | None:
    """The status and history that the results page lists for ``number``, or None if it lists no such parcel.

    The result has ``status_key`` (the page's own status word, in Chinese, as sent) and
    ``events``, the history in the order the page gives it.
    """
    reader = _HiddenFields()
    reader.feed(html)
    by_name: dict[str, list[dict[str, str]]] = {}
    for field in reader.fields:
        by_name.setdefault(field["name"], []).append(field)

    # The page lists each parcel under three names (wcdhA, gygjA, detailA). The status is in
    # the `status` attribute of those fields; the value is the tracking number.
    listing = next(
        (
            field
            for name in ("wcdhA", "gygjA", "detailA")
            for field in by_name.get(name, [])
            if field.get("value") == number
        ),
        None,
    )
    if listing is None:
        return None
    return {
        "status_key": listing.get("status", ""),
        "events": [_event(field.get("value", "")) for field in by_name.get("detailE" + number, [])],
    }


def _only_the_site(route: Any) -> None:
    """Load the page from the tracking site only. Other hosts, fonts and media are not needed.

    Images stay: the search link is sized by its image, and Playwright will not click a zero-size link.
    """
    request = route.request
    host = urlsplit(request.url).hostname or ""
    on_site = host == SITE_HOST_SUFFIX or host.endswith("." + SITE_HOST_SUFFIX)
    if not on_site or request.resource_type in ("font", "media"):
        route.abort()
    else:
        route.continue_()


def _start_browser() -> tuple[Any, Any]:
    """Start Playwright and one headless Chromium. Returns (playwright, browser)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise YanwenError(
            "Yanwen lookups need the playwright package: pip install -r scraper/requirements.txt"
        ) from None

    playwright = sync_playwright().start()
    try:
        browser = playwright.chromium.launch(headless=True)
    except Exception as exc:
        playwright.stop()
        raise YanwenError(
            f"Chromium could not start ({_scrub(str(exc))}). Run 'playwright install chromium' "
            "and its system libraries once (see the README)"
        ) from None
    return playwright, browser


def _close_browser(playwright: Any, browser: Any) -> None:
    for closer in (getattr(browser, "close", None), getattr(playwright, "stop", None)):
        if callable(closer):
            try:
                closer()
            except Exception:   # closing a broken browser must not hide the real error
                pass


def _search(browser: Any, number: str, timeout_ms: int) -> str:
    """Type ``number`` into the site's search box, press search, and return the results page."""
    context = browser.new_context(user_agent=USER_AGENT, locale="en-US")
    try:
        page = context.new_page()
        page.route("**/*", _only_the_site)
        page.goto(SITE_URL, wait_until="domcontentloaded", timeout=timeout_ms)
        page.fill(SEARCH_BOX, number, timeout=timeout_ms)
        page.click(SEARCH_BUTTON, timeout=timeout_ms)
        page.wait_for_url(re.compile(r"/querydel"), timeout=timeout_ms)
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
        return page.content()
    finally:
        context.close()


class BrowserFetcher:
    """Runs the site's search in one headless Chromium, on a worker thread of its own.

    ``fetch(number)`` returns the rendered results page. Callers wait their turn, so one
    lookup runs at a time. If the browser fails, the next lookup starts a new one.
    """

    def __init__(self, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> None:
        self.timeout_ms = timeout_ms
        self._jobs: queue.Queue[tuple[str, queue.Queue[Any]]] = queue.Queue()
        self._caller_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def fetch(self, number: str) -> str:
        with self._caller_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="yanwen-browser", daemon=True)
                self._thread.start()
            reply: queue.Queue[Any] = queue.Queue(maxsize=1)
            self._jobs.put((number, reply))
            try:
                # Starting Chromium the first time can take a while; the page timeouts bound the rest.
                outcome = reply.get(timeout=self.timeout_ms / 1000 + 60)
            except queue.Empty:
                raise YanwenError("the browser did not answer in time") from None
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _work(self) -> None:
        playwright = browser = None
        while True:
            number, reply = self._jobs.get()
            try:
                if browser is None:
                    playwright, browser = _start_browser()
                reply.put(_search(browser, number, self.timeout_ms))
            except YanwenError as exc:
                reply.put(exc)
            except Exception as exc:
                # Playwright's own errors can carry the site URL, so only the type and a scrubbed first line are kept.
                reply.put(YanwenError(f"the browser lookup failed ({type(exc).__name__}: {_scrub(str(exc))})"))
                if browser is not None:
                    _close_browser(playwright, browser)
                playwright = browser = None


_FETCHER: BrowserFetcher | None = None
_FETCHER_LOCK = threading.Lock()


def _shared_fetcher() -> BrowserFetcher:
    global _FETCHER
    with _FETCHER_LOCK:
        if _FETCHER is None:
            _FETCHER = BrowserFetcher()
        return _FETCHER


class YanwenTracker:
    """Looks up Yanwen parcels through the site's search box.

    ``fetch_results(number)`` returns the rendered results page. It defaults to a shared
    ``BrowserFetcher``. Tests pass a fake.
    """

    def __init__(self, fetch_results: Callable[[str], str] | None = None) -> None:
        self._fetch = fetch_results if fetch_results is not None else _shared_fetcher().fetch

    def track(self, tracking_number: str) -> dict[str, Any]:
        """Fetch the status and history of one Yanwen parcel.

        Returns a dict with these keys:

        - ``carrier``: always ``"yw56.com.cn"``
        - ``tracking_number``: the number as validated (whitespace stripped)
        - ``found``: ``False`` when the site lists no parcel with that number
        - ``retrieved_at``: UTC ISO-8601 timestamp of the lookup
        - ``source_url``: the site's search page, which a visitor types the number into
        - ``shipment``: ``{"status_key": ..., "events": [...]}`` when found, else ``None``.
          ``events`` is in the page's order; each entry is ``{time, gmt, text}``, where
          ``time`` is the page's local time string and ``gmt`` its offset such as ``+08``.
        - ``errors``: notes about the response, as ``{"message": ...}`` dicts

        Raises ``ValueError`` for a malformed tracking number and ``YanwenError`` when
        the browser or the site cannot give a usable answer.
        """
        number = self._validate_number(tracking_number)
        html = self._fetch(number)

        record = parse_parcel(html, number)
        if record is not None and record["status_key"] == NOT_FOUND_STATUS:
            # For a number it knows nothing about, the site still lists it, with this status and no history.
            record = None
        errors: list[dict[str, str]] = []
        if record is None:
            errors.append({"message": "Yanwen listed no parcel for this number."})

        return {
            "carrier": CARRIER,
            "tracking_number": number,
            "found": record is not None,
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_url": SITE_URL,
            "shipment": record,
            "errors": errors,
        }

    @staticmethod
    def _validate_number(tracking_number: str) -> str:
        if not isinstance(tracking_number, str):
            raise ValueError("tracking number must be a string")
        number = tracking_number.strip()
        if not TRACKING_NUMBER_RE.fullmatch(number):
            raise ValueError(
                f"Yanwen tracking numbers have two letters, nine digits and two letters, got {tracking_number!r}"
            )
        return number


def track(tracking_number: str) -> dict[str, Any]:
    """Look up one Yanwen parcel. See ``YanwenTracker.track`` for the result format."""
    return YanwenTracker().track(tracking_number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print Yanwen tracking details as JSON.")
    parser.add_argument("tracking_number", help="parcel number, e.g. UL123456789YP")
    args = parser.parse_args(argv)

    try:
        result = track(args.tracking_number)
    except (ValueError, YanwenError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
