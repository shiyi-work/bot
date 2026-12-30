import json
import os
import shutil
import subprocess
import sys
import traceback
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import TestCase as DjangoTestCase

from botcore.models import BotSettings
from botcore.runtime_logging import RuntimeWarningLimiter, format_runtime_event, runtime_error_fields
from botcore.tests.tron_store_fake import MemoryTronStore
from botcore.tron.providers import TronBlockProvider, TronGridProvider, TronRateLimited
from botcore.tron.redis_store import TronRedisDiagnostic, TronRedisUnavailable


class RuntimeEventTests(TestCase):
    def test_console_escapes_external_display_fields_and_messages(self):
        event = format_runtime_event(
            "botcore.telegram", "INFO", "bot.started", "机器人启动成功。\n",
            bot_id=4, name="示例机器人\n\x1b[31m\u2028\u0085", username="@example_bot",
        )

        self.assertRegex(event, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} 信息 \[Telegram\] ")
        self.assertIn(r"机器人启动成功。\n", event)
        self.assertIn("机器人编号=4", event)
        self.assertIn(r'名称="示例机器人\n\u001b[31m\u2028\u0085"', event)
        self.assertIn("用户名=@example_bot", event)
        self.assertNotIn("bot.started", event)
        self.assertEqual(event.splitlines(), [event])

    @patch.dict(os.environ, {"BOT_RUNTIME_LOG_FORMAT": "structured"})
    def test_structured_mode_keeps_the_original_event_and_field_format(self):
        event = format_runtime_event(
            "botcore.telegram", "WARNING", "bot.retry_scheduled", "机器人操作失败，将重试。",
            bot_id=1, phase="poll", retry_in_s=5, duration_ms=85502, error_type="URLError",
        )

        self.assertEqual(
            event.split(" ", 1)[1],
            "WARNING botcore.telegram bot.retry_scheduled bot_id=1 phase=poll "
            "retry_in_s=5 duration_ms=85502 error_type=URLError 机器人操作失败，将重试。",
        )

    @patch.dict(os.environ, {"BOT_RUNTIME_LOG_FORMAT": "structured"})
    def test_structured_tron_progress_keeps_confirmed_height(self):
        event = format_runtime_event(
            "botcore.tron", "INFO", "tron.scan_progress", "TRON 扫块进行中。",
            latest=502, last_scanned_block=101, confirmed_height=500,
        )

        self.assertIn("tron.scan_progress latest=502 last_scanned_block=101 confirmed_height=500", event)

    def test_tron_retry_displays_timeout_and_wait_with_chinese_units(self):
        event = format_runtime_event(
            "botcore.tron", "WARNING", "tron.scan_retry_scheduled", "TRON 扫块失败，将重试。",
            retry_in_s=15, duration_ms=137797, **runtime_error_fields(TimeoutError("synthetic private detail")),
        )

        self.assertEqual(
            event.split(" ", 1)[1],
            "警告 [TRON] TRON 扫块失败，将重试。 重试等待=15 秒 耗时=137797 毫秒 错误类型=超时",
        )

    @patch.dict(os.environ, {"BOT_RUNTIME_LOG_FORMAT": "unsupported"})
    def test_unsupported_format_uses_chinese_and_displays_missing_values(self):
        event = format_runtime_event(
            "botcore.telegram", "INFO", "bot.started", "机器人启动成功。", username=None,
        )

        self.assertIn("信息 [Telegram] 机器人启动成功。 用户名=无", event)

    def test_error_fields_omit_urls_response_bodies_and_credentials(self):
        error = HTTPError("https://example.test/synthetic-key", 401, "synthetic-upstream-body", None, None)

        self.assertEqual(runtime_error_fields(error), {"error_type": "HTTPError", "http_status": 401})
        self.assertEqual(runtime_error_fields(RuntimeError("synthetic detail")), {"error_type": "RuntimeError"})

    def test_untranslated_error_type_remains_visible_without_private_details(self):
        error = RuntimeError("synthetic private detail")
        event = format_runtime_event(
            "botcore.tron", "ERROR", "tron.scan_failed", "TRON 扫块失败。", **runtime_error_fields(error),
        )

        self.assertIn("错误 [TRON] TRON 扫块失败。 错误类型=RuntimeError", event)
        self.assertNotIn(str(error), event)

    def test_retry_warning_is_limited_by_operation_and_local_object(self):
        limiter = RuntimeWarningLimiter(interval=60)

        with patch("botcore.runtime_logging.rate_limit.time.monotonic", side_effect=[0, 5, 6, 7, 59, 60]):
            self.assertTrue(limiter.permits("poll", 1, 429))
            self.assertFalse(limiter.permits("poll", 1, 429))
            self.assertTrue(limiter.permits("poll", 1, 401))
            self.assertTrue(limiter.permits("poll", 2, 429))
            self.assertFalse(limiter.permits("poll", 1, 429))
            self.assertTrue(limiter.permits("poll", 1, 429))


class PrivateSupportWorkerLockTests(DjangoTestCase):
    def test_waiting_worker_does_not_claim_tasks_and_only_reports_start_after_takeover(self):
        for acquired in (False, True):
            with self.subTest(acquired=acquired):
                @contextmanager
                def wait_for_lock(worker, stop, report):
                    self.assertEqual(worker, "private-support")
                    report()
                    if not acquired:
                        stop.set()
                    yield acquired

                stdout, stderr = StringIO(), StringIO()
                with (
                    patch.dict(os.environ, {"ENABLE_TELEGRAM_NETWORK": "1", "BOT_DEPLOY_ROOT": ""}),
                    patch("botcore.local_process_lock.fcntl", object()),
                    patch("botcore.local_process_lock.local_database_process_lock", wait_for_lock),
                    patch("botcore.management.commands.process_private_messages.Command._supervise") as supervise,
                ):
                    call_command("process_private_messages", stdout=stdout, stderr=stderr)
                self.assertIn("正在等待接管", stderr.getvalue())
                self.assertEqual("私聊任务进程已启动" in stdout.getvalue(), acquired)
                self.assertEqual(supervise.call_count, int(acquired))

    def test_managed_worker_and_once_do_not_wait_for_local_lock(self):
        with (
            patch.dict(os.environ, {"ENABLE_TELEGRAM_NETWORK": "1", "BOT_DEPLOY_ROOT": "/managed"}),
            patch("botcore.local_process_lock.local_database_process_lock") as lock,
            patch("botcore.management.commands.process_private_messages.Command._supervise") as supervise,
            patch("botcore.management.commands.process_private_messages.Command._tick") as tick,
        ):
            call_command("process_private_messages", stdout=StringIO())
            os.environ.pop("BOT_DEPLOY_ROOT")
            call_command("process_private_messages", "--once", stdout=StringIO())
        lock.assert_not_called()
        supervise.assert_called_once()
        self.assertEqual([call.args[1] for call in tick.call_args_list], [
            "reminder", "relay", "lookup", "recharge", "price_888", "broadcast",
            "subscription_external", "subscription_group",
        ])


class LauncherLoggingTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "scripts").mkdir()
        (root / "frontend/apps/web-antd").mkdir(parents=True)
        (root / "frontend/node_modules/.bin").mkdir(parents=True)
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / "pyproject.toml").write_text('[project]\nversion = "9.8.7"\n', encoding="utf-8")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        project = Path(__file__).resolve().parents[2]
        self.script = root / "scripts" / "start-dev.sh"
        self.entry_point = root / "run.py"
        shutil.copyfile(project / "scripts" / "start-dev.sh", self.script)
        shutil.copyfile(project / "run.py", self.entry_point)
        (root / "botcore").symlink_to(project / "botcore", target_is_directory=True)
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
            "BACKEND_PORT": "2001",
            "FRONTEND_PORT": "2000",
            "BACKEND_HOST": "0.0.0.0",
            "CLEANUP_TRACE": str(root / "cleanup-trace"),
            "ENABLE_TELEGRAM_NETWORK": "0",
            "ENABLE_TELEGRAM_ACCOUNT_NETWORK": "0",
            "ENABLE_TRON_NETWORK": "0",
            "ENABLE_BARK_NETWORK": "0",
            "PYTHON_DOTENV_DISABLED": "1",
            "SQLITE_NAME": str(root / "test.sqlite3"),
            "TZ": "Asia/Shanghai",
        }
        self._fake_executable(bin_dir / "lsof", '[[ "$2" == -iTCP:2001 ]]')
        self._fake_executable(root / "frontend/node_modules/.bin/vite", '''
printf 'native Vite proxy=%s %s\n' "$BOT_DEV_BACKEND_URL" "$*"
for i in {1..30}; do
  if [[ -f "$CLEANUP_TRACE.ready" && -f "$CLEANUP_TRACE.supervisor-ready" ]]; then
    break
  fi
  sleep 0.1
done
if [[ -n "$SUPERVISOR_STATUS" ]]; then exec sleep 8; fi
exit 7
''')
        self._fake_executable(root / ".venv" / "bin" / "python", '''
case "$3" in
  migrate) echo 'native Django migration'; exit "${MIGRATION_STATUS:-0}" ;;
  warm_tron_address_cache)
    echo 'native TRON address cache warmup'
    exit "${WARMUP_STATUS:-0}"
    ;;
  runserver)
    printf 'native Django bind=%s\n' "$4"
    printf 'native Django local_support=%s\n' "$BOT_LOCAL_SUPPORT_SETTINGS"
    printf 'native Django settings=%s\n' "$DJANGO_SETTINGS_MODULE"
    printf 'native Django launch option=%s\n' "$5"
    printf 'native Django telegram=%s\n' "${ENABLE_TELEGRAM_NETWORK:-0}"
    if [[ -n "$PROBE_PYTHON" ]]; then
      "$PROBE_PYTHON" - <<'PY'
import os
from django.conf import settings
from django.http import HttpRequest

print("native Django hosts=" + ",".join(settings.ALLOWED_HOSTS))
for host in os.environ["PROBE_HOSTS"].split():
    request = HttpRequest()
    request.META["HTTP_HOST"] = host
    print("native Django accepted=" + request.get_host())
PY
    fi
    trap 'echo django-stopped >> "$CLEANUP_TRACE"; exit' TERM
    touch "$CLEANUP_TRACE.ready"
    for i in {1..70}; do sleep 0.1; done
    ;;
  supervise_network_workers)
    printf 'native supervisor telegram=%s account=%s tron=%s bark=%s %s\n' \
      "${ENABLE_TELEGRAM_NETWORK:-0}" "$ENABLE_TELEGRAM_ACCOUNT_NETWORK" "$ENABLE_TRON_NETWORK" "$ENABLE_BARK_NETWORK" "$*"
    trap 'touch "$CLEANUP_TRACE.supervisor-stopped"; exit' TERM
    touch "$CLEANUP_TRACE.supervisor-ready"
    if [[ -n "$SUPERVISOR_STATUS" ]]; then
      # 模拟监督器意外退出。脱离父子进程树的任务仍在原进程组，并持有输出管道。
      (
        trap '' HUP TERM
        touch "$CLEANUP_TRACE.worker-ready"
        sleep 4
        echo 'orphan worker survived'
      ) &
      for i in {1..30}; do
        if [[ -f "$CLEANUP_TRACE.worker-ready" && -f "$CLEANUP_TRACE.ready" ]]; then break; fi
        sleep 0.1
      done
      exit "$SUPERVISOR_STATUS"
    fi
    for i in {1..70}; do sleep 0.1; done
    ;;
  *) echo "unexpected command $*" >&2; exit 99 ;;
esac
''')

    def _fake_executable(self, path: Path, body: str) -> None:
        path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def _probe_hosts(self, *hosts: str) -> None:
        self.env.update(
            PROBE_PYTHON=sys.executable, PROBE_HOSTS=" ".join(hosts),
            PYTHONPATH=str(Path(__file__).resolve().parents[2]), DJANGO_SETTINGS_MODULE="config.settings",
            SECRET_KEY="offline-settings-signing-fixture", CONFIG_ENCRYPTION_KEY="offline-settings-encryption-fixture",
        )

    def _launch(self, *arguments: str, through_python: bool = False) -> subprocess.CompletedProcess[str]:
        entry_point = [sys.executable, str(self.entry_point)] if through_python else ["bash", str(self.script)]
        result = subprocess.run(
            [*entry_point, *arguments], env=self.env, capture_output=True,
            encoding="utf-8", timeout=10,
        )
        self.assertNotIn("unexpected command", result.stderr)
        return result

    def _assert_supervisor(self, result, *flags, telegram="0", verbosity=1, tron="0", bark="0"):
        self.assertIn(f"native Django telegram={telegram}", result.stdout.splitlines())
        self.assertEqual(
            [line for line in result.stdout.splitlines() if line.startswith("native supervisor ")],
            [" ".join((
                f"native supervisor telegram={telegram} account=0 tron={tron} bark={bark}",
                f"-u manage.py supervise_network_workers --local-launcher --verbosity {verbosity}", *flags,
            ))],
            result.stdout + result.stderr,
        )
        self.assertTrue(Path(f"{self.env['CLEANUP_TRACE']}.supervisor-stopped").is_file())

    def test_fallback_proxy_and_cleanup_keep_native_output_and_exit_status(self):
        result = self._launch("--with-bot", "--debug")

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn("+0800 调试 [启动器] 首选端口不可用，正在查找空闲端口。 首选端口=2001", result.stderr)
        self.assertIn("native Django bind=0.0.0.0:2002", result.stdout)
        self.assertIn("native Vite proxy=http://127.0.0.1:2002", result.stdout)
        self.assertIn("--port 2000", result.stdout)
        self._assert_supervisor(result, "--with-bot", verbosity=2)
        self.assertIn("调试 [启动器] 网络任务监督进程已创建。", result.stderr)
        self.assertIn("信息 [启动器] Django 后端地址。 端口=2002 访问地址=http://0.0.0.0:2002/", result.stdout)
        self.assertIn("错误 [启动器] 服务进程异常退出。 服务=Vite 退出码=7", result.stderr)
        self.assertIn("信息 [启动器] 正在停止本次启动的服务。", result.stdout)
        self.assertEqual(Path(self.env["CLEANUP_TRACE"]).read_text(encoding="utf-8"), "django-stopped\n")

    def _launch_until_signal(self):
        return subprocess.run(
            ["bash", "-c", 'export LAUNCHER_PID=$$; exec bash "$@"', "bash", str(self.script), "--debug"],
            env=self.env, capture_output=True, encoding="utf-8", timeout=10,
        )

    def test_sigterm_waits_for_the_vite_process_on_ipv6(self):
        root = self.script.parents[1]
        self.env.update(BACKEND_HOST="::1", FRONTEND_HOST="[::1]", BOT_RUNTIME_LOG_FORMAT="structured")
        # 模拟包管理器派生 Vite 后先退出。启动器必须直接持有实际服务 PID。
        self._fake_executable(root / "bin" / "pnpm", """
cd apps/web-antd
../../node_modules/.bin/vite --mode development --host ::1 --port 2000
exit $?
""")
        vite = root / "frontend/node_modules/.bin/vite"
        self._fake_executable(vite, """
echo "$$" > "$CLEANUP_TRACE.vite"
echo "vite-cwd=$PWD"
echo "vite-script=$npm_lifecycle_script"
echo "vite-args=$*"
# 模拟正向 Sass 写入的 Vite，直到收到退出请求仍需要编译器可用。
(
  trap 'touch "$CLEANUP_TRACE.compiler-stopped"; exit 0' TERM
  touch "$CLEANUP_TRACE.compiler-ready"
  for i in {1..100}; do sleep 0.05; done
) &
compiler=$!
stop_vite() {
  sleep 0.1
  if kill -0 "$compiler" 2>/dev/null; then
    touch "$CLEANUP_TRACE.compiler-alive"
  fi
  touch "$CLEANUP_TRACE.vite-stopped"
  exit 0
}
trap stop_vite TERM
for i in {1..60}; do
  if [[ -f "$CLEANUP_TRACE.compiler-ready" && -f "$CLEANUP_TRACE.ready" && -f "$CLEANUP_TRACE.supervisor-ready" ]]; then
    kill -TERM "$LAUNCHER_PID"
    break
  fi
  sleep 0.05
done
for i in {1..60}; do sleep 0.05; done
exit 8
""")
        result = self._launch_until_signal()
        self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
        trace = self.env["CLEANUP_TRACE"]
        pid = Path(f"{trace}.vite").read_text().strip()
        self.assertIn(f"service=Vite pid={pid} ", result.stderr)
        self.assertIn(f"vite-cwd={root}/frontend/apps/web-antd", result.stdout)
        package = Path(__file__).resolve().parents[2] / "frontend/apps/web-antd/package.json"
        dev = json.loads(package.read_text(encoding="utf-8"))["scripts"]["dev"]
        self.assertIn(f"vite-script={dev} --host ::1 --port 2000", result.stdout)
        self.assertIn("vite-args=--mode development --host ::1 --port 2000", result.stdout)
        self.assertTrue(Path(f"{trace}.vite-stopped").is_file())
        self.assertTrue(Path(f"{trace}.compiler-alive").is_file(), "Vite 关闭前不应终止编译器")
        self.assertTrue(Path(f"{trace}.compiler-stopped").is_file(), "Vite 退出后应清理残留的编译器")

    def test_interrupt_stops_a_stuck_vite_and_compiler_even_without_ps(self):
        root = self.script.parents[1]
        self._fake_executable(root / "bin/ps", "exit 126")
        # 只在本次启动器内记录真实 wait 返回值，避免把进程最终消失误判为启动器已回收。
        observer = root / "observe-wait.sh"
        observer.write_text("""
[[ "$$" == "${LAUNCHER_PID:-}" ]] || return 0
unset BASH_ENV
wait() {
  local status=0
  builtin wait "$@" || status=$?
  echo "$1 $status" >> "$CLEANUP_TRACE.wait"
  return "$status"
}
""", encoding="utf-8")
        self.env["BASH_ENV"] = str(observer)
        self._fake_executable(root / "frontend/node_modules/.bin/vite", """
trap '' TERM HUP
echo "$$" > "$CLEANUP_TRACE.vite"
(
  touch "$CLEANUP_TRACE.compiler-ready"
  sleep 6
  touch "$CLEANUP_TRACE.compiler-survived"
) &
for i in {1..60}; do
  if [[ -f "$CLEANUP_TRACE.compiler-ready" && -f "$CLEANUP_TRACE.ready" && -f "$CLEANUP_TRACE.supervisor-ready" ]]; then
    kill -INT "$LAUNCHER_PID"
    # 即使启动器回归，替身也会自行结束。
    sleep 6
    touch "$CLEANUP_TRACE.vite-survived"
    exit 8
  fi
  sleep 0.05
done
exit 9
""")
        result = self._launch_until_signal()
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        trace = self.env["CLEANUP_TRACE"]
        pid = Path(f"{trace}.vite").read_text().strip()
        self.assertIn(f"{pid} 137", Path(f"{trace}.wait").read_text().splitlines())
        self.assertFalse(Path(f"{trace}.vite-survived").exists())
        self.assertFalse(Path(f"{trace}.compiler-survived").exists())
        self.assertIn("django-stopped", Path(trace).read_text())
        self.assertTrue(Path(f"{trace}.supervisor-stopped").is_file())

    def test_cleanup_stops_direct_children_even_without_a_process_listing(self):
        trace = Path(self.env["CLEANUP_TRACE"])
        for status in (126, 0):
            with self.subTest(ps_exit=status):
                for suffix in ("", ".ready", ".supervisor-ready", ".supervisor-stopped"):
                    Path(f"{trace}{suffix}").unlink(missing_ok=True)
                self._fake_executable(self.script.parents[1] / "bin/ps", f"exit {status}")
                result = self._launch()
                self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
                self.assertEqual(trace.read_text().strip(), "django-stopped")
                self.assertTrue(Path(f"{trace}.supervisor-stopped").is_file())

    def test_migration_failure_is_reported_and_no_services_start(self):
        self.env["MIGRATION_STATUS"] = "5"
        result = self._launch()

        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertIn("信息 [启动器] 启动 Telegram TRON Bot。 版本=9.8.7", result.stdout)
        self.assertIn("native Django migration", result.stdout)
        self.assertIn("错误 [启动器] 数据库迁移失败。 退出码=5", result.stderr)
        self.assertNotIn("Django 后端地址", result.stdout)
        self.assertNotIn("native TRON address cache warmup", result.stdout)
        self.assertNotIn("native supervisor ", result.stdout)
        self.assertNotIn("调试 [启动器]", result.stderr)

    def test_structured_format_preserves_launcher_event_and_fields(self):
        self.env.update(BOT_RUNTIME_LOG_FORMAT="structured", MIGRATION_STATUS="5")
        result = self._launch()

        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertIn("+0800 INFO launcher launcher.version version=9.8.7 启动 Telegram TRON Bot。", result.stdout)
        self.assertIn("+0800 ERROR launcher launcher.migration_failed exit_code=5 数据库迁移失败。", result.stderr)

    def test_with_bot_forwards_polling_and_private_message_option_without_debug(self):
        result = self._launch("--with-bot")

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self._assert_supervisor(result, "--with-bot")
        self.assertNotIn("调试 [启动器]", result.stdout + result.stderr)

    def test_python_run_forwards_explicit_notification_delivery(self):
        result = self._launch("--with-tron-notifications", "--debug", through_python=True)

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self._assert_supervisor(result, "--with-tron-notifications", verbosity=2)

    def test_bark_setting_is_independent_of_telegram_and_tron(self):
        self.env["ENABLE_BARK_NETWORK"] = "1"
        result = self._launch("--debug", through_python=True)

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self._assert_supervisor(result, bark="1", verbosity=2)

    def test_supervisor_failure_stops_web_and_orphan_worker_and_preserves_exit_code(self):
        self.env["SUPERVISOR_STATUS"] = "6"
        result = self._launch()

        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertIn("错误 [启动器] 服务进程异常退出。 服务=NetworkSupervisor 退出码=6", result.stderr)
        self.assertIn("django-stopped", Path(self.env["CLEANUP_TRACE"]).read_text())
        self.assertTrue(Path(f"{self.env['CLEANUP_TRACE']}.worker-ready").is_file())
        self.assertNotIn("orphan worker survived", result.stdout)

    def test_python_run_starts_idle_supervisor_without_enabling_telegram_on_loopback(self):
        del self.env["BACKEND_HOST"]
        del self.env["ENABLE_TELEGRAM_NETWORK"]
        result = self._launch(through_python=True)

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertLess(result.stdout.index("数据库迁移检查完成"), result.stdout.index("正在启动网络任务监督进程"))
        self.assertIn("native Django local_support=1", result.stdout)
        self.assertIn("native Django launch option=--noreload", result.stdout)
        self.assertIn("native Django settings=scripts.dev_settings", result.stdout)
        self.assertIn("native TRON address cache warmup", result.stdout)
        self._assert_supervisor(result, "--loopback-web")
        self.assertNotIn("调试 [启动器]", result.stdout + result.stderr)

    def test_python_run_prewarms_addresses_before_supervision_and_passes_tron_setting(self):
        self.env["ENABLE_TRON_NETWORK"] = "1"
        result = self._launch("--debug", through_python=True)

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertLess(
            result.stdout.index("数据库迁移检查完成"), result.stdout.index("native TRON address cache warmup"),
        )
        self.assertLess(
            result.stdout.index("native TRON address cache warmup"), result.stdout.index("native supervisor "),
        )
        self._assert_supervisor(result, tron="1", verbosity=2)

    def test_combined_options_share_one_supervisor_and_keep_other_network_flags(self):
        self.env["ENABLE_TRON_NETWORK"] = "1"
        result = self._launch("--with-bot", "--with-tron-notifications", "--debug", through_python=True)

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self._assert_supervisor(result, "--with-bot", "--with-tron-notifications", tron="1", verbosity=2)

    def test_cache_warmup_failure_does_not_stop_web_or_supervisor(self):
        self.env.update(ENABLE_TRON_NETWORK="1", WARMUP_STATUS="4")
        result = self._launch()

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn("警告 [启动器] TRON 监控地址预热失败。 退出码=4", result.stderr)
        self._assert_supervisor(result, tron="1")
        self.assertIn("错误 [启动器] 服务进程异常退出。 服务=Vite 退出码=7", result.stderr)

    def test_ipv6_loopback_hosts_start_supervision_and_preserve_proxy(self):
        self.env.update(BACKEND_HOST="::1", FRONTEND_HOST="[::1]")
        self._probe_hosts("[::1]:2000")
        result = self._launch()

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn("native Django bind=[::1]:2002", result.stdout)
        self.assertIn("native Django local_support=1", result.stdout)
        self._assert_supervisor(result, "--loopback-web")
        self.assertIn("native Vite proxy=http://[::1]:2002", result.stdout)
        self.assertIn("--host ::1 --port 2000", result.stdout)
        self.assertIn("native Django accepted=[::1]:2000", result.stdout, result.stderr)
        self.assertIn("native Django hosts=127.0.0.1,localhost,[::1]", result.stdout.splitlines())

    def test_loopback_proxy_preserves_configured_hosts_and_both_bound_addresses(self):
        self.env.update(
            BACKEND_HOST="127.0.0.3", FRONTEND_HOST="127.0.0.2", ALLOWED_HOSTS="local.example.test",
            ENABLE_TELEGRAM_NETWORK="1",
        )
        self._probe_hosts("127.0.0.2:2000", "127.0.0.3:2002")
        result = self._launch()

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self._assert_supervisor(result, "--loopback-web", telegram="1")
        self.assertIn("native Vite proxy=http://127.0.0.3:2002", result.stdout)
        self.assertIn("native Django accepted=127.0.0.2:2000", result.stdout, result.stderr)
        self.assertIn("native Django accepted=127.0.0.3:2002", result.stdout, result.stderr)
        self.assertIn("native Django hosts=local.example.test,127.0.0.3,127.0.0.2", result.stdout.splitlines())

    def test_production_preserves_configured_hosts_even_with_loopback_launcher(self):
        self.env.update(
            DJANGO_ENV="production", BACKEND_HOST="::1", FRONTEND_HOST="127.0.0.2",
            ALLOWED_HOSTS="console.example.test",
        )
        self._probe_hosts()
        result = self._launch()

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn("native Django hosts=console.example.test", result.stdout.splitlines())

    def test_non_loopback_binding_runs_supervisor_without_implicit_telegram_permission(self):
        self._probe_hosts()
        for backend_host, frontend_host in (("0.0.0.0", "127.0.0.1"), ("127.0.0.1", "0.0.0.0")):
            with self.subTest(backend_host=backend_host, frontend_host=frontend_host):
                for suffix in ("ready", "supervisor-ready", "supervisor-stopped"):
                    Path(f"{self.env['CLEANUP_TRACE']}.{suffix}").unlink(missing_ok=True)
                self.env.update(BACKEND_HOST=backend_host, FRONTEND_HOST=frontend_host, BOT_LOCAL_SUPPORT_SETTINGS="1")
                result = self._launch()

                self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
                self._assert_supervisor(result)
                self.assertIn("native Django local_support=0", result.stdout)
                self.assertIn("native Django settings=config.settings", result.stdout)
                self.assertIn("native Django hosts=127.0.0.1,localhost", result.stdout.splitlines())


