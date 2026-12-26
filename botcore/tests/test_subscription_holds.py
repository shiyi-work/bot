"""以合成钱包、假适配器及独立请求验证冻结和裁决。全程不触发外部网络。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from botcore.api.operator_access import SUBSCRIPTION_RESOLVER_GROUP
from botcore.commerce.adjustments import AdjustmentConflict, adjust_balance, wallet_version
from botcore.commerce.cdk import CdkError, _issue_batch, issue_product_codes, redeem_code
from botcore.commerce.models import (
    ShopAccount, ShopCdkBatch, ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription,
)
from botcore.commerce.services import ShopError, ShopOwner, mark_order_delivered, place_order
from botcore.models import TelegramBot, TelegramBotUser, TelegramUser
from botcore.subscriptions import holds
from botcore.subscriptions.external_models import SubscriptionOperation
from botcore.subscriptions.external_protocol import SubscriptionProvider
from botcore.subscriptions.hold_models import SubscriptionHold, SubscriptionHoldEvent
from botcore.subscriptions.models import SubscriptionService


UNIT = 1_000_000


class HoldFixture:
    def setUp(self):
        super().setUp()
        self.bot = TelegramBot.objects.create(name="订阅核对", enabled=True, telegram_id=601)
        self.user = TelegramUser.objects.create(telegram_id=802)
        TelegramBotUser.objects.create(bot=self.bot, user=self.user, private_telegram_bot_id=self.bot.telegram_id)
        self.owner = ShopOwner(self.bot.pk, self.bot.telegram_id, self.user.telegram_id)
        self.account = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=self.user, trx_balance_sun=100 * UNIT,
            usdt_balance_sun=50 * UNIT,
        )
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, key="provider", kind="external", name="外部订阅",
            external_ready=True,
        )
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="外部日卡", service=self.service, subscription_days=1, stock=1,
            currency="TRX", price_sun=10 * UNIT,
        )
        self.operator = get_user_model().objects.create_superuser(username="holds-admin")
        self.transport = Mock(side_effect=AssertionError("资金事务不应触发外部请求"))
        self.enterContext(override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={
            (self.bot.pk, self.bot.telegram_id, self.service.key): SubscriptionProvider(self.transport, b"x" * 32),
        }))

    @transaction.atomic
    def pending(self, quantity=1):
        account = ShopAccount.objects.select_for_update().get(pk=self.account.pk)
        product = ShopProduct.objects.select_for_update().get(pk=self.product.pk)
        order = ShopOrder.objects.create(
            account=account, product=product, service=self.service, request_id=uuid4(), product_name=product.name,
            status=ShopOrder.Status.PENDING, subscription_days=1, quantity=quantity, currency=product.currency,
            unit_price_sun=product.price_sun, total_sun=quantity * product.price_sun, created_at=timezone.now(),
        )
        return holds.reserve(order)

    def manual(self):
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=3)):
            hold = self.pending()
        return holds.expire(hold.operation_id)

    def buy(self, product, *, request_id=None):
        return place_order(
            self.owner, product_id=product.pk, quantity=1, expected_product_name=product.name,
            expected_price_sun=product.price_sun, expected_currency=product.currency,
            expected_service_id=product.service_id, expected_subscription_days=product.subscription_days,
            request_id=request_id or uuid4(),
        )

    def decide(self, hold, decision="release", **overrides):
        values = {
            "operator_id": self.operator.pk, "version": hold.version, "reason": "已核对原操作",
            "evidence": "平台核实记录", "confirmed": True, "decision": decision,
            "effective_at": hold.created_at if decision == "settle" else None,
        }
        values.update(overrides)
        return holds.resolve(hold.operation_id, **values)

    def check_state(self, balance, held, stock, reserved, ledger_count):
        self.account.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.account.trx_balance_sun, balance * UNIT)
        self.assertEqual(holds.frozen_amount(self.account.pk, "TRX"), held * UNIT)
        self.assertEqual(self.account.usdt_balance_sun, 50 * UNIT)
        self.assertEqual(holds.frozen_amount(self.account.pk, "USDT"), 0)
        self.assertEqual(self.product.stock, stock)
        self.assertEqual(holds.reserved_quantity(self.product.pk), reserved)
        self.assertEqual(ShopLedgerEntry.objects.count(), ledger_count)
        self.transport.assert_not_called()


class HoldTests(HoldFixture, TestCase):
    def test_checkout_replay_uses_original_hold_and_never_delivers_manually(self):
        request_id = uuid4()
        with override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={}):
            with self.assertRaises(ShopError):
                self.buy(self.product, request_id=request_id)
        self.assertFalse(ShopOrder.objects.exists())
        order = self.buy(self.product, request_id=request_id)
        self.assertEqual(order.status, "pending")
        self.assertEqual(self.buy(self.product, request_id=request_id).pk, order.pk)
        with self.assertRaises(ShopError):
            mark_order_delivered(bot_id=self.bot.pk, public_id=order.public_id)
        self.assertEqual(SubscriptionHold.objects.count(), 1)
        self.assertEqual(SubscriptionOperation.objects.count(), 1)
        self.check_state(100, 10, 1, 1, 0)
        holds.confirm(order.public_id, result="success", effective_at=timezone.now())
        self.assertEqual(self.buy(self.product, request_id=request_id).status, "delivered")
        self.check_state(90, 0, 0, 0, 1)

    def test_held_funds_are_unavailable_to_purchase_adjustment_and_renewal(self):
        order = self.buy(self.product)
        holds.expire(order.public_id, now=order.hold.deadline)
        ordinary = ShopProduct.objects.create(
            bot=self.bot, name="普通", stock=10, currency="TRX", price_sun=90 * UNIT + 1,
        )
        with self.assertRaises(ShopError):
            self.buy(ordinary)
        with self.assertRaises(ShopError):
            self.buy(self.product)
        adjust = dict(
            bot=self.bot.pk, telegram_bot_id=self.bot.telegram_id, user=self.user.pk,
            telegram_user_id=self.user.telegram_id, currency="TRX", expected_balance=100 * UNIT,
            request_id=uuid4(), reason="检查预留款项", operator_id=self.operator.pk,
        )
        stale = wallet_version(self.owner, 100 * UNIT, 50 * UNIT, None)
        fresh = wallet_version(self.owner, 100 * UNIT, 50 * UNIT, None, trx_frozen=10 * UNIT)
        with self.assertRaisesMessage(AdjustmentConflict, "余额或流水已变化"):
            adjust_balance(**adjust, target_balance=50 * UNIT, balance_version=stale)
        with self.assertRaisesMessage(AdjustmentConflict, "冻结金额"):
            adjust_balance(**adjust, target_balance=10 * UNIT - 1, balance_version=fresh)
        self.check_state(100, 10, 1, 1, 0)
        ordinary.price_sun = 90 * UNIT
        ordinary.save(update_fields=["price_sun"])
        self.buy(ordinary)
        self.check_state(10, 10, 1, 1, 1)
        self.decide(SubscriptionHold.objects.get(order=order), "settle")
        self.check_state(0, 0, 0, 0, 2)

    def test_reserved_product_cannot_be_consumed_by_old_product_code(self):
        self.product.cdk_enabled = True
        self.product.save(update_fields=["cdk_enabled"])
        with self.assertRaises(CdkError):
            issue_product_codes(
                bot_id=self.bot.pk, product_id=self.product.pk, count=1, request_id=uuid4(),
                operator_id=self.operator.pk, local_access=False,
            )
        # 模拟仍保留该商品的已签发码，不能用它占用预留库存。
        batch = _issue_batch(
            self.bot, ShopCdkBatch.Kind.PRODUCT, 1, uuid4(), None, self.operator.pk, product=self.product,
        )
        self.buy(self.product)
        with self.assertRaises(CdkError):
            redeem_code(self.owner, batch.codes[0])
        self.check_state(100, 10, 1, 1, 0)
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_totals_partition_by_wallet_currency_and_product(self):
        first = self.buy(self.product)
        other_user = TelegramUser.objects.create(telegram_id=803)
        other = ShopAccount.objects.create(
            bot=self.bot, user=other_user, telegram_bot_id=self.bot.telegram_id, usdt_balance_sun=15 * UNIT,
        )
        alternative = ShopProduct.objects.create(
            bot=self.bot, name="其他套餐", service=self.service, subscription_days=2, stock=3,
            currency="USDT", price_sun=5 * UNIT,
        )
        self.owner = ShopOwner(self.bot.pk, self.bot.telegram_id, other_user.telegram_id)
        other_order = self.buy(alternative)
        self.assertEqual(holds.frozen_amounts([self.account.pk, other.pk]), {
            (self.account.pk, "TRX"): 10 * UNIT, (other.pk, "USDT"): 5 * UNIT,
        })
        self.assertEqual(holds.reserved_quantities([self.product.pk, alternative.pk]), {
            self.product.pk: 1, alternative.pk: 1,
        })
        holds.confirm(other_order.public_id, result="success", effective_at=timezone.now())
        other.refresh_from_db()
        self.assertEqual((other.trx_balance_sun, other.usdt_balance_sun), (0, 10 * UNIT))
        self.assertEqual(holds.reserved_quantity(alternative.pk), 0)
        self.check_state(100, 10, 1, 1, 1)
        holds.confirm(first.public_id, result="failure")
        self.assertEqual(holds.frozen_amounts([self.account.pk, other.pk]), {})

    def test_hold_precedes_network_and_replays_once(self):
        hold = self.pending()
        self.assertEqual(holds.reserve(hold.order).pk, hold.pk)
        self.assertEqual(hold.status, "pending")
        self.assertEqual(hold.deadline, hold.created_at + timedelta(hours=2))
        self.assertEqual(hold.operation_id, hold.order.public_id)
        self.assertEqual(hold.operations.get().operation_id, hold.operation_id)
        self.assertEqual(hold.events.get().kind, "reserve")
        self.assertFalse(ShopSubscription.objects.exists())
        self.check_state(100, 10, 1, 1, 0)
        with self.assertRaisesMessage(ShopError, "已有待核实订单"):
            self.pending()
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_queue_failure_rolls_back_all_reservations(self):
        with patch("botcore.subscriptions.external.enqueue_open", side_effect=RuntimeError("写入失败")):
            with self.assertRaises(RuntimeError):
                self.pending()
        self.assertFalse(ShopOrder.objects.exists())
        self.assertFalse(SubscriptionHold.objects.exists())
        self.assertFalse(SubscriptionHoldEvent.objects.exists())
        self.check_state(100, 0, 1, 0, 0)

    def test_success_uses_verified_time_and_debits_once(self):
        hold = self.pending()
        actual = hold.created_at + timedelta(minutes=30)
        results = dict(result="success", effective_at=actual, now=actual + timedelta(minutes=2))
        resolved = holds.confirm(hold.operation_id, **results)
        self.assertEqual(resolved.status, "settled")
        self.assertEqual(holds.confirm(hold.operation_id, **results).pk, resolved.pk)
        self.assertEqual(holds.confirm(hold.operation_id, result="failure").status, "settled")
        self.check_state(90, 0, 0, 0, 1)
        order = resolved.order
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertEqual(order.subscription_starts_at, actual)
        self.assertEqual(order.subscription_expires_at, actual + timedelta(days=1))
        self.assertEqual(order.ledger_entry.amount_sun, -10 * UNIT)
        self.assertEqual(order.ledger_entry.reference, str(order.public_id))
        self.assertEqual(hold.operations.get(action="stop").next_attempt_at, order.subscription_expires_at)
        self.assertEqual(hold.events.count(), 2)

    def test_unlimited_inventory_reserves_multiple_units_without_mutating_stock(self):
        self.product.stock = None
        self.product.save(update_fields=["stock"])
        hold = self.pending(2)
        self.check_state(100, 20, None, 2, 0)
        holds.confirm(hold.operation_id, result="success", effective_at=hold.created_at)
        self.check_state(80, 0, None, 0, 1)
        self.assertEqual(ShopSubscription.objects.get().expires_at, hold.created_at + timedelta(days=2))

    def test_explicit_failure_releases_without_credit(self):
        hold = self.pending()
        for _ in range(2):
            resolved = holds.confirm(hold.operation_id, result="failure")
            self.assertEqual(resolved.status, "released")
        self.assertEqual(resolved.order.status, "failed")
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertEqual(hold.events.count(), 2)
        self.check_state(100, 0, 1, 0, 0)

    def test_renewal_failure_cannot_shorten_active_subscription(self):
        self.product.stock = 3
        self.product.save(update_fields=["stock"])
        original = self.pending()
        holds.confirm(original.operation_id, result="success", effective_at=original.created_at)
        expiry = ShopSubscription.objects.get().expires_at
        renewal = self.pending()
        self.assertEqual(renewal.operations.get().action, "renew")
        holds.confirm(renewal.operation_id, result="failure")
        self.assertEqual(ShopSubscription.objects.get().expires_at, expiry)
        self.check_state(90, 0, 2, 0, 1)
        final = self.pending()
        holds.confirm(final.operation_id, result="success", effective_at=final.created_at)
        self.assertEqual(ShopSubscription.objects.get().expires_at, expiry + timedelta(days=1))
        self.check_state(80, 0, 1, 0, 2)

    def test_unknown_result_and_boundary_retain_funds_and_stock(self):
        hold = self.pending()
        with self.assertRaises(ValueError):
            holds.confirm(hold.operation_id, result="accepted")
        self.assertEqual(holds.expire_due(now=hold.deadline - timedelta(seconds=1)), 0)
        self.assertEqual(holds.expire_due(now=hold.deadline), 1)
        self.assertEqual(holds.expire_due(now=hold.deadline + timedelta(days=3)), 0)
        hold.refresh_from_db()
        self.assertEqual((hold.status, hold.manual_at), ("manual", hold.deadline))
        self.assertEqual(hold.events.filter(kind="manual").count(), 1)
        self.check_state(100, 10, 1, 1, 0)

    def test_late_receipts_only_add_evidence_and_reject_stale_decision(self):
        hold = self.pending()
        for _ in range(2):
            waiting = holds.confirm(
                hold.operation_id, result="success", effective_at=hold.created_at, now=hold.deadline,
            )
        updated = holds.confirm(hold.operation_id, result="failure", now=hold.deadline + timedelta(hours=1))
        self.assertEqual((updated.status, updated.late_result), ("manual", "failure"))
        self.assertEqual(list(hold.events.order_by("version").values_list("kind", flat=True)), [
            "reserve", "manual", "late_success", "late_failure",
        ])
        with self.assertRaises(holds.HoldConflict):
            self.decide(waiting)
        self.check_state(100, 10, 1, 1, 0)

    def test_lost_lease_does_not_move_funds_before_or_after_deadline(self):
        hold = self.pending()
        lease_end = hold.created_at + timedelta(seconds=30)
        for result, effective in (("success", hold.created_at), ("failure", None)):
            pending = holds.confirm(
                hold.operation_id, result=result, effective_at=effective, now=lease_end, lease_until=lease_end,
            )
            self.assertEqual((pending.status, pending.version), ("pending", 1))
            self.check_state(100, 10, 1, 1, 0)
        late = holds.confirm(
            hold.operation_id, result="success", effective_at=hold.created_at, now=hold.deadline, lease_until=lease_end,
        )
        self.assertEqual((late.status, late.late_result), ("manual", "success"))
        self.assertEqual(late.events.get(kind="late_success").effective_at, hold.created_at)
        self.check_state(100, 10, 1, 1, 0)

    def test_success_after_manual_release_is_audited_once_and_cannot_reopen(self):
        hold = self.manual()
        original = self.decide(hold)
        actual = hold.created_at + timedelta(minutes=3)
        for _ in range(2):
            late = holds.confirm(
                hold.operation_id, result="success", effective_at=actual, lease_until=hold.deadline,
            )
        self.assertEqual((late.status, late.late_result), ("released", "success"))
        self.assertEqual(late.version, original.version + 1)
        self.assertEqual(late.resolved_at, original.resolved_at)
        self.assertIsNone(late.effective_at)
        self.assertEqual(late.order.status, "failed")
        audit = late.events.get(kind="late_success")
        self.assertEqual(audit.effective_at, actual)
        self.assertIsNone(audit.operator_id)
        self.assertIn("冲突", audit.reason)
        self.assertEqual(audit.evidence, "")
        self.assertEqual(late.operator_id, self.operator.pk)
        self.assertEqual((late.reason, late.evidence), (original.reason, original.evidence))
        self.assertEqual(self.decide(hold).status, "released")
        with self.assertRaises(holds.HoldConflict):
            self.decide(hold, "settle")
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertFalse(hold.operations.filter(action="stop").exists())
        self.check_state(100, 0, 1, 0, 0)

    def test_failure_or_different_time_after_manual_settlement_keeps_original_entitlement(self):
        hold = self.manual()
        original = self.decide(hold, "settle")
        expiry = ShopSubscription.objects.get().expires_at
        actual = hold.created_at + timedelta(seconds=5)
        for _ in range(2):
            holds.confirm(hold.operation_id, result="failure")
            holds.confirm(hold.operation_id, result="success", effective_at=actual)
        late = self.decide(hold, "settle")
        self.assertEqual(late.status, "settled")
        self.assertEqual(late.version, original.version + 2)
        self.assertEqual(late.effective_at, hold.created_at)
        self.assertEqual(late.resolved_at, original.resolved_at)
        self.assertEqual(ShopSubscription.objects.get().expires_at, expiry)
        self.assertEqual(late.operations.get(action="stop").next_attempt_at, expiry)
        self.assertEqual(late.events.get(kind="late_success").effective_at, actual)
        for event in (late.events.get(kind="late_failure"), late.events.get(kind="late_success")):
            self.assertIsNone(event.operator_id)
            self.assertIn("冲突", event.reason)
            self.assertEqual(event.balance_before, event.balance_after)
            self.assertEqual(event.stock_before, event.stock_after)
        self.check_state(90, 0, 0, 0, 1)

    def test_manual_settlement_rechecks_authority_and_persists_audit(self):
        hold = self.manual()
        staff = get_user_model().objects.create_user(username="authorized-staff", is_staff=True)
        group = Group.objects.get(name=SUBSCRIPTION_RESOLVER_GROUP)
        staff.groups.add(group)
        staff.groups.clear()
        with self.assertRaises(PermissionDenied):
            self.decide(hold, "settle", operator_id=staff.pk)
        staff.groups.add(group)
        get_user_model().objects.filter(pk=staff.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.decide(hold, "settle", operator_id=staff.pk)
        self.check_state(100, 10, 1, 1, 0)
        get_user_model().objects.filter(pk=staff.pk).update(is_active=True)
        resolved = self.decide(hold, "settle", operator_id=staff.pk)
        self.assertEqual(self.decide(hold, "settle", operator_id=staff.pk).version, resolved.version)
        audit = resolved.events.get(kind="settle")
        self.assertEqual((audit.operator_id, audit.effective_at), (staff.pk, hold.created_at))
        self.assertEqual((audit.balance_before, audit.balance_after), (100 * UNIT, 90 * UNIT))
        self.assertEqual((audit.stock_before, audit.stock_after), (1, 0))
        self.assertEqual(resolved.manual_at, hold.deadline)
        self.assertEqual(audit.reason, "已核对原操作")
        self.assertEqual(audit.evidence, "平台核实记录")
        self.check_state(90, 0, 0, 0, 1)
        with self.assertRaises(holds.HoldConflict):
            self.decide(hold)

    def test_manual_release_does_not_issue_refund_or_activate(self):
        hold = self.manual()
        for _ in range(2):
            resolved = self.decide(hold)
            self.assertEqual(resolved.status, "released")
        self.assertEqual(hold.events.filter(kind="release").count(), 1)
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertFalse(hold.operations.filter(action="stop").exists())
        self.check_state(100, 0, 1, 0, 0)

    def test_incomplete_or_inconsistent_decision_leaves_hold_untouched(self):
        hold = self.pending()
        with self.assertRaises(holds.HoldConflict):
            self.decide(hold)
        hold = holds.expire(hold.operation_id, now=hold.deadline)
        for invalid in (
            {"decision": "unknown"}, {"confirmed": False}, {"evidence": ""}, {"reason": " "},
            {"reason": "第一行\n第二行"}, {"version": True}, {"effective_at": hold.created_at},
            {"decision": "settle", "effective_at": None},
            {"decision": "settle", "effective_at": timezone.now() + timedelta(hours=1)},
            {"decision": "settle", "effective_at": hold.order.created_at - timedelta(seconds=1)},
        ):
            with self.subTest(fields=list(invalid)), self.assertRaises(ValueError):
                self.decide(hold, **invalid)
        with self.assertRaises(holds.HoldConflict):
            self.decide(hold, version=1)
        self.check_state(100, 10, 1, 1, 0)
        self.assertEqual(hold.events.count(), 2)

    def test_stop_task_failure_rolls_back_charge_and_activation(self):
        hold = self.manual()
        with patch("botcore.subscriptions.external.enqueue_stop", side_effect=RuntimeError("数据库中断")):
            with self.assertRaises(RuntimeError):
                self.decide(hold, "settle")
        hold.refresh_from_db()
        self.assertEqual(hold.status, "manual")
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertEqual(hold.events.count(), 2)
        self.check_state(100, 10, 1, 1, 0)
        self.decide(hold, "settle")
        self.check_state(90, 0, 0, 0, 1)

    def test_unverified_service_or_uncovered_amount_cannot_reserve(self):
        self.service.external_ready = False
        with self.assertRaises(ShopError):
            self.pending()
        self.service.external_ready = True
        with self.assertRaisesMessage(ShopError, "可售库存不足"):
            self.pending(2)
        with self.assertRaisesMessage(ShopError, "可用余额不足"):
            self.pending(11)
        self.assertFalse(SubscriptionOperation.objects.exists())
        self.check_state(100, 0, 1, 0, 0)


class HoldConcurrencyTests(HoldFixture, TransactionTestCase):
    def test_concurrent_success_replay_captures_only_once(self):
        hold = self.pending()
        barrier = Barrier(2)

        def confirm_once():
            try:
                barrier.wait(timeout=10)
                return holds.confirm(
                    hold.operation_id, result="success", effective_at=hold.created_at,
                ).version
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(confirm_once) for _ in range(2)]
            self.assertEqual([request.result() for request in requests], [2, 2])
        self.check_state(90, 0, 0, 0, 1)
        self.assertEqual(hold.operations.filter(action="stop").count(), 1)
        self.assertEqual(hold.events.filter(kind="settle").count(), 1)

    def test_opposite_decisions_produce_only_one_terminal_transition(self):
        hold = self.manual()
        other = get_user_model().objects.create_superuser(username="other-operator")
        barrier = Barrier(2)

        def attempt(worker_id, decision):
            try:
                barrier.wait(timeout=10)
                try:
                    return self.decide(hold, decision, operator_id=worker_id).status
                except holds.HoldConflict:
                    return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.operator.pk, other.pk), ("settle", "release")))
        self.assertEqual(results.count("conflict"), 1)
        hold.refresh_from_db()
        self.assertEqual(hold.events.count(), 3)
        self.assertIn(hold.status, ("settled", "released"))
        self.assertIn(hold.status, results)
        if hold.status == "settled":
            self.check_state(90, 0, 0, 0, 1)
        else:
            self.check_state(100, 0, 1, 0, 0)
