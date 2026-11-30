"""Carrier registry for the tracker page.

Each carrier's raw lookup is turned into one shared summary shape, so the page
never needs carrier-specific fields. To add a carrier: write a ``summarise_*``
function that returns ``_summary(...)``, then register a ``Carrier`` in ``CARRIERS``.
Carriers so far: Austrian Post (``post.at``), DHL Paket Germany (``dhl.de``), DHL Freight (``dhl.com``) and DPD Austria (``dpd.at``).

Summary fields (all strings unless noted):

- ``carrier`` / ``carrier_name``: registry id (e.g. ``post.at``) and display name
- ``tracking_number``, ``found`` (bool), ``retrieved_at``, ``source_url``
- ``status``: one of ``STATUSES`` below; ``status_label``: the carrier's own wording
- ``estimated_delivery``: ``YYYY-MM-DD`` or ``""``
- ``sender``, ``destination``
- ``last_event``, ``last_location``, ``last_event_time`` (UTC ISO-8601 or ``""``)
- ``status_detail``: the carrier's longer status text, plain text, or ``""``
- ``events`` (list of dicts): the history, newest first, each with ``time`` (UTC ISO-8601
  or ``""``), ``text`` and ``location``. Empty when the carrier gives no history
- ``warnings`` (list of str): non-fatal problems the carrier reported
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yanwen_tracker
import dhl_tracker
import dpd_tracker
import postat_tracker
from yanwen_tracker import YanwenError
from dhl_tracker import DhlDeError
from dpd_tracker import DpdError
from postat_tracker import PostAtError

__all__ = [
    "CARRIERS", "Carrier", "CarrierError", "STATUSES",
    "summarise_yanwen", "summarise_dhl", "summarise_dpd", "summarise_postat",
]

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


# DHL's tracking app reports a fixed progress bar. Its step numbers are read from
# `sendungsverlauf.fortschritt`: 1 = announced, 2 = on its way, 3+ = out for delivery.
# Only "istZugestellt" (delivered) is a hard fact; the step-to-status mapping is
# unverified against a live parcel, so re-check it when a real DHL response is available.
DHL_STAGE_STATUS = {1: "created", 2: "in_transit"}
DHL_OUT_FOR_DELIVERY_STAGE = 3

# Why DHL gives for an unknown number (keys of `sendung_nicht_gefunden`) -> our label.
DHL_NOT_FOUND_LABELS = (
    ("sendungsnummer_ungueltig", "DHL says this is not a valid tracking number"),
    ("keine_dhl_paket_sendung", "Not a DHL Paket shipment"),
    ("sendungsdaten_zu_alt", "DHL no longer shows details for this shipment"),
)

# DHL's own clock is Germany's; naive timestamps in its JSON are taken as Berlin time.
DHL_LOCAL_TZ_NAME = "Europe/Berlin"

# DPD's `lifecycle.state` codes -> normalised status. Seen in live responses: 1 = handed
# over to DPD, 2 = on its way. 5 is read as delivered: the page's own timeline stops
# drawing its "undelivered" marker at 5. Unverified against a delivered parcel.
DPD_STAGE_STATUS = {0: "created", 1: "in_transit", 2: "in_transit"}
DPD_DELIVERED_STAGE = 5

# DPD's event times are Austrian local time (compact "YYYYMMDDHHMMSS" strings).
DPD_LOCAL_TZ_NAME = "Europe/Vienna"


class CarrierError(Exception):
    """A carrier's service could not be reached or returned unusable data."""


@dataclass(frozen=True)
class Carrier:
    id: str
    name: str
    number_pattern: str                       # regex the page uses to validate input
    # (tracking number, postcode or None) -> summary; may raise ValueError/CarrierError.
    # The postcode argument is passed only when accepts_postcode is True.
    lookup: Callable[..., dict[str, Any]]
    tracking_url: str                         # carrier's own tracking page; "{number}" is replaced by the number
    example: str = ""                         # shown as the input placeholder, e.g. "RR123456789AT"
    accepts_postcode: bool = False            # the carrier reveals more details when given the recipient's postcode
    website: str = ""                         # the carrier's own home page, linked from the carrier name
    icon: str = ""                            # file name in icons/ (the pixel-art logo the page shows)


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
    status_detail: str = "",
    events: list[dict[str, str]] | None = None,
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
        "status_detail": status_detail,
        "events": list(events or []),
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


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


_UTC_MIN = datetime.min.replace(tzinfo=timezone.utc)


