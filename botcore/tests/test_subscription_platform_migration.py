"""验证订阅平台兼容旧商城，并在第一次破坏性 DDL 之前保护新版记录。"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone


class SubscriptionPlatformMigrationTests(TransactionTestCase):
    previous = [("botcore", "0063_alter_operationlog_resource")]
    current = [("botcore", "0064_subscription_platform")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        self.legacy = executor.loader.project_state(self.previous).apps
        self.now = timezone.now()

    def seed_shop(self):
        self.bot = self.legacy.get_model("botcore", "TelegramBot").objects.create(name="旧商城", telegram_id=501)
        user = self.legacy.get_model("botcore", "TelegramUser").objects.create(telegram_id=502)
        self.button = self.legacy.get_model("botcore", "TelegramBotButton").objects.create(
            bot=self.bot, module="shop", text="商城",
        )
        self.account = self.legacy.get_model("botcore", "ShopAccount").objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=user,
            trx_balance_sun=1_000_001, usdt_balance_sun=9_007_199_254_740_993,
        )

    def sell_legacy(self, row, days):
        product = self.legacy.get_model("botcore", "ShopProduct").objects.create(
            bot=self.bot, name=f"原商品 {row}", row=row, currency="USDT", price_sun=1_000_001,
            stock=3, subscription_days=days, create_request_id=uuid4(), create_request_digest="ab" * 32,
        )
        quote = self.legacy.get_model("botcore", "ShopQuote").objects.create(
            button=self.button, telegram_bot_id=self.bot.telegram_id, user_id=self.account.user_id,
            product=product, product_name=product.name, currency=product.currency, price_sun=product.price_sun,
            quantity=1, subscription_days=days, expires_at=self.now + timedelta(minutes=10),
        )
        order = self.legacy.get_model("botcore", "ShopOrder").objects.create(
            account=self.account, request_id=quote.pk, product=product, product_name=product.name,
            quantity=1, currency=product.currency, unit_price_sun=product.price_sun, total_sun=product.price_sun,
            status="delivered" if days else "paid", delivered_at=self.now if days else None,
            subscription_days=days, subscription_starts_at=self.now if days else None,
            subscription_expires_at=self.now + timedelta(days=days) if days else None,
        )
        if days:
            self.legacy.get_model("botcore", "ShopSubscription").objects.create(
                account=self.account, product=product, latest_order=order,
                starts_at=order.subscription_starts_at, expires_at=order.subscription_expires_at,
            )
        self.legacy.get_model("botcore", "ShopLedgerEntry").objects.create(
            account=self.account, order=order, kind="order", currency=order.currency,
            amount_sun=-order.total_sun, reference=str(order.public_id),
        )
        return order

    def snapshot(self):
        return {
            name: list(self.legacy.get_model("botcore", name).objects.order_by("pk").values())
            for name in ("ShopAccount", "ShopProduct", "ShopQuote", "ShopOrder", "ShopSubscription", "ShopLedgerEntry")
        }

    def test_upgrade_replay_and_rollback_preserve_legacy_terms_and_sales(self):
        MigrationExecutor(connection).migrate(self.previous)
        self.seed_shop()
        self.sell_legacy(row=1, days=0)
        self.sell_legacy(row=2, days=30)
        before = self.snapshot()
        MigrationExecutor(connection).migrate(self.current)
        self.assertEqual(self.snapshot(), before)

        # 升级后的旧应用仍能写入，第二件历史套餐不应与同账户的空服务关联冲突。
        self.sell_legacy(row=3, days=1)
        after = self.snapshot()
        for target in (self.current, self.previous, self.current):
            apps = MigrationExecutor(connection).migrate(target).apps
            self.assertEqual(MigrationExecutor(connection).migration_plan(target), [])
            self.assertEqual(self.snapshot(), after)
            if target == self.current:
                for name in ("ShopProduct", "ShopOrder", "ShopQuote", "ShopSubscription"):
                    defaults = {"service_id": None}
                    if name != "ShopSubscription":
                        defaults["reminder_limit"] = 0
                    rows = apps.get_model("botcore", name).objects.order_by("pk").values()
                    self.assertEqual(list(rows), [dict(row, **defaults) for row in after[name]])

    @skipUnlessDBFeature("can_rollback_ddl")
    def test_interrupted_upgrade_rolls_back_ddl_and_can_be_retried(self):
        MigrationExecutor(connection).migrate(self.previous)
        self.seed_shop()
        self.sell_legacy(row=1, days=1)
        before = self.snapshot()
        tables = set(connection.introspection.table_names())
        executor = MigrationExecutor(connection)
        migration = executor.loader.get_migration(*self.current[0])
        # 在全部结构操作后、迁移提交前中断。MySQL 不支持回滚 DDL，不能照此重试。
        with patch.object(migration.operations[-1], "code", side_effect=RuntimeError("模拟中断")):
            with self.assertRaisesRegex(RuntimeError, "模拟中断"):
                executor.migrate(self.current)
        self.assertEqual(set(connection.introspection.table_names()), tables)
        self.assertEqual(MigrationExecutor(connection).migration_plan(self.previous), [])
        self.assertEqual(self.snapshot(), before)
        MigrationExecutor(connection).migrate(self.current)
        self.assertEqual(self.snapshot(), before)

    def assert_protected(self, *managers):
        before = [list(rows.order_by("pk").values()) for rows in managers]
        with CaptureQueriesContext(connection) as queries, self.assertRaisesRegex(IrreversibleError, "订阅平台"):
            MigrationExecutor(connection).migrate(self.previous)
        for query in queries:
            self.assertNotRegex(query["sql"], r"(?i)^\s*(ALTER|DROP|CREATE|RENAME)\b")
        self.assertEqual(MigrationExecutor(connection).migration_plan(self.current), [])
        self.assertEqual([list(rows.order_by("pk").values()) for rows in managers], before)

    def test_quota_publication_group_and_reminder_state_independently_prevent_rollback(self):
        apps = MigrationExecutor(connection).migrate(self.current).apps
        self.seed_shop()
        order = self.sell_legacy(row=1, days=1)
        for name in ("ShopProduct", "ShopQuote", "ShopOrder"):
            with self.subTest(model=name):
                rows = apps.get_model("botcore", name).objects
                rows.update(reminder_limit=5)
                self.assert_protected(rows)
                rows.update(reminder_limit=0)
        for name, fields in (
            ("ProductPublication", {"request_id": uuid4(), "request_digest": "ab" * 32}),
            ("SubscriptionGroup", {"chat_id": -10001}),
            ("ReminderSelection", {"order_id": order.pk, "plan_ids": [7]}),
            ("ReminderDraft", {"account_id": self.account.pk, "term_id": order.pk,
                               "kind": "once", "expires_at": self.now + timedelta(minutes=5)}),
        ):
            with self.subTest(model=name):
                rows = apps.get_model("botcore", name).objects
                entry = rows.create(**fields)
                self.assert_protected(rows)
                entry.delete()

    def test_draft_service_sold_term_and_delivery_history_cannot_be_dropped(self):
        apps = MigrationExecutor(connection).migrate(self.current).apps
        self.seed_shop()
        services = apps.get_model("botcore", "SubscriptionService").objects
        service = services.create(
            bot_id=self.bot.pk, telegram_bot_id=self.bot.telegram_id, key="timer", name="提醒",
            kind="reminder", enabled=False,
        )
        self.assert_protected(services)
        self.sell_legacy(row=1, days=1)
        sales = [apps.get_model("botcore", name).objects for name in (
            "ShopProduct", "ShopQuote", "ShopOrder", "ShopSubscription",
        )]
        for rows in sales:
            rows.update(service=service)
        self.assert_protected(*sales)
        plans = apps.get_model("botcore", "ReminderPlan").objects
        deliveries = apps.get_model("botcore", "ReminderDelivery").objects
        plan = plans.create(
            account_id=self.account.pk, service=service, request_id=uuid4(), request_digest="ab" * 32,
            kind="once", next_at=self.now, ciphertext="synthetic", status="ended",
        )
        deliveries.create(plan=plan, scheduled_at=self.now, status="unknown")
        self.assert_protected(plans, deliveries)

    def test_frozen_and_released_orders_retain_balance_stock_and_event_history(self):
        apps = MigrationExecutor(connection).migrate(self.current).apps
        self.seed_shop()
        service = apps.get_model("botcore", "SubscriptionService").objects.create(
            bot_id=self.bot.pk, telegram_bot_id=self.bot.telegram_id, key="outside", name="外部", kind="external",
        )
        products = apps.get_model("botcore", "ShopProduct").objects
        product = products.create(
            bot_id=self.bot.pk, name="外部套餐", currency="USDT", price_sun=1_000_001, stock=3,
            row=1, service=service, subscription_days=1,
        )
        orders = apps.get_model("botcore", "ShopOrder").objects
        order = orders.create(
            account_id=self.account.pk, request_id=uuid4(), product=product, product_name=product.name,
            quantity=1, currency=product.currency, unit_price_sun=product.price_sun, total_sun=product.price_sun,
            status="pending", service=service, subscription_days=1,
        )
        holds = apps.get_model("botcore", "SubscriptionHold").objects
        hold = holds.create(
            order=order, operation_id=uuid4(), currency=product.currency, amount_sun=order.total_sun,
            quantity=1, created_at=self.now, deadline=self.now + timedelta(minutes=5),
        )
        events = apps.get_model("botcore", "SubscriptionHoldEvent").objects
        operations = apps.get_model("botcore", "SubscriptionOperation").objects
        operations.create(
            hold=hold, action="open", service_key=service.key, next_attempt_at=self.now, deadline=hold.deadline,
        )
        balances = apps.get_model("botcore", "ShopAccount").objects
        self.assert_protected(holds, operations, orders, products, balances)
        holds.update(status="released", resolved_at=self.now, version=2)
        orders.update(status="failed")
        operations.update(status="rejected")
        events.create(
            hold=hold, version=2, kind="released", balance_before=self.account.usdt_balance_sun,
            balance_after=self.account.usdt_balance_sun, stock_before=3, stock_after=3,
        )
        self.assert_protected(holds, events, operations, orders, products, balances)
