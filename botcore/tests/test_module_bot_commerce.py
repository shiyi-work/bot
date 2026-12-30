"""用假 Telegram 传输验证停用模块后的历史菜单、草稿和付款回执。"""

from itertools import count
from unittest.mock import Mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.bot.wallet_menu import RECHARGE_PAUSED, refresh_recharge_reply
from botcore.commerce.models import ShopOrder, ShopProduct, ShopRechargeDraft, ShopSubscription
from botcore.commerce.recharges import ShopReceivingAddress, ShopRechargeRequest
from botcore.commerce.services import ShopOwner, credit_balance, shop_summary
from botcore.models import ModuleSwitch, PrivateSupportTask, TelegramBot, TelegramUser
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tron.addresses import hex_to_address


class CommerceModuleTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="商城开关测试", telegram_id=123, enabled=True, welcome_enabled=False)
        self.shop = self.bot.buttons.create(module="shop", text="商城")
        self.profile = self.bot.buttons.create(module="profile", text="个人中心", position=2)
        self.owner = ShopOwner(self.bot.pk, 123, 42)
        TelegramUser.objects.create(telegram_id=42)
        credit_balance(self.owner, currency="USDT", amount_sun=5_000_000, reference="module-test")
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="普通商品", price_sun=1_000_000, currency="USDT", stock=2,
        )
        self.plan = ShopProduct.objects.create(
            bot=self.bot, name="订阅套餐", price_sun=1_000_000, currency="USDT", subscription_days=7, position=2,
        )
        self.destination = ShopReceivingAddress.objects.create(
            bot=self.bot, telegram_bot_id=123, address=hex_to_address("41" + "22" * 20),
        )
        self.transport = Mock(spec=TelegramTransport, telegram_bot_id=123)
        self.ids = count(1)

    def send(self, data=None, *, text=None):
        identifier = next(self.ids)
        source = {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}}
        if data:
            payload = {"callback_query": {
                "id": f"module-test-{identifier}", "from": source["from"], "data": data, "message": source,
            }}
        else:
            payload = {"message": {**source, "text": text, "message_id": identifier}}
        self.update = {"update_id": identifier, **payload}
        self.assertEqual(handle_update(self.update, self.transport, self.bot).replies_sent, 1)
        return self.transport.send_message.call_args.kwargs

    def controls(self, reply):
        return {
            key["text"]: key["callback_data"]
            for row in (reply["reply_markup"] or {}).get("inline_keyboard", []) for key in row
        }

    def home(self):
        return self.controls(self.send(f"module:{self.shop.pk}:shop"))

    def quote(self, product, quantity):
        listing = self.send(self.home()["商品列表"])
        selection = self.send(self.controls(listing)[product.name])
        quote = self.send(self.controls(selection)[quantity])
        return self.controls(quote)["确认下单"]

    def test_suspending_subscriptions_preserves_ordinary_purchases_and_rejects_old_quote(self):
        confirmation = self.quote(self.plan, "1 份")
        old = self.home()
        ModuleSwitch.objects.create(key="subscriptions", enabled=False)
        self.assertNotIn("我的订阅", self.home())
        self.assertIn("停用", self.send(old["我的订阅"])["text"])
        self.assertNotIn(self.plan.name, self.send(old["商品列表"])["text"])
        self.assertIn("停用", self.send(confirmation)["text"])
        self.assertFalse(ShopOrder.objects.exists())
        self.assertFalse(ShopSubscription.objects.exists())
        self.assertEqual(shop_summary(self.owner).usdt_balance_sun, 5_000_000)
        self.assertIn("订单已记账", self.send(self.quote(self.product, "1 件"))["text"])

    def test_products_and_orders_have_separate_controls_and_protect_old_detail_links(self):
        confirm = self.quote(self.product, "1 件")
        switch = ModuleSwitch.objects.create(key="products", enabled=False)
        self.assertNotIn("商品列表", self.home())
        self.assertIn("停用", self.send(confirm)["text"])
        self.assertFalse(ShopOrder.objects.exists())
        switch.enabled = True
        switch.save()
        receipt = self.send(confirm)
        detail = self.controls(receipt)["查看订单"]
        ModuleSwitch.objects.create(key="orders", enabled=False)
        self.assertNotIn("我的订单", self.home())
        self.assertNotIn("查看订单", self.controls(self.send(confirm)))
        self.assertIn("停用", self.send(detail)["text"])
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_profile_and_shop_read_one_switch_snapshot_per_update(self):
        with CaptureQueriesContext(connection) as captured:
            old = self.home()
        self.assertEqual(sum(ModuleSwitch._meta.db_table in query["sql"] for query in captured), 1)
        ModuleSwitch.objects.create(key="commerce", enabled=False)
        ModuleSwitch.objects.create(key="tron", enabled=False)
        profile = self.send(f"module:{self.profile.pk}:profile")
        self.assertNotIn("商城订单数", profile["text"])
        self.assertNotIn("余额", profile["text"])
        self.assertNotIn("监听地址", profile["text"])
        self.assertIsNone(profile["reply_markup"])
        for data in old.values():
            self.assertIn("停用", self.send(data)["text"])

    def test_wallet_cannot_bypass_disabled_recharges_or_expose_pending_amount_to_support(self):
        self.enterContext(simulate_recharge_worker())
        old = self.home()
        wallet = self.controls(self.send(old["我的钱包"]))
        start = self.controls(self.send(wallet["充值"]))["TRX"]
        self.send(start)
        ModuleSwitch.objects.create(key="recharge", enabled=False)
        self.assertIn("暂停", self.send(text="12.50")["text"])
        self.assertTrue(ShopRechargeDraft.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.assertNotIn("充值与记录", self.home())
        current = self.controls(self.send(old["我的钱包"]))
        self.assertNotIn("充值", current)
        self.assertNotIn("充值记录", current)
        self.assertIn("暂停", self.send(wallet["充值记录"])["text"])
        self.assertIn("停用", self.send(start)["text"])

    def test_legacy_receipt_does_not_prompt_payment_when_paused(self):
        reply = {"chat_id": 42, "text": "充值与记录\nTRON 主网收款地址：示例", "reply_markup": None}
        for key in ("tron", "recharge"):
            switch = ModuleSwitch.objects.create(key=key, enabled=False)
            self.assertEqual(refresh_recharge_reply(reply, self.bot.pk, 123)["text"], RECHARGE_PAUSED)
            switch.delete()

    def test_pause_scan_after_send_timeout_suppresses_outstanding_payment_instructions(self):
        with simulate_recharge_worker():
            guide = self.send(text="/shop_recharge")
            self.send(self.controls(guide)["TRX"])
            self.transport.send_message.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                self.send(text="10")
        self.transport.send_message.side_effect = None
        ModuleSwitch.objects.create(key="tron", enabled=False)
        self.assertEqual(handle_update(self.update, self.transport, self.bot).replies_sent, 1)
        reply = self.transport.send_message.call_args.kwargs
        self.assertIn("请勿转账", reply["text"])
        self.assertNotIn(self.destination.address, str(reply))
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)
