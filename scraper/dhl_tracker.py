"""Retrieve parcel tracking details from DHL Paket Germany (dhl.de).

The tracking page (https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html)
is a single-page app. The HTML it serves contains no shipment data; the app calls
DHL's own JSON API under ``/int-verfolgen/data``. This module makes the same calls
the page makes, so no headless browser is needed:

1. ``GET /int-verfolgen/data/config``: returns a CSRF token (``verfolgenCsrfToken``)
   and sets the session cookies that the search needs.
2. ``GET /int-verfolgen/data/search?piececode=...&noRedirect=true``: sends the token
   in the ``verfolgen-CSRF-token`` header and returns ``{"sendungen": [...]}``.

Nothing here is an official API. DHL can change the paths, headers or JSON at any
time. Failures raise ``DhlDeError``; the search call is never retried blindly.

Usage from another script:

    from dhl_tracker import track, DhlDeError

    try:
        result = track("00340498765432109876")
    except DhlDeError as exc:
        ...
    if result["found"]:
        print(result["shipment"]["sendungsdetails"])

Usage from the command line:

    python dhl_tracker.py 00340498765432109876
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__all__ = ["DhlDeTracker", "DhlDeError", "track"]

CARRIER = "dhl.de"
SITE_URL = "https://www.dhl.de"
DATA_PATH = "/int-verfolgen/data"  # prefix of the JSON API the tracking app uses
PAGE_URL = SITE_URL + "/de/privatkunden/pakete-empfangen/verfolgen.html"
CONFIG_URL = SITE_URL + DATA_PATH + "/config?domain=de&language=de"
SEARCH_URL = SITE_URL + DATA_PATH + "/search?piececode={number}&noRedirect=true&language=de"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 15.0

# Digits only: DHL Paket numbers are 20 digits; the page also accepts shorter numbers.
# The tracking app's own validation is not exposed, so this is our choice.
TRACKING_NUMBER_RE = re.compile(r"^[0-9]{10,22}$")

CSRF_HEADER = "verfolgen-CSRF-token"  # sent by the app on every API call
CSRF_RESPONSE_HEADER = "Verfolgen-CSRF-Token"  # the app refreshes its token from this
INITIAL_WG_HEADER = "verfolgen-wg"  # the app sends its "wg" counter; 0 is the value from /config


class DhlDeError(Exception):
    """DHL's tracking service could not be reached or returned unusable data.

    A parcel that DHL does not know is *not* an error; it is reported as
    ``found: False`` in the result.
    """


_CAMEL_BOUNDARY_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")


def _snake_case(name: str) -> str:
    partial = _CAMEL_BOUNDARY_1.sub(r"\1_\2", name)
    return _CAMEL_BOUNDARY_2.sub(r"\1_\2", partial).lower()


def _normalise_keys(value: Any) -> Any:
    """Recursively rename camelCase dict keys to snake_case. Values are untouched."""
    if isinstance(value, dict):
        return {_snake_case(key): _normalise_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalise_keys(item) for item in value]
    return value


def _build_session() -> requests.Session:
    # The config and search calls are both read-only GETs, so retrying them is safe.
    # Redirects are not followed (see DhlDeTracker._get): DHL answers failures with a
    # redirect to its generic error page, and following it would hide the real problem.
    retry = Retry(
        total=2,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "de-DE,de;q=0.9",
            "Referer": PAGE_URL,
        }
    )
    return session


class DhlDeTracker:
    """Looks up DHL Paket shipments through the tracking app's JSON API.

    Pass ``session`` to reuse a ``requests.Session`` or to inject a fake in tests.
    The CSRF token is fetched once per tracker and reused.
    """

    def __init__(self, timeout: float = DEFAULT_TIMEOUT, session: Any | None = None) -> None:
        self.timeout = timeout
        self._session = session if session is not None else _build_session()
        self._csrf_token = ""

    def __enter__(self) -> DhlDeTracker:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if callable(close):
            close()

    def track(self, tracking_number: str) -> dict[str, Any]:
        """Fetch the details of one DHL Paket shipment.

        Returns a dict with these keys:

        - ``carrier``: always ``"dhl.de"``
        - ``tracking_number``: the number as validated (whitespace stripped)
        - ``found``: ``False`` when DHL has no usable record of the number
        - ``retrieved_at``: UTC ISO-8601 timestamp of the lookup
        - ``source_url``: the tracking page for this number
        - ``shipment``: the shipment with snake_case keys, or ``None`` when DHL
          returned no shipment at all. For an unknown number DHL still returns a
          shipment, with a ``sendung_nicht_gefunden`` block that gives the reason.
        - ``errors``: always ``[]``; kept so the shape matches ``postat_tracker``

        Raises ``ValueError`` for a malformed tracking number and ``DhlDeError`` when
        the service cannot be reached or its response is unusable.
        """
        number = self._validate(tracking_number)
        if not self._csrf_token:
            self._load_token()

        response = self._get(SEARCH_URL.format(number=quote(number, safe="")), with_token=True)
        body = self._json(response, "search")

        if body.get("isRateLimited"):
            raise DhlDeError("DHL rate limit reached; try again later")
        shipments = body.get("sendungen")
        if not isinstance(shipments, list):
            raise DhlDeError("DHL search response had no 'sendungen' list")

        match = next(
            (s for s in shipments if isinstance(s, dict) and s.get("id") == number),
            next((s for s in shipments if isinstance(s, dict)), None),
        )
        shipment = _normalise_keys(match) if match is not None else None
        found = shipment is not None and not shipment.get("sendung_nicht_gefunden")

        return {
            "carrier": CARRIER,
            "tracking_number": number,
            "found": found,
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_url": PAGE_URL + "?piececode=" + quote(number, safe=""),
            "shipment": shipment,
            "errors": [],
        }

    def _load_token(self) -> None:
        body = self._json(self._get(CONFIG_URL, with_token=False), "config")
        token = body.get("verfolgenCsrfToken")
        if not isinstance(token, str) or not token:
            raise DhlDeError("DHL config response had no CSRF token")
        self._csrf_token = token

    def _get(self, url: str, *, with_token: bool) -> requests.Response:
        headers = {INITIAL_WG_HEADER: "0"}
        if with_token:
            headers[CSRF_HEADER] = self._csrf_token
        try:
            response = self._session.get(url, headers=headers, timeout=self.timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise DhlDeError(f"request to DHL failed: {exc}") from exc

        # The app refreshes its token from this header; keep ours in step with it.
        refreshed = response.headers.get(CSRF_RESPONSE_HEADER)
        if refreshed:
            self._csrf_token = refreshed

        if 300 <= response.status_code < 400:
            target = response.headers.get("Location", "?")
            raise DhlDeError(
                f"DHL answered HTTP {response.status_code} with a redirect to {target} "
                "(its error page); the tracking service is failing for this request"
            )
        if response.status_code != 200:
            raise DhlDeError(f"DHL answered HTTP {response.status_code}")
        return response

    @staticmethod
    def _json(response: requests.Response, what: str) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise DhlDeError(f"DHL {what} response was not valid JSON") from exc
        if not isinstance(body, dict):
            raise DhlDeError(f"DHL {what} response had an unexpected shape")
        return body

    @staticmethod
    def _validate(tracking_number: str) -> str:
        if not isinstance(tracking_number, str):
            raise ValueError("tracking number must be a string")
        number = tracking_number.strip()
        if not TRACKING_NUMBER_RE.fullmatch(number):
            raise ValueError(f"tracking number must be 10-22 digits, got {tracking_number!r}")
        return number


def track(tracking_number: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Look up one dhl.de shipment. See ``DhlDeTracker.track`` for the result format."""
    with DhlDeTracker(timeout=timeout) as tracker:
        return tracker.track(tracking_number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print DHL Paket tracking details as JSON.")
    parser.add_argument("tracking_number", help="shipment number, e.g. 00340498765432109876")
    args = parser.parse_args(argv)

    try:
        result = track(args.tracking_number)
    except (ValueError, DhlDeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
