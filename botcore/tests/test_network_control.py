"""网络许可、版本冲突和本地心跳状态的回归测试。"""

import os
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from botcore.models import ModuleSwitch, NetworkHeartbeat, NetworkSwitch
from botcore.network import NETWORKS, lock_network, network_enabled, network_enabled_strict, network_snapshot
from botcore.network_health import TTL, generation, pulse


ROOT = "/api/network-controls/"
ENV = {f"ENABLE_{key.upper()}_NETWORK": "0" for key in NETWORKS}


def item(data, key):
    return next(row for row in data["networks"] if row["key"] == key)


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True, ENABLE_AWS_LIGHTSAIL_NETWORK=False)
class NetworkControlTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        self.admin = get_user_model().objects.create_superuser("network-admin")
        self.client = APIClient()
        self.client.force_login(self.admin)

    def write(self, key, enabled, version=0):
        return self.client.patch(ROOT + key + "/", {"enabled": enabled, "version": version}, format="json")

    def test_environment_default_and_database_choice(self):
        with patch.dict(os.environ, ENABLE_TELEGRAM_NETWORK="1"):
            self.assertTrue(lock_network("telegram"))
            response = self.client.get(ROOT)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            self.assertTrue(item(response.json(), "telegram")["enabled"])
            self.assertEqual(item(response.json(), "telegram")["source"], "environment")
            self.assertEqual(self.write("telegram", False).status_code, 200)
            self.assertFalse(network_enabled("telegram"))
        self.assertEqual(NetworkSwitch.objects.get(pk="telegram").version, 1)

    def test_all_network_keys_round_trip_without_confirmations(self):
        for key in NETWORKS:
            response = self.write(key, True)
            self.assertEqual(response.status_code, 200, key)
            current = item(response.json(), key)
            self.assertEqual((current["enabled"], current["version"]), (True, 1))
            self.assertEqual(self.write(key, False, 1).status_code, 200)
            self.assertFalse(network_enabled(key))

    def test_stale_version_and_unknown_fields_do_not_mutate(self):
        self.assertEqual(self.write("telegram", True, version=2).status_code, 409)
        response = self.client.patch(ROOT + "telegram/", {"enabled": True, "version": 0, "extra": 1}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(NetworkSwitch.objects.exists())
    def test_permission_and_csrf_requirements(self):
        self.client.logout()
        self.assertEqual(self.client.get(ROOT).status_code, 401)
        ordinary = get_user_model().objects.create_user("ordinary", is_staff=True)
        self.client.force_login(ordinary)
        self.assertEqual(self.write("telegram", True).status_code, 403)

    def test_database_error_fails_closed_and_strict_read_preserves_error(self):
        with patch.object(NetworkSwitch.objects, "filter", side_effect=DatabaseError("temporary")):
            with patch.dict(os.environ, ENABLE_TRON_NETWORK="1"):
                self.assertFalse(network_enabled("tron"))
                with self.assertRaises(DatabaseError):
                    network_enabled_strict("tron")

    def test_network_report_exposes_worker_state_and_generation(self):
        self.write("telegram", True)
        revision = generation("run_bot")
        pulse("run_bot", generation=revision)
        pulse("process_private_messages", generation=generation("process_private_messages"))
        response = self.client.get(ROOT)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(item(response.json(), "telegram")["state"], "running")
        NetworkHeartbeat.objects.filter(pk="run_bot").update(
            heartbeat_at=NetworkHeartbeat.objects.get(pk="run_bot").heartbeat_at - TTL,
        )
        self.assertEqual(item(self.client.get(ROOT).json(), "telegram")["state"], "partial")

    def test_network_write_and_audit_are_atomic(self):
        with patch.object(LogEntry.objects, "log_actions", side_effect=DatabaseError):
            self.assertEqual(self.write("tron", True).status_code, 503)
        self.assertFalse(NetworkSwitch.objects.exists())
