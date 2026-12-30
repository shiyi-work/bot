import os
from contextlib import contextmanager
from io import StringIO
from unittest.mock import Mock, call, patch

from django.core.management import CommandError, call_command
from django.db import OperationalError, connections
from django.test import TransactionTestCase

from botcore.management.commands import scan_tron_blocks
from botcore.tests.test_tron_notification_events import native_transfer
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.providers import TronBlockProvider, TronRateLimited
from botcore.tron.subscriptions import eligible_addresses


class ScannerConnectionTests(TransactionTestCase):
    def test_continuous_scanner_rejects_network_when_disabled_before_start(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", return_value=False),
            patch.object(scan_tron_blocks, "generation", return_value="revision-1"),
            patch.object(scan_tron_blocks, "configure_tron_provider") as configure,
            self.assertRaisesMessage(CommandError, "模块已关闭"),
        ):
            command._run({
                "once": False, "confirmations": 0, "fetch_workers": 1, "batch_size": 1, "verbosity": 0,
            })

        configure.assert_not_called()

    def test_continuous_scanner_waits_for_network_recovery_and_reloads_provider(self):
        class StopEvent:
            def __init__(self):
                self.stopped = False
                self.waits = []

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                self.waits.append(seconds)
                return self.stopped

        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        stop_event = StopEvent()
        first_provider = Mock(spec=TronBlockProvider)
        second_provider = Mock(spec=TronBlockProvider)
        first_store = MemoryTronStore()
        second_store = MemoryTronStore()
        network_states = iter((True, False, False, True))
        network_checks = []

        def network_enabled(_key):
            network_checks.append(scan.call_count)
            return next(network_states)

        def scan_once(*args, **kwargs):
            if scan.call_count == 2:
                stop_event.stopped = True
            return {"scanned": 1}

        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", side_effect=network_enabled) as network,
            patch.object(scan_tron_blocks, "generation", return_value="revision-1"),
            patch.object(
                scan_tron_blocks,
                "configure_tron_provider",
                side_effect=[(first_provider, None), (second_provider, None)],
            ) as configure,
            patch.object(scan_tron_blocks, "get_tron_store", side_effect=[first_store, second_store]),
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "refresh_monitored_addresses"),
            patch.object(scan_tron_blocks, "scan_blocks", side_effect=scan_once) as scan,
            patch.object(scan_tron_blocks, "RechargeWorker") as recharge_worker,
            patch.object(scan_tron_blocks, "pulse") as heartbeat,
            patch.object(command, "_event"),
        ):
            command._run({
                "once": False, "confirmations": 0, "fetch_workers": 1, "batch_size": 1, "verbosity": 0,
            }, stop_event=stop_event)

        self.assertEqual(stop_event.waits, [3, 3])
        self.assertEqual(network.call_count, 4)
        self.assertEqual(network_checks, [0, 1, 1, 1])
        self.assertEqual(configure.call_args_list, [
            call(strict_network=True), call(strict_network=True),
        ])
        self.assertEqual([item.args[0] for item in scan.call_args_list], [first_provider, second_provider])
        self.assertEqual(recharge_worker.return_value.method_calls, [
            call.start(first_provider, first_store, revision="revision-1"),
            call.close(),
            call.start(second_provider, second_store, revision="revision-1"),
            call.close(),
        ])
        heartbeat.assert_any_call(
            "scan_tron_blocks", state="waiting", reason="module_disabled", generation="revision-1",
        )
        heartbeat.assert_any_call(
            "recharge", state="waiting", reason="module_disabled", generation="revision-1",
        )

    def test_continuous_scanner_retries_temporary_network_switch_error(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        provider = Mock(spec=TronBlockProvider)
        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", side_effect=[
                OperationalError("temporary network switch read failure"), True,
            ]) as network_enabled,
            patch.object(scan_tron_blocks, "generation", return_value="revision-1"),
            patch.object(scan_tron_blocks, "configure_tron_provider", return_value=(provider, None)) as configure,
            patch.object(scan_tron_blocks, "get_tron_store", return_value=MemoryTronStore()),
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "refresh_monitored_addresses"),
            patch.object(scan_tron_blocks, "scan_blocks", side_effect=KeyboardInterrupt) as scan,
            patch.object(scan_tron_blocks, "RechargeWorker"),
            patch.object(scan_tron_blocks, "pulse"),
            patch.object(scan_tron_blocks.time, "sleep", return_value=None) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            command._run({
                "once": False, "confirmations": 0, "fetch_workers": 1, "batch_size": 1, "verbosity": 0,
            })

        self.assertEqual(network_enabled.call_args_list, [call("tron"), call("tron")])
        configure.assert_called_once_with(strict_network=True)
        scan.assert_called_once()
        wait.assert_called_once_with(15)

    def test_local_launcher_rechecks_module_after_failed_startup_probe_before_configuring_provider(self):
        checks = [OperationalError("startup"), OperationalError("retry"), True]
        wait = Mock(return_value=False)

        @contextmanager
        def lock(worker, stop_event, on_wait):
            with patch.object(stop_event, "wait", wait):
                yield True

        with (
            patch.object(scan_tron_blocks, "local_database_process_lock", new=lock),
            patch.object(scan_tron_blocks, "generation", return_value="revision-1"),
            patch.object(scan_tron_blocks, "network_enabled_strict", side_effect=checks) as enabled,
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "pulse"),
            patch.object(scan_tron_blocks, "RechargeWorker"),
            patch.object(scan_tron_blocks, "configure_tron_provider", side_effect=KeyboardInterrupt) as configure,
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", "--local-launcher", stdout=StringIO(), stderr=StringIO())

        self.assertEqual(enabled.call_args_list, [call("tron")] * 3)
        wait.assert_called_once_with(scan_tron_blocks.RETRY_SECONDS)
        configure.assert_called_once_with(strict_network=True)

    def test_one_shot_network_switch_database_error_fails_without_waiting(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        with (
            patch.object(
                scan_tron_blocks,
                "network_enabled_strict",
                side_effect=OperationalError("temporary network switch read failure"),
            ) as network_enabled,
            patch.object(scan_tron_blocks.time, "sleep") as wait,
            self.assertRaisesMessage(CommandError, "无法读取 TRON 配置"),
        ):
            command._run({
                "once": True, "confirmations": 0, "fetch_workers": 1, "batch_size": 1, "verbosity": 0,
            })

        network_enabled.assert_called_once_with("tron")
        wait.assert_not_called()

    def test_rate_limit_wait_keeps_remaining_delay_after_generation_database_error(self):
        wait = Mock(return_value=False)
        with (
            patch.object(
                scan_tron_blocks,
                "generation",
                side_effect=[OperationalError("temporary generation read failure"), "revision-1"],
            ) as read_generation,
            patch.object(scan_tron_blocks, "pulse") as heartbeat,
        ):
            scan_tron_blocks._wait_for_rate_limit(wait, 7, "revision-1")

        self.assertEqual(wait.call_args_list, [call(3), call(3), call(1)])
        self.assertEqual(read_generation.call_count, 2)
        self.assertEqual(heartbeat.call_count, 2)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    def test_local_retry_discards_broken_connections_and_rechecks_backlog(self):
        store = MemoryTronStore()
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.side_effect = [100, 104, TronRateLimited(42), 152, KeyboardInterrupt]
        provider.get_block.return_value = {"transactions": [native_transfer()]}
        attempts = 0
        broken = False

        def recycle():
            nonlocal broken
            broken = False

        def configure(*, previous=None, strict_network=False):
            nonlocal attempts, broken
            attempts += 1
            self.assertIs(previous, provider if attempts == 3 else None)
            self.assertTrue(strict_network)
            # 首次读取配置和并行取块后查询地址时各断连一次，未回收时重试仍会失败。
            if attempts == 1 or broken:
                broken = True
                raise OperationalError("synthetic broken connection")
            return provider, None

        def addresses():
            nonlocal broken
            # 取块完成次序不固定。第 101 块已提交后，让第 102 块在 SQL 匹配阶段失败。
            if attempts == 2 and store.get("cursor", "mainnet")["next_block"] == 102:
                broken = True
                raise OperationalError("synthetic broken connection")
            return eligible_addresses()

        # 两次数据库重试和 42 秒限流等待全部结束后，第五次查询链头才中断。
        expected_waits = [call(15), call(15)] + [call(3)] * 14
        wait = Mock(side_effect=[False] * len(expected_waits))

        @contextmanager
        def lock(worker, stop_event, on_wait):
            with patch.object(stop_event, "wait", wait):
                yield True

        stderr = StringIO()
        with (
            patch.object(connections["default"], "close_if_unusable_or_obsolete", side_effect=recycle),
            patch.object(scan_tron_blocks, "configure_tron_provider", side_effect=configure),
            patch.object(scan_tron_blocks, "get_tron_store", return_value=store),
            patch.object(scan_tron_blocks, "local_database_process_lock", new=lock),
            patch("botcore.tron.scanner.eligible_addresses", side_effect=addresses),
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", "--local-launcher", stdout=StringIO(), stderr=stderr)

        self.assertEqual(wait.call_args_list, expected_waits)
        self.assertEqual(provider.get_latest_block_number.call_count, 5)
        self.assertEqual(attempts, 3)
        self.assertEqual(provider.get_block.call_args_list[0], call(100))
        self.assertEqual(provider.get_block.call_args_list[-1], call(152))
        # 后面的预取可能已经完成，也可能被取消。未提交的区块不能影响下一轮积压判断。
        batch = [args[0] for args, _ in provider.get_block.call_args_list[1:-1]]
        self.assertTrue({101, 102} <= set(batch) <= {101, 102, 103, 104})
        self.assertEqual(len(batch), len(set(batch)))
        self.assertEqual(store.get("cursor", "mainnet")["next_block"], 153)
        self.assertIn("first_skipped_block=102 last_skipped_block=151 skipped=50", stderr.getvalue())
        self.assertNotIn("synthetic broken connection", stderr.getvalue())

    def test_continuous_scanner_retries_database_error_from_strict_provider_configuration(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        provider = Mock(spec=TronBlockProvider)
        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", return_value=True),
            patch.object(scan_tron_blocks, "generation", return_value="revision-1"),
            patch.object(
                scan_tron_blocks,
                "configure_tron_provider",
                side_effect=[OperationalError("temporary network switch read failure"), (provider, None)],
            ) as configure,
            patch.object(scan_tron_blocks, "get_tron_store", return_value=MemoryTronStore()),
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "refresh_monitored_addresses"),
            patch.object(scan_tron_blocks, "scan_blocks", side_effect=KeyboardInterrupt) as scan,
            patch.object(scan_tron_blocks, "RechargeWorker"),
            patch.object(scan_tron_blocks, "pulse"),
            patch.object(scan_tron_blocks.time, "sleep", return_value=None) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            command._run({
                "once": False, "confirmations": 0, "fetch_workers": 1, "batch_size": 1, "verbosity": 0,
            })

        self.assertEqual(
            configure.call_args_list,
            [call(strict_network=True), call(strict_network=True)],
        )
        scan.assert_called_once()
        wait.assert_called_once_with(15)

    def test_standalone_scanner_waits_for_configuration_reload_network_race(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        first_provider = Mock(spec=TronBlockProvider)
        second_provider = Mock(spec=TronBlockProvider)
        first_store = MemoryTronStore()
        second_store = MemoryTronStore()
        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", return_value=True),
            patch.object(
                scan_tron_blocks,
                "generation",
                side_effect=["revision-1", "revision-2", "revision-2"],
            ),
            patch.object(
                scan_tron_blocks,
                "configure_tron_provider",
                side_effect=[
                    (first_provider, None),
                    scan_tron_blocks.TronConfigurationError("网络在配置重载期间关闭"),
                    (second_provider, None),
                ],
            ) as configure,
            patch.object(scan_tron_blocks, "get_tron_store", side_effect=[first_store, second_store]),
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "refresh_monitored_addresses"),
            patch.object(scan_tron_blocks, "scan_blocks", side_effect=[{"scanned": 1}, KeyboardInterrupt]),
            patch.object(scan_tron_blocks, "RechargeWorker"),
            patch.object(scan_tron_blocks, "pulse"),
            patch.object(command, "_event"),
            patch.object(scan_tron_blocks.time, "sleep", return_value=None) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            command._run({
                "once": False, "confirmations": 0, "fetch_workers": 1,
                "batch_size": 1, "verbosity": 0,
            })

        self.assertEqual(configure.call_args_list, [
            call(strict_network=True),
            call(previous=first_provider, strict_network=True),
            call(strict_network=True),
        ])
        self.assertEqual(wait.call_args_list, [call(15)])

    def test_initial_configuration_retries_if_network_already_reopened(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", return_value=True),
            patch.object(scan_tron_blocks, "generation", side_effect=["old", "new", "new"]),
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "configure_tron_provider", side_effect=[
                scan_tron_blocks.TronConfigurationError("首次配置期间关网"), KeyboardInterrupt,
            ]) as configure,
            patch.object(scan_tron_blocks, "pulse") as pulse,
            patch.object(scan_tron_blocks.time, "sleep") as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            command._run({"once": False, "confirmations": 0, "batch_size": 1, "verbosity": 0})
        self.assertEqual(configure.call_count, 2)
        wait.assert_called_once_with(3)
        pulse.assert_any_call("scan_tron_blocks", state="waiting", reason="configuration", generation="new")

    def test_initial_configuration_error_still_fails_without_generation_change(self):
        for once in (False, True):
            with self.subTest(once=once):
                command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
                with (
                    patch.object(scan_tron_blocks, "network_enabled_strict", return_value=True),
                    patch.object(scan_tron_blocks, "generation", return_value="current"),
                    patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
                    patch.object(scan_tron_blocks, "configure_tron_provider", side_effect=(
                        scan_tron_blocks.TronConfigurationError("缺少节点配置")
                    )) as configure,
                    patch.object(scan_tron_blocks, "pulse"),
                    patch.object(scan_tron_blocks.time, "sleep") as wait,
                    self.assertRaisesMessage(CommandError, "缺少节点配置"),
                ):
                    command._run({"once": once, "confirmations": 0, "batch_size": 1, "verbosity": 0})
                configure.assert_called_once_with(strict_network=True)
                wait.assert_not_called()

    def test_standalone_scanner_waits_when_network_closes_during_initial_configuration(self):
        command = scan_tron_blocks.Command(stdout=StringIO(), stderr=StringIO())
        provider = Mock(spec=TronBlockProvider)
        states = iter((True, False, True))
        with (
            patch.object(scan_tron_blocks, "network_enabled_strict", side_effect=lambda _key: next(states)) as network,
            patch.object(scan_tron_blocks, "generation", return_value="revision-1"),
            patch.object(
                scan_tron_blocks,
                "configure_tron_provider",
                side_effect=[
                    scan_tron_blocks.TronConfigurationError("网络在首次配置期间关闭"),
                    (provider, None),
                ],
            ) as configure,
            patch.object(scan_tron_blocks, "get_tron_store", return_value=MemoryTronStore()),
            patch.object(scan_tron_blocks, "disabled_modules", return_value=frozenset()),
            patch.object(scan_tron_blocks, "refresh_monitored_addresses"),
            patch.object(scan_tron_blocks, "scan_blocks", side_effect=KeyboardInterrupt) as scan,
            patch.object(scan_tron_blocks, "RechargeWorker"),
            patch.object(scan_tron_blocks, "pulse") as heartbeat,
            patch.object(command, "_event"),
            patch.object(scan_tron_blocks.time, "sleep", return_value=None) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            command._run({
                "once": False, "confirmations": 0, "fetch_workers": 1,
                "batch_size": 1, "verbosity": 0,
            })

        for task in ("scan_tron_blocks", "recharge"):
            heartbeat.assert_any_call(task, state="waiting", reason="module_disabled", generation="revision-1")
        self.assertEqual(network.call_count, 3)
        self.assertEqual(configure.call_args_list, [call(strict_network=True), call(strict_network=True)])
        wait.assert_called_once_with(3)
        scan.assert_called_once()
        self.assertIs(scan.call_args.args[0], provider)
        self.assertEqual(scan.call_args.kwargs["confirmations"], 0)
        self.assertEqual(scan.call_args.kwargs["batch_size"], 1)
        self.assertEqual(scan.call_args.kwargs["fetch_workers"], 1)
        self.assertTrue(scan.call_args.kwargs["stop_on_conflict"])
        self.assertTrue(scan.call_args.kwargs["collect_recharges"])
