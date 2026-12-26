"""只向进程内假接入方发请求，验证冻结、交付和到期的完整时序。"""

import hmac
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from botcore.commerce.models import ShopAccount, ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription
from botcore.commerce.services import ShopError, ShopOwner, place_order
from botcore.models import TelegramBot, TelegramUser
from botcore.subscriptions import external, holds
from botcore.subscriptions.external_models import SubscriptionOperation
from botcore.subscriptions.external_protocol import Operation, SubscriptionProvider
from botcore.subscriptions.models import SubscriptionService


SECRET = b"synthetic-adapter-key-for-tests-only"
START = datetime(2026, 1, 1, 1, 2, 3, tzinfo=UTC)


def _utc(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


class FakeProvider:
    def __init__(self):
        self.state = "accepted"
        self.changes = {}
        self.sent = []
        self.fail = False
        self.status = 200
        self.key = SECRET

    def send(self, path, *, headers, body, timeout):
        params = json.loads(body)
        self.sent.append((path, timeout, params, headers, body))
        if self.fail:
            raise TimeoutError("模拟接入方私密信息")
        reply = {k: params[k] for k in (
            "version", "operation_id", "action", "operation", "service", "account_id", "generation", "nonce",
        )}
        now = timezone.now()
        reply.update(state=self.state, observed_at=_utc(now))
        if self.state == "active":
            start = max(now, datetime.fromisoformat(params["previous_expiry"])) if params["previous_expiry"] else now
            reply.update(
                has_access=True, effective_at=_utc(now),
                expires_at=_utc(start + timedelta(seconds=params["duration_seconds"])),
            )
        if self.state == "stopped":
            reply["has_access"] = False
        if self.state == "rejected":
            reply["never_effective"] = True
        reply.update(self.changes)
        raw = json.dumps(reply).encode()
        return self.status, raw, hmac.digest(self.key, b"response\n" + raw, "sha256").hex()

    @property
    def actions(self):
        return [params["action"] for _, _, params, _, _ in self.sent]


class ExternalProtocolTests(SimpleTestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self.adapter = SubscriptionProvider(self.fake.send, SECRET)
        self.operation = Operation(uuid4(), "open", "demo", 42, 17, 86400, None, START, START + timedelta(hours=2))
        self.fake.state = "active"
        clock = patch("django.utils.timezone.now", return_value=START)
        clock.start()
        self.addCleanup(clock.stop)

    def test_fixed_target_authenticated_request_and_secret_redaction(self):
        self.assertEqual(self.adapter.request(self.operation, query=False).state, "active")
        path, timeout, params, headers, body = self.fake.sent[0]
        self.assertEqual((path, timeout), ("/v1/subscriptions/operations", 5))
        self.assertEqual(headers["X-Subscription-MAC"], hmac.digest(SECRET, b"request\n" + body, "sha256").hex())
        self.assertEqual(params["operation_id"], str(self.operation.operation_id))
        self.assertNotIn(SECRET.decode(), repr(self.adapter))
        with self.assertRaises(ValueError):
            SubscriptionProvider(self.fake.send, b"")

    def test_mismatched_identity_stale_receipts_and_wrong_terms_do_not_confirm(self):
        for field, value, expected in [
            ("version", "2", "mismatch"), ("operation_id", str(uuid4()), "mismatch"),
            ("account_id", "43", "mismatch"), ("service", "another", "mismatch"),
            ("generation", "16", "mismatch"), ("action", "stop", "mismatch"),
            ("nonce", "old", "mismatch"), ("operation", "resume", "mismatch"),
            ("observed_at", _utc(START - timedelta(seconds=31)), "stale"),
            ("effective_at", _utc(START + timedelta(seconds=1)), "invalid_term"),
            ("expires_at", _utc(START + timedelta(days=2)), "invalid_term"),
            ("expires_at", _utc(START), "invalid_term"), ("expires_at", "2026-01-01", "invalid_response"),
            ("has_access", 1, "unverified"),
        ]:
            with self.subTest(field=field, value=value):
                self.fake.changes = {field: value}
                self.assertEqual(self.adapter.request(self.operation, query=True).state, expected)

    def test_rejection_observation_cannot_precede_operation_creation(self):
        self.fake.state = "rejected"
        self.fake.changes = {
            "observed_at": _utc(START - timedelta(seconds=1)),
            "never_effective": True,
        }
        self.assertEqual(self.adapter.request(self.operation, query=False).state, "unverified")

    def test_rejection_received_after_deadline_is_not_verified(self):
        self.fake.state = "rejected"
        self.fake.changes = {
            "observed_at": _utc(self.operation.deadline),
            "never_effective": True,
        }
        with patch(
            "django.utils.timezone.now",
            side_effect=[
                self.operation.deadline - timedelta(seconds=1),
                self.operation.deadline - timedelta(seconds=1),
                self.operation.deadline + timedelta(seconds=1),
            ],
        ):
            self.assertEqual(self.adapter.request(self.operation, query=True).state, "unverified")

    def test_activation_observation_cannot_precede_effective_time(self):
        effective = START + timedelta(seconds=5)
        observed = effective - timedelta(microseconds=1)
        self.fake.changes = {
            "observed_at": _utc(observed),
            "effective_at": _utc(effective),
            "expires_at": _utc(effective + timedelta(seconds=self.operation.duration_seconds)),
        }
        with patch("django.utils.timezone.now", return_value=START + timedelta(seconds=10)):
            self.assertEqual(self.adapter.request(self.operation, query=True).state, "invalid_term")

    def test_activation_receipt_local_observation_after_expiry_is_invalid(self):
        operation = Operation(
            uuid4(), "open", "demo", 42, 17, 5, None, START, START + timedelta(hours=2),
        )
        effective = START + timedelta(seconds=1)
        expires = effective + timedelta(seconds=operation.duration_seconds)
        self.fake.changes = {
            "effective_at": _utc(effective),
            "observed_at": _utc(effective),
            "expires_at": _utc(expires),
        }
        with patch("django.utils.timezone.now", return_value=expires + timedelta(seconds=1)):
            self.assertEqual(self.adapter.request(operation, query=True).state, "invalid_term")

    def test_stop_receipt_after_deadline_is_not_verified(self):
        expiry = START + timedelta(days=1)
        stop = Operation(uuid4(), "stop", "demo", 42, 17, 86400, expiry, START, expiry + timedelta(hours=2))
        self.fake.state = "stopped"
        self.fake.changes = {"observed_at": _utc(stop.deadline)}
        with patch(
            "django.utils.timezone.now",
            side_effect=[stop.deadline - timedelta(seconds=1), START, stop.deadline + timedelta(seconds=1)],
        ):
            self.assertEqual(self.adapter.request(stop, query=True).state, "unverified")

    def test_unsigned_rejection_error_status_and_transport_failure_stay_unknown(self):
        self.fake.state = "rejected"
        self.fake.changes = {"never_effective": False}
        self.assertEqual(self.adapter.request(self.operation, query=False).state, "unverified")
        self.fake.key = b"wrong"
        self.assertEqual(self.adapter.request(self.operation, query=False).state, "invalid_mac")
        self.fake.status = 404
        self.assertEqual(self.adapter.request(self.operation, query=True).state, "http_error")
        self.fake.fail = True
        self.assertEqual(self.adapter.request(self.operation, query=True).state, "transport_error")

    def test_malformed_and_oversized_responses(self):
        for raw in (b"[]", b"\xff", b"{}", b'{"state":"active","state":"rejected"}', b"x" * 8193):
            with self.subTest(length=len(raw)):
                def transport(*args, **kwargs):
                    return 200, raw, hmac.digest(SECRET, b"response\n" + raw, "sha256").hex()
                result = SubscriptionProvider(transport, SECRET).request(self.operation, query=False)
                self.assertIn(result.state, ["invalid_response", "mismatch"])

    def test_no_send_after_deadline(self):
        with patch("django.utils.timezone.now", return_value=self.operation.deadline):
            self.assertEqual(self.adapter.request(self.operation, query=False).state, "expired")
        self.assertFalse(self.fake.sent)

    def test_stop_requires_both_provider_observation_and_local_clock_to_reach_expiry(self):
        expiry = START + timedelta(days=1)
        stop = Operation(uuid4(), "stop", "demo", 42, 17, 86400, expiry, START, expiry + timedelta(hours=2))
        self.fake.state = "stopped"
        tick = timedelta(microseconds=1)
        for received, observed, expected in [
            (expiry + timedelta(seconds=5), expiry - tick, "unverified"),
            (expiry - tick, expiry, "unverified"),
            (expiry, expiry, "stopped"),
            (expiry + timedelta(seconds=5), expiry + tick, "stopped"),
            (expiry + timedelta(seconds=30), expiry, "stopped"),
            (expiry + timedelta(seconds=30) + tick, expiry, "stale"),
        ]:
            with (
                self.subTest(received=received, observed=observed),
                patch("django.utils.timezone.now", return_value=received),
            ):
                self.fake.changes = {"observed_at": _utc(observed)}
                self.assertEqual(self.adapter.request(stop, query=True).state, expected)


class ExternalOperationTests(TransactionTestCase):
    def setUp(self):
        self.now = START
        clock = patch("django.utils.timezone.now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.bot = TelegramBot.objects.create(name="模拟接入", telegram_id=123456789, enabled=True)
        self.account = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=TelegramUser.objects.create(telegram_id=444333),
            trx_balance_sun=100_000_000,
        )
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, name="模拟服务", key="demo",
            kind="external", enabled=True, external_ready=True,
        )
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="模拟日卡", subscription_days=1, currency="TRX",
            service=self.service, stock=10, price_sun=10_000_000,
        )
        self.fake = FakeProvider()
        self.registration = (self.bot.pk, self.bot.telegram_id, self.service.key)
        self.send_context = []

        def transport(*args, **kwargs):
            self.send_context.append((
                connection.in_atomic_block, holds.frozen_amount(self.account.pk, "TRX"),
                holds.reserved_quantity(self.product.pk),
            ))
            return self.fake.send(*args, **kwargs)

        provider = SubscriptionProvider(transport, SECRET)
        config = override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={self.registration: provider})
        config.enable()
        self.addCleanup(config.disable)

    def place(self, request_id=None):
        order = place_order(
            ShopOwner(self.bot.pk, self.bot.telegram_id, self.account.user.telegram_id),
            product_id=self.product.pk, expected_product_name=self.product.name, expected_service_id=self.service.pk,
            quantity=1, expected_price_sun=self.product.price_sun, request_id=request_id or uuid4(),
            expected_currency="TRX", expected_subscription_days=1,
        )
        return order.hold

    def test_registration_scope_and_disabled_identity(self):
        self.assertTrue(external.provider_ready(self.service))
        with override_settings(TRUSTED_SUBSCRIPTION_PROVIDERS={}):
            self.assertFalse(external.provider_ready(self.service))
            with self.assertRaises(ShopError):
                self.place()
            self.assertFalse(ShopOrder.objects.exists())
        self.service.external_ready = False
        self.assertFalse(external.provider_ready(self.service))
        self.service.external_ready = True
        self.place()
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=123456780)
        external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get().last_result, "disabled")
        self.assertFalse(self.fake.sent)

    def test_shutdown_before_or_during_claim_prevents_send(self):
        self.place()
        external.process_external_batch(stopping=lambda: True)
        self.assertEqual(SubscriptionOperation.objects.get().attempts, 0)
        checks = iter([False, True])
        external.process_external_batch(stopping=lambda: next(checks))
        task = SubscriptionOperation.objects.get()
        self.assertIsNone(task.lease_id)
        self.assertFalse(task.query_only)
        self.assertFalse(self.fake.sent)

    def test_uncommitted_reservation_cannot_contact_provider(self):
        with self.assertRaisesRegex(RuntimeError, "冻结事务提交后"):
            with transaction.atomic():
                self.place()
                external.process_external_batch()
        self.assertFalse(self.fake.sent)
        self.assertFalse(ShopOrder.objects.exists())
        self.assertFalse(SubscriptionOperation.objects.exists())

    def test_invalid_auth_never_releases_money(self):
        hold = self.place()
        self.fake.key = b"bad"
        self.fake.state = "rejected"
        external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get().last_result, "invalid_mac")
        self.now += timedelta(minutes=1)
        self.fake.key = SECRET
        self.fake.changes = {"account_id": "not-the-owner"}
        external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get().last_result, "mismatch")
        hold.refresh_from_db()
        self.assertEqual(hold.status, "pending")
        self.assertEqual(self.fake.actions, ["open", "query"])
        self.assertEqual(holds.frozen_amount(self.account.pk, "TRX"), 10_000_000)

    def test_outdated_lease_cannot_settle(self):
        hold = self.place()
        self.fake.state = "active"
        original = self.fake.send

        def replaced(*args, **kwargs):
            SubscriptionOperation.objects.update(lease_id=uuid4())
            return original(*args, **kwargs)

        self.fake.send = replaced
        self.assertEqual(external.process_external_batch()["lost"], 1)
        hold.refresh_from_db()
        self.assertEqual(hold.status, "pending")
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_same_lease_expired_during_request_must_query_before_debit(self):
        hold = self.place()
        self.fake.state = "active"
        original = self.fake.send

        def slow(*args, **kwargs):
            self.now += timedelta(seconds=30)
            return original(*args, **kwargs)

        self.fake.send = slow
        self.assertEqual(external.process_external_batch()["lost"], 1)
        hold.refresh_from_db()
        self.assertEqual(hold.status, "pending")
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.fake.send = original
        external.process_external_batch()
        self.assertEqual(self.fake.actions, ["open", "query"])
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -10_000_000)

    def test_same_lease_expired_while_waiting_for_money_locks_cannot_release(self):
        hold = self.place()
        self.fake.state = "rejected"
        lock = holds._lock

        def wait_for_lock(operation_id):
            result = lock(operation_id)
            self.now += timedelta(seconds=30)
            return result

        with patch.object(holds, "_lock", side_effect=wait_for_lock):
            self.assertEqual(external.process_external_batch()["lost"], 1)
        hold.refresh_from_db()
        self.assertEqual(hold.status, "pending")
        self.assertEqual(holds.frozen_amount(self.account.pk, "TRX"), 10_000_000)
        external.process_external_batch()
        hold.refresh_from_db()
        self.assertEqual(self.fake.actions, ["open", "query"])
        self.assertEqual(hold.status, "released")

    def test_late_receipt_after_takeover_and_manual_release_is_evidence_only(self):
        hold = self.place()
        self.now = hold.deadline - timedelta(seconds=30)
        operator = get_user_model().objects.create_user(username="resolver", is_staff=True, is_superuser=True)
        self.fake.state = "active"
        original = self.fake.send

        def late(*args, **kwargs):
            self.now = hold.deadline
            external.process_external_batch()
            hold.refresh_from_db()
            holds.resolve(
                hold.operation_id, decision="release", operator_id=operator.pk, version=hold.version,
                reason="人工确认未开通", evidence="合成记录", confirmed=True,
            )
            return original(*args, **kwargs)

        self.fake.send = late
        self.assertEqual(external.process_external_batch()["lost"], 1)
        hold.refresh_from_db()
        self.assertEqual((hold.status, hold.late_result), ("released", "success"))
        self.assertEqual(hold.events.filter(kind="late_success").count(), 1)
        self.assertEqual(hold.operations.get().status, "manual")
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertFalse(ShopSubscription.objects.exists())

    def test_open_timeout_then_query_and_settle_once(self):
        request_id = uuid4()
        hold = self.place(request_id)
        self.assertFalse(self.fake.sent)
        self.assertEqual(self.place(request_id).pk, hold.pk)
        self.assertEqual(SubscriptionOperation.objects.count(), 1)
        self.fake.fail = True
        external.process_external_batch()
        self.assertEqual(self.send_context, [(False, 10_000_000, 1)])
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.now += timedelta(seconds=10)
        self.fake.fail = False
        self.fake.state = "active"
        external.process_external_batch()
        external.process_external_batch()
        self.assertEqual(self.fake.actions, ["open", "query"])
        self.assertEqual({p[2]["operation_id"] for p in self.fake.sent}, {str(hold.operation_id)})
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -10_000_000)
        self.assertEqual(ShopSubscription.objects.get().starts_at, self.now)
        self.assertEqual(holds.frozen_amount(self.account.pk, "TRX"), 0)
        self.assertEqual(ShopProduct.objects.get().stock, 9)
        self.assertEqual(ShopAccount.objects.get().trx_balance_sun, 90_000_000)
        self.assertEqual(SubscriptionOperation.objects.get(action="stop").next_attempt_at, self.now + timedelta(days=1))

    def test_missing_after_crash_reuses_original_operation(self):
        hold = self.place()
        SubscriptionOperation.objects.update(
            attempts=1, query_only=True, lease_id=uuid4(), lease_until=self.now + timedelta(seconds=30),
        )
        self.assertEqual(external.process_external_batch()["processed"], 0)
        self.now += timedelta(seconds=30)
        self.fake.state = "missing"
        external.process_external_batch()
        self.now += timedelta(seconds=30)
        self.fake.state = "rejected"
        external.process_external_batch()
        self.assertEqual(self.fake.actions, ["query", "open"])
        self.assertEqual({p[2]["operation_id"] for p in self.fake.sent}, {str(hold.operation_id)})
        hold.refresh_from_db()
        self.assertEqual(hold.status, "released")
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertEqual(holds.reserved_quantity(self.product.pk), 0)

    def test_accepted_then_deadline_never_releases_or_reopens(self):
        hold = self.place()
        external.process_external_batch()
        self.now = hold.deadline - timedelta(seconds=1)
        external.process_external_batch()
        hold.refresh_from_db()
        self.assertEqual(hold.status, "pending")
        self.now = hold.deadline
        external.process_external_batch()
        external.process_external_batch()
        hold.refresh_from_db()
        self.assertEqual(self.fake.actions, ["open", "query"])
        self.assertEqual(hold.status, "manual")
        self.assertEqual(hold.events.filter(kind="manual").count(), 1)
        self.assertEqual(holds.frozen_amount(self.account.pk, "TRX"), 10_000_000)
        self.assertEqual(holds.reserved_quantity(self.product.pk), 1)
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_late_reply_is_recorded_without_changing_money(self):
        hold = self.place()
        self.now = hold.deadline - timedelta(seconds=1)
        self.fake.state = "active"
        original = self.fake.send

        def late(*args, **kwargs):
            self.now = hold.deadline
            return original(*args, **kwargs)

        self.fake.send = late
        external.process_external_batch()
        hold.refresh_from_db()
        self.assertEqual((hold.status, hold.late_result), ("manual", "success"))
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertFalse(ShopSubscription.objects.exists())

    def test_waiting_for_account_lock_cannot_extend_deadline(self):
        hold = self.place()
        self.now = hold.deadline - timedelta(seconds=1)
        self.fake.state = "rejected"
        lock = holds._lock

        def wait_for_lock(operation_id):
            result = lock(operation_id)
            self.now = hold.deadline
            return result

        with patch.object(holds, "_lock", side_effect=wait_for_lock):
            external.process_external_batch()
        hold.refresh_from_db()
        self.assertEqual((hold.status, hold.late_result), ("manual", "failure"))
        self.assertEqual(holds.frozen_amount(self.account.pk, "TRX"), 10_000_000)
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def _resolve_before_worker_restart(self, decision):
        operator = get_user_model().objects.create_user(username="operator", is_staff=True, is_superuser=True)
        hold = self.place()
        self.now = hold.deadline
        self.assertEqual(holds.expire_due(), 1)
        hold.refresh_from_db()
        holds.resolve(
            hold.operation_id, decision=decision, operator_id=operator.pk, version=hold.version,
            reason="核实原操作记录", evidence="合成回执", confirmed=True,
            effective_at=hold.created_at if decision == "settle" else None,
        )
        self.assertEqual(hold.operations.get(action="open").status, "pending")
        self.assertEqual(external.process_external_batch(), {"processed": 1, "expired": 0, "manual": 1})
        self.assertEqual(external.process_external_batch()["processed"], 0)
        self.assertFalse(self.fake.sent)
        self.assertEqual(hold.operations.get(action="open").status, "manual")
        hold.refresh_from_db()
        self.assertEqual(hold.manual_at, hold.deadline)
        return hold

    def test_manual_settlement_is_not_reclassified_as_external_success(self):
        hold = self._resolve_before_worker_restart("settle")
        self.assertEqual(hold.status, "settled")
        self.assertEqual(hold.operations.get(action="stop").status, "pending")
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -10_000_000)

    def test_manual_release_is_not_reclassified_as_external_rejection(self):
        hold = self._resolve_before_worker_restart("release")
        self.assertEqual(hold.status, "released")
        self.assertEqual(hold.operations.count(), 1)
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_renew_supersedes_old_stop_and_resume_creates_new_term(self):
        self.fake.state = "active"
        self.place()
        external.process_external_batch()
        self.now += timedelta(hours=1)
        self.place()
        external.process_external_batch()
        self.now = START + timedelta(days=1)
        external.process_external_batch()
        self.assertEqual(self.fake.actions, ["open", "renew"])
        self.assertEqual(SubscriptionOperation.objects.get(action="stop", status="obsolete").previous_expiry, self.now)
        self.assertEqual(ShopSubscription.objects.get().expires_at, START + timedelta(days=2))
        self.now = START + timedelta(days=2)
        self.fake.state = "accepted"
        external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get(action="stop", status="pending").last_result, "accepted")
        self.now += timedelta(seconds=10)
        self.fake.state = "stopped"
        external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get(action="stop", status="verified").last_result, "stopped")
        self.fake.state = "active"
        self.place()
        external.process_external_batch()
        self.assertEqual(self.fake.actions, ["open", "renew", "stop", "query", "resume"])
        self.assertEqual(ShopSubscription.objects.get().starts_at, self.now)

    def test_pre_expiry_stop_receipt_keeps_querying_the_same_operation(self):
        self.fake.state = "active"
        self.place()
        external.process_external_batch()
        stop = SubscriptionOperation.objects.get(action="stop")
        self.now = stop.previous_expiry + timedelta(seconds=5)
        self.fake.state = "stopped"
        self.fake.changes = {"observed_at": _utc(stop.previous_expiry - timedelta(seconds=5))}
        external.process_external_batch()
        stop.refresh_from_db()
        self.assertEqual((stop.status, stop.last_result, stop.query_only), ("pending", "unverified", True))
        self.assertEqual(stop.next_attempt_at, self.now + timedelta(seconds=10))

        self.now = stop.next_attempt_at
        self.fake.changes = {"observed_at": _utc(stop.previous_expiry)}
        external.process_external_batch()
        stop.refresh_from_db()
        self.assertEqual((stop.status, stop.last_result), ("verified", "stopped"))
        self.assertEqual(self.fake.actions, ["open", "stop", "query"])
        self.assertEqual({p[2]["operation_id"] for p in self.fake.sent[1:]}, {str(stop.operation_id)})
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -10_000_000)

    def test_failed_renewal_leaves_original_term_and_stop_alerts_after_timeout(self):
        self.place()
        self.fake.state = "active"
        external.process_external_batch()
        self.now += timedelta(minutes=5)
        self.place()
        self.fake.state = "rejected"
        external.process_external_batch()
        self.now = START + timedelta(days=1)
        self.assertEqual(ShopSubscription.objects.get().expires_at, self.now)
        self.fake.state = "stopped"
        self.fake.changes = {"has_access": True}
        external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get(action="stop").last_result, "unverified")
        self.now += timedelta(hours=2)
        with self.assertLogs(external.logger, level="ERROR"):
            external.process_external_batch()
        self.assertEqual(SubscriptionOperation.objects.get(action="stop").status, "alert")
        self.assertEqual(self.fake.actions, ["open", "renew", "stop"])
