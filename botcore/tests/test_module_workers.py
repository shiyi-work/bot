"""模块暂停与恢复只操作隔离数据库及假传输。"""

import json
import os
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from botcore.bot.polling import BotPoller, BotPolling
from botcore.bot.transport import TelegramBotAPITransport, TelegramBotIdentity
from botcore.crypto import encrypt_text
from botcore.management.commands import deliver_private_notices, deliver_tron_notifications, process_private_messages
from botcore.models import ModuleSwitch, PrivateSupportTask, SupportReplyLink, TelegramBot
from botcore.private_notices.delivery import deliver_due
from botcore.private_notices.models import NoticeChannel, PrivateConnection, PrivateDelivery


@patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="1")
class PollingModuleTests(TransactionTestCase):
    def setUp(self):
        self.token = "42:synthetic"
        self.bot = TelegramBot.objects.create(name="测试", enabled=True, token_ciphertext=encrypt_text(self.token))
        self.supervisor = BotPolling(emit=Mock())

    def test_disabling_stops_existing_pollers_and_resumes_with_saved_bot_flags(self):
        poller = BotPoller(self.bot, self.token)
        poller.thread = Mock()
        poller.thread.is_alive.return_value = True
        pollers = {self.bot.pk: poller}
        switch = ModuleSwitch.objects.create(key="telegram", enabled=False)
        with patch("botcore.bot.polling.TelegramBotAPITransport") as transport:
            self.supervisor._reconcile_pollers(pollers, None, timeout=1)
            self.assertTrue(poller.stop_event.is_set())
            with self.assertRaises(CommandError):
                call_command("run_bot", "--once", stdout=StringIO())
            transport.assert_not_called()
            self.bot.refresh_from_db()
            self.assertTrue(self.bot.enabled)
            switch.delete()
            poller.thread.is_alive.return_value = False
            with patch("botcore.bot.polling.threading.Thread") as factory:
                self.supervisor._reconcile_pollers(pollers, None, timeout=1)
            factory.return_value.start.assert_called_once()
            self.assertFalse(pollers[self.bot.pk].stop_event.is_set())
            transport.return_value.get_updates.return_value = []
            call_command("run_bot", "--once", stdout=StringIO())
            transport.return_value.get_updates.assert_called_once()

    def test_poller_observes_stop_before_another_network_request(self):
        poller = BotPoller(self.bot, self.token)

        def pause(**kwargs):
            ModuleSwitch.objects.create(key="telegram", enabled=False)
            return [{"update_id": 8}]

        with (
            patch("botcore.bot.polling.TelegramBotAPITransport") as transport,
            patch.object(poller.stop_event, "wait", side_effect=AssertionError("不应重试")),
            patch.object(self.supervisor, "_handle_update") as handle,
        ):
            transport.return_value.get_me.return_value = TelegramBotIdentity(42, "测试", None)
            transport.return_value.get_updates.side_effect = pause
            self.supervisor._poll_forever(poller, timeout=1)
        transport.return_value.get_updates.assert_called_once()
        handle.assert_not_called()

    def test_database_failure_also_quiesces_active_threads(self):
        poller = BotPoller(self.bot, self.token)
        with patch("botcore.bot.polling.module_enabled", side_effect=OperationalError()):
            self.assertIsNone(self.supervisor._reconcile_pollers({self.bot.pk: poller}, None, 1))
        self.assertTrue(poller.stop_event.is_set())


@patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="1")
class TelegramDeliveryModuleTests(TestCase):
    def test_paused_support_cleanup_keeps_complete_counts_without_delivery(self):
        command = process_private_messages.Command()
        delivery = Mock(side_effect=AssertionError("关网时不应进入投递"))
        event = Mock()
        with (
            patch.object(command, "_event", event),
            patch("botcore.management.commands.process_private_messages.network_enabled", return_value=False),
            patch(
                "botcore.management.commands.process_private_messages.cleanup_expired_reply_links",
                return_value=2,
            ),
            patch(
                "botcore.management.commands.process_private_messages.cleanup_expired_support_tasks",
                return_value=3,
            ),
        ):
            command._tick(delivery, "relay", Event(), show_empty=False, cleanup=True)

        delivery.assert_not_called()
        event.assert_called_once()
        fields = event.call_args.kwargs
        self.assertEqual(fields["expired_links"], 2)
        self.assertEqual(fields["expired_tasks"], 3)

    def test_paused_support_prunes_expired_links_and_terminal_tasks_only(self):
        ModuleSwitch.objects.create(key="support", enabled=False)
        now = timezone.now()
        bot = TelegramBot.objects.create(name="测试", enabled=True, telegram_id=42)
        fields = dict(bot=bot, telegram_bot_id=42, kind="forward", chat_id=123)
        for receipt, expires in ((1, now - timedelta(days=1)), (2, now + timedelta(days=1))):
            task = PrivateSupportTask.objects.create(
                **fields, receipt_id=receipt, status="sent", finished_at=now - timedelta(days=8),
            )
            SupportReplyLink.objects.create(
                bot=bot, telegram_bot_id=42, admin_chat_id=123, admin_message_id=receipt,
                user_chat_id=456, user_message_id=1, expires_at=expires, forward_task=task,
            )
        lease = uuid4()
        active = PrivateSupportTask.objects.create(
            **fields, receipt_id=3, lease_id=lease, lease_until=now + timedelta(minutes=1),
        )
        PrivateSupportTask.objects.create(**fields, receipt_id=4)
        PrivateSupportTask.objects.create(**fields, receipt_id=5, status="sent", finished_at=now)
        delivery = Mock()
        process_private_messages.Command()._tick(delivery, "relay", Event(), show_empty=False, cleanup=True)
        delivery.assert_not_called()
        self.assertEqual(SupportReplyLink.objects.get().admin_message_id, 2)
        self.assertCountEqual(PrivateSupportTask.objects.values_list("receipt_id", flat=True), [2, 3, 4, 5])
        active.refresh_from_db()
        self.assertEqual(active.lease_id, lease)

    def test_queues_observe_own_and_parent_modules(self):
        subscriptions = ["reminder", "subscription_external", "subscription_group"]
        for key, expected in (
            ("telegram", []),
            ("support", ["lookup", "recharge", "price_888", "broadcast", *subscriptions]),
            ("tron", ["relay", "price_888", "broadcast", *subscriptions]),
            ("price_888", ["relay", "lookup", "recharge", "broadcast", *subscriptions]),
            ("commerce", ["relay", "lookup", "price_888", "broadcast"]),
            ("subscriptions", ["relay", "lookup", "recharge", "price_888", "broadcast"]),
            ("recharge", ["relay", "lookup", "price_888", "broadcast", *subscriptions]),
            ("broadcasts", ["relay", "lookup", "recharge", "price_888", *subscriptions]),
        ):
            with self.subTest(key=key):
                switch = ModuleSwitch.objects.create(key=key, enabled=False)
                deliveries = {lane: Mock(return_value={}) for lane in process_private_messages.LANES}
                with patch.object(process_private_messages, "_delivery", side_effect=deliveries.__getitem__):
                    call_command("process_private_messages", "--once", stdout=StringIO())
                self.assertEqual([lane for lane, delivery in deliveries.items() if delivery.called], expected)
                switch.delete()

    def test_active_lane_rechecks_before_the_next_claim(self):
        stop = Event()
        delivery = Mock(return_value={})
        command = process_private_messages.Command()
        command._tick(delivery, "lookup", stop, show_empty=False)
        stopping = delivery.call_args.kwargs["stopping"]
        self.assertFalse(stopping())
        switch = ModuleSwitch.objects.create(key="tron", enabled=False)
        self.assertTrue(stopping())
        command._tick(delivery, "lookup", stop, show_empty=False)
        delivery.assert_called_once()
        switch.delete()
        self.assertFalse(stopping())
        command._tick(delivery, "lookup", stop, show_empty=False)
        self.assertEqual(delivery.call_count, 2)

    def test_tron_does_not_touch_redis_or_provider_while_paused(self):
        with (
            patch.object(deliver_tron_notifications, "TronNotificationDelivery") as private,
            patch.object(deliver_tron_notifications, "FreezeGroupDelivery") as group,
        ):
            deliveries = (private.return_value.deliver_batch, group.return_value.deliver_batch)
            for deliver in deliveries:
                deliver.return_value = {"sent": 0}
            for key in ("telegram", "tron"):
                switch = ModuleSwitch.objects.create(key=key, enabled=False)
                call_command("deliver_tron_notifications", "--once", stdout=StringIO())
                for deliver in deliveries:
                    deliver.assert_not_called()
                switch.delete()
            call_command("deliver_tron_notifications", "--once", stdout=StringIO())
            for deliver in deliveries:
                deliver.assert_called_once()
                stopping = deliver.call_args.kwargs["stopping"]
                for key in ("telegram", "tron"):
                    self.assertFalse(stopping())
                    switch = ModuleSwitch.objects.create(key=key, enabled=False)
                    self.assertTrue(stopping())
                    switch.delete()


