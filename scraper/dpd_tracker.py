"""Retrieve parcel tracking details from DPD Austria (mydpd.at).

The search box on dpd.at hands over to mydpd.at, where the parcel tracker lives.
The tracker page posts the parcel number as a JSON string to its
``jws.php/parcel/search`` endpoint, and the answer already contains the parcel's
full lifecycle (the events the page draws). This module makes that same request
directly, so no headless browser is needed. No captcha or login is involved.

Optional postcode: the tracker asks the recipient for their postcode ("PLZ") before
it shows sender, recipient and the current status. Passing ``postcode`` does the same
check: a GET to the tracker page with ``f=parcel.load``, then the parcel record that
page embeds (``window.data``). A wrong postcode leaves the record unverified.

Usage from another script:

    from dpd_tracker import track, DpdError

    try:
        result = track("08000000000014", postcode="1000")
    except DpdError as exc:
        ...
    if result["found"]:
        print(result["shipment"]["lifecycle"]["state_info"])

Usage from the command line:

    python dpd_tracker.py 08000000000014
    python dpd_tracker.py 08000000000014 --postcode 1000
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__all__ = ["DpdTracker", "DpdError", "track"]

CARRIER = "dpd.at"
BASE_URL = "https://www.mydpd.at/"
SEARCH_URL = BASE_URL + "jws.php/parcel/search"
SOURCE_URL = BASE_URL
PARCEL_PAGE_URL = BASE_URL   # the postcode check is a GET of the tracker page with query parameters
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 15.0

# DPD parcel numbers have 14 digits, and the site's own placeholder says so. The
# search box accepts up to 20 characters, so longer numbers are passed on to DPD
# rather than rejected here. A number DPD does not know comes back as found: False.
TRACKING_NUMBER_RE = re.compile(r"^[0-9]{14,20}$")

# Austrian postcodes have four digits.
POSTCODE_RE = re.compile(r"^[0-9]{4}$")

# The postcode check is a GET of the tracker page. The page then embeds the parcel
# record as a JS string literal: window.data = JSON.parse('...')</script>
PAGE_DATA_RE = re.compile(r"window\.data = JSON\.parse\('((?:[^'\\]|\\.)*)'\)</script>", re.S)


class DpdError(Exception):
    """DPD's service could not be reached or returned an unusable response.

    A parcel that DPD does not know is *not* an error; it is reported as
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
    # The search is read-only, so retrying the POST is safe. 429 (rate limit) is
    # deliberately not retried: DPD's page shows a "too many requests" notice for it,
    # and retrying would only add load.
    retry = Retry(
        total=2,
        backoff_factor=1.0,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset({"POST"}),
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
        }
    )
    return session


