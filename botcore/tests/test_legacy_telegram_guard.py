"""旧库的 Telegram 停用意图必须覆盖网络许可、旧快照和存活的传输对象。"""

from io import BytesIO, StringIO
from unittest.mock import Mock, patch

from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.test import TestCase, TransactionTestCase

from botcore.bot.polling import BotPoller, BotPolling
from botcore.bot.transport import TelegramBotAPITransport, TelegramBotIdentity, TelegramNetworkDisabled
from botcore.bot.updates import handle_update
from botcore.crypto import encrypt_text
from botcore.management.commands import supervise_network_workers as supervisor
from botcore.models import ModuleSwitch, NetworkSwitch, TelegramBot, TelegramUpdateReceipt, TelegramUser
from botcore.modules import module_snapshot, set_module
from botcore.network_health import broadcast_ready, generation, pulse


TELEGRAM_WORKERS = {"run_bot", "process_private_messages", "deliver_tron_notifications"}


class LegacyTelegramGuardTests(TestCase):
    def setUp(self):
        self.network = NetworkSwitch.objects.create(key="telegram", enabled=True)
        self.transport = TelegramBotAPITransport("17:offline")
        self.open = self.enterContext(patch("botcore.bot.transport.urllib.request.urlopen"))

    def test_disabled_legacy_row_blocks_existing_transport_even_in_old_update_snapshot(self):
        with module_snapshot():
            row = ModuleSwitch.objects.create(key="telegram", enabled=False, version=8)
            for method, call in (
                ("getMe", self.transport.get_me),
                ("getUpdates", lambda: self.transport.get_updates(None, 0)),
                ("sendMessage", lambda: self.transport.send_message(1, "测试")),
                ("copyMessage", lambda: self.transport.copy_message(1, 2, 3)),
                ("editMessageText", lambda: self.transport.edit_message_text(1, 2, "测试")),
                ("answerCallbackQuery", lambda: self.transport.answer_callback_query("offline")),
            ):
                with self.subTest(method=method), self.assertRaises(TelegramNetworkDisabled):
                    call()
        self.open.assert_not_called()
        self.assertEqual(
            NetworkSwitch.objects.values_list("enabled", "version").get(pk="telegram"),
            (True, self.network.version),
        )
        row.enabled = True
        row.version += 1
        row.save()
        self.open.return_value = BytesIO(b'{"ok":true,"result":[]}')
        self.assertEqual(self.transport.get_updates(None, 0), [])
        self.open.assert_called_once()

    def test_unavailable_module_storage_blocks_transport_without_public_error_details(self):
        with patch.object(ModuleSwitch.objects, "filter", side_effect=OperationalError("private")):
            with self.assertRaises(TelegramNetworkDisabled) as raised:
                self.transport.send_message(1, "测试")
        self.assertNotIn("private", str(raised.exception))
        self.open.assert_not_called()

    @patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
    def test_legacy_network_settings_cannot_override_the_telegram_module(self):
        self.network.delete()
        ModuleSwitch.objects.create(key="telegram", enabled=False, version=7)
        with self.assertRaisesMessage(TelegramNetworkDisabled, "模块管理"):
            self.transport.get_me()
        self.assertTrue(supervisor.worker_commands(local_launcher=True, with_bot=True).isdisjoint(TELEGRAM_WORKERS))
        NetworkSwitch.objects.create(key="telegram", enabled=False, version=4)
        self.assertTrue(set_module("telegram", enabled=True, version=7))
        self.assertTrue(TELEGRAM_WORKERS.issubset(supervisor.worker_commands()))
        self.open.return_value = BytesIO(b'{"ok":true,"result":[]}')
        self.assertEqual(self.transport.get_updates(None, 0), [])
        self.open.assert_called_once()
        self.assertEqual(NetworkSwitch.objects.values_list("enabled", "version").get(pk="telegram"), (False, 4))

    def test_single_poll_paused_before_processing_cannot_report_success(self):
        TelegramBot.objects.create(name="测试", enabled=True, token_ciphertext=encrypt_text("17:offline"))

        def pause(*args, **kwargs):
            ModuleSwitch.objects.create(key="telegram", enabled=False)
            return BytesIO(b'{"ok":true,"result":[{"update_id":45}]}')

        self.open.side_effect = pause
        output = StringIO()
        with self.assertRaisesMessage(CommandError, "模块管理"):
            call_command("run_bot", "--once", stdout=output)
        self.assertNotIn("bot.once_finished", output.getvalue())
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.open.assert_called_once()

    def test_single_poll_cannot_consume_a_batch_from_before_fast_reopen(self):
        TelegramBot.objects.create(name="测试", enabled=True, token_ciphertext=encrypt_text("17:offline"))
        for switch in (ModuleSwitch,):
            with self.subTest(switch=switch.__name__):
                row, _ = switch.objects.get_or_create(key="telegram", defaults={"enabled": True})

                def reopen(*args, **kwargs):
                    for enabled in (False, True):
                        row.enabled = enabled
                        row.version += 1
                        row.save()
                    return BytesIO(b'{"ok":true,"result":[{"update_id":46}]}')

                self.open.reset_mock()
                self.open.side_effect = reopen
                output = StringIO()
                with self.assertRaisesMessage(CommandError, "模块管理") as raised:
                    call_command("run_bot", "--once", stdout=output)
                self.assertIn("重新轮询", str(raised.exception))
                self.assertIn("机器人管理", str(raised.exception))
                self.assertNotIn("bot.once_finished", output.getvalue())
                self.assertFalse(TelegramUpdateReceipt.objects.exists())
                self.open.assert_called_once()

    def test_single_poll_does_not_start_next_update_after_fast_reopen(self):
        bot = TelegramBot.objects.create(name="测试", enabled=True, telegram_id=17)
        polling = BotPolling(emit=Mock())

        def first_update(*args, **kwargs):
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            self.assertTrue(set_module("telegram", enabled=True, version=1))
            return 0

        self.open.return_value = BytesIO(b'{"ok":true,"result":[{"update_id":1},{"update_id":2}]}')
        with patch.object(polling, "_process_update", side_effect=first_update) as process:
            self.assertFalse(polling.poll_once(bot, "17:offline", 0))
        process.assert_called_once()
        self.open.assert_called_once()

    def test_single_poll_holds_unsent_reply_after_fast_reopen(self):
        bot = TelegramBot.objects.create(name="测试", enabled=True, telegram_id=17)
        update = {"update_id": 9, "message": {
            "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "/id",
        }}
        send = self.transport.send_message

        def reopen(*args, **kwargs):
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            self.assertTrue(set_module("telegram", enabled=True, version=1))
            return send(*args, **kwargs)

        with (
            patch("botcore.bot.polling.TelegramBotAPITransport", return_value=self.transport),
            patch.object(self.transport, "get_updates", return_value=[update]),
            patch.object(self.transport, "send_message", side_effect=reopen),
            self.assertRaises(TelegramNetworkDisabled),
        ):
            BotPolling(emit=Mock()).poll_once(bot, "17:offline", 0)
        self.open.assert_not_called()
        receipt = TelegramUpdateReceipt.objects.get()
        self.assertTrue(receipt.pending_replies)
        self.assertIsNone(receipt.send_lease_id)
        self.assertIsNone(receipt.send_lease_until)

    def test_pause_after_recording_releases_lease_and_replays_only_unsent_reply(self):
        bot = TelegramBot.objects.create(name="测试", enabled=True, telegram_id=17)
        update = {"update_id": 9, "message": {
            "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "/id",
        }}
        send = self.transport.send_message

        def pause(*args, **kwargs):
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            return send(*args, **kwargs)

        with (
            patch.object(self.transport, "send_message", side_effect=pause),
            self.assertRaises(TelegramNetworkDisabled),
        ):
            handle_update(update, self.transport, bot)
        self.open.assert_not_called()
        receipt = TelegramUpdateReceipt.objects.get()
        self.assertTrue(receipt.pending_replies)
        self.assertIsNone(receipt.send_lease_id)
        self.assertIsNone(receipt.send_lease_until)
        self.assertTrue(set_module("telegram", enabled=True, version=1))
        self.open.return_value = BytesIO(b'{"ok":true,"result":{}}')
        self.assertEqual(handle_update(update, self.transport, bot).replies_sent, 1)
        self.assertEqual(handle_update(update, self.transport, bot).replies_sent, 0)
        self.assertEqual(TelegramUser.objects.get().message_count, 1)
        self.open.assert_called_once()

    def test_old_off_prevents_supervised_and_independent_polling(self):
        ModuleSwitch.objects.create(key="telegram", enabled=False, version=7)
        for launch in ({}, {"local_launcher": True, "with_bot": True, "with_tron_notifications": True}):
            with self.subTest(launch=launch):
                self.assertTrue(supervisor.worker_commands(**launch).isdisjoint(TELEGRAM_WORKERS))
        with self.assertRaisesMessage(CommandError, "模块管理"):
            call_command("run_bot", "--once", stdout=StringIO())
        self.open.assert_not_called()

    def test_paused_one_shot_delivery_reports_skipped_work_without_fake_completion(self):
        ModuleSwitch.objects.create(key="telegram", enabled=False, version=7)
        for command in ("process_private_messages", "deliver_tron_notifications"):
            with self.subTest(command=command):
                output, errors = StringIO(), StringIO()
                call_command(command, "--once", stdout=output, stderr=errors)
                self.assertIn("模块管理", errors.getvalue())
                self.assertIn("暂停", errors.getvalue())
                self.assertNotIn("本批 Telegram 私聊任务已处理", output.getvalue())
                self.assertNotIn("本批 TRON 通知投递已结束", output.getvalue())
        self.open.assert_not_called()

    def test_pause_after_first_delivery_keeps_real_counts_and_skips_later_work(self):
        def pause(*, stopping, **kwargs):
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            self.assertTrue(stopping())
            return {"sent": 1}

        for command in ("process_private_messages", "deliver_tron_notifications"):
            with self.subTest(command=command):
                output, errors = StringIO(), StringIO()
                delivery = Mock(side_effect=pause)
                adapter = (
                    patch("botcore.management.commands.process_private_messages._delivery", return_value=delivery)
                    if command == "process_private_messages" else
                    patch("botcore.bot.tron_notification_delivery.TronNotificationDelivery.deliver_batch", delivery)
                )
                with adapter:
                    call_command(command, "--once", stdout=output, stderr=errors)
                delivery.assert_called_once()
                self.assertIn("模块管理", errors.getvalue())
                self.assertIn("已发送=1", errors.getvalue())
                self.assertNotIn("任务已处理", output.getvalue())
                self.assertNotIn("投递已结束", output.getvalue())
                ModuleSwitch.objects.filter(pk="telegram").delete()
        self.open.assert_not_called()

    def test_module_stop_reaps_workers_and_reopen_requires_fresh_heartbeats(self):
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        workers = {key: Mock() for key in TELEGRAM_WORKERS}
        for worker in workers.values():
            worker.poll.return_value = None
        with patch.object(pool, "_spawn", side_effect=workers.__getitem__):
            pool.reconcile(supervisor.worker_commands() & TELEGRAM_WORKERS)
            self.assertEqual(set(pool.children), TELEGRAM_WORKERS)
            old = {key: generation(key) for key in TELEGRAM_WORKERS}
            pulse("process_private_messages")
            self.assertTrue(broadcast_ready())
            row = ModuleSwitch.objects.create(key="telegram", enabled=False)
            pool.reconcile(supervisor.worker_commands() & TELEGRAM_WORKERS)
            self.assertFalse(broadcast_ready())
            for worker in workers.values():
                worker.terminate.assert_called_once()
                worker.poll.return_value = 0
            pool.reconcile(supervisor.worker_commands() & TELEGRAM_WORKERS)
            self.assertFalse(pool.children)
            row.enabled = True
            row.version += 1
            row.save()
            self.assertEqual(supervisor.worker_commands() & TELEGRAM_WORKERS, TELEGRAM_WORKERS)
            for key in TELEGRAM_WORKERS:
                self.assertNotEqual(generation(key), old[key])
                pulse(key, generation=old[key])
            self.assertFalse(broadcast_ready())
            pulse("process_private_messages")
            self.assertTrue(broadcast_ready())


