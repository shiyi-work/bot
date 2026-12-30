"""从 Telegram 更新入口验证充值下单、重试和到账回显。"""

from datetime import timedelta
from itertools import count
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from botcore.bot.recharge_drafts import recharge_entry
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.bot.wallet_menu import parse_wallet_callback, wallet_key, wallet_menu_reply
from botcore.commerce.auto_recharge import credit_confirmed_recharge
from botcore.commerce.services import ShopOwner, format_sun, get_shop_account
from botcore.commerce.models import ShopAccount, ShopLedgerEntry, ShopRechargeDraft
from botcore.commerce.recharges import (
    ShopReceivingAddress,
    ShopRechargeRequest,
    reject_recharge,
)
from botcore.models import (
    BotSupportSettings,
    BotSettings,
    ModuleSwitch,
    PrivateSupportTask,
    TelegramBot,
    TelegramBotButton,
    TelegramUpdateReceipt,
    TronSubscriptionDraft,
)
from botcore.modules import module_snapshot
from botcore.network_health import TTL, pulse
from botcore.tests.recharge_worker import simulate_recharge_worker
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.confirmed_receipts import ConfirmedReceipt


class RechargeInputFixture:
    tx_id = "a3" * 32
    address = hex_to_address("41" + "12" * 20)
    replacement = hex_to_address("41" + "34" * 20)

    def setUp(self):
        self.bot = TelegramBot.objects.create(name="测试商城", enabled=True, telegram_id=123, welcome_enabled=False)
        self.button = self.bot.buttons.create(module="recharge", text="充值")
        self.balance = self.bot.buttons.create(module="balance", text="余额明细", placement="keyboard")
        self.destination = ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=123, address=self.address)
        BotSupportSettings.objects.create(bot=self.bot, telegram_bot_id=123, admin_chat_ids=["51"])
        self.transport = Mock(spec=TelegramTransport, telegram_bot_id=123)
        self.ids = count(1)

    def send(self, text=None, *, data=None, user=42, **fields):
        identifier = next(self.ids)
        chat = {"type": "private", "id": user}
        if data:
            payload = {"callback_query": {
                "id": f"click-{identifier}", "from": {"id": user}, "data": data, "message": {"chat": chat},
            }}
        else:
            payload = {"message": {
                "from": {"id": user}, "chat": chat, "message_id": identifier, "text": text, **fields,
            }}
        return self.process({"update_id": identifier, **payload})

    def process(self, update):
        self.last_update = update
        self.result = handle_update(update, self.transport, self.bot)
        return self.transport.send_message.call_args.kwargs

    def key(self, menu, text):
        buttons = [key for row in menu["reply_markup"]["inline_keyboard"] for key in row]
        return next(key["callback_data"] for key in buttons if key["text"] == text)

    def open_input(self, currency="TRX"):
        guide = self.send(data=f"module:{self.button.pk}:recharge")
        return self.send(data=self.key(guide, currency))

    def credit(self, record, tx_id):
        credit_confirmed_recharge(ConfirmedReceipt(
            tx_id=tx_id, event_index=0, block_number=10, block_timestamp=record.created_at,
            currency="TRX", contract_address="", from_address=self.replacement,
            to_address=self.address, amount_sun=record.expected_amount_sun,
        ))


