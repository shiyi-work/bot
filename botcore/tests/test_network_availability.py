"""升级前后的联网行为。所有外部适配器保持隔离。"""

import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import DatabaseError, InterfaceError, OperationalError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from botcore.bot.transport import TelegramBotAPITransport, TelegramNetworkDisabled
from botcore.commerce.auto_recharge import create_recharge_order
from botcore.commerce.recharges import RechargeError, ShopReceivingAddress, ShopRechargeRequest
from botcore.commerce.services import ShopOwner
from botcore.management.commands.supervise_network_workers import worker_commands
from botcore.models import BotSettings, ModuleSwitch, NetworkSwitch, TelegramBot, TelegramUser
from botcore.modules import MODULES, module_enabled, module_states, set_module, set_module_for_operator
from botcore.network import NETWORKS, SERVICE_MODULES, lock_network, network_enabled, network_enabled_strict, network_snapshot
from botcore.network_health import pulse
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.providers import TronGridProvider


ACCOUNT_LOGIN_MODULE = "telegram_account_network"


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class AlwaysOnlineTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_login(get_user_model().objects.create_superuser("network-admin"))
        self.enterContext(patch.dict(os.environ, {f"ENABLE_{k.upper()}_NETWORK": "0" for k in NETWORKS}))

    def test_personal_account_and_bot_polling_have_independent_top_level_switches(self):
        ModuleSwitch.objects.create(key="accounts", enabled=True, version=3)
        # 只有账号记录时，未写入的机器人模块仍按默认值生成状态。
        snapshot = network_snapshot()
        self.assertEqual(snapshot["telegram"], (True, 0))
        self.assertEqual(snapshot["telegram_account"], (True, 3))
        report = self.client.get("/api/runtime-status/").json()
        self.assertEqual({service["key"] for service in report["services"]}, set(NETWORKS))
        self.assertFalse(ModuleSwitch.objects.filter(pk="telegram").exists())

        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertNotIn("run_bot", worker_commands())
        self.assertFalse(network_enabled_strict("telegram"))
        self.assertTrue(network_enabled_strict("telegram_account"))
        self.assertTrue(self.client.get("/api/telegram-accounts/runtime-status/").json()["network_enabled"])
        self.assertTrue(set_module("accounts", enabled=False, version=3))
        self.assertFalse(network_enabled_strict("telegram_account"))
        self.assertTrue(set_module("telegram", enabled=True, version=1))
        self.assertIn("run_bot", worker_commands())
        self.assertEqual(network_snapshot()["telegram_account"], (False, 4))

    def test_service_owners_are_top_level_and_match_effective_states(self):
        # 网络调用和写事务只复核所属顶层开关。新增服务若有上级，必须先调整读取和加锁约定。
        for service in NETWORKS:
            self.assertFalse(MODULES[SERVICE_MODULES.get(service, service)].requires, service)
        for key in ("broadcasts", "private_notices"):
            ModuleSwitch.objects.create(key=key, enabled=True, version=1)
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        states = {row["key"]: row for row in module_states()}
        self.assertTrue(states["broadcasts"]["enabled"])
        self.assertFalse(states["broadcasts"]["effective"])
        self.assertFalse(module_enabled("private_messages"))
        self.assertTrue(network_enabled("private_notice"))
        self.assertNotIn("process_private_messages", worker_commands())
        self.assertIn("deliver_private_notices", worker_commands())
        self.assertTrue(set_module("private_notices", enabled=False, version=1))
        self.assertFalse(network_enabled("private_notice"))
        self.assertNotIn("deliver_private_notices", worker_commands())
        for service, (effective, _) in network_snapshot().items():
            self.assertEqual(network_enabled_strict(service), effective, service)

    def test_unconfigured_modules_use_the_same_defaults_after_a_legacy_network_pause(self):
        # 全部历史环境值已在 setUp 中关闭。升级不再继承旧许可，但保留业务模块的独立默认值。
        routes = set(NETWORKS) - {"aws_lightsail"}
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    NetworkSwitch.objects.bulk_create([
                        NetworkSwitch(key=name, enabled=False, version=6) for name in NETWORKS
                    ])
                self.assertFalse(ModuleSwitch.objects.exists())
                for environment in ("", "production"):
                    with override_settings(DJANGO_ENV=environment):
                        self.assertEqual({name for name in NETWORKS if network_enabled_strict(name)}, routes)
                        self.assertEqual({name for name, (enabled, _) in network_snapshot().items() if enabled}, routes)
                self.assertFalse(ModuleSwitch.objects.exists())
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertFalse(network_enabled_strict("telegram"))
        self.assertEqual(NetworkSwitch.objects.filter(enabled=False, version=6).count(), len(NETWORKS))

    @override_settings(ENABLE_PRICE_888_NETWORK=False, ENABLE_AWS_LIGHTSAIL_NETWORK=False)
    def test_legacy_settings_and_environment_cannot_override_business_modules(self):
        # setUp 同时关闭了旧环境变量。这里还模拟 Django 已加载旧设置的情况。
        self.assertTrue(network_enabled("price_888"))
        self.assertFalse(network_enabled("aws_lightsail"))
        self.assertTrue(set_module("lightsail", enabled=True, version=0))
        self.assertTrue(network_enabled("aws_lightsail"))
        self.assertTrue(set_module("price_888", enabled=False, version=0))
        self.assertTrue(set_module("lightsail", enabled=False, version=1))
        # 反向验证旧配置也不能重新打开已停用的业务模块。
        with (
            override_settings(ENABLE_PRICE_888_NETWORK=True, ENABLE_AWS_LIGHTSAIL_NETWORK=True),
            patch.dict(os.environ, ENABLE_PRICE_888_NETWORK="1", ENABLE_AWS_LIGHTSAIL_NETWORK="1"),
        ):
            self.assertFalse(network_enabled("price_888"))
            self.assertFalse(network_enabled("aws_lightsail"))

    def test_lost_connection_does_not_fall_back_to_default_enabled(self):
        with patch.object(ModuleSwitch.objects, "filter", side_effect=InterfaceError("unavailable")):
            self.assertFalse(network_enabled("telegram"))
            with self.assertRaises(InterfaceError):
                network_enabled_strict("telegram")

    def test_all_known_routes_are_open_for_fresh_and_upgraded_instances(self):
        self.assertFalse(module_enabled("lightsail"))
        self.assertTrue(set_module("lightsail", enabled=True, version=0))
        for old, environment in ((False, ""), (True, ""), (True, "production")):
            with (
                self.subTest(old=old, environment=environment),
                override_settings(DJANGO_ENV=environment),
                transaction.atomic(),
            ):
                self.assertEqual(list(ModuleSwitch.objects.values_list("key", "enabled", "version")), [
                    ("lightsail", True, 1),
                ])
                self.assertFalse(NetworkSwitch.objects.exists())
                if old:
                    for key in NETWORKS:
                        NetworkSwitch.objects.create(key=key, enabled=False, version=3)
                    ModuleSwitch.objects.create(key=ACCOUNT_LOGIN_MODULE, enabled=False, version=7)
                self.assertTrue(module_enabled("accounts"))
                snapshot = network_snapshot()
                self.assertEqual(set(snapshot), NETWORKS.keys())
                for key in NETWORKS:
                    self.assertTrue(snapshot[key][0], key)
                    self.assertTrue(network_enabled(key))
                    self.assertTrue(network_enabled_strict(key))
                    self.assertTrue(lock_network(key))
                report = self.client.get("/api/runtime-status/").json()
                self.assertNotIn("networks", report)
                self.assertNotIn("can_manage", report)
                self.assertEqual({s["key"] for s in report["services"]}, set(NETWORKS))
                self.assertTrue(all("enabled" not in s and "switchable" not in s for s in report["services"]))
                self.assertTrue(self.client.get("/api/telegram-accounts/runtime-status/").json()["network_enabled"])
                self.assertFalse(report["broadcast_ready"])
                self.assertFalse(report["recharge_ready"])
                self.assertFalse(network_enabled("unknown"))
                desired = worker_commands()
                self.assertTrue({"run_bot", "scan_tron_blocks", "deliver_tron_notifications"} <= desired)
                self.assertEqual(desired, worker_commands(local_launcher=True, loopback_web=True))
                self.assertEqual(desired, worker_commands(local_launcher=True, with_tron_notifications=True))
                self.assertCountEqual(
                    NetworkSwitch.objects.values_list("key", "enabled", "version"),
                    [(key, False, 3) for key in NETWORKS] if old else [],
                )
                if old:
                    self.assertTrue(ModuleSwitch.objects.filter(pk=ACCOUNT_LOGIN_MODULE, enabled=False, version=7).exists())
                # MySQL 首次加锁会创建版本零行。下一个场景必须从同样的空配置开始。
                transaction.set_rollback(True)

    def test_stale_clients_cannot_change_network_through_any_route(self):
        for key in (*NETWORKS, ACCOUNT_LOGIN_MODULE):
            for enabled in (True, False):
                with self.subTest(key=key, enabled=enabled):
                    res = self.client.patch(f"/api/network-controls/{key}/", {
                        "enabled": enabled, "version": 0,
                    }, format="json")
                    self.assertEqual(res.status_code, 404)
        response = self.client.patch(f"/api/modules/{ACCOUNT_LOGIN_MODULE}/", {
            "enabled": False, "version": 0,
        }, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get("/api/network-controls/").status_code, 404)
        self.assertFalse(NetworkSwitch.objects.exists())
        self.assertFalse(ModuleSwitch.objects.exists())

    def test_fresh_and_legacy_databases_use_only_business_modules_for_transport_calls(self):
        # 2.7.9 起旧网络许可只供回退。假 HTTP 层分别统计机器人身份查询和只读区块查询。
        bot = TelegramBotAPITransport("17:offline")
        chain = TronGridProvider("https://example.test", "synthetic")
        for legacy in (None, False, True):
            with self.subTest(legacy=legacy), patch("urllib.request.urlopen") as send:
                if legacy is not None:
                    for key in ("telegram", "tron"):
                        NetworkSwitch.objects.update_or_create(
                            pk=key, defaults={"enabled": legacy, "version": 4},
                        )
                self.assertTrue({"run_bot", "scan_tron_blocks"} <= worker_commands())
                send.side_effect = [
                    BytesIO(b'{"ok":true,"result":{"id":17,"is_bot":true,"first_name":"Test"}}'),
                    BytesIO(b'{"block_header":{"raw_data":{"number":42}}}'),
                ]
                self.assertEqual(bot.get_me().telegram_id, 17)
                self.assertEqual(chain.get_scan_tip(), (42, None))
                self.assertEqual(send.call_count, 2)
        for key in ("telegram", "tron"):
            self.assertTrue(set_module(key, enabled=False, version=0))
        with patch("urllib.request.urlopen") as send:
            with self.assertRaises(TelegramNetworkDisabled):
                bot.get_me()
            with self.assertRaises(OSError):
                chain.get_scan_tip()
            send.assert_not_called()

    def test_business_module_shutdown_still_blocks_work_and_login(self):
        self.assertTrue(set_module("accounts", enabled=False, version=0))
        self.assertFalse(module_enabled("accounts"))
        self.assertNotIn(ACCOUNT_LOGIN_MODULE, {row["key"] for row in module_states()})
        self.assertEqual(self.client.get("/api/telegram-accounts/runtime-status/").status_code, 403)
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertTrue(set_module("tron", enabled=False, version=0))
        self.assertTrue(worker_commands().isdisjoint({
            "run_bot", "process_private_messages", "deliver_tron_notifications", "scan_tron_blocks", "monitor_tron",
        }))

    def test_first_save_claims_version_zero_once_and_audits_an_addition(self):
        # 首次保存既可能直接插入，也可能接管业务事务创建的版本零锁行。
        self.assertFalse(ModuleSwitch.objects.filter(pk="telegram").exists())
        ModuleSwitch.objects.create(key="tron", version=0, enabled=True)
        for key in ("telegram", "tron"):
            with self.subTest(key=key):
                path = f"/api/modules/{key}/"
                saved = self.client.patch(path, {"enabled": False, "version": 0}, format="json")
                self.assertEqual(saved.status_code, 200)
                row = next(item for item in saved.json()["modules"] if item["key"] == key)
                self.assertEqual((row["enabled"], row["version"]), (False, 1))
                self.assertEqual(ModuleSwitch.objects.get(pk=key).version, 1)
                stale = self.client.patch(path, {"enabled": True, "version": 0}, format="json")
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(stale.json()["code"], "module_conflict")
                self.assertFalse(network_enabled(key))
                self.assertEqual(ModuleSwitch.objects.get(pk=key).version, 1)
                entry = LogEntry.objects.get(object_id=key)
                self.assertEqual(entry.action_flag, ADDITION)
                self.assertIn("版本 0 → 1", entry.change_message)


