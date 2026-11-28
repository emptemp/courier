"""Offline tests for dpd_tracker.py and the DPD part of providers.py.

Run with: python -m unittest -v test_dpd_tracker

The responses below copy the shape of DPD's parcel/search answer (field names and
nesting), with synthetic parcel numbers, places and texts. No real parcel is used.
"""

import json
import unittest
from unittest import mock

import requests
from requests.structures import CaseInsensitiveDict

import dpd_tracker
from dpd_tracker import DpdError, DpdTracker
from providers import CARRIERS, CarrierError, STATUSES, summarise_dpd, summarise_postat

NUMBER = "08000000000014"
OTHER_NUMBER = "08000000000021"


def entry(when, text, *, value=1, name="HANDOVER", depot_data=None):
    """One lifecycle entry, as DPD sends it (camelCase keys, before snake_casing)."""
    return {
        "depot": "0000",
        "depotData": depot_data,
        "datetime": when,
        "type": None,
        "state": {
            "value": value,
            "name": name,
            "additionalInfo": None,
            "text": text,
            "textShort": text,
            "infoType": None,
            "infoData": None,
            "infoDataExtendedOnly": False,
            "datetime": when,
            "extended": None,
        },
        "volume": None,
        "extendedOnly": False,
    }


DEFAULT_ENTRIES = [
    entry("20261123133300", "Auftragsdaten übermittelt", value=0, name="ORDER_DATA"),
    entry("20261124110400", "Paket wurde an DPD übergeben", value=1, name="HANDOVER"),
    entry("20261125151300", "Paket unterwegs", value=2, name="ON_THE_WAY", depot_data=["Beispielstadt", "AT"]),
]


def parcel(number=NUMBER, *, delivered=False, stage=2, state_info="Paket unterwegs",
           entries=None, returned=False, **extra):
    """One entry of ``data`` in a successful parcel/search answer (before snake_casing)."""
    item = {
        "pno": number,
        "parcelno": number,
        "date": "2026-11-23 13:33:52",
        "sender_name1": None,
        "sender_company_name": None,
        "consignee_name1": None,
        "consignee_company_name": None,
        "type": "inc",
        "id": 0,
        "verified": False,
        "verifiedPlz": "",
        "state": {
            "delivered": delivered,
            "redirect": {"pickup_shop": False, "home": False},
            "lt_icon": 1,
            "livetracking": False,
            "statusMessage": "Leider liegen uns derzeit keine Informationen vor.",
        },
        "delivery_times": ["08:00", "17:00"],
        "lifecycle": {
            "lang": "de",
            "state": stage,
            "state_info": state_info,
            "predict": None,
            "isRetoure": returned,
            "entries": DEFAULT_ENTRIES if entries is None else entries,
        },
    }
    item.update(extra)
    return item


def search_ok(*items):
    return {"state": "success", "data": list(items)}


def raw_result(shipment=None, found=True, errors=None):
    """Shape of dpd_tracker.track() output."""
    return {
        "carrier": "dpd.at",
        "tracking_number": NUMBER,
        "found": found,
        "retrieved_at": "2026-11-27T10:00:00+00:00",
        "source_url": dpd_tracker.SOURCE_URL,
        "shipment": shipment,
        "errors": errors or [],
    }


def shipment_of(item):
    """What dpd_tracker puts in ``shipment``: the parcel with snake_case keys."""
    return dpd_tracker._normalise_keys(item)


