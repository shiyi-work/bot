"""网络开关和心跳表的升级与回退保护。"""

from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone


class NetworkMigrationTests(TransactionTestCase):
    previous = [("botcore", "0059_shop_balance_adjustments")]
    current = [("botcore", "0060_network_controls")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        MigrationExecutor(connection).migrate(self.previous)
        apps = MigrationExecutor(connection).migrate(self.current).apps
        self.switches = apps.get_model("botcore", "NetworkSwitch").objects
        self.heartbeats = apps.get_model("botcore", "NetworkHeartbeat").objects

    def assert_rollback_blocked(self):
        with CaptureQueriesContext(connection) as queries, self.assertRaisesRegex(IrreversibleError, "网络"):
            MigrationExecutor(connection).migrate(self.previous)
        for query in queries:
            self.assertNotRegex(query["sql"], r"(?i)^\s*(ALTER|DROP|CREATE|RENAME)\b")
        self.assertEqual(MigrationExecutor(connection).migration_plan(self.current), [])

    def test_empty_upgrade_can_roll_back_and_reapply(self):
        self.assertFalse(self.switches.exists())
        self.assertFalse(self.heartbeats.exists())
        self.switches.create(key="telegram", enabled=False, version=0)
        self.heartbeats.create(key="supervisor", state="running", reason="", generation="test", heartbeat_at=timezone.now())
        MigrationExecutor(connection).migrate(self.previous)
        MigrationExecutor(connection).migrate(self.current)
        self.assertFalse(self.switches.exists())
        self.assertFalse(self.heartbeats.exists())

    def test_explicit_network_decision_blocks_rollback(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                row = self.switches.create(key="tron", enabled=enabled, version=1)
                self.assert_rollback_blocked()
                row.refresh_from_db()
                self.assertEqual((row.enabled, row.version), (enabled, 1))
                row.delete()
