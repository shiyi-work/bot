"""从 Bot 更新一直验证到第三方投递，不接触真实 Telegram 或通知服务。"""

import json
import os
from datetime import UTC, datetime, timedelta
from itertools import count
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from botcore.bot.transport import TelegramBotAPITransport, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.crypto import decrypt_text, encrypt_text
from botcore.middleware.update import build_update_pipeline
from botcore.models import PrivateSupportTask, TelegramBot, TelegramUpdateReceipt, TelegramUser
from botcore.private_notices.delivery import deliver_due
from botcore.private_notices.models import NoticeChannel, NoticePreference, PrivateConnection, PrivateDelivery
from botcore.private_notices.preferences import configure


class IncomingTests(TestCase):
    owner = 2**54 + 27
    peer = 2**53 + 16
    identity = "test-only-connection"
    content = "样本私聊正文"

    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="1"))
        self.now = datetime(2026, 12, 14, 15, 10, 1, tzinfo=UTC)
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.send = self.enterContext(patch("botcore.private_notices.providers.send_notice"))
        self.bot = TelegramBot.objects.create(name="测试", telegram_id=777, enabled=True)
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = 777
        self.emit = Mock()
        self.handler = build_update_pipeline(handle_update, emit=self.emit)
        self.ids = count(10)
        self.connect()

    def process(self, update):
        return self.handler(update, self.transport, bot=self.bot)

    def connect(self, active=True, identity=None, owner=None, pk=None):
        self.process({
            "update_id": pk or next(self.ids),
            "business_connection": {
                "id": identity or self.identity, "user": {"id": owner or self.owner, "is_bot": False},
                "user_chat_id": owner or self.owner, "date": int(self.now.timestamp()), "is_enabled": active,
            },
        })

    def event(self, **fields):
        pk = next(self.ids)
        return {"update_id": pk, "business_message": {
            "business_connection_id": self.identity, "message_id": pk, "date": int(self.now.timestamp()),
            "from": {"id": self.peer, "is_bot": False, "first_name": "fernet:样本昵称"},
            "chat": {"id": self.peer, "type": "private"}, "text": self.content, **fields,
        }}

    def route(self, mode="private", channel="pushplus", enabled=True):
        return NoticeChannel.objects.create(
            connection=PrivateConnection.objects.get(owner_id=self.owner), channel=channel,
            mode=mode, target=encrypt_text("Synthetic_Notify_Target"), enabled=enabled,
            enabled_at=self.now - timedelta(seconds=2) if enabled else None,
        )

    def configure(self, action, value):
        return configure(bot=self.bot, telegram_bot_id=777, user_id=self.owner, action=action, value=value)

    def test_transport_and_end_to_end_private_mode_are_consent_scoped(self):
        transport = TelegramBotAPITransport("777:offline")
        with patch.object(transport, "_request", return_value=[]) as request:
            transport.get_updates(1, 5)
            self.assertEqual(json.loads(request.call_args.args[1]["allowed_updates"]), [
                "message", "callback_query", "business_connection", "business_message",
            ])
        event = self.event()
        self.process(event)
        route = self.route(enabled=False)
        self.process(self.event())
        self.assertFalse(PrivateDelivery.objects.exists())
        route.enabled = True
        route.enabled_at = self.now
        route.save()
        self.process(self.event())
        self.assertFalse(PrivateDelivery.objects.exists())
        self.now += timedelta(seconds=2)
        event = self.event()
        self.process(event)
        self.process(event)
        self.process({**event, "update_id": next(self.ids)})
        task = PrivateDelivery.objects.get()
        self.assertEqual(decrypt_text(task.body), "Telegram 有新私信")
        self.assertNotIn(self.identity, PrivateConnection.objects.get().connection_hash)
        self.assertFalse(TelegramUpdateReceipt.objects.exclude(pending_replies=[]).exists())
        self.assertFalse(TelegramUser.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.emit.assert_not_called()
        self.assertFalse(self.transport.mock_calls)
        self.assertEqual(deliver_due()["sent"], 1)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs["body"], "Telegram 有新私信")
        self.assertNotIn(str(self.peer), str(self.send.call_args))

    def test_multiple_channels_have_separate_scopes_and_only_encrypted_payloads(self):
        self.route("full")
        self.route("summary", "email")
        event = self.event(photo=[{"file_id": "synthetic-image"}], caption=self.content * 500)
        del event["business_message"]["text"]
        self.process(event)
        self.assertEqual(PrivateDelivery.objects.count(), 2)
        for task in PrivateDelivery.objects.select_related("route"):
            self.assertNotIn(self.content, task.body)
            self.assertNotIn("样本昵称", task.body)
            payload = decrypt_text(task.body)
            self.assertIn("样本昵称", payload)
            self.assertIn("图片", payload)
            self.assertNotIn("synthetic-image", payload)
            self.assertNotIn(str(self.peer), payload)
            if task.route.mode == "full":
                self.assertEqual(len(payload.splitlines()[-1]), 1000)
            else:
                self.assertNotIn(self.content, payload)

    def test_initial_connection_precedes_profile_save_without_enabling_delivery(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=None, token_ciphertext=encrypt_text("777:synthetic"))
        self.connect(owner=self.peer, identity="new-owner")
        self.assertTrue(PrivateConnection.objects.filter(owner_id=self.peer).exists())
        account, _ = configure(bot=self.bot, telegram_bot_id=777, user_id=self.peer)
        self.assertIsNone(account)
        self.transport.telegram_bot_id = 778
        self.connect(owner=self.peer + 1, identity="wrong-bot")
        self.assertFalse(PrivateConnection.objects.filter(owner_id=self.peer + 1).exists())

    def test_wrong_direction_bot_service_sender_wrong_connection_and_non_private_are_ignored(self):
        self.route()
        for field in (
            {"business_connection_id": "unknown"}, {"message_id": False}, {"date": 1},
            {"from": {"id": self.owner, "is_bot": False}}, {"sender_business_bot": {"id": 777}},
            {"from": {"id": self.peer, "is_bot": True}}, {"chat": {"id": self.peer, "type": "group"}},
            {"has_protected_content": True}, {"sender_chat": {"id": 42}},
            {"from": {"id": 777000, "is_bot": False}, "chat": {"id": 777000, "type": "private"}},
        ):
            self.process(self.event(**field))
        self.process({"update_id": next(self.ids), "edited_business_message": self.event()["business_message"]})
        self.transport.telegram_bot_id = 778
        self.process(self.event())
        self.transport.telegram_bot_id = 777
        self.connect(owner=self.peer)
        self.assertEqual(PrivateConnection.objects.count(), 1)
        with patch("botcore.private_notices.incoming.network_enabled", return_value=False):
            self.process(self.event())
        self.assertFalse(PrivateDelivery.objects.exists())

    def test_rollback_and_retry_commit_all_channels_with_same_receipt(self):
        self.route()
        self.route(channel="email")
        event = self.event()
        with patch("botcore.private_notices.incoming.encrypt_text", side_effect=["first", RuntimeError]):
            with self.assertRaises(RuntimeError):
                self.process(event)
        self.assertFalse(TelegramUpdateReceipt.objects.filter(update_id=event["update_id"]).exists())
        self.assertFalse(PrivateDelivery.objects.exists())
        self.process(event)
        self.assertEqual(PrivateDelivery.objects.count(), 2)

    def test_changes_revoke_pending_and_disconnect_clears_settings_even_offline(self):
        self.route("full")
        self.configure("include", "样本")
        self.process(self.event())
        self.connect()
        task = PrivateDelivery.objects.get()
        self.assertEqual((task.status, task.body), ("cancelled", ""))
        self.assertFalse(NoticeChannel.objects.get().enabled)
        self.connect(False, pk=9)
        self.assertTrue(PrivateConnection.objects.get().active)
        with patch.dict(os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="0"):
            self.connect(False, identity="new-inactive-connection")
        self.connect(pk=8)
        connection = PrivateConnection.objects.get()
        self.assertFalse(connection.active)
        self.assertFalse(connection.include_words)
        self.assertFalse(NoticeChannel.objects.exists())
        self.assertFalse(PrivateDelivery.objects.exists())
        self.connect(identity="new-active-connection")
        self.process(self.event())
        self.assertFalse(PrivateDelivery.objects.exists())
        self.send.assert_not_called()

    def test_keyword_exclusion_precedes_inclusion_quiet_hours_cross_midnight(self):
        self.route(enabled=True)
        self.configure("include", "alert 紧急")
        self.configure("exclude", "广告")
        self.configure("quiet", "22-8")
        self.process(self.event(text="Alert"))
        self.now += timedelta(hours=8)
        self.process(self.event(text="紧急"))
        self.now += timedelta(hours=1)
        for text in ("紧急广告", "普通内容", "ALERT", "紧急"):
            self.process(self.event(text=text))
        self.assertEqual(PrivateDelivery.objects.count(), 2)
        self.configure("include", "off")
        self.assertFalse(PrivateDelivery.objects.exclude(body="").exists())
        PrivateConnection.objects.update(exclude_words="unreadable")
        self.process(self.event())
        self.assertFalse(PrivateDelivery.objects.filter(status="pending").exists())

    @override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
    def test_overview_excludes_muted_accounts_and_never_shows_personal_fields(self):
        self.route("full")
        self.route(channel="email")
        self.process(self.event())
        deliver_due()
        self.process(self.event())
        url = reverse("private-notice-overview")
        self.assertEqual(self.client.get(url).status_code, 401)
        users = get_user_model().objects
        self.client.force_login(users.create_user("reader"))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(users.create_superuser("admin"))
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        payload = response.json()
        self.assertEqual((payload["connections"], payload["subscribers"]), (1, 1))
        self.assertTrue(payload["last_delivery_at"])
        self.assertEqual(next(row for row in payload["channels"] if row["channel"] == "pushplus"), {
            "channel": "pushplus", "enabled": 1, "sent_24h": 1, "failed_24h": 0, "pending": 1,
        })
        for secret in (self.content, str(self.owner), self.identity, "Synthetic_Notify_Target", "样本昵称"):
            self.assertNotIn(secret, str(payload))
        NoticePreference.objects.create(bot=self.bot, telegram_bot_id=777, owner_id=self.owner, rules={"private": "off"})
        self.assertEqual(self.client.get(url).json()["subscribers"], 0)
        self.assertEqual(self.client.post(url).status_code, 405)
