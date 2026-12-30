"""离线验证 +888 在售页解析、并发合并和失败恢复。"""

import gzip
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http.client import IncompleteRead
from io import BytesIO
from threading import Event
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from botcore.models import NetworkHeartbeat, ModuleSwitch
from botcore.services import fragment_prices as prices


def row(suffix="00000001", ton="4,200", status="For sale"):
    path = f"/number/888{suffix}"
    return f"""
        <tr class="tm-row-selectable">
          <td><a href="{path}">
            <div class="table-cell-value tm-value">+888 {suffix[:4]} {suffix[4:]}</div>
            <div class="thin-only tm-status-avail">{status}</div>
          </a></td>
          <td><a href="{path}">
            <div class="tm-value icon-before icon-ton">{ton}</div>
            <div class="tm-timer-end">Auction will close soon</div>
          </a></td>
          <td><a href="{path}"><div class="tm-value tm-status-avail">{status}</div></a></td>
        </tr>"""


def page(rows=None, rate="0.71852543490282"):
    return f"""
        <li><a data-field="filter" data-value="auction">On auction</a></li>
        <li class="selected"><a data-field="filter" data-value="sale">For sale</a></li>
        <li class="selected"><a data-field="sort" data-value="price_asc">Price low to high</a></li>
        <table><tbody>{row() if rows is None else rows}</tbody></table>
        <script>ajInit({{"state":{{"tonRate":{rate}}}}});</script>""".encode()


def response(raw, *, status=200, encoding="identity"):
    body = BytesIO(raw)
    body.status = status
    body.getheader = {"Content-Encoding": encoding}.get
    return body


