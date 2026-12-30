"""仅用合成设备检查后台换绑、归属、撤销及不可回显约束。"""

import fcntl
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.api.bot.bark_device import BarkDeviceUpdate
from botcore.crypto import decrypt_text, encrypt_text
from botcore.models import (
    BarkBinding, BarkPersonalNotice, BarkSetupDraft, ModuleSwitch, NetworkSwitch, OperationLog, TelegramBot, TelegramBotUser,
    TelegramLoginAccount, TelegramUser,
)
from botcore.private_notices.models import NoticePreference
from botcore.services.bark_bindings import perform_bark_action
from botcore.services.bark_content import apply_content_change, content_owner
from botcore.services.bark_device import change_device, masked_device_key


FIRST = "Synthetic-Primary-ABCD"
SECOND = "Synthetic-Other-WXYZ"


def make_owner(identity=815):
    bot = TelegramBot.objects.create(
        name="合成机器人", telegram_id=identity, enabled=True, token_ciphertext=encrypt_text(f"{identity}:synthetic"),
    )
    user = TelegramUser.objects.create(telegram_id=2**60 + identity)
    TelegramBotUser.objects.create(bot=bot, user=user, private_seen=True, private_telegram_bot_id=identity)
    return bot, user


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
@patch.dict(os.environ, ENABLE_BARK_NETWORK="1")
class BarkDeviceAPITests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("staff-admin")
        self.client = APIClient()
        self.client.force_login(self.admin)
        self.bot, self.user = make_owner()
        self.path = reverse("telegram-user-bark-device", args=[self.user.pk])
        self.url = f"{self.path}?bot={self.bot.pk}"
        self.owner = {"bot": self.bot, "user": self.user, "telegram_bot_id": self.bot.telegram_id}
        self.network = self.enterContext(patch("botcore.services.bark.HTTPSConnection"))
        self.addCleanup(self.network.assert_not_called)

    def get(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        return response.json()

    def change(self, state, key, status=200, **extra):
        response = self.client.patch(self.url, {
            "revision": state["revision"], "device_key": key, **extra,
        }, format="json")
        self.assertEqual(response.status_code, status, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        for secret in (FIRST, SECOND, "api.day.app", str(self.user.telegram_id)):
            self.assertNotIn(secret, response.content.decode())
        return response.json()

    def test_initial_setup_write_only_key_and_owner_confirmation(self):
        self.assertEqual(self.path, f"/api/users/{self.user.pk}/bark-device/")
        state = self.get()
        self.assertEqual(state, {
            "bot": self.bot.pk, "user": self.user.pk, "revision": state["revision"], "bound": False,
            "can_edit": True, "enabled": False, "masked_key": None, "private_enabled": False,
        })
        self.assertEqual(len(state["revision"]), 64)
        self.assertFalse(BarkBinding.objects.exists())
        self.assertFalse(NoticePreference.objects.exists())
        url = f"https://api.day.app/{FIRST}/title/body?group=synthetic"
        with self.assertLogs("botcore.api.operation_log_middleware") as logs:
            result = self.change(state, url)
        self.assertNotIn(FIRST, str(logs.output))
        self.assertNotIn(FIRST, str(list(OperationLog.objects.values())))
        self.assertEqual(result, self.get())
        self.assertEqual(result["masked_key"], "•" * 8 + "ABCD")
        self.assertTrue(result["bound"])
        self.assertFalse(result["enabled"])
        self.assertFalse(result["private_enabled"])
        binding = BarkBinding.objects.get()
        self.assertNotIn(FIRST, binding.device_key)
        self.assertEqual(decrypt_text(binding.device_key), FIRST)
        self.assertFalse(BarkPersonalNotice.objects.exists())
        self.change(state, SECOND, 409)
        self.assertEqual(self.change(result, FIRST), result)
        params = dict(bot=self.bot, telegram_bot_id=self.bot.telegram_id, telegram_user_id=self.user.telegram_id)
        menu = perform_bark_action(**params, action="status")
        self.assertEqual(menu.masked_key, result["masked_key"])
        same = perform_bark_action(**params, action="bind", value=FIRST)
        self.assertFalse(same.enabled)
        self.assertIn("恢复通知", same.message)
        self.assertIn("bark_pending_device", NoticePreference.objects.get().rules)
        self.assertTrue(perform_bark_action(**params, action="resume", expected_version=menu.version).enabled)
        self.assertNotIn("bark_pending_device", NoticePreference.objects.get().rules)
        self.change(result, SECOND, 409)
        self.assertNotIn("masked_key", self.client.get(
            f"/api/users/{self.user.pk}/notification-settings/?bot={self.bot.pk}",
        ).content.decode())

    def test_handoff_cannot_accept_a_new_unconfirmed_target(self):
        state = self.get()
        with TemporaryDirectory() as root, patch.dict(os.environ, BOT_DEPLOY_ROOT=root):
            with (Path(root) / ".maintenance.lock").open("a+b") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                self.change(state, FIRST, 409)
                self.assertEqual(self.get(), state)
            self.assertTrue(self.change(state, FIRST)["bound"])

    def test_same_target_is_idempotent_and_replacement_revokes_every_old_device_task(self):
        account = TelegramLoginAccount.objects.create(
            phone="synthetic", telegram_id=self.user.telegram_id, status="logged_in", session_string="synthetic",
        )
        binding = BarkBinding.objects.create(
            **self.owner, device_key=FIRST, private_account=account, private_since=timezone.now(),
        )
        preference = NoticePreference.objects.create(**content_owner(binding), rules={"resource": "off"})
        apply_content_change(binding, preference, "full", confirmed=True)
        live = BarkPersonalNotice.objects.create(
            binding=binding, version=binding.version, message_id=92, private_preview=encrypt_text("合成预览"),
            lease_id=uuid4(),
        )
        BarkPersonalNotice.objects.create(binding=binding, version=binding.version)
        draft = BarkSetupDraft.objects.create(
            **self.owner, activated=True, expires_at=timezone.now() + timedelta(minutes=5),
        )
        state = self.get()
        self.assertTrue(state["private_enabled"])
        self.assertEqual(self.change(state, FIRST), state)
        old = binding.version
        binding.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual(binding.version, old)
        self.assertTrue(live.private_preview)
        self.assertEqual(binding.private_account, account)
        with self.assertLogs("botcore.views", "ERROR"), patch.object(BarkBinding, "save", side_effect=RuntimeError):
            self.change(state, SECOND, 503)
        self.assertEqual(self.get(), state)
        live.refresh_from_db()
        self.assertTrue(live.private_preview)
        self.assertIsNotNone(live.lease_id)
        changed = self.change(state, SECOND)
        self.assertEqual(changed["masked_key"], "•" * 8 + "WXYZ")
        self.assertFalse(changed["enabled"] or changed["private_enabled"])
        binding.refresh_from_db()
        preference.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(preference.rules, {"resource": "off", "bark_pending_device": binding.version.hex})
        self.assertNotEqual(binding.version, old)
        self.assertEqual(decrypt_text(binding.device_key), SECOND)
        self.assertIsNone(binding.private_account_id)
        self.assertIsNone(binding.private_since)
        self.assertLessEqual(draft.expires_at, timezone.now())
        self.assertTrue(draft.activated)
        for task in BarkPersonalNotice.objects.all():
            self.assertIsNone(task.private_preview)
            self.assertIsNone(task.lease_id)
            self.assertIsNone(task.next_attempt_at)
        stale = perform_bark_action(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, telegram_user_id=self.user.telegram_id,
            action="resume", expected_version=old.hex,
        )
        self.assertFalse(stale.enabled)
        self.assertIn("失效", stale.message)

    def test_unbind_does_not_revalidate_stale_empty_form(self):
        original = self.get()
        self.change(original, FIRST)
        binding = BarkBinding.objects.get()
        perform_bark_action(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, telegram_user_id=self.user.telegram_id,
            action="unbind", expected_version=binding.version.hex,
        )
        empty = self.get()
        self.assertFalse(empty["bound"])
        self.assertNotEqual(original["revision"], empty["revision"])
        self.change(original, SECOND, 409)
        self.assertFalse(BarkBinding.objects.exists())

    def test_rejects_unconfirmed_private_history_wrong_user_bot_or_changed_identity(self):
        another, other_user = make_owner(816)
        self.assertEqual(self.client.get(f"{self.path}?bot={another.pk}").status_code, 404)
        other_path = reverse("telegram-user-bark-device", args=[other_user.pk])
        self.assertEqual(self.client.get(f"{other_path}?bot={self.bot.pk}").status_code, 404)
        state = self.get()
        for query in ("", "?bot=0", "?bot=1&bot=2", "?bot=invalid", f"?bot={self.bot.pk}&device_key=unknown"):
            self.assertEqual(self.client.get(self.path + query).status_code, 400)
        for enabled, identity in ((False, 815), (True, None), (True, 818)):
            self.bot.users.update(private_seen=enabled, private_telegram_bot_id=identity)
            self.assertEqual(self.change(state, FIRST, 404)["code"], "private_chat_required")
        self.bot.users.update(private_seen=True, private_telegram_bot_id=815)
        for active, robot in ((False, False), (True, True)):
            TelegramUser.objects.filter(pk=self.user.pk).update(is_active=active, is_bot=robot)
            self.change(state, FIRST, 404)
        TelegramUser.objects.filter(pk=self.user.pk).update(is_active=True, is_bot=False)
        TelegramBot.objects.filter(pk=self.bot.pk).update(token_ciphertext=encrypt_text("817:fixture"))
        self.change(state, FIRST, 409)
        self.assertFalse(BarkBinding.objects.exists())

    def test_admin_is_rechecked_and_disabled_modules_or_network_do_not_allow_writes(self):
        state = self.get()
        with patch("botcore.services.bark_device.network_enabled", return_value=False):
            self.assertEqual(self.get(), {**state, "can_edit": False})
            self.change(state, FIRST, 503)
        ModuleSwitch.objects.create(key="directory", enabled=False)
        self.assertEqual(self.get(), state)
        switch = ModuleSwitch.objects.create(key="bark", enabled=False)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.change(state, FIRST, 403)
        switch.delete()
        self.assertEqual(self.get(), state)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.change(state, FIRST, 401)
        with override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False):
            self.assertFalse(self.get()["can_edit"])
            self.change(state, FIRST, 403)
        self.client.force_login(get_user_model().objects.create_user("nonstaff", is_superuser=True))
        self.assertFalse(self.get()["can_edit"])
        self.change(state, FIRST, 403)
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.change(state, FIRST, 403)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.admin)
        self.change(state, FIRST, 403)
        self.assertFalse(BarkBinding.objects.exists())

    def test_old_network_denial_does_not_block_config_or_grant_owner_consent(self):
        self.change(self.get(), FIRST)
        before = self.get()
        switch = NetworkSwitch.objects.create(key="bark", enabled=False)
        self.assertEqual(self.get(), before)
        self.assertFalse(switch.enabled)
        with patch.dict(os.environ, ENABLE_BARK_NETWORK="0"):
            self.assertEqual(self.get(), before)
            after = self.change(before, SECOND)
        self.assertTrue(after["can_edit"])
        self.assertFalse(after["enabled"])
        self.assertFalse(after["private_enabled"])

    def test_staff_role_revoked_between_request_and_transaction(self):
        def revoked(*args, **kwargs):
            get_user_model().objects.filter(pk=self.admin.pk).update(is_staff=False)
            return change_device(*args, **kwargs)

        with patch("botcore.api.bot.views.change_device", side_effect=revoked):
            self.change(self.get(), FIRST, 403)
        self.assertFalse(BarkBinding.objects.exists())

    @override_settings(DEBUG=True)
    def test_malformed_input_and_debug_errors_never_echo_secrets(self):
        state = self.get()
        for key in ("", " ", 12345678, None, [FIRST], {"key": FIRST}, "•" * 8 + "ABCD", "short",
                    f" {FIRST}", f"{FIRST}\n", f"https://api.day.app.invalid/{FIRST}"):
            self.change(state, key, 400)
        self.change(state, FIRST, 400, enabled=True)
        self.assertFalse(BarkBinding.objects.exists())
        serializer = BarkDeviceUpdate(data={"revision": state["revision"], "device_key": FIRST})
        self.assertTrue(serializer.is_valid())
        self.assertNotIn(FIRST, repr(serializer))
        self.assertNotIn("device_key", serializer.data)
        with self.assertLogs("botcore.views", "ERROR") as logs, patch.object(
            BarkBinding, "save", side_effect=RuntimeError(FIRST),
        ):
            self.change(state, FIRST, 503)
        self.assertNotIn(FIRST, str(logs.output))
        self.assertFalse(BarkBinding.objects.exists())
        self.assertIsNone(masked_device_key(BarkBinding(device_key=encrypt_text("short"))))
        self.assertIsNone(masked_device_key(BarkBinding(device_key="plain-not-ciphertext")))


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class DeviceConcurrencyTests(TransactionTestCase):
    @patch.dict(os.environ, ENABLE_BARK_NETWORK="1")
    def test_competing_first_bind_only_accepts_one_device(self):
        bot, user = make_owner()
        admin = get_user_model().objects.create_superuser("admin")
        clients = [APIClient(), APIClient()]
        for client in clients:
            client.force_login(admin)
        url = reverse("telegram-user-bark-device", args=[user.pk]) + f"?bot={bot.pk}"
        revision = clients[0].get(url).json()["revision"]
        ready = Barrier(2, timeout=10)

        def submit(client, key):
            try:
                ready.wait()
                response = client.patch(url, {"revision": revision, "device_key": key}, format="json")
                return response.status_code, key
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(submit, clients, (FIRST, SECOND)))
        self.assertEqual(set(results), {200, 409})
        binding = BarkBinding.objects.get()
        self.assertFalse(binding.enabled)
        self.assertEqual(decrypt_text(binding.device_key), results[200])
