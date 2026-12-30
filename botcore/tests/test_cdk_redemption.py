"""用隔离测试库、合成用户和假 Telegram 传输验收 CDK 生成与兑换。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import IntegrityError, OperationalError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.urls import reverse
from rest_framework.test import APIClient

from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.cdk import (
    CdkError, issue_product_codes, issue_recharge_codes, redeem_code, revoke_code, set_recharge_cdk_enabled,
)
from botcore.commerce.models import (
    ShopAccount, ShopCdkBatch, ShopCdkCode, ShopCdkRedemption, ShopLedgerEntry, ShopOrder, ShopProduct,
)
from botcore.commerce.services import ShopError, ShopOwner, get_shop_account, place_order, shop_summary
from botcore.models import ModuleSwitch, PrivateSupportTask, TelegramBot, TelegramUpdateReceipt, TelegramUser
from botcore.tests.recharge_worker import simulate_recharge_worker


TELEGRAM_BOT_ID = 123456789
FIRST_USER_ID = 9007199254740993
SECOND_USER_ID = 9007199254740995


class CdkRedemptionTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="CDK 测试机器人", telegram_id=TELEGRAM_BOT_ID, enabled=True)
        self.other_bot = TelegramBot.objects.create(name="另一机器人", telegram_id=987654321, enabled=True)
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="指定测试商品", currency="USDT", price_sun=1_250_000, stock=3,
            cdk_enabled=True,
        )
        self.user = TelegramUser.objects.create(telegram_id=FIRST_USER_ID)
        self.second_user = TelegramUser.objects.create(telegram_id=SECOND_USER_ID)
        self.owner = ShopOwner(self.bot.pk, TELEGRAM_BOT_ID, FIRST_USER_ID)
        self.other_owner = ShopOwner(self.other_bot.pk, 987654321, FIRST_USER_ID)

    def product_code(self, *, expires_at=None):
        issued = issue_product_codes(
            bot_id=self.bot.pk, product_id=self.product.pk, count=1, request_id=uuid4(),
            operator_id=None, local_access=True, expires_at=expires_at,
        )
        return issued.codes[0], issued

    def recharge_code(self, *, currency="TRX", amount_sun=2_500_001, expires_at=None):
        set_recharge_cdk_enabled(
            bot_id=self.bot.pk, enabled=True, operator_id=None, local_access=True,
        )
        issued = issue_recharge_codes(
            bot_id=self.bot.pk, currency=currency, amount_sun=amount_sun, count=1,
            request_id=uuid4(), operator_id=None, local_access=True, expires_at=expires_at,
        )
        return issued.codes[0], issued

    def message(self, text, *, update_id=1, user_id=FIRST_USER_ID, private=True):
        return {"update_id": update_id, "message": {
            "from": {"id": user_id, "first_name": "测试用户"},
            "chat": {"id": user_id if private else -10001, "type": "private" if private else "supergroup"},
            "text": text,
        }}

    def test_product_code_creates_order_once_without_touching_balance_or_ledger(self):
        code, issued = self.product_code()
        redemption = redeem_code(self.owner, code.lower())

        self.assertEqual(redemption.code_id, issued.batch.codes.get().pk)
        self.assertEqual(redemption.product_order.payment_channel, ShopOrder.PaymentChannel.CDK)
        self.assertEqual(redemption.product_order.product_name, "指定测试商品")
        self.assertEqual(redemption.product_order.total_sun, self.product.price_sun)
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 2)
        self.assertEqual(ShopLedgerEntry.objects.count(), 0)
        self.assertEqual(shop_summary(self.owner).usdt_balance_sun, 0)

        replay = redeem_code(self.owner, code)
        self.assertEqual(replay.pk, redemption.pk)
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 2)
        saved = issued.batch.codes.get()
        self.assertEqual(saved.code_digest, sha256(code.encode()).hexdigest())
        self.assertEqual(saved.code_suffix, code[-6:])
        with self.assertRaisesRegex(CdkError, "不属于当前机器人"):
            redeem_code(self.other_owner, code)
        with self.assertRaisesRegex(ShopError, "其他订单"):
            place_order(
                self.owner, product_id=self.product.pk, quantity=1, expected_product_name=self.product.name,
                expected_currency=self.product.currency, expected_price_sun=self.product.price_sun,
                request_id=redemption.product_order.request_id,
            )

    def test_subscription_product_code_activates_exact_product_subscription(self):
        self.product.subscription_days = 7
        self.product.save(update_fields=["subscription_days"])
        code, _ = self.product_code()

        redemption = redeem_code(self.owner, code)

        order = redemption.product_order
        self.assertEqual(order.status, ShopOrder.Status.DELIVERED)
        self.assertEqual(order.subscription_days, 7)
        subscription = self.user.shop_accounts.get(bot=self.bot).subscriptions.get(product=self.product)
        self.assertEqual(subscription.latest_order_id, order.pk)
        self.assertGreater(subscription.expires_at, subscription.starts_at)
        self.assertEqual(ShopLedgerEntry.objects.count(), 0)

    def test_recharge_code_credits_exact_currency_once_with_cdk_ledger_reference(self):
        code, issued = self.recharge_code(currency="USDT", amount_sun=9_007_199_254_740_993)

        redemption = redeem_code(self.owner, code)

        entry = redemption.credit_entry
        account = ShopAccount.objects.get(bot=self.bot, user=self.user)
        self.assertEqual(entry.account_id, account.pk)
        self.assertEqual(entry.currency, "USDT")
        self.assertEqual(entry.amount_sun, 9_007_199_254_740_993)
        self.assertEqual(entry.reference, f"cdk:{issued.batch.codes.get().pk}")
        self.assertEqual(account.usdt_balance_sun, 9_007_199_254_740_993)
        self.assertEqual(account.trx_balance_sun, 0)
        self.assertEqual(ShopCdkRedemption.objects.count(), 1)

        replay = redeem_code(self.owner, code)
        self.assertEqual(replay.pk, redemption.pk)
        account.refresh_from_db()
        self.assertEqual(account.usdt_balance_sun, 9_007_199_254_740_993)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_recharge_code_at_balance_limit_fails_without_consuming_code(self):
        code, issued = self.recharge_code(currency="TRX", amount_sun=1)
        account = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=TELEGRAM_BOT_ID, user=self.user, trx_balance_sun=2**63 - 1,
        )

        with self.assertRaisesRegex(CdkError, "余额上限"):
            redeem_code(self.owner, code)

        account.refresh_from_db()
        self.assertEqual(account.trx_balance_sun, 2**63 - 1)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertFalse(hasattr(issued.batch.codes.get(), "redemption"))

    def test_expired_revoked_and_disabled_codes_have_no_side_effects(self):
        future_code, future_batch = self.product_code(expires_at=timezone.now() + timedelta(hours=1))
        with patch("django.utils.timezone.now", return_value=future_batch.batch.expires_at):
            with self.assertRaisesRegex(CdkError, "过期"):
                redeem_code(self.owner, future_code)
        self.assertFalse(ShopCdkRedemption.objects.exists())

        revoked_code, revoked_batch = self.product_code()
        revoked = revoke_code(
            bot_id=self.bot.pk, code_id=revoked_batch.batch.codes.get().pk,
            operator_id=None, local_access=True,
        )
        self.assertIsNotNone(revoked.revoked_at)
        with self.assertRaisesRegex(CdkError, "作废"):
            redeem_code(self.owner, revoked_code)

        disabled_code, _ = self.product_code()
        ShopProduct.objects.filter(pk=self.product.pk).update(cdk_enabled=False)
        with self.assertRaisesRegex(CdkError, "关闭商品码"):
            redeem_code(self.owner, disabled_code)
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertFalse(ShopOrder.objects.exists())
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 3)

    def test_stock_failure_keeps_product_code_unused_for_later_retry(self):
        code, issued = self.product_code()
        ShopProduct.objects.filter(pk=self.product.pk).update(stock=0)
        with self.assertRaisesRegex(CdkError, "库存不足"):
            redeem_code(self.owner, code)
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertFalse(ShopOrder.objects.exists())
        self.assertIsNone(issued.batch.codes.get().revoked_at)
        ShopProduct.objects.filter(pk=self.product.pk).update(stock=1)
        self.assertIsNotNone(redeem_code(self.owner, code).product_order_id)

    def test_rebind_rejects_previous_codes_and_stale_updates_for_the_same_local_bot(self):
        product_code, _ = self.product_code()
        recharge_code, _ = self.recharge_code()
        new_identity = TELEGRAM_BOT_ID + 1
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=new_identity)
        other_identity = ShopOwner(self.bot.pk, new_identity, FIRST_USER_ID)
        for code in (product_code, recharge_code):
            for owner in (self.owner, other_identity):
                with self.subTest(owner=owner), self.assertRaises(CdkError):
                    redeem_code(owner, code)
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopLedgerEntry.objects.exists())
        self.assertFalse(ShopOrder.objects.exists())
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 3)

    def test_disabled_product_and_subscription_modules_preserve_the_unredeemed_code(self):
        self.product.subscription_days = 7
        self.product.save(update_fields=["subscription_days"])
        code, _ = self.product_code()
        for module in ("commerce", "products", "subscriptions"):
            switch = ModuleSwitch.objects.create(key=module, enabled=False)
            with self.subTest(module=module), self.assertRaises(CdkError):
                redeem_code(self.owner, code)
            switch.delete()
            self.assertFalse(ShopCdkRedemption.objects.exists())
            self.assertFalse(ShopAccount.objects.exists())
        self.assertIsNotNone(redeem_code(self.owner, code).product_order_id)

    def test_recharge_pause_does_not_consume_the_code(self):
        code, _ = self.recharge_code()
        for module in ("commerce", "recharge"):
            switch = ModuleSwitch.objects.create(key=module, enabled=False)
            with self.subTest(module=module), self.assertRaises(CdkError):
                redeem_code(self.owner, code)
            switch.delete()
        set_recharge_cdk_enabled(bot_id=self.bot.pk, enabled=False, operator_id=None, local_access=True)
        with self.assertRaises(CdkError):
            redeem_code(self.owner, code)
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_stored_value_code_remains_independent_of_chain_verification(self):
        ModuleSwitch.objects.create(key="tron", enabled=False)
        with simulate_recharge_worker(ready=False) as chain:
            code, _ = self.recharge_code()
            redemption = redeem_code(self.owner, code)
            self.assertEqual(redeem_code(self.owner, code), redemption)
            chain.assert_not_called()
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, 2_500_001)

    def test_subscription_limit_does_not_block_following_updates_or_use_the_code(self):
        self.product.subscription_days = 7
        self.product.save(update_fields=["subscription_days"])
        original, _ = self.product_code()
        initial = redeem_code(self.owner, original)
        subscription = initial.account.subscriptions.get()
        subscription.expires_at = timezone.now().replace(year=9999, month=12, day=30)
        subscription.save(update_fields=["expires_at"])
        next_code, _ = self.product_code()
        transport = Mock(spec=TelegramTransport, telegram_bot_id=TELEGRAM_BOT_ID)
        result = handle_update(self.message(f"/cdk {next_code}"), transport, self.bot)
        self.assertEqual(result.replies_sent, 1)
        self.assertIn("订阅到期时间", transport.send_message.call_args.kwargs["text"])
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(ShopCdkRedemption.objects.count(), 1)
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 2)

    def test_used_codes_still_report_original_results_after_delisting_and_channel_shutdown(self):
        product, _ = self.product_code()
        recharge, _ = self.recharge_code()
        transport = Mock(spec=TelegramTransport, telegram_bot_id=TELEGRAM_BOT_ID)

        def received(code, update_id, sender=FIRST_USER_ID):
            update = self.message(f"/cdk {code}", update_id=update_id, user_id=sender)
            self.assertEqual(handle_update(update, transport, self.bot).replies_sent, 1)
            return transport.send_message.call_args.kwargs["text"]

        self.assertIn("商品码兑换成功", received(product, 1))
        self.assertIn("充值码兑换成功", received(recharge, 2))
        order_number = ShopOrder.objects.get().public_id.hex
        ShopProduct.objects.filter(pk=self.product.pk).update(enabled=False, cdk_enabled=False)
        set_recharge_cdk_enabled(bot_id=self.bot.pk, enabled=False, operator_id=None, local_access=True)
        self.assertIn(order_number, received(product, 3))
        self.assertIn("未重复入账", received(recharge, 4))

        for key in ("products", "recharge"):
            ModuleSwitch.objects.create(key=key, enabled=False)
        self.assertIn(order_number, received(product, 5))
        self.assertIn("未重复入账", received(recharge, 6))
        self.assertIn("其他用户", received(product, 7, SECOND_USER_ID))
        self.assertIn("其他用户", received(recharge, 8, SECOND_USER_ID))
        self.assertEqual(ShopCdkRedemption.objects.count(), 2)
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 2)
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, 2_500_001)
        self.assertEqual(shop_summary(self.owner).trx_balance_sun, 2_500_001)

    def test_disabled_bot_only_allows_reconciliation_of_existing_owner_redemptions(self):
        product, _ = self.product_code()
        recharge, _ = self.recharge_code()
        unused, _ = self.recharge_code()
        original = [redeem_code(self.owner, code) for code in (product, recharge)]
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        for code, expected in zip((product, recharge), original, strict=True):
            self.assertEqual(redeem_code(self.owner, code, return_created=True), (expected, False))
            with self.assertRaises(CdkError):
                redeem_code(ShopOwner(self.bot.pk, TELEGRAM_BOT_ID, SECOND_USER_ID), code)
        with self.assertRaisesMessage(CdkError, "停用"):
            redeem_code(self.owner, unused)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=TELEGRAM_BOT_ID + 1)
        with self.assertRaisesMessage(CdkError, "身份已变化"):
            redeem_code(self.owner, recharge)
        self.assertEqual(ShopCdkRedemption.objects.count(), 2)
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(shop_summary(self.owner).trx_balance_sun, 2_500_001)

    def test_receipt_delivery_retry_and_later_expiry_only_report_original_redemption(self):
        expires_at = timezone.now() + timedelta(hours=1)
        code, _ = self.recharge_code(expires_at=expires_at)
        transport = Mock(spec=TelegramTransport, telegram_bot_id=TELEGRAM_BOT_ID)
        transport.send_message.side_effect = [TimeoutError, None, None]
        update = self.message(f"/cdk {code}")
        with self.assertRaises(TimeoutError):
            handle_update(update, transport, self.bot)
        receipt = TelegramUpdateReceipt.objects.get()
        self.assertNotIn(code, str(receipt.pending_replies))
        with patch("django.utils.timezone.now", return_value=expires_at):
            self.assertEqual(handle_update(update, transport, self.bot).replies_sent, 1)
            self.assertIn("充值码兑换成功", transport.send_message.call_args.kwargs["text"])
            repeated = self.message(f"/cdk {code}", update_id=2)
            self.assertEqual(handle_update(repeated, transport, self.bot).replies_sent, 1)
            self.assertIn("未重复入账", transport.send_message.call_args.kwargs["text"])
        self.assertEqual(ShopAccount.objects.get().trx_balance_sun, 2_500_001)
        self.assertEqual(ShopCdkRedemption.objects.count(), 1)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)

    def test_misplaced_code_never_becomes_a_support_message_or_draft(self):
        code, _ = self.product_code()
        self.bot.welcome_enabled = False
        transport = Mock(spec=TelegramTransport, telegram_bot_id=TELEGRAM_BOT_ID)
        for update_id, fields in enumerate((
            {"text": code.lower()},
            {"caption": f"/cdk {code}", "photo": [{}]},
            {"text": f"/cdk {code}", "forward_origin": {"type": "hidden_user"}},
            {"text": "查看", "entities": [{"type": "text_link", "url": f"https://example.invalid/{code}"}]},
        ), 1):
            update = self.message("", update_id=update_id)
            update["message"].update(message_id=update_id, **fields)
            self.assertEqual(handle_update(update, transport, self.bot).replies_sent, 1)
            reply = transport.send_message.call_args.kwargs["text"]
            self.assertIn("/cdk", reply)
            self.assertNotIn(code, reply)
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ShopCdkRedemption.objects.exists())

    def test_telegram_command_redeems_in_private_chat_and_ignores_groups(self):
        code, _ = self.recharge_code(amount_sun=3_000_000)
        transport = Mock(spec=TelegramTransport)
        transport.telegram_bot_id = TELEGRAM_BOT_ID

        group_result = handle_update(self.message(f"/cdk {code}", private=False, update_id=1), transport, self.bot)
        self.assertEqual(group_result.replies_sent, 1)
        self.assertIn("机器人私聊", transport.send_message.call_args.kwargs["text"])
        self.assertFalse(ShopCdkRedemption.objects.exists())

        private_result = handle_update(self.message(f"/cdk {code}", update_id=2), transport, self.bot)
        self.assertEqual(private_result.replies_sent, 1)
        self.assertIn("充值码兑换成功", transport.send_message.call_args.kwargs["text"])
        self.assertEqual(ShopCdkRedemption.objects.count(), 1)

        replay = handle_update(self.message(f"/cdk {code}", update_id=2), transport, self.bot)
        self.assertEqual(replay.replies_sent, 0)
        self.assertEqual(ShopCdkRedemption.objects.count(), 1)

    def test_resending_product_code_shows_original_order_without_reordering(self):
        code, _ = self.product_code()
        transport = Mock(spec=TelegramTransport)
        transport.telegram_bot_id = TELEGRAM_BOT_ID
        original = self.message(f"/cdk {code}", update_id=1)
        repeated = self.message(f"/cdk {code}", update_id=2)

        self.assertEqual(handle_update(original, transport, self.bot).replies_sent, 1)
        order = ShopOrder.objects.get()
        self.assertIn("商品码兑换成功", transport.send_message.call_args.kwargs["text"])
        self.assertEqual(handle_update(repeated, transport, self.bot).replies_sent, 1)
        text = transport.send_message.call_args.kwargs["text"]
        self.assertIn("商品码已兑换，本次未重复下单", text)
        self.assertIn(order.public_id.hex, text)
        self.assertNotIn("兑换成功", text)

        self.assertEqual(handle_update(original, transport, self.bot).replies_sent, 0)
        self.assertEqual(transport.send_message.call_count, 2)
        self.assertEqual(ShopCdkRedemption.objects.get().product_order_id, order.pk)
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 2)
        self.assertFalse(ShopLedgerEntry.objects.exists())

    def test_resending_recharge_code_shows_current_balance_without_crediting_again(self):
        code, issued = self.recharge_code(currency="USDT", amount_sun=7_125_001)
        transport = Mock(spec=TelegramTransport)
        transport.telegram_bot_id = TELEGRAM_BOT_ID
        original = self.message(f"/cdk {code}", update_id=1)
        repeated = self.message(f"/cdk {code}", update_id=2)

        self.assertEqual(handle_update(original, transport, self.bot).replies_sent, 1)
        self.assertIn("已增加：+7.125001 USDT", transport.send_message.call_args.kwargs["text"])
        # 另一笔入账使当前余额与首次兑换金额不同。
        other_code, _ = self.recharge_code(currency="USDT", amount_sun=1_000_000)
        redeem_code(self.owner, other_code)
        self.assertEqual(handle_update(repeated, transport, self.bot).replies_sent, 1)
        text = transport.send_message.call_args.kwargs["text"]
        self.assertIn("充值码已兑换，本次未重复入账", text)
        self.assertIn("当前余额：8.125001 USDT", text)
        self.assertNotIn("已增加", text)
        self.assertNotIn("兑换成功", text)

        self.assertEqual(handle_update(original, transport, self.bot).replies_sent, 0)
        self.assertEqual(transport.send_message.call_count, 2)
        summary = shop_summary(self.owner)
        self.assertEqual(summary.usdt_balance_sun, 8_125_001)
        self.assertEqual(summary.trx_balance_sun, 0)
        self.assertEqual(ShopLedgerEntry.objects.count(), 2)
        self.assertEqual(ShopLedgerEntry.objects.filter(reference=f"cdk:{issued.batch.codes.get().pk}").count(), 1)
        self.assertEqual(ShopCdkRedemption.objects.count(), 2)
        self.assertFalse(ShopOrder.objects.exists())

    def test_plaintext_is_returned_only_when_batch_is_created(self):
        request_id = uuid4()
        issued = issue_product_codes(
            bot_id=self.bot.pk, product_id=self.product.pk, count=2, request_id=request_id,
            operator_id=None, local_access=True,
        )
        self.assertEqual(len(set(issued.codes)), 2)
        self.assertTrue(all(code.startswith("BOT-") and len(code) == 52 for code in issued.codes))
        for code in issued.codes:
            self.assertFalse(ShopCdkCode.objects.filter(code_digest=code).exists())
            self.assertFalse(ShopCdkCode.objects.filter(code_suffix=code).exists())
        with self.assertRaisesRegex(CdkError, "核对原批次"):
            issue_product_codes(
                bot_id=self.bot.pk, product_id=self.product.pk, count=2, request_id=request_id,
                operator_id=None, local_access=True,
            )


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True, ALLOWED_HOSTS=["127.0.0.1"])
class CdkAdminApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("cdk-admin")
        cls.bot = TelegramBot.objects.create(name="CDK 后台机器人", telegram_id=123456789, enabled=True)
        cls.product = ShopProduct.objects.create(
            bot=cls.bot, name="API 商品", currency="TRX", price_sun=2_000_001, stock=6, cdk_enabled=True,
        )

    def setUp(self):
        self.client = APIClient(HTTP_HOST="127.0.0.1")
        self.client.force_login(self.admin)
        self.codes = reverse("shop-cdk-list")
        self.product_url = f"{self.codes}generate-product/"
        self.recharge_url = f"{self.codes}generate-recharge/"
        self.settings_url = reverse("shop-cdk-settings", args=[self.bot.pk])

    def test_admin_generates_lists_and_revokes_without_reexposing_plaintext(self):
        request_id = str(uuid4())
        result = self.client.post(self.product_url, {
            "bot": self.bot.pk, "product": self.product.pk, "count": 2, "request_id": request_id,
        }, format="json")
        self.assertEqual(result.status_code, 201, result.json())
        payload = result.json()
        self.assertEqual(payload["count"], 2)
        self.assertEqual(len(set(payload["codes"])), 2)
        self.assertEqual(self.client.post(self.product_url, {
            "bot": self.bot.pk, "product": self.product.pk, "count": 2, "request_id": request_id,
        }, format="json").status_code, 409)

        listed = self.client.get(self.codes, {"bot": self.bot.pk, "kind": "product", "status": "active"}).json()
        self.assertEqual(listed["count"], 2)
        self.assertTrue(all("code" not in row and row["code_suffix"] for row in listed["results"]))
        revoke_url = reverse("shop-cdk-revoke", args=[listed["results"][0]["id"]])
        revoked = self.client.post(revoke_url, {"bot": self.bot.pk}, format="json")
        self.assertEqual(revoked.status_code, 200, revoked.json())
        self.assertEqual(revoked.json()["status"], "revoked")
        self.assertNotIn("code", revoked.json())
        self.assertEqual(self.client.get(self.codes, {"bot": self.bot.pk, "status": "active"}).json()["count"], 1)

    def test_status_filter_and_serialization_share_one_clock_per_request(self):
        expiry = timezone.now() + timedelta(minutes=5)
        issue_product_codes(
            bot_id=self.bot.pk, product_id=self.product.pk, count=2, request_id=uuid4(),
            operator_id=self.admin.pk, local_access=False, expires_at=expiry,
        )
        with patch("botcore.api.cdks.timezone") as clock:
            clock.now.side_effect = [expiry - timedelta(seconds=1), expiry, expiry]
            active = self.client.get(self.codes, {"status": "active"}).json()
            self.assertEqual(active["count"], 2)
            self.assertEqual([row["status"] for row in active["results"]], ["active", "active"])
            self.assertEqual(self.client.get(self.codes, {"status": "active"}).json()["count"], 0)
            expired = self.client.get(self.codes, {"status": "expired"}).json()
            self.assertEqual(expired["count"], 2)
            self.assertEqual([row["status"] for row in expired["results"]], ["expired", "expired"])
            self.assertEqual(clock.now.call_count, 3)

    def test_generation_and_settings_bind_telegram_identity_and_reject_stale_selection(self):
        identity = str(self.bot.telegram_id)
        settings = {"recharge_enabled": True, "telegram_bot_id": identity}
        self.assertEqual(self.client.put(self.settings_url, settings, format="json").status_code, 200)
        payload = {
            "bot": self.bot.pk, "telegram_bot_id": identity,
            "product": self.product.pk, "count": 1, "request_id": str(uuid4()),
        }
        self.assertEqual(self.client.post(self.product_url, payload, format="json").status_code, 201)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=self.bot.telegram_id + 1)
        self.assertEqual(self.client.get(self.settings_url).json(), {
            "bot": self.bot.pk, "telegram_bot_id": str(self.bot.telegram_id + 1), "recharge_enabled": False,
        })
        self.assertEqual(self.client.put(self.settings_url, settings, format="json").status_code, 409)
        payload["request_id"] = str(uuid4())
        self.assertEqual(self.client.post(self.product_url, payload, format="json").status_code, 409)
        topup = {"bot": self.bot.pk, "currency": "TRX", "amount": "1", "count": 1, "request_id": str(uuid4())}
        self.assertEqual(self.client.post(self.recharge_url, topup, format="json").status_code, 400)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=None)
        self.assertIsNone(self.client.get(self.settings_url).json()["telegram_bot_id"])
        payload.pop("telegram_bot_id")
        self.assertEqual(self.client.post(self.product_url, payload, format="json").status_code, 400)
        self.assertEqual(ShopCdkBatch.objects.count(), 1)

    def test_request_filter_locates_an_uncertain_batch_after_expiry(self):
        expiry = timezone.now() + timedelta(hours=1)
        payload = {
            "bot": self.bot.pk, "product": self.product.pk, "count": 2, "request_id": str(uuid4()),
            "expires_at": expiry.isoformat(),
        }
        created = self.client.post(self.product_url, payload, format="json")
        self.assertEqual(created.status_code, 201)
        self.client.post(self.product_url, {**payload, "request_id": str(uuid4())}, format="json")
        with patch("django.utils.timezone.now", return_value=expiry):
            self.assertEqual(self.client.post(self.product_url, payload, format="json").status_code, 409)
        query = {"request_id": payload["request_id"], "product": self.product.pk}
        listed = self.client.get(self.codes, query).json()
        self.assertEqual(listed["count"], 2)
        for row in listed["results"]:
            self.assertEqual(row["batch"], created.json()["batch"])
            self.assertEqual(row["telegram_bot_id"], str(self.bot.telegram_id))
            self.assertNotIn("request_id", row)
            self.assertNotIn("code_digest", row)
        self.assertEqual(self.client.get(self.codes, {**query, "product": self.product.pk + 1}).json()["count"], 0)
        self.assertEqual(self.client.get(self.codes, {"request_id": "invalid"}).status_code, 400)

    def test_disabled_module_checks_are_enforced_on_admin_endpoints(self):
        for module, endpoints in (
            ("products", (self.product_url,)),
            ("recharge", (self.recharge_url, self.settings_url)),
            ("commerce", (self.product_url, self.recharge_url, self.settings_url, self.codes)),
        ):
            switch = ModuleSwitch.objects.create(key=module, enabled=False)
            for url in endpoints:
                with self.subTest(module=module, url=url):
                    response = self.client.get(url) if url in (self.settings_url, self.codes) else self.client.post(url)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json()["code"], "module_disabled")
            switch.delete()

    def test_revoke_rejects_non_object_payload_and_malformed_uuid(self):
        url = reverse("shop-cdk-revoke", args=[uuid4()])
        for body in (["bot"], {}, {"bot": True}, {"bot": -1}, {"bot": 2**64}):
            self.assertEqual(self.client.post(url, body, format="json").status_code, 400)
        self.assertEqual(self.client.post(f"{self.codes}{'-' * 36}/revoke/", {"bot": self.bot.pk}, format="json").status_code, 404)

    def test_recharge_channel_toggle_and_generation_are_bot_scoped(self):
        self.assertFalse(self.client.get(self.settings_url).json()["recharge_enabled"])
        refused = self.client.post(self.recharge_url, {
            "bot": self.bot.pk, "currency": "USDT", "amount": "5.250001", "count": 1,
            "request_id": str(uuid4()),
        }, format="json")
        self.assertEqual(refused.status_code, 400)
        enabled = self.client.put(self.settings_url, {"recharge_enabled": True}, format="json")
        self.assertEqual(enabled.json(), {
            "bot": self.bot.pk, "telegram_bot_id": str(self.bot.telegram_id), "recharge_enabled": True,
        })
        created = self.client.post(self.recharge_url, {
            "bot": self.bot.pk, "currency": "USDT", "amount": "5.250001", "count": 1,
            "request_id": str(uuid4()),
        }, format="json")
        self.assertEqual(created.status_code, 201, created.json())
        self.assertEqual(created.json()["kind"], "recharge")
        self.assertEqual(len(created.json()["codes"]), 1)

    def test_generated_product_and_recharge_codes_redeem_through_private_bot_updates(self):
        user = TelegramUser.objects.create(telegram_id=FIRST_USER_ID, first_name="端到端用户")
        transport = Mock(spec=TelegramTransport)
        transport.telegram_bot_id = self.bot.telegram_id

        product_result = self.client.post(self.product_url, {
            "bot": self.bot.pk, "product": self.product.pk, "count": 1, "request_id": str(uuid4()),
        }, format="json")
        self.assertEqual(product_result.status_code, 201, product_result.json())
        product_update = handle_update({"update_id": 8101, "message": {
            "from": {"id": FIRST_USER_ID, "first_name": "端到端用户"},
            "chat": {"id": FIRST_USER_ID, "type": "private"},
            "text": f"/cdk {product_result.json()['codes'][0]}",
        }}, transport, self.bot)
        self.assertEqual(product_update.replies_sent, 1)
        self.assertIn("商品码兑换成功", transport.send_message.call_args.kwargs["text"])
        product_order = ShopOrder.objects.get()
        self.assertEqual(product_order.account.user_id, user.pk)
        self.assertEqual(product_order.payment_channel, ShopOrder.PaymentChannel.CDK)
        self.assertEqual(product_order.total_sun, self.product.price_sun)
        self.assertEqual(ShopProduct.objects.get(pk=self.product.pk).stock, 5)
        self.assertFalse(ShopLedgerEntry.objects.exists())

        # 停用链上监控时，充值码的管理入口和私聊核销仍归商城、充值及独立渠道开关控制。
        ModuleSwitch.objects.create(key="tron", enabled=False)
        enabled = self.client.put(self.settings_url, {"recharge_enabled": True}, format="json")
        self.assertEqual(enabled.status_code, 200)
        recharge_result = self.client.post(self.recharge_url, {
            "bot": self.bot.pk, "currency": "USDT", "amount": "7.125001", "count": 1,
            "request_id": str(uuid4()),
        }, format="json")
        self.assertEqual(recharge_result.status_code, 201, recharge_result.json())
        recharge_update = handle_update({"update_id": 8102, "message": {
            "from": {"id": FIRST_USER_ID, "first_name": "端到端用户"},
            "chat": {"id": FIRST_USER_ID, "type": "private"},
            "text": f"/cdk {recharge_result.json()['codes'][0]}",
        }}, transport, self.bot)
        self.assertEqual(recharge_update.replies_sent, 1)
        self.assertIn("充值码兑换成功", transport.send_message.call_args.kwargs["text"])
        account = ShopAccount.objects.get(bot=self.bot, user=user)
        self.assertEqual(account.usdt_balance_sun, 7_125_001)
        self.assertEqual(account.trx_balance_sun, 0)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopCdkRedemption.objects.count(), 2)

    def test_strict_inputs_and_permissions_leave_database_unchanged(self):
        for body in (
            {"bot": self.bot.pk, "product": self.product.pk, "count": True, "request_id": str(uuid4())},
            {"bot": self.bot.pk, "product": self.product.pk, "count": 501, "request_id": str(uuid4())},
            {"bot": self.bot.pk, "product": self.product.pk, "count": 1, "request_id": str(uuid4()), "code": "x"},
            {"bot": self.bot.pk, "product": self.product.pk, "count": 1, "request_id": str(uuid4()),
             "expires_at": "2099-01-01T00:00:00"},
            {"bot": self.bot.pk, "product": self.product.pk, "count": 1, "request_id": str(uuid4()),
             "telegram_bot_id": self.bot.telegram_id},
        ):
            self.assertEqual(self.client.post(self.product_url, body, format="json").status_code, 400)
        for amount in ("0", "-1", "1e3", "0.0000001", "9223372036854.775808"):
            response = self.client.post(self.recharge_url, {
                "bot": self.bot.pk, "currency": "TRX", "amount": amount, "count": 1,
                "request_id": str(uuid4()),
            }, format="json")
            self.assertEqual(response.status_code, 400)
        self.assertEqual(ShopCdkBatch.objects.count(), 0)

        self.client.logout()
        self.assertEqual(self.client.get(self.codes).status_code, 401)
        self.assertEqual(ShopCdkBatch.objects.count(), 0)

    def test_same_batch_retries_different_codes_with_identical_display_suffixes(self):
        body = {"bot": self.bot.pk, "product": self.product.pk, "count": 2, "request_id": str(uuid4())}
        draws = ["aa" * 24, "bb" * 21 + "aa" * 3, "cc" * 24]
        with patch("botcore.commerce.cdk.secrets.token_hex", side_effect=draws):
            response = self.client.post(self.product_url, body, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual([code[-6:] for code in response.json()["codes"]], ["AAAAAA", "CCCCCC"])
        self.assertEqual(set(ShopCdkCode.objects.values_list("code_suffix", flat=True)), {"AAAAAA", "CCCCCC"})

    def test_repeated_suffix_exhaustion_rolls_back_batch_and_allows_original_retry(self):
        body = {"bot": self.bot.pk, "product": self.product.pk, "count": 2, "request_id": str(uuid4())}
        with patch("botcore.commerce.cdk.secrets.token_hex", return_value="ab" * 24) as draw:
            response = self.client.post(self.product_url, body, format="json")
        self.assertEqual(response.status_code, 503)
        self.assertLessEqual(draw.call_count, 10)
        self.assertFalse(ShopCdkBatch.objects.exists())
        self.assertFalse(ShopCdkCode.objects.exists())
        self.assertEqual(self.client.post(self.product_url, body, format="json").status_code, 201)

    def test_batch_insert_failure_rolls_back_request_and_codes_together(self):
        request_id = uuid4()
        args = dict(
            bot_id=self.bot.pk, product_id=self.product.pk, request_id=request_id,
            operator_id=self.admin.pk, local_access=False, count=2,
        )
        with patch.object(ShopCdkCode.objects, "bulk_create", side_effect=IntegrityError), self.assertRaises(IntegrityError):
            issue_product_codes(**args)
        self.assertFalse(ShopCdkBatch.objects.exists())
        self.assertFalse(ShopCdkCode.objects.exists())
        self.assertEqual(len(issue_product_codes(**args).codes), 2)

    def test_unnamed_and_non_admin_operators_cannot_create_recharge_value(self):
        body = {"recharge_enabled": True}
        client = APIClient(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1")
        client.force_login(self.admin)
        self.assertEqual(client.put(self.settings_url, body, format="json").status_code, 403)
        operator = get_user_model().objects.create_user("cdk-staff", is_staff=True)
        self.client.force_login(operator)
        self.assertEqual(self.client.put(self.settings_url, body, format="json").status_code, 403)
        self.assertEqual(self.client.post(self.recharge_url, {}, format="json").status_code, 403)
        self.client.logout()
        with override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False, DEBUG=True):
            self.assertEqual(self.client.get(self.codes).status_code, 200)
            self.assertEqual(self.client.put(self.settings_url, body, format="json").status_code, 401)
            self.assertEqual(self.client.post(self.recharge_url, {}, format="json").status_code, 401)
        self.assertFalse(ShopCdkBatch.objects.exists())


class CdkConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def _recharge(self):
        bot = TelegramBot.objects.create(name="身份变更", telegram_id=TELEGRAM_BOT_ID, enabled=True)
        TelegramUser.objects.create(telegram_id=FIRST_USER_ID)
        access = dict(bot_id=bot.pk, operator_id=None, local_access=True)
        set_recharge_cdk_enabled(**access, enabled=True)
        issued = issue_recharge_codes(**access, count=1, request_id=uuid4(), amount_sun=10, currency="TRX")
        return bot, issued.codes[0]

    def _send_code(self, bot, code, user_id=FIRST_USER_ID, update_id=100):
        transport = Mock(spec=TelegramTransport, telegram_bot_id=TELEGRAM_BOT_ID)
        handle_update({"update_id": update_id, "message": {
            "from": {"id": user_id}, "chat": {"type": "private", "id": user_id},
            "text": f"/cdk {code}",
        }}, transport, bot)
        return transport.send_message.call_args.kwargs["text"]

    def test_two_buyers_redeeming_one_recharge_code_credit_only_the_winner_once(self):
        bot, code = self._recharge()
        TelegramUser.objects.create(telegram_id=SECOND_USER_ID)
        buyers = [ShopOwner(bot.pk, bot.telegram_id, uid) for uid in (FIRST_USER_ID, SECOND_USER_ID)]
        gate = Barrier(2)

        def redeem(owner):
            try:
                gate.wait(timeout=10)
                return redeem_code(owner, code, return_created=True)
            except CdkError as error:
                return error.code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(redeem, buyers))
        self.assertEqual(results.count("redeemed"), 1)
        loser = results.index("redeemed")
        winner = buyers[1 - loser]
        redemption, created = results[1 - loser]
        self.assertTrue(created)
        self.assertEqual(redeem_code(winner, code, return_created=True), (redemption, False))
        self.assertIn("未重复入账", self._send_code(bot, code, winner.telegram_user_id))
        self.assertIn("其他用户", self._send_code(bot, code, buyers[loser].telegram_user_id, 101))

        self.assertEqual(ShopCdkRedemption.objects.get(), redemption)
        self.assertEqual(redemption.code_id, ShopCdkCode.objects.get().pk)
        entry = ShopLedgerEntry.objects.get()
        self.assertEqual(entry.pk, redemption.credit_entry_id)
        self.assertEqual(entry.account_id, redemption.account_id)
        self.assertEqual(entry.account.user.telegram_id, winner.telegram_user_id)
        self.assertEqual(entry.reference, f"cdk:{redemption.code_id}")
        self.assertEqual((entry.kind, entry.currency, entry.amount_sun), ("recharge", "TRX", 10))
        self.assertEqual(shop_summary(winner).trx_balance_sun, 10)
        self.assertEqual(shop_summary(buyers[loser]).trx_balance_sun, 0)
        self.assertFalse(ShopOrder.objects.exists())

    def test_rebind_committed_before_stale_private_update_prevents_credit(self):
        bot, code = self._recharge()
        TelegramBot.objects.filter(pk=bot.pk).update(telegram_id=TELEGRAM_BOT_ID + 1)
        self.assertIn("身份已变化", self._send_code(bot, code))
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopCdkRedemption.objects.exists())
        self.assertFalse(ShopLedgerEntry.objects.exists())

    @skipUnlessDBFeature("has_select_for_update")
    def test_private_cdk_locks_bot_before_receipt_and_user(self):
        bot, code = self._recharge()
        with CaptureQueriesContext(connection) as queries:
            self.assertIn("充值码兑换成功", self._send_code(bot, code))
        bot_table = connection.ops.quote_name(TelegramBot._meta.db_table)
        receipt_table = connection.ops.quote_name(TelegramUpdateReceipt._meta.db_table)
        user_table = connection.ops.quote_name(TelegramUser._meta.db_table)
        statements = [query["sql"] for query in queries]
        locked = next(i for i, sql in enumerate(statements) if bot_table in sql and "FOR UPDATE" in sql)
        self.assertLess(locked, next(i for i, sql in enumerate(statements) if receipt_table in sql or user_table in sql))

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_redeem_holds_bot_identity_from_before_wallet_lock_until_commit(self):
        bot, code = self._recharge()
        owner = ShopOwner(bot.pk, TELEGRAM_BOT_ID, FIRST_USER_ID)

        def rebind():
            try:
                with transaction.atomic():
                    current = TelegramBot.objects.select_for_update(nowait=True).only("pk").get(pk=bot.pk)
                    current.telegram_id = TELEGRAM_BOT_ID + 1
                    current.save(update_fields=["telegram_id"])
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            def assert_locked():
                # 另一连接非阻塞地尝试换绑，避免靠线程调度或睡眠判断行锁是否生效。
                with self.assertRaises(OperationalError) as caught:
                    pool.submit(rebind).result(timeout=10)
                if connection.vendor == "mysql":
                    self.assertIn(caught.exception.args[0], (3572, 1205))

            def wallet(*args, **kwargs):
                assert_locked()
                return get_shop_account(*args, **kwargs)

            with transaction.atomic():
                with patch("botcore.commerce.cdk.get_shop_account", side_effect=wallet) as get_account:
                    redeem_code(owner, code)
                    get_account.assert_called_once()
                assert_locked()
            pool.submit(rebind).result(timeout=10)
        self.assertEqual(TelegramBot.objects.get(pk=bot.pk).telegram_id, TELEGRAM_BOT_ID + 1)
        self.assertEqual(ShopAccount.objects.get().telegram_bot_id, TELEGRAM_BOT_ID)
        self.assertEqual(ShopCdkRedemption.objects.get().credit_entry_id, ShopLedgerEntry.objects.get().pk)

    def test_concurrent_generation_then_revocation_and_credit_are_each_atomic(self):
        bot = TelegramBot.objects.create(name="充值码并发", telegram_id=111222333, enabled=True)
        TelegramUser.objects.create(telegram_id=FIRST_USER_ID)
        owner = ShopOwner(bot.pk, bot.telegram_id, FIRST_USER_ID)
        access = dict(bot_id=bot.pk, operator_id=None, local_access=True)
        set_recharge_cdk_enabled(**access, enabled=True)
        request_id = uuid4()
        gate = Barrier(2)

        def run(operation):
            close_old_connections()
            try:
                gate.wait(timeout=10)
                return operation()
            except CdkError as error:
                return error.code
            finally:
                close_old_connections()

        def issue():
            return issue_recharge_codes(
                **access, count=1, request_id=request_id, amount_sun=123_456, currency="USDT",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            generated = list(pool.map(run, (issue, issue)))
            self.assertEqual(generated.count("already_created"), 1)
            issued = next(item for item in generated if not isinstance(item, str))
            code_id = ShopCdkCode.objects.get().pk
            results = list(pool.map(run, (
                lambda: redeem_code(owner, issued.codes[0]),
                lambda: revoke_code(**access, code_id=code_id),
            )))
        self.assertEqual(ShopCdkBatch.objects.count(), 1)
        if ShopCdkCode.objects.get().revoked_at:
            self.assertEqual(results[0], "revoked")
            self.assertFalse(ShopAccount.objects.exists())
            self.assertFalse(ShopLedgerEntry.objects.exists())
            self.assertFalse(ShopCdkRedemption.objects.exists())
        else:
            self.assertEqual(results[1], "redeemed")
            self.assertEqual(ShopAccount.objects.get().usdt_balance_sun, 123_456)
            self.assertEqual(ShopCdkRedemption.objects.get().credit_entry_id, ShopLedgerEntry.objects.get().pk)

    def test_two_users_racing_for_one_code_produce_one_order_and_one_inventory_change(self):
        bot = TelegramBot.objects.create(name="CDK 竞争机器人", telegram_id=222333444, enabled=True)
        product = ShopProduct.objects.create(
            bot=bot, name="限量 CDK 商品", currency="TRX", price_sun=100, stock=1, cdk_enabled=True,
        )
        TelegramUser.objects.bulk_create([
            TelegramUser(telegram_id=FIRST_USER_ID), TelegramUser(telegram_id=SECOND_USER_ID),
        ])
        issued = issue_product_codes(
            bot_id=bot.pk, product_id=product.pk, count=1, request_id=uuid4(), operator_id=None, local_access=True,
        )
        gate = Barrier(2)

        def redeem(user_id):
            close_old_connections()
            try:
                gate.wait(timeout=5)
                return redeem_code(ShopOwner(bot.pk, bot.telegram_id, user_id), issued.codes[0]).pk
            except CdkError as error:
                return error.code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(redeem, (FIRST_USER_ID, SECOND_USER_ID)))

        self.assertEqual(sum(isinstance(result, int) for result in results), 1)
        self.assertEqual(ShopCdkRedemption.objects.count(), 1)
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(ShopProduct.objects.get(pk=product.pk).stock, 0)
