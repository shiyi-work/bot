"""验证模块管理入口、并发更新和运行时依赖关系。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from botcore.models import ModuleSwitch, NetworkSwitch, OperationLogSettings
from botcore.modules import MODULES, disabled_modules, lock_module_switch, module_enabled, module_snapshot
from botcore.tests.test_reply_sqlite_locks import sqlite_error


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class ModuleManagementTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("module-manager")
        self.client = APIClient()
        self.client.force_login(self.admin)

    def update(self, key, enabled, version=0):
        return self.client.patch(f"/api/modules/{key}/", {"version": version, "enabled": enabled}, format="json")

    def test_superuser_and_csrf_required(self):
        self.client.logout()
        self.assertEqual(self.client.get("/api/modules/").status_code, 401)
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        self.assertEqual(self.update("dashboard", False).status_code, 403)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.admin)
        self.assertEqual(self.update("dashboard", False).status_code, 403)
        self.assertFalse(ModuleSwitch.objects.exists())
        session = self.client.get("/api/backoffice/session/").json()
        self.assertIn("modules.manage", session["capabilities"])
        response = self.client.patch(
            "/api/modules/dashboard/", {"version": 0, "enabled": False}, format="json",
            HTTP_X_CSRFTOKEN=session["csrf_token"],
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(module_enabled("dashboard"))

    def test_legacy_foundation_settings_are_read_only_and_retained_for_audit(self):
        core = {"directory", "buttons", "settings", "logs", "releases"}
        initial = {row["key"]: row for row in self.client.get("/api/modules/").json()["modules"]}
        self.assertEqual({key for key, row in initial.items() if not row["switchable"]}, core)
        for key in core:
            with self.subTest(key=key):
                self.assertIsNone(initial[key]["legacy_enabled"])
                self.assertEqual(initial[key]["requires"], [])
                ModuleSwitch.objects.create(pk=key, enabled=False, version=4)
                for value in (True, False):
                    response = self.update(key, value, 4)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["code"], "module_not_switchable")
        rows = {row["key"]: row for row in self.client.get("/api/modules/").json()["modules"]}
        for key in core:
            self.assertEqual((rows[key]["legacy_enabled"], rows[key]["version"]), (False, 4))
            self.assertTrue(rows[key]["enabled"] and rows[key]["effective"])
        self.assertTrue(core.isdisjoint(self.client.get("/api/backoffice/session/").json()["disabled_modules"]))

    def test_lock_does_not_materialize_a_legacy_private_message_override(self):
        ModuleSwitch.objects.create(pk="directory", enabled=False, version=4)
        for key in ("private_messages", "directory", "unknown"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                lock_module_switch(key)
        self.assertFalse(module_enabled("private_messages"))
        self.assertEqual(list(ModuleSwitch.objects.values_list("key", flat=True)), ["directory"])

    def test_legacy_telegram_gate_stays_off_until_an_explicit_versioned_reopen(self):
        ModuleSwitch.objects.create(pk="telegram", enabled=False, version=4)
        initial = {row["key"]: row for row in self.client.get("/api/modules/").json()["modules"]}
        self.assertTrue(initial["telegram"]["switchable"])
        self.assertEqual(initial["telegram"]["state"], "disabled")
        self.assertFalse(initial["telegram"]["effective"])
        for key in ("welcome", "clone", "id_query", "broadcasts", "support"):
            self.assertTrue(initial[key]["enabled"])
            self.assertEqual(initial[key]["blocking_reason"]["requires"], ["telegram"])
        self.assertTrue(module_enabled("directory", "buttons"))
        self.assertEqual(self.update("telegram", True, 3).status_code, 409)
        self.assertFalse(module_enabled("telegram"))
        result = self.update("telegram", True, 4)
        self.assertEqual(result.status_code, 200)
        rows = {row["key"]: row for row in result.json()["modules"]}
        self.assertEqual(rows["telegram"]["version"], 5)
        self.assertTrue(rows["telegram"]["effective"])
        self.assertTrue(rows["welcome"]["effective"])

    def test_storage_failure_does_not_acknowledge_or_commit_an_incomplete_update(self):
        with patch("botcore.api.modules.module_states", side_effect=DatabaseError("内部故障")):
            for response in (self.client.get("/api/modules/"), self.update("commerce", False)):
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["code"], "module_unavailable")
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn("内部故障", response.json()["detail"])
        self.assertFalse(ModuleSwitch.objects.exists())
        self.assertFalse(LogEntry.objects.exists())

    def test_authenticated_changes_require_audit_even_with_routine_logs_off(self):
        OperationLogSettings.objects.create(pk=1, operation_log_enabled=False)
        self.assertEqual(self.update("dashboard", False).status_code, 200)
        self.assertEqual(self.update("dashboard", True).status_code, 409)
        entry = LogEntry.objects.get(user=self.admin, object_id="dashboard")
        self.assertIn("从开启改为关闭", entry.change_message)
        self.assertIn("0 → 1", entry.change_message)
        with patch.object(LogEntry.objects, "log_actions", side_effect=DatabaseError("内部故障")):
            self.assertEqual(self.update("dashboard", True, 1).status_code, 503)
        self.assertTrue(ModuleSwitch.objects.filter(pk="dashboard", enabled=False, version=1).exists())
        self.assertEqual(LogEntry.objects.count(), 1)
        self.assertEqual(self.update("dashboard", True, 1).status_code, 200)
        entry = LogEntry.objects.latest("pk")
        self.assertIn("从关闭改为开启", entry.change_message)
        self.assertIn("1 → 2", entry.change_message)

    def test_revoked_role_is_checked_again_at_save(self):
        get_user_model().objects.filter(pk=self.admin.pk).update(is_staff=False)
        with patch("botcore.api.operator_access.backoffice_user_capabilities", return_value={"modules.manage"}):
            self.assertEqual(self.update("dashboard", False).status_code, 403)
        self.assertFalse(ModuleSwitch.objects.exists())
        self.assertFalse(LogEntry.objects.exists())

    @patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="0")
    def test_fresh_database_parent_and_independent_child_switches(self):
        self.assertEqual(disabled_modules(), {"lightsail"})
        initial = self.client.get("/api/modules/")
        self.assertIn("no-store", initial["Cache-Control"])
        self.assertEqual({item["key"] for item in initial.json()["modules"]}, MODULES.keys())
        self.assertTrue(all(set(spec.requires) <= MODULES.keys() for spec in MODULES.values()))
        response = self.update("commerce", False)
        self.assertEqual(response.status_code, 200)
        rows = {row["key"]: row for row in response.json()["modules"]}
        self.assertEqual(rows["commerce"]["state"], "disabled")
        self.assertEqual(rows["commerce"]["blocking_reason"]["code"], "operator_disabled")
        self.assertEqual(rows["products"]["state"], "waiting_dependency")
        self.assertTrue(rows["products"]["enabled"])
        self.assertFalse(rows["products"]["effective"])
        self.assertEqual(rows["products"]["blocking_reason"]["requires"], ["commerce"])
        self.assertFalse(module_enabled("products"))
        self.assertTrue(module_enabled("tron"))
        self.assertEqual(self.update("orders", False).status_code, 200)
        response = self.update("commerce", True, 1)
        self.assertEqual(response.status_code, 200)
        rows = {row["key"]: row for row in response.json()["modules"]}
        self.assertEqual(rows["products"]["state"], "enabled")
        self.assertIsNone(rows["products"]["blocking_reason"])
        self.assertEqual(rows["orders"]["state"], "disabled")
        self.assertTrue(module_enabled("products", "recharge"))
        self.assertFalse(module_enabled("orders"))
        result = self.update("tron", False).json()
        recharge = next(row for row in result["modules"] if row["key"] == "recharge")
        self.assertTrue(recharge["enabled"])
        # 站内充值码和历史单据不依赖查链，新建链上充值单另行检查核验状态。
        self.assertTrue(recharge["effective"])
        self.assertEqual(
            set(self.client.get("/api/backoffice/session/").json()["disabled_modules"]),
            {"orders", "lightsail", "tron"},
        )
        self.assertEqual(self.update("lightsail", True).status_code, 200)
        self.assertTrue(module_enabled("lightsail"))

    def test_stale_and_invalid_writes_cannot_overwrite(self):
        self.assertEqual(self.update("modules", False).status_code, 404)
        for bad in ("false", 1, None):
            self.assertEqual(self.update("tron", bad).status_code, 400)
        self.assertEqual(self.update("tron", True, False).status_code, 400)
        self.assertEqual(self.update("tron", True, 2**53 - 1).status_code, 400)
        self.assertEqual(self.update("tron", False).status_code, 200)
        self.assertEqual(self.update("tron", True).status_code, 409)
        self.assertEqual(self.update("tron", False, 1).status_code, 200)
        self.assertEqual(self.update("tron", True, 1).status_code, 409)
        self.assertFalse(module_enabled("tron"))

    def test_switches_reject_duplicate_json_keys_before_any_write(self):
        for path, payload in (
            ("modules/telegram", '{"enabled":false,"enabled":true,"version":0}'),
            ("modules/telegram", '{"enabled":true,"version":7,"version":0}'),
        ):
            with self.subTest(path=path):
                response = self.client.patch(f"/api/{path}/", payload, content_type="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("重复", response.json()["detail"])
        self.assertFalse(ModuleSwitch.objects.exists())
        self.assertFalse(NetworkSwitch.objects.exists())
        self.assertFalse(LogEntry.objects.exists())

    def test_switch_request_size_limit_is_inclusive(self):
        payload = b'{"enabled":false,"version":0}'.ljust(16_384)
        for path in ("/api/modules/dashboard/",):
            with self.subTest(path=path):
                response = self.client.patch(path, payload + b" ", content_type="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("过大", response.json()["detail"])
        self.assertFalse(ModuleSwitch.objects.exists())
        self.assertFalse(NetworkSwitch.objects.exists())
        self.assertFalse(LogEntry.objects.exists())
        for path in ("/api/modules/dashboard/",):
            with self.subTest(path=path):
                response = self.client.patch(path, payload, content_type="application/json")
                self.assertEqual(response.status_code, 200)

    def test_single_message_snapshot_is_released_even_on_failure(self):
        with self.assertRaises(ValueError), module_snapshot():
            self.assertTrue(module_enabled("commerce"))
            ModuleSwitch.objects.create(key="commerce", enabled=False)
            with self.assertNumQueries(0):
                self.assertTrue(module_enabled("commerce", "products"))
            raise ValueError
        self.assertFalse(module_enabled("commerce"))
        self.assertFalse(module_enabled("products"))
        self.assertFalse(module_enabled("unknown"))


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class ModuleConcurrencyTests(TransactionTestCase):
    @skipUnless(connection.vendor == "sqlite", "仅 SQLite 在锁竞争后重试事务。")
    def test_retry_rechecks_role_after_rolling_back_change_and_audit(self):
        admin = get_user_model().objects.create_superuser("module-manager")
        client = APIClient()
        client.force_login(admin)

        def revoke(_delay):
            self.assertFalse(connection.in_atomic_block)
            self.assertFalse(ModuleSwitch.objects.exists())
            self.assertFalse(LogEntry.objects.exists())
            get_user_model().objects.filter(pk=admin.pk).update(is_superuser=False)

        # 首次写入及审计已完成，回读时遇锁；等待期间管理员被撤权。
        with (
            patch("botcore.api.modules.module_states", side_effect=sqlite_error(sqlite3.SQLITE_LOCKED_SHAREDCACHE)),
            patch("botcore.db_retry.time.sleep", side_effect=revoke) as wait,
        ):
            response = client.patch("/api/modules/dashboard/", {"enabled": False, "version": 0}, format="json")
        wait.assert_called_once()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ModuleSwitch.objects.exists())
        self.assertFalse(LogEntry.objects.exists())

    def test_opposite_choices_from_same_version_commit_one_change_and_audit(self):
        clients = [APIClient(enforce_csrf_checks=True) for _ in range(2)]
        admins = [get_user_model().objects.create_superuser(f"module-manager-{i}") for i in range(2)]
        for client, admin in zip(clients, admins):
            client.force_login(admin)

        def dashboard(response):
            return next(row for row in response.json()["modules"] if row["key"] == "dashboard")

        # 首次保存和已有版本更新分别覆盖 INSERT 与条件 UPDATE。
        for version in (0, 1):
            with self.subTest(version=version):
                barrier = Barrier(2, timeout=15)

                def write(index):
                    try:
                        client = clients[index]
                        token = client.get("/api/backoffice/session/").json()["csrf_token"]
                        current = dashboard(client.get("/api/modules/"))
                        self.assertEqual(current["version"], version)
                        barrier.wait()
                        return client.patch(
                            "/api/modules/dashboard/", {"enabled": bool(index), "version": current["version"]},
                            format="json", HTTP_X_CSRFTOKEN=token,
                        )
                    finally:
                        connections.close_all()

                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = list(pool.map(write, range(2)))
                statuses = [response.status_code for response in responses]
                self.assertCountEqual(statuses, [200, 409])
                winner = statuses.index(200)
                self.assertEqual(responses[1 - winner].json()["code"], "module_conflict")
                row = dashboard(responses[winner])
                self.assertEqual((row["enabled"], row["version"]), (bool(winner), version + 1))
                for client in clients:
                    self.assertEqual(dashboard(client.get("/api/modules/")), row)
                entries = LogEntry.objects.filter(object_id="dashboard")
                self.assertEqual(entries.count(), version + 1)
                audit = entries.latest("pk")
                self.assertEqual(audit.user_id, admins[winner].pk)
                self.assertIn(f"版本 {version} → {version + 1}", audit.change_message)
