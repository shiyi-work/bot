"""订阅队列通过真实命令接线，网络与时钟使用测试替身。"""

from datetime import timedelta
from io import StringIO
from queue import SimpleQueue
from threading import Event, current_thread
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from botcore import network_health
from botcore.bot.private_lanes import SUBSCRIPTION_LANES
from botcore.crypto import encrypt_text
from botcore.management.commands import process_private_messages as private
from botcore.management.commands import supervise_network_workers as supervisor
from botcore.models import ModuleSwitch, NetworkHeartbeat, NetworkSwitch
from botcore.modules import set_module
from botcore.network_control import network_report
from botcore.subscriptions.draft_models import ReminderDraft
from botcore.subscriptions.reminder_models import ReminderDelivery
from botcore.tests.test_subscription_holds import HoldFixture
from botcore.tests.test_subscription_reminders import ReminderFixture


class SubscriptionCommandTests(ReminderFixture, TestCase):
    def setUp(self):
        super().setUp()
        for key in ("support", "tron", "broadcasts", "price_888"):
            ModuleSwitch.objects.create(key=key, enabled=False)
        self.output = StringIO()

    def once(self):
        call_command(private.WORKER, "--once", stdout=self.output, stderr=self.output)

    def test_once_starts_a_fresh_window_and_observes_actual_dispatch(self):
        self.create("once", text="仅测试接收方可见")
        self.create("daily", when=self.due + timedelta(seconds=1))
        self.clock.return_value = self.due - timedelta(milliseconds=100)
        self.once()
        self.clock.return_value = self.due + timedelta(seconds=1)
        self.once()
        self.once()
        self.send.assert_called_once()
        self.assertCountEqual(ReminderDelivery.objects.values_list("status", flat=True), ["sent", "missed"])
        self.assertNotIn("仅测试接收方可见", self.output.getvalue())
        self.assertIn("私人定时提醒", self.output.getvalue())
        self.assertFalse(NetworkHeartbeat.objects.exists())

    def test_disabled_network_or_parent_never_starts_a_subscription_batch(self):
        with patch.object(private, "_delivery") as delivery:
            NetworkSwitch.objects.filter(pk="telegram").update(enabled=False)
            with self.assertRaises(CommandError):
                self.once()
            NetworkSwitch.objects.filter(pk="telegram").update(enabled=True)
            for key in ("telegram", "commerce", "subscriptions"):
                with self.subTest(key=key):
                    switch = ModuleSwitch.objects.create(key=key, enabled=False)
                    self.once()
                    self.assertNotIn(private.WORKER, supervisor.worker_commands())
                    switch.delete()
            delivery.assert_not_called()

    def test_once_reports_faults_after_other_queues_run_without_exposing_the_exception(self):
        with (
            patch.object(private.reminder_delivery, "deliver_reminder_batch", return_value={}) as reminder,
            patch.object(private.external, "process_external_batch", side_effect=TimeoutError("不应输出的正文")),
            patch.object(private.group_notices, "deliver_group_batch", return_value={}) as group,
            self.assertRaisesMessage(CommandError, "外部订阅核验"),
        ):
            self.once()
        for lane in (reminder, group):
            lane.assert_called_once()
            self.assertFalse(lane.call_args.kwargs["stopping"]())
        self.assertNotIn("不应输出的正文", self.output.getvalue())

    def test_real_lane_heartbeat_cannot_unlock_broadcast_or_survive_reopening(self):
        command = private.Command()
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        with patch.object(pool, "_spawn", return_value=Mock()):
            pool.reconcile({private.WORKER})
        for lane in SUBSCRIPTION_LANES:
            self.assertEqual(NetworkHeartbeat.objects.get(pk=lane).state, "waiting")
            command._tick(Mock(return_value={}), lane, Event(), show_empty=False)
            self.assertEqual(NetworkHeartbeat.objects.get(pk=lane).state, "running")
        self.assertFalse(network_health.broadcast_ready())
        self.assertTrue(set_module("subscriptions", enabled=False, version=0))
        self.assertTrue(set_module("subscriptions", enabled=True, version=1))
        workers = network_report(can_manage=False)["workers"]
        self.assertEqual(
            {w["key"] for w in workers if w["state"] == "stale" and w["key"] in SUBSCRIPTION_LANES},
            set(SUBSCRIPTION_LANES),
        )


# 离线清理结束会回收所在工作线程的全部连接，不能让它关闭 TestCase 的外层事务。
class OfflineDraftTests(ReminderFixture, TransactionTestCase):
    def test_offline_cleanup_erases_only_expired_draft_without_telegram(self):
        NetworkSwitch.objects.filter(pk="telegram").update(enabled=False)
        draft = ReminderDraft.objects.create(
            account=self.account, term=self.order, kind="once", next_at=self.due,
            text_ciphertext=encrypt_text("测试草稿"), expires_at=self.due,
        )
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        pool._prune({private.WORKER})
        draft.refresh_from_db()
        self.assertTrue(draft.text_ciphertext)
        self.clock.return_value = self.due
        pool._prune({private.WORKER})
        draft.refresh_from_db()
        self.assertEqual(draft.text_ciphertext, "")
        self.assertIsNone(draft.next_at)
        self.send.assert_not_called()


