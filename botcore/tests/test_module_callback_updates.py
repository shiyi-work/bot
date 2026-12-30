import json
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from botcore.bot.transport import TelegramBotAPITransport, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.models import TelegramBot, TelegramBotButton, TelegramModuleClone, TelegramUser, TronAddress


class ModuleCallbackUpdateTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(
            name="Test bot", telegram_id=123, enabled=True, welcome_message="欢迎 {first_name}",
        )
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = 123

    def callback(self, update_id, data):
        return {
            "update_id": update_id,
            "callback_query": {
                "id": f"test-{update_id}",
                "data": data,
                "from": {"id": 42, "first_name": "测试用户", "is_bot": False},
                "message": {"message_id": 11, "chat": {"id": 42, "type": "private"}},
            },
        }

    @patch.dict("os.environ", ENABLE_PRIVATE_NOTICE_NETWORK="0")
    def test_transport_subscribes_to_callbacks_and_acknowledges_them(self):
        transport = TelegramBotAPITransport("123:synthetic-module-token")
        with patch.object(transport, "_request", side_effect=[[], True]) as request:
            self.assertEqual(transport.get_updates(5, 20), [])
            transport.answer_callback_query("synthetic-click")

        update_payload = request.call_args_list[0].args[1]
        self.assertEqual(json.loads(update_payload["allowed_updates"]), ["message", "callback_query", "business_connection", "business_message"])
        self.assertEqual(update_payload["offset"], 5)
        request.assert_called_with("answerCallbackQuery", {"callback_query_id": "synthetic-click"})

    def test_start_welcome_callback_and_monitor_command_follow_normal_update_entry(self):
        address = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
        welcome = TelegramBotButton.objects.create(bot=self.bot, text="欢迎", module="welcome")
        monitor = TelegramBotButton.objects.create(bot=self.bot, text="地址监控", module="tron_monitor", position=2)
        TronAddress.objects.create(
            address=address, label="仅后台使用的标签", status=TronAddress.Status.OK,
            balance_sun=1_500_000, usdt_balance_sun=250_000, last_checked_at=timezone.now(),
        )
        message = {
            "from": {"id": 42, "first_name": "测试用户"},
            "chat": {"id": 42, "type": "private"},
            "text": "/start",
        }
        handle_update({"update_id": 1, "message": message}, self.transport, self.bot)
        welcome_entry, monitor_entry = self.transport.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(welcome_entry["callback_data"], f"module:{welcome.pk}:welcome")
        self.assertEqual(monitor_entry["callback_data"], f"module:{monitor.pk}:tron_monitor")

        handle_update(self.callback(2, welcome_entry["callback_data"]), self.transport, self.bot)
        self.transport.answer_callback_query.assert_called_with("test-2")
        self.assertEqual(self.transport.send_message.call_args.kwargs["text"], "欢迎 测试用户")
        self.assertEqual(TelegramUser.objects.get(telegram_id=42).message_count, 1)

        handle_update(self.callback(3, monitor_entry["callback_data"]), self.transport, self.bot)
        self.assertIn("/monitor", self.transport.send_message.call_args.kwargs["text"])
        handle_update({"update_id": 4, "message": {**message, "text": f"/monitor {address}"}}, self.transport, self.bot)
        snapshot = self.transport.send_message.call_args.kwargs["text"]
        self.assertIn(address, snapshot)
        self.assertIn("TRX：1.5", snapshot)
        self.assertIn("USDT：0.25", snapshot)
        self.assertNotIn("仅后台使用的标签", snapshot)

    def test_monitor_menu_sends_seven_entries_and_retries_the_pending_reply(self):
        monitor = TelegramBotButton.objects.create(bot=self.bot, text="地址监听", module="tron_monitor")
        menu_data = f"module:{monitor.pk}:tron_monitor"
        menu_click = self.callback(1, menu_data)
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            handle_update(menu_click, self.transport, self.bot)
        first_reply = self.transport.send_message.call_args.kwargs

        self.transport.send_message.side_effect = None
        self.assertEqual(handle_update(menu_click, self.transport, self.bot).replies_sent, 1)
        self.assertEqual(self.transport.send_message.call_args.kwargs, first_reply)
        self.assertEqual(handle_update(menu_click, self.transport, self.bot).replies_sent, 0)
        self.assertEqual(self.transport.send_message.call_count, 2)
        self.assertEqual(first_reply["chat_id"], 42)

        rows = first_reply["reply_markup"]["inline_keyboard"]
        self.assertEqual([len(row) for row in rows], [2, 2, 2, 1])
        actions = (
            ("转账监听", "transfer"), ("资源监听", "resource"),
            ("gram地址监听", "gram"), ("888价格监听", "price_888"),
            ("监听阈值设置", "threshold"), ("地址管理", "addresses"),
            ("Bark 通知", "bark"),
        )
        entries = [entry for row in rows for entry in row]
        self.assertEqual(
            entries,
            [{"text": label, "callback_data": f"{menu_data}:{action}"} for label, action in actions],
        )
        input_prompts = {
            "transfer": "转账监听\n请输入要监听的 TRON 地址。",
            "resource": (
                "资源监听\n提醒范围包括能量和带宽变化、账户权限变动、TRC20 合约授权及取消授权、TRC10 代币转入和转出。\n"
                "请输入要监听的 TRON 地址。"
            ),
            "gram": "gram地址监听\n请输入要监听的地址。",
            "price_888": "💎 +888 价格监控\n查看在售号码，或按 TON 和美元设置到价提醒。",
            "threshold": "你还没有监听地址。",
            "addresses": "你还没有监听地址。",
        }
        for update_id, (entry, (label, action)) in enumerate(zip(entries, actions, strict=True), start=2):
            with self.subTest(button=label):
                self.assertLessEqual(len(entry["callback_data"].encode("utf-8")), 64)
                click = self.callback(update_id, entry["callback_data"])
                result = handle_update(click, self.transport, self.bot)
                self.assertEqual(result.replies_sent, 1)
                self.transport.answer_callback_query.assert_called_with(f"test-{update_id}")
                reply = self.transport.send_message.call_args.kwargs["text"]
                if action == "bark":
                    self.assertIn("Bark 通知", reply)
                    self.assertIn("/bark", reply)
                else:
                    self.assertEqual(reply, input_prompts[action])
                self.assertEqual(handle_update(click, self.transport, self.bot).replies_sent, 0)

    def test_long_clone_names_fit_the_limit_without_truncating_explicit_names(self):
        endpoint = f"/api/bots/{self.bot.pk}/clone/"

        def clone(**fields):
            return self.client.post(endpoint, fields, content_type="application/json")

        for length in range(125, 129):
            with self.subTest(length=length):
                self.bot.name = "甲" * length
                self.bot.save(update_fields=["name"])
                response = clone()
                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.json()["name"], "甲" * 125 + " 副本")

        explicit = "乙" * 128
        self.assertEqual(clone(name=explicit).json()["name"], explicit)
        self.assertEqual(clone(name=explicit + "丙").status_code, 400)

    def test_confirmed_clone_is_not_repeated_when_a_reply_times_out(self):
        self.bot.name = "机器人" * 42
        self.bot.save(update_fields=["name"])
        clone_button = TelegramBotButton.objects.create(bot=self.bot, text="克隆", module="clone")
        handle_update(self.callback(5, f"module:{clone_button.pk}:clone"), self.transport, self.bot)
        confirmation = self.transport.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertFalse(self.bot.clones.exists())

        confirmed = self.callback(6, confirmation["callback_data"])
        self.transport.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            handle_update(confirmed, self.transport, self.bot)
        clone = TelegramModuleClone.objects.get(source=self.bot, telegram_user_id=42).clone
        self.assertEqual(clone.name, self.bot.name[:125] + " 副本")
        self.assertFalse(clone.enabled)
        self.assertFalse(clone.token_ciphertext)

        self.transport.send_message.side_effect = None
        self.transport.answer_callback_query.side_effect = TimeoutError
        self.assertEqual(handle_update(confirmed, self.transport, self.bot).replies_sent, 1)
        self.assertEqual(handle_update(confirmed, self.transport, self.bot).replies_sent, 0)
        handle_update(self.callback(7, confirmation["callback_data"]), self.transport, self.bot)
        self.assertEqual(self.bot.clones.count(), 1)
        self.assertIn("已创建过", self.transport.send_message.call_args.kwargs["text"])
