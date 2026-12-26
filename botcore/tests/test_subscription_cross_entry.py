"""多入口争用同一冻结记录，并核对旧确认、旧回执和旧停服任务的重放。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import OperationalError, connection, connections
from django.test import TransactionTestCase, override_settings

from botcore.api.operator_access import SUBSCRIPTION_RESOLVER_GROUP
from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.adjustments import AdjustmentConflict, adjust_balance, wallet_version
from botcore.commerce.cdk import CdkError, _issue_batch, redeem_code
from botcore.commerce.models import (
    ShopAccount, ShopBalanceAdjustment, ShopCdkBatch, ShopCdkCode, ShopCdkRedemption,
    ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription,
)
from botcore.commerce.services import ShopError, ShopOwner, place_order, shop_summary
from botcore.models import TelegramBotButton, TelegramUser
from botcore.subscriptions import external, holds
from botcore.subscriptions.external_models import SubscriptionOperation
from botcore.subscriptions.external_protocol import SubscriptionProvider
from botcore.subscriptions.hold_models import SubscriptionHold
from botcore.subscriptions.terms import current_term
from botcore.tests.test_subscription_external import FakeProvider, SECRET, START
from botcore.tests.test_subscription_holds import HoldFixture, UNIT


class CrossEntryTests(HoldFixture, TransactionTestCase):
    def race(self, operations, *, replay_locked=False):
        barrier = Barrier(len(operations))
        locked = object()

        def attempt(action):
            try:
                connection.ensure_connection()
                identity = id(connection.connection)
                barrier.wait(timeout=15)
                try:
                    return identity, action()
                except OperationalError as exc:
                    # SQLite 共享内存库遇锁会立即回滚。轮询器失败不推进更新编号，
                    # 调账接口则提示刷新重试。用原请求号重投，检查锁释放后的实际业务结果。
                    code = getattr(exc.__cause__, "sqlite_errorcode", 0)
                    if not (
                        replay_locked and connection.vendor == "sqlite"
                        and (code & 0xFF) in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY)
                    ):
                        raise
                    self.assertTrue(connection.get_autocommit())
                    return identity, locked
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            results = list(pool.map(attempt, operations.values()))
        self.assertEqual(len({identity for identity, _ in results}), len(operations))
        return {
            key: operations[key]() if value is locked else value
            for key, (_, value) in zip(operations, results, strict=True)
        }

    def test_reserved_last_unit_and_frozen_balance_across_concurrent_entries(self):
        self.account.trx_balance_sun = 21 * UNIT
        self.account.save(update_fields=["trx_balance_sun"])
        self.product.stock = 2
        self.product.cdk_enabled = True
        self.product.save(update_fields=["stock", "cdk_enabled"])
        # 模拟既有商品码。外部服务不允许新发商品码。
        batch = _issue_batch(
            self.bot, ShopCdkBatch.Kind.PRODUCT, 1, uuid4(), None, self.operator.pk, product=self.product,
        )
        first = self.buy(self.product)
        holds.confirm(first.public_id, result="success", effective_at=first.hold.created_at)
        renewal = self.buy(self.product)
        self.assertEqual(renewal.hold.operations.get().action, "renew")
        self.check_state(11, 10, 1, 1, 1)
        ordinary = ShopProduct.objects.create(
            bot=self.bot, name="普通商品", currency="TRX", price_sun=UNIT + 1, stock=1,
        )
        cheaper = ShopProduct.objects.create(
            bot=self.bot, name="低价续订", currency="TRX", price_sun=UNIT, stock=1,
            service=self.service, subscription_days=1,
        )
        # 第二位买家有足额可用余额，只有预留库存能阻止这笔购买。
        other = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=TelegramUser.objects.create(telegram_id=803),
            trx_balance_sun=10 * UNIT,
        )
        competing = dict(
            owner=ShopOwner(self.bot.pk, self.bot.telegram_id, other.user.telegram_id),
            product_id=self.product.pk, quantity=1, expected_product_name=self.product.name,
            expected_price_sun=10 * UNIT, expected_currency="TRX", expected_service_id=self.service.pk,
            expected_subscription_days=1, request_id=uuid4(),
        )
        adjustment = dict(
            bot=self.bot.pk, telegram_bot_id=self.bot.telegram_id, user=self.user.pk,
            telegram_user_id=self.user.telegram_id, currency="TRX", expected_balance=11 * UNIT,
            target_balance=10 * UNIT - 1, request_id=uuid4(), reason="检查冻结", operator_id=self.operator.pk,
            balance_version=wallet_version(self.owner, 11 * UNIT, 50 * UNIT, first.ledger_entry.pk, trx_frozen=10 * UNIT),
        )

        def rejected(action):
            with self.assertRaises((ShopError, CdkError)) as error:
                action()
            return error.exception.code

        def adjust():
            with self.assertRaisesMessage(AdjustmentConflict, "冻结金额"):
                adjust_balance(**adjustment)

        ordinary_id, cheaper_id = uuid4(), uuid4()
        results = self.race({
            "ordinary": lambda: rejected(lambda: self.buy(ordinary, request_id=ordinary_id)),
            "code": lambda: rejected(lambda: redeem_code(self.owner, batch.codes[0])),
            "adjust": adjust,
            "renew": lambda: rejected(lambda: self.buy(cheaper, request_id=cheaper_id)),
            "other": lambda: rejected(lambda: place_order(**competing)),
            "replay": lambda: self.buy(self.product, request_id=renewal.request_id).pk,
        }, replay_locked=True)
        self.assertEqual(results, {
            "ordinary": "insufficient_balance", "code": "provider", "adjust": None,
            "renew": "subscription_pending", "other": "insufficient_stock", "replay": renewal.pk,
        })
        self.check_state(11, 10, 1, 1, 1)
        self.assertEqual(shop_summary(self.owner).trx_available_sun, UNIT)
        other.refresh_from_db()
        self.assertEqual(other.trx_balance_sun, 10 * UNIT)
        self.assertEqual(ShopProduct.objects.filter(pk__in=[ordinary.pk, cheaper.pk], stock=1).count(), 2)
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertIsNone(ShopCdkCode.objects.get().revoked_at)
        self.assertFalse(ShopBalanceAdjustment.objects.exists())
        self.assertEqual(ShopOrder.objects.count(), 2)
        self.assertEqual(SubscriptionHold.objects.count(), 2)
        self.assertEqual(renewal.hold.operations.get().operation_id, renewal.public_id)
        self.assertEqual(renewal.hold.events.get().kind, "reserve")
        self.assertEqual(ShopSubscription.objects.get().latest_order_id, first.pk)
        self.assertEqual(ShopLedgerEntry.objects.get().order_id, first.pk)

    def test_only_one_staff_decision_survives_conflict_and_winner_replay(self):
        hold = self.manual()
        group = Group.objects.get(name=SUBSCRIPTION_RESOLVER_GROUP)
        staff = {}
        for decision in ("release", "settle"):
            user = get_user_model().objects.create_user(username=f"operator-{decision}", is_staff=True)
            user.groups.add(group)
            staff[decision] = user.pk

        def submit(decision):
            try:
                return self.decide(hold, decision, operator_id=staff[decision]).status
            except holds.HoldConflict as conflict:
                self.assertIn("刷新", str(conflict))
                return "conflict"

        results = self.race({"settle": lambda: submit("settle"), "release": lambda: submit("release")})
        terminal = SubscriptionHold.objects.get(pk=hold.pk)
        winner, loser = ("settle", "release") if terminal.status == "settled" else ("release", "settle")
        self.assertEqual(results, {winner: terminal.status, loser: "conflict"})
        self.assertEqual(submit(winner), terminal.status)
        self.assertEqual(submit(loser), "conflict")
        terminal.refresh_from_db()
        self.assertEqual(terminal.operator_id, staff[winner])
        self.assertEqual(terminal.version, hold.version + 1)
        self.assertEqual(list(terminal.events.order_by("version").values_list("kind", "operator_id")), [
            ("reserve", None), ("manual", None), (winner, staff[winner]),
        ])
        if winner == "settle":
            self.assertEqual(ShopSubscription.objects.get().latest_order_id, terminal.order_id)
            self.assertEqual(terminal.operations.get(action="stop").previous_expiry, terminal.order.subscription_expires_at)
            self.check_state(90, 0, 0, 0, 1)
        else:
            self.assertFalse(ShopSubscription.objects.exists())
            self.assertFalse(terminal.operations.filter(action="stop").exists())
            self.check_state(100, 0, 1, 0, 0)

    def test_stale_telegram_confirmation_cannot_buy_unverified_service(self):
        button = TelegramBotButton.objects.create(bot=self.bot, module="shop", text="商城")
        buyer = self.user.telegram_id

        def click(data, update):
            client = Mock(spec=TelegramTransport, telegram_bot_id=self.bot.telegram_id)
            handle_update({"update_id": update, "callback_query": {
                "id": str(update), "from": {"id": buyer}, "data": data,
                "message": {"chat": {"id": buyer, "type": "private"}},
            }}, client, self.bot)
            return client.send_message.call_args.kwargs if client.send_message.called else None

        plan = f"shop:{button.pk}:plan:{self.product.pk}:1"
        quote = click(plan, 701)
        self.assertIn("应冻结储值余额：10 TRX", quote["text"])
        confirm = quote["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(confirm.startswith(f"shop:{button.pk}:commit:"))
        with override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={}):
            self.assertIn("尚未开放", click(confirm, 702)["text"])
            self.assertIsNone(click(confirm, 702))
        self.service.external_ready = False
        self.service.save(update_fields=["external_ready"])
        self.assertIn("尚未开放", click(confirm, 703)["text"])
        self.assertIn("已下架", click(plan, 704)["text"])
        self.assertFalse(ShopOrder.objects.exists())
        self.assertFalse(SubscriptionHold.objects.exists())
        self.assertFalse(SubscriptionOperation.objects.exists())
        self.assertEqual(external.process_external_batch()["processed"], 0)
        self.check_state(100, 0, 1, 0, 0)


class ExternalReplayTests(HoldFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=START))
        self.fake = FakeProvider()
        self.enterContext(override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={
            (self.bot.pk, self.bot.telegram_id, self.service.key): SubscriptionProvider(self.fake.send, SECRET),
        }))

    def test_restart_after_claim_before_send_preserves_operation_and_deadline(self):
        order = self.buy(self.product)
        deadline = START + timedelta(hours=2)
        # 领取已提交，尚未请求接入方时进程中断。接管者必须把这次尝试视作结果未知。
        with patch.object(external, "_request", side_effect=SystemExit), self.assertRaises(SystemExit):
            external.process_external_batch()
        task = SubscriptionOperation.objects.get()
        self.assertEqual((task.attempts, task.query_only, task.deadline), (1, True, deadline))
        self.assertEqual(self.buy(self.product, request_id=order.request_id).pk, order.pk)
        self.clock.return_value = task.lease_until - timedelta(microseconds=1)
        self.assertEqual(external.process_external_batch()["processed"], 0)
        self.assertFalse(self.fake.sent)
        self.check_state(100, 10, 1, 1, 0)
        self.clock.return_value = task.lease_until
        self.fake.state = "missing"
        self.assertEqual(external.process_external_batch()["pending"], 1)
        task.refresh_from_db()
        self.assertEqual((task.last_result, task.query_only), ("missing", False))
        self.clock.return_value = task.next_attempt_at
        self.fake.state = "accepted"
        self.assertEqual(external.process_external_batch()["pending"], 1)
        self.assertEqual(self.buy(self.product, request_id=order.request_id).pk, order.pk)
        self.clock.return_value = deadline
        self.assertEqual(external.process_external_batch()["manual"], 1)
        self.assertEqual(external.process_external_batch()["processed"], 0)
        self.assertEqual(self.fake.actions, ["query", "open"])
        for _, _, params, _, _ in self.fake.sent:
            self.assertEqual(params["operation_id"], str(order.public_id))
            self.assertEqual(params["generation"], str(order.pk))
            self.assertEqual(params["deadline"], deadline.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        hold = SubscriptionHold.objects.get()
        self.assertEqual((hold.deadline, hold.manual_at, hold.status), (deadline, deadline, "manual"))
        self.assertEqual(list(hold.events.order_by("version").values_list("kind", flat=True)), ["reserve", "manual"])
        self.assertEqual(SubscriptionOperation.objects.get().pk, task.pk)
        self.assertEqual(ShopOrder.objects.get().pk, order.pk)
        self.check_state(100, 10, 1, 1, 0)

    def test_late_renewal_success_and_old_stop_do_not_override_new_term(self):
        self.product.stock = 3
        self.product.save(update_fields=["stock"])
        first = self.buy(self.product)
        self.fake.state = "active"
        self.assertEqual(external.process_external_batch()["verified"], 1)
        expiry = START + timedelta(days=1)
        self.clock.return_value = START + timedelta(hours=1)
        failed = self.buy(self.product)

        def delayed_success(*args, **kwargs):
            # 原续期回执滞留。接管者先用原号查询并收到明确失败，随后旧进程返回成功。
            response = self.fake.send(*args, **kwargs)
            if self.fake.state == "active":
                self.clock.return_value += timedelta(seconds=30)
                self.fake.state = "rejected"
                external.process_external_batch()
            return response

        key = (self.bot.pk, self.bot.telegram_id, self.service.key)
        with override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={key: SubscriptionProvider(delayed_success, SECRET)}):
            self.assertEqual(external.process_external_batch()["lost"], 1)
        self.assertEqual(self.fake.actions, ["open", "renew", "query"])
        self.assertEqual({call[2]["operation_id"] for call in self.fake.sent[1:]}, {str(failed.public_id)})
        failed.refresh_from_db()
        self.assertEqual((failed.status, failed.hold.status, failed.hold.operations.get().status),
                         ("failed", "released", "rejected"))
        previous = ShopSubscription.objects.get()
        self.assertEqual((previous.latest_order_id, previous.expires_at), (first.pk, expiry))
        self.check_state(90, 0, 2, 0, 1)

        self.clock.return_value = START + timedelta(hours=2)
        renewed = self.buy(self.product)
        self.fake.state = "active"
        self.assertEqual(external.process_external_batch()["verified"], 1)
        self.clock.return_value = expiry
        self.assertEqual(external.process_external_batch()["obsolete"], 1)
        self.assertEqual(external.process_external_batch()["processed"], 0)
        self.assertEqual(self.fake.actions, ["open", "renew", "query", "renew"])
        self.assertEqual(self.fake.sent[-1][2]["generation"], str(renewed.pk))
        self.assertEqual(first.hold.operations.get(action="stop").status, "obsolete")
        self.assertEqual(self.buy(self.product, request_id=failed.request_id).status, "failed")
        self.assertEqual(holds.confirm(
            failed.public_id, result="success", effective_at=failed.hold.created_at,
        ).status, "released")
        end = expiry + timedelta(days=1)
        previous.refresh_from_db()
        self.assertEqual((previous.latest_order_id, previous.expires_at), (renewed.pk, end))
        self.assertEqual(current_term(self.account.pk, self.service.pk).pk, renewed.pk)
        self.assertEqual(renewed.hold.operations.get(action="stop", status="pending").next_attempt_at, end)
        self.assertEqual(set(ShopLedgerEntry.objects.values_list("order_id", flat=True)), {first.pk, renewed.pk})
        self.check_state(80, 0, 1, 0, 2)
