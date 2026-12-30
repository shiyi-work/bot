"""离线覆盖两种来源、账户余额及跨渠道投递的完整路径。"""

import json
import os
import threading
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, call, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db import DatabaseError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from botcore.bot.bark_monitoring import deliver_monitor_batch
from botcore.bot.freeze_groups import FreezeGroupDelivery
from botcore.bot.transport import TelegramBotIdentity
from botcore.bot.tron_notification_delivery import TronNotificationDelivery
from botcore.crypto import encrypt_text
from botcore.management.commands.monitor_freeze_sources import Command, _failure_reason
from botcore.management.commands import supervise_network_workers
from botcore.models import (
    BarkBinding, ModuleSwitch, NetworkHeartbeat, TelegramBot, TelegramBotGroup, TelegramGroup,
    TelegramLoginAccount, TelegramUser, TronAddress, TronFreezeBroadcast, TronFreezeSettings, TronSubscription,
)
from botcore.network_health import generation
from botcore.network_options import save_option
from botcore.tests.test_freeze_pending import GENESIS, MEMBER, pending
from botcore.tests.test_tron_notification_events import FakeTransferBlockProvider
from botcore.tests.test_tron_usdt_freeze import (
    CONFIRM, EXECUTED, FROZEN, SUBMITTED, TARGET, TIME, TX_ID, receipt, submit, transaction, value,
)
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.contracts import DEFAULT_USDT_CONTRACT
from botcore.tron.freeze_config import PENDING, SENTINEL_RESULT, SENTINEL_WARNING, availability, pending_url
from botcore.tron.freeze_retry import remember_sentinel_retry, sentinel_retry_active
from botcore.tron.freeze_sentinel import SentinelUnavailable
from botcore.tron.freeze_sources import FreezeSource
from botcore.tron import freeze_sources
from botcore.tron.providers import TronGridProvider
from botcore.tron.redis_store import TronRedisUnavailable
from botcore.tron.scanner import scan_blocks


