import signal
import threading
import traceback
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from botcore.bot.polling import BotPoller
from botcore.bot.transport import TelegramBotIdentity
from botcore.bot.updates import UpdateResult
from botcore.crypto import encrypt_text
from botcore.management.commands.run_bot import Command
from botcore.models import TelegramBot, TelegramBotButton, TelegramBotUser


POLL_SYNC_TIMEOUT_SECONDS = 30


class FailClosedCommandTests(TestCase):
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "0"}, clear=False)
    @patch("botcore.management.commands.run_bot.network_enabled", new=lambda key: False)
    def test_run_bot_rejects_unavailable_network(self, transport_class):
        TelegramBot.objects.create(
            name="Configured",
            token_ciphertext=encrypt_text("1:fake-stored-token-for-tests"),
            enabled=True,
        )

        for arguments in ((), ("--once",), ("--bot-id", "1"), ("--local-launcher",)):
            with self.subTest(arguments=arguments):
                with self.assertRaisesMessage(CommandError, "机器人轮询不可用"):
                    call_command("run_bot", *arguments, stdout=StringIO())

        transport_class.assert_not_called()

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_local_launcher_rejects_once_and_explicit_bot_ids(self, transport_class):
        for arguments in (("--once",), ("--bot-id", "1")):
            with self.subTest(arguments=arguments):
                with self.assertRaisesMessage(CommandError, "本地启动器只支持常驻轮询"):
                    call_command("run_bot", "--local-launcher", *arguments, stdout=StringIO())

        transport_class.assert_not_called()

    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_cli_uses_process_lock_only_for_local_launcher(self):
        command = Command(stdout=StringIO(), stderr=StringIO())
        with patch.object(command.polling, "supervise") as supervise, patch(
            "botcore.management.commands.run_bot.local_database_process_lock",
        ) as lock:
            call_command(command, "--local-launcher")
            self.assertIsNone(supervise.call_args.args[0])
            self.assertTrue(supervise.call_args.kwargs["local_launcher"])
            lock.assert_called_once()
            self.assertEqual(lock.call_args.args[0], "polling")

            lock.reset_mock()
            with patch("botcore.management.commands.run_bot.signal.signal", wraps=signal.signal) as set_signal:
                call_command(command, "--bot-id", "7")
            self.assertEqual([item.args[0] for item in set_signal.call_args_list], [signal.SIGTERM, signal.SIGTERM])
            self.assertEqual(supervise.call_args.args[0], [7])
            self.assertFalse(supervise.call_args.kwargs["local_launcher"])
            lock.assert_not_called()

    @patch.dict("os.environ", {"ENABLE_TRON_NETWORK": "0"}, clear=False)
    @patch("botcore.management.commands.monitor_tron.network_enabled_strict", new=lambda key: False)
    def test_monitor_tron_rejects_unavailable_network(self):
        with self.assertRaisesMessage(CommandError, "模块已关闭"):
            call_command("monitor_tron", "--once", stdout=StringIO())

    @patch.dict("os.environ", {"ENABLE_TRON_NETWORK": "0"}, clear=False)
    @patch("botcore.management.commands.scan_tron_blocks.network_enabled_strict", new=lambda key: False)
    def test_scan_tron_blocks_rejects_unavailable_network(self):
        with self.assertRaisesMessage(CommandError, "模块已关闭"):
            call_command("scan_tron_blocks", "--once", stdout=StringIO())

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {
        "ENABLE_TELEGRAM_NETWORK": "1",
        "MAIN_BOT_TOKEN": "test-main-token",
        "SUPPORT_BOT_TOKEN": "test-support-token",
        "UNREADABLE_BOT_TOKEN": "test-unused-fallback-token",
    }, clear=False)
    def test_run_bot_once_polls_each_enabled_configured_bot(self, transport_class):
        TelegramBot.objects.create(name="Main", token_env_var="MAIN_BOT_TOKEN", enabled=True)
        stored_token = "1:fake-stored-support-token-for-tests"
        TelegramBot.objects.create(
            name="Support",
            token_env_var="SUPPORT_BOT_TOKEN",
            token_ciphertext=encrypt_text(stored_token),
            enabled=True,
        )
        TelegramBot.objects.create(
            name="Unreadable",
            token_env_var="UNREADABLE_BOT_TOKEN",
            token_ciphertext="fernet:unreadable",
            enabled=True,
        )
        transport_class.return_value.get_updates.return_value = []

        stdout, stderr = StringIO(), StringIO()
        call_command("run_bot", "--once", stdout=stdout, stderr=stderr, no_color=True)

        self.assertEqual(transport_class.call_args_list, [call("test-main-token"), call(stored_token)])
        self.assertEqual(transport_class.return_value.get_updates.call_count, 2)
        self.assertIn("信息 [Telegram] 开始单次轮询。 机器人数量=2", stdout.getvalue())
        self.assertNotIn("空轮询完成。", stdout.getvalue())
        self.assertIn("警告 [Telegram] 没有可用令牌，已跳过。", stderr.getvalue())

        stdout = StringIO()
        call_command("run_bot", "--once", "--verbosity", "2", stdout=stdout, stderr=StringIO())
        self.assertEqual(stdout.getvalue().count("空轮询完成。"), 2)
        self.assertRegex(stdout.getvalue(), r"调试 \[Telegram\] 空轮询完成。 机器人编号=\d+ 更新数=0 耗时=\d+ 毫秒")

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_run_bot_once_hides_token_in_transport_errors(self, transport_class):
        stored_token = "1:fake-error-token-for-local-tests"
        TelegramBot.objects.create(
            name="Configured", token_ciphertext=encrypt_text(stored_token), enabled=True,
        )
        transport_class.return_value.get_updates.side_effect = RuntimeError(f"Failed URL: /bot{stored_token}/")

        with self.assertRaisesMessage(CommandError, "Telegram 单次轮询失败。") as raised:
            call_command("run_bot", "--once", stdout=StringIO())

        self.assertNotIn(stored_token, "".join(traceback.format_exception(raised.exception)))

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_run_bot_once_logs_processed_messages_and_replies_at_default_verbosity(self, transport_class):
        token = "fake-token-for-runtime-log-test"
        bot = TelegramBot.objects.create(
            name="private-bot-name", token_ciphertext=encrypt_text(token), enabled=True,
        )
        button = TelegramBotButton.objects.create(bot=bot, text="地址监听", module="tron_monitor")
        callback_data = f"module:{button.pk}:tron_monitor:transfer"
        preset = bot.button_presets.create(text="测试入口")
        entry = bot.buttons.create(
            preset=preset, module="preset", text=preset.text, callback_text="测试入口详情",
            url="https://example.org/help", position=2,
        )
        preset_data = f"module:{entry.pk}:preset"
        sender = {"id": 9007199254740993, "first_name": "示例\n用户", "last_name": "测试", "username": "sample_user"}
        private_chat = {"id": sender["id"], "type": "private"}
        chat = {"id": -353533506, "type": "supergroup", "title": "private-chat-title"}
        transport_class.return_value.get_updates.return_value = [
            {"message": {"from": sender, "chat": private_chat, "text": "/START@private-bot-username"}},
            {"message": {"from": sender, "chat": chat, "text": "/private-message-text"}},
            {"message": {"from": sender, "chat": chat, "photo": [{"file_id": "private-photo"}], "caption": "private-caption"}},
            {"update_id": 13, "callback_query": {
                "id": "private-callback-id", "from": sender, "data": callback_data,
                "message": {"chat": private_chat},
            }},
            {"update_id": 14, "callback_query": {
                "id": "preset-callback-id", "from": sender, "data": preset_data, "message": {"chat": chat},
            }},
            {"message": {"chat": chat}},
        ]

        stdout, stderr = StringIO(), StringIO()
        call_command("run_bot", "--once", stdout=stdout, stderr=stderr)

        logs = stdout.getvalue()
        self.assertRegex(
            logs, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} 信息 \[Telegram\] 私聊｜发送者 .+"
            rf"机器人编号={bot.pk} 命令=/start 回复数=1 耗时=\d+ 毫秒",
        )
        self.assertIn(f"机器人编号={bot.pk} 命令=无 回复数=0", logs)
        events = [line for line in logs.splitlines() if "｜发送者 " in line]
        self.assertEqual(len(events), 5)
        self.assertRegex(
            events[0], r"私聊｜发送者 「示例 用户 测试」（@sample_user，用户 ID 9007199254740993）"
            r"｜命令 /start（开始会话）｜已发送 1 条欢迎消息｜耗时 \d+ 毫秒。",
        )
        self.assertIn("超级群组｜发送者 「示例 用户 测试」", events[1])
        self.assertIn("｜文字消息｜本次未发送回复", events[1])
        self.assertIn("｜图片消息｜本次未发送回复", events[2])
        self.assertIn("｜点击「转账监听」按钮｜已发送 1 条回复", events[3])
        self.assertIn("｜点击「自定义预设」按钮｜已发送 1 条回复", events[4])
        self.assertEqual(transport_class.return_value.send_message.call_count, 3)
        for private_value in (
            token, bot.name, "private-bot-username", "private-message-text",
            str(chat["id"]), chat["title"], "private-photo", "private-caption",
            "private-callback-id", callback_data, "preset-callback-id", preset_data, entry.text, entry.callback_text, entry.url,
        ):
            self.assertNotIn(private_value, logs + stderr.getvalue())
        self.assertNotIn("调试 [Telegram]", logs)

    @patch("botcore.bot.polling.handle_update")
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_run_bot_once_debug_logs_polling_progress_without_private_data(
        self, transport_class, handle_update,
    ):
        token = "fake-token-for-debug-log-test"
        bot_name = "private-bot-display-name"
        message_text = "private-chat-message"
        update = {"update_id": 42, "message": {"text": message_text}}
        bot = TelegramBot.objects.create(
            name=bot_name, token_ciphertext=encrypt_text(token), enabled=True,
        )
        transport = transport_class.return_value
        transport.get_updates.return_value = [update]
        handle_update.return_value = UpdateResult(replies_sent=1)

        stdout, stderr = StringIO(), StringIO()
        call_command("run_bot", "--once", "--verbosity", "2", stdout=stdout, stderr=stderr)

        debug_output = stdout.getvalue()
        for phrase in (
            "调试 [Telegram] 开始请求 Telegram 更新。", f"机器人编号={bot.pk}",
            "更新请求完成。", "更新数=1", "已处理本批更新。", "回复数=1", "耗时=",
        ):
            self.assertIn(phrase, debug_output)
        for private_value in (token, bot_name, message_text):
            self.assertNotIn(private_value, debug_output + stderr.getvalue())
        handle_update.assert_called_once_with(update, transport, bot=bot)

        stdout = StringIO()
        call_command("run_bot", "--once", stdout=stdout, stderr=StringIO())
        self.assertIn("开始单次轮询", stdout.getvalue())
        self.assertNotIn("调试 [Telegram]", stdout.getvalue())

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_run_bot_once_debug_reports_http_status_without_url_or_response(
        self, transport_class,
    ):
        token = "fake-telegram-token-for-http-status-test"
        response_text = "private-upstream-error-detail"
        TelegramBot.objects.create(
            name="Configured", token_ciphertext=encrypt_text(token), enabled=True,
        )
        transport_class.return_value.get_updates.side_effect = HTTPError(
            f"https://example.test/bot{token}/getUpdates", 429, response_text, None, None,
        )

        stdout, stderr = StringIO(), StringIO()
        with self.assertRaisesMessage(CommandError, "Telegram 单次轮询失败。") as raised:
            call_command("run_bot", "--once", "--verbosity", "2", stdout=stdout, stderr=stderr)

        self.assertIn("错误 [Telegram] Telegram 单次轮询失败。", str(raised.exception))
        self.assertIn("错误类型=HTTP 请求失败 HTTP 状态码=429", str(raised.exception))
        logs = stdout.getvalue() + stderr.getvalue() + "".join(traceback.format_exception(raised.exception))
        for private_value in (token, response_text, "https://example.test"):
            self.assertNotIn(private_value, logs)

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}, clear=False)
    def test_run_bot_once_reports_reply_failure_without_url_or_response(
        self, transport_class,
    ):
        token = "fake-telegram-token-for-http-status-test"
        response_text = "private-upstream-error-detail"
        TelegramBot.objects.create(
            name="Configured", token_ciphertext=encrypt_text(token), enabled=True,
        )
        transport = transport_class.return_value
        transport.get_updates.return_value = [{"update_id": 42, "message": {
            "from": {"id": 543216789123},
            "chat": {"id": -987654321012, "type": "group"},
            "text": "/id@private_bot_name",
        }}]
        transport.send_message.side_effect = HTTPError(
            f"https://example.test/bot{token}/sendMessage", 429, response_text, None, None,
        )

        stdout, stderr = StringIO(), StringIO()
        with self.assertRaisesMessage(CommandError, "Telegram 单次轮询失败。") as raised:
            call_command("run_bot", "--once", "--verbosity", "2", stdout=stdout, stderr=stderr)

        self.assertIn("错误 [Telegram] Telegram 单次轮询失败。", str(raised.exception))
        self.assertIn("错误类型=HTTP 请求失败 HTTP 状态码=429", str(raised.exception))
        logs = stdout.getvalue() + stderr.getvalue() + "".join(traceback.format_exception(raised.exception))
        self.assertNotIn("｜发送者 ", logs)
        self.assertNotIn("单次轮询已完成。", logs)
        transport.send_message.assert_called_once()
        for private_value in (
            token, response_text, "https://example.test", "private_bot_name", "543216789123", "-987654321012",
        ):
            self.assertNotIn(private_value, logs)


