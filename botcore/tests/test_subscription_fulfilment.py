"""经私聊报价及确认核对内置订阅的归属、计期和交付事务。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db.models.signals import post_save
from django.test import TransactionTestCase

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopAccount, ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription
from botcore.commerce.quotes import ShopQuote
from botcore.commerce.services import ShopOwner, credit_balance
from botcore.models import TelegramBot, TelegramBotButton, TelegramUpdateReceipt, TelegramUser
from botcore.subscriptions.models import SubscriptionService
from botcore.subscriptions.reminders import ReminderError, create_reminder, reminder_state
from botcore.subscriptions.terms import current_term, terms_for


class ReminderFulfilmentTests(TransactionTestCase):
    start = datetime(2030, 1, 1, 8, 1, 2, 345678, tzinfo=UTC)

    def setUp(self):
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=self.start))
        self.user = TelegramUser.objects.create(telegram_id=703)
        self.bot = TelegramBot.objects.create(name="一号", telegram_id=321, enabled=True)
        self.button = TelegramBotButton.objects.create(bot=self.bot, module="shop", text="商城")
        self.service = self.service_for(self.bot, "personal")
        self.product = ShopProduct.objects.create(
            bot=self.bot, service=self.service, name="标准日卡", subscription_days=1, reminder_limit=10,
            currency="TRX", price_sun=1_000_001, stock=50,
        )
        self.owner = ShopOwner(self.bot.pk, self.bot.telegram_id, self.user.telegram_id)
        self.account = credit_balance(self.owner, currency="TRX", amount_sun=4_000_000, reference="initial").account
        self.client_bot = Mock(spec=TelegramTransport, telegram_bot_id=self.bot.telegram_id)

    def service_for(self, bot, key):
        return SubscriptionService.objects.create(
            bot=bot, telegram_bot_id=bot.telegram_id, kind="reminder", key=key, name="私人提醒",
        )

    def click(self, update_id, data):
        self.client_bot.reset_mock()
        handle_update({"update_id": update_id, "callback_query": {
            "id": str(update_id), "from": {"id": self.user.telegram_id}, "data": data,
            "message": {"chat": {"type": "private", "id": self.user.telegram_id}},
        }}, self.client_bot, self.bot)
        self.client_bot.send_message.assert_called_once()
        return self.client_bot.send_message.call_args.kwargs

    def quote(self, update_id, product, quantity=1):
        reply = self.click(update_id, f"shop:{self.button.pk}:plan:{product.pk}:{quantity}")
        return reply["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    def test_only_purchased_service_on_issuing_bot_grants_access(self):
        other_bot = TelegramBot.objects.create(name="二号", telegram_id=322, enabled=True)
        other_account = ShopAccount.objects.create(bot=other_bot, telegram_bot_id=other_bot.telegram_id, user=self.user)
        unpaid = [
            (self.account, self.service_for(self.bot, "weekly")),
            (other_account, self.service_for(other_bot, "personal")),
            (other_account, self.service_for(other_bot, "weekly")),
        ]
        self.click(2, self.quote(1, self.product))
        order = ShopOrder.objects.get()
        self.assertEqual((order.account_id, order.service_id), (self.account.pk, self.service.pk))
        args = dict(kind="once", next_at=self.start + timedelta(hours=1), text="测试")
        plan = create_reminder(self.account.pk, self.service.pk, request_id=uuid4(), **args)
        paid = reminder_state(self.account.pk, self.service.pk)
        self.assertEqual((paid.term, paid.limit, paid.plans), (order, 10, [plan]))
        for account, service in unpaid:
            with self.subTest(bot=account.telegram_bot_id, service=service.key):
                scope = account.pk, service.pk
                state = reminder_state(*scope)
                self.assertEqual((state.term, state.next_term, state.limit, state.plans), (None, None, 0, []))
                with self.assertRaisesRegex(ReminderError, "订阅已失效"):
                    create_reminder(*scope, request_id=uuid4(), **args)

    def test_mixed_currency_terms_and_wallet_debits_survive_expiry_and_repurchase(self):
        credit_balance(self.owner, currency="USDT", amount_sun=1_000_000, reference="initial-usdt")
        light = ShopProduct.objects.create(
            bot=self.bot, service=self.service, name="轻量日卡", subscription_days=1, reminder_limit=5,
            currency="USDT", price_sun=500_001, stock=50,
        )
        first_end = self.start + timedelta(hours=48)
        second_end = first_end + timedelta(hours=24)
        restart = second_end + timedelta(minutes=1)
        self.assertIn("2.000002 TRX", self.click(2, self.quote(1, self.product, 2))["text"])
        self.clock.return_value = self.start + timedelta(hours=1)
        self.assertIn("0.500001 USDT", self.click(4, self.quote(3, light))["text"])
        self.clock.return_value = restart
        self.assertIn("1.000001 TRX", self.click(6, self.quote(5, self.product))["text"])

        scope = self.account.pk, self.service.pk
        orders = terms_for(*scope)
        self.assertEqual(list(orders.values_list(
            "subscription_starts_at", "subscription_expires_at", "reminder_limit", "quantity",
            "currency", "total_sun", "ledger_entry__currency", "ledger_entry__amount_sun",
        )), [
            (self.start, first_end, 10, 2, "TRX", 2_000_002, "TRX", -2_000_002),
            (first_end, second_end, 5, 1, "USDT", 500_001, "USDT", -500_001),
            (restart, restart + timedelta(hours=24), 10, 1, "TRX", 1_000_001, "TRX", -1_000_001),
        ])
        self.assertEqual(current_term(*scope, at=first_end).product_id, light.pk)
        self.assertIsNone(current_term(*scope, at=second_end))
        self.assertEqual(ShopSubscription.objects.get().starts_at, restart)
        self.account.refresh_from_db()
        self.assertEqual((self.account.trx_balance_sun, self.account.usdt_balance_sun), (999_997, 499_999))

    def assert_renewal_boundary(self, gap):
        self.click(2, self.quote(1, self.product))
        first = ShopOrder.objects.get()
        boundary = first.subscription_expires_at
        self.clock.return_value = boundary + gap
        self.click(4, self.quote(3, self.product))

        subscription = ShopSubscription.objects.get()
        renewal = subscription.latest_order
        self.assertEqual(renewal.subscription_starts_at, boundary + gap)
        self.assertEqual(subscription.expires_at, boundary + gap + timedelta(days=1))
        scope = self.account.pk, self.service.pk
        self.assertEqual(current_term(*scope, at=boundary), None if gap else renewal)
        self.assertEqual(current_term(*scope, at=boundary + gap), renewal)
        self.assertEqual(subscription.starts_at, boundary + gap if gap else self.start)

    def test_renewal_exactly_at_expiry_preserves_continuous_start(self):
        self.assert_renewal_boundary(timedelta(0))

    def test_repurchase_one_microsecond_after_expiry_starts_new_period(self):
        self.assert_renewal_boundary(timedelta(microseconds=1))

    def assert_retry_after_write(self, model, field, expected):
        callback = self.quote(1, self.product)
        quote = ShopQuote.objects.get()

        def interrupt(sender, instance, **kwargs):
            # 在真实 SQL 写入后中断，确认没有把写入前的失败当成回滚证据。
            self.assertEqual(sender.objects.values_list(field, flat=True).get(pk=instance.pk), expected)
            raise RuntimeError("写入后中断")

        post_save.connect(interrupt, sender=model)
        try:
            with self.assertRaisesRegex(RuntimeError, "写入后中断"):
                self.click(2, callback)
        finally:
            post_save.disconnect(interrupt, sender=model)
        self.client_bot.send_message.assert_not_called()
        self.assertFalse(TelegramUpdateReceipt.objects.filter(update_id=2).exists())
        self.assertEqual(ShopQuote.objects.get(), quote)
        self.assertFalse(ShopOrder.objects.exists())
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertEqual(ShopLedgerEntry.objects.get().reference, "initial")
        self.assertEqual(ShopProduct.objects.get().stock, 50)
        self.assertEqual(ShopAccount.objects.get().trx_balance_sun, 4_000_000)

        reply = self.click(2, callback)
        order = ShopOrder.objects.get()
        self.assertIn(order.public_id.hex, reply["text"])
        self.assertEqual(order.request_id, quote.pk)
        self.assertEqual(ShopSubscription.objects.get().latest_order, order)
        debit = ShopLedgerEntry.objects.get(kind="order")
        self.assertEqual((debit.order_id, debit.account_id, debit.amount_sun), (order.pk, self.account.pk, -1_000_001))
        self.assertEqual(ShopProduct.objects.get().stock, 49)
        self.assertEqual(ShopAccount.objects.get().trx_balance_sun, 2_999_999)
        self.assertEqual(TelegramUpdateReceipt.objects.get(update_id=2).pending_replies, [])

    def test_retry_after_inventory_write(self):
        self.assert_retry_after_write(ShopProduct, "stock", 49)

    def test_retry_after_entitlement_write(self):
        self.assert_retry_after_write(ShopSubscription, "expires_at", self.start + timedelta(hours=24))

    def test_retry_after_balance_write(self):
        self.assert_retry_after_write(ShopAccount, "trx_balance_sun", 2_999_999)

    def test_retry_after_debit_write(self):
        self.assert_retry_after_write(ShopLedgerEntry, "amount_sun", -1_000_001)
