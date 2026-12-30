import json
from datetime import timedelta
from io import StringIO
import threading
from threading import Event
from unittest.mock import Mock, call, patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from botcore.bot import private_support_delivery
from botcore.bot.private_support_delivery import (
    LOOKUP_UNAVAILABLE,
    PrivateSupportDelivery,
    cleanup_expired_reply_links,
    cleanup_expired_support_tasks,
)
from botcore.bot.transport import (
    TelegramBotAPITransport, TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected,
)
from botcore.crypto import encrypt_text
from botcore.management.commands.process_private_messages import Command
from botcore.models import BotSupportSettings, PrivateSupportTask, SupportReplyLink, TelegramBot
from botcore.modules import set_module
from botcore import network_health


Kind = PrivateSupportTask.Kind
Status = PrivateSupportTask.Status


class PrivateSupportDeliveryTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.enterContext(patch("botcore.bot.private_support_delivery.timezone.now", side_effect=lambda: self.now))
        self.token = "101:synthetic-support-token"
        self.bot = TelegramBot.objects.create(
            name="Support bot", enabled=True, token_ciphertext=encrypt_text(self.token),
        )
        self.settings = BotSupportSettings.objects.create(
            bot=self.bot, telegram_bot_id=101, admin_chat_ids=["6021", "6022"],
        )
        self.user = 9876542301
        self.transport = Mock()
        self.transport.get_me.return_value = TelegramBotIdentity(101, "Support bot", None)
        self.transport.send_message_with_id.side_effect = [300, 310, 320, 330]
        self.transport.copy_message.side_effect = [301, 311, 321, 331]
        self.factory = Mock(return_value=self.transport)
        self.lookup = Mock(return_value={"text": "链上查询结果", "reply_markup": None})
        self.delivery = PrivateSupportDelivery(self.factory, self.lookup)

    def enqueue(self, kind=Kind.FORWARD, chat_id=6021, actor=None, receipt_id=1, **fields):
        return PrivateSupportTask.objects.create(
            bot=self.bot, telegram_bot_id=101, receipt_id=receipt_id, kind=kind, chat_id=chat_id,
            actor_chat_id=self.user if actor is None else actor, next_attempt_at=self.now,
            **{"source_message_id": 60, "payload": {"content_type": "photo", "label": "测试用户"}, **fields},
        )

    def batch(self, *, lookup=False):
        return self.delivery.deliver_batch(lookup_lane=lookup, stopping=lambda: False)

    def test_success_links_actual_header_and_copy_and_emits_one_user_notice(self):
        first = self.enqueue()
        second = self.enqueue(chat_id=6022)
        self.assertEqual(self.batch()["sent"], 2)
        self.transport.get_me.assert_called_once()
        self.assertEqual(set(SupportReplyLink.objects.values_list(
            "admin_chat_id", "admin_message_id", "user_chat_id", "user_message_id", "forward_task_id",
        )), {
            (6021, 300, self.user, 60, first.pk), (6021, 301, self.user, 60, first.pk),
            (6022, 310, self.user, 60, second.pk), (6022, 311, self.user, 60, second.pk),
        })
        self.transport.copy_message.assert_any_call(6021, self.user, 60, reply_to_message_id=300)
        markup = self.transport.send_message_with_id.call_args_list[0].args[2]
        self.assertEqual(markup["inline_keyboard"][0][0], {
            "text": "回复用户", "callback_data": f"support:reply:{first.reference.hex}",
        })
        self.assertEqual(PrivateSupportTask.objects.filter(kind=Kind.NOTICE).count(), 1)
        self.assertEqual(self.batch()["sent"], 1)
        self.transport.send_message.assert_called_once_with(self.user, "已转发给管理员。")
        self.assertEqual(self.batch()["sent"], 0)
        self.assertFalse(PrivateSupportTask.objects.exclude(payload={}).exists())

    def test_network_disabled_before_copy_preserves_header_and_returns_attempt(self):
        task = self.enqueue()
        self.transport.copy_message.side_effect = [TelegramNetworkDisabled(), 301]
        self.assertEqual(self.batch()["skipped"], 1)
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.header_message_id, task.lease_id), (Status.PENDING, 0, 300, None))
        self.assertEqual(self.batch()["sent"], 1)
        self.transport.send_message_with_id.assert_called_once()

    def test_copy_retry_reuses_confirmed_header_and_competing_claim_does_not_send(self):
        task = self.enqueue()
        competing = PrivateSupportDelivery(self.factory, self.lookup)

        def copy(*args, **kwargs):
            self.assertEqual(competing.deliver_batch(lookup_lane=False, stopping=lambda: False)["sent"], 0)
            raise TimeoutError

        self.transport.copy_message.side_effect = copy
        self.assertEqual(self.batch()["retried"], 1)
        task.refresh_from_db()
        self.assertEqual(task.header_message_id, 300)
        self.assertEqual(task.next_attempt_at, self.now + timedelta(seconds=30))
        self.assertIsNone(task.lease_id)
        self.assertFalse(SupportReplyLink.objects.exists())
        self.assertFalse(PrivateSupportTask.objects.filter(kind=Kind.NOTICE).exists())

        self.now = task.next_attempt_at
        self.transport.copy_message.side_effect = None
        self.transport.copy_message.return_value = 301
        self.assertEqual(self.batch()["sent"], 1)
        self.transport.send_message_with_id.assert_called_once()
        self.assertEqual(SupportReplyLink.objects.count(), 2)

    def test_mysql_stale_claim_cannot_replace_an_active_lease_during_send(self):
        task = self.enqueue(kind=Kind.NOTICE, payload={"text": "联调通知"})
        competing = PrivateSupportDelivery(self.factory, self.lookup)
        interleaved = False

        def race(execute, sql, params, many, context):
            nonlocal interleaved
            if interleaved or not sql.startswith("UPDATE"):
                return execute(sql, params, many, context)
            interleaved = True

            # 另一进程先领到任务，在其发送期间执行本进程已编译的领取语句。
            def send(*args):
                self.transport.send_message.side_effect = None
                execute(sql, params, many, context)

            self.transport.send_message.side_effect = send
            competing.deliver_batch(lookup_lane=False, stopping=lambda: False)

        with patch.object(connection.features, "update_can_self_select", False), connection.execute_wrapper(race):
            result = self.batch()
        self.assertTrue(interleaved)
        self.transport.send_message.assert_called_once_with(6021, "联调通知")
        self.assertEqual(result["skipped"], 1)
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.lease_id), (Status.SENT, 1, None))

    def test_mysql_final_reservation_checks_admin_at_write_time(self):
        self.enqueue()
        revoked = False

        def revoke(execute, sql, params, many, context):
            nonlocal revoked
            if not revoked and self.transport.get_me.called and sql.startswith("UPDATE"):
                revoked = True
                BotSupportSettings.objects.filter(pk=self.settings.pk).update(admin_chat_ids=["6022"])
            return execute(sql, params, many, context)

        with patch.object(connection.features, "update_can_self_select", False), connection.execute_wrapper(revoke):
            result = self.batch()
        self.assertTrue(revoked)
        self.transport.send_message_with_id.assert_not_called()
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.batch()["cancelled"], 1)

    def test_failure_notice_waits_until_all_forward_destinations_fail(self):
        first = self.enqueue()
        second = self.enqueue(chat_id=6022)
        PrivateSupportTask.objects.filter(pk=second.pk).update(
            lease_id=uuid4(), lease_until=self.now + timedelta(seconds=20),
        )
        self.transport.send_message_with_id.side_effect = TelegramReplyRejected(403)
        self.assertEqual(self.batch()["failed"], 1)
        first.refresh_from_db()
        self.assertEqual(first.status, Status.FAILED)
        self.assertFalse(PrivateSupportTask.objects.filter(kind=Kind.NOTICE).exists())
        self.now += timedelta(seconds=21)
        self.assertEqual(self.batch()["failed"], 1)
        notice = PrivateSupportTask.objects.get(kind=Kind.NOTICE)
        self.assertEqual(notice.chat_id, self.user)
        self.assertIn("暂时无法联系", notice.payload["text"])
        self.assertFalse(SupportReplyLink.objects.exists())

    def test_allowlist_is_checked_again_between_header_and_copy(self):
        task = self.enqueue()

        def send_header(*args):
            BotSupportSettings.objects.filter(pk=self.settings.pk).update(admin_chat_ids=["6022"])
            return 300

        self.transport.send_message_with_id.side_effect = send_header
        self.assertEqual(self.batch()["cancelled"], 1)
        self.transport.copy_message.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.status, Status.CANCELLED)
        self.assertFalse(SupportReplyLink.objects.exists())

    def test_final_reservation_cannot_use_a_revoked_allowlist_snapshot(self):
        task = self.enqueue()
        reserve = private_support_delivery._reserve

        def change_allowlist_before_reservation(*args, **kwargs):
            if not kwargs["new_attempt"]:
                BotSupportSettings.objects.filter(pk=self.settings.pk).update(admin_chat_ids=["6022"])
            return reserve(*args, **kwargs)

        with patch.object(private_support_delivery, "_reserve", side_effect=change_allowlist_before_reservation):
            self.assertEqual(self.batch()["skipped"], 1)
        self.transport.get_me.assert_called_once()
        self.transport.send_message_with_id.assert_not_called()
        self.transport.copy_message.assert_not_called()
        self.assertEqual(self.batch()["cancelled"], 1)
        task.refresh_from_db()
        self.assertEqual(task.status, Status.CANCELLED)

    def test_reply_quotes_original_and_receipt_requires_admin_scope(self):
        self.enqueue(kind=Kind.REPLY, chat_id=self.user, actor=6021, target_message_id=39)
        self.assertEqual(self.batch()["sent"], 1)
        self.transport.copy_message.assert_called_once_with(self.user, 6021, 60, reply_to_message_id=39)
        notice = PrivateSupportTask.objects.get(kind=Kind.NOTICE)
        self.assertEqual((notice.chat_id, notice.actor_chat_id, notice.payload["text"]), (6021, 6021, "回复已发送。"))
        BotSupportSettings.objects.filter(pk=self.settings.pk).update(admin_chat_ids=["6022"])
        self.assertEqual(self.batch()["cancelled"], 1)
        self.transport.send_message.assert_not_called()

    def test_token_change_during_get_me_never_sends_and_new_bot_cancels_old_task(self):
        task = self.enqueue()
        replacement = "202:synthetic-different-bot-token"

        def identity():
            TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text(replacement))
            return TelegramBotIdentity(101, "Support bot", None)

        self.transport.get_me.side_effect = identity
        self.assertEqual(self.batch()["deferred"], 1)
        task.refresh_from_db()
        self.assertEqual(task.status, Status.PENDING)
        self.assertEqual(task.attempts, 0)
        self.transport.get_me.side_effect = None
        self.transport.get_me.return_value = TelegramBotIdentity(202, "Different bot", None)
        self.assertEqual(self.batch()["cancelled"], 1)
        self.transport.send_message_with_id.assert_not_called()

    def test_lookup_has_separate_lane_and_reuses_persisted_reply_after_send_timeout(self):
        task = self.enqueue(kind=Kind.LOOKUP, chat_id=self.user, payload={"address": "Tsynthetic"})
        text = "🔔账户查询\nTsynthetic\n2 TRX"
        markup = {"inline_keyboard": [[{"text": "链上查询详情", "url": "https://example.com/address"}]]}
        entities = [
            {"type": "bold", "offset": 0, "length": 6},
            {"type": "code", "offset": 7, "length": 10},
            {"type": "text_link", "offset": 18, "length": 5, "url": "https://example.com/transaction"},
        ]
        self.lookup.return_value = {"text": text, "reply_markup": markup, "entities": entities}
        self.enqueue(receipt_id=2)
        self.assertEqual(self.batch()["sent"], 1)
        self.lookup.assert_not_called()
        self.transport.send_message.side_effect = TimeoutError
        self.assertEqual(self.batch(lookup=True)["retried"], 1)
        task.refresh_from_db()
        self.assertEqual(task.payload, {"rendered": self.lookup.return_value})
        self.assertEqual(task.attempts, 1)
        self.now = task.next_attempt_at
        self.transport.send_message.side_effect = None
        restarted = PrivateSupportDelivery(self.factory, self.lookup)
        self.assertEqual(restarted.deliver_batch(lookup_lane=True, stopping=lambda: False)["sent"], 1)
        self.lookup.assert_called_once_with("Tsynthetic")
        expected = call(self.user, text, markup, entities=entities)
        self.assertEqual(self.transport.send_message.call_args_list, [expected, expected])
        task.refresh_from_db()
        self.assertEqual(task.payload, {})

    def test_lookup_delivers_legacy_rendered_reply_without_entities(self):
        self.enqueue(
            kind=Kind.LOOKUP, chat_id=self.user,
            payload={"rendered": {"text": "链上查询结果", "reply_markup": None}},
        )
        self.assertEqual(self.batch(lookup=True)["sent"], 1)
        self.lookup.assert_not_called()
        self.transport.send_message.assert_called_once_with(self.user, "链上查询结果", None)

    def test_lookup_failure_persists_unavailable_reply_after_bounded_attempts(self):
        task = self.enqueue(kind=Kind.LOOKUP, chat_id=self.user, payload={"address": "Tsynthetic"})
        self.enqueue(receipt_id=2)
        self.lookup.side_effect = ValueError("Invalid TRON address lookup permission object")
        self.assertEqual(self.batch(lookup=True)["retried"], 1)
        self.assertEqual(self.batch()["sent"], 1)
        for attempt in range(1, 5):
            task.refresh_from_db()
            self.assertEqual(task.attempts, attempt)
            self.now = task.next_attempt_at
            self.assertEqual(self.batch(lookup=True)["retried"], 1)
        task.refresh_from_db()
        self.assertEqual(task.attempts, 0)
        self.assertEqual(task.payload["rendered"]["text"], LOOKUP_UNAVAILABLE)
        self.assertEqual(self.batch(lookup=True)["sent"], 1)
        self.assertEqual(self.lookup.call_count, 5)
        self.transport.send_message.assert_called_once_with(self.user, LOOKUP_UNAVAILABLE, None)

    def test_telegram_rate_limit_defers_both_lanes_without_exhausting_attempts(self):
        forward = self.enqueue()
        self.enqueue(kind=Kind.LOOKUP, chat_id=self.user, payload={"address": "Tsynthetic"})
        self.transport.get_me.side_effect = TelegramRateLimited(77)
        self.assertEqual(self.batch()["deferred"], 1)
        self.assertEqual(self.batch(lookup=True)["deferred"], 0)
        forward.refresh_from_db()
        self.bot.refresh_from_db()
        self.assertEqual(forward.attempts, 0)
        self.assertEqual(self.bot.private_support_retry_at, self.now + timedelta(seconds=77))
        self.lookup.assert_not_called()
        self.now += timedelta(seconds=77)
        self.transport.get_me.side_effect = None
        self.assertEqual(self.batch(lookup=True)["sent"], 1)

    def test_expired_links_are_removed_and_no_message_payload_is_retained(self):
        task = self.enqueue()
        self.assertEqual(self.batch()["sent"], 1)
        self.now += timedelta(days=7)
        self.assertEqual(cleanup_expired_reply_links(), 2)
        self.assertFalse(SupportReplyLink.objects.exists())
        task.refresh_from_db()
        self.assertEqual(task.payload, {})

    def test_cleanup_keeps_receipt_with_pending_sibling_and_unexpired_links(self):
        forward = self.enqueue()
        self.assertEqual(self.batch()["sent"], 1)
        self.assertEqual(self.batch()["sent"], 1)
        notice = PrivateSupportTask.objects.get(kind=Kind.NOTICE)
        sibling = self.enqueue(chat_id=6022)
        old_lookup = self.enqueue(
            kind=Kind.LOOKUP, chat_id=self.user, receipt_id=2, status=Status.FAILED, finished_at=self.now,
        )
        self.now += timedelta(days=7)
        self.assertEqual(cleanup_expired_support_tasks(), 1)
        self.assertFalse(PrivateSupportTask.objects.filter(pk=old_lookup.pk).exists())
        self.assertTrue(PrivateSupportTask.objects.filter(pk=notice.pk).exists())

        PrivateSupportTask.objects.filter(pk=sibling.pk).update(status=Status.FAILED, finished_at=notice.finished_at)
        SupportReplyLink.objects.filter(forward_task=forward).update(expires_at=self.now + timedelta(seconds=1))
        self.assertEqual(cleanup_expired_support_tasks(), 2)
        self.assertTrue(PrivateSupportTask.objects.filter(pk=forward.pk).exists())
        self.assertEqual(SupportReplyLink.objects.filter(forward_task=forward).count(), 2)
        self.now += timedelta(seconds=1)
        self.assertEqual(cleanup_expired_support_tasks(), 1)
        self.assertFalse(SupportReplyLink.objects.exists())

    def test_cleanup_limits_terminal_deletes_per_batch(self):
        for receipt in (1, 2, 3):
            self.enqueue(receipt_id=receipt, status=Status.CANCELLED, finished_at=self.now)
        self.now += timedelta(days=7)
        with patch.object(private_support_delivery, "CLEANUP_BATCH_SIZE", 2):
            self.assertEqual(cleanup_expired_support_tasks(), 2)
            self.assertEqual(PrivateSupportTask.objects.count(), 1)
            self.assertEqual(cleanup_expired_support_tasks(), 1)

    def test_command_preserves_pending_task_until_telegram_resumes(self):
        task = self.enqueue()
        self.enterContext(patch.object(private_support_delivery, "TelegramBotAPITransport", self.factory))
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        errors = StringIO()
        with patch(
            "botcore.management.commands.process_private_messages.PrivateSupportDelivery", wraps=PrivateSupportDelivery,
        ) as delivery:
            call_command("process_private_messages", "--once", stdout=StringIO(), stderr=errors)
        self.assertIn("模块管理", errors.getvalue())
        delivery.assert_not_called()
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.lease_id), (Status.PENDING, 0, None))

        self.assertTrue(set_module("telegram", enabled=True, version=1))
        with patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="0"):
            call_command("process_private_messages", "--once", stdout=StringIO())
        self.transport.send_message_with_id.assert_called_once()
        self.transport.copy_message.assert_called_once()
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.lease_id), (Status.SENT, 1, None))


