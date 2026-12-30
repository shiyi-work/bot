"""动态网络任务调度。子命令一律用替身，进程接管测试也只读写临时目录。"""

import os
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock, call, patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from botcore import local_process_lock
from botcore.crypto import encrypt_text
from botcore.management.commands import supervise_network_workers as supervisor
from botcore.models import (
    BarkBinding, BarkPersonalNotice, ModuleSwitch, NetworkHeartbeat, NetworkSwitch,
    PrivateSupportTask, SupportReplyLink, TelegramBot, TelegramUser,
)
from botcore.modules import module_snapshot, set_module
from botcore.network_health import TTL, broadcast_ready, generation, pulse
from botcore.network_worker_group import worker_groups_supported
from botcore.private_notices.models import NoticeChannel, PrivateConnection, PrivateDelivery


TELEGRAM = {"run_bot", "process_private_messages", "deliver_tron_notifications"}
TRON = {"scan_tron_blocks", "monitor_tron"}
FROZEN = "monitor_freeze_sources"
BARK = "deliver_bark_notifications"
NOTICE = "deliver_private_notices"
LEGACY_NETWORK_DENIALS = {
    f"ENABLE_{key}_NETWORK": "0" for key in (
        "TELEGRAM", "TELEGRAM_ACCOUNT", "TRON", "BARK", "PRIVATE_NOTICE", "PRICE_888", "USDT_PRICE", "AWS_LIGHTSAIL",
    )
}


class WorkerPlanTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, LEGACY_NETWORK_DENIALS))

    def test_all_launchers_schedule_the_same_workers_despite_legacy_denials(self):
        # 这里只判断模块要求的常驻任务。凭据、节点或接收者缺失时由各任务报告等待状态。
        expected = TELEGRAM | TRON | {BARK, NOTICE, FROZEN}
        self.assertEqual(supervisor.worker_commands(), expected)
        NetworkSwitch.objects.create(key="telegram", enabled=False, version=2)
        for args in ({}, {"loopback_web": True}, {"with_bot": True}, {"with_tron_notifications": True}):
            with self.subTest(args=args):
                self.assertEqual(supervisor.worker_commands(local_launcher=True, **args), expected)
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertEqual(supervisor.worker_commands(), expected - TELEGRAM)

    def test_shared_queues_stop_only_after_the_last_consumer_is_disabled(self):
        # 本例先保留默认开启的轮询，逐个验证共享队列，最后单独验证父模块关闭。
        self.assertFalse(ModuleSwitch.objects.filter(pk="telegram").exists())
        NetworkSwitch.objects.create(key="telegram", enabled=True)
        self.assertTrue(set_module("broadcasts", enabled=False, version=0))
        self.assertEqual(supervisor.worker_commands() & TELEGRAM, TELEGRAM)
        for key in ("support", "price_888", "tron", "subscriptions"):
            self.assertTrue(set_module(key, enabled=False, version=0))
        self.assertEqual(supervisor.worker_commands() & TELEGRAM, {"run_bot"})
        for key in ("support", "price_888", "broadcasts", "tron", "subscriptions"):
            with self.subTest(reopened=key):
                self.assertTrue(set_module(key, enabled=True, version=1))
                expected = TELEGRAM if key == "tron" else {"run_bot", "process_private_messages"}
                self.assertEqual(supervisor.worker_commands() & TELEGRAM, expected)
                self.assertTrue(set_module(key, enabled=False, version=2))
                self.assertEqual(supervisor.worker_commands() & TELEGRAM, {"run_bot"})
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertTrue(set_module("support", enabled=True, version=3))
        self.assertFalse(supervisor.worker_commands() & TELEGRAM)

    def test_optional_workers_and_independent_freeze_sources_obey_module_switches(self):
        # 关闭轮询时仍应保留独立任务。最后重新开启，检查恢复的范围。
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        NetworkSwitch.objects.bulk_create([
            NetworkSwitch(key=key, enabled=True) for key in ("tron", "bark", "private_notice", "telegram_account")
        ])
        with patch.object(supervisor, "pending_url", return_value="") as pending:
            expected = TRON | {BARK, NOTICE, FROZEN}
            self.assertEqual(supervisor.worker_commands(), expected)
            for key, removed in (("accounts", {FROZEN}), ("tron", TRON | {FROZEN}),
                                 ("private_notices", {NOTICE}), ("bark", {BARK})):
                with self.subTest(module=key):
                    self.assertTrue(set_module(key, enabled=False, version=0))
                    self.assertEqual(supervisor.worker_commands(), expected - removed)
                    self.assertTrue(set_module(key, enabled=True, version=1))
                    self.assertEqual(supervisor.worker_commands(), expected)
            pending.return_value = "https://node.invalid"
            self.assertTrue(set_module("accounts", enabled=False, version=2))
            self.assertEqual(supervisor.worker_commands(), expected)
            self.assertTrue(set_module("tron", enabled=False, version=2))
            self.assertEqual(supervisor.worker_commands(), {BARK, NOTICE})
            self.assertTrue(set_module("telegram", enabled=True, version=1))
            self.assertEqual(supervisor.worker_commands(), {BARK, NOTICE, "run_bot", "process_private_messages"})

    def test_independent_workers_and_late_freeze_node_configuration(self):
        self.assertTrue(set_module("telegram", enabled=False, version=0))
        self.assertTrue(set_module("accounts", enabled=False, version=0))
        with patch.object(supervisor, "pending_url", return_value="") as pending:
            self.assertEqual(supervisor.worker_commands(), TRON | {BARK, NOTICE})
            pending.return_value = "https://node.invalid"
            self.assertEqual(supervisor.worker_commands(), TRON | {BARK, NOTICE, FROZEN})
            pending.return_value = ""
            self.assertTrue(set_module("accounts", enabled=True, version=1))
            self.assertEqual(supervisor.worker_commands(), TRON | {BARK, NOTICE, FROZEN})
            self.assertTrue(set_module("tron", enabled=False, version=0))
            self.assertEqual(supervisor.worker_commands(), {BARK, NOTICE})

    def test_supervisor_invalidates_previous_worker_pulses_but_never_reports_success_for_children(self):
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        child = Mock()
        child.poll.return_value = None
        pulse("recharge")
        with patch.object(pool, "_spawn", return_value=child):
            pool.reconcile({"scan_tron_blocks"})
            self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "waiting")
            self.assertIsNone(NetworkHeartbeat.objects.get(pk="scan_tron_blocks").last_success_at)
            child.poll.return_value = 2
            pool.reconcile({"scan_tron_blocks"})
            self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "error")
            pool.reconcile(set())
            self.assertEqual(NetworkHeartbeat.objects.get(pk="recharge").state, "stopped")
            self.assertFalse(pool.retry_at)


