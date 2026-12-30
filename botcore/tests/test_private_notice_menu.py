"""从 Telegram 更新入口验证通知授权、操作隔离和回执重放。"""

import os
from itertools import count
from unittest.mock import Mock, patch

from django.test import TestCase

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.crypto import decrypt_text
from botcore.middleware.update import build_update_pipeline
from botcore.models import BotSupportSettings, PrivateSupportTask, TelegramBot, TelegramUpdateReceipt
from botcore.private_notices.models import NoticeChannel, PrivateConnection, PrivateDelivery


@patch.dict(os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="1")
class PrivateNoticeMenuTests(TestCase):
    owner = 2**40 + 17
    key = "Synthetic_PushPlus_Key"
    keyword = "合成筛选条件"

    def setUp(self):
        self.bot = TelegramBot.objects.create(name="通知测试", username="NoticeBot", telegram_id=333, enabled=True)
        BotSupportSettings.objects.create(bot=self.bot, telegram_bot_id=333, admin_chat_ids=["51"])
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = 333
        self.emit = Mock()
        self.handler = build_update_pipeline(handle_update, emit=self.emit)
        self.ids = count(1)
        self.connection = PrivateConnection.objects.create(
            bot=self.bot, telegram_bot_id=333, owner_id=self.owner, active=True, connection_hash="a" * 64,
        )

    def command(self, text, **fields):
        pk = next(self.ids)
        return {
            "update_id": pk,
            "message": {
                "message_id": pk, "from": {"id": self.owner, "is_bot": False},
                "chat": {"type": "private", "id": self.owner}, "text": text, **fields,
            },
        }

    def click(self, data, *, sender=None):
        pk = next(self.ids)
        actor = sender or self.owner
        return {
            "update_id": pk,
            "callback_query": {
                "id": f"test-{pk}", "data": data, "from": {"id": actor, "is_bot": False},
                "message": {"message_id": pk, "chat": {"type": "private", "id": actor}},
            },
        }

    def process(self, update):
        self.transport.send_message.reset_mock()
        self.handler(update, self.transport, bot=self.bot)
        self.transport.send_message.assert_called_once()
        reply = self.transport.send_message.call_args.kwargs
        for value in (self.key, self.keyword):
            self.assertNotIn(value, str(reply))
            self.assertNotIn(value, str(self.emit.call_args_list))
        rows = (reply["reply_markup"] or {}).get("inline_keyboard", [])
        self.buttons = {button["text"]: button["callback_data"] for row in rows for button in row}
        for data in self.buttons.values():
            self.assertLessEqual(len(data.encode()), 64)
            self.assertTrue(data.startswith(("pn:", "ns:")))
        return reply["text"]

    def select(self, name):
        return self.process(self.click(self.buttons[name]))

    def bind(self):
        return self.process(self.command(f"/notify bind pushplus {self.key}"))

    def test_connection_and_direct_private_command_required(self):
        self.process(self.command(f"/notify bind pushplus {self.key}", chat={"type": "group", "id": -51}))
        self.process(self.command(f"/notify bind pushplus {self.key}", forward_origin={"type": "hidden_user"}))
        self.process(self.command(f"/notify bind unknown {self.key}"))
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(NoticeChannel.objects.exists())
        self.connection.delete()
        self.assertIn("聊天自动化", self.bind())
        self.assertFalse(NoticeChannel.objects.exists())
        self.assertFalse(self.buttons)

    def test_home_points_to_notification_management_and_respects_master_switch(self):
        text = self.process(self.command("/notify"))
        self.assertIn("/notifications", text)
        self.assertNotIn("私聊总开关已关闭", text)
        self.process(self.command("/notifications"))
        self.select(next(name for name in self.buttons if "私聊" in name and "关闭" in name))
        self.assertIn("私聊总开关已关闭", self.process(self.click("ns:channels")))
        self.assertIn("私聊总开关已关闭", self.process(self.command("/notify")))
        self.assertIn("私聊总开关已关闭", self.select("PushPlus · 未绑定"))
        with patch("botcore.private_notices.menu.network_enabled", return_value=False):
            self.select("返回私聊通知")
            self.assertIn("尚未启用", self.select("PushPlus · 未绑定"))

    def test_bind_and_opt_in_commit_with_receipts_without_exposing_target(self):
        update = self.command(f"/Notify@NoticeBot bind pushplus {self.key}")
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(update, self.transport, bot=self.bot)
        route = NoticeChannel.objects.get()
        self.assertEqual(decrypt_text(route.target), self.key)
        self.assertFalse(route.enabled)
        self.assertEqual(route.mode, "private")
        self.assertNotIn(self.key, str(TelegramUpdateReceipt.objects.get().pending_replies))
        self.transport.send_message.side_effect = None
        self.process(update)
        self.assertEqual(NoticeChannel.objects.get().revision, route.revision)
        self.assertIn("不含发件人", self.select("隐私"))
        self.assertFalse(NoticeChannel.objects.get().enabled)
        consent = self.click(self.buttons["同意并开启隐私提醒"])
        self.process(consent)
        self.assertTrue(NoticeChannel.objects.get().enabled)
        self.assertEqual(self.handler(consent, self.transport, bot=self.bot).replies_sent, 0)
        self.select("暂停通知")
        self.assertFalse(NoticeChannel.objects.get().enabled)
        self.assertFalse(PrivateDelivery.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_channel_modes_disclose_fields_and_require_a_second_click(self):
        self.bind()
        for name, expected, detail in (("摘要", "summary", "发件人显示名"), ("正文", "full", "1000")):
            text = self.select(name)
            self.assertIn("PushPlus", text)
            self.assertIn(detail, text)
            self.assertIn("7 天", text)
            self.assertFalse(NoticeChannel.objects.get().enabled)
            self.select(f"同意并开启{name}提醒")
            self.assertEqual(NoticeChannel.objects.get().mode, expected)
            self.select("暂停通知")
        self.select("解绑渠道")
        self.assertTrue(NoticeChannel.objects.exists())
        self.select("确认解绑")
        self.assertFalse(NoticeChannel.objects.exists())

    def test_signed_consent_is_scoped_to_owner_bot_action_and_revision(self):
        self.bind()
        self.select("正文")
        data = self.buttons["同意并开启正文提醒"]
        self.assertIn("失效", self.process(self.click(data, sender=self.owner + 1)))
        self.assertIn("失效", self.process(self.click(data.replace(":okfull:", ":remove:"))))
        self.transport.telegram_bot_id = 334
        self.assertIn("失效", self.process(self.click(data)))
        self.transport.telegram_bot_id = 333
        self.process(self.command("/notify bind pushplus Different_Synthetic_Key"))
        self.process(self.click(data))
        self.assertFalse(NoticeChannel.objects.get().enabled)

    def test_preconfigured_destinations_and_offline_removal(self):
        self.process(self.command("/notify"))
        for name in ("邮件", "Webhook"):
            self.assertIn("预设目标", self.select(f"{name} · 未绑定"))
            self.select("返回私聊通知")
        self.bind()
        self.select("隐私")
        self.select("同意并开启隐私提醒")
        with patch("botcore.private_notices.menu.network_enabled", return_value=False):
            self.process(self.command("/notify"))
            self.select("PushPlus · 隐私")
            self.assertNotIn("发送测试通知", self.buttons)
            self.select("暂停通知")
            self.select("解绑渠道")
            self.select("确认解绑")
        self.assertFalse(NoticeChannel.objects.exists())

    def test_rules_history_test_and_clear_are_private(self):
        self.process(self.command("/notify"))
        self.assertIn("bind pushplus", self.select("PushPlus · 未绑定"))
        self.bind()
        test = self.click(self.buttons["发送测试通知"])
        self.process(test)
        self.assertEqual(self.handler(test, self.transport, bot=self.bot).replies_sent, 0)
        self.assertTrue(PrivateDelivery.objects.get().is_test)
        self.select("返回私聊通知")
        self.assertIn("PushPlus 测试", self.select("通知记录"))
        self.select("返回私聊通知")
        self.assertIn("/notify include", self.select("关键词与免打扰"))
        self.process(self.command(f"/notify include {self.keyword}"))
        self.process(self.command("/notify exclude 广告"))
        self.process(self.command("/notify quiet 22-8"))
        self.connection.refresh_from_db()
        self.assertIn(self.keyword, decrypt_text(self.connection.include_words))
        self.assertIn("广告", decrypt_text(self.connection.exclude_words))
        self.assertEqual((self.connection.quiet_start, self.connection.quiet_end), (22, 8))
        self.select("返回私聊通知")
        self.select("清除私聊通知设置")
        self.assertTrue(NoticeChannel.objects.exists())
        self.select("确认清除全部")
        self.connection.refresh_from_db()
        self.assertFalse(self.connection.include_words)
        self.assertIsNone(self.connection.quiet_start)
        self.assertFalse(NoticeChannel.objects.exists())
        self.assertFalse(PrivateDelivery.objects.exists())

    def test_recent_records_are_limited_to_current_owner_and_hide_payload(self):
        self.bind()
        mine = NoticeChannel.objects.get()
        other = PrivateConnection.objects.create(
            bot=self.bot, telegram_bot_id=333, owner_id=self.owner + 1, active=True, connection_hash="b" * 64,
        )
        theirs = other.channels.create(channel="email", target=mine.target)
        theirs.deliveries.create(revision=theirs.revision, is_test=True)
        mine.deliveries.create(revision=mine.revision, body=mine.target)
        self.select("返回私聊通知")
        text = self.select("通知记录")
        self.assertIn("PushPlus 私信", text)
        self.assertNotIn("邮件", text)
        self.assertNotIn(mine.target, text)