def _parse_dhl_time(text: Any) -> datetime | None:
    """DHL's event time as an aware datetime. Naive times are read as German local time."""
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    if moment.tzinfo is None:
        try:
            moment = moment.replace(tzinfo=ZoneInfo(DHL_LOCAL_TZ_NAME))
        except ZoneInfoNotFoundError:
            return None   # no tz database on this machine: better no time than a wrong one
    return moment


def _latest_dhl_event(events: Any) -> tuple[datetime | None, dict[str, Any]] | None:
    """The newest event in DHL's history, with its parsed time. List order breaks ties."""
    if not isinstance(events, list):
        return None
    dicts = [e for e in events if isinstance(e, dict)]
    if not dicts:
        return None
    timed = [(_parse_dhl_time(e.get("datum")), e) for e in dicts]
    best = max(range(len(timed)), key=lambda i: (timed[i][0] or _UTC_MIN, i))
    return timed[best]


def _dhl_status(delivered: bool, history: dict[str, Any], has_events: bool) -> str:
    if delivered:
        return "delivered"
    stage = history.get("fortschritt")
    if isinstance(stage, int) and not isinstance(stage, bool):
        if stage >= DHL_OUT_FOR_DELIVERY_STAGE:
            return "out_for_delivery"
        if stage in DHL_STAGE_STATUS:
            return DHL_STAGE_STATUS[stage]
    return "in_transit" if has_events else "unknown"


def _dhl_not_found_label(shipment: dict[str, Any] | None) -> str:
    reasons = _dict((shipment or {}).get("sendung_nicht_gefunden"))
    for key, label in DHL_NOT_FOUND_LABELS:
        if reasons.get(key):
            return label
    return "Not found by DHL"


def summarise_dhl(result: dict[str, Any]) -> dict[str, Any]:
    """Convert a ``dhl_tracker.track()`` result into the shared summary shape.

    Field names follow the tracking app's JSON, snake_cased by ``dhl_tracker``.
    The app's JSON is not documented, so these mappings are unverified against a live response.
    """
    common = {
        "carrier": result["carrier"],
        "carrier_name": "DHL Paket",
        "tracking_number": result["tracking_number"],
        "retrieved_at": result["retrieved_at"],
        "source_url": result["source_url"],
        "warnings": [str(e.get("message", "")) for e in result.get("errors", []) if isinstance(e, dict)],
    }

    shipment = result.get("shipment")
    if not result.get("found") or shipment is None:
        return _summary(found=False, status="unknown", status_label=_dhl_not_found_label(shipment), **common)

    details = _dict(shipment.get("sendungsdetails"))
    history = _dict(details.get("sendungsverlauf"))
    delivery = _dict(details.get("zustellung"))
    delivered = details.get("ist_zugestellt") is True
    reference = _reference_time(result)

    latest = _latest_dhl_event(history.get("events"))
    latest_time, latest_event = latest if latest else (None, {})
    if details.get("unplausibel"):
        common["warnings"] = [*common["warnings"], "DHL marked this shipment's data as implausible."]

    return _summary(
        found=True,
        status=_dhl_status(delivered, history, latest is not None),
        status_label=_text(history.get("status")),
        estimated_delivery="" if delivered else _iso_date(delivery.get("zustellzeitfenster_von"), reference),
        sender=_text(details.get("versender")),
        destination=_text(delivery.get("empfaenger")),
        last_event=_text(latest_event.get("status")),
        last_location=_text(latest_event.get("ort")),
        last_event_time=latest_time.astimezone(timezone.utc).isoformat(timespec="seconds") if latest_time else "",
        **common,
    )


def _parse_dpd_time(text: Any) -> datetime | None:
    """DPD's compact event time ("20261123133300") as an aware datetime, read as Vienna time."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.strptime(text, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    try:
        return moment.replace(tzinfo=ZoneInfo(DPD_LOCAL_TZ_NAME))
    except ZoneInfoNotFoundError:
        return None   # no tz database on this machine: better no time than a wrong one


def _latest_dpd_entry(entries: Any) -> tuple[datetime | None, dict[str, Any]] | None:
    """The newest entry in DPD's lifecycle, with its parsed time. List order breaks ties."""
    if not isinstance(entries, list):
        return None
    dicts = [e for e in entries if isinstance(e, dict)]
    if not dicts:
        return None
    timed = [(_parse_dpd_time(e.get("datetime")), e) for e in dicts]
    best = max(range(len(timed)), key=lambda i: (timed[i][0] or _UTC_MIN, i))
    return timed[best]


