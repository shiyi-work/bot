"""离线验证主扫块、固化核对和 Bark 入队的独立模块开关。"""

from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone

from botcore.management.recharge_worker import RechargeWorker
from botcore.models import BarkBinding, ModuleSwitch, ShopLedgerEntry, TelegramUser, TronAddress, TronSubscription
from botcore.network import network_enabled_strict
from botcore.tests.test_auto_recharge import RechargeFixture, TX_ID
from botcore.tests.test_tron_notification_events import FakeTransferBlockProvider, native_transfer
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.scan_cursor import load_scan_cursor
from botcore.tron.scanner import scan_blocks


COMMAND = "botcore.management.commands.scan_tron_blocks"


@patch.dict("os.environ", ENABLE_TRON_NETWORK="1")
class ScannerModuleTests(RechargeFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.store = MemoryTronStore()
        self.order = self.create()
        self.payment = self.receipt(self.order)
        self.block = FakeTransferBlockProvider(
            {**native_transfer(amount=self.order.expected_amount_sun), "txID": TX_ID},
            self.payment.block_timestamp,
        )
        self.configure = self.enterContext(patch(f"{COMMAND}.configure_tron_provider", return_value=(self.block, None)))
        self.open_store = self.enterContext(patch(f"{COMMAND}.get_tron_store", return_value=self.store))

    def once(self):
        call_command("scan_tron_blocks", "--once", stdout=StringIO(), stderr=StringIO())

    def test_disabled_tron_rejects_single_pass_before_opening_provider_or_store(self):
        ModuleSwitch.objects.create(key="tron", enabled=False)
        with self.assertRaisesMessage(CommandError, "模块已关闭"):
            self.once()
        self.configure.assert_not_called()
        self.open_store.assert_not_called()

    def test_single_pass_rechecks_a_pause_before_opening_provider_or_store(self):
        def pause_after_first_check(key):
            enabled = network_enabled_strict(key)
            self.assertTrue(enabled)
            ModuleSwitch.objects.create(key="tron", enabled=False)
            return enabled

        with (
            patch(f"{COMMAND}.network_enabled_strict", side_effect=pause_after_first_check) as check,
            self.assertRaisesMessage(CommandError, "模块已关闭"),
        ):
            self.once()
        check.assert_called_once_with("tron")
        self.configure.assert_not_called()
        self.open_store.assert_not_called()

    def test_continuous_scanner_stops_worker_and_reloads_configuration_after_resume(self):
        def scan(*args, **kwargs):
            if self.configure.call_count > 1:
                raise KeyboardInterrupt
            ModuleSwitch.objects.create(key="tron", enabled=False)
            return {"scanned": 1}

        def resume(seconds):
            self.assertEqual(seconds, 3)
            self.assertEqual(self.configure.call_count, 1)
            self.assertTrue(worker.return_value.close.called)
            ModuleSwitch.objects.filter(pk="tron").update(enabled=True)

        with (
            patch(f"{COMMAND}.RechargeWorker") as worker,
            patch(f"{COMMAND}.refresh_monitored_addresses"),
            patch(f"{COMMAND}.scan_blocks", side_effect=scan),
            patch(f"{COMMAND}.time.sleep", side_effect=resume) as sleep,
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=StringIO())
        sleep.assert_called_once()
        self.assertEqual(self.configure.call_count, 2)
        self.assertEqual(worker.return_value.start.call_count, 2)

    def test_disabled_commerce_keeps_monitoring_without_shop_receipts_or_solid_cursor_jump(self):
        ModuleSwitch.objects.create(key="commerce", enabled=False)
        load_scan_cursor(self.store, 1)
        with patch("botcore.tron.scanner.match_shop_receipts") as match:
            self.once()
            self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 101)
            self.assertIsNone(self.store.get("cursor", "shop_solid"))
            self.assertEqual(self.store.records("events"), [])
            TronAddress.objects.create(address=self.address)
            self.block.height += 1
            self.once()
            match.assert_not_called()
        self.assertEqual(len(self.store.records("events")), 1)
        self.assertEqual(self.store.records("recharge_checks"), [])

    def test_disabled_during_verification_pauses_pending_receipt_then_credits_once(self):
        scan_blocks(self.block, store=self.store)
        pending = self.store.records("recharge_checks")
        self.assertEqual(len(pending), 1)
        worker = RechargeWorker(Mock())

        def verify(*args, **kwargs):
            ModuleSwitch.objects.create(key="recharge", enabled=False)
            return self.payment

        with (
            patch("botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=verify) as check,
            patch("botcore.management.recharge_worker.expire_recharge_orders") as expire,
        ):
            worker.tick(self.block, self.store)
            self.assertEqual(self.store.records("recharge_checks"), pending)
            for key in ("recharge", "commerce", "tron"):
                with self.subTest(key=key):
                    ModuleSwitch.objects.update_or_create(key=key, defaults={"enabled": False})
                    worker.tick(self.block, self.store)
                    self.assertEqual(self.store.records("recharge_checks"), pending)
                    self.assertFalse(ShopLedgerEntry.objects.exists())
                    ModuleSwitch.objects.filter(pk=key).update(enabled=True)
            expire.assert_not_called()
            check.assert_called_once()
            check.side_effect = None
            check.return_value = self.payment
            worker.tick(self.block, self.store)
            worker.tick(self.block, self.store)
        self.assertEqual(self.store.records("recharge_checks"), [])
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, self.order.expected_amount_sun)

    def test_bark_pause_preserves_existing_queue_and_telegram_delivery(self):
        owner = {
            "bot": self.bot, "telegram_bot_id": self.bot.telegram_id,
            "user": TelegramUser.objects.get(telegram_id=201),
        }
        started = timezone.now() - timedelta(minutes=1)
        TronSubscription.objects.create(
            address=TronAddress.objects.create(address=self.address), transfer_started_at=started, **owner,
        )
        BarkBinding.objects.create(device_key="synthetic-device", enabled_since=started, **owner)
        for index, enabled in enumerate((True, False, True), start=1):
            ModuleSwitch.objects.update_or_create(key="bark", defaults={"enabled": enabled})
            self.block.block["transactions"][0]["txID"] = f"{index:064x}"
            self.block.height += 1
            scan_blocks(self.block, store=self.store)
        self.assertEqual([item["id"] for item in self.store.records("notifications")], [1, 2, 3])
        self.assertEqual([item["id"] for item in self.store.records("bark_notifications")], [1, 3])
