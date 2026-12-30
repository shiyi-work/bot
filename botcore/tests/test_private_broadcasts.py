"""单发与群发使用同一投递进程，收件人、确认凭证和历史须严格隔离。"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.bot import broadcasts
from botcore.bot.broadcast_delivery import deliver_broadcast_batch
from botcore.bot.broadcasts import BroadcastConflict, enqueue_private_message, preview_private_message
from botcore.bot.transport import TelegramBotIdentity, TelegramRateLimited
from botcore.models import BroadcastDelivery, ModuleSwitch, TelegramBot, TelegramBroadcast, TelegramUser
from botcore.modules import module_snapshot, set_module
from botcore.tests.test_broadcasts import contact, create_bot, simulate_delivery_worker


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class PrivateBroadcastTests(TestCase):
    def setUp(self):
        self.ready = simulate_delivery_worker(self)
        self.client = APIClient()
        self.admin = get_user_model().objects.create_superuser("单发管理员")
        self.client.force_login(self.admin)
        self.bot = create_bot()
        self.link = contact(self.bot, 2**62 + 3, username="first", first_name="用户", last_name="甲")
        self.user = self.link.user
        self.query = {"bot": self.bot.pk, "user": self.user.pk}
        self.body = {**self.query, "text": "合成私聊消息\n🌿 <b>纯文本</b>"}
        self.contacts = reverse("broadcast-private-recipients")
        self.history = reverse("broadcast-private-history")
        self.preview = reverse("broadcast-private-preview")
        self.send = reverse("broadcast-private-send")
        self.batch_preview = reverse("broadcast-preview")
        self.batch_send = reverse("broadcast-list")
        self.transport = self.enterContext(patch("botcore.bot.broadcast_delivery.TelegramBotAPITransport"))
        self.transport.return_value.get_me.return_value = TelegramBotIdentity(42, "机器人", None)
        self.telegram = self.transport.return_value.send_message_with_id

    def post(self, url, body, expected=200):
        response = self.client.post(url, body, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def get(self, url, query, expected=200):
        response = self.client.get(url, query)
        self.assertEqual(response.status_code, expected, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        return response.json()

    def confirmation(self):
        preview = self.post(self.preview, self.body)
        self.assertEqual(preview["user"], self.user.pk)
        self.assertEqual(preview["total"], 1)
        self.assertEqual(preview["text"], self.body["text"])
        self.assertEqual(preview["telegram_bot_id"], "42")
        self.assertTrue(preview["confirmation"])
        return {**self.body, "confirmation": preview["confirmation"]}

    def enqueue(self):
        return self.post(self.send, self.confirmation(), 201)

    def batch(self):
        body = {"bot": self.bot.pk, "text": self.body["text"]}
        confirmation = self.post(self.batch_preview, body)["confirmation"]
        return self.post(self.batch_send, {**body, "confirmation": confirmation}, 201)

    def deliver(self):
        return deliver_broadcast_batch(stopping=lambda: False)

    def test_candidates_are_eligible_bot_scoped_humans_with_exact_identifiers(self):
        other = contact(self.bot, 111, first_name="乙")
        contact(self.bot, 112, identity=None)
        contact(self.bot, 113, identity=84)
        contact(self.bot, 114, is_active=False)
        contact(self.bot, 115, is_bot=True)
        contact(self.bot, 116).user.bots.update(private_seen=False)
        contact(self.bot, 42)
        contact(self.bot, -111)
        contact(TelegramBot.objects.create(name="另一台"), 117)
        params = {"bot": self.bot.pk}
        self.link.username = "local"
        self.link.last_name = ""
        self.link.save(update_fields=["username", "last_name"])
        first = self.get(self.contacts, {**params, "page_size": 1})
        self.assertEqual(first["count"], 2)
        self.assertEqual(first["results"][0]["id"], other.user_id)
        expected = [{
            "id": self.user.pk, "telegram_id": str(self.user.telegram_id),
            "username": "local", "first_name": "用户", "last_name": "",
        }]
        for query in (
            {"page_size": 1, "page": 2}, {"search": "@LOCAL"}, {"search": "用户"},
            {"search": str(self.user.telegram_id)}, {"user": self.user.pk},
        ):
            self.assertEqual(self.get(self.contacts, {**params, **query})["results"], expected)
        for term in ("first", "甲", "11", "9" * 30, "@"):
            self.assertEqual(self.get(self.contacts, {**params, "search": term})["count"], 0)
        for missing in (112, 113, 114, 115, 116, 42, -111, 117):
            user = TelegramUser.objects.get(telegram_id=missing)
            self.post(self.preview, {**self.body, "user": user.pk}, 409)
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.transport.assert_not_called()

    def test_omitted_or_malformed_user_never_falls_back_to_all_contacts(self):
        payload = self.confirmation()
        for url, data in ((self.preview, self.body), (self.send, payload)):
            self.post(url, {k: v for k, v in data.items() if k != "user"}, 400)
            for user in (None, False, True, 0, -1, 1.0, "1", [1], 2**63):
                self.post(url, {**data, "user": user}, 400)
            for change in ({"chat_id": 1}, {"bot": "1"}, {"text": "  "}, {"text": 1}, {"text": "字" * 4097}):
                self.post(url, {**data, **change}, 400)
        self.post(self.preview, {**self.body, "text": "字" * 4096})
        for invalid in ({}, {"bot": 1}, {"bot": [1, 1], "user": 1}, {"bot": 1, "user": [1, 2]}):
            self.get(self.history, invalid, 400)
        self.get(self.contacts, {"bot": [1, 1]}, 400)
        self.get(self.contacts, {"bot": self.bot.pk, "user": ""}, 400)
        bad = {**self.body, "user": None, "operator_id": self.admin.pk}
        with self.assertRaises(BroadcastConflict):
            preview_private_message(**bad)
        with self.assertRaises(BroadcastConflict):
            enqueue_private_message(**bad, confirmation=payload["confirmation"])
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.transport.assert_not_called()

    def test_message_limit_uses_utf16_units_for_group_and_private_previews(self):
        accepted = "😀" * 2048
        rejected = "😀" * 4096
        accepted_cases = (
            (self.batch_preview, {"bot": self.bot.pk, "text": accepted}),
            (self.preview, {**self.query, "text": accepted}),
        )
        for url, body in accepted_cases:
            response = self.client.post(url, body, format="json")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["text"], accepted)

        rejected_cases = (
            (self.batch_preview, {"bot": self.bot.pk, "text": rejected}),
            (self.preview, {**self.query, "text": rejected}),
        )
        for url, body in rejected_cases:
            response = self.client.post(url, body, format="json")
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn("UTF-16", response.content.decode())

        self.assertFalse(TelegramBroadcast.objects.exists())

    def test_single_and_broadcast_tokens_are_distinct_even_for_the_same_recipient(self):
        payload = self.confirmation()
        shared = {"bot": self.bot.pk, "text": self.body["text"]}
        group = self.post(self.batch_preview, shared)
        self.post(self.batch_send, {**shared, "confirmation": payload["confirmation"]}, 409)
        self.post(self.send, {**self.body, "confirmation": group["confirmation"]}, 409)
        self.post(self.batch_send, payload, 400)
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.assertFalse(BroadcastDelivery.objects.exists())

    @skipUnless(os.name == "posix", "托管更新器使用 Unix 文件锁。")
    def test_maintenance_blocks_only_private_enqueue_then_retries_the_matching_preview(self):
        import fcntl

        with TemporaryDirectory() as root, patch.dict(os.environ, BOT_DEPLOY_ROOT=root):
            with (Path(root) / ".maintenance.lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                payload = self.confirmation()
                error = self.post(self.send, payload, 409)
                self.assertIn("切换中", error["detail"])
                self.assertFalse(TelegramBroadcast.objects.exists())
                self.assertEqual(self.get(self.history, self.query)["count"], 0)
                self.assertEqual(self.batch()["total"], 1)
            job = self.post(self.send, payload, 201)
            self.assertEqual(self.post(self.send, payload), job)
            self.assertEqual(self.get(self.history, self.query)["count"], 1)
            self.transport.assert_not_called()

    def test_confirmation_binds_operator_target_identity_message_and_deadline(self):
        payload = self.confirmation()
        other = contact(self.bot, 115)
        for change in ({"user": other.user_id}, {"text": "其他正文"}, {"bot": self.bot.pk + 1}):
            self.post(self.send, {**payload, **change}, 409)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 620):
            self.post(self.send, payload, 409)
        self.client.force_login(get_user_model().objects.create_superuser("另一管理员"))
        self.post(self.send, payload, 409)
        self.client.force_login(self.admin)
        TelegramUser.objects.filter(pk=self.user.pk).update(telegram_id=118)
        self.post(self.send, payload, 409)
        TelegramUser.objects.filter(pk=self.user.pk).update(is_active=False)
        self.post(self.send, payload, 409)
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.assertFalse(BroadcastDelivery.objects.exists())

    def test_one_recipient_snapshot_replay_separate_history_and_scoped_cancellation(self):
        payload = self.confirmation()
        # 新用户不改变指定目标，也不能加入本次发送。
        other = contact(self.bot, 115)
        created = self.post(self.send, payload, 201)
        self.assertEqual((created["user"], created["pending"], created["total"]), (self.user.pk, 1, 1))
        self.assertEqual(BroadcastDelivery.objects.get().chat_id, self.user.telegram_id)
        self.assertEqual(self.post(self.send, payload), created)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 620):
            self.assertEqual(self.post(self.send, payload), created)
        batch = self.batch()
        self.assertNotIn("user", batch)
        self.assertEqual(self.get(self.batch_send, {"bot": self.bot.pk})["results"], [batch])
        self.assertEqual(self.get(self.history, self.query)["results"], [created])
        self.assertEqual(self.get(self.history, {**self.query, "user": other.user_id})["results"], [])
        self.assertEqual(self.get(self.history, {**self.query, "bot": self.bot.pk + 1})["results"], [])
        private_cancel = reverse("broadcast-cancel", args=[created["request_id"]])
        self.post(private_cancel, {"bot": self.bot.pk}, 404)
        self.post(private_cancel, {**self.query, "user": other.user_id}, 404)
        self.post(reverse("broadcast-cancel", args=[batch["request_id"]]), self.query, 404)
        for _ in range(2):
            cancelled = self.post(private_cancel, self.query)
            self.assertEqual((cancelled["user"], cancelled["cancelled"]), (self.user.pk, 1))
        self.assertEqual(self.post(self.send, payload), cancelled)
        self.assertEqual(TelegramBroadcast.objects.count(), 2)
        self.transport.assert_not_called()
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=99)
        self.assertEqual(self.get(self.history, self.query)["count"], 0)
        self.post(self.send, payload, 409)
        self.post(private_cancel, self.query, 404)

    def test_current_module_permissions_csrf_and_unauthorized_access(self):
        payload = self.confirmation()
        job = self.enqueue()
        cancel = reverse("broadcast-cancel", args=[job["request_id"]])
        for module in ("telegram", "broadcasts", "directory", "private_notices", "private_messages"):
            # MySQL 首笔消息提交可能已经建立版本 0 的轮询模块锁行。
            switch, _ = ModuleSwitch.objects.update_or_create(key=module, defaults={"enabled": False, "version": 1})
            self.get(self.contacts, self.query, 403)
            self.get(self.history, self.query, 403)
            self.post(self.preview, self.body, 403)
            self.post(self.send, payload, 403)
            self.post(cancel, self.query, 403)
            switch.delete()
        self.client.logout()
        self.post(self.send, payload, 401)
        self.get(self.contacts, self.query, 401)
        with override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False, DEBUG=True):
            self.post(self.preview, self.body, 401)
        self.client.force_login(get_user_model().objects.create_user("运营", is_staff=True))
        self.post(self.send, payload, 403)
        self.get(self.history, self.query, 403)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.admin)
        self.post(self.preview, self.body, 403)
        self.post(self.send, payload, 403)
        self.assertEqual(BroadcastDelivery.objects.get().status, "pending")
        self.transport.assert_not_called()

    def test_offline_submission_rejected_but_replay_and_history_remain_available(self):
        contact(self.bot, 111)
        payload = self.confirmation()
        with patch("botcore.bot.broadcasts.lock_network", return_value=False):
            self.post(self.send, payload, 409)
            self.assertFalse(TelegramBroadcast.objects.exists())
            self.transport.assert_not_called()
        self.ready.return_value = False
        self.post(self.send, payload, 409)
        self.assertFalse(BroadcastDelivery.objects.exists())
        self.ready.return_value = True
        job = self.post(self.send, payload, 201)
        self.ready.return_value = False
        with patch("botcore.bot.broadcasts.lock_network", return_value=False):
            self.assertEqual(self.post(self.send, payload), job)
            self.assertEqual(self.get(self.history, self.query)["results"], [job])
            self.assertEqual(self.get(self.contacts, {"bot": self.bot.pk})["count"], 2)
        self.ready.return_value = True
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.post(self.send, payload)["request_id"], job["request_id"])
        self.assertFalse(any(self.deliver().values()))
        self.telegram.assert_called_once_with(self.user.telegram_id, self.body["text"])

    def test_recipient_reassignment_cannot_redirect_delivery(self):
        self.enqueue()
        TelegramUser.objects.filter(pk=self.user.pk).update(telegram_id=117)
        contact(self.bot, self.user.telegram_id)
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.telegram.assert_not_called()

    def test_paused_private_messages_do_not_starve_normal_broadcasts(self):
        self.enqueue()
        self.batch()
        with patch("botcore.bot.broadcast_delivery.BATCH_SIZE", 1):
            for module in ("private_notices", "directory", "private_messages"):
                switch = ModuleSwitch.objects.create(key=module, enabled=False)
                self.deliver()
                private = BroadcastDelivery.objects.get(broadcast__private_user_id=self.user.pk)
                self.assertEqual(private.status, "pending")
                switch.delete()
        self.telegram.assert_called_once()
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.telegram.call_count, 2)

    def test_legacy_directory_pause_is_retained_until_an_explicit_versioned_private_reopen(self):
        self.enqueue()
        ModuleSwitch.objects.create(key="directory", enabled=False, version=7)
        rows = {item["key"]: item for item in self.get("/api/modules/", {})["modules"]}
        self.assertTrue(rows["directory"]["effective"])
        self.assertFalse(rows["private_messages"]["enabled"])
        self.assertEqual(rows["private_messages"]["blocking_reason"]["code"], "legacy_directory_disabled")
        self.assertEqual(rows["private_messages"]["version"], 0)
        self.assertEqual(self.get("/api/users/", {"bot": self.bot.pk})["count"], 1)
        self.assertFalse(ModuleSwitch.objects.filter(pk="private_messages").exists())
        self.assertFalse(any(self.deliver().values()))
        self.transport.assert_not_called()
        url = "/api/modules/private_messages/"
        self.assertEqual(self.client.patch(url, {"enabled": True, "version": 1}, format="json").status_code, 409)
        self.assertFalse(any(self.deliver().values()))
        self.transport.assert_not_called()
        saved = self.client.patch(url, {"enabled": True, "version": 0}, format="json")
        self.assertEqual(saved.status_code, 200)
        row = next(item for item in saved.json()["modules"] if item["key"] == "private_messages")
        self.assertEqual((row["enabled"], row["effective"], row["version"]), (True, True, 1))
        self.assertTrue(ModuleSwitch.objects.filter(pk="directory", enabled=False, version=7).exists())
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertFalse(any(self.deliver().values()))
        self.telegram.assert_called_once_with(self.user.telegram_id, self.body["text"])

    def test_module_disabled_during_identity_check_keeps_pending_and_does_not_send(self):
        self.enqueue()

        def disable():
            ModuleSwitch.objects.create(key="private_notices", enabled=False)
            return TelegramBotIdentity(42, "测试", None)

        self.transport.return_value.get_me.side_effect = disable
        self.assertEqual(self.deliver()["skipped"], 1)
        self.telegram.assert_not_called()
        self.assertEqual(BroadcastDelivery.objects.get().status, "pending")

    def test_private_pause_invalidates_only_unsubmitted_private_previews(self):
        queued = self.confirmation()
        job = self.post(self.send, queued, 201)
        unsent = self.confirmation()
        batch = {"bot": self.bot.pk, "text": self.body["text"]}
        batch["confirmation"] = self.post(self.batch_preview, batch)["confirmation"]
        self.assertTrue(set_module("private_messages", enabled=False, version=0))
        self.assertTrue(set_module("private_messages", enabled=True, version=1))
        self.assertIn("重新预览", self.post(self.send, unsent, 409)["detail"])
        self.assertEqual(self.post(self.send, queued), job)
        self.assertEqual(self.post(self.batch_send, batch, 201)["total"], 1)
        self.assertEqual(TelegramBroadcast.objects.count(), 2)
        self.transport.assert_not_called()

    def test_pre_upgrade_previews_require_refresh_except_for_an_existing_request(self):
        for user, preview, submit, salt in (
            (self.user.pk, self.preview, self.send, broadcasts.PRIVATE_PREVIEW_SALT),
            (None, self.batch_preview, self.batch_send, broadcasts.PREVIEW_SALT),
        ):
            with self.subTest(user=user):
                body = {"bot": self.bot.pk, "text": self.body["text"]}
                if user is not None:
                    body["user"] = user
                current = self.post(preview, body)["confirmation"]
                old = signing.loads(current, salt=salt)
                old.pop("modules")
                legacy = {**body, "confirmation": signing.dumps(old, salt=salt)}
                self.assertIn("重新预览", self.post(submit, legacy, 409)["detail"])
                created = self.post(submit, {**body, "confirmation": current}, 201)
                self.assertEqual(self.post(submit, legacy), created)
        self.assertEqual(TelegramBroadcast.objects.count(), 2)
        self.assertEqual(BroadcastDelivery.objects.count(), 2)
        self.transport.assert_not_called()

    def test_pause_while_snapshotting_recipients_rolls_back_the_entire_new_batch(self):
        batch = {"bot": self.bot.pk, "text": self.body["text"]}
        batch["confirmation"] = self.post(self.batch_preview, batch)["confirmation"]
        snapshot = broadcasts._snapshot

        def cycle(*args, **kwargs):
            result = snapshot(*args, **kwargs)
            self.assertTrue(BroadcastDelivery.objects.exists())
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            self.assertTrue(set_module("telegram", enabled=True, version=1))
            return result

        with patch.object(broadcasts, "_snapshot", side_effect=cycle):
            self.assertIn("重新预览", self.post(self.batch_send, batch, 409)["detail"])
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.assertFalse(BroadcastDelivery.objects.exists())
        self.transport.assert_not_called()

    def test_private_fast_reopen_during_identity_check_waits_for_next_batch(self):
        self.enqueue()
        self.batch()

        def cycle():
            self.assertTrue(set_module("private_messages", enabled=False, version=0))
            self.assertTrue(set_module("private_messages", enabled=True, version=1))
            return TelegramBotIdentity(42, "测试", None)

        self.transport.return_value.get_me.side_effect = cycle
        with module_snapshot():
            counts = self.deliver()
        self.assertEqual((counts["skipped"], counts["sent"]), (1, 1))
        self.assertEqual(BroadcastDelivery.objects.get(broadcast__private_user_id=self.user.pk).status, "pending")
        self.telegram.assert_called_once()
        self.transport.return_value.get_me.side_effect = None
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.telegram.call_count, 2)

    def test_pause_after_claim_before_network_releases_unsent_reservation(self):
        self.enqueue()

        def pause_after_claim():
            if BroadcastDelivery.objects.filter(status="sending").exists():
                self.assertTrue(set_module("private_messages", enabled=False, version=0))
            return False

        with module_snapshot():
            self.assertEqual(deliver_broadcast_batch(stopping=pause_after_claim)["skipped"], 1)
        delivery = BroadcastDelivery.objects.get()
        self.assertEqual(delivery.status, "pending")
        self.assertIsNone(delivery.sending_until)
        self.assertIsNone(delivery.broadcast.retry_at)
        self.telegram.assert_not_called()

    def test_cancel_while_sending_and_rate_limit_never_requeue(self):
        job = self.enqueue()

        def cancel(*args):
            self.post(reverse("broadcast-cancel", args=[job["request_id"]]), self.query)
            raise TelegramRateLimited(10)

        self.telegram.side_effect = cancel
        self.deliver()
        self.assertEqual(BroadcastDelivery.objects.get().status, "cancelled")
        self.telegram.assert_called_once()


@skipUnless(os.name == "posix", "托管更新器使用 Unix 文件锁。")
class PrivateSubmissionLockTests(TransactionTestCase):
    def test_shared_lock_spans_the_database_commit_and_rollback(self):
        simulate_delivery_worker(self)
        import fcntl

        bot = create_bot()
        target = contact(bot, 110)
        args = {
            "bot": bot.pk, "user": target.user_id, "text": "合成单发",
            "operator_id": get_user_model().objects.create_superuser("管理员").pk,
        }
        args["confirmation"] = preview_private_message(**args)["confirmation"]
        with TemporaryDirectory() as root, patch.dict(os.environ, BOT_DEPLOY_ROOT=root):
            with (Path(root) / ".maintenance.lock").open("a+b") as probe:
                def exclusive():
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def verify_lock(operation):
                    def wrapped():
                        with self.assertRaises(BlockingIOError):
                            exclusive()
                        return operation()
                    return wrapped

                with (
                    patch.object(connection, "rollback", side_effect=verify_lock(connection.rollback)) as rollback,
                    self.assertRaises(BroadcastConflict),
                ):
                    enqueue_private_message(**{**args, "text": "内容已变更"})
                rollback.assert_called_once()
                exclusive()
                fcntl.flock(probe, fcntl.LOCK_UN)
                with patch.object(connection, "commit", side_effect=verify_lock(connection.commit)) as commit:
                    self.assertTrue(enqueue_private_message(**args)[1])
                commit.assert_called_once()
                exclusive()
