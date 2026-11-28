"""Offline tests for yanwen_tracker.py and its summary and registry entry in providers.py.

Run with: python -m unittest -v test_yanwen_tracker

No browser is started here. The HTML is synthetic: it copies the hidden-field layout of
Yanwen's results page, with made-up numbers. The live browser lookup was checked by hand
(see the README), not in these tests.
"""

import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import yanwen_tracker
from yanwen_tracker import (
    BrowserFetcher,
    YanwenError,
    YanwenTracker,
    NOT_FOUND_STATUS,
    TRACKING_NUMBER_RE,
    _only_the_site,
    _scrub,
    parse_parcel,
)
from providers import CARRIERS, YANWEN_STATUS, CarrierError, STATUSES, summarise_yanwen

NUMBER = "UL100000001YP"
OTHER = "UL100000002YP"


def listing_block(number, status, events):
    """The hidden fields the results page writes for one parcel, in the page's order."""
    lines = [
        f'<input type="hidden" choose="true" status="{status}" name="wcdhA" value="{number}">',
        f'<input type="hidden" name="wcdhB{number}" value="00000000000000">',
        f'<input type="hidden" status="{status}" choose="true" name="gygjA" value="{number}">',
        f'<input type="hidden" name="gygjB{number}" value="00000000000000">',
        f'<input type="hidden" status="{status}" choose="true" name="detailA" value="{number}">',
        f'<input type="hidden" name="detailB{number}" value="00000000000000">',
    ]
    lines += [f'<input type="hidden" name="detailE{number}" value="{e}">' for e in events]
    return "\n".join(lines)


def page(*blocks):
    return "<html><body>\n" + "\n".join(blocks) + "\n</body></html>"


IN_TRANSIT_EVENTS = [
    "2026-11-28 08:02:00 [GMT+08]  Port of departure - Departure",
    "2026-11-26 08:15:04 [GMT+08]  Arrived at domestic terminal station",
    "2026-11-23 05:00:00 [GMT+01]  Order data transmitted",
    "2026-11-25 19:38:31 [GMT+08]  International shipment release - Export",
]


def single_page():
    return page(listing_block(NUMBER, "运输途中", IN_TRANSIT_EVENTS))


def two_parcel_page():
    return page(
        listing_block(NUMBER, "运输途中", IN_TRANSIT_EVENTS),
        listing_block(OTHER, "投递成功", ["2026-11-20 10:00:00 [GMT+08]  Delivered"]),
    )


def raw_result(shipment=None, found=True, errors=None):
    """Shape of yanwen_tracker.track() output."""
    return {
        "carrier": "yw56.com.cn",
        "tracking_number": NUMBER,
        "found": found,
        "retrieved_at": "2026-11-28T15:00:00+00:00",
        "source_url": "https://track.yw56.com.cn/en/index",
        "shipment": shipment,
        "errors": errors or [],
    }


class ParseTests(unittest.TestCase):
    def test_finds_the_status_and_history_of_the_asked_parcel(self):
        record = parse_parcel(single_page(), NUMBER)
        self.assertEqual(record["status_key"], "运输途中")
        self.assertEqual(len(record["events"]), len(IN_TRANSIT_EVENTS))
        self.assertEqual(record["events"][0], {
            "time": "2026-11-28 08:02:00", "gmt": "+08", "text": "Port of departure - Departure",
        })

    def test_picks_the_asked_parcel_not_the_first_one_listed(self):
        record = parse_parcel(two_parcel_page(), OTHER)
        self.assertEqual(record["status_key"], "投递成功")
        self.assertEqual([e["text"] for e in record["events"]], ["Delivered"])

    def test_a_number_the_page_does_not_list_gives_none(self):
        self.assertIsNone(parse_parcel(single_page(), "UL100000009YP"))
        self.assertIsNone(parse_parcel("<html><body>no results</body></html>", NUMBER))

    def test_a_history_line_without_a_timestamp_keeps_its_text(self):
        html = page(listing_block(NUMBER, "运输途中", ["Something happened   here"]))
        record = parse_parcel(html, NUMBER)
        self.assertEqual(record["events"], [{"time": "", "gmt": "", "text": "Something happened here"}])

    def test_html_entities_in_values_are_decoded(self):
        html = page(listing_block(NUMBER, "运输途中", ["2026-11-28 08:02:00 [GMT+08]  Depot &amp; hub"]))
        self.assertEqual(parse_parcel(html, NUMBER)["events"][0]["text"], "Depot & hub")


