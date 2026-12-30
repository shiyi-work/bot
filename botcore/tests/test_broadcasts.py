"""使用模拟 Telegram 和隔离数据库验证群发的受众、权限、恢复与并发。"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import Mock, call, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import OperationalError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.bot.broadcast_delivery import deliver_broadcast_batch
from botcore.bot.broadcasts import (
    audience, cancel_broadcast, enqueue_broadcast, enqueue_private_message, preview_broadcast, preview_private_message,
)
from botcore.bot.private_support_delivery import LEASE_DURATION
from botcore.bot.transport import TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected
from botcore.bot.updates import handle_update
from botcore.crypto import encrypt_text
from botcore.management.commands.process_private_messages import Command as PrivateWorker
from botcore.middleware.welcome import _keyboard_digest
from botcore.models import (
    BroadcastDelivery, ModuleSwitch, NetworkHeartbeat, NetworkSwitch, OperationLog,
    TelegramBot, TelegramBotUser, TelegramBroadcast, TelegramUser,
)
from botcore.modules import module_revision, set_module, set_module_for_operator
from botcore.network_health import TTL, broadcast_ready, pulse


def create_bot():
    return TelegramBot.objects.create(
        name="测试机器人", username="example", enabled=True, telegram_id=42, token_ciphertext=encrypt_text("42:fixture"),
    )


def contact(bot, chat_id, identity=42, **fields):
    return TelegramBotUser.objects.create(
        bot=bot, user=TelegramUser.objects.create(telegram_id=chat_id, **fields),
        private_seen=True, private_telegram_bot_id=identity,
    )


def simulate_delivery_worker(test):
    test.enterContext(patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="1"))
    # 首次解析 URL 时运行状态模块会导入就绪函数，替身只应作用于群发调用方。
    health = test.enterContext(patch("botcore.bot.broadcasts.network_health", autospec=True))
    health.broadcast_ready.return_value = True
    return health.broadcast_ready


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class MissingBroadcastWorkerTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.api.force_login(get_user_model().objects.create_superuser("投递管理员"))
        self.bot = create_bot()
        self.contact = contact(self.bot, 101)
        self.body = {"bot": self.bot.pk, "text": "测试"}

    def test_no_new_preview_without_worker_even_when_network_and_modules_are_on(self):
        for network in ("0", "1"):
            with patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK=network):
                for route, target in (
                    ("broadcast-preview", self.body),
                    ("broadcast-private-preview", {**self.body, "user": self.contact.user_id}),
                ):
                    with self.subTest(network=network, route=route):
                        response = self.api.post(reverse(route), target, format="json")
                        self.assertEqual(response.status_code, 409)
                        self.assertIn("投递服务", response.json()["detail"])
        self.assertFalse(TelegramBroadcast.objects.exists())

    @patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="0")
    def test_only_current_broadcast_loop_opens_admission_and_replay_needs_no_live_worker(self):
        flags = ModuleSwitch.objects.create(pk="telegram", enabled=True)
        command, tick, stop = PrivateWorker(), Mock(return_value={}), Event()
        command._tick(tick, "relay", stop, show_empty=False)
        command._tick(tick, "broadcast", stop, show_empty=False, once=True)
        self.assertFalse(broadcast_ready())
        command._tick(tick, "broadcast", stop, show_empty=False)
        self.assertTrue(broadcast_ready())
        preview = self.api.post(reverse("broadcast-preview"), self.body, format="json")
        self.assertEqual(preview.status_code, 200)
        submit = {**self.body, "confirmation": preview.json()["confirmation"]}
        send = reverse("broadcast-list")
        NetworkHeartbeat.objects.filter(pk="process_private_messages").update(heartbeat_at=timezone.now() - TTL)
        self.assertEqual(self.api.post(send, submit, format="json").status_code, 409)
        self.assertFalse(TelegramBroadcast.objects.exists())
        command._tick(tick, "broadcast", stop, show_empty=False)
        created = self.api.post(send, submit, format="json")
        self.assertEqual(created.status_code, 201)
        ModuleSwitch.objects.filter(pk=flags.pk).update(enabled=False, version=2)
        self.assertTrue(tick.call_args.kwargs["stopping"]())
        self.assertFalse(broadcast_ready())
        self.assertEqual(self.api.post(send, submit, format="json").status_code, 403)
        ModuleSwitch.objects.filter(pk=flags.pk).update(enabled=True, version=3)
        replay = self.api.post(send, submit, format="json")
        self.assertEqual((replay.status_code, replay.json()), (200, created.json()))
        self.assertFalse(broadcast_ready())
        command._tick(tick, "broadcast", stop, show_empty=False)
        self.assertTrue(broadcast_ready())

    def test_network_switch_during_work_does_not_refresh_a_new_generation(self):
        ModuleSwitch.objects.create(pk="telegram", enabled=True)

        def cycle(*, stopping):
            self.assertFalse(stopping())
            ModuleSwitch.objects.filter(pk="telegram").update(enabled=False, version=2)
            self.assertTrue(stopping())
            ModuleSwitch.objects.filter(pk="telegram").update(enabled=True, version=3)
            return {}

        PrivateWorker()._tick(cycle, "broadcast", Event(), show_empty=False)
        self.assertFalse(broadcast_ready())

    def test_empty_round_after_transient_network_failure_does_not_open_admission(self):
        worker = PrivateWorker()
        delivery = Mock(return_value={})
        NetworkSwitch.objects.create(pk="telegram", enabled=True)
        ModuleSwitch.objects.create(key="telegram", enabled=True)
        ModuleSwitch.objects.create(key="broadcasts", enabled=True)
        with (
            patch("botcore.management.commands.process_private_messages.network_health.generation", return_value="rev"),
            patch("botcore.network_health.generation", return_value="rev"),
            patch(
                "botcore.management.commands.process_private_messages.module_revision",
                side_effect=[None, (("telegram", 1),)],
            ),
            patch("botcore.management.commands.process_private_messages.module_enabled", return_value=True),
        ):
            worker._tick(delivery, "broadcast", Event(), show_empty=False)
            delivery.assert_not_called()
            beat = NetworkHeartbeat.objects.get(pk="process_private_messages")
            self.assertEqual((beat.state, beat.reason), ("waiting", "starting"))
            self.assertFalse(broadcast_ready())

            worker._tick(delivery, "broadcast", Event(), show_empty=False)

            delivery.assert_called_once()
            beat.refresh_from_db()
            self.assertEqual(beat.state, "running")
            self.assertTrue(broadcast_ready())

    def test_disabled_module_pauses_heartbeat_and_reopening_needs_a_fresh_tick(self):
        NetworkSwitch.objects.create(pk="telegram", enabled=True)
        worker, deliver, stop = PrivateWorker(), Mock(return_value={}), Event()
        for key in ("telegram", "broadcasts"):
            with self.subTest(module=key):
                switch = ModuleSwitch.objects.create(key=key, enabled=True)
                worker._tick(deliver, "broadcast", stop, show_empty=False)
                self.assertTrue(broadcast_ready())
                deliver.reset_mock()
                flags = ModuleSwitch.objects.filter(pk=switch.pk)
                flags.update(enabled=False, version=2)
                flags.update(enabled=True, version=3)
                self.assertFalse(broadcast_ready())
                flags.update(enabled=False, version=4)
                worker._tick(deliver, "broadcast", stop, show_empty=False)
                deliver.assert_not_called()
                beat = NetworkHeartbeat.objects.get(pk="process_private_messages")
                self.assertEqual((beat.state, beat.reason), ("waiting", "module_disabled"))
                flags.update(enabled=True, version=5)
                self.assertFalse(broadcast_ready())
                worker._tick(deliver, "broadcast", stop, show_empty=False)
                self.assertTrue(broadcast_ready())

    def test_module_resume_requires_current_version_and_preserves_cancellations(self):
        self._check_upgrade_pause(has_network_row=True)

    def test_first_supervised_worker_preserves_pause_after_an_environment_only_upgrade(self):
        self._check_upgrade_pause(has_network_row=False)

    @patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="0")
    def _check_upgrade_pause(self, *, has_network_row):
        switch = reverse("module-detail", args=["telegram"])
        worker = PrivateWorker()
        deliver = Mock(wraps=deliver_broadcast_batch)
        stop = Event()

        def tick():
            worker._tick(deliver, "broadcast", stop, show_empty=False)

        def change(status, **payload):
            result = self.api.patch(switch, payload, format="json")
            self.assertEqual(result.status_code, status, result.content)
            return self.api.get("/api/runtime-status/").json()

        def enqueue(preview, submit, body):
            data = self.api.post(reverse(preview), body, format="json").json()
            result = self.api.post(reverse(submit), {**body, "confirmation": data["confirmation"]}, format="json")
            self.assertEqual(result.status_code, 201, result.content)
            return result.json()["request_id"]

        with patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport") as transport:
            telegram = transport.return_value
            telegram.get_me.return_value = TelegramBotIdentity(42, "测试", None)
            change(200, enabled=True, version=0)
            tick()
            request_id = enqueue("broadcast-preview", "broadcast-list", self.body)
            user = {**self.body, "user": self.contact.user_id, "text": "私聊"}
            private_id = enqueue("broadcast-private-preview", "broadcast-private-send", user)
            # 旧版只关闭了网络，群发和单发均有积压。升级前另行保存业务暂停并回读。
            if has_network_row:
                NetworkSwitch.objects.create(key="telegram", enabled=False, version=7)
            else:
                self.assertFalse(NetworkSwitch.objects.exists())
            halted = change(200, enabled=False, version=1)
            rows = {row["key"]: row for row in self.api.get(reverse("module-list")).json()["modules"]}
            self.assertEqual((rows["telegram"]["enabled"], rows["telegram"]["version"]), (False, 2))
            for key in ("telegram", "broadcasts", "private_messages"):
                self.assertFalse(rows[key]["effective"], key)
            self.assertEqual(halted["pending_messages"], 2)
            self.assertFalse(halted["broadcast_ready"])
            worker = PrivateWorker()
            deliver.reset_mock()
            tick()
            deliver.assert_not_called()
            transport.assert_not_called()
            cancel = reverse("broadcast-cancel", args=[request_id])
            result = self.api.post(cancel, {"bot": self.bot.pk}, format="json")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["cancelled"], 1)
            # 取消的普通群发已移出积压，唯一待发项是另行提交的私聊。
            pending = BroadcastDelivery.objects.get(status="pending")
            self.assertEqual(str(pending.broadcast.request_id), private_id)
            self.assertEqual(pending.broadcast.private_user_id, self.contact.user_id)
            self.assertEqual(self.api.get("/api/runtime-status/").json()["pending_messages"], 1)
            change(409, enabled=True, version=1)
            tick()
            deliver.assert_not_called()
            transport.assert_not_called()
            resumed = change(200, enabled=True, version=2)
            self.assertFalse(resumed["broadcast_ready"])
            # 一恢复就允许工作进程先执行。撤销无需与它抢时间。
            tick()
            tick()
            telegram.send_message_with_id.assert_called_once_with(101, "私聊")
            self.assertEqual(
                list(NetworkSwitch.objects.values_list("key", "enabled", "version")),
                [("telegram", False, 7)] if has_network_row else [],
            )
        self.assertCountEqual(BroadcastDelivery.objects.values_list("status", flat=True), ["cancelled", "sent"])

    def test_cancelling_the_only_batch_leaves_no_pending_messages(self):
        pulse("process_private_messages")
        preview = self.api.post(reverse("broadcast-preview"), self.body, format="json")
        self.assertEqual(preview.status_code, 200, preview.content)
        payload = {**self.body, "confirmation": preview.json()["confirmation"]}
        created = self.api.post(reverse("broadcast-list"), payload, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(self.api.get("/api/runtime-status/").json()["pending_messages"], 1)

        cancel = reverse("broadcast-cancel", args=[created.json()["request_id"]])
        result = self.api.post(cancel, {"bot": self.bot.pk}, format="json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["cancelled"], 1)
        self.assertEqual(BroadcastDelivery.objects.get().status, "cancelled")
        self.assertEqual(self.api.get("/api/runtime-status/").json()["pending_messages"], 0)


class AudienceTests(TestCase):
    def test_private_source_is_separate_from_first_welcome_and_directory(self):
        bot = create_bot()
        transport = Mock(telegram_bot_id=42)
        contact(bot, 101, identity=None)

        def receive(seq, user, *, kind="private", text="你好", **fields):
            handle_update({"update_id": seq, "message": {
                "chat": {"id": user if kind == "private" else -11, "type": kind},
                "from": {"id": user, "is_bot": False}, "text": text, **fields,
            }}, transport, bot)

        receive(1, 101, kind="group")
        receive(2, 102, kind="supergroup")
        receive(3, 103, text="/start@elsewhere")
        receive(4, 104, sender_chat={"id": -55})
        self.assertFalse(audience(bot.pk, 42).exists())
        receive(5, 101)
        receive(5, 101)
        transport.send_message.assert_not_called()
        receive(6, 105)
        receive(7, 105, kind="group")
        transport.send_message.assert_called_once()
        ModuleSwitch.objects.create(key="directory", enabled=False)
        receive(8, 106, text="/start")
        self.assertCountEqual(audience(bot.pk, 42).values_list("user__telegram_id", flat=True), [101, 105, 106])
        transport.telegram_bot_id = 77
        receive(9, 101)
        self.assertEqual(audience(bot.pk, 77).get().user.telegram_id, 101)
        self.assertFalse(audience(bot.pk, 42).filter(user__telegram_id=101).exists())


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class BroadcastAPITests(TestCase):
    def setUp(self):
        self.ready = simulate_delivery_worker(self)
        self.client = APIClient()
        self.admin = get_user_model().objects.create_superuser("测试管理员")
        self.client.force_login(self.admin)
        self.bot = create_bot()
        self.body = {"bot": self.bot.pk, "text": "多行通知\n🌿 <b>普通文本</b>"}
        self.url = reverse("broadcast-list")
        self.preview_url = reverse("broadcast-preview")

    def post(self, url, data):
        return self.client.post(url, data, format="json")

    def preview(self):
        result = self.post(self.preview_url, self.body)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertIn("no-store", result["Cache-Control"])
        return result.json()

    def test_unavailable_after_preview_rejects_new_batch_but_preserves_replay_and_cancel(self):
        contact(self.bot, 110)
        payload = {**self.body, "confirmation": self.preview()["confirmation"]}
        for health, network in ((False, "1"), (True, "0")):
            self.ready.return_value = health
            with patch("botcore.bot.broadcasts.lock_network", return_value=network == "1"):
                self.assertEqual(self.post(self.url, payload).status_code, 409)
                self.assertFalse(TelegramBroadcast.objects.exists())
                self.assertFalse(BroadcastDelivery.objects.exists())
        created = self.post(self.url, payload)
        self.assertEqual(created.status_code, 201)
        self.ready.return_value = False
        with patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="0"):
            replay = self.post(self.url, payload)
            self.assertEqual((replay.status_code, replay.json()), (200, created.json()))
            self.assertEqual(self.client.get(self.url, {"bot": self.bot.pk}).json()["count"], 1)
            cancel = reverse("broadcast-cancel", args=[created.json()["request_id"]])
            self.assertEqual(self.post(cancel, {"bot": self.bot.pk}).json()["cancelled"], 1)
        self.assertEqual(TelegramBroadcast.objects.count(), 1)

    def test_offline_worker_allows_replay_but_rejects_another_preview_of_the_same_message(self):
        contact(self.bot, 110)
        original = {**self.body, "confirmation": self.preview()["confirmation"]}
        another = {**self.body, "confirmation": self.preview()["confirmation"]}
        self.assertNotEqual(original["confirmation"], another["confirmation"])
        created = self.post(self.url, original)
        self.assertEqual(created.status_code, 201, created.content)

        self.ready.return_value = False
        self.ready.reset_mock()
        replay = self.post(self.url, original)
        self.assertEqual((replay.status_code, replay.json()), (200, created.json()))
        self.ready.assert_not_called()

        rejected = self.post(self.url, another)
        self.assertEqual(rejected.status_code, 409, rejected.content)
        self.assertIn("投递服务", rejected.json()["detail"])
        self.ready.assert_called_once_with()
        self.assertEqual(TelegramBroadcast.objects.count(), 1)
        self.assertEqual(BroadcastDelivery.objects.count(), 1)

    def test_filters_and_64_bit_ids_snapshot_replay_history_and_cancellation(self):
        chat = 2**62 + 1
        contact(self.bot, chat)
        contact(self.bot, 110, identity=None)
        contact(self.bot, 111, identity=84)
        contact(self.bot, 112, is_active=False)
        contact(self.bot, 113, is_bot=True)
        contact(self.bot, -112)
        contact(TelegramBot.objects.create(name="其他"), 114)
        with patch("urllib.request.urlopen") as network:
            preview = self.preview()
            self.assertEqual((preview["total"], preview["telegram_bot_id"]), (1, "42"))
            self.assertFalse(TelegramBroadcast.objects.exists())
            payload = {**self.body, "confirmation": preview["confirmation"]}
            with self.assertLogs("botcore.api.operation_log_middleware") as logs:
                created = self.post(self.url, payload)
            self.assertEqual(created.status_code, 201, created.content)
            job = created.json()
            self.assertEqual((job["total"], job["pending"], job["text"]), (1, 1, payload["text"]))
            self.assertNotIn("普通文本", str(logs.output))
            self.assertNotIn(str(chat), created.content.decode())
            self.assertEqual(BroadcastDelivery.objects.get().chat_id, chat)
            contact(self.bot, 115)
            replay = self.post(self.url, payload)
            self.assertEqual((replay.status_code, replay.json()), (200, job))
            self.assertEqual(self.client.get(self.url, {"bot": self.bot.pk}).json()["results"], [job])
            self.assertEqual(self.client.get(self.url).status_code, 400)
            self.assertEqual(self.client.get(self.url + "?bot=1&bot=2").status_code, 400)
            url = reverse("broadcast-cancel", args=[job["request_id"]])
            self.assertEqual(self.post(url, {"bot": self.bot.pk + 1}).status_code, 404)
            for _ in range(2):
                result = self.post(url, {"bot": self.bot.pk})
                self.assertEqual((result.status_code, result.json()["cancelled"]), (200, 1))
            self.assertEqual(self.post(self.url, payload).json()["pending"], 0)
            self.assertEqual(TelegramBroadcast.objects.count(), 1)
            self.assertTrue(OperationLog.objects.filter(resource="broadcasts", action="cancel").exists())
            network.assert_not_called()

    def test_changes_even_same_size_and_expiry_invalidate_confirmation(self):
        user = contact(self.bot, 10).user
        data = {**self.body, "confirmation": self.preview()["confirmation"]}
        for changes in ({"bot": self.bot.pk + 1}, {"text": "换正文"}, {"confirmation": "非法"}):
            self.assertEqual(self.post(self.url, {**data, **changes}).status_code, 409)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 620):
            self.assertEqual(self.post(self.url, data).status_code, 409)
        user.is_active = False
        user.save()
        contact(self.bot, 11)
        self.assertEqual(self.post(self.url, data).status_code, 409)
        self.assertFalse(BroadcastDelivery.objects.exists())
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.client.force_login(get_user_model().objects.create_superuser("另一管理员"))
        self.assertEqual(self.post(self.url, data).status_code, 409)

    def test_snapshot_batches_rollback_together_and_do_not_expand_after_submission(self):
        for number in range(11, 16):
            contact(self.bot, number)
        data = {**self.body, "confirmation": self.preview()["confirmation"]}
        with patch("botcore.bot.broadcasts.SNAPSHOT_BATCH_SIZE", 2):
            TelegramUser.objects.filter(telegram_id=11).update(is_active=False)
            self.assertEqual(self.post(self.url, data).status_code, 409)
            self.assertFalse(BroadcastDelivery.objects.exists())
            TelegramUser.objects.filter(telegram_id=11).update(is_active=True)
            self.assertEqual(self.post(self.url, data).json()["total"], 5)
            contact(self.bot, 16)
            self.assertEqual(self.post(self.url, data).json()["total"], 5)
        self.assertEqual(BroadcastDelivery.objects.count(), 5)

    def test_input_and_bot_checks(self):
        self.assertIsNone(self.preview()["confirmation"])
        for change in ({"text": " \n "}, {"text": "文" * 4097}, {"text": 3}, {"bot": True}, {"chat_id": 42}):
            self.assertEqual(self.post(self.preview_url, {**self.body, **change}).status_code, 400)
        self.assertEqual(self.post(self.url, self.body).status_code, 400)
        for changes in ({"enabled": False}, {"enabled": True, "telegram_id": 77}, {"token_ciphertext": ""}):
            TelegramBot.objects.filter(pk=self.bot.pk).update(**changes)
            self.assertEqual(self.post(self.preview_url, self.body).status_code, 409)

    def test_staff_superuser_csrf_and_modules(self):
        self.client.logout()
        self.assertEqual(self.post(self.preview_url, self.body).status_code, 401)
        with override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False, DEBUG=True):
            self.assertNotIn("broadcasts.manage", self.client.get("/api/backoffice/session/").json()["capabilities"])
            self.assertEqual(self.post(self.preview_url, self.body).status_code, 401)
        for role in ("is_staff", "is_superuser"):
            self.client.force_login(get_user_model().objects.create_user(role, **{role: True}))
            self.assertEqual(self.post(self.url, {}).status_code, 403)
            self.assertEqual(self.client.get(self.url, {"bot": self.bot.pk}).status_code, 403)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.admin)
        self.assertEqual(self.post(self.preview_url, self.body).status_code, 403)
        session = self.client.get("/api/backoffice/session/").json()
        self.assertIn("broadcasts.manage", session["capabilities"])
        self.client.credentials(HTTP_X_CSRFTOKEN=session["csrf_token"])
        contact(self.bot, 110)
        job = self.post(self.url, {**self.body, "confirmation": self.preview()["confirmation"]})
        self.assertEqual(job.status_code, 201, job.content)
        query = {"bot": self.bot.pk}
        for telegram, broadcasts in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(telegram=telegram, broadcasts=broadcasts):
                ModuleSwitch.objects.update_or_create(pk="telegram", defaults={"enabled": telegram})
                ModuleSwitch.objects.update_or_create(pk="broadcasts", defaults={"enabled": broadcasts})
                expected = 200 if telegram and broadcasts else 403
                self.assertEqual(self.post(self.preview_url, self.body).status_code, expected)
                self.assertEqual(self.client.get(self.url, query).status_code, expected)
                pending = self.client.get(reverse("broadcast-pending"), query)
                self.assertEqual(pending.status_code, 200)
                self.assertEqual(pending.json()["results"], [job.json()])

    def _cancel_in_flight(self, *, pending, limited):
        for index in range(pending + 1):
            contact(self.bot, 110 + index)
        payload = {**self.body, "confirmation": self.preview()["confirmation"]}
        job = self.post(self.url, payload).json()
        queue = reverse("broadcast-pending")
        cancel = reverse("broadcast-cancel", args=[job["request_id"]])
        query = {"bot": self.bot.pk}

        def in_flight(*args):
            self.assertTrue(set_module("broadcasts", enabled=False, version=0))
            row, = self.client.get(queue, query).json()["results"]
            self.assertEqual((row["request_id"], row["pending"], row["sending"]), (job["request_id"], pending, 1))
            result = self.post(cancel, query).json()
            self.assertIsNotNone(result["cancelled_at"])
            self.assertEqual((result["pending"], result["sending"], result["cancelled"]), (0, 1, pending))
            self.assertEqual(self.client.get(queue, query).json()["count"], 0)
            if limited:
                raise TelegramRateLimited(5)
            return 71

        with patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport") as transport:
            fake = transport.return_value
            fake.get_me.return_value = TelegramBotIdentity(42, "测试", None)
            fake.send_message_with_id.side_effect = in_flight
            deliver_broadcast_batch(stopping=lambda: False)
            self.assertTrue(set_module("broadcasts", enabled=True, version=1))
            with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(minutes=6)):
                deliver_broadcast_batch(stopping=lambda: False)
            fake.send_message_with_id.assert_called_once()
        rows = list(BroadcastDelivery.objects.order_by("chat_id").values_list("status", flat=True))
        self.assertEqual(rows, ["cancelled" if limited else "sent"] + ["cancelled"] * pending)

    def test_sending_only_can_stop_retry_after_rate_limit(self):
        self._cancel_in_flight(pending=0, limited=True)

    def test_cancelling_mixed_batch_keeps_accepted_delivery_and_cancels_pending(self):
        self._cancel_in_flight(pending=1, limited=False)

    def test_paused_queue_is_bulk_only_and_cancellation_keeps_operator_and_target_checks(self):
        receiver = contact(self.bot, 110)
        query = {"bot": self.bot.pk}
        private = dict(self.body, user=receiver.user_id, operator_id=self.admin.pk)
        enqueue_private_message(**private, confirmation=preview_private_message(**private)["confirmation"])
        job = self.post(self.url, {**self.body, "confirmation": self.preview()["confirmation"]}).json()
        cancel = reverse("broadcast-cancel", args=[job["request_id"]])
        queue = reverse("broadcast-pending")
        ModuleSwitch.objects.update_or_create(key="broadcasts", defaults={"enabled": False, "version": 1})
        with patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport") as transport:
            self.assertEqual(self.client.get(self.url, query).status_code, 403)
            self.assertEqual(self.post(self.preview_url, self.body).status_code, 403)
            self.assertEqual(self.post(self.url, self.body).status_code, 403)
            self.assertEqual(self.client.get(queue).status_code, 400)
            self.assertEqual(self.client.get(queue, {"bot": self.bot.pk + 1}).json()["count"], 0)
            self.assertEqual(self.client.get(queue, query).json()["results"], [job])
            self.assertEqual(self.post(cancel, {"bot": self.bot.pk + 1}).status_code, 404)
            self.assertEqual(self.post(cancel, {**query, "user": receiver.user_id}).status_code, 403)
            self.client.logout()
            self.assertEqual(self.client.get(queue, query).status_code, 401)
            self.assertEqual(self.post(cancel, query).status_code, 401)
            self.client.force_login(get_user_model().objects.create_user("只读", is_staff=True))
            self.assertEqual(self.client.get(queue, query).status_code, 403)
            self.assertEqual(self.post(cancel, query).status_code, 403)
            self.client = APIClient(enforce_csrf_checks=True)
            self.client.force_login(self.admin)
            self.assertEqual(self.post(cancel, query).status_code, 403)
            token = self.client.get("/api/backoffice/session/").json()["csrf_token"]
            self.client.credentials(HTTP_X_CSRFTOKEN=token)
            for _ in range(2):
                response = self.post(cancel, query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["cancelled"], 1)
                self.assertEqual(self.client.get(queue, query).json()["count"], 0)
            private_row = BroadcastDelivery.objects.get(broadcast__private_user_id=receiver.user_id)
            self.assertEqual(private_row.status, "pending")
            self.assertTrue(OperationLog.objects.filter(resource="broadcasts", action="cancel").exists())
            transport.assert_not_called()


class BroadcastWorkerTests(TestCase):
    def setUp(self):
        simulate_delivery_worker(self)
        self.bot = create_bot()
        self.operator = get_user_model().objects.create_superuser("管理员").pk
        for chat_id in (100, 101, 102):
            contact(self.bot, chat_id)
        args = dict(bot=self.bot.pk, text="合成消息", operator_id=self.operator)
        self.job, _ = enqueue_broadcast(**args, confirmation=preview_broadcast(**args)["confirmation"])
        self.transport = self.enterContext(patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport"))
        self.fake = self.transport.return_value
        self.fake.get_me.return_value = TelegramBotIdentity(42, "机器人", None)
        self.send = self.fake.send_message_with_id

    def batch(self):
        return deliver_broadcast_batch(stopping=lambda: False)

    def statuses(self):
        return list(self.job.deliveries.order_by("chat_id").values_list("status", flat=True))

    def cancel(self):
        cancel_broadcast(request_id=self.job.request_id, bot=self.bot.pk, operator_id=self.operator)

    def test_partial_failures_are_isolated_and_not_resent(self):
        self.send.side_effect = [TelegramReplyRejected(403), TimeoutError("敏感信息"), 6]
        result = self.batch()
        self.assertEqual((result["failed"], result["unknown"], result["sent"]), (1, 1, 1))
        self.batch()
        self.assertEqual(self.statuses(), ["failed", "unknown", "sent"])
        self.assertEqual(self.send.call_args_list, [call(n, "合成消息") for n in (100, 101, 102)])
        self.fake.get_me.assert_called_once()

    def test_failed_check_never_requeues_another_recipient_with_the_same_deadline(self):
        now = timezone.now()
        until = now + LEASE_DURATION
        self.job.deliveries.filter(chat_id=101).update(status="sending", sending_until=until)
        self.job.deliveries.filter(chat_id=102).update(status="unknown")

        def stopping():
            if self.job.deliveries.filter(chat_id=100, status="sending", sending_until=until).exists():
                raise OperationalError("模块读取失败")
            return False

        with patch("django.utils.timezone.now", return_value=now), self.assertRaises(OperationalError):
            deliver_broadcast_batch(stopping=stopping)
        self.send.assert_not_called()
        self.assertEqual(self.statuses(), ["pending", "sending", "unknown"])
        with patch("django.utils.timezone.now", return_value=until):
            self.batch()
            self.batch()
        self.assertEqual(self.statuses(), ["sent", "unknown", "unknown"])
        self.send.assert_called_once_with(100, "合成消息")

    def test_network_closes_during_probe_or_before_send_preserves_pending(self):
        self.fake.get_me.side_effect = TelegramNetworkDisabled()
        self.batch()
        self.assertEqual(self.statuses(), ["pending"] * 3)
        self.fake.get_me.side_effect = None
        self.send.side_effect = TelegramNetworkDisabled()
        self.batch()
        self.assertEqual(self.statuses(), ["pending"] * 3)
        self.assertFalse(self.job.deliveries.exclude(sending_until=None).exists())
        self.job.refresh_from_db()
        self.assertIsNone(self.job.retry_at)
        self.send.side_effect = None
        self.assertEqual(self.batch()["sent"], 3)

    def test_network_closes_at_send_and_cancellation_wins(self):
        def disabled(*args):
            self.cancel()
            raise TelegramNetworkDisabled()
        self.send.side_effect = disabled
        self.batch()
        self.assertEqual(self.statuses(), ["cancelled"] * 3)
        self.send.assert_called_once()

    def test_cancel_during_send_and_concurrent_claim(self):
        def callback(*args):
            self.assertEqual(self.statuses(), ["sending", "pending", "pending"])
            self.cancel()
            self.batch()
            return 1
        self.send.side_effect = callback
        self.batch()
        self.send.assert_called_once()
        self.assertEqual(self.statuses(), ["sent", "cancelled", "cancelled"])

    def test_rate_limit_defers_other_messages_and_can_resume(self):
        self.send.side_effect = TelegramRateLimited(81)
        now = timezone.now()
        self.assertEqual(self.batch()["deferred"], 1)
        self.batch()
        self.send.assert_called_once()
        self.bot.refresh_from_db()
        self.assertGreaterEqual(self.bot.private_support_retry_at, now + timedelta(seconds=81))
        self.assertEqual(self.statuses(), ["pending"] * 3)
        self.send.side_effect = None
        with patch("django.utils.timezone.now", return_value=now + timedelta(seconds=90)):
            self.assertEqual(self.batch()["sent"], 3)

    def test_cancel_while_limited_does_not_restore_pending(self):
        def limited(*args):
            self.cancel()
            raise TelegramRateLimited(5)
        self.send.side_effect = limited
        self.batch()
        self.assertEqual(self.statuses(), ["cancelled"] * 3)

    def test_identity_probe_failure_and_credential_change_cannot_send(self):
        self.fake.get_me.side_effect = TimeoutError()
        self.assertEqual(self.batch()["deferred"], 1)
        TelegramBroadcast.objects.update(retry_at=None)
        self.fake.get_me.side_effect = None
        self.fake.get_me.return_value = TelegramBotIdentity(51, "其他", None)
        self.assertEqual(self.batch()["deferred"], 1)
        TelegramBroadcast.objects.update(retry_at=None)

        def change():
            TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text("98:replacement"))
            return TelegramBotIdentity(42, "原身份", None)
        self.fake.get_me.side_effect = change
        self.batch()
        self.send.assert_not_called()
        self.assertEqual(self.statuses(), ["pending"] * 3)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=98)
        self.batch()
        self.assertEqual(self.statuses(), ["cancelled"] * 3)

    def test_identity_temporarily_missing_defers_until_polling_confirms_it_again(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=None)
        self.assertEqual(self.batch()["deferred"], 1)
        self.assertEqual(self.statuses(), ["pending"] * 3)
        TelegramBroadcast.objects.update(retry_at=None)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=42)
        self.assertEqual(self.batch()["sent"], 3)

    def test_expired_sends_never_retry_and_inactive_recipients_are_skipped(self):
        self.job.deliveries.filter(chat_id=100).update(status="sending", sending_until=timezone.now())
        TelegramUser.objects.filter(telegram_id=101).update(is_active=False)
        self.batch()
        self.assertEqual(self.statuses(), ["unknown", "cancelled", "sent"])
        self.send.assert_called_once_with(102, "合成消息")

    def test_command_gate_module_and_stop_between_sends(self):
        with patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="1"):
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            errors = StringIO()
            call_command("process_private_messages", "--once", stdout=StringIO(), stderr=errors)
            self.assertIn("模块管理", errors.getvalue())
            self.transport.assert_not_called()
            self.assertEqual(self.statuses(), ["pending"] * 3)
            self.assertTrue(set_module("telegram", enabled=True, version=1))
            self.assertTrue(set_module("broadcasts", enabled=False, version=0))
            call_command("process_private_messages", "--once", stdout=StringIO())
            self.transport.assert_not_called()
            self.assertTrue(set_module("broadcasts", enabled=True, version=1))
            self.send.side_effect = lambda *_: set_module("broadcasts", enabled=False, version=2)
            output = StringIO()
            call_command("process_private_messages", "--once", stdout=output)
            self.assertIn("队列=消息群发", output.getvalue())
            self.assertNotIn("合成消息", output.getvalue())
            self.assertEqual(self.statuses(), ["sent", "pending", "pending"])


class BroadcastReservationTests(TransactionTestCase):
    """领取已独立提交后，区分发送前失败和结果未知。"""

    def setUp(self):
        simulate_delivery_worker(self)
        bot = create_bot()
        self.user_id = contact(bot, 111).user_id
        self.args = dict(bot=bot.pk, operator_id=get_user_model().objects.create_superuser("测试").pk, text="合成消息")
        transport = self.enterContext(patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport"))
        transport.return_value.get_me.return_value = TelegramBotIdentity(42, "测试", None)
        self.send = transport.return_value.send_message_with_id

    def enqueue(self, *, private=False):
        if private:
            args = dict(self.args, user=self.user_id)
            enqueue_private_message(**args, confirmation=preview_private_message(**args)["confirmation"])
        else:
            enqueue_broadcast(**self.args, confirmation=preview_broadcast(**self.args)["confirmation"])
        return BroadcastDelivery.objects.get()

    def check_module_failure(self, *, private):
        row = self.enqueue(private=private)
        location = "botcore.bot.broadcast_delivery" if private else "botcore.management.commands.process_private_messages"

        def read_modules(*keys):
            if BroadcastDelivery.objects.filter(pk=row.pk, status="sending").exists():
                raise OperationalError("模块读取失败")
            return module_revision(*keys)

        with patch(f"{location}.module_revision", side_effect=read_modules):
            with self.assertRaisesRegex(OperationalError, "模块读取失败"):
                PrivateWorker()._tick(None, "broadcast", Event(), show_empty=False, once=True)
        self.send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertIsNone(row.sending_until)
        self.assertIsNone(row.broadcast.retry_at)
        for _ in range(2):
            deliver_broadcast_batch(stopping=lambda: False)
        self.send.assert_called_once_with(111, "合成消息")

    def test_broadcast_module_read_failure_before_send_releases_claim(self):
        self.check_module_failure(private=False)

    def test_private_module_read_failure_before_send_releases_claim(self):
        self.check_module_failure(private=True)

    def test_concurrent_cancel_wins_before_failed_check_releases_claim(self):
        row = self.enqueue()
        job = row.broadcast

        def cancel():
            try:
                cancel_broadcast(request_id=job.request_id, bot=job.bot_id, operator_id=self.args["operator_id"])
            finally:
                connections.close_all()

        def stopping():
            row.refresh_from_db()
            if row.status == "sending":
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(cancel).result(timeout=10)
                raise OperationalError("模块读取失败")
            return False

        with self.assertRaisesRegex(OperationalError, "模块读取失败"):
            deliver_broadcast_batch(stopping=stopping)
        row.refresh_from_db()
        self.assertEqual(row.status, "cancelled")
        self.assertIsNone(row.sending_until)
        self.send.assert_not_called()

    def test_failed_check_cannot_release_replaced_lease(self):
        row = self.enqueue()
        replacement = timezone.now() + LEASE_DURATION * 2

        def stopping():
            if BroadcastDelivery.objects.filter(pk=row.pk, status="sending").update(sending_until=replacement):
                raise OperationalError("模块读取失败")
            return False

        with self.assertRaises(OperationalError):
            deliver_broadcast_batch(stopping=stopping)
        row.refresh_from_db()
        self.assertEqual((row.status, row.sending_until), ("sending", replacement))
        self.send.assert_not_called()

    def test_release_failure_leaves_reservation_for_expiry_without_resend(self):
        row = self.enqueue()

        def stopping():
            row.refresh_from_db()
            if row.status == "sending":
                raise OperationalError("模块读取失败")
            return False

        with patch("botcore.bot.broadcast_delivery.reserve_sqlite_write", side_effect=OperationalError("归还失败")):
            with self.assertRaisesRegex(OperationalError, "归还失败"):
                deliver_broadcast_batch(stopping=stopping)
        row.refresh_from_db()
        self.assertEqual(row.status, "sending")
        with patch("django.utils.timezone.now", return_value=row.sending_until):
            self.assertEqual(deliver_broadcast_batch(stopping=lambda: False)["unknown"], 1)
        self.send.assert_not_called()

    def test_expired_claim_stays_unknown_after_failed_check(self):
        row = self.enqueue()
        now = timezone.now()

        def stopping():
            row.refresh_from_db()
            if row.status == "sending":
                clock.return_value = row.sending_until
                raise OperationalError("模块读取失败")
            return False

        with patch("django.utils.timezone.now", return_value=now) as clock:
            with self.assertRaises(OperationalError):
                deliver_broadcast_batch(stopping=stopping)
            self.assertEqual(deliver_broadcast_batch(stopping=lambda: False)["unknown"], 1)
        self.send.assert_not_called()

    def test_database_error_inside_send_never_auto_retries(self):
        row = self.enqueue()
        self.send.side_effect = OperationalError("发送结果不明")
        with self.assertRaises(OperationalError):
            deliver_broadcast_batch(stopping=lambda: False)
        row.refresh_from_db()
        self.assertEqual(row.status, "sending")
        with patch("django.utils.timezone.now", return_value=row.sending_until):
            self.assertEqual(deliver_broadcast_batch(stopping=lambda: False)["unknown"], 1)
            deliver_broadcast_batch(stopping=lambda: False)
        self.send.assert_called_once()


class BroadcastMigrationTests(TransactionTestCase):
    @staticmethod
    def restore():
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_backfill_needs_matching_private_evidence_and_preserves_welcome_flags(self):
        self.addCleanup(self.restore)
        old = [("botcore", "0050_modules_and_lightsail")]
        new = [("botcore", "0051_telegram_broadcasts")]
        apps = MigrationExecutor(connection).migrate(old).apps
        bot = apps.get_model("botcore", "TelegramBot").objects.create(name="测试", telegram_id=42)
        links = apps.get_model("botcore", "TelegramBotUser").objects
        apps.get_model("botcore", "TelegramBotButton").objects.create(
            bot=bot, placement="keyboard", text="帮助", module="menu",
        )
        markup = {"keyboard": [[{"text": "帮助"}]], "resize_keyboard": True}
        for number in range(1, 7):
            user = apps.get_model("botcore", "TelegramUser").objects.create(telegram_id=number)
            digest = _keyboard_digest(42 if number == 5 else 43, markup) if number >= 5 else "legacy"
            links.create(bot=bot, user=user, private_seen=True, keyboard_digest=digest)
            if number in (2, 3):
                apps.get_model("botcore", "ShopAccount").objects.create(
                    bot=bot, user=user, telegram_bot_id=42 if number == 2 else 43,
                )
        apps.get_model("botcore", "PrivateSupportTask").objects.create(
            bot=bot, telegram_bot_id=42, actor_chat_id=4, chat_id=1, kind="forward", receipt_id=1,
        )
        for _ in range(2):
            MigrationExecutor(connection).migrate(new)
            self.assertEqual(list(TelegramBotUser.objects.order_by("pk").values_list(
                "private_telegram_bot_id", flat=True,
            )), [None, 42, None, 42, 42, None])
            MigrationExecutor(connection).migrate(old)
            self.assertEqual(links.filter(private_seen=True).count(), 6)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentBroadcastTests(TransactionTestCase):
    @skipUnless(connection.vendor == "mysql", "核对 InnoDB 实际加锁顺序。")
    def test_submission_and_pause_lock_the_same_operator_before_modules(self):
        operator = get_user_model().objects.create_superuser("群发管理员")
        bot = create_bot()
        contact(bot, 111)
        pulse("process_private_messages")
        args = dict(bot=bot.pk, operator_id=operator.pk, text="核对锁顺序")
        args["confirmation"] = preview_broadcast(**args)["confirmation"]
        locks = []

        def observe(execute, sql, params, many, context):
            # 缺行时首次写入也会加锁。同一行后续的锁定读保持原有次序。
            if "FOR UPDATE" in sql or sql.startswith("INSERT"):
                if ModuleSwitch._meta.db_table in sql:
                    locks.append(params[0])
                elif "FOR UPDATE" in sql and get_user_model()._meta.db_table in sql:
                    locks.append("operator")
                elif "FOR UPDATE" in sql and TelegramBot._meta.db_table in sql:
                    locks.append("bot")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(observe):
            _, created = enqueue_broadcast(**args)
        self.assertTrue(created)
        self.assertEqual(list(dict.fromkeys(locks)), ["operator", "bot", "telegram", "broadcasts"])

        locks.clear()
        with connection.execute_wrapper(observe):
            saved = set_module_for_operator("broadcasts", enabled=False, version=0, operator_id=operator.pk)
        self.assertTrue(saved)
        self.assertEqual(list(dict.fromkeys(locks)), ["operator", "broadcasts"])

    def _assert_pause_waits_for_batch(self, *, private, version):
        sender = get_user_model().objects.create_superuser("提交管理员")
        operator = get_user_model().objects.create_superuser("暂停管理员")
        bot = create_bot()
        target = contact(bot, 111)
        if version:
            ModuleSwitch.objects.create(pk="broadcasts", enabled=True, version=version)
        else:
            self.assertFalse(ModuleSwitch.objects.filter(pk="broadcasts").exists())
        pulse("process_private_messages")
        args = dict(bot=bot.pk, operator_id=sender.pk, text="待核对通知")
        if private:
            args["user"] = target.user_id
        preview = preview_private_message if private else preview_broadcast
        enqueue = enqueue_private_message if private else enqueue_broadcast
        args["confirmation"] = preview(**args)["confirmation"]

        def pause_and_check(pk):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")
                saved = set_module_for_operator("broadcasts", enabled=False, version=version, operator_id=operator.pk)
                visible = TelegramBroadcast.objects.filter(pk=pk, deliveries__status="pending").exists()
                return saved, visible
            finally:
                connections.close_all()

        # 保持提交事务的最后一个窗口，不能让另一位管理员先停用、读到空队列。
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                job, created = enqueue(**args)
                self.assertTrue(created)
                with self.assertRaises(OperationalError) as blocked:
                    result = pool.submit(pause_and_check, job.pk).result(timeout=20)
                    self.fail(f"暂停提前完成，保存与可见性为 {result}")
                self.assertEqual(blocked.exception.args[0], 1205)
            self.assertEqual(pool.submit(pause_and_check, job.pk).result(timeout=20), (True, True))
        self.assertEqual(ModuleSwitch.objects.get(pk="broadcasts").version, version + 1)
        self.assertFalse(broadcast_ready())
        self.assertEqual(BroadcastDelivery.objects.get().status, "pending")

    @skipUnless(connection.vendor == "mysql", "验证 MySQL READ COMMITTED 的首次暂停。")
    def test_first_pause_waits_for_bulk_submission_to_commit(self):
        self._assert_pause_waits_for_batch(private=False, version=0)

    @skipUnless(connection.vendor == "mysql", "验证 MySQL 私聊对群发模块的依赖。")
    def test_existing_broadcast_pause_waits_for_private_submission_to_commit(self):
        self._assert_pause_waits_for_batch(private=True, version=3)

    def test_simultaneous_confirmations_and_workers(self):
        simulate_delivery_worker(self)
        bot = create_bot()
        contact(bot, 111)
        args = dict(bot=bot.pk, operator_id=get_user_model().objects.create_superuser("并发").pk, text="通知")
        args["confirmation"] = preview_broadcast(**args)["confirmation"]

        def run_twice(operation):
            def run():
                try:
                    return operation()
                finally:
                    connections.close_all()
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(lambda _: run(), range(2)))

        barrier = Barrier(2, timeout=10)

        def enqueue():
            barrier.wait()
            return enqueue_broadcast(**args)[1]
        self.assertCountEqual(run_twice(enqueue), [True, False])
        with patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport") as transport:
            def profile():
                barrier.wait()
                return TelegramBotIdentity(42, "测试", None)
            transport.return_value.get_me.side_effect = profile
            run_twice(lambda: deliver_broadcast_batch(stopping=lambda: False))
            transport.return_value.send_message_with_id.assert_called_once_with(111, "通知")
        self.assertEqual(BroadcastDelivery.objects.get().status, "sent")
