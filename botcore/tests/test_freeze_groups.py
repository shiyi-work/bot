"""验证显式绑定、冻结群广播的隐私边界和独立到期队列。"""

import threading
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase

from botcore.bot.freeze_groups import FreezeGroupDelivery, load_freeze_groups, queue_freeze_groups
from botcore.bot.transport import TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected
from botcore.bot.tron_notification_delivery import TronNotificationDelivery
from botcore.crypto import encrypt_text
from botcore.management.commands import deliver_tron_notifications
from botcore.models import (
    NetworkHeartbeat, ModuleSwitch, TelegramBot, TelegramBotGroup, TelegramGroup, TelegramUser, TronAddress, TronFreezeBroadcast,
    TronFreezeSettings, TronSubscription,
)
from botcore.network_health import TTL, generation
from botcore.tests.test_tron_notification_events import FakeTransferBlockProvider, native_transfer
from botcore.tests.test_tron_usdt_freeze import (
    SUBMITTED, TARGET, TIME, TX_ID, alerts, receipt, submit, transaction, value,
)
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.redis_store import TronRedisUnavailable
from botcore.tron.scanner import scan_blocks
from botcore.tron.subscriptions import update_managed_address


class FreezeBroadcastTests(TestCase):
    def setUp(self):
        self.now = TIME - timedelta(seconds=3)
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.store = MemoryTronStore()
        self.bot = TelegramBot.objects.create(
            name="测试", telegram_id=101, enabled=True, token_ciphertext=encrypt_text("101:offline"),
        )
        self.address = TronAddress.objects.create(address=hex_to_address(TARGET), label="后台标签")
        self.binding = self.bind(-1000000123456)
        self.now = TIME
        alert, = alerts(submit(), receipt(SUBMITTED))
        self.alert = {
            **alert, "id": 1, "address": self.address.pk, "address_label": self.address.label,
            "block_timestamp": TIME.isoformat(), "created_at": TIME.isoformat(),
        }
        self.transport = Mock()
        self.transport.get_me.return_value = TelegramBotIdentity(101, "测试", None)
        self.emit = Mock()
        self.worker = FreezeGroupDelivery(lambda _: self.transport, store=self.store, emit=self.emit)

    def bind(self, chat_id):
        group = TelegramGroup.objects.create(telegram_id=chat_id, group_type="supergroup", title="私有群名")
        link = TelegramBotGroup.objects.create(bot=self.bot, group=group, group_type=group.group_type)
        return TronFreezeBroadcast.objects.create(
            address=self.address, address_value=self.address.address, bot_group=link,
            telegram_bot_id=self.bot.telegram_id, chat_id=group.telegram_id,
        )

    def queue(self):
        groups = load_freeze_groups({self.address.pk})

        def write(txn):
            txn.put("alerts", self.alert["id"], self.alert)
            return queue_freeze_groups(txn, [self.alert], groups)

        return self.store.atomic(write)

    def deliver(self):
        return self.worker.deliver_batch(stopping=lambda: False)

    def test_scanner_delivers_group_only_address_with_zero_and_small_balances(self):
        TronAddress.objects.filter(pk=self.address.pk).update(admin_managed=False)
        self.assertFalse(TronSubscription.objects.filter(address=self.address).exists())
        provider = FakeTransferBlockProvider(transaction(value(submit())), TIME, height=7)
        provider.block["transactions"].append(native_transfer(recipient=TARGET))
        provider.get_transaction_receipt = Mock(return_value=receipt(SUBMITTED))
        provider.get_freeze_balances = Mock(return_value={"USDT": 0, "TRX": 1})
        stats = scan_blocks(provider, store=self.store)
        self.assertEqual((stats["alerts"], stats["notifications"], stats["last_scanned_block"]), (1, 1, 7))
        self.assertFalse(self.store.records("events"))
        self.assertFalse(self.store.records("notifications"))
        self.assertFalse(self.store.records("bark_notifications"))
        task, = self.store.records("freeze_group_notices")
        self.assertEqual(task["binding_id"], self.binding.pk)
        self.assertEqual(self.deliver()["sent"], 1)
        self.transport.send_message.assert_called_once()
        chat_id, text = self.transport.send_message.call_args.args
        self.assertEqual(chat_id, self.binding.chat_id)
        self.assertIn(self.address.address, text)
        self.assertIn("USDT 余额：0.00 USDT", text)
        self.assertIn("TRX 余额：0.000001 TRX", text)
        self.assertNotIn("后台标签", text)
        provider.get_freeze_balances.assert_called_once()
        self.assertEqual(provider.get_freeze_balances.call_args.args, (self.address.address,))
        self.assertEqual(scan_blocks(provider, store=self.store)["notifications"], 0)
        self.assertFalse(self.store.records("freeze_group_notices"))

    def test_only_explicit_groups_receive_and_replay_never_resends(self):
        self.bind(-1000000123457)
        TronSubscription.objects.create(
            bot=self.bot, user=TelegramUser.objects.create(telegram_id=501),
            address=self.address, remark="私人备注", telegram_bot_id=101, resource_started_at=self.now,
        )
        self.assertEqual(self.queue(), 1)
        self.assertEqual(self.queue(), 0)
        self.assertFalse(self.store.records("notifications"))
        task, = self.store.records("freeze_group_notices")
        self.assertNotIn("text", task)
        self.assertNotIn("chat_id", task)
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.queue(), 0)
        self.assertFalse(self.store.records("freeze_group_notices"))
        self.assertFalse(self.store.due_freeze_group_notices(self.now, 10))
        chat_id, text = self.transport.send_message.call_args.args
        self.assertEqual(chat_id, self.binding.chat_id)
        self.assertIn(self.address.address, text)
        self.assertIn("USDT 冻结预警", text)
        self.assertIn(TX_ID, str(self.transport.send_message.call_args.kwargs))
        logs = str(self.emit.call_args_list)
        for value in ("私人备注", "后台标签", "私有群名", str(chat_id), "101:offline"):
            self.assertNotIn(value, text + logs)
        self.assertNotIn(self.address.address, logs)

    def test_group_disable_or_change_and_source_mutation_cancel_before_send(self):
        for change in (
            lambda: TelegramGroup.objects.update(is_active=False),
            lambda: TelegramGroup.objects.update(telegram_id=-1000000123001),
            lambda: TelegramBotGroup.objects.update(group_type="channel"),
            lambda: TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=111),
            lambda: TronAddress.objects.update(enabled=False),
            lambda: self.store.atomic(lambda txn: txn.delete("alerts", 1)),
            lambda: self.store.atomic(lambda txn: txn.put("alerts", 1, {**self.alert, "address": 888})),
            lambda: self.store.atomic(lambda txn: txn.put("alerts", 1, {**self.alert, "resolved_by_tx_id": TX_ID})),
            lambda: TronFreezeBroadcast.objects.filter(pk=self.binding.pk).delete(),
        ):
            with self.subTest(change=change):
                self.store = MemoryTronStore()
                self.worker = FreezeGroupDelivery(lambda _: self.transport, store=self.store)
                self.assertEqual(self.queue(), 1)
                change()
                self.assertEqual(self.deliver()["cancelled"], 1)
                self.assertFalse(self.store.records("freeze_group_notices"))
                TelegramGroup.objects.update(is_active=True, telegram_id=self.binding.chat_id)
                TelegramBotGroup.objects.update(group_type="supergroup")
                TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=101)
                TronAddress.objects.update(enabled=True)
        self.transport.send_message.assert_not_called()

    def test_disabled_address_resumed_during_identity_check_cancels_old_task(self):
        self.assertEqual(self.queue(), 1)

        def change_binding():
            self.now += timedelta(seconds=1)
            update_managed_address(self.address, {"enabled": False})
            update_managed_address(self.address, {"enabled": True})
            return TelegramBotIdentity(101, "测试", None)

        self.transport.get_me.side_effect = change_binding
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.transport.send_message.assert_not_called()

    def test_lease_excludes_competing_delivery_and_unknown_outcome_retries(self):
        self.queue()

        def during_request(*args, **kwargs):
            self.assertEqual(sum(self.deliver().values()), 0)
            raise TimeoutError("敏感内容")

        self.transport.send_message.side_effect = during_request
        self.assertEqual(self.deliver()["retried"], 1)
        self.assertNotIn("敏感内容", str(self.emit.call_args_list))
        self.assertFalse(self.store.due_freeze_group_notices(self.now, 10))
        self.now += timedelta(seconds=30)
        self.transport.send_message.side_effect = None
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.transport.send_message.call_count, 2)
        self.assertFalse(self.store.records("freeze_group_notices"))

    def test_telegram_switch_closed_before_send_keeps_group_message_due(self):
        self.queue()
        original = self.store.get("freeze_group_notices", 1)
        self.transport.send_message.side_effect = TelegramNetworkDisabled()
        self.assertEqual(self.deliver()["skipped"], 1)
        self.assertEqual(self.store.get("freeze_group_notices", 1), original)
        self.emit.assert_not_called()
        self.transport.send_message.side_effect = None
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.queue(), 0)

    def test_bot_backoff_and_permanent_group_rejection(self):
        self.queue()
        self.transport.get_me.side_effect = TelegramRateLimited(15)
        self.assertEqual(self.deliver()["deferred"], 1)
        self.assertEqual(self.store.get("freeze_group_notices", 1)["attempts"], 0)
        until = self.now + timedelta(seconds=15)
        self.assertEqual(self.store.get("notification_bot_retry", self.bot.pk)["retry_at"], until.isoformat())
        self.transport.get_me.side_effect = None
        self.transport.send_message.side_effect = TelegramReplyRejected(403)
        self.now = until
        self.assertEqual(self.deliver()["failed"], 1)
        self.assertFalse(self.store.records("freeze_group_notices"))
        self.assertEqual(self.queue(), 0)

    def test_external_alert_rechecks_expiry_and_source_without_sending_private_labels(self):
        config = TronFreezeSettings.objects.create(pending_enabled=True, pending_since=TIME - timedelta(seconds=2))
        self.alert.update(alert_type="usdt_freeze_pending", block_number=None, block_timestamp=None)
        self.alert["current_value"].update(
            observed_at=TIME.isoformat(), expires_at=(TIME + timedelta(seconds=20)).isoformat(),
            balances={"usdt_sun": "0", "trx_sun": "2000001", "sampled_at": TIME.isoformat()},
        )
        self.assertEqual(self.queue(), 1)
        self.assertEqual(self.deliver()["sent"], 1)
        _, body = self.transport.send_message.call_args.args
        self.assertIn("待打包", body)
        self.assertIn("USDT 余额：0.00 USDT", body)
        self.assertIn("TRX 余额：2.000001 TRX", body)
        self.assertNotIn("后台标签", body)
        self.alert["id"] = 2
        self.assertEqual(self.queue(), 1)
        config.pending_enabled = False
        config.save(update_fields=["pending_enabled"])
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.alert["id"] = 3
        self.assertEqual(self.queue(), 1)
        config.pending_enabled = True
        config.save(update_fields=["pending_enabled"])
        self.now += timedelta(seconds=21)
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.transport.send_message.assert_called_once()

    def test_once_command_runs_group_queue_and_rejects_changed_credential_identity(self):
        self.queue()
        self.transport.get_me.return_value = TelegramBotIdentity(999, "其他机器人", None)
        output = StringIO()
        with (
            patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1"),
            patch("botcore.bot.tron_notification_delivery.get_tron_store", return_value=self.store),
            patch("botcore.bot.tron_notification_delivery.TelegramBotAPITransport", return_value=self.transport),
        ):
            call_command("deliver_tron_notifications", "--once", stdout=output)
        self.assertIn("本批冻结群广播投递已结束", output.getvalue())
        self.transport.send_message.assert_not_called()
        self.assertFalse(self.store.records("freeze_group_notices"))


