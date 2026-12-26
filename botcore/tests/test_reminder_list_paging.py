"""提醒列表按页读取展示字段，并保持账户与服务归属隔离。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from botcore.bot.commerce_navigation import PAGE_SIZE
from botcore.bot.reminder_menu import _list
from botcore.commerce.models import ShopAccount, ShopOrder, ShopProduct
from botcore.models import TelegramBot, TelegramUser
from botcore.subscriptions.models import SubscriptionService
from botcore.subscriptions.reminders import (
    create_reminder, reminder_plan_queryset, reminder_state,
)
from botcore.subscriptions.terms import activate


class ReminderListPagingTests(TestCase):
    now = datetime(2030, 8, 10, 0, 30, tzinfo=UTC)
    body = "仅限本人阅读的合成正文"

    def setUp(self):
        self.clock = patch("django.utils.timezone.now", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.bot = TelegramBot.objects.create(name="测试", telegram_id=900, enabled=True)
        self.user = TelegramUser.objects.create(telegram_id=42)
        self.account = ShopAccount.objects.create(bot=self.bot, telegram_bot_id=900, user=self.user)
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=900, name="个人提醒", key="list-test", kind="reminder",
        )
        product = ShopProduct.objects.create(
            bot=self.bot, service=self.service, name="日卡", currency="TRX", price_sun=1,
            subscription_days=1, reminder_limit=100, stock=100, enabled=False,
        )
        self.term = ShopOrder(
            account=self.account, service=self.service, product=product, request_id=uuid4(),
            product_name="日卡", quantity=1, currency="TRX", unit_price_sun=1, total_sun=1,
            subscription_days=1, reminder_limit=100,
        )
        activate(self.term, effective_at=self.now)

    def create_plan(self, minutes):
        return create_reminder(
            self.account.pk, self.service.pk, request_id=uuid4(), kind="daily",
            next_at=self.now + timedelta(minutes=minutes), text=self.body,
        )

    def test_state_and_menu_page_do_not_select_ciphertext_or_load_all_rows(self):
        for minute in range(20):
            self.create_plan(minute + 1)

        with CaptureQueriesContext(connection) as queries:
            state = reminder_state(self.account.pk, self.service.pk)
            reply = _list(self.user.telegram_id, self.account.pk, self.service.pk, 1, state)

        plan_sql = [query["sql"].lower() for query in queries if "reminderplan" in query["sql"].lower()]
        self.assertTrue(plan_sql)
        self.assertFalse(any("ciphertext" in sql for sql in plan_sql))
        self.assertLessEqual(sum("select" in sql for sql in plan_sql), 6)
        labels = [
            button["text"]
            for row in (reply["reply_markup"] or {}).get("inline_keyboard", [])
            for button in row
        ]
        self.assertIn("下一页", labels)
        self.assertEqual(sum(label.startswith("#") for label in labels), PAGE_SIZE)

    def test_plan_detail_query_is_scoped_and_defers_ciphertext_until_text_access(self):
        plan = self.create_plan(1)
        queryset = reminder_plan_queryset(self.account.pk, self.service.pk)
        listed = queryset.get(pk=plan.pk)
        self.assertIn("ciphertext", listed.get_deferred_fields())
        self.assertEqual(listed.text, self.body)

        other_user = TelegramUser.objects.create(telegram_id=99)
        other_account = ShopAccount.objects.create(bot=self.bot, telegram_bot_id=900, user=other_user)
        other_state = reminder_state(other_account.pk, self.service.pk)
        self.assertEqual(list(other_state.plans), [])
        self.assertFalse(reminder_plan_queryset(other_account.pk, self.service.pk).filter(pk=plan.pk).exists())