class SummariseTests(unittest.TestCase):
    def test_in_transit_takes_the_newest_entry_whatever_the_order(self):
        entries = list(reversed(DEFAULT_ENTRIES))
        s = summarise_dpd(raw_result(shipment_of(parcel(entries=entries))))

        self.assertTrue(s["found"])
        self.assertEqual(s["status"], "in_transit")
        self.assertEqual(s["status_label"], "Paket unterwegs")
        self.assertEqual(s["last_event"], "Paket unterwegs")
        self.assertEqual(s["last_location"], "Beispielstadt, AT")

    def test_event_time_is_austrian_local_time_in_utc(self):
        s = summarise_dpd(raw_result(shipment_of(parcel())))
        # 15:13 in Vienna in late November is UTC+1, so 14:13 UTC.
        self.assertEqual(s["last_event_time"], "2026-11-25T14:13:00+00:00")

    def test_delivered_flag_wins(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(delivered=True, stage=2))))
        self.assertEqual(s["status"], "delivered")

    def test_stage_five_is_delivered(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(stage=5, state_info="Paket zugestellt"))))
        self.assertEqual(s["status"], "delivered")
        self.assertEqual(s["status_label"], "Paket zugestellt")

    def test_returned_parcel_is_an_exception(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(returned=True))))
        self.assertEqual(s["status"], "exception")

    def test_handed_over_and_order_stages(self):
        for stage, status in ((0, "created"), (1, "in_transit"), (2, "in_transit")):
            with self.subTest(stage=stage):
                s = summarise_dpd(raw_result(shipment_of(parcel(stage=stage))))
                self.assertEqual(s["status"], status)

    def test_unknown_stage_with_events_is_in_transit_and_keeps_the_label(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(stage=9, state_info="Unbekannter Status"))))
        self.assertEqual(s["status"], "in_transit")
        self.assertEqual(s["status_label"], "Unbekannter Status")

    def test_unknown_stage_without_events_is_unknown(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(stage=9, entries=[]))))
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["last_event"], "")
        self.assertEqual(s["last_event_time"], "")

    def test_bool_is_not_read_as_a_stage(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(stage=True, entries=[]))))
        self.assertEqual(s["status"], "unknown")

    def test_sender_and_destination_come_from_a_verified_parcel(self):
        item = parcel(
            verified=True,
            verifiedPlz="1010",
            sender_company_name="Beispiel GmbH",
            consignee_name1="Erika Muster",
            consignee_addr_street="Musterweg 1",
            consignee_addr_postcode="1010",
            consignee_addr_city="Wien",
            consignee_addr_country="AT",
        )
        s = summarise_dpd(raw_result(shipment_of(item)))
        self.assertEqual(s["sender"], "Beispiel GmbH")
        self.assertEqual(s["destination"], "Erika Muster, Musterweg 1, 1010 Wien, AT")

    def test_without_a_verified_record_sender_destination_and_extras_stay_empty(self):
        # Even if the search answer carried names, only a verified record may show them.
        item = parcel(sender_company_name="Beispiel GmbH", consignee_name1="Erika Muster")
        s = summarise_dpd(raw_result(shipment_of(item)))
        self.assertEqual(s["sender"], "")
        self.assertEqual(s["destination"], "")
        self.assertEqual(s["status_detail"], "")
        self.assertEqual(s["events"], [])
        # The latest event and the status label are still there, as before.
        self.assertEqual(s["last_event"], "Paket unterwegs")
        self.assertEqual(s["status_label"], "Paket unterwegs")

    def test_verified_parcel_gives_plain_status_detail(self):
        item = verified_parcel()
        s = summarise_dpd(raw_result(shipment_of(item)))
        self.assertEqual(
            s["status_detail"],
            "Dein Paket befindet sich gerade auf dem Weg in einen Pickup Paketshop.",
        )

    def test_html_in_the_status_message_becomes_plain_text(self):
        item = verified_parcel()
        item["state"]["statusMessage"] = (
            "Dein Paket befindet sich gerade auf dem Weg in einen Pickup Paketshop.<br/>"
            "Wir verständigen dich, sobald das Paket&nbsp;zur Abholung bereitliegt."
        )
        s = summarise_dpd(raw_result(shipment_of(item)))
        self.assertEqual(
            s["status_detail"],
            "Dein Paket befindet sich gerade auf dem Weg in einen Pickup Paketshop. "
            "Wir verständigen dich, sobald das Paket zur Abholung bereitliegt.",
        )

    def test_verified_parcel_lists_every_event_newest_first(self):
        s = summarise_dpd(raw_result(shipment_of(verified_parcel(entries=list(reversed(DEFAULT_ENTRIES))))))
        texts = [e["text"] for e in s["events"]]
        self.assertEqual(texts, ["Paket unterwegs", "Paket wurde an DPD übergeben", "Auftragsdaten übermittelt"])
        self.assertEqual(s["events"][0], {
            "time": "2026-11-25T14:13:00+00:00",
            "text": "Paket unterwegs",
            "location": "Beispielstadt, AT",
        })
        self.assertEqual(s["events"][-1]["time"], "2026-11-23T12:33:00+00:00")

    def test_events_are_empty_when_the_history_is_missing(self):
        s = summarise_dpd(raw_result(shipment_of(verified_parcel(entries=[]))))
        self.assertEqual(s["events"], [])

    def test_empty_sender_and_destination_stay_empty(self):
        s = summarise_dpd(raw_result(shipment_of(parcel())))
        self.assertEqual(s["sender"], "")
        self.assertEqual(s["destination"], "")

    def test_estimated_date_from_deliver_date_only(self):
        s = summarise_dpd(raw_result(shipment_of(parcel(lifecycle={
            "state": 2, "state_info": "Paket unterwegs", "entries": DEFAULT_ENTRIES,
            "deliver_date": "2026-11-30 00:00:00",
        }))))
        self.assertEqual(s["estimated_delivery"], "2026-11-30")

        s = summarise_dpd(raw_result(shipment_of(parcel())))
        self.assertEqual(s["estimated_delivery"], "")

    def test_not_found_is_a_clean_summary(self):
        s = summarise_dpd(raw_result(shipment=None, found=False))
        self.assertFalse(s["found"])
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["carrier"], "dpd.at")
        self.assertEqual(s["carrier_name"], "DPD Austria")
        self.assertEqual(s["status_label"], "Not found by DPD")
        self.assertEqual(s["last_event"], "")

    def test_mismatch_warning_is_passed_through_and_shows_no_data(self):
        warning = {"message": "DPD returned a different parcel number for this search, so no data is shown."}
        s = summarise_dpd(raw_result(shipment=None, found=False, errors=[warning]))
        self.assertFalse(s["found"])
        self.assertEqual(s["warnings"], [warning["message"]])
        self.assertEqual(s["last_event"], "")

    def test_summary_has_the_same_keys_as_post_at(self):
        dpd_keys = set(summarise_dpd(raw_result(shipment_of(parcel()))))
        post_keys = set(summarise_postat({
            "carrier": "post.at", "tracking_number": "RR123456789AT", "found": False,
            "retrieved_at": "2026-11-27T10:00:00+00:00", "source_url": "x", "shipment": None, "errors": [],
        }))
        self.assertEqual(dpd_keys, post_keys)

    def test_every_status_it_returns_is_a_known_status(self):
        cases = [
            parcel(), parcel(delivered=True), parcel(returned=True), parcel(stage=0),
            parcel(stage=5), parcel(stage=9, entries=[]), parcel(stage=9),
        ]
        for item in cases:
            with self.subTest(item=item["lifecycle"]["state"]):
                s = summarise_dpd(raw_result(shipment_of(item)))
                self.assertIn(s["status"], STATUSES)

    def test_partial_shipment_does_not_crash(self):
        s = summarise_dpd(raw_result(shipment_of({"pno": NUMBER, "parcelno": NUMBER})))
        self.assertTrue(s["found"])
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["last_event"], "")


