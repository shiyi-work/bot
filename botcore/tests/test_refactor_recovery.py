"""P7 隔离演练。仅复制合成测试库和内存仓储，不提供线上停写或备份工具。"""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest import skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4

from django.conf import settings
from django.db import connection, connections
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from botcore.commerce.chain_receipts import queue_recharge_check, recharge_check_claim_is_active
from botcore.commerce.models import ShopAccount, ShopLedgerEntry
from botcore.commerce.recharge_checks import process_recharge_checks
from botcore.commerce.recharge_notifications import ShopRechargeNotification
from botcore.commerce.recharges import ShopRechargeRequest
from botcore.management.commands.supervise_network_workers import worker_commands
from botcore.models import (
    ModuleSwitch, NetworkSwitch, TelegramBot, TelegramUser, TronAddress, TronAlert, TronBlockCursor,
    TronNotification, TronSubscription, TronTransferEvent,
)
from botcore.modules import module_states, set_module
from botcore.network_health import generation
from botcore.tests.test_tron_notification_events import RECIPIENT_HEX, SENDER_HEX, native_transfer
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.index_repair import repair_tron_indexes
from botcore.tron.redis_import import import_legacy_tron_records
from botcore.tron.redis_store import TronRedisUnavailable
from botcore.tron.scan_cursor import load_scan_cursor
from config.runtime_connections import RuntimeConnections


def _seed_switches():
    ModuleSwitch.objects.bulk_create([
        ModuleSwitch(key=key, enabled=False, version=7)
        for key in ("telegram", "directory", "buttons", "settings", "logs", "releases")
    ])
    ModuleSwitch.objects.create(key="welcome", enabled=True, version=3)
    NetworkSwitch.objects.create(key="telegram", enabled=True, version=5)


class LegacySwitchPreviewTests(TestCase):
    def test_preview_preserves_legacy_rows_and_only_explicit_versioned_reopen_resumes_polling(self):
        _seed_switches()
        bot = TelegramBot.objects.create(name="兼容演练", enabled=True)
        before = ModuleSwitch.objects.in_bulk()
        with CaptureQueriesContext(connection) as queries:
            first = module_states()
            self.assertEqual(module_states(), first)
            self.assertNotIn("run_bot", worker_commands(local_launcher=True, with_bot=True))
        self.assertTrue(all(query["sql"].lstrip().upper().startswith("SELECT") for query in queries))
        rows = {row["key"]: row for row in first}
        for key in ("directory", "buttons", "settings", "logs", "releases"):
            self.assertEqual(rows[key]["state"], "core")
            self.assertIs(rows[key]["legacy_enabled"], False)
            self.assertEqual(rows[key]["version"], before[key].version)
        self.assertFalse(rows["telegram"]["effective"])
        self.assertTrue(rows["welcome"]["enabled"])
        self.assertFalse(rows["welcome"]["effective"])
        self.assertEqual(rows["welcome"]["blocking_reason"]["requires"], ["telegram"])
        self.assertFalse(set_module("telegram", enabled=True, version=6))
        self.assertNotIn("run_bot", worker_commands())
        self.assertTrue(set_module("telegram", enabled=True, version=7))
        self.assertFalse(set_module("telegram", enabled=True, version=7))
        self.assertIn("run_bot", worker_commands())
        current = {row["key"]: row for row in module_states()}
        self.assertEqual(current["telegram"]["version"], 8)
        self.assertEqual(current["welcome"]["version"], 3)
        self.assertTrue(current["welcome"]["effective"])
        # 新版不再按历史许可调度，回退时仍需保留旧值及版本。
        self.assertEqual(NetworkSwitch.objects.values_list("enabled", "version").get(pk="telegram"), (True, 5))
        self.assertTrue(TelegramBot.objects.get(pk=bot.pk).enabled)


@dataclass(frozen=True)
class _Pair:
    point: str
    sql: bytes
    redis: bytes