class SupervisorPlatformTests(SimpleTestCase):
    def test_missing_unix_support_rejected_before_lock_or_launch(self):
        for module, name in ((local_process_lock, "fcntl"), (select, "poll"), (os, "killpg")):
            with (
                self.subTest(missing=name),
                patch.object(module, name, None, create=True),
                patch.object(local_process_lock, "local_database_process_lock") as lock,
                patch.object(subprocess, "Popen") as launch,
            ):
                lock.return_value.__enter__.return_value = False
                with self.assertRaisesRegex(CommandError, "Unix"):
                    call_command("supervise_network_workers")
                lock.assert_not_called()
                if module is not local_process_lock:
                    with self.assertRaisesRegex(OSError, "Unix"):
                        supervisor.NetworkWorkerGroup([sys.executable], cwd=Path.cwd())
                launch.assert_not_called()


class WorkerPoolTests(SimpleTestCase):
    def setUp(self):
        self.pulse = self.enterContext(patch.object(supervisor, "pulse"))
        self.prepare = self.enterContext(patch.object(supervisor, "prepare_worker_start"))
        self.clock = self.enterContext(patch.object(supervisor, "monotonic", return_value=100))
        self.spawn = self.enterContext(patch.object(supervisor, "NetworkWorkerGroup"))
        self.pool = supervisor.WorkerPool(Mock(), local_launcher=True, verbosity=2)

    def test_only_changed_workers_stop_and_reenable_waits_for_exit(self):
        bark, scanner, replacement = Mock(), Mock(), Mock()
        bark.poll.return_value = scanner.poll.return_value = replacement.poll.return_value = None
        self.spawn.side_effect = [bark, scanner, replacement]
        self.pool.reconcile({BARK, "scan_tron_blocks"})
        self.pool.reconcile({"scan_tron_blocks"})
        self.assertEqual(bark.terminate.call_count, 1)
        self.clock.return_value += supervisor.STOP_SECONDS
        self.pool.reconcile({BARK, "scan_tron_blocks"})
        bark.kill.assert_called_once()
        self.assertEqual(self.spawn.call_count, 2)
        bark.poll.return_value = 1
        self.pool.reconcile({BARK, "scan_tron_blocks"})
        self.assertIs(self.pool.children[BARK], replacement)
        scanner.terminate.assert_not_called()
        scanner.kill.assert_not_called()
        self.assertIn(call("bark_listener", state="stopped", reason=""), self.pulse.call_args_list)
        self.assertIn(call("bark_monitor", state="stopped", reason=""), self.pulse.call_args_list)

    def test_failed_launch_and_command_exit_back_off_without_affecting_other_workers(self):
        exited, running, retried, recovered = Mock(), Mock(), Mock(), Mock()
        exited.poll.return_value = 78
        running.poll.return_value = retried.poll.return_value = recovered.poll.return_value = None
        self.spawn.side_effect = [OSError("sensitive"), running, exited, retried, recovered]
        desired = {BARK, NOTICE, FROZEN}
        self.pool.reconcile(desired)
        self.pool.reconcile(desired)
        self.assertEqual(set(self.pool.children), {NOTICE})
        self.assertEqual(self.spawn.call_count, 3)
        self.assertNotIn("sensitive", str(self.pool.emit.mock_calls))
        self.clock.return_value += supervisor.RETRY_SECONDS
        self.pool.reconcile(desired)
        self.assertEqual(set(self.pool.children), desired)
        self.assertIs(self.pool.children[NOTICE], running)
        self.assertEqual(self.spawn.call_count, 5)

    def test_all_workers_share_one_shutdown_deadline(self):
        stuck, other = Mock(), Mock()
        stuck.poll.return_value = other.poll.return_value = None
        stuck.wait.side_effect = [subprocess.TimeoutExpired("test", 1), 0]
        self.spawn.side_effect = [stuck, other]
        self.pool.reconcile({BARK, NOTICE})
        self.clock.side_effect = [3, 4, 10]
        self.pool.close()
        stuck.terminate.assert_called_once()
        other.terminate.assert_called_once()
        self.assertEqual(stuck.wait.call_args_list, [call(timeout=supervisor.STOP_SECONDS - 1), call()])
        stuck.kill.assert_called_once()
        other.wait.assert_called_once_with(timeout=supervisor.STOP_SECONDS - 7)
        self.assertFalse(self.pool.children)

    def test_stop_signal_while_starting_prevents_other_children(self):
        self.prepare.side_effect = lambda *args: self.pool.stop.set()
        self.pool.reconcile(TELEGRAM)
        self.spawn.assert_not_called()

    def test_failed_cleaner_start_does_not_stop_a_healthy_worker(self):
        self.spawn.return_value.poll.return_value = None
        self.pool.reconcile({BARK})
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("busy")):
            self.pool.prune_stopped()
        self.assertIsNone(self.pool.cleaner)
        self.spawn.return_value.terminate.assert_not_called()
        self.pool.close()

    def test_database_outage_stops_work_and_recovery_rereads_permissions(self):
        stop = threading.Event()
        remainder = iter([False, False, True])
        original, replacement = Mock(), Mock()
        original.poll.side_effect = [None, 0]
        replacement.poll.return_value = None
        self.spawn.side_effect = [original, replacement]
        command = supervisor.Command(stdout=StringIO(), stderr=StringIO())

        def tick(_):
            if next(remainder):
                stop.set()

        with (
            patch.object(stop, "wait", side_effect=tick),
            patch.object(supervisor, "worker_commands", side_effect=[{BARK}, OperationalError("private"), {BARK}]),
            patch.object(supervisor, "close_old_connections"),
            patch.object(supervisor.WorkerPool, "prune_stopped"),
            patch.object(supervisor.connections, "close_all"),
        ):
            command._run(stop, 1, local_launcher=False)
        original.terminate.assert_called_once()
        replacement.terminate.assert_called_once()
        self.assertEqual(self.spawn.call_count, 2)
        self.assertNotIn("private", command.stderr.getvalue())
        self.pulse.assert_any_call("supervisor", state="error", reason="database_error")
        self.pulse.assert_called_with("supervisor", state="stopped")

    def test_an_inactive_cleanup_failure_is_isolated_and_running_workers_own_their_cleanup(self):
        failing, other, online = Mock(side_effect=OperationalError("private")), Mock(), Mock()
        self.pool.children[BARK] = Mock()
        with patch.object(supervisor, "LOCAL_CLEANUPS", {BARK: (online,), NOTICE: (failing, other)}):
            self.pool.prune_stopped()
            self.pool.cleaner.join(5)
            self.pool.prune_stopped()
            self.assertEqual(other.call_count, 1)
            self.clock.return_value += supervisor.PRUNE_SECONDS
            self.pool.prune_stopped()
            self.pool.cleaner.join(5)
        online.assert_not_called()
        self.assertEqual(failing.call_count, 2)
        self.assertEqual(other.call_count, 2)
        self.assertNotIn("private", str(self.pool.emit.mock_calls).replace(NOTICE, ""))


