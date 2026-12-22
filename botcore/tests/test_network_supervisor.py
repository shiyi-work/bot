"""监督器只负责按数据库许可启停固定任务，并维护可观测心跳。"""

import os
import subprocess
import sys
from threading import Event
from unittest.mock import Mock, call, patch

from django.db import OperationalError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from botcore import network_worker_group
from botcore.management.commands import supervise_network_workers as supervisor
from botcore.models import NetworkHeartbeat, NetworkSwitch
from botcore.network_health import pulse


TELEGRAM = {"run_bot", "process_private_messages", "deliver_tron_notifications"}
TRON = {"scan_tron_blocks", "monitor_tron"}
OFFLINE = {f"ENABLE_{key}_NETWORK": "0" for key in (
    "TELEGRAM", "TELEGRAM_ACCOUNT", "TRON", "BARK", "PRIVATE_NOTICE", "PRICE_888", "USDT_PRICE", "AWS_LIGHTSAIL",
)}


class WorkerPlanTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OFFLINE))

    def test_database_permission_controls_worker_plan(self):
        self.assertEqual(supervisor.worker_commands(), set())
        NetworkSwitch.objects.create(key="telegram", enabled=True)
        self.assertEqual(supervisor.worker_commands(), TELEGRAM)
        NetworkSwitch.objects.filter(pk="telegram").update(enabled=False, version=2)
        with patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="1"):
            self.assertEqual(supervisor.worker_commands(), set())

    def test_networks_are_independent(self):
        NetworkSwitch.objects.bulk_create([
            NetworkSwitch(key="tron", enabled=True),
            NetworkSwitch(key="bark", enabled=True),
            NetworkSwitch(key="private_notice", enabled=True),
        ])
        self.assertEqual(supervisor.worker_commands(), TRON)

    def test_reconcile_invalidates_old_heartbeats_and_retries_exits(self):
        pulse("scan_tron_blocks")
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        child = Mock()
        child.poll.return_value = None
        with patch.object(pool, "_spawn", return_value=child):
            pool.reconcile({"scan_tron_blocks"})
            self.assertEqual(NetworkHeartbeat.objects.get(pk="scan_tron_blocks").state, "waiting")
            child.poll.return_value = 2
            pool.reconcile({"scan_tron_blocks"})
            self.assertEqual(NetworkHeartbeat.objects.get(pk="scan_tron_blocks").state, "error")


class WorkerPoolTests(SimpleTestCase):
    def setUp(self):
        self.pulse = self.enterContext(patch.object(supervisor, "pulse"))
        self.prepare = self.enterContext(patch.object(supervisor, "prepare_worker_start"))
        self.spawn = self.enterContext(patch.object(supervisor, "NetworkWorkerGroup"))
        self.pool = supervisor.WorkerPool(Mock(), local_launcher=True, verbosity=2)

    def test_changed_worker_waits_for_exit_before_restart(self):
        first, replacement = Mock(), Mock()
        first.poll.return_value = replacement.poll.return_value = None
        self.spawn.side_effect = [first, replacement]
        self.pool.reconcile({"run_bot"})
        self.pool.reconcile(set())
        first.terminate.assert_called_once()
        self.pool.reconcile({"run_bot"})
        first.poll.return_value = 0
        self.pool.reconcile({"run_bot"})
        self.assertIs(self.pool.children["run_bot"], replacement)

    def test_failed_launch_backoffs_without_affecting_other_workers(self):
        running = Mock()
        running.poll.return_value = None
        self.spawn.side_effect = [running, OSError("busy")]
        self.pool.reconcile({"run_bot", "monitor_tron"})
        self.assertEqual(set(self.pool.children), {"monitor_tron"})
        self.pool.close()

    def test_rejects_platform_without_process_groups(self):
        with (
            patch.object(network_worker_group, "PROCESS_GROUPS_SUPPORTED", False),
            patch.object(subprocess, "Popen") as start,
            self.assertRaisesRegex(OSError, "Unix 进程组"),
        ):
            network_worker_group.NetworkWorkerGroup([sys.executable], cwd=".")
        start.assert_not_called()

    def test_database_outage_reconciles_empty_and_recovers(self):
        stop = Event()
        command = supervisor.Command(stdout=Mock(), stderr=Mock())
        running, replacement = Mock(), Mock()
        running.poll.return_value = replacement.poll.return_value = None
        self.spawn.side_effect = [running, replacement]
        waits = iter([False, False, True])
        with (
            patch.object(stop, "wait", side_effect=lambda *_: stop.set() if next(waits) else None),
            patch.object(supervisor, "worker_commands", side_effect=[{"run_bot"}, OperationalError("private"), {"run_bot"}]),
            patch.object(supervisor, "close_old_connections"),
            patch.object(supervisor.connections, "close_all"),
        ):
            command._run(stop, 1, local_launcher=False)
        running.terminate.assert_called_once()
        self.pulse.assert_any_call("supervisor", state="error", reason="database_error")
        self.pulse.assert_called_with("supervisor", state="stopped")
