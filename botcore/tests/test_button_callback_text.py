"""用实际的消息分派与假传输验证按钮回复和二级菜单热更新。"""

from unittest.mock import Mock

from django.test import TestCase

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.models import (
    ShopReceivingAddress, TelegramBot, TelegramBotButton, TelegramModuleClone, TelegramUser, TronSubscriptionDraft,
)
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tron.addresses import hex_to_address


class CallbackTextTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="主菜单", enabled=True, telegram_id=123, welcome_message="你好")
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = 123
        TelegramUser.objects.create(telegram_id=42)
        self.button = TelegramBotButton.objects.create(
            bot=self.bot, module="tron_monitor", text="监控", callback_text="自定义入口\n请选择功能",
        )
        self.seq = 0

    def update(self, data=None, *, group=False, message=None):
        self.seq += 1
        meta = {"from": {"id": 42, "first_name": "小明"}}
        chat = {"id": -42, "type": "group"} if group else {"id": 42, "type": "private"}
        if message:
            return {"update_id": self.seq, "message": {**meta, "chat": chat, "text": message}}
        return {"update_id": self.seq, "callback_query": {
            **meta, "message": {"chat": chat}, "id": f"test-{self.seq}",
            "data": data or f"module:{self.button.pk}:{self.button.module}",
        }}

    def click(self, data=None, **kwargs):
        update = self.update(data, **kwargs)
        self.assertGreater(handle_update(update, self.transport, self.bot).replies_sent, 0)
        return self.transport.send_message.call_args.kwargs

    def change(self, **fields):
        TelegramBotButton.objects.filter(pk=self.button.pk).update(**fields)
        self.button.refresh_from_db()

    def controls(self, reply):
        return {
            item["text"]: item["callback_data"]
            for row in reply["reply_markup"]["inline_keyboard"] for item in row
        }

    def test_current_entry_and_disabled_submenu_do_not_override_prompts_or_permissions(self):
        entry = self.click()
        self.assertEqual(entry["text"], self.button.callback_text)
        actions = self.controls(entry)
        self.assertIn("私聊", self.click(group=True)["text"])
        self.change(callback_text="📣\n{content}", submenu={
            "transfer": {"text": "收支", "enabled": False, "row": 1, "position": 1},
            "resource": {"text": "能量及带宽", "enabled": True, "row": 1, "position": 2},
        })
        new = self.click()
        self.assertTrue(new["text"].startswith("📣\n地址监听"))
        self.assertEqual(self.controls(new)["能量及带宽"], actions["资源监听"])
        self.assertNotIn("转账监听", self.controls(new))
        self.assertIn("已停用", self.click(actions["转账监听"])["text"])
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.assertIn("请输入要监听", self.click(actions["资源监听"])["text"])
        self.assertTrue(TronSubscriptionDraft.objects.exists())
        self.change(callback_text="")
        self.assertTrue(self.click()["text"].startswith("地址监听"))
        self.change(enabled=False)
        self.assertIn("已失效", self.click()["text"])

    def test_keyboard_link_and_module_use_current_text_but_retries_keep_the_original(self):
        self.change(placement="keyboard")
        self.click(message="/start")
        update = self.update(message="监控")
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            handle_update(update, self.transport, self.bot)
        self.change(callback_text="已更新")
        self.transport.send_message.side_effect = None
        self.assertEqual(handle_update(update, self.transport, self.bot).replies_sent, 1)
        self.assertEqual(self.transport.send_message.call_args.kwargs["text"], "自定义入口\n请选择功能")
        self.assertEqual(handle_update(update, self.transport, self.bot).replies_sent, 0)
        self.assertEqual(self.click(message="监控")["text"], "已更新")
        self.change(module="", url="https://example.org/", callback_text="请打开以下页面")
        self.assertEqual(self.click(message="监控")["text"], "请打开以下页面\n\nhttps://example.org/")

    def test_dynamic_content_keeps_currency_selection_and_recharge_guard(self):
        self.enterContext(simulate_recharge_worker())
        self.change(module="recharge", callback_text="🔔 充值须知\n{content}\n请核对")
        self.assertTrue(self.click()["text"].startswith("当前机器人暂未开放充值"))
        address = hex_to_address("41" + "22" * 20)
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=123, address=address)
        entry = self.click()
        self.assertTrue(entry["text"].startswith("🔔 充值须知\n钱包充值"))
        self.assertTrue(entry["text"].endswith("请核对"))
        self.assertNotIn(address, entry["text"])
        self.assertIn("TRX", self.controls(entry))
        self.change(callback_text="多" * 4096)
        fallback = self.click()
        self.assertTrue(fallback["text"].startswith("钱包充值"))
        self.assertIn("USDT", self.controls(fallback))

    def test_personal_and_shop_menus_keep_data_and_original_routes(self):
        self.change(module="profile", callback_text="账户信息", submenu={
            "orders": {"text": "历史订单", "enabled": True, "row": 2, "position": 2},
        })
        home = self.click()
        self.assertIn("账户信息\n\n个人中心", home["text"])
        self.assertIn("商城 TRX 余额", home["text"])
        orders = self.click(self.controls(home)["历史订单"])
        self.assertTrue(orders["text"].startswith("我的订单"))
        self.assertEqual(self.click(self.controls(orders)["返回个人中心"]), home)
        self.change(module="shop", submenu={})
        shop = self.click()
        self.assertIn("账户信息\n\n商城", shop["text"])
        products = self.click(self.controls(shop)["商品列表"])
        self.assertNotIn("账户信息", products["text"])
        self.assertEqual(self.click(self.controls(products)["返回商城"]), shop)

    def test_hidden_shortcuts_do_not_leave_dead_ends_in_wallet_or_shop(self):
        home_off = {"home": {"text": "我的钱包", "enabled": False, "row": 1, "position": 1}}
        self.change(module="profile", submenu=home_off)
        profile = self.click()
        detail = self.click(self.controls(profile)["余额明细"])
        self.assertNotIn("返回钱包", self.controls(detail))
        self.assertEqual(self.click(self.controls(detail)["返回个人中心"]), profile)
        self.change(submenu={
            "deposit": {"text": "充值", "enabled": False, "row": 1, "position": 2},
            "ledger": {"text": "余额明细", "enabled": False, "row": 2, "position": 1},
        })
        wallet = self.click(self.controls(self.click())["我的钱包"])
        self.assertNotIn("充值", self.controls(wallet))
        self.assertNotIn("余额明细", self.controls(wallet))
        history = self.click(self.controls(wallet)["充值记录"])
        self.assertNotIn("充值", self.controls(history))
        self.assertIn("已停用", self.click(self.controls(detail)["充值"])["text"])
        self.change(module="shop", submenu={
            "home": {"text": "我的钱包", "enabled": False, "row": 2, "position": 1},
            "products": {"text": "商品列表", "enabled": False, "row": 1, "position": 1},
        })
        shop = self.click()
        history = self.click(self.controls(shop)["充值与记录"])
        self.assertEqual(self.click(self.controls(history)["返回商城"]), shop)
        self.assertIn("已停用", self.click(f"shop:{self.button.pk}:commit:{'1' * 32}")["text"])

    def test_custom_clone_confirmation_and_welcome_do_not_replace_system_results(self):
        self.change(module="welcome", callback_text="欢迎回复")
        self.assertEqual(self.click()["text"], "欢迎回复")
        self.assertEqual(self.click(message="/start")["text"], "你好")
        self.change(module="clone", callback_text="创建我的机器人", submenu={
            "confirm": {"text": "现在克隆", "enabled": True, "row": 1, "position": 1},
        })
        prompt = self.click()
        self.assertIn("默认停用", prompt["text"])
        data = self.controls(prompt)["现在克隆"]
        self.assertIn("副本已创建", self.click(data)["text"])
        self.assertIn("已创建过", self.click(data)["text"])
        clone = TelegramModuleClone.objects.get().clone
        self.assertFalse(clone.enabled)
        self.assertEqual(clone.buttons.get().callback_text, self.button.callback_text)
        self.assertEqual(clone.buttons.get().submenu, self.button.submenu)
