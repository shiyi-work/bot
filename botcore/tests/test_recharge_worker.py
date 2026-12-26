"""验证固化补扫的调度、故障隔离和常驻进程退出。"""

from datetime import timedelta
from io import StringIO
from threading import Event, current_thread
from unittest.mock import Mock, call, patch

from django.core.management import CommandError, call_command
from django.db import DatabaseError, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from botcore.commerce.auto_recharge import create_recharge_order
from botcore.commerce.chain_receipts import (
    has_recharge_sweep_failure,
    mark_recharge_sweep_failure,
    set_recharge_check_error,
)
from botcore.commerce.models import ShopAccount
from botcore.commerce.recharges import RechargeError, ShopReceivingAddress, ShopRechargeRequest
from botcore.commerce.services import ShopOwner
from botcore.management.commands.scan_tron_blocks import Command
from botcore.management.recharge_worker import RechargeWorker
from botcore.models import (
    BotSettings, NetworkHeartbeat, NetworkSwitch, ShopLedgerEntry, ShopRechargeNotification, TelegramBot, TelegramUser,
)
from botcore.network_health import generation, pulse, recharge_ready
from botcore.tests.test_auto_recharge import RechargeFixture, TX_ID
from botcore.tests.test_tron_notification_events import native_transfer
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.providers import TronRateLimited
from botcore.tron.redis_store import TronRedisUnavailable
from botcore.tron.scan_cursor import load_scan_cursor

WORKER = "botcore.management.recharge_worker"
COMMAND = "botcore.management.commands.scan_tron_blocks"


