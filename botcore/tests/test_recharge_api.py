"""后台按机器人核查自动充值、历史申请和收款配置。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.api.operator_access import COMMERCE_REVIEWER_GROUP, OPERATOR_GROUP
from botcore.commerce.auto_recharge import create_recharge_order, credit_confirmed_recharge
from botcore.commerce.models import ShopAccount, ShopLedgerEntry
from botcore.commerce.recharge_notifications import enqueue_recharge_notification
from botcore.commerce.recharges import ShopReceivingAddress, ShopRechargeRequest, confirm_recharge
from botcore.commerce.services import ShopOwner, format_sun
from botcore.models import OperationLog, TelegramBot, TelegramUser, TronTransferEvent
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tron.addresses import hex_to_address
from botcore.tron.confirmed_receipts import ConfirmedReceipt


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True, ALLOWED_HOSTS=["127.0.0.1"])
class RechargeApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("recharge-admin")
        cls.reviewer = get_user_model().objects.create_user("recharge-reviewer", is_staff=True)
        cls.reviewer.groups.add(Group.objects.get(name=COMMERCE_REVIEWER_GROUP))
        cls.bot = TelegramBot.objects.create(name="测试商城", enabled=True, telegram_id=9_007_199_254_740_993)
        cls.other = TelegramBot.objects.create(name="测试商城", telegram_id=102)
        cls.user = TelegramUser.objects.create(telegram_id=9_007_199_254_740_995)
        cls.owner = ShopOwner(cls.bot.pk, cls.bot.telegram_id, cls.user.telegram_id)
        cls.address = hex_to_address("ab" * 20)
        cls.alternate = hex_to_address("cd" * 20)
        cls.update = {
            "telegram_bot_id": str(cls.bot.telegram_id), "address": cls.address, "enabled": True,
            "previous_address": "", "previous_enabled": False,
        }
        cls.settings_url = reverse("shop-recharge-address", args=[cls.bot.pk])
        cls.bots_url = reverse("shop-recharge-bots")
        cls.collection = reverse("shop-recharge-list")

    def setUp(self):
        self.enterContext(simulate_recharge_worker())
        self.client = APIClient(HTTP_HOST="127.0.0.1")
        self.client.force_login(self.admin)

    def put(self, **changes):
        return self.client.put(self.settings_url, {**self.update, **changes}, format="json")

    @override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_local_console_reads_recharges_directly_without_review_or_address_access(self):
        self.assertEqual(self.put().status_code, 200)
        order = create_recharge_order(self.owner, currency="TRX", amount_text="1", expected_address=self.address)
        detail = reverse("shop-recharge-detail", args=[order.order_number])
        self.client.logout()
        session = self.client.get(reverse("backoffice-session")).json()
        self.assertTrue(session["local_access"])
        self.assertFalse(session["authenticated"])
        self.assertIn("commerce.recharges", session["capabilities"])
        self.assertNotIn("commerce.review", session["capabilities"])
        self.assertNotIn("commerce.orders", session["capabilities"])
        self.assertEqual(self.client.get(self.bots_url).status_code, 200)
        response = self.client.get(self.collection, {"bot": self.bot.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["order_number"], order.order_number)
        self.assertEqual(response.json()["summary"]["status_counts"]["pending"], 1)
        self.assertEqual(self.client.get(detail, {"bot": self.bot.pk}).status_code, 200)
        self.assertEqual(self.client.get(self.settings_url).status_code, 401)
        self.assertEqual(self.put(enabled=False).status_code, 401)
        self.assertTrue(ShopReceivingAddress.objects.get().enabled)
        for headers in ({"HTTP_X_FORWARDED_FOR": "127.0.0.1"}, {"REMOTE_ADDR": "192.0.2.1"}):
            for url in (self.bots_url, self.collection, detail):
                self.assertEqual(self.client.get(url, **headers).status_code, 401)
        self.client.force_login(get_user_model().objects.create_user("local-operator", is_staff=True))
        self.assertEqual(self.client.get(self.collection).status_code, 403)

    def test_formal_queries_require_staff_reviewer_or_staff_admin_and_configuration_requires_staff_admin(self):
        self.client.logout()
        for url in (self.bots_url, self.collection, self.settings_url):
            self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.put().status_code, 401)
        operator = get_user_model().objects.create_user("operator", is_staff=True)
        operator.groups.add(Group.objects.get(name=OPERATOR_GROUP))
        nonstaff = get_user_model().objects.create_user("nonstaff", is_superuser=True)
        for member in (operator, nonstaff, self.reviewer):
            self.client.force_login(member)
            self.assertEqual(self.client.get(self.settings_url).status_code, 403)
            self.assertEqual(self.put().status_code, 403)
            for url in (self.collection, self.bots_url):
                self.assertEqual(self.client.get(url).status_code, 200 if member == self.reviewer else 403)
        self.reviewer.groups.clear()
        self.assertEqual(self.client.get(self.collection).status_code, 403)
        self.assertFalse(ShopReceivingAddress.objects.exists())

    def test_bot_choices_show_minimal_fields_and_exact_identity_beyond_first_page(self):
        self.client.force_login(self.reviewer)
        response = self.client.get(self.bots_url, {"search": "测试", "page_size": 1}).json()
        self.assertEqual(response["count"], 2)
        self.assertEqual(response["results"], [{
            "id": self.bot.pk, "name": self.bot.name, "telegram_bot_id": str(self.bot.telegram_id),
        }])
        self.assertEqual(self.client.get(self.bots_url, {"id": self.other.pk}).json()["results"][0]["id"], self.other.pk)
        self.assertEqual(self.client.get(self.bots_url, {"id": -1}).status_code, 400)

    def test_change_replay_stale_and_rotated_identity_keep_order_snapshot(self):
        empty = self.client.get(self.settings_url).json()
        self.assertEqual(empty, {
            "bot": self.bot.pk, "telegram_bot_id": str(self.bot.telegram_id), "address": "", "enabled": False,
        })
        for _ in range(2):
            self.assertEqual(self.put().json(), {**empty, "address": self.address, "enabled": True})
        order = create_recharge_order(self.owner, currency="USDT", amount_text="5.00", expected_address=self.address)
        self.assertEqual(self.put(address=self.alternate).status_code, 409)
        self.assertEqual(self.put(
            address=self.alternate, previous_address=self.address, previous_enabled=True, enabled=False,
        ).status_code, 200)
        self.assertEqual(self.put().status_code, 409)
        self.assertEqual(self.client.get(self.settings_url).json(), {**empty, "address": self.alternate})
        self.assertEqual(list(LogEntry.objects.order_by("pk").values_list("action_flag", flat=True)), [ADDITION, CHANGE])
        self.assertEqual(OperationLog.objects.filter(resource="settings", action="update_settings").count(), 5)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=103)
        self.assertEqual(self.put().status_code, 409)
        self.assertEqual(self.client.get(self.settings_url).json(), {**empty, "telegram_bot_id": "103"})
        order.refresh_from_db()
        self.assertEqual(order.receiving_address, self.address)
        self.assertEqual(ShopReceivingAddress.objects.get().address, self.alternate)
        self.assertEqual(self.client.get(self.collection).json()["results"][0]["telegram_bot_id"], str(self.bot.telegram_id))

    def test_address_rejects_invalid_duplicate_unauthenticated_and_stale_operator(self):
        client = APIClient(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1")
        client.force_login(self.admin)
        self.assertEqual(client.put(self.settings_url, self.update, format="json").status_code, 403)
        for changes in (
            {"address": "T" * 34}, {"telegram_bot_id": self.bot.telegram_id}, {"enabled": "false"},
            {"previous_enabled": 0}, {"address": ""}, {"bot": self.other.pk},
        ):
            self.assertEqual(self.put(**changes).status_code, 400)
        self.assertEqual(self.put(telegram_bot_id=str(self.other.telegram_id)).status_code, 409)
        with patch("botcore.services.recharge_addresses.get_user_model") as users:
            users.return_value.objects.select_for_update.return_value.filter.return_value.exists.return_value = False
            self.assertEqual(self.put().status_code, 403)
        self.assertFalse(ShopReceivingAddress.objects.exists())
        ShopReceivingAddress.objects.create(bot=self.other, telegram_bot_id=self.other.telegram_id, address=self.address)
        self.assertEqual(self.put().status_code, 409)
        self.assertFalse(LogEntry.objects.exists())
        self.assertFalse(ShopReceivingAddress.objects.filter(bot=self.bot).exists())

    def test_address_change_rolls_back_when_admin_audit_fails(self):
        self.assertEqual(self.put().status_code, 200)
        with patch.object(LogEntry.objects, "log_actions", side_effect=RuntimeError("写入审计失败")):
            with self.assertRaisesMessage(RuntimeError, "写入审计失败"):
                self.put(address=self.alternate, previous_address=self.address, previous_enabled=True)
        self.assertEqual(ShopReceivingAddress.objects.get().address, self.address)
        self.assertEqual(LogEntry.objects.count(), 1)

    def test_automatic_receipt_and_outbox_are_read_only_and_preserve_full_precision(self):
        self.assertEqual(self.put().status_code, 200)
        order = create_recharge_order(self.owner, currency="USDT", amount_text="5.12", expected_address=self.address)
        now = timezone.now()
        order.status = "credited"
        order.amount_sun = order.expected_amount_sun
        order.tx_id = "ab" * 32
        order.redis_event_index = 0
        order.block_number = 9_007_199_254_740_993
        order.credited_at = order.block_timestamp = now
        order.save()
        notice = enqueue_recharge_notification(order, balance_sun=9_007_199_254_740_995)
        detail = reverse("shop-recharge-detail", args=[order.order_number])
        self.client.force_login(self.reviewer)
        row = self.client.get(detail).json()
        self.assertIsNone(row.pop("ledger"))
        self.assertEqual(row["telegram_user_id"], str(self.user.telegram_id))
        self.assertEqual(row["requested_amount"], "5.12")
        self.assertEqual(row["amount"], row["expected_amount"])
        self.assertEqual(row["event_index"], 0)
        self.assertEqual(row["block_number"], str(order.block_number))
        self.assertEqual(row["notification"]["balance"], "9007199254.740995")
        self.assertNotIn("lease_id", row["notification"])
        for search in (order.tx_id.upper(), self.user.telegram_id, order.order_number.lower(), self.address):
            query = {"bot": self.bot.pk, "search": search, "currency": "USDT", "status": "credited"}
            self.assertEqual(self.client.get(self.collection, query).json()["results"], [row])
        self.assertEqual(self.client.get(detail, {"bot": self.other.pk}).status_code, 404)
        self.assertEqual(self.client.get(self.collection, {"bot": self.other.pk}).json()["count"], 0)
        notice.status = "sent"
        notice.sent_at = now
        notice.save()
        self.assertIsNone(self.client.get(detail).json()["notification"]["next_attempt_at"])
        for method in (self.client.patch, self.client.delete, self.client.put, self.client.post):
            self.assertEqual(method(detail, {"status": "pending"}, format="json").status_code, 405)
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_automatic_credit_notification_filters_and_verified_ledger(self):
        self.assertEqual(self.put().status_code, 200)
        order = create_recharge_order(self.owner, currency="TRX", amount_text="5.12", expected_address=self.address)
        tx_id = "a4" * 32
        credited = credit_confirmed_recharge(ConfirmedReceipt(
            tx_id, 0, 100, order.created_at + timedelta(minutes=1), "TRX", "",
            self.alternate, self.address, order.expected_amount_sun,
        ))
        notice = credited.notification
        self.client.force_login(self.reviewer)
        detail = reverse("shop-recharge-detail", args=[order.order_number])
        ledger = self.client.get(detail).json()["ledger"]
        self.assertEqual(ledger, {
            "amount": format_sun(order.expected_amount_sun), "currency": "TRX", "created_at": ledger["created_at"],
        })
        self.assertEqual(datetime.fromisoformat(ledger["created_at"]), ShopLedgerEntry.objects.get().created_at)
        for expected, state, attempts in (
            ("pending", "pending", 0), ("retrying", "pending", 1), ("sending", "sending", 2), ("sent", "sent", 2),
        ):
            notice.status = state
            notice.attempts = attempts
            notice.lease_id = uuid4() if state == "sending" else None
            notice.sent_at = timezone.now() if state == "sent" else None
            notice.save()
            for value in ("none", "pending", "retrying", "sending", "sent"):
                with self.subTest(expected=expected, query=value):
                    query = {"notification_status": value, "mode": "automatic"}
                    page = self.client.get(self.collection, query).json()
                    self.assertEqual(page["count"], int(value == expected))
                    self.assertEqual(page["summary"]["status_counts"]["credited"], int(value == expected))
                    if value == expected:
                        self.assertEqual(page["results"][0]["notification"]["status"], state)
                        self.assertEqual(page["summary"]["amounts"]["TRX"], ledger["amount"])
        self.assertEqual(self.client.get(detail, {"notification_status": "retrying"}).status_code, 404)
        entries = ShopLedgerEntry.objects.all()
        other = ShopAccount.objects.create(bot=self.other, telegram_bot_id=102, user=self.user)
        for field, mismatch in (
            ("amount_sun", 1), ("currency", "USDT"), ("account_id", other.pk), ("reference", f"tron:{tx_id}:1"),
        ):
            with self.subTest(field=field):
                original = getattr(entries.get(), field)
                entries.update(**{field: mismatch})
                self.assertIsNone(self.client.get(detail).json()["ledger"])
                entries.update(**{field: original})

    @override_settings(TRON_REDIS_URL="")
    def test_legacy_sql_receipt_and_shanghai_date_filters(self):
        account = ShopAccount.objects.create(bot=self.bot, user=self.user, telegram_bot_id=self.bot.telegram_id)
        legacy = account.recharges.create(tx_id="d1" * 32, receiving_address=self.address)
        TronTransferEvent.objects.create(
            tx_id=legacy.tx_id.upper(), event_index=7, block_number=80, currency="TRX",
            from_address=self.alternate, to_address=self.address, amount_sun=1_000_001,
        )
        confirm_recharge(legacy.pk, event_index=7, reviewed_by=self.admin, verified=True)
        day_start = datetime(2026, 12, 11, 16, tzinfo=UTC)
        account.recharges.update(created_at=day_start)
        account.recharges.create(tx_id="d2" * 32, receiving_address=self.address)
        account.recharges.exclude(pk=legacy.pk).update(created_at=day_start + timedelta(days=1))
        query = {
            "created_from": "2026-12-12", "created_to": "2026-12-12", "mode": "legacy",
            "notification_status": "none",
        }
        page = self.client.get(self.collection, query).json()
        self.assertEqual(page["count"], 1)
        self.assertEqual(page["summary"], {
            "status_counts": {"credited": 1, "pending": 0, "rejected": 0, "expired": 0},
            "amounts": {"TRX": "1.000001", "USDT": "0"},
        })
        detail = reverse("shop-recharge-detail", args=[legacy.order_number])
        row = self.client.get(detail, query).json()
        self.assertEqual(row["event_index"], 7)
        self.assertEqual(row["ledger"]["amount"], "1.000001")
        self.assertEqual(self.client.get(detail, {"mode": "automatic"}).status_code, 404)
        self.assertEqual(self.client.get(detail, {"created_to": "2026-12-11"}).status_code, 404)

    def test_combined_summary_counts_credits_only_without_queries_per_row(self):
        self.assertEqual(self.put().status_code, 200)
        order = create_recharge_order(self.owner, currency="TRX", amount_text="1", expected_address=self.address)
        credit_confirmed_recharge(ConfirmedReceipt(
            "d3" * 32, 0, 80, order.created_at + timedelta(minutes=1), "TRX", "",
            self.alternate, self.address, order.expected_amount_sun,
        ))
        with CaptureQueriesContext(connection) as single:
            self.client.get(self.collection)
        create_recharge_order(self.owner, currency="TRX", amount_text="2", expected_address=self.address)
        for tx_id, account in (
            ("d4" * 32, order.account),
            ("d5" * 32, ShopAccount.objects.create(bot=self.other, telegram_bot_id=102, user=self.user)),
        ):
            account.recharges.create(
                receiving_address=self.address, tx_id=tx_id, redis_event_index=0, currency="USDT",
                amount_sun=2**63 - 1, status="credited", reviewed_at=timezone.now(), reviewed_by=self.admin,
            )
        with CaptureQueriesContext(connection) as many:
            rows = self.client.get(self.collection).json()
        self.assertEqual(len(many), len(single))
        self.assertEqual(rows["summary"], {
            "status_counts": {"credited": 3, "pending": 1, "rejected": 0, "expired": 0},
            "amounts": {"TRX": format_sun(order.expected_amount_sun), "USDT": "18446744073709.551614"},
        })
        self.assertEqual(self.client.get(self.collection, {"page_size": 1}).json()["summary"], rows["summary"])
        scoped = self.client.get(self.collection, {"bot": self.bot.pk, "mode": "legacy"}).json()
        self.assertEqual(scoped["count"], 1)
        self.assertEqual(scoped["summary"]["amounts"], {"TRX": "0", "USDT": "9223372036854.775807"})

    def test_effective_expiry_and_historical_claims_without_mutating_on_read(self):
        self.assertEqual(self.put().status_code, 200)
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=1)):
            order = create_recharge_order(self.owner, currency="TRX", amount_text="1", expected_address=self.address)
        legacy = ShopRechargeRequest.objects.create(
            account=ShopAccount.objects.get(), tx_id="cd" * 32, receiving_address=self.address,
        )
        for status, expected, label in (("pending", legacy, "待审核"), ("expired", order, "已过期")):
            row, = self.client.get(self.collection, {"status": status}).json()["results"]
            self.assertEqual((row["status"], row["display_status"], row["order_number"]), (status, label, expected.order_number))
            self.assertEqual(row["is_automatic"], expected == order)
            self.assertIsNone(row["notification"])
            self.assertIsNone(row["amount"])
        page = self.client.get(self.collection, {"page_size": 1, "notification_status": "none"}).json()
        self.assertEqual(page["summary"], {
            "status_counts": {"credited": 0, "pending": 1, "rejected": 0, "expired": 1},
            "amounts": {"TRX": "0", "USDT": "0"},
        })
        for mode, expected in (("legacy", legacy), ("automatic", order)):
            row, = self.client.get(self.collection, {"mode": mode}).json()["results"]
            self.assertEqual(row["order_number"], expected.order_number)
        for query in (
            {"currency": "TRC10"}, {"status": "paid"}, {"bot": "invalid"}, {"mode": "manual"},
            {"created_from": "2026-12-15", "created_to": "2026-12-14"}, {"created_to": "2026-11-31"},
            {"notification_status": "failed"},
        ):
            self.assertEqual(self.client.get(self.collection, query).status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