class ContinuousTelegramGuardTests(TransactionTestCase):
    def test_fast_reopen_while_polling_cannot_start_processing_or_confirm_old_batch(self):
        module = ModuleSwitch.objects.create(key="telegram", enabled=True)
        bot = TelegramBot.objects.create(name="测试", enabled=True, token_ciphertext=encrypt_text("17:offline"))
        for row in (module,):
            with self.subTest(switch=type(row).__name__):
                polling = BotPolling(emit=Mock())
                poller = BotPoller(bot, "17:offline")
                transport = Mock()
                transport.get_me.return_value = TelegramBotIdentity(17, "测试", None)

                def receive(**kwargs):
                    if transport.get_updates.call_count > 1:
                        poller.stop_event.set()
                        return []
                    for enabled in (False, True):
                        row.enabled = enabled
                        row.version += 1
                        row.save()
                    return [{"update_id": 47}]

                transport.get_updates.side_effect = receive
                with (
                    patch("botcore.bot.polling.TelegramBotAPITransport", return_value=transport),
                    patch.object(polling, "_process_update", return_value=0) as process,
                    patch.object(poller.stop_event, "wait", side_effect=AssertionError("不应重试")),
                ):
                    polling._poll_forever(poller, timeout=1)
                process.assert_not_called()
                transport.get_updates.assert_called_once_with(offset=None, timeout=0)
                self.assertIsNone(poller.last_poll)
