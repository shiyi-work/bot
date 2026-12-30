"""通过 Telegram 正常更新入口验证号码行情、订阅和回执重放。"""

from datetime import timedelta
from decimal import Decimal
from itertools import count
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from botcore.bot.button_layout import build_reply_markup
from botcore.bot.price_888_menu import parse_price_888_callback
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.models import (
    ModuleSwitch,
    Price888Watch,
    PrivateSupportTask,
    TelegramBot,
    TelegramUpdateReceipt,
    TronSubscription,
    TronSubscriptionDraft,
)
from botcore.services.fragment_prices import Listing, Market, MarketUnavailable


@override_settings(ENABLE_PRICE_888_NETWORK=True)
class Price888MenuTests(TransactionTestCase):
    USER = 7654321098765

    def setUp(self):
        self.bot = TelegramBot.objects.create(name="行情测试", telegram_id=123, enabled=True, welcome_enabled=False)
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = self.bot.telegram_id
        self.ids = count(1)
        self.market = Market((
            Listing("88800000004", Decimal("4000")),
            Listing("88800000001", Decimal("4198")),
            Listing("88800000002", Decimal("4200")),
            Listing("88800000003", Decimal("4200.25")),
        ), Decimal("0.718375"), timezone.now())
        self.fetch = self.enterContext(patch("botcore.bot.price_888_quotes.get_market", side_effect=self.quote))
        self.rate = self.enterContext(patch("botcore.bot.price_888_quotes.get_rate", return_value=(self.market.usd, True)))

    def quote(self):
        self.assertFalse(connection.in_atomic_block)
        return self.market, False

    def update(self, text, *, callback=False, user=USER, chat_type="private", chat_id=None):
        number = next(self.ids)
        sender = {"id": user, "is_bot": False}
        message = {"message_id": number, "chat": {"id": chat_id or user, "type": chat_type}}
        if callback:
            return {"update_id": number, "callback_query": {
                "message": message, "from": sender, "data": text, "id": f"price-{number}",
            }}
        return {"update_id": number, "message": {**message, "from": sender, "text": text}}

    def send(self, text, **kwargs):
        self.transport.send_message.reset_mock()
        handle_update(self.update(text, **kwargs), self.transport, self.bot)
        self.transport.send_message.assert_called_once()
        return self.transport.send_message.call_args.kwargs

    def key(self, reply, label):
        rows = reply["reply_markup"]["inline_keyboard"]
        key, = [key["callback_data"] for row in rows for key in row if key["text"] == label]
        self.assertLessEqual(len(key.encode()), 64)
        return key

    def click(self, reply, label, **kwargs):
        return self.send(self.key(reply, label), callback=True, **kwargs)

    @staticmethod
    def labels(reply):
        return [[key["text"] for key in row] for row in reply["reply_markup"]["inline_keyboard"]]

    def begin(self, *, no_four=False, usd=False, start=None):
        menu = start or self.send("我的监控")
        item = self.click(menu, "✨ 无4号码" if no_four else "📋 普通号码")
        units = self.click(item, "➕ 设置阈值" if "未订阅" in item["text"] else "⚙️ 调整阈值")
        return self.click(units, "💵 美元 USD" if usd else "💎 TON")

    def test_floor_rate_and_links_use_full_rate_and_utf16_offsets(self):
        home = self.send("/888")
        choices = self.click(home, "📊 地板价")
        self.assertIn("请选择号码类型", choices["text"])
        self.fetch.assert_not_called()
        for index, label in enumerate(("📋 普通号码", "✨ 无4号码")):
            reply = self.click(choices, label)
            self.assertNotIn("price_888_request", reply)
            self.assertIn(f"{label}地板价 Top 3", reply["text"])
            self.assertIn("4198.0 TON", reply["text"])
            self.assertIn("~$3,015.74", reply["text"])
            self.assertEqual("+888 0000 0004" in reply["text"], index == 0)
            links = [entity for entity in reply["entities"] if entity["type"] == "text_link"]
            self.assertEqual([item["url"] for item in links], [
                item.url for item in self.market.listings[index:index + 3]
            ])
            for link in links:
                encoded = reply["text"].encode("utf-16-le")
                start = 2 * link["offset"]
                self.assertEqual(encoded[start:start + link["length"] * 2].decode("utf-16-le"), "查看详情")
        rate = self.click(home, "💱 汇率")
        self.assertIn("1 TON = $0.72", rate["text"])
        self.assertIn("缓存数据", rate["text"])
        self.rate.return_value = self.market.usd, False
        self.assertNotIn("缓存数据", self.click(rate, "🔄 刷新")["text"])
        self.assertFalse(Price888Watch.objects.exists())

    def test_saved_off_disables_quotes_and_preserves_watch_details(self):
        self.begin()
        self.send("4000")
        ModuleSwitch.objects.create(key="price_888", enabled=False)
        self.assertIn("已停用", self.send("💱 汇率")["text"])
        self.rate.assert_not_called()
        self.assertIn("已停用", self.send("📋 我的监控")["text"])
        ModuleSwitch.objects.filter(pk="price_888").delete()
        overview = self.send("📋 我的监控")
        self.assertIn("监控中", self.click(overview, "📋 普通号码")["text"])
        self.assertTrue(Price888Watch.objects.get().enabled)

    def test_floor_failed_delivery_freezes_quote_and_replays_without_refetch(self):
        choices = self.send("📊 地板价")
        update = self.update(self.key(choices, "📋 普通号码"), callback=True)
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            handle_update(update, self.transport, self.bot)
        first = self.transport.send_message.call_args.kwargs
        self.assertEqual(TelegramUpdateReceipt.objects.get(update_id=update["update_id"]).pending_replies, [first])
        self.transport.send_message.side_effect = None
        self.assertEqual(handle_update(update, self.transport, self.bot).replies_sent, 1)
        self.assertEqual(self.transport.send_message.call_args.kwargs, first)
        self.assertEqual(handle_update(update, self.transport, self.bot).replies_sent, 0)
        self.fetch.assert_called_once()

    def test_partial_empty_unavailable_disabled_and_keyword_routes(self):
        choices = self.send("地板价")
        self.market = Market(self.market.listings[:1], None, timezone.now())
        reply = self.click(choices, "📋 普通号码")
        self.assertIn("Top 1", reply["text"])
        self.assertIn("美元汇率暂不可用", reply["text"])
        self.assertNotIn("$", reply["text"])
        self.assertIn("暂无在售", self.click(choices, "✨ 无4号码")["text"])
        self.rate.side_effect = self.fetch.side_effect = MarketUnavailable
        self.assertIn("暂时不可用", self.send("汇率")["text"])
        self.assertIn("暂时不可用", self.click(reply, "🔄 刷新")["text"])
        ModuleSwitch.objects.create(key="price_888", enabled=False)
        self.assertIn("已停用", self.send("💱 汇率")["text"])
        self.assertIn("已停用", self.click(choices, "✨ 无4号码")["text"])
        self.assertEqual(self.rate.call_count, 1)
        self.assertEqual(self.fetch.call_count, 3)
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_four_independent_thresholds_and_input_replay(self):
        for no_four, usd, amount in ((False, False, "4000"), (False, True, "3100.05"),
                                     (True, False, "4500.1"), (True, True, "3200.00")):
            prompt = self.begin(no_four=no_four, usd=usd)
            self.assertIn("请输入 USD" if usd else "请输入 TON", prompt["text"])
            update = self.update(amount)
            self.transport.send_message.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                handle_update(update, self.transport, self.bot)
            watch = Price888Watch.objects.get(no_four=no_four, currency="USD" if usd else "TON")
            self.assertEqual(watch.threshold, Decimal(amount))
            self.assertEqual(watch.user.telegram_id, self.USER)
            self.assertFalse(TronSubscriptionDraft.objects.exists())
            self.transport.send_message.side_effect = None
            handle_update(update, self.transport, self.bot)
            self.assertEqual(Price888Watch.objects.get(pk=watch.pk).revision, watch.revision)
        self.assertEqual(Price888Watch.objects.count(), 4)
        self.assertEqual(self.send("📋 我的监控")["text"].count("监控中"), 4)
        self.assertFalse(TronSubscription.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())
        self.fetch.assert_not_called()

    def test_amount_validation_expiry_cancel_and_forwarded_text(self):
        self.begin()
        for value in ("0", "-1", "4e3", "NaN", "3.001", "1000000000000", "1,000", "💎"):
            self.assertIn("正数", self.send(value)["text"])
        shared = self.update("4000")
        shared["message"]["forward_origin"] = {"type": "hidden_user", "sender_user_name": "转发"}
        handle_update(shared, self.transport, self.bot)
        self.assertFalse(Price888Watch.objects.exists())
        self.assertTrue(TronSubscriptionDraft.objects.exists())
        self.assertIn("已取消", self.send("/cancel")["text"])
        self.begin()
        handle_update(self.update("/start"), self.transport, self.bot)
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.begin()
        TronSubscriptionDraft.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIn("已失效", self.send("4000")["text"])
        self.assertFalse(Price888Watch.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.exists())

    def test_pause_resume_change_delete_and_stale_controls(self):
        self.begin()
        detail = self.send("4000")
        initial = Price888Watch.objects.get()
        Price888Watch.objects.update(triggered=True, lease_id=uuid4())
        self.begin()
        detail = self.send("4000.00")
        self.assertTrue(Price888Watch.objects.get().triggered)
        resume = self.key(detail, "暂停 TON").replace(":pause:", ":resume:")
        self.assertIn("已变更", self.send(resume, callback=True)["text"])
        self.assertTrue(Price888Watch.objects.get().triggered)
        paused = self.click(detail, "暂停 TON")
        watch = Price888Watch.objects.get()
        self.assertFalse(watch.enabled)
        self.assertIsNone(watch.lease_id)
        resumed = self.click(paused, "恢复 TON")
        self.assertTrue(Price888Watch.objects.get().enabled)
        self.assertIn("已变更", self.click(detail, "暂停 TON")["text"])
        self.assertNotEqual(initial.revision, Price888Watch.objects.get().revision)
        self.begin()
        changed = self.send("3500.55")
        self.assertEqual(Price888Watch.objects.get().threshold, Decimal("3500.55"))
        self.assertIn("已变更", self.click(resumed, "删除 TON")["text"])
        prompt = self.click(changed, "删除 TON")
        self.click(prompt, "取消")
        self.assertIn("已变更", self.click(prompt, "确认删除")["text"])
        self.assertTrue(Price888Watch.objects.exists())
        prompt = self.click(changed, "删除 TON")
        self.assertIn("已删除", self.click(prompt, "确认删除")["text"])
        self.assertFalse(Price888Watch.objects.exists())

    def test_cancel_buttons_only_dismiss_their_own_prompt(self):
        previous = self.begin()
        detail = self.send("4000")
        deletion = self.click(detail, "删除 TON")
        current = self.begin(no_four=True, usd=True)
        for old in (previous, deletion):
            self.assertIn("已变更", self.click(old, "取消")["text"])
            self.assertEqual(TronSubscriptionDraft.objects.get().metric, "1USD")
        self.assertIn("无4号码监控", self.click(current, "取消")["text"])
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.assertEqual(Price888Watch.objects.get().currency, "TON")

    def test_old_controls_preserve_new_input_and_inactive_bot_cannot_save(self):
        self.begin()
        old = self.send("4000")
        self.begin()
        self.send("3900")
        self.begin(usd=True)
        for label in ("暂停 TON", "删除 TON"):
            self.assertIn("已变更", self.click(old, label)["text"])
            self.assertEqual(TronSubscriptionDraft.objects.get().metric, "0USD")
        self.assertIn("请选择号码类型", self.send("地板价")["text"])
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.begin(usd=True)
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        self.assertIn("失效", self.send("3100")["text"])
        self.assertFalse(Price888Watch.objects.filter(currency="USD").exists())
        self.assertFalse(TronSubscriptionDraft.objects.exists())

    def test_private_user_bot_identity_and_confirmation_isolation(self):
        self.begin()
        detail = self.send("4100")
        confirm = self.click(detail, "删除 TON")
        self.assertIn("已变更", self.click(confirm, "确认删除", user=1234)["text"])
        self.assertNotIn("4,100", self.send("我的监控", user=1234)["text"])
        for chat, chat_id in (("group", -123), ("private", 1234)):
            data = self.key(confirm, "确认删除")
            result = handle_update(self.update(data, callback=True, chat_id=chat_id, chat_type=chat), self.transport, self.bot)
            self.assertEqual(result.replies_sent, 0)
        self.assertIn("私聊", self.send("/888", chat_id=-1, chat_type="group")["text"])
        self.transport.telegram_bot_id = 999
        self.assertIn("身份", self.click(detail, "暂停 TON")["text"])
        self.bot = TelegramBot.objects.create(name="另一机器人", enabled=True, telegram_id=999, welcome_enabled=False)
        self.assertIn("已变更", self.click(detail, "暂停 TON")["text"])
        self.assertTrue(Price888Watch.objects.get().enabled)

    def test_button_path_copy_reconfiguration_submenu_switch_and_expired_input(self):
        button = self.bot.buttons.create(module="tron_monitor", text="监听")
        source = f"module:{button.pk}:tron_monitor:price_888"
        home = self.send(source, callback=True)
        self.begin(start=self.click(home, "📋 我的监控"))
        button.submenu = {"price_888": {"enabled": False, "text": "号码", "row": 2, "position": 2}}
        button.save()
        self.assertIn("停用", self.send("4000")["text"])
        self.assertIn("停用", self.click(home, "💱 汇率")["text"])
        parent = self.bot.buttons.create(module="menu", text="父级", row=2)
        shortcut = self.bot.buttons.create(
            module="tron_price_888", text="行情", parent=parent, callback_text="自定义\n{content}",
        )
        home = self.send(f"child:{parent.pk}:{shortcut.pk}:tron_price_888", callback=True)
        self.assertTrue(home["text"].startswith("自定义\n"))
        self.begin(start=self.click(home, "📋 我的监控"))
        parent.enabled = False
        parent.save()
        self.assertIn("失效", self.send("4000")["text"])
        self.assertIn("失效", self.click(home, "📊 地板价")["text"])
        self.assertFalse(Price888Watch.objects.exists())
        self.rate.assert_not_called()

    def test_custom_keyboard_label_has_priority_and_direct_shortcut_clears_other_draft(self):
        self.bot.buttons.create(module="tron_transfer", text="汇率", placement="keyboard")
        self.bot.buttons.create(module="tron_price_888", text="号码监控", placement="keyboard", position=2)
        self.assertIn("TRON 地址", self.send("汇率")["text"])
        home = self.send("号码监控")
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.begin(start=self.click(home, "📋 我的监控"))
        self.assertIn("TRON 地址", self.send("汇率")["text"])
        self.assertEqual(TronSubscriptionDraft.objects.get().action, "transfer")
        self.rate.assert_not_called()

    def test_callbacks_fit_telegram_limit_and_reject_malformed_operations(self):
        long_data = f"p8:m{MAX_TELEGRAM_IDENTIFIER}:resume:{uuid4().hex}"
        self.assertLessEqual(len(long_data.encode()), 64)
        self.assertIsNotNone(parse_price_888_callback(long_data))
        for invalid in (
            "p8:0:edit0TRX", "p8:0:pause", "p8:m0:home", "p8:x2:top0", "p8:0:view3",
            "p8:f1:mine", "p8:w1:rate", "p8:r2:edit1USD", "p8:s3:back", "p8:0:back",
            f"p8:s{MAX_TELEGRAM_IDENTIFIER + 1}:top1",
        ):
            self.assertIsNone(parse_price_888_callback(invalid))

    def test_monitor_third_level_layout_back_and_disabled_old_quotes(self):
        button = self.bot.buttons.create(module="tron_monitor", text="监听", submenu={
            "price_888": {"text": "号码行情", "row": 2, "position": 2, "enabled": True},
            "price_888.mine": {"text": "提醒列表", "row": 1, "position": 1, "enabled": True},
            "price_888.floor": {"text": "最低售价", "row": 2, "position": 1, "enabled": True},
            "price_888.rate": {"text": "兑换价", "row": 1, "position": 2, "enabled": False},
        })
        monitor = self.send(f"module:{button.pk}:tron_monitor", callback=True)
        home = self.click(monitor, "号码行情")
        self.assertIn("请选择下方功能", home["text"])
        self.assertEqual(self.labels(home), [["提醒列表"], ["最低售价"], ["↩️ 返回上级"]])
        self.assertEqual(self.labels(self.click(home, "↩️ 返回上级")), self.labels(monitor))
        self.assertIn("停用", self.send(f"p8:m{button.pk}:rate", callback=True)["text"])
        self.rate.assert_not_called()
        choices = self.click(home, "最低售价")
        quote = self.click(choices, "✨ 无4号码")
        self.assertIn("无4号码地板价", quote["text"])
        self.assertEqual(self.labels(quote)[0], ["🔄 刷新", "提醒列表"])
        mine = self.click(quote, "提醒列表")
        self.assertEqual(self.labels(self.click(mine, "🔙 返回")), self.labels(home))
        button.submenu["price_888.floor"]["enabled"] = False
        button.save()
        for before, label in ((home, "最低售价"), (choices, "📋 普通号码"), (quote, "🔄 刷新")):
            self.assertIn("停用", self.click(before, label)["text"])
        self.fetch.assert_called_once()
        self.assertIn("📊 地板价", self.labels(self.send("/888"))[0])

    def test_disabling_mine_blocks_legacy_controls_and_pending_inputs_on_either_menu(self):
        for row, module in enumerate(("tron_monitor", "tron_price_888"), 1):
            with self.subTest(module=module):
                button = self.bot.buttons.create(module=module, text=module, row=row)
                nested = module == "tron_monitor"
                prefix = "price_888." if nested else ""
                home = self.send(f"module:{button.pk}:{module}" + (":price_888" if nested else ""), callback=True)
                overview = self.click(home, "📋 我的监控")
                self.begin(start=overview)
                button.submenu = {prefix + "mine": {"enabled": False, "text": "提醒", "row": 2, "position": 1}}
                button.save()
                self.assertIn("停用", self.click(overview, "📋 普通号码")["text"])
                self.assertIn("停用", self.send("3999")["text"])
                self.assertFalse(TronSubscriptionDraft.objects.exists())
                self.assertFalse(Price888Watch.objects.exists())
                rate = self.click(home, "💱 汇率")
                self.assertEqual(self.labels(rate)[0], ["🔄 刷新"])
                self.assertEqual(self.labels(self.click(rate, "🔙 返回"))[0], ["📊 地板价", "💱 汇率"])

    def test_standalone_entries_keep_scope_copy_keyboard_and_parent_validation(self):
        parent = self.bot.buttons.create(module="menu", text="常用")
        floor = self.bot.buttons.create(module="price_888_floor", text="最便宜", parent=parent, callback_text="查询 {content}")
        rate = self.bot.buttons.create(module="price_888_rate", text="换算", row=2, callback_text="💵 参考\n{content}")
        mine = self.bot.buttons.create(module="price_888_mine", placement="keyboard", text="到价提醒")
        self.assertIsNone(build_reply_markup(self.bot, private_chat=False, parent_id=parent.pk))
        self.assertEqual(len(build_reply_markup(self.bot, private_chat=False)["inline_keyboard"]), 1)
        submenu = self.send(f"module:{parent.pk}:menu", callback=True)
        choices = self.click(submenu, floor.text)
        self.assertTrue(choices["text"].startswith("查询 请选择号码类型"))
        quote = self.click(choices, "📋 普通号码")
        self.assertIn("普通号码地板价", quote["text"])
        self.assertEqual(self.labels(quote)[0], ["🔄 刷新"])
        parent.enabled = False
        parent.save()
        self.assertIn("失效", self.click(quote, "🔄 刷新")["text"])
        result = self.send(f"module:{rate.pk}:price_888_rate", callback=True)
        self.assertTrue(result["text"].startswith("💵 参考\n💱 TON / USD"))
        self.assertEqual(result["entities"][0]["offset"], 6)
        self.assertEqual(self.labels(result), [["🔄 刷新"]])
        self.assertIn("TON / USD", self.click(result, "🔄 刷新")["text"])
        self.bot.buttons.create(module="tron_transfer", placement="keyboard", text="添加地址", row=2)
        self.send("添加地址")
        personal = self.send(mine.text)
        self.assertIn("我的监控", personal["text"])
        self.assertFalse(TronSubscriptionDraft.objects.exists())
        self.begin(no_four=True, usd=True, start=personal)
        draft = TronSubscriptionDraft.objects.get()
        self.assertEqual((draft.button_id, draft.button_module), (mine.pk, mine.module))
        detail = self.send("3123.45")
        self.assertTrue(Price888Watch.objects.filter(no_four=True, currency="USD").exists())
        self.begin(start=self.send(mine.text))
        mine.module = "price_888_rate"
        mine.save()
        self.assertIn("失效", self.click(detail, "暂停 USD")["text"])
        self.assertIn("失效", self.send("4400")["text"])
        self.assertTrue(Price888Watch.objects.get().enabled)