class OfflineRetentionTests(TransactionTestCase):
    def test_networks_off_expire_previews_and_old_support_history_but_keep_queued_and_leased_work(self):
        now = timezone.now()
        bot = TelegramBot.objects.create(name="通知", enabled=True, telegram_id=42)
        user = TelegramUser.objects.create(telegram_id=123)
        device = BarkBinding.objects.create(
            bot=bot, user=user, telegram_bot_id=42, device_key="synthetic-bark-target",
        )
        preview = BarkPersonalNotice.objects.create(
            binding=device, version=device.version, received_at=now - timedelta(hours=1),
            message_id=1, private_preview=encrypt_text("合成预览"),
        )
        owner = PrivateConnection.objects.create(
            bot=bot, owner_id=123, telegram_bot_id=42, connection_hash="a" * 64, active=True,
        )
        route = NoticeChannel.objects.create(
            connection=owner, channel="webhook", enabled=True, enabled_at=now, target=encrypt_text("synthetic"),
        )
        notice = dict(route=route, revision=route.revision, body=encrypt_text("合成私聊"), created_at=now - timedelta(hours=2))
        expired = PrivateDelivery.objects.create(**notice)
        leased = PrivateDelivery.objects.create(**notice, lease_id=uuid4(), lease_until=now + timedelta(minutes=1))
        support = dict(bot=bot, telegram_bot_id=42, kind="forward", chat_id=123)
        complete = PrivateSupportTask.objects.create(
            **support, receipt_id=1, status="sent", finished_at=now - timedelta(days=8),
        )
        pending = PrivateSupportTask.objects.create(**support, receipt_id=2)
        SupportReplyLink.objects.create(
            bot=bot, telegram_bot_id=42, admin_chat_id=123, admin_message_id=1,
            user_chat_id=456, user_message_id=1, expires_at=now - timedelta(days=1), forward_task=complete,
        )
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        with patch.object(pool, "_spawn", side_effect=AssertionError("停网时不可启动投递")):
            pool.reconcile(set())
            pool.prune_stopped()
            pool.close()
        preview.refresh_from_db()
        self.assertIsNone(preview.private_preview)
        self.assertIsNone(preview.next_attempt_at)
        expired.refresh_from_db()
        self.assertEqual((expired.body, expired.status), ("", "cancelled"))
        lease = leased.lease_id
        leased.refresh_from_db()
        self.assertEqual((leased.body, leased.lease_id), (notice["body"], lease))
        self.assertFalse(SupportReplyLink.objects.exists())
        self.assertEqual(PrivateSupportTask.objects.get(), pending)


