from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.api.operator_access import OPERATOR_GROUP
from botcore.crypto import encrypt_text
from botcore.models import (
    BarkBinding, TelegramBot, TelegramBotGroup, TelegramGroup, TelegramLoginAccount, TelegramUser,
    TronAddress, TronFreezeBroadcast, TronFreezeSettings,
)
from botcore.tron.freeze_settings import create_broadcast


_ADDRESS = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
_OTHER = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


@override_settings(
    DEBUG=True,
    BOT_LOCAL_SUPPORT_SETTINGS=True,
    BOT_BACKOFFICE_REQUIRE_AUTH=False,
    ALLOWED_HOSTS=["127.0.0.1"],
)
class FreezeSettingsApiTests(TestCase):
    def setUp(self):
        self.client = APIClient(HTTP_HOST="127.0.0.1")
        self.account = TelegramLoginAccount.objects.create(
            label="测试账号", phone="+10000000001", telegram_id=987654321,
            status=TelegramLoginAccount.Status.LOGGED_IN, session_string="session",
            username="reader",
        )
        self.bot = TelegramBot.objects.create(
            name="冻结机器人", enabled=True, telegram_id=123456789,
            token_ciphertext=encrypt_text("123456789:offline"),
        )
        self.group = TelegramGroup.objects.create(
            telegram_id=-9007199254740993, title="冻结群", username="freeze_group",
            group_type=TelegramGroup.GroupType.SUPERGROUP, is_active=True,
        )
        self.bot_group = TelegramBotGroup.objects.create(
            bot=self.bot, group=self.group, title=self.group.title, username=self.group.username,
            group_type=self.group.group_type, message_count=1,
        )
        self.address = TronAddress.objects.create(address=_ADDRESS, label="监听地址", enabled=True)
        self.url = "/api/tron/freeze-settings/"
        self.broadcast_url = f"{self.url}broadcasts/"

    def broadcast_payload(self, **overrides):
        return {
            "version": self.client.get(self.url).json()["version"],
            "address_id": self.address.pk, "address": self.address.address,
            "group_id": self.bot_group.pk, "chat_id": str(self.group.telegram_id), **overrides,
        }

    def test_get_hides_credentials_and_lists_available_public_targets(self):
        available = {"pending_available": True, "sentinel_available": True, "broadcast_available": True}
        with patch.dict("os.environ", {
            "ENABLE_TRON_NETWORK": "1", "TRON_PENDING_API_URL": "https://node.example.test",
            "TRON_PENDING_API_ALLOWED_HOSTS": "node.example.test",
            "ENABLE_TELEGRAM_NETWORK": "1", "ENABLE_TELEGRAM_ACCOUNT_NETWORK": "0",
        }):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        payload = response.json()
        self.assertEqual(payload["accounts"], [{"id": self.account.pk, "name": "@reader"}])
        self.assertEqual(payload["groups"][0]["id"], self.bot_group.pk)
        self.assertEqual(payload["groups"][0]["chat_id"], str(self.group.telegram_id))
        self.assertEqual({k: payload[k] for k in available}, available)
        self.assertFalse(payload["pending_enabled"])
        self.assertIsNone(payload["sentinel_account"])
        self.assertFalse(TronFreezeSettings.objects.exists())
        for value in (self.account.phone, self.account.session_string, self.account.label, self.address.label):
            self.assertNotIn(value, str(payload))

    def test_patch_is_versioned_and_returns_current_snapshot(self):
        version = self.client.get(self.url).json()["version"]
        response = self.client.patch(
            self.url,
            {"version": version, "pending_enabled": True, "sentinel_account": self.account.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["pending_enabled"])
        self.assertEqual(payload["sentinel_account"], self.account.pk)
        self.assertNotEqual(payload["version"], version)

        stale = self.client.patch(
            self.url,
            {"version": version, "pending_enabled": False, "sentinel_account": None},
            format="json",
        )
        self.assertEqual(stale.status_code, 409)
        saved = TronFreezeSettings.objects.get()
        self.assertEqual(saved.sentinel_telegram_id, self.account.telegram_id)
        self.assertIsNotNone(saved.pending_since)
        self.assertIsNotNone(saved.sentinel_since)
        new = self.client.patch(self.url, {
            "version": payload["version"], "pending_enabled": True, "sentinel_account": None,
        }, format="json")
        self.assertEqual(new.status_code, 200)
        result = TronFreezeSettings.objects.get()
        self.assertEqual(saved.pending_since, result.pending_since)
        self.assertIsNone(result.sentinel_since)
        self.assertIsNone(result.sentinel_telegram_id)
        self.assertIsNone(result.sentinel_account)

    def test_invalid_session_or_bark_account_cannot_be_enabled(self):
        body = {
            "version": self.client.get(self.url).json()["version"], "pending_enabled": True,
            "sentinel_account": self.account.pk,
        }
        binding = BarkBinding.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id,
            user=TelegramUser.objects.create(telegram_id=self.account.telegram_id),
            device_key="fake-device", private_account=self.account, private_since=timezone.now(),
        )
        with patch.dict("os.environ", ENABLE_BARK_NETWORK="0"):
            self.assertEqual(self.client.get(self.url).json()["accounts"], [])
        with patch.dict("os.environ", ENABLE_BARK_NETWORK="1"):
            self.assertEqual(self.client.get(self.url).json()["accounts"], [])
            self.assertEqual(self.client.patch(self.url, body, format="json").status_code, 409)
        binding.delete()
        self.account.status = "session_expired"
        self.account.save()
        self.assertEqual(self.client.get(self.url).json()["accounts"], [])
        self.assertEqual(self.client.patch(self.url, body, format="json").status_code, 409)
        self.assertFalse(TronFreezeSettings.objects.exists())

    def test_relogin_as_other_identity_requires_explicit_rebind(self):
        body = {
            "version": self.client.get(self.url).json()["version"], "pending_enabled": False,
            "sentinel_account": self.account.pk,
        }
        response = self.client.patch(self.url, body, format="json")
        self.assertEqual(response.status_code, 200)
        self.account.telegram_id += 1
        self.account.save()
        updated = self.client.get(self.url).json()
        self.assertEqual(updated["accounts"], [])
        body["version"] = updated["version"]
        self.assertEqual(self.client.patch(self.url, body, format="json").status_code, 409)
        body["sentinel_account"] = None
        self.assertEqual(len(self.client.patch(self.url, body, format="json").json()["accounts"]), 1)

    def test_broadcast_create_is_idempotent_and_checks_group_identity(self):
        body = self.broadcast_payload()
        first = self.client.post(self.broadcast_url, body, format="json")
        self.assertEqual(first.status_code, 200)
        broadcast = first.json()["broadcasts"][0]
        self.assertEqual(broadcast["group_id"], self.bot_group.pk)
        self.assertEqual(broadcast["chat_id"], str(self.group.telegram_id))
        self.assertEqual(TronFreezeBroadcast.objects.get().telegram_bot_id, self.bot.telegram_id)
        self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 409)
        second = self.client.post(
            f"{self.url}broadcasts/",
            {**body, "version": first.json()["version"]},
            format="json",
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.json()["broadcasts"]), 1)

        mismatch = self.client.post(
            self.broadcast_url,
            {**body, "version": second.json()["version"], "chat_id": "-1009999999999"},
            format="json",
        )
        self.assertEqual(mismatch.status_code, 409)

    def test_broadcast_requires_matching_token_and_retries_after_recovery(self):
        body = self.broadcast_payload()
        for token in ("", "123:offline"):
            with self.subTest(has_token=bool(token)):
                self.bot.token_ciphertext = encrypt_text(token)
                self.bot.save(update_fields=["token_ciphertext"])
                result = self.client.post(self.broadcast_url, body, format="json")
                self.assertEqual(result.status_code, 409)
                self.assertNotIn("offline", str(result.json()))
                self.assertFalse(TronFreezeBroadcast.objects.exists())
                self.assertFalse(TronFreezeSettings.objects.exists())
        self.bot.token_ciphertext = encrypt_text("123456789:offline")
        self.bot.save(update_fields=["token_ciphertext"])
        self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 200)

    def test_broadcast_uses_legacy_environment_token_only_when_available(self):
        self.bot.token_ciphertext = ""
        self.bot.token_env_var = "FREEZE_TEST_TOKEN"
        self.bot.save(update_fields=["token_ciphertext", "token_env_var"])
        body = self.broadcast_payload()
        with patch.dict("os.environ", FREEZE_TEST_TOKEN=""):
            self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 409)
        self.assertFalse(TronFreezeBroadcast.objects.exists())
        with patch.dict("os.environ", FREEZE_TEST_TOKEN="123456789:offline"):
            self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 200)

    def test_broadcast_requires_negative_64_bit_chat_id(self):
        self.group.telegram_id = -(1 << 63)
        self.group.save(update_fields=["telegram_id"])
        body = self.broadcast_payload()
        for chat_id in ("0", "-0", "-01", "-9223372036854775809", "-9999999999999999999"):
            with self.subTest(chat_id=chat_id):
                response = self.client.post(self.broadcast_url, {**body, "chat_id": chat_id}, format="json")
                self.assertEqual(response.status_code, 400)
        self.assertFalse(TronFreezeBroadcast.objects.exists())
        response = self.client.post(self.broadcast_url, body, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["broadcasts"][0]["chat_id"], "-9223372036854775808")

    def test_broadcast_requires_enabled_address_and_exact_address(self):
        body = self.broadcast_payload(address=_OTHER)
        self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 409)
        self.address.enabled = False
        self.address.save(update_fields=["enabled"])
        self.assertEqual(self.client.post(self.broadcast_url, self.broadcast_payload(), format="json").status_code, 409)

    def test_version_write_failure_rolls_back_binding_and_retry_succeeds(self):
        current = TronFreezeSettings.objects.create()
        body = self.broadcast_payload()
        with (
            patch.object(TronFreezeSettings, "save", side_effect=OperationalError("模拟存储故障")),
            self.assertRaises(OperationalError),
        ):
            create_broadcast(**body)
        self.assertFalse(TronFreezeBroadcast.objects.exists())
        self.assertEqual(TronFreezeSettings.objects.get().version, current.version)
        self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 200)

    def test_broadcast_forbids_channel(self):
        self.group.group_type = TelegramGroup.GroupType.CHANNEL
        self.group.save()
        self.assertEqual(self.client.get(self.url).json()["groups"], [])
        self.assertEqual(self.client.post(self.broadcast_url, self.broadcast_payload(), format="json").status_code, 409)
        self.assertFalse(TronFreezeBroadcast.objects.exists())

    def test_identity_rotation_or_inactive_group_refuses_old_dialog(self):
        body = self.broadcast_payload()
        self.bot.telegram_id += 1
        self.bot.save()
        self.assertEqual(self.client.post(self.broadcast_url, body, format="json").status_code, 409)
        self.group.is_active = False
        self.group.save()
        self.assertEqual(self.client.get(self.url).json()["groups"], [])
        self.assertEqual(self.client.post(self.broadcast_url, self.broadcast_payload(), format="json").status_code, 409)
        self.assertFalse(TronFreezeBroadcast.objects.exists())

    def test_malformed_fields_do_not_create_configuration(self):
        body = self.broadcast_payload()
        for invalid in (
            {"address_id": True}, {"address_id": "1"}, {"group_id": -1}, {"address": "invalid"},
            {"chat_id": self.group.telegram_id}, {"chat_id": "123"}, {"secret": "x"},
        ):
            with self.subTest(invalid=invalid):
                response = self.client.post(self.broadcast_url, {**body, **invalid}, format="json")
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.patch(self.url, {
            "version": body["version"], "pending_enabled": "false", "sentinel_account": None,
        }, format="json").status_code, 400)
        self.assertFalse(TronFreezeSettings.objects.exists())

    def test_delete_is_idempotent_and_does_not_delete_recreated_binding(self):
        body = self.broadcast_payload()
        created = self.client.post(self.broadcast_url, body, format="json").json()
        pk = created["broadcasts"][0]["id"]
        self.assertEqual(self.client.delete(f"{self.broadcast_url}{pk}/").status_code, 200)
        self.assertEqual(self.client.delete(f"{self.broadcast_url}{pk}/").status_code, 200)
        new = self.client.post(self.broadcast_url, self.broadcast_payload(), format="json").json()
        self.assertNotEqual(new["broadcasts"][0]["id"], pk)
        self.assertEqual(self.client.delete(f"{self.broadcast_url}{pk}/").json(), new)

    @override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
    def test_endpoints_require_settings_permission(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        user = get_user_model().objects.create_user("operator")
        user.groups.add(Group.objects.get_or_create(name=OPERATOR_GROUP)[0])
        self.client.force_login(user)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.patch(self.url, {}, format="json").status_code, 403)
        self.assertEqual(self.client.post(self.broadcast_url, {}, format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"{self.broadcast_url}1/").status_code, 403)
        self.assertFalse(TronFreezeSettings.objects.exists())
