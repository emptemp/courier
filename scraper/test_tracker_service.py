"""Offline tests for providers.py and server.py. Run with: python -m unittest -v test_tracker_service"""

import http.client
import json
import re
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from parcel_store import ParcelStore
from postat_tracker import PostAtError
import providers
from providers import CARRIERS, CarrierError, STATUSES, summarise_postat
from server import TrackerServer


def raw_result(shipment=None, found=True, errors=None):
    """Shape of postat_tracker.track() output."""
    return {
        "carrier": "post.at",
        "tracking_number": "RR123456789AT",
        "found": found,
        "retrieved_at": "2026-11-27T10:00:00+00:00",
        "source_url": "https://www.post.at/v2/tnt/en/item-details?snr=RR123456789AT",
        "shipment": shipment,
        "errors": errors or [],
    }


def event(state_key, state, desc, place, ts, status="COMPLETED"):
    return {
        "shipment_event_status": status,
        "tracking_state_key": state_key,
        "tracking_state": state,
        "tracking_desc": desc,
        "event_place_name": place,
        "event_date_time": "2026-11-26T14:20:00",
        "timestamp": ts,
    }


# 2026-11-26 13:20:00 UTC
TS_OLD = int(datetime(2026, 11, 26, 13, 20, tzinfo=timezone.utc).timestamp())
TS_NEW = TS_OLD + 3600


class SummariseTests(unittest.TestCase):
    def test_not_found_is_a_clean_summary(self):
        s = summarise_postat(raw_result(shipment=None, found=False))
        self.assertFalse(s["found"])
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["carrier"], "post.at")
        self.assertEqual(s["carrier_name"], "Austrian Post")
        self.assertEqual(s["status_label"], "Not found by Austrian Post")
        self.assertEqual(s["last_event"], "")

    def test_in_delivery_maps_to_out_for_delivery_and_picks_latest_event(self):
        shipment = {
            "tracking_state": "In delivery",
            "tracking_state_key": "inDelivery",
            "sender": "Berlin Shop GmbH",
            "delivery_address_text": "Hauptstrasse 1, 1010 Wien",
            "estimated_delivery_date": None,
            "estimated_delivery_date_text": "Expected on 27.11.2026",
            # Deliberately out of order: the newest event must win, whatever the list order.
            "shipment_history_details": [
                event("inDistribution", "In distribution", "Arrived at sorting centre", "Wien Hub", TS_OLD),
                event("inDelivery", "In delivery", "Out for delivery", "Wien 1010", TS_NEW),
                {"shipment_event_status": "SCHEDULED", "tracking_state": "Expected",
                 "timestamp": TS_NEW + 99999, "event_place_name": "Future", "tracking_desc": "later"},
            ],
        }
        s = summarise_postat(raw_result(shipment))

        self.assertTrue(s["found"])
        self.assertEqual(s["status"], "out_for_delivery")
        self.assertEqual(s["status_label"], "In delivery")
        self.assertEqual(s["estimated_delivery"], "2026-11-27")
        self.assertEqual(s["sender"], "Berlin Shop GmbH")
        self.assertEqual(s["destination"], "Hauptstrasse 1, 1010 Wien")
        self.assertEqual(s["last_event"], "Out for delivery")
        self.assertEqual(s["last_location"], "Wien 1010")
        self.assertEqual(s["last_event_time"], "2026-11-26T14:20:00+00:00")

    def test_every_known_post_state_maps_to_a_valid_status(self):
        for key, status in providers.POSTAT_STATUS.items():
            with self.subTest(key=key):
                self.assertIn(status, STATUSES)
                s = summarise_postat(raw_result({"tracking_state_key": key, "tracking_state": key}))
                self.assertEqual(s["status"], status)

    def test_delivered_and_problem_states(self):
        cases = {
            "delivered": "delivered",
            "deliveryParked": "delivered",
            "deliveryInCustoms": "attention",
            "deliveryInterupted": "exception",
            "deliveryInReturn": "exception",
        }
        for key, expected in cases.items():
            with self.subTest(key=key):
                s = summarise_postat(raw_result({"tracking_state_key": key}))
                self.assertEqual(s["status"], expected)

    def test_unknown_state_key_falls_back_to_unknown_but_keeps_label(self):
        s = summarise_postat(raw_result({"tracking_state_key": "brandNewState", "tracking_state": "Something new"}))
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["status_label"], "Something new")

    def test_estimated_date_prefers_iso_field_then_text(self):
        s = summarise_postat(raw_result({"tracking_state_key": "inDistribution",
                                         "estimated_delivery_date": "2026-12-02T00:00:00"}))
        self.assertEqual(s["estimated_delivery"], "2026-12-02")
        s = summarise_postat(raw_result({"tracking_state_key": "inDistribution",
                                         "estimated_delivery_date": None,
                                         "estimated_delivery_date_text": "Expected on 03.12.2026"}))
        self.assertEqual(s["estimated_delivery"], "2026-12-03")
        s = summarise_postat(raw_result({"tracking_state_key": "inDistribution"}))
        self.assertEqual(s["estimated_delivery"], "")

    def test_graphql_warnings_are_passed_through(self):
        s = summarise_postat(raw_result({"tracking_state_key": "delivered"},
                                        errors=[{"message": "not authorised"}]))
        self.assertEqual(s["warnings"], ["not authorised"])

    def test_missing_history_gives_empty_event_fields(self):
        s = summarise_postat(raw_result({"tracking_state_key": "aviso", "shipment_history_details": None}))
        self.assertEqual((s["last_event"], s["last_location"], s["last_event_time"]), ("", "", ""))

    def test_every_summary_has_the_same_keys(self):
        full = summarise_postat(raw_result({"tracking_state_key": "delivered"}))
        missing = summarise_postat(raw_result(None, found=False))
        self.assertEqual(set(full), set(missing))

    def test_registry_contains_post_at_with_matching_pattern(self):
        post = CARRIERS["post.at"]
        self.assertEqual(post.name, "Austrian Post")
        self.assertEqual(post.number_pattern, r"^[A-Za-z0-9]{6,30}$")