# 使用真实管理命令、独立 SQLite 和同库文件锁，仅将子命令替换为记录启停的临时脚本。
SUPERVISOR_FIXTURE = """
import sys
from pathlib import Path
import django
django.setup()
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from botcore import local_process_lock
from botcore.models import ModuleSwitch, NetworkHeartbeat, NetworkSwitch

settings.BASE_DIR = local_process_lock._LOCK_DIRECTORY = Path(sys.argv[1])
if sys.argv[2] == 'first':
    with connection.schema_editor() as schema:
        schema.create_model(NetworkSwitch)
        schema.create_model(NetworkHeartbeat)
        schema.create_model(ModuleSwitch)
    ModuleSwitch.objects.create(key='telegram', enabled=False)
    NetworkSwitch.objects.create(key='telegram', enabled=False)
# 本组只观测三个 Telegram 子进程，其他模块由调度组合测试覆盖。
from botcore.management.commands import supervise_network_workers as supervisor
plan = supervisor.worker_commands
supervisor.worker_commands = lambda **kwargs: plan(**kwargs) & {'run_bot','process_private_messages','deliver_tron_notifications'}
call_command('supervise_network_workers', '--local-launcher', '--verbosity', '2')
"""
WORKER_FIXTURE = """
import os, signal, sys
from pathlib import Path
from threading import Event
stop = Event()
signal.signal(signal.SIGTERM, lambda *_:stop.set())
marker = Path(f'{sys.argv[1]}-{os.getpid()}')
marker.with_suffix('.started').write_text(' '.join(sys.argv[1:]))
stop.wait(45)
marker.with_suffix('.stopped').touch()
"""

