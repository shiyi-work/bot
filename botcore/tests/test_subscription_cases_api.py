"""验证仅转人工可见的资金待办、原单裁决、财务汇总与可用余额。"""

from datetime import datetime, timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.api.operator_access import COMMERCE_REVIEWER_GROUP, OPERATOR_GROUP, SUBSCRIPTION_RESOLVER_GROUP
from botcore.commerce.models import ShopAccount, ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription
from botcore.models import ModuleSwitch, TelegramBot, TelegramBotUser, TelegramUser
from botcore.subscriptions.hold_models import SubscriptionHold
from botcore.subscriptions.holds import confirm, expire
from botcore.subscriptions.models import SubscriptionService


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True, ALLOWED_HOSTS=["127.0.0.1"])
class SubscriptionCaseApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("case-admin")
        cls.staff = get_user_model().objects.create_user("case-resolver", is_staff=True)
        cls.staff.groups.add(Group.objects.get(name=SUBSCRIPTION_RESOLVER_GROUP))
        cls.bot = TelegramBot.objects.create(name="外部订阅", telegram_id=701)
        cls.buyer = TelegramUser.objects.create(telegram_id=801)
        TelegramBotUser.objects.create(bot=cls.bot, user=cls.buyer)
        cls.account = ShopAccount.objects.create(
            bot=cls.bot, user=cls.buyer, telegram_bot_id=cls.bot.telegram_id,
            trx_balance_sun=100_000_001, usdt_balance_sun=8_000_000,
        )
        cls.hold = cls.make_hold(cls.account)
        cls.url = reverse("subscription-case-list")
        cls.detail = reverse("subscription-case-detail", args=[cls.hold.operation_id])
        cls.resolve = reverse("subscription-case-resolve", args=[cls.hold.operation_id])

    @staticmethod
    def make_hold(account, *, manual=True, currency="TRX", amount=10_000_001):
        service = SubscriptionService.objects.create(
            bot=account.bot, telegram_bot_id=account.telegram_bot_id, key=uuid4().hex,
            kind="external", name="内部核对服务", external_ready=True,
        )
        product = ShopProduct.objects.create(
            bot=account.bot, name="日卡", currency=currency, price_sun=amount,
            stock=8, service=service, subscription_days=1,
        )
        start = timezone.now() - timedelta(hours=3 if manual else 1)
        order = ShopOrder.objects.create(
            account=account, product=product, service=service, product_name="原套餐", request_id=uuid4(),
            quantity=1, currency=currency, unit_price_sun=amount, total_sun=amount, status="pending",
            subscription_days=1, created_at=start,
        )
        hold = SubscriptionHold.objects.create(
            order=order, operation_id=order.public_id, currency=currency, amount_sun=amount,
            quantity=1, created_at=start, deadline=start + timedelta(hours=2),
        )
        return expire(hold.operation_id) if manual else hold

    def setUp(self):
        self.client = APIClient(HTTP_HOST="127.0.0.1")
        self.client.force_login(self.staff)
        self.decision = {
            "version": self.hold.version, "decision": "release", "reason": "服务未开通",
            "evidence": "脱敏核实记录", "confirmed": True,
        }

    def post(self, **changes):
        return self.client.post(self.resolve, {**self.decision, **changes}, format="json")

    def test_only_manual_history_is_visible_without_other_financial_permissions(self):
        automatic = self.make_hold(self.account, manual=False)
        self.assertEqual(self.url, "/api/commerce/subscription-cases/")
        response = self.client.get(self.url)
        self.assertIn("no-store", response["Cache-Control"])
        row, = response.json()["results"]
        self.assertEqual(row["operation_id"], str(self.hold.operation_id))
        self.assertEqual(row["service_name"], "内部核对服务")
        self.assertEqual(row["product_name"], "原套餐")
        self.assertEqual(row["amount"], "10.000001")
        self.assertEqual(row["manual_at"], row["deadline"])
        self.assertTrue({"reason", "evidence", "events", "operator_id"}.isdisjoint(row))
        detail = self.client.get(self.detail).json()
        self.assertTrue({"telegram_user_id", "balance", "user", "account"}.isdisjoint(detail))
        self.assertEqual(detail["events"][0]["kind"], "manual")
        self.assertNotIn("balance_before", detail["events"][0])
        for endpoint in ("order-center", "shop-order-list", "shop-balance-adjustment-list", "telegram-user-list"):
            self.assertEqual(self.client.get(reverse(endpoint)).status_code, 403)
        hidden = reverse("subscription-case-detail", args=[automatic.operation_id])
        self.assertEqual(self.client.get(hidden).status_code, 404)
        confirm(automatic.operation_id, result="failure")
        self.assertEqual(self.client.get(hidden).status_code, 404)
        self.assertEqual(self.client.post(hidden + "resolve/", self.decision, format="json").status_code, 404)
        self.assertEqual(self.client.get(self.url, {"status": "all"}).json()["count"], 1)

    def test_global_scope_pagination_search_and_invalid_filters(self):
        other_bot = TelegramBot.objects.create(name="新机器人", telegram_id=702)
        other = ShopAccount.objects.create(bot=other_bot, user=self.buyer, telegram_bot_id=other_bot.telegram_id)
        hold = self.make_hold(other)
        page = self.client.get(self.url, {"page_size": 1}).json()
        self.assertEqual(page["count"], 2)
        self.assertIsNotNone(page["next"])
        for params in ({"bot": other_bot.pk}, {"search": hold.operation_id.hex}, {"search": str(hold.operation_id)}):
            row, = self.client.get(self.url, params).json()["results"]
            self.assertEqual(row["bot"], other_bot.pk)
        self.assertEqual(self.client.get(self.url, {"search": "原套"}).json()["count"], 2)
        for bad in ({"status": "pending"}, {"bot": 0}, {"status": ["all", "manual"]}):
            self.assertEqual(self.client.get(self.url, bad).status_code, 400)

    def test_permissions_revocation_and_module_boundary(self):
        self.staff.groups.set(Group.objects.filter(name__in=(COMMERCE_REVIEWER_GROUP, OPERATOR_GROUP)))
        for url in (self.url, self.detail):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.post().status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.detail).status_code, 200)
        for key in ("subscriptions", "commerce"):
            ModuleSwitch.objects.update_or_create(key=key, defaults={"enabled": False})
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.post().status_code, 403)
            ModuleSwitch.objects.filter(key=key).delete()
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 401)
        with override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False):
            self.assertEqual(self.client.get(self.detail).status_code, 401)
            self.assertEqual(self.post().status_code, 401)
        self.hold.refresh_from_db()
        self.assertEqual(self.hold.status, "manual")

    def test_staff_disabled_while_submitting_cannot_resolve(self):
        self.client.force_authenticate(user=self.staff)
        get_user_model().objects.filter(pk=self.staff.pk).update(is_active=False)
        self.assertEqual(self.post().status_code, 403)
        self.hold.refresh_from_db()
        self.assertEqual(self.hold.status, "manual")

    def test_strict_input_and_conflict_leave_reservations_untouched(self):
        for changes in (
            {"confirmed": 1}, {"confirmed": False}, {"version": True}, {"version": "2"},
            {"reason": ""}, {"evidence": " "}, {"reason": "a" * 501}, {"decision": "cancel"},
            {"amount": "0.1"}, {"operator_id": self.admin.pk}, {"effective_at": timezone.now().isoformat()},
            {"decision": "settle"}, {"decision": "settle", "effective_at": "2026-01-01T12:00:00"},
            {"decision": "settle", "effective_at": (timezone.now() + timedelta(hours=1)).isoformat()},
        ):
            with self.subTest(fields=changes.keys()):
                self.assertEqual(self.post(**changes).status_code, 400)
        self.assertEqual(self.post(version=1).status_code, 409)
        self.assertEqual(self.client.post(self.resolve, [], format="json").status_code, 400)
        self.assertEqual(self.client.patch(self.detail, {"status": "settled"}, format="json").status_code, 405)
        self.hold.refresh_from_db()
        self.assertEqual(self.hold.status, "manual")
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_release_requires_csrf_and_preserves_original_decision(self):
        client = APIClient(HTTP_HOST="127.0.0.1", enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(self.resolve, self.decision, format="json").status_code, 403)
        token = client.get(reverse("backoffice-session")).json()["csrf_token"]
        response = client.post(self.resolve, self.decision, format="json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "released")
        self.assertEqual(data["operator_id"], self.staff.pk)
        self.assertEqual(data["events"][-1]["kind"], "release")
        self.assertEqual(self.post(reason="重复点击").json(), data)
        self.assertEqual(self.post(decision="settle", effective_at=timezone.now().isoformat()).status_code, 409)
        self.assertEqual(self.client.get(self.url).json()["count"], 0)
        self.assertEqual(self.client.get(self.url, {"status": "released"}).json()["count"], 1)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertEqual(ShopProduct.objects.get().stock, 8)

    def test_settlement_preserves_receipt_microseconds_and_rejects_pre_freeze_or_lossy_times(self):
        frozen = self.hold.created_at.replace(microsecond=123456)
        ShopOrder.objects.filter(pk=self.hold.order_id).update(created_at=frozen - timedelta(microseconds=5))
        SubscriptionHold.objects.filter(pk=self.hold.pk).update(created_at=frozen)
        for invalid in (
            (frozen - timedelta(microseconds=1)).isoformat(),
            frozen.isoformat().replace(".123456", ".1234567"),
        ):
            with self.subTest(value=invalid):
                self.assertEqual(self.post(decision="settle", effective_at=invalid).status_code, 400)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        hold = confirm(self.hold.operation_id, result="success", effective_at=frozen)
        detail = self.client.get(self.detail).json()
        receipt = detail["events"][-1]["effective_at"]
        self.assertEqual(datetime.fromisoformat(receipt), frozen)
        decision = {"version": hold.version, "decision": "settle", "effective_at": receipt}
        first = self.post(**decision)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["effective_at"], receipt)
        self.assertEqual(self.post(**{**decision, "effective_at": frozen.isoformat()}).json(), first.json())
        different = (frozen + timedelta(microseconds=1)).isoformat()
        self.assertEqual(self.post(**{**decision, "effective_at": different}).status_code, 409)
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -10_000_001)
        self.assertEqual(ShopSubscription.objects.get().expires_at, frozen + timedelta(days=1))
        self.assertEqual(hold.operations.get(action="stop").next_attempt_at, frozen + timedelta(days=1))

    def test_late_result_recheck_and_settle_once(self):
        effective = self.hold.created_at + timedelta(minutes=2)
        hold = confirm(self.hold.operation_id, result="success", effective_at=effective)
        self.assertEqual(self.post().status_code, 409)
        detail = self.client.get(self.detail).json()
        self.assertEqual(detail["late_result"], "success")
        self.assertEqual(detail["events"][-1]["kind"], "late_success")
        self.assertEqual(detail["version"], hold.version)
        decision = {
            "version": hold.version, "decision": "settle", "effective_at": effective.isoformat(),
            "reason": "已核实开通",
        }
        first = self.post(**decision)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["status"], "settled")
        self.assertEqual(self.post(**decision).json(), first.json())
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -10_000_001)
        self.assertEqual(ShopProduct.objects.get().stock, 7)
        self.assertEqual(ShopSubscription.objects.get().starts_at, effective)
        self.client.force_login(self.admin)
        detail = self.client.get(reverse("shop-order-detail", args=[hold.operation_id])).json()
        self.assertEqual(detail["ledger"]["amount"], "-10.000001")
        self.assertEqual(detail["hold_status"], "settled")
        totals = self.client.get(reverse("order-center")).json()["summary"]["shop"]["amounts"]
        self.assertEqual(totals["TRX"], "10.000001")

    def test_adjustment_rejects_old_versions_after_freeze_and_release_without_ledger_changes(self):
        self.client.force_login(self.admin)
        wallet_url = reverse("telegram-user-detail", args=[self.buyer.pk])
        adjustment_url = reverse("shop-balance-adjustment-list")
        initial = self.client.get(wallet_url, {"bot": self.bot.pk}).json()
        self.make_hold(self.account, manual=False, currency="USDT", amount=1_500_000)
        frozen = self.client.get(wallet_url, {"bot": self.bot.pk}).json()
        self.assertNotEqual(initial["balance_version"], frozen["balance_version"])
        payload = {
            "bot": self.bot.pk, "user": self.buyer.pk, "telegram_bot_id": str(self.bot.telegram_id),
            "telegram_user_id": str(self.buyer.telegram_id), "reason": "核验钱包版本", "currency": "TRX",
            "expected_balance": initial["trx_balance"], "target_balance": "80",
            "balance_version": initial["balance_version"], "request_id": str(uuid4()),
        }
        self.assertEqual(self.client.post(adjustment_url, payload, format="json").status_code, 409)
        payload["balance_version"] = frozen["balance_version"]
        below_hold = self.client.post(adjustment_url, {**payload, "target_balance": "10"}, format="json")
        self.assertEqual(below_hold.status_code, 409)
        self.assertEqual(self.post().status_code, 200)
        released = self.client.get(wallet_url, {"bot": self.bot.pk}).json()
        self.assertNotEqual(released["balance_version"], frozen["balance_version"])
        self.assertEqual(self.client.post(adjustment_url, payload, format="json").status_code, 409)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        payload["balance_version"] = released["balance_version"]
        self.assertEqual(self.client.post(adjustment_url, payload, format="json").status_code, 201)
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, -20_000_001)

    def test_wallet_and_order_totals_do_not_recognize_unsettled_revenue(self):
        self.client.force_login(self.admin)
        self.make_hold(self.account, manual=False, currency="USDT", amount=1_500_000)
        wallet_url = reverse("telegram-user-detail", args=[self.buyer.pk])
        orders_url = reverse("shop-order-list")
        order_url = reverse("shop-order-detail", args=[self.hold.operation_id])
        deliver_url = reverse("shop-order-deliver", args=[self.hold.operation_id])
        for released in (False, True):
            with self.subTest(released=released):
                if released:
                    self.assertEqual(self.post().status_code, 200)
                row = self.client.get(wallet_url, {"bot": self.bot.pk}).json()
                self.assertEqual(row["trx_balance"], "100.000001")
                self.assertEqual(row["trx_frozen"], "0" if released else "10.000001")
                self.assertEqual(row["trx_available"], "100.000001" if released else "90")
                self.assertEqual((row["usdt_frozen"], row["usdt_available"]), ("1.5", "6.5"))
                data = self.client.get(orders_url).json()
                self.assertEqual(data["summary"]["amounts"], {"TRX": "0", "USDT": "0"})
                self.assertEqual(data["summary"]["status_counts"]["pending"], 1 if released else 2)
                detail = self.client.get(order_url).json()
                self.assertEqual(detail["hold_status"], "released" if released else "manual")
                self.assertEqual(detail["hold_amount"], "10.000001")
                self.assertIsNone(detail["ledger"])
                self.assertEqual(self.client.post(deliver_url, {"bot": self.bot.pk}, format="json").status_code, 409)
                center = self.client.get(reverse("order-center"), {"pending": 1}).json()
                self.assertEqual(center["count"], 1 if released else 2)
                self.assertEqual(center["summary"]["shop"]["amounts"]["TRX"], "0")
