"""Retrieve shipment tracking details from Austrian Post (post.at).

The item-details page (https://www.post.at/v2/tnt/en/item-details?snr=...) is a
client-rendered Next.js app. The HTML it serves contains no shipment data; the
browser fetches it from Post's public GraphQL endpoint after the page loads.
This module calls that same endpoint directly, so no headless browser is needed.

Usage from another script:

    from postat_tracker import track, PostAtError

    try:
        result = track("RR123456789AT")
    except PostAtError as exc:
        ...
    if result["found"]:
        print(result["shipment"]["tracking_state"])

Usage from the command line:

    python postat_tracker.py RR123456789AT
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

__all__ = ["PostAtTracker", "PostAtError", "track"]

CARRIER = "post.at"
PAGE_URL = "https://www.post.at/v2/tnt/en/item-details?snr={snr}"
GRAPHQL_URL = "https://api.post.at/sendungen/sv/graphql/public"
CLIENT_TYPE = "postweb"  # value the site sends as X-Client-Type
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 15.0

# Same rule the item-details page enforces before it submits a number.
TRACKING_NUMBER_RE = re.compile(r"^[A-Za-z0-9]{6,30}$")

# Every field of the `Shipment` type exposed by the public schema (introspected
# from the endpoint). Requesting all of them means no tracking data is dropped.
SHIPMENT_QUERY = """
query getShipment($shipmentNumber: String!) {
  shipment(shipmentNumber: $shipmentNumber) {
    trackingState
    trackingStateKey
    branchKey
    sender
    recipient
    recipientName
    substituteRecipient
    shipmentAlias
    shipmentType
    shipmentNumber
    shipmentImgUrl
    estimatedDeliveryDateText
    estimatedDeliveryDate
    deliveryAddressText
    deliveryAddress
    deliveryType
    deliveryTypeText
    shipmentOverview {
      shipmentEventStatus
      trackingStateKey
      trackingState
      trackingDesc
      eventPlaceName
      eventDateTime
      timestamp
      stateInfo { titleKey titleText descKey descText }
    }
    shipmentHistoryDetails {
      shipmentEventStatus
      trackingStateKey
      trackingState
      trackingDesc
      eventPlaceName
      eventDateTime
      timestamp
      stateInfo { titleKey titleText descKey descText }
    }
    shipmentDimensions {
      lengthText
      widthText
      heightText
      weightText
      length
      width
      height
      weight
    }
    parcelVisualization
    shipmentUserInfo {
      shipmentUserInfoType
      shipmentUserInfoTitle
      shipmentUserInfoDesc
      pillText
      link { linkText linkUri linkType }
    }
    damageReportability
    inquiryAvailable
    preShipper
    preShipperShipmentNumber
    parcelStampId
    parcelStampDownloadUri
    parcelStampExpiryDate
    isInShipmentList
    isPendingShipment
    isMatched
    hasPayment
    isPaid
    paymentInformation {
      statusType
      statusText
      dueDateText
      dueDate
      ssoSignInNecessary
      amount
      amountPaid
      product
      isPayable
    }
    pickupInformation {
      pickupCode
      pickupLocation {
        branchKey
        branchAddressText
        branchOpeningHours
        irregularOpeningHours
        branchType
      }
      endOfStorageDateText
    }
    redirectionInformation {
      redirectionAreaCode
      infoBoxes {
        shipmentUserInfoType
        shipmentUserInfoTitle
        shipmentUserInfoDesc
        pillText
        link { linkText linkUri linkType }
      }
      redirectionOptions {
        type
        state
        current
        title
        description
        possibleLocations { branchKey type }
        callToAction { text type }
        redirectionInfo {
          shipmentUserInfoType
          shipmentUserInfoTitle
          shipmentUserInfoDesc
          pillText
          link { linkText linkUri linkType }
        }
        unavailabilityReasons
      }
    }
    customsInformation {
      documentUpload {
        isAvailable
        instruction { titleText descText }
      }
      documentDownload {
        isAvailable
        ergaLink
        customsItemId
        customsItemPartitionKey
        userDocumentTypesNeeded
      }
      impediments { titleText descText }
    }
    shipmentNotices { id shipmentNoticeTitle shipmentNoticeDesc }
    merchantName
  }
}
"""

_CAMEL_BOUNDARY_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")


class PostAtError(Exception):
    """The Post API could not be reached or returned an unusable response.

    A shipment that does not exist is *not* an error; it is reported as
    ``found: False`` in the result.
    """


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
    # Retry transient failures. POST is normally not retried, but this query is
    # read-only, so it is safe to allow here.
    retry = Retry(
        total=3,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"POST"}),
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Client-Type": CLIENT_TYPE,
        }
    )
    return session


class PostAtTracker:
    """Looks up Austrian Post shipments through the public GraphQL API.

    Pass ``session`` to reuse a ``requests.Session`` or to inject a fake in tests.
    """

    def __init__(
        self,
        locale: str = "en",
        timeout: float = DEFAULT_TIMEOUT,
        session: Any | None = None,
    ) -> None:
        self.locale = locale
        self.timeout = timeout
        self._session = session if session is not None else _build_session()

    def __enter__(self) -> PostAtTracker:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if callable(close):
            close()

    def track(self, tracking_number: str) -> dict[str, Any]:
        """Fetch every available data point for one shipment.

        Returns a dict with these keys:

        - ``carrier``: always ``"post.at"``
        - ``tracking_number``: the number as validated (whitespace stripped)
        - ``found``: ``False`` when Post has no shipment with that number
        - ``retrieved_at``: UTC ISO-8601 timestamp of the lookup
        - ``source_url``: the item-details page for this number
        - ``shipment``: all shipment fields with snake_case keys, or ``None``
          when not found. Event history is under ``shipment_history_details``
          in the order the API returns it. ``shipment_overview`` is a summary.
        - ``errors``: GraphQL errors returned alongside the data, if any

        Raises ``ValueError`` for a malformed tracking number and
        ``PostAtError`` when the API cannot be reached or its response is unusable.
        """
        number = self._validate(tracking_number)
        payload = {
            "operationName": "getShipment",
            "variables": {"shipmentNumber": number},
            "query": SHIPMENT_QUERY,
        }

        try:
            response = self._session.post(
                GRAPHQL_URL,
                json=payload,
                headers={"Accept-Language": self.locale},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise PostAtError(f"request to Post API failed: {exc}") from exc

        if response.status_code != 200:
            raise PostAtError(f"Post API returned HTTP {response.status_code}")

        try:
            body = response.json()
        except ValueError as exc:
            raise PostAtError("Post API response was not valid JSON") from exc

        if not isinstance(body, dict):
            raise PostAtError("Post API response had an unexpected shape")

        graphql_errors = body.get("errors") or []
        data = body.get("data")
        if data is None:
            messages = "; ".join(
                str(err.get("message", err)) for err in graphql_errors if isinstance(err, dict)
            )
            raise PostAtError(f"Post API returned no data: {messages or 'unknown error'}")

        raw_shipment = data.get("shipment")
        shipment = _normalise_keys(raw_shipment) if raw_shipment else None

        return {
            "carrier": CARRIER,
            "tracking_number": number,
            "found": shipment is not None,
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_url": PAGE_URL.format(snr=quote(number, safe="")),
            "shipment": shipment,
            "errors": _normalise_keys(graphql_errors),
        }

    @staticmethod
    def _validate(tracking_number: str) -> str:
        if not isinstance(tracking_number, str):
            raise ValueError("tracking number must be a string")
        number = tracking_number.strip()
        if not TRACKING_NUMBER_RE.fullmatch(number):
            raise ValueError(f"tracking number must be 6-30 letters or digits, got {tracking_number!r}")
        return number


def track(tracking_number: str, locale: str = "en", timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Look up one post.at shipment. See ``PostAtTracker.track`` for the result format."""
    with PostAtTracker(locale=locale, timeout=timeout) as tracker:
        return tracker.track(tracking_number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print post.at tracking details as JSON.")
    parser.add_argument("tracking_number", help="shipment number, e.g. RR123456789AT")
    parser.add_argument("--locale", default="en", help="language for status texts (default: en)")
    args = parser.parse_args(argv)

    try:
        result = track(args.tracking_number, locale=args.locale)
    except (ValueError, PostAtError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