class TronCommandLoggingTests(DjangoTestCase):
    def setUp(self):
        # 这里只测试主扫块日志。常驻充值线程由独立的事务测试覆盖，不能跨连接读取本用例的未提交配置。
        self.enterContext(patch("botcore.management.commands.scan_tron_blocks.RechargeWorker.start"))
        settings = BotSettings.load()
        settings.tron_monitor_enabled = True
        settings.tron_api_key = "synthetic-tron-key-for-command-tests"
        settings.save()
        self.store = MemoryTronStore()
        self.open_store = self.enterContext(patch(
            "botcore.management.commands.scan_tron_blocks.get_tron_store", return_value=self.store,
        ))

    def _set_scanner_output(self, enabled):
        response = self.client.patch(
            "/api/logs/settings/", {"tron_scan_log_enabled": enabled}, content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    @patch("botcore.management.commands.scan_tron_blocks.local_database_process_lock")
    @patch("botcore.management.commands.scan_tron_blocks.network_enabled_strict", new=lambda key: False)
    def test_local_scanner_reports_disabled_without_opening_network_or_lock(self, lock, configure):
        self._set_scanner_output(False)
        for env in ({}, {"ENABLE_TRON_NETWORK": "0"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                stdout = StringIO()
                call_command("scan_tron_blocks", "--local-launcher", stdout=stdout)

                lines = stdout.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn("信息 [TRON] TRON 扫块器未启动", lines[0])
                self.assertIn("TRON 模块不可用", lines[0])
                self.assertIn("模块管理", lines[0])
        lock.assert_not_called()
        configure.assert_not_called()
        self.open_store.assert_not_called()

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_unavailable_redis_prevents_scanning_and_start_announcement(self, scan):
        self.open_store.side_effect = TronRedisUnavailable("TRON Redis 持久存储尚未初始化。")
        stdout = StringIO()

        with self.assertRaisesMessage(CommandError, "TRON Redis 持久存储尚未初始化。"):
            call_command("scan_tron_blocks", "--once", stdout=stdout)

        scan.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "TRONGRID_API_KEY": ""})
    @patch("botcore.management.commands.scan_tron_blocks.refresh_monitored_addresses")
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_local_scanner_waits_for_credentials_then_recovers_from_failed_scan(self, scan, refresh):
        settings = BotSettings.load()
        settings.tron_api_key = ""
        settings.save(update_fields=["tron_api_key"])
        wait_intervals = []

        @contextmanager
        def lock(worker, stop_event, on_wait):
            self.assertEqual(worker, "tron-scanner")

            def wait(seconds):
                wait_intervals.append(seconds)
                if len(wait_intervals) == 1:
                    BotSettings.objects.update(tron_api_key="first-synthetic-key")
                elif len(wait_intervals) == 2:
                    BotSettings.objects.update(tron_api_key="second-synthetic-key")
                else:
                    stop_event.set()

            with patch.object(stop_event, "wait", side_effect=wait):
                yield True

        scan.side_effect = [
            HTTPError("https://example.test/secret", 429, "private", None, None),
            {
                "latest": 88777318, "last_scanned_block": 88777317,
                "scanned": 1, "events": 120, "matched": 0, "alerts": 0, "notifications": 0,
            },
            {"latest": 88777319, "scanned": 0},
        ]
        stdout, stderr = StringIO(), StringIO()
        with patch("botcore.management.commands.scan_tron_blocks.local_database_process_lock", new=lock):
            call_command("scan_tron_blocks", "--local-launcher", stdout=stdout, stderr=stderr)

        self.assertEqual(wait_intervals, [15, 15, 3])
        self.assertEqual([item.args[0].api_keys for item in scan.call_args_list], [
            ["first-synthetic-key"], ["second-synthetic-key"], ["second-synthetic-key"],
        ])
        self.assertEqual(refresh.call_args_list, [call(), call(), call()])
        configuration, retry = stderr.getvalue().splitlines()
        self.assertIn("警告 [TRON]", configuration)
        self.assertIn("重试等待=15 秒", configuration)
        self.assertRegex(
            retry, r"警告 \[TRON\] TRON 扫块失败，将重试。 重试等待=15 秒 耗时=\d+ 毫秒 "
            r"错误类型=HTTP 请求失败 HTTP 状态码=429$",
        )
        self.assertNotIn("https://example.test/secret", retry)
        started, finished, stopped = stdout.getvalue().splitlines()
        self.assertIn("信息 [TRON] TRON 扫块已启动。", started)
        self.assertRegex(
            finished, r"信息 \[TRON\] TRON 扫块完成。 耗时=\d+ 毫秒 最新区块=88777318 当前区块=88777317 "
            r"已扫描区块=1 转账事件=120 匹配事件=0 新增提醒=0 新增通知任务=0$",
        )
        self.assertIn("信息 [TRON] TRON 扫块已停止。", stopped)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.monitor_tron.poll_enabled_addresses")
    def test_monitor_reports_start_business_activity_and_stop(self, poll):
        poll.return_value = {"checked": 2, "updated": 2, "errors": 0}
        stdout, stderr = StringIO(), StringIO()

        call_command("monitor_tron", "--once", stdout=stdout, stderr=stderr)

        started, finished, stopped = stdout.getvalue().splitlines()
        self.assertIn("信息 [TRON] TRON 地址监控已启动。", started)
        self.assertRegex(
            finished, r"信息 \[TRON\] TRON 地址检查完成。 耗时=\d+ 毫秒 已检查地址=2 已更新地址=2 失败地址=0$",
        )
        self.assertIn("信息 [TRON] TRON 地址监控已停止。", stopped)
        self.assertEqual(stderr.getvalue(), "")

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_scanner_failure_surfaces_only_status_and_type(self, scan):
        self._set_scanner_output(False)
        scan.side_effect = HTTPError("https://example.test/synthetic-tron-key", 429, "private detail", None, None)
        stdout, stderr = StringIO(), StringIO()

        with self.assertRaises(CommandError) as raised:
            call_command("scan_tron_blocks", "--once", stdout=stdout, stderr=stderr)

        failure = str(raised.exception)
        self.assertIn("错误 [TRON] TRON 扫块失败。", failure)
        self.assertIn("错误类型=HTTP 请求失败 HTTP 状态码=429", failure)
        self.assertEqual(stdout.getvalue(), "")
        logs = stdout.getvalue() + stderr.getvalue() + "".join(traceback.format_exception(raised.exception))
        for private_value in ("synthetic-tron-key", "private detail", "https://example.test"):
            self.assertNotIn(private_value, logs)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_scanner_reports_unconfirmed_redis_commit_during_scan(self, scan):
        scan.side_effect = TronRedisUnavailable(TronRedisDiagnostic.UNCONFIRMED)
        for rate_limit in (None, TronRateLimited(60)):
            with (
                self.subTest(rate_limit=rate_limit),
                patch.object(TronGridProvider, "active_rate_limit", return_value=rate_limit),
                self.assertRaisesMessage(CommandError, TronRedisDiagnostic.UNCONFIRMED.value) as raised,
            ):
                call_command("scan_tron_blocks", "--once", stdout=StringIO(), stderr=StringIO())
            if rate_limit is not None:
                self.assertIn("重试等待=60 秒", str(raised.exception))

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks", return_value={"scanned": 2})
    def test_scanner_runs_silently_when_output_is_disabled(self, scan):
        self._set_scanner_output(False)
        stdout = StringIO()

        call_command("scan_tron_blocks", "--once", "--verbosity", "2", stdout=stdout)

        scan.assert_called_once()
        self.assertEqual(stdout.getvalue(), "")

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep", side_effect=KeyboardInterrupt)
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_running_scanner_observes_changes_without_restart(self, scan, sleep):
        def batch(*args, **kwargs):
            number = scan.call_count
            if number == 2:
                self._set_scanner_output(False)
            if number == 3:
                self._set_scanner_output(True)
            return {"scanned": number if number <= 3 else 0}

        scan.side_effect = batch
        stdout = StringIO()
        with self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", stdout=stdout)

        started, first, third, stopped = stdout.getvalue().splitlines()
        self.assertIn("TRON 扫块已启动。", started)
        self.assertIn("已扫描区块=1", first)
        self.assertIn("已扫描区块=3", third)
        self.assertIn("TRON 扫块已停止。", stopped)
        self.assertEqual(scan.call_count, 4)
        sleep.assert_called_once_with(3)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep")
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_continuous_scanner_follows_live_tip_in_order_and_waits_only_when_caught_up(self, configure, sleep):
        settings = BotSettings.load()
        settings.tron_poll_interval = 3600
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.side_effect = [105, 105, 105, 108, 108, KeyboardInterrupt]
        provider.get_block.return_value = {}
        configure.return_value = provider, settings
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        idle_cursors = []

        def wait(seconds):
            self.assertEqual(seconds, 3)
            idle_cursors.append(self.store.get("cursor", "mainnet")["last_scanned_block"])
            if len(idle_cursors) == 2:
                raise KeyboardInterrupt

        sleep.side_effect = wait
        stdout = StringIO()
        with self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", "--batch-size", "20", "--fetch-workers", "4", stdout=stdout)

        self.assertEqual(provider.get_latest_block_number.call_count, 5)
        self.assertCountEqual(provider.get_block.call_args_list, [call(number) for number in range(101, 109)])
        self.assertEqual(idle_cursors, [105, 108])
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 109)
        finished = [line for line in stdout.getvalue().splitlines() if "TRON 扫块完成。" in line]
        self.assertEqual(len(finished), 3)
        self.assertIn("最新区块=105 当前区块=104 已扫描区块=4", finished[0])
        self.assertIn("最新区块=105 当前区块=105 已扫描区块=1", finished[1])
        self.assertIn("最新区块=108 当前区块=108 已扫描区块=3", finished[2])

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep", side_effect=KeyboardInterrupt)
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_continuous_scanner_rechecks_fifty_block_limit_after_one_parallel_batch(self, configure, sleep):
        provider = Mock(spec=TronBlockProvider)
        # 确认深度为 2。第一轮有 50 块待扫，提交 4 块后链头前进 5 块，第二轮积压变成 51。
        provider.get_latest_block_number.side_effect = [152, 157, KeyboardInterrupt]
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        concurrent = Barrier(4, timeout=5)
        committed = []
        commit = self.store._commit

        def fetch(number):
            if 101 <= number <= 104:
                concurrent.wait()
            return {}

        def record_commit(txn):
            commit(txn)
            height = txn.get("cursor", "mainnet")["last_scanned_block"]
            if height > 100:
                committed.append(height)

        provider.get_block.side_effect = fetch
        stderr = StringIO()
        with patch.object(self.store, "_commit", side_effect=record_commit), self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", "--confirmations", "2", stdout=StringIO(), stderr=stderr)

        sleep.assert_not_called()
        self.assertCountEqual(provider.get_block.call_args_list, [call(n) for n in (101, 102, 103, 104, 155)])
        self.assertEqual(committed, [101, 102, 103, 104, 155])
        self.assertIn("first_skipped_block=105 last_skipped_block=154 skipped=50", stderr.getvalue())

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep", side_effect=KeyboardInterrupt)
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_continuous_scanner_discards_prefetch_when_another_scanner_commits(self, configure, sleep):
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.side_effect = [110, KeyboardInterrupt]
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        concurrent = Barrier(2, timeout=5)

        def fetch(number):
            concurrent.wait()
            if number == 101:
                self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
                    "next_block": 102, "last_scanned_block": 101,
                }))
            return {}

        provider.get_block.side_effect = fetch
        with self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", "--fetch-workers", "2", stdout=StringIO(), stderr=StringIO())

        self.assertCountEqual(provider.get_block.call_args_list, [call(101), call(102)])
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 102)
        sleep.assert_called_once_with(3)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_continuous_scanner_skips_large_backlog_on_every_pass(self, configure):
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.side_effect = [151, 250, KeyboardInterrupt]
        provider.get_block.return_value = {}
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        stderr = StringIO()

        with self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=stderr)

        self.assertEqual(provider.get_block.call_args_list, [call(151), call(250)])
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 251)
        self.assertIn(
            "tron.scan_backlog_skipped latest=151 last_scanned_block=151 "
            "first_skipped_block=101 last_skipped_block=150 skipped=50", stderr.getvalue(),
        )
        self.assertIn(
            "tron.scan_backlog_skipped latest=250 last_scanned_block=250 "
            "first_skipped_block=152 last_skipped_block=249 skipped=98", stderr.getvalue(),
        )
        self.assertEqual(stderr.getvalue().count("tron.scan_backlog_skipped"), 2)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_TRON_SCAN_RESUME_ONLY": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_supervised_scanner_ignores_legacy_resume_override(self, configure):
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.side_effect = [151, KeyboardInterrupt]
        provider.get_block.return_value = {}
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))

        with self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=StringIO())

        provider.get_block.assert_called_once_with(151)
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 152)

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_local_scanner_rechecks_saved_cursor_after_uncertain_commit(self, configure):
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.side_effect = [TronRateLimited(25), 151, 210, KeyboardInterrupt]
        provider.get_block.return_value = {}
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        commit = self.store._commit

        def lose_first_acknowledgement(txn):
            commit(txn)
            if txn.get("cursor", "mainnet")["last_scanned_block"] == 151:
                raise TronRedisUnavailable(TronRedisDiagnostic.UNCONFIRMED)

        wait = Mock(return_value=False)
        stderr = StringIO()

        @contextmanager
        def lock(worker, stop_event, on_wait):
            with patch.object(stop_event, "wait", wait):
                yield True

        with (
            patch("botcore.management.commands.scan_tron_blocks.local_database_process_lock", new=lock),
            patch.object(self.store, "_commit", side_effect=lose_first_acknowledgement),
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("scan_tron_blocks", "--local-launcher", stdout=StringIO(), stderr=stderr)

        self.assertEqual(provider.get_block.call_args_list, [call(151), call(210)])
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 211)
        self.assertIn("first_skipped_block=152 last_skipped_block=209 skipped=58", stderr.getvalue())
        self.assertEqual(wait.call_args_list, [call(3)] * 8 + [call(1), call(15)])

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_continuous_scanner_reports_committed_progress_before_reaching_confirmed_tip(self, configure):
        stdout = StringIO()
        now = [100.0]
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.return_value = 152
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))

        def get_block(number):
            if number == 105:
                raise KeyboardInterrupt
            if number == 104:
                self._set_scanner_output(False)
            now[0] = {101: 100.0, 102: 109.0, 103: 110.0, 104: 120.0}[number]
            return {}

        provider.get_block.side_effect = get_block
        with patch("botcore.management.commands.scan_tron_blocks.time.monotonic", side_effect=lambda: now[0]):
            with self.assertRaises(KeyboardInterrupt):
                call_command("scan_tron_blocks", "--confirmations", "2", "--fetch-workers", "1", stdout=stdout)
        progress = [
            line.split("TRON 扫块进行中。 ", 1)[1]
            for line in stdout.getvalue().splitlines() if "TRON 扫块进行中。" in line
        ]
        self.assertEqual(progress, ["最新区块=152 当前区块=101", "最新区块=152 当前区块=103"])

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_one_shot_completion_reports_saved_height_when_no_block_is_ready(self, configure):
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.return_value = 102
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        for confirmations in (2, 103):
            with self.subTest(confirmations=confirmations):
                stdout = StringIO()
                call_command("scan_tron_blocks", "--once", "--confirmations", str(confirmations), stdout=stdout)
                self.assertIn("最新区块=102 当前区块=100 已扫描区块=0", stdout.getvalue())

        provider.get_block.assert_not_called()

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks", return_value={"scanned": 1})
    def test_once_supports_only_an_explicit_block_limit(self, scan):
        call_command("scan_tron_blocks", "--once", stdout=StringIO())
        call_command(
            "scan_tron_blocks", "--once", "--batch-size", "3", "--confirmations", "20", "--fetch-workers", "1",
            stdout=StringIO(),
        )

        self.assertEqual([item.kwargs["batch_size"] for item in scan.call_args_list], [None, 3])
        self.assertEqual([item.kwargs["confirmations"] for item in scan.call_args_list], [0, 20])
        self.assertEqual([item.kwargs["fetch_workers"] for item in scan.call_args_list], [4, 1])
        self.assertEqual([item.kwargs["stop_on_conflict"] for item in scan.call_args_list], [False, False])

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    def test_once_skips_to_confirmed_tip_without_prefetching_abandoned_blocks(self, configure):
        self._set_scanner_output(False)
        provider = Mock(spec=TronBlockProvider)
        provider.get_latest_block_number.return_value = 171
        provider.get_block.return_value = {}
        configure.return_value = provider, BotSettings.load()
        self.store.atomic(lambda txn: txn.put("cursor", "mainnet", {
            "next_block": 101, "last_scanned_block": 100,
        }))
        stderr = StringIO()
        call_command(
            "scan_tron_blocks", "--once", "--confirmations", "20", "--batch-size", "3",
            stdout=StringIO(), stderr=stderr,
        )
        provider.get_block.assert_called_once_with(151)
        self.assertEqual(self.store.get("cursor", "mainnet")["next_block"], 152)
        self.assertIn(
            "tron.scan_backlog_skipped latest=171 last_scanned_block=151 "
            "first_skipped_block=101 last_skipped_block=150 skipped=50", stderr.getvalue(),
        )

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep", side_effect=[None] * 14 + [KeyboardInterrupt])
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_continuous_scanner_waits_for_retry_after_with_the_same_provider(self, scan, configure, sleep):
        provider = Mock(spec=TronBlockProvider)
        configure.return_value = provider, BotSettings.load()
        scan.side_effect = [TronRateLimited(42), {"scanned": 0}]
        stderr = StringIO()
        with self.assertRaises(KeyboardInterrupt):
            call_command("scan_tron_blocks", stdout=StringIO(), stderr=stderr)

        self.assertEqual(sleep.call_args_list, [call(3)] * 15)
        configure.assert_called_once_with(strict_network=True)
        self.assertEqual([entry.args[0] for entry in scan.call_args_list], [provider, provider])
        self.assertIn("tron.scan_rate_limited retry_in_s=42", stderr.getvalue())
        self.assertIn("http_status=429", stderr.getvalue())

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1", "BOT_RUNTIME_LOG_FORMAT": "structured"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep", side_effect=[None] * 20 + [KeyboardInterrupt])
    @patch("botcore.management.commands.scan_tron_blocks.configure_tron_provider")
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks")
    def test_earlier_fetch_failure_does_not_discard_later_fetch_rate_limit(self, scan, configure, sleep):
        provider = TronGridProvider("https://example.test", "fixture-first,fixture-second")
        configure.return_value = provider, BotSettings.load()
        scan.side_effect = [ValueError("synthetic invalid block"), {"scanned": 0}]
        stderr = StringIO()
        with patch.object(provider, "active_rate_limit", return_value=TronRateLimited(60)):
            with self.assertRaises(KeyboardInterrupt):
                call_command("scan_tron_blocks", stdout=StringIO(), stderr=stderr)

        self.assertEqual(sleep.call_args_list, [call(3)] * 21)
        configure.assert_called_once_with(strict_network=True)
        self.assertIn("tron.scan_rate_limited retry_in_s=60", stderr.getvalue())

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.time.sleep")
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks", side_effect=TronRateLimited(75))
    def test_one_shot_reports_rate_limit_without_waiting(self, scan, sleep):
        with self.assertRaisesMessage(CommandError, "重试等待=75 秒"):
            call_command("scan_tron_blocks", "--once", stdout=StringIO(), stderr=StringIO())
        scan.assert_called_once()
        sleep.assert_not_called()

    @patch.dict(os.environ, {"ENABLE_TRON_NETWORK": "1"})
    @patch("botcore.management.commands.scan_tron_blocks.get_tron_scan_log_enabled", side_effect=OperationalError)
    @patch("botcore.management.commands.scan_tron_blocks.scan_blocks", return_value={"scanned": 1})
    def test_scanner_restores_normal_output_when_switch_cannot_be_read(self, scan, read_setting):
        stdout = StringIO()

        call_command("scan_tron_blocks", "--once", stdout=stdout)

        scan.assert_called_once()
        self.assertEqual(read_setting.call_count, 3)
        self.assertIn("信息 [TRON] TRON 扫块完成。", stdout.getvalue())
