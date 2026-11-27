"""Offline tests for postat_tracker. Run with: python -m unittest -v test_postat_tracker"""

import unittest
from typing import Any

import requests

from postat_tracker import (
    GRAPHQL_URL,
    PostAtError,
    PostAtTracker,
    _snake_case,
)


class FakeResponse:
    def __init__(self, status_code: int = 200, body: Any = None, not_json: bool = False):
        self.status_code = status_code
        self._body = body
        self._not_json = not_json

    def json(self) -> Any:
        if self._not_json:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, response: Any = None, exc: Exception | None = None):
        self.response = response
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response

    def close(self):
        pass


SHIPMENT = {
    "trackingState": "Delivered",
    "trackingStateKey": "DELIVERED",
    "shipmentNumber": "RR123456789AT",
    "shipmentType": "OUTGOING",
    "estimatedDeliveryDateText": "Expected on 01.01.2026",
    "shipmentHistoryDetails": [
        {
            "shipmentEventStatus": "COMPLETED",
            "trackingStateKey": "DELIVERED",
            "trackingState": "Delivered",
            "eventPlaceName": "Wien 1010",
            "eventDateTime": "2026-01-01T10:00:00",
            "timestamp": 1767261600,
            "stateInfo": [{"titleKey": "t", "titleText": "Delivered", "descKey": None, "descText": None}],
        }
    ],
    "shipmentDimensions": {"lengthText": "10 cm", "weight": 1.5},
    "pickupInformation": None,
    "customsInformation": {
        "documentUpload": {"isAvailable": False, "instruction": None},
        "documentDownload": None,
        "impediments": [],
    },
}


class SnakeCaseTests(unittest.TestCase):
    def test_converts_common_names(self):
        self.assertEqual(_snake_case("trackingStateKey"), "tracking_state_key")
        self.assertEqual(_snake_case("estimatedDeliveryDateText"), "estimated_delivery_date_text")
        self.assertEqual(_snake_case("preShipperShipmentNumber"), "pre_shipper_shipment_number")
        self.assertEqual(_snake_case("isMatched"), "is_matched")
        self.assertEqual(_snake_case("ergaLink"), "erga_link")
        self.assertEqual(_snake_case("timestamp"), "timestamp")


class TrackTests(unittest.TestCase):
    def test_found_shipment_is_returned_with_snake_case_keys(self):
        session = FakeSession(FakeResponse(200, {"data": {"shipment": SHIPMENT}}))
        result = PostAtTracker(session=session).track("  RR123456789AT ")

        self.assertEqual(result["carrier"], "post.at")
        self.assertEqual(result["tracking_number"], "RR123456789AT")
        self.assertTrue(result["found"])
        self.assertEqual(result["errors"], [])
        self.assertIn("item-details?snr=RR123456789AT", result["source_url"])
        self.assertIn("retrieved_at", result)

        shipment = result["shipment"]
        self.assertEqual(shipment["tracking_state"], "Delivered")
        self.assertEqual(shipment["estimated_delivery_date_text"], "Expected on 01.01.2026")
        self.assertEqual(shipment["shipment_dimensions"], {"length_text": "10 cm", "weight": 1.5})
        self.assertIsNone(shipment["pickup_information"])
        event = shipment["shipment_history_details"][0]
        self.assertEqual(event["event_place_name"], "Wien 1010")
        self.assertEqual(event["state_info"][0]["title_text"], "Delivered")

    def test_request_matches_site_client(self):
        session = FakeSession(FakeResponse(200, {"data": {"shipment": SHIPMENT}}))
        PostAtTracker(locale="de", session=session).track("RR123456789AT")

        self.assertEqual(len(session.calls), 1)
        call = session.calls[0]
        self.assertEqual(call["url"], GRAPHQL_URL)
        self.assertEqual(call["json"]["operationName"], "getShipment")
        self.assertEqual(call["json"]["variables"], {"shipmentNumber": "RR123456789AT"})
        self.assertIn("shipmentHistoryDetails", call["json"]["query"])
        self.assertEqual(call["headers"], {"Accept-Language": "de"})
        self.assertIn("timeout", call)

    def test_not_found_is_a_result_not_an_error(self):
        session = FakeSession(FakeResponse(200, {"data": {"shipment": None}}))
        result = PostAtTracker(session=session).track("NOPE12345")

        self.assertFalse(result["found"])
        self.assertIsNone(result["shipment"])
        self.assertEqual(result["errors"], [])

    def test_partial_graphql_errors_are_reported_alongside_data(self):
        body = {
            "data": {"shipment": SHIPMENT},
            "errors": [{"message": "not authorised", "path": ["shipment", "customsInformation"]}],
        }
        result = PostAtTracker(session=FakeSession(FakeResponse(200, body))).track("RR123456789AT")

        self.assertTrue(result["found"])
        self.assertEqual(result["errors"][0]["message"], "not authorised")
        self.assertEqual(result["errors"][0]["path"], ["shipment", "customsInformation"])

    def test_invalid_tracking_number_is_rejected_before_any_request(self):
        for bad in ["", "ABC", "has space 123", "RR-123456", "X" * 31, None, 123]:
            with self.subTest(bad=bad):
                session = FakeSession(FakeResponse(200, {"data": {"shipment": None}}))
                with self.assertRaises(ValueError):
                    PostAtTracker(session=session).track(bad)
                self.assertEqual(session.calls, [])

    def test_network_failure_raises_post_at_error(self):
        session = FakeSession(exc=requests.ConnectionError("boom"))
        with self.assertRaises(PostAtError):
            PostAtTracker(session=session).track("RR123456789AT")

    def test_http_error_raises_post_at_error(self):
        session = FakeSession(FakeResponse(503, {"errors": []}))
        with self.assertRaisesRegex(PostAtError, "HTTP 503"):
            PostAtTracker(session=session).track("RR123456789AT")

    def test_non_json_body_raises_post_at_error(self):
        session = FakeSession(FakeResponse(200, not_json=True))
        with self.assertRaises(PostAtError):
            PostAtTracker(session=session).track("RR123456789AT")

    def test_null_data_with_errors_raises_post_at_error(self):
        session = FakeSession(FakeResponse(200, {"data": None, "errors": [{"message": "server exploded"}]}))
        with self.assertRaisesRegex(PostAtError, "server exploded"):
            PostAtTracker(session=session).track("RR123456789AT")


if __name__ == "__main__":
    unittest.main()
