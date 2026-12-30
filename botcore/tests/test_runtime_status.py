"""运行设置端到端使用隔离库，不访问 Telegram、TRON、AWS 或通知提供方。"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.db import DatabaseError, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.management.commands import supervise_network_workers as supervisor
from botcore.management.commands.process_private_messages import Command as PrivateWorker
from botcore.models import (
    BroadcastDelivery, ModuleSwitch, NetworkHeartbeat, NetworkSwitch, OperationLog, TelegramBot, TelegramBroadcast,
)
from botcore.modules import module_enabled, module_snapshot, set_module
from botcore.network import NETWORKS, lock_network, network_enabled, network_enabled_strict, network_snapshot
from botcore.runtime_status import bark_status
from botcore.network_health import TTL, WORKERS, broadcast_ready, generation, pulse, recharge_ready, request_generation
from botcore.tests.tron_store_fake import MemoryTronStore


ROOT = "/api/runtime-status/"
ENV = {f"ENABLE_{key.upper()}_NETWORK": "0" for key in NETWORKS}


def item(data, key, section="services"):
    return next(row for row in data[section] if row["key"] == key)


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class RuntimeStatusTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        self.admin = get_user_model().objects.create_superuser("network-test-admin")
        self.client = APIClient()
        self.client.force_login(self.admin)

    def write(self, key, enabled, version=0, **extra):
        return self.client.patch("/api/network-controls/" + key + "/", dict(enabled=enabled, version=version, **extra), format="json")

    def test_runtime_status_is_read_only_and_independent_of_legacy_permissions(self):
        self.client.logout()
        self.assertEqual(self.client.get(ROOT).status_code, 401)
        with override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False, DEBUG=True):
            self.assertEqual(self.client.get(ROOT).status_code, 200)
            self.assertFalse(self.client.get("/api/backoffice/session/").json()["can_manage_network_options"])
        self.client.force_login(get_user_model().objects.create_user("not-staff", is_superuser=True))
        self.assertFalse(self.client.get("/api/backoffice/session/").json()["can_manage_network_options"])
        self.client.force_login(self.admin)
        self.assertTrue(self.client.get("/api/backoffice/session/").json()["can_manage_network_options"])
        NetworkSwitch.objects.create(pk="telegram", enabled=False, version=2)
        self.assertTrue(lock_network("telegram"))
        self.assertTrue(network_enabled("telegram"))
        self.assertEqual(network_snapshot()["telegram"], (True, 0))
        response = self.client.get(ROOT)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        body = response.json()
        self.assertEqual({r["key"] for r in body["services"]}, set(NETWORKS))
        self.assertCountEqual((worker["key"] for worker in body["workers"]), WORKERS.keys())
        self.assertEqual(item(body, "telegram")["state"], "waiting")
        self.assertFalse(body["broadcast_ready"])
        self.assertFalse(body["recharge_ready"])
        self.assertEqual(self.client.patch(ROOT, {"enabled": False}, format="json").status_code, 405)
        self.assertTrue(NetworkSwitch.objects.filter(pk="telegram", enabled=False, version=2).exists())
        self.assertFalse(LogEntry.objects.filter(user=self.admin).exists())
        self.assertFalse(OperationLog.objects.filter(resource="settings", status_code=200).exists())

    def test_unknown_or_obsolete_requests_cannot_mutate(self):
        self.assertEqual(self.write("environment", True).status_code, 404)
        for bad in (1, "true", None, True, False):
            with self.subTest(payload=bad):
                self.assertEqual(self.write("bark", bad).status_code, 404)
                self.assertEqual(self.write("bark", True, bad).status_code, 404)
        self.assertFalse(NetworkSwitch.objects.exists())
        self.assertFalse(LogEntry.objects.exists())

    def test_pending_counts_remain_visible_and_exclude_cancelled_batches(self):
        bot = TelegramBot.objects.create(name="合成", enabled=True)
        batch = TelegramBroadcast.objects.create(bot=bot, request_id=uuid4(), telegram_bot_id=1000, text="合成")
        BroadcastDelivery.objects.create(broadcast=batch, chat_id=101)
        self.assertEqual(self.write("telegram", True, confirm_pending=0).status_code, 404)
        self.assertEqual(self.client.get(ROOT).json()["pending_messages"], 1)
        batch.cancelled_at = timezone.now()
        batch.save()
        self.assertEqual(self.client.get(ROOT).json()["pending_messages"], 0)
        self.assertEqual(self.write("telegram", True, confirm_pending=1).status_code, 404)

    def test_database_errors_block_requests_and_report_storage_failure(self):
        with patch.dict(os.environ, ENABLE_TRON_NETWORK="1"), patch.object(
            ModuleSwitch.objects, "filter", side_effect=DatabaseError,
        ):
            self.assertFalse(network_enabled("tron"))
        with patch.object(ModuleSwitch.objects, "in_bulk", side_effect=DatabaseError) as fetch:
            self.assertIsNone(request_generation("tron"))
            fetch.assert_called_once()
            fetch.reset_mock()
            self.assertEqual(self.client.get(ROOT).status_code, 503)
            fetch.assert_called_once()
        self.assertFalse(network_enabled("unregistered"))

    def test_strict_network_read_preserves_temporary_database_errors(self):
        with patch.object(ModuleSwitch.objects, "filter", side_effect=DatabaseError("temporary")):
            self.assertFalse(network_enabled("tron"))
            with self.assertRaises(DatabaseError):
                network_enabled_strict("tron")

    def test_on_demand_status_rejects_late_completions_and_clears_obsolete_times(self):
        before = generation("usdt_price")
        pulse("usdt_price", generation=before)
        self.assertIsNotNone(item(self.client.get(ROOT).json(), "usdt_price")["last_success_at"])
        ModuleSwitch.objects.create(key="usdt_price", enabled=True, version=2)
        body = self.client.get(ROOT).json()
        self.assertIsNone(item(body, "usdt_price")["last_success_at"])
        pulse("usdt_price", generation=before)
        pulse("usdt_price", state="error", reason="request_failed")
        current = item(self.client.get(ROOT).json(), "usdt_price")
        self.assertEqual(current["state"], "error")
        self.assertIsNone(current["last_success_at"])
        self.assertIsNotNone(current["last_error_at"])
        ModuleSwitch.objects.filter(pk="usdt_price").update(version=4)
        pulse("usdt_price")
        self.assertIsNone(item(self.client.get(ROOT).json(), "usdt_price")["last_error_at"])

    def test_heartbeat_is_observed_not_assumed_and_distinct_from_authorization(self):
        pulse("run_bot")
        pulse("process_private_messages")
        self.assertTrue(broadcast_ready())
        worker = "process_private_messages"
        NetworkHeartbeat.objects.filter(pk=worker).update(heartbeat_at=timezone.now() - TTL)
        self.assertFalse(broadcast_ready())
        self.assertEqual(item(self.client.get(ROOT).json(), worker, "workers")["state"], "stale")
        pulse(worker, state="error", reason="untrusted-detail")
        row = item(self.client.get(ROOT).json(), worker, "workers")
        self.assertNotIn("untrusted", str(row))
        self.assertEqual(row["state"], "error")
        pulse(worker)
        self.assertTrue(broadcast_ready())
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertTrue(set_module("telegram", enabled=True, version=1))
        self.assertFalse(broadcast_ready())

    def test_recharge_pause_precedes_redis_even_with_old_menu_snapshot(self):
        for key in ("tron", "commerce", "recharge"):
            with self.subTest(module=key), module_snapshot(), patch("botcore.tron.redis_store.get_tron_store") as store:
                row = ModuleSwitch.objects.create(key=key, enabled=False)
                self.assertTrue(module_enabled(key))
                self.assertFalse(recharge_ready())
                self.assertFalse(recharge_ready(lock=True))
                self.assertFalse(self.client.get(ROOT).json()["recharge_ready"])
                row.delete()
                store.assert_not_called()

    def test_polling_alone_does_not_wait_for_closed_queues_or_reuse_old_beats(self):
        name = "process_private_messages"
        for key in ("tron", "price_888", "broadcasts", "subscriptions", "bark", "private_notices"):
            self.assertTrue(set_module(key, enabled=False, version=0))
        pulse("run_bot")
        pulse(name)
        pulse("deliver_tron_notifications", state="error", reason="delivery_failed")
        self.assertTrue(set_module("support", enabled=False, version=0))
        self.assertEqual(supervisor.worker_commands(), {"run_bot"})
        report = self.client.get(ROOT).json()
        self.assertEqual(item(report, "telegram")["state"], "running")
        self.assertIn("队列已关闭", item(report, "telegram")["detail"])
        self.assertFalse(report["broadcast_ready"])
        for worker in (name, "deliver_tron_notifications"):
            self.assertEqual(item(report, worker, "workers")["state"], "stopped")
            self.assertFalse(item(report, worker, "workers")["required"])
            self.assertIsNone(item(report, worker, "workers")["heartbeat_at"])
        self.assertIsNone(item(report, "telegram")["last_error_at"])
        self.assertTrue(set_module("support", enabled=True, version=1))
        self.assertIn(name, supervisor.worker_commands())
        report = self.client.get(ROOT).json()
        self.assertEqual(item(report, name, "workers")["state"], "stale")
        self.assertEqual(item(report, "telegram")["state"], "partial")
        command = PrivateWorker()
        command._tick(Mock(return_value={}), "relay", Event(), show_empty=False)
        report = self.client.get(ROOT).json()
        self.assertEqual(item(report, "telegram")["state"], "running")
        self.assertFalse(report["broadcast_ready"])
        def reopen(*, stopping):
            self.assertTrue(set_module("broadcasts", enabled=True, version=1))
            return {}

        command._tick(reopen, "relay", Event(), show_empty=False)
        self.assertFalse(broadcast_ready())
        command._tick(Mock(return_value={}), "broadcast", Event(), show_empty=False)
        self.assertTrue(broadcast_ready())
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        report = self.client.get(ROOT).json()
        self.assertEqual(item(report, "telegram")["state"], "waiting")
        for worker in (name, "run_bot"):
            self.assertEqual(item(report, worker, "workers")["state"], "stopped")

    def test_disabled_module_revokes_a_fresh_running_worker_state(self):
        pulse("run_bot")
        pulse("process_private_messages")
        report = self.client.get(ROOT).json()
        self.assertEqual(item(report, "process_private_messages", "workers")["state"], "running")

        self.assertTrue(set_module("telegram", enabled=False, version=0))
        report = self.client.get(ROOT).json()
        worker = item(report, "process_private_messages", "workers")
        self.assertEqual(worker["state"], "stopped")
        self.assertIn("模块管理", worker["detail"])

    def test_retiring_broadcast_does_not_overwrite_current_support_progress(self):
        self.assertTrue(set_module("broadcasts", enabled=False, version=0))
        command, delivery, stop = PrivateWorker(), Mock(return_value={}), Event()
        self.assertTrue(command._tick(delivery, "relay", stop, show_empty=False))
        self.assertFalse(command._tick(delivery, "broadcast", stop, show_empty=False))
        delivery.assert_called_once()
        beat = NetworkHeartbeat.objects.get(pk="process_private_messages")
        self.assertEqual((beat.state, beat.reason), ("running", ""))
        self.assertFalse(broadcast_ready())
        self.assertTrue(set_module("broadcasts", enabled=True, version=1))
        self.assertFalse(broadcast_ready())
        self.assertTrue(command._tick(delivery, "broadcast", stop, show_empty=False))
        self.assertTrue(broadcast_ready())

    def test_broadcast_check_does_not_accept_new_support_heartbeat_after_disable(self):
        switched = False

        def switch_during_read(name):
            nonlocal switched
            if not switched:
                switched = True
                self.assertTrue(set_module("broadcasts", enabled=False, version=0))
                self.assertTrue(PrivateWorker()._tick(Mock(return_value={}), "relay", Event(), show_empty=False))
            return generation(name)

        with patch("botcore.network_health.generation", side_effect=switch_during_read):
            self.assertFalse(broadcast_ready())
        self.assertTrue(switched)

    def test_relaunch_invalidates_broadcast_until_the_new_worker_reports_progress(self):
        name = "process_private_messages"
        pulse(name)
        self.assertTrue(broadcast_ready())
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        child = Mock()
        child.poll.return_value = None

        def assert_waiting(worker):
            self.assertFalse(broadcast_ready())
            report = self.client.get(ROOT).json()
            self.assertFalse(report["broadcast_ready"])
            row = item(report, worker, "workers")
            self.assertEqual(row["state"], "waiting")
            self.assertIn("首次心跳", row["detail"])
            self.assertIsNone(row["heartbeat_at"])
            self.assertIsNone(item(report, "telegram")["last_success_at"])
            return child

        with patch.object(pool, "_spawn", side_effect=assert_waiting) as spawn:
            pool.reconcile({name})
            pool.reconcile({name})
            assert_waiting(name)
            NetworkHeartbeat.objects.filter(pk=name).update(heartbeat_at=timezone.now() - TTL)
            self.assertEqual(item(self.client.get(ROOT).json(), name, "workers")["state"], "stale")
            self.assertFalse(broadcast_ready())
            pulse(name)
            self.assertTrue(self.client.get(ROOT).json()["broadcast_ready"])
            child.poll.return_value = 2
            pool.reconcile({name})
            self.assertFalse(broadcast_ready())
            self.assertEqual(item(self.client.get(ROOT).json(), name, "workers")["state"], "error")
            pool.retry_at[name] = 0
            pool.reconcile({name})
            pool.reconcile({name})
            self.assertEqual(spawn.call_count, 2)
            self.assertFalse(broadcast_ready())

    def test_failed_start_marker_prevents_launch_and_revokes_previous_readiness(self):
        name = "process_private_messages"
        pulse(name)
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        with (
            patch.object(NetworkHeartbeat.objects, "update_or_create", side_effect=DatabaseError),
            patch.object(pool, "_spawn") as spawn,
        ):
            pool.reconcile({name})
            spawn.assert_not_called()
        self.assertIn(name, pool.retry_at)
        self.assertFalse(broadcast_ready())

    def test_personal_bark_status_independent_of_secretary_module(self):
        ModuleSwitch.objects.create(key="private_notices", enabled=False)
        pulse("deliver_bark_notifications")
        response = self.client.get("/api/bark/runtime-status/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "network_enabled": True, "account_network_enabled": True,
            "worker_running": True, "listener_running": False,
        })
        self.assertEqual(self.client.get("/api/private-notices/overview/").status_code, 403)
        self.assertTrue(set_module("bark", enabled=False, version=0))
        self.assertEqual(self.client.get("/api/bark/runtime-status/").status_code, 403)

    def test_optional_freeze_workers_wait_for_configuration_without_degrading_tron(self):
        self.assertTrue(set_module("accounts", enabled=False, version=0))
        response = self.client.get(ROOT)
        self.assertEqual(response.status_code, 200)
        pending = item(response.json(), "freeze_pending", "workers")
        sources = item(response.json(), "monitor_freeze_sources", "workers")
        self.assertEqual(pending["state"], "waiting")
        self.assertIn("交易池", pending["detail"])
        self.assertEqual(sources["state"], "waiting")
        self.assertIn("Telegram 账号", sources["detail"])
        self.assertEqual(item(response.json(), "tron")["state"], "waiting")

    def test_disabled_modules_exclude_late_heartbeats_and_reopen_requires_fresh_progress(self):
        NetworkSwitch.objects.bulk_create([
            NetworkSwitch(key=key, enabled=True) for key in ("telegram_account", "tron", "bark", "private_notice")
        ])
        self.enterContext(patch("botcore.runtime_status.pending_url", return_value="https://node.invalid"))
        self.enterContext(patch("botcore.tron.redis_store.get_tron_store", return_value=MemoryTronStore()))
        cases = {
            "accounts": ("bark_listener", "freeze_sentinel"),
            "bark": ("bark_listener", "bark_monitor", "deliver_bark_notifications"),
            "private_notices": ("deliver_private_notices",),
            "commerce": ("recharge",),
            "recharge": ("recharge",),
            "tron": ("recharge", "scan_tron_blocks", "monitor_tron", "bark_monitor",
                     "freeze_sentinel", "freeze_pending", "monitor_freeze_sources"),
        }
        for key, workers in cases.items():
            with self.subTest(module=key):
                self.assertTrue(set_module(key, enabled=False, version=0))
                for name in workers:
                    pulse(name)
                report = self.client.get(ROOT).json()
                for name in workers:
                    row = item(report, name, "workers")
                    self.assertEqual((row["state"], row.get("required"), row["heartbeat_at"]),
                                     ("stopped", False, None), name)
                    self.assertIn("模块管理", row["detail"])
                if key in ("accounts", "bark"):
                    self.assertFalse(bark_status()["listener_running"])
                if key == "bark":
                    self.assertFalse(bark_status()["worker_running"])
                self.assertTrue(set_module(key, enabled=True, version=1))
                report = self.client.get(ROOT).json()
                for name in workers:
                    self.assertEqual(item(report, name, "workers")["state"], "stale", name)
                    pulse(name)
                report = self.client.get(ROOT).json()
                for name in workers:
                    self.assertEqual(item(report, name, "workers")["state"], "running", name)

    def test_freeze_sources_follow_allowed_accounts_or_independent_pending_node(self):
        for key in ("telegram_account", "tron", "bark"):
            NetworkSwitch.objects.create(key=key, enabled=True)
        self.assertTrue(set_module("commerce", enabled=False, version=0))
        name = "monitor_freeze_sources"
        pulse(name, state="error", reason="storage_error")
        self.assertTrue(set_module("accounts", enabled=False, version=0))
        for task in ("scan_tron_blocks", "monitor_tron", "deliver_bark_notifications"):
            pulse(task)
        for task in ("bark_listener", "recharge"):
            pulse(task, state="error", reason="storage_error")
        self.assertNotIn(name, supervisor.worker_commands())
        report = self.client.get(ROOT).json()
        worker = item(report, name, "workers")
        self.assertEqual(worker["state"], "waiting")
        self.assertIn("模块管理", worker["detail"])
        self.assertIsNone(worker["heartbeat_at"])
        for network in ("bark", "tron"):
            self.assertEqual(item(report, network)["state"], "running")
            self.assertIsNone(item(report, network)["last_error_at"])
        with (
            patch.object(supervisor, "pending_url", return_value="https://node.invalid"),
            patch("botcore.runtime_status.pending_url", return_value="https://node.invalid"),
        ):
            self.assertIn(name, supervisor.worker_commands())
            pulse(name)
            self.assertEqual(item(self.client.get(ROOT).json(), name, "workers")["state"], "running")
        self.assertTrue(set_module("accounts", enabled=True, version=1))
        self.assertIn(name, supervisor.worker_commands())
        self.assertEqual(item(self.client.get(ROOT).json(), name, "workers")["state"], "stale")
        self.assertEqual(self.write("tron", False, 1, confirm_recharges=0).status_code, 404)
        for task in (name, "freeze_sentinel", "bark_monitor"):
            pulse(task)
        report = self.client.get(ROOT).json()
        for task in (name, "freeze_sentinel", "bark_monitor"):
            self.assertEqual(item(report, task, "workers")["state"], "running", task)


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class RetiredNetworkConcurrencyTests(TransactionTestCase):
    def test_concurrent_legacy_writers_cannot_recreate_a_disabled_state(self):
        clients = [APIClient(), APIClient()]
        for i, client in enumerate(clients):
            client.force_login(get_user_model().objects.create_superuser(f"operator-{i}"))
        barrier = Barrier(2, timeout=15)

        def write(client, enabled):
            try:
                barrier.wait()
                return client.patch(
                    "/api/network-controls/bark/", {"enabled": enabled, "version": 0}, format="json",
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            for enabled in (False, True):
                with self.subTest(enabled=enabled):
                    statuses = list(pool.map(write, clients, (enabled, enabled)))
                    self.assertEqual(statuses, [404, 404])
                    self.assertFalse(ModuleSwitch.objects.exists())
                    self.assertFalse(NetworkSwitch.objects.exists())
                    self.assertFalse(LogEntry.objects.exists())