def _point(sql: bytes, redis: bytes) -> str:
    # 此演练只允许原配置原前缀恢复。配置状态仅取版本标识，不落盘连接参数。
    status = settings.RUNTIME_CONNECTIONS.status(include_options=True)
    scope = json.dumps([settings.TRON_REDIS_PREFIX, status["revision"], status["lifecycle"]], sort_keys=True)
    return sha256(sha256(sql).digest() + sha256(redis).digest() + scope.encode()).hexdigest()


def _snapshot(store: MemoryTronStore) -> _Pair:
    # 单线程用例已停写，两个镜像对应同一个校验值，不能凭近似时间拼接。
    sql = connection.connection.serialize()
    redis = store.atomic(lambda txn: json.dumps([txn.rows, txn.sequences], sort_keys=True).encode())
    return _Pair(_point(sql, redis), sql, redis)


@contextmanager
def _restore_copy(pair: _Pair):
    if pair.point != _point(pair.sql, pair.redis):
        raise ValueError("备份点不匹配")
    # 仅当前测试线程使用新连接，原库和原仓储保留备份点之后的控制面写入。
    original = connections["default"]
    restored = original.copy()
    restored.settings_dict["NAME"] = ":memory:"
    restored.ensure_connection()
    try:
        restored.connection.deserialize(pair.sql)
        restored.check_constraints()
        store = MemoryTronStore(initialized=False)
        rows, sequences = json.loads(pair.redis)

        def import_records(txn):
            for collection, records in rows.items():
                for key, record in records.items():
                    txn.put(collection, key, record)
            for collection, last_id in sequences.items():
                txn.reserve_id(collection, last_id)

        store.atomic(import_records)
        connections["default"] = restored
        if not store.get("meta", "initialized") or not store.get("cursor", "mainnet"):
            raise ValueError("恢复副本缺少初始化状态或既有游标")
        issues = []
        changes = repair_tron_indexes(store, apply=False, report=issues.append)
        if issues or changes:
            raise ValueError("恢复副本索引核对失败")
        yield store
    finally:
        connections["default"] = original
        restored.connection.close()