def _dpd_status(shipment: dict[str, Any]) -> str:
    flags = _dict(shipment.get("state"))
    lifecycle = _dict(shipment.get("lifecycle"))
    stage = lifecycle.get("state")
    stage_is_int = isinstance(stage, int) and not isinstance(stage, bool)

    if flags.get("delivered") is True or (stage_is_int and stage == DPD_DELIVERED_STAGE):
        return "delivered"
    if lifecycle.get("return") or lifecycle.get("is_retoure"):
        return "exception"
    if stage_is_int and stage in DPD_STAGE_STATUS:
        return DPD_STAGE_STATUS[stage]
    return "in_transit" if _latest_dpd_entry(lifecycle.get("entries")) else "unknown"


def _dpd_place(depot_data: Any) -> str:
    """DPD gives a depot as ``[city, country code]``; show it as "City, CC"."""
    if isinstance(depot_data, list):
        parts = [_text(p) for p in depot_data]
        return ", ".join(p for p in parts if p)
    return ""


def _dpd_sender(shipment: dict[str, Any]) -> str:
    return _text(shipment.get("sender_company_name")) or _text(shipment.get("sender_name1"))


def _dpd_destination(shipment: dict[str, Any]) -> str:
    # For a parcel sent to a pickup shop, name1 is the shop and company is the recipient.
    names = []
    for field in ("consignee_name1", "consignee_company_name"):
        name = _text(shipment.get(field))
        if name and name not in names:
            names.append(name)
    city_line = " ".join(p for p in (_text(shipment.get("consignee_addr_postcode")),
                                     _text(shipment.get("consignee_addr_city"))) if p)
    parts = (*names, _text(shipment.get("consignee_addr_street")), city_line,
             _text(shipment.get("consignee_addr_country")))
    return ", ".join(p for p in parts if p)


_HTML_TAG = re.compile(r"<[^>]+>")


def _plain_text(value: Any) -> str:
    """DPD's status texts contain HTML line breaks. Return the text on one line."""
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(_HTML_TAG.sub(" ", value)).split())


def _dpd_events(entries: Any) -> list[dict[str, str]]:
    """Every lifecycle entry, newest first, as ``{time, text, location}``."""
    if not isinstance(entries, list):
        return []
    dicts = [e for e in entries if isinstance(e, dict)]
    timed = [(_parse_dpd_time(e.get("datetime")), i, e) for i, e in enumerate(dicts)]
    timed.sort(key=lambda t: (t[0] or _UTC_MIN, t[1]), reverse=True)
    return [
        {
            "time": moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else "",
            "text": _text(_dict(e.get("state")).get("text")),
            "location": _dpd_place(e.get("depot_data")),
        }
        for moment, _, e in timed
    ]


def summarise_dpd(result: dict[str, Any]) -> dict[str, Any]:
    """Convert a ``dpd_tracker.track()`` result into the shared summary shape.

    Field names follow DPD's search response, snake_cased by ``dpd_tracker``.

    Sender, recipient, the status detail and the event history come only from a
    *verified* record, i.e. when the recipient's postcode was given and DPD accepted
    it. Without that, the summary is the same as the search gives: the latest event
    and the carrier's status label.
    """
    common = {
        "carrier": result["carrier"],
        "carrier_name": "DPD Austria",
        "tracking_number": result["tracking_number"],
        "retrieved_at": result["retrieved_at"],
        "source_url": result["source_url"],
        "warnings": [str(e.get("message", "")) for e in result.get("errors", []) if isinstance(e, dict)],
    }

    shipment = result.get("shipment")
    if not result.get("found") or not shipment:
        return _summary(found=False, status="unknown", status_label="Not found by DPD", **common)

    reference = _reference_time(result)
    lifecycle = _dict(shipment.get("lifecycle"))
    latest = _latest_dpd_entry(lifecycle.get("entries"))
    latest_time, latest_entry = latest if latest else (None, {})
    latest_state = _dict(latest_entry.get("state"))
    verified = shipment.get("verified") is True

    return _summary(
        found=True,
        status=_dpd_status(shipment),
        status_label=_text(lifecycle.get("state_info")),
        estimated_delivery=_iso_date(lifecycle.get("deliver_date"), reference),
        sender=_dpd_sender(shipment) if verified else "",
        destination=_dpd_destination(shipment) if verified else "",
        last_event=_text(latest_state.get("text")),
        last_location=_dpd_place(latest_entry.get("depot_data")),
        last_event_time=latest_time.astimezone(timezone.utc).isoformat(timespec="seconds") if latest_time else "",
        status_detail=_plain_text(_dict(shipment.get("state")).get("status_message")) if verified else "",
        events=_dpd_events(lifecycle.get("entries")) if verified else [],
        **common,
    )



