"""隔离数据库和假传输，验证单机轮询证据与配置写入的边界。"""

from datetime import timedelta
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from django.db import InterfaceError, OperationalError, connection, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.bot.polling import BotPolling
from botcore.bot.transport import (
    TelegramBotAPITransport, TelegramBotIdentity, TelegramCredentialsRejected, TelegramNetworkDisabled,
)
from botcore.crypto import encrypt_text
from botcore.models import ModuleSwitch, NetworkHeartbeat, NetworkSwitch, TelegramBot, TelegramUpdateReceipt
from botcore.modules import module_snapshot, set_module
from botcore.network_health import TTL, prepare_worker_start, pulse


class BotPollingStatusTests(TransactionTestCase):
    def setUp(self):
        self.client = APIClient()
        self.switch = NetworkSwitch.objects.create(key="telegram", enabled=True)
        self.first = self.make_bot(101)
        self.url = f"/api/bots/{self.first.pk}/"
        self.polling = BotPolling(emit=Mock())
        self.pollers = {}
        self.factory = self.enterContext(patch("botcore.bot.polling.threading.Thread"))
        self.factory.side_effect = lambda **kwargs: Mock(**{"is_alive.return_value": True})
        self.transport = self.enterContext(patch("botcore.bot.polling.TelegramBotAPITransport"))

    @staticmethod
    def make_bot(identity):
        return TelegramBot.objects.create(
            name=f"合成机器人 {identity}", enabled=True, token_ciphertext=encrypt_text(f"{identity}:mock"),
        )

    def refresh(self):
        idle = self.polling._reconcile_pollers(self.pollers, None, 1)
        self.polling._report_health(self.pollers, idle)

    def observe(self, bot=None):
        return self.client.get(f"/api/bots/{(bot or self.first).pk}/").json()

    def confirm_poll(self):
        self.refresh()
        poller = self.pollers[self.first.pk]
        transport = self.transport.return_value
        transport.get_me.return_value = TelegramBotIdentity(101, "合成机器人", None)
        observed = []

        def receive(**kwargs):
            self.refresh()
            observed.append(self.observe()["runtime_state"])
            if len(observed) > 1:
                poller.stop_event.set()
            return []

        transport.get_updates.side_effect = receive
        self.polling._poll_forever(poller, 1)
        self.assertEqual(observed, ["waiting", "running"])
        self.assertEqual(transport.get_updates.call_count, 2)
        return poller

    def test_shared_heartbeats_do_not_imply_per_bot_success_or_failure(self):
        second = self.make_bot(202)
        pulse("run_bot")
        self.assertEqual(self.observe()["runtime_state"], "waiting")
        self.confirm_poll()
        pulse("run_bot", state="waiting", reason="partial")
        pulse("process_private_messages", state="error", reason="worker_error")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/api/bots/")
        rows = {row["id"]: row for row in response.json()["results"]}
        self.assertEqual(rows[self.first.pk]["runtime_state"], "running")
        self.assertIsNotNone(rows[self.first.pk]["runtime_checked_at"])
        self.assertIsNone(rows[self.first.pk]["runtime_blocking_reason"])
        self.assertEqual(rows[second.pk]["runtime_state"], "waiting")
        self.assertEqual(sum("networkheartbeat" in q["sql"].lower() for q in queries), 1)
        self.assertNotIn("mock", response.content.decode())
        with CaptureQueriesContext(connection) as queries:
            directory = self.client.get("/api/bots/?directory=1").json()["results"]
        self.assertEqual(set(directory[0]), {"id", "name", "username", "telegram_id", "telegram_name"})
        self.assertFalse(any("networkheartbeat" in q["sql"].lower() for q in queries))

    def test_credential_failures_and_duplicate_identity_block_only_the_affected_bot(self):
        duplicate = self.make_bot(101)
        missing = TelegramBot.objects.create(name="未配置", enabled=True)
        self.refresh()
        self.assertEqual(self.observe(missing)["runtime_blocking_reason"], "credential_unavailable")
        self.assertEqual(self.observe(duplicate)["runtime_blocking_reason"], "identity_conflict")
        self.assertEqual(list(self.pollers), [self.first.pk])
        poller = self.pollers[self.first.pk]
        self.transport.return_value.get_me.side_effect = HTTPError("", 401, "sensitive", None, None)

        def retry(_seconds):
            self.refresh()
            poller.stop_event.set()

        with patch.object(poller.stop_event, "wait", side_effect=retry):
            self.polling._poll_forever(poller, 1)
        self.assertEqual(self.observe()["runtime_blocking_reason"], "credential_rejected")
        self.assertNotIn("sensitive", str(self.observe()))
        self.transport.return_value.get_updates.assert_not_called()

    def test_stale_future_unknown_and_unavailable_observations_never_report_running(self):
        self.confirm_poll()
        rows = NetworkHeartbeat.objects.filter(pk=f"bot_poll:{self.first.pk}")
        for offset in (-TTL, timedelta(minutes=1)):
            rows.update(heartbeat_at=timezone.now() + offset)
            self.assertEqual(self.observe()["runtime_blocking_reason"], "heartbeat_stale")
        rows.update(heartbeat_at=timezone.now(), reason="private text", state="unrecognized")
        self.assertEqual(self.observe()["runtime_state"], "unknown")
        self.assertNotIn("private text", str(self.observe()))
        with patch.object(NetworkHeartbeat.objects, "in_bulk", side_effect=OperationalError):
            self.assertEqual(self.observe()["runtime_blocking_reason"], "status_unavailable")

    def test_off_and_quick_reopen_cannot_adopt_an_earlier_poll(self):
        self.confirm_poll()
        switch = ModuleSwitch.objects.create(key="telegram", enabled=False)
        self.assertEqual(self.observe()["runtime_blocking_reason"], "module_disabled")
        ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=2)
        self.assertEqual(self.observe()["runtime_blocking_reason"], "configuration_changed")
        NetworkSwitch.objects.filter(pk="telegram").update(enabled=False, version=2)
        self.assertEqual(self.observe()["runtime_blocking_reason"], "configuration_changed")
        NetworkSwitch.objects.filter(pk="telegram").update(enabled=True, version=3)
        self.assertEqual(self.observe()["runtime_blocking_reason"], "configuration_changed")

    def test_live_module_pause_and_resume_override_an_earlier_menu_snapshot(self):
        with module_snapshot():
            self.assertTrue(set_module("telegram", enabled=False, version=0))
            row = self.observe()
            self.assertEqual((row["runtime_state"], row["runtime_blocking_reason"]), ("blocked", "module_disabled"))
        with module_snapshot():
            self.assertTrue(set_module("telegram", enabled=True, version=1))
            row = self.observe()
            self.assertEqual((row["runtime_state"], row["runtime_blocking_reason"]), ("waiting", "awaiting_heartbeat"))
        self.transport.assert_not_called()

    def test_polling_status_handles_a_lost_database_connection(self):
        with patch.object(NetworkHeartbeat.objects, "in_bulk", side_effect=InterfaceError("private-detail")):
            row = self.observe()
        self.assertEqual((row["runtime_state"], row["runtime_blocking_reason"]), ("unknown", "status_unavailable"))
        self.assertNotIn("private-detail", str(row))
        self.transport.assert_not_called()

    def test_stop_waits_for_thread_exit_and_fast_restart_rechecks_poll(self):
        poller = self.confirm_poll()
        saved = self.client.patch(self.url, {"enabled": False}, format="json").json()
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["runtime_state"], "stopping")
        self.refresh()
        self.assertEqual(self.observe()["runtime_state"], "stopping")
        poller.thread.is_alive.return_value = False
        self.refresh()
        self.assertEqual(self.observe()["runtime_state"], "stopped")
        self.assertIsNotNone(self.observe()["runtime_checked_at"])
        saved = self.client.patch(self.url, {"enabled": True}, format="json").json()
        self.assertEqual(saved["runtime_state"], "waiting")
        self.refresh()
        self.assertEqual(self.observe()["runtime_state"], "waiting")

    def test_replacement_and_concurrent_edit_never_transfer_success_or_overwrite_newer_data(self):
        self.confirm_poll()
        prior = self.observe()["updated_at"]
        replaced = self.client.patch(self.url, {"token": "303:mock", "expected_updated_at": prior}, format="json")
        self.assertEqual(replaced.status_code, 200)
        self.assertEqual(replaced.json()["runtime_blocking_reason"], "configuration_changed")
        stale = self.client.patch(self.url, {"token": "", "enabled": False, "expected_updated_at": prior}, format="json")
        self.assertEqual(stale.status_code, 409)
        current = self.observe()
        self.assertTrue(current["enabled"])
        self.assertTrue(current["credential_configured"])
        self.assertNotIn("mock", str(current))
        self.refresh()
        self.assertNotEqual(self.observe()["runtime_state"], "running")

    def test_worker_restart_does_not_inherit_old_polling_success(self):
        self.confirm_poll()
        prepare_worker_start("process_private_messages")
        self.assertEqual(self.observe()["runtime_state"], "running")
        prepare_worker_start("run_bot")
        state = self.observe()
        self.assertEqual(state["runtime_state"], "waiting")
        self.assertEqual(state["runtime_blocking_reason"], "awaiting_heartbeat")
        self.assertIsNone(state["runtime_checked_at"])
        NetworkHeartbeat.objects.filter(pk=f"bot_poll:{self.first.pk}").update(heartbeat_at=timezone.now() - TTL)
        expired = self.observe()
        self.assertEqual(expired["runtime_state"], "unknown")
        self.assertIsNone(expired["runtime_checked_at"])

    def test_newer_process_exit_revokes_running_until_a_new_individual_observation(self):
        self.confirm_poll()
        pulse("run_bot", state="error", reason="start_failed")
        self.assertEqual(self.observe()["runtime_blocking_reason"], "worker_stopped")
        pulse("run_bot", state="stopped")
        self.assertEqual(self.observe()["runtime_state"], "stopped")

    def test_steady_samples_are_throttled_but_state_changes_are_immediate(self):
        self.refresh()
        rows = NetworkHeartbeat.objects.filter(pk=f"bot_poll:{self.first.pk}")
        original = rows.get().heartbeat_at
        self.refresh()
        self.assertEqual(original, rows.get().heartbeat_at)
        poller = self.pollers[self.first.pk]
        poller.result = (self.first, "error", "identity_failed")
        self.refresh()
        self.assertEqual(self.observe()["runtime_blocking_reason"], "identity_failed")
        poller.result = (self.first, "running", "")
        self.refresh()
        self.assertEqual(self.observe()["runtime_state"], "running")

    def test_response_reads_credential_availability_once_and_rejects_unzoned_version(self):
        original = TelegramBot.resolve_token
        with patch.object(TelegramBot, "resolve_token", autospec=True, side_effect=original) as resolve:
            listing = self.client.get("/api/bots/").json()["results"]
            self.assertTrue(listing[0]["credential_configured"])
            self.assertEqual(resolve.call_count, 1)
        response = self.client.patch(self.url, {
            "enabled": False, "expected_updated_at": "2026-01-01T10:12:15.000000",
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.observe()["enabled"])

    def test_invalid_observations_do_not_confirm_thread_exit_after_stop(self):
        self.confirm_poll()
        rows = NetworkHeartbeat.objects.filter(pk=f"bot_poll:{self.first.pk}")
        self.client.patch(self.url, {"enabled": False}, format="json")
        rows.update(state="stopped", reason="worker_stopped", heartbeat_at=timezone.now() + TTL)
        self.assertEqual(self.observe()["runtime_state"], "unknown")
        rows.update(state="stopped", reason="private text", heartbeat_at=timezone.now())
        self.assertEqual(self.observe()["runtime_state"], "unknown")

    def test_failed_stop_heartbeat_retries_without_restarting_or_resending(self):
        poller = self.confirm_poll()
        self.client.patch(self.url, {"enabled": False}, format="json")
        poller.thread.is_alive.return_value = False
        with patch.object(NetworkHeartbeat.objects, "bulk_create", side_effect=OperationalError):
            self.refresh()
        self.assertEqual(self.observe()["runtime_state"], "stopping")
        self.refresh()
        self.assertEqual(self.observe()["runtime_state"], "stopped")
        self.assertEqual(self.transport.return_value.get_updates.call_count, 2)
        self.assertFalse(self.pollers)

    def test_delete_does_not_leave_or_recreate_a_heartbeat(self):
        poller = self.confirm_poll()
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        rows = NetworkHeartbeat.objects.filter(pk=f"bot_poll:{self.first.pk}")
        self.assertFalse(rows.exists())
        self.refresh()
        self.assertFalse(rows.exists())
        poller.thread.is_alive.return_value = False
        self.refresh()
        self.assertFalse(rows.exists())
        self.assertTrue(NetworkHeartbeat.objects.filter(pk="run_bot").exists())

    def test_telegram_json_401_is_classified_without_the_external_description(self):
        body = BytesIO(b'{"ok":false,"error_code":401,"description":"private text"}')
        with (
            patch("botcore.bot.transport.urllib.request.urlopen", return_value=body),
            self.assertRaises(TelegramCredentialsRejected) as rejected,
        ):
            TelegramBotAPITransport("101:mock").get_me()
        self.assertNotIn("private text", str(rejected.exception))

    def test_old_poll_finishing_during_edit_cannot_report_new_configuration_running(self):
        self.refresh()
        poller = self.pollers[self.first.pk]
        transport = self.transport.return_value
        transport.get_me.return_value = TelegramBotIdentity(101, "合成机器人", None)
        observed = []

        def receive(**kwargs):
            if not observed:
                self.client.patch(self.url, {"name": "新名称"}, format="json")
            self.refresh()
            observed.append(self.observe()["runtime_state"])
            if len(observed) == 3:
                poller.stop_event.set()
            return []

        transport.get_updates.side_effect = receive
        self.polling._poll_forever(poller, 1)
        self.assertEqual(observed, ["waiting", "waiting", "running"])

    def test_stop_during_poll_prevents_processing_before_supervisor_refresh(self):
        self.refresh()
        poller = self.pollers[self.first.pk]
        transport = self.transport.return_value
        transport.get_me.return_value = TelegramBotIdentity(101, "合成机器人", None)

        def receive(**kwargs):
            if transport.get_updates.call_count > 1:
                poller.stop_event.set()
                return []
            self.client.patch(self.url, {"enabled": False}, format="json")
            return [{"update_id": 1}]

        transport.get_updates.side_effect = receive
        with patch.object(self.polling, "_handle_update") as update:
            self.polling._poll_forever(poller, 1)
        update.assert_not_called()
        transport.get_updates.assert_called_once_with(offset=None, timeout=0)

    def test_fast_restart_drops_old_batch_and_waits_for_old_thread_only(self):
        other = self.make_bot(202)
        self.refresh()
        poller = self.pollers[self.first.pk]
        other_poller = self.pollers[other.pk]
        transport = self.transport.return_value
        transport.get_me.return_value = TelegramBotIdentity(101, "合成机器人", None)

        def receive(**kwargs):
            if transport.get_updates.call_count > 1:
                poller.stop_event.set()
                return []
            for enabled in (False, True):
                saved = self.client.patch(self.url, {"enabled": enabled}, format="json")
                self.assertEqual(saved.status_code, 200)
                self.assertNotIn("polling_generation", saved.json())
            return [self.start_message(3)]

        transport.get_updates.side_effect = receive
        with patch.object(poller.stop_event, "wait", side_effect=AssertionError("旧线程不能重试")):
            self.polling._poll_forever(poller, 1)
        transport.get_updates.assert_called_once_with(offset=None, timeout=0)
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        transport.send_message.assert_not_called()
        self.refresh()
        self.assertTrue(poller.stop_event.is_set())
        self.assertIs(self.pollers[self.first.pk], poller)
        self.assertEqual(self.observe()["runtime_state"], "stopping")
        poller.thread.is_alive.return_value = False
        self.refresh()
        self.assertIsNot(self.pollers[self.first.pk], poller)
        self.assertEqual(self.observe()["runtime_state"], "waiting")
        self.assertIs(self.pollers[other.pk], other_poller)
        self.assertFalse(other_poller.stop_event.is_set())

    def test_saved_stop_revokes_initial_identity_and_stale_model_cannot_restore_old_generation(self):
        self.refresh()
        poller = self.pollers[self.first.pk]
        transport = self.transport.return_value

        def identity():
            saved = TelegramBot.objects.get(pk=self.first.pk)
            saved.enabled = False
            saved.save(update_fields=["enabled"])
            self.first.save()
            return TelegramBotIdentity(101, "旧资料", None)

        transport.get_me.side_effect = identity
        transport.get_updates.side_effect = lambda **kwargs: poller.stop_event.set() or []
        self.polling._poll_forever(poller, 1)
        transport.get_updates.assert_not_called()
        self.first.refresh_from_db()
        self.assertTrue(self.first.enabled)
        self.assertIsNone(self.first.telegram_name)
        self.assertIsNotNone(self.first.polling_generation)
        self.assertNotEqual(poller.bot.polling_generation, self.first.polling_generation)

    def test_rolled_back_stop_and_repeated_enable_do_not_interrupt_live_poller(self):
        self.refresh()
        poller = self.pollers[self.first.pk]
        with transaction.atomic():
            TelegramBot.objects.filter(pk=self.first.pk).update(enabled=False)
            self.assertIsNotNone(TelegramBot.objects.get(pk=self.first.pk).polling_generation)
            transaction.set_rollback(True)
        self.assertEqual(self.client.patch(self.url, {"enabled": True}, format="json").status_code, 200)
        self.refresh()
        self.assertIs(self.pollers[self.first.pk], poller)
        self.assertFalse(poller.stop_event.is_set())
        self.assertIsNone(poller.bot.polling_generation)

    @staticmethod
    def start_message(update_id):
        return {"update_id": update_id, "message": {
            "text": "/start", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
        }}

    def test_welcome_disabled_during_poll_preserves_navigation_before_supervisor_refresh(self):
        self.refresh()
        poller = self.pollers[self.first.pk]
        transport = self.transport.return_value
        transport.get_me.return_value = TelegramBotIdentity(101, "合成机器人", None)
        transport.telegram_bot_id = 101

        def receive(**kwargs):
            if transport.get_updates.call_count > 1:
                poller.stop_event.set()
                return []
            response = self.client.patch(self.url, {"welcome_enabled": False}, format="json")
            self.assertEqual(response.status_code, 200)
            return [self.start_message(1)]

        transport.get_updates.side_effect = receive
        with patch.object(poller.stop_event, "wait", side_effect=AssertionError("不应重试")):
            self.polling._poll_forever(poller, 1)
        self.assertEqual(transport.send_message.call_args.kwargs["text"], "当前暂无可用按钮。")
        self.assertEqual(transport.get_updates.call_args.kwargs["offset"], 2)
        self.assertEqual(TelegramUpdateReceipt.objects.count(), 1)

    def test_single_batch_reads_welcome_changes_between_updates(self):
        transport = self.transport.return_value
        transport.telegram_bot_id = 101
        transport.get_updates.return_value = [self.start_message(1), self.start_message(2)]

        def send(**kwargs):
            if transport.send_message.call_count == 1:
                response = self.client.patch(self.url, {"welcome_message": "更新后的欢迎"}, format="json")
                self.assertEqual(response.status_code, 200)

        transport.send_message.side_effect = send
        self.assertTrue(self.polling.poll_once(self.first, "101:mock", 0))
        replies = [entry.kwargs["text"] for entry in transport.send_message.call_args_list]
        self.assertEqual(replies, ["欢迎 42 加入 ！", "更新后的欢迎"])
        self.assertEqual(TelegramUpdateReceipt.objects.count(), 2)

    def test_single_batch_cannot_reply_after_token_replacement(self):
        transport = TelegramBotAPITransport("101:mock")
        self.transport.return_value = transport
        outgoing = transport.send_message

        def replace(**kwargs):
            self.client.patch(self.url, {"token": "303:mock"}, format="json")
            return outgoing(**kwargs)

        update = {"update_id": 1, "message": {
            "text": "/id", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
        }}
        with (
            patch.object(transport, "get_updates", return_value=[update]),
            patch.object(transport, "send_message", side_effect=replace),
            patch("botcore.bot.transport.urllib.request.urlopen", return_value=BytesIO(b'{"ok":true}')) as send,
            self.assertRaises(TelegramNetworkDisabled),
        ):
            self.polling.poll_once(self.first, "101:mock", 0)
        send.assert_not_called()
        receipt = TelegramUpdateReceipt.objects.get()
        self.assertTrue(receipt.pending_replies)
        self.assertIsNone(receipt.send_lease_id)
