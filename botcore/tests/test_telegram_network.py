"""使用隔离的数据库与假传输验证网络热切换及轮询健康状态。"""

from io import BytesIO, StringIO
from threading import Event
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase

from botcore.bot.polling import BotPoller, BotPolling
from botcore.bot.transport import TelegramBotAPITransport, TelegramBotIdentity, TelegramNetworkDisabled
from botcore.bot.updates import handle_update
from botcore.crypto import encrypt_text
from botcore.models import ModuleSwitch, TelegramBot, TelegramUpdateReceipt, TelegramUser


def _message():
    return {"update_id": 9, "message": {
        "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "/id",
    }}


class TelegramNetworkTests(TestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(
            name="网络测试", telegram_id=17, enabled=True, token_ciphertext=encrypt_text("17:offline"),
        )
        self.switch = ModuleSwitch.objects.create(key="telegram", enabled=False)
        self.transport = TelegramBotAPITransport("17:offline")
        self.open = self.enterContext(patch("botcore.bot.transport.urllib.request.urlopen"))

    def set_network(self, enabled):
        self.switch.enabled = enabled
        self.switch.version += 1
        self.switch.save()

    @patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
    def test_explicit_off_prevents_the_next_request_on_existing_transport(self):
        for invoke in (
            self.transport.get_me,
            lambda: self.transport.get_updates(None, 0),
            lambda: self.transport.send_message(42, "提醒"),
            lambda: self.transport.copy_message(42, 43, 44),
            lambda: self.transport.edit_message_text(42, 45, "编辑"),
            lambda: self.transport.answer_callback_query("offline"),
        ):
            with self.subTest(invoke=invoke), self.assertRaises(TelegramNetworkDisabled):
                invoke()
        self.open.assert_not_called()
        with self.assertRaisesMessage(CommandError, "模块管理"):
            call_command("run_bot", "--once", stdout=StringIO())

    @patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="0")
    def test_once_and_business_subscription_follow_new_switches_without_restart(self):
        self.set_network(True)
        source = ModuleSwitch.objects.create(key="private_notices", enabled=False)
        self.open.return_value = BytesIO(b'{"ok":true,"result":[]}')
        with patch("botcore.bot.polling.pulse") as pulse:
            call_command("run_bot", "--once", "--bot-id", str(self.bot.pk), stdout=StringIO())
        pulse.assert_not_called()
        self.assertNotIn(b"business_message", self.open.call_args.kwargs["data"])
        self.assertIn(b"business_connection", self.open.call_args.kwargs["data"])
        source.enabled = True
        source.version += 1
        source.save()
        self.open.return_value = BytesIO(b'{"ok":true,"result":[]}')
        self.transport.get_updates(None, 0)
        self.assertIn(b"business_message", self.open.call_args.kwargs["data"])
        self.set_network(False)
        with self.assertRaises(TelegramNetworkDisabled):
            self.transport.get_updates(None, 0)
        self.assertEqual(self.open.call_count, 2)

    def test_disabled_before_reply_preserves_receipt_for_one_successful_replay(self):
        self.set_network(True)
        with patch.object(self.transport, "send_message", side_effect=TelegramNetworkDisabled), self.assertRaises(TelegramNetworkDisabled):
            handle_update(_message(), self.transport, bot=self.bot)
        self.open.assert_not_called()
        self.assertTrue(TelegramUpdateReceipt.objects.get().pending_replies)
        self.set_network(True)
        self.open.return_value = BytesIO(b'{"ok":true,"result":{}}')
        self.assertEqual(handle_update(_message(), self.transport, bot=self.bot).replies_sent, 1)
        self.assertEqual(handle_update(_message(), self.transport, bot=self.bot).replies_sent, 0)
        self.assertEqual(TelegramUser.objects.get().message_count, 1)
        self.open.assert_called_once()


class PollingNetworkTests(TransactionTestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(
            name="轮询", enabled=True, telegram_id=17, token_ciphertext=encrypt_text("17:offline"),
        )
        self.polling = BotPolling(emit=Mock())
        self.switch = ModuleSwitch.objects.create(key="telegram", enabled=True)

    def test_network_disabled_during_poll_stops_before_processing_or_acknowledging(self):
        poller = BotPoller(self.bot, "17:offline")

        def pause(**kwargs):
            ModuleSwitch.objects.filter(pk=self.switch.pk).update(enabled=False, version=2)
            return [_message()]

        with (
            patch("botcore.bot.polling.TelegramBotAPITransport") as transport,
            patch.object(self.polling, "_handle_update") as handle,
            patch.object(poller.stop_event, "wait", side_effect=AssertionError("不能重试")),
        ):
            transport.return_value.get_me.return_value = TelegramBotIdentity(17, "测试", None)
            transport.return_value.get_updates.side_effect = pause
            self.polling._poll_forever(poller, timeout=1)
        handle.assert_not_called()
        transport.return_value.get_updates.assert_called_once_with(offset=None, timeout=0)
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_heartbeat_requires_a_recent_success_from_each_poller(self):
        active = BotPoller(self.bot, "17:offline")
        active.thread = Mock()
        active.thread.is_alive.return_value = True
        other = BotPoller(self.bot, "18:offline")
        other.thread = active.thread
        with patch("botcore.bot.polling.pulse") as heartbeat, patch("botcore.bot.polling.time.monotonic", return_value=200):
            self.polling._report_health({1: active}, False)
            heartbeat.assert_called_with("run_bot", state="waiting", reason="starting")
            active.last_poll = 199
            self.polling._report_health({1: active}, False)
            heartbeat.assert_called_with("run_bot", generation=None)
            other.failed = True
            self.polling._report_health({1: active, 2: other}, False)
            heartbeat.assert_called_with("run_bot", state="waiting", reason="partial")
            active.last_poll = 100
            self.polling._report_health({1: active}, False)
            heartbeat.assert_called_with("run_bot", state="error", reason="poll_failed")
            self.polling._report_health({}, None)
            heartbeat.assert_called_with("run_bot", state="error", reason="database")

    def test_quick_off_on_requires_a_fresh_poll_instead_of_reusing_the_old_heartbeat(self):
        poller = BotPoller(self.bot, "17:offline")
        poller.thread = Mock()
        poller.thread.is_alive.return_value = True
        pollers = {self.bot.pk: poller}
        self.polling._reconcile_pollers(pollers, None, 1)
        self.assertFalse(poller.stop_event.is_set())
        ModuleSwitch.objects.filter(pk="telegram").update(enabled=False, version=2)
        ModuleSwitch.objects.filter(pk="telegram").update(enabled=True, version=3)
        self.polling._reconcile_pollers(pollers, None, 1)
        self.assertTrue(poller.stop_event.is_set())
        with patch("botcore.bot.polling.pulse") as heartbeat:
            self.polling._report_health(pollers, False)
            heartbeat.assert_called_once_with("run_bot", state="waiting", reason="starting")

    def test_idle_supervisor_reports_waiting_and_then_stopped(self):
        self.bot.enabled = False
        self.bot.save(update_fields=["enabled"])
        stop = Event()
        with patch("botcore.bot.polling.pulse") as heartbeat, patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            self.polling.supervise(None, 1, stop)
        heartbeat.assert_any_call("run_bot", state="waiting", reason="no_bots")
        heartbeat.assert_called_with("run_bot", state="stopped")
