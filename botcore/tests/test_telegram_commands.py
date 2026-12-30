"""使用假传输检查命令目标、参数和回执。"""

from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from botcore.bot.polling import BotPolling
from botcore.bot.transport import TelegramTransport
from botcore.bot.updates import handle_update
from botcore.commerce.recharges import ShopReceivingAddress, ShopRechargeRequest
from botcore.models import TelegramBot, TelegramGroupMember, TronAddress
from botcore.tests.recharge_worker import simulate_recharge_worker


def message(update_id, text, *, group=False):
    return {"update_id": update_id, "message": {
        "from": {"id": 42, "first_name": "小明"}, "text": text,
        "chat": {"id": -7, "type": "supergroup"} if group else {"id": 42, "type": "private"},
    }}


class TelegramCommandTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(
            name="命令测试", username="demo_bot", telegram_id=123, enabled=True, welcome_message="欢迎 {first_name}",
        )
        self.transport = Mock(spec=TelegramTransport)
        self.transport.telegram_bot_id = self.bot.telegram_id

    def process(self, update):
        return handle_update(update, self.transport, self.bot)

    @patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
    def test_once_uses_saved_username_and_only_logs_matched_commands(self):
        emit = Mock()
        with patch("botcore.bot.polling.TelegramBotAPITransport") as factory:
            transport = factory.return_value
            transport.get_updates.return_value = [
                message(1, "/id@other_bot", group=True),
                message(2, "/ChAtID@DEMO_BOT", group=True),
                message(3, "/start referral@other_bot"),
                message(4, "/start@demo_bot referral"),
                message(5, "/cancel@other_bot"),
                message(6, "/cancel@demo_bot"),
            ]
            BotPolling(emit=emit).poll_once(self.bot, "123:synthetic", timeout=0)

        transport.get_me.assert_not_called()
        self.assertEqual(
            [sent.kwargs["text"] for sent in transport.send_message.call_args_list],
            ["群组 ID: -7", "欢迎 小明", "欢迎 小明"],
        )
        self.assertEqual(TelegramGroupMember.objects.get(bot=self.bot).message_count, 2)
        self.assertEqual([event.kwargs["command"] for event in emit.call_args_list], [
            None, "/chatid", "/start", "/start", None, "/cancel",
        ])
        self.assertNotIn("命令 /cancel", emit.call_args_list[4].args[2])
        self.assertNotIn("other_bot", repr(emit.call_args_list))
        self.assertNotIn("referral", repr(emit.call_args_list))

    def test_other_bot_command_does_not_consume_first_welcome_or_match_a_keyboard(self):
        self.bot.buttons.create(text="联系@Demo", url="https://example.test/", placement="keyboard")
        ignored = message(1, "/start@other_bot")
        self.assertEqual(self.process(ignored).replies_sent, 0)
        self.assertEqual(self.process(ignored).replies_sent, 0)
        self.assertEqual(self.process(message(2, "你好")).replies_sent, 1)
        self.assertEqual(self.transport.send_message.call_args.kwargs["text"], "欢迎 小明")
        self.assertEqual(self.process(message(3, "联系@demo")).replies_sent, 0)
        self.assertEqual(self.process(message(4, "联系@Demo")).replies_sent, 1)
        self.assertEqual(self.transport.send_message.call_args.kwargs["text"], "https://example.test/")

    def test_monitor_and_recharge_preserve_arguments_and_skip_other_targets(self):
        self.enterContext(simulate_recharge_worker())
        address = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
        tx_id = "aB" * 32
        self.bot.buttons.create(text="监听", module="tron_monitor")
        self.bot.buttons.create(text="商城", module="shop", position=2)
        TronAddress.objects.create(address=address, status=TronAddress.Status.OK, last_checked_at=timezone.now())
        ShopReceivingAddress.objects.create(bot=self.bot, telegram_bot_id=123, address=address)

        self.assertEqual(self.process(message(1, f"/monitor@other_bot {address}")).replies_sent, 0)
        self.assertEqual(self.process(message(2, f"/shop_recharge@other_bot {tx_id}")).replies_sent, 0)
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.process(message(3, f"/monitor@demo_bot {address}"))
        self.assertIn(address, self.transport.send_message.call_args.kwargs["text"])
        submitted = message(4, f"/shop_recharge@demo_bot {tx_id}")
        self.assertEqual(self.process(submitted).replies_sent, 1)
        self.assertEqual(self.process(submitted).replies_sent, 0)
        self.assertFalse(ShopRechargeRequest.objects.exists())
        self.assertIn("无需提交交易哈希", self.transport.send_message.call_args.kwargs["text"])