# Yanwen's status words: the page's own Chinese values (its status filters, and the
# `status` attribute on each parcel) -> (normalised status, the page's English label).
# "运输途中" (in transit) was checked against a live parcel. The others come from the site's
# status filters and are not yet checked against a parcel in that state. "追踪结束" (end of
# tracking) does not say whether the parcel was delivered, so it is not guessed.
YANWEN_STATUS = {
    "查询不到": ("unknown", "Not_Found"),
    "制单完成": ("created", "Info_Received"),
    "运输途中": ("in_transit", "In_Transportation"),
    "正在派送": ("out_for_delivery", "Out_For_Delivery"),
    "到达待取": ("ready_for_pickup", "Available_For_Pick_Up"),
    "投递成功": ("delivered", "Delivered"),
    "追踪结束": ("unknown", "End_of_Tracking"),
    "投递失败": ("attention", "Undelivered"),
    "包裹异常": ("exception", "Exception"),
    "包裹退回": ("exception", "Returned"),
}


def _gmt_offset(text: str) -> timezone | None:
    """Yanwen's offset text ("+08", "-05", "+0530", "+05:30") as a timezone. None if unusable."""
    match = re.fullmatch(r"([+-])(\d{2}):?(\d{2})?", text)
    if match is None:
        return None
    sign, hours, minutes = match.groups()
    delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
    try:
        return timezone(-delta if sign == "-" else delta)
    except ValueError:   # an offset of a day or more
        return None


def _yanwen_time(text: str, gmt: str) -> datetime | None:
    """A Yanwen event time ("2026-11-28 08:02:00") with its GMT offset ("+08") as an aware datetime."""
    if not text or not gmt:
        return None
    try:
        moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    offset = _gmt_offset(gmt)
    return moment.replace(tzinfo=offset) if offset else None


def _yanwen_events(entries: Any) -> list[dict[str, str]]:
    """Every history line, newest first, as ``{time, text, location}``. Yanwen gives no location."""
    if not isinstance(entries, list):
        return []
    dicts = [e for e in entries if isinstance(e, dict)]
    timed = [(_yanwen_time(_text(e.get("time")), _text(e.get("gmt"))), i, e) for i, e in enumerate(dicts)]
    # Same-time lines keep the page's own order (the page lists the newer one first).
    timed.sort(key=lambda t: (t[0] or _UTC_MIN, -t[1]), reverse=True)
    return [
        {
            "time": moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else "",
            "text": _text(e.get("text")),
            "location": "",
        }
        for moment, _, e in timed
    ]


def summarise_yanwen(result: dict[str, Any]) -> dict[str, Any]:
    """Convert a ``yanwen_tracker.track()`` result into the shared summary shape.

    The page gives the status and the full history for every parcel it lists, so both
    are filled in when the parcel is found. It gives no sender, destination or estimate.
    """
    common = {
        "carrier": result["carrier"],
        "carrier_name": "Yanwen",
        "tracking_number": result["tracking_number"],
        "retrieved_at": result["retrieved_at"],
        "source_url": result["source_url"],
        "warnings": [str(e.get("message", "")) for e in result.get("errors", []) if isinstance(e, dict)],
    }

    shipment = result.get("shipment")
    if not result.get("found") or not shipment:
        return _summary(found=False, status="unknown", status_label="Not found by Yanwen", **common)

    key = _text(shipment.get("status_key"))
    # A status word we have not mapped is shown as the carrier wrote it.
    status, label = YANWEN_STATUS.get(key, ("unknown", key))
    events = _yanwen_events(shipment.get("events"))
    latest = events[0] if events else {}
    return _summary(
        found=True,
        status=status,
        status_label=label,
        last_event=latest.get("text", ""),
        last_event_time=latest.get("time", ""),
        events=events,
        **common,
    )


def _lookup_postat(tracking_number: str) -> dict[str, Any]:
    try:
        result = postat_tracker.track(tracking_number)
    except PostAtError as exc:
        raise CarrierError(str(exc)) from exc
    return summarise_postat(result)


