"""Offline tests for the saved parcel list: parcel_store.py and the /api/parcels routes in server.py.

Run with: python -m unittest -v test_parcels_api
"""

import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from parcel_store import COLUMNS, DuplicateParcel, ParcelStore
from server import TrackerServer

POST_AT_NUMBER = "RR123456789AT"
DPD_NUMBER = "08000000000014"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "sub" / "parcels.db"   # the folder is created on demand
        self.store = ParcelStore(self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_keeps_insertion_order_and_fills_missing_columns(self):
        self.store.add({"tracking_number": "B2", "label": "second"})
        self.store.add({"tracking_number": "A1", "label": "first"})
        rows = self.store.all()
        self.assertEqual([r["tracking_number"] for r in rows], ["B2", "A1"])
        self.assertEqual(set(rows[0]), set(COLUMNS))
        self.assertEqual(rows[0]["sender"], "")

    def test_tracking_numbers_are_unique_without_regard_to_case(self):
        self.store.add({"tracking_number": "RR123456789AT"})
        with self.assertRaises(DuplicateParcel):
            self.store.add({"tracking_number": "rr123456789at"})
        self.assertEqual(len(self.store.all()), 1)
        self.assertEqual(self.store.get("rr123456789at")["tracking_number"], "RR123456789AT")

    def test_update_changes_only_the_given_columns(self):
        self.store.add({"tracking_number": "A1", "label": "old", "sender": "Shop"})
        self.assertTrue(self.store.update("A1", {"label": "new"}))
        row = self.store.get("A1")
        self.assertEqual((row["label"], row["sender"]), ("new", "Shop"))

    def test_update_of_missing_parcel_reports_false(self):
        self.assertFalse(self.store.update("nope", {"label": "x"}))
        self.assertFalse(self.store.update("nope", {}))

    def test_delete(self):
        self.store.add({"tracking_number": "A1"})
        self.assertTrue(self.store.delete("A1"))
        self.assertFalse(self.store.delete("A1"))
        self.assertEqual(self.store.all(), [])

    def test_data_survives_reopening_the_file(self):
        self.store.add({"tracking_number": "A1", "label": "kept"})
        again = ParcelStore(self.path)
        self.assertEqual(again.get("A1")["label"], "kept")

    def test_replace_all_swaps_the_list(self):
        self.store.add({"tracking_number": "OLD"})
        self.store.replace_all([{"tracking_number": "N1"}, {"tracking_number": "N2"}])
        self.assertEqual([r["tracking_number"] for r in self.store.all()], ["N1", "N2"])

    def test_failed_replace_leaves_the_old_list_alone(self):
        self.store.add({"tracking_number": "OLD"})
        with self.assertRaises(DuplicateParcel):
            self.store.replace_all([{"tracking_number": "X"}, {"tracking_number": "x"}])
        self.assertEqual([r["tracking_number"] for r in self.store.all()], ["OLD"])

    def test_a_parcel_without_tracking_number_is_refused(self):
        with self.assertRaises(ValueError):
            self.store.add({"label": "no number"})

    def test_unknown_columns_are_ignored_not_stored(self):
        self.store.add({"tracking_number": "A1", "events": [{"text": "x"}], "status_detail": "y"})
        self.assertEqual(set(self.store.get("A1")), set(COLUMNS))


class ApiTests(unittest.TestCase):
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
        self.server.store.replace_all([])   # every test starts with an empty list

    def request(self, method, path, body=None, content_type="application/json", host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if host:
            headers["Host"] = host
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            if content_type:
                headers["Content-Type"] = content_type
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (json.loads(raw) if raw else None)

    def add(self, **fields):
        body = {"carrier": "post.at", "tracking_number": POST_AT_NUMBER, **fields}
        return self.request("POST", "/api/parcels", body)

    # ---- reading and adding ----

    def test_list_is_empty_at_first(self):
        self.assertEqual(self.request("GET", "/api/parcels"), (200, []))

    def test_added_parcel_is_listed_with_its_details(self):
        status, parcel = self.add(label="Keyboard", sender="Shop", destination="Wien")
        self.assertEqual(status, 201)
        self.assertEqual(parcel["tracking_number"], POST_AT_NUMBER)
        self.assertEqual((parcel["label"], parcel["sender"], parcel["destination"]), ("Keyboard", "Shop", "Wien"))
        self.assertTrue(parcel["added_at"])
        status, rows = self.request("GET", "/api/parcels")
        self.assertEqual([r["tracking_number"] for r in rows], [POST_AT_NUMBER])

    def test_spaces_in_the_number_are_removed(self):
        status, parcel = self.add(tracking_number="RR 123 456 789 AT")
        self.assertEqual(status, 201)
        self.assertEqual(parcel["tracking_number"], POST_AT_NUMBER)

    def test_unknown_carrier_and_bad_number_are_400(self):
        self.assertEqual(self.add(carrier="nope")[0], 400)
        self.assertEqual(self.add(tracking_number="!!")[0], 400)
        self.assertEqual(self.request("GET", "/api/parcels")[1], [])

    def test_duplicate_is_409_whatever_the_case(self):
        self.assertEqual(self.add()[0], 201)
        status, body = self.add(tracking_number=POST_AT_NUMBER.lower())
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "That tracking number is already in the list.")

    def test_postcode_is_kept_only_for_a_carrier_that_takes_one(self):
        self.assertEqual(self.add(postcode="1000")[1]["postcode"], "")
        status, parcel = self.request("POST", "/api/parcels",
                                      {"carrier": "dpd.at", "tracking_number": DPD_NUMBER, "postcode": "1000"})
        self.assertEqual(status, 201)
        self.assertEqual(parcel["postcode"], "1000")

    def test_postcode_must_be_four_digits(self):
        status, body = self.request("POST", "/api/parcels",
                                    {"carrier": "dpd.at", "tracking_number": DPD_NUMBER, "postcode": "10000"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "An Austrian postcode has four digits.")

    def test_text_fields_have_length_limits(self):
        self.assertEqual(self.add(label="x" * 81)[0], 400)
        self.assertEqual(self.add(sender="x" * 121)[0], 400)
        self.assertEqual(self.add(label="x" * 80)[0], 201)

    # ---- changing and removing ----

    def test_patch_changes_the_label_and_the_lookup_fields(self):
        self.add()
        status, parcel = self.request("PATCH", f"/api/parcels/{POST_AT_NUMBER}", {
            "label": "Renamed", "status": "in_transit", "status_label": "In transit",
            "last_checked": "2026-11-28T10:00:00+00:00",
        })
        self.assertEqual(status, 200)
        self.assertEqual((parcel["label"], parcel["status"]), ("Renamed", "in_transit"))
        self.assertEqual(self.request("GET", "/api/parcels")[1][0]["status_label"], "In transit")

    def test_patch_can_not_change_the_number_postcode_or_added_time(self):
        self.add()
        for field in ("tracking_number", "postcode", "added_at", "unknown_column"):
            status, body = self.request("PATCH", f"/api/parcels/{POST_AT_NUMBER}", {field: "x"})
            self.assertEqual(status, 400, field)
            self.assertIn(field, body["error"])

    def test_patch_and_delete_of_a_missing_parcel_are_404(self):
        self.assertEqual(self.request("PATCH", "/api/parcels/NOPE", {"label": "x"})[0], 404)
        self.assertEqual(self.request("DELETE", "/api/parcels/NOPE")[0], 404)

    def test_patch_with_a_non_text_value_is_400(self):
        self.add()
        status, _ = self.request("PATCH", f"/api/parcels/{POST_AT_NUMBER}", {"label": 42})
        self.assertEqual(status, 400)

    def test_delete_removes_the_parcel(self):
        self.add()
        self.assertEqual(self.request("DELETE", f"/api/parcels/{POST_AT_NUMBER}")[0], 200)
        self.assertEqual(self.request("GET", "/api/parcels")[1], [])

    def test_number_in_the_path_is_url_decoded(self):
        self.add()
        status, parcel = self.request("PATCH", "/api/parcels/" + POST_AT_NUMBER.lower(), {"label": "via lower"})
        self.assertEqual(status, 200)
        self.assertEqual(parcel["label"], "via lower")

    # ---- replacing the whole list (Import) ----

    def test_put_replaces_the_list_in_order(self):
        self.add()
        status, rows = self.request("PUT", "/api/parcels", [
            {"tracking_number": "IMP1", "label": "from csv", "unknown": "ignored"},
            {"tracking_number": "IMP2"},
        ])
        self.assertEqual(status, 200)
        self.assertEqual([r["tracking_number"] for r in rows], ["IMP1", "IMP2"])
        self.assertEqual(rows[0]["label"], "from csv")
        self.assertNotIn("unknown", rows[0])

    def test_put_rejects_a_bad_list_and_keeps_the_old_one(self):
        self.add()
        self.assertEqual(self.request("PUT", "/api/parcels", {"tracking_number": "X"})[0], 400)
        self.assertEqual(self.request("PUT", "/api/parcels", [{"label": "no number"}])[0], 400)
        self.assertEqual(self.request("PUT", "/api/parcels", [{"tracking_number": "D"}, {"tracking_number": "d"}])[0], 400)
        self.assertEqual([r["tracking_number"] for r in self.request("GET", "/api/parcels")[1]], [POST_AT_NUMBER])

    # ---- request checks ----

    def test_writes_must_be_json(self):
        # What a plain HTML form (or a text/plain request) could send from another site.
        form = b"carrier=post.at&tracking_number=RR123456789AT"
        status, _ = self.request("POST", "/api/parcels", form, content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 415)
        status, _ = self.request("POST", "/api/parcels", b'{"carrier":"post.at"}', content_type=None)
        self.assertEqual(status, 415)
        self.assertEqual(self.request("GET", "/api/parcels")[1], [])

    def test_json_with_charset_is_accepted(self):
        status, _ = self.request("POST", "/api/parcels", {"carrier": "post.at", "tracking_number": POST_AT_NUMBER},
                                 content_type="application/json; charset=utf-8")
        self.assertEqual(status, 201)

    def test_malformed_json_and_non_object_bodies_are_400(self):
        self.assertEqual(self.request("POST", "/api/parcels", b"{nope")[0], 400)
        self.assertEqual(self.request("POST", "/api/parcels", [1, 2])[0], 400)

    def test_oversized_body_is_413(self):
        # Declare a huge body and send none: the server answers from the header alone, without reading it.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/parcels")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(5_000_000))
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 413)

    def test_other_hosts_are_refused_on_every_method(self):
        self.add()
        for method, path, body in [
            ("GET", "/api/parcels", None),
            ("POST", "/api/parcels", {"carrier": "post.at", "tracking_number": "ZZ123456789AT"}),
            ("PATCH", f"/api/parcels/{POST_AT_NUMBER}", {"label": "x"}),
            ("DELETE", f"/api/parcels/{POST_AT_NUMBER}", None),
            ("PUT", "/api/parcels", []),
        ]:
            status, _ = self.request(method, path, body, host="evil.example")
            self.assertEqual(status, 403, method)
        self.assertEqual([r["tracking_number"] for r in self.request("GET", "/api/parcels")[1]], [POST_AT_NUMBER])


class DatabaseFileTests(unittest.TestCase):
    def test_the_table_has_one_column_per_csv_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "parcels.db"
            ParcelStore(path)
            conn = sqlite3.connect(path)
            try:
                names = [row[1] for row in conn.execute("PRAGMA table_info(parcels)")]
            finally:
                conn.close()
        self.assertEqual(names[1:], COLUMNS)   # first is the internal insertion counter


if __name__ == "__main__":
    unittest.main()
