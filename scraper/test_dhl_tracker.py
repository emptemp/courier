"""Offline tests for dhl_tracker.py and the DHL part of providers.py.

Run with: python -m unittest -v test_dhl_tracker

The responses below are built from the field names in DHL's tracking app bundle,
not captured from a live response (DHL's search endpoint was not answering from the
development machine when these were written). Re-capture a real response and check
these shapes before relying on the status mapping.
"""

import re
import unittest
from unittest import mock

import requests
from requests.structures import CaseInsensitiveDict

import dhl_tracker
from dhl_tracker import DhlDeError, DhlDeTracker
import providers
from providers import CARRIERS, CarrierError, STATUSES, summarise_dhl, summarise_postat

NUMBER = "00340498765432109876"
ERROR_PAGE = "/de/toolbar/errors/fehlermeldung.html"


def raw_result(shipment=None, found=True):
    """Shape of dhl_tracker.track() output."""
    return {
        "carrier": "dhl.de",
        "tracking_number": NUMBER,
        "found": found,
        "retrieved_at": "2026-11-27T10:00:00+00:00",
        "source_url": dhl_tracker.PAGE_URL + "?piececode=" + NUMBER,
        "shipment": shipment,
        "errors": [],
    }


def app_shipment(delivered=False, stage=2, events=None, **extra):
    """A shipment as the tracking app's JSON has it (camelCase, before snake_casing)."""
    shipment = {
        "id": NUMBER,
        "hasCompleteDetails": True,
        "sendungsdetails": {
            "istZugestellt": delivered,
            "versender": "Beispiel GmbH",
            "unplausibel": False,
            "sendungsverlauf": {
                "status": "Die Sendung ist unterwegs.",
                "fortschritt": stage,
                "maximalFortschritt": 4,
                "events": events if events is not None else [
                    {"datum": "2026-11-25T09:40", "ort": "Hamburg", "status": "Sendung in Hamburg angekommen", "ruecksendung": False},
                    {"datum": "2026-11-24T08:15", "ort": "Bonn", "status": "Sendung im Paketzentrum bearbeitet", "ruecksendung": False},
                ],
            },
            "zustellung": {"zustellOrt": "wunschort", "zustellzeitfensterVon": "2026-11-30T08:00:00"},
        },
    }
    shipment.update(extra)
    return dhl_tracker._normalise_keys(shipment)


class SummariseTests(unittest.TestCase):
    def test_in_transit_takes_the_newest_event_whatever_the_order(self):
        s = summarise_dhl(raw_result(app_shipment()))

        self.assertTrue(s["found"])
        self.assertEqual(s["status"], "in_transit")
        self.assertEqual(s["status_label"], "Die Sendung ist unterwegs.")
        self.assertEqual(s["last_event"], "Sendung in Hamburg angekommen")
        self.assertEqual(s["last_location"], "Hamburg")
        self.assertEqual(s["sender"], "Beispiel GmbH")
        self.assertEqual(s["estimated_delivery"], "2026-11-30")

    def test_naive_event_time_is_german_local_time(self):
        s = summarise_dhl(raw_result(app_shipment()))
        # 09:40 in Berlin in late November is UTC+1, so 08:40 UTC.
        self.assertEqual(s["last_event_time"], "2026-11-25T08:40:00+00:00")

    def test_event_time_with_an_offset_is_kept(self):
        events = [{"datum": "2026-11-25T09:40:00+01:00", "ort": "Hamburg", "status": "x", "ruecksendung": False}]
        s = summarise_dhl(raw_result(app_shipment(events=events)))
        self.assertEqual(s["last_event_time"], "2026-11-25T08:40:00+00:00")

    def test_progress_steps_map_to_statuses(self):
        cases = {1: "created", 2: "in_transit", 3: "out_for_delivery", 4: "out_for_delivery"}
        for stage, expected in cases.items():
            with self.subTest(stage=stage):
                s = summarise_dhl(raw_result(app_shipment(stage=stage)))
                self.assertEqual(s["status"], expected)

    def test_delivered_flag_wins_and_clears_the_estimate(self):
        s = summarise_dhl(raw_result(app_shipment(delivered=True, stage=4)))
        self.assertEqual(s["status"], "delivered")
        self.assertEqual(s["estimated_delivery"], "")

    def test_no_progress_falls_back_to_events_then_unknown(self):
        s = summarise_dhl(raw_result(app_shipment(stage=None)))
        self.assertEqual(s["status"], "in_transit")

        s = summarise_dhl(raw_result(app_shipment(stage=None, events=[])))
        self.assertEqual(s["status"], "unknown")
        self.assertEqual((s["last_event"], s["last_location"], s["last_event_time"]), ("", "", ""))

    def test_bool_is_not_read_as_a_progress_step(self):
        s = summarise_dhl(raw_result(app_shipment(stage=True)))
        self.assertEqual(s["status"], "in_transit")   # True would otherwise be step 1 ("created")

    def test_unknown_number_gives_the_reason_DHL_gives(self):
        cases = {
            "sendungsnummerUngueltig": "DHL says this is not a valid tracking number",
            "keineDhlPaketSendung": "Not a DHL Paket shipment",
            "sendungsdatenZuAlt": "DHL no longer shows details for this shipment",
        }
        for flag, label in cases.items():
            with self.subTest(flag=flag):
                shipment = {"id": NUMBER, "sendungNichtGefunden": {flag: True}}
                s = summarise_dhl(raw_result(dhl_tracker._normalise_keys(shipment), found=False))
                self.assertFalse(s["found"])
                self.assertEqual(s["status"], "unknown")
                self.assertEqual(s["status_label"], label)

    def test_unknown_number_without_a_known_reason(self):
        shipment = dhl_tracker._normalise_keys({"id": NUMBER, "sendungNichtGefunden": {"keineDatenVerfuegbar": True}})
        s = summarise_dhl(raw_result(shipment, found=False))
        self.assertEqual(s["status_label"], "Not found by DHL")

    def test_no_shipment_at_all(self):
        s = summarise_dhl(raw_result(None, found=False))
        self.assertFalse(s["found"])
        self.assertEqual(s["status_label"], "Not found by DHL")
        self.assertEqual(s["carrier_name"], "DHL Paket")

    def test_implausible_data_adds_a_warning(self):
        shipment = app_shipment()
        shipment["sendungsdetails"]["unplausibel"] = True
        s = summarise_dhl(raw_result(shipment))
        self.assertEqual(s["warnings"], ["DHL marked this shipment's data as implausible."])

    def test_summary_has_the_same_keys_as_post_at(self):
        dhl = summarise_dhl(raw_result(app_shipment()))
        post = summarise_postat({
            "carrier": "post.at", "tracking_number": "RR123456789AT", "found": False,
            "retrieved_at": "2026-11-27T10:00:00+00:00", "source_url": "x", "shipment": None, "errors": [],
        })
        self.assertEqual(set(dhl), set(post))

    def test_every_status_it_returns_is_a_known_status(self):
        for stage in (None, 1, 2, 3, 4):
            for delivered in (False, True):
                with self.subTest(stage=stage, delivered=delivered):
                    s = summarise_dhl(raw_result(app_shipment(delivered=delivered, stage=stage)))
                    self.assertIn(s["status"], STATUSES)

    def test_partial_shipment_does_not_crash(self):
        s = summarise_dhl(raw_result({}))
        self.assertTrue(s["found"])
        self.assertEqual(s["status"], "unknown")


