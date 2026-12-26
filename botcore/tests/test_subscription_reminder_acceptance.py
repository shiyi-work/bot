"""用合成买家、可控时钟和假传输核对提醒从购买、录入到投递的结果。"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import count
from unittest.mock import Mock, call
from uuid import uuid4

from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from botcore.bot.reminder_menu import reminder_key
from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopAccount
from botcore.commerce.services import ShopError, ShopOwner, credit_balance, place_order
from botcore.middleware.update import build_update_pipeline
from botcore.models import BotSupportSettings, PrivateSupportTask, TelegramUpdateReceipt, TelegramUser
from botcore.subscriptions import reminder_delivery as delivery
from botcore.subscriptions.reminder_models import ReminderDelivery, ReminderPlan, ReminderSelection
from botcore.subscriptions.reminders import (
    ReminderError, delete_reminder, edit_reminder, pause_reminder, reminder_state, resume_reminder, select_reminders,
)
from botcore.tests import test_subscription_reminders as base


class PaidReminderFixture(base.ReminderFixture):
    def term(self, start, limit):
        # 首笔购买也经过余额结账，菜单、权益和流水均使用同一笔订单。
        self.assertEqual((start, limit), (self.clock.return_value, self.product.reminder_limit))
        self.owner = self.fund(self.account)
        return self.buy(self.owner)

    def fund(self, account):
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, account.user.telegram_id)
        credit_balance(owner, currency="TRX", amount_sun=5, reference=str(uuid4()))
        return owner

    def buy(self, owner):
        return place_order(
            owner, product_id=self.product.pk, quantity=1, request_id=uuid4(),
            expected_product_name=self.product.name, expected_currency="TRX", expected_price_sun=1,
            expected_subscription_days=1, expected_service_id=self.service.pk, expected_reminder_limit=5,
        )


class ReminderInputAcceptanceTests(PaidReminderFixture, TestCase):
    start = datetime(2030, 1, 6, 15, 59, tzinfo=UTC)
    due = datetime(2030, 1, 6, 16, 1, tzinfo=UTC)
    cutoff = start + timedelta(days=1)

    def setUp(self):
        super().setUp()
        self.updates = count(1)
        self.chat = Mock(spec=TelegramTransport, telegram_bot_id=self.bot.telegram_id)
        self.emit = Mock()
        self.dispatch = build_update_pipeline(handle_update, emit=self.emit)

    def receive(self, *, user=None, callback=None, prompt=None, **fields):
        seq = next(self.updates)
        recipient = user or self.user.telegram_id
        message = {"message_id": seq, "chat": {"id": recipient, "type": "private"}}
        if callback:
            payload = {"callback_query": {
                "from": {"id": recipient}, "id": f"cb-{seq}", "message": message, "data": callback,
            }}
        else:
            if prompt:
                fields["reply_to_message"] = {
                    "message_id": 70, "from": {"is_bot": True, "id": self.bot.telegram_id}, "text": prompt["text"],
                }
            payload = {"message": {**message, "from": {"id": recipient}, **fields}}
        update = {"update_id": seq, **payload}
        self.assertEqual(self.dispatch(update, self.chat, bot=self.bot).replies_sent, 1)
        self.assertEqual(self.dispatch(update, self.chat, bot=self.bot).replies_sent, 0)
        reply = self.chat.send_message.call_args.kwargs
        self.assertEqual(reply["chat_id"], recipient)
        return reply

    def click(self, reply, label, *, user=None):
        keys = reply["reply_markup"]["inline_keyboard"]
        data = next(b["callback_data"] for row in keys for b in row if b["text"] == label)
        return self.receive(callback=data, user=user)

    def prompt(self, kind):
        home = self.receive(callback=reminder_key(*self.scope)["callback_data"])
        return self.click(self.click(home, "新建提醒"), kind)

    def test_beijing_sunday_to_monday_preview_matches_utc_delivery_in_each_timezone(self):
        cases = [
            ("一次性", "2030-01-07 00:01", "UTC", None),
            ("每日", "00:01", "America/Los_Angeles", 1),
            ("每周", "周一 00:01", "Pacific/Auckland", 7),
        ]
        for kind, schedule, zone, _ in cases:
            with self.subTest(kind=kind), timezone.override(zone):
                prompt = self.prompt(kind)
                preview = self.receive(prompt=prompt, text=f"{schedule} {kind}")
                self.assertIn("下次计划时间（北京时间）：2030-01-07 00:01", preview["text"])
                self.assertIn("已创建", self.click(preview, "确认保存")["text"])
        self.assertEqual(self.tick(self.due - timedelta(microseconds=1))["sent"], 0)
        self.assertEqual(self.tick(self.due)["sent"], 3)
        self.assertEqual(self.tick(self.due)["sent"], 0)
        self.assertCountEqual(self.send.call_args_list, [
            call(self.user.telegram_id, f"【私人定时提醒】\n{kind}") for kind, *_ in cases
        ])
        for kind, _, _, days in cases:
            plan = next(p for p in self.state().plans if p.text == kind)
            record = plan.deliveries.get()
            self.assertEqual((record.scheduled_at, record.requested_at), (self.due, self.due))
            if days:
                self.assertEqual(plan.next_at, self.due + timedelta(days=days))
            else:
                self.assertEqual(plan.status, "ended")

    def test_share_cancel_expiry_old_keyboard_and_replay_keep_text_with_buyer(self):
        body = "仅限合成买家的提醒正文"
        BotSupportSettings.objects.create(bot=self.bot, telegram_bot_id=self.bot.telegram_id, admin_chat_ids=["501"])
        button = self.bot.buttons.create(module="user_id", placement="keyboard", text="分享用户")
        keyboard = self.receive(text=button.text)["reply_markup"]["keyboard"]
        share = {"request_id": keyboard[0][0]["request_users"]["request_id"], "users": [{"user_id": 998}]}

        def check_receipt(**_kwargs):
            # 发送前读取回执，避免只检查已成功清空的队列。
            pending = TelegramUpdateReceipt.objects.exclude(pending_replies=[]).values_list("pending_replies", flat=True)
            self.assertNotIn(body, str(list(pending)))

        self.chat.send_message.side_effect = check_receipt
        prompt = self.prompt("每日")
        self.assertIn("最新", self.receive(users_shared=share)["text"])
        preview = self.receive(prompt=prompt, text=f"00:30 {body}")
        self.assertIn(body, preview["text"])
        self.assertIn("失效", self.click(preview, "确认保存", user=999)["text"])
        self.assertIn("取消", self.click(preview, "取消编辑")["text"])
        self.assertIn("998", self.receive(users_shared=share)["text"])
        self.assertIn("失效", self.receive(prompt=prompt, text=body)["text"])
        second = self.prompt("每周")
        self.assertIn("失效", self.click(preview, "确认保存")["text"])
        self.clock.return_value += timedelta(minutes=11)
        self.assertIn("失效", self.receive(prompt=second, text=f"周一 00:30 {body}")["text"])
        replies = [item.kwargs for item in self.chat.send_message.call_args_list]
        self.assertEqual(Counter(reply["chat_id"] for reply in replies), {self.user.telegram_id: 14, 999: 1})
        self.assertEqual([reply for reply in replies if body in str(reply)], [preview])
        self.chat.edit_message_text.assert_not_called()
        self.assertTrue(self.emit.called)
        self.assertNotIn(body, str(self.emit.call_args_list))
        self.assertFalse(ReminderPlan.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertIn("转交客服", self.receive(text="普通咨询")["text"])
        self.assertEqual(PrivateSupportTask.objects.get().chat_id, 501)


class ReminderTermAcceptanceTests(PaidReminderFixture, TestCase):
    def test_second_paid_buyer_cannot_edit_or_delete_and_owner_can_stop_both(self):
        other = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=TelegramUser.objects.create(telegram_id=432),
        )
        other_scope = (other.pk, self.service.pk)
        other_order = self.buy(self.fund(other))
        paused, deleted = self.create(), self.create()
        other_state = reminder_state(*other_scope)
        self.assertEqual((other_state.term, other_state.plans), (other_order, []))
        before = (paused.version, paused.ciphertext, paused.next_at)
        with self.assertRaisesMessage(ReminderError, "提醒已变化"):
            edit_reminder(
                *other_scope, paused.pk, version=paused.version, kind="once", text="他人修改",
                next_at=self.due + timedelta(minutes=1), expected_term_id=other_order.pk,
            )
        with self.assertRaisesMessage(ReminderError, "提醒已变化"):
            delete_reminder(*other_scope, deleted.pk, version=deleted.version, expected_term_id=other_order.pk)
        paused.refresh_from_db()
        self.assertEqual((paused.version, paused.ciphertext, paused.next_at), before)
        pause_reminder(*self.scope, paused.pk, version=paused.version)
        delete_reminder(*self.scope, deleted.pk, version=deleted.version)
        self.tick(self.due)
        self.assertEqual(self.state().used, 0)
        self.assertFalse(ReminderDelivery.objects.exists())
        self.send.assert_not_called()

    def test_repurchase_preserves_ended_deleted_paused_and_skips_elapsed_slots(self):
        ended = self.create("once", text="已经完成")
        paused, deleted = self.create(), self.create()
        pause_reminder(*self.scope, paused.pk, version=1)
        delete_reminder(*self.scope, deleted.pk, version=1)
        gap = self.cutoff + timedelta(minutes=1)
        elapsed = self.create("once", when=gap)
        daily = self.create(when=gap, text="按时继续")
        self.assertEqual(self.tick(self.due)["sent"], 1)
        self.assertEqual(ReminderPlan.objects.get(pk=ended.pk).status, "ended")
        self.assertIsNone(reminder_state(*self.scope, at=self.cutoff).term)
        self.clock.return_value = gap + timedelta(hours=1)
        repurchase = self.buy(self.owner)
        delivery.reset_reminder_scheduler()
        self.assertEqual(self.tick(self.clock.return_value)["sent"], 0)
        state = self.state()
        self.assertEqual((state.term, state.used, state.limit), (repurchase, 1, 5))
        self.assertEqual(dict(ReminderPlan.objects.values_list("pk", "status")), {
            ended.pk: "ended", paused.pk: "paused", deleted.pk: "deleted", elapsed.pk: "ended", daily.pk: "active",
        })
        self.assertEqual(ReminderPlan.objects.get(pk=paused.pk).pause_reason, "buyer")
        for plan in (elapsed, daily):
            record = plan.deliveries.get()
            self.assertEqual((record.scheduled_at, record.status, record.requested_at), (gap, "expired", None))
        self.assertEqual(self.tick(gap + timedelta(days=1))["sent"], 1)
        self.assertEqual(self.send.call_args_list, [
            call(self.user.telegram_id, "【私人定时提醒】\n已经完成"),
            call(self.user.telegram_id, "【私人定时提醒】\n按时继续"),
        ])

    def check_closed_sale(self, *, enabled, stock, code):
        self.create()
        self.create("once", when=self.cutoff)
        self.product.enabled, self.product.stock = enabled, stock
        self.product.save(update_fields=["enabled", "stock"])
        with self.assertRaises(ShopError) as error:
            self.buy(self.owner)
        self.assertEqual(error.exception.code, code)
        self.account.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual((self.account.trx_balance_sun, self.product.stock), (4, stock))
        self.assertEqual(self.account.orders.get(), self.order)
        self.assertCountEqual(self.account.ledger_entries.values_list("amount_sun", flat=True), [5, -1])
        self.assertEqual(self.account.subscriptions.get().expires_at, self.cutoff)
        self.assertEqual(self.state().term, self.order)
        self.assertEqual(self.tick(self.due)["sent"], 1)
        self.assertEqual(self.tick(self.cutoff)["expired"], 1)
        self.assertIsNone(self.state().term)
        self.send.assert_called_once_with(self.user.telegram_id, "【私人定时提醒】\n测试正文")

    def test_sold_out_refuses_renewal_but_honors_paid_term(self):
        self.check_closed_sale(enabled=True, stock=0, code="insufficient_stock")

    def test_delisted_refuses_renewal_but_honors_paid_term(self):
        self.check_closed_sale(enabled=False, stock=3, code="missing_product")


class ReminderSwitchAcceptanceTests(base.ReminderFixture, TransactionTestCase):
    def test_restart_and_concurrent_resume_use_latest_selection_and_schedule(self):
        renewal = self.term(self.cutoff, 2)
        paused, deleted, nearest, excess, edited = [
            self.create(when=self.cutoff + timedelta(minutes=i)) for i in range(1, 6)
        ]
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[paused.pk, deleted.pk], version=0)
        pause_reminder(*self.scope, paused.pk, version=1)
        delete_reminder(*self.scope, deleted.pk, version=1)
        edit_reminder(*self.scope, edited.pk, version=1, kind="daily", next_at=self.cutoff, text="提前到期初")
        self.assertEqual(self.state().selected_ids, [])
        delivery.reset_reminder_scheduler()
        self.clock.return_value = self.cutoff

        def switch_or_resume(index):
            if index:
                return resume_reminder(*self.scope, paused.pk, version=2)
            return self.state().used

        used, rejection = base.ReminderConcurrencyTests.race(self, switch_or_resume)
        self.assertEqual(used, 2)
        self.assertIn("已达当前套餐上限", rejection)
        self.assertEqual(ReminderSelection.objects.get(order=renewal).applied_at, self.cutoff)
        self.assertEqual({p.pk: (p.status, p.pause_reason) for p in ReminderPlan.objects.all()}, {
            paused.pk: ("paused", "buyer"), deleted.pk: ("deleted", ""), nearest.pk: ("active", ""),
            excess.pk: ("paused", "quota"), edited.pk: ("active", ""),
        })
        self.assertEqual(self.tick(self.cutoff)["sent"], 1)
        delivery.reset_reminder_scheduler()
        self.assertEqual(self.tick(self.cutoff)["sent"], 0)
        self.assertEqual(self.state().used, 2)
        self.send.assert_called_once_with(self.user.telegram_id, "【私人定时提醒】\n提前到期初")
