"""用合成行情和 Telegram 替身验证 +888 提醒的阈值、归属和重试。"""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from botcore.bot import price_888_delivery as delivery
from botcore.bot.transport import (
    TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected,
)
from botcore.crypto import encrypt_text
from botcore.models import ModuleSwitch, Price888Watch, TelegramBot, TelegramUser
from botcore.modules import set_module
from botcore.services.fragment_prices import Listing, Market, MarketUnavailable


@override_settings(ENABLE_PRICE_888_NETWORK=True)
class Price888DeliveryTests(TransactionTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.bot = TelegramBot.objects.create(
            name="地板价测试", enabled=True, telegram_id=101, token_ciphertext=encrypt_text("101:synthetic"),
        )
        self.user = TelegramUser.objects.create(telegram_id=9876542001)
        self.fetch = self.enterContext(patch.object(delivery, "get_market", side_effect=self.market))
        self.factory = self.enterContext(patch.object(delivery, "TelegramBotAPITransport"))
        self.transport = self.factory.return_value
        self.transport.get_me.return_value = TelegramBotIdentity(101, "地板价测试", None)

    def watch(self, *, bot=None, currency="TON", threshold="100", **fields):
        bot = bot or self.bot
        return Price888Watch.objects.create(
            bot=bot, telegram_bot_id=bot.telegram_id, user=self.user, next_check_at=self.now,
            currency=currency, threshold=Decimal(threshold), **fields,
        )

    def market(self, ton="100", usd="0.50005", *, no_four=True):
        self.assertFalse(connection.in_atomic_block)
        items = [Listing("88800000004", Decimal(ton))]
        if no_four:
            items.append(Listing("88800000001", Decimal("200")))
        return Market(tuple(items), Decimal(usd) if usd else None, self.now), True

    def batch(self):
        return delivery.deliver_price_888_batch(stopping=lambda: False)

    def test_no_request_without_eligible_subscription_or_when_stopping(self):
        self.assertFalse(any(self.batch().values()))
        watch = self.watch(enabled=False)
        self.assertFalse(any(self.batch().values()))
        Price888Watch.objects.filter(pk=watch.pk).update(enabled=True)
        pause = ModuleSwitch.objects.create(key="price_888", enabled=False)
        self.assertFalse(any(self.batch().values()))
        pause.delete()
        self.assertFalse(any(delivery.deliver_price_888_batch(stopping=lambda: True).values()))
        for model, field, disabled, enabled in (
            (TelegramUser, "is_active", False, True), (TelegramUser, "is_bot", True, False),
            (TelegramBot, "enabled", False, True), (TelegramBot, "telegram_id", 202, 101),
            (TelegramBot, "private_support_retry_at", self.now + timedelta(seconds=10), None),
        ):
            with self.subTest(field=field):
                model.objects.update(**{field: disabled})
                self.assertFalse(any(self.batch().values()))
                model.objects.update(**{field: enabled})
        self.fetch.assert_not_called()
        self.factory.assert_not_called()

    def test_shared_sample_category_floor_and_half_up_usd_threshold(self):
        regular = self.watch()
        no_four = self.watch(no_four=True, threshold="200")
        dollars = self.watch(currency="USD", threshold="50")
        self.assertEqual(self.batch(), {"sent": 2, "observed": 1, "retried": 0, "skipped": 0})
        self.fetch.assert_called_once()
        self.transport.get_me.assert_called_once()
        alerts = [call.kwargs for call in self.transport.send_message.call_args_list]
        self.assertEqual([item["chat_id"] for item in alerts], [self.user.telegram_id] * 2)
        self.assertIn("+888 0000 0004", alerts[0]["text"])
        self.assertIn("+888 0000 0001", alerts[1]["text"])
        for entry, triggered in ((regular, True), (no_four, True), (dollars, False)):
            entry.refresh_from_db()
            self.assertEqual(entry.triggered, triggered)
            self.assertIsNone(entry.lease_id)
            self.assertEqual(entry.next_check_at, self.now + timedelta(seconds=60))
        self.assertFalse(any(self.batch().values()))
        self.fetch.assert_called_once()
        self.now += timedelta(seconds=60)
        self.fetch.side_effect = lambda: self.market(usd="0.50004")
        self.assertEqual(self.batch()["sent"], 1)
        dollars.refresh_from_db()
        self.assertTrue(dollars.triggered)

    def test_switch_off_during_quote_or_identity_check_preserves_due_alert(self):
        watch = self.watch()

        def pause(value):
            ModuleSwitch.objects.create(key="price_888", enabled=False)
            return value

        self.fetch.side_effect = lambda: pause(self.market())
        self.assertFalse(any(self.batch().values()))
        self.factory.assert_not_called()
        ModuleSwitch.objects.filter(key="price_888").delete()
        self.fetch.side_effect = self.market
        self.transport.get_me.side_effect = lambda: pause(TelegramBotIdentity(101, self.bot.name, None))
        self.assertEqual(self.batch()["skipped"], 1)
        self.transport.send_message.assert_not_called()
        watch.refresh_from_db()
        self.assertFalse(watch.triggered)
        self.assertIsNone(watch.lease_id)
        ModuleSwitch.objects.filter(key="price_888").update(enabled=True)
        self.transport.get_me.side_effect = None
        self.assertEqual(self.batch()["sent"], 1)

    def test_transport_network_pause_releases_lease_without_triggering_watch(self):
        watch = self.watch()
        self.transport.send_message.side_effect = TelegramNetworkDisabled
        self.assertEqual(self.batch()["skipped"], 1)
        watch.refresh_from_db()
        self.assertFalse(watch.triggered)
        self.assertIsNone(watch.lease_id)
        self.assertEqual(watch.next_check_at, self.now)
        self.transport.send_message.side_effect = None
        self.assertEqual(self.batch()["sent"], 1)

    def test_toggle_off_and_on_during_read_discards_the_old_sample(self):
        watch = self.watch()
        switch = ModuleSwitch.objects.create(key="price_888", enabled=True)

        def read():
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
            return self.market()

        self.fetch.side_effect = read
        self.assertFalse(any(self.batch().values()))
        self.factory.assert_not_called()
        watch.refresh_from_db()
        self.assertFalse(watch.triggered)
        self.assertEqual(watch.next_check_at, self.now)
        self.fetch.side_effect = self.market
        self.assertEqual(self.batch()["sent"], 1)

    def test_rearms_only_after_a_confirmed_higher_price(self):
        watch = self.watch()
        for ton, expected, triggered in (
            ("100", 1, True), ("99", 0, True), ("100.000000001", 0, False), ("98", 1, True),
        ):
            self.fetch.side_effect = lambda: self.market(ton=ton)
            self.assertEqual(self.batch()["sent"], expected)
            watch.refresh_from_db()
            self.assertEqual(watch.triggered, triggered)
            self.now += timedelta(minutes=1)
        self.assertEqual(self.transport.send_message.call_count, 2)

    def test_outage_missing_rate_or_no_matching_number_do_not_reset_existing_alerts(self):
        self.watch()
        dollars = self.watch(currency="USD", threshold="50", triggered=True)
        no_four = self.watch(no_four=True, triggered=True)
        self.fetch.side_effect = MarketUnavailable
        self.assertEqual(self.batch()["retried"], 3)
        self.factory.assert_not_called()
        self.now += timedelta(minutes=1)
        self.fetch.side_effect = lambda: self.market(usd=None, no_four=False)
        self.assertEqual(self.batch(), {"sent": 1, "observed": 0, "retried": 2, "skipped": 0})
        for entry in (dollars, no_four):
            entry.refresh_from_db()
            self.assertTrue(entry.triggered)
            self.assertIsNone(entry.lease_id)

    def test_older_cached_quote_cannot_trigger_new_watch_or_rearm_previous_alert(self):
        cached = self.market()
        self.now += timedelta(seconds=1)
        new = self.watch()
        triggered = self.watch(currency="USD", threshold="40", triggered=True)
        self.fetch.side_effect = [cached, self.market()]
        self.assertFalse(any(self.batch().values()))
        self.factory.assert_not_called()
        for entry in (new, triggered):
            entry.refresh_from_db()
            self.assertEqual(entry.next_check_at, self.now)
        self.assertFalse(new.triggered)
        self.assertTrue(triggered.triggered)
        self.assertEqual(self.batch()["sent"], 1)
        triggered.refresh_from_db()
        self.assertFalse(triggered.triggered)

    def test_failure_rechecks_the_current_price_before_retry(self):
        watch = self.watch()
        self.transport.send_message.side_effect = [TimeoutError("模拟网络中断"), TelegramReplyRejected(403), None]
        self.assertEqual(self.batch()["retried"], 1)
        watch.refresh_from_db()
        self.assertFalse(watch.triggered)
        self.now += timedelta(minutes=1)
        self.fetch.side_effect = lambda: self.market(ton="150")
        self.assertEqual(self.batch()["observed"], 1)
        self.transport.send_message.assert_called_once()
        self.now += timedelta(minutes=1)
        self.fetch.side_effect = self.market
        self.assertEqual(self.batch()["retried"], 1)
        watch.refresh_from_db()
        self.assertFalse(watch.triggered)
        self.assertEqual(watch.next_check_at, self.now + timedelta(hours=1))
        self.now = watch.next_check_at
        self.assertEqual(self.batch()["sent"], 1)

    def test_rate_limit_is_shared_with_private_queue_but_not_other_bots(self):
        self.watch()
        self.watch(currency="USD")
        other = TelegramBot.objects.create(
            name="另一个机器人", enabled=True, telegram_id=202, token_ciphertext=encrypt_text("202:other"),
        )
        self.watch(bot=other)
        self.transport.get_me.side_effect = [TelegramRateLimited(43), TelegramBotIdentity(202, other.name, None)]
        self.assertEqual(self.batch(), {"sent": 1, "observed": 0, "skipped": 1, "retried": 1})
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.private_support_retry_at, self.now + timedelta(seconds=43))
        self.assertFalse(any(self.batch().values()))
        self.now += timedelta(seconds=43)
        self.transport.get_me.side_effect = None
        self.assertEqual(self.batch()["sent"], 2)

    def test_checks_token_prefix_remote_identity_and_rotation_before_sending(self):
        watch = self.watch()
        TelegramBot.objects.update(token_ciphertext=encrypt_text("202:other"))
        self.assertEqual(self.batch()["retried"], 1)
        self.factory.assert_not_called()
        self.now += timedelta(minutes=5)
        TelegramBot.objects.update(token_ciphertext=encrypt_text("101:rotated"))
        self.transport.get_me.return_value = TelegramBotIdentity(202, "另一个机器人", None)
        self.assertEqual(self.batch()["retried"], 1)
        self.now += timedelta(minutes=5)
        self.transport.get_me.return_value = TelegramBotIdentity(101, self.bot.name, None)
        self.transport.get_me.reset_mock()
        rotated = False

        def rotate(execute, sql, params, many, context):
            nonlocal rotated
            if not rotated and self.transport.get_me.called and sql.startswith("UPDATE"):
                rotated = True
                TelegramBot.objects.update(token_ciphertext=encrypt_text("101:replacement"))
            return execute(sql, params, many, context)

        with patch.object(connection.features, "update_can_self_select", False), connection.execute_wrapper(rotate):
            self.assertEqual(self.batch()["skipped"], 1)
        self.assertTrue(rotated)
        self.transport.send_message.assert_not_called()
        watch.refresh_from_db()
        self.assertIsNone(watch.lease_id)
        self.assertEqual(self.batch()["sent"], 1)
        self.factory.assert_called_with("101:replacement", send_timeout=10)

    def test_changed_threshold_during_fetch_and_paused_during_send_reservation(self):
        watch = self.watch()

        def change_threshold():
            Price888Watch.objects.update(threshold=Decimal("101"), revision=uuid4(), lease_id=None)
            return self.market()

        self.fetch.side_effect = change_threshold
        self.assertEqual(self.batch()["skipped"], 1)
        self.factory.assert_not_called()

        def pause():
            Price888Watch.objects.update(enabled=False, revision=uuid4(), lease_id=None, next_check_at=self.now)
            return self.transport.get_me.return_value

        self.fetch.side_effect = self.market
        self.transport.get_me.side_effect = pause
        self.assertEqual(self.batch()["skipped"], 1)
        self.transport.send_message.assert_not_called()
        watch.refresh_from_db()
        self.assertFalse(watch.enabled)
        self.assertFalse(watch.triggered)
        self.assertEqual(watch.next_check_at, self.now)

    def test_active_lease_blocks_a_second_worker_and_expiry_allows_takeover(self):
        watch = self.watch()

        def takeover():
            self.assertFalse(any(self.batch().values()))
            self.now += timedelta(seconds=91)
            self.transport.get_me.side_effect = None
            self.assertEqual(self.batch()["sent"], 1)
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = takeover
        self.assertEqual(self.batch()["skipped"], 1)
        self.transport.send_message.assert_called_once()
        watch.refresh_from_db()
        self.assertTrue(watch.triggered)
        self.assertIsNone(watch.lease_id)
        self.assertEqual(watch.next_check_at, self.now + timedelta(minutes=1))

    def test_long_batch_cannot_send_stale_prices(self):
        self.watch()
        self.watch(currency="USD")

        def slow_identity():
            self.now += timedelta(seconds=61)
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = slow_identity
        self.assertEqual(self.batch()["skipped"], 1)
        self.transport.send_message.assert_not_called()
        self.transport.get_me.side_effect = None
        self.assertEqual(self.batch()["sent"], 2)

    def test_command_preserves_due_watch_during_telegram_pause_and_sanitizes_report(self):
        watch = self.watch()
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        errors = StringIO()
        call_command("process_private_messages", "--once", stdout=StringIO(), stderr=errors)
        self.assertIn("模块管理", errors.getvalue())
        self.fetch.assert_not_called()
        self.factory.assert_not_called()
        watch.refresh_from_db()
        self.assertEqual((watch.triggered, watch.lease_id, watch.next_check_at), (False, None, self.now))

        self.assertTrue(set_module("telegram", enabled=True, version=1))
        output = StringIO()
        with patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="0", ENABLE_TRON_NETWORK="0"):
            call_command("process_private_messages", "--once", stdout=output)
        self.assertIn("队列=+888 地板价", output.getvalue())
        self.assertIn("已发送=1", output.getvalue())
        for private in ("88800000004", str(self.user.telegram_id), "synthetic"):
            self.assertNotIn(private, output.getvalue())
        self.fetch.assert_called_once()
        self.transport.send_message.assert_called_once()
        watch.refresh_from_db()
        self.assertTrue(watch.triggered)
        self.assertIsNone(watch.lease_id)