class ModuleRollbackCheckTests(TestCase):
    def check_versions(self):
        output = StringIO()
        call_command("check_module_rollback", stdout=output)
        return output.getvalue()

    def test_preflight_is_read_only_until_the_operator_confirms_each_version_zero_choice(self):
        admin = get_user_model().objects.create_superuser("rollback-operator")
        self.assertIn("未发现版本 0", self.check_versions())
        self.assertFalse(ModuleSwitch.objects.exists())
        ModuleSwitch.objects.create(key="telegram", enabled=True, version=0)
        ModuleSwitch.objects.create(key="tron", enabled=False, version=0)
        NetworkSwitch.objects.create(key="telegram", enabled=False, version=0)
        for _ in range(2):
            with self.assertRaisesMessage(CommandError, "telegram、tron"):
                self.check_versions()
        self.assertEqual(ModuleSwitch.objects.filter(version=0).count(), 2)
        self.assertFalse(LogEntry.objects.exists())
        for key, enabled in (("telegram", True), ("tron", False)):
            self.assertTrue(set_module_for_operator(key, enabled=enabled, version=0, operator_id=admin.pk))
            self.assertFalse(set_module_for_operator(key, enabled=not enabled, version=0, operator_id=admin.pk))
            if key == "telegram":
                with self.assertRaisesMessage(CommandError, "发现 1 条版本 0"):
                    self.check_versions()
        self.assertIn("未发现版本 0", self.check_versions())
        self.assertEqual(LogEntry.objects.count(), 2)
        self.assertTrue(ModuleSwitch.objects.filter(pk="tron", enabled=False, version=1).exists())
        self.assertTrue(NetworkSwitch.objects.filter(pk="telegram", enabled=False, version=0).exists())

    def test_unknown_keys_and_unreadable_storage_fail_closed_without_raw_values(self):
        ModuleSwitch.objects.create(key="unexpected-fixture-key", enabled=False, version=0)
        with self.assertRaisesMessage(CommandError, "未知模块") as unknown:
            self.check_versions()
        self.assertNotIn("unexpected-fixture-key", str(unknown.exception))
        with patch.object(ModuleSwitch.objects, "filter", side_effect=DatabaseError("private-db-detail")):
            with self.assertRaisesMessage(CommandError, "停止回退") as failure:
                self.check_versions()
        self.assertNotIn("private-db-detail", str(failure.exception))