class FragmentPriceTests(SimpleTestCase):
    def setUp(self):
        self.permission = self.enterContext(patch.object(prices, "request_generation", return_value="first"))
        self.pulse = self.enterContext(patch.object(prices, "pulse"))
        self.connection = self.enterContext(patch.object(prices, "HTTPSConnection"))
        self.getresponse = self.connection.return_value.getresponse
        self.enterContext(patch.object(prices, "_cache", prices._MarketCache()))

    def test_compressed_public_sales_stable_ranking_and_local_filters(self):
        html = page("".join([
            row("00000001", "5,000"), row("00000002", "4,500"), row("00000004", "4,100.000000001"),
            row("00000001", "4,500"), row("00000003", "4,600"), row("00000005", "5,500"),
            row("00000006", "1", "Sold"), row("00000007", "2", "On auction"),
        ]))
        self.getresponse.return_value = response(gzip.compress(html), encoding="gzip")
        market, cached = prices.get_market()
        self.assertFalse(cached)
        self.assertIsNotNone(market.fetched_at.utcoffset())
        self.assertEqual([item.display_number for item in market.top()], [
            "+888 0000 0004", "+888 0000 0002", "+888 0000 0001",
        ])
        self.assertEqual(market.top()[0].ton, Decimal("4100.000000001"))
        self.assertEqual(market.top()[0].url, "https://fragment.com/number/88800000004")
        self.assertEqual([item.number for item in market.top(no_four=True)], [
            "88800000002", "88800000001", "88800000003",
        ])
        self.assertEqual(market.top(no_four=True)[1].ton, Decimal(4500))
        self.assertEqual(prices.get_rate(), (Decimal("0.71852543490282"), True))
        self.connection.assert_called_once_with("fragment.com", timeout=8)
        request = self.connection.return_value.request.call_args
        self.assertEqual(request.args, ("GET", "/numbers?sort=price_asc&filter=sale"))
        self.assertEqual(request.kwargs["headers"]["Accept-Encoding"], "gzip")

    def test_short_number_listing_does_not_break_the_rest_of_the_page(self):
        short = row("8123", "4,300").replace("+888 8123 ", "+888 8 123")
        self.getresponse.return_value = response(page(row("00000004") + short))
        market, _ = prices.get_market()
        self.assertEqual(len(market.top()), 2)
        self.assertEqual(market.top(no_four=True)[0].display_number, "+888 8 123")
        self.assertEqual(market.top(no_four=True)[0].url, "https://fragment.com/number/8888123")

    def test_invalid_or_incomplete_page_cannot_publish_a_false_floor(self):
        invalid = [
            page(""), page(row(status="Sold")), page().split(b"</tbody>")[0],
            page().replace(b'"price_asc"', b'"price_desc"'), page().replace(b'"sale"', b'"sold"'),
            page(row("123_5678")), page(row("12345")), page(row("1234")),
            page().replace(b"/number/", b"https://example.invalid/number/", 1),
            page().replace(b"+888 0000 0001", b"+888 0000 0002"),
        ]
        invalid.extend(page(row(ton=ton) + row("00000002")) for ton in ("NaN", "-3", "0", "2e2", "12,3", ""))
        for html in invalid:
            with self.subTest(html=html[:50]), self.assertRaises(prices.MarketUnavailable):
                self.getresponse.return_value = response(html)
                prices._fetch_market()

    def test_missing_or_invalid_rate_does_not_hide_ton_or_trigger_another_request(self):
        listing = row("40000001")
        pages = [page(listing, rate=rate) for rate in ("0", "-1", "1e9", "NaN", "null", '"bad"')]
        pages.append(page(listing).split(b"<script>")[0])
        for html in pages:
            with self.subTest(script=html[-80:]), patch.object(prices, "_cache", prices._MarketCache()):
                self.getresponse.return_value = response(html)
                with self.assertRaises(prices.MarketUnavailable):
                    prices.get_rate()
                market, cached = prices.get_market()
                self.assertTrue(cached)
                self.assertIsNone(market.usd)
                self.assertEqual(market.top()[0].ton, Decimal(4200))
                self.assertEqual(market.top(no_four=True), ())
        self.assertEqual(self.getresponse.call_count, len(pages))

    def test_bad_transport_compression_or_size_fails_closed(self):
        large = page() + b" " * prices.MAX_BYTES
        for body in (
            response(page(), status=302), response(page(), status=503), response(b"\xff"),
            response(page(), encoding="br"), response(b"bad", encoding="gzip"), response(large),
            response(gzip.compress(large), encoding="gzip"), response(gzip.compress(page())[:-4], encoding="gzip"),
            IncompleteRead(b"partial"),
        ):
            with self.subTest(body=body), self.assertRaises(prices.MarketUnavailable):
                self.getresponse.side_effect = [body]
                prices._fetch_market()

    def test_disabled_network_blocks_new_and_cached_prices(self):
        self.getresponse.return_value = response(page())
        self.permission.return_value = None
        with self.assertRaises(prices.MarketUnavailable):
            prices.get_market()
        self.connection.assert_not_called()
        self.pulse.assert_not_called()
        self.permission.return_value = "first"
        self.assertEqual(prices.get_rate(), (Decimal("0.71852543490282"), False))
        self.permission.return_value = None
        with self.assertRaises(prices.MarketUnavailable):
            prices.get_rate()
        self.connection.assert_called_once()

    def test_expiry_timeout_cooldown_and_recovery_without_stale_data(self):
        clock = self.enterContext(patch.object(prices, "time"))
        self.getresponse.side_effect = [response(page()), TimeoutError(), response(page(row(ton="4,300")))]
        clock.monotonic.return_value = 100
        market, _ = prices.get_market()
        self.pulse.assert_called_once_with("price_888", generation="first")
        clock.monotonic.return_value = 129
        self.assertEqual(prices.get_market(), (market, True))
        self.pulse.assert_called_once()
        for second in (130, 134):
            clock.monotonic.return_value = second
            with self.assertRaises(prices.MarketUnavailable):
                prices.get_market()
        self.assertEqual(self.pulse.call_count, 2)
        self.pulse.assert_called_with("price_888", state="error", reason="request_failed", generation="first")
        self.assertEqual(self.connection.call_count, 2)
        clock.monotonic.return_value = 135
        market, cached = prices.get_market()
        self.assertFalse(cached)
        self.assertEqual(market.top()[0].ton, Decimal(4300))
        self.pulse.assert_called_with("price_888", generation="first")

    def test_concurrent_price_and_rate_share_the_request(self):
        started, waiting = Event(), Event()
        lock = prices._cache.lock
        observed = self.enterContext(patch.object(prices._cache, "lock", wraps=lock))

        def acquire(**kwargs):
            if lock.locked():
                waiting.set()
            return lock.acquire(**kwargs)

        def wait_for_second_request():
            started.set()
            self.assertTrue(waiting.wait(3))
            return response(page())

        observed.acquire.side_effect = acquire
        self.getresponse.side_effect = wait_for_second_request
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(prices.get_market)
            self.assertTrue(started.wait(3))
            second = pool.submit(prices.get_rate)
            market, cached = first.result()
            self.assertFalse(cached)
            self.assertEqual(second.result(), (market.usd, True))
        self.connection.assert_called_once()


class FragmentModuleAvailabilityTests(TestCase):
    @override_settings(ENABLE_PRICE_888_NETWORK=False)
    def test_backend_overrides_legacy_setting_and_stops_cached_reads(self):
        with (
            patch.object(prices, "_cache", prices._MarketCache()),
            patch.object(prices, "HTTPSConnection") as client,
        ):
            client.return_value.getresponse.return_value = response(page())
            switch = ModuleSwitch.objects.create(key="price_888", enabled=False)
            with self.assertRaises(prices.MarketUnavailable):
                prices.get_market()
            switch.enabled = True
            switch.save()
            self.assertFalse(prices.get_market()[1])
            switch.enabled = False
            switch.save()
            with self.assertRaises(prices.MarketUnavailable):
                prices.get_rate()
            client.assert_called_once()

    def test_late_result_after_off_on_is_neither_a_new_heartbeat_nor_a_cache_hit(self):
        switch = ModuleSwitch.objects.create(key="price_888", enabled=True)

        def reply():
            if client.call_count == 1:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
            return response(page())

        with (
            patch.object(prices, "_cache", prices._MarketCache()),
            patch.object(prices, "HTTPSConnection") as client,
        ):
            client.return_value.getresponse.side_effect = reply
            self.assertFalse(prices.get_market()[1])
            self.assertFalse(NetworkHeartbeat.objects.filter(pk=switch.pk).exists())
            self.assertFalse(prices.get_market()[1])
            self.assertEqual(NetworkHeartbeat.objects.get(pk=switch.pk).state, "running")
            self.assertEqual(client.call_count, 2)
