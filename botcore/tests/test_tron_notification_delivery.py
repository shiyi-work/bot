import json
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from botcore.bot.transport import (
    TelegramBotAPITransport,
    TelegramBotIdentity,
    TelegramCredentialsRejected,
    TelegramNetworkDisabled,
    TelegramRateLimited,
    TelegramReplyRejected,
)
from botcore.bot.tron_notification_delivery import BATCH_SIZE, TronNotificationDelivery
from botcore.crypto import encrypt_text
from botcore.models import (
    NetworkHeartbeat, ModuleSwitch, TelegramBot, TelegramBotUser, TelegramUser,
    TronAddress, TronNotification, TronSubscription,
)
from botcore.tests.test_tron_notification_events import (
    RECIPIENT_HEX,
    SENDER_HEX,
    FakeTransferBlockProvider,
    native_transfer,
    usdt_transfer,
)
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.redis_store import TronRedisDiagnostic, TronRedisUnavailable
from botcore.tron.scanner import scan_blocks


class TronNotificationDeliveryTests(TransactionTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.enterContext(patch("botcore.bot.tron_notification_delivery.timezone.now", side_effect=lambda: self.now))
        self.token = "101:synthetic-private-token"
        self.bot = TelegramBot.objects.create(
            name="Test bot", enabled=True, telegram_id=101, token_ciphertext=encrypt_text(self.token),
        )
        self.user = TelegramUser.objects.create(telegram_id=483572999)
        self.address = TronAddress.objects.create(address="TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7")
        self.subscription = TronSubscription.objects.create(
            bot=self.bot, telegram_bot_id=101, user=self.user, address=self.address,
            transfer_started_at=self.now - timedelta(minutes=2),
            resource_started_at=self.now - timedelta(minutes=2),
        )
        self.transport = Mock()
        self.transport.get_me.return_value = TelegramBotIdentity(101, "Test bot", None)
        self.factory = Mock(return_value=self.transport)
        self.store = MemoryTronStore()
        self.delivery = TronNotificationDelivery(self.factory, store=self.store)

    def enqueue(self, source_id=1, kind=TronNotification.Kind.TRANSFER, subscription=None, observed_at=None):
        def save(txn):
            key = txn.next_id("notifications")
            txn.put("notifications", key, {
                "id": key, "subscription_id": (subscription or self.subscription).pk, "kind": kind,
                "source_id": source_id, "observed_at": (observed_at or self.now - timedelta(minutes=1)).isoformat(),
                "text": "私聊监控提醒", "status": TronNotification.Status.PENDING, "attempts": 0,
                "next_attempt_at": self.now.isoformat(), "created_at": self.now.isoformat(), "finished_at": None,
                "lease_id": None, "lease_until": None,
            })
            return key

        return self.store.atomic(save)

    def notice(self, key):
        record = self.store.get("notifications", key)
        for field in ("observed_at", "next_attempt_at", "lease_until", "finished_at"):
            if record[field] is not None:
                record[field] = datetime.fromisoformat(record[field])
        return record

    def claim(self, key, lease_id, lease_until):
        def update(txn):
            record = txn.get("notifications", key)
            record.update(lease_id=str(lease_id), lease_until=lease_until.isoformat())
            txn.put("notifications", key, record)

        self.store.atomic(update)

    def deliver(self):
        return self.delivery.deliver_batch(stopping=lambda: False)

    def test_outgoing_message_keeps_the_same_compact_layout_across_retries(self):
        self.now = datetime.fromisoformat("2026-12-13T00:21:18+08:00")
        observed_at = self.now - timedelta(seconds=1)
        TronSubscription.objects.filter(pk=self.subscription.pk).update(
            transfer_started_at=self.now - timedelta(minutes=1),
        )
        TronAddress.objects.filter(pk=self.address.pk).update(
            address=hex_to_address(SENDER_HEX), label="后台专用", status=TronAddress.Status.OK,
            balance_sun=112_247_122, usdt_balance_sun=637_054_290, last_checked_at=observed_at,
        )
        first = {**usdt_transfer(amount=100_000_000), "txID": "ab" * 32}
        block = FakeTransferBlockProvider(first, observed_at)
        block.block["transactions"].append({**usdt_transfer(), "txID": "cd" * 32})
        scan_blocks(block, store=self.store)
        self.transport.send_message.side_effect = [TimeoutError(), None, None]
        self.assertEqual(self.deliver()["retried"], 1)
        first_attempt, second = self.transport.send_message.call_args_list
        text = first_attempt.args[1]
        self.assertEqual(text, (
            "🔔账户变化 → [ USDT 支出 ]\n\n"
            f"📪转账地址：\n{hex_to_address(SENDER_HEX)}\n\n"
            f"📪收款地址：\n{hex_to_address(RECIPIENT_HEX)}\n\n"
            "💵交易金额：100.00 USDT\n\n"
            "⏰交易时间：2026-12-13 00:21:17"
        ))
        self.assertIn("💵交易金额：1.00 USDT", second.args[1])
        self.assertEqual(self.notice(1)["daily_totals"]["expense_sun"], 100_000_000)
        self.assertEqual(self.notice(2)["daily_totals"]["expense_sun"], 101_000_000)

        self.now += timedelta(days=1)
        TronSubscription.objects.filter(pk=self.subscription.pk).update(remark="新备注")
        TronAddress.objects.filter(pk=self.address.pk).update(status=TronAddress.Status.ERROR)
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.transport.send_message.call_args, first_attempt)

    def test_transfer_amount_pads_to_two_places_without_rounding_small_values(self):
        TronAddress.objects.filter(pk=self.address.pk).update(address=hex_to_address(RECIPIENT_HEX))
        TronSubscription.objects.filter(pk=self.subscription.pk).update(usdt_threshold_sun=1)
        amounts = [(1, "0.000001"), (10_000, "0.01"), (3_100_000, "3.10"), (3_123_400, "3.1234")]
        transactions = [
            {**usdt_transfer(amount=value), "txID": f"{index:064x}"}
            for index, (value, _) in enumerate(amounts, start=1)
        ]
        block = FakeTransferBlockProvider(transactions[0], self.now)
        block.block["transactions"].extend(transactions[1:])
        scan_blocks(block, store=self.store)
        self.assertEqual(self.deliver()["sent"], len(amounts))
        for (_, expected), message in zip(amounts, self.transport.send_message.call_args_list, strict=True):
            self.assertIn(f"💵交易金额：{expected} USDT\n", message.args[1])

    def test_self_transfer_with_nonstandard_id_has_no_link_or_signed_income(self):
        TronAddress.objects.filter(pk=self.address.pk).update(address=hex_to_address(SENDER_HEX))
        block = FakeTransferBlockProvider(native_transfer(SENDER_HEX, amount=1_000_001), self.now)
        scan_blocks(block, store=self.store)
        self.assertEqual(self.deliver()["sent"], 1)
        message = self.transport.send_message.call_args
        self.assertTrue(message.args[1].startswith("🔔账户变化 → [ TRX 自转账 ]\n"))
        self.assertIn("💵交易金额：1.000001 TRX", message.args[1])
        self.assertIn("交易哈希：native-transfer", message.args[1])
        self.assertEqual(self.notice(1)["daily_totals"], {"income_sun": 0, "expense_sun": 0})
        self.assertNotIn("reply_markup", message.kwargs)

    def test_missing_or_mismatched_transfer_data_falls_back_without_blocking_the_batch(self):
        TronSubscription.objects.filter(pk=self.subscription.pk).update(remark="最新备注")
        TronAddress.objects.filter(pk=self.address.pk).update(address=hex_to_address(SENDER_HEX))
        block = FakeTransferBlockProvider({**native_transfer(), "txID": "ab" * 32}, self.now)
        block.block["transactions"].extend(
            {**native_transfer(), "txID": f"{number:064x}"} for number in range(2, 5)
        )
        scan_blocks(block, store=self.store)

        def change(txn):
            txn.put("events", 1, {})
            txn.put("events", 2, {**txn.get("events", 2), "from_address": self.address.address})
            txn.put("notifications", 3, {**txn.get("notifications", 3), "daily_totals": {"income_sun": False}})

        self.store.atomic(change)
        self.assertEqual(self.deliver()["sent"], 4)
        calls = self.transport.send_message.call_args_list
        for index, sent in enumerate(calls[:3], start=1):
            self.assertEqual(sent.args[1], self.notice(index)["text"] + "\n地址备注：最新备注")
            self.assertEqual(sent.kwargs, {})
        self.assertIn("🔔账户变化 → [ TRX 支出 ]", calls[-1].args[1])

    def test_only_one_verified_profile_per_batch_and_no_repeat_after_success(self):
        first = self.enqueue()
        self.enqueue(kind=TronNotification.Kind.RESOURCE)

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.deliver()["sent"], 2)
        self.assertTrue(queries.captured_queries)
        self.assertTrue(all(query["sql"].startswith("SELECT") for query in queries.captured_queries))
        self.assertEqual(self.deliver()["sent"], 0)
        self.factory.assert_called_once_with(self.token)
        self.transport.get_me.assert_called_once_with()
        self.assertEqual(self.transport.send_message.call_count, 2)
        first_record = self.notice(first)
        self.transport.send_message.assert_called_with(self.user.telegram_id, first_record["text"])
        self.assertEqual(first_record["status"], TronNotification.Status.SENT)
        self.assertEqual(first_record["attempts"], 1)
        self.assertEqual(first_record["finished_at"], self.now)
        self.assertIsNone(first_record["lease_id"])

    def test_pending_notifications_use_the_latest_private_remark_without_changing_the_queue(self):
        first = self.enqueue()
        second = self.enqueue(kind=TronNotification.Kind.RESOURCE)
        other_user = TelegramUser.objects.create(telegram_id=42)
        other_subscription = TronSubscription.objects.create(
            bot=self.bot, telegram_bot_id=101, user=other_user, address=self.address,
            transfer_started_at=self.subscription.transfer_started_at,
        )
        other = self.enqueue(subscription=other_subscription)
        old_remark = "旧备注"
        current_remark = "新备注 _*<b>原样</b>*_"
        TronSubscription.objects.filter(pk=self.subscription.pk).update(remark=old_remark)

        def get_profile():
            TronSubscription.objects.filter(pk=self.subscription.pk).update(remark=current_remark)
            return TelegramBotIdentity(101, "Test bot", None)

        self.transport.get_me.side_effect = get_profile
        self.assertEqual(self.deliver()["sent"], 3)
        sent_messages = [sent.args for sent in self.transport.send_message.call_args_list]
        self.assertEqual(sent_messages.count((self.user.telegram_id, f"私聊监控提醒\n地址备注：{current_remark}")), 2)
        self.assertIn((other_user.telegram_id, "私聊监控提醒"), sent_messages)
        for pending in (first, second, other):
            self.assertEqual(self.notice(pending)["text"], "私聊监控提醒")

    def test_expired_claim_is_recoverable_and_nested_worker_cannot_send(self):
        notification = self.enqueue()
        old_lease = uuid4()
        self.claim(notification, old_lease, self.now + timedelta(seconds=1))
        self.assertEqual(self.deliver()["sent"], 0)
        self.transport.get_me.assert_not_called()

        self.now += timedelta(seconds=2)

        def get_profile():
            self.assertEqual(self.deliver()["sent"], 0)
            return TelegramBotIdentity(101, "Test bot", None)

        self.transport.get_me.side_effect = get_profile
        self.assertEqual(self.deliver()["sent"], 1)
        self.transport.send_message.assert_called_once()

    def test_lease_stolen_during_get_me_leaves_the_new_claim_intact(self):
        notification = self.enqueue()
        other_lease = uuid4()

        def get_profile():
            self.claim(notification, other_lease, self.now + timedelta(minutes=5))
            return TelegramBotIdentity(101, "Test bot", None)

        self.transport.get_me.side_effect = get_profile
        self.assertEqual(self.deliver()["skipped"], 1)
        self.transport.send_message.assert_not_called()
        self.assertEqual(self.notice(notification)["lease_id"], str(other_lease))

    def test_pause_keeps_pending_and_disabled_mode_is_cancelled(self):
        notification = self.enqueue()
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        self.assertEqual(self.deliver()["sent"], 0)
        self.transport.get_me.assert_not_called()
        self.assertEqual(self.notice(notification)["status"], TronNotification.Status.PENDING)

        TronSubscription.objects.filter(pk=self.subscription.pk).update(transfer_started_at=None)
        self.now += timedelta(seconds=2)
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.transport.get_me.assert_not_called()
        self.assertEqual(self.notice(notification)["status"], TronNotification.Status.CANCELLED)

    def test_pending_records_for_stopped_bot_do_not_block_active_bot(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        paused = [self.enqueue(source_id=number) for number in range(1, BATCH_SIZE + 1)]
        other = TelegramBot.objects.create(
            name="Alternate bot", enabled=True, telegram_id=202,
            token_ciphertext=encrypt_text("202:synthetic-active-token"),
        )
        active = TronSubscription.objects.create(
            bot=other, telegram_bot_id=202, user=self.user, address=self.address,
            transfer_started_at=self.now - timedelta(minutes=2),
        )
        due = self.enqueue(subscription=active)
        self.transport.get_me.return_value = TelegramBotIdentity(202, "Alternate bot", None)

        self.assertEqual(self.deliver()["deferred"], BATCH_SIZE)
        self.transport.send_message.assert_not_called()
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.notice(due)["status"], TronNotification.Status.SENT)
        self.assertEqual(self.notice(paused[0])["status"], TronNotification.Status.PENDING)

    def test_deleted_subscription_is_cancelled_from_redis_without_sending(self):
        notification = self.enqueue()
        self.subscription.delete()

        self.assertEqual(self.deliver()["cancelled"], 1)
        self.assertEqual(self.notice(notification)["status"], TronNotification.Status.CANCELLED)
        self.transport.get_me.assert_not_called()

    def test_admin_resume_cancels_both_kinds_of_pre_pause_notices(self):
        self.client.force_login(get_user_model().objects.create_superuser("notice-admin"))
        endpoint = f"/admin/botcore/tronaddress/{self.address.pk}/change/"
        self.enqueue()
        self.enqueue(kind=TronNotification.Kind.RESOURCE)
        fields = {"address": self.address.address, "status": "pending", "balance_sun": 0, "usdt_balance_sun": 0}
        self.assertEqual(self.client.post(endpoint, fields).status_code, 302)
        self.now += timedelta(seconds=3)
        self.assertEqual(self.client.post(endpoint, {**fields, "enabled": "on"}).status_code, 302)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.transfer_started_at, self.now)
        self.assertEqual(self.subscription.resource_started_at, self.now)
        self.assertEqual(self.deliver()["cancelled"], 2)
        self.transport.get_me.assert_not_called()

    def test_address_and_mode_start_cutoff_are_checked_again_after_profile_lookup(self):
        old_event = self.enqueue(observed_at=self.subscription.transfer_started_at)
        new_event = self.enqueue(source_id=2)

        def get_profile():
            TronAddress.objects.filter(pk=self.address.pk).update(enabled=False)
            return TelegramBotIdentity(101, "Test bot", None)

        self.transport.get_me.side_effect = get_profile
        self.assertEqual(self.deliver()["cancelled"], 2)
        self.transport.get_me.assert_called_once()
        self.transport.send_message.assert_not_called()
        for key in (old_event, new_event):
            self.assertEqual(self.notice(key)["status"], TronNotification.Status.CANCELLED)

    def test_current_token_is_rechecked_before_sending_and_new_identity_cancels(self):
        notification = self.enqueue()
        rotated_token = "202:synthetic-rotated-token"

        def get_profile():
            TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text(rotated_token))
            return TelegramBotIdentity(101, "Test bot", None)

        self.transport.get_me.side_effect = get_profile
        self.assertEqual(self.deliver()["deferred"], 1)
        self.assertEqual(self.notice(notification)["attempts"], 0)
        self.transport.get_me.side_effect = None
        self.transport.get_me.return_value = TelegramBotIdentity(202, "Other test bot", None)
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.factory.assert_called_with(rotated_token)
        self.transport.send_message.assert_not_called()

    def test_rate_limit_persists_per_bot_and_keeps_attempt_budget(self):
        first = self.enqueue()
        second = self.enqueue(source_id=2)
        self.transport.send_message.side_effect = TelegramRateLimited(75)
        self.assertEqual(self.deliver()["deferred"], 2)
        self.transport.send_message.assert_called_once()
        retry_at = self.now + timedelta(seconds=75)
        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.tron_notification_retry_at)
        self.assertEqual(self.store.get("notification_bot_retry", self.bot.pk)["retry_at"], retry_at.isoformat())
        self.assertEqual(self.notice(first)["next_attempt_at"], retry_at)
        self.assertEqual(self.notice(first)["attempts"], 0)

        self.transport.send_message.reset_mock(side_effect=True)
        self.delivery = TronNotificationDelivery(self.factory, store=self.store)
        self.now += timedelta(seconds=74)
        self.assertEqual(self.deliver()["sent"], 0)
        self.transport.send_message.assert_not_called()
        self.now = retry_at
        self.assertEqual(self.deliver()["sent"], 2)
        self.assertEqual(self.notice(second)["attempts"], 1)

    def test_identity_failure_from_replaced_token_leaves_queue_pending_without_reporting(self):
        notification = self.enqueue()
        emit = Mock()
        self.delivery = TronNotificationDelivery(self.factory, store=self.store, emit=emit)

        def get_profile():
            TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text("101:synthetic-rotated-token"))
            raise TelegramCredentialsRejected()

        self.transport.get_me.side_effect = get_profile
        self.assertEqual(self.deliver()["deferred"], 1)
        self.assertEqual(self.notice(notification)["attempts"], 0)
        self.assertIsNone(self.store.get("notification_bot_retry", self.bot.pk))
        self.transport.send_message.assert_not_called()
        emit.assert_not_called()

    def test_concurrent_identity_limits_keep_longest_deadline_in_either_order(self):
        for first_delay, last_delay in ((10, 300), (300, 10)):
            with self.subTest(first_delay=first_delay):
                self.store = MemoryTronStore()
                self.delivery = TronNotificationDelivery(self.factory, store=self.store)
                first, second = self.enqueue(), self.enqueue(source_id=2)

                def pending_lookup():
                    # 第二个投递器在第一个身份请求返回前完成自己的查询。
                    self.transport.get_me.side_effect = TelegramRateLimited(first_delay)
                    self.assertEqual(self.deliver()["deferred"], 1)
                    raise TelegramRateLimited(last_delay)

                self.transport.get_me.side_effect = pending_lookup
                self.deliver()
                end = self.now + timedelta(seconds=300)
                self.assertEqual(self.store.get("notification_bot_retry", self.bot.pk)["retry_at"], end.isoformat())
                self.transport.get_me.reset_mock(side_effect=True)
                for elapsed in (11, 288):
                    self.now += timedelta(seconds=elapsed)
                    self.assertEqual(self.deliver()["sent"], 0)
                    self.transport.get_me.assert_not_called()
                    for key in (first, second):
                        self.assertEqual(self.notice(key)["attempts"], 0)
                        self.assertIsNone(self.notice(key)["lease_id"])
                self.now = end
                self.assertEqual(self.deliver()["sent"], 2)

    def test_repeated_terminal_identity_failures_have_one_diagnostic_per_bot(self):
        self.enqueue()
        self.enqueue(source_id=2)
        emit = Mock()
        self.delivery = TronNotificationDelivery(self.factory, store=self.store, emit=emit)
        self.transport.get_me.side_effect = HTTPError("https://api.example.test/", 403, "private detail", None, None)

        self.assertEqual(self.deliver()["failed"], 2)
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[:2], ("ERROR", "tron.delivery_identity_failed"))
        self.assertEqual(emit.call_args.kwargs["http_status"], 403)

    def test_rejected_credentials_keep_queue_pending_until_rechecked(self):
        first = self.enqueue()
        second = self.enqueue(source_id=2)
        self.transport.get_me.side_effect = HTTPError(
            "https://api.example.test/old-token", 401, "private response", None, None,
        )
        self.assertEqual(self.deliver()["deferred"], 2)
        self.transport.get_me.assert_called_once()
        self.transport.send_message.assert_not_called()
        first_record = self.notice(first)
        self.assertEqual(first_record["status"], TronNotification.Status.PENDING)
        self.assertEqual(first_record["attempts"], 0)
        self.assertEqual(first_record["next_attempt_at"], self.now + timedelta(seconds=300))

        renewed_token = "101:synthetic-renewed-token"
        TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text(renewed_token))
        self.transport.get_me.side_effect = None
        self.now += timedelta(seconds=300)
        self.transport.send_message.side_effect = TelegramCredentialsRejected()
        self.assertEqual(self.deliver()["deferred"], 2)
        self.factory.assert_called_with(renewed_token)
        self.assertEqual(self.notice(first)["attempts"], 0)

        self.now += timedelta(seconds=300)
        self.transport.send_message.side_effect = None
        self.assertEqual(self.deliver()["sent"], 2)
        self.assertEqual(self.notice(second)["attempts"], 1)

    def test_unknown_outcomes_retry_four_times_and_terminal_rejections_do_not_retry(self):
        notification = self.enqueue()
        self.transport.send_message.side_effect = TimeoutError("private request detail")
        for attempt, delay in enumerate((30, 60, 120, 240), start=1):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.deliver()["retried"], 1)
                record = self.notice(notification)
                self.assertEqual(record["attempts"], attempt)
                self.assertEqual(record["next_attempt_at"], self.now + timedelta(seconds=delay))
                self.assertEqual(self.deliver()["retried"], 0)
                self.now = record["next_attempt_at"]

        self.assertEqual(self.deliver()["failed"], 1)
        record = self.notice(notification)
        self.assertEqual(record["attempts"], 5)
        self.assertEqual(record["status"], TronNotification.Status.FAILED)

        for code in (400, 403):
            with self.subTest(code=code):
                rejection = self.enqueue(source_id=code)
                self.transport.send_message.side_effect = TelegramReplyRejected(code)
                self.assertEqual(self.deliver()["failed"], 1)
                record = self.notice(rejection)
                self.assertEqual(record["attempts"], 1)
                self.assertEqual(record["status"], TronNotification.Status.FAILED)

    def test_network_closed_before_identity_or_send_preserves_retry_budget_and_lease(self):
        key = self.enqueue()
        before = self.notice(key)
        self.transport.get_me.side_effect = TelegramNetworkDisabled()
        self.assertEqual(self.deliver()["skipped"], 1)
        self.transport.send_message.assert_not_called()
        self.assertEqual(self.notice(key), before)
        self.transport.get_me.side_effect = None
        self.transport.send_message.side_effect = TelegramNetworkDisabled()
        self.assertEqual(self.deliver()["skipped"], 1)
        self.assertEqual(self.notice(key), before)
        self.assertFalse(self.store.records("notification_bot_retry"))
        self.transport.send_message.side_effect = None
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.notice(key)["attempts"], 1)

    def test_network_closed_does_not_return_a_different_workers_reserved_attempt(self):
        key = self.enqueue()
        other = uuid4()

        def taken(*args, **kwargs):
            self.claim(key, other, self.now + timedelta(minutes=2))
            raise TelegramNetworkDisabled()

        self.transport.send_message.side_effect = taken
        self.assertEqual(self.deliver()["skipped"], 1)
        self.assertEqual(self.notice(key)["attempts"], 1)
        self.assertEqual(self.notice(key)["lease_id"], str(other))

    def test_database_permission_overrides_environment_and_stops_before_send(self):
        key = self.enqueue()
        before = self.notice(key)
        switch = ModuleSwitch.objects.create(key="telegram", enabled=True)

        def pause():
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = pause
        with (
            patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="0"),
            patch("botcore.bot.tron_notification_delivery.get_tron_store", return_value=self.store),
            patch("botcore.bot.tron_notification_delivery.TelegramBotAPITransport", return_value=self.transport),
        ):
            call_command("deliver_tron_notifications", "--once", stdout=StringIO())
            self.transport.send_message.assert_not_called()
            self.assertEqual(self.notice(key), before)
            warnings = StringIO()
            with patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1"):
                call_command("deliver_tron_notifications", "--once", stdout=StringIO(), stderr=warnings)
            self.assertIn("模块管理", warnings.getvalue())
            self.transport.send_message.assert_not_called()
            self.assertEqual(self.notice(key), before)
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
            self.transport.get_me.side_effect = None
            call_command("deliver_tron_notifications", "--once", stdout=StringIO())
        self.transport.send_message.assert_called_once()
        self.assertFalse(NetworkHeartbeat.objects.filter(pk="deliver_tron_notifications").exists())

    def test_command_network_gate_closes_before_constructing_worker(self):
        with (
            patch("botcore.management.commands.deliver_tron_notifications._pause_reason", return_value="module_disabled"),
            patch("botcore.management.commands.deliver_tron_notifications.TronNotificationDelivery") as delivery,
        ):
            call_command("deliver_tron_notifications", "--once", stdout=StringIO())
        delivery.assert_not_called()

    def test_once_prints_each_recipient_and_event_before_the_batch_summary(self):
        TelegramUser.objects.filter(pk=self.user.pk).update(username="other_profile")
        TelegramBotUser.objects.create(
            bot=self.bot, user=self.user, first_name="测试\n用户", last_name="甲", username="demo_user",
        )
        TronAddress.objects.filter(pk=self.address.pk).update(address=hex_to_address(RECIPIENT_HEX))
        scan_blocks(FakeTransferBlockProvider(usdt_transfer(), self.now), store=self.store)
        other = TronSubscription.objects.create(
            bot=self.bot, telegram_bot_id=101, address=self.address,
            user=TelegramUser.objects.create(telegram_id=483572998), resource_started_at=self.now - timedelta(minutes=5),
        )
        self.enqueue(kind=TronNotification.Kind.RESOURCE, subscription=other)
        output, errors = StringIO(), StringIO()
        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": ""}),
            patch("botcore.bot.tron_notification_delivery.get_tron_store", return_value=self.store),
            patch("botcore.bot.tron_notification_delivery.TelegramBotAPITransport", return_value=self.transport),
        ):
            call_command("deliver_tron_notifications", "--once", stdout=output, stderr=errors)

        self.assertEqual(errors.getvalue(), "")
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertIn("TRON 通知已发送。", lines[1])
        self.assertIn('通知人="「测试 用户 甲」（@demo_user）"', lines[1])
        self.assertIn('事件="USDT 收入"', lines[1])
        self.assertIn(f"机器人编号={self.bot.pk} 通知编号=1", lines[1])
        self.assertIn(f'通知人="本地用户 #{other.user_id}"', lines[2])
        self.assertIn('事件="资源提醒"', lines[2])
        self.assertIn("本批 TRON 通知投递已结束。", lines[3])
        self.assertIn("已发送=2", lines[3])
        for private in ("other_profile", self.token, "私聊监控提醒", hex_to_address(RECIPIENT_HEX),
                        str(self.user.telegram_id), str(other.user.telegram_id)):
            self.assertNotIn(private, output.getvalue())

    def test_success_log_follows_commit_and_never_parses_legacy_body(self):
        notification = self.enqueue()
        token_like = "123456789:" + "a" * 32
        TelegramUser.objects.filter(pk=self.user.pk).update(
            first_name=f"甲\n{token_like}", username="invalid\nname",
        )
        output = StringIO()
        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"}),
            patch("botcore.bot.tron_notification_delivery.get_tron_store", return_value=self.store),
            patch("botcore.bot.tron_notification_delivery.TelegramBotAPITransport", return_value=self.transport),
        ):
            for _ in range(2):
                call_command("deliver_tron_notifications", "--once", stdout=output, stderr=StringIO())
        sent, = [line for line in output.getvalue().splitlines() if "tron.delivery_sent " in line]
        self.assertIn(f"notification_id={notification}", sent)
        self.assertIn('recipient="「甲 [已隐藏]」"', sent)
        self.assertIn('notice_event="转账提醒"', sent)
        for private in (token_like, "invalid", self.notice(notification)["text"], str(self.user.telegram_id)):
            self.assertNotIn(private, output.getvalue())

    def test_lost_lease_after_send_does_not_log_success(self):
        key = self.enqueue()
        emit = Mock()
        self.delivery = TronNotificationDelivery(self.factory, store=self.store, emit=emit)
        self.transport.send_message.side_effect = lambda *a, **kw: self.claim(key, uuid4(), self.now + timedelta(minutes=1))
        self.assertEqual(self.deliver()["skipped"], 1)
        emit.assert_not_called()

    def test_once_logs_sanitized_identity_failure_and_persists_deferral(self):
        notification = self.enqueue()
        output = StringIO()
        errors = StringIO()
        self.transport.get_me.side_effect = HTTPError(
            f"https://api.example.test/bot{self.token}/getMe", 401, "private response", None, None,
        )
        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"}),
            patch("botcore.bot.tron_notification_delivery.get_tron_store", return_value=self.store),
            patch("botcore.bot.tron_notification_delivery.TelegramBotAPITransport", return_value=self.transport),
        ):
            call_command("deliver_tron_notifications", "--once", stdout=output, stderr=errors)

        self.assertIn("tron.delivery_identity_failed", errors.getvalue())
        self.assertIn("http_status=401", errors.getvalue())
        self.assertIn("outcome=deferred", errors.getvalue())
        self.assertIn(f"notification_id={notification}", errors.getvalue())
        record = self.notice(notification)
        self.assertEqual(record["status"], TronNotification.Status.PENDING)
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(record["next_attempt_at"], self.now + timedelta(seconds=300))
        self.transport.send_message.assert_not_called()
        for value in (self.token, "https://api.example.test/", "private response", str(self.user.telegram_id), record["text"]):
            self.assertNotIn(value, output.getvalue() + errors.getvalue())

    def test_once_logs_batch_counts_and_sanitized_send_failure(self):
        notification = self.enqueue()
        remark = "仅投递给订阅者的测试备注"
        TronSubscription.objects.filter(pk=self.subscription.pk).update(remark=remark)
        output = StringIO()
        errors = StringIO()
        self.transport.send_message.side_effect = HTTPError(
            f"https://api.example.test/bot{self.token}", 502, "private response", None, None,
        )
        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}),
            patch("botcore.bot.tron_notification_delivery.get_tron_store", return_value=self.store),
            patch("botcore.bot.tron_notification_delivery.TelegramBotAPITransport", return_value=self.transport),
        ):
            call_command("deliver_tron_notifications", "--once", stdout=output, stderr=errors)
        self.assertIn("信息 [Telegram] 本批 TRON 通知投递已结束。", output.getvalue())
        self.assertIn("已安排重试=1", output.getvalue())
        self.assertIn("警告 [Telegram] Telegram 通知发送失败。", errors.getvalue())
        self.assertIn(f'通知人="本地用户 #{self.user.pk}"', errors.getvalue())
        self.assertIn('事件="转账提醒"', errors.getvalue())
        self.assertNotIn("TRON 通知已发送。", output.getvalue())
        self.assertIn(f"通知编号={notification}", errors.getvalue())
        self.assertIn("结果=安排重试", errors.getvalue())
        self.assertIn("HTTP 状态码=502", errors.getvalue())
        for value in (
            self.token, str(self.user.telegram_id), "private response", "https://api.example.test/",
            self.notice(notification)["text"], remark,
        ):
            self.assertNotIn(value, output.getvalue() + errors.getvalue())

    def test_send_logs_throttle_retry_warnings_and_record_each_terminal_rejection(self):
        self.enqueue()
        self.enqueue(source_id=2)
        emit = Mock()
        self.delivery = TronNotificationDelivery(self.factory, store=self.store, emit=emit)
        self.transport.send_message.side_effect = TimeoutError("private response")
        self.assertEqual(self.deliver()["retried"], 2)
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[:2], ("WARNING", "tron.delivery_send_failed"))
        self.assertEqual(emit.call_args.kwargs["error_type"], "TimeoutError")

        emit.reset_mock()
        self.now += timedelta(seconds=30)
        self.transport.send_message.side_effect = TelegramReplyRejected(403)
        self.assertEqual(self.deliver()["failed"], 2)
        self.assertEqual(emit.call_count, 2)
        for event in emit.call_args_list:
            self.assertEqual(event.args[:2], ("ERROR", "tron.delivery_send_failed"))
            self.assertEqual(event.kwargs["http_status"], 403)
            self.assertEqual(event.kwargs["outcome"], "failed")

    def test_once_reports_unavailable_redis_without_revealing_connection_details(self):
        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}),
            patch("botcore.bot.tron_notification_delivery.get_tron_store",
                  side_effect=TronRedisUnavailable("synthetic connection details")),
            self.assertRaisesMessage(CommandError, "TRON 通知队列暂不可用") as error,
        ):
            call_command("deliver_tron_notifications", "--once", stdout=StringIO())

        self.assertNotIn("synthetic connection details", str(error.exception))

    def test_once_preserves_fixed_redis_diagnostics(self):
        for diagnostic in (
            TronRedisDiagnostic.CONNECTION_UNAVAILABLE, TronRedisDiagnostic.ACCESS_DENIED,
            TronRedisDiagnostic.UNINITIALIZED,
        ):
            with (
                self.subTest(diagnostic=diagnostic),
                patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}),
                patch("botcore.bot.tron_notification_delivery.get_tron_store",
                      side_effect=TronRedisUnavailable(diagnostic)),
                self.assertRaisesMessage(CommandError, diagnostic.value),
            ):
                call_command("deliver_tron_notifications", "--once", stdout=StringIO())

    def test_release_during_redis_outage_preserves_unconfirmed_commit(self):
        self.enqueue()
        unconfirmed = TronRedisUnavailable(TronRedisDiagnostic.UNCONFIRMED)
        offline = TronRedisUnavailable(TronRedisDiagnostic.CONNECTION_UNAVAILABLE)
        with (
            patch.object(self.store, "atomic", side_effect=[True, offline]) as atomic,
            patch.object(self.delivery, "_deliver", side_effect=unconfirmed),
            self.assertRaises(TronRedisUnavailable) as raised,
        ):
            self.deliver()
        self.assertIs(raised.exception, unconfirmed)
        self.assertEqual(atomic.call_count, 2)


@patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
class TelegramDeliveryTransportTests(TestCase):
    def test_http_429_uses_bounded_response_and_does_not_retain_the_url(self):
        transport = TelegramBotAPITransport("synthetic-private-token", send_timeout=10)
        response = HTTPError(
            transport.base_url, 429, "private response", None,
            BytesIO(b'{"ok": false, "parameters": {"retry_after": 67}, "description": "private body"}'),
        )
        with patch("botcore.bot.transport.urllib.request.urlopen", side_effect=response) as opener:
            with self.assertRaises(TelegramRateLimited) as raised:
                transport.send_message(42, "Private content")
        self.assertEqual(raised.exception.retry_after, 67)
        self.assertEqual(raised.exception.code, 429)
        self.assertEqual(raised.exception.geturl(), "")
        self.assertNotIn("private", str(raised.exception))
        self.assertEqual(opener.call_args.kwargs["timeout"], 10)

    def test_api_429_accepts_only_positive_safe_retry_intervals(self):
        transport = TelegramBotAPITransport("synthetic-private-token")
        for value in (None, True, "60", 0, -1):
            with (
                self.subTest(value=value),
                patch(
                    "botcore.bot.transport.urllib.request.urlopen",
                    return_value=BytesIO(json.dumps({
                        "ok": False, "error_code": 429, "parameters": {"retry_after": value},
                    }).encode()),
                ),
                self.assertRaises(TelegramRateLimited) as raised,
            ):
                transport.get_me()
            self.assertEqual(raised.exception.retry_after, 30)

    def test_api_401_exposes_only_the_sanitized_credential_failure(self):
        transport = TelegramBotAPITransport("synthetic-private-token")
        response = BytesIO(b'{"ok": false, "error_code": 401, "description": "private error"}')
        with (
            patch("botcore.bot.transport.urllib.request.urlopen", return_value=response),
            self.assertRaisesMessage(TelegramCredentialsRejected, "Telegram API request failed: getMe") as raised,
        ):
            transport.get_me()
        self.assertNotIn("private", str(raised.exception))