class RealParcelTests(unittest.TestCase):
    """Regression fixture: trimmed from a live post.at response (parcel 1041523456789012345602, 2026-11-27)."""

    def setUp(self):
        self.result = raw_result({
            "tracking_state": "Posted",
            "tracking_state_key": "deliveryHandOver",
            "sender": None,
            "recipient": "",
            "estimated_delivery_date_text": "Approximately **Monday, 30/11**",
            "estimated_delivery_date": "Monday, 30/11",
            "delivery_address_text": "",
            "shipment_history_details": [
                {"shipment_event_status": "SCHEDULED", "tracking_state_key": "delivered",
                 "tracking_state": "Delivered", "tracking_desc": None, "event_place_name": None,
                 "event_date_time": None, "timestamp": None},
                {"shipment_event_status": "INPROGRESS", "tracking_state_key": "deliveryHandOver",
                 "tracking_state": "Posted", "tracking_desc": "Shipment accepted at self-service station",
                 "event_place_name": "Postcode 6023", "event_date_time": "27/11/2026 13:03",
                 "timestamp": 1795780996, "state_info": []},
                {"shipment_event_status": "COMPLETED", "tracking_state_key": "aviso",
                 "tracking_state": "Announced", "tracking_desc": "Sender is preparing the shipment for shipping",
                 "event_place_name": "", "event_date_time": "27/11/2026 12:37",
                 "timestamp": 1795779434, "state_info": []},
            ],
            "shipment_dimensions": {"weight_text": "0.30 kg"},
        })
        self.result["tracking_number"] = "1041523456789012345602"
        self.result["retrieved_at"] = "2026-11-27T19:03:51+00:00"

    def test_posted_parcel_is_in_transit_not_delivered(self):
        s = summarise_postat(self.result)
        self.assertEqual(s["status"], "in_transit")
        self.assertEqual(s["status_label"], "Posted")
        self.assertEqual(s["last_event"], "Shipment accepted at self-service station")
        self.assertEqual(s["last_location"], "Postcode 6023")
        self.assertEqual(s["last_event_time"], "2026-11-27T12:03:16+00:00")   # 13:03 Vienna time
        self.assertEqual(s["sender"], "")                                     # null from the API
        self.assertEqual(s["destination"], "")

    def test_year_less_estimate_is_resolved_against_lookup_date(self):
        s = summarise_postat(self.result)
        self.assertEqual(s["estimated_delivery"], "2026-11-30")


class IsoDateTests(unittest.TestCase):
    REF = datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc)

    def parse(self, text, ref=None):
        return providers._iso_date(text, ref or self.REF)

    def test_formats(self):
        self.assertEqual(self.parse("2026-12-02T00:00:00"), "2026-12-02")
        self.assertEqual(self.parse("Expected on 03.12.2026"), "2026-12-03")
        self.assertEqual(self.parse("Monday, 30/11"), "2026-11-30")
        self.assertEqual(self.parse("Approximately **Monday, 30/11**"), "2026-11-30")
        self.assertEqual(self.parse("5.12."), "2026-12-05")

    def test_year_rolls_over_when_the_day_has_passed(self):
        self.assertEqual(self.parse("02/01", datetime(2026, 12, 28, tzinfo=timezone.utc)), "2027-01-02")

    def test_recent_past_stays_in_this_year(self):
        # A date a few days before the lookup is kept (e.g. "yesterday"), not pushed to next year.
        self.assertEqual(self.parse("25/11"), "2026-11-25")

    def test_garbage_and_impossible_dates(self):
        self.assertEqual(self.parse(""), "")
        self.assertEqual(self.parse(None), "")
        self.assertEqual(self.parse("soon"), "")
        self.assertEqual(self.parse("31/02"), "")
        self.assertEqual(self.parse("Order 12345678"), "")