class TrackerTests(unittest.TestCase):
    """The tracker with a fake fetch: it gets the page for a number and parses it."""

    def test_found_parcel_is_returned_with_its_history(self):
        result = YanwenTracker(fetch_results=lambda number: single_page()).track(NUMBER)

        self.assertTrue(result["found"])
        self.assertEqual(result["carrier"], "yw56.com.cn")
        self.assertEqual(result["tracking_number"], NUMBER)
        self.assertEqual(result["shipment"]["status_key"], "运输途中")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["source_url"], "https://track.yw56.com.cn/en/index")

    def test_the_fetch_is_asked_for_the_stripped_number(self):
        asked = []

        def fake_fetch(number):
            asked.append(number)
            return single_page()

        YanwenTracker(fetch_results=fake_fetch).track(f"  {NUMBER} ")
        self.assertEqual(asked, [NUMBER])

    def test_a_number_the_page_does_not_list_is_a_normal_not_found(self):
        result = YanwenTracker(fetch_results=lambda n: "<html><body>nothing</body></html>").track(NUMBER)

        self.assertFalse(result["found"])
        self.assertIsNone(result["shipment"])
        self.assertEqual(result["errors"], [{"message": "Yanwen listed no parcel for this number."}])

    def test_the_sites_not_found_status_is_a_normal_not_found(self):
        html = page(listing_block(NUMBER, NOT_FOUND_STATUS, []))
        result = YanwenTracker(fetch_results=lambda n: html).track(NUMBER)

        self.assertFalse(result["found"])
        self.assertIsNone(result["shipment"])
        self.assertEqual(result["errors"], [{"message": "Yanwen listed no parcel for this number."}])

    def test_a_malformed_number_never_reaches_the_browser(self):
        for bad in ("UL10000000YP", "UL100000001YPX", "ul100000001yp", "1041523456789012345601", "", "UL 100000001YP"):
            calls = []
            tracker = YanwenTracker(fetch_results=lambda n: calls.append(n) or single_page())
            with self.subTest(number=bad), self.assertRaises(ValueError):
                tracker.track(bad)
            self.assertEqual(calls, [])

    def test_browser_errors_reach_the_caller(self):
        def failing(number):
            raise YanwenError("the browser did not answer in time")

        with self.assertRaises(YanwenError):
            YanwenTracker(fetch_results=failing).track(NUMBER)


class BrowserFetcherTests(unittest.TestCase):
    def test_the_lookup_runs_on_the_worker_thread_and_returns_the_page(self):
        threads = []

        def fake_search(browser, number, timeout):
            threads.append(threading.current_thread().name)
            return f"<page for {number}>"

        with mock.patch("yanwen_tracker._start_browser", return_value=(object(), object())), \
                mock.patch("yanwen_tracker._search", side_effect=fake_search):
            self.assertEqual(BrowserFetcher().fetch(NUMBER), f"<page for {NUMBER}>")
        self.assertEqual(threads, ["yanwen-browser"])

    def test_a_failed_lookup_is_reported_without_its_query_string_and_the_next_one_starts_fresh(self):
        outcomes = [
            RuntimeError("Page.goto: net::ERR_ABORTED at https://track.yw56.com.cn/en/querydel?nums=UL1&cyp=SECRETCODE"),
            "<page after restart>",
        ]

        def fake_search(browser, number, timeout):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        starts = []

        def fake_start():
            starts.append(1)
            return (object(), object())

        with mock.patch("yanwen_tracker._start_browser", side_effect=fake_start), \
                mock.patch("yanwen_tracker._search", side_effect=fake_search), \
                mock.patch("yanwen_tracker._close_browser"):
            fetcher = BrowserFetcher()
            with self.assertRaises(YanwenError) as ctx:
                fetcher.fetch(NUMBER)
            self.assertNotIn("SECRETCODE", str(ctx.exception))
            self.assertIn("track.yw56.com.cn/en/querydel?…", str(ctx.exception))

            self.assertEqual(fetcher.fetch(NUMBER), "<page after restart>")
        self.assertEqual(len(starts), 2)

    def test_missing_playwright_is_a_clear_error(self):
        with mock.patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
            with self.assertRaises(YanwenError) as ctx:
                yanwen_tracker._start_browser()
        self.assertIn("playwright", str(ctx.exception))


