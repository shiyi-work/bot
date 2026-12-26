"""独立投递命令以实时业务开关和网络许可为准，全部队列使用替身。"""

from io import StringIO
from queue import SimpleQueue
from threading import Event, Lock, current_thread
from unittest.mock import Mock, patch

from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.test import TestCase

from botcore.management.commands import deliver_tron_notifications as tron
from botcore.management.commands import process_private_messages as private
from botcore.models import ModuleSwitch, NetworkHeartbeat, NetworkSwitch
from botcore.modules import module_snapshot, set_module


class DeliveryBoundaryTests(TestCase):
    def setUp(self):
        NetworkSwitch.objects.create(key="telegram", enabled=True)
        self.enterContext(patch("botcore.bot.transport.urllib.request.urlopen", side_effect=AssertionError))
        self.enterContext(patch("botcore.bot.tron_notification_delivery.get_tron_store", side_effect=AssertionError))

    def test_old_menu_cannot_start_disabled_commands_even_with_saved_network_permission(self):
        with (
            module_snapshot(),
            patch.object(private, "_delivery") as lane,
            patch.object(tron, "TronNotificationDelivery") as notices,
            patch.object(tron, "FreezeGroupDelivery") as groups,
        ):
            ModuleSwitch.objects.create(key="telegram", enabled=False, version=9)
            for name in (private.WORKER, tron.WORKER):
                with self.subTest(name=name):
                    output, errors = StringIO(), StringIO()
                    call_command(name, "--once", stdout=output, stderr=errors)
                    self.assertIn("模块管理", errors.getvalue())
                    self.assertNotIn("已启动", output.getvalue())
            for factory in (lane, notices, groups):
                factory.assert_not_called()
        self.assertFalse(NetworkHeartbeat.objects.exists())

    def test_shared_queue_keeps_only_eligible_lanes_and_exits_after_last_one_closes(self):
        for key in ("support", "broadcasts", "price_888", "subscriptions"):
            ModuleSwitch.objects.create(key=key, enabled=False)
        with patch.object(private, "_delivery", side_effect=lambda name: Mock(return_value={})) as factory:
            call_command(private.WORKER, "--once", stdout=StringIO(), stderr=StringIO())
            self.assertEqual([args.args[0] for args in factory.call_args_list], ["lookup", "recharge"])
            factory.reset_mock()
            ModuleSwitch.objects.create(key="tron", enabled=False)
            errors = StringIO()
            call_command(private.WORKER, "--once", stdout=StringIO(), stderr=errors)
            self.assertIn("模块管理", errors.getvalue())
            factory.assert_not_called()

    def test_active_private_batch_does_not_survive_own_parent_or_network_disable_and_reopen(self):
        command = private.Command(stdout=StringIO(), stderr=StringIO())
        for lane, key in (("relay", "support"), ("recharge", "commerce"), ("lookup", "telegram"),
                          ("broadcast", "broadcasts"), ("price_888", "price_888"), ("lookup", "network"),
                          ("reminder", "subscriptions"), ("subscription_external", "commerce"),
                          ("subscription_group", "network")):
            with self.subTest(lane=lane, key=key), module_snapshot():
                def deliver(*, stopping):
                    self.assertFalse(stopping())
                    if key == "network":
                        switch = NetworkSwitch.objects.filter(pk="telegram")
                        version = switch.get().version
                        switch.update(enabled=False, version=version + 1)
                        switch.update(enabled=True, version=version + 2)
                    else:
                        # 多条队列共用同一模块，按本轮实际版本执行快速开关。
                        version = ModuleSwitch.objects.filter(pk=key).values_list("version", flat=True).first() or 0
                        self.assertTrue(set_module(key, enabled=False, version=version))
                        self.assertTrue(stopping())
                        self.assertTrue(set_module(key, enabled=True, version=version + 1))
                    self.assertTrue(stopping())
                    return {}

                initial = Mock(side_effect=deliver)
                command._tick(initial, lane, Event(), show_empty=False)
                initial.assert_called_once()
                reopened = Mock(return_value={})
                command._tick(reopened, lane, Event(), show_empty=False)
                reopened.assert_called_once()

    def test_unrelated_module_does_not_interrupt_active_support(self):
        def deliver(*, stopping):
            self.assertTrue(set_module("broadcasts", enabled=False, version=0))
            self.assertFalse(stopping())
            return {}

        private.Command()._tick(deliver, "relay", Event(), show_empty=False)

    def test_module_storage_failure_never_constructs_delivery_or_logs_raw_errors(self):
        with (
            patch("botcore.modules.ModuleSwitch.objects.in_bulk", side_effect=OperationalError("synthetic detail")),
            patch.object(private, "_delivery") as lane,
            patch.object(tron, "TronNotificationDelivery") as notices,
        ):
            for name in (private.WORKER, tron.WORKER):
                with self.subTest(name=name):
                    output, errors = StringIO(), StringIO()
                    with self.assertRaises(CommandError) as raised:
                        call_command(name, "--once", stdout=output, stderr=errors)
                    self.assertNotIn("synthetic detail", str(raised.exception) + errors.getvalue() + output.getvalue())
            lane.assert_not_called()
            notices.assert_not_called()

    def test_unreadable_permission_does_not_tell_operator_to_open_a_saved_switch(self):
        with patch("botcore.network.NetworkSwitch.objects.filter", side_effect=OperationalError("synthetic detail")):
            for name in (private.WORKER, tron.WORKER):
                with self.subTest(name=name), self.assertRaises(CommandError) as raised:
                    call_command(name, "--once", stdout=StringIO(), stderr=StringIO())
                self.assertIn("数据库连接", str(raised.exception))
                self.assertNotIn("synthetic detail", str(raised.exception))

    def test_one_disabled_lane_releases_connections_without_stopping_shared_worker(self):
        stop = Event()
        errors = SimpleQueue()
        command = private.Command(stdout=StringIO(), stderr=StringIO())
        with (
            patch.object(private, "connections") as connections,
            patch.object(private, "_delivery") as factory,
            patch.object(stop, "wait", side_effect=AssertionError("停用的线程不能继续轮询")),
        ):
            self.assertTrue(set_module("tron", enabled=False, version=0))
            command._run_lane("lookup", stop, False, errors)
            factory.assert_not_called()
            connections.close_all.assert_called_once()
        self.assertTrue(errors.empty())
        self.assertFalse(stop.is_set())

    def test_reopen_joins_retired_lane_before_replacement_and_preserves_survivor(self):
        stop, first, second, survivor, closing, release_first = (Event() for _ in range(6))
        command = private.Command(stdout=StringIO(), stderr=StringIO())
        retired, live, released, snapshots = [], [], [], []

        def tick(delivery, lane, stopping, **kwargs):
            if lane == "lookup":
                live.append(current_thread())
                survivor.set()
            elif lane == "relay":
                retired.append(current_thread())
                if len(retired) == 1:
                    first.set()
                    return False
                second.set()
            stopping.wait(3)
            return True

        def release():
            if retired and retired[0] == current_thread():
                closing.set()
                release_first.wait(3)
            released.append(current_thread())

        def refresh():
            snapshots.append(True)
            if len(snapshots) == 1:
                self.assertTrue(first.wait(2) and closing.wait(2) and survivor.wait(2))
            elif len(snapshots) == 2:
                self.assertTrue(retired[0].is_alive())
                self.assertEqual(len(retired), 1)
                release_first.set()
                retired[0].join(1)
                self.assertFalse(retired[0].is_alive())
            else:
                self.assertTrue(second.wait(2))
                return ()
            return ("lookup", "relay")

        with (
            patch.object(private, "POLL_INTERVAL", 0.01),
            patch.object(private, "_current_lanes", side_effect=refresh),
            patch.object(private, "close_old_connections"),
            patch.object(private, "connections") as connections,
            patch.object(command, "_tick", side_effect=tick),
        ):
            connections.close_all.side_effect = release
            command._supervise(stop, show_empty=False, initial=("lookup", "relay"))
        self.assertTrue(stop.is_set())
        self.assertEqual((len(retired), len(live)), (2, 1))
        self.assertCountEqual(released, retired + live)
        self.assertFalse(any(thread.is_alive() for thread in released))

    def test_tron_private_and_group_claims_observe_live_gate_and_stop_old_generation(self):
        for groups, key in ((False, "tron"), (True, "telegram")):
            with self.subTest(groups=groups, key=key), module_snapshot():
                def deliver(*, stopping, progress):
                    self.assertFalse(stopping())
                    self.assertTrue(set_module(key, enabled=False, version=0))
                    self.assertTrue(stopping())
                    self.assertTrue(set_module(key, enabled=True, version=1))
                    self.assertTrue(stopping())
                    return {"sent": 0}

                command = tron.Command(stdout=StringIO(), stderr=StringIO())
                command.output_lock = Lock()
                delivery = Mock()
                delivery.deliver_batch.side_effect = deliver
                command._loop(delivery, Event(), True, 1, groups=groups)
                delivery.deliver_batch.assert_called_once()
        self.assertFalse(NetworkHeartbeat.objects.exists())

    def test_late_progress_after_shutdown_cannot_report_running(self):
        stop = Event()
        command = tron.Command(stdout=StringIO(), stderr=StringIO())
        command.output_lock = Lock()
        command.health = Mock()
        delivery = Mock()

        def finish(*, stopping, progress):
            stop.set()
            self.assertTrue(stopping())
            progress({"sent": 1})
            return {"sent": 1}

        delivery.deliver_batch.side_effect = finish
        with patch.object(tron, "connections") as connections, patch.object(tron, "monotonic", side_effect=[0, 20]):
            command._loop(delivery, stop, False, 1, groups=False)
        command.health.batch.assert_not_called()
        connections.close_all.assert_called_once()

    def test_tron_shutdown_during_last_send_signals_both_lanes_before_another_claim(self):
        stop = Event()
        command = tron.Command(stdout=StringIO(), stderr=StringIO())
        command.output_lock = Lock()
        command.health = Mock()
        delivery = Mock()

        def finish(*, stopping, progress):
            self.assertTrue(set_module("tron", enabled=False, version=0))
            progress({"sent": 1})
            return {"sent": 1}

        delivery.deliver_batch.side_effect = finish
        with (
            patch.object(tron, "connections") as connections,
            patch.object(tron, "monotonic", side_effect=[0, 20]),
            patch.object(stop, "wait", side_effect=AssertionError("停用后不能另取任务")),
        ):
            command._loop(delivery, stop, False, 1, groups=True)
        self.assertTrue(stop.is_set())
        command.health.batch.assert_not_called()
        command.health.report.assert_called_once()
        self.assertEqual(command.health.report.call_args.args[-2:], ("waiting", "module_disabled"))
        connections.close_all.assert_called_once()