class LookupTests(unittest.TestCase):
    def test_post_errors_become_carrier_errors(self):
        from providers import _lookup_postat
        from unittest import mock
        with mock.patch.object(providers.postat_tracker, "track", side_effect=PostAtError("down")):
            with self.assertRaisesRegex(CarrierError, "down"):
                _lookup_postat("RR123456789AT")

    def test_bad_number_stays_a_value_error(self):
        from providers import _lookup_postat
        with self.assertRaises(ValueError):
            _lookup_postat("no")


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.server = TrackerServer(("127.0.0.1", 0), ParcelStore(Path(cls._tmp.name) / "parcels.db"))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls._tmp.cleanup()

    def setUp(self):
        self._original = CARRIERS["post.at"]
        self.calls = []

    def tearDown(self):
        CARRIERS["post.at"] = self._original

    def fake_lookup(self, behaviour):
        def lookup(number):
            self.calls.append(number)
            if isinstance(behaviour, Exception):
                raise behaviour
            return behaviour(number)
        CARRIERS["post.at"] = replace(self._original, lookup=lookup)

    def get(self, path, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host} if host else {}
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, resp.getheader("Content-Type"), body

    def test_page_and_assets_are_served(self):
        status, ctype, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Courier", body)
        status, ctype, _ = self.get("/app.js")
        self.assertEqual((status, ctype), (200, "text/javascript; charset=utf-8"))
        status, ctype, _ = self.get("/styles.css")
        self.assertEqual((status, ctype), (200, "text/css; charset=utf-8"))

    def test_only_whitelisted_files_are_served(self):
        for path in ["/server.py", "/scraper/server.py", "/../scraper/server.py", "/api/nope"]:
            with self.subTest(path=path):
                status, _, _ = self.get(path)
                self.assertEqual(status, 404)

    def test_carriers_endpoint(self):
        status, _, body = self.get("/api/carriers")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual([c["id"] for c in data], ["post.at", "dhl.de", "dhl.com", "dpd.at", "yw56.com.cn"])
        self.assertEqual(data[0]["name"], "Austrian Post")
        self.assertEqual(data[1]["name"], "DHL Paket")
        self.assertEqual(data[2]["name"], "DHL Freight")
        self.assertEqual(data[3]["name"], "DPD Austria")
        self.assertEqual(data[4]["name"], "Yanwen")
        self.assertTrue(all(c["example"] for c in data))

    def test_carriers_endpoint_has_tracking_links(self):
        status, _, body = self.get("/api/carriers")
        self.assertEqual(status, 200)
        links = {c["id"]: c["tracking_url"] for c in json.loads(body)}
        self.assertEqual(
            links["post.at"].replace("{number}", "RR123456789AT"),
            "https://www.post.at/v2/tnt/en/item-details?snr=RR123456789AT",
        )
        self.assertEqual(
            links["dhl.de"].replace("{number}", "00340412345678901234"),
            "https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html?piececode=00340412345678901234",
        )
        self.assertEqual(
            links["dhl.com"].replace("{number}", "FRT-000000000"),
            "https://www.dhl.com/at-de/home/sendungsverfolgung.html?tracking-id=FRT-000000000",
        )
        # DPD has no per-parcel URL, so the link is the page itself.
        self.assertEqual(links["dpd.at"], "https://www.mydpd.at/webpaket")
        for carrier_id, url in links.items():
            with self.subTest(carrier=carrier_id):
                self.assertTrue(url.startswith("https://"))

    def test_track_returns_summary_json(self):
        self.fake_lookup(lambda n: {"tracking_number": n, "found": True, "status": "delivered"})
        status, ctype, body = self.get("/api/track?carrier=post.at&number=RR123456789AT")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/json; charset=utf-8")
        self.assertEqual(json.loads(body), {"tracking_number": "RR123456789AT", "found": True, "status": "delivered"})
        self.assertEqual(self.calls, ["RR123456789AT"])

    def test_carriers_have_a_website_and_a_served_logo(self):
        status, _, body = self.get("/api/carriers")
        self.assertEqual(status, 200)
        for carrier in json.loads(body):
            with self.subTest(carrier=carrier["id"]):
                self.assertTrue(carrier["website"].startswith("https://"))
                self.assertTrue(carrier["icon"].startswith("icons/") and carrier["icon"].endswith(".png"))
                status, ctype, png = self.get("/" + carrier["icon"])
                self.assertEqual((status, ctype), (200, "image/png"))
                self.assertTrue(png.startswith(b"\x89PNG"))

    def test_app_icon_is_served(self):
        status, ctype, png = self.get("/icons/courier.png")
        self.assertEqual((status, ctype), (200, "image/png"))
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_only_carrier_logos_are_served_from_icons(self):
        for path in ["/icons/nope.png", "/icons/../app.py", "/icons/dpd.png.bak"]:
            with self.subTest(path=path):
                status, _, _ = self.get(path)
                self.assertEqual(status, 404)

    def test_carriers_say_which_ones_accept_a_postcode(self):
        status, _, body = self.get("/api/carriers")
        self.assertEqual(status, 200)
        flags = {c["id"]: c["accepts_postcode"] for c in json.loads(body)}
        self.assertEqual(
            flags,
            {"post.at": False, "dhl.de": False, "dhl.com": False, "dpd.at": True, "yw56.com.cn": False},
        )

    def test_postcode_reaches_a_carrier_that_takes_one(self):
        seen = []

        def lookup(number, postcode=None):
            seen.append((number, postcode))
            return {"tracking_number": number, "found": True}

        CARRIERS["dpd.at"] = replace(CARRIERS["dpd.at"], lookup=lookup)
        self.addCleanup(lambda: CARRIERS.__setitem__("dpd.at", providers.DPD_AT))
        self.get("/api/track?carrier=dpd.at&number=08000000000014&postcode=1000")
        self.get("/api/track?carrier=dpd.at&number=08000000000014&postcode=")
        self.get("/api/track?carrier=dpd.at&number=08000000000014")
        self.assertEqual(seen, [("08000000000014", "1000"), ("08000000000014", None), ("08000000000014", None)])

    def test_postcode_is_not_passed_to_a_carrier_without_that_option(self):
        self.fake_lookup(lambda n: {"tracking_number": n, "found": True})
        status, _, _ = self.get("/api/track?carrier=post.at&number=RR123456789AT&postcode=1000")
        self.assertEqual(status, 200)
        self.assertEqual(self.calls, ["RR123456789AT"])

    def test_malformed_postcode_is_a_400(self):
        status, _, body = self.get("/api/track?carrier=dpd.at&number=08000000000014&postcode=80")
        self.assertEqual(status, 400)
        self.assertIn("four digits", json.loads(body)["error"])

    def test_dhl_freight_number_forms_are_accepted(self):
        # Both forms given for the same parcel, plus the example, must pass the carrier's pattern.
        for number in ["FRT-123456789", "VIE-DL-1234567", "FRT-000000000"]:
            with self.subTest(number=number):
                self.assertIsNotNone(re.search(CARRIERS["dhl.com"].number_pattern, number))
        for number in ["FRT123456789", "FRT-123456", "VIE-DL-123456", "RR123456789AT"]:
            with self.subTest(number=number):
                self.assertIsNone(re.search(CARRIERS["dhl.com"].number_pattern, number))

    def test_dhl_freight_reports_that_lookup_is_unavailable(self):
        # No lookup works yet, so the service answers 502 with the reason, and no network is used.
        status, _, body = self.get("/api/track?carrier=dhl.com&number=FRT-123456789")
        self.assertEqual(status, 502)
        self.assertIn("not available yet", json.loads(body)["error"])

    def test_unknown_carrier_is_rejected_without_lookup(self):
        self.fake_lookup(lambda n: {})
        status, _, body = self.get("/api/track?carrier=dhl&number=RR123456789AT")
        self.assertEqual(status, 400)
        self.assertIn("unsupported carrier", json.loads(body)["error"])
        self.assertEqual(self.calls, [])

    def test_bad_number_is_400(self):
        self.fake_lookup(ValueError("tracking number must be 6-30 letters or digits"))
        status, _, body = self.get("/api/track?carrier=post.at&number=x")
        self.assertEqual(status, 400)
        self.assertIn("6-30", json.loads(body)["error"])

    def test_upstream_failure_is_502(self):
        self.fake_lookup(CarrierError("request to Post API failed: timeout"))
        status, _, body = self.get("/api/track?carrier=post.at&number=RR123456789AT")
        self.assertEqual(status, 502)
        self.assertIn("timeout", json.loads(body)["error"])

    def test_missing_params_are_400(self):
        status, _, _ = self.get("/api/track")
        self.assertEqual(status, 400)

    def test_non_loopback_host_header_is_forbidden(self):
        self.fake_lookup(lambda n: {})
        status, _, body = self.get("/api/track?carrier=post.at&number=RR123456789AT",
                                   host="evil.example")
        self.assertEqual(status, 403)
        self.assertEqual(self.calls, [])
        status, _, _ = self.get("/", host="192.168.1.20:%d" % self.port)
        self.assertEqual(status, 403)

    def test_loopback_host_names_are_accepted(self):
        status, _, _ = self.get("/", host="localhost:%d" % self.port)
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