@override_settings(TRON_REDIS_URL="redis://offline.invalid/6")
class RechargeReadinessTests(RechargeInputFixture, TestCase):
    """只依赖本地有效配置与两条独立进度，收到 Telegram 更新时不访问真实节点或 Redis。"""

    def setUp(self):
        super().setUp()
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("出单不得访问网络")))
        # 开单闸门会查询持久回执错误索引，使用内存仓库隔离这项读取。
        self.tron_store = MemoryTronStore()
        self.enterContext(patch("botcore.tron.redis_store.get_tron_store", return_value=self.tron_store))
        self.permission = ModuleSwitch.objects.create(key="tron", enabled=True)
        self.config, _ = BotSettings.objects.update_or_create(
            singleton_key=1, defaults={"tron_api_key": "synthetic", "tron_api_key_env_var": "SYNTHETIC_EMPTY"},
        )

    def ready(self):
        pulse("scan_tron_blocks")
        pulse("recharge")

    def assert_unavailable(self):
        reply = self.send("/shop_recharge")
        self.assertIn("请勿转账", reply["text"])
        self.assertNotIn(self.address, str(reply))
        self.assertNotIn("链上确认后", reply["text"])

    def test_off_on_requires_fresh_worker_progress_and_rejects_old_amount(self):
        self.assert_unavailable()
        pulse("scan_tron_blocks")
        self.assert_unavailable()
        pulse("recharge")
        self.open_input()
        self.permission.enabled = False
        self.permission.version += 1
        self.permission.save()
        self.assertIn("请勿转账", self.send("4.50")["text"])
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.permission.enabled = True
        self.permission.version += 1
        self.permission.save()
        self.assert_unavailable()
        self.ready()
        self.open_input()
        detail = self.send("4.50")
        refresh = self.key(detail, "刷新进度")
        self.assertIn(self.address, detail["text"])
        with patch("django.utils.timezone.now", return_value=timezone.now() + TTL + timedelta(seconds=1)):
            delayed = self.send(data=refresh)
            self.assertIn("请勿转账", delayed["text"])
            self.assertNotIn(self.address, str(delayed))
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)

    def test_worker_fault_and_missing_configuration_suppress_payment(self):
        self.ready()
        pulse("recharge", state="error", reason="redis_unavailable")
        self.assert_unavailable()
        self.ready()
        with override_settings(TRON_REDIS_URL=""):
            self.assert_unavailable()
        self.config.tron_api_key = ""
        self.config.save()
        self.ready()
        self.assert_unavailable()
        self.assertFalse(ShopRechargeRequest.objects.exists())