@patch.dict("os.environ", ENABLE_TRON_NETWORK="1")
class WorkerLifecycleTests(TestCase):
    def test_standalone_scanner_keeps_worker_on_retry_and_replaces_it_on_config_change(self):
        first, second = Mock(), Mock()
        store = MemoryTronStore()
        with (
            patch(f"{COMMAND}.configure_tron_provider", side_effect=[(first, None), (first, None), (second, None)]),
            patch(f"{COMMAND}.get_tron_store", return_value=store),
            patch(f"{COMMAND}.scan_blocks", side_effect=[OSError(), OSError(), KeyboardInterrupt]),
            patch(f"{COMMAND}.Command._event"),
            patch(f"{COMMAND}.refresh_monitored_addresses"),
            patch(f"{COMMAND}.time.sleep") as sleep,
            patch(f"{COMMAND}.RechargeWorker") as worker,
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(sleep.call_args_list, [call(15), call(15)])
        revision = generation("scan_tron_blocks")
        self.assertEqual(worker.return_value.method_calls, [
            call.start(first, store, revision=revision), call.start(second, store, revision=revision), call.close(),
        ])

    def test_sweep_error_does_not_prevent_ready_payment_or_expose_node_error(self):
        event = Mock()
        worker = RechargeWorker(event)
        with (
            patch(f"{WORKER}.sweep_recharge_blocks", side_effect=TimeoutError("synthetic")),
            patch(f"{WORKER}.process_recharge_checks", return_value={"credited": 1, "failed": 0}) as checks,
            patch(f"{WORKER}.expire_recharge_orders") as expire,
        ):
            self.assertFalse(worker.tick(Mock(), Mock()))
            self.assertFalse(worker.tick(Mock(), Mock()))
            with self.assertRaisesRegex(CommandError, "补扫失败"):
                worker.tick(Mock(), Mock(), once=True)
            self.assertEqual(checks.call_count, 3)
            expire.assert_called_once()
        self.assertEqual(sum(c.args[0] == "WARNING" for c in event.call_args_list), 1)
        self.assertNotIn("synthetic", str(event.call_args_list))

    def test_shutdown_interrupts_wait_and_closes_thread_connections(self):
        active = Event()
        worker = RechargeWorker(Mock())
        revision = generation("recharge")
        with (
            patch(f"{WORKER}.close_old_connections"),
            patch(f"{WORKER}.connections") as database,
            # 子线程的独立连接不受主事务回滚保护，直接核对停止心跳和启动版本。
            patch(f"{WORKER}.pulse") as heartbeat,
            patch.object(worker, "tick", side_effect=lambda *_: active.set()),
        ):
            worker.start(Mock(), Mock(), revision=revision)
            thread = worker.thread
            try:
                self.assertTrue(active.wait(timeout=3))
            finally:
                worker.close()
            self.assertFalse(thread.is_alive())
            heartbeat.assert_called_once_with("recharge", state="stopped", generation=revision)
            database.close_all.assert_called_once()

    def _recharge_worker_case(self, *, check_path_error=False, attempts=0, next_attempt_at=None):
        NetworkSwitch.objects.create(pk="tron", enabled=True)
        bot = TelegramBot.objects.create(name="充值测试", telegram_id=87654321, enabled=True)
        ShopReceivingAddress.objects.create(
            bot=bot,
            telegram_bot_id=bot.telegram_id,
            address=hex_to_address("41" + "11" * 20),
        )
        worker = RechargeWorker(Mock())
        worker.revision = generation("recharge")
        store = MemoryTronStore()
        event = {
            "id": 9,
            "tx_id": "ab" * 32,
            "event_index": 0,
            "block_number": 100,
            "block_timestamp": timezone.now().isoformat(),
            "currency": "TRX",
            "contract_address": "",
            "from_address": hex_to_address("41" + "22" * 20),
            "to_address": hex_to_address("41" + "11" * 20),
            "amount_sun": 1_000_000,
        }
        if next_attempt_at is None:
            next_attempt_at = timezone.now().isoformat()
        store.atomic(lambda txn: txn.put(
            "events", 9, event,
        ))
        store.atomic(lambda txn: txn.put("recharge_checks", 1, {
            "id": 1,
            "event_id": 9,
            "attempts": attempts,
            "check_path_error": check_path_error,
            "next_attempt_at": next_attempt_at,
        }))
        provider = Mock()
        provider.get_solid_block.return_value = {
            "block_header": {"raw_data": {
                "number": 100,
                "timestamp": int(timezone.now().timestamp() * 1000),
            }},
        }
        return worker, store, provider

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_ordinary_unconfirmed_check_does_not_block_recharge_readiness(self):
        BotSettings.objects.create(tron_api_key="synthetic")
        worker, store, provider = self._recharge_worker_case()

        observed = {}

        def lookup(*args, **kwargs):
            # 在节点调用仍未返回时检查完整开单闸门，覆盖 inflight 与
            # 网络许可、模块状态、工作心跳的组合，而不是只检查 Redis 索引。
            observed["inflight"] = store.get("recharge_checks", 1).get("check_path_inflight")
            observed["ready_during_lookup"] = recharge_ready()
            return None

        with (
            patch("botcore.tron.redis_store.get_tron_store", return_value=store),
            patch(f"{WORKER}.sweep_recharge_blocks", return_value=0),
            patch(f"botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=lookup),
            patch(f"{WORKER}.expire_recharge_orders"),
        ):
            pulse("scan_tron_blocks")
            pulse("recharge")
            self.assertTrue(recharge_ready())
            worker.tick(provider, store)
        self.assertTrue(observed["inflight"])
        self.assertTrue(observed["ready_during_lookup"])
        record = store.get("recharge_checks", 1)
        self.assertFalse(record["check_path_error"])
        self.assertEqual(record["pending_attempts"], 1)
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "running")

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_receipt_failure_blocks_new_orders_before_the_next_check_in_the_same_batch(self):
        BotSettings.objects.create(tron_api_key="synthetic")
        worker, store, provider = self._recharge_worker_case()
        address = ShopReceivingAddress.objects.get()
        user = TelegramUser.objects.create(telegram_id=201)
        owner = ShopOwner(address.bot_id, address.telegram_bot_id, user.telegram_id)
        with patch("botcore.tron.redis_store.get_tron_store", return_value=store):
            pulse("scan_tron_blocks")
            pulse("recharge")
            self.assertTrue(recharge_ready())
            # 第一笔查询失败，第二笔尚在查询时就必须禁止新单，不能等本轮结束。
            check = store.get("recharge_checks", 1)
            event = store.get("events", 9)
            store.atomic(lambda txn: txn.put("events", 10, {**event, "id": 10, "tx_id": "cd" * 32}))
            store.atomic(lambda txn: txn.put("recharge_checks", 2, {**check, "id": 2, "event_id": 10}))
            observed = {}

            def lookup(tx_id, *, deadline):
                if tx_id == event["tx_id"]:
                    raise OSError("回执查询失败")
                observed["second_lookup"] = True
                observed["error_marked_during_second"] = store.get("recharge_checks", 1)["check_path_error"]
                observed["ready_during_second"] = recharge_ready()
                return {}

            with patch(f"{WORKER}.sweep_recharge_blocks", return_value=0):
                provider.get_confirmed_transaction_receipt.side_effect = lookup
                worker.tick(provider, store)
                self.assertEqual(provider.get_confirmed_transaction_receipt.call_count, 2)
                self.assertTrue(observed["second_lookup"])
                self.assertTrue(observed["error_marked_during_second"])
                self.assertFalse(observed["ready_during_second"])
                self.assertFalse(recharge_ready())
                with self.assertRaisesMessage(RechargeError, "请勿转账"):
                    create_recharge_order(owner, currency="TRX", amount_text="1", expected_address=address.address)
                self.assertFalse(ShopAccount.objects.exists())
                self.assertFalse(ShopRechargeRequest.objects.exists())
                worker.tick(provider, store)
                self.assertFalse(recharge_ready())
                failed = store.get("recharge_checks", 1)
                failed["next_attempt_at"] = check["next_attempt_at"]
                store.atomic(lambda txn: txn.put("recharge_checks", 1, failed))
                provider.get_confirmed_transaction_receipt.side_effect = None
                provider.get_confirmed_transaction_receipt.return_value = {}
                worker.tick(provider, store)
            self.assertTrue(recharge_ready())
            create_recharge_order(owner, currency="TRX", amount_text="1", expected_address=address.address)
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_persistent_check_error_blocks_when_error_heartbeat_write_fails(self):
        BotSettings.objects.create(tron_api_key="synthetic")
        worker, store, provider = self._recharge_worker_case()
        with patch("botcore.tron.redis_store.get_tron_store", return_value=store):
            pulse("scan_tron_blocks")
            pulse("recharge")
            self.assertTrue(recharge_ready())
            with (
                patch(f"{WORKER}.sweep_recharge_blocks", return_value=0),
                patch("botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=OSError("节点离线")),
                patch("botcore.network_health._record", side_effect=DatabaseError("心跳数据库暂不可用")),
            ):
                worker.tick(provider, store)
            self.assertTrue(store.get("recharge_checks", 1)["check_path_error"])
            self.assertFalse(recharge_ready())

    @override_settings(TRON_REDIS_URL="redis://unreachable.example.test/0")
    def test_disabled_tron_rejects_recharge_without_opening_redis(self):
        NetworkSwitch.objects.create(pk="tron", enabled=False, version=1)
        with patch("botcore.tron.redis_store.get_tron_store") as open_store:
            self.assertFalse(recharge_ready())
        open_store.assert_not_called()

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_sweep_failure_blocks_when_error_heartbeat_write_fails_until_backfill_recovers(self):
        BotSettings.objects.create(tron_api_key="synthetic")
        worker, store, provider = self._recharge_worker_case()
        with patch("botcore.tron.redis_store.get_tron_store", return_value=store):
            pulse("scan_tron_blocks")
            pulse("recharge")
            self.assertTrue(recharge_ready())
            with (
                patch(f"{WORKER}.sweep_recharge_blocks", side_effect=TimeoutError("固化节点离线")),
                patch(f"{WORKER}.process_recharge_checks", return_value={"credited": 0, "failed": 0, "skipped": 0}),
                patch(f"{WORKER}.expire_recharge_orders"),
                patch("botcore.network_health._record", side_effect=DatabaseError("心跳数据库暂不可用")),
            ):
                worker.tick(provider, store)
            revision = worker.revision
            self.assertTrue(has_recharge_sweep_failure(store, revision))
            self.assertFalse(recharge_ready())

            with (
                patch(f"{WORKER}.sweep_recharge_blocks", return_value=0),
                patch(f"{WORKER}.process_recharge_checks", return_value={"credited": 0, "failed": 0, "skipped": 0}),
                patch(f"{WORKER}.expire_recharge_orders"),
            ):
                worker.tick(provider, store)
            self.assertFalse(has_recharge_sweep_failure(store, revision))
            self.assertTrue(recharge_ready())

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_successful_sweep_does_not_clear_failure_created_during_that_sweep(self):
        BotSettings.objects.create(tron_api_key="synthetic")
        worker, store, provider = self._recharge_worker_case()
        revision = worker.revision

        def sweep_then_fail(*args, **kwargs):
            mark_recharge_sweep_failure(store, revision, "concurrent_failure")
            return 0

        with (
            patch(f"{WORKER}.sweep_recharge_blocks", side_effect=sweep_then_fail),
            patch(f"{WORKER}.process_recharge_checks", return_value={
                "credited": 0, "failed": 0, "skipped": 0,
            }),
            patch(f"{WORKER}.expire_recharge_orders"),
        ):
            worker.tick(provider, store)

        self.assertTrue(has_recharge_sweep_failure(store, revision))
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")

    def test_sweep_marker_failure_does_not_skip_queued_receipt_checks(self):
        worker, store, provider = self._recharge_worker_case()
        pulse("scan_tron_blocks")
        pulse("recharge")
        with (
            patch(f"{WORKER}.sweep_recharge_blocks", side_effect=TimeoutError("固化节点离线")),
            patch(f"{WORKER}.mark_recharge_sweep_failure", side_effect=TronRedisUnavailable("Redis 暂不可用")),
            patch(f"{WORKER}.process_recharge_checks", return_value={"credited": 1, "failed": 0, "skipped": 0}) as checks,
            patch(f"{WORKER}.expire_recharge_orders"),
        ):
            self.assertFalse(worker.tick(provider, store))
        checks.assert_called_once()
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_lock_rechecks_persistent_error_after_late_failure_and_heartbeat_write_error(self):
        BotSettings.objects.create(tron_api_key="synthetic")
        _, store, _ = self._recharge_worker_case()
        address = ShopReceivingAddress.objects.get()
        user = TelegramUser.objects.create(telegram_id=302)
        owner = ShopOwner(address.bot_id, address.telegram_bot_id, user.telegram_id)
        pulse("scan_tron_blocks")
        pulse("recharge")

        from botcore.network import lock_network as real_lock_network

        def lock_and_record_failure(key):
            self.assertTrue(real_lock_network(key))
            # 回执工作线程可能先持久化错误，再报告对应的心跳失败。
            # 保留旧的 running 心跳，模拟心跳数据库写入失败。
            set_recharge_check_error(store, 1, True)
            with patch("botcore.network_health._record", side_effect=DatabaseError("心跳数据库暂不可用")):
                pulse("recharge", state="error", reason="upstream_error")
            return True

        with (
            patch("botcore.tron.redis_store.get_tron_store", return_value=store),
            patch("botcore.network_health.lock_network", side_effect=lock_and_record_failure) as acquire,
        ):
            with self.assertRaisesMessage(RechargeError, "请勿转账"):
                create_recharge_order(owner, currency="TRX", amount_text="1", expected_address=address.address)
        acquire.assert_called_once_with("tron")
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "running")
        self.assertTrue(store.get("recharge_checks", 1)["check_path_error"])
        self.assertFalse(ShopRechargeRequest.objects.exists())

    def test_sweep_failure_invalidates_heartbeat_before_verifying_already_queued_receipts(self):
        worker, store, provider = self._recharge_worker_case()
        pulse("recharge")

        def lookup(tx_id, *, deadline):
            self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")
            return {}

        provider.get_confirmed_transaction_receipt.side_effect = lookup
        with patch(f"{WORKER}.sweep_recharge_blocks", side_effect=TimeoutError):
            worker.tick(provider, store)
        provider.get_confirmed_transaction_receipt.assert_called_once()
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")

    def test_receipt_rate_limit_survives_end_of_batch_heartbeat(self):
        for sweep_failure in (None, TimeoutError()):
            with self.subTest(sweep_failed=sweep_failure is not None), transaction.atomic():
                worker, store, provider = self._recharge_worker_case()
                with (
                    patch(f"{WORKER}.sweep_recharge_blocks", return_value=0, side_effect=sweep_failure),
                    patch("botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=TronRateLimited(30)),
                ):
                    worker.tick(provider, store)
                heartbeat = NetworkHeartbeat.objects.get(pk="recharge")
                self.assertEqual((heartbeat.state, heartbeat.reason), ("error", "rate_limited"))
                transaction.set_rollback(True)

    def test_failed_receipt_check_stays_unready_during_backoff(self):
        worker, store, provider = self._recharge_worker_case()
        with (
            patch(f"{WORKER}.sweep_recharge_blocks", return_value=0),
            patch(f"{WORKER}.expire_recharge_orders"),
        ):
            # A hard process stop after lookup begins leaves a durable error marker.
            with (
                patch("botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                worker.tick(provider, store)
            failed = store.get("recharge_checks", 1)
            self.assertTrue(failed["check_path_error"])
            # A new worker instance must retain the failure while the task backs off.
            restarted_worker = RechargeWorker(Mock())
            restarted_worker.revision = generation("recharge")
            with patch(
                "botcore.commerce.recharge_checks.verify_confirmed_receipt", side_effect=OSError("receipt offline"),
            ) as verify:
                restarted_worker.tick(provider, store)
                self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")
                restarted_worker.tick(provider, store)
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")
        provider.get_solid_block.assert_not_called()

    def test_successful_unconfirmed_lookup_clears_prior_check_error(self):
        worker, store, provider = self._recharge_worker_case(check_path_error=True, attempts=1)
        with (
            patch(f"{WORKER}.sweep_recharge_blocks", return_value=0),
            patch(f"botcore.commerce.recharge_checks.verify_confirmed_receipt", return_value=None),
            patch(f"{WORKER}.expire_recharge_orders"),
        ):
            worker.tick(provider, store)
        record = store.get("recharge_checks", 1)
        self.assertFalse(record["check_path_error"])
        self.assertEqual(record["pending_attempts"], 1)
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "running")
        provider.get_solid_block.assert_called_once()


@patch.dict("os.environ", ENABLE_TRON_NETWORK="1")
class BackloggedScannerTests(RechargeFixture, TransactionTestCase):
    def test_automatic_credit_while_regular_scanner_is_still_behind(self):
        self._check_credit_with_blocked_scan()

    def test_fast_regular_failures_do_not_cancel_slow_solid_checks(self):
        self._check_credit_with_blocked_scan(failures=3)

    def _check_credit_with_blocked_scan(self, failures=0):
        order = self.create()
        event = self.receipt(order)
        stamp = int(event.block_timestamp.timestamp() * 1000)
        transfer = {**native_transfer(amount=order.expected_amount_sun), "txID": TX_ID}
        provider = Mock()
        store = MemoryTronStore()
        load_scan_cursor(store, 4)
        credited = Event()
        fetching = Event()
        resume = Event()
        timed_out = Event()
        stop = Event()
        workers = set()
        attempts = 0

        def solid_block(height, *, deadline):
            workers.add(current_thread())
            if height is None and failures:
                fetching.set()
                if not resume.wait(timeout=12):
                    timed_out.set()
                    raise TimeoutError
            number = 500 if height is None else height
            return {
                "block_header": {"raw_data": {"number": number, "timestamp": stamp - 3000 * (500 - number)}},
                "transactions": [transfer] if number == 500 else [],
            }

        def observe(level, name, message, **fields):
            if name == "tron.recharge_checked" and fields.get("credited") == 1:
                credited.set()

        def scan(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts <= failures:
                if not fetching.wait(timeout=8):
                    raise KeyboardInterrupt
                raise OSError("普通节点暂时不可用")
            # 扫块器会捕获普通异常并重试，将断言放在命令退出后，保留真实超时原因。
            credited.wait(timeout=15)
            raise KeyboardInterrupt

        def retry(seconds):
            if attempts > failures:
                raise KeyboardInterrupt
            if attempts == failures:
                resume.set()

        class ShortIdleEvent(Event):
            # 只压缩核验线程两轮补扫之间的空闲时间，保留事件同步、停机和实际数据库操作。
            def wait(self, timeout=None):
                return super().wait(0.02 if timeout in (1, 3) else timeout)

        provider.get_solid_block.side_effect = solid_block
        provider.get_confirmed_transaction.return_value = transfer
        provider.get_confirmed_transaction_receipt.return_value = {
            "id": TX_ID, "blockNumber": 500, "blockTimeStamp": stamp, "receipt": {"net_usage": 267},
        }
        with (
            patch(f"{WORKER}.Event", ShortIdleEvent),
            patch(f"{COMMAND}.configure_tron_provider", return_value=(provider, None)),
            patch(f"{COMMAND}.get_tron_store", return_value=store),
            patch(f"{COMMAND}.scan_blocks", side_effect=scan),
            patch(f"{COMMAND}.Command._event", side_effect=observe),
            patch(f"{COMMAND}.refresh_monitored_addresses"),
            patch.object(stop, "wait", side_effect=retry),
            self.assertRaises(KeyboardInterrupt),
        ):
            if failures:
                command = Command(stdout=StringIO(), stderr=StringIO())
                command._run({"once": False, "confirmations": 0, "verbosity": 1}, stop_event=stop)
            else:
                call_command("scan_tron_blocks", stdout=StringIO(), stderr=StringIO())
        if failures:
            self.assertTrue(fetching.is_set(), "普通扫块重试前未开始固化区块查询")
            self.assertTrue(resume.is_set(), "普通扫块未完成预期重试")
            self.assertFalse(timed_out.is_set(), "固化查询未等到普通扫块重试结束")
        self.assertEqual(attempts, failures + 1)
        # 一次付款窗口需要多轮取块，普通节点连续失败不应中断任何一轮。
        self.assertEqual(len(workers), 1)
        self.assertTrue(credited.is_set())
        self.assertEqual(store.get("cursor", "mainnet")["next_block"], 4)
        self.assertEqual(store.get("cursor", "shop_solid")["next_block"], 501)
        self.assertEqual(ShopLedgerEntry.objects.get().amount_sun, order.expected_amount_sun)
        self.assertEqual(ShopRechargeNotification.objects.get().recharge_id, order.pk)
