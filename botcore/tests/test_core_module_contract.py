"""所有可选业务关闭后，基础管理仍可操作且不会自行恢复网络。"""

from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from botcore.api.operator_access import READ_ONLY_GROUP
from botcore.models import (
    ModuleSwitch, NetworkSwitch, TelegramBot, TelegramGroupMember, TelegramUpdateReceipt, TelegramUser,
)
from botcore.modules import MODULES
from config.runtime_connections import RuntimeConnections


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class CoreModuleContractTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("core-admin")
        cls.bot = TelegramBot.objects.create(name="基础样例", telegram_id=17)
        cls.path = f"/api/bots/{cls.bot.pk}/"
        # 模拟旧库的关闭意图，管理员应能查看和修复配置，无需改数据库。
        ModuleSwitch.objects.bulk_create([
            ModuleSwitch(key=key, enabled=False, version=7) for key in MODULES
        ])
        NetworkSwitch.objects.create(key="telegram", enabled=False, version=3)

    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.admin)
        session = self.client.get("/api/backoffice/session/").json()
        self.client.credentials(HTTP_X_CSRFTOKEN=session["csrf_token"])

    def edit(self, **fields):
        response = self.client.patch(self.path, fields, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("token", response.json())
        self.assertNotIn("token_ciphertext", response.json())
        self.assertNotIn(b"synthetic-core", response.content)
        return response.json()

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_credential_edit_start_and_stop_do_not_reopen_network(self, transport):
        saved = self.edit(token="17:synthetic-core")
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["runtime_state"], "stopped")
        started = self.edit(enabled=True, expected_updated_at=saved["updated_at"])
        self.assertTrue(started["enabled"])
        self.assertTrue(self.edit(name="新别名", expected_updated_at=started["updated_at"])["enabled"])
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.resolve_token(), "17:synthetic-core")
        replaced = self.edit(token="17:synthetic-core-replaced")
        self.assertTrue(replaced["credential_configured"])
        self.assertTrue(replaced["enabled"])  # 旧客户端省略启停意图时保留原值。
        with self.assertRaisesMessage(CommandError, "模块管理"):
            call_command("run_bot", "--once", "--bot-id", str(self.bot.pk), stdout=StringIO())
        transport.assert_not_called()
        self.assertFalse(self.edit(enabled=False)["enabled"])
        self.bot.refresh_from_db()
        self.assertFalse(self.bot.enabled)
        self.assertEqual(self.bot.name, "新别名")
        self.assertEqual(self.bot.resolve_token(), "17:synthetic-core-replaced")
        self.assertFalse(self.edit(token="")["credential_configured"])
        self.assertTrue(NetworkSwitch.objects.filter(pk="telegram", enabled=False, version=3).exists())
        self.assertTrue(ModuleSwitch.objects.filter(pk="telegram", enabled=False, version=7).exists())

    @patch.dict("os.environ", SYNTHETIC_CORE_FALLBACK="17:synthetic-core-fallback")
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_editor_rotation_and_clear_keep_bot_stopped_even_with_environment_fallback(self, transport):
        original = self.edit(token_env_var="SYNTHETIC_CORE_FALLBACK", token="17:synthetic-core", enabled=True)
        self.assertEqual(original["credential_source"], "stored")
        for token, source in (("17:synthetic-core-replaced", "stored"), ("", "environment")):
            with self.subTest(source=source):
                saved = self.edit(token=token, enabled=False, expected_updated_at=original["updated_at"])
                self.assertFalse(saved["enabled"])
                self.assertEqual(saved["runtime_state"], "stopped")
                self.assertTrue(saved["credential_configured"])
                self.assertEqual(saved["credential_source"], source)
                stale = self.client.patch(self.path, {
                    "enabled": True, "expected_updated_at": original["updated_at"],
                }, format="json")
                self.assertEqual(stale.status_code, 409)
                self.assertFalse(self.client.get(self.path).json()["enabled"])
                if token:
                    original = self.edit(enabled=True, expected_updated_at=saved["updated_at"])
        transport.assert_not_called()

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_reopening_polling_ignores_retired_denial_and_waits_for_heartbeat(self, transport):
        reopened = self.client.patch("/api/modules/telegram/", {"enabled": True, "version": 7}, format="json")
        self.assertEqual(reopened.status_code, 200)
        no_token = self.edit(enabled=True)
        self.assertEqual(no_token["runtime_blocking_reason"], "credential_unavailable")
        configured = self.edit(token="17:synthetic-core")
        self.assertTrue(configured["enabled"])
        self.assertEqual(configured["runtime_state"], "waiting")
        self.assertEqual(configured["runtime_blocking_reason"], "awaiting_heartbeat")
        transport.assert_not_called()
        self.assertTrue(NetworkSwitch.objects.filter(pk="telegram", enabled=False, version=3).exists())

    def test_control_and_core_lists_are_reachable_but_business_stays_disabled(self):
        for path in (
            "bots/", "bots/?directory=1", "bot-buttons/", f"button-presets/?bot={self.bot.pk}",
            "users/", "groups/", "members/",
            "settings/", "logs/", "logs/settings/", "modules/", "runtime-status/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(f"/api/{path}").status_code, 200)
        self.assertEqual(self.client.post(f"{self.path}clone/", {}, format="json").status_code, 403)
        response = self.client.patch(self.path, {"name": "不应写入", "welcome_enabled": True}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(TelegramBot.objects.get(pk=self.bot.pk).name, self.bot.name)
        rows = self.client.get("/api/modules/").json()["modules"]
        core = {"buttons", "directory", "settings", "logs", "releases"}
        self.assertEqual({row["key"] for row in rows if row["state"] == "core"}, core)
        self.assertEqual({row["key"] for row in rows if row["effective"]}, core)
        self.assertTrue(all(row["blocking_reason"] is None for row in rows if row["key"] in core))
        polling = next(row for row in rows if row["key"] == "telegram")
        self.assertTrue(polling["switchable"])
        self.assertEqual(polling["state"], "disabled")
        self.assertEqual(polling["blocking_reason"]["code"], "operator_disabled")

    def test_parent_toggle_preserves_child_choice_and_reports_blocking_reason(self):
        def save(key, enabled, version):
            response = self.client.patch(
                f"/api/modules/{key}/", {"enabled": enabled, "version": version}, format="json",
            )
            self.assertEqual(response.status_code, 200)
            return {row["key"]: row for row in response.json()["modules"]}

        blocked = save("products", True, 7)
        self.assertTrue(blocked["products"]["enabled"])
        self.assertFalse(blocked["products"]["effective"])
        self.assertEqual(blocked["products"]["state"], "waiting_dependency")
        self.assertEqual(blocked["products"]["blocking_reason"]["code"], "dependency_disabled")
        self.assertEqual(blocked["products"]["blocking_reason"]["requires"], ["commerce"])
        self.assertEqual(blocked["commerce"]["blocking_reason"]["code"], "operator_disabled")
        self.assertEqual(self.client.get("/api/commerce/products/").status_code, 403)
        for enabled, version in ((True, 7), (False, 8), (True, 9)):
            with self.subTest(enabled=enabled, version=version):
                rows = save("commerce", enabled, version)
                self.assertEqual(rows["products"]["effective"], enabled)
                self.assertTrue(rows["products"]["enabled"])
                self.assertEqual(rows["products"]["version"], 8)
                self.assertFalse(rows["orders"]["enabled"])
                self.assertFalse(rows["orders"]["effective"])
                self.assertEqual(rows["orders"]["version"], 7)
                self.assertEqual(self.client.get("/api/commerce/products/").status_code, 200 if enabled else 403)
                self.assertEqual(self.client.get("/api/commerce/orders/").status_code, 403)
        self.assertIsNone(rows["products"]["blocking_reason"])
        self.assertEqual(rows["products"]["state"], "enabled")

    def test_button_writes_honor_concurrent_edits_even_when_legacy_switch_is_off(self):
        self.assertFalse(self.edit(reply_keyboard_visible=False)["reply_keyboard_visible"])
        new = self.client.post("/api/bot-buttons/", {
            "bot": self.bot.pk, "text": "基础按钮", "url": "https://example.invalid/help",
        }, format="json")
        self.assertEqual(new.status_code, 201)
        row = new.json()
        path = f"/api/bot-buttons/{row['id']}/"
        query = urlencode({"bot": self.bot.pk, "expected_updated_at": row["updated_at"]})
        target = f"{path}?{query}"
        self.assertEqual(self.client.patch(target, {"text": "已保存"}, format="json").status_code, 200)
        self.assertEqual(self.client.patch(target, {"text": "旧表单"}, format="json").status_code, 409)
        self.assertEqual(self.client.get(path).json()["text"], "已保存")

    def test_core_management_still_requires_csrf_and_authorized_session(self):
        self.client.credentials()
        payload = {"name": "拒绝", "enabled": True}
        self.assertEqual(self.client.patch(self.path, payload, format="json").status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 401)
        reader = get_user_model().objects.create_user("core-reader", is_staff=True)
        reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        self.client.force_login(reader)
        session = self.client.get("/api/backoffice/session/").json()
        self.client.credentials(HTTP_X_CSRFTOKEN=session["csrf_token"])
        self.assertEqual(self.client.patch(self.path, payload, format="json").status_code, 403)
        self.assertEqual(self.client.get("/api/users/").status_code, 403)
        self.assertEqual(self.client.get("/api/bot-buttons/").status_code, 403)
        self.bot.refresh_from_db()
        self.assertFalse(self.bot.enabled)
        self.assertEqual(self.bot.name, "基础样例")

    def test_shared_session_grants_connection_access_but_cannot_reopen_support(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(
            RUNTIME_CONNECTIONS=RuntimeConnections(root / "connections.json"),
            TRON_REDIS_URL="", REDIS_URL="",
        ))
        session_url = "/api/private-support/session/"
        settings_url = "/api/runtime-connections/"
        self.assertTrue(self.client.get(session_url).json()["authenticated"])
        status = self.client.get(settings_url)
        self.assertEqual(status.status_code, 200)
        self.assertIn("no-store", status["Cache-Control"])
        self.assertEqual(status.json()["redis"]["status"], "not_configured")
        saved = self.client.patch(settings_url, {
            "expected_revision": status.json()["revision"],
            "redis": {"host": "cache.example.test", "db": 2},
        }, format="json")
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(saved.json()["restart_required"])
        self.assertEqual(saved.json()["redis"]["status"], "not_configured")
        self.assertTrue(saved.json()["redis"]["configured"])
        self.assertTrue(saved.json()["lifecycle"]["redis"]["pending_restart"])
        self.assertFalse(saved.json()["lifecycle"]["database"]["pending_restart"])
        self.assertNotIn(b"cache.example.test", saved.content)
        blocked = self.client.get(f"/api/private-support/bots/{self.bot.pk}/settings/")
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "module_disabled")
        self.assertFalse(self.client.delete(session_url).json()["authenticated"])
        self.assertEqual(self.client.get(settings_url).status_code, 403)

    def start_polling(self):
        ModuleSwitch.objects.filter(pk="telegram").update(enabled=True)
        NetworkSwitch.objects.filter(pk="telegram").update(enabled=True)
        return self.edit(enabled=True, token="17:synthetic-core")

    def poll_once(self, bot):
        call_command("run_bot", "--once", "--bot-id", str(bot.pk), stdout=StringIO())

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_welcome_is_saved_before_the_dedicated_bot_start_block(self, transport):
        def toggle(key, enabled, version):
            response = self.client.patch(
                f"/api/modules/{key}/", {"enabled": enabled, "version": version}, format="json",
            )
            self.assertEqual(response.status_code, 200)
            return {row["key"]: row for row in response.json()["modules"]}

        payload = {
            "name": "独立验收", "token": "77:synthetic-test", "enabled": False,
            "welcome_enabled": True, "welcome_message": "欢迎 {first_name}",
        }
        self.assertFalse(toggle("welcome", True, 7)["welcome"]["effective"])
        rejected = self.client.post("/api/bots/", payload, format="json")
        self.assertEqual(rejected.status_code, 403)
        self.assertFalse(TelegramBot.objects.filter(name=payload["name"]).exists())

        # 配置期间没有监督进程，保存机器人时保持单机停止。
        self.assertTrue(toggle("telegram", True, 7)["welcome"]["effective"])
        saved = self.client.post("/api/bots/", payload, format="json")
        self.assertEqual(saved.status_code, 201)
        bot = TelegramBot.objects.get(pk=saved.json()["id"])
        self.assertTrue(bot.welcome_enabled)
        self.assertFalse(bot.enabled)
        self.assertEqual(bot.welcome_message, payload["welcome_message"])
        self.assertEqual(toggle("telegram", False, 8)["welcome"]["state"], "waiting_dependency")
        started = self.client.patch(f"/api/bots/{bot.pk}/", {"enabled": True}, format="json")
        self.assertEqual(started.status_code, 200)
        self.assertEqual(started.json()["runtime_blocking_reason"], "module_disabled")
        with self.assertRaisesMessage(CommandError, "模块管理"):
            self.poll_once(bot)
        transport.assert_not_called()

        self.assertTrue(toggle("telegram", True, 9)["welcome"]["effective"])
        client = transport.return_value
        client.telegram_bot_id = 77
        client.get_updates.return_value = [{"update_id": 1, "message": {
            "from": {"id": 42, "first_name": "测试"},
            "chat": {"id": 42, "type": "private"}, "text": "/start",
        }}]
        self.poll_once(bot)
        client.send_message.assert_called_once()
        self.assertEqual(client.send_message.call_args.kwargs["chat_id"], 42)
        self.assertEqual(client.send_message.call_args.kwargs["text"], "欢迎 测试")

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_legacy_and_admin_restarts_also_interrupt_the_old_request(self, transport):
        self.start_polling()
        client = transport.return_value
        client.telegram_bot_id = self.bot.telegram_id
        admin_url = reverse("admin:botcore_telegrambot_change", args=[self.bot.pk])

        def admin_edit(enabled):
            form = {"name": self.bot.name, "telegram_id": self.bot.telegram_id}
            if enabled:
                form["enabled"] = "on"
            self.assertEqual(self.client.post(admin_url, form).status_code, 302)

        def receive(**kwargs):
            for enabled in (False, True):
                edit(enabled=enabled)
                self.assertEqual(self.client.get(self.path).json()["enabled"], enabled)
            return [{"update_id": 35, "message": {
                "text": "模拟消息", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
            }}]

        client.get_updates.side_effect = receive
        for edit in (self.edit, admin_edit):
            with self.subTest(source=edit.__name__):
                with self.assertRaisesMessage(CommandError, "重新轮询"):
                    self.poll_once(self.bot)
                self.assertFalse(TelegramUpdateReceipt.objects.exists())
                self.assertFalse(TelegramUser.objects.exists())
        client.send_message.assert_not_called()

    def restart_during_request(self, client, started):
        batch = [{"update_id": 34, "message": {
            "text": "模拟消息", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
        }}]

        def receive(**kwargs):
            # 停启都发生在同一轮询请求内，网络许可和模块版本保持不变。
            stopped = self.edit(enabled=False, expected_updated_at=started["updated_at"])
            self.edit(enabled=True, expected_updated_at=stopped["updated_at"])
            return batch

        client.get_updates.side_effect = receive
        client.get_updates.return_value = batch

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_bot_stop_and_restart_interrupt_old_request_before_replay(self, transport):
        started = self.start_polling()
        client = transport.return_value
        client.telegram_bot_id = self.bot.telegram_id
        self.restart_during_request(client, started)
        with self.assertRaisesMessage(CommandError, "重新轮询"):
            self.poll_once(self.bot)
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(TelegramUser.objects.exists())
        self.assertTrue(self.client.get(self.path).json()["enabled"])
        client.get_updates.side_effect = None
        self.poll_once(self.bot)
        self.poll_once(self.bot)
        self.assertEqual(client.get_updates.call_count, 3)
        self.assertEqual(TelegramUpdateReceipt.objects.get().update_id, 34)
        self.assertEqual(TelegramUser.objects.get().message_count, 1)
        client.send_message.assert_not_called()

    @patch.dict("os.environ", SYNTHETIC_OTHER_BOT="18:synthetic-other")
    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_restart_does_not_interrupt_another_bots_request(self, transport):
        started = self.start_polling()
        other = TelegramBot.objects.create(
            name="另一台机器人", telegram_id=18, token_env_var="SYNTHETIC_OTHER_BOT", enabled=True,
        )
        client = transport.return_value
        client.telegram_bot_id = other.telegram_id
        self.restart_during_request(client, started)
        self.poll_once(other)
        receipt = TelegramUpdateReceipt.objects.get()
        self.assertEqual((receipt.bot_id, receipt.telegram_bot_id, receipt.update_id), (other.pk, 18, 34))
        self.assertEqual(other.users.get().message_count, 1)
        self.assertFalse(self.bot.users.exists())
        client.send_message.assert_not_called()

    @patch("botcore.bot.polling.TelegramBotAPITransport")
    def test_mock_polling_and_profiles_follow_bot_start_and_stop_without_business_features(self, transport):
        # 单机启用和业务模块独立。旧网络记录不控制轮询。
        self.edit(token="17:synthetic-core")
        started = self.edit(enabled=True)
        self.assertEqual(started["runtime_state"], "blocked")
        self.assertEqual(started["runtime_blocking_reason"], "module_disabled")
        status = self.client.get("/api/runtime-status/").json()
        report = next(row for row in status["services"] if row["key"] == "telegram")
        self.assertEqual(report["state"], "waiting")
        self.assertIn("模块管理", report["detail"])
        with self.assertRaisesMessage(CommandError, "模块管理"):
            self.poll_once(self.bot)
        transport.assert_not_called()
        reopened = self.client.patch("/api/modules/telegram/", {"enabled": True, "version": 7}, format="json")
        self.assertEqual(reopened.status_code, 200)
        rows = {row["key"]: row for row in reopened.json()["modules"]}
        self.assertEqual(rows["telegram"]["version"], 8)
        self.assertEqual({k for k, row in rows.items() if row["switchable"] and row["effective"]}, {"telegram"})
        waiting = self.client.get(self.path).json()
        self.assertEqual(waiting["runtime_state"], "waiting")
        self.assertEqual(waiting["runtime_blocking_reason"], "awaiting_heartbeat")
        transport.assert_not_called()
        client = transport.return_value
        client.telegram_bot_id = self.bot.telegram_id

        def update(sequence, name, **message):
            return {"update_id": sequence, "message": {
                "from": {"id": 42, "first_name": name, "username": f"speaker{sequence}"},
                "chat": {"id": -8, "type": "group", "title": "群"},
                **message,
            }}

        filters = {"bot": self.bot.pk}
        client.get_updates.return_value = [update(1, "样例", new_chat_members=[{"id": 71, "first_name": "访客"}])]
        self.poll_once(self.bot)
        self.assertFalse(TelegramGroupMember.objects.exists())
        guest, = self.client.get("/api/users/", {**filters, "search": "访客"}).json()["results"]
        self.assertEqual((guest["telegram_id"], guest["message_count"]), (71, 0))
        client.get_updates.return_value = [
            update(2, "旧名", text="首次发言"), update(3, "新名", text="后续发言"),
        ]
        self.poll_once(self.bot)
        self.assertEqual(self.edit(enabled=False)["runtime_state"], "stopped")
        with self.assertRaises(CommandError):
            self.poll_once(self.bot)
        self.assertEqual(client.get_updates.call_count, 2)
        history = self.client.get("/api/members/", filters).json()["results"]
        self.edit(enabled=True)
        self.poll_once(self.bot)  # 重启后重复收到同一批更新，不能重计发言。
        self.assertEqual(client.get_updates.call_count, 3)
        member, = self.client.get("/api/members/", filters).json()["results"]
        self.assertEqual(history, [member])
        self.assertEqual(
            (member["first_name"], member["username"], member["message_count"]), ("新名", "speaker3", 2),
        )
        user, = self.client.get("/api/users/", {**filters, "search": "新名"}).json()["results"]
        self.assertEqual((user["telegram_id"], user["first_name"], user["username"]), (42, "新名", "speaker3"))
        group, = self.client.get("/api/groups/", filters).json()["results"]
        self.assertEqual((group["telegram_id"], group["member_count"]), (-8, 1))
        client.send_message.assert_not_called()