@skipUnless(
    connection.vendor == "sqlite" and hasattr(sqlite3.Connection, "serialize"), "需要 SQLite 内存镜像支持",
)
@override_settings(
    RUNTIME_CONNECTIONS=RuntimeConnections(None, tron_redis_env="redis://memory.example.test/1"),
    TRON_REDIS_PREFIX="rehearsal",
)
class PairedRecoveryTests(TransactionTestCase):
    now = datetime(2026, 12, 22, 12, tzinfo=UTC)
    tx_id = "ab" * 32
    amount = 1_000_100

    def setUp(self):
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=self.now))
        _seed_switches()
        bot = TelegramBot.objects.create(name="恢复演练", telegram_id=101, enabled=True)
        self.bot_id = bot.pk
        user = TelegramUser.objects.create(telegram_id=202)
        account = ShopAccount.objects.create(bot=bot, telegram_bot_id=bot.telegram_id, user=user)
        self.address = TronAddress.objects.create(address=hex_to_address(RECIPIENT_HEX))
        self.order = ShopRechargeRequest.objects.create(
            account=account, receiving_address=self.address.address, currency="TRX", requested_amount_sun=1_000_000,
            expected_amount_sun=self.amount, expires_at=self.now + timedelta(minutes=30),
        )
        subscription = TronSubscription.objects.create(
            bot=bot, telegram_bot_id=bot.telegram_id, user=user, address=self.address,
        )
        TronBlockCursor.objects.create(last_scanned_block=100, next_block=101)
        self.event = TronTransferEvent.objects.create(
            block_number=100, block_timestamp=self.now, tx_id=self.tx_id.upper(), currency="TRX",
            from_address=hex_to_address(SENDER_HEX), to_address=self.address.address, amount_sun=self.amount,
        )
        self.alert = TronAlert.objects.create(
            address=self.address, alert_type=TronAlert.Type.PERMISSION_CHANGED, tx_id="cd" * 32, block_number=100,
        )
        self.notice = TronNotification.objects.create(
            subscription=subscription, kind=TronNotification.Kind.TRANSFER, source_id=self.event.pk,
            observed_at=self.now, text="隔离通知", next_attempt_at=self.now,
            lease_id=uuid4(), lease_until=self.now + timedelta(minutes=1),
        )
        self.store = MemoryTronStore(initialized=False)
        import_legacy_tron_records(self.store)
        self.store.atomic(lambda txn: queue_recharge_check(txn, self.event.pk, self.now.isoformat()))

    def advance_source(self):
        self.assertTrue(set_module("telegram", enabled=True, version=7))
        TelegramBot.objects.filter(pk=self.bot_id).update(enabled=False)
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {"last_scanned_block": 110, "next_block": 111}))

    def test_restore_preserves_disabled_intent_leases_history_and_indexes_without_rewinding_source(self):
        states = module_states()
        revision = generation("run_bot")
        migrations = set(MigrationRecorder(connection).applied_migrations())
        pair = _snapshot(self.store)
        self.advance_source()
        # 源库只改变旧值，保留版本号，确保断言读取的是备份时点的副本。
        self.assertEqual(NetworkSwitch.objects.filter(pk="telegram").update(enabled=False), 1)
        with _restore_copy(pair) as store:
            self.assertEqual(module_states(), states)
            self.assertEqual(set(MigrationRecorder(connection).applied_migrations()), migrations)
            self.assertEqual(NetworkSwitch.objects.values_list("enabled", "version").get(pk="telegram"), (True, 5))
            self.assertEqual(generation("run_bot"), revision)
            self.assertNotIn("run_bot", worker_commands())
            self.assertTrue(TelegramBot.objects.get(pk=self.bot_id).enabled)
            restored_order = ShopRechargeRequest.objects.get(pk=self.order.pk)
            self.assertEqual(restored_order.status, ShopRechargeRequest.Status.PENDING)
            self.assertEqual(load_scan_cursor(store, 999)["next_block"], 101)
            self.assertEqual(store.get("meta", "initialized")["version"], 1)
            self.assertEqual(store.get("events_by_tx", self.tx_id)["event_ids"], [self.event.pk])
            self.assertEqual(store.get("alerts", self.alert.pk)["address"], self.address.pk)
            notice = store.get("notifications", self.notice.pk)
            self.assertEqual(notice["status"], TronNotification.Status.PENDING)
            self.assertEqual(notice["lease_id"], str(self.notice.lease_id))
            key = f"{self.notice.subscription_id}:transfer:{self.event.pk}"
            self.assertEqual(store.get("notification_index", key)["id"], self.notice.pk)
            self.assertEqual(store.due_notifications(self.now, 10), [])
            self.assertEqual(store.due_notifications(self.notice.lease_until, 10), [self.notice.pk])
            self.assertIsNone(import_legacy_tron_records(store))
            self.assertEqual(_snapshot(store).redis, pair.redis)
            self.assertEqual(store.atomic(lambda txn: txn.next_id("events")), self.event.pk + 1)
        self.assertEqual(NetworkSwitch.objects.values_list("enabled", "version").get(pk="telegram"), (False, 5))
        self.assertFalse(TelegramBot.objects.get(pk=self.bot_id).enabled)
        self.assertNotEqual(generation("run_bot"), revision)
        self.assertEqual(load_scan_cursor(self.store, 999)["next_block"], 111)
        self.assertIsNone(import_legacy_tron_records(self.store))
        self.assertEqual(load_scan_cursor(self.store, 999)["next_block"], 111)

    def test_mixed_and_damaged_backups_fail_before_opening_a_restore_target(self):
        before = _snapshot(self.store)
        self.advance_source()
        after = _snapshot(self.store)
        self.assertNotEqual(before.point, after.point)
        cases = {
            "sql": (replace(before, sql=after.sql), {}),
            "redis": (replace(before, redis=after.redis), {}),
            "truncated": (replace(before, redis=before.redis[:-1]), {}),
            "prefix": (before, {"TRON_REDIS_PREFIX": "unrelated"}),
            "revision": (before, {
                "RUNTIME_CONNECTIONS": RuntimeConnections(None, tron_redis_env="redis://memory.example.test/2"),
            }),
        }
        for name, (invalid, overrides) in cases.items():
            with self.subTest(case=name), patch.object(connections["default"], "copy") as open_target:
                with (
                    override_settings(**overrides),
                    self.assertRaisesMessage(ValueError, "备份点不匹配"),
                    _restore_copy(invalid),
                ):
                    self.fail("不应接受混配或损坏的备份")
                open_target.assert_not_called()
                self.assertEqual(_snapshot(self.store), after)

    def test_matching_point_with_broken_index_is_refused_without_repair_or_source_changes(self):
        good = _snapshot(self.store)
        key = f"{self.tx_id}:0"
        self.store.atomic(lambda txn: txn.put("event_index", key, {"id": self.event.pk + 1}))
        damaged = _snapshot(self.store)
        with self.assertRaisesMessage(ValueError, "恢复副本索引核对失败"), _restore_copy(damaged):
            self.fail("不能把完整保存的错误索引当成恢复成功")
        self.assertEqual(_snapshot(self.store), damaged)
        with _restore_copy(good) as store:
            self.assertEqual(store.get("event_index", key)["id"], self.event.pk)
        self.assertEqual(_snapshot(self.store), damaged)

    def test_reimport_does_not_reset_lost_redis_cursor_from_legacy_sql(self):
        self.store.atomic(lambda txn: txn.delete("cursor", "mainnet"))
        damaged = _snapshot(self.store)
        with self.assertRaises(TronRedisUnavailable):
            import_legacy_tron_records(self.store)
        with self.assertRaisesMessage(ValueError, "既有游标"), _restore_copy(damaged):
            self.fail("不能使用缺失游标的恢复副本")
        self.assertEqual(_snapshot(self.store), damaged)
        self.assertEqual(TronBlockCursor.objects.get(network="mainnet").next_block, 101)

    def test_crash_after_sql_credit_before_redis_ack_replays_once_after_claim_expires(self):
        provider = Mock()
        provider.get_confirmed_transaction.return_value = {**native_transfer(amount=self.amount), "txID": self.tx_id}
        provider.get_confirmed_transaction_receipt.return_value = {
            "id": self.tx_id, "blockNumber": 100, "blockTimeStamp": int(self.now.timestamp() * 1000), "receipt": {},
        }
        # 模拟事务已返回、进程在确认 Redis 任务之前退出，领取仍在途。
        with (
            patch("botcore.commerce.recharge_checks.finish_recharge_check", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            process_recharge_checks(provider, self.store)
        self.assertTrue(connection.get_autocommit())
        check, = self.store.records("recharge_checks")
        pair = _snapshot(self.store)
        with _restore_copy(pair) as store:
            order = ShopRechargeRequest.objects.get(pk=self.order.pk)
            self.assertEqual(order.status, ShopRechargeRequest.Status.CREDITED)
            self.assertEqual((order.tx_id, order.redis_event_index), (self.tx_id, 0))
            self.assertEqual(store.get("event_index", f"{order.tx_id}:0")["id"], check["event_id"])
            self.assertTrue(recharge_check_claim_is_active(store, check["id"], check["check_path_token"]))
            provider.reset_mock()
            self.assertEqual(process_recharge_checks(provider, store)["skipped"], 1)
            provider.get_confirmed_transaction_receipt.assert_not_called()
            self.clock.return_value = self.now + timedelta(seconds=31)
            self.assertEqual(process_recharge_checks(provider, store)["skipped"], 1)
            provider.get_confirmed_transaction_receipt.assert_called_once()
            self.assertEqual(store.count("recharge_checks"), 0)
            self.assertEqual(store.get("recharge_by_transfer", f"{self.tx_id}:0")["id"], check["id"])
            self.assertEqual(ShopAccount.objects.get().trx_balance_sun, self.amount)
            self.assertEqual(ShopLedgerEntry.objects.count(), 1)
            self.assertEqual(ShopRechargeNotification.objects.get().recharge_id, order.pk)
        self.assertEqual(self.store.count("recharge_checks"), 1)
