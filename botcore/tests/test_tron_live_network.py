"""运行时切换只读网络时，旧节点不再接受新请求，原监控数据保留。"""

import os
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO, StringIO
from threading import Event
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone

from botcore.commerce.recharges import ShopReceivingAddress
from botcore.management.recharge_worker import RechargeWorker
from botcore.models import BotSettings, NetworkHeartbeat, ModuleSwitch, TelegramBot
from botcore.network_health import generation, pulse, recharge_ready
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.providers import (
    DEFAULT_USDT_CONTRACT, TronConfigurationError, TronGridProvider, TronRateLimited, configure_tron_provider,
)


SCANNER = "botcore.management.commands.scan_tron_blocks"
MONITOR = "botcore.management.commands.monitor_tron"


class ModuleAvailabilityTests(TestCase):
    def setUp(self):
        self.runtime = BotSettings.objects.create(
            tron_api_key="first-synthetic", tron_api_url="https://first.example.test",
        )
        self.open_url = self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("不应联网")))

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "0"})
    def test_db_controls_new_and_existing_provider_before_any_request(self):
        flag = ModuleSwitch.objects.create(pk="tron", enabled=False)
        with self.assertRaises(TronConfigurationError):
            configure_tron_provider()
        flag.enabled = True
        flag.save()
        provider, _ = configure_tron_provider()
        flag.enabled = False
        flag.version += 1
        flag.save()
        with self.assertRaises(OSError):
            provider.get_scan_tip()
        with self.assertRaises(OSError):
            TronGridProvider("https://example.test", "synthetic").get_scan_tip()
        self.open_url.assert_not_called()

    def test_revocation_stops_key_rotation_before_second_http_attempt(self):
        switch = ModuleSwitch.objects.create(pk="tron", enabled=True)

        def reject(*args, **kwargs):
            switch.enabled = False
            switch.save()
            raise HTTPError("", 401, "", {}, None)

        self.open_url.side_effect = reject
        with self.assertRaisesMessage(OSError, "地址监控模块已关闭"):
            TronGridProvider("https://example.test", "one,two").get_scan_tip()
        self.open_url.assert_called_once()

    def test_request_network_read_preserves_temporary_database_error(self):
        ModuleSwitch.objects.create(pk="tron", enabled=True)
        provider, _ = configure_tron_provider()
        original_filter = ModuleSwitch.objects.filter
        switch_reads = 0

        def fail_tron_read(*args, **kwargs):
            nonlocal switch_reads
            if kwargs.get("pk") == "tron":
                switch_reads += 1
                if switch_reads == 1:
                    raise OperationalError("temporary network switch read failure")
            return original_filter(*args, **kwargs)

        with patch.object(ModuleSwitch.objects, "filter", side_effect=fail_tron_read):
            with self.assertRaises(OperationalError):
                provider.get_scan_tip()
            self.open_url.assert_not_called()
            self.open_url.side_effect = [BytesIO(b'{"block_header":{"raw_data":{"number":42}}}')]
            self.assertEqual(provider.get_scan_tip()[0], 42)
            self.assertEqual(switch_reads, 2)

    def test_monitor_waits_during_network_shutdown_and_resumes_in_same_process(self):
        switch = ModuleSwitch.objects.create(pk="tron", enabled=True)
        self.runtime.tron_monitor_enabled = True
        self.runtime.save()
        states = []

        def wait(seconds):
            row = NetworkHeartbeat.objects.get(pk="monitor_tron")
            states.append((row.state, row.reason, poll.call_count))
            if len(states) == 3:
                raise KeyboardInterrupt
            switch.enabled = len(states) == 2
            switch.version += 1
            switch.save()

        with (
            patch.dict(os.environ, {"BOT_DEPLOY_ROOT": "/managed"}),
            patch(f"{MONITOR}.poll_enabled_addresses", return_value={"checked": 1, "updated": 1, "errors": 0}) as poll,
            patch.object(Event, "wait", side_effect=wait),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(states, [("running", "", 1), ("waiting", "module_disabled", 1), ("running", "", 2)])
        self.assertIs(poll.call_args_list[0].args[0], poll.call_args_list[1].args[0])
        self.open_url.assert_not_called()

    def test_once_stops_before_provider_if_module_read_fails(self):
        for command, target in (("monitor_tron", MONITOR), ("scan_tron_blocks", SCANNER)):
            with (
                self.subTest(command=command),
                patch(f"{target}.network_enabled_strict", side_effect=OperationalError("unavailable")),
                patch(f"{target}.configure_tron_provider") as configure,
            ):
                with self.assertRaises(CommandError):
                    call_command(command, "--once", stdout=StringIO(), stderr=StringIO())
                configure.assert_not_called()
        self.open_url.assert_not_called()

    def test_local_scanner_rechecks_module_after_read_failures_and_resumes_only_when_enabled(self):
        switch = ModuleSwitch.objects.create(pk="tron", enabled=True)
        original_filter = ModuleSwitch.objects.filter
        readable = False
        failures = []
        waits = []

        def read_switch(*args, **kwargs):
            # 只让实时模块查询失败，保留真实的版本读取、心跳写入和严格检查。
            if kwargs.get("pk") == "tron" and not readable:
                failures.append(scan.call_count)
                raise OperationalError("synthetic module read failure")
            return original_filter(*args, **kwargs)

        def scan_once(*args, **kwargs):
            nonlocal readable
            if scan.call_count == 2:
                raise KeyboardInterrupt
            readable = False
            return {"scanned": 1}

        def wait(seconds):
            nonlocal readable
            waits.append((seconds, configure.call_count, scan.call_count))
            self.assertLessEqual(len(waits), 3)
            reason = "module_disabled" if len(waits) == 3 else "database_error"
            for task in ("scan_tron_blocks", "recharge"):
                row = NetworkHeartbeat.objects.get(pk=task)
                self.assertEqual((row.state, row.reason), ("waiting", reason))
            readable = True
            # 已经成功扫块后再次断连，数据库恢复时模块已关闭，再等一轮才重开。
            if len(waits) > 1:
                switch.enabled = len(waits) == 3
                switch.version += 1
                switch.save()

        @contextmanager
        def lock(worker, stop_event, on_wait):
            with patch.object(stop_event, "wait", side_effect=wait):
                yield True

        with (
            patch.object(ModuleSwitch.objects, "filter", side_effect=read_switch),
            patch(f"{SCANNER}.local_database_process_lock", new=lock),
            patch(f"{SCANNER}.configure_tron_provider", wraps=configure_tron_provider) as configure,
            patch(f"{SCANNER}.get_tron_store", return_value=MemoryTronStore()),
            patch(f"{SCANNER}.refresh_monitored_addresses"),
            patch(f"{SCANNER}.RechargeWorker") as worker,
            patch(f"{SCANNER}.scan_blocks", side_effect=scan_once) as scan,
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", "--local-launcher", stdout=StringIO(), stderr=StringIO())

        self.assertEqual(failures, [0, 0, 1])
        self.assertEqual(waits, [(15, 0, 0), (15, 1, 1), (3, 1, 1)])
        self.assertEqual(worker.return_value.start.call_count, 2)
        self.assertIsNot(scan.call_args_list[0].args[0], scan.call_args_list[1].args[0])
        self.open_url.assert_not_called()

    def test_monitor_reports_module_pause_during_configuration(self):
        ModuleSwitch.objects.create(pk="tron", enabled=True)
        with (
            patch.dict(os.environ, {"BOT_DEPLOY_ROOT": "/managed"}),
            patch(f"{MONITOR}.network_enabled_strict", side_effect=[True, False]),
            patch(f"{MONITOR}.configure_tron_provider", side_effect=TronConfigurationError("已暂停")),
            patch.object(Event, "wait", side_effect=KeyboardInterrupt),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())
        row = NetworkHeartbeat.objects.get(pk="monitor_tron")
        self.assertEqual((row.state, row.reason), ("waiting", "module_disabled"))
        self.open_url.assert_not_called()

    def test_monitor_once_rejects_revocation_after_startup_check(self):
        ModuleSwitch.objects.create(pk="tron", enabled=False)
        with (
            patch(f"{MONITOR}.network_enabled_strict", return_value=True),
            patch.object(Event, "wait", side_effect=AssertionError("单次检查不能等待")),
            self.assertRaisesMessage(CommandError, "TRON 模块已关闭"),
        ):
            call_command("monitor_tron", "--once", stdout=StringIO(), stderr=StringIO())
        self.open_url.assert_not_called()

    def test_monitor_resumes_when_network_reopens_before_handling_revocation(self):
        switch = ModuleSwitch.objects.create(pk="tron", enabled=True)
        self.runtime.tron_monitor_enabled = True
        self.runtime.save()

        def configure(**kwargs):
            if switch.version > 1:
                return configure_tron_provider(**kwargs)
            # 节点配置已读到关网，但在命令处理异常前许可已经恢复。
            switch.enabled = False
            switch.version += 1
            switch.save()
            try:
                return configure_tron_provider(**kwargs)
            finally:
                switch.enabled = True
                switch.version += 1
                switch.save()

        with (
            patch.dict(os.environ, {"BOT_DEPLOY_ROOT": "/managed"}),
            patch(f"{MONITOR}.configure_tron_provider", side_effect=configure),
            patch(f"{MONITOR}.poll_enabled_addresses", return_value={"checked": 1, "updated": 1, "errors": 0}) as poll,
            patch.object(Event, "wait", side_effect=[None, KeyboardInterrupt]),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())
        poll.assert_called_once()
        self.open_url.assert_not_called()

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    def test_scanner_reloads_settings_after_success_and_replaces_recharge_worker(self):
        seen = []

        def scan(provider, **kwargs):
            seen.append((provider.api_url, provider.api_keys))
            if len(seen) == 1:
                self.runtime.tron_api_url = "https://second.example.test/"
                self.runtime.tron_api_key = "second-synthetic"
                self.runtime.save()
                return {"scanned": 1}
            raise KeyboardInterrupt

        with (
            patch(f"{SCANNER}.scan_blocks", side_effect=scan),
            patch(f"{SCANNER}.refresh_monitored_addresses"),
            patch(f"{SCANNER}.get_tron_store", return_value=MemoryTronStore()),
            patch(f"{SCANNER}.RechargeWorker") as worker,
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(seen, [
            ("https://first.example.test", ["first-synthetic"]),
            ("https://second.example.test", ["second-synthetic"]),
        ])
        self.assertEqual(worker.return_value.start.call_count, 2)
        self.open_url.assert_not_called()

    def test_config_changed_during_long_backoff_reloads_without_reporting_old_result(self):
        ModuleSwitch.objects.create(pk="tron", enabled=True)
        seen = []

        def scan(provider, **kwargs):
            seen.append(provider.api_url)
            if len(seen) == 1:
                raise TronRateLimited(86400)
            if len(seen) == 2:
                self.assertFalse(recharge_ready())
                return {"scanned": 1}
            status = NetworkHeartbeat.objects.get(pk="scan_tron_blocks")
            self.assertEqual(status.generation, generation("scan_tron_blocks"))
            self.assertEqual(status.state, "running")
            raise KeyboardInterrupt

        def change(delay):
            self.assertEqual(delay, 3)
            self.assertEqual(NetworkHeartbeat.objects.get(pk="scan_tron_blocks").reason, "rate_limited")
            self.runtime.tron_api_url = "https://other.example.test"
            self.runtime.save()

        with (
            patch(f"{SCANNER}.time.sleep", side_effect=change) as wait,
            patch(f"{SCANNER}.scan_blocks", side_effect=scan),
            patch(f"{SCANNER}.refresh_monitored_addresses"),
            patch(f"{SCANNER}.get_tron_store", return_value=MemoryTronStore()),
            patch(f"{SCANNER}.RechargeWorker"),
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=StringIO())
        wait.assert_called_once()
        self.assertEqual(seen, ["https://first.example.test", "https://other.example.test", "https://other.example.test"])
        self.assertEqual(NetworkHeartbeat.objects.get(pk="scan_tron_blocks").state, "stopped")
        self.open_url.assert_not_called()

    def test_database_error_while_loading_generation_retries_without_unbound_revision(self):
        from botcore.management.commands.scan_tron_blocks import Command

        command = Command(stdout=StringIO(), stderr=StringIO())
        stop = Event()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            stop.set()

        with (
            patch(f"{SCANNER}.generation", side_effect=OperationalError("数据库暂不可用")),
            patch(f"{SCANNER}.pulse") as heartbeat,
            patch.object(stop, "wait", side_effect=wait),
        ):
            command._run(
                {"once": False, "confirmations": 0, "fetch_workers": 1, "batch_size": 1, "verbosity": 0},
                stop_event=stop,
            )
        self.assertEqual(waits, [15])
        heartbeat.assert_any_call("recharge", state="waiting", reason="database_error", generation=None)
        heartbeat.assert_any_call("scan_tron_blocks", state="waiting", reason="database_error")

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_recharge_heartbeat_requires_solid_node_and_live_scanner_of_same_revision(self):
        ModuleSwitch.objects.create(pk="tron", enabled=True)
        worker = RechargeWorker(Mock())
        worker.revision = generation("recharge")
        provider, _ = configure_tron_provider()
        store = MemoryTronStore()
        head = {"block_header": {"raw_data": {"number": 100, "timestamp": int(timezone.now().timestamp() * 1000)}}}
        with (
            patch.object(provider, "get_solid_block", return_value=head) as fetch,
            patch("botcore.tron.redis_store.get_tron_store", return_value=store),
        ):
            worker.tick(provider, store)
            self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").reason, "no_addresses")
            fetch.assert_not_called()
            bot = TelegramBot.objects.create(name="测试", telegram_id=87654321, enabled=True)
            ShopReceivingAddress.objects.create(bot=bot, telegram_bot_id=bot.telegram_id, address=DEFAULT_USDT_CONTRACT)
            worker.tick(provider, store)
            worker.tick(provider, store)
            fetch.assert_called_once()
            self.assertFalse(recharge_ready())
            pulse("scan_tron_blocks", generation=worker.revision)
            self.assertTrue(recharge_ready())
            with patch("botcore.management.recharge_worker.sweep_recharge_blocks", side_effect=TimeoutError):
                worker.tick(provider, store)
            self.assertFalse(recharge_ready())
            self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").reason, "upstream_error")
            self.runtime.tron_api_url = "https://new.example.test"
            self.runtime.save()
            # 旧线程在下次循环前停用，迟到的心跳不能使新配置变为可用。
            worker.probe_at = 0
            worker.tick(provider, store)
            fetch.assert_called_once()
            pulse("recharge", generation=worker.revision)
            pulse("scan_tron_blocks")
            self.assertFalse(recharge_ready())
        self.open_url.assert_not_called()

    @override_settings(TRON_REDIS_URL="redis://example.test/0")
    def test_recharge_is_unavailable_when_solid_head_is_stale_or_from_the_future(self):
        ModuleSwitch.objects.create(pk="tron", enabled=True)
        worker = RechargeWorker(Mock())
        worker.revision = generation("recharge")
        provider, _ = configure_tron_provider()
        store = MemoryTronStore()
        self.enterContext(patch("botcore.tron.redis_store.get_tron_store", return_value=store))
        bot = TelegramBot.objects.create(name="时间检查", telegram_id=87654322, enabled=True)
        ShopReceivingAddress.objects.create(bot=bot, telegram_bot_id=bot.telegram_id, address=DEFAULT_USDT_CONTRACT)
        head = {"block_header": {"raw_data": {
            "number": 100, "timestamp": int((timezone.now() - timedelta(minutes=11)).timestamp() * 1000),
        }}}
        with patch.object(provider, "get_solid_block", return_value=head):
            worker.tick(provider, store)
        self.assertFalse(recharge_ready())
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")

        head["block_header"]["raw_data"]["timestamp"] = int(
            (timezone.now() + timedelta(minutes=3)).timestamp() * 1000,
        )
        worker.probe_at = 0
        with patch.object(provider, "get_solid_block", return_value=head):
            worker.tick(provider, store)
        self.assertFalse(recharge_ready())
        self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")
        self.open_url.assert_not_called()
