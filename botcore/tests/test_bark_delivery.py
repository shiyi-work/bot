"""两类 Bark 队列的归属、重放和失败隔离。"""

import json
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from botcore.bot.bark_monitoring import deliver_monitor_batch
from botcore.bot.transport import TelegramBotIdentity
from botcore.bot.tron_notification_delivery import TronNotificationDelivery
from botcore.crypto import encrypt_text
from botcore.models import (
    BarkBinding, BarkPersonalNotice, ModuleSwitch, NetworkSwitch, TelegramBot, TelegramBotUser, TelegramLoginAccount,
    TelegramUser, TronAddress, TronSubscription,
)
from botcore.modules import module_snapshot, set_module
from botcore.private_notices.models import NoticePreference
from botcore.services.bark import BarkError
from botcore.services.bark_bindings import perform_bark_action
from botcore.services.bark_personal import (
    deliver_personal_batch, private_accounts, prune_personal_notices, queue_private_notice,
)
from botcore.services.telegram_accounts import (
    TelegramAccountError, background_network_enabled, prepare_logged_in_client,
)
from botcore.tests.test_tron_notification_events import (
    RECIPIENT_HEX, FakeTransferBlockProvider, native_transfer, usdt_transfer,
)
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.scanner import scan_blocks


@patch.dict(os.environ, ENABLE_BARK_NETWORK="1", ENABLE_TELEGRAM_ACCOUNT_NETWORK="1")
class BarkDeliveryTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.bot = TelegramBot.objects.create(
            name="合成机器人", enabled=True, telegram_id=101, token_ciphertext=encrypt_text("test-token"),
        )
        self.user = TelegramUser.objects.create(telegram_id=201)
        TelegramBotUser.objects.create(bot=self.bot, user=self.user, private_seen=True)
        self.send = Mock()
        self.store = MemoryTronStore()

    def action(self, action, value=""):
        owner = {"bot": self.bot, "telegram_bot_id": 101, "telegram_user_id": 201}
        if action in ("private_on", "private_off"):
            return self.toggle(owner, action)
        return perform_bark_action(**owner, action=action, value=value)

    @staticmethod
    def toggle(owner, action):
        revision = perform_bark_action(**owner, action="status").content_revision
        return perform_bark_action(**owner, action=action, expected_version=revision)

    def bind(self):
        self.assertTrue(self.action("bind", "synthetic-bark-key").bound)
        return BarkBinding.objects.get()

    def subscribe(self):
        self.subscription = TronSubscription.objects.create(
            bot=self.bot, user=self.user, telegram_bot_id=101, transfer_started_at=self.now - timedelta(minutes=1),
            address=TronAddress.objects.create(address=hex_to_address(RECIPIENT_HEX)),
        )

    def scan(self):
        tx = {**native_transfer(), "txID": "ab" * 32}
        tx["raw_data"]["contract"].extend(usdt_transfer()["raw_data"]["contract"])
        scan_blocks(FakeTransferBlockProvider(tx, self.now), store=self.store)

    def monitor(self):
        return deliver_monitor_batch(store=self.store, send=self.send, stopping=lambda: False)

    def personal(self):
        return deliver_personal_batch(send=self.send, stopping=lambda: False)

    def test_same_transaction_uses_one_private_push_and_separate_telegram_status(self):
        self.bind()
        self.subscribe()
        self.now += timedelta(seconds=2)
        self.scan()
        self.send.side_effect = [BarkError("network_error", retryable=True), None]
        self.assertEqual(self.monitor()["retried"], 1)
        self.assertEqual(self.store.get("notifications", 1)["attempts"], 0)
        transport = Mock()
        transport.get_me.return_value = TelegramBotIdentity(101, "机器人", None)
        telegram = TronNotificationDelivery(lambda _: transport, store=self.store)
        self.assertEqual(telegram.deliver_batch(stopping=lambda: False)["sent"], 1)
        self.assertEqual(self.monitor()["sent"], 0)
        self.now += timedelta(seconds=30)
        self.assertEqual(self.monitor()["sent"], 1)
        self.assertEqual(self.monitor()["sent"], 0)
        payload = self.send.call_args.kwargs
        self.assertEqual(payload["device_key"], "synthetic-bark-key")
        self.assertIn("交易 TRX", payload["body"])
        self.assertIn("交易 USDT", payload["body"])
        self.assertEqual(transport.send_message.call_args.args, (201, payload["title"] + "\n\n" + payload["body"]))
        self.assertEqual(transport.send_message.call_count, 1)
        self.assertEqual(self.store.records("bark_notifications"), [])

    def test_rebind_or_disable_invalidates_the_queued_monitoring_message(self):
        self.bind()
        self.subscribe()
        self.now += timedelta(seconds=2)
        self.scan()
        self.action("bind", "synthetic-new-device")
        self.assertEqual(self.monitor()["cancelled"], 1)
        self.assertEqual(self.store.get("notifications", 1)["status"], "pending")
        self.send.assert_not_called()

    def test_muting_transfers_after_enqueue_cancels_only_own_bark_task(self):
        self.bind()
        self.subscribe()
        self.now += timedelta(seconds=2)
        self.scan()
        NoticePreference.objects.create(
            bot=self.bot, telegram_bot_id=101, owner_id=201, rules={"transfer": "off"},
        )
        self.assertEqual(self.monitor()["cancelled"], 1)
        self.assertEqual(self.store.get("notifications", 1)["status"], "pending")
        self.assertFalse(self.store.records("bark_notifications"))
        self.send.assert_not_called()

    def test_pending_lease_excludes_competing_worker_and_cancellation_is_rechecked(self):
        self.bind()
        self.subscribe()
        self.now += timedelta(seconds=2)
        self.scan()

        def competing(**kwargs):
            self.assertFalse(any(self.monitor().values()))
            raise BarkError("rate_limited", retryable=True)

        self.send.side_effect = competing
        self.assertEqual(self.monitor()["retried"], 1)
        self.subscription.transfer_started_at = None
        self.subscription.save()
        self.now += timedelta(seconds=40)
        self.assertEqual(self.monitor()["cancelled"], 1)
        self.send.assert_called_once()

    def test_bark_network_close_after_claim_preserves_monitoring_notice_until_resume(self):
        self.bind()
        self.subscribe()
        self.now += timedelta(seconds=2)
        self.scan()
        switch = ModuleSwitch.objects.create(key="bark", enabled=False)

        self.assertEqual(self.monitor()["skipped"], 1)
        task = self.store.get("bark_notifications", 1)
        self.assertEqual((task["status"], task["attempts"], task["lease_id"]), ("pending", 0, None))
        self.send.assert_not_called()

        switch.enabled = True
        switch.save(update_fields=["enabled"])
        self.assertEqual(self.monitor()["sent"], 1)
        self.send.assert_called_once()

    def test_bark_network_close_on_last_attempt_does_not_exhaust_monitoring_notice(self):
        self.bind()
        self.subscribe()
        self.now += timedelta(seconds=2)
        self.scan()
        self.store.atomic(lambda txn: txn.put("bark_notifications", 1, {
            **self.store.get("bark_notifications", 1), "attempts": 3,
        }))
        ModuleSwitch.objects.create(key="bark", enabled=False)

        self.assertEqual(self.monitor()["skipped"], 1)
        task = self.store.get("bark_notifications", 1)
        self.assertEqual((task["status"], task["attempts"], task["lease_id"]), ("pending", 3, None))

    def enable_inbox(self):
        self.bind()
        self.account = TelegramLoginAccount.objects.create(
            phone="synthetic", telegram_id=201, status="logged_in", session_string="synthetic-account",
        )
        self.assertTrue(self.action("private_on").private_enabled)
        self.now += timedelta(seconds=2)

    def queue_inbox(self, user=201, message_id=500):
        return queue_private_notice(
            account_id=self.account.pk, telegram_user_id=user, message_id=message_id, received_at=self.now,
        )

    def test_incoming_alert_has_no_identity_or_message_content_and_dedupes_after_delivery(self):
        self.enable_inbox()
        self.assertFalse(self.queue_inbox(user=202))
        self.assertTrue(self.queue_inbox())
        self.assertFalse(self.queue_inbox())
        self.assertEqual(self.personal()["sent"], 1)
        self.assertFalse(self.queue_inbox())
        self.send.assert_called_once_with(
            device_key="synthetic-bark-key", title="💬 Telegram 新私聊", group="Telegram",
            body=f"你收到一条新的私聊消息。\n\n⏰收到时间：{timezone.localtime(self.now):%Y-%m-%d %H:%M:%S}",
        )
        self.now += timedelta(days=2)
        prune_personal_notices()
        self.assertFalse(BarkPersonalNotice.objects.exists())

    def test_private_off_session_loss_or_identity_change_before_delivery_cancel(self):
        self.enable_inbox()
        self.assertTrue(self.queue_inbox())
        for stale in ("", BarkBinding.objects.get().version.hex):
            state = perform_bark_action(
                bot=self.bot, telegram_bot_id=101, telegram_user_id=201, action="private_off", expected_version=stale,
            )
            self.assertIn("失效", state.message)
            self.assertTrue(state.private_enabled)
        self.action("private_off")
        self.assertEqual(self.personal()["cancelled"], 1)
        self.assertFalse(self.queue_inbox(message_id=501))
        self.action("private_on")
        self.now += timedelta(seconds=1)
        self.assertTrue(self.queue_inbox(message_id=502))
        TelegramLoginAccount.objects.update(telegram_id=202)
        self.assertFalse(self.action("status").private_available)
        self.assertEqual(self.personal()["cancelled"], 1)
        self.assertFalse(private_accounts().exists())
        TelegramLoginAccount.objects.update(telegram_id=201, status="session_expired")
        self.assertFalse(private_accounts().exists())
        self.send.assert_not_called()

    def test_paused_accounts_block_private_opt_in_and_client_even_with_legacy_allow(self):
        device = self.bind()
        account = TelegramLoginAccount.objects.create(
            phone="synthetic", telegram_id=self.user.telegram_id, status="logged_in", session_string="synthetic-account",
        )
        NetworkSwitch.objects.create(key="telegram_account", enabled=True, version=4)
        # telegram_account 实时读取 accounts，停用前的菜单快照和历史网络记录都不能授权。
        with (
            module_snapshot(),
            patch("botcore.services.telegram_accounts.create_telegram_client") as factory,
            patch("botcore.services.telegram_accounts._load_credentials") as credentials,
        ):
            self.assertTrue(background_network_enabled())
            self.assertTrue(set_module("accounts", enabled=False, version=0))
            self.assertFalse(background_network_enabled())
            state = self.action("private_on")
            self.assertIn("账号模块暂不可用", state.message)
            self.assertFalse(state.private_enabled or state.private_available)
            with self.assertRaises(TelegramAccountError) as rejected:
                prepare_logged_in_client(account)
            self.assertEqual(rejected.exception.code, "network_disabled")
            credentials.assert_not_called()
            factory.assert_not_called()
        device.refresh_from_db()
        self.assertIsNone(device.private_account_id)
        self.assertIsNone(device.private_since)
        self.assertEqual(BarkBinding.objects.count(), 1)
        self.assertFalse(BarkPersonalNotice.objects.exists())
        self.assertTrue(set_module("accounts", enabled=True, version=1))
        self.assertFalse(self.action("status").private_enabled)
        self.assertTrue(self.action("private_on").private_enabled)
        self.send.assert_not_called()

    def test_account_network_pause_after_claim_releases_lease_for_immediate_delivery(self):
        self.enable_inbox()
        self.assertTrue(self.queue_inbox())
        notice = BarkPersonalNotice.objects.get()

        def disable_account_network():
            ModuleSwitch.objects.create(key="accounts", enabled=False)
            return False

        with patch(
            "botcore.services.bark_personal.background_network_enabled",
            side_effect=disable_account_network,
        ):
            self.assertEqual(self.personal()["skipped"], 1)

        notice.refresh_from_db()
        self.assertEqual(notice.attempts, 0)
        self.assertIsNone(notice.lease_id)
        self.assertLessEqual(notice.next_attempt_at, self.now)
        self.send.assert_not_called()

        ModuleSwitch.objects.filter(key="accounts").update(enabled=True)
        self.assertEqual(self.personal()["sent"], 1)
        notice.refresh_from_db()
        self.assertIsNone(notice.lease_id)
        self.assertIsNone(notice.next_attempt_at)
        self.send.assert_called_once()

    def test_private_alerts_have_one_target_even_with_duplicate_logins_and_disabled_bots(self):
        self.enable_inbox()
        TelegramLoginAccount.objects.create(
            phone="synthetic-second", telegram_id=201, status="logged_in", session_string="synthetic-account",
        )
        bot = TelegramBot.objects.create(name="新机器人", telegram_id=102, enabled=True)
        TelegramBotUser.objects.create(bot=bot, user=self.user, private_seen=True)
        owner = {"bot": bot, "telegram_bot_id": 102, "telegram_user_id": 201}
        perform_bark_action(**owner, action="bind", value="other-device")
        self.assertFalse(self.toggle(owner, "private_on").private_enabled)
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        self.assertTrue(self.toggle(owner, "private_on").private_enabled)
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=True)
        self.assertEqual(private_accounts().get().bark_binding.bot_id, bot.pk)
        self.assertFalse(self.action("status").private_enabled)

    def test_global_private_mute_stops_listener_and_does_not_release_old_alerts(self):
        self.enable_inbox()
        self.assertTrue(self.queue_inbox())
        settings = NoticePreference.objects.create(
            bot=self.bot, telegram_bot_id=101, owner_id=201, rules={"private": "off"},
        )
        self.assertFalse(private_accounts().exists())
        self.assertFalse(self.queue_inbox(message_id=501))
        self.assertIn("/notifications", self.action("status").message)
        self.now += timedelta(seconds=1)
        settings.rules = {"private": self.now.isoformat()}
        settings.save()
        self.assertTrue(private_accounts().exists())
        self.assertEqual(self.personal()["cancelled"], 1)
        self.send.assert_not_called()

    def test_muted_inbox_still_shows_test_confirmation_and_delivers_test(self):
        self.enable_inbox()
        NoticePreference.objects.create(
            bot=self.bot, telegram_bot_id=101, owner_id=201, rules={"private": "off"},
        )
        reply = self.action("test")
        self.assertIn("已加入队列", reply.message)
        self.assertIn("/notifications", reply.message)
        self.assertEqual(self.personal()["sent"], 1)
        self.assertEqual(self.send.call_args.kwargs["title"], "🔔 Bark 测试通知")

    def test_private_consent_does_not_follow_a_different_device(self):
        self.enable_inbox()
        self.assertTrue(self.queue_inbox())
        self.assertFalse(self.action("bind", "new-device-key").private_enabled)
        self.assertFalse(private_accounts().exists())
        self.assertEqual(self.personal()["cancelled"], 1)
        self.send.assert_not_called()

    def test_personal_attempt_limit_recovery_and_immediate_rejection(self):
        self.bind()
        self.action("test")
        self.action("test")
        self.assertEqual(BarkPersonalNotice.objects.count(), 1)
        self.send.side_effect = BarkError("unavailable", retryable=True)
        for delay in (30, 120, 300):
            self.assertEqual(self.personal()["retried"], 1)
            self.assertFalse(any(self.personal().values()))
            self.now += timedelta(seconds=delay)
        self.assertEqual(self.personal()["failed"], 1)
        self.assertFalse(any(self.personal().values()))
        self.action("test")
        self.send.side_effect = BarkError("rejected", retryable=False)
        self.assertEqual(self.personal()["failed"], 1)
        self.assertEqual(self.send.call_count, 5)

    def test_lease_survives_interruption_and_rechecks_bot_identity(self):
        self.bind()
        self.action("test")
        self.send.side_effect = InterruptedError
        with self.assertRaises(InterruptedError):
            self.personal()
        self.assertFalse(any(self.personal().values()))
        self.now += timedelta(seconds=61)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=102)
        self.assertEqual(self.personal()["cancelled"], 1)
        self.send.assert_called_once()

    @override_settings(TRON_REDIS_URL="redis://isolated.invalid")
    def test_one_worker_batch_sends_monitor_test_and_private_once_without_disclosing_device(self):
        self.enable_inbox()
        self.assertTrue(self.queue_inbox())
        self.action("test")
        self.subscribe()
        self.scan()
        output = StringIO()
        with (
            patch("botcore.bot.bark_monitoring.get_tron_store", return_value=self.store),
            patch("botcore.services.bark.HTTPSConnection") as https,
        ):
            response = https.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"code":200}'
            for _ in range(2):
                call_command("deliver_bark_notifications", once=True, stdout=output, stderr=output)
            requests = [json.loads(c.kwargs["body"]) for c in https.return_value.request.call_args_list]
        self.assertCountEqual([item["group"] for item in requests], ["Telegram", "Telegram", "TRON 监控"])
        self.assertTrue(all(item["device_key"] == "synthetic-bark-key" for item in requests))
        self.assertNotIn("synthetic-bark-key", output.getvalue())
        self.assertEqual(self.store.get("notifications", 1)["status"], "pending")

    @override_settings(TRON_REDIS_URL="", REDIS_URL="")
    def test_worker_disabled_or_once_never_connects_personal_account(self):
        stdout = StringIO()
        with patch("botcore.management.commands.deliver_bark_notifications.run_bark_incoming") as listener:
            with patch("botcore.management.commands.deliver_bark_notifications.network_enabled", return_value=False):
                with self.assertRaisesMessage(CommandError, "未启用"):
                    call_command("deliver_bark_notifications", stdout=stdout)
                call_command("deliver_bark_notifications", local_launcher=True, stdout=stdout)
                self.assertEqual(stdout.getvalue(), "")
            call_command("deliver_bark_notifications", once=True, stdout=stdout, stderr=StringIO())
            self.assertIn("本批 Bark 通知投递已结束", stdout.getvalue())
            listener.assert_not_called()
