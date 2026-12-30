"""使用假传输验证商城私聊、报价与充值提交。"""

from datetime import timedelta
from itertools import count
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from botcore.bot.commerce_menu import parse_shop_callback
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopLedgerEntry, ShopOrder, ShopProduct
from botcore.commerce.quotes import ShopQuote
from botcore.commerce.recharges import ShopReceivingAddress, ShopRechargeRequest
from botcore.commerce.services import ShopOwner, credit_balance, place_order, shop_summary
from botcore.models import TelegramBot, TelegramBotButton, TelegramUser, TronAddress
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tron.addresses import hex_to_address


class CommerceMenuTests(TestCase):
    USER_ID = 42
    TELEGRAM_BOT_ID = 123

    def setUp(self):
        self.bot = TelegramBot.objects.create(name="商城测试机器人", telegram_id=self.TELEGRAM_BOT_ID, enabled=True)
        self.button = TelegramBotButton.objects.create(
            bot=self.bot, text="商城", module=TelegramBotButton.Module.SHOP,
        )
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="样例商品", currency="USDT", price_sun=1_500_025, stock=5,
        )
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = self.TELEGRAM_BOT_ID
        self.update_ids = count(1)

    def _chat(self, user_id, private):
        return {"id": user_id if private else -10001, "type": "private" if private else "supergroup"}

    def message(self, text, *, user_id=USER_ID, private=True):
        return {"update_id": next(self.update_ids), "message": {
            "text": text, "from": {"id": user_id}, "chat": self._chat(user_id, private),
        }}

    def callback(self, data, *, user_id=USER_ID, private=True):
        update_id = next(self.update_ids)
        return {"update_id": update_id, "callback_query": {
            "id": f"commerce-click-{update_id}", "data": data, "from": {"id": user_id},
            "message": {"chat": self._chat(user_id, private)},
        }}

    def process(self, update):
        handle_update(update, self.transport, self.bot)
        return self.transport.send_message.call_args.kwargs

    def choose(self, text, *, user_id=USER_ID, menu=None):
        rows = (menu or self.transport.send_message.call_args.kwargs)["reply_markup"]["inline_keyboard"]
        controls = {button["text"]: button["callback_data"] for row in rows for button in row}
        self.assertIn(text, controls)
        return self.callback(controls[text], user_id=user_id)

    def credit(self):
        TelegramUser.objects.get_or_create(telegram_id=self.USER_ID)
        owner = ShopOwner(self.bot.pk, self.TELEGRAM_BOT_ID, self.USER_ID)
        credit_balance(owner, currency="USDT", amount_sun=8_000_000, reference="commerce-menu-test")
        return owner

    def create_quote(self):
        self.process(self.callback(f"module:{self.button.pk}:shop"))
        self.process(self.choose("商品列表"))
        self.process(self.choose(self.product.name))
        self.process(self.choose("2 件"))
        return self.choose("确认下单")

    def test_product_grid_pages_by_visible_row_and_preserves_button_targets(self):
        self.product.row, self.product.position = 10, 8
        self.product.save(update_fields=["row", "position"])
        ShopProduct.objects.create(
            bot=self.bot, name="下架商品", currency="TRX", price_sun=2, row=1, position=1, enabled=False,
        )
        for row in (70, 60, 50, 40, 30, 20):
            ShopProduct.objects.create(
                bot=self.bot, name=f"商品{row}", currency="TRX", price_sun=2, row=row, position=3,
            )
        plan = ShopProduct.objects.create(
            bot=self.bot, name="置顶套餐", currency="USDT", price_sun=3, subscription_days=7, row=10, position=2,
        )
        ShopProduct.objects.create(
            bot=self.bot, name="限量商品", currency="TRX", price_sun=1_000_000, stock=0, row=60, position=1,
        )
        self.process(self.callback(f"module:{self.button.pk}:shop"))
        first = self.process(self.choose("商品列表"))
        self.assertEqual(
            [[key["text"] for key in row] for row in first["reply_markup"]["inline_keyboard"]],
            [[plan.name, self.product.name], ["商品20"], ["商品30"], ["商品40"], ["商品50"],
             ["限量商品", "商品60"], ["下一页"], ["返回商城"]],
        )
        self.assertNotIn("下架商品", first["text"])
        self.assertNotIn("商品70", first["text"])
        self.assertIn("限量商品 · 1 TRX · 已售罄", first["text"])
        self.assertLess(first["text"].index(plan.name), first["text"].index(self.product.name))
        second = self.process(self.choose("下一页"))
        self.assertEqual(
            [[key["text"] for key in row] for row in second["reply_markup"]["inline_keyboard"]],
            [["商品70"], ["上一页"], ["返回商城"]],
        )
        self.assertEqual(self.process(self.choose("上一页")), first)
        selection = self.choose(plan.name)
        ShopProduct.objects.filter(pk=plan.pk).update(row=80, position=1)
        self.assertIn(plan.name, self.process(selection)["text"])

    def test_full_product_grid_keeps_terms_prices_and_clickable_names_within_telegram_limit(self):
        self.product.delete()
        products = [
            ShopProduct(
                bot=self.bot, name=f"{row}-{position} " + "🎁" * 124, row=row, position=position,
                currency="USDT", price_sun=2**63 - 1, subscription_days=3650, stock=0,
            )
            for row in range(1, 7) for position in range(1, 9)
        ]
        ShopProduct.objects.bulk_create(products)
        self.process(self.callback(f"module:{self.button.pk}:shop"))
        listing = self.process(self.choose("商品列表"))
        rows = listing["reply_markup"]["inline_keyboard"]
        self.assertEqual([len(row) for row in rows], [8] * 6 + [1])
        self.assertLessEqual(len(listing["text"].encode("utf-16-le")) // 2, 4096)
        self.assertEqual(listing["text"].count(" · 订阅 3650 天 · 9223372036854.775807 USDT · 已售罄"), 48)
        self.assertIn("6-8 🎁", listing["text"])
        details = self.process(self.callback(rows[5][7]["callback_data"]))
        self.assertIn(products[-1].name, details["text"])
        self.assertIn("库存：0", details["text"])

    def test_confirm_commits_one_order_and_retries_only_reply(self):
        owner = self.credit()
        confirm = self.create_quote()
        self.assertIn("3.00005 USDT", self.transport.send_message.call_args.kwargs["text"])
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.process(confirm)
        order = ShopOrder.objects.get()
        self.assertEqual(order.quantity, 2)
        self.assertEqual(order.total_sun, 3_000_050)
        self.assertEqual(shop_summary(owner).usdt_balance_sun, 4_999_950)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)
        self.transport.send_message.side_effect = None
        self.assertIn(order.public_id.hex, self.process(confirm)["text"])
        again = self.callback(confirm["callback_query"]["data"])
        self.assertIn(order.public_id.hex, self.process(again)["text"])
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(ShopLedgerEntry.objects.filter(order=order).count(), 1)

        detail = self.choose("查看订单")
        self.assertIn("待交付", self.process(detail)["text"])
        self.assertIn("订单不存在", self.process(self.callback(detail["callback_query"]["data"], user_id=43))["text"])
        self.transport.telegram_bot_id = 124
        self.assertIn("订单不存在", self.process(self.callback(detail["callback_query"]["data"]))["text"])

    def test_insufficient_balance_offers_recharge_without_order_or_inventory_change(self):
        self.enterContext(simulate_recharge_worker())
        address = hex_to_address("41" + "12" * 20)
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=self.TELEGRAM_BOT_ID, address=address)
        self.assertIn("余额不足", self.process(self.create_quote())["text"])
        self.assertIn("选择充值币种", self.process(self.choose("充值"))["text"])
        self.assertFalse(ShopOrder.objects.exists())
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)

    def enable_plan(self):
        self.product.subscription_days = 30
        self.product.save(update_fields=["subscription_days"])
        return self.process(self.callback(f"module:{self.button.pk}:shop"))

    def test_plan_purchase_renewal_retry_and_historical_order(self):
        owner = self.credit()
        home = self.enable_plan()
        self.assertIn("暂无订阅", self.process(self.choose("我的订阅"))["text"])
        products = self.process(self.choose("商品列表", menu=home))
        self.assertIn("30 天", products["text"])
        details = self.process(self.choose(self.product.name))
        self.assertIn("每份 30 天", details["text"])
        quote = self.process(self.choose("2 份"))
        self.assertIn("共 60 天", quote["text"])
        self.assertIn("3.00005 USDT", quote["text"])
        self.assertEqual(ShopQuote.objects.get().subscription_days, 30)
        receipt = self.process(self.choose("确认下单"))
        self.assertIn("订阅已开通", receipt["text"])
        first = ShopOrder.objects.get()
        original_end = timezone.localtime(first.subscription_expires_at).strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn(original_end, receipt["text"])
        subscriptions = self.process(self.choose("我的订阅"))
        self.assertIn("生效中", subscriptions["text"])
        self.assertIn(original_end, subscriptions["text"])
        self.assertIn(original_end, self.process(self.choose(f"续订 · {self.product.name}"))["text"])
        renewal = self.process(self.choose("1 份"))
        self.assertIn("顺延", renewal["text"])
        self.assertIn("1.500025 USDT", renewal["text"])
        confirm = self.choose("确认续订")
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.process(confirm)
        self.transport.send_message.side_effect = None
        renewed = self.process(confirm)
        self.assertIn("续订成功", renewed["text"])
        self.assertEqual(self.process(self.callback(confirm["callback_query"]["data"])), renewed)
        self.assertEqual(ShopOrder.objects.count(), 2)
        self.assertEqual(shop_summary(owner).usdt_balance_sun, 3_499_925)
        updated_end = first.subscription_expires_at + timedelta(days=30)
        updated = self.process(self.choose("我的订阅"))
        self.assertIn(timezone.localtime(updated_end).strftime("%Y-%m-%d %H:%M:%S"), updated["text"])
        historical = self.process(self.choose("查看订单", menu=receipt))
        self.assertIn("共 60 天", historical["text"])
        self.assertIn(original_end, historical["text"])

    def test_plan_quote_rejects_new_duration_or_other_owner_and_obeys_product_switch(self):
        owner = self.credit()
        self.enable_plan()
        self.process(self.choose("商品列表"))
        self.process(self.choose(self.product.name))
        self.process(self.choose("1 份"))
        confirm = self.choose("确认下单")
        data = confirm["callback_query"]["data"]
        self.assertIn("报价已失效", self.process(self.callback(data, user_id=43))["text"])
        self.assertIn("请在机器人私聊", self.process(self.callback(data, private=False))["text"])
        self.product.subscription_days = 7
        self.product.save(update_fields=["subscription_days"])
        self.assertIn("重新确认", self.process(confirm)["text"])
        self.button.submenu = {"products": {"text": "商品列表", "enabled": False, "row": 1, "position": 1}}
        self.button.save(update_fields=["submenu"])
        self.assertNotIn("我的订阅", str(self.process(self.callback(f"module:{self.button.pk}:shop"))))
        for callback in (data, f"shop:{self.button.pk}:subs:1"):
            self.assertIn("已停用", self.process(self.callback(callback))["text"])
        self.assertFalse(ShopOrder.objects.exists())
        self.assertEqual(shop_summary(owner).usdt_balance_sun, 8_000_000)

    def test_plan_quantity_button_cannot_be_reused_for_an_ordinary_product(self):
        self.enable_plan()
        self.process(self.choose("商品列表"))
        self.process(self.choose(self.product.name))
        quantity = self.choose("1 份")
        self.product.subscription_days = 0
        self.product.save(update_fields=["subscription_days"])
        self.assertIn("订阅套餐已下架", self.process(quantity)["text"])
        self.assertFalse(ShopQuote.objects.exists())
        self.assertNotIn("我的订阅", str(self.process(self.callback(f"module:{self.button.pk}:shop"))))

    def test_subscriptions_page_by_expiry_and_omit_sold_out_renewals(self):
        owner = self.credit()
        for days in range(1, 8):
            plan = ShopProduct.objects.create(
                bot=self.bot, name=f"套餐 {days}", currency="USDT", price_sun=1_000_000,
                subscription_days=days, stock=1 if days == 1 else None,
            )
            place_order(
                owner, product_id=plan.pk, expected_product_name=plan.name, expected_subscription_days=days,
                expected_currency=plan.currency, expected_price_sun=plan.price_sun, quantity=1, request_id=uuid4(),
            )
        self.process(self.callback(f"module:{self.button.pk}:shop"))
        first = self.process(self.choose("我的订阅"))
        self.assertEqual(first["text"].count("生效中"), 6)
        self.assertNotIn("套餐 1", first["text"])
        second = self.process(self.choose("下一页"))
        self.assertIn("套餐 1 · 生效中 · 已售罄", second["text"])
        self.assertNotIn("续订", str(second["reply_markup"]))
        self.assertEqual(self.process(self.choose("上一页")), first)

    def test_expired_and_unlisted_subscriptions_stay_private_and_cannot_renew_stale_terms(self):
        owner = self.credit()
        self.enable_plan()
        listing = self.choose("我的订阅")["callback_query"]["data"]
        order = place_order(
            owner, product_id=self.product.pk, expected_product_name=self.product.name, quantity=1,
            expected_price_sun=self.product.price_sun, expected_currency="USDT",
            expected_subscription_days=30, request_id=uuid4(),
        )
        self.assertIn("请在机器人私聊", self.process(self.callback(listing, private=False))["text"])
        self.assertIn("暂无订阅", self.process(self.callback(listing, user_id=43))["text"])
        self.transport.telegram_bot_id = 124
        self.assertIn("暂无订阅", self.process(self.callback(listing))["text"])
        self.transport.telegram_bot_id = self.TELEGRAM_BOT_ID
        with patch("django.utils.timezone.now", return_value=order.subscription_expires_at):
            expired = self.process(self.callback(listing))
            self.assertIn("已过期", expired["text"])
            renewal = self.choose(f"续订 · {self.product.name}")
            other = self.callback(renewal["callback_query"]["data"], user_id=43)
            self.assertIn("未找到该订阅", self.process(other)["text"])
            self.assertIn("已过期", self.process(renewal)["text"])
            self.assertIn("立即开通", self.process(self.choose("1 份"))["text"])
        self.product.enabled = False
        self.product.save(update_fields=["enabled"])
        self.process(self.callback(f"module:{self.button.pk}:shop"))
        unavailable = self.process(self.choose("我的订阅"))
        self.assertIn(self.product.name, unavailable["text"])
        self.assertIn("已下架", unavailable["text"])
        self.assertNotIn("续订 ·", str(unavailable["reply_markup"]))
        self.assertIn("已下架", self.process(self.callback(renewal["callback_query"]["data"]))["text"])
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_shop_confirmation_rechecks_owner_price_and_expiry(self):
        self.credit()
        confirm = self.create_quote()
        data = confirm["callback_query"]["data"]
        self.assertIn("报价已失效", self.process(self.callback(data, user_id=43))["text"])
        self.product.price_sun = 1_600_000
        self.product.save(update_fields=["price_sun"])
        self.assertIn("价格已更新", self.process(confirm)["text"])
        ShopQuote.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIn("报价已失效", self.process(self.callback(data))["text"])
        self.assertFalse(ShopOrder.objects.exists())

    def test_shop_works_from_bottom_keyboard_and_keeps_group_actions_private(self):
        self.process(self.message("/start", private=False))
        self.assertIsNone(self.transport.send_message.call_args.kwargs["reply_markup"])
        response = self.process(self.callback(f"module:{self.button.pk}:shop", private=False))
        self.assertIn("请在机器人私聊", response["text"])

        self.button.placement = TelegramBotButton.Placement.KEYBOARD
        self.button.save(update_fields=["placement"])
        self.transport.send_message.reset_mock()
        self.process(self.message("商城"))
        # 群里的 /start 不消耗首次私聊欢迎，商品入口保留在第一条回复里。
        menu, welcome = self.transport.send_message.call_args_list
        self.assertIn("USDT 储值余额：0", menu.kwargs["text"])
        self.assertIn("欢迎", welcome.kwargs["text"])
        self.assertIn(self.product.name, self.process(self.choose("商品列表", menu=menu.kwargs))["text"])

    def test_recharge_command_and_history_use_current_private_identity(self):
        self.enterContext(simulate_recharge_worker())
        tx_id = "ab" * 32
        address = hex_to_address("41" + "12" * 20)
        TronAddress.objects.create(address=address)
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=self.TELEGRAM_BOT_ID, address=address)

        response = self.process(self.message(f"/shop_recharge {tx_id}", private=False))
        self.assertIn("请在机器人私聊", response["text"])
        self.assertFalse(ShopRechargeRequest.objects.exists())

        update = self.message(f"/shop_recharge {tx_id.upper()}")
        self.assertIn("无需提交交易哈希", self.process(update)["text"])
        self.process(update)
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.process(self.choose("USDT"))
        self.process(self.message("100"))
        order = ShopRechargeRequest.objects.get()
        self.assertEqual(order.currency, "USDT")

        self.process(self.callback(f"module:{self.button.pk}:shop"))
        history = self.choose("充值与记录")
        response = self.process(history)
        self.assertIn(order.order_number, str(response))
        self.assertIn("待到账", str(response))
        self.assertNotIn(order.order_number, str(self.process(self.callback(history["callback_query"]["data"], user_id=43))))

    def test_callback_accepts_maximum_bot_button_identifier_with_uuid(self):
        quote_id = uuid4()
        data = f"shop:{MAX_TELEGRAM_IDENTIFIER}:commit:{quote_id.hex}"
        self.assertEqual(len(data.encode("utf-8")), 64)
        self.assertEqual(parse_shop_callback(data).argument, quote_id)
        self.assertIsNone(parse_shop_callback(f"{data}f"))
        for invalid in ("subs:0", "subs:10000", "subs:1:1", "renew:0", "renew:1:1", "plan:1", "plan:1:3"):
            self.assertIsNone(parse_shop_callback(f"shop:{self.button.pk}:{invalid}"))
