from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase
from django.utils import timezone

from botcore.bot.recharge_delivery import deliver_recharge_batch
from botcore.bot.transport import TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected
from botcore.commerce.recharge_notifications import ShopRechargeNotification, enqueue_recharge_notification
from botcore.commerce.recharges import ShopRechargeRequest
from botcore.crypto import encrypt_text
from botcore.models import ShopAccount, TelegramBot, TelegramUser
from botcore.modules import set_module


Status = ShopRechargeNotification.Status


class RechargeDeliveryTests(TestCase):
    def setUp(self):
        self.now = timezone.now() + timedelta(seconds=10)
        self.enterContext(patch("botcore.bot.recharge_delivery.timezone.now", side_effect=lambda: self.now))
        self.bot = TelegramBot.objects.create(
            name="充值通知测试", enabled=True, telegram_id=101, token_ciphertext=encrypt_text("101:synthetic"),
        )
        self.account = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=101, user=TelegramUser.objects.create(telegram_id=9876542301),
        )
        self.order = self.credited_order()
        self.factory = self.enterContext(patch("botcore.bot.recharge_delivery.TelegramBotAPITransport"))
        self.transport = self.factory.return_value
        self.transport.get_me.return_value = TelegramBotIdentity(101, "充值通知测试", None)
        self.transport.send_message_with_id.return_value = 42

    def credited_order(self, serial=1):
        return ShopRechargeRequest.objects.create(
            account=self.account, receiving_address="T" + "1" * 33, tx_id=f"{serial:064x}", currency="USDT",
            status="credited", requested_amount_sun=5_000_000, expected_amount_sun=5_000_000 + serial,
            amount_sun=5_000_000 + serial, expires_at=self.now + timedelta(minutes=30),
            block_number=37, block_timestamp=self.now, redis_event_index=0, credited_at=self.now,
        )

    def batch(self):
        return deliver_recharge_batch(stopping=lambda: False)

    def test_outbox_follows_ledger_transaction_and_excludes_uncredited_claims(self):
        with self.assertRaisesRegex(RuntimeError, "回滚"), transaction.atomic():
            enqueue_recharge_notification(self.order, balance_sun=7_000_010)
            raise RuntimeError("回滚")
        self.assertFalse(ShopRechargeNotification.objects.exists())
        self.order.status = "pending"
        with self.assertRaises(ValueError):
            enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        self.assertFalse(ShopRechargeNotification.objects.exists())

    def test_duplicate_credit_keeps_first_balance_and_private_recipient_even_after_later_debit(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        self.assertEqual(self.batch()["sent"], 1)
        self.assertEqual(enqueue_recharge_notification(self.order, balance_sun=0), notice)
        self.assertEqual(self.batch()["sent"], 0)
        self.transport.send_message_with_id.assert_called_once()
        recipient, text, markup = self.transport.send_message_with_id.call_args.args
        self.assertEqual(recipient, self.account.user.telegram_id)
        for field in ("充值到账", self.order.order_number, "到账金额：+5.000001 USDT", "入账后余额：7.00001 USDT"):
            self.assertIn(field, text)
        self.assertIn(f"{timezone.localtime(self.order.credited_at):%Y-%m-%d %H:%M:%S}", text)
        self.assertTrue(markup["inline_keyboard"][0][0]["url"].endswith(f"/transaction/{self.order.tx_id}"))
        notice.refresh_from_db()
        self.assertEqual(
            (notice.status, notice.sent_at, notice.attempts, notice.lease_id), (Status.SENT, self.now, 1, None),
        )

    def test_timeouts_and_private_rejection_retry_without_error_payload_or_ledger_change(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        self.transport.send_message_with_id.side_effect = [
            TimeoutError("sensitive"), TelegramReplyRejected(403), 51,
        ]
        for delay in (30, 3600):
            self.assertEqual(self.batch()["retried"], 1)
            notice.refresh_from_db()
            self.assertEqual((notice.status, notice.lease_id), (Status.PENDING, None))
            self.assertTrue(notice.last_error)
            self.assertNotIn("sensitive", notice.last_error)
            self.assertEqual(notice.next_attempt_at, self.now + timedelta(seconds=delay))
            self.assertFalse(any(self.batch().values()))
            self.now = notice.next_attempt_at
        self.assertEqual(self.batch()["sent"], 1)
        notice.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual((notice.last_error, notice.attempts, self.order.status), ("", 3, "credited"))
        self.assertEqual(len(set(str(call) for call in self.transport.send_message_with_id.call_args_list)), 1)

    def test_telegram_rate_limit_is_shared_with_private_tasks_and_expires(self):
        enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        enqueue_recharge_notification(self.credited_order(2), balance_sun=12_000_012)
        self.transport.get_me.side_effect = [TelegramRateLimited(43), self.transport.get_me.return_value]
        self.assertEqual(self.batch(), {"sent": 0, "skipped": 1, "retried": 1})
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.private_support_retry_at, self.now + timedelta(seconds=43))
        self.assertFalse(any(self.batch().values()))
        self.now += timedelta(seconds=43)
        self.assertEqual(self.batch()["sent"], 2)
        self.assertEqual(self.transport.get_me.call_count, 2)

    def test_stop_disabled_bot_and_changed_identity_keep_pending_notice_for_original_bot(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        self.assertFalse(any(deliver_recharge_batch(stopping=lambda: True).values()))
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        self.assertFalse(any(self.batch().values()))
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=True, telegram_id=202)
        self.assertFalse(any(self.batch().values()))
        self.factory.assert_not_called()
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=101, token_ciphertext=encrypt_text("202:other"))
        self.assertEqual(self.batch()["retried"], 1)
        self.factory.assert_not_called()
        TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text("101:rotated"))
        self.now += timedelta(minutes=5)
        self.transport.get_me.return_value = TelegramBotIdentity(202, "其他", None)
        self.assertEqual(self.batch()["retried"], 1)
        self.transport.send_message_with_id.assert_not_called()
        notice.refresh_from_db()
        self.assertEqual(notice.status, Status.PENDING)
        self.now = notice.next_attempt_at
        self.transport.get_me.return_value = TelegramBotIdentity(101, "原机器人", None)
        self.assertEqual(self.batch()["sent"], 1)

    def test_telegram_shutdown_before_send_returns_lease_without_burning_an_attempt(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        self.transport.send_message_with_id.side_effect = [TelegramNetworkDisabled(), 51]
        self.assertEqual(self.batch()["skipped"], 1)
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.attempts, notice.lease_id, notice.last_error), (Status.PENDING, 0, None, ""))
        self.assertEqual(self.batch()["sent"], 1)
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.attempts), (Status.SENT, 1))

    def test_reservation_checks_rotation_in_same_mysql_update(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        rotated = False

        def rotate(execute, sql, params, many, context):
            nonlocal rotated
            if not rotated and self.transport.get_me.called and sql.startswith("UPDATE"):
                rotated = True
                TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text("101:rotated"))
            return execute(sql, params, many, context)

        with patch.object(connection.features, "update_can_self_select", False), connection.execute_wrapper(rotate):
            self.assertEqual(self.batch()["skipped"], 1)
        self.assertTrue(rotated)
        self.transport.send_message_with_id.assert_not_called()
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.lease_id), (Status.PENDING, None))
        self.assertEqual(self.batch()["sent"], 1)
        self.factory.assert_called_with("101:rotated", send_timeout=10)

    def test_concurrent_delivery_and_expired_lease(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        ShopRechargeNotification.objects.filter(pk=notice.pk).update(
            status=Status.SENDING, lease_id=uuid4(), next_attempt_at=self.now + timedelta(seconds=30),
        )
        self.assertFalse(any(self.batch().values()))
        self.now += timedelta(seconds=30)

        def concurrent(*args):
            self.assertFalse(any(self.batch().values()))
            return 42

        self.transport.send_message_with_id.side_effect = concurrent
        self.assertEqual(self.batch()["sent"], 1)
        self.transport.send_message_with_id.assert_called_once()

    def test_worker_losing_lease_during_identity_check_cannot_send_or_reset_successor(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)

        def takeover():
            self.now += timedelta(seconds=91)
            self.transport.get_me.side_effect = None
            self.assertEqual(self.batch()["sent"], 1)
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = takeover
        self.assertEqual(self.batch()["skipped"], 1)
        self.transport.send_message_with_id.assert_called_once()
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.attempts, notice.lease_id), (Status.SENT, 2, None))

    def test_failure_isolated_between_customers_and_bots_in_same_batch(self):
        first = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        other = TelegramBot.objects.create(
            name="第二个机器人", enabled=True, telegram_id=202, token_ciphertext=encrypt_text("202:other"),
        )
        self.account = ShopAccount.objects.create(
            bot=other, telegram_bot_id=202, user=TelegramUser.objects.create(telegram_id=9876542302),
        )
        second = enqueue_recharge_notification(self.credited_order(2), balance_sun=5_000_002)
        self.transport.get_me.side_effect = [TelegramRateLimited(60), TelegramBotIdentity(202, "第二个机器人", None)]
        self.assertEqual(self.batch(), {"sent": 1, "skipped": 0, "retried": 1})
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), (Status.PENDING, Status.SENT))
        self.transport.send_message_with_id.assert_called_once()
        self.assertEqual(self.transport.send_message_with_id.call_args.args[0], self.account.user.telegram_id)

    def test_command_preserves_pending_notice_during_telegram_pause_and_sanitizes_report(self):
        notice = enqueue_recharge_notification(self.order, balance_sun=7_000_010)
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        errors = StringIO()
        call_command("process_private_messages", "--once", stdout=StringIO(), stderr=errors)
        self.assertIn("模块管理", errors.getvalue())
        self.factory.assert_not_called()
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.attempts, notice.lease_id), (Status.PENDING, 0, None))

        self.assertTrue(set_module("telegram", enabled=True, version=1))
        output = StringIO()
        with patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="0", ENABLE_TRON_NETWORK="0"):
            call_command("process_private_messages", "--once", stdout=output)
        self.assertIn("队列=充值到账", output.getvalue())
        self.assertIn("已发送=1", output.getvalue())
        for private in (self.order.order_number, self.order.tx_id, str(self.account.user.telegram_id), "synthetic"):
            self.assertNotIn(private, output.getvalue())
        self.transport.send_message_with_id.assert_called_once()
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.attempts, notice.lease_id), (Status.SENT, 1, None))