@skipUnless(connection.vendor == "mysql", "需要 MySQL READ COMMITTED 下的独立连接和行锁。")
@override_settings(TRON_REDIS_URL="redis://isolated.invalid")
class FirstModuleWriteTests(TransactionTestCase):
    def test_two_first_saves_of_a_business_placeholder_commit_one_choice_and_one_audit(self):
        with transaction.atomic():
            self.assertTrue(lock_network("tron"))
        self.assertEqual(ModuleSwitch.objects.values_list("enabled", "version").get(pk="tron"), (True, 0))
        admins = [get_user_model().objects.create_superuser(f"first-save-{n}").pk for n in range(2)]
        ready = Barrier(2, timeout=15)

        def save(index):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT CONNECTION_ID()")
                    identity, = cursor.fetchone()
                ready.wait()
                result = set_module_for_operator("tron", enabled=bool(index), version=0, operator_id=admins[index])
                return identity, result
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = list(pool.map(save, range(2), timeout=30))
        self.assertNotEqual(calls[0][0], calls[1][0])
        winners = [n for n, (_, saved) in enumerate(calls) if saved]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        self.assertEqual(ModuleSwitch.objects.values_list("enabled", "version").get(pk="tron"), (bool(winner), 1))
        entry = LogEntry.objects.get(object_id="tron")
        self.assertEqual((entry.user_id, entry.action_flag), (admins[winner], ADDITION))

    def _race_first_writers(self, operation):
        inserting = Barrier(3, timeout=15)

        def writer(index):
            waited = False

            def together(execute, sql, params, many, context):
                nonlocal waited
                if not waited and sql.lstrip().upper().startswith("INSERT") and ModuleSwitch._meta.db_table in sql:
                    # 三个连接都准备好首次写入后再放行，覆盖缺行时的主键争用。
                    waited = True
                    inserting.wait()
                return execute(sql, params, many, context)

            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET SESSION innodb_lock_wait_timeout = 5")
                    cursor.execute("SELECT CONNECTION_ID()")
                    identity, = cursor.fetchone()
                with connection.execute_wrapper(together), transaction.atomic():
                    result = operation(index)
                self.assertTrue(waited)
                return identity, result
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(writer, range(3), timeout=30))
        self.assertEqual(len({ident for ident, _ in results}), 3)
        return [value for _, value in results]

    def test_three_concurrent_first_business_writes_preserve_the_default_and_saved_value(self):
        self.assertFalse(ModuleSwitch.objects.filter(pk="tron").exists())
        results = self._race_first_writers(lambda _: lock_network("tron"))
        self.assertEqual(results, [True] * 3)
        switch = ModuleSwitch.objects.filter(pk="tron").values_list("enabled", "version")
        self.assertEqual(list(switch), [(True, 0)])
        self.assertTrue(set_module("tron", enabled=False, version=0))
        with transaction.atomic():
            self.assertFalse(lock_network("tron"))
        self.assertEqual(switch.get(), (False, 1))

    def test_three_first_saves_have_exactly_one_winner(self):
        choices = [True, False, True]
        saved = self._race_first_writers(lambda n: set_module("tron", enabled=choices[n], version=0))
        self.assertEqual(saved.count(True), 1)
        self.assertEqual(
            ModuleSwitch.objects.values_list("enabled", "version").get(pk="tron"),
            (choices[saved.index(True)], 1),
        )

    def test_first_business_lock_and_two_operator_pauses_preserve_the_pause_and_one_audit(self):
        operators = [get_user_model().objects.create_superuser(f"operator-{n}").pk for n in range(2)]

        def write(index):
            if index == 2:
                return lock_network("tron")
            return set_module_for_operator("tron", enabled=False, version=0, operator_id=operators[index])

        first, second, available = self._race_first_writers(write)
        self.assertIsInstance(available, bool)
        self.assertNotEqual(first, second)
        self.assertEqual(ModuleSwitch.objects.values_list("enabled", "version").get(pk="tron"), (False, 1))
        entry = LogEntry.objects.get(object_id="tron")
        self.assertEqual((entry.user_id, entry.action_flag), (operators[0 if first else 1], ADDITION))

    def test_first_pause_serializes_with_new_recharge_and_next_order_is_refused(self):
        admin = get_user_model().objects.create_superuser("module-operator")
        bot = TelegramBot.objects.create(name="测试", telegram_id=101, enabled=True)
        buyer = TelegramUser.objects.create(telegram_id=201)
        owner = ShopOwner(bot.pk, bot.telegram_id, buyer.telegram_id)
        address = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
        ShopReceivingAddress.objects.create(bot=bot, telegram_bot_id=101, address=address)
        BotSettings.objects.update_or_create(singleton_key=1, defaults={"tron_api_key": "synthetic"})
        self.enterContext(patch("botcore.tron.redis_store.get_tron_store", return_value=MemoryTronStore()))
        pulse("scan_tron_blocks")
        pulse("recharge")
        self.assertFalse(ModuleSwitch.objects.filter(pk="tron").exists())

        def order():
            return create_recharge_order(owner, currency="TRX", amount_text="1", expected_address=address)

        def pause():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")
                return set_module_for_operator("tron", enabled=False, version=0, operator_id=admin.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            # 等待 MySQL 明确反馈锁超时，避免依赖线程调度和固定休眠时间。
            with transaction.atomic():
                order()
                with self.assertRaises(OperationalError) as blocked:
                    pool.submit(pause).result(timeout=20)
                self.assertEqual(blocked.exception.args[0], 1205)
            with self.assertRaisesMessage(CommandError, "tron"):
                call_command("check_module_rollback", stdout=StringIO())
            self.assertTrue(pool.submit(pause).result(timeout=20))
        call_command("check_module_rollback", stdout=StringIO())
        self.assertFalse(network_enabled("tron"))
        with self.assertRaisesMessage(RechargeError, "请勿转账"):
            order()
        self.assertEqual(ShopRechargeRequest.objects.count(), 1)
        self.assertEqual(LogEntry.objects.get(object_id="tron").action_flag, ADDITION)