class SourceTests(TestCase):
    def setUp(self):
        self.now = TIME - timedelta(minutes=1)
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.enterContext(patch.dict(
            os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="1", ENABLE_TRON_NETWORK="1",
            TRON_PENDING_API_URL="https://fullnode.example.test",
            TRON_PENDING_API_ALLOWED_HOSTS="fullnode.example.test", ENABLE_BARK_NETWORK="1",
        ))
        self.store = MemoryTronStore()
        self.storage = self.enterContext(patch("botcore.tron.freeze_sources.get_tron_store", return_value=self.store))
        self.reader = TelegramLoginAccount.objects.create(
            status="logged_in", telegram_id=301, phone="+12025550199", session_string="offline",
        )
        self.config = TronFreezeSettings.objects.create(
            pending_enabled=True, pending_since=self.now, sentinel_account=self.reader,
            sentinel_telegram_id=301, sentinel_since=self.now,
        )
        self.address = TronAddress.objects.create(address=hex_to_address(TARGET))
        self.bot = TelegramBot.objects.create(
            name="离线", enabled=True, telegram_id=101, token_ciphertext=encrypt_text("101:offline"),
        )
        owner = TelegramUser.objects.create(telegram_id=201)
        TronSubscription.objects.create(
            bot=self.bot, user=owner, telegram_bot_id=101, address=self.address,
            transfer_started_at=self.now, remark="本人备注",
        )
        BarkBinding.objects.create(
            bot=self.bot, telegram_bot_id=101, user=owner, device_key="fake-device", enabled_since=self.now,
        )
        group = TelegramGroup.objects.create(telegram_id=-1000000000001, group_type="supergroup")
        link = TelegramBotGroup.objects.create(bot=self.bot, group=group, group_type="supergroup")
        TronFreezeBroadcast.objects.create(
            address=self.address, bot_group=link, chat_id=group.telegram_id,
            telegram_bot_id=101, address_value=self.address.address,
        )
        self.now = TIME
        self.transport = Mock()
        self.transport.get_me.return_value = TelegramBotIdentity(101, "离线", None)
        self.sender = Mock()
        self.sentinel = self.enterContext(patch("botcore.tron.freeze_sources.poll_sentinel"))
        self.balance = Mock()
        self.balance.get_freeze_balances.return_value = {"USDT": 12345678, "TRX": 0}
        self.enterContext(patch("botcore.tron.freeze_sources.configure_tron_provider", return_value=(self.balance, None)))
        self.pending = self.enterContext(patch("botcore.tron.freeze_pending.PendingProvider._request_json"))
        self.stream = FreezeSource(SENTINEL_WARNING)
        self.pool = FreezeSource(PENDING)

    def signal(self, pk, kind=SENTINEL_WARNING):
        return {
            "alert_type": kind, "address_value": self.address.address, "message_id": pk,
            "observed_at": self.now, "expires_at": self.now + timedelta(minutes=5),
        }

    def deliver(self, expected="sent", count=1):
        for worker in (TronNotificationDelivery, FreezeGroupDelivery):
            result = worker(lambda _: self.transport, store=self.store).deliver_batch(stopping=lambda: False)
            self.assertEqual(result[expected], count)
        result = deliver_monitor_batch(store=self.store, stopping=lambda: False, send=self.sender)
        self.assertEqual(result[expected], count)

    def chain(self, tx_id, *, executed=False, height=7):
        data = CONFIRM if executed else submit()
        proof = receipt(FROZEN, EXECUTED) if executed else receipt(SUBMITTED)
        provider = FakeTransferBlockProvider(transaction(value(data), tx_id=tx_id), TIME, height=height)
        provider.get_transaction_receipt = Mock(return_value={**proof, "id": tx_id, "blockNumber": height})
        provider.get_freeze_balances = self.balance.get_freeze_balances
        return scan_blocks(provider, store=self.store)

    @override_settings(TRON_REDIS_URL="redis://fake.test/0")
    def test_baseline_restart_empty_page_replay_and_telegram_bark_and_group(self):
        self.sentinel.side_effect = [(10, []), (11, []), (12, [self.signal(12)]), (12, [self.signal(12)])]
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(FreezeSource(SENTINEL_WARNING).poll(), (0, 0))
        self.assertEqual(self.stream.poll(), (1, 2))
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual([c.args[1] for c in self.sentinel.call_args_list], [None, 10, 11, 12])
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 12)
        self.balance.get_freeze_balances.assert_called_once()
        self.assertFalse(self.store.records("cursor"))
        self.assertFalse(self.store.records("freeze_proposals"))
        with patch("botcore.api.tron.views.get_tron_store", return_value=self.store):
            response = APIClient().get("/api/tron/alerts/", {"alert_type": SENTINEL_WARNING})
            self.assertEqual(response.status_code, 200)
            row, = response.json()["results"]
            self.assertIsNone(row["block_timestamp"])
            self.assertEqual(row["tx_id"], "")
            self.assertEqual(row["current_value"]["balances"]["usdt_sun"], "12345678")
        self.deliver()
        private, group = self.transport.send_message.call_args_list
        bark = self.sender.call_args.kwargs
        self.assertIn("本人备注", private.args[1])
        self.assertNotIn("本人备注", group.args[1] + bark["body"])
        for text in (str(private), str(group), str(bark)):
            self.assertIn("https://t.me/TRONSentinel/12", text)
            self.assertIn("第三方", text)
            self.assertIn("12.345678 USDT", text)
            self.assertIn("0.00 TRX", text)

    def test_cursor_and_notices_rollback_and_competing_poll_cannot_rewind(self):
        self.sentinel.return_value = (10, [])
        self.stream.poll()
        self.sentinel.return_value = (11, [self.signal(11)])
        with patch.object(self.store, "_commit", side_effect=TronRedisUnavailable()), self.assertRaises(TronRedisUnavailable):
            self.stream.poll()
        self.assertFalse(self.store.records("alerts"))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 10)
        self.assertEqual(self.stream.poll(), (1, 2))

        def concurrent(*args):
            row = self.store.get("freeze_source_cursor", "sentinel")
            self.store.atomic(lambda txn: txn.put("freeze_source_cursor", "sentinel", {**row, "message_id": 17}))
            return 14, [self.signal(14, SENTINEL_RESULT)]

        self.sentinel.side_effect = concurrent
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 17)

    def test_sentinel_rechecks_network_generation_on_redis_retry(self):
        self.sentinel.return_value = (10, [])
        self.stream.poll()
        self.sentinel.return_value = (11, [self.signal(11)])
        atomic = self.store.atomic

        def replay(callback):
            # 模拟 WATCH 冲突，丢弃第一笔写入，在重试同一回调前关网再恢复。
            with patch.object(self.store, "_commit"):
                self.assertEqual(atomic(callback), (1, 2))
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            return atomic(callback)

        with patch.object(self.store, "atomic", side_effect=replay):
            self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 10)
        for collection in ("alerts", "freeze_signal_index", "notifications", "bark_notifications", "freeze_group_notices"):
            self.assertFalse(self.store.records(collection), collection)
        self.balance.get_freeze_balances.assert_called_once()
        self.assertEqual(self.stream.poll(), (1, 2))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 11)

    def test_claimed_result_is_separate_from_onchain_and_becomes_stale(self):
        self.sentinel.side_effect = [(10, []), (12, [self.signal(11), self.signal(12, SENTINEL_RESULT)])]
        self.stream.poll()
        self.assertEqual(self.stream.poll(), (2, 2))
        self.assertEqual(self.store.get("alerts", 1)["superseded_by"], 2)
        self.assertFalse(self.store.records("freeze_proposals"))
        self.assertEqual(self.chain(TX_ID, executed=True)["notifications"], 2)
        self.assertEqual(self.store.get("alerts", 2)["superseded_by"], 3)
        self.deliver()
        self.assertEqual(self.transport.send_message.call_count, 2)
        self.assertIn("冻结已执行", self.transport.send_message.call_args.args[1])

    def test_pending_replay_promoted_by_exact_submission_only(self):
        tx = pending()
        ids = {"txId": [tx["txID"]]}
        self.pending.side_effect = [GENESIS, ids, tx, MEMBER, ids, tx, MEMBER]
        self.assertEqual(self.pool.poll(), (1, 2))
        self.assertEqual(self.pool.poll(), (0, 0))
        self.balance.get_freeze_balances.assert_called_once()
        self.assertEqual(self.chain(tx["txID"])["notifications"], 2)
        self.assertEqual(self.store.get("alerts", 1)["superseded_by"], 2)
        self.deliver()
        self.assertIn("冻结预警", self.transport.send_message.call_args.args[1])
        self.assertEqual(self.transport.send_message.call_count, 2)
        self.assertEqual(self.sender.call_count, 1)
        self.assertFalse(self.store.records("events"))

    def test_unrelated_execution_does_not_cancel_another_pending_transaction(self):
        first, second = pending(), pending(seed=2)
        self.pending.side_effect = [GENESIS, {"txId": [first["txID"]]}, first, MEMBER,
                                    {"txId": [second["txID"]]}, second, MEMBER]
        self.assertEqual(self.pool.poll(), (1, 2))
        self.chain(TX_ID, executed=True)
        self.assertEqual(self.pool.poll(), (1, 2))
        self.deliver(count=3)
        self.assertEqual(self.transport.send_message.call_count, 6)
        self.assertIn("待打包", self.transport.send_message.call_args.args[1])

    def test_late_pool_message_and_disabled_sources(self):
        tx = pending()
        self.chain(tx["txID"])
        self.pending.side_effect = [GENESIS, {"txId": [tx["txID"]]}, tx, MEMBER]
        self.assertEqual(self.pool.poll(), (0, 0))
        self.sentinel.side_effect = [(10, []), (11, [self.signal(11, SENTINEL_RESULT)])]
        self.stream.poll()
        self.stream.poll()
        TronFreezeSettings.objects.update(sentinel_account=None)
        self.deliver()
        self.assertEqual(self.sender.call_count, 1)
        self.assertIn("多签", self.sender.call_args.kwargs["body"])

    def test_balance_errors_and_expired_source(self):
        self.balance.get_freeze_balances.side_effect = TimeoutError()
        self.sentinel.side_effect = [(10, []), (11, [self.signal(11)]), (12, [self.signal(12, SENTINEL_RESULT)])]
        self.stream.poll()
        self.stream.poll()
        self.deliver()
        self.assertIn("余额：暂不可用", self.transport.send_message.call_args.args[1])
        self.stream.poll()
        self.now += timedelta(minutes=5)
        self.deliver("cancelled")

    def test_network_switch_and_account_replacement(self):
        with patch("botcore.management.commands.monitor_freeze_sources.availability", return_value={
            "pending_available": False, "sentinel_available": False,
        }):
            with self.assertRaises(CommandError) as error:
                call_command("monitor_freeze_sources", "--once")
            self.assertEqual(error.exception.returncode, 78)
            call_command("monitor_freeze_sources", "--local-launcher")
        TelegramLoginAccount.objects.update(telegram_id=302)
        self.stream.poll()
        TronFreezeSettings.objects.update(pending_enabled=False)
        self.pool.poll()
        self.sentinel.assert_not_called()
        self.pending.assert_not_called()
        self.storage.assert_not_called()

    def test_paused_modules_skip_storage_and_external_reads(self):
        switch = ModuleSwitch.objects.create(key="tron", enabled=False)
        self.assertEqual(self.pool.poll(), (0, 0))
        self.assertEqual(self.stream.poll(), (0, 0))
        switch.delete()
        ModuleSwitch.objects.create(key="accounts", enabled=False)
        self.assertEqual(self.stream.poll(), (0, 0))
        self.storage.assert_not_called()
        self.sentinel.assert_not_called()
        self.pending.assert_not_called()
        self.pending.side_effect = [GENESIS, {"txId": []}]
        self.assertEqual(self.pool.poll(), (0, 0))
        self.assertEqual(self.pending.call_count, 2)

    def test_pause_while_reading_does_not_commit_cursor_or_lookup_balances(self):
        def pause(*args):
            ModuleSwitch.objects.create(key="accounts", enabled=False)
            return 11, [self.signal(11)]

        self.sentinel.side_effect = pause
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        self.balance.get_freeze_balances.assert_not_called()
        ModuleSwitch.objects.filter(key="accounts").delete()
        self.sentinel.side_effect = None
        self.sentinel.return_value = (12, [])
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 12)

    def test_pending_requires_exact_https_host_before_accessing_storage_or_provider(self):
        for hosts in ("", "example.test", "*.example.test", "other.example.test"):
            with self.subTest(hosts=hosts), patch.dict(os.environ, TRON_PENDING_API_ALLOWED_HOSTS=hosts):
                self.assertEqual(pending_url(), "")
                self.assertEqual(self.pool.poll(), (0, 0))
        self.storage.assert_not_called()
        self.pending.assert_not_called()
        with patch.dict(os.environ, TRON_PENDING_API_ALLOWED_HOSTS="other.example.test, FULLNODE.EXAMPLE.TEST "):
            self.assertEqual(pending_url(), "https://fullnode.example.test")
            self.pending.side_effect = [GENESIS, {"txId": []}]
            self.assertEqual(self.pool.poll(), (0, 0))
        self.assertEqual(self.pending.call_count, 2)

    def test_pending_url_rejects_embedded_credentials_and_preserves_local_http(self):
        for url in (
            "http://fullnode.example.test", "https://x:y@fullnode.example.test",
            "https://fullnode.example.test?secret=x", "https://fullnode.example.test#fragment",
        ):
            with patch.dict(os.environ, TRON_PENDING_API_URL=url):
                self.assertFalse(pending_url())
        for url in ("http://localhost", "http://127.0.0.1", "http://10.0.0.1"):
            with patch.dict(os.environ, TRON_PENDING_API_URL=url, TRON_PENDING_API_ALLOWED_HOSTS=""):
                self.assertEqual(pending_url(), url)

    def test_switch_while_polling_discards_old_result_before_balance_lookup_and_commit(self):
        def stop_reading(*args):
            ModuleSwitch.objects.create(pk="accounts", enabled=False)
            return 10, [self.signal(10)]

        self.sentinel.side_effect = stop_reading
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        self.balance.get_freeze_balances.assert_not_called()
        self.assertEqual(self.stream.poll(), (0, 0))
        self.sentinel.assert_called_once()
        self.assertFalse(availability()["sentinel_available"])
        ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
        self.sentinel.side_effect = None
        self.sentinel.return_value = (12, [])
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 12)

    def test_reenabled_switch_during_read_discards_old_result(self):
        def pause_and_resume(*args):
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            return 10, [self.signal(10)]

        self.sentinel.side_effect = pause_and_resume
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.stream.waiting_reason, "configuration")
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        self.balance.get_freeze_balances.assert_not_called()

    def test_reenabled_tron_during_pending_read_allows_only_new_round(self):
        tx = pending()
        ids = {"txId": [tx["txID"]]}

        def pause_and_resume(*args):
            ModuleSwitch.objects.create(pk="tron", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="tron").update(enabled=True, version=2)
            return True

        self.pending.side_effect = [GENESIS, ids, tx, ids, tx, MEMBER, ids, tx, MEMBER]
        with patch("botcore.tron.freeze_pending.PendingProvider._is_wallet_owner", side_effect=pause_and_resume):
            self.assertEqual(self.pool.poll(), (0, 0))
        self.balance.get_freeze_balances.assert_not_called()
        self.assertFalse(self.store.records("alerts"))
        self.assertFalse(self.store.records("freeze_signal_index"))
        self.assertEqual(self.pool.poll(), (1, 2))
        self.assertEqual(self.pool.poll(), (0, 0))
        self.balance.get_freeze_balances.assert_called_once()

    def test_reenabled_sentinel_during_balance_query_does_not_commit_old_result(self):
        def pause_and_resume(*args, **kwargs):
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            return {"USDT": 1}

        self.sentinel.return_value = (10, [self.signal(10)])
        self.balance.get_freeze_balances.side_effect = pause_and_resume
        self.assertEqual(self.stream.poll(), (0, 0))
        self.balance.get_freeze_balances.assert_called_once()
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        for collection in ("alerts", "freeze_signal_index", "notifications", "freeze_group_notices"):
            self.assertFalse(self.store.records(collection), collection)
        self.balance.get_freeze_balances.side_effect = None
        self.assertEqual(self.stream.poll(), (1, 2))
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 10)

    def test_reenabled_sentinel_before_redis_commit_discards_old_result(self):
        atomic = self.store.atomic

        def pause_and_resume(callback):
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            return atomic(callback)

        self.sentinel.return_value = (10, [self.signal(10)])
        with patch.object(self.store, "atomic", side_effect=pause_and_resume):
            self.assertEqual(self.stream.poll(), (0, 0))
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        self.assertFalse(self.store.records("alerts"))

    def test_reenabled_sentinel_after_queue_prevents_old_transaction_commit(self):
        def stale_queue(*args):
            ModuleSwitch.objects.update_or_create(
                pk="accounts", defaults={"enabled": False, "version": 1},
            )
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=3)
            return 2

        self.sentinel.return_value = (10, [self.signal(10)])
        with patch("botcore.tron.freeze_sources.queue_freeze_delivery", side_effect=stale_queue):
            self.assertEqual(self.stream.poll(), (0, 0))
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        for collection in ("alerts", "freeze_signal_index", "notifications", "freeze_group_notices"):
            self.assertFalse(self.store.records(collection), collection)

    @patch.dict(os.environ, ENABLE_TRON_NETWORK="0")
    def test_pending_reloads_url_and_key_without_restarting_or_resetting_unchanged_client(self):
        operator = get_user_model().objects.create_superuser("freeze-admin")
        row = ModuleSwitch.objects.create(pk="tron", enabled=False)
        self.assertFalse(availability()["pending_available"])
        row.delete()
        self.assertTrue(availability()["pending_available"])
        with patch("botcore.tron.freeze_sources.poll_pending", return_value=[]) as poll:
            self.pool.poll()
            initial = self.pool.pending
            self.pool.poll()
            self.assertIs(self.pool.pending, initial)
            save_option("pending", 0, {"api_key": "synthetic"}, operator_id=operator.pk)
            self.pool.poll()
            self.assertIsNot(self.pool.pending, initial)
            self.assertEqual(self.pool.pending.api_keys, ["synthetic"])
            save_option("pending", 1, {
                "url": "https://new.example.test", "allowed_hosts": "new.example.test", "api_key": "",
            }, operator_id=operator.pk)
            self.pool.poll()
            self.assertEqual(self.pool.pending.api_url, "https://new.example.test")
            self.assertEqual(self.pool.pending.api_keys, [])
            save_option("pending", 2, {"clear": True}, operator_id=operator.pk)
            self.assertEqual(self.pool.poll(), (0, 0))
            self.assertFalse(availability()["pending_available"])
            self.assertEqual(poll.call_count, 4)
            self.assertIsNone(self.pool.pending)

    def test_continuous_sources_can_be_activated_after_start(self):
        # 启动时只有交易池可用。常驻命令也必须准备好未启用来源的本地检查循环。
        ModuleSwitch.objects.create(pk="accounts", enabled=False)
        with (
            patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="0"),
            patch("botcore.local_process_lock.fcntl", None),
            patch.object(Command, "_loop") as loop,
            patch("botcore.management.commands.monitor_freeze_sources.pulse"),
        ):
            call_command("monitor_freeze_sources")
            self.assertCountEqual([call.args[0].kind for call in loop.call_args_list], [PENDING, SENTINEL_WARNING])
            loop.reset_mock()
            call_command("monitor_freeze_sources", "--once")
            self.assertEqual([call.args[0].kind for call in loop.call_args_list], [PENDING])

    def test_continuous_command_waits_when_all_sources_start_disabled(self):
        # 两类来源都暂不可用时，常驻进程仍需保留循环等待动态恢复。
        kinds = []

        def run_once(lane, stop, once=False):
            kinds.append(lane.kind)
            stop.set()

        with (
            patch(
                "botcore.management.commands.monitor_freeze_sources.availability",
                return_value={"pending_available": False, "sentinel_available": False},
            ),
            patch("botcore.local_process_lock.fcntl", None),
            patch.object(Command, "_loop", side_effect=run_once),
            patch("botcore.management.commands.monitor_freeze_sources.pulse"),
        ):
            call_command("monitor_freeze_sources")

        self.assertCountEqual(kinds, [PENDING, SENTINEL_WARNING])

    def test_idle_error_success_and_shutdown_heartbeats_follow_actual_collection(self):
        # 同一线程依次遇到后台关闭、读节点失败、成功恢复。停用时不能发出网络请求。
        command = Command(stderr=StringIO())
        command.output_lock = threading.Lock()
        command.source_states = {}
        stop = threading.Event()
        switch = ModuleSwitch.objects.create(pk="tron", enabled=False)
        self.pending.side_effect = [TimeoutError(), GENESIS, {"txId": []}]
        waits = []

        def advance(delay):
            waits.append(delay)
            if len(waits) == 1:
                self.pending.assert_not_called()
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=2)
            if self.pending.call_count >= 3 or len(waits) > 10:
                stop.set()

        # 在 TestCase 主线程内模拟工作循环，不能关闭承载测试事务的 MySQL 连接。
        worker = "botcore.management.commands.monitor_freeze_sources"
        with (
            patch.object(stop, "wait", advance),
            patch(f"{worker}.close_old_connections") as recycle,
            patch(f"{worker}.connections") as worker_connections,
            patch(f"{worker}.pulse") as pulse,
        ):
            command._loop(self.pool, stop)
        self.assertEqual(recycle.call_count, 3)
        worker_connections.close_all.assert_called_once_with()
        reports = [
            (call.kwargs.get("state", "running"), call.kwargs.get("reason", ""))
            for call in pulse.call_args_list if call.args[0] == "freeze_pending"
        ]
        self.assertEqual(reports, [
            ("waiting", "network_disabled"), ("error", "upstream_error"), ("running", ""), ("stopped", ""),
        ])
        self.assertEqual(sum(waits), 2 + 15 + 1)

    def test_generationless_source_error_does_not_stall_healthy_source(self):
        command = Command()
        command.output_lock = threading.Lock()
        command.source_states = {}
        overall, stream, pool = "monitor_freeze_sources", "freeze_sentinel", "freeze_pending"

        # 版本读取失败时不能确认这个错误属于哪一轮配置。
        command._report(stream, (None, None), "error", "database_error")
        command._report(pool, (generation(overall), generation(pool)), "running", "")

        heartbeat = NetworkHeartbeat.objects.get(pk=overall)
        self.assertEqual((heartbeat.state, heartbeat.reason), ("running", ""))
        self.assertNotIn(stream, command.source_states)

    def test_reenabled_source_reports_waiting_before_current_generation_error(self):
        command = Command(stderr=StringIO())
        command.output_lock = threading.Lock()
        command.source_states = {}
        overall, stream = "monitor_freeze_sources", "freeze_sentinel"
        previous = generation(stream)
        command._report(stream, (generation(overall), previous), "running", "")
        stop = threading.Event()
        reports = []

        def poll(*args):
            if self.sentinel.call_count > 1:
                raise TimeoutError
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            return 10, []

        def advance(delay):
            reports.append(NetworkHeartbeat.objects.in_bulk([stream, overall]))
            if len(reports) == 2:
                stop.set()
                return True
            self.now += timedelta(seconds=delay)
            return False

        self.sentinel.side_effect = poll
        worker = "botcore.management.commands.monitor_freeze_sources"
        with (
            patch.object(stop, "wait", side_effect=advance),
            patch(f"{worker}.close_old_connections"),
            patch(f"{worker}.connections"),
        ):
            command._loop(self.stream, stop)

        waiting, failed = reports
        current = generation(stream)
        self.assertNotEqual(current, previous)
        self.assertEqual(waiting[stream].generation, current)
        self.assertEqual((waiting[stream].state, waiting[stream].reason), ("waiting", "configuration"))
        self.assertEqual((waiting[overall].generation, waiting[overall].state), (generation(overall), "waiting"))
        self.assertIsNone(waiting[stream].last_success_at)
        self.assertEqual(failed[stream].generation, current)
        self.assertEqual((failed[stream].state, failed[stream].reason), ("error", "upstream_error"))
        self.assertEqual(failed[overall].state, "error")
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))

    def test_pending_retry_wakes_for_new_connection_but_preserves_old_node_delay(self):
        stop = Mock()
        stop.wait.return_value = False
        with patch("botcore.management.commands.monitor_freeze_sources.generation", side_effect=["first", "second"]):
            Command()._retry_wait(stop, "freeze_pending", ("all", "first"), 3600, "rate_limited")
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list], [2, 2])

    def test_sentinel_long_flood_wait_reports_error_without_shortening_delay(self):
        stop = Mock()
        stop.wait.return_value = False
        command = Command()
        revisions = generation("monitor_freeze_sources"), generation("freeze_sentinel")
        with patch.object(command, "_report") as report:
            command._retry_wait(stop, "freeze_sentinel", revisions, 180, "rate_limited")
        self.assertEqual(sum(call.args[0] for call in stop.wait.call_args_list), 180)
        report.assert_called_with("freeze_sentinel", revisions, "error", "rate_limited", record_result=False)

    def test_sentinel_flood_wait_uses_short_interruptible_shutdown_steps(self):
        stop = Mock()
        stop.wait.side_effect = [False, True]
        command = Command()
        revisions = generation("monitor_freeze_sources"), generation("freeze_sentinel")

        command._retry_wait(stop, "freeze_sentinel", revisions, 180, "rate_limited")

        self.assertEqual(stop.wait.call_args_list, [call(2), call(2)])

    def test_sentinel_flood_wait_returns_when_bound_account_changes(self):
        stop = Mock()
        stop.wait.return_value = False
        command = Command()
        revisions = generation("monitor_freeze_sources"), generation("freeze_sentinel")
        with (
            patch("botcore.management.commands.monitor_freeze_sources._sentinel_identity", side_effect=[
                (self.reader.pk, 302, 302, "logged_in"),
            ]),
            patch.object(command, "_report") as report,
        ):
            command._retry_wait(
                stop, "freeze_sentinel", revisions, 180, "rate_limited",
                identity=(self.reader.pk, 301, 301, "logged_in"),
            )
        self.assertEqual(stop.wait.call_args_list, [call(2)])
        report.assert_not_called()

    def test_disabled_sentinel_during_flood_wait_releases_pending_heartbeat(self):
        command = Command()
        command.output_lock = threading.Lock()
        command.source_states = {}
        overall, stream, pool = "monitor_freeze_sources", "freeze_sentinel", "freeze_pending"
        revisions = generation(overall), generation(stream)
        command._report(stream, revisions, "error", "rate_limited")
        command._report(pool, (generation(overall), generation(pool)), "running", "")
        self.assertEqual(NetworkHeartbeat.objects.get(pk=overall).state, "error")
        switch = ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
        stop = Mock()

        def advance(seconds):
            self.now += timedelta(seconds=seconds)
            command._report(pool, (generation(overall), generation(pool)), "running", "")
            return False

        stop.wait.side_effect = advance
        command._retry_wait(stop, stream, revisions, 180, "rate_limited")
        self.assertEqual(sum(call.args[0] for call in stop.wait.call_args_list), 180)
        paused = NetworkHeartbeat.objects.get(pk=stream)
        self.assertEqual((paused.state, paused.reason, paused.last_error_at), ("waiting", "network_disabled", None))
        ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True, version=2)
        command._report(stream, (generation(overall), generation(stream)), "running", "")
        self.assertEqual(NetworkHeartbeat.objects.get(pk=stream).state, "running")

    def test_reenabled_sentinel_keeps_flood_wait_without_refreshing_stalled_pool(self):
        command = Command()
        command.output_lock = threading.Lock()
        command.source_states = {}
        overall, stream, pool = "monitor_freeze_sources", "freeze_sentinel", "freeze_pending"
        revisions = generation(overall), generation(stream)
        command._report(stream, revisions, "error", "rate_limited")
        ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
        ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
        command._report(pool, (generation(overall), generation(pool)), "running", "")
        last_poll = self.now
        stop = Mock()

        def advance(seconds):
            self.now += timedelta(seconds=seconds)
            return False

        def read_revision(name):
            if stop.wait.call_count == 1:
                raise DatabaseError
            return generation(name)

        stop.wait.side_effect = advance
        with patch("botcore.management.commands.monitor_freeze_sources.generation", side_effect=read_revision):
            command._retry_wait(stop, stream, revisions, 180, "rate_limited")
        self.assertEqual(self.now - last_poll, timedelta(seconds=180))
        waiting = NetworkHeartbeat.objects.get(pk=stream)
        self.assertEqual((waiting.state, waiting.reason, waiting.last_error_at), ("waiting", "rate_limited", None))
        self.assertEqual(NetworkHeartbeat.objects.get(pk=overall).heartbeat_at, last_poll)

    @override_settings(TRON_REDIS_URL="redis://fake.test/0")
    def test_supervisor_restart_keeps_sentinel_flood_wait_until_original_deadline(self):
        spawned = []
        sources = []

        cursor = {"message_id": 7, "since": self.config.sentinel_since.isoformat()}
        self.store.atomic(lambda txn: txn.put("freeze_source_cursor", "sentinel", cursor))
        self.sentinel.side_effect = [SentinelUnavailable(180, rate_limited=True), (10, [])]

        def spawn(_name, **_kwargs):
            source = FreezeSource(SENTINEL_WARNING)
            sources.append(source)
            try:
                source.poll()
            except SentinelUnavailable:
                pass
            child = Mock()
            child.poll.return_value = None
            spawned.append(child)
            return child

        worker = "botcore.management.commands.supervise_network_workers"
        with (
            patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="1", ENABLE_TRON_NETWORK="0", ENABLE_BARK_NETWORK="0"),
            patch(f"{worker}.pending_url", return_value=""),
            patch(f"{worker}.prepare_worker_start"),
            patch(f"{worker}.pulse"),
            patch(f"{worker}.NetworkWorkerGroup", side_effect=spawn),
            patch(f"{worker}.monotonic", return_value=100),
        ):
            pool = supervise_network_workers.WorkerPool(Mock(), local_launcher=False, verbosity=0)
            desired = supervise_network_workers.worker_commands() & {"monitor_freeze_sources"}
            self.assertEqual(desired, {"monitor_freeze_sources"})
            pool.reconcile(desired)
            self.assertEqual(set(pool.children), desired)
            self.assertEqual(self.sentinel.call_count, 1)
            self.assertEqual(self.sentinel.call_args.args[1], 7)
            self.assertEqual(self.store.get("freeze_source_cursor", "sentinel"), cursor)
            deadline = self.store.get("freeze_source_cursor", "sentinel_retry:301")["retry_at"]

            # 暂停账号模块后仅跟踪冻结采集进程，不影响其他业务。
            accounts = ModuleSwitch.objects.create(key="accounts", enabled=False)
            self.assertNotIn("monitor_freeze_sources", supervise_network_workers.worker_commands())
            pool.reconcile(set())
            spawned[0].terminate.assert_called_once_with()
            spawned[0].poll.return_value = 0
            pool.reconcile(set())
            self.assertNotIn("monitor_freeze_sources", pool.children)

            accounts.delete()
            self.now += timedelta(seconds=5)
            pool.reconcile(supervise_network_workers.worker_commands() & {"monitor_freeze_sources"})
            self.assertEqual(len(spawned), 2)
            restarted = sources[1]
            self.assertEqual(restarted.waiting_reason, "rate_limited")
            self.assertEqual(self.sentinel.call_count, 1)
            self.assertEqual(self.store.get("freeze_source_cursor", "sentinel_retry:301")["retry_at"], deadline)

            self.now += timedelta(seconds=175)
            self.assertEqual(restarted.poll(), (0, 0))
            self.assertEqual(
                self.sentinel.call_args_list[-1].args,
                (self.reader, 7, self.config.sentinel_since),
            )
            self.assertEqual(self.sentinel.call_count, 2)

    @override_settings(TRON_REDIS_URL="redis://fake.test/0")
    def test_sentinel_retry_deadline_is_scoped_to_telegram_identity(self):
        retry_key = "sentinel_retry:301"
        self.store.atomic(lambda txn: txn.put(
            "freeze_source_cursor", retry_key, {"retry_at": (self.now + timedelta(seconds=180)).isoformat()},
        ))
        other_account = TelegramLoginAccount.objects.create(
            status="logged_in", telegram_id=302, phone="+12025550198", session_string="offline-two",
        )
        TronFreezeSettings.objects.filter(pk=1).update(sentinel_account=other_account, sentinel_telegram_id=302)
        self.sentinel.return_value = (20, [])
        self.assertEqual(FreezeSource(SENTINEL_WARNING).poll(), (0, 0))
        self.sentinel.assert_called_once_with(other_account, None, self.now - timedelta(minutes=1))

        # 切回原身份即使创建了新的绑定，也要沿用该身份的等待期限。
        self.now += timedelta(seconds=5)
        TronFreezeSettings.objects.filter(pk=1).update(
            sentinel_account=self.reader, sentinel_telegram_id=301, sentinel_since=self.now,
        )
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.stream.waiting_reason, "rate_limited")
        self.sentinel.assert_called_once()

    def test_sentinel_failed_retry_write_survives_network_restart_and_failed_read(self):
        start = self.now
        failure = SentinelUnavailable(180, rate_limited=True)
        self.sentinel.side_effect = [failure, (10, [])]
        with patch.object(self.store, "_commit", side_effect=TronRedisUnavailable("sensitive")):
            with self.assertRaises(SentinelUnavailable) as caught, self.assertLogs("botcore.tron.freeze_retry") as log:
                self.stream.poll()
            self.assertNotIn("sensitive", str(log.output))
            self.assertIs(caught.exception, failure)
            self.assertEqual(caught.exception.retry_after, 180)
            self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            self.now += timedelta(seconds=5)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            # Redis 只恢复读取也不能放行，SQL 临时记录要继续保留。
            with self.assertRaises(TronRedisUnavailable):
                FreezeSource(SENTINEL_WARNING).poll()
            self.config.refresh_from_db()
            self.assertIsNotNone(self.config.sentinel_retry_pending)
        with (
            patch.object(self.store, "get", side_effect=[None, TronRedisUnavailable()]),
            self.assertRaises(TronRedisUnavailable),
        ):
            FreezeSource(SENTINEL_WARNING).poll()
        self.sentinel.assert_called_once()
        self.config.refresh_from_db()
        self.assertIsNone(self.config.sentinel_retry_pending)
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel_retry:301"), {
            "retry_at": (start + timedelta(seconds=180)).isoformat(),
        })

        restarted = FreezeSource(SENTINEL_WARNING)
        self.now = start + timedelta(seconds=179)
        self.assertEqual(restarted.poll(), (0, 0))
        self.assertEqual(restarted.waiting_reason, "rate_limited")
        self.sentinel.assert_called_once()
        self.now += timedelta(seconds=1)
        self.assertEqual(restarted.poll(), (0, 0))
        self.assertEqual(self.sentinel.call_count, 2)

    def test_sentinel_stops_if_source_disappears_during_cursor_read(self):
        def remove_source(collection, key):
            if key == "sentinel":
                TronFreezeSettings.objects.filter(pk=1).delete()
            return None

        with patch.object(self.store, "get", side_effect=remove_source):
            self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.stream.waiting_reason, "no_sources")
        self.sentinel.assert_not_called()

    def test_sentinel_checks_persisted_wait_after_reading_a_stale_configuration(self):
        get = self.store.get
        concurrent = False

        def read_cursor(collection, key):
            nonlocal concurrent
            if key == "sentinel" and not concurrent:
                concurrent = True
                with (
                    patch.object(self.store, "_commit", side_effect=TronRedisUnavailable()),
                    self.assertLogs("botcore.tron.freeze_retry"),
                    self.assertRaises(SentinelUnavailable),
                ):
                    FreezeSource(SENTINEL_WARNING).poll()
            return get(collection, key)

        self.sentinel.side_effect = [SentinelUnavailable(180, rate_limited=True), (10, [])]
        with patch.object(self.store, "get", side_effect=read_cursor):
            self.assertEqual(self.stream.poll(), (0, 0))
        self.sentinel.assert_called_once()
        self.assertEqual(self.stream.waiting_reason, "rate_limited")

    def test_sentinel_rechecks_pending_wait_after_current_configuration_read(self):
        # 另一个采集者可以在当前配置读完后、限流检查前写入 SQL 暂存期限。
        # 返回旧配置快照时，限流检查仍必须 fail-closed，不能再次访问 Telegram。
        real_config = freeze_sources._config
        calls = 0

        def read_config():
            nonlocal calls
            calls += 1
            if calls == 1:
                return self.config
            if calls == 2:
                with (
                    patch.object(freeze_sources, "_config", side_effect=real_config),
                    patch.object(self.store, "_commit", side_effect=TronRedisUnavailable()),
                    self.assertLogs("botcore.tron.freeze_retry"),
                    self.assertRaises(SentinelUnavailable),
                ):
                    FreezeSource(SENTINEL_WARNING).poll()
                # 故意返回旧快照，复现当前采集者的读取窗口。
                return self.config
            return real_config()

        self.sentinel.side_effect = [SentinelUnavailable(180, rate_limited=True), (10, [])]
        with (
            patch.object(freeze_sources, "_config", side_effect=read_config),
            patch.object(self.store, "_commit", side_effect=TronRedisUnavailable()),
            self.assertRaises(TronRedisUnavailable),
        ):
            self.stream.poll()
        self.sentinel.assert_called_once()

    def test_sentinel_stays_closed_if_settings_row_is_removed_before_retry_check(self):
        self.config.delete()
        self.assertTrue(sentinel_retry_active(self.store, self.config, self.now))

    def test_sentinel_does_not_read_other_accounts_damaged_retry_during_recovery(self):
        other_key = "sentinel_retry:302"
        other_deadline = (self.now + timedelta(seconds=180)).isoformat()
        settings = TronFreezeSettings.objects.filter(pk=1)
        settings.update(sentinel_retry_pending=json.dumps({other_key: other_deadline}))
        self.store.atomic(lambda txn: txn.put("freeze_source_cursor", other_key, {}))
        self.sentinel.return_value = (10, [])
        self.assertEqual(self.stream.poll(), (0, 0))
        self.sentinel.assert_called_once()
        self.assertEqual(json.loads(settings.get().sentinel_retry_pending), {other_key: other_deadline})
        self.now += timedelta(seconds=180)
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertIsNone(settings.get().sentinel_retry_pending)

    def test_sentinel_retry_preserves_longer_deadlines_during_replay_and_concurrent_cleanup(self):
        key = "sentinel_retry:301"
        later = (self.now + timedelta(seconds=240)).isoformat()
        settings = TronFreezeSettings.objects.filter(pk=1)
        settings.update(sentinel_retry_pending=json.dumps({key: later}))
        atomic = self.store.atomic

        def concurrent(callback):
            result = atomic(callback)
            settings.update(sentinel_retry_pending=json.dumps({key: (self.now + timedelta(seconds=300)).isoformat()}))
            return result

        with patch.object(self.store, "atomic", side_effect=concurrent):
            remember_sentinel_retry(self.store, self.config, self.now, 15)
        self.assertEqual(self.store.get("freeze_source_cursor", key), {"retry_at": later})
        self.now += timedelta(seconds=241)
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertEqual(self.stream.waiting_reason, "rate_limited")
        remember_sentinel_retry(self.store, self.config, self.now, 15)
        self.assertEqual(self.store.get("freeze_source_cursor", key), {
            "retry_at": (self.now + timedelta(seconds=59)).isoformat(),
        })
        self.sentinel.assert_not_called()

    def test_sentinel_retry_double_storage_failure_preserves_floodwait_and_logs_fixed_diagnostic(self):
        failure = SentinelUnavailable(180, rate_limited=True)
        self.sentinel.side_effect = failure
        with (
            patch("botcore.tron.freeze_retry._stage_retry", side_effect=DatabaseError("sensitive-db")),
            patch.object(self.store, "_commit", side_effect=TronRedisUnavailable("sensitive-redis")),
            self.assertRaises(SentinelUnavailable) as caught,
            self.assertLogs("botcore.tron.freeze_retry", level="ERROR") as log,
        ):
            self.stream.poll()
        self.assertIs(caught.exception, failure)
        self.assertIn("tron.sentinel_retry_lost", str(log.output))
        self.assertNotIn("sensitive", str(log.output))

    def test_sentinel_retry_sql_error_keeps_redis_protection_and_rejects_invalid_pending_records(self):
        self.sentinel.side_effect = SentinelUnavailable(180, rate_limited=True)
        with (
            patch("botcore.tron.freeze_retry._stage_retry", side_effect=DatabaseError),
            self.assertRaises(SentinelUnavailable),
        ):
            self.stream.poll()
        self.assertEqual(FreezeSource(SENTINEL_WARNING).poll(), (0, 0))
        self.now += timedelta(seconds=181)
        for invalid in ('[]', '{}', '{"sentinel_retry:301":null}', '{"other":"2026-12-22T08:00:00+00:00"}'):
            with self.subTest(invalid=invalid), self.assertRaises(DatabaseError):
                TronFreezeSettings.objects.filter(pk=1).update(sentinel_retry_pending=invalid)
                self.stream.poll()
        self.sentinel.assert_called_once()

    @override_settings(TRON_REDIS_URL="redis://fake.test/0")
    def test_expired_sentinel_retry_is_cleared_before_poll(self):
        retry_key = "sentinel_retry:301"
        self.store.atomic(lambda txn: txn.put(
            "freeze_source_cursor", retry_key, {"retry_at": (self.now - timedelta(seconds=1)).isoformat()},
        ))
        self.sentinel.return_value = (10, [])
        self.assertEqual(self.stream.poll(), (0, 0))
        self.assertIsNone(self.store.get("freeze_source_cursor", retry_key))
        self.sentinel.assert_called_once()

    def test_pending_changed_during_request_discards_old_signals(self):
        tx = pending()
        operator = get_user_model().objects.create_superuser("freeze-replace")

        def changed(*args, **kwargs):
            save_option("pending", 0, {"clear": True}, operator_id=operator.pk)
            return True

        self.pending.side_effect = [GENESIS, {"txId": [tx["txID"]]}, tx]
        with patch("botcore.tron.freeze_pending.PendingProvider._is_wallet_owner", side_effect=changed):
            self.assertEqual(self.pool.poll(), (0, 0))
        self.assertFalse(pending_url())
        self.assertFalse(self.store.records("alerts"))
        self.balance.get_freeze_balances.assert_not_called()

    def test_once_runs_other_lane_on_failure_and_redacts(self):
        self.pending.side_effect = TimeoutError("secret-key")
        self.sentinel.return_value = (10, [])
        log = StringIO()
        with self.assertRaises(CommandError):
            call_command("monitor_freeze_sources", "--once", stdout=log, stderr=log)
        self.assertNotIn("secret-key", log.getvalue())
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel")["message_id"], 10)

    @patch.dict(os.environ, TRON_PENDING_API_URL="")
    def test_once_reports_reenabled_sentinel_empty_page_as_incomplete(self):
        # 命令按节点配置选择来源，工作进程再核对启用状态。两处均排除交易池。
        TronFreezeSettings.objects.filter(pk=self.config.pk).update(pending_enabled=False, pending_since=None)
        sources = availability()
        self.assertFalse(sources["pending_available"])
        self.assertTrue(sources["sentinel_available"])
        self.sentinel.return_value = (10, [])
        initial = StringIO()
        call_command("monitor_freeze_sources", "--once", stdout=initial, stderr=initial)
        self.assertIn("冻结线索检查完成", initial.getvalue())
        self.sentinel.assert_called_once_with(self.reader, None, self.config.sentinel_since)
        previous = self.store.get("freeze_source_cursor", "sentinel")
        self.assertEqual(previous["message_id"], 10)
        self.sentinel.reset_mock()

        def pause_and_resume(*args):
            ModuleSwitch.objects.create(pk="accounts", enabled=False, version=1)
            ModuleSwitch.objects.filter(pk="accounts").update(enabled=True, version=2)
            return 10, []

        self.sentinel.side_effect = pause_and_resume
        log = StringIO()
        with self.assertRaisesMessage(CommandError, "部分冻结预警来源核验失败"):
            call_command("monitor_freeze_sources", "--once", stdout=log, stderr=log)

        self.pending.assert_not_called()
        self.sentinel.assert_called_once_with(self.reader, 10, self.config.sentinel_since)
        self.assertEqual(log.getvalue().count("尚未完成本轮核验"), 1)
        self.assertNotIn("冻结预警来源读取失败", log.getvalue())
        self.assertNotIn("冻结线索检查完成", log.getvalue())
        self.assertEqual(self.store.get("freeze_source_cursor", "sentinel"), previous)

    @override_settings(TRON_REDIS_URL="redis://fake.test/0")
    def test_once_reports_persisted_sentinel_rate_limit_as_incomplete_without_polling(self):
        self.pending.side_effect = [GENESIS, {"txId": []}]
        retry_key = "sentinel_retry:301"
        retry = {"retry_at": (self.now + timedelta(seconds=180)).isoformat()}
        self.store.atomic(lambda txn: txn.put("freeze_source_cursor", retry_key, retry))
        log = StringIO()

        with self.assertRaisesMessage(CommandError, "部分冻结预警来源核验失败"):
            call_command("monitor_freeze_sources", "--once", stdout=log, stderr=log)

        self.assertEqual(self.pending.call_count, 2)
        self.sentinel.assert_not_called()
        self.assertIsNone(self.store.get("freeze_source_cursor", "sentinel"))
        self.assertEqual(self.store.get("freeze_source_cursor", retry_key), retry)
        self.assertIn("尚未完成本轮核验", log.getvalue())

    @override_settings(TRON_REDIS_URL="redis://fake.test/0")
    def test_malformed_sentinel_retry_record_fails_as_redis_unavailable(self):
        retry_key = "sentinel_retry:301"
        self.store.atomic(lambda txn: txn.put("freeze_source_cursor", retry_key, []))

        with self.assertRaisesMessage(TronRedisUnavailable, "TRONSentinel 限流记录无效"):
            self.stream.poll()

        self.sentinel.assert_not_called()

    def test_continuous_sources_are_independent_and_respect_floodwait(self):
        gate = threading.Barrier(2)
        calls = set()

        def poll(lane):
            calls.add(lane.kind)
            gate.wait(timeout=3)
            if lane.kind == SENTINEL_WARNING:
                raise SentinelUnavailable(45)
            return 0, 0

        stop = threading.Event()
        delays = []

        def stop_after_pass(timeout):
            delays.append(timeout)
            stop.set()
            return True

        real_threading = Mock(Event=Mock(return_value=stop), Lock=threading.Lock)
        with (
            patch("botcore.local_process_lock.fcntl", None),
            patch.object(FreezeSource, "poll", poll),
            patch("botcore.management.commands.monitor_freeze_sources.threading", real_threading),
            # 子线程的 MySQL 连接不受 TestCase 主事务回滚保护，直接核对心跳调用。
            patch("botcore.management.commands.monitor_freeze_sources.pulse") as pulse,
            patch.object(stop, "wait", stop_after_pass),
        ):
            log = StringIO()
            call_command("monitor_freeze_sources", stdout=log, stderr=log)
        self.assertEqual(calls, {PENDING, SENTINEL_WARNING})
        self.assertCountEqual(delays, [1, 2])
        self.assertIn("45", log.getvalue())
        for worker in ("freeze_pending", "freeze_sentinel", "monitor_freeze_sources"):
            pulse.assert_any_call(worker, state="stopped")

    def test_exact_fifteen_second_flood_wait_keeps_rate_limited_reason(self):
        self.assertEqual(_failure_reason(SentinelUnavailable(15, rate_limited=True)), "rate_limited")

    def test_explicit_non_rate_limited_error_does_not_use_retry_after_heuristic(self):
        self.assertEqual(_failure_reason(SentinelUnavailable(60, rate_limited=False)), "upstream_error")

    def test_fixed_usdt_contract_and_wrong_account(self):
        provider = TronGridProvider("https://node.example.test", "offline", self.address.address)
        row = {"address": TARGET, "balance": 0, "trc20": [{DEFAULT_USDT_CONTRACT: "1"}, {self.address.address: "2"}]}
        with patch.object(provider, "_get", return_value={"data": [row]}):
            self.assertEqual(provider.get_freeze_balances(self.address.address, deadline=1), {"TRX": 0, "USDT": 1})
            self.assertEqual(provider.get_freeze_balances(DEFAULT_USDT_CONTRACT, deadline=1), {})
