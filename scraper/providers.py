"""Carrier registry for the tracker page.

Each carrier's raw lookup is turned into one shared summary shape, so the page
never needs carrier-specific fields. To add a carrier: write a ``summarise_*``
function that returns ``_summary(...)``, then register a ``Carrier`` in ``CARRIERS``.

Summary fields (all strings unless noted):

- ``carrier`` / ``carrier_name``: registry id (e.g. ``post.at``) and display name
- ``tracking_number``, ``found`` (bool), ``retrieved_at``, ``source_url``
- ``status``: one of ``STATUSES`` below; ``status_label``: the carrier's own wording
- ``estimated_delivery``: ``YYYY-MM-DD`` or ``""``
- ``sender``, ``destination``
- ``last_event``, ``last_location``, ``last_event_time`` (UTC ISO-8601 or ``""``)
- ``warnings`` (list of str): non-fatal problems the carrier reported
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable

import postat_tracker
from postat_tracker import PostAtError

__all__ = ["CARRIERS", "Carrier", "CarrierError", "STATUSES", "summarise_postat"]

# Normalised statuses shared with the page (see STATUS_VIEW in app.js).
STATUSES = (
    "unknown",          # no usable data yet
    "created",          # label/booking exists, parcel not yet moving
    "in_transit",
    "out_for_delivery",
    "ready_for_pickup",
    "delivered",
    "attention",        # delayed, customs hold, recipient not reachable
    "exception",        # returned, interrupted, or otherwise failed
)

# Post's `trackingStateKey` values -> normalised status. Taken from the lookup
# table in the item-details page's JavaScript bundle; re-check if Post changes it.
POSTAT_STATUS = {
    "aviso": "created",
    "notPosted": "created",
    "pendingInformation": "created",
    "allesPost": "in_transit",
    "customsClearance": "in_transit",
    "inDistribution": "in_transit",
    "inDelivery": "out_for_delivery",
    "notified": "ready_for_pickup",
    "readyForPickUp": "ready_for_pickup",
    "readyForPickUpBox": "ready_for_pickup",
    "readyForPickUpPoint": "ready_for_pickup",
    "readyForPickUpStation": "ready_for_pickup",
    "delivered": "delivered",
    "deliveryParked": "delivered",
    # "Posted": accepted at a drop-off point. Verified against a live parcel; this is
    # not a delivery, despite the key's name.
    "deliveryHandOver": "in_transit",
    "deliveryDelayed": "attention",
    "deliveryInCustoms": "attention",
    "notReachable": "attention",
    "deliveryInterupted": "exception",
    "deliveryInReturn": "exception",
}


class CarrierError(Exception):
    """A carrier's service could not be reached or returned unusable data."""


@dataclass(frozen=True)
class Carrier:
    id: str
    name: str
    number_pattern: str                       # regex the page uses to validate input
    lookup: Callable[[str], dict[str, Any]]   # tracking number -> summary; may raise ValueError/CarrierError


