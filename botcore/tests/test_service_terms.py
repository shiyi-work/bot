"""跨套餐时段、报价重放和历史兼容。所有数据为合成数据。"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from botcore.commerce.models import ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription
from botcore.commerce.services import ShopError, ShopOwner, credit_balance, place_order, shop_summary
from botcore.models import TelegramBot, TelegramUser
from botcore.subscriptions.models import SubscriptionService


class ServiceTermsTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="验收", enabled=True, telegram_id=321)
        self.user = TelegramUser.objects.create(telegram_id=701)
        self.owner = ShopOwner(self.bot.pk, 321, 701)
        self.credit = credit_balance(self.owner, currency="TRX", amount_sun=10_000_000, reference="fixture")
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=321, key="personal", name="私人提醒", kind="reminder",
        )
        self.full, self.lite = [
            ShopProduct.objects.create(
                bot=self.bot, service=self.service, name=f"日卡{limit}", reminder_limit=limit,
                currency="TRX", price_sun=limit * 100_000, stock=50, subscription_days=1,
            ) for limit in (10, 5)
        ]

    def buy(self, product, *, key=None, quantity=1):
        return place_order(
            self.owner, product_id=product.pk, quantity=quantity, expected_product_name=product.name,
            expected_currency=product.currency, expected_price_sun=product.price_sun,
            expected_subscription_days=1, request_id=key or uuid4(),
            expected_service_id=product.service_id, expected_reminder_limit=product.reminder_limit,
        )

    def test_cross_plan_keeps_current_quota_then_switches_once(self):
        from botcore.subscriptions.terms import current_term, next_term

        start = timezone.now()
        key = uuid4()
        with patch("django.utils.timezone.now", return_value=start):
            first = self.buy(self.full)
            second = self.buy(self.lite, key=key)
            self.assertEqual(self.buy(self.lite, key=key).pk, second.pk)
        args = first.account_id, self.service.pk
        self.assertEqual(current_term(*args, start), first)
        self.assertEqual(next_term(*args, start), second)
        boundary = start + timedelta(days=1)
        self.assertEqual(current_term(*args, boundary - timedelta(microseconds=1)).reminder_limit, 10)
        self.assertEqual(current_term(*args, boundary).reminder_limit, 5)
        self.assertIsNone(next_term(*args, boundary))
        self.assertIsNone(current_term(*args, start + timedelta(days=2)))
        self.assertEqual(ShopSubscription.objects.get().expires_at, start + timedelta(days=2))
        self.assertEqual(ShopLedgerEntry.objects.filter(kind="order").count(), 2)
        self.assertEqual(shop_summary(self.owner).trx_balance_sun, 8_500_000)

    def test_expired_repurchase_and_quantity(self):
        first = self.buy(self.full)
        later = first.subscription_expires_at + timedelta(minutes=4)
        with patch("django.utils.timezone.now", return_value=later):
            second = self.buy(self.lite, quantity=2)
        sub = ShopSubscription.objects.get()
        self.assertEqual(sub.starts_at, later)
        self.assertEqual(sub.latest_order, second)
        self.assertEqual(sub.expires_at, later + timedelta(hours=48))
        self.assertEqual(second.reminder_limit, 5)

    def test_reprice_quota_requires_new_confirmation_without_altering_paid_order(self):
        key = uuid4()
        purchased = self.buy(self.full, key=key)
        ShopProduct.objects.filter(pk=self.full.pk).update(reminder_limit=3)
        with self.assertRaises(ShopError):
            self.buy(self.full)
        replay = self.buy(self.full, key=key)
        self.assertEqual((replay.pk, replay.reminder_limit), (purchased.pk, 10))
        self.full.refresh_from_db()
        with self.assertRaises(ShopError):
            self.buy(self.full, key=key)
        self.assertEqual(self.full.stock, 49)

    def test_disabled_service_stops_only_new_sales(self):
        from botcore.subscriptions.terms import current_term

        paid = self.buy(self.full)
        SubscriptionService.objects.filter(pk=self.service.pk).update(enabled=False)
        with self.assertRaises(ShopError):
            self.buy(self.lite)
        self.assertEqual(current_term(paid.account_id, self.service.pk), paid)

    def test_stale_telegram_identity_not_allowed_to_purchase(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=322)
        with self.assertRaises(ShopError):
            self.buy(self.full)
        self.assertFalse(ShopOrder.objects.exists())

    def test_unregistered_provider_rejects_before_reserving(self):
        SubscriptionService.objects.filter(pk=self.service.pk).update(kind="external", external_ready=True)
        self.full.reminder_limit = 0
        self.full.save(update_fields=["reminder_limit"])
        with self.assertRaises(ShopError):
            self.buy(self.full)
        self.assertFalse(ShopOrder.objects.exists())
        self.assertEqual(shop_summary(self.owner).trx_balance_sun, 10_000_000)
