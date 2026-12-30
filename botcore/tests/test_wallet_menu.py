"""用假 Telegram 回调验证个人中心和商城的钱包查询。"""

from itertools import count
from unittest.mock import Mock
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopAccount, ShopProduct
from botcore.commerce.recharges import ShopReceivingAddress, reject_recharge
from botcore.commerce.services import ShopOwner, credit_balance, get_shop_account, place_order
from botcore.models import TelegramBot, TelegramBotButton, TelegramUser
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tron.addresses import hex_to_address


class WalletMenuTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="钱包测试", telegram_id=123, enabled=True)
        self.profile = TelegramBotButton.objects.create(
            bot=self.bot, text="个人中心", module=TelegramBotButton.Module.PROFILE,
        )
        self.shop = TelegramBotButton.objects.create(
            bot=self.bot, text="商城", module=TelegramBotButton.Module.SHOP, position=2,
        )
        TelegramUser.objects.create(telegram_id=42)
        self.owner = ShopOwner(self.bot.pk, 123, 42)
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = 123
        self.update_ids = count(1)
        self.home = f"w:p:{self.profile.pk}:home"

    def click(self, data, *, chat=None):
        update_id = next(self.update_ids)
        update = {"update_id": update_id, "callback_query": {
            "id": f"wallet-{update_id}", "from": {"id": 42}, "data": data,
            "message": {"chat": chat or {"type": "private", "id": 42}},
        }}
        self.assertEqual(handle_update(update, self.transport, self.bot).replies_sent, 1)
        return self.transport.send_message.call_args.kwargs

    def controls(self, reply):
        return {
            key["text"]: key["callback_data"]
            for row in reply["reply_markup"]["inline_keyboard"] for key in row if "callback_data" in key
        }

    def test_each_entry_returns_to_its_own_menu_without_creating_an_account(self):
        for button, back in ((self.profile, "返回个人中心"), (self.shop, "返回商城")):
            with self.subTest(entry=button.text):
                menu = self.click(f"module:{button.pk}:{button.module}")
                buttons = self.controls(menu)
                if button == self.shop:
                    self.assertIn("充值与记录", buttons)
                wallet = self.click(buttons["我的钱包"])
                self.assertIn("0 TRX", wallet["text"])
                self.assertIn("0 USDT", wallet["text"])
                controls = self.controls(wallet)
                self.assertTrue({"充值", "充值记录", "余额明细", back} <= controls.keys())
                self.assertEqual(self.controls(self.click(controls[back])), buttons)
        self.assertFalse(ShopAccount.objects.exists())

    def test_profile_deposit_uses_standalone_recharge_when_shop_is_disabled(self):
        self.enterContext(simulate_recharge_worker())
        self.shop.enabled = False
        self.shop.save(update_fields=["enabled"])
        TelegramBotButton.objects.create(
            bot=self.bot, text="充值", module=TelegramBotButton.Module.RECHARGE, position=3,
        )
        address = hex_to_address("41" + "22" * 20)
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=123, address=address)
        menu = self.click(f"module:{self.profile.pk}:profile")
        self.assertIn("USDT", self.controls(self.click(self.controls(menu)["充值"])))

    def test_history_pages_and_detail_refresh_keep_original_address_when_shop_closes(self):
        account = get_shop_account(self.owner)
        original = hex_to_address("41" + "11" * 20)
        records = [
            account.recharges.create(tx_id=f"{index:02x}" * 32, receiving_address=original)
            for index in range(1, 8)
        ]
        current = hex_to_address("41" + "22" * 20)
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=123, address=current)
        self.shop.enabled = False
        self.shop.save(update_fields=["enabled"])

        wallet = self.click(self.home)
        self.assertIn("待审核：7 笔", wallet["text"])
        self.assertNotIn(current, str(self.click(self.controls(wallet)["充值"])))
        first = self.controls(self.click(self.controls(wallet)["充值记录"]))
        prefix = f"w:p:{self.profile.pk}:receipt:"
        self.assertCountEqual(
            [data for data in first.values() if data.startswith(prefix)],
            [f"{prefix}{record.pk}:1" for record in records[1:]],
        )
        second = self.controls(self.click(first["下一页"]))
        self.assertNotIn("下一页", second)
        self.assertEqual(self.controls(self.click(second["上一页"])), first)
        self.assertEqual(second["返回钱包"], self.home)
        detail = f"{prefix}{records[0].pk}:2"
        self.assertIn(detail, second.values())
        pending = self.click(detail)
        for value in (original, records[0].tx_id, "待审核"):
            self.assertIn(value, pending["text"])
        self.assertNotIn(current, pending["text"])
        reviewer = get_user_model().objects.create_superuser(username="wallet-reviewer")
        reject_recharge(records[0].pk, reviewed_by=reviewer)
        self.assertIn("已拒绝", self.click(self.controls(pending)["刷新进度"])["text"])
        self.assertIn("待审核：6 笔", self.click(self.home)["text"])

    def test_ledger_paginates_signed_amounts_without_internal_references(self):
        for index in range(6):
            credit_balance(
                self.owner, currency="USDT" if index else "TRX", amount_sun=1_000_001,
                reference=f"internal-wallet-credit-{index}",
            )
        product = ShopProduct.objects.create(bot=self.bot, name="样品", currency="USDT", price_sun=500_000)
        order = place_order(
            self.owner, product_id=product.pk, quantity=1, expected_product_name=product.name,
            expected_currency="USDT", expected_price_sun=500_000, request_id=uuid4(),
        )
        wallet = self.click(self.home)
        self.assertIn("1.000001 TRX", wallet["text"])
        self.assertIn("4.500005 USDT", wallet["text"])
        first = self.click(self.controls(wallet)["余额明细"])
        menu = self.click(f"module:{self.profile.pk}:profile")
        self.assertEqual(self.click(self.controls(menu)["余额明细"]), first)
        self.assertIn("-0.5 USDT", first["text"])
        self.assertIn("样品 × 1", first["text"])
        self.assertIn(order.public_id.hex, first["text"])
        self.assertEqual(first["text"].count("+1.000001 USDT"), 5)
        self.assertNotIn("+1.000001 TRX", first["text"])
        second = self.click(self.controls(first)["下一页"])
        self.assertIn("+1.000001 TRX", second["text"])
        self.assertNotIn("internal-wallet-credit", str([first, second]))
        self.assertEqual(self.controls(second)["返回钱包"], self.home)
        self.assertEqual(self.click(self.controls(second)["上一页"]), first)

    def test_foreign_receipts_and_balances_are_excluded_in_all_three_identity_dimensions(self):
        TelegramUser.objects.create(telegram_id=43)
        other = TelegramBot.objects.create(name="其他机器人", enabled=True)
        owners = (ShopOwner(self.bot.pk, 123, 43), ShopOwner(self.bot.pk, 124, 42), ShopOwner(other.pk, 123, 42))
        for index, owner in enumerate(owners):
            credit = credit_balance(owner, currency="TRX", amount_sun=9_000_000, reference=f"other-{index}")
            record = credit.account.recharges.create(
                tx_id="ab" * 32, receiving_address=hex_to_address("41" + "33" * 20),
            )
            reply = self.click(f"w:p:{self.profile.pk}:receipt:{record.pk}:1")
            self.assertNotIn(record.tx_id, str(reply))
            self.assertNotIn(record.receiving_address, str(reply))
        wallet = self.click(self.home)
        self.assertIn("待到账：0 笔", wallet["text"])
        self.assertIn("0 TRX", wallet["text"])
        self.assertNotIn("9 TRX", self.click(self.controls(wallet)["余额明细"])["text"])
        self.assertNotIn(":receipt:", str(self.click(self.controls(wallet)["充值记录"])))

    def test_wallet_refuses_groups_mismatched_chats_and_invalid_sources(self):
        for chat in ({"type": "supergroup", "id": -10042}, {"type": "private", "id": 43}):
            self.assertIn("请在机器人私聊", self.click(self.home, chat=chat)["text"])
        self.assertIn("按钮已失效", self.click(f"w:p:{self.shop.pk}:home")["text"])
        self.profile.enabled = False
        self.profile.save(update_fields=["enabled"])
        self.assertIn("按钮已失效", self.click(self.home)["text"])