@patch.dict(os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="1", ENABLE_BARK_NETWORK="1")
class PrivateNoticeModuleTests(TestCase):
    def test_paused_worker_erases_expired_payload_and_history_but_respects_lease(self):
        ModuleSwitch.objects.create(key="private_notices", enabled=False)
        bot = TelegramBot.objects.create(name="测试", telegram_id=42, enabled=True)
        connection = PrivateConnection.objects.create(
            bot=bot, owner_id=123, telegram_bot_id=42, connection_hash="a" * 64, active=True,
        )
        now = timezone.now()
        route = NoticeChannel.objects.create(
            connection=connection, channel="webhook", enabled=True, enabled_at=now, target=encrypt_text("synthetic"),
        )
        fields = dict(route=route, revision=route.revision, body=encrypt_text("合成消息"))
        old = now - timedelta(hours=2)
        expired = PrivateDelivery.objects.create(**fields, created_at=old)
        leased = PrivateDelivery.objects.create(
            **fields, created_at=old, lease_id=uuid4(), lease_until=now + timedelta(minutes=1),
        )
        pending = PrivateDelivery.objects.create(**fields)
        history = PrivateDelivery.objects.create(**fields, status="sent", finished_at=now - timedelta(days=8))
        with patch.object(deliver_private_notices, "deliver_due") as deliver:
            call_command("deliver_private_notices", "--once", stdout=StringIO())
            deliver.assert_not_called()
        self.assertFalse(PrivateDelivery.objects.filter(pk=history.pk).exists())
        expired.refresh_from_db()
        self.assertEqual((expired.status, expired.body), ("cancelled", ""))
        for task in (leased, pending):
            lease = task.lease_id
            task.refresh_from_db()
            self.assertEqual((task.status, task.body, task.lease_id), ("pending", fields["body"], lease))

    def test_paused_transport_still_receives_connection_revocations(self):
        transport = TelegramBotAPITransport("42:synthetic")
        switch = ModuleSwitch.objects.create(key="private_notices", enabled=False)
        with patch.object(transport, "_request", return_value=[]) as request:
            transport.get_updates(None, 1)
            allowed = json.loads(request.call_args.args[1]["allowed_updates"])
            self.assertIn("business_connection", allowed)
            self.assertNotIn("business_message", allowed)
            switch.delete()
            transport.get_updates(None, 1)
            self.assertIn("business_message", json.loads(request.call_args.args[1]["allowed_updates"]))

    def test_paused_channel_preserves_its_queue_without_blocking_other_channels(self):
        bot = TelegramBot.objects.create(name="测试", telegram_id=42, enabled=True)
        connection = PrivateConnection.objects.create(
            bot=bot, owner_id=123, telegram_bot_id=42, connection_hash="a" * 64, active=True,
        )
        for channel in ("bark", "webhook"):
            route = NoticeChannel.objects.create(
                connection=connection, channel=channel, enabled=True, enabled_at=timezone.now(),
                target=encrypt_text("synthetic"),
            )
            PrivateDelivery.objects.create(route=route, revision=route.revision, body=encrypt_text("合成消息"))
        master = ModuleSwitch.objects.create(key="private_notices", enabled=False)
        bark = ModuleSwitch.objects.create(key="bark", enabled=False)
        with patch("botcore.private_notices.providers.send_notice") as send:
            with patch.object(deliver_private_notices, "deliver_due") as deliver:
                call_command("deliver_private_notices", "--once", stdout=StringIO())
                deliver.assert_not_called()
            self.assertFalse(any(deliver_due().values()))
            master.delete()
            self.assertEqual(deliver_due(limit=1)["sent"], 1)
            self.assertEqual(send.call_args.kwargs["channel"], "webhook")
            pending = PrivateDelivery.objects.get(status="pending")
            self.assertEqual(pending.attempts, 0)
            self.assertIsNone(pending.lease_id)
            bark.delete()
            self.assertEqual(deliver_due(limit=1)["sent"], 1)
            self.assertEqual(send.call_args.kwargs["channel"], "bark")