class DpdTracker:
    """Looks up DPD Austria parcels through the tracker's search endpoint.

    Pass ``session`` to reuse a ``requests.Session`` or to inject a fake in tests.
    """

    def __init__(self, timeout: float = DEFAULT_TIMEOUT, session: Any | None = None) -> None:
        self.timeout = timeout
        self._session = session if session is not None else _build_session()

    def __enter__(self) -> DpdTracker:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if callable(close):
            close()

    def track(self, tracking_number: str, postcode: str | None = None) -> dict[str, Any]:
        """Fetch the tracking data for one parcel.

        Returns a dict with these keys:

        - ``carrier``: always ``"dpd.at"``
        - ``tracking_number``: the number as validated (whitespace stripped)
        - ``found``: ``False`` when DPD has no parcel with that number
        - ``retrieved_at``: UTC ISO-8601 timestamp of the lookup
        - ``source_url``: the tracker page (DPD has no per-parcel link we can rely on)
        - ``shipment``: the parcel's fields with snake_case keys, or ``None`` when not
          found. The event history is ``shipment["lifecycle"]["entries"]``, in the
          order DPD sends it. ``state`` holds the delivered and redirect flags.
          With a correct ``postcode``, the record is DPD's verified one: it adds the
          sender and recipient fields and the current ``state.statusMessage``.
        - ``errors``: notes about the response, as ``{"message": ...}`` dicts

        DPD's search can answer with a *different* parcel for a number it does not
        know. That answer is never returned as the parcel asked for: the result is
        ``found: False`` and ``errors`` says what happened.

        ``postcode`` is the four-digit Austrian postcode the tracker asks for. It is
        optional. Without it, sender and recipient stay empty. The postcode is sent
        to DPD only when given, and it is never logged or stored here.

        Raises ``ValueError`` for a malformed tracking number or postcode and
        ``DpdError`` when the service cannot be reached or its response is unusable.
        """
        number = self._validate(tracking_number)
        checked_postcode = self._validate_postcode(postcode) if postcode is not None else None

        try:
            response = self._session.post(SEARCH_URL, json=number, timeout=self.timeout)
        except requests.RequestException as exc:
            raise DpdError(f"request to DPD failed: {exc}") from exc

        if response.status_code != 200:
            raise DpdError(f"DPD returned HTTP {response.status_code}")

        try:
            body = response.json()
        except ValueError as exc:
            raise DpdError("DPD response was not valid JSON") from exc

        if not isinstance(body, dict):
            raise DpdError("DPD response had an unexpected shape")

        state = body.get("state")
        if state == "failure":
            # The tracker's own "parcel not found" answer.
            return self._result(number, found=False, shipment=None, errors=[])
        if state != "success":
            raise DpdError(f"DPD returned an unexpected state: {state!r}")

        data = body.get("data")
        if not isinstance(data, list):
            raise DpdError("DPD response had no parcel list")
        parcels = [item for item in data if isinstance(item, dict)]

        match = next((p for p in parcels if _parcel_number(p) == number), None)
        if match is None:
            errors = []
            if parcels:
                errors.append({"message": "DPD returned a different parcel number for this search, so no data is shown."})
            return self._result(number, found=False, shipment=None, errors=errors)

        shipment = _normalise_keys(match)
        errors: list[dict[str, str]] = []
        if checked_postcode is not None:
            shipment, errors = self._verify_postcode(number, checked_postcode, shipment)
        return self._result(number, found=True, shipment=shipment, errors=errors)

    def _verify_postcode(self, number: str, postcode: str,
                         shipment: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
        """Ask DPD for the parcel record with the postcode. Returns (shipment, errors).

        Problems here never fail the lookup: the search result is still a valid answer,
        so the caller gets it with a note saying the extra details are missing.
        """
        try:
            response = self._session.get(
                PARCEL_PAGE_URL,
                params={"f": "parcel.load", "p": number, "v": "info", "s": postcode},
                headers={"Accept": "text/html"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            return shipment, [{"message": f"Could not check the postcode with DPD: {exc}"}]

        if response.status_code != 200:
            return shipment, [{"message": f"DPD returned HTTP {response.status_code} for the postcode check."}]

        page_data = _page_data(response.text)
        if page_data is None:
            return shipment, [{"message": "DPD's postcode check returned no parcel data."}]

        record = next(
            (_normalise_keys(p) for p in page_data.get("list", [])
             if isinstance(p, dict) and _parcel_number(p) == number),
            None,
        )
        if record is None or record.get("verified") is not True:
            return shipment, [{"message": "DPD did not accept this postcode, so sender and recipient are not shown."}]
        return record, []

    def _result(self, number: str, *, found: bool, shipment: dict[str, Any] | None,
                errors: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "carrier": CARRIER,
            "tracking_number": number,
            "found": found,
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_url": SOURCE_URL,
            "shipment": shipment,
            "errors": errors,
        }

    @staticmethod
    def _validate(tracking_number: str) -> str:
        if not isinstance(tracking_number, str):
            raise ValueError("tracking number must be a string")
        number = tracking_number.strip()
        if not TRACKING_NUMBER_RE.fullmatch(number):
            raise ValueError(f"DPD tracking numbers are 14 to 20 digits, got {tracking_number!r}")
        return number

    @staticmethod
    def _validate_postcode(postcode: str) -> str:
        if not isinstance(postcode, str):
            raise ValueError("postcode must be a string")
        code = postcode.strip()
        if not POSTCODE_RE.fullmatch(code):
            raise ValueError("Austrian postcodes have four digits")
        return code


def _parcel_number(parcel: dict[str, Any]) -> str:
    return str(parcel.get("parcelno") or parcel.get("pno") or "")


def _page_data(html: str) -> dict[str, Any] | None:
    """The ``window.data`` object the tracker page embeds, or None if it is not there."""
    match = PAGE_DATA_RE.search(html)
    if match is None:
        return None
    try:
        # The page writes the JSON as a single-quoted JS string, so apostrophes are escaped.
        data = json.loads(match.group(1).replace("\\'", "'"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def track(tracking_number: str, postcode: str | None = None,
          timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Look up one DPD Austria parcel. See ``DpdTracker.track`` for the result format."""
    with DpdTracker(timeout=timeout) as tracker:
        return tracker.track(tracking_number, postcode=postcode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print DPD Austria tracking details as JSON.")
    parser.add_argument("tracking_number", help="parcel number, e.g. 08000000000014")
    parser.add_argument("--postcode", help="four-digit Austrian postcode; unlocks sender, recipient and "
                                           "the current status message")
    args = parser.parse_args(argv)

    try:
        result = track(args.tracking_number, postcode=args.postcode)
    except (ValueError, DpdError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