class RouteFilterTests(unittest.TestCase):
    def route(self, url, resource_type="document"):
        route = SimpleNamespace(request=SimpleNamespace(url=url, resource_type=resource_type),
                                result=None)
        route.abort = lambda: setattr(route, "result", "abort")
        route.continue_ = lambda: setattr(route, "result", "continue")
        _only_the_site(route)
        return route.result

    def test_the_site_and_its_images_load(self):
        self.assertEqual(self.route("https://track.yw56.com.cn/en/index"), "continue")
        self.assertEqual(self.route("https://track.yw56.com.cn/static/img/queren.png", "image"), "continue")
        self.assertEqual(self.route("https://track.yw56.com.cn/static/js/common_en.js", "script"), "continue")

    def test_other_hosts_fonts_and_media_are_blocked(self):
        self.assertEqual(self.route("https://cdn.bootcdn.net/ajax/libs/font-awesome/5.15.3/css/fontawesome.min.css",
                                    "stylesheet"), "abort")
        self.assertEqual(self.route("https://track.yw56.com.cn/static/font.woff", "font"), "abort")
        self.assertEqual(self.route("https://track.yw56.com.cn/static/clip.mp4", "media"), "abort")
        self.assertEqual(self.route("https://yw56.com.cn.example.net/", "document"), "abort")


class ScrubTests(unittest.TestCase):
    def test_query_strings_are_removed_and_only_the_first_line_is_kept(self):
        text = "net::ERR at https://track.yw56.com.cn/en/querydel?nums=UL1&cyp=SECRET\nCall log:\n  - more"
        cleaned = _scrub(text)
        self.assertNotIn("SECRET", cleaned)
        self.assertEqual(cleaned, "net::ERR at https://track.yw56.com.cn/en/querydel?…")

    def test_long_messages_are_capped(self):
        self.assertLessEqual(len(_scrub("x" * 1000)), 200)