class RegistryTests(unittest.TestCase):
    def test_registry_contains_dhl_with_matching_pattern(self):
        dhl = CARRIERS["dhl.de"]
        self.assertEqual(dhl.name, "DHL Paket")
        self.assertEqual(dhl.number_pattern, r"^[0-9]{10,22}$")
        self.assertEqual(dhl.example, "00340000000000000000")

    def test_pattern_accepts_dhl_numbers_and_rejects_post_numbers(self):
        pattern = re.compile(CARRIERS["dhl.de"].number_pattern)
        self.assertTrue(pattern.fullmatch(NUMBER))
        self.assertFalse(pattern.fullmatch("RR123456789AT"))
        self.assertFalse(pattern.fullmatch("123"))

    def test_the_example_is_itself_valid(self):
        dhl = CARRIERS["dhl.de"]
        self.assertTrue(re.fullmatch(dhl.number_pattern, dhl.example))

    def test_lookup_turns_tracker_errors_into_carrier_errors(self):
        with mock.patch.object(dhl_tracker, "track", side_effect=DhlDeError("boom")):
            with self.assertRaises(CarrierError) as ctx:
                providers._lookup_dhl(NUMBER)
        self.assertEqual(str(ctx.exception), "boom")


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None, headers=None):
        self.status_code = status_code
        self._body = body
        self._text = text if text is not None else ("" if body is None else "{}")
        self.headers = CaseInsensitiveDict(headers or {})

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


