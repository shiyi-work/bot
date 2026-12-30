"""用本地假盘口验证欧易买卖方向、报价清洗和短时缓存。"""

import gzip
import json
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase, TestCase

from botcore.models import NetworkHeartbeat, ModuleSwitch
from botcore.services import okx_c2c as c2c


def offer(price="6.62", side="sell", **overrides):
    return {
        "baseCurrency": "usdt", "quoteCurrency": "cny", "price": price, "side": side,
        "availableAmount": "12.34", "nickName": "示例商家", "paymentMethods": ["bank", "wxPay"],
        "creatorType": "diamond", **overrides,
    }


def response(rows, *, side="sell", compressed=False):
    raw = json.dumps({"code": 0, "data": {side: rows}}).encode()
    body = BytesIO(gzip.compress(raw) if compressed else raw)
    body.headers = {"Content-Encoding": "gzip"} if compressed else {}
    return body


class OkxC2CTests(SimpleTestCase):
    def setUp(self):
        self.open = self.enterContext(patch.object(c2c, "urlopen"))
        self.permission = self.enterContext(patch.object(c2c, "request_generation", return_value="first"))
        self.pulse = self.enterContext(patch.object(c2c, "pulse"))
        # 每个用例保留实际买卖映射，隔离进程缓存。
        markets = {name: c2c._Market(market.side) for name, market in c2c._markets.items()}
        self.enterContext(patch.object(c2c, "_markets", markets))

    def test_buy_reads_asks_in_ascending_order_and_sell_reads_bids_in_descending_order(self):
        self.open.side_effect = [
            response([offer("6.70"), offer(nickName="  商家\n\u202e甲\u2028  测试  ")], compressed=True),
            response([offer("6.52", "buy"), offer("6.61", "buy")], side="buy"),
        ]
        buy, sell = c2c.get_book("buy"), c2c.get_book("sell")
        self.assertEqual([ad.price for ad in buy.offers], [Decimal("6.62"), Decimal("6.70")])
        self.assertEqual([ad.price for ad in sell.offers], [Decimal("6.61"), Decimal("6.52")])
        self.assertEqual(buy.offers[0], c2c.Offer(Decimal("6.62"), "商家甲 测试", "diamond", ("bank", "wxPay")))
        for call, side in zip(self.open.call_args_list, ("sell", "buy"), strict=True):
            url = urlsplit(call.args[0].full_url)
            self.assertEqual((url.scheme, url.hostname), ("https", "www.okx.com"))
            self.assertEqual(parse_qs(url.query)["side"], [side])
            self.assertEqual(call.kwargs["timeout"], c2c.TIMEOUT)

    def test_invalid_rows_are_excluded_and_broken_data_is_distinct_from_an_empty_book(self):
        bad = [
            None, offer(side="buy"), offer(baseCurrency="btc"), offer(quoteCurrency="usd"),
            offer("0"), offer("-1"), offer("NaN"), offer("1e2"), offer(6.6),
            offer(availableAmount="0"), offer(availableAmount="-1"), offer(availableAmount="bad"),
            offer(nickName="\n\t"), offer(paymentMethods=[]), offer(paymentMethods=[None]),
        ]
        self.open.side_effect = [response(bad + [offer()]), response(bad), response([])]
        self.assertEqual(len(c2c._fetch_book("sell").offers), 1)
        with self.assertRaises(c2c.PriceUnavailable):
            c2c._fetch_book("sell")
        self.assertEqual(c2c._fetch_book("sell").offers, ())

    def test_disabled_switch_skips_cached_and_new_quotes(self):
        self.open.return_value = response([offer()])
        c2c.get_book("buy")
        self.permission.return_value = None
        for direction in ("buy", "sell"):
            with self.assertRaises(c2c.PriceDisabled):
                c2c.get_book(direction)
        self.open.assert_called_once()
        self.pulse.assert_called_once_with("usdt_price", generation="first")

    def test_expiry_timeout_cooldown_and_recovery_never_serve_stale_prices(self):
        self.open.side_effect = [response([offer()]), TimeoutError(), response([offer("6.71")])]
        clock = self.enterContext(patch.object(c2c, "time"))
        clock.monotonic.return_value = 100
        original = c2c.get_book("buy")
        clock.monotonic.return_value = 100 + c2c.CACHE_SECONDS - 1
        self.assertIs(c2c.get_book("buy"), original)
        self.pulse.assert_called_once_with("usdt_price", generation="first")
        clock.monotonic.return_value += 1
        for _ in range(2):
            with self.assertRaises(c2c.PriceUnavailable):
                c2c.get_book("buy")
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.pulse.call_count, 2)
        self.pulse.assert_called_with("usdt_price", state="error", reason="request_failed", generation="first")
        clock.monotonic.return_value += c2c.RETRY_SECONDS
        self.assertEqual(c2c.get_book("buy").offers[0].price, Decimal("6.71"))
        self.pulse.assert_called_with("usdt_price", generation="first")

    def test_simultaneous_requests_share_one_fetch(self):
        started, waiting = Event(), Event()
        market = c2c._markets["buy"]
        lock = market.lock
        observed = self.enterContext(patch.object(market, "lock", wraps=lock))

        def acquire(**kwargs):
            if lock.locked():
                waiting.set()
            return lock.acquire(**kwargs)

        def wait_for_second_request(*args, **kwargs):
            started.set()
            self.assertTrue(waiting.wait(3))
            return response([offer()])

        observed.acquire.side_effect = acquire
        self.open.side_effect = wait_for_second_request
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(c2c.get_book, "buy")
            self.assertTrue(started.wait(3))
            second = pool.submit(c2c.get_book, "buy")
            self.assertIs(first.result(), second.result())
        self.open.assert_called_once()


class OkxModuleAvailabilityTests(TestCase):
    def test_disabled_override_beats_environment_and_rechecks_cached_books(self):
        with (
            patch.dict(os.environ, ENABLE_USDT_PRICE_NETWORK="1"),
            patch.object(c2c, "_markets", {"buy": c2c._Market("sell")}),
            patch.object(c2c, "urlopen", return_value=response([offer()])) as fetch,
        ):
            switch = ModuleSwitch.objects.create(key="usdt_price", enabled=False)
            with self.assertRaises(c2c.PriceDisabled):
                c2c.get_book("buy")
            fetch.assert_not_called()
            switch.enabled = True
            switch.save()
            self.assertEqual(c2c.get_book("buy").offers[0].price, Decimal("6.62"))
            switch.enabled = False
            switch.save()
            with self.assertRaises(c2c.PriceDisabled):
                c2c.get_book("buy")
            fetch.assert_called_once()

    def test_late_failure_cannot_block_the_new_generation(self):
        switch = ModuleSwitch.objects.create(key="usdt_price", enabled=True)

        def reply(*args, **kwargs):
            if fetch.call_count == 1:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
                raise TimeoutError
            return response([offer()])

        with (
            patch.object(c2c, "_markets", {"buy": c2c._Market("sell")}),
            patch.object(c2c, "urlopen", side_effect=reply) as fetch,
        ):
            with self.assertRaises(c2c.PriceUnavailable):
                c2c.get_book("buy")
            self.assertFalse(NetworkHeartbeat.objects.filter(pk=switch.pk).exists())
            self.assertEqual(c2c.get_book("buy").offers[0].price, Decimal("6.62"))
            self.assertEqual(NetworkHeartbeat.objects.get(pk=switch.pk).state, "running")
            self.assertEqual(fetch.call_count, 2)
