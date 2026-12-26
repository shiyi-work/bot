"""通过完整 Telegram 更新链验证买家操作、私密输入隔离和回执重放。"""

from datetime import UTC, datetime, timedelta
from itertools import count
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from botcore.bot.reminder_input import purge_reminder_drafts
from botcore.bot.reminder_keys import PREFIX, key, parse_reminder_callback
from botcore.bot.reminder_menu import reminder_key
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopAccount, ShopOrder, ShopProduct
from botcore.middleware.update import build_update_pipeline
from botcore.models import (
    BarkSetupDraft, BotSupportSettings, ModuleSwitch, PrivateSupportTask,
    TelegramBot, TelegramUpdateReceipt, TelegramUser,
)
from botcore.subscriptions.draft_models import ReminderDraft
from botcore.subscriptions.models import SubscriptionService
from botcore.subscriptions.reminder_models import ReminderPlan, ReminderSelection
from botcore.subscriptions.reminders import create_reminder
from botcore.subscriptions.terms import activate


class ReminderMenuTests(TestCase):
    USER = 42
    BODY = "fernet:仅限本人阅读的合成测试正文"

    def setUp(self):
        self.now = datetime(2030, 8, 10, 0, 30, tzinfo=UTC)
        clock = patch.object(timezone, "now", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.bot = TelegramBot.objects.create(name="测试", telegram_id=900, enabled=True, welcome_enabled=False)
        BotSupportSettings.objects.create(bot=self.bot, telegram_bot_id=900, admin_chat_ids=["501"])
        self.account = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=900, user=TelegramUser.objects.create(telegram_id=self.USER),
        )
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=900, name="个人闹钟", key="test", kind="reminder",
        )
        self.term = self.purchase(10)
        self.updates = count(1)
        self.transport = Mock(spec=TelegramTransport, telegram_bot_id=900)
        self.emit = Mock()
        self.handler = build_update_pipeline(handle_update, emit=self.emit)

    def purchase(self, limit):
        product = ShopProduct.objects.create(
            bot=self.bot, name="日卡", currency="TRX", price_sun=1, stock=0, enabled=False,
            service=self.service, subscription_days=1, reminder_limit=limit,
        )
        order = ShopOrder(
            account=self.account, service=self.service, product=product, request_id=uuid4(), product_name="日卡",
            quantity=1, currency="TRX", unit_price_sun=1, total_sun=1, subscription_days=1, reminder_limit=limit,
        )
        activate(order, effective_at=self.now)
        return order

    def message(self, text, *, user=USER, prompt=None, **fields):
        seq = next(self.updates)
        if prompt:
            fields["reply_to_message"] = {
                "from": {"id": 900, "is_bot": True}, "text": prompt["text"], "message_id": 70,
            }
        return {"update_id": seq, "message": {
            "from": {"id": user}, "message_id": seq, "text": text, "chat": {"id": user, "type": "private"},
            **fields,
        }}

    def callback(self, data, *, user=USER, chat=None):
        seq = next(self.updates)
        return {"update_id": seq, "callback_query": {
            "id": f"cb-{seq}", "from": {"id": user}, "data": data,
            "message": {"message_id": seq, "chat": chat or {"type": "private", "id": user}},
        }}

    def execute(self, update):
        self.transport.send_message.reset_mock()
        result = self.handler(update, self.transport, bot=self.bot)
        self.assertEqual(result.replies_sent, 1)
        self.assertNotIn(self.BODY, str(self.emit.call_args_list))
        reply = self.transport.send_message.call_args.kwargs
        self.assertNotIn("reminder_detail", reply)
        self.assertNotIn("reminder_preview", reply)
        self.assertNotIn("reminder_controls", reply)
        return reply

    def buttons(self, reply):
        rows = (reply.get("reply_markup") or {}).get("inline_keyboard", [])
        controls = {b["text"]: b["callback_data"] for row in rows for b in row}
        self.assertTrue(all(len(value.encode()) <= 64 for value in controls.values()))
        self.assertNotIn(self.BODY, str(controls))
        return controls

    def choose(self, reply, label):
        controls = self.buttons(reply)
        self.assertIn(label, controls)
        return self.execute(self.callback(controls[label]))

    def home(self):
        return self.execute(self.callback(reminder_key(self.account.pk, self.service.pk)["callback_data"]))

    def prompt(self, kind="每日"):
        prompt = self.choose(self.choose(self.home(), "新建提醒"), kind)
        self.assertTrue(prompt["reply_markup"]["force_reply"])
        return prompt

    def preview(self, prompt=None, text=None):
        return self.execute(self.message(text or f"08:30 {self.BODY}", prompt=prompt or self.prompt()))

    def seed(self, minutes=60):
        return create_reminder(
            self.account.pk, self.service.pk, request_id=uuid4(), kind="daily",
            next_at=self.now + timedelta(minutes=minutes), text=self.BODY,
        )

    def test_my_subscriptions_and_command_both_work_after_delisting(self):
        button = self.bot.buttons.create(module="shop", text="商城")
        shop = self.execute(self.callback(f"module:{button.pk}:shop"))
        subscriptions = self.choose(shop, "我的订阅")
        self.assertIn("已启用 0/10", self.choose(subscriptions, "私人定时提醒")["text"])
        button.delete()
        SubscriptionService.objects.filter(pk=self.service.pk).update(enabled=False)
        ModuleSwitch.objects.create(key="products", enabled=False)
        services = self.execute(self.message("/reminders"))
        self.assertIn("新建提醒", self.buttons(self.choose(services, self.service.name)))

    def test_command_and_old_keys_respect_subscriptions_and_commerce_for_both_users(self):
        services = self.execute(self.message("/reminders"))
        entry = self.buttons(services)[self.service.name]
        buyer_menu = self.execute(self.callback(entry))
        pending = self.preview()
        self.assertIn("请从商城购买", self.execute(self.message("/reminders", user=93))["text"])
        for module in ("subscriptions", "commerce"):
            with self.subTest(module=module):
                switch = ModuleSwitch.objects.create(key=module, enabled=False)
                for user in (self.USER, 93):
                    with patch("botcore.bot.reminder_menu._services") as rendered:
                        response = self.execute(self.message("/reminders", user=user))
                    rendered.assert_not_called()
                    self.assertNotIn(self.service.name, response["text"])
                    self.assertIn("已停用", response["text"])
                    self.assertIn(PREFIX, response["text"])
                    self.assertFalse(self.buttons(response))
                for result in (
                    self.execute(self.callback(entry)), self.choose(buyer_menu, "新建提醒"),
                    self.choose(pending, "确认保存"),
                ):
                    self.assertIn("已停用", result["text"])
                    self.assertFalse(self.buttons(result))
                switch.delete()
        self.assertFalse(ReminderPlan.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_clear_all_pending_inputs_and_protect_misplaced_reminder_text(self):
        prompt = self.prompt()
        BarkSetupDraft.objects.create(
            bot=self.bot, telegram_bot_id=900, user=self.account.user, activated=True,
            expires_at=self.now + timedelta(minutes=10),
        )
        cancelled = self.execute(self.message("/cancel"))
        self.assertIn("已取消提醒输入", cancelled["text"])
        self.assertIn("已取消 Bark", cancelled["text"])
        self.assertFalse(ReminderDraft.objects.exists())
        self.assertFalse(BarkSetupDraft.objects.exists())
        self.assertIn("失效", self.preview(prompt)["text"])
        misplaced = self.message("", photo=[{"file_id": "test"}], caption=f"/reminders {self.BODY}")
        self.assertIn("失效", self.execute(misplaced)["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_expired_edit_preview_is_not_resent_after_another_menu_deletes_plan(self):
        self.seed()
        home = self.home()
        detail = self.choose(home, next(k for k in self.buttons(home) if k.startswith("#")))
        prompt = self.choose(self.choose(detail, "修改提醒"), "每日")
        update = self.message(f"09:30 {self.BODY}", prompt=prompt)
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(update, self.transport, bot=self.bot)
        self.transport.send_message.side_effect = None
        self.choose(self.choose(detail, "删除提醒"), "确认删除")
        response = self.execute(update)
        self.assertIn("失效", response["text"])
        self.assertNotIn(self.BODY, response["text"])

    def test_add_preview_replay_private_detail_edit_pause_resume_delete(self):
        prompt = self.prompt()
        incoming = self.message(f"08:30 {self.BODY}", prompt=prompt)
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(incoming, self.transport, bot=self.bot)
        pending = TelegramUpdateReceipt.objects.get(update_id=incoming["update_id"]).pending_replies
        self.assertNotIn(self.BODY, str(pending))
        self.assertNotIn(self.BODY, ReminderDraft.objects.get().text_ciphertext)
        self.assertFalse(ReminderPlan.objects.exists())
        self.transport.send_message.side_effect = None
        preview = self.execute(incoming)
        self.assertIn("2030-08-11 08:30", preview["text"])
        self.assertIn("北京时间", preview["text"])
        self.assertIn(self.BODY, preview["text"])
        confirm = self.buttons(preview)["确认保存"]
        update = self.callback(confirm)
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(update, self.transport, bot=self.bot)
        self.transport.send_message.side_effect = None
        result = self.execute(update)
        self.assertIn("已创建", result["text"])
        self.assertEqual(self.handler(update, self.transport, bot=self.bot).replies_sent, 0)
        self.assertIn("失效", self.execute(self.callback(confirm))["text"])
        plan = ReminderPlan.objects.get()
        self.assertEqual(plan.text, self.BODY)
        self.assertEqual(plan.next_at, self.now + timedelta(days=1))
        self.assertFalse(ReminderDraft.objects.exists())
        detail = self.choose(result, "查看提醒")
        self.assertIn(self.BODY, detail["text"])
        paused = self.choose(detail, "暂停")
        self.assertIn("失效", self.choose(detail, "暂停")["text"])
        edit = self.choose(self.choose(paused, "修改提醒"), "每周")
        preview = self.preview(edit, "周六 08:29 改后内容")
        self.assertIn("2030-08-17 08:29", preview["text"])
        saved = self.choose(preview, "确认保存")
        plan.refresh_from_db()
        self.assertEqual((plan.kind, plan.status, plan.text), ("weekly", "paused", "改后内容"))
        resumed = self.choose(self.choose(saved, "查看提醒"), "恢复")
        self.assertIn("启用", resumed["text"])
        confirm_delete = self.choose(resumed, "删除提醒")
        self.assertIn("保留", self.buttons(confirm_delete))
        self.assertIn("已启用 0/10", self.choose(confirm_delete, "确认删除")["text"])
        plan.refresh_from_db()
        self.assertEqual((plan.status, plan.text), ("deleted", ""))
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_late_input_cancelled_expired_or_invalid_cannot_reach_support_or_commands(self):
        previous = self.prompt("一次性")
        cancelled = self.execute(self.message("/cancel", prompt=previous))
        self.assertIn("取消", cancelled["text"])
        self.assertIn("失效", self.preview(cancelled)["text"])
        self.assertIn("失效", self.preview(previous)["text"])
        prompt = self.prompt("一次性")
        self.assertIn("最新", self.preview(previous)["text"])
        for update in [
            self.message("2030-08-10 08:29 无效", prompt=prompt),
            self.message(f"/id {self.BODY}", prompt=prompt),
            self.message(f"/notify {self.BODY}", prompt=prompt),
            self.message(f"/cdk {self.BODY}", prompt=prompt),
            self.message("2030-08-10 21:31 https://api.day.app/test", prompt=prompt),
            self.message("2030-08-10 21:31 " + "文" * 1001, prompt=prompt),
            self.message("", photo=[{"file_id": "test"}], caption=self.BODY, prompt=prompt),
            self.message(f"2030-08-10 21:31 {self.BODY}", forward_origin={"type": "hidden_user"}, prompt=prompt),
        ]:
            with self.subTest(seq=update["update_id"]):
                self.assertIn("输入无效", self.execute(update)["text"])
        self.assertIn("最新", self.execute(self.message(self.BODY))["text"])
        preview = self.preview(prompt, f"2030-08-10 21:31 {self.BODY}")
        self.clock.return_value += timedelta(minutes=11)
        self.assertEqual(purge_reminder_drafts(), 1)
        self.assertFalse(ReminderDraft.objects.exclude(text_ciphertext="").exists())
        expired = self.execute(self.message(self.BODY))
        self.assertIn("失效", expired["text"])
        self.assertIn("失效", self.preview(expired)["text"])
        self.assertIn("失效", self.preview(prompt)["text"])
        self.assertIn("失效", self.choose(preview, "确认保存")["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ReminderPlan.objects.exists())
        self.assertIn("转交客服", self.execute(self.message("普通消息"))["text"])

    def test_once_and_stale_cancel_do_not_cancel_a_new_draft(self):
        old_prompt = self.prompt()
        first = self.preview(old_prompt)
        new_prompt = self.prompt("一次性")
        self.assertIn("最新", self.execute(self.message("/cancel", prompt=old_prompt))["text"])
        second = self.preview(new_prompt, "2030-08-10 09:15 一次性测试")
        self.assertIn("失效", self.choose(first, "取消编辑")["text"])
        self.choose(second, "确认保存")
        plan = ReminderPlan.objects.get()
        self.assertEqual((plan.kind, plan.next_at), ("once", self.now + timedelta(minutes=45)))
        third = self.preview()
        self.assertIn("取消", self.choose(third, "取消编辑")["text"])
        self.assertIn("失效", self.choose(third, "确认保存")["text"])
        self.assertEqual(ReminderPlan.objects.count(), 1)

    def test_declining_quota_paging_and_concurrent_choice(self):
        plans = [self.seed(minutes=i + 1) for i in range(7)]
        self.purchase(2)
        home = self.home()
        self.assertIn("预计暂停 5 条", home["text"])
        self.assertIn("上一页", self.buttons(self.choose(home, "下一页")))
        first = self.choose(home, "选择降额保留项")
        last = self.choose(first, "下一页")
        last_choice = next(k for k in self.buttons(last) if k.startswith("○"))
        response = self.choose(last, last_choice)
        self.assertIn("已选 1/2", response["text"])
        self.assertIn("失效", self.choose(last, last_choice)["text"])
        self.assertEqual(ReminderSelection.objects.get(applied_at=None).plan_ids, [plans[-1].pk])
        previous = self.choose(response, "上一页")
        choose_first = next(k for k in self.buttons(previous) if k.startswith("○"))
        response = self.choose(previous, choose_first)
        self.assertIn("已选 2/2", response["text"])
        choose_another = next(k for k in self.buttons(response) if k.startswith("○"))
        self.assertIn("额度", self.choose(response, choose_another)["text"])
        self.clock.return_value += timedelta(days=1)
        self.assertIn("已启用 2/2", self.home()["text"])
        self.assertEqual(
            set(ReminderPlan.objects.filter(status="active").values_list("pk", flat=True)),
            {plans[0].pk, plans[-1].pk},
        )
        self.assertIn("已满", self.choose(self.home(), "新建提醒")["text"])

    def test_tenant_scope_inactive_modules_and_renewal_boundary(self):
        active = self.home()
        old_create = self.buttons(active)["新建提醒"]
        prompt = self.prompt()
        preview = self.preview(prompt)
        save = self.buttons(preview)["确认保存"]
        self.assertIn("失效", self.execute(self.callback(save, user=99))["text"])
        self.assertIn("失效", self.execute(self.callback(old_create, user=99))["text"])
        self.assertIn("失效", self.preview_for_other_user(prompt)["text"])
        group = self.callback(save, chat={"id": -77, "type": "group"})
        self.assertEqual(self.handler(group, self.transport, bot=self.bot).replies_sent, 0)
        self.transport.telegram_bot_id = 901
        self.assertIn("失效", self.execute(self.callback(save))["text"])
        self.assertIn("失效", self.preview(prompt)["text"])
        self.transport.telegram_bot_id = 900
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ReminderPlan.objects.exists())
        switch = ModuleSwitch.objects.create(key="commerce", enabled=False, version=1)
        self.assertIn("停用", self.execute(self.callback(save))["text"])
        self.assertIn("失效", self.preview(prompt)["text"])
        switch.delete()
        self.clock.return_value += timedelta(days=1)
        self.assertIn("已到期", self.home()["text"])
        self.assertIn("已结束", self.execute(self.callback(old_create))["text"])
        self.assertIn("失效", self.execute(self.callback(save))["text"])
        self.assertFalse(ReminderPlan.objects.exists())

    def preview_for_other_user(self, prompt):
        return self.execute(self.message(f"10:11 {self.BODY}", user=99, prompt=prompt))

    def test_expired_account_can_view_and_delete_but_cannot_use_old_paid_buttons(self):
        self.seed()
        home = self.home()
        detail = self.choose(home, next(k for k in self.buttons(home) if k.startswith("#")))
        confirmation = self.choose(detail, "删除提醒")
        self.clock.return_value += timedelta(days=1)
        self.assertIn("已结束", self.choose(detail, "暂停")["text"])
        self.assertIn("失效", self.choose(detail, "删除提醒")["text"])
        self.assertIn("失效", self.choose(confirmation, "确认删除")["text"])
        expired = self.home()
        detail = self.choose(expired, next(k for k in self.buttons(expired) if k.startswith("#")))
        self.assertIn(self.BODY, detail["text"])
        self.assertNotIn("修改提醒", self.buttons(detail))
        self.choose(self.choose(detail, "删除提醒"), "确认删除")
        self.assertEqual(ReminderPlan.objects.get().status, "deleted")

    def test_delete_confirmation_cannot_cross_terms_or_second_expiry(self):
        self.seed(minutes=60 * 24 * 4)
        first = self.home()
        detail = self.choose(first, next(k for k in self.buttons(first) if k.startswith("#")))
        active_confirmation = self.choose(detail, "删除提醒")
        self.purchase(10)
        self.clock.return_value += timedelta(days=1)
        self.assertIn("失效", self.choose(active_confirmation, "确认删除")["text"])
        self.clock.return_value += timedelta(days=1)
        expired = self.home()
        detail = self.choose(expired, next(k for k in self.buttons(expired) if k.startswith("#")))
        expired_confirmation = self.choose(detail, "删除提醒")
        self.purchase(10)
        self.assertIn("失效", self.choose(expired_confirmation, "确认删除")["text"])
        self.clock.return_value += timedelta(days=1)
        self.assertIn("失效", self.choose(expired_confirmation, "确认删除")["text"])
        self.assertEqual(ReminderPlan.objects.get().status, "active")

    def test_expired_draft_only_shields_late_replies_and_never_swallows_fresh_command(self):
        for command, expected in (("/id", "用户 ID"), ("/cdk", "完整兑换码"), ("/bark", "设备")):
            with self.subTest(command=command):
                prompt = self.prompt()
                self.clock.return_value += timedelta(minutes=11)
                purge_reminder_drafts()
                late = self.execute(self.message(f"{command} {self.BODY}", prompt=prompt))
                self.assertIn("失效", late["text"])
                self.assertNotIn(self.BODY, late["text"])
                self.prompt()
                self.clock.return_value += timedelta(minutes=11)
                purge_reminder_drafts()
                self.assertIn(expected, self.execute(self.message(command))["text"])
                self.assertFalse(ReminderDraft.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_failed_command_response_replays_without_service_names_after_disable(self):
        update = self.message("/reminders")
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(update, self.transport, bot=self.bot)
        ModuleSwitch.objects.create(key="commerce", enabled=False)
        self.transport.send_message.side_effect = None
        replay = self.execute(update)
        self.assertIn("已停用", replay["text"])
        self.assertNotIn(self.service.name, str(replay))
        self.assertFalse(self.buttons(replay))

    def test_encrypted_preview_not_replayed_after_module_disabled(self):
        update = self.message(f"09:30 {self.BODY}", prompt=self.prompt())
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(update, self.transport, bot=self.bot)
        ModuleSwitch.objects.create(key="subscriptions", enabled=False)
        self.transport.send_message.side_effect = None
        self.assertNotIn(self.BODY, self.execute(update)["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_old_prompt_cannot_authorize_input_after_switch_or_bot_rebind(self):
        prompt = self.prompt()
        ModuleSwitch.objects.create(key="subscriptions", enabled=True, version=2)
        self.assertIn("失效", self.preview(prompt)["text"])
        prompt = self.prompt()
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=901)
        self.assertIn("失效", self.preview(prompt)["text"])
        self.assertNotIn("新建提醒", self.buttons(self.home()))
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_delivery_quote_and_old_detail_cannot_leak_to_support_or_replay_deleted_body(self):
        self.seed()
        home = self.home()
        detail_key = next(value for label, value in self.buttons(home).items() if label.startswith("#"))
        detail = self.execute(self.callback(detail_key))
        for prompt in (detail, {"text": f"{PREFIX}\n{self.BODY}"}):
            self.assertIn("失效", self.execute(self.message("私密回复", prompt=prompt))["text"])
        update = self.callback(detail_key)
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.handler(update, self.transport, bot=self.bot)
        self.transport.send_message.side_effect = None
        self.choose(self.choose(detail, "删除提醒"), "确认删除")
        self.assertNotIn(self.BODY, self.execute(update)["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_original_term_confirmation_expires_even_after_early_renewal(self):
        first = self.home()
        self.purchase(5)
        self.clock.return_value = self.term.subscription_expires_at - timedelta(seconds=30)
        preview = self.preview()
        self.clock.return_value = self.term.subscription_expires_at
        self.assertIn("已启用 0/5", self.home()["text"])
        self.assertIn("已结束", self.choose(first, "新建提醒")["text"])
        self.assertIn("失效", self.choose(preview, "确认保存")["text"])
        self.assertFalse(ReminderPlan.objects.exists())

    def test_full_width_identifiers_fit_and_bad_inputs_are_ignored(self):
        largest = MAX_TELEGRAM_IDENTIFIER
        data = key("切换", "toggle", largest, largest, largest, largest, largest)["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)
        self.assertEqual(parse_reminder_callback(self.callback(data)).term_id, largest)
        for value in (data + "xx", "rm:save:bad", "rm:toggle:1", "rm:toggle:" + "_" * 54):
            self.assertIsNone(parse_reminder_callback(self.callback(value)))