class FakeSession:
    """Answers GET requests from a queue and records what was asked."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        self.calls.append({"url": url, "headers": dict(headers or {}), "allow_redirects": allow_redirects})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def config_ok(token="tok-1"):
    return FakeResponse(200, {"verfolgenCsrfToken": token, "verfolgenDataPath": "/int-verfolgen/data"})


def search_ok(*shipments, **extra):
    return FakeResponse(200, {"sendungen": list(shipments), **extra})


class TrackerFlowTests(unittest.TestCase):
    def test_fetches_token_then_searches_with_it(self):
        session = FakeSession(config_ok("tok-1"), search_ok(app_shipment()))
        result = DhlDeTracker(session=session).track(NUMBER)

        self.assertEqual(len(session.calls), 2)
        config, search = session.calls
        self.assertIn("/int-verfolgen/data/config", config["url"])
        self.assertNotIn("verfolgen-CSRF-token", config["headers"])
        self.assertIn(f"/int-verfolgen/data/search?piececode={NUMBER}&noRedirect=true", search["url"])
        self.assertEqual(search["headers"]["verfolgen-CSRF-token"], "tok-1")
        self.assertEqual(search["headers"]["verfolgen-wg"], "0")

        self.assertTrue(result["found"])
        self.assertEqual(result["carrier"], "dhl.de")
        self.assertIs(result["shipment"]["sendungsdetails"]["ist_zugestellt"], False)
        self.assertEqual(result["errors"], [])

    def test_redirects_are_not_followed(self):
        session = FakeSession(config_ok(), search_ok(app_shipment()))
        DhlDeTracker(session=session).track(NUMBER)
        self.assertFalse(session.calls[0]["allow_redirects"])
        self.assertFalse(session.calls[1]["allow_redirects"])

    def test_token_is_fetched_once_per_tracker(self):
        session = FakeSession(config_ok(), search_ok(app_shipment()), search_ok(app_shipment()))
        tracker = DhlDeTracker(session=session)
        tracker.track(NUMBER)
        tracker.track(NUMBER)
        self.assertEqual(sum("/config" in c["url"] for c in session.calls), 1)

    def test_token_refreshed_from_the_response_header_is_used_next(self):
        refreshed = FakeResponse(200, {"sendungen": [app_shipment()]}, headers={"Verfolgen-CSRF-Token": "tok-2"})
        session = FakeSession(config_ok("tok-1"), refreshed, search_ok(app_shipment()))
        tracker = DhlDeTracker(session=session)
        tracker.track(NUMBER)
        tracker.track(NUMBER)
        self.assertEqual(session.calls[2]["headers"]["verfolgen-CSRF-token"], "tok-2")

    def test_redirect_to_the_error_page_is_reported(self):
        failing = FakeResponse(303, headers={"Location": ERROR_PAGE})
        session = FakeSession(config_ok(), failing)
        with self.assertRaises(DhlDeError) as ctx:
            DhlDeTracker(session=session).track(NUMBER)
        self.assertIn("redirect", str(ctx.exception))
        self.assertIn(ERROR_PAGE, str(ctx.exception))

    def test_server_error_is_reported(self):
        session = FakeSession(config_ok(), FakeResponse(500))
        with self.assertRaisesRegex(DhlDeError, "HTTP 500"):
            DhlDeTracker(session=session).track(NUMBER)

    def test_config_without_token_is_an_error(self):
        session = FakeSession(FakeResponse(200, {"verfolgenDataPath": "/x"}))
        with self.assertRaisesRegex(DhlDeError, "CSRF token"):
            DhlDeTracker(session=session).track(NUMBER)

    def test_non_json_is_an_error(self):
        session = FakeSession(config_ok(), FakeResponse(200, text="<html>"))
        with self.assertRaisesRegex(DhlDeError, "not valid JSON"):
            DhlDeTracker(session=session).track(NUMBER)

    def test_missing_sendungen_list_is_an_error(self):
        session = FakeSession(config_ok(), FakeResponse(200, {"something": "else"}))
        with self.assertRaisesRegex(DhlDeError, "sendungen"):
            DhlDeTracker(session=session).track(NUMBER)

    def test_rate_limit_is_reported(self):
        session = FakeSession(config_ok(), FakeResponse(200, {"isRateLimited": True, "sendungen": []}))
        with self.assertRaisesRegex(DhlDeError, "rate limit"):
            DhlDeTracker(session=session).track(NUMBER)

    def test_network_failure_is_wrapped(self):
        session = FakeSession(requests.ConnectionError("no route"))
        with self.assertRaisesRegex(DhlDeError, "request to DHL failed"):
            DhlDeTracker(session=session).track(NUMBER)

    def test_no_shipments_means_not_found_without_shipment(self):
        session = FakeSession(config_ok(), search_ok())
        result = DhlDeTracker(session=session).track(NUMBER)
        self.assertFalse(result["found"])
        self.assertIsNone(result["shipment"])

    def test_unknown_number_keeps_the_reason(self):
        unknown = {"id": NUMBER, "sendungNichtGefunden": {"sendungsnummerUngueltig": True}}
        session = FakeSession(config_ok(), search_ok(unknown))
        result = DhlDeTracker(session=session).track(NUMBER)
        self.assertFalse(result["found"])
        self.assertTrue(result["shipment"]["sendung_nicht_gefunden"]["sendungsnummer_ungueltig"])

    def test_other_shipments_in_the_list_are_ignored_for_matching(self):
        other = {"id": "00340000000000000001", "sendungsdetails": {"istZugestellt": True}}
        session = FakeSession(config_ok(), search_ok(other, app_shipment()))
        result = DhlDeTracker(session=session).track(NUMBER)
        self.assertEqual(result["shipment"]["id"], NUMBER)

    def test_invalid_number_makes_no_request(self):
        session = FakeSession()
        tracker = DhlDeTracker(session=session)
        for bad in ["", "123", "RR123456789AT", "0034043416109404255 7x", "0" * 23]:
            with self.subTest(number=bad):
                with self.assertRaises(ValueError):
                    tracker.track(bad)
        self.assertEqual(session.calls, [])

    def test_whitespace_around_the_number_is_stripped(self):
        session = FakeSession(config_ok(), search_ok(app_shipment()))
        result = DhlDeTracker(session=session).track(f"  {NUMBER}  ")
        self.assertEqual(result["tracking_number"], NUMBER)


if __name__ == "__main__":
    unittest.main()
