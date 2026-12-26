"""订阅服务目录、跨机器人启售及已购时段的后台回归。"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db.models import CharField, IntegerField, QuerySet, Value
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.api.products import SubscriptionSerializer
from botcore.commerce.models import ShopAccount, ShopOrder, ShopProduct, ShopSubscription
from botcore.models import ModuleSwitch, TelegramBot, TelegramUser
from botcore.subscriptions.hold_models import SubscriptionHold
from botcore.subscriptions.models import ProductPublication, SubscriptionService
from botcore.subscriptions.terms import activate


SERVICES = "/api/commerce/services/"
PRODUCTS = "/api/commerce/products/"
BATCH = PRODUCTS + "batch-publish/"
SUBSCRIPTIONS = "/api/commerce/subscriptions/"


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class SubscriptionCatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("catalog-test")
        cls.bot, cls.other = [
            TelegramBot.objects.create(name=f"商品测试{index}", telegram_id=9007199254740993 + index, enabled=True)
            for index in range(2)
        ]

    def setUp(self):
        self.client = APIClient()
        self.client.force_login(self.admin)

    def service(self, source=None, **changes):
        owner = source or self.bot
        return self.client.post(SERVICES, {
            "bot": owner.pk, "telegram_bot_id": str(owner.telegram_id),
            "key": "personal", "kind": "reminder", "name": "提醒服务", "enabled": True, **changes,
        }, format="json")

    def product(self, plan, limit=10, **changes):
        return self.client.post(PRODUCTS, {
            "bot": plan["bot"], "service": plan["id"], "name": f"日卡{limit}",
            "currency": "TRX", "stock": 50, "price": "1" if limit == 10 else "0.5",
            "subscription_days": 1, "reminder_limit": limit, "enabled": False,
            "request_id": str(uuid4()), **changes,
        }, format="json")

    def edit(self, item, **changes):
        return self.client.patch(f"{PRODUCTS}{item['id']}/", {
            "bot": item["bot"], "version": item["version"], **changes,
        }, format="json")

    def publish(self, items, request_id=None):
        return self.client.post(BATCH, {
            "request_id": request_id or str(uuid4()),
            "items": [{k: item[k] for k in ("id", "bot", "version")} for item in items],
        }, format="json")

    def test_service_scope_replay_immutable_identity_and_revision(self):
        response = self.service()
        self.assertEqual(response.status_code, 201)
        service = response.json()
        self.assertEqual(service["telegram_bot_id"], str(self.bot.telegram_id))
        self.assertEqual(self.service().status_code, 200)
        self.assertEqual(self.service(name="不同").status_code, 409)
        self.assertEqual(self.service(self.other).status_code, 201)
        page = self.client.get(SERVICES, {"bot": self.bot.pk, "search": "personal", "kind": "reminder"})
        self.assertEqual(page.json()["results"], [service])
        self.assertIn("no-store", page["Cache-Control"])
        url = f"{SERVICES}{service['id']}/"
        change = {"bot": self.bot.pk, "revision": service["revision"], "enabled": False}
        for key in ("key", "telegram_bot_id", "kind", "external_ready"):
            with self.subTest(key=key):
                self.assertEqual(self.client.patch(url, {**change, key: service[key]}, format="json").status_code, 400)
        edited = self.client.patch(url, change, format="json")
        self.assertEqual(edited.status_code, 200)
        self.assertNotEqual(edited.json()["revision"], service["revision"])
        self.assertEqual(self.client.patch(url, change, format="json").status_code, 409)
        self.assertEqual(self.service().status_code, 409)
        self.assertFalse(SubscriptionService.objects.get(pk=service["id"]).enabled)
        self.assertEqual(self.product(service, enabled=True).status_code, 400)
        self.assertEqual(self.product(service).status_code, 201)
        self.assertEqual(self.client.delete(url).status_code, 405)

    def test_strict_service_fields_and_bot_identity(self):
        for data in (
            {"bot": True}, {"enabled": 1}, {"key": "带空格 invalid"}, {"telegram_bot_id": self.bot.telegram_id},
            {"telegram_bot_id": str(2**63)}, {"endpoint": "invalid"}, {"description": False},
            {"external_ready": True}, {"secret": "invalid"}, {"kind": "unknown"},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.service(**data).status_code, 400)
        self.assertEqual(self.service(telegram_bot_id=str(self.other.telegram_id)).status_code, 409)
        self.assertFalse(SubscriptionService.objects.exists())

    def test_external_draft_cannot_sell_or_redeem_without_provider(self):
        self.assertEqual(self.service(kind="external").status_code, 400)
        service = self.service(kind="external", enabled=False).json()
        self.assertFalse(service["external_ready"])
        self.assertEqual(self.product(service).status_code, 400)
        self.assertEqual(self.product(service, 0, cdk_enabled=True).status_code, 400)
        product = self.product(service, 0).json()
        self.assertEqual(self.edit(product, enabled=True).status_code, 400)
        self.assertEqual(self.publish([product]).status_code, 400)
        SubscriptionService.objects.filter(pk=service["id"]).update(enabled=True, external_ready=True)
        self.assertEqual(self.product(service, 0, enabled=True).status_code, 400)
        self.assertFalse(ProductPublication.objects.exists())

    def test_plan_limits_creation_idempotency_and_legacy_compatibility(self):
        service = self.service().json()
        for limit in (False, 0, 10001, "1", 1.0):
            self.assertEqual(self.product(service, limit).status_code, 400)
        self.assertEqual(self.product(service, subscription_days=0).status_code, 400)
        self.assertEqual(self.product(service, service=None).status_code, 400)
        self.assertEqual(self.product(service, bot=self.other.pk).status_code, 404)
        request_id = str(uuid4())
        item = self.product(service, 10000, request_id=request_id).json()
        self.assertEqual(item["service_name"], "提醒服务")
        self.assertEqual(item["service_telegram_bot_id"], str(self.bot.telegram_id))
        self.assertEqual(item["reserved_stock"], 0)
        self.assertEqual(self.edit(item, service=None).status_code, 400)
        self.assertEqual(self.edit(item, reminder_limit=0).status_code, 400)
        self.assertEqual(self.edit(item, reminder_limit=9).status_code, 200)
        self.assertEqual(self.edit(item, enabled=True).status_code, 409)
        replay = self.product(service, 10000, request_id=request_id)
        self.assertEqual((replay.status_code, replay.json()["reminder_limit"]), (200, 9))
        self.assertEqual(self.product(service, 10, request_id=request_id).status_code, 409)
        orphan = self.product(service, 0, service=None).json()
        self.assertEqual(
            {key: orphan[key] for key in (
                "service", "service_name", "service_kind", "service_enabled",
                "service_telegram_bot_id", "reminder_limit", "reserved_stock",
            )},
            {
                "service": None, "service_name": None, "service_kind": None,
                "service_enabled": None, "service_telegram_bot_id": None,
                "reminder_limit": 0, "reserved_stock": 0,
            },
        )
        self.assertEqual(self.edit(orphan, service=service["id"], reminder_limit=9).status_code, 400)

    def test_batch_conflict_rolls_back_and_replay_preserves_sales_and_delisting(self):
        services = [self.service(bot).json() for bot in (self.bot, self.other)]
        products = [self.product(service, limit).json() for service in services for limit in (10, 5)]
        request_id = str(uuid4())
        stale = [*products[:-1], {**products[-1], "version": "old"}]
        self.assertEqual(self.publish(stale, request_id).status_code, 409)
        self.assertFalse(ShopProduct.objects.filter(enabled=True).exists())
        self.assertFalse(ProductPublication.objects.exists())
        self.assertEqual(self.publish([products[0], products[0]]).status_code, 400)
        self.assertEqual(self.publish([]).status_code, 400)
        initial = self.publish(products, request_id)
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json(), {"published": sorted(p["id"] for p in products), "replayed": False})
        self.assertEqual(ShopProduct.objects.filter(enabled=True).count(), 4)
        first = ShopProduct.objects.get(pk=products[0]["id"])
        first.stock, first.enabled = 49, False
        first.save(update_fields=["stock", "enabled"])
        replay = self.publish(list(reversed(products)), request_id)
        self.assertTrue(replay.json()["replayed"])
        first.refresh_from_db()
        self.assertEqual((first.stock, first.enabled), (49, False))
        self.assertEqual(self.publish(products[:1], request_id).status_code, 409)
        self.assertEqual(ProductPublication.objects.count(), 1)

    def test_batch_rechecks_ownership_service_version_and_sold_out_stock(self):
        service = self.service().json()
        item = self.product(service).json()
        self.assertEqual(self.publish([{**item, "bot": self.other.pk}]).status_code, 404)
        self.assertEqual(self.publish([self.product(service, stock=0).json()]).status_code, 409)
        SubscriptionService.objects.filter(pk=service["id"]).update(revision=uuid4())
        self.assertEqual(self.publish([item]).status_code, 409)
        self.assertEqual(self.edit(item, enabled=True).status_code, 409)
        current = self.client.get(f"{PRODUCTS}{item['id']}/").json()
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=9898)
        self.assertEqual(self.publish([current]).status_code, 409)
        self.assertEqual(self.edit(current, enabled=True).status_code, 409)
        self.assertEqual(self.product(service).status_code, 409)
        self.assertFalse(ProductPublication.objects.exists())

    def test_disabled_bot_rejects_service_activation_and_all_publication_paths(self):
        service = self.service().json()
        draft = self.product(service).json()
        live = self.product(service, enabled=True).json()
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        self.assertEqual(self.service(key="new").status_code, 409)
        disabled = self.service(key="new", enabled=False).json()
        response = self.client.patch(f"{SERVICES}{disabled['id']}/", {
            "bot": self.bot.pk, "revision": disabled["revision"], "enabled": True,
        }, format="json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.product(service, enabled=True).status_code, 409)
        self.assertEqual(self.edit(draft, enabled=True).status_code, 409)
        self.assertEqual(self.publish([draft]).status_code, 409)
        self.assertEqual(self.edit(live, enabled=False).status_code, 200)
        self.assertFalse(ShopProduct.objects.filter(enabled=True).exists())
        self.assertFalse(SubscriptionService.objects.get(pk=disabled["id"]).enabled)
        self.assertFalse(ProductPublication.objects.exists())

    def test_batch_write_failure_rolls_back_receipt_and_all_products(self):
        service = self.service().json()
        items = [self.product(service, limit).json() for limit in (5, 10)]
        request_id = str(uuid4())
        update = QuerySet.update

        def fail_after_publish(queryset, **values):
            result = update(queryset, **values)
            if queryset.model is ShopProduct and values == {"enabled": True}:
                raise RuntimeError("模拟启售中断")
            return result

        with patch.object(QuerySet, "update", fail_after_publish), self.assertRaisesMessage(RuntimeError, "模拟启售中断"):
            self.publish(items, request_id)
        self.assertFalse(ProductPublication.objects.exists())
        self.assertFalse(ShopProduct.objects.filter(enabled=True).exists())
        self.assertEqual(self.publish(items, request_id).status_code, 200)
        self.assertEqual(ShopProduct.objects.filter(enabled=True).count(), 2)

    def test_batch_rejects_invalid_items_and_rechecks_operator_before_replay(self):
        service = self.service().json()
        item = self.product(service).json()
        request_id = str(uuid4())
        for changes in ({"id": True}, {"version": 3}, {"bot": str(self.bot.pk)}):
            self.assertEqual(self.publish([{**item, **changes}], request_id).status_code, 400)
        self.assertFalse(ProductPublication.objects.exists())
        self.assertEqual(self.publish([item], request_id).status_code, 200)
        self.admin.is_superuser = False
        self.admin.save(update_fields=["is_superuser"])
        with patch("botcore.api.operator_access.backoffice_user_capabilities", return_value={"commerce.products.manage"}):
            self.assertEqual(self.publish([item], request_id).status_code, 403)
        self.assertEqual(ProductPublication.objects.count(), 1)

    def test_authentication_csrf_and_module_are_required(self):
        service = self.service().json()
        item = self.product(service).json()
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(SERVICES, {}, format="json").status_code, 403)
        self.assertEqual(client.post(BATCH, {}, format="json").status_code, 403)
        client.force_login(get_user_model().objects.create_user("catalog-user", is_staff=True))
        self.assertEqual(client.get(SERVICES).status_code, 403)
        self.assertEqual(client.post(BATCH, {}, format="json").status_code, 403)
        ModuleSwitch.objects.create(pk="subscriptions", enabled=False)
        self.assertEqual(self.client.get(SERVICES).status_code, 403)
        self.assertEqual(self.edit(item, enabled=True).status_code, 403)
        self.assertEqual(self.publish([item]).status_code, 403)

    @override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_local_identity_cannot_manage_new_service_offerings(self):
        service = self.service().json()
        item = self.product(service).json()
        self.client.logout()
        self.assertEqual(self.client.get(SERVICES).status_code, 403)
        self.assertEqual(self.product(service).status_code, 403)
        self.assertEqual(self.edit(item, enabled=True).status_code, 403)
        self.assertEqual(self.publish([item]).status_code, 403)

    def order(self, item, *, pending=False):
        user, _ = TelegramUser.objects.get_or_create(telegram_id=846)
        account, _ = ShopAccount.objects.get_or_create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=user,
        )
        order = ShopOrder(
            account=account, request_id=uuid4(), product_id=item["id"], product_name=item["name"],
            service_id=item["service"], reminder_limit=item["reminder_limit"], status=ShopOrder.Status.PENDING,
            currency="TRX", unit_price_sun=1_000_000, total_sun=1_000_000, quantity=1, subscription_days=1,
        )
        if pending:
            order.save()
        else:
            activate(order, effective_at=timezone.now())
        return order

    def test_held_inventory_invalidates_stale_edits_and_protects_manual_release(self):
        service = self.service(kind="external", enabled=False).json()
        item = self.product(service, 0).json()
        order = self.order(item, pending=True)
        SubscriptionHold.objects.create(
            order=order, operation_id=order.public_id, currency="TRX", amount_sun=order.total_sun, quantity=1,
            deadline=timezone.now() + timedelta(hours=2),
        )
        self.assertEqual(self.edit(item, stock=0).status_code, 409)
        current = self.client.get(PRODUCTS).json()["results"][0]
        self.assertEqual(current["reserved_stock"], 1)
        detail = self.client.get(f"{PRODUCTS}{item['id']}/").json()
        self.assertEqual(detail["reserved_stock"], 1)
        self.assertEqual(detail["version"], current["version"])
        self.assertEqual(self.edit(current, stock=0).status_code, 400)
        unlimited = self.edit(current, stock=None)
        self.assertEqual(unlimited.status_code, 200)
        self.assertEqual(self.edit(unlimited.json(), stock=0).status_code, 400)
        self.assertEqual(self.edit(unlimited.json(), stock=1).status_code, 200)
        change = reverse("admin:botcore_shopproduct_change", args=[item["id"]])
        self.assertContains(self.client.get(change), item["name"])
        self.assertEqual(self.client.post(change, {"stock": 0}).status_code, 403)
        with patch("botcore.commerce.admin.mark_order_delivered") as deliver:
            self.client.post(reverse("admin:botcore_shoporder_changelist"), {
                "action": "mark_delivered", "_selected_action": order.pk, "index": "0",
            })
            deliver.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.status, ShopOrder.Status.PENDING)

    def test_current_and_future_limits_come_from_paid_terms(self):
        service = self.service().json()
        full = self.product(service).json()
        lite = self.product(service, 5).json()
        first, second = self.order(full), self.order(lite)
        self.edit(lite, reminder_limit=3)
        params = {"service": service["id"], "search": service["name"]}
        current = self.client.get(SUBSCRIPTIONS, params).json()["results"][0]
        self.assertEqual(current["service"], service["id"])
        self.assertEqual(current["current_reminder_limit"], 10)
        self.assertEqual(current["next_reminder_limit"], 5)
        self.assertEqual(current["current_product_name"], full["name"])
        self.assertEqual(current["next_product_name"], lite["name"])
        self.assertEqual(current["current_expires_at"], current["next_starts_at"])
        with patch("botcore.api.products.timezone") as clock:
            clock.now.return_value = first.subscription_expires_at
            row = self.client.get(SUBSCRIPTIONS, params).json()["results"][0]
            self.assertEqual((row["current_reminder_limit"], row["next_reminder_limit"]), (5, 0))
            self.assertIsNone(row["next_product_name"])
            clock.now.return_value = second.subscription_expires_at
            expired = self.client.get(SUBSCRIPTIONS, params).json()["results"][0]
            self.assertEqual(expired["status"], "expired")
            self.assertIsNone(expired["current_expires_at"])

    def test_subscription_serializer_without_terms_context_uses_empty_snapshots(self):
        service = self.service().json()
        item = self.product(service).json()
        self.order(item)
        subscription = ShopSubscription.objects.annotate(
            status=Value("active", output_field=CharField()),
            current_id=Value(None, output_field=IntegerField()),
            next_id=Value(None, output_field=IntegerField()),
        ).get(service_id=service["id"])

        row = SubscriptionSerializer(subscription).data

        self.assertEqual(row["current_product_name"], None)
        self.assertEqual(row["next_product_name"], None)
        self.assertEqual(row["current_reminder_limit"], 0)
        self.assertEqual(row["next_reminder_limit"], 0)