class OfflineDeadlineTests(HoldFixture, TransactionTestCase):
    def test_disconnected_deadlines_advance_once_without_calling_a_provider(self):
        NetworkSwitch.objects.create(key="telegram", enabled=False)
        ModuleSwitch.objects.create(key="subscriptions", enabled=False)
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=3)):
            hold = self.pending()
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        pool._prune({private.WORKER})
        pool._prune({private.WORKER})
        hold.refresh_from_db()
        self.assertEqual((hold.status, hold.manual_at), ("manual", hold.deadline))
        self.assertEqual(hold.events.filter(kind="manual").count(), 1)
        self.transport.assert_not_called()


class SubscriptionLoopTests(SimpleTestCase):
    def setUp(self):
        self.output = StringIO()
        self.command = private.Command(stdout=self.output, stderr=self.output)
        self.pulse = self.enterContext(patch.object(network_health, "pulse"))
        self.enterContext(patch.object(private, "connections"))

    def test_active_worker_cleans_every_minute_even_with_subscriptions_paused(self):
        clock, stop = Mock(return_value=0), Event()
        times = iter((59, 60))

        def advance(_):
            try:
                clock.return_value = next(times)
            except StopIteration:
                stop.set()

        with (
            patch.object(private, "monotonic", clock),
            patch.object(stop, "wait", side_effect=advance),
            patch.object(private.threading, "Thread"),
            patch.object(private, "_current_lanes", return_value=("relay",)),
            patch.object(private, "network_enabled_strict", return_value=True),
            patch.object(private, "close_old_connections"),
            patch.object(private, "purge_reminder_drafts", side_effect=[OperationalError("缺少草稿表"), 1]) as purge,
            patch.object(private.holds, "expire_due") as expire,
        ):
            self.command._supervise(stop, False, initial=("relay",))
        self.assertEqual((purge.call_count, expire.call_count), (2, 2))
        self.assertNotIn("缺少草稿表", self.output.getvalue())

    def test_reminder_cadence_subtracts_work_and_resets_on_restart_and_stop(self):
        self.assertEqual(private.REMINDER_INTERVAL, 1)
        with (
            patch.object(private.reminder_delivery, "reset_reminder_scheduler") as reset,
            patch.object(self.command, "_tick", return_value=True) as tick,
            patch.object(private, "monotonic", side_effect=[1, 1.25, 2, 4]),
        ):
            for wait_for in (0.75, 0):
                stop, errors = Event(), SimpleQueue()
                with patch.object(stop, "wait", side_effect=lambda _: stop.set()) as wait:
                    self.command._run_lane("reminder", stop, False, errors)
                wait.assert_called_once_with(wait_for)
                self.assertTrue(errors.empty())
        self.assertEqual(tick.call_count, 2)
        self.assertEqual(reset.call_count, 4)
        self.pulse.assert_called_with("reminder", state="stopped")

    def test_missing_tables_and_external_timeouts_are_retried_in_the_affected_lane(self):
        for lane in SUBSCRIPTION_LANES:
            stop, errors = Event(), SimpleQueue()
            with (
                self.subTest(lane=lane),
                patch.object(self.command, "_tick", side_effect=[
                    OperationalError("未迁移表"), TimeoutError("私密回执"), False,
                ]) as tick,
                patch.object(stop, "wait") as wait,
            ):
                self.command._run_lane(lane, stop, False, errors)
                self.assertEqual(tick.call_count, 3)
                self.assertEqual(wait.call_count, 2)
                self.assertFalse(stop.is_set())
                self.assertTrue(errors.empty())
                self.pulse.assert_any_call(lane, state="error", reason="database_error")
                self.pulse.assert_any_call(lane, state="error", reason="worker_error")
        self.assertNotIn("私密回执", self.output.getvalue())
        self.assertNotIn("未迁移表", self.output.getvalue())

    def test_stalled_external_and_group_calls_do_not_block_reminders(self):
        stop = Event()
        blocked = {name: Event() for name in ("subscription_external", "subscription_group")}
        live = {}

        def process(delivery, lane, stopping, **options):
            live[lane] = current_thread()
            if lane in blocked:
                blocked[lane].set()
                if not stopping.wait(5):
                    raise AssertionError("私人提醒循环未能独立调度")
            else:
                if not all(event.wait(5) for event in blocked.values()):
                    raise AssertionError("缺少外部或群通知工作线程")
                stop.set()
            return True

        with (
            patch.object(self.command, "_tick", side_effect=process),
            patch.object(private, "_cleanup"),
            patch.object(private, "purge_reminder_drafts"),
            patch.object(private.holds, "expire_due"),
        ):
            self.command._supervise(stop, False, initial=tuple(SUBSCRIPTION_LANES))
        self.assertEqual(set(live), set(SUBSCRIPTION_LANES))
        self.assertEqual(len(set(live.values())), 3)
        self.assertTrue(all(not thread.is_alive() for thread in live.values()))