class RegistryTests(unittest.TestCase):
    def test_registry_contains_dpd_with_matching_pattern(self):
        dpd = CARRIERS["dpd.at"]
        self.assertEqual(dpd.name, "DPD Austria")
        self.assertEqual(dpd.number_pattern, dpd_tracker.TRACKING_NUMBER_RE.pattern)

    def test_pattern_accepts_dpd_numbers_and_rejects_others(self):
        pattern = CARRIERS["dpd.at"].number_pattern
        for good in ("08123456789089", "081234567890890"):
            self.assertRegex(good, pattern)
        for bad in ("RR123456789AT", "0812345678908", "0812345678908a", "", "0893 3580583089"):
            self.assertNotRegex(bad, pattern)

    def test_the_example_is_itself_valid(self):
        dpd = CARRIERS["dpd.at"]
        self.assertRegex(dpd.example, dpd.number_pattern)

    def test_lookup_turns_tracker_errors_into_carrier_errors(self):
        with mock.patch("dpd_tracker.track", side_effect=DpdError("DPD returned HTTP 500")):
            with self.assertRaises(CarrierError):
                CARRIERS["dpd.at"].lookup(NUMBER)

    def test_lookup_returns_a_summary(self):
        with mock.patch("dpd_tracker.track", return_value=raw_result(shipment_of(parcel()))):
            s = CARRIERS["dpd.at"].lookup(NUMBER)
        self.assertEqual(s["status"], "in_transit")


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else ""
        self.headers = CaseInsensitiveDict()

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