class FreezeGroupCommandTests(TransactionTestCase):
    def test_queue_health_requires_both_current_lanes_and_refreshes_after_recovery(self):
        switch = ModuleSwitch.objects.create(key="telegram", enabled=True)
        command = deliver_tron_notifications.Command(stdout=StringIO(), stderr=StringIO())
        command.health = deliver_tron_notifications._DeliveryHealth()
        command.output_lock = threading.Lock()
        delivery = Mock()
        delivery.deliver_batch.return_value = {"sent": 0}
        now = 0.0

        def tick(groups):
            stop = threading.Event()
            with (
                patch.object(stop, "wait", side_effect=lambda _: stop.set()),
                patch.object(deliver_tron_notifications, "monotonic", return_value=now),
            ):
                command._loop(delivery, stop, False, 1, groups=groups)
            row = NetworkHeartbeat.objects.get(pk=deliver_tron_notifications.WORKER)
            self.assertEqual(row.generation, generation(row.pk))
            return row.state, row.reason

        self.assertEqual(tick(False), ("waiting", "starting"))
        self.assertEqual(tick(True), ("running", ""))
        delivery.deliver_batch.side_effect = TronRedisUnavailable("synthetic")
        self.assertEqual(tick(False), ("error", "redis_unavailable"))
        delivery.deliver_batch.side_effect = None
        self.assertEqual(tick(True), ("error", "redis_unavailable"))
        self.assertEqual(tick(False), ("running", ""))
        now += TTL.total_seconds()
        self.assertEqual(tick(True), ("error", "worker_error"))
        self.assertEqual(tick(False), ("running", ""))

        delivery.reset_mock()
        ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
        self.assertEqual(tick(True), ("waiting", "module_disabled"))
        delivery.deliver_batch.assert_not_called()
        ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
        self.assertEqual(tick(False), ("waiting", "starting"))
        self.assertEqual(tick(True), ("running", ""))

    def test_continuous_command_runs_both_workers_independently(self):
        ready = threading.Barrier(2, timeout=5)
        stop = threading.Event()
        command_threads = Mock(wraps=threading)
        command_threads.Event.return_value = stop

        def batch(*, stopping, progress):
            ready.wait()
            stop.set()
            self.assertTrue(stopping())
            return {"sent": 0}

        with (
            patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1"),
            patch.object(deliver_tron_notifications, "threading", command_threads),
            patch.object(TronNotificationDelivery, "deliver_batch", side_effect=batch) as private,
            patch.object(FreezeGroupDelivery, "deliver_batch", side_effect=batch) as group,
        ):
            call_command("deliver_tron_notifications", stdout=StringIO())
        private.assert_called_once()
        group.assert_called_once()
        self.assertEqual(NetworkHeartbeat.objects.get(pk=deliver_tron_notifications.WORKER).state, "stopped")

    def test_worker_failure_stops_other_queue_before_join(self):
        ready = threading.Barrier(2, timeout=5)
        stop = threading.Event()
        command_threads = Mock(wraps=threading)
        command_threads.Event.return_value = stop
        stopped = []

        def fail(*, stopping, progress):
            ready.wait()
            raise RuntimeError("群队列异常")

        def observe_shutdown(*, stopping, progress):
            ready.wait()
            stopped.append(stop.wait(5))
            stop.set()
            return {"sent": 0}

        with (
            patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1"),
            patch.object(deliver_tron_notifications, "threading", command_threads),
            patch.object(TronNotificationDelivery, "deliver_batch", side_effect=observe_shutdown),
            patch.object(FreezeGroupDelivery, "deliver_batch", side_effect=fail),
            self.assertRaisesMessage(RuntimeError, "群队列异常"),
        ):
            call_command("deliver_tron_notifications", stdout=StringIO())
        self.assertEqual(stopped, [True])