class PrivateSupportCommandTests(TransactionTestCase):
    def test_once_processes_one_batch_per_lane(self):
        output = StringIO()
        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}),
            patch("botcore.management.commands.process_private_messages.PrivateSupportDelivery") as delivery,
        ):
            delivery.return_value.deliver_batch.side_effect = [{"sent": 3}, {"sent": 5}]
            call_command("process_private_messages", "--once", stdout=output)
        calls = delivery.return_value.deliver_batch.call_args_list
        self.assertEqual([call.kwargs["lookup_lane"] for call in calls], [False, True])
        self.assertIn("队列=客服转发", output.getvalue())
        self.assertIn("队列=地址查询", output.getvalue())
        self.assertIn("队列=充值到账", output.getvalue())

    def test_lookup_waiting_does_not_block_the_relay_loop(self):
        stop = Event()
        lookup_started = Event()
        relay_finished = Event()

        def tick(delivery, lane, stopping, **options):
            if lane == "lookup":
                lookup_started.set()
                if not relay_finished.wait(2):
                    raise AssertionError("relay blocked by lookup")
                stopping.set()
            elif lane == "relay":
                if not lookup_started.wait(2):
                    raise AssertionError("lookup lane not started")
                relay_finished.set()

        command = Command()
        with patch.object(command, "_tick", side_effect=tick):
            command._supervise(stop, show_empty=False)
        self.assertTrue(relay_finished.is_set())
        self.assertTrue(stop.is_set())

    def test_final_stop_heartbeat_wins_over_a_late_broadcast_progress_pulse(self):
        stop = Event()
        broadcast_started = Event()
        release_broadcast = Event()
        stopped_reported = Event()
        pulse_states = []

        command = Command()

        def tick(delivery, lane, current_stop, **options):
            if lane != "broadcast":
                current_stop.wait(1)
                return
            broadcast_started.set()
            if not release_broadcast.wait(2):
                raise AssertionError("广播队列未收到释放信号")
            # 模拟群发批次已经通过 stop 检查，随后才完成最后一次进度上报。
            command._pulse(current_stop)

        original_pulse = network_health.pulse

        def observe_pulse(worker, **kwargs):
            if worker == "process_private_messages":
                pulse_states.append(kwargs.get("state", "running"))
            original_pulse(worker, **kwargs)
            if worker == "process_private_messages" and kwargs.get("state") == "stopped":
                stopped_reported.set()

        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}),
            patch.object(command, "_tick", side_effect=tick),
            patch("botcore.management.commands.process_private_messages.network_health.pulse", side_effect=observe_pulse),
        ):
            supervisor = threading.Thread(target=command._supervise, args=(stop,), kwargs={"show_empty": False})
            supervisor.start()
            self.assertTrue(broadcast_started.wait(2))
            stop.set()
            self.assertTrue(stopped_reported.wait(2))
            self.assertFalse(network_health.broadcast_ready())
            release_broadcast.set()
            supervisor.join(3)

        self.assertFalse(supervisor.is_alive())
        self.assertEqual(pulse_states, ["stopped", "stopped"])
        heartbeat = network_health.NetworkHeartbeat.objects.get(pk="process_private_messages")
        self.assertEqual(heartbeat.state, "stopped")
        self.assertFalse(network_health.broadcast_ready())

    def test_stop_keeps_broadcast_unready_while_another_lane_is_joining(self):
        stop = Event()
        broadcast_started = Event()
        relay_started = Event()
        release_broadcast = Event()
        late_pulse_done = Event()
        release_relay = Event()
        stopped_reported = Event()

        command = Command()

        def tick(delivery, lane, current_stop, **options):
            if lane == "broadcast":
                broadcast_started.set()
                if not release_broadcast.wait(2):
                    raise AssertionError("广播队列未收到释放信号")
                command._pulse(current_stop)
                late_pulse_done.set()
                return
            if lane == "relay":
                relay_started.set()
                if not release_relay.wait(2):
                    raise AssertionError("客服队列未收到释放信号")

        original_pulse = network_health.pulse

        def observe_pulse(worker, **kwargs):
            original_pulse(worker, **kwargs)
            if worker == "process_private_messages" and kwargs.get("state") == "stopped":
                stopped_reported.set()

        with (
            patch.dict("os.environ", {"ENABLE_TELEGRAM_NETWORK": "1"}),
            patch.object(command, "_tick", side_effect=tick),
            patch("botcore.management.commands.process_private_messages.network_health.pulse", side_effect=observe_pulse),
        ):
            supervisor = threading.Thread(target=command._supervise, args=(stop,), kwargs={"show_empty": False})
            supervisor.start()
            self.assertTrue(broadcast_started.wait(2))
            self.assertTrue(relay_started.wait(2))
            stop.set()
            self.assertTrue(stopped_reported.wait(2))
            self.assertFalse(network_health.broadcast_ready())

            release_broadcast.set()
            self.assertTrue(late_pulse_done.wait(2))
            # 另一个 lane 仍在 join，迟到的群发进度上报不能重新打开闸门。
            self.assertFalse(network_health.broadcast_ready())

            release_relay.set()
            supervisor.join(3)

        self.assertFalse(supervisor.is_alive())
        self.assertFalse(network_health.broadcast_ready())


class PrivateSupportTransportTests(TestCase):
    def test_copy_message_parses_message_id_and_quotes_when_original_is_available(self):
        transport = TelegramBotAPITransport("synthetic-token")
        with patch.object(transport, "_request", return_value={"message_id": 15}) as request:
            self.assertEqual(transport.copy_message(42, 43, 9, reply_to_message_id=7), 15)
        method, payload = request.call_args.args
        self.assertEqual(method, "copyMessage")
        self.assertEqual(payload["chat_id"], 42)
        self.assertEqual(payload["from_chat_id"], 43)
        self.assertEqual(payload["message_id"], 9)
        self.assertEqual(json.loads(payload["reply_parameters"]), {
            "message_id": 7, "allow_sending_without_reply": True,
        })

    def test_message_id_is_required_only_for_the_support_header(self):
        transport = TelegramBotAPITransport("synthetic-token")
        with patch.object(transport, "_request", return_value={}):
            self.assertIsNone(transport.send_message(42, "普通回复"))
            with self.assertRaisesMessage(ValueError, "Invalid Telegram message ID"):
                transport.send_message_with_id(42, "客服消息")