# 派生进程故意忽略 SIGTERM，主命令退出并不能令它消失。用文件锁判断存活，避免误判僵尸进程。
TREE_FIXTURE = """
import fcntl, os, signal, subprocess, sys, time
from pathlib import Path
child = sys.argv[1] == 'child'
name = sys.argv[2] if child else sys.argv[1]
if child or Path('ignore-term').exists():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
marker = Path(name + ('.child' if child else '.worker')).open('w')
fcntl.flock(marker, fcntl.LOCK_EX)
marker.write(str(os.getpgrp()))
marker.flush()
if not child:
    subprocess.Popen([sys.executable, 'manage.py', 'child', name])
for _ in range(900):
    if not child and Path(name + '.exit').exists():
        raise SystemExit(78)
    time.sleep(0.05)
"""


@skipUnless(worker_groups_supported(), "进程树回收需要 Unix 进程组和 select.poll。")
class NetworkProcessTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        (self.directory / "manage.py").write_text(WORKER_FIXTURE)
        self.db = self.directory / "db.sqlite3"

    def launch(self, name):
        log = self.directory / name
        with log.open("w") as stream:
            process = subprocess.Popen(
                [sys.executable, "-B", "-u", "-c", SUPERVISOR_FIXTURE, str(self.directory), name],
                env={
                    **LEGACY_NETWORK_DENIALS, "PYTHON_DOTENV_DISABLED": "1", "DJANGO_SETTINGS_MODULE": "config.settings",
                    "SECRET_KEY": "isolated-test-key", "CONFIG_ENCRYPTION_KEY": "isolated-encryption-key",
                    "SQLITE_NAME": str(self.db),
                },
                cwd=Path(__file__).resolve().parents[2], stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self.addCleanup(self.shutdown, process)
        return process

    @staticmethod
    def shutdown(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)

    def wait_for(self, condition):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail("等待监督进程超时：" + "\n".join(
            p.read_text() for p in self.directory.iterdir() if p.name in {"first", "second"}
        ))

    def supervisor_active(self):
        if not self.db.exists():
            return False
        try:
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute(
                    "SELECT state FROM botcore_networkheartbeat WHERE key='supervisor'"
                ).fetchone() == ("running",)
        except sqlite3.OperationalError:
            # 首个进程可能刚刚建库，还没有创建心跳表。
            return False

    def permit(self, value):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE botcore_moduleswitch SET version=version+1, enabled=? WHERE key='telegram'", (value,))

    def switch_modules(self, keys, enabled):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany(
                "INSERT INTO botcore_moduleswitch (key, enabled, version) VALUES (?, ?, 1) "
                "ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled, version=version+1",
                [(key, enabled) for key in keys],
            )

    def live(self, name, kind):
        marker = self.directory / f"{name}.{kind}"
        if not marker.exists() or not marker.stat().st_size:
            return False
        with marker.open() as stream:
            try:
                fcntl = local_process_lock.fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def launch_trees(self):
        (self.directory / "manage.py").write_text(TREE_FIXTURE)
        first = self.launch("first")
        self.wait_for(self.supervisor_active)
        self.permit(True)
        self.wait_for(lambda: all(self.live(name, "child") for name in TELEGRAM))
        groups = {int((self.directory / f"{name}.worker").read_text()) for name in TELEGRAM}
        self.assertEqual(len(groups), len(TELEGRAM))
        self.assertNotIn(first.pid, groups)
        return first

    def wait_for_exit(self, names):
        self.wait_for(lambda: not any(self.live(name, kind) for name in names for kind in ("worker", "child")))

    def test_launch_failure_reaps_guard_before_retry(self):
        guards = []
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            if guards:
                raise OSError("模拟命令启动失败")
            guards.append(popen(*args, **kwargs))
            return guards[0]

        with patch.object(subprocess, "Popen", side_effect=launch), self.assertRaises(OSError):
            supervisor.NetworkWorkerGroup([sys.executable], cwd=self.directory)
        self.assertIsNotNone(guards[0].returncode)
        self.assertTrue(guards[0].stdin.closed)
        self.assertTrue(guards[0].stdout.closed)

    def lose_guard(self):
        group = supervisor.NetworkWorkerGroup([sys.executable, "manage.py", "run_bot"], cwd=self.directory)
        self.addCleanup(group.wait, timeout=5)
        self.addCleanup(group.kill)
        self.wait_for(lambda: list(self.directory.glob("*.started")))
        group.guard.kill()
        self.assertTrue(group.control.poll(5000))
        self.assertIsNone(group.worker.poll())
        return group

    def test_lost_guard_reaps_live_worker_and_schedules_retry_in_the_same_round(self):
        group = self.lose_guard()
        pool = supervisor.WorkerPool(Mock(), local_launcher=False, verbosity=1)
        pool.children["run_bot"] = group
        with patch.object(supervisor, "pulse") as pulse, patch.object(supervisor, "monotonic", return_value=100):
            pool.reconcile({"run_bot"})
        self.assertFalse(pool.children)
        self.assertEqual(pool.retry_at, {"run_bot": 100 + supervisor.RETRY_SECONDS})
        pulse.assert_called_once_with("run_bot", state="error", reason="start_failed")
        self.assertEqual(group.worker.returncode, -signal.SIGKILL)
        self.assertEqual(group.guard.returncode, -signal.SIGKILL)
        # 重复回收不得向可能已复用的进程组编号发送信号。
        with patch.object(os, "killpg") as send:
            group.wait()
            group.kill()
            send.assert_not_called()

    def test_lost_guard_wait_is_bounded_and_reaping_continues_next_round(self):
        group = self.lose_guard()
        with patch.object(group.worker, "wait", side_effect=subprocess.TimeoutExpired("run_bot", 1)) as wait:
            self.assertIsNone(group.poll())
            wait.assert_called_once()
            self.assertLess(wait.call_args.kwargs["timeout"], supervisor.POLL_SECONDS)
        self.wait_for(lambda: group.poll() is not None)
        self.assertEqual(group.worker.returncode, -signal.SIGKILL)
        self.assertTrue(group.guard.stdout.closed)

    @skipUnless(local_process_lock.fcntl, "监督器接管需要 Unix 文件锁。")
    def test_command_exit_and_live_disable_reap_only_the_affected_trees(self):
        first = self.launch_trees()
        (self.directory / "run_bot.exit").touch()
        self.wait_for_exit({"run_bot"})
        for name in TELEGRAM - {"run_bot"}:
            self.assertTrue(self.live(name, "child"))
        self.permit(False)
        self.wait_for_exit(TELEGRAM)
        self.assertIsNone(first.poll())

    @skipUnless(local_process_lock.fcntl, "监督器接管需要 Unix 文件锁。")
    def test_shutdown_reaps_workers_and_descendants_ignoring_termination(self):
        (self.directory / "ignore-term").touch()
        first = self.launch_trees()
        self.shutdown(first)
        self.assertEqual(first.returncode, 0)
        self.wait_for_exit(TELEGRAM)

    @skipUnless(local_process_lock.fcntl, "监督器接管需要 Unix 文件锁。")
    def test_supervisor_killed_without_finally_leaves_no_live_workers_or_descendants(self):
        first = self.launch_trees()
        first.kill()
        first.wait(timeout=5)
        self.wait_for_exit(TELEGRAM)

    @skipUnless(local_process_lock.fcntl, "监督器接管需要 Unix 文件锁。")
    def test_module_pause_releases_exclusive_workers_but_keeps_shared_lanes_and_polling(self):
        process = self.launch("first")
        self.wait_for(self.supervisor_active)

        def counts(suffix):
            return {name: len(list(self.directory.glob(f"{name}-*.{suffix}"))) for name in TELEGRAM}

        self.permit(True)
        self.wait_for(lambda: sum(counts("started").values()) == 3)
        self.switch_modules(["tron"], False)
        self.wait_for(lambda: counts("stopped")["deliver_tron_notifications"] == 1)
        self.assertEqual(sum(counts("stopped").values()), 1)
        self.switch_modules(["support", "price_888", "broadcasts", "subscriptions"], False)
        self.wait_for(lambda: counts("stopped")["process_private_messages"] == 1)
        self.assertEqual(counts("stopped")["run_bot"], 0)
        self.switch_modules(["support"], True)
        self.wait_for(lambda: counts("started")["process_private_messages"] == 2)
        self.assertEqual(counts("started")["run_bot"], 1)
        self.switch_modules(["telegram"], False)
        self.wait_for(lambda: counts("started") == counts("stopped"))
        self.assertEqual(sum(counts("started").values()), 4)
        self.assertIsNone(process.poll())
        with closing(sqlite3.connect(self.db)) as db:
            # 业务开关经历启用和停用，供回退的旧网络记录保持初始化时的值和版本。
            self.assertEqual(db.execute(
                "SELECT enabled, version FROM botcore_moduleswitch WHERE key='telegram'",
            ).fetchall(), [(0, 3)])
            self.assertEqual(db.execute(
                "SELECT enabled, version FROM botcore_networkswitch WHERE key='telegram'",
            ).fetchall(), [(0, 1)])

    @skipUnless(local_process_lock.fcntl, "监督器接管需要 Unix 文件锁。")
    def test_live_toggle_single_owner_hand_off_and_final_signal_reap(self):
        first = self.launch("first")
        self.wait_for(self.supervisor_active)
        second = self.launch("second")
        self.wait_for(lambda: "正在等待接管" in (self.directory / "second").read_text())
        self.assertFalse(list(self.directory.glob("*.started")))

        def count(suffix):
            return len(list(self.directory.glob(f"*.{suffix}")))

        self.permit(True)
        self.wait_for(lambda: count("started") == 3)
        self.assertEqual({p.read_text() for p in self.directory.glob("*.started")}, {
            "run_bot --local-launcher --verbosity 2",
            "deliver_tron_notifications --verbosity 2",
            "process_private_messages --verbosity 2",
        })
        self.permit(False)
        self.wait_for(lambda: count("stopped") == 3)
        self.assertIsNone(first.poll())
        self.permit(True)
        self.wait_for(lambda: count("started") == 6)
        self.shutdown(first)
        self.assertEqual(first.returncode, 0)
        self.wait_for(lambda: count("started") == 9)
        self.assertEqual(count("stopped"), 6)
        self.shutdown(second)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(
            {p.stem for p in self.directory.glob("*.started")}, {p.stem for p in self.directory.glob("*.stopped")},
        )


class WorkerHeartbeatTests(TestCase):
    def test_broadcast_readiness_rechecks_live_modules_inside_a_menu_snapshot(self):
        NetworkSwitch.objects.create(key="telegram", enabled=True)
        name = "process_private_messages"
        for key in ("broadcasts", "telegram"):
            with self.subTest(module=key), module_snapshot():
                pulse(name)
                self.assertTrue(broadcast_ready())
                self.assertTrue(set_module(key, enabled=False, version=0))
                self.assertFalse(broadcast_ready())
                # 共用的私聊进程可以继续上报心跳，不能据此恢复已被关闭的群发。
                pulse(name)
                self.assertFalse(broadcast_ready())
                self.assertTrue(set_module(key, enabled=True, version=1))
                self.assertFalse(broadcast_ready())
                pulse(name)
                self.assertTrue(broadcast_ready())

    def test_reopened_network_does_not_accept_the_previous_round(self):
        flag = ModuleSwitch.objects.create(key="telegram", enabled=True)
        name = "process_private_messages"
        previous = generation(name)
        pulse(name, generation=previous)
        self.assertTrue(broadcast_ready())
        ModuleSwitch.objects.filter(pk=flag.pk).update(enabled=False, version=2)
        self.assertFalse(broadcast_ready())
        ModuleSwitch.objects.filter(pk=flag.pk).update(enabled=True, version=3)
        pulse(name, generation=previous)
        self.assertFalse(broadcast_ready())
        pulse(name, generation=generation(name))
        self.assertTrue(broadcast_ready())

    def test_heartbeat_expiry_and_failed_database_reads_block_new_work(self):
        NetworkSwitch.objects.create(key="telegram", enabled=True)
        name = "process_private_messages"
        now = timezone.now()
        with patch("botcore.network_health.timezone.now", return_value=now):
            pulse(name)
            self.assertTrue(broadcast_ready())
            with patch.object(NetworkHeartbeat.objects, "in_bulk", side_effect=OperationalError):
                self.assertFalse(broadcast_ready())
            NetworkHeartbeat.objects.filter(pk=name).update(heartbeat_at=now - TTL)
            self.assertFalse(broadcast_ready())