def _lookup_dhl(tracking_number: str) -> dict[str, Any]:
    try:
        result = dhl_tracker.track(tracking_number)
    except DhlDeError as exc:
        raise CarrierError(str(exc)) from exc
    return summarise_dhl(result)


def _lookup_dhl_freight(tracking_number: str) -> dict[str, Any]:
    # No working lookup yet. dhl.com's public tracking endpoints answer "Your tracking attempt
    # has been blocked", and DHL's Unified Tracking API needs a DHL-API-Key. Until one of those
    # is available, the lane shows this message on every refresh, as DHL Paket does.
    raise CarrierError(
        "DHL Freight lookups are not available yet: dhl.com blocks requests from this server "
        "and DHL's tracking API needs an API key."
    )


def _lookup_dpd(tracking_number: str, postcode: str | None = None) -> dict[str, Any]:
    try:
        result = dpd_tracker.track(tracking_number, postcode=postcode or None)
    except DpdError as exc:
        raise CarrierError(str(exc)) from exc
    return summarise_dpd(result)


def _lookup_yanwen(tracking_number: str) -> dict[str, Any]:
    try:
        result = yanwen_tracker.track(tracking_number)
    except YanwenError as exc:
        raise CarrierError(str(exc)) from exc
    return summarise_yanwen(result)


# Pages the page links to when a user clicks a carrier name. These open in a browser tab,
# so they are not scraped. post.at and DHL match the scrapers' own source_url. The DPD
# link has no {number}: mydpd.at has no URL that opens a given parcel (its search box
# only takes the number as typed input), so the user pastes the number there.
POST_AT = Carrier(
    id="post.at",
    website="https://www.post.at/",
    icon="austrian-post.png",
    name="Austrian Post",
    number_pattern=postat_tracker.TRACKING_NUMBER_RE.pattern,
    lookup=_lookup_postat,
    tracking_url="https://www.post.at/v2/tnt/en/item-details?snr={number}",
    example="RR123456789AT",
)

DHL_DE = Carrier(
    id="dhl.de",
    website="https://www.dhl.de/",
    icon="dhl.png",
    name="DHL Paket",
    number_pattern=dhl_tracker.TRACKING_NUMBER_RE.pattern,
    lookup=_lookup_dhl,
    tracking_url="https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html?piececode={number}",
    example="00340000000000000000",
)

# DHL Freight (road freight, dhl.com). Two number forms were seen: "FRT-" plus 9 digits, and
# "XXX-XX-" plus 7 digits. The pattern is our guess at both; loosen it if DHL uses other forms.
DHL_FREIGHT_NUMBER_PATTERN = r"^[A-Za-z]{3}(-[A-Za-z]{2})?-[0-9]{7,9}$"

DHL_FREIGHT = Carrier(
    id="dhl.com",
    website="https://www.dhl.com/at-de/",
    icon="dhl.png",                           # the same DHL logo as DHL Paket
    name="DHL Freight",
    number_pattern=DHL_FREIGHT_NUMBER_PATTERN,
    lookup=_lookup_dhl_freight,
    tracking_url="https://www.dhl.com/at-de/home/sendungsverfolgung.html?tracking-id={number}",
    example="FRT-000000000",
)

DPD_AT = Carrier(
    id="dpd.at",
    website="https://www.dpd.at/",
    icon="dpd.png",
    name="DPD Austria",
    number_pattern=dpd_tracker.TRACKING_NUMBER_RE.pattern,
    lookup=_lookup_dpd,
    tracking_url="https://www.mydpd.at/webpaket",
    example="00000000000000",
    accepts_postcode=True,
)

# Yanwen's site has no per-parcel link to open: its search box takes the number as typed
# input, so the user pastes it there, as for DPD. The site is the YW56 (Yanwen) tracking page.
YANWEN = Carrier(
    id="yw56.com.cn",
    website="https://www.yw56.com.cn/en/",
    icon="yanwen.png",
    name="Yanwen",
    number_pattern=yanwen_tracker.TRACKING_NUMBER_RE.pattern,
    lookup=_lookup_yanwen,
    tracking_url="https://track.yw56.com.cn/en/index",
    example="UL100000001YP",
)

CARRIERS: dict[str, Carrier] = {carrier.id: carrier for carrier in (POST_AT, DHL_DE, DHL_FREIGHT, DPD_AT, YANWEN)}
