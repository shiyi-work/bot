"""按共享网络许可调度后台任务。仅启动固定的管理命令，不接受外部命令或网络参数。"""

import signal
import subprocess
import sys
import threading
from argparse import SUPPRESS
from time import monotonic

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections, connections

from botcore.local_process_lock import local_database_process_lock
from botcore.network import network_snapshot
from botcore.network_health import prepare_worker_start, pulse
from botcore.network_worker_group import NetworkWorkerGroup
from botcore.runtime_logging import RuntimeWarningLimiter, write_runtime_event


POLL_SECONDS = 1
RETRY_SECONDS = 5
STOP_SECONDS = 8  # 托管更新器给整组 12 秒，留足回收子进程与释放锁的时间。
LOCAL_LAUNCHER_COMMANDS = {
    "run_bot", "monitor_tron", "scan_tron_blocks",
}
CHILD_LANES = {}


def _worker_state(name: str, state: str, reason: str = ""):
    # 父进程能确认启动中和退出，不能替任何工作循环签发「正常运行」的心跳。
    for worker in (name, *CHILD_LANES.get(name, ())):
        pulse(worker, state=state, reason=reason)


def worker_commands(*, local_launcher=False, loopback_web=False, with_bot=False, with_tron_notifications=False):
    """一次读取同时决定默认值来源和许可。已有数据库开关始终优先于本地启动参数。"""
    networks = network_snapshot()
    telegram, version = networks["telegram"]
    tron = networks["tron"][0]
    commands = set()
    if telegram:
        if not local_launcher or version:
            commands.update(("run_bot", "process_private_messages", "deliver_tron_notifications"))
        else:
            # 保留旧版定向启动参数。仅通知投递的显式许可不能顺带启用私聊与轮询。
            if with_bot or (loopback_web and not with_tron_notifications):
                commands.update(("run_bot", "process_private_messages"))
            if with_tron_notifications:
                commands.add("deliver_tron_notifications")
    if tron:
        commands.update(("monitor_tron", "scan_tron_blocks"))
    if networks["telegram_account"][0]:
        commands.add("monitor_freeze_sources")
    return commands


class WorkerPool:
    """每条命令至多保留一个子进程。关停不阻塞其它任务的配置刷新和重启。"""

    def __init__(self, emit, *, local_launcher: bool, verbosity: int, stop: threading.Event | None = None):
        self.emit = emit
        self.local_launcher = local_launcher
        self.verbosity = verbosity
        self.stop = stop or threading.Event()
        self.children: dict[str, NetworkWorkerGroup] = {}
        self.stopping: dict[str, float] = {}
        self.retry_at: dict[str, float] = {}
        self.warnings = RuntimeWarningLimiter()

    def _spawn(self, name):
        argv = [sys.executable, "-u", "manage.py", name]
        if self.local_launcher and name in LOCAL_LAUNCHER_COMMANDS:
            argv.append("--local-launcher")
        argv.extend(("--verbosity", str(self.verbosity)))
        return NetworkWorkerGroup(argv, cwd=settings.BASE_DIR)

    def _retry(self, name, now, **fields):
        self.retry_at[name] = now + RETRY_SECONDS
        _worker_state(name, "error", "start_failed")
        if self.warnings.permits(name):
            self.emit(
                "WARNING", "network.worker_retry", "后台任务未能持续运行，稍后单独重试。",
                command=name, retry_in_s=RETRY_SECONDS, **fields,
            )

    def reconcile(self, desired: set[str]):
        now = monotonic()
        for name in self.retry_at.keys() - desired:
            del self.retry_at[name]
            _worker_state(name, "stopped")
        for name, child in list(self.children.items()):
            status = child.poll()
            if status is not None:
                del self.children[name]
                if self.stopping.pop(name, None) is None and name in desired:
                    # 任意退出码均退避，包括无可用冻结来源时的 78，待后台补齐配置即可恢复。
                    self._retry(name, now, status=status)
                else:
                    _worker_state(name, "stopped")
            elif name in self.stopping:
                if now >= self.stopping[name]:
                    child.kill()
            elif name not in desired:
                child.terminate()
                self.stopping[name] = now + STOP_SECONDS

        # 同一命令必须等上一个进程退出并被回收后才能再次拉起。
        for name in sorted(desired - self.children.keys()):
            if self.stop.is_set():
                break
            if self.retry_at.get(name, now) > now:
                continue
            self.retry_at.pop(name, None)
            try:
                prepare_worker_start(name, *CHILD_LANES.get(name, ()))
            except DatabaseError as exc:
                self._retry(name, now, error_type=type(exc).__name__)
                continue
            if self.stop.is_set():
                _worker_state(name, "stopped")
                break
            try:
                self.children[name] = self._spawn(name)
            except OSError as exc:
                self._retry(name, now, error_type=type(exc).__name__)
            else:
                self.emit("INFO", "network.worker_started", "已启动后台任务进程。", command=name)

    def close(self):
        deadline = monotonic() + STOP_SECONDS
        for name, child in self.children.items():
            if name not in self.stopping and child.poll() is None:
                child.terminate()
        for name, child in self.children.items():
            try:
                child.wait(timeout=max(0, min(self.stopping.get(name, deadline), deadline) - monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for name in self.children.keys() | self.retry_at.keys():
            _worker_state(name, "stopped")
        self.children.clear()
        self.stopping.clear()
        self.retry_at.clear()


class Command(BaseCommand):
    help = "动态启停网络任务，开关由后台运行设置控制。"

    def add_arguments(self, parser):
        for flag in ("local-launcher", "loopback-web", "with-bot", "with-tron-notifications"):
            parser.add_argument(f"--{flag}", action="store_true", help=SUPPRESS)

    def _event(self, level, event, message, **fields):
        stream = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        write_runtime_event(stream, "launcher", level, event, message, **fields)

    def handle(self, *, local_launcher, loopback_web, with_bot, with_tron_notifications, verbosity, **options):
        stop = threading.Event()
        handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, lambda *_: stop.set())

        def waiting():
            self._event("WARNING", "network.waiting", "同一数据库已有网络监督进程，正在等待接管。")

        try:
            with local_database_process_lock("network-supervisor", stop, waiting) as acquired:
                if acquired:
                    self._run(
                        stop, verbosity, local_launcher=local_launcher, loopback_web=loopback_web,
                        with_bot=with_bot, with_tron_notifications=with_tron_notifications,
                    )
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)

    def _run(self, stop, verbosity, **launch):
        pool = WorkerPool(self._event, local_launcher=launch["local_launcher"], verbosity=verbosity, stop=stop)
        try:
            while not stop.is_set():
                try:
                    close_old_connections()
                    desired = worker_commands(**launch)
                except DatabaseError as exc:
                    # 异常时不得保留旧许可或回退环境。恢复后再按当前开关重新启动。
                    pool.reconcile(set())
                    pulse("supervisor", state="error", reason="database_error")
                    if pool.warnings.permits("network_config"):
                        self._event(
                            "WARNING", "network.config_unavailable", "无法读取网络许可，暂停后台任务。",
                            error_type=type(exc).__name__,
                        )
                else:
                    pulse("supervisor")
                    if not stop.is_set():
                        pool.reconcile(desired)
                stop.wait(POLL_SECONDS)
        finally:
            pool.close()
            pulse("supervisor", state="stopped")
            connections.close_all()