def _summary(
    *,
    carrier: str,
    carrier_name: str,
    tracking_number: str,
    found: bool,
    retrieved_at: str,
    source_url: str,
    status: str = "unknown",
    status_label: str = "",
    estimated_delivery: str = "",
    sender: str = "",
    destination: str = "",
    last_event: str = "",
    last_location: str = "",
    last_event_time: str = "",
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    assert status in STATUSES, status
    return {
        "carrier": carrier,
        "carrier_name": carrier_name,
        "tracking_number": tracking_number,
        "found": found,
        "retrieved_at": retrieved_at,
        "source_url": source_url,
        "status": status,
        "status_label": status_label,
        "estimated_delivery": estimated_delivery,
        "sender": sender,
        "destination": destination,
        "last_event": last_event,
        "last_location": last_location,
        "last_event_time": last_event_time,
        "warnings": list(warnings or []),
    }


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DOTTED_DATE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_DAY_MONTH = re.compile(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?(?!\d)")


def _iso_date(text: Any, reference: datetime) -> str:
    """Parse a carrier date into YYYY-MM-DD. Anything unparseable -> "".

    Accepts '2026-11-30...', '30.11.2026', and year-less '30/11' (Post's
    'Monday, 30/11'). For a year-less date the year is taken from ``reference``
    (the lookup time), moved to next year if that would put it over a month in the past.
    """
    if not text:
        return ""
    s = str(text).replace("*", "").strip()   # Post wraps some dates in markdown bold

    if m := _ISO_DATE.match(s):
        return m.group(0)
    if m := _DOTTED_DATE.search(s):
        day, month, year = m.groups()
        return f"{year}-{month}-{day}"
    if m := _DAY_MONTH.search(s):
        day, month, year = int(m.group(1)), int(m.group(2)), m.group(3)
        try:
            if year:
                return date(int(year), month, day).isoformat()
            candidate = date(reference.year, month, day)
            if (reference.date() - candidate).days > 30:
                candidate = date(reference.year + 1, month, day)
        except ValueError:
            return ""
        return candidate.isoformat()
    return ""


def _reference_time(result: dict[str, Any]) -> datetime:
    try:
        return datetime.fromisoformat(result["retrieved_at"])
    except (KeyError, TypeError, ValueError):
        return datetime.now(timezone.utc)


def _latest_event(events: Any) -> dict[str, Any] | None:
    """Most recent event that has actually happened (scheduled future events are skipped)."""
    if not isinstance(events, list):
        return None
    done = [e for e in events if isinstance(e, dict) and e.get("shipment_event_status") != "SCHEDULED"]
    if not done:
        return None
    return max(done, key=lambda e: (e.get("timestamp") or 0, e.get("event_date_time") or ""))


def _event_time(event: dict[str, Any]) -> str:
    ts = event.get("timestamp")
    if ts:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")
    return str(event.get("event_date_time") or "")


def summarise_postat(result: dict[str, Any]) -> dict[str, Any]:
    """Convert a ``postat_tracker.track()`` result into the shared summary shape."""
    common = {
        "carrier": result["carrier"],
        "carrier_name": "Austrian Post",
        "tracking_number": result["tracking_number"],
        "retrieved_at": result["retrieved_at"],
        "source_url": result["source_url"],
        "warnings": [str(e.get("message", "")) for e in result.get("errors", []) if isinstance(e, dict)],
    }

    shipment = result.get("shipment")
    if not result.get("found") or not shipment:
        return _summary(found=False, status="unknown", status_label="Not found by Austrian Post", **common)

    reference = _reference_time(result)
    event = _latest_event(shipment.get("shipment_history_details"))
    return _summary(
        found=True,
        status=POSTAT_STATUS.get(shipment.get("tracking_state_key") or "", "unknown"),
        status_label=shipment.get("tracking_state") or "",
        estimated_delivery=_iso_date(shipment.get("estimated_delivery_date"), reference)
        or _iso_date(shipment.get("estimated_delivery_date_text"), reference),
        sender=shipment.get("sender") or "",
        destination=shipment.get("delivery_address_text") or shipment.get("delivery_address") or "",
        last_event=(event.get("tracking_desc") or event.get("tracking_state") or "") if event else "",
        last_location=(event.get("event_place_name") or "") if event else "",
        last_event_time=_event_time(event) if event else "",
        **common,
    )


def _lookup_postat(tracking_number: str) -> dict[str, Any]:
    try:
        result = postat_tracker.track(tracking_number)
    except PostAtError as exc:
        raise CarrierError(str(exc)) from exc
    return summarise_postat(result)


POST_AT = Carrier(
    id="post.at",
    name="Austrian Post",
    number_pattern=postat_tracker.TRACKING_NUMBER_RE.pattern,
    lookup=_lookup_postat,
)

CARRIERS: dict[str, Carrier] = {POST_AT.id: POST_AT}