class FakeSession:
    """Answers POST and GET requests from one queue and records what was sent."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def _next(self):
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, json=None, timeout=None, **_):
        self.calls.append({"method": "POST", "url": url, "json": json, "timeout": timeout})
        return self._next()

    def get(self, url, params=None, headers=None, timeout=None, **_):
        self.calls.append({"method": "GET", "url": url, "params": params, "headers": headers, "timeout": timeout})
        return self._next()

    def close(self):
        pass


class TrackerFlowTests(unittest.TestCase):
    def test_posts_the_number_as_a_json_string_to_the_search_endpoint(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel())))
        DpdTracker(session=session).track(NUMBER)

        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0]["url"], dpd_tracker.SEARCH_URL)
        self.assertEqual(session.calls[0]["json"], NUMBER)

    def test_found_parcel_comes_back_with_snake_case_keys(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel())))
        result = DpdTracker(session=session).track(NUMBER)

        self.assertTrue(result["found"])
        self.assertEqual(result["carrier"], "dpd.at")
        self.assertEqual(result["tracking_number"], NUMBER)
        self.assertEqual(result["source_url"], dpd_tracker.SOURCE_URL)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["shipment"]["parcelno"], NUMBER)
        self.assertEqual(result["shipment"]["lifecycle"]["state_info"], "Paket unterwegs")
        self.assertEqual(len(result["shipment"]["lifecycle"]["entries"]), 3)
        self.assertEqual(result["shipment"]["lifecycle"]["entries"][0]["state"]["text"],
                         "Auftragsdaten übermittelt")

    def test_matches_the_asked_number_among_several_parcels(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel(OTHER_NUMBER), parcel(NUMBER))))
        result = DpdTracker(session=session).track(NUMBER)
        self.assertTrue(result["found"])
        self.assertEqual(result["shipment"]["parcelno"], NUMBER)

    def test_a_different_parcel_is_never_returned_as_the_answer(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel(OTHER_NUMBER))))
        result = DpdTracker(session=session).track(NUMBER)

        self.assertFalse(result["found"])
        self.assertIsNone(result["shipment"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("different parcel", result["errors"][0]["message"])

    def test_failure_state_is_a_normal_not_found(self):
        session = FakeSession(FakeResponse(200, {"state": "failure"}))
        result = DpdTracker(session=session).track(NUMBER)
        self.assertFalse(result["found"])
        self.assertIsNone(result["shipment"])
        self.assertEqual(result["errors"], [])

    def test_success_with_no_parcels_is_a_normal_not_found(self):
        session = FakeSession(FakeResponse(200, search_ok()))
        result = DpdTracker(session=session).track(NUMBER)
        self.assertFalse(result["found"])
        self.assertEqual(result["errors"], [])

    def test_http_error_is_reported(self):
        session = FakeSession(FakeResponse(500, text="oops"))
        with self.assertRaisesRegex(DpdError, "HTTP 500"):
            DpdTracker(session=session).track(NUMBER)

    def test_rate_limit_is_reported_not_retried_here(self):
        session = FakeSession(FakeResponse(429, text="slow down"))
        with self.assertRaisesRegex(DpdError, "HTTP 429"):
            DpdTracker(session=session).track(NUMBER)

    def test_non_json_is_an_error(self):
        session = FakeSession(FakeResponse(200, body=None))
        with self.assertRaisesRegex(DpdError, "not valid JSON"):
            DpdTracker(session=session).track(NUMBER)

    def test_unexpected_shape_is_an_error(self):
        session = FakeSession(FakeResponse(200, body=["not", "a", "dict"]))
        with self.assertRaisesRegex(DpdError, "unexpected shape"):
            DpdTracker(session=session).track(NUMBER)

    def test_unexpected_state_is_an_error(self):
        session = FakeSession(FakeResponse(200, {"state": "error"}))
        with self.assertRaisesRegex(DpdError, "unexpected state"):
            DpdTracker(session=session).track(NUMBER)

    def test_missing_parcel_list_is_an_error(self):
        session = FakeSession(FakeResponse(200, {"state": "success"}))
        with self.assertRaisesRegex(DpdError, "no parcel list"):
            DpdTracker(session=session).track(NUMBER)

    def test_network_failure_is_wrapped(self):
        session = FakeSession(requests.ConnectionError("no route"))
        with self.assertRaisesRegex(DpdError, "request to DPD failed"):
            DpdTracker(session=session).track(NUMBER)

    def test_invalid_number_makes_no_request(self):
        for bad in ("", "RR123456789AT", "0812345678908", "081234567890890123456", 12345678901234):
            with self.subTest(number=bad):
                session = FakeSession()
                with self.assertRaises(ValueError):
                    DpdTracker(session=session).track(bad)
                self.assertEqual(session.calls, [])

    def test_whitespace_around_the_number_is_stripped(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel())))
        result = DpdTracker(session=session).track(f"  {NUMBER}\n")
        self.assertEqual(result["tracking_number"], NUMBER)
        self.assertEqual(session.calls[0]["json"], NUMBER)

    def test_fifteen_digit_numbers_are_sent_as_given(self):
        session = FakeSession(FakeResponse(200, search_ok()))
        result = DpdTracker(session=session).track("081234567890890")
        self.assertEqual(session.calls[0]["json"], "081234567890890")
        self.assertFalse(result["found"])


def verified_parcel(entries=None, **extra):
    """The parcel record the tracker page embeds after a correct postcode (before snake_casing)."""
    item = parcel(
        entries=entries,
        sender_name1="Beispiel Versand UAB",
        sender_addr_city="Testort",
        sender_addr_country="IT",
        consignee_name1="Testshop",
        consignee_company_name="c/o Erika Muster",
        consignee_addr_street="Musterweg 1",
        consignee_addr_postcode="1000",
        consignee_addr_city="TESTSTADT",
        consignee_addr_country="AT",
        verified=True,
        verifiedPlz="1000",
    )
    item["state"].update({
        "state": "SHOP_AVIS",
        "statusMessage": "Dein Paket befindet sich gerade auf dem Weg in einen Pickup Paketshop.",
    })
    item.update(extra)
    return item


def page_html(*records):
    """The tracker page, with its embedded data written the way the live page writes it."""
    data = {"list": list(records), "view": {"id": 0, "subv": "inc", "screen": "info"},
            "load": [NUMBER, "info", None], "rtgsource": 0}
    literal = json.dumps(data, ensure_ascii=False).replace("'", "\\'")
    return ("<html><head><script src=\"/js/x.js\"></script></head><body>"
            f"<script>window.data = JSON.parse('{literal}')</script>\n"
            "<script src=\"/js/y.js\"></script></body></html>")


class PostcodeTests(unittest.TestCase):
    def test_postcode_adds_sender_recipient_and_the_current_status(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text=page_html(verified_parcel())),
        )
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertTrue(result["found"])
        self.assertEqual(result["errors"], [])
        shipment = result["shipment"]
        self.assertTrue(shipment["verified"])
        self.assertEqual(shipment["verified_plz"], "1000")
        self.assertEqual(shipment["sender_name1"], "Beispiel Versand UAB")
        self.assertEqual(shipment["consignee_addr_street"], "Musterweg 1")
        self.assertEqual(shipment["state"]["state"], "SHOP_AVIS")
        self.assertIn("Pickup Paketshop", shipment["state"]["status_message"])

    def test_postcode_check_is_a_get_of_the_tracker_page_with_the_zip(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text=page_html(verified_parcel())),
        )
        DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertEqual(len(session.calls), 2)
        check = session.calls[1]
        self.assertEqual(check["method"], "GET")
        self.assertEqual(check["url"], dpd_tracker.PARCEL_PAGE_URL)
        self.assertEqual(check["params"], {"f": "parcel.load", "p": NUMBER, "v": "info", "s": "1000"})
        self.assertEqual(check["headers"], {"Accept": "text/html"})

    def test_surrounding_spaces_in_the_postcode_are_stripped(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text=page_html(verified_parcel())),
        )
        DpdTracker(session=session).track(NUMBER, postcode=" 1000 ")
        self.assertEqual(session.calls[1]["params"]["s"], "1000")

    def test_no_postcode_means_no_second_request(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel())))
        result = DpdTracker(session=session).track(NUMBER)

        self.assertEqual(len(session.calls), 1)
        self.assertFalse(result["shipment"]["verified"])
        self.assertIsNone(result["shipment"].get("sender_name1"))

    def test_wrong_postcode_keeps_the_search_record_and_warns(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text=page_html(parcel(verified=False, verifiedPlz=""))),
        )
        result = DpdTracker(session=session).track(NUMBER, postcode="1010")

        self.assertTrue(result["found"])
        self.assertFalse(result["shipment"]["verified"])
        self.assertIsNone(result["shipment"]["sender_name1"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("did not accept this postcode", result["errors"][0]["message"])

    def test_http_error_on_the_check_is_a_warning_not_a_failure(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel())), FakeResponse(500, text="oops"))
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertTrue(result["found"])
        self.assertIn("HTTP 500", result["errors"][0]["message"])

    def test_network_error_on_the_check_is_a_warning_not_a_failure(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel())), requests.ConnectionError("no route"))
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertTrue(result["found"])
        self.assertIn("Could not check the postcode", result["errors"][0]["message"])

    def test_page_without_parcel_data_is_a_warning(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text="<html>Bitte versuchen Sie es später erneut.</html>"),
        )
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertTrue(result["found"])
        self.assertIn("no parcel data", result["errors"][0]["message"])

    def test_apostrophes_in_names_are_read_correctly(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text=page_html(verified_parcel(sender_name1="O'Brien Versand"))),
        )
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")
        self.assertEqual(result["shipment"]["sender_name1"], "O'Brien Versand")

    def test_postcode_is_checked_before_any_request(self):
        for bad in ("", "801", "10000", "80a0", "8 010", 1000):
            with self.subTest(postcode=bad):
                session = FakeSession()
                with self.assertRaises(ValueError):
                    DpdTracker(session=session).track(NUMBER, postcode=bad)
                self.assertEqual(session.calls, [])

    def test_postcode_check_is_skipped_when_the_parcel_is_not_found(self):
        session = FakeSession(FakeResponse(200, {"state": "failure"}))
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertFalse(result["found"])
        self.assertEqual(len(session.calls), 1)

    def test_postcode_check_is_skipped_for_a_different_parcel(self):
        session = FakeSession(FakeResponse(200, search_ok(parcel(OTHER_NUMBER))))
        result = DpdTracker(session=session).track(NUMBER, postcode="1000")

        self.assertFalse(result["found"])
        self.assertEqual(len(session.calls), 1)

    def test_module_level_track_passes_the_postcode_on(self):
        session = FakeSession(
            FakeResponse(200, search_ok(parcel())),
            FakeResponse(200, text=page_html(verified_parcel())),
        )
        with mock.patch("dpd_tracker._build_session", return_value=session):
            result = dpd_tracker.track(NUMBER, postcode="1000")
        self.assertTrue(result["shipment"]["verified"])


class PostcodeSummaryTests(unittest.TestCase):
    def test_verified_parcel_shows_sender_and_every_recipient_name(self):
        s = summarise_dpd(raw_result(shipment_of(verified_parcel())))
        self.assertEqual(s["sender"], "Beispiel Versand UAB")
        self.assertEqual(s["destination"], "Testshop, c/o Erika Muster, Musterweg 1, 1000 TESTSTADT, AT")
        self.assertEqual(s["status"], "in_transit")

    def test_wrong_postcode_warning_reaches_the_summary(self):
        result = raw_result(shipment_of(parcel()), errors=[
            {"message": "DPD did not accept this postcode, so sender and recipient are not shown."}])
        s = summarise_dpd(result)
        self.assertEqual(s["sender"], "")
        self.assertEqual(len(s["warnings"]), 1)


if __name__ == "__main__":
    unittest.main()