@override_settings(TRON_REDIS_URL="")
class RechargeInputTests(RechargeInputFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.ready = self.enterContext(simulate_recharge_worker())

    def test_verification_pause_blocks_new_prompts_old_buttons_and_old_amount_without_support_relay(self):
        guide = self.send("/shop_recharge")
        old = self.key(guide, "TRX")
        self.ready.return_value = False
        for response in (self.send("/shop_recharge"), self.send(data=old)):
            self.assertIn("请勿转账", response["text"])
            self.assertNotIn(self.address, str(response))
            self.assertIn("充值记录", str(response["reply_markup"]))
        self.assertFalse(ShopRechargeDraft.objects.exists())

        self.ready.return_value = True
        self.open_input()
        self.ready.return_value = False
        forwarded = self.send("10", forward_origin={"type": "user"})
        self.assertIn("请勿转账", forwarded["text"])
        self.assertNotIn("输入充值金额", forwarded["text"])
        response = self.send("10")
        self.assertIn("请勿转账", response["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.ready.return_value = True
        self.process(self.last_update)
        self.assertEqual(self.result.replies_sent, 0)
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.open_input()
        self.assertIn("应到账金额", self.send("10")["text"])

    def test_timeout_replay_hides_unpayable_details_but_owner_can_still_query_and_refresh(self):
        self.open_input()
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send("14")
        self.transport.send_message.side_effect = None
        order = ShopRechargeRequest.objects.get()
        self.ready.return_value = False
        replay = self.process(self.last_update)
        history = self.send(data=self.key(replay, "充值记录"))
        self.assertIn(order.order_number, str(history))
        refresh = self.key(replay, "刷新进度")
        for response in (replay, self.send(data=refresh)):
            self.assertIn("请勿转账", response["text"])
            self.assertIn(order.order_number, response["text"])
            self.assertNotIn(self.address, str(response))
            self.assertNotIn("应到账金额", response["text"])
            self.assertNotIn("前上链", response["text"])
            self.assertEqual(len(response["entities"]), 1)
        self.assertNotIn(order.order_number, str(self.send(data=refresh, user=43)))
        self.ready.return_value = True
        self.assertIn(self.address, self.send(data=refresh)["text"])
        self.credit(order, self.tx_id)
        self.ready.return_value = False
        self.assertIn("已入账", self.send(data=refresh)["text"])
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)

    def test_old_currency_and_amount_prompt_retries_recheck_service_before_send(self):
        for callback in (None, f"w:r:{self.button.pk}:trx:{self.address}"):
            self.ready.return_value = True
            self.transport.send_message.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                self.send("/shop_recharge" if callback is None else None, data=callback)
            self.transport.send_message.side_effect = None
            self.ready.return_value = False
            response = self.process(self.last_update)
            self.assertIn("请勿转账", response["text"])
            self.assertNotIn(self.address, str(response))
            self.assertNotIn("输入充值金额", response["text"])
            self.assertFalse(ShopRechargeRequest.objects.exists())

    def test_existing_shop_history_retry_drops_deposit_promise_during_pause(self):
        shop = self.bot.buttons.create(module="shop", text="商城", position=2)
        self.open_input()
        self.send("22")
        order = ShopRechargeRequest.objects.get()
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send(data=f"shop:{shop.pk}:recharges:1")
        self.transport.send_message.side_effect = None
        self.ready.return_value = False
        history = self.process(self.last_update)
        self.assertIn(order.order_number, str(history))
        self.assertIn("请勿转账", history["text"])
        self.assertNotIn("自动入账", history["text"])
        self.assertNotIn(self.address, str(history))

    def test_standalone_guide_submit_retry_credit_and_statement(self):
        self.button.placement = "keyboard"
        self.button.position = 2
        self.button.save()
        guide = self.send("充值")
        self.assertEqual(guide, self.send("/shop_recharge"))
        self.assertIn("TRC20", guide["text"])
        self.assertNotIn(self.address, guide["text"])
        self.assertFalse(ShopAccount.objects.exists())
        self.assertFalse(ShopRechargeDraft.objects.exists())
        prompt = self.send(data=self.key(guide, "TRX"))
        self.assertIn("10 分钟", prompt["text"])
        self.assertIn("/cancel", prompt["text"])
        for text, fields in (("1.234", {}), (self.tx_id, {}), ("100", {"forward_origin": {"type": "user"}})):
            self.assertIn("/cancel", self.send(text, **fields)["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send("1.05")
        self.transport.send_message.side_effect = None
        submission = self.last_update
        self.assertFalse(ShopRechargeDraft.objects.exists())
        record = ShopRechargeRequest.objects.get()
        self.assertIsNone(record.tx_id)
        self.assertEqual(record.requested_amount_sun, 1_050_000)
        self.assertEqual(record.receiving_address, self.address)
        self.assertFalse(ShopLedgerEntry.objects.exists())
        receipt = self.process(submission)
        amount = format_sun(record.expected_amount_sun)
        self.assertIn(f"{timezone.localtime(record.expires_at):%Y-%m-%d %H:%M:%S %z}", receipt["text"])
        for text in ("待到账", "单笔", "交易所", "扣费后", "自动入账", f"{amount} TRX", "前上链"):
            self.assertIn(text, receipt["text"])
        self.assertEqual([
            receipt["text"][entity["offset"]:entity["offset"] + entity["length"]] for entity in receipt["entities"]
        ], [record.order_number, amount, self.address])
        self.process(submission)
        self.assertEqual(self.result.replies_sent, 0)
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)
        self.assertFalse(PrivateSupportTask.objects.exists())
        refresh = self.key(receipt, "刷新进度")
        self.assertEqual(self.send(data=refresh), receipt)
        self.assertNotIn(record.order_number, str(self.send(data=refresh, user=43)))
        self.credit(record, self.tx_id)
        credited = self.send(data=refresh)
        self.assertIn(f"已入账：+{amount} TRX", credited["text"])
        self.assertEqual(self.send(self.tx_id), credited)
        self.assertEqual(self.send(f"/shop_recharge {self.tx_id}"), credited)
        statement = self.send("余额明细")["text"]
        self.assertIn(f"+{amount} TRX", statement)
        self.assertIn(record.order_number, statement)
        self.assertNotIn(self.tx_id, statement)
        self.assertEqual(ShopLedgerEntry.objects.count(), 1)
        self.assertEqual(ShopAccount.objects.get().trx_balance_sun, record.expected_amount_sun)

    def test_statement_batches_public_numbers_and_preserves_copy_offsets(self):
        self.balance.callback_text = "🔔 账本\n{content}"
        numbers = []
        for index in range(3):
            self.open_input()
            self.send("11")
            record = ShopRechargeRequest.objects.latest("id")
            numbers.append(record.order_number)
            self.credit(record, f"{index + 1:064x}")
        with module_snapshot(), self.assertNumQueries(3):
            statement = wallet_menu_reply(ShopOwner(self.bot.pk, 123, 42), self.balance, None)
        encoded = statement["text"].encode("utf-16-le")
        self.assertEqual([
            encoded[2 * e["offset"]:2 * (e["offset"] + e["length"])].decode("utf-16-le")
            for e in statement["entities"]
        ], numbers[::-1])
        self.assertNotIn("tron:", statement["text"])

    def test_payment_retry_rechecks_expiration_and_credit_before_sending(self):
        self.open_input()
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send("15")
        self.transport.send_message.side_effect = None
        record = ShopRechargeRequest.objects.get()
        with patch("django.utils.timezone.now", return_value=record.expires_at):
            response = self.process(self.last_update)
        self.assertIn("已过期", response["text"])
        self.assertNotIn("前上链", response["text"])
        self.assertNotIn("recharge_order_number", response)
        self.open_input()
        second = self.send("20")
        record = ShopRechargeRequest.objects.latest("id")
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send(data=self.key(second, "刷新进度"))
        self.transport.send_message.side_effect = None
        self.credit(record, self.tx_id)
        credited = self.process(self.last_update)
        self.assertIn("已入账", credited["text"])
        self.assertNotIn("前上链", credited["text"])
        self.assertNotIn("recharge_order_number", credited)
        self.assertEqual(ShopRechargeRequest.objects.count(), 2)

    def test_payment_retry_never_discloses_another_users_order(self):
        self.open_input()
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send("15")
        self.transport.send_message.side_effect = None
        receipt = TelegramUpdateReceipt.objects.get(update_id=self.last_update["update_id"])
        receipt.pending_replies[0]["chat_id"] = 43
        receipt.save(update_fields=["pending_replies"])
        response = self.process(self.last_update)
        self.assertIn("请勿转账", response["text"])
        self.assertNotIn(ShopRechargeRequest.objects.get().order_number, str(response))
        self.assertNotIn(self.address, str(response))

    def test_legacy_payment_replies_are_replaced_before_retry_without_changing_other_messages(self):
        old_button = {"text": "提交交易哈希", "callback_data": f"w:r:{self.button.pk}:add:{self.address}"}
        previous = [
            {
                "text": f"专属客服\n钱包充值\n\n收款地址（点击复制）\n{self.address}",
                "reply_markup": {"inline_keyboard": [[old_button]]},
            },
            {"text": f"钱包充值\n\n收款地址（点击复制）\n{self.address}\n\n转账完成后，点击下方「提交交易哈希」。"},
            {"text": f"提交充值凭证\n\n收款地址\n{self.address}\n\n请在 10 分钟内直接发送 64 位十六进制交易哈希（TXID）。"},
            {"text": f"充值记录 · 第 1 页\n\nTRON 主网收款地址（TRX、TRC20 USDT）\n{self.address}"},
            {"text": (
                f"充值与记录\nTRON 主网收款地址：{self.address}\n"
                "支持 TRX 和 TRC20 USDT。转账后发送 /shop_recharge 交易哈希，工作人员核验后入账。"
            )},
            {"text": "发送 /shop_recharge 和 64 位十六进制交易哈希提交充值凭证。"},
            {"text": "请直接发送 64 位十六进制交易哈希，或发送 /cancel 取消输入。"},
        ]
        unchanged = [
            {"chat_id": 42, "text": "如需帮助，请提供提交充值凭证时显示的交易哈希。", "reply_markup": None},
            {"chat_id": 42, "text": f"充值详情 · 已入账\n\n提交时的收款地址\n{self.address}", "reply_markup": None},
        ]
        receipt = TelegramUpdateReceipt.objects.create(
            bot=self.bot, telegram_bot_id=123, update_id=1,
            pending_replies=[
                {"chat_id": 42, "reply_markup": None, "entities": [{"type": "code", "offset": 0, "length": 1}], **old}
                for old in previous
            ] + unchanged,
        )
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send("/shop_recharge")
        self.assertNotIn(self.address, str(self.transport.send_message.call_args.kwargs))
        self.transport.send_message.reset_mock(side_effect=True)
        self.process(self.last_update)
        replies = [call.kwargs for call in self.transport.send_message.call_args_list]
        self.assertEqual(replies[len(previous):], unchanged)
        for reply in replies[:len(previous)]:
            self.assertIn("请勿重复转账", reply["text"])
            self.assertIn("联系客服", reply["text"])
            self.assertNotIn(self.address, str(reply))
            self.assertNotIn("entities", reply)
            self.assertIsNone(reply["reply_markup"])
        receipt.refresh_from_db()
        self.assertEqual(receipt.pending_replies, [])
        self.process(self.last_update)
        self.assertEqual(self.result.replies_sent, 0)
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())

    def test_currency_change_expiry_and_historical_controls(self):
        old = self.send(data=f"w:r:{self.button.pk}:add:{self.address}")
        self.assertIn("请勿重复转账", old["text"])
        self.assertIn("重新创建订单", old["text"])
        self.assertNotIn(self.address, str(old))
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.open_input()
        self.open_input("USDT")
        receipt = self.send("100")
        record = ShopRechargeRequest.objects.get()
        self.assertEqual(record.currency, "USDT")
        self.assertIn("TRC20", receipt["text"])
        self.assertIn(record.order_number, str(self.send(data=self.key(receipt, "充值记录"))))
        with patch("django.utils.timezone.now", return_value=record.expires_at):
            expired = self.send(data=self.key(receipt, "刷新进度"))
        self.assertIn("已过期", expired["text"])
        self.assertNotIn("前上链", expired["text"])
        self.assertIn("请勿再转账", expired["text"])
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)

    def test_legacy_draft_and_disabled_profile_action_cannot_create_orders(self):
        self.open_input()
        ShopRechargeDraft.objects.update(currency="")
        reply = self.send("100")["text"]
        self.assertIn("失效", reply)
        self.assertIn("请勿重复转账", reply)
        self.open_input()
        ShopRechargeDraft.objects.update(currency="", expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIn("请勿重复转账", self.send(self.tx_id)["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertIn("请勿重复转账", self.send(f"/shop_recharge {self.tx_id}")["text"])
        profile = self.bot.buttons.create(module="profile", text="个人中心", position=2)
        guide = self.send(data=f"w:p:{profile.pk}:deposit")
        choose = self.key(guide, "USDT")
        self.send(data=choose)
        profile.submenu = {"deposit": {"text": "充值", "row": 1, "position": 2, "enabled": False}}
        profile.save(update_fields=["submenu"])
        self.assertIn("失效", self.send("2")["text"])
        self.assertIn("停用", self.send(data=choose)["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())

    def test_command_skips_recharge_entries_below_disabled_ancestors(self):
        root = self.bot.buttons.create(module="menu", text="菜单", position=2, enabled=False)
        parent = self.bot.buttons.create(module="menu", text="子菜单", parent=root)
        self.button.parent = parent
        self.button.save(update_fields=["parent"])
        self.assertIn("未启用", self.send("/shop_recharge")["text"])
        self.bot.buttons.create(module="recharge", text="另一个停用入口", parent=root, position=2)
        fallback = self.bot.buttons.create(module="recharge", text="直接充值", position=3)
        with module_snapshot(), self.assertNumQueries(2):
            self.assertEqual(recharge_entry(ShopOwner(self.bot.pk, self.bot.telegram_id, 42)), fallback)
        guide = self.send("/shop_recharge")
        self.send(data=self.key(guide, "TRX"))
        self.assertEqual(ShopRechargeDraft.objects.get().button_id, fallback.pk)

    def test_disabled_recharge_parent_expires_draft_even_with_another_valid_entry(self):
        parent = self.bot.buttons.create(module="menu", text="菜单", position=2)
        self.button.parent = parent
        self.button.save(update_fields=["parent"])
        self.bot.buttons.create(module="recharge", text="直接充值", position=3)
        guide = self.send("/shop_recharge")
        self.send(data=self.key(guide, "TRX"))
        self.assertEqual(ShopRechargeDraft.objects.get().button_id, self.button.pk)
        parent.enabled = False
        parent.save(update_fields=["enabled"])
        self.assertIn("已失效", self.send("2")["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.assertIn("已失效", self.send(data=self.key(guide, "TRX"))["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())

    def test_address_change_before_prompt_and_before_submission(self):
        guide = self.send("/shop_recharge")
        old_key = self.key(guide, "TRX")
        self.open_input()
        ShopReceivingAddress.objects.update(address=self.replacement)
        self.assertIn("地址已变更", self.send("12")["text"])
        self.assertIn("地址已变更", self.send(data=old_key)["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.open_input()
        ShopReceivingAddress.objects.update(enabled=False)
        self.assertIn("暂未开放", self.send("12")["text"])
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.assertFalse(ShopAccount.objects.exists())

    def test_expiry_cancel_keyboard_switch_and_stale_source(self):
        self.open_input()
        self.assertIn("已取消", self.send("/cancel")["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())
        for switch in ("/start", "余额明细"):
            self.open_input()
            self.send(switch)
            self.assertFalse(ShopRechargeDraft.objects.exists())
        self.open_input()
        ShopRechargeDraft.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIn("失效", self.send(self.tx_id)["text"])
        self.open_input()
        self.button.delete()
        self.assertIn("失效", self.send(self.tx_id)["text"])
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())

    def test_drafts_are_private_and_unrelated_chat_still_reaches_support(self):
        self.open_input()
        self.send(self.tx_id, user=43)
        self.assertEqual(PrivateSupportTask.objects.get().actor_chat_id, 43)
        self.transport.telegram_bot_id = 456
        self.send(self.tx_id)
        self.assertEqual(ShopRechargeDraft.objects.get().telegram_user_id, 42)
        self.transport.telegram_bot_id = 123
        ShopRechargeDraft.objects.update(expires_at=timezone.now() - timedelta(days=2))
        self.assertIn("转交客服", self.send("咨询商品")["text"])
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.assertEqual(PrivateSupportTask.objects.count(), 2)

    def test_subscription_draft_and_recharge_input_replace_each_other(self):
        monitor = self.bot.buttons.create(module="tron_monitor", position=2, text="地址监控")
        action = f"module:{monitor.pk}:tron_monitor:transfer"
        self.send(data=action)
        self.assertTrue(TronSubscriptionDraft.objects.exists())
        self.open_input()
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.send(data=action)
        self.assertFalse(ShopRechargeDraft.objects.exists())
        self.assertTrue(TronSubscriptionDraft.objects.exists())

    def test_rejection_is_final_and_pending_limit_hides_deposit_address(self):
        shop = self.bot.buttons.create(module="shop", text="商城", position=2)
        self.send(f"/shop_recharge {self.tx_id}")
        self.assertFalse(ShopRechargeRequest.objects.exists())
        account = get_shop_account(ShopOwner(self.bot.pk, 123, 42))
        record = account.recharges.create(tx_id=self.tx_id, receiving_address=self.address)
        reviewer = get_user_model().objects.create_superuser("reviewer")
        reject_recharge(record.pk, reviewed_by=reviewer)
        replay = self.send(f"/shop_recharge {self.tx_id}")
        self.assertIn("已拒绝", replay["text"])
        self.assertNotIn("待审核", replay["text"])
        for number in range(10):
            self.open_input()
            self.send(str(number + 1))
        for response in (self.send("/shop_recharge"), self.send(data=f"shop:{shop.pk}:recharges:1")):
            self.assertNotIn(self.address, str(response))
            self.assertIn("上限", response["text"])
        self.assertEqual(ShopRechargeRequest.objects.count(), 11)

    def test_wallet_callbacks_are_bounded_and_validate_arguments(self):
        self.button.pk = MAX_TELEGRAM_IDENTIFIER
        for action, args in (("receipt", (MAX_TELEGRAM_IDENTIFIER, 9999)), ("usdt", (self.address,))):
            data = wallet_key(self.button, "打开", action, *args)["callback_data"]
            self.assertLessEqual(len(data.encode()), 64)
            self.assertEqual(parse_wallet_callback(data).action, action)
        for data in ("w:p:2:ledger:0", "w:p:2:history:10000", "w:s:2:receipt:0:1", "w:b:2:back", "w:p:2:add"):
            self.assertIsNone(parse_wallet_callback(data))