class PendingPoll:
    def __init__(self, updates=(), *, initial_updates=None):
        self.started = threading.Event()
        self.release = threading.Event()
        self.release_timed_out = False
        self.thread = None
        self.updates = updates
        self.initial_updates = initial_updates
        self.identity_checks = 0

    def get_me(self):
        self.identity_checks += 1
        return TelegramBotIdentity(12345678901, "Pending bot", "pending_bot")

    def get_updates(self, offset, timeout):
        if self.initial_updates is not None:
            updates = self.initial_updates
            self.initial_updates = None
            return updates
        self.thread = threading.current_thread()
        self.started.set()
        # 假长轮询由测试放行，安全期限只用于阻止失败的测试挂住线程。
        if not self.release.wait(2 * POLL_SYNC_TIMEOUT_SECONDS):
            self.release_timed_out = True
            raise TimeoutError("测试未放行假长轮询请求。")
        return self.updates


@patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
class TelegramBotSupervisorTests(TransactionTestCase):
    def assert_poll_started(self, poll, stdout, stderr, phase):
        if not poll.started.wait(POLL_SYNC_TIMEOUT_SECONDS):
            self.fail(f"{phase}未进入假长轮询。\n{stdout.getvalue()}{stderr.getvalue()}")

    def assert_poll_stopped(self, poll, stdout, stderr):
        logs = stdout.getvalue() + stderr.getvalue()
        self.assertFalse(poll.thread.is_alive(), f"假长轮询线程未停止。\n{logs}")
        self.assertFalse(poll.release_timed_out, f"假长轮询未由测试放行。\n{logs}")

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_local_polling_waits_for_api_enable_then_handles_message_and_stop(self, transport_class):
        bot = TelegramBot.objects.create(
            name="Controlled bot", token_ciphertext=encrypt_text("1:fake-local-polling-token"),
        )
        TelegramBot.objects.create(name="No token", enabled=True)
        TelegramBot.objects.create(
            name="Disabled bot", token_ciphertext=encrypt_text("2:fake-disabled-token"),
        )
        incoming = {"update_id": 21, "message": {
            "text": "/id", "from": {"id": 42, "first_name": "Synthetic user"},
            "chat": {"id": 42, "type": "private"},
        }}
        poll = PendingPoll(initial_updates=[incoming])
        poll.get_updates = Mock(wraps=poll.get_updates)
        poll.send_message = Mock()
        transport_class.return_value = poll
        client = APIClient()
        detail_url = f"/api/bots/{bot.pk}/"
        stdout, stderr = StringIO(), StringIO()
        command = Command(stdout=stdout, stderr=stderr)
        stop = threading.Event()

        def exercise_controls():
            transport_class.assert_not_called()
            response = client.patch(detail_url, {"enabled": True}, format="json")
            self.assertEqual(response.status_code, 200)
            yield

            self.assert_poll_started(poll, stdout, stderr, "API 启用后")
            transport_class.assert_called_once_with("1:fake-local-polling-token")
            self.assertEqual(poll.identity_checks, 1)
            self.assertEqual(poll.get_updates.call_args_list, [
                call(offset=None, timeout=0), call(offset=22, timeout=1),
            ])
            poll.send_message.assert_called_once_with(chat_id=42, text="用户 ID: 42", reply_markup=None)
            self.assertEqual(TelegramBotUser.objects.get(bot=bot, user__telegram_id=42).message_count, 1)
            response = client.patch(detail_url, {"enabled": False}, format="json")
            self.assertEqual(response.status_code, 200)
            yield

            self.assertIn(f"正在停止轮询。 机器人编号={bot.pk}", stdout.getvalue())
            poll.release.set()
            stop.set()
            yield

        steps = exercise_controls()

        def advance_refresh(_interval):
            try:
                next(steps)
            except BaseException:
                poll.release.set()
                raise
            return stop.is_set()

        with patch.object(stop, "wait", side_effect=advance_refresh):
            command.polling.supervise(None, timeout=1, stop_event=stop, local_launcher=True)

        logs = stdout.getvalue()
        self.assert_poll_stopped(poll, stdout, stderr)
        self.assertIn(f"信息 [Telegram] 机器人启动成功，已进入轮询。 机器人编号={bot.pk}", logs)
        self.assertIn('Telegram 机器人 ID=12345678901 用户名=@pending_bot 名称="Pending bot"', logs)
        self.assertIn(f"机器人编号={bot.pk} 命令=/id 回复数=1", logs)
        self.assertIn(f"信息 [Telegram] 机器人轮询已停止。 机器人编号={bot.pk}", logs)
        self.assertIn("警告 [Telegram] 当前没有可轮询的机器人，正在等待配置。", stderr.getvalue())
        self.assertNotIn("调试 [Telegram]", logs)

    @patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1", "TELEGRAM_POLL_TIMEOUT": "1"}, clear=False)
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_local_command_restores_saved_api_state_on_restart(self, transport_class):
        first_token = "11:fake-restart-first-token"
        second_token = "22:fake-restart-second-token"
        first = TelegramBot.objects.create(
            name="Previously enabled", enabled=True, token_ciphertext=encrypt_text(first_token),
        )
        second = TelegramBot.objects.create(
            name="Previously disabled", enabled=False, token_ciphertext=encrypt_text(second_token),
        )
        client = APIClient()

        def set_enabled(bot, enabled):
            response = client.patch(f"/api/bots/{bot.pk}/", {"enabled": enabled}, format="json")
            self.assertEqual(response.status_code, 200)
            self.assertIs(response.data["enabled"], enabled)

        def run_supervisor(active_bot, active_token):
            saved_states = list(TelegramBot.objects.order_by("pk").values_list("enabled", "updated_at"))
            transport_class.reset_mock()
            poll = PendingPoll(initial_updates=[])
            transport_class.return_value = poll
            stdout, stderr = StringIO(), StringIO()
            command = Command(stdout=stdout, stderr=stderr)
            reconcile = command.polling._reconcile_pollers

            def run_first_refresh(pollers, bot_ids, timeout):
                idle = reconcile(pollers, bot_ids, timeout)
                try:
                    if active_bot is not None:
                        self.assert_poll_started(poll, stdout, stderr, "本地命令恢复配置后")
                finally:
                    stop_handler = register_signal.call_args_list[0].args[1]
                    stop_handler(signal.SIGTERM, None)
                    poll.release.set()
                return idle

            with patch.object(command.polling, "_reconcile_pollers", side_effect=run_first_refresh), patch(
                "botcore.management.commands.run_bot.signal.signal",
            ) as register_signal:
                call_command(command, "--local-launcher")

            logs = stdout.getvalue()
            self.assertIn("信息 [Telegram] Telegram 轮询管理进程已停止。", logs)
            if active_bot is None:
                transport_class.assert_not_called()
                self.assertIn("警告 [Telegram] 当前没有可轮询的机器人，正在等待配置。", stderr.getvalue())
            else:
                transport_class.assert_called_once_with(active_token)
                self.assert_poll_stopped(poll, stdout, stderr)
                self.assertIn(f"信息 [Telegram] 机器人启动成功，已进入轮询。 机器人编号={active_bot.pk}", logs)
                self.assertIn(f"信息 [Telegram] 机器人轮询已停止。 机器人编号={active_bot.pk}", logs)
            self.assertEqual(
                list(TelegramBot.objects.order_by("pk").values_list("enabled", "updated_at")),
                saved_states,
            )

        with TemporaryDirectory() as lock_directory, patch(
            "botcore.local_process_lock._LOCK_DIRECTORY", Path(lock_directory),
        ):
            run_supervisor(first, first_token)
            set_enabled(first, False)
            set_enabled(second, True)
            run_supervisor(second, second_token)
            set_enabled(second, False)
            run_supervisor(None, None)

    @patch("botcore.bot.polling.handle_update")
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_continuous_polling_logs_processed_updates_at_default_verbosity(self, transport_class, handle_update):
        bot = TelegramBot.objects.create(name="Runtime log bot", enabled=True)
        poller = BotPoller(bot, "fake-token-for-continuous-runtime-log-test")
        update = {"update_id": 17}
        handle_update.return_value = UpdateResult(user_id=54321, replies_sent=1, command="/id")
        transport = transport_class.return_value
        transport.get_me.return_value = TelegramBotIdentity(12345678901, "Public\nBot", "public_bot")

        def get_updates(offset, timeout):
            if transport.get_updates.call_count == 1:
                return [update]
            poller.stop_event.set()
            return []

        transport.get_updates.side_effect = get_updates
        stdout = StringIO()

        Command(stdout=stdout, stderr=StringIO()).polling._poll_forever(poller, timeout=1)

        self.assertEqual(transport.method_calls, [
            call.get_me(), call.get_updates(offset=None, timeout=0), call.get_updates(offset=18, timeout=1),
        ])
        handle_update.assert_called_once_with(update, transport, bot=bot)
        startup, processed, stopped = stdout.getvalue().splitlines()
        self.assertIn(
            f'信息 [Telegram] 机器人启动成功，已进入轮询。 机器人编号={bot.pk} '
            'Telegram 机器人 ID=12345678901 用户名=@public_bot 名称="Public\\nBot"',
            startup,
        )
        self.assertIn("信息 [Telegram] 会话｜发送者 ", processed)
        self.assertIn(f"机器人编号={bot.pk} 命令=/id 回复数=1", processed)
        self.assertIn(f"信息 [Telegram] 机器人轮询已停止。 机器人编号={bot.pk}", stopped)
        self.assertNotIn("调试 [Telegram]", stdout.getvalue())

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_startup_retries_until_identity_and_polling_are_confirmed(self, transport_class):
        bot = TelegramBot.objects.create(name="Local config name", enabled=True)
        token = "fake-token-for-startup-retry"
        poller = BotPoller(bot, token)
        transport = transport_class.return_value
        stdout, stderr = StringIO(), StringIO()
        command = Command(stdout=stdout, stderr=stderr)
        transport.get_me.side_effect = [
            HTTPError(f"https://example.test/bot{token}/getMe", 401, "test detail", None, None),
            TelegramBotIdentity(12345678901, "Public Bot", None),
        ]

        def get_updates(offset, timeout):
            if transport.get_updates.call_count == 1:
                raise HTTPError(f"https://example.test/bot{token}/getUpdates", 409, "test detail", None, None)
            if transport.get_updates.call_count == 4:
                poller.stop_event.set()
            return []

        def wait_before_retry(seconds):
            self.assertNotIn("启动成功", stdout.getvalue())
            return False

        transport.get_updates.side_effect = get_updates
        with patch.object(poller.stop_event, "wait", side_effect=wait_before_retry) as retry:
            command.polling._poll_forever(poller, timeout=30)

        self.assertEqual(retry.call_args_list, [call(5), call(5)])
        self.assertEqual(transport.method_calls, [
            call.get_me(), call.get_me(),
            call.get_updates(offset=None, timeout=0), call.get_updates(offset=None, timeout=0),
            call.get_updates(offset=None, timeout=30), call.get_updates(offset=None, timeout=30),
        ])
        self.assertEqual(stdout.getvalue().count("启动成功"), 1)
        self.assertIn('Telegram 机器人 ID=12345678901 用户名=无 名称="Public Bot"', stdout.getvalue())
        identity_warning, poll_warning = stderr.getvalue().splitlines()
        self.assertIn("阶段=查询机器人身份 重试等待=5 秒", identity_warning)
        self.assertIn("阶段=轮询 重试等待=5 秒", poll_warning)
        self.assertIn("错误类型=HTTP 请求失败 HTTP 状态码=401", identity_warning)
        self.assertIn("错误类型=HTTP 请求失败 HTTP 状态码=409", poll_warning)
        self.assertNotIn(token, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("test detail", stderr.getvalue())
        bot.refresh_from_db()
        self.assertEqual(bot.name, "Local config name")
        self.assertIsNone(bot.telegram_id)

    @patch("botcore.bot.polling.handle_update")
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_running_supervisor_applies_start_stop_restart_and_token_rotation(
        self, transport_class, handle_update,
    ):
        initial_token = "1:fake-initial-test-token"
        replacement_token = "1:fake-replacement-test-token"
        bot = TelegramBot.objects.create(
            name="Controlled",
            token_ciphertext=encrypt_text(initial_token),
        )
        TelegramBot.objects.create(
            name="Outside worker scope",
            token_ciphertext=encrypt_text("2:fake-other-test-token"),
            enabled=True,
        )
        client = APIClient()
        detail_url = f"/api/bots/{bot.pk}/"
        stdout, stderr = StringIO(), StringIO()
        command = Command(stdout=stdout, stderr=stderr)
        stop = threading.Event()
        initial_update = {"update_id": 1}
        first = PendingPoll([{"update_id": 2}], initial_updates=[initial_update])
        restarted = PendingPoll([{"update_id": 3}])
        rotated = PendingPoll()
        polls = (first, restarted, rotated)
        transport_class.side_effect = polls
        handle_update.return_value = UpdateResult(user_id=54321, replies_sent=1, command="/id")

        def patch_bot(**payload):
            response = client.patch(detail_url, payload, format="json")
            self.assertEqual(response.status_code, 200)
            return response.data

        def finish_poll(poll):
            poll.release.set()
            poll.thread.join(POLL_SYNC_TIMEOUT_SECONDS)
            self.assert_poll_stopped(poll, stdout, stderr)

        def exercise_controls():
            transport_class.assert_not_called()
            yield

            self.assertTrue(patch_bot(enabled=True)["enabled"])
            yield

            self.assert_poll_started(first, stdout, stderr, "首次启用后")
            transport_class.assert_called_once_with(initial_token)
            self.assertFalse(patch_bot(enabled=False)["enabled"])
            yield

            # 第二次刷新时，请求仍在进行。
            yield

            transport_class.assert_called_once_with(initial_token)
            finish_poll(first)
            self.assertTrue(patch_bot(enabled=True)["enabled"])
            yield

            self.assert_poll_started(restarted, stdout, stderr, "再次启用后")
            self.assertEqual(transport_class.call_args_list, [call(initial_token)] * 2)
            patch_bot(token=replacement_token)
            yield

            self.assertEqual(transport_class.call_args_list, [call(initial_token)] * 2)
            finish_poll(restarted)
            yield

            self.assert_poll_started(rotated, stdout, stderr, "令牌替换后")
            self.assertEqual(
                transport_class.call_args_list,
                [call(initial_token), call(initial_token), call(replacement_token)],
            )
            stop.set()
            rotated.release.set()
            yield

        steps = exercise_controls()

        def advance_refresh(_interval):
            # 在模拟长轮询仍阻塞时，于管理器两次读取之间执行编辑。
            try:
                next(steps)
            except BaseException:
                for poll in polls:
                    poll.release.set()
                raise
            return stop.is_set()

        with patch.object(stop, "wait", side_effect=advance_refresh):
            command.polling.supervise([bot.pk], timeout=1, stop_event=stop)

        self.assertTrue(stop.is_set())
        self.assert_poll_stopped(rotated, stdout, stderr)
        self.assertEqual([poll.identity_checks for poll in polls], [1, 1, 1])
        handle_update.assert_called_once_with(initial_update, first, bot=bot)
        expected_messages = (
            "机器人启动成功，已进入轮询。",
            "会话｜发送者 ",
            "机器人已停用、已删除或没有可用令牌，正在停止轮询。",
            "机器人轮询已停止。",
            "令牌已变更，轮询将在旧线程退出后重启。",
            "机器人轮询已停止。",
            "机器人轮询已停止。",
        )
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), len(expected_messages))
        for line, message in zip(lines, expected_messages):
            self.assertIn(f"信息 [Telegram] {message}", line)
        self.assertIn("警告 [Telegram] 当前没有可轮询的机器人，正在等待配置。", stderr.getvalue())
        logs = stdout.getvalue() + stderr.getvalue()
        self.assertNotIn(initial_token, logs)
        self.assertNotIn(replacement_token, logs)
