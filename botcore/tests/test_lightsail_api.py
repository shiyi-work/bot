"""隔离云端客户端，验证后台权限、凭据保护、目标校验与写入重放。"""

from datetime import timedelta
from unittest.mock import ANY, call, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.crypto import decrypt_text
from botcore.lightsail.client import LightsailError
from botcore.models import LightsailAccount, LightsailOperation, ModuleSwitch, NetworkHeartbeat, NetworkSwitch
from botcore.network_health import generation


ACCOUNTS = "/api/lightsail/accounts/"
REGION = "us-east-1"
ACCESS = "TEST" + "A" * 16
SECRET = "synthetic" * 4 + "+/=="
INSTANCE = {
    "name": "test-node", "identity": "a" * 64, "state": "running", "zone": "us-east-1a",
    "bundle_id": "nano_3_0", "blueprint_id": "os-test", "public_ip": "192.0.2.1",
    "private_ip": "10.0.0.1", "created_at": "2026-01-01T00:00:00+00:00",
}
CATALOG = {
    "zones": ["us-east-1a"],
    "blueprints": [{"id": "os-test", "name": "Test", "platform": "LINUX_UNIX", "version": "1", "min_power": 100}],
    "bundles": [{
        "id": "nano_3_0", "price": 5.0, "ram_gb": 0.5, "cpu": 2, "disk_gb": 20, "transfer_gb": 1000,
        "platforms": ["LINUX_UNIX"], "power": 200,
    }],
}
RESULT = {"operation_id": "test-operation", "status": "Started"}


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True, ENABLE_AWS_LIGHTSAIL_NETWORK=True)
class LightsailAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("lightsail-admin")
        ModuleSwitch.objects.create(key="lightsail", enabled=True)

    def setUp(self):
        self.enterContext(patch("botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("禁止联网")))
        self.sdk = self.enterContext(patch("botcore.lightsail.service.LightsailClient", autospec=True))
        self.aws = self.sdk.return_value
        self.aws.instances.return_value = [INSTANCE]
        self.aws.instance.return_value = INSTANCE
        self.aws.catalog.return_value = CATALOG
        self.aws.act.return_value = self.aws.create.return_value = RESULT
        self.client = APIClient()
        self.client.force_login(self.admin)

    def account(self, **changes):
        response = self.client.post(ACCOUNTS, {
            "name": "测试账号", "region": REGION, "enabled": True,
            "access_key_id": ACCESS, "secret_access_key": SECRET, **changes,
        }, format="json")
        self.assertEqual(response.status_code, 201)
        account = response.json()
        self.url = f"{ACCOUNTS}{account['id']}/"
        self.scope = {"version": account["version"], "region": REGION}
        return account

    def action(self, **changes):
        return self.client.post(self.url + "actions/", {
            **self.scope, "request_id": str(uuid4()), "confirm": True, "action": "reboot",
            "name": INSTANCE["name"], "identity": INSTANCE["identity"], **changes,
        }, format="json")

    def create(self, **changes):
        return self.client.post(self.url + "instances/", {
            **self.scope, "request_id": str(uuid4()), "confirm": True, "name": "new-node",
            "zone": "us-east-1a", "blueprint_id": "os-test", "bundle_id": "nano_3_0", "price": 5, **changes,
        }, format="json")

    def test_only_staff_superuser_with_csrf_can_operate_even_on_loopback(self):
        self.account()
        self.client.logout()
        self.assertEqual(self.client.get(ACCOUNTS).status_code, 401)
        with override_settings(DEBUG=True, BOT_BACKOFFICE_REQUIRE_AUTH=False):
            self.assertNotIn("lightsail.manage", self.client.get("/api/backoffice/session/").json()["capabilities"])
            self.assertIn(self.action().status_code, (401, 403))
        for flags in ({"is_staff": True}, {"is_superuser": True}):
            self.client.force_login(get_user_model().objects.create_user(next(iter(flags)), **flags))
            self.assertEqual(self.client.get(ACCOUNTS).status_code, 403)
            self.assertEqual(self.action().status_code, 403)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.admin)
        self.assertIn("lightsail.manage", self.client.get("/api/backoffice/session/").json()["capabilities"])
        self.assertEqual(self.action().status_code, 403)
        self.sdk.assert_not_called()

    def test_credentials_encrypted_rotated_together_and_account_removal_is_local(self):
        account = self.account()
        row = LightsailAccount.objects.get()
        directory = self.client.get(ACCOUNTS)
        self.assertIn("no-store", directory["Cache-Control"])
        self.assertIn(REGION, directory.json()["regions"])
        self.assertEqual(directory.json()["accounts"], [account])
        for stored, plain in ((row.access_key_ciphertext, ACCESS), (row.secret_key_ciphertext, SECRET)):
            self.assertNotIn(plain, stored)
            self.assertEqual(decrypt_text(stored), plain)
            self.assertNotIn(plain, directory.content.decode())
            self.assertNotIn(stored, directory.content.decode())
        version = account["version"]
        for invalid in (
            {"access_key_id": ACCESS}, {"secret_access_key": SECRET}, {"region": "invalid.example"},
            {"access_key_id": "ASIA" + "B" * 16, "secret_access_key": SECRET},
            {"access_key_id": ACCESS, "secret_access_key": "fernet:bad"},
        ):
            response = self.client.patch(self.url, {"version": version, **invalid}, format="json")
            self.assertEqual(response.status_code, 400)
        updated = self.client.patch(self.url, {"version": version, "name": "已改名"}, format="json").json()
        row.refresh_from_db()
        self.assertEqual(decrypt_text(row.secret_key_ciphertext), SECRET)
        self.assertEqual(self.client.delete(f"{self.url}?version={version}").status_code, 409)
        self.assertEqual(self.action().status_code, 409)
        rotated = self.client.patch(self.url, {
            "version": updated["version"], "access_key_id": "B" * 20, "secret_access_key": "C" * 40,
        }, format="json").json()
        row.refresh_from_db()
        self.assertEqual(decrypt_text(row.access_key_ciphertext), "B" * 20)
        self.assertEqual(decrypt_text(row.secret_key_ciphertext), "C" * 40)
        self.assertEqual(self.client.delete(f"{self.url}?version={rotated['version']}").status_code, 204)
        self.assertFalse(LightsailAccount.objects.exists())
        self.sdk.assert_not_called()

    def test_network_account_and_module_switches_block_cloud_calls(self):
        self.account()
        with override_settings(ENABLE_AWS_LIGHTSAIL_NETWORK=False):
            self.assertTrue(self.client.get(ACCOUNTS).json()["network_enabled"])
        self.account(name="已停用", enabled=False, access_key_id="B" * 20)
        self.assertEqual(self.action().status_code, 409)
        ModuleSwitch.objects.filter(key="lightsail").delete()
        self.assertEqual(self.client.get(ACCOUNTS).status_code, 403)
        self.assertEqual(self.action().status_code, 403)
        self.assertEqual(LightsailAccount.objects.count(), 2)
        self.sdk.assert_not_called()

    def test_legacy_denials_do_not_block_the_enabled_lightsail_module(self):
        account = self.account()
        url = self.url + "instances/"
        NetworkSwitch.objects.create(key="aws_lightsail", enabled=False)
        with override_settings(ENABLE_AWS_LIGHTSAIL_NETWORK=False):
            self.assertTrue(self.client.get(ACCOUNTS).json()["network_enabled"])
            self.assertEqual(self.client.get(url, self.scope).json(), {"instances": [INSTANCE]})
        ModuleSwitch.objects.filter(pk="lightsail").update(enabled=False)
        self.assertEqual(self.client.get(url, self.scope).status_code, 403)
        self.assertTrue(LightsailAccount.objects.filter(pk=account["id"]).exists())
        self.aws.instances.assert_called_once()

    @patch("botcore.lightsail.service.pulse")
    def test_only_cloud_calls_report_health_and_successful_replay_does_not_call_aws(self, pulse):
        self.account()
        self.client.get(ACCOUNTS)
        pulse.assert_not_called()
        self.aws.instances.side_effect = LightsailError("模拟超时", 504)
        self.assertEqual(self.client.get(self.url + "instances/", self.scope).status_code, 504)
        revision = generation("aws_lightsail")
        pulse.assert_called_once_with("aws_lightsail", state="error", reason="request_failed", generation=revision)
        pulse.reset_mock()
        request_id = str(uuid4())
        self.assertEqual(self.action(request_id=request_id).json(), RESULT)
        self.assertEqual(pulse.call_args_list, [call("aws_lightsail", state="running", generation=revision)] * 2)
        pulse.reset_mock()
        NetworkSwitch.objects.update_or_create(key="aws_lightsail", defaults={"enabled": False, "version": 1})
        self.assertEqual(self.action(request_id=request_id).json(), RESULT)
        pulse.assert_not_called()
        self.assertEqual(self.action().status_code, 409)
        self.aws.act.assert_called_once()
        pulse.assert_called_once_with("aws_lightsail", state="running", generation=revision)

    def test_list_uses_selected_account_and_region_and_never_falls_back_on_bad_ciphertext(self):
        self.account()
        second = self.account(name="第二账号", access_key_id="B" * 20, secret_access_key="C" * 40, region="us-west-2")
        response = self.client.get(self.url + "instances/", self.scope)
        self.assertEqual(response.json(), {"instances": [INSTANCE]})
        self.sdk.assert_called_once_with("B" * 20, "C" * 40, REGION, before_read=ANY)
        self.sdk.reset_mock()
        LightsailAccount.objects.filter(pk=second["id"]).update(secret_key_ciphertext="fernet:broken")
        self.assertEqual(self.action().status_code, 409)
        self.sdk.assert_not_called()

    def test_create_checks_live_catalog_cost_confirmation_and_replay(self):
        self.account()
        self.assertEqual(self.client.get(self.url + "catalog/", self.scope).json(), CATALOG)
        for changes in ({"confirm": False}, {"confirm": "true"}, {"region": "invalid.example"}, {"request_id": ""}):
            self.assertEqual(self.create(**changes).status_code, 400)
        for changes in ({"price": 4.99}, {"zone": "us-east-1b"}, {"bundle_id": "missing"}):
            self.assertEqual(self.create(**changes).status_code, 409)
        for incompatible in ({"power": 99}, {"platforms": ["WINDOWS"]}):
            self.aws.catalog.return_value = {**CATALOG, "bundles": [{**CATALOG["bundles"][0], **incompatible}]}
            self.assertEqual(self.create().status_code, 409)
        self.aws.create.assert_not_called()
        self.aws.catalog.return_value = CATALOG
        request_id = str(uuid4())
        for _ in range(2):
            response = self.create(request_id=request_id)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json(), RESULT)
        self.assertEqual(self.create(request_id=request_id, name="other-node").status_code, 409)
        self.aws.create.assert_called_once_with("new-node", "us-east-1a", "os-test", "nano_3_0")

    def test_rejects_unconfirmed_delete_reused_name_and_incompatible_state(self):
        self.account()
        for change in ({"action": "delete"}, {"action": "delete", "confirm_name": "other"}, {"action": "unknown"}):
            self.assertEqual(self.action(**change).status_code, 400)
        self.assertEqual(self.action(action="delete", confirm_name="test-node", identity="b" * 64).status_code, 409)
        self.assertEqual(self.action(action="start").status_code, 409)
        self.aws.act.assert_not_called()

    def test_disabling_account_during_preflight_prevents_cloud_mutation(self):
        account = self.account()

        def disable_account(name):
            LightsailAccount.objects.filter(pk=account["id"]).update(enabled=False, version=account["version"] + 1)
            return INSTANCE

        self.aws.instance.side_effect = disable_account
        self.assertEqual(self.action().status_code, 409)
        self.aws.act.assert_not_called()

    def test_disabling_network_during_preflight_prevents_cloud_mutation(self):
        self.account()

        def close_network():
            ModuleSwitch.objects.filter(pk="lightsail").update(enabled=False)
            return CATALOG

        self.aws.catalog.side_effect = close_network
        response = self.create()
        self.assertEqual(response.status_code, 403)
        self.assertIn("模块", response.json()["detail"])
        self.assertFalse(LightsailOperation.objects.exists())
        self.aws.create.assert_not_called()

    def test_reopening_network_during_preflight_requires_a_new_check(self):
        self.account()
        switch = ModuleSwitch.objects.get(pk="lightsail")

        def change_version(name):
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=3)
            return INSTANCE

        self.aws.instance.side_effect = change_version
        self.assertEqual(self.action().status_code, 409)
        self.aws.act.assert_not_called()
        self.assertFalse(LightsailOperation.objects.exists())
        self.assertFalse(NetworkHeartbeat.objects.filter(pk="aws_lightsail").exists())

    def test_switch_change_after_dispatch_keeps_receipt_but_cannot_refresh_new_heartbeat(self):
        self.account()
        switch = ModuleSwitch.objects.get(pk="lightsail")
        request_id = str(uuid4())

        def close_network(action, name):
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            return RESULT

        self.aws.act.side_effect = close_network
        self.assertEqual(self.action(request_id=request_id).json(), RESULT)
        self.assertEqual(self.action(request_id=request_id).status_code, 403)
        ModuleSwitch.objects.filter(pk="lightsail").update(enabled=True, version=3)
        self.assertEqual(self.action(request_id=request_id).json(), RESULT)
        self.aws.act.assert_called_once()
        observed = NetworkHeartbeat.objects.get(pk="aws_lightsail")
        self.assertEqual(observed.state, "running")
        self.assertNotEqual(observed.generation, generation("aws_lightsail"))

    def test_revoking_operator_during_preflight_prevents_cloud_mutation(self):
        self.account()

        def revoke_operator(name):
            get_user_model().objects.filter(pk=self.admin.pk).update(is_staff=False)
            return INSTANCE

        self.aws.instance.side_effect = revoke_operator
        self.assertEqual(self.action().status_code, 403)
        self.assertFalse(LightsailOperation.objects.exists())
        self.aws.act.assert_not_called()

    def test_second_request_cannot_override_an_inflight_operation(self):
        self.account()

        def competing_request(action, name):
            # 在首个云端调用尚未回执时，模拟带独立请求编号的并发操作。
            self.aws.act.side_effect = None
            self.assertEqual(self.action(action="stop").status_code, 409)
            return RESULT

        self.aws.act.side_effect = competing_request
        self.assertEqual(self.action().status_code, 202)
        self.aws.act.assert_called_once()

    def test_account_lock_wait_does_not_consume_the_cloud_request_lease(self):
        self.account()
        started = timezone.now()
        lock = LightsailAccount.objects.select_for_update

        def delayed_lock():
            clock.return_value = started + timedelta(minutes=3)
            return lock()

        def during_call(action, name):
            self.aws.act.side_effect = None
            self.assertEqual(self.action().status_code, 409)
            return RESULT

        self.aws.act.side_effect = during_call
        with patch("botcore.lightsail.service.timezone.now", return_value=started) as clock:
            with patch.object(LightsailAccount.objects, "select_for_update", side_effect=delayed_lock):
                self.assertEqual(self.action().status_code, 202)
        self.aws.act.assert_called_once()

    def test_late_preflight_cannot_reuse_a_newer_expired_reservation(self):
        self.account()
        started = timezone.now()

        def interleave(name):
            self.aws.instance.side_effect = None
            self.assertEqual(self.action().status_code, 202)
            clock.return_value = started + timedelta(seconds=20)
            return INSTANCE

        self.aws.instance.side_effect = interleave
        with patch("botcore.lightsail.service.timezone.now", return_value=started) as clock:
            self.assertEqual(self.action().status_code, 409)
            self.aws.act.assert_called_once()
            self.assertEqual(self.action().status_code, 202)

    def test_actions_target_current_instance_and_replay_only_once(self):
        self.account()
        for action in ("start", "stop", "reboot", "delete"):
            with self.subTest(action=action):
                name = f"node-{action}"
                self.aws.instance.return_value = {
                    **INSTANCE, "name": name, "state": "stopped" if action == "start" else "running",
                }
                payload = {"name": name, "action": action, "request_id": str(uuid4())}
                if action == "delete":
                    payload["confirm_name"] = name
                for _ in range(2):
                    response = self.action(**payload)
                    self.assertEqual(response.status_code, 202)
                    self.assertEqual(response.json(), RESULT)
                self.aws.act.assert_called_once_with(action, name)
                self.aws.act.reset_mock()

    def test_uncertain_write_never_retries_same_request(self):
        self.account()
        request_id = str(uuid4())
        self.aws.act.side_effect = LightsailError("无法确认云端结果，请刷新。")
        self.assertEqual(self.action(request_id=request_id).status_code, 502)
        self.assertEqual(self.action().status_code, 409)
        # 占用过期只允许人工重新确认后的新请求，旧编号永远不能重放。
        LightsailOperation.objects.filter(pk=request_id).update(reserved_until=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.action(request_id=request_id).status_code, 409)
        self.aws.act.assert_called_once()
        self.aws.act.side_effect = None
        self.assertEqual(self.action().status_code, 202)
