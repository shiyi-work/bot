"""从发单到私聊通知，使用内存 Redis 和假节点复现延迟、断网、并发及重放。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import timedelta
from io import StringIO
from threading import Barrier, Event
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from botcore.bot.recharge_delivery import deliver_recharge_batch
from botcore.bot.transport import TelegramBotIdentity
from botcore.commerce import auto_recharge
from botcore.commerce.auto_recharge import create_recharge_order, credit_confirmed_recharge, expire_recharge_orders
from botcore.commerce.chain_receipts import (
    begin_recharge_check, due_recharge_checks, queue_solid_recharge_check, retry_recharge_check,
)
from botcore.commerce.models import ShopAccount, ShopLedgerEntry
from botcore.commerce.recharge_checks import process_recharge_checks
from botcore.commerce.recharge_notifications import ShopRechargeNotification, enqueue_recharge_notification
from botcore.commerce.recharges import (
    RechargeError, ShopReceivingAddress, ShopRechargeRequest, confirm_recharge, reject_recharge,
)
from botcore.commerce.services import ShopOwner, format_sun, shop_summary
from botcore.crypto import encrypt_text
from botcore.models import NetworkSwitch, TelegramBot, TelegramUser, TronTransferEvent
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tests.test_confirmed_receipts import TRANSFER
from botcore.tests.test_tron_notification_events import (
    MAINNET_USDT_HEX, RECIPIENT_HEX, SENDER_HEX, FakeTransferBlockProvider, native_transfer, usdt_transfer,
)
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.confirmed_receipts import ConfirmedReceipt
from botcore.tron.redis_store import TronRedisUnavailable
from botcore.tron.scan_cursor import load_scan_cursor
from botcore.tron.scanner import scan_blocks

TX_ID = "a4" * 32


class RechargeFixture:
    def setUp(self):
        self.ready = self.enterContext(simulate_recharge_worker())
        self.bot = TelegramBot.objects.create(
            name="独立商城", enabled=True, telegram_id=101, token_ciphertext=encrypt_text("101:synthetic"),
        )
        self.owners = [
            ShopOwner(self.bot.pk, 101, TelegramUser.objects.create(telegram_id=user).telegram_id)
            for user in (201, 202)
        ]
        self.address = hex_to_address(RECIPIENT_HEX)
        self.receiving = ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=101, address=self.address)

    def create(self, currency="TRX", amount="18.25", owner=0):
        return create_recharge_order(
            self.owners[owner], currency=currency, amount_text=amount, expected_address=self.address,
        )

    def receipt(self, order):
        return ConfirmedReceipt(
            TX_ID, 0, 100, order.created_at + timedelta(minutes=1), "TRX", "",
            hex_to_address(SENDER_HEX), self.address, order.expected_amount_sun,
        )


class AutomaticOrderTests(RechargeFixture, TestCase):
    def test_unavailable_verification_stops_order_before_creating_wallet_or_reserving_amount(self):
        self.ready.return_value = False
        with self.assertRaisesMessage(RechargeError, "请勿转账"):
            self.create()
        self.ready.assert_called_once_with(lock=True)
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.ready.return_value = True
        order = self.create()
        self.ready.return_value = False
        # 暂停新单不妨碍已经核验完的旧订单提交并去重。
        self.assertEqual(credit_confirmed_recharge(self.receipt(order)).pk, order.pk)
        self.assertIsNone(credit_confirmed_recharge(self.receipt(order)))
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)

    def test_unique_exact_amount_never_recycled_for_later_users(self):
        now = timezone.now()
        with patch("botcore.commerce.auto_recharge.secrets.choice", side_effect=lambda amounts: amounts[0]):
            with patch("django.utils.timezone.now", return_value=now - timedelta(hours=1)):
                expired = self.create()
            self.assertEqual(expire_recharge_orders(), 1)
            self.assertEqual(expire_recharge_orders(), 0)
            current = self.create(owner=1)
            another = self.create()
            self.assertEqual(current.requested_amount_sun, 18_250_000)
            self.assertEqual([item.expected_amount_sun for item in (expired, current, another)], [
                18_250_100, 18_250_200, 18_250_300,
            ])
            self.assertEqual(len({item.order_number for item in (expired, current, another)}), 3)
            self.assertTrue(current.order_number.startswith("RC"))
            self.assertEqual(self.create("USDT").expected_amount_sun, expired.expected_amount_sun)
            with self.assertRaises(IntegrityError), transaction.atomic():
                ShopRechargeRequest.objects.filter(pk=current.pk).update(expected_amount_sun=expired.expected_amount_sun)
        self.assertEqual(shop_summary(self.owners[1]).trx_balance_sun, 0)

    def test_no_floats_rounding_or_invalid_owner(self):
        for amount in ("0", "0.00", "0.001", "-1", "1.000", "1e3", "1.", "+1", "NaN", "9223372036855", 1, True):
            with self.subTest(amount=amount), self.assertRaises(RechargeError):
                self.create(amount=amount)
        with self.assertRaises(RechargeError):
            self.create("TRC10")
        self.receiving.address = hex_to_address(SENDER_HEX)
        self.receiving.save()
        with self.assertRaisesRegex(RechargeError, "变更"):
            self.create()
        self.receiving.enabled = False
        self.receiving.save()
        with self.assertRaisesRegex(RechargeError, "暂未开放"):
            self.create()
        self.assertFalse(ShopAccount.objects.exists())

    def test_pending_limit_and_no_staff_override(self):
        admin = get_user_model().objects.create_superuser(username="reviewer")
        for _ in range(10):
            order = self.create()
        with self.assertRaisesRegex(RechargeError, "上限"):
            self.create()
        with self.assertRaisesRegex(RechargeError, "不能人工"):
            confirm_recharge(order.pk, event_index=0, reviewed_by=admin, verified=True)
        with self.assertRaisesRegex(RechargeError, "不能人工"):
            reject_recharge(order.pk, reviewed_by=admin)
        self.client.force_login(admin)
        response = self.client.post(f"/admin/botcore/shoprechargerequest/{order.pk}/review/", {"decision": "reject"})
        self.assertEqual(response.status_code, 404)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_late_confirmation_uses_block_time_not_scan_or_approval_time(self):
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=2)):
            order = self.create()
        self.assertEqual(expire_recharge_orders(), 1)
        event = self.receipt(order)
        for change in (
            {"block_timestamp": order.created_at - timedelta(microseconds=1)},
            {"block_timestamp": order.expires_at}, {"to_address": hex_to_address("23" * 20)},
            {"amount_sun": order.requested_amount_sun}, {"amount_sun": order.expected_amount_sun - 1},
            {"from_address": self.address}, {"currency": "USDT"}, {"contract_address": self.address},
        ):
            self.assertIsNone(credit_confirmed_recharge(replace(event, **change)))
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.receiving.delete()
        self.bot.telegram_id = 501
        self.bot.save()
        self.assertEqual(credit_confirmed_recharge(event).pk, order.pk)
        self.assertIsNone(credit_confirmed_recharge(event))
        self.assertIsNone(credit_confirmed_recharge(replace(event, tx_id="f0" * 32)))
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, order.expected_amount_sun)
        self.assertEqual(ShopRechargeNotification.objects.get().recharge_id, order.pk)
        self.assertEqual(shop_summary(self.owners[0]).trx_balance_sun, order.expected_amount_sun)
        self.assertEqual(shop_summary(ShopOwner(self.bot.pk, 501, 201)).trx_balance_sun, 0)

    @override_settings(TRON_REDIS_URL="")
    def test_historical_review_cannot_claim_in_window_transfer_but_keeps_older_payment(self):
        reviewer = get_user_model().objects.create_superuser(username="legacy")
        order = self.create()
        old = ShopRechargeRequest.objects.create(account=order.account, receiving_address=self.address, tx_id=TX_ID)
        event = TronTransferEvent.objects.create(
            tx_id=TX_ID, event_index=0, block_number=80, currency="TRX", block_timestamp=order.created_at,
            from_address=hex_to_address(SENDER_HEX), to_address=self.address, amount_sun=order.expected_amount_sun,
        )
        with self.assertRaisesRegex(RechargeError, "自动充值"):
            confirm_recharge(old.pk, reviewed_by=reviewer, event_index=0, verified=True)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        event.block_timestamp = order.created_at - timedelta(days=1)
        event.save()
        self.assertEqual(confirm_recharge(old.pk, reviewed_by=reviewer, event_index=0, verified=True).status, "credited")
        self.assertFalse(ShopRechargeNotification.objects.exists())


class AutomaticScanTests(RechargeFixture, TestCase):
    def setUp(self):
        super().setUp()
        # 仅允许本测试的假区块、内存 Redis 和合成凭证进入真实扫块流程。
        NetworkSwitch.objects.create(key="tron", enabled=True)
        self.now = timezone.now().replace(microsecond=0)
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.store = MemoryTronStore()
        load_scan_cursor(self.store, 100)

    def payment(self, order):
        self.now += timedelta(seconds=4)
        amount = order.expected_amount_sun
        usdt = order.currency == "USDT"
        tx = {**(usdt_transfer if usdt else native_transfer)(amount=amount), "txID": TX_ID.upper()}
        provider = FakeTransferBlockProvider(tx, self.now)
        info = {
            "id": TX_ID, "blockNumber": 100, "blockTimeStamp": int(self.now.timestamp() * 1000),
            "receipt": {"net_usage": 200},
        }
        if usdt:
            info.update(receipt={"result": "SUCCESS"}, log=[{
                "address": MAINNET_USDT_HEX[2:], "data": f"{amount:064x}",
                "topics": [TRANSFER, SENDER_HEX[2:].zfill(64), RECIPIENT_HEX[2:].zfill(64)],
            }])
        provider.get_confirmed_transaction = Mock(return_value=tx)
        provider.get_confirmed_transaction_receipt = Mock(return_value=info)
        return provider

    def scan(self, provider):
        command = "botcore.management.commands.scan_tron_blocks"
        with (
            patch(f"{command}.configure_tron_provider", return_value=(provider, None)),
            patch(f"{command}.get_tron_store", return_value=self.store),
        ):
            call_command("scan_tron_blocks", "--once", stdout=StringIO(), stderr=StringIO())

    def test_exchange_usdt_delayed_finality_then_private_credit_notification(self):
        order = self.create("USDT", owner=1)
        other = self.create("USDT")
        provider = self.payment(order)
        confirmed = provider.get_confirmed_transaction_receipt.return_value
        provider.get_confirmed_transaction_receipt.side_effect = [{}, TimeoutError(), confirmed]
        self.scan(provider)
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 101)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.now += timedelta(seconds=16)
        self.scan(provider)
        self.assertFalse(ShopRechargeNotification.objects.exists())
        self.now += timedelta(minutes=40)
        self.scan(provider)
        order.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((order.status, other.status), ("credited", "expired"))
        self.assertEqual((order.tx_id, order.redis_event_index, order.block_number), (TX_ID, 0, 100))
        self.assertEqual(order.amount_sun, order.expected_amount_sun)
        self.assertEqual(shop_summary(self.owners[1]).usdt_balance_sun, order.expected_amount_sun)
        self.assertEqual(shop_summary(self.owners[0]).usdt_balance_sun, 0)
        self.assertEqual(ShopLedgerEntry.objects.get().reference, f"tron:{TX_ID}:0")
        self.assertEqual(self.store.records("recharge_checks"), [])
        with patch("botcore.bot.recharge_delivery.TelegramBotAPITransport") as factory:
            transport = factory.return_value
            transport.get_me.return_value = TelegramBotIdentity(101, "独立商城", None)
            transport.send_message_with_id.return_value = 14
            self.assertEqual(deliver_recharge_batch(stopping=lambda: False)["sent"], 1)
            self.assertEqual(deliver_recharge_batch(stopping=lambda: False)["sent"], 0)
            user, text, markup = transport.send_message_with_id.call_args.args
            self.assertEqual(user, self.owners[1].telegram_user_id)
            self.assertIn(order.order_number, text)
            self.assertIn(format_sun(order.amount_sun), text)
            self.assertIn(TX_ID, markup["inline_keyboard"][0][0]["url"])

    def test_takeover_during_credit_rolls_back_balance_order_and_notice(self):
        order = self.create()
        provider = self.payment(order)

        def take_over(*args, **kwargs):
            enqueue_recharge_notification(*args, **kwargs)
            self.now += timedelta(seconds=31)
            token = begin_recharge_check(self.store, 1)
            self.assertIsNotNone(token)
            retry_recharge_check(self.store, 1, now=self.now, token=token, check_path_error=True)

        with patch("botcore.commerce.auto_recharge.enqueue_recharge_notification", side_effect=take_over):
            self.scan(provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertFalse(ShopRechargeNotification.objects.exists())
        self.assertEqual(shop_summary(self.owners[0]).trx_balance_sun, 0)
        self.assertTrue(self.store.get("recharge_checks", 1)["check_path_error"])
        self.now += timedelta(seconds=16)
        self.scan(provider)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopRechargeNotification.objects.count(), 1)

    def test_trx_outbox_failure_and_lost_redis_ack_recover_exactly_once(self):
        order = self.create()
        provider = self.payment(order)
        with patch("botcore.commerce.auto_recharge.enqueue_recharge_notification", side_effect=OperationalError):
            self.scan(provider)
        self.assertEqual(shop_summary(self.owners[0]).trx_balance_sun, 0)
        self.assertEqual(ShopRechargeRequest.objects.get().status, "pending")
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertEqual(len(self.store.records("recharge_checks")), 1)
        self.now += timedelta(seconds=16)
        with patch("botcore.commerce.recharge_checks.finish_recharge_check", side_effect=TronRedisUnavailable):
            with self.assertRaises(CommandError):
                self.scan(provider)
        self.assertEqual(shop_summary(self.owners[0]).trx_balance_sun, order.expected_amount_sun)
        self.scan(provider)
        self.assertEqual(len(self.store.records("recharge_checks")), 0)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopRechargeNotification.objects.count(), 1)
        self.assertEqual(shop_summary(self.owners[0]).trx_balance_sun, order.expected_amount_sun)

    def test_failed_execution_does_not_pay_or_retry_forever(self):
        provider = self.payment(self.create())
        provider.get_confirmed_transaction_receipt.return_value["result"] = "FAILED"
        scan_blocks(provider, store=self.store)
        process_recharge_checks(provider, self.store, should_stop=lambda: True)
        self.assertEqual(len(self.store.records("recharge_checks")), 1)
        self.assertEqual(process_recharge_checks(provider, self.store)["skipped"], 1)
        self.assertFalse(self.store.records("recharge_checks"))
        self.assertFalse(ShopLedgerEntry.objects.exists())


class AutomaticOrderConcurrencyTests(RechargeFixture, TransactionTestCase):
    def test_expired_claim_cannot_be_replaced_during_sql_commit(self):
        if connection.vendor != "mysql":
            self.skipTest("由独立 MySQL 验证真实多连接行锁，SQLite 验证写锁与重放。")

        order = self.create()
        receipt = self.receipt(order)
        store = MemoryTronStore()
        now = timezone.now()
        store.atomic(lambda txn: queue_solid_recharge_check(txn, asdict(receipt), now.isoformat()))
        event, = due_recharge_checks(store, now=now, limit=1)
        verified = Event()
        committing = Event()
        allow_commit = Event()

        def verify(*args, **kwargs):
            verified.set()
            return receipt

        def credit():
            database = connections["default"]
            commit = database.commit

            def wait_before_commit():
                if verified.is_set():
                    committing.set()
                    if not allow_commit.wait(timeout=15):
                        raise TimeoutError("未收到继续提交的信号。")
                commit()

            try:
                with patch.object(database, "commit", side_effect=wait_before_commit):
                    return process_recharge_checks(Mock(), store)
            finally:
                database.close()

        def compete():
            database = connections["default"]
            try:
                with database.cursor() as cursor:
                    cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")
                return auto_recharge.claim_recharge_check(store, event)
            finally:
                database.close()

        with (
            ThreadPoolExecutor(max_workers=2) as executor,
            patch("django.utils.timezone.now", side_effect=lambda: now),
            patch("botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=verify),
        ):
            crediting = executor.submit(credit)
            try:
                self.assertTrue(committing.wait(timeout=5))
                original = store.get("recharge_checks", event["id"])
                self.assertTrue(original["check_path_token"])
                now += timedelta(seconds=31)
                # 证明第二个数据库连接在争抢订单锁时超时，且无法先更新 Redis 领取令牌。
                with self.assertRaises(OperationalError) as error:
                    executor.submit(compete).result(timeout=10)
                self.assertEqual(error.exception.args[0], 1205)
                self.assertEqual(store.get("recharge_checks", event["id"]), original)
            finally:
                allow_commit.set()
            self.assertEqual(crediting.result(timeout=10)["credited"], 1)
            self.assertEqual(process_recharge_checks(Mock(), store)["credited"], 0)

        order.refresh_from_db()
        self.assertEqual(order.status, "credited")
        self.assertEqual(shop_summary(self.owners[0]).trx_balance_sun, order.expected_amount_sun)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopRechargeNotification.objects.count(), 1)
        self.assertFalse(store.records("recharge_checks"))

    def test_competing_workers_do_not_reuse_amount_or_duplicate_credit(self):
        if connection.vendor != "mysql":
            self.skipTest("由独立 MySQL 验证真实多连接行锁，SQLite 验证写锁与重放。")

        def race(fn):
            barrier = Barrier(2)

            def run(index):
                try:
                    barrier.wait(timeout=5)
                    return fn(index)
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=2) as executor:
                return list(executor.map(run, (0, 1)))

        with patch("botcore.commerce.auto_recharge.secrets.choice", side_effect=lambda amounts: amounts[0]):
            first, second = race(lambda i: self.create(owner=i))
        self.assertNotEqual(first.expected_amount_sun, second.expected_amount_sun)
        results = race(lambda _: credit_confirmed_recharge(self.receipt(first)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopRechargeNotification.objects.count(), 1)
