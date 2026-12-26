"""经 Telegram 私聊确认报价，检查新套餐的真实入口、库存与行锁顺序。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db import connection, connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopAccount, ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription
from botcore.commerce.quotes import ShopQuote
from botcore.commerce.services import ShopOwner, credit_balance
from botcore.models import TelegramBot, TelegramBotButton, TelegramUpdateReceipt, TelegramUser
from botcore.subscriptions.models import SubscriptionService


class ConfirmServiceCheckoutTests(TransactionTestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="样例商城", telegram_id=791, enabled=True)
        self.button = TelegramBotButton.objects.create(bot=self.bot, module="shop", text="商城")
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=791, name="提醒", key="alarm", kind="reminder",
        )
        self.product = ShopProduct.objects.create(
            bot=self.bot, service=self.service, currency="TRX", price_sun=1_000_000, stock=1,
            subscription_days=1, reminder_limit=10, name="标准日卡",
        )
        self.buyers = [831, 832]
        for buyer in self.buyers:
            TelegramUser.objects.create(telegram_id=buyer)
            credit_balance(
                ShopOwner(self.bot.pk, 791, buyer), currency="TRX", amount_sun=3_000_000, reference=str(uuid4()),
            )

    def click(self, buyer, data, update):
        request = {"update_id": update, "callback_query": {
            "id": str(update), "from": {"id": buyer}, "data": data,
            "message": {"chat": {"id": buyer, "type": "private"}},
        }}
        client = Mock(spec=TelegramTransport, telegram_bot_id=791)
        handle_update(request, client, self.bot)
        return client.send_message.call_args.kwargs if client.send_message.called else None

    def quote(self, buyer):
        quote = ShopQuote.objects.create(
            button=self.button, telegram_bot_id=791, user=TelegramUser.objects.get(telegram_id=buyer),
            product=self.product, product_name=self.product.name, price_sun=self.product.price_sun,
            quantity=1, currency="TRX", expires_at=timezone.now() + timedelta(minutes=10),
            subscription_days=1, service=self.service, reminder_limit=10,
        )
        return f"shop:{self.button.pk}:commit:{quote.pk.hex}"

    def test_quote_from_visible_menu_rechecks_quota_and_owner(self):
        result = self.click(831, f"shop:{self.button.pk}:plan:{self.product.pk}:1", 701)
        self.assertIn("10 条", result["text"])
        self.assertIn("预计时段", result["text"])
        callback = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertIn("失效", self.click(832, callback, 702)["text"])
        ShopProduct.objects.filter(pk=self.product.pk).update(reminder_limit=5)
        self.assertIn("重新确认", self.click(831, callback, 703)["text"])
        self.assertFalse(ShopOrder.objects.exists())

    def test_successful_confirmation_replay_is_read_only(self):
        # SQLite 也要验证两人均已拿到报价、最后一份售出后的旧按钮及重放结果。
        actions = [(buyer, self.quote(buyer), 705 + i) for i, buyer in enumerate(self.buyers)]
        results = [self.click(*args) for args in actions]
        self.assert_last_unit(actions, results)

    def assert_last_unit(self, actions, results):
        successes = [i for i, reply in enumerate(results) if "已开通" in reply["text"]]
        self.assertEqual(len(successes), 1)
        index = successes[0]
        self.assertIn("库存不足", results[1 - index]["text"])
        self.assertIn("10 条", results[index]["text"])
        winner, callback, _ = actions[index]
        other = actions[1 - index][0]
        for args in actions:
            self.assertIsNone(self.click(*args))
        # 新更新编号会重新执行业务确认，必须找回原单，不能因售罄误报失败。
        self.assertEqual(self.click(winner, callback, 740), results[index])
        order = ShopOrder.objects.get()
        self.assertEqual(order.account.user.telegram_id, winner)
        self.assertIn(order.public_id.hex, results[index]["text"])
        self.assertEqual(ShopSubscription.objects.get().latest_order_id, order.pk)
        debit = ShopLedgerEntry.objects.get(kind="order")
        self.assertEqual((debit.account_id, debit.order_id), (order.account_id, order.pk))
        self.assertEqual((debit.currency, debit.amount_sun), ("TRX", -1_000_000))
        balances = dict(ShopAccount.objects.values_list("user__telegram_id", "trx_balance_sun"))
        self.assertEqual(balances, {winner: 2_000_000, other: 3_000_000})
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 0)

    @skipUnlessDBFeature("has_select_for_update")
    def test_commit_locks_bot_before_receipt(self):
        data = self.quote(831)
        with CaptureQueriesContext(connection) as queries:
            self.click(831, data, 709)
        sql = [q["sql"] for q in queries]
        bot_table = connection.ops.quote_name(TelegramBot._meta.db_table)
        receipt_table = connection.ops.quote_name(TelegramUpdateReceipt._meta.db_table)
        lock = next(i for i, query in enumerate(sql) if bot_table in query and "FOR UPDATE" in query)
        receipt = next(i for i, query in enumerate(sql) if receipt_table in query)
        self.assertLess(lock, receipt)

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_private_confirmations_share_the_last_unit(self):
        actions = [(buyer, self.quote(buyer), 730 + i) for i, buyer in enumerate(self.buyers)]
        self.assert_last_unit(actions, self.concurrent_clicks(actions))

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_renewals_at_exact_expiry_append_disjoint_terms_once(self):
        ShopProduct.objects.filter(pk=self.product.pk).update(stock=3)
        self.click(831, self.quote(831), 750)
        first = ShopOrder.objects.get()
        boundary = first.subscription_expires_at
        with patch("django.utils.timezone.now", return_value=boundary):
            actions = [(831, self.quote(831), 751 + i) for i in range(2)]
            results = self.concurrent_clicks(actions)
            for index, (_, callback, _) in enumerate(actions):
                self.assertEqual(self.click(831, callback, 760 + index), results[index])
        orders = list(ShopOrder.objects.order_by("subscription_starts_at"))
        self.assertEqual(len(orders), 3)
        for previous, following in zip(orders, orders[1:]):
            self.assertEqual(previous.subscription_expires_at, following.subscription_starts_at)
        subscription = ShopSubscription.objects.get()
        self.assertEqual(subscription.starts_at, first.subscription_starts_at)
        self.assertEqual(subscription.expires_at, boundary + timedelta(days=2))
        self.assertEqual(subscription.latest_order, orders[-1])
        self.assertEqual(ShopLedgerEntry.objects.filter(kind="order").count(), 3)
        self.assertEqual(ShopAccount.objects.get(user__telegram_id=831).trx_balance_sun, 0)
        self.assertEqual(ShopProduct.objects.get().stock, 0)

    def concurrent_clicks(self, actions):
        start = Barrier(2)

        def run(args):
            try:
                start.wait(timeout=15)
                return self.click(*args)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, actions))