class SummaryTests(unittest.TestCase):
    def test_in_transit_parcel_maps_to_in_transit_with_the_sites_own_label(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中", "events": parse_parcel(single_page(), NUMBER)["events"]}))

        self.assertTrue(s["found"])
        self.assertEqual(s["status"], "in_transit")
        self.assertEqual(s["status_label"], "In_Transportation")
        self.assertEqual(s["carrier"], "yw56.com.cn")
        self.assertEqual(s["carrier_name"], "Yanwen")

    def test_latest_event_is_the_newest_by_real_time_not_list_order(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中",
                                            "events": parse_parcel(single_page(), NUMBER)["events"]}))

        # 2026-11-28 08:02 at GMT+08 is 00:02 UTC; the GMT+01 line is the oldest.
        self.assertEqual(s["last_event"], "Port of departure - Departure")
        self.assertEqual(s["last_event_time"], "2026-11-28T00:02:00+00:00")
        times = [e["time"] for e in s["events"]]
        self.assertEqual(times, sorted(times, reverse=True))
        self.assertEqual(s["events"][-1]["text"], "Order data transmitted")
        self.assertEqual(s["events"][-1]["time"], "2026-11-23T04:00:00+00:00")

    def test_history_has_no_location_and_no_sender_or_destination(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中",
                                            "events": parse_parcel(single_page(), NUMBER)["events"]}))
        self.assertEqual(s["sender"], "")
        self.assertEqual(s["destination"], "")
        self.assertEqual(s["estimated_delivery"], "")
        self.assertEqual(s["last_location"], "")
        self.assertTrue(all(e["location"] == "" for e in s["events"]))

    def test_lines_with_the_same_time_keep_the_pages_order(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中", "events": [
            {"time": "2026-11-25 19:38:31", "gmt": "+08", "text": "Received by carrier"},
            {"time": "2026-11-25 19:38:31", "gmt": "+08", "text": "International shipment release"},
        ]}))
        self.assertEqual([e["text"] for e in s["events"]],
                         ["Received by carrier", "International shipment release"])
        self.assertEqual(s["last_event"], "Received by carrier")

    def test_offsets_with_minutes_are_read(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中", "events": [
            {"time": "2026-11-28 08:00:00", "gmt": "+0530", "text": "India leg"},
        ]}))
        self.assertEqual(s["last_event_time"], "2026-11-28T02:30:00+00:00")

    def test_a_line_with_no_usable_time_keeps_its_text_and_sorts_last(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中", "events": [
            {"time": "", "gmt": "", "text": "Undated line"},
            {"time": "2026-11-28 08:00:00", "gmt": "+08", "text": "Dated line"},
        ]}))
        self.assertEqual(s["last_event"], "Dated line")
        self.assertEqual([e["text"] for e in s["events"]], ["Dated line", "Undated line"])
        self.assertEqual(s["events"][1]["time"], "")

    def test_every_mapped_status_is_a_known_status(self):
        for key, (status, label) in YANWEN_STATUS.items():
            with self.subTest(key=key):
                self.assertIn(status, STATUSES)
                self.assertTrue(label)

    def test_each_site_status_word_maps_as_expected(self):
        expected = {
            "制单完成": "created",
            "运输途中": "in_transit",
            "正在派送": "out_for_delivery",
            "到达待取": "ready_for_pickup",
            "投递成功": "delivered",
            "投递失败": "attention",
            "包裹异常": "exception",
            "包裹退回": "exception",
        }
        for key, status in expected.items():
            with self.subTest(key=key):
                s = summarise_yanwen(raw_result({"status_key": key, "events": []}))
                self.assertEqual(s["status"], status)

    def test_end_of_tracking_is_not_guessed_as_delivered(self):
        s = summarise_yanwen(raw_result({"status_key": "追踪结束", "events": []}))
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["status_label"], "End_of_Tracking")

    def test_unmapped_status_word_is_kept_as_the_label(self):
        s = summarise_yanwen(raw_result({"status_key": "新状态", "events": []}))
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["status_label"], "新状态")

    def test_missing_status_word_gives_unknown_with_no_label(self):
        s = summarise_yanwen(raw_result({"status_key": "", "events": []}))
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["status_label"], "")

    def test_not_found_is_a_clean_summary_and_passes_the_warning_through(self):
        s = summarise_yanwen(raw_result(None, found=False,
                                           errors=[{"message": "Yanwen listed no parcel for this number."}]))
        self.assertFalse(s["found"])
        self.assertEqual(s["status"], "unknown")
        self.assertEqual(s["status_label"], "Not found by Yanwen")
        self.assertEqual(s["warnings"], ["Yanwen listed no parcel for this number."])
        self.assertEqual(s["events"], [])

    def test_summary_has_the_same_keys_as_the_other_carriers(self):
        s = summarise_yanwen(raw_result({"status_key": "运输途中", "events": []}))
        self.assertEqual(set(s), {
            "carrier", "carrier_name", "tracking_number", "found", "retrieved_at", "source_url",
            "status", "status_label", "estimated_delivery", "sender", "destination",
            "last_event", "last_location", "last_event_time", "status_detail", "events", "warnings",
        })


class RegistryTests(unittest.TestCase):
    def test_yanwen_is_registered_with_the_clients_pattern(self):
        carrier = CARRIERS["yw56.com.cn"]
        self.assertEqual(carrier.name, "Yanwen")
        self.assertEqual(carrier.number_pattern, TRACKING_NUMBER_RE.pattern)
        self.assertFalse(carrier.accepts_postcode)

    def test_pattern_accepts_s10_numbers_and_rejects_others(self):
        pattern = CARRIERS["yw56.com.cn"].number_pattern
        for good in ("UL123456789YP", "RR123456789AT"):
            self.assertRegex(good, pattern)
        for bad in ("UL10000000YP", "1041523456789012345601", "ul744760049yp", "UL123456789YPX", ""):
            self.assertNotRegex(bad, pattern)

    def test_the_example_is_itself_valid(self):
        carrier = CARRIERS["yw56.com.cn"]
        self.assertRegex(carrier.example, carrier.number_pattern)

    def test_lookup_returns_a_summary(self):
        with mock.patch("yanwen_tracker.track", return_value=raw_result(
                {"status_key": "运输途中", "events": parse_parcel(single_page(), NUMBER)["events"]})):
            s = CARRIERS["yw56.com.cn"].lookup(NUMBER)
        self.assertEqual(s["status"], "in_transit")

    def test_lookup_turns_browser_errors_into_carrier_errors(self):
        with mock.patch("yanwen_tracker.track", side_effect=YanwenError("Chromium could not start")):
            with self.assertRaises(CarrierError) as ctx:
                CARRIERS["yw56.com.cn"].lookup(NUMBER)
        self.assertIn("Chromium", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
