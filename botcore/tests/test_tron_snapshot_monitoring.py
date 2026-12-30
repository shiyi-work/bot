import os
import signal
import threading
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from urllib.error import HTTPError

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone

from botcore import local_process_lock
from botcore.models import BotSettings, NetworkHeartbeat, ModuleSwitch, TelegramBot, TelegramUser, TronAddress, TronSubscription
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.addresses import hex_to_address
from botcore.tron.monitoring import poll_enabled_addresses
from botcore.tron.providers import DEFAULT_USDT_CONTRACT, TronGridProvider, TronRateLimited, TronSnapshot
from botcore.tron.redis_store import TronRedisDiagnostic, TronRedisUnavailable

ADDRESS = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
MONITOR_COMMAND = "botcore.management.commands.monitor_tron"
ACCOUNT = {"data": [{
    "balance": 1_500_000,
    "trc20": [{DEFAULT_USDT_CONTRACT: "2500000"}],
    "owner_permission": {"threshold": 1},
}]}
TRANSACTIONS = {"data": [{"txID": "ab" * 32}]}
RESOURCES = {"EnergyLimit": "200", "EnergyUsed": 40, "freeNetLimit": 600}


@patch("botcore.tron.providers.network_enabled_strict", new=lambda key: key == "tron")
class SnapshotValidationTests(TestCase):
    def setUp(self):
        self.address = TronAddress.objects.create(address=ADDRESS)
        self.provider = TronGridProvider("https://example.test", "fake")
        self.store = MemoryTronStore()
        self.enterContext(patch("botcore.tron.monitoring.get_tron_store", return_value=self.store))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError))

    def poll(self, account=ACCOUNT, transactions=TRANSACTIONS, resources=RESOURCES):
        with (
            patch.object(self.provider, "_get", side_effect=[account, transactions]),
            patch.object(self.provider, "_post", return_value=resources),
        ):
            result = poll_enabled_addresses(self.provider)
        self.address.refresh_from_db()
        return result

    def test_error_at_any_endpoint_preserves_complete_snapshot_and_recovery_is_silent(self):
        bot = TelegramBot.objects.create(name="Bot", telegram_id=101, enabled=True)
        TronSubscription.objects.create(
            bot=bot, telegram_bot_id=bot.telegram_id, user=TelegramUser.objects.create(telegram_id=202),
            address=self.address, energy_threshold=1, resource_started_at=timezone.now(),
        )
        self.assertEqual(self.poll()["updated"], 1)
        self.assertEqual(self.address.resource_snapshot["energy_available"], 160)
        for error in (
            {"account": {"success": False, "data": [], "message": "private"}},
            {"account": {"data": [{"trc20": [{DEFAULT_USDT_CONTRACT: "2500000"}, {DEFAULT_USDT_CONTRACT: "0"}]}]}},
            {"account": {"data": [{"trc20": [{DEFAULT_USDT_CONTRACT: "0"}, {DEFAULT_USDT_CONTRACT: "2500000"}]}]}},
            {"transactions": {"error": "private", "data": []}},
            {"resources": {"Error": "private"}},
            {"resources": {"assetNetUsed": [{"key": "1000001", "value": -1}]}},
            {"resources": {"code": "SERVER_BUSY"}},
        ):
            with self.subTest(endpoint=next(iter(error))):
                baseline = self.store.get("resource_baselines", self.address.pk)
                sampled_at = self.address.resource_sampled_at
                self.assertEqual(self.poll(**error), {"checked": 1, "updated": 0, "errors": 1})
                self.assertEqual(self.address.status, TronAddress.Status.ERROR)
                self.assertNotIn("private", self.address.last_error)
                self.assertEqual(self.address.balance_sun, 1_500_000)
                self.assertEqual(self.address.usdt_balance_sun, 2_500_000)
                self.assertEqual(self.address.last_transaction_id, "ab" * 32)
                self.assertEqual(self.address.permission_snapshot["owner_permission"]["threshold"], 1)
                self.assertEqual(self.address.resource_snapshot, baseline["value"])
                self.assertEqual(self.address.resource_sampled_at, sampled_at)
                self.assertEqual(self.store.get("resource_baselines", self.address.pk), baseline)
                self.assertEqual(self.poll()["updated"], 1)
                self.assertEqual(self.address.status, TronAddress.Status.OK)
                self.assertEqual(self.address.last_error, "")
                self.assertEqual(self.store.records("alerts"), [])
                self.assertEqual(self.store.records("notifications"), [])

    def test_request_network_database_error_reaches_monitor_retry_path(self):
        with patch.object(
            self.provider,
            "get_snapshot",
            side_effect=OperationalError("temporary network switch read failure"),
        ):
            with self.assertRaises(OperationalError):
                poll_enabled_addresses(self.provider)
        self.address.refresh_from_db()
        self.assertIsNone(self.address.last_checked_at)

    def test_success_codes_allow_normal_snapshot_updates(self):
        for code in (0, "0", 200, "200", "SUCCESS"):
            with self.subTest(code=code):
                self.assertEqual(self.poll(resources={**RESOURCES, "code": code})["updated"], 1)
                self.assertEqual(self.address.resource_snapshot["energy_available"], 160)

    def test_resource_alert_keeps_confirmed_transaction_as_sample_context_only(self):
        self.assertEqual(self.poll()["updated"], 1)
        self.assertEqual(self.store.records("alerts"), [])
        tx_id = "aB" * 32
        transactions = {"data": [{
            "txID": tx_id, "blockNumber": 123, "block_timestamp": 1_700_000_000_123, "raw_data": {"extra": 1},
        }]}
        changed = {**RESOURCES, "EnergyUsed": 45}
        with (
            patch.object(self.provider, "_get", side_effect=[ACCOUNT, transactions]) as get,
            patch.object(self.provider, "_post", return_value=changed) as post,
        ):
            self.assertEqual(poll_enabled_addresses(self.provider)["updated"], 1)
        self.assertEqual(get.call_count, 2)
        get.assert_called_with(f"/v1/accounts/{ADDRESS}/transactions", {
            "limit": "1", "order_by": "block_timestamp,desc", "only_confirmed": "true",
        })
        post.assert_called_once()
        alert, = self.store.records("alerts")
        self.assertEqual(alert["sample_transaction"], {
            "tx_id": tx_id, "block_number": 123, "block_timestamp": "2023-11-14T22:13:20.123000+00:00",
        })
        self.assertEqual(alert["tx_id"], "")
        self.assertIsNone(alert["block_number"])
        self.assertIsNone(alert["block_timestamp"])
        self.assertNotIn("sample_transaction", self.store.get("resource_baselines", self.address.pk))
        # 最近交易改变但资源值不变时，不应重复提醒或修改历史参考交易。
        self.assertEqual(self.poll(resources=changed)["updated"], 1)
        self.assertEqual(self.store.records("alerts"), [alert])

    def test_missing_or_invalid_sample_context_does_not_block_resource_changes(self):
        self.assertEqual(self.poll()["updated"], 1)
        tx_id = "cd" * 32
        context = {"tx_id": tx_id, "block_number": None, "block_timestamp": None}
        cases = (
            ([], None),
            ([{"txID": "legacy", "blockNumber": 20}], None),
            ([{"txID": tx_id}], context),
            ([{"txID": tx_id, "blockNumber": True, "block_timestamp": (1 << 63) - 1}], context),
            ([{"txID": tx_id, "blockNumber": 20, "block_timestamp": "bad"}], {**context, "block_number": 20}),
            ([{"txID": tx_id, "blockNumber": -1, "block_timestamp": "1700000000000"}],
             {**context, "block_timestamp": "2023-11-14T22:13:20+00:00"}),
        )
        for index, (rows, expected) in enumerate(cases, start=1):
            with self.subTest(rows=rows):
                result = self.poll(transactions={"data": rows}, resources={**RESOURCES, "EnergyUsed": index})
                self.assertEqual(result["updated"], 1)
                self.assertEqual(self.address.last_transaction_id, rows[0]["txID"] if rows else "")
                self.assertEqual(self.store.get("alerts", index).get("sample_transaction"), expected)

    def test_repeated_quota_limits_rotate_unseen_and_oldest_sampled_addresses(self):
        addresses = [
            self.address,
            TronAddress.objects.create(address=DEFAULT_USDT_CONTRACT),
            TronAddress.objects.create(address=hex_to_address("41" + "02" * 20)),
        ]
        bot = TelegramBot.objects.create(name="Bot", telegram_id=101, enabled=True)
        user = TelegramUser.objects.create(telegram_id=202)
        start = timezone.now()
        for address in addresses:
            TronSubscription.objects.create(
                bot=bot, telegram_bot_id=bot.telegram_id, user=user, address=address, resource_started_at=start,
            )
        # 每轮只够采样一个地址。第二个地址触发限流，第三个地址应保持原状态。
        for offset in range(6):
            snapshot = TronSnapshot(balance_sun=0, resource_state={"energy_available": 10 + offset})
            with (
                patch("django.utils.timezone.now", return_value=start + timedelta(seconds=offset + 1)),
                patch.object(self.provider, "get_snapshot", side_effect=[snapshot, TronRateLimited(1)]) as fetch,
            ):
                result = poll_enabled_addresses(self.provider)
            self.assertEqual(result, {"checked": 2, "updated": 1, "errors": 1})
            self.assertEqual(fetch.call_args_list[0].args[0], addresses[offset % 3].address)
            if offset == 0:
                addresses[2].refresh_from_db()
                self.assertIsNone(addresses[2].last_checked_at)
                self.assertEqual(addresses[2].status, TronAddress.Status.PENDING)
        # 最后一轮轮到 addresses[0] 时已限流，第四轮的检查记录和基线应完整保留。
        self.address.refresh_from_db()
        self.assertEqual(self.address.status, TronAddress.Status.OK)
        self.assertEqual(self.address.last_checked_at, start + timedelta(seconds=4))
        self.assertEqual(self.address.resource_sampled_at, self.address.last_checked_at)
        self.assertEqual(self.store.get("resource_baselines", self.address.pk)["value"], {"energy_available": 13})
        self.assertEqual(len(self.store.records("resource_baselines")), 3)
        self.assertCountEqual(
            [notice["subscription_id"] for notice in self.store.records("notifications")],
            TronSubscription.objects.values_list("pk", flat=True),
        )

    def test_bad_snapshots_and_shared_limits_cannot_starve_other_addresses(self):
        addresses = [
            self.address,
            TronAddress.objects.create(address=DEFAULT_USDT_CONTRACT),
            TronAddress.objects.create(address=hex_to_address("41" + "02" * 20)),
        ]
        start = timezone.now()
        first_requests = []

        # 第一份响应可能无效，第二份总是限流。坏地址要重试，健康地址也要继续采样。
        def fetch(address):
            requests.append(address)
            if len(requests) > 1:
                raise TronRateLimited(1)
            if address == self.address.address:
                raise ValueError("invalid snapshot")
            return TronSnapshot(balance_sun=0, resource_state={"energy_available": 10 + offset})

        for offset in range(6):
            requests = []
            with (
                patch("django.utils.timezone.now", return_value=start + timedelta(seconds=offset + 1)),
                patch.object(self.provider, "get_snapshot", side_effect=fetch),
            ):
                result = poll_enabled_addresses(self.provider)
            self.assertEqual(result["checked"], 2)
            first_requests.append(requests[0])
        self.assertEqual(first_requests, [address.address for address in addresses] * 2)
        self.address.refresh_from_db()
        self.assertEqual(self.address.last_checked_at, start + timedelta(seconds=4))
        self.assertEqual(self.address.status, TronAddress.Status.ERROR)
        self.assertIsNone(self.store.get("resource_baselines", self.address.pk))
        for address in addresses[1:]:
            address.refresh_from_db()
            self.assertEqual(address.status, TronAddress.Status.OK)
            self.assertEqual(address.resource_sampled_at, address.last_checked_at)
        self.assertEqual(len(self.store.records("resource_baselines")), 2)
        self.assertEqual(len(self.store.records("alerts")), 2)

    def test_shared_cooldown_skips_unrequested_addresses_and_resumes_after_expiry(self):
        other = TronAddress.objects.create(address=DEFAULT_USDT_CONTRACT)
        with (
            patch("botcore.tron.providers.monotonic", return_value=100),
            patch("urllib.request.urlopen", side_effect=HTTPError("", 429, "", {"Retry-After": "30"}, None)) as fetch,
        ):
            self.assertEqual(poll_enabled_addresses(self.provider), {"checked": 1, "updated": 0, "errors": 1})
            self.assertEqual(poll_enabled_addresses(self.provider), {"checked": 0, "updated": 0, "errors": 0})
            fetch.assert_called_once()
        self.address.refresh_from_db()
        self.assertIsNone(self.address.last_checked_at)
        self.assertEqual(self.address.status, TronAddress.Status.PENDING)
        other.refresh_from_db()
        self.assertIsNone(other.last_checked_at)
        self.assertEqual(other.status, TronAddress.Status.PENDING)
        with (
            patch("botcore.tron.providers.monotonic", return_value=131),
            patch.object(self.provider, "get_snapshot", side_effect=[ValueError(), TronSnapshot(balance_sun=123)]),
        ):
            self.assertEqual(poll_enabled_addresses(self.provider), {"checked": 2, "updated": 1, "errors": 1})
        other.refresh_from_db()
        self.assertEqual(other.balance_sun, 123)

    def test_snapshot_matches_only_the_exact_configured_token_address(self):
        contract = DEFAULT_USDT_CONTRACT
        other = contract[:1] + contract[1:].swapcase()
        for balances, expected in (
            ([{other: "99"}], 0),
            ([{contract: "12"}, {other: "99"}], 12),
            ([{other: "99"}, {contract: "12"}], 12),
        ):
            with self.subTest(balances=balances):
                self.assertEqual(self.poll(account={"data": [{"trc20": balances}]})["updated"], 1)
                self.assertEqual(self.address.usdt_balance_sun, expected)

    def test_asset_bandwidth_accepts_http_entries_and_legacy_maps(self):
        for limits, used in (
            ([{"key": "1000001", "value": "40"}], [{"key": "1000001", "value": 0}]),
            ({"1000001": 40}, {"1000001": "0"}),
        ):
            with self.subTest(limits=limits):
                resources = {**RESOURCES, "assetNetLimit": limits, "assetNetUsed": used}
                self.assertEqual(self.poll(resources=resources)["updated"], 1)
                self.assertEqual(self.address.resource_snapshot["asset_net_limit"], {"1000001": 40})
                self.assertEqual(self.address.resource_snapshot["asset_net_used"], {"1000001": 0})
                self.assertEqual(self.address.resource_snapshot["energy_available"], 160)
        self.assertEqual(self.poll(resources={"assetNetUsed": [], "assetNetLimit": []})["updated"], 1)
        self.assertEqual(self.address.resource_snapshot["asset_net_used"], {})
        self.assertEqual(self.address.resource_snapshot["asset_net_limit"], {})

    def test_malformed_snapshot_fields_never_create_a_baseline(self):
        for overrides in (
            {"account": {}}, {"account": {"data": [None]}}, {"account": {"data": [{"balance": False}]}},
            {"account": {"data": [{"balance": 2**63}]}}, {"account": {"data": [{"trc20": {}}]}},
            {"account": {"data": [{"trc20": [None]}]}},
            {"account": {"data": [{"trc20": [{DEFAULT_USDT_CONTRACT: 1.5}]}]}},
            {"account": {"data": [{"active_permission": [{}], "owner_permission": {"keys": [None]}}]}},
            {"account": {"data": [{"owner_permission": {"threshold": "bad"}}]}},
            {"account": {"data": [{"owner_permission": {"keys": [{"weight": False}]}}]}},
            {"account": {"data": [{"message": "busy"}]}},
            {"transactions": {"data": {}}}, {"transactions": {"data": [{}]}},
            {"transactions": {"data": [{"txID": 3}]}}, {"transactions": {"data": [{"txID": "x" * 129}]}},
            {"resources": []}, {"resources": {"EnergyUsed": "bad"}}, {"resources": {"NetLimit": -1}},
            {"resources": {"assetNetLimit": {"2": None}}}, {"resources": {"statusCode": 500}},
            {"resources": {"assetNetUsed": [None]}},
            {"resources": {"assetNetUsed": [{"key": "2"}]}},
            {"resources": {"assetNetUsed": [{"key": "", "value": 1}]}},
            {"resources": {"assetNetUsed": [{"key": "2", "value": False}]}},
            {"resources": {"assetNetLimit": [{"key": "2", "value": 1}, {"key": "2", "value": 2}]}},
            {"resources": {"code": "SERVER_BUSY", "message": "busy"}},
            {"resources": {"code": 503}},
            {"resources": {"code": False}},
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.poll(**overrides)["errors"], 1)
                self.assertEqual(self.address.status, TronAddress.Status.ERROR)
                self.assertEqual(self.address.resource_snapshot, {})
                self.assertEqual(self.store.records("resource_baselines"), [])

    def test_empty_account_and_empty_transaction_history_are_valid(self):
        self.assertEqual(self.poll({"data": [], "success": True}, {"data": []}, {})["updated"], 1)
        self.assertEqual(self.address.balance_sun, 0)
        self.assertEqual(self.address.usdt_balance_sun, 0)
        self.assertEqual(self.address.last_transaction_id, "")
        self.assertEqual(self.address.resource_snapshot["energy_available"], 0)
        self.assertEqual(self.store.records("alerts"), [])


