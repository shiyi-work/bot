import os
import threading
from unittest.mock import Mock, call, patch

from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from botcore.bot.polling import BotPolling
from botcore.bot.transport import TelegramBotIdentity
from botcore.crypto import encrypt_text
from botcore.models import TelegramBot, TelegramBotButton, TelegramBotUser
from botcore.tests.test_commands import POLL_SYNC_TIMEOUT_SECONDS, PendingPoll


class CloneIdentityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.source = TelegramBot.objects.create(
            name="原机器人", enabled=True, token_ciphertext=encrypt_text("101:fake-original"),
        )
        response = self.client.post(f"/api/bots/{self.source.pk}/clone/", {}, format="json")
        self.assertEqual(response.status_code, 201)
        self.clone = TelegramBot.objects.get(pk=response.data["id"])
        self.url = f"/api/bots/{self.clone.pk}/"

    def test_activation_requires_an_independent_bot_even_before_get_me(self):
        TelegramBot.objects.create(name="已绑定的机器人", telegram_id=303)
        for token in ("", "0:fake", "101:fake-original", "101:fake-replaced", "303:fake"):
            with self.subTest(token=token):
                result = self.client.patch(self.url, {"enabled": True, "token": token}, format="json")
                self.assertEqual(result.status_code, 400)
                self.assertIn("副本", result.json()["detail"])
                self.assertNotIn("fake", result.content.decode())
                self.clone.refresh_from_db()
                self.assertFalse(self.clone.enabled)
                self.assertEqual(self.clone.token_ciphertext, "")

    def test_environment_conflict_and_active_token_rotation(self):
        with patch.dict(os.environ, {self.clone.token_env_var: "101:fake-env"}):
            result = self.client.patch(self.url, {"enabled": True}, format="json")
            self.assertEqual(result.status_code, 400)
            result = self.client.patch(self.url, {"enabled": True, "token": "202:fake"}, format="json")
            self.assertEqual(result.status_code, 200)
            result = self.client.patch(self.url, {"token": "202:fake-rotated"}, format="json")
            self.assertEqual(result.status_code, 200)
            for token in ("101:fake-new", ""):
                result = self.client.patch(self.url, {"token": token}, format="json")
                self.assertEqual(result.status_code, 400)
                self.clone.refresh_from_db()
                self.assertEqual(self.clone.resolve_token(), "202:fake-rotated")
            result = self.client.patch(self.url, {"enabled": False, "token": ""}, format="json")
            self.assertEqual(result.status_code, 200)


@patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
class CloneSupervisorTests(TransactionTestCase):
    def setUp(self):
        self.client = APIClient()
        self.source = TelegramBot.objects.create(
            name="原机器人", enabled=True, welcome_message="欢迎使用",
            token_ciphertext=encrypt_text("101:fake-original"),
        )
        self.events = Mock()
        self.supervisor = BotPolling(emit=self.events)

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_live_clone_receives_start_and_stops_without_restarting_source(self, transport):
        button = TelegramBotButton.objects.create(
            bot=self.source, text="克隆机器人", module="clone", placement="keyboard",
        )
        incoming = {"update_id": 71, "message": {
            "text": "/start", "from": {"id": 42, "first_name": "测试"},
            "chat": {"id": 42, "type": "private"},
        }}
        source = PendingPoll(initial_updates=[], updates=[incoming])
        resumed = PendingPoll()
        clone = PendingPoll(initial_updates=[incoming])
        source_profile = threading.Event()
        clone_profile = threading.Event()

        def profile_after_heartbeat(ready, identity):
            # 此用例验证正常热启动。等监督器写完当轮心跳再返回假身份，
            # 避免共享内存 SQLite 的写锁把首轮资料保存变成定时重试。
            if not ready.wait(POLL_SYNC_TIMEOUT_SECONDS):
                raise TimeoutError("监督器没有完成启动心跳。")
            return identity

        source.get_me = lambda: profile_after_heartbeat(
            source_profile, TelegramBotIdentity(101, "原机器人", "original_bot"),
        )
        clone.get_me = lambda: profile_after_heartbeat(
            clone_profile, TelegramBotIdentity(202, "副本", "clone_bot"),
        )
        source.send_message = Mock()
        first_poll = source.get_updates

        def source_poll(offset, timeout):
            if offset == 72 or resumed.started.is_set():
                return resumed.get_updates(offset, timeout)
            return first_poll(offset, timeout)

        source.get_updates = source_poll
        clone.send_message = Mock()
        clone.get_updates = Mock(wraps=clone.get_updates)
        transport.side_effect = [source, clone]
        stop = threading.Event()

        def steps():
            source_profile.set()
            self.assertTrue(source.started.wait(POLL_SYNC_TIMEOUT_SECONDS))
            result = self.client.post(f"/api/bots/{self.source.pk}/clone/", {}, format="json")
            self.assertEqual(result.status_code, 201)
            bot = TelegramBot.objects.get(pk=result.data["id"])
            self.assertFalse(bot.enabled)
            self.assertEqual(bot.token_ciphertext, "")
            TelegramBotButton.objects.filter(pk=button.pk).update(text="原机器人新键盘")
            yield

            transport.assert_called_once_with("101:fake-original")
            url = f"/api/bots/{bot.pk}/"
            result = self.client.patch(url, {"token": "202:fake-clone", "enabled": True}, format="json")
            self.assertEqual(result.status_code, 200)
            yield

            clone_profile.set()
            self.assertTrue(clone.started.wait(POLL_SYNC_TIMEOUT_SECONDS))
            self.assertTrue(source.thread.is_alive())
            self.assertIsNot(source.thread, clone.thread)
            clone.send_message.assert_called_once_with(
                chat_id=42, text="欢迎使用",
                reply_markup={"keyboard": [[{"text": "克隆机器人"}]], "resize_keyboard": True},
            )
            self.assertEqual(clone.get_updates.call_args_list, [
                call(offset=None, timeout=0), call(offset=72, timeout=1),
            ])
            self.assertEqual(TelegramBotUser.objects.get(user__telegram_id=42).bot_id, bot.pk)
            bot.refresh_from_db()
            self.assertEqual(bot.telegram_id, 202)
            result = self.client.patch(url, {"enabled": False}, format="json")
            self.assertEqual(result.status_code, 200)
            yield

            clone.release.set()
            clone.thread.join(POLL_SYNC_TIMEOUT_SECONDS)
            self.assertFalse(clone.thread.is_alive())
            yield

            # 副本已停止，原线程仍应处理相同编号的更新并使用热更新后的独立键盘。
            source.release.set()
            self.assertTrue(resumed.started.wait(POLL_SYNC_TIMEOUT_SECONDS))
            self.assertIs(source.thread, resumed.thread)
            source.send_message.assert_called_once_with(
                chat_id=42, text="欢迎使用",
                reply_markup={"keyboard": [[{"text": "原机器人新键盘"}]], "resize_keyboard": True},
            )
            self.assertEqual(transport.call_args_list, [call("101:fake-original"), call("202:fake-clone")])
            stop.set()
            yield

        controls = steps()

        def advance(_interval):
            try:
                next(controls)
            except BaseException:
                stop.set()
                raise
            finally:
                if stop.is_set():
                    source_profile.set()
                    clone_profile.set()
                    clone.release.set()
                    source.release.set()
                    resumed.release.set()

        with patch.object(stop, "wait", side_effect=advance):
            self.supervisor.supervise(None, timeout=1, stop_event=stop, local_launcher=True)
        self.assertFalse(source.thread.is_alive())
        self.assertFalse(source.release_timed_out or clone.release_timed_out or resumed.release_timed_out)

    @patch("botcore.bot.polling.threading.Thread")
    @patch.dict(os.environ, {"HOT_CLONE_TEST_TOKEN": " "})
    def test_missing_clone_token_warns_once_and_recovers_on_refresh(self, thread):
        clone = TelegramBot.objects.create(
            name="副本", enabled=True, cloned_from=self.source, token_env_var="HOT_CLONE_TEST_TOKEN",
        )
        pollers = {}
        thread.return_value.is_alive.return_value = True
        for _ in range(2):
            self.supervisor._reconcile_pollers(pollers, None, timeout=1)
        self.assertEqual(list(pollers), [self.source.pk])
        warnings = [event for event in self.events.call_args_list if event.args[0] == "WARNING"]
        self.assertEqual(warnings, [
            call("WARNING", "bot.credential_unavailable", "没有可用令牌，已跳过。", bot_id=clone.pk),
        ])

        os.environ["HOT_CLONE_TEST_TOKEN"] = "202:fake-restored"
        self.supervisor._reconcile_pollers(pollers, None, timeout=1)
        self.assertEqual(list(pollers), [self.source.pk, clone.pk])
        self.assertEqual(thread.call_count, 2)
        self.assertNotIn("HOT_CLONE_TEST_TOKEN", str(self.events.call_args_list))
        self.assertNotIn("fake-", str(self.events.call_args_list))

    @patch("botcore.bot.polling.threading.Thread")
    @patch.dict(os.environ, {"HOT_CLONE_TEST_TOKEN": "101:fake-new"})
    def test_worker_identity_reserved_until_previous_request_finishes(self, thread):
        clone = TelegramBot.objects.create(
            name="副本", enabled=True, cloned_from=self.source, token_env_var="HOT_CLONE_TEST_TOKEN",
        )
        pollers = {}
        self.supervisor._reconcile_pollers(pollers, None, timeout=1)
        self.assertEqual(list(pollers), [self.source.pk])
        self.assertIn("bot.identity_conflict", str(self.events.call_args_list))
        self.assertNotIn("fake-", str(self.events.call_args_list))
        self.source.enabled = False
        self.source.token_ciphertext = ""
        self.source.save()
        thread.return_value.is_alive.return_value = True
        self.supervisor._reconcile_pollers(pollers, None, timeout=1)
        self.assertTrue(pollers[self.source.pk].stop_event.is_set())
        self.assertEqual(thread.call_count, 1)
        thread.return_value.is_alive.return_value = False
        self.supervisor._reconcile_pollers(pollers, None, timeout=1)
        self.assertEqual(list(pollers), [clone.pk])
        self.assertEqual(thread.call_count, 2)
