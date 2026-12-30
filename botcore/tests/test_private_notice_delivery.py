"""离线验证私聊通知的授权边界、租约、重试和终态清理。"""

import os
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import TestCase
from django.utils import timezone

from botcore.crypto import encrypt_text
from botcore.management.commands.deliver_private_notices import Command
from botcore.models import ModuleSwitch, NetworkHeartbeat, TelegramBot
from botcore.modules import module_snapshot, set_module
from botcore.private_notices.delivery import LEASE_TIME, MAX_ATTEMPTS, deliver_due
from botcore.private_notices.models import NoticeChannel, NoticePreference, PrivateConnection, PrivateDelivery
from botcore.private_notices.providers import DeliveryError


class PrivateNoticeDeliveryTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="1"))
        self.send = self.enterContext(patch("botcore.private_notices.providers.send_notice"))
        self.now = timezone.now()
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.bot = TelegramBot.objects.create(name="测试机器人", telegram_id=10001, enabled=True)
        self.account = PrivateConnection.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, owner_id=9000000001,
            connection_hash="a" * 64, active=True,
        )
        self.route = NoticeChannel.objects.create(
            connection=self.account, channel="webhook", target=encrypt_text("synthetic-device"),
            enabled=True, enabled_at=self.now - timedelta(minutes=5),
        )

    def enqueue(self, **fields):
        data = {
            "route": self.route, "revision": self.route.revision, "created_at": self.now,
            "next_attempt_at": self.now, "body": encrypt_text("合成通知正文"),
        }
        return PrivateDelivery.objects.create(**{**data, **fields})

    def test_success_does_not_repeat_or_retain_body(self):
        task = self.enqueue()
        self.assertEqual(deliver_due()["sent"], 1)
        self.assertFalse(any(deliver_due().values()))
        self.send.assert_called_once_with(
            channel="webhook", target="synthetic-device", event_id=str(task.event_id),
            title="Telegram 私聊提醒", body="合成通知正文",
        )
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body, task.finished_at), ("sent", 1, "", self.now))
        self.assertIsNone(task.lease_id)
        self.assertIsNone(task.lease_until)

    def test_test_notice_skips_only_the_consent_flag(self):
        NoticeChannel.objects.update(enabled=False, enabled_at=None)
        self.enqueue()
        self.enqueue(is_test=True)
        self.enqueue(is_test=True, revision=uuid4())
        counts = deliver_due()
        self.assertEqual((counts["sent"], counts["cancelled"]), (1, 2))
        self.assertEqual(self.send.call_args.kwargs["title"], "私聊通知测试")
        PrivateConnection.objects.update(active=False)
        self.enqueue(is_test=True)
        self.assertEqual(deliver_due()["cancelled"], 1)
        self.send.assert_called_once()

    def test_bot_identity_and_message_lifetime_are_rechecked(self):
        self.enqueue(created_at=self.now - timedelta(hours=1))
        self.enqueue(created_at=self.now - timedelta(minutes=6))
        self.assertEqual(deliver_due()["cancelled"], 2)
        for change in ({"enabled": False}, {"enabled": True, "telegram_id": 99999}):
            TelegramBot.objects.filter(pk=self.bot.pk).update(**change)
            self.enqueue()
            self.assertEqual(deliver_due()["cancelled"], 1)
        self.assertFalse(PrivateDelivery.objects.exclude(body="").exists())
        self.send.assert_not_called()

    def test_revocation_at_final_database_write_prevents_call(self):
        task = self.enqueue()
        writes = 0

        def revoke(execute, sql, params, many, context):
            nonlocal writes
            if sql.startswith("UPDATE"):
                writes += 1
                if writes == 2:
                    # 模拟预扣次数的 SQL 已编译，此时另一进程撤销授权。
                    PrivateConnection.objects.update(active=False)
            return execute(sql, params, many, context)

        with patch.object(connection.features, "update_can_self_select", False), connection.execute_wrapper(revoke):
            self.assertEqual(deliver_due()["cancelled"], 1)
        self.send.assert_not_called()
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body), ("cancelled", 0, ""))

    def test_transient_failure_has_bounded_delays_and_preserves_event_identifier(self):
        task = self.enqueue()
        self.send.side_effect = DeliveryError("network_error", retryable=True)
        for delay in (30, 120, 300):
            self.assertEqual(deliver_due()["retried"], 1)
            self.assertFalse(any(deliver_due().values()))
            task.refresh_from_db()
            self.assertTrue(task.body.startswith("fernet:"))
            self.now += timedelta(seconds=delay)
            self.assertEqual(task.next_attempt_at, self.now)
        self.assertEqual(deliver_due()["failed"], 1)
        self.assertEqual(self.send.call_count, MAX_ATTEMPTS)
        self.assertEqual({call.kwargs["event_id"] for call in self.send.call_args_list}, {str(task.event_id)})
        task.refresh_from_db()
        self.assertEqual((task.status, task.error_code, task.body), ("failed", "network_error", ""))

    def test_paused_then_reenabled_channel_does_not_replay_retry(self):
        task = self.enqueue()
        self.send.side_effect = DeliveryError("rate_limited", retryable=True)
        self.assertEqual(deliver_due()["retried"], 1)
        NoticeChannel.objects.update(revision=uuid4())
        self.now += timedelta(seconds=30)
        self.assertEqual(deliver_due()["cancelled"], 1)
        self.send.assert_called_once()
        task.refresh_from_db()
        self.assertEqual(task.body, "")

    def test_private_master_switch_is_checked_even_for_an_existing_pending_task(self):
        self.enqueue()
        NoticePreference.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, owner_id=self.account.owner_id, rules={"private": "off"},
        )
        self.assertEqual(deliver_due()["cancelled"], 1)
        self.send.assert_not_called()

    def test_obsolete_bark_environment_cannot_cancel_an_authorized_delivery(self):
        os.environ["ENABLE_BARK_NETWORK"] = "0"
        NoticeChannel.objects.filter(pk=self.route.pk).update(channel="bark")
        self.enqueue()
        self.assertEqual(deliver_due()["sent"], 1)
        self.send.assert_called_once()

    def test_bark_module_pause_keeps_pending_notice_for_resume(self):
        ModuleSwitch.objects.create(pk="bark", enabled=True, version=1)
        NoticeChannel.objects.filter(pk=self.route.pk).update(channel="bark")
        task = self.enqueue()
        body = task.body
        ModuleSwitch.objects.filter(pk="bark").update(enabled=False, version=2)
        self.assertFalse(any(deliver_due().values()))
        task.refresh_from_db()
        self.assertEqual(task.status, "pending")
        self.assertEqual(task.body, body)
        self.send.assert_not_called()

    def test_paused_bark_does_not_take_the_only_slot_from_webhook(self):
        bark = NoticeChannel.objects.create(
            connection=self.account, channel="bark", target=encrypt_text("synthetic-bark"),
            enabled=True, enabled_at=self.now - timedelta(minutes=5),
        )
        first = self.enqueue(route=bark, revision=bark.revision)
        second = self.enqueue()
        third = self.enqueue()
        body = first.body
        # 第一轮模拟模块状态已读取，领取前暂停 Bark。第二轮直接读取暂停状态。
        with module_snapshot():
            ModuleSwitch.objects.create(pk="bark", enabled=False)
            self.assertEqual(deliver_due(limit=1)["sent"], 1)
        self.assertEqual(deliver_due(limit=1)["sent"], 1)
        first.refresh_from_db()
        self.assertEqual((first.status, first.attempts, first.body), ("pending", 0, body))
        self.assertIsNone(first.lease_id)
        self.assertIsNone(first.lease_until)
        ModuleSwitch.objects.filter(pk="bark").update(enabled=True, version=2)
        self.assertEqual(deliver_due(limit=1)["sent"], 1)
        self.assertFalse(any(deliver_due().values()))
        self.assertEqual(
            [(call.kwargs["channel"], call.kwargs["event_id"]) for call in self.send.call_args_list],
            [("webhook", str(second.event_id)), ("webhook", str(third.event_id)), ("bark", str(first.event_id))],
        )

    def test_pause_after_claim_keeps_unreserved_webhook_for_resume(self):
        switch = ModuleSwitch.objects.create(pk="private_notices", enabled=True)
        task = self.enqueue()
        body = task.body

        def pause(channel=""):
            if channel:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
                return False
            return True

        with patch("botcore.private_notices.providers.network_enabled", side_effect=pause):
            self.assertFalse(any(deliver_due().values()))
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body, task.lease_id), ("pending", 0, body, None))
        self.send.assert_not_called()
        ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
        self.assertEqual(deliver_due()["sent"], 1)
        self.send.assert_called_once()

    def test_bark_pause_after_reservation_keeps_body_and_restores_attempt(self):
        ModuleSwitch.objects.create(pk="bark", enabled=True, version=1)
        NoticeChannel.objects.filter(pk=self.route.pk).update(channel="bark")
        task = self.enqueue(attempts=MAX_ATTEMPTS - 1)
        body = task.body

        def pause_then_fail(**kwargs):
            ModuleSwitch.objects.filter(pk="bark").update(enabled=False, version=2)
            # 适配器已拒绝本次请求，在投递器处理异常前恢复也不能丢失任务。
            ModuleSwitch.objects.filter(pk="bark").update(enabled=True, version=3)
            raise DeliveryError("disabled", retryable=False)

        self.send.side_effect = pause_then_fail
        self.assertFalse(any(deliver_due().values()))
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body), ("pending", MAX_ATTEMPTS - 1, body))
        self.assertIsNone(task.lease_id)
        self.assertIsNone(task.lease_until)
        self.send.assert_called_once()
        self.send.side_effect = None
        self.assertEqual(deliver_due()["sent"], 1)
        self.assertFalse(any(deliver_due().values()))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual({call.kwargs["event_id"] for call in self.send.call_args_list}, {str(task.event_id)})

    def test_repeated_pause_after_reservation_does_not_consume_attempts(self):
        ModuleSwitch.objects.create(pk="bark", enabled=True, version=1)
        NoticeChannel.objects.filter(pk=self.route.pk).update(channel="bark")
        task = self.enqueue()
        body = task.body

        pauses = 0

        def pause_twice_then_send(**kwargs):
            nonlocal pauses
            if pauses < 2:
                pauses += 1
                switch = ModuleSwitch.objects.get(pk="bark")
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=switch.version + 1)
                # 适配器在真正请求前拒绝，随后恢复开关，模拟领取后的关网竞态。
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=switch.version + 2)
                raise DeliveryError("disabled", retryable=False)

        self.send.side_effect = pause_twice_then_send
        self.assertFalse(any(deliver_due().values()))
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body), ("pending", 0, body))
        self.assertEqual(self.send.call_count, 1)

        self.assertFalse(any(deliver_due().values()))
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts), ("pending", 0))
        self.assertEqual(self.send.call_count, 2)

        self.assertEqual(deliver_due()["sent"], 1)
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body), ("sent", 1, ""))
        self.assertEqual(self.send.call_count, 3)

    def test_permanent_error_and_unreadable_body_do_not_block_other_notices(self):
        self.enqueue(body="不是密文")
        first = self.enqueue()
        self.enqueue()
        self.send.side_effect = [DeliveryError("rejected", retryable=False), None]
        self.assertEqual(deliver_due(), {"sent": 1, "retried": 0, "failed": 2, "cancelled": 0})
        first.refresh_from_db()
        self.assertEqual(first.error_code, "rejected")
        self.assertFalse(PrivateDelivery.objects.exclude(body="").exists())
        self.assertEqual(self.send.call_count, 2)

    def test_expired_claim_is_recoverable_and_previous_owner_cannot_overwrite(self):
        task = self.enqueue()

        def competing(**kwargs):
            self.assertFalse(any(deliver_due().values()))
            self.now += LEASE_TIME
            self.send.side_effect = None
            self.assertEqual(deliver_due()["sent"], 1)
            raise DeliveryError("network_error", retryable=True)

        self.send.side_effect = competing
        self.assertFalse(any(deliver_due().values()))
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.body), ("sent", 2, ""))
        self.assertEqual(self.send.call_count, 2)

    def test_lost_outcome_of_last_attempt_cannot_be_retried(self):
        self.enqueue(attempts=MAX_ATTEMPTS, lease_id=uuid4(), lease_until=self.now)
        self.assertEqual(deliver_due()["failed"], 1)
        self.send.assert_not_called()

    def test_paused_module_blocks_worker_start_but_once_still_prunes_without_claiming(self):
        ModuleSwitch.objects.create(key="private_notices", enabled=False)
        expired = self.enqueue(created_at=self.now - timedelta(hours=2))
        pending = self.enqueue()
        body = pending.body
        # 保留常驻命令的启动校验。即使校验退化，也在进入循环前立即失败。
        with patch.object(Command, "_run", side_effect=AssertionError("不应进入投递循环")) as loop:
            with self.assertRaisesRegex(CommandError, "模块管理"):
                call_command("deliver_private_notices")
            call_command("deliver_private_notices", "--local-launcher", stdout=StringIO())
            loop.assert_not_called()

        call_command("deliver_private_notices", "--once", stdout=StringIO())
        expired.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual((expired.status, expired.error_code, expired.body), ("cancelled", "expired", ""))
        self.assertEqual((pending.status, pending.attempts, pending.body), ("pending", 0, body))
        self.assertIsNone(pending.lease_id)
        self.assertIsNone(pending.lease_until)
        self.send.assert_not_called()

    def test_prune_only_works_offline_and_respects_current_lease(self):
        ModuleSwitch.objects.create(key="private_notices", enabled=False)
        expired = self.enqueue(created_at=self.now - timedelta(hours=2), next_attempt_at=self.now + LEASE_TIME)
        active = self.enqueue(created_at=expired.created_at, lease_id=uuid4(), lease_until=self.now + LEASE_TIME)
        old = self.enqueue(status="sent", finished_at=self.now - timedelta(days=7), body="")
        self.assertFalse(any(deliver_due().values()))
        with patch.object(Command, "_run", side_effect=AssertionError("不应进入投递循环")) as loop:
            call_command("deliver_private_notices", "--prune-only", stdout=StringIO())
            loop.assert_not_called()
        self.assertFalse(PrivateDelivery.objects.filter(pk=old.pk).exists())
        expired.refresh_from_db()
        self.assertEqual((expired.status, expired.body), ("cancelled", ""))
        active.refresh_from_db()
        self.assertEqual(active.status, "pending")
        self.send.assert_not_called()

    def test_once_redacts_output_and_continuous_worker_stops_after_database_error(self):
        self.enqueue()
        output = StringIO()
        self.send.side_effect = DeliveryError("rejected", retryable=False)
        call_command("deliver_private_notices", "--once", stdout=output, stderr=output)
        self.assertIn("本批第三方私聊通知已处理", output.getvalue())
        stop = Event()
        with (
            patch("botcore.management.commands.deliver_private_notices.deliver_due",
                  side_effect=OperationalError("synthetic-device")),
            patch.object(stop, "wait", side_effect=lambda _: stop.set()),
        ):
            Command(stdout=output, stderr=output)._run(stop, once=False)
        self.assertIn("数据库暂不可用", output.getvalue())
        for sensitive in ("synthetic-device", "合成通知正文", str(self.account.owner_id)):
            self.assertNotIn(sensitive, output.getvalue())

    def test_runtime_switch_off_inside_batch_preserves_unclaimed_task_until_resume(self):
        self.enqueue()
        self.enqueue()
        self.send.side_effect = lambda **kwargs: ModuleSwitch.objects.create(key="private_notices", enabled=False)
        self.assertEqual(deliver_due()["sent"], 1)
        task = PrivateDelivery.objects.get(status="pending")
        self.assertEqual((task.attempts, task.lease_id), (0, None))
        self.assertFalse(any(deliver_due().values()))
        self.send.assert_called_once()
        task.refresh_from_db()
        self.assertEqual((task.status, task.attempts, task.lease_id), ("pending", 0, None))
        self.send.side_effect = None
        switch = ModuleSwitch.objects.get(pk="private_notices")
        self.assertEqual((switch.enabled, switch.version), (False, 1))
        self.assertTrue(set_module("private_notices", enabled=True, version=switch.version))
        switch.refresh_from_db()
        self.assertEqual((switch.enabled, switch.version), (True, 2))
        with patch.dict(os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="0"):
            self.assertEqual(deliver_due()["sent"], 1)
        self.assertEqual(self.send.call_count, 2)
        task.refresh_from_db()
        self.assertEqual(task.status, "sent")

    def test_heartbeat_indicates_runtime_block_and_real_delivery_progress(self):
        self.enqueue()
        stop = Event()
        ModuleSwitch.objects.create(key="private_notices", enabled=False)
        observed = []

        def next_round(_):
            row = NetworkHeartbeat.objects.get(key="deliver_private_notices")
            observed.append((row.state, row.reason))
            if len(observed) == 1:
                self.send.assert_not_called()
                ModuleSwitch.objects.filter(pk="private_notices").update(enabled=True, version=2)
            else:
                stop.set()

        stop.wait = next_round
        Command(stdout=StringIO(), stderr=StringIO())._run(stop, once=False)
        self.assertEqual(observed, [("waiting", "network_disabled"), ("running", "")])
        self.send.assert_called_once()

    def test_bounded_batch_and_stop_signal(self):
        for _ in range(3):
            self.enqueue()
        self.assertEqual(deliver_due(limit=1)["sent"], 1)
        self.assertEqual(deliver_due(stopping=lambda: self.send.call_count >= 2)["sent"], 1)
        self.assertEqual(PrivateDelivery.objects.filter(status="pending").count(), 1)
