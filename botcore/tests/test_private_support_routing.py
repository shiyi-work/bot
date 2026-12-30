"""通过更新入口验证客服路由、权限和任务持久化。"""

from datetime import timedelta
from itertools import count
from unittest.mock import Mock

from django.test import TestCase
from django.utils import timezone

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopRechargeDraft
from botcore.commerce.recharges import ShopReceivingAddress, ShopRechargeRequest
from botcore.models import (
    BotSupportSettings,
    PrivateSupportTask,
    SupportReplyDraft,
    SupportReplyLink,
    TelegramBot,
    TelegramBotButton,
    TelegramUpdateReceipt,
    TronSubscription,
    TronSubscriptionDraft,
)
from botcore.tests.recharge_worker import simulate_recharge_worker


class PrivateSupportRoutingTests(TestCase):
    ADDRESS = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
    USER = 51
    ADMIN = 52
    SECOND_ADMIN = 53

    def setUp(self):
        self.bot = TelegramBot.objects.create(name="客服测试", telegram_id=900, enabled=True, welcome_message="欢迎")
        self.settings = BotSupportSettings.objects.create(
            bot=self.bot, telegram_bot_id=900, admin_chat_ids=[str(self.ADMIN), str(self.SECOND_ADMIN)],
        )
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = self.bot.telegram_id
        self.update_ids = count(101)

    def message(self, text=None, *, user_id=USER, chat_type="private", chat_id=None, **fields):
        update_id = next(self.update_ids)
        message = {
            "message_id": update_id + 100,
            "from": {"id": user_id, "first_name": "客服\n测试", "username": "test_user"},
            "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type},
            **fields,
        }
        if text is not None:
            message["text"] = text
        return {"update_id": update_id, "message": message}

    def callback(self, data, *, user_id=ADMIN, message_id=501):
        update_id = next(self.update_ids)
        return {
            "update_id": update_id,
            "callback_query": {
                "id": f"callback-{update_id}",
                "data": data,
                "from": {"id": user_id},
                "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
            },
        }

    def support_link(self, *, message_id=501, user_id=USER, user_message_id=202, expires_at=None, **task_fields):
        task = PrivateSupportTask.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, receipt_id=next(self.update_ids),
            kind=PrivateSupportTask.Kind.FORWARD, chat_id=self.ADMIN,
            actor_chat_id=user_id, source_message_id=user_message_id,
            **{"status": PrivateSupportTask.Status.SENT, **task_fields},
        )
        return SupportReplyLink.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, admin_chat_id=self.ADMIN, admin_message_id=message_id,
            user_chat_id=user_id, user_message_id=user_message_id,
            forward_task=task, expires_at=expires_at or timezone.now() + timedelta(days=1),
        )

    def process(self, update):
        return handle_update(update, self.transport, self.bot)

    @property
    def last_reply(self):
        return self.transport.send_message.call_args.kwargs["text"]

    def test_forwarding_tasks_commit_with_update_receipt_and_omit_body(self):
        update = self.message("这是一条私密消息")
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.process(update)

        records = list(PrivateSupportTask.objects.order_by("chat_id"))
        self.assertEqual([task.chat_id for task in records], [self.ADMIN, self.SECOND_ADMIN])
        for task in records:
            self.assertEqual(task.kind, PrivateSupportTask.Kind.FORWARD)
            self.assertEqual(task.actor_chat_id, self.USER)
            self.assertEqual(task.source_message_id, update["message"]["message_id"])
            self.assertEqual(task.payload, {"label": "客服 测试", "username": "test_user", "content_type": "text"})
        receipt = TelegramUpdateReceipt.objects.get(bot=self.bot, update_id=update["update_id"])
        self.assertEqual(len(receipt.pending_replies), 2)
        self.assertIn("客服", receipt.pending_replies[0]["text"])
        self.assertEqual(receipt.pending_replies[1]["text"], "欢迎")

        self.transport.send_message.side_effect = None
        self.assertEqual(self.process(update).replies_sent, 2)
        self.assertEqual(self.last_reply, "欢迎")
        self.assertEqual(self.process(update).replies_sent, 0)
        self.assertEqual(PrivateSupportTask.objects.count(), 2)

    def test_telegram_update_id_can_be_reused_after_receipt_expires(self):
        original = self.message("旧的消息")
        self.process(original)
        receipts = TelegramUpdateReceipt.objects.filter(bot=self.bot, update_id=original["update_id"])
        old_receipt_id = receipts.get().pk
        receipts.update(created_at=timezone.now() - timedelta(days=8))

        replacement = self.message("新消息使用相同的 Telegram 更新编号")
        replacement["update_id"] = original["update_id"]
        self.process(replacement)
        self.process(replacement)

        self.assertNotEqual(receipts.get().pk, old_receipt_id)
        self.assertCountEqual(PrivateSupportTask.objects.filter(chat_id=self.ADMIN).values_list("source_message_id", flat=True), [
            original["message"]["message_id"], replacement["message"]["message_id"],
        ])

    def test_address_precedes_forwarding_and_only_plain_valid_exact_address_queues_lookup(self):
        display = f" {self.ADDRESS} "
        update = self.message(display)
        self.assertEqual(self.process(update).replies_sent, 1)
        self.assertEqual(self.last_reply, "欢迎")
        task = PrivateSupportTask.objects.get()
        self.assertEqual(task.kind, PrivateSupportTask.Kind.LOOKUP)
        self.assertEqual(task.payload, {"address": self.ADDRESS})
        self.assertEqual(task.chat_id, self.USER)
        self.assertEqual(self.process(update).replies_sent, 0)
        self.assertEqual(PrivateSupportTask.objects.count(), 1)

        self.process(self.message(self.ADDRESS[:-1] + "0"))
        self.assertIn("有效的 TRON 地址", self.last_reply)
        self.assertEqual(PrivateSupportTask.objects.count(), 1)

        self.process(self.message(photo=[{"file_id": "example-file"}], caption=self.ADDRESS))
        forwards = PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.FORWARD)
        self.assertEqual(forwards.count(), 2)
        for forward in forwards:
            self.assertEqual(forward.payload["content_type"], "photo")
            self.assertNotIn(self.ADDRESS, str(forward.payload))
        self.process(self.message(f"请协助查询 {self.ADDRESS}"))
        self.assertEqual(forwards.all().count(), 4)

    def test_no_admin_config_keeps_lookup_and_explains_unavailable_support(self):
        self.settings.delete()
        self.process(self.message("有人在吗"))
        self.assertIn("暂未配置客服", self.transport.send_message.call_args_list[0].kwargs["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.process(self.message(self.ADDRESS))
        self.assertEqual(PrivateSupportTask.objects.get().kind, PrivateSupportTask.Kind.LOOKUP)

    def test_commands_groups_protected_and_unsupported_content_never_queue_support(self):
        updates = (
            self.message("/id"),
            self.message("/reply 5 你好", user_id=self.ADMIN),
            self.message(self.ADDRESS, chat_type="group", chat_id=-145),
            self.message("/chatid", chat_type="group", chat_id=-145),
            self.message(self.ADDRESS, chat_id=111),
            self.message(self.ADDRESS, has_protected_content=True),
            self.message(contact={"first_name": "测试"}),
            self.message("缺少消息标识", message_id=None),
            self.message("异常消息标识", message_id=True),
        )
        for update in updates:
            with self.subTest(update_id=update["update_id"]):
                self.process(update)
                self.assertFalse(PrivateSupportTask.objects.exists())

    def test_forwarded_content_respects_admin_reply_and_ordinary_support_routes(self):
        self.process(self.message("/start"))
        link = self.support_link()
        origin = {"type": "user", "sender_user": {"id": 800}}
        self.process(self.message("/start", user_id=self.ADMIN, forward_origin=origin,
                                  reply_to_message={"message_id": link.admin_message_id}))
        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}"))
        self.process(self.message(user_id=self.ADMIN, forward_origin=origin, photo=[{"file_id": "mock"}]))
        queued = PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.REPLY).order_by("id")
        self.assertEqual([(item.chat_id, item.payload["content_type"]) for item in queued],
                         [(self.USER, "text"), (self.USER, "photo")])
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.process(self.message("需要帮助", forward_origin=origin))
        self.assertIn("用户 ID", self.last_reply)
        self.assertEqual(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.FORWARD).count(), 1)
        self.process(self.message("需要帮助"))
        self.assertEqual(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.FORWARD).count(), 3)

    def test_bark_input_never_uses_an_admin_quote_or_consumes_a_reply_draft(self):
        self.process(self.message("/start", user_id=self.ADMIN))
        link = self.support_link()
        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}"))
        self.process(self.message(
            "https://api.day.app/synthetic-test-key", user_id=self.ADMIN,
            reply_to_message={"message_id": link.admin_message_id},
        ))
        self.process(self.message("/bark", user_id=self.ADMIN))
        self.assertTrue(SupportReplyDraft.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.REPLY).exists())
        self.process(self.message("已处理", user_id=self.ADMIN))
        self.assertEqual(PrivateSupportTask.objects.get(kind=PrivateSupportTask.Kind.REPLY).chat_id, self.USER)

    def test_native_selection_keeps_admin_reply_draft_for_the_next_message(self):
        self.process(self.message("/start", user_id=self.ADMIN))
        link = self.support_link()
        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}"))
        button = TelegramBotButton.objects.create(bot=self.bot, text="查群", module="group_id")
        self.process(self.callback(f"module:{button.pk}:group_id"))
        markup = self.transport.send_message.call_args.kwargs["reply_markup"]
        request = markup["keyboard"][0][0]["request_chat"]
        self.process(self.message(user_id=self.ADMIN, chat_shared={"request_id": request["request_id"], "chat_id": -99}))
        self.assertIn("-99", self.last_reply)
        self.assertTrue(SupportReplyDraft.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.REPLY).exists())
        self.process(self.message("已处理", user_id=self.ADMIN))
        self.assertEqual(PrivateSupportTask.objects.get(kind=PrivateSupportTask.Kind.REPLY).chat_id, self.USER)

    def test_forwarded_address_does_not_consume_subscription_draft(self):
        button = TelegramBotButton.objects.create(bot=self.bot, text="监听地址", module="tron_monitor")
        self.process(self.callback(f"module:{button.pk}:tron_monitor:transfer", user_id=self.USER))
        self.process(self.message(self.ADDRESS, forward_origin={"type": "user", "sender_user": {"id": 800}}))
        self.assertTrue(TronSubscriptionDraft.objects.exists())
        self.assertFalse(TronSubscription.objects.exists())
        self.process(self.message(self.ADDRESS))
        self.assertTrue(TronSubscription.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_subscription_draft_consumes_address_before_new_routes(self):
        button = TelegramBotButton.objects.create(bot=self.bot, text="监听地址", module="tron_monitor")
        self.process(self.callback(f"module:{button.pk}:tron_monitor:transfer", user_id=self.USER))
        self.process(self.message(self.ADDRESS))
        self.assertTrue(TronSubscription.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.process(self.message(self.ADDRESS))
        self.assertEqual(PrivateSupportTask.objects.get().kind, PrivateSupportTask.Kind.LOOKUP)

    def test_support_quote_wins_and_reply_button_replaces_recharge_input(self):
        self.enterContext(simulate_recharge_worker())
        link = self.support_link()
        button = self.bot.buttons.create(module="recharge", text="充值")
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=self.bot.telegram_id, address=self.ADDRESS)
        self.process(self.callback(f"w:r:{button.pk}:trx:{self.ADDRESS}"))
        self.assertTrue(ShopRechargeDraft.objects.exists())
        self.process(self.message("ab" * 32, user_id=self.ADMIN, reply_to_message={"message_id": link.admin_message_id}))
        self.assertFalse(ShopRechargeRequest.objects.exists())
        reply = PrivateSupportTask.objects.get(kind=PrivateSupportTask.Kind.REPLY)
        self.assertEqual(reply.chat_id, self.USER)
        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}"))
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertTrue(SupportReplyDraft.objects.exists())
        self.process(self.callback(f"w:r:{button.pk}:trx:{self.ADDRESS}"))
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertTrue(ShopRechargeDraft.objects.exists())

    def test_admin_button_checks_link_and_direct_quote_takes_precedence(self):
        draft_link = self.support_link()
        quoted = self.support_link(message_id=502, user_id=56, user_message_id=203)
        data = f"support:reply:{draft_link.forward_task.reference.hex}"
        self.process(self.callback(data, message_id=quoted.admin_message_id))
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.process(self.callback(data, user_id=self.SECOND_ADMIN))
        self.assertFalse(SupportReplyDraft.objects.exists())

        self.process(self.callback(data))
        self.assertEqual(SupportReplyDraft.objects.get().link, draft_link)
        update = self.message(
            self.ADDRESS, user_id=self.ADMIN, reply_to_message={"message_id": quoted.admin_message_id},
        )
        self.process(update)
        self.process(update)
        reply = PrivateSupportTask.objects.get(kind=PrivateSupportTask.Kind.REPLY)
        self.assertEqual(reply.chat_id, quoted.user_chat_id)
        self.assertEqual(reply.actor_chat_id, self.ADMIN)
        self.assertEqual(reply.target_message_id, quoted.user_message_id)
        self.assertEqual(reply.source_message_id, update["message"]["message_id"])
        self.assertEqual(reply.payload, {"content_type": "text"})
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.LOOKUP).exists())

    def test_admin_draft_can_reply_once_with_media_and_commands_cancel(self):
        link = self.support_link()
        reply_button = f"support:reply:{link.forward_task.reference.hex}"
        self.process(self.callback(reply_button))
        self.process(self.message("/cancel", user_id=self.ADMIN))
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertIn("取消", self.last_reply)

        self.process(self.callback(reply_button))
        self.process(self.message("/start", user_id=self.ADMIN))
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertEqual(self.last_reply, "欢迎")

        self.process(self.callback(reply_button))
        self.process(self.message(self.ADDRESS, user_id=self.ADMIN, has_protected_content=True))
        self.assertEqual(SupportReplyDraft.objects.get().link, link)
        self.assertFalse(PrivateSupportTask.objects.exclude(kind=PrivateSupportTask.Kind.FORWARD).exists())
        update = self.message(user_id=self.ADMIN, voice={"file_id": "example-voice"})
        self.process(update)
        self.process(update)
        self.assertEqual(PrivateSupportTask.objects.get(kind=PrivateSupportTask.Kind.REPLY).payload, {
            "content_type": "voice",
        })
        self.assertFalse(SupportReplyDraft.objects.exists())

    def create_legacy_overlapping_drafts(self):
        link = self.support_link()
        button = TelegramBotButton.objects.create(bot=self.bot, text="监听地址", module="tron_monitor")
        self.process(self.callback(f"module:{button.pk}:tron_monitor:transfer"))
        draft = TronSubscriptionDraft.objects.get()
        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}"))
        # 旧版本可以保留两份草稿，模拟此类存量数据。
        draft.pk = None
        draft.save(force_insert=True)
        self.assertTrue(TronSubscriptionDraft.objects.exists())
        self.assertTrue(SupportReplyDraft.objects.exists())

    def test_latest_subscription_prompt_does_not_relay_address_into_old_support_reply(self):
        link = self.support_link()
        button = TelegramBotButton.objects.create(bot=self.bot, text="监听地址", module="tron_monitor")
        older_callback = self.callback(f"support:reply:{link.forward_task.reference.hex}")
        self.process(older_callback)
        self.assertTrue(SupportReplyDraft.objects.exists())

        self.process(self.callback(f"module:{button.pk}:tron_monitor:transfer"))
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertEqual(self.process(older_callback).replies_sent, 0)
        self.process(self.message(self.ADDRESS, user_id=self.ADMIN))
        self.assertEqual(TronSubscription.objects.get().user.telegram_id, self.ADMIN)
        self.process(self.message("监听后的普通文字", user_id=self.ADMIN))
        self.assertFalse(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.REPLY).exists())

    def test_latest_support_prompt_discards_own_subscription_input(self):
        link = self.support_link()
        button = TelegramBotButton.objects.create(bot=self.bot, text="监听地址", module="tron_monitor")
        self.process(self.callback(f"module:{button.pk}:tron_monitor:transfer"))
        unrelated = TronSubscriptionDraft.objects.create(
            bot=self.bot, telegram_bot_id=901, telegram_user_id=self.ADMIN, button=button,
            action="resource", expires_at=timezone.now() + timedelta(minutes=10),
        )

        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}"))
        self.assertEqual(TronSubscriptionDraft.objects.get(), unrelated)
        self.process(self.message("客服的回复", user_id=self.ADMIN))
        reply = PrivateSupportTask.objects.get(kind=PrivateSupportTask.Kind.REPLY)
        self.assertEqual(reply.chat_id, link.user_chat_id)
        self.process(self.message(self.ADDRESS, user_id=self.ADMIN))
        self.assertFalse(TronSubscription.objects.exists())
        self.assertEqual(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.REPLY).count(), 1)

    def test_legacy_overlapping_drafts_discard_ambiguous_unquoted_input(self):
        self.create_legacy_overlapping_drafts()
        self.transport.send_message.reset_mock()
        self.process(self.message(self.ADDRESS, user_id=self.ADMIN))

        self.assertIn("请重新选择", self.transport.send_message.call_args_list[0].kwargs["text"])
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertFalse(TronSubscription.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exclude(kind=PrivateSupportTask.Kind.FORWARD).exists())

    def test_cancel_clears_support_and_subscription_drafts_without_swallowing_subscription_reply(self):
        self.create_legacy_overlapping_drafts()
        self.process(self.message("/cancel", user_id=self.ADMIN))
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertIn("取消本次监听操作", self.last_reply)

    def test_start_and_cancel_only_clear_drafts_when_targeting_this_bot(self):
        self.bot.username = "support_bot"
        self.create_legacy_overlapping_drafts()
        for text in ("/cancel@other_bot", "/start@other_bot payload"):
            self.assertEqual(self.process(self.message(text, user_id=self.ADMIN)).replies_sent, 0)
            self.assertTrue(TronSubscriptionDraft.objects.exists())
            self.assertTrue(SupportReplyDraft.objects.exists())

        self.process(self.message("/CANCEL@Support_Bot", user_id=self.ADMIN))
        self.assertIn("取消本次监听操作", self.last_reply)
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.assertFalse(SupportReplyDraft.objects.exists())

        link = self.support_link(message_id=504)
        self.process(self.callback(f"support:reply:{link.forward_task.reference.hex}", message_id=504))
        self.assertTrue(SupportReplyDraft.objects.exists())
        self.process(self.message("/start referral", user_id=self.ADMIN))
        self.assertFalse(SupportReplyDraft.objects.exists())
        self.assertEqual(self.last_reply, "欢迎")

    def test_admin_links_reject_unconfirmed_expired_and_deauthorized_quotes(self):
        cases = (
            self.support_link(status=PrivateSupportTask.Status.PENDING),
            self.support_link(message_id=502, expires_at=timezone.now() - timedelta(seconds=1)),
        )
        for link in cases:
            with self.subTest(message_id=link.admin_message_id):
                self.transport.send_message.reset_mock()
                self.process(self.message(
                    "客服回复", user_id=self.ADMIN, reply_to_message={"message_id": link.admin_message_id},
                ))
                self.assertIn("无法回复", self.transport.send_message.call_args_list[0].kwargs["text"])
                self.assertFalse(PrivateSupportTask.objects.filter(kind=PrivateSupportTask.Kind.REPLY).exists())

        link = self.support_link(message_id=503)
        self.settings.admin_chat_ids = [str(self.SECOND_ADMIN)]
        self.settings.save(update_fields=["admin_chat_ids"])
        self.process(self.message("旧客服回复", user_id=self.ADMIN, reply_to_message={"message_id": link.admin_message_id}))
        self.assertIn("无法回复", self.last_reply)
        self.assertEqual(PrivateSupportTask.objects.count(), 3)