@override_settings(TRON_REDIS_URL="", REDIS_URL="")
@patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "TRONGRID_API_KEY": ""})
class MonitorCommandTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(local_process_lock, "_LOCK_DIRECTORY", Path(directory)))
        self.enterContext(patch.dict(os.environ, {"BOT_DEPLOY_ROOT": ""}))
        BotSettings.objects.create(tron_monitor_enabled=True, tron_api_key="synthetic", tron_poll_interval=5)
        self.address = TronAddress.objects.create(address=ADDRESS)
        self.open_url = self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError))

    def test_missing_or_uninitialized_store_rejects_manual_and_single_poll_before_fetch(self):
        for url, diagnostic in (
            ("", TronRedisDiagnostic.MISSING_URL),
            ("redis://example.test/0", TronRedisDiagnostic.UNINITIALIZED),
        ):
            with (
                self.subTest(diagnostic=diagnostic),
                self.settings(TRON_REDIS_URL=url),
                patch("botcore.tron.redis_store._open_store", return_value=MemoryTronStore(initialized=False)),
            ):
                response = self.client.post(f"/api/tron/addresses/{self.address.pk}/check/")
                self.assertEqual(response.status_code, 503)
                with self.assertRaisesMessage(CommandError, diagnostic.value):
                    call_command("monitor_tron", "--once", stdout=StringIO(), stderr=StringIO())
                self.open_url.assert_not_called()
                self.address.refresh_from_db()
                self.assertIsNone(self.address.last_checked_at)

    def test_rate_limit_preserves_manual_error_and_single_pass_summary(self):
        other = TronAddress.objects.create(address=DEFAULT_USDT_CONTRACT)
        stderr = StringIO()
        with (
            patch("botcore.tron.monitoring.get_tron_store", return_value=MemoryTronStore()),
            patch.object(TronGridProvider, "get_snapshot", side_effect=TronRateLimited(30, status=403)) as fetch,
        ):
            response = self.client.post(f"/api/tron/addresses/{self.address.pk}/check/")
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json()["detail"], "TRON address check failed.")
            self.address.refresh_from_db()
            self.assertIsNotNone(self.address.last_checked_at)
            self.assertEqual(self.address.status, TronAddress.Status.ERROR)
            call_command("monitor_tron", "--once", stdout=StringIO(), stderr=stderr)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("部分 TRON 地址检查失败", stderr.getvalue())
        self.address.refresh_from_db()
        self.assertEqual(self.address.last_error, "TRON provider error (HTTP 403).")
        other.refresh_from_db()
        self.assertIsNone(other.last_checked_at)

    def test_continuous_monitor_waits_for_ready_store_then_recovers(self):
        stderr = StringIO()
        with (
            patch("botcore.tron.monitoring.get_tron_store", side_effect=[
                TronRedisUnavailable("private"), MemoryTronStore(),
            ]),
            patch.object(TronGridProvider, "_get", side_effect=[ACCOUNT, TRANSACTIONS]) as fetch,
            patch.object(TronGridProvider, "_post", return_value=RESOURCES),
            patch.object(threading.Event, "wait", side_effect=[None, KeyboardInterrupt]),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=stderr)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("Redis", stderr.getvalue())
        self.assertNotIn("private", stderr.getvalue())
        self.address.refresh_from_db()
        self.assertEqual(self.address.status, TronAddress.Status.OK)

    def test_redis_write_failure_stops_the_batch_without_fetching_the_next_address(self):
        TronAddress.objects.create(address=DEFAULT_USDT_CONTRACT)
        store = MemoryTronStore()
        with (
            patch("botcore.tron.monitoring.get_tron_store", return_value=store),
            patch.object(store, "atomic", side_effect=TronRedisUnavailable("private")),
            patch.object(TronGridProvider, "_get", side_effect=[ACCOUNT, TRANSACTIONS]) as fetch,
            patch.object(TronGridProvider, "_post", return_value=RESOURCES),
            self.assertRaisesMessage(CommandError, "Redis") as failure,
        ):
            call_command("monitor_tron", "--once", stdout=StringIO(), stderr=StringIO())
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(fetch.call_count, 2)
        self.assertFalse(TronAddress.objects.filter(last_checked_at__isnull=False).exists())

    def test_continuous_monitor_reloads_switch_interval_endpoint_and_effective_keys(self):
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                BotSettings.objects.update(tron_monitor_enabled=False, tron_poll_interval=120)
            elif len(waits) == 2:
                BotSettings.objects.update(tron_monitor_enabled=True, tron_poll_interval=10, updated_at=timezone.now())
            elif len(waits) == 3:
                BotSettings.objects.update(tron_api_url="https://custom.test/", updated_at=timezone.now())
            elif len(waits) == 4:
                BotSettings.objects.update(tron_api_key="", tron_api_key_env_var="ALT_TRON_KEY", updated_at=timezone.now())
            else:
                raise KeyboardInterrupt

        with (
            patch.dict(os.environ, {"ALT_TRON_KEY": "next,another"}),
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={
                "checked": 1, "updated": 1, "errors": 0,
            }) as poll,
            patch.object(threading.Event, "wait", side_effect=sleep),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(waits, [5, 5, 5, 5, 5])
        first, resumed, moved, rekeyed = [item.args[0] for item in poll.call_args_list]
        self.assertIs(first, resumed)
        self.assertIsNot(first, moved)
        self.assertEqual(moved.api_url, "https://custom.test")
        self.assertEqual(moved.api_keys, ["synthetic"])
        self.assertIsNot(moved, rekeyed)
        self.assertEqual(rekeyed.api_keys, ["next", "another"])

    def test_wait_heartbeat_does_not_refresh_last_sample_result(self):
        # 第 5 秒仅续心跳，第 6 秒完成下一次采样，不能被心跳写入限频吞掉。
        BotSettings.objects.update(tron_poll_interval=6)
        start = timezone.now()
        for errors, state, field in ((0, "running", "last_success_at"), (1, "error", "last_error_at")):
            NetworkHeartbeat.objects.filter(pk="monitor_tron").delete()
            observed = []

            def wait(seconds):
                row = NetworkHeartbeat.objects.get(pk="monitor_tron")
                observed.append((row.state, row.heartbeat_at - start, getattr(row, field) - start))
                if len(observed) == 4:
                    raise KeyboardInterrupt
                clock.return_value += timedelta(seconds=seconds)

            with (
                self.subTest(state=state),
                patch("django.utils.timezone.now", return_value=start) as clock,
                patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={
                    "checked": 1, "updated": 1 - errors, "errors": errors,
                }) as poll,
                patch.object(threading.Event, "wait", side_effect=wait),
            ):
                call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())
                self.assertEqual(poll.call_count, 2)
                self.assertEqual(observed, [
                    (state, timedelta(seconds=beat), timedelta(seconds=result))
                    for beat, result in ((0, 0), (5, 0), (6, 6), (11, 6))
                ])

    def test_continuous_monitor_initially_disabled_waits_until_configured(self):
        BotSettings.objects.update(tron_monitor_enabled=False, tron_api_key="")

        def sleep(seconds):
            if not BotSettings.objects.get().tron_monitor_enabled:
                BotSettings.objects.update(tron_monitor_enabled=True, tron_api_key="synthetic")
                return
            raise KeyboardInterrupt

        with (
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={
                "checked": 0, "updated": 0, "errors": 0,
            }) as poll,
            patch.object(threading.Event, "wait", side_effect=sleep),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())
        poll.assert_called_once()

    def test_local_launcher_skips_disabled_network_but_direct_monitor_refuses_it(self):
        stdout = StringIO()
        with (
            patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "0"}),
            patch.object(local_process_lock, "local_database_process_lock") as lock,
            patch(f"{MONITOR_COMMAND}.network_enabled_strict", return_value=False),
            self.assertNumQueries(0),  # 模拟网络不可用时，不读取密钥或地址。
        ):
            call_command("monitor_tron", "--local-launcher", stdout=stdout)
            self.assertIn("模块管理", stdout.getvalue())
            with self.assertRaises(CommandError):
                call_command("monitor_tron", "--once", stdout=StringIO())
            with self.assertRaises(CommandError):
                call_command("monitor_tron", "--local-launcher", "--once", stdout=StringIO())
            lock.assert_not_called()
        self.open_url.assert_not_called()

    def test_one_pass_managed_and_non_unix_monitors_do_not_take_local_lock(self):
        with (
            patch.object(local_process_lock, "local_database_process_lock") as lock,
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={"checked": 0, "updated": 0, "errors": 0}) as poll,
            patch.object(threading.Event, "wait", side_effect=KeyboardInterrupt),
        ):
            call_command("monitor_tron", "--once", stdout=StringIO())
            with patch.dict(os.environ, {"BOT_DEPLOY_ROOT": "/managed"}):
                call_command("monitor_tron", stdout=StringIO())
            with patch.object(local_process_lock, "fcntl", None):
                call_command("monitor_tron", stdout=StringIO())
            self.assertEqual(poll.call_count, 3)
            lock.assert_not_called()

    def test_database_errors_at_configuration_and_poll_retry_then_recover(self):
        settings = BotSettings.objects.get()
        provider = TronGridProvider("https://example.test", "synthetic")
        stderr = StringIO()
        with (
            patch(f"{MONITOR_COMMAND}.connection") as db,
            patch(f"{MONITOR_COMMAND}.close_old_connections") as recycle,
            patch(f"{MONITOR_COMMAND}.configure_tron_provider", side_effect=[
                OperationalError("private"), (provider, settings), (provider, settings),
            ]),
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", side_effect=[
                OperationalError("private"), {"checked": 1, "updated": 1, "errors": 0},
            ]) as poll,
            patch.object(threading.Event, "wait", side_effect=[None] * 6 + [KeyboardInterrupt]) as wait,
        ):
            db.in_atomic_block = False
            call_command("monitor_tron", "--local-launcher", stdout=StringIO(), stderr=stderr)
        self.assertEqual(poll.call_count, 2)
        self.assertEqual([item.args[0] for item in wait.call_args_list], [5] * 7)
        self.assertEqual(recycle.call_count, 3)
        self.assertEqual(db.close.call_count, 2)
        self.assertEqual(stderr.getvalue().count("暂时无法读写数据库"), 1)
        self.assertNotIn("private", stderr.getvalue())

    def test_request_network_database_error_retries_monitor_after_provider_check(self):
        stderr = StringIO()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 4:
                raise KeyboardInterrupt

        with (
            patch("botcore.tron.monitoring.get_tron_store", return_value=MemoryTronStore()),
            patch.object(
                TronGridProvider,
                "get_snapshot",
                side_effect=[
                    OperationalError("temporary network switch read failure"),
                    TronSnapshot(balance_sun=1),
                ],
            ) as fetch,
            patch.object(threading.Event, "wait", side_effect=wait),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=stderr)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(waits, [5, 5, 5, 5])
        self.assertIn("暂时无法读写数据库", stderr.getvalue())
        self.assertNotIn("temporary network switch read failure", stderr.getvalue())

    def test_database_errors_in_one_pass_fail_without_leaking_details(self):
        for stage in ("configure_tron_provider", "poll_enabled_addresses"):
            with (
                self.subTest(stage=stage),
                patch(f"{MONITOR_COMMAND}.{stage}", side_effect=OperationalError("private")),
                self.assertRaisesMessage(CommandError, "暂时无法读写数据库") as error,
            ):
                call_command("monitor_tron", "--once", stdout=StringIO())
            self.assertNotIn("private", str(error.exception))

    def test_transient_network_switch_read_retries_without_stopping_monitor(self):
        original_filter = ModuleSwitch.objects.filter
        switch_reads = 0
        waits = []

        def filter_switches(*args, **kwargs):
            nonlocal switch_reads
            if kwargs.get("pk") == "tron":
                switch_reads += 1
                if switch_reads == 2:
                    raise OperationalError("temporary network switch read failure")
            return original_filter(*args, **kwargs)

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 4:
                raise KeyboardInterrupt

        with (
            patch.object(ModuleSwitch.objects, "filter", side_effect=filter_switches),
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={
                "checked": 1, "updated": 1, "errors": 0,
            }) as poll,
            patch.object(threading.Event, "wait", side_effect=wait),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())

        self.assertEqual(switch_reads, 3)
        poll.assert_called_once()
        self.assertEqual(waits, [5, 5, 5, 5])
        heartbeat = NetworkHeartbeat.objects.get(pk="monitor_tron")
        self.assertEqual(heartbeat.state, "stopped")

    def test_local_launcher_enters_retry_loop_after_initial_network_read_error(self):
        original_filter = ModuleSwitch.objects.filter
        switch_reads = 0

        def filter_switches(*args, **kwargs):
            nonlocal switch_reads
            if kwargs.get("pk") == "tron":
                switch_reads += 1
                if switch_reads == 1:
                    raise OperationalError("temporary network switch read failure")
            return original_filter(*args, **kwargs)

        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise KeyboardInterrupt

        with (
            patch.object(ModuleSwitch.objects, "filter", side_effect=filter_switches),
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={
                "checked": 1, "updated": 1, "errors": 0,
            }) as poll,
            patch.object(threading.Event, "wait", side_effect=wait),
        ):
            call_command("monitor_tron", "--local-launcher", stdout=StringIO(), stderr=StringIO())

        self.assertGreaterEqual(switch_reads, 2)
        self.assertEqual(poll.call_count, 2)
        self.assertEqual(waits, [5, 5])

    def test_direct_monitor_enters_retry_loop_after_initial_network_read_error(self):
        original_filter = ModuleSwitch.objects.filter
        switch_reads = 0

        def filter_switches(*args, **kwargs):
            nonlocal switch_reads
            if kwargs.get("pk") == "tron":
                switch_reads += 1
                if switch_reads == 1:
                    raise OperationalError("temporary network switch read failure")
            return original_filter(*args, **kwargs)

        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise KeyboardInterrupt

        with (
            patch.object(local_process_lock, "fcntl", None),
            patch.object(ModuleSwitch.objects, "filter", side_effect=filter_switches),
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", return_value={
                "checked": 1, "updated": 1, "errors": 0,
            }) as poll,
            patch.object(threading.Event, "wait", side_effect=wait),
        ):
            call_command("monitor_tron", stdout=StringIO(), stderr=StringIO())

        self.assertGreaterEqual(switch_reads, 2)
        self.assertEqual(poll.call_count, 2)
        self.assertEqual(waits, [5, 5])

    @skipUnless(local_process_lock.fcntl, "仅 Unix 使用本机进程锁。")
    def test_direct_and_local_monitors_share_lock_and_stop_before_next_address(self):
        TronAddress.objects.create(address=DEFAULT_USDT_CONTRACT)
        waiting = StringIO()
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

        def snapshot(address):
            # 同库启动器等待接管时收到退出信号，不应查询第二次。
            with patch.object(threading.Event, "wait", side_effect=lambda _: signal.raise_signal(signal.SIGTERM)):
                call_command("monitor_tron", "--local-launcher", stdout=StringIO(), stderr=waiting)
            signal.raise_signal(signal.SIGINT)
            return TronSnapshot(balance_sun=10)

        with (
            patch("botcore.tron.monitoring.get_tron_store", return_value=MemoryTronStore()),
            patch.object(TronGridProvider, "get_snapshot", side_effect=snapshot) as fetch,
        ):
            call_command("monitor_tron", stdout=StringIO())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(TronAddress.objects.filter(status=TronAddress.Status.OK).count(), 1)
        self.assertEqual(waiting.getvalue().count("等待接管"), 1)
        for sig, handler in previous.items():
            self.assertIs(signal.getsignal(sig), handler)
        with (
            patch(f"{MONITOR_COMMAND}.poll_enabled_addresses", side_effect=KeyboardInterrupt) as poll,
            patch.object(threading.Event, "wait", side_effect=AssertionError),
        ):
            call_command("monitor_tron", "--local-launcher", stdout=StringIO())
            poll.assert_called_once()
