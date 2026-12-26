"""后台商品维护、订阅查询与订单快照。"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from botcore.api.operator_access import COMMERCE_REVIEWER_GROUP, OPERATOR_GROUP, READ_ONLY_GROUP
from botcore.api.products import ProductSerializer
from botcore.commerce.models import ShopProduct, ShopSubscription
from botcore.commerce.services import ShopOwner, credit_balance, place_order
from botcore.models import ModuleSwitch, OperationLog, TelegramBot, TelegramUser


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True, ALLOWED_HOSTS=["127.0.0.1"])
class ProductAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = TelegramBot.objects.create(name="商品测试", telegram_id=9_007_199_254_740_995)
        cls.other = TelegramBot.objects.create(name="其他机器人")
        cls.admin = get_user_model().objects.create_superuser("product-admin")
        cls.products = reverse("shop-product-list")
        cls.subscriptions = reverse("shop-subscription-list")
        cls.body = {
            "bot": cls.bot.pk, "request_id": str(uuid4()), "name": "订阅套餐", "description": "每份一周",
            "currency": "USDT", "price": "1.000001", "stock": 5, "subscription_days": 7, "enabled": True,
        }

    def setUp(self):
        self.client = APIClient(HTTP_HOST="127.0.0.1")
        self.client.force_login(self.admin)

    def create(self, **changes):
        return self.client.post(self.products, {**self.body, **changes}, format="json")

    def edit(self, product, **changes):
        return self.client.patch(reverse("shop-product-detail", args=[product["id"]]), {
            "bot": self.bot.pk, "version": product["version"], **changes,
        }, format="json")

    def test_product_replay_preserves_edits_and_records_only_http_results(self):
        self.assertEqual(self.products, "/api/commerce/products/")
        response = self.create()
        self.assertEqual(response.status_code, 201)
        self.assertIn("no-store", response["Cache-Control"])
        product = response.json()
        saved = ShopProduct.objects.get()
        self.assertEqual(saved.price_sun, 1_000_001)
        expected = {**self.body, "sort_order": 100, "row": 1, "position": 1}
        del expected["request_id"]
        self.assertEqual(product, {
            **expected, "cdk_enabled": False, "id": saved.pk, "bot_name": self.bot.name,
            "telegram_bot_id": str(self.bot.telegram_id), "version": product["version"],
            "service": None, "service_name": None, "service_kind": None, "service_enabled": None,
            "service_telegram_bot_id": None, "reminder_limit": 0, "reserved_stock": 0,
        })
        detail = reverse("shop-product-detail", args=[saved.pk])
        self.assertEqual(detail, f"{self.products}{saved.pk}/")
        self.assertEqual(self.client.get(detail).json(), product)
        self.assertEqual(self.client.get(detail, {"bot": self.other.pk}).status_code, 404)
        update = self.edit(product, enabled=False, price="9223372036854.775807", stock=None, subscription_days=3650)
        self.assertEqual(update.status_code, 200)
        edited = update.json()
        self.assertNotEqual(edited["version"], product["version"])
        self.assertEqual(edited, {
            **product, "enabled": False, "price": "9223372036854.775807", "stock": None,
            "subscription_days": 3650, "version": edited["version"],
        })
        replay = self.create()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), edited)
        self.assertEqual(self.create(stock=None).status_code, 409)
        self.assertEqual(self.create(bot=self.other.pk).status_code, 409)
        self.assertEqual(self.edit(product, name="过期提交").status_code, 409)
        self.assertEqual(ShopProduct.objects.get().price_sun, 2**63 - 1)
        self.assertEqual(self.client.get(detail).json(), edited)
        self.assertEqual(list(OperationLog.objects.filter(resource="shop-products").values_list("action", "status_code")), [
            ("update", 409), ("create", 409), ("create", 409), ("create", 200), ("update", 200), ("create", 201),
        ])

    def test_product_version_is_declared_as_read_only_serializer_field(self):
        self.assertIn("version", ProductSerializer.Meta.fields)
        self.assertTrue(ProductSerializer().fields["version"].read_only)

    def test_pre_cdk_creation_replays_with_default_switch_and_preserves_later_edits(self):
        # 0058 之前的摘要没有商品码开关。后续编辑不改变最初请求的内容。
        legacy = {key: value for key, value in self.body.items() if key not in {"request_id", "price"}}
        legacy["price_sun"] = 1_000_001
        digest = sha256(json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        saved = ShopProduct.objects.create(
            create_request_id=self.body["request_id"], create_request_digest=digest,
            bot=self.bot, name="编辑后的商品", currency="USDT", price_sun=2_000_000,
            subscription_days=7, cdk_enabled=True,
        )
        for fields in ({}, {"cdk_enabled": False}):
            replay = self.create(**fields)
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json()["id"], saved.pk)
            self.assertEqual(replay.json()["name"], saved.name)
            self.assertTrue(replay.json()["cdk_enabled"])
        self.assertEqual(self.create(cdk_enabled=True).status_code, 409)
        self.assertEqual(ShopProduct.objects.get().create_request_digest, digest)

    def test_creation_with_cdk_enabled_binds_the_switch_to_the_request(self):
        created = self.create(cdk_enabled=True)
        self.assertEqual(created.status_code, 201)
        self.assertTrue(created.json()["cdk_enabled"])
        self.assertEqual(self.create(cdk_enabled=True).status_code, 200)
        self.assertEqual(self.create().status_code, 409)
        self.assertEqual(self.create(cdk_enabled=False).status_code, 409)
        self.assertTrue(ShopProduct.objects.get().cdk_enabled)

    @override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_product_list_uses_current_bot_identity_without_per_row_lookups(self):
        self.create()
        self.create(bot=self.other.pk, request_id=str(uuid4()))
        client = APIClient(HTTP_HOST="127.0.0.1")
        with self.assertNumQueries(3):
            rows = client.get(self.products).json()["results"]
        self.assertEqual({row["bot"]: row["telegram_bot_id"] for row in rows}, {
            self.bot.pk: str(self.bot.telegram_id), self.other.pk: None,
        })

    def test_strict_types_limits_and_bound_bot_protect_existing_data(self):
        for key in ("request_id", "name", "bot", "currency", "price"):
            payload = self.body.copy()
            del payload[key]
            self.assertEqual(self.client.post(self.products, payload, format="json").status_code, 400)
        for change in (
            {"request_id": 1}, {"request_id": "bad"}, {"bot": "1"}, {"name": " "}, {"name": 42},
            {"description": "字" * 501}, {"currency": "BTC"}, {"stock": "0"}, {"stock": 2**31},
            {"stock": -1}, {"enabled": 0}, {"cdk_enabled": 1}, {"telegram_bot_id": "123"},
            {"subscription_days": -1}, {"subscription_days": 3651},
            {"subscription_days": True}, {"subscription_days": 7.0}, {"version": "无效"}, {"price_sun": 9},
            *({"price": value} for value in (0, 1.2, "0", "-1", "0.0000001", "1e3", "9223372036854.775808")),
        ):
            with self.subTest(change=change):
                self.assertEqual(self.create(**change).status_code, 400)
        self.assertEqual(self.create(bot=self.other.pk + 100).status_code, 404)
        self.assertFalse(ShopProduct.objects.exists())
        payload = {
            "request_id": str(uuid4()), "name": "普通商品", "price": "0.000001", "currency": "TRX", "bot": self.bot.pk,
        }
        ordinary = self.client.post(self.products, payload, format="json").json()
        self.assertEqual(ordinary["subscription_days"], 0)
        self.assertTrue(ordinary["enabled"])
        self.assertIsNone(ordinary["stock"])
        self.assertEqual(self.edit(ordinary, subscription_days=7).status_code, 400)
        self.assertEqual(self.edit(ordinary, stock=0).json()["stock"], 0)
        product = self.create().json()
        url = reverse("shop-product-detail", args=[product["id"]])
        for change in ({"subscription_days": 0}, {"stock": False}, {"price_sun": 1}, {"request_id": str(uuid4())}, {}):
            self.assertEqual(self.edit(product, **change).status_code, 400)
        for data in ({"bot": self.bot.pk, "stock": 1}, {"version": product["version"], "stock": 1}):
            self.assertEqual(self.client.patch(url, data, format="json").status_code, 400)
        self.assertEqual(self.edit(product, bot=self.other.pk, currency="TRX").status_code, 404)
        self.assertEqual(self.client.put(url, self.body, format="json").status_code, 405)
        self.assertEqual(self.client.delete(url).status_code, 405)
        self.assertEqual(self.client.get(url).json(), product)

    def test_coordinates_before_pagination_replay_and_stale_edits(self):
        plan = self.create(row=4, position=2).json()
        first = self.create(request_id=str(uuid4()), row=1, position=8, subscription_days=0).json()
        second = self.create(request_id=str(uuid4()), row=4, position=1).json()
        last = self.create(request_id=str(uuid4()), row=24, position=1).json()

        def page(number):
            data = self.client.get(self.products, {"bot": self.bot.pk, "page_size": 2, "page": number}).json()
            return [row["id"] for row in data["results"]]

        self.assertEqual(page(1), [first["id"], second["id"]])
        self.assertEqual(page(2), [plan["id"], last["id"]])
        moved = self.edit(plan, row=1, position=1).json()
        self.assertNotEqual(moved["version"], plan["version"])
        self.assertEqual(self.edit(plan, row=3).status_code, 409)
        self.assertEqual(self.edit(moved, enabled=False).json()["position"], 1)
        self.assertEqual(page(1), [plan["id"], first["id"]])
        self.assertEqual(self.create(row=4, position=2).json()["row"], 1)
        self.assertEqual(self.create(row=4, position=1).status_code, 409)

    def test_slot_validation_includes_disabled_products_and_is_per_bot(self):
        product = self.create(row=6, position=2, enabled=False).json()
        other = self.create(request_id=str(uuid4()), row=6, position=2, bot=self.other.pk)
        self.assertEqual(other.status_code, 201)
        new = self.create(request_id=str(uuid4()), row=6, position=3).json()
        self.assertEqual(self.edit(new, position=2).status_code, 400)
        self.assertEqual(self.edit(new, position=4).json()["row"], 6)
        for change in ({"row": 0}, {"row": 2**31}, {"row": "2"}, {"position": 9},
                       {"position": 0}, {"position": False}, {"position": 1.5}, {"position": None}):
            with self.subTest(change=change):
                self.assertEqual(self.edit(product, **change).status_code, 400)
        for values in ({"row": 1}, {"position": 1}, {"row": 6, "position": 2},
                       {"row": 1, "position": 2, "sort_order": 30}):
            self.assertEqual(self.create(request_id=str(uuid4()), **values).status_code, 400)
        self.assertEqual(ShopProduct.objects.count(), 3)

    def test_next_slot_and_legacy_create(self):
        url = self.products + "next-slot/"
        self.assertEqual(self.client.get(url).status_code, 400)
        self.assertEqual(self.client.get(url, {"bot": self.bot.pk}).json(),
                         {"bot": self.bot.pk, "row": 1, "position": 1})
        self.assertEqual(self.client.get(url + "?bot=1&bot=2").status_code, 400)
        created = self.create().json()
        self.assertEqual(self.create(sort_order=100).status_code, 200)
        self.assertEqual(self.create(sort_order=0).status_code, 409)
        moved = self.edit(created, sort_order=11).json()
        self.assertEqual((moved["row"], moved["position"]), (12, 1))
        self.assertEqual(self.client.get(url, {"bot": self.bot.pk}).json()["row"], 13)
        self.assertEqual(self.client.get(url, {"bot": self.other.pk}).json()["row"], 1)
        self.assertEqual(self.edit(moved, row=2**31 - 1).status_code, 200)
        self.assertEqual(self.client.get(url, {"bot": self.bot.pk}).json()["row"], 1)

    def test_rejects_invalid_sort_values_on_create_and_patch(self):
        product = self.create().json()
        for value in (True, "1", 2.5, -1, 2**31, None):
            with self.subTest(value=value):
                self.assertEqual(self.create(sort_order=value).status_code, 400)
                self.assertEqual(self.edit(product, sort_order=value).status_code, 400)
        self.assertEqual(ShopProduct.objects.get().sort_order, 100)

    def test_search_filters_default_pagination_and_invalid_queries(self):
        ShopProduct.objects.bulk_create([
            ShopProduct(bot=self.other, name=f"普通商品{i}", price_sun=1, currency="TRX", row=i+1) for i in range(51)
        ])
        product = self.create(enabled=False).json()
        page = self.client.get(self.products).json()
        self.assertEqual((page["count"], len(page["results"])), (52, 50))
        self.assertEqual(page["results"][0], product)
        self.assertEqual(self.client.get(self.products, {"kind": "ordinary"}).json()["count"], 51)
        for criteria in ({"bot": self.bot.pk}, {"kind": "subscription"}, {"enabled": "false"}, {"search": "每份"}):
            self.assertEqual(self.client.get(self.products, criteria).json()["results"], [product])
        for url, query in (
            (self.products, "kind=invalid"), (self.products, "enabled=invalid"), (self.products, "bot=1&bot=2"),
            (self.subscriptions, "bot=0"), (self.subscriptions, "search=a&search=b"), (self.subscriptions, "status=paid"),
        ):
            self.assertEqual(self.client.get(f"{url}?{query}").status_code, 400)

    @override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_subscription_list_paginates_with_no_per_row_queries(self):
        user = TelegramUser.objects.create(telegram_id=1234)
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, user.telegram_id)
        credit_balance(owner, currency="TRX", amount_sun=100, reference=uuid4().hex)
        for index in range(51):
            product = ShopProduct.objects.create(
                bot=self.bot, name=f"套餐 {index}", price_sun=1, currency="TRX", subscription_days=1,
            )
            place_order(
                owner, product_id=product.pk, quantity=1, expected_product_name=product.name,
                expected_currency="TRX", expected_price_sun=1, expected_subscription_days=1, request_id=uuid4(),
            )
        client = APIClient(HTTP_HOST="127.0.0.1")
        # 每次请求读取一次开关，分页仍仅执行总数和当前页两次查询。
        with self.assertNumQueries(3) as queries:
            page = client.get(self.subscriptions).json()
        self.assertEqual(sum(ModuleSwitch._meta.db_table in query["sql"] for query in queries), 1)
        self.assertEqual((page["count"], len(page["results"])), (51, 50))
        self.assertEqual(page["results"][0]["product"], product.pk)
        last = client.get(self.subscriptions, {"page": 2}).json()["results"]
        self.assertEqual([item["product_name"] for item in last], ["套餐 0"])

    def test_checkout_changes_product_version_and_order_snapshots_survive_later_edits(self):
        self.assertEqual(self.subscriptions, "/api/commerce/subscriptions/")
        product = self.create().json()
        user = TelegramUser.objects.create(telegram_id=9_007_199_254_740_993)
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, user.telegram_id)
        credit_balance(owner, currency="USDT", amount_sun=10_000_000, reference=uuid4().hex)
        first, latest = [
            place_order(
                owner, product_id=product["id"], quantity=quantity, expected_product_name=product["name"],
                expected_currency="USDT", expected_price_sun=1_000_001, expected_subscription_days=7, request_id=uuid4(),
            ) for quantity in (1, 2)
        ]
        self.assertEqual(self.edit(product, stock=5, enabled=False).status_code, 409)
        current = self.client.get(self.products).json()["results"][0]
        self.assertEqual(current["stock"], 2)
        self.assertTrue(current["enabled"])
        self.assertEqual(self.edit(current, enabled=False, subscription_days=30, name="新名称").status_code, 200)
        self.assertEqual(self.create().json()["stock"], 2)
        row = self.client.get(self.subscriptions).json()["results"][0]
        self.assertEqual(datetime.fromisoformat(row["starts_at"]), first.subscription_starts_at)
        self.assertEqual(datetime.fromisoformat(row["expires_at"]), latest.subscription_expires_at)
        self.assertEqual(row, {
            "id": ShopSubscription.objects.get().pk, "bot": self.bot.pk, "bot_name": self.bot.name,
            "telegram_user_id": str(user.telegram_id), "telegram_bot_id": str(self.bot.telegram_id),
            "product": product["id"], "product_name": product["name"], "starts_at": row["starts_at"],
            "expires_at": row["expires_at"], "status": "active", "latest_order": str(latest.public_id),
            "latest_quantity": 2, "subscription_days": 7,
        })
        for search in (latest.public_id.hex, str(user.telegram_id), "订阅", "新名称"):
            criteria = {"search": search, "bot": self.bot.pk, "status": "active"}
            self.assertEqual(self.client.get(self.subscriptions, criteria).json()["results"], [row])
        self.assertEqual(self.client.get(self.subscriptions, {"bot": self.other.pk}).json()["count"], 0)
        with patch("botcore.api.products.timezone") as clock:
            clock.now.return_value = latest.subscription_expires_at
            self.assertEqual(self.client.get(self.subscriptions, {"status": "active"}).json()["count"], 0)
            expired = self.client.get(self.subscriptions, {"status": "expired"}).json()["results"]
            self.assertEqual(expired, [{**row, "status": "expired"}])
        self.assertEqual(self.client.post(self.subscriptions, {}, format="json").status_code, 405)
        detail = self.client.get(reverse("shop-order-detail", args=[latest.public_id])).json()
        self.assertEqual(detail.pop("ledger")["amount"], "-2.000002")
        self.assertEqual(detail["subscription_days"], 7)
        self.assertEqual(datetime.fromisoformat(detail["subscription_starts_at"]), first.subscription_expires_at)
        self.assertEqual(detail["subscription_expires_at"], row["expires_at"])
        self.assertEqual(self.client.get(reverse("shop-order-list")).json()["results"][0], detail)
        self.assertEqual(self.client.get(reverse("order-center")).json()["results"][0], {**detail, "kind": "shop"})

    def test_session_permissions_rechecked_and_failed_writes_rollback(self):
        self.client.logout()
        for url in (self.products, self.subscriptions):
            self.assertEqual(self.client.get(url).status_code, 401)
        staff = get_user_model().objects.create_user("combined", is_staff=True)
        staff.groups.add(*Group.objects.filter(name__in=(READ_ONLY_GROUP, OPERATOR_GROUP, COMMERCE_REVIEWER_GROUP)))
        for user in (staff, get_user_model().objects.create_user("nonstaff", is_superuser=True)):
            self.client.force_login(user)
            self.assertEqual(self.create().status_code, 403)
            for url in (self.products, self.subscriptions):
                self.assertEqual(self.client.get(url).status_code, 403)
            with patch("botcore.api.operator_access.backoffice_user_capabilities", return_value={"commerce.products.manage"}):
                self.assertEqual(self.create().status_code, 403)
        self.client.force_login(self.admin)
        original = ShopProduct.save

        def interrupt(product, **kwargs):
            original(product, **kwargs)
            raise RuntimeError("提交失败")

        with patch.object(ShopProduct, "save", interrupt), self.assertRaisesMessage(RuntimeError, "提交失败"):
            self.create()
        self.assertFalse(ShopProduct.objects.exists())
        self.assertEqual(self.create().status_code, 201)

    @override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_direct_loopback_requires_csrf_and_never_extends_to_forwarded_requests(self):
        client = APIClient(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1")
        session = client.get(reverse("backoffice-session")).json()
        for capability in ("commerce.products.manage", "commerce.subscriptions.read"):
            self.assertIn(capability, session["capabilities"])
        headers = {"HTTP_X_CSRFTOKEN": session["csrf_token"]}
        self.assertEqual(client.post(self.products, self.body, format="json").status_code, 403)
        self.assertEqual(client.post(self.products, self.body, format="json", **headers).status_code, 201)
        for url in (self.products, self.subscriptions):
            self.assertEqual(client.get(url, HTTP_X_FORWARDED_FOR="127.0.0.1").status_code, 401)
            self.assertEqual(client.get(url).status_code, 200)


@override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False, ALLOWED_HOSTS=["127.0.0.1"])
class ProductConcurrencyTests(TransactionTestCase):
    def concurrent_requests(self, method, url, payloads):
        ready = Barrier(2, timeout=10)

        def submit(payload):
            try:
                client = APIClient(HTTP_HOST="127.0.0.1")
                ready.wait()
                return getattr(client, method)(url, payload, format="json").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, payloads))

    def test_simultaneous_creations_and_retry_produce_one_product(self):
        bot = TelegramBot.objects.create(name="并发创建")
        body = {"bot": bot.pk, "name": "商品", "currency": "TRX", "price": "1", "request_id": str(uuid4())}
        url = reverse("shop-product-list")
        outcomes = self.concurrent_requests("post", url, [body, body])
        # SQLite 竞争写锁时先返回冲突，释放后用相同编号可读回已创建的商品。
        self.assertIn(sorted(outcomes), ([200, 201], [201, 409]))
        response = APIClient(HTTP_HOST="127.0.0.1").post(url, body, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], ShopProduct.objects.get().pk)

    def test_competing_product_slots_only_allow_one_creation(self):
        bot = TelegramBot.objects.create(name="并发排版")
        body = {"bot": bot.pk, "name": "商品", "currency": "TRX", "price": "1", "row": 1, "position": 3}
        outcomes = self.concurrent_requests("post", reverse("shop-product-list"), [
            {**body, "request_id": str(uuid4())} for _ in range(2)
        ])
        self.assertIn(sorted(outcomes), ([201, 400], [201, 409]))
        self.assertEqual(ShopProduct.objects.count(), 1)

    def test_two_edits_of_the_same_snapshot_cannot_both_commit(self):
        bot = TelegramBot.objects.create(name="并发测试")
        product = ShopProduct.objects.create(bot=bot, name="套餐", price_sun=100, stock=3, currency="TRX")
        url = reverse("shop-product-detail", args=[product.pk])
        version = APIClient(HTTP_HOST="127.0.0.1").get(url).json()["version"]
        payloads = [{"bot": bot.pk, "version": version, "stock": stock} for stock in (1, 2)]
        outcomes = self.concurrent_requests("patch", url, payloads)
        self.assertCountEqual(outcomes, [200, 409])
        product.refresh_from_db()
        self.assertEqual(product.stock, payloads[outcomes.index(200)]["stock"])
