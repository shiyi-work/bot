"""Install dependencies and own the Bot HTTP and optional network processes."""

import json
import os
import select
import signal
import socket
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field
from enum import Enum, auto
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

HEALTH_URL = "http://127.0.0.1:2000/deployment-health/"
WEB_ADDRESS = ("0.0.0.0", 2000)
WEB_WORKERS = 2
# 冷启动和候选都要先在 Gunicorn 主进程预加载 Django；放行后的复核无需重新预加载。
WEB_START_SECONDS = 120
WEB_CONFIRM_SECONDS = 30
WORKER_RETRY_SECONDS = 15
NETWORK_SUPERVISOR = "supervise_network_workers"


class RuntimeFailure(Exception):
    """A runtime step failed with a message safe for the operator."""


class ShutdownRequested(Exception):
    """让监督进程按原有退出流程清理进程组，重启时按日志恢复未完成的切换。"""


class MigrationMode(Enum):
    COMPATIBLE = auto()
    ONLINE = auto()
    MAINTENANCE = auto()


def _signal_group(process: subprocess.Popen, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS 上控制通道关闭可早于退出状态可读。仅在确认已退出后重试，不能忽略真实权限错误。
        try:
            process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            raise PermissionError("无法向仍运行的进程组发送信号。") from None
        with suppress(ProcessLookupError):
            os.killpg(process.pid, sig)


class _HealthSocket(socket.socket):
    """HTTP 头和正文的每次读取共用一个截止时间，间歇到达的数据不能续期。"""

    def __init__(self, deadline: float, stopping: Callable[[], bool] | None):
        super().__init__()
        self.deadline = deadline
        self.stopping = stopping

    def arm(self) -> None:
        if self.stopping and self.stopping():
            raise ShutdownRequested
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.settimeout(min(0.25, remaining))

    def recv_into(self, *args, **kwargs):
        # 在 SocketIO 标记读取失败前检查停机，仍有时间则继续等同一响应。
        while True:
            self.arm()
            try:
                return super().recv_into(*args, **kwargs)
            except TimeoutError:
                continue


def health(*, deadline: float | None = None, stopping: Callable[[], bool] | None = None) -> str | None:
    limit = monotonic() + 2
    target = urlsplit(HEALTH_URL)
    try:
        with (
            _HealthSocket(limit if deadline is None else min(deadline, limit), stopping) as probe,
            closing(HTTPConnection(target.netloc)) as client,
        ):
            probe.arm()
            probe.connect((client.host, client.port))
            client.sock = probe
            probe.arm()
            client.request("GET", target.path, headers={"Connection": "close"})
            with client.getresponse() as response:
                if response.status != 200:
                    return None
                result = json.load(response)
            if isinstance(result, dict) and result.get("status") == "ok" and isinstance(result.get("version"), str):
                return result["version"]
    except (HTTPException, OSError, ValueError):
        pass
    return None


@dataclass
class _Candidate:
    master: subprocess.Popen
    gate: socket.socket
    workers: list[socket.socket] = field(default_factory=list)

    def ready(self) -> bool:
        # 存活通道只用于检查 EOF。任何一名已确认的进程退出都要放弃本次交接。
        return (
            self.master.poll() is None and len(self.workers) == WEB_WORKERS
            and not select.select(self.workers, [], [], 0)[0]
        )

    def wait_ready(self, stopping: Callable[[], bool]) -> bool:
        self.gate.settimeout(0.25)
        deadline = monotonic() + WEB_START_SECONDS
        while self.master.poll() is None and monotonic() < deadline:
            if stopping():
                raise ShutdownRequested
            if len(self.workers) == WEB_WORKERS:
                return self.ready()
            if self.workers and select.select(self.workers, [], [], 0)[0]:
                return False
            try:
                data, fds, _, _ = socket.recv_fds(self.gate, 1, 1)
            except TimeoutError:
                continue
            if data != b"R" or len(fds) != 1:
                for fd in fds:
                    os.close(fd)
                return False
            self.workers.append(socket.socket(fileno=fds[0]))
        return False

    def close(self) -> None:
        self.gate.close()
        for worker in self.workers:
            worker.close()


class Runtime:
    def __init__(self, database: Path):
        if os.getenv("DATABASE_URL", "").strip() or os.getenv("BOT_EXTERNAL_DATABASE_CONFIGURED") == "1":
            raise RuntimeFailure(
                "托管在线升级使用 SQLite。请清空托管配置中的 DATABASE_URL，或直接运行 Django 使用 MySQL。"
            )
        self.env = {
            **os.environ,
            "BOT_DEPLOY_ROOT": str(database.parent.parent),
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "PYTHON_DOTENV_DISABLED": "1",
            "SQLITE_NAME": str(database),
        }
        self.stopping: Callable[[], bool] = lambda: False
        self.python_path = self.env.get("PYTHONPATH", "")
        self.web: subprocess.Popen | None = None
        self._listener: socket.socket | None = None
        self._pending: _Candidate | None = None
        self._web_release: Path | None = None
        self.worker_release: Path | None = None
        self.workers: dict[str, subprocess.Popen] = {}
        self.worker_retry_at: dict[str, float] = {}
        self.worker_commands: list[str] = []

    def _worker_commands(self, release: Path) -> list[str]:
        commands_dir = release / "botcore/management/commands"
        # 新发行包由应用根据数据库开关调度。即使所有网络关闭，也要能接收后续启用。
        if (commands_dir / f"{NETWORK_SUPERVISOR}.py").is_file():
            return [NETWORK_SUPERVISOR]

        # 旧发行包尚无调度入口，仍由托管镜像按启动环境选择进程。
        commands = []
        if self.env.get("ENABLE_TELEGRAM_NETWORK") == "1":
            commands.append("run_bot")
            for command in ("deliver_tron_notifications", "process_private_messages"):
                if (commands_dir / f"{command}.py").is_file():
                    commands.append(command)
        if self.env.get("ENABLE_TRON_NETWORK") == "1":
            commands.extend(("monitor_tron", "scan_tron_blocks"))
        if (
            self.env.get("ENABLE_TELEGRAM_ACCOUNT_NETWORK") == "1"
            or (self.env.get("ENABLE_TRON_NETWORK") == "1" and self.env.get("TRON_PENDING_API_URL", "").strip())
        ) and (commands_dir / "monitor_freeze_sources.py").is_file():
            commands.append("monitor_freeze_sources")
        if self.env.get("ENABLE_PRIVATE_NOTICE_NETWORK") == "1" and (
            release / "botcore/management/commands/deliver_private_notices.py"
        ).is_file():
            commands.append("deliver_private_notices")
        if self.env.get("ENABLE_BARK_NETWORK") == "1" and (commands_dir / "deliver_bark_notifications.py").is_file():
            commands.append("deliver_bark_notifications")
        return commands

    def command(self, release: Path, *args: str) -> list[str]:
        return [str(release / ".venv/bin/python"), *args]

    def environment(self, release: Path) -> dict[str, str]:
        return {**self.env, "PYTHONPATH": os.pathsep.join(filter(None, [self.python_path, str(release)]))}

    def run(self, release: Path, args: list[str], *, interactive: bool = False) -> int:
        try:
            return subprocess.run(
                args,
                cwd=release,
                env=self.environment(release),
                timeout=None if interactive else 240,
                stdout=None if interactive else subprocess.DEVNULL,
                stderr=None if interactive else subprocess.DEVNULL,
                check=False,
            ).returncode
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeFailure("运行命令失败或超时。") from error

    def install(self, release: Path) -> None:
        status = self.run(release, ["uv", "sync", "--locked", "--no-dev", "--python", sys.executable])
        if status:
            raise RuntimeFailure("安装目标版本的锁定依赖失败。")
        status = self.manage(release, "check")
        if status:
            raise RuntimeFailure("目标版本未通过 Django 系统检查。")

    def manage(self, release: Path, *args: str, interactive: bool = False) -> int:
        return self.run(release, self.command(release, "manage.py", *args), interactive=interactive)

    def migrate(self, release: Path, operation: str) -> None:
        status = self.run(release, self.command(release, "-m", "bot_deploy.migrations", operation))
        if status == 2:
            raise RuntimeFailure("目标版本与当前数据库迁移不兼容。")
        if status:
            raise RuntimeFailure("无法验证目标版本的数据库迁移。")
        if operation != "rollback" and self.manage(release, "migrate", "--noinput"):
            raise RuntimeFailure("目标版本的数据库迁移失败。")

    def migration_mode(self, release: Path, operation: str) -> MigrationMode:
        command = "rollback-plan" if operation == "rollback" else "plan"
        status = self.run(release, self.command(release, "-m", "bot_deploy.migrations", command))
        if status == 0:
            return MigrationMode.COMPATIBLE
        if status == 4 and operation == "upgrade":
            return MigrationMode.ONLINE
        if status == 5 and operation == "rollback":
            raise RuntimeFailure("已有单人通知记录，旧版无法区分群发和单发，请保留记录并向前修复。")
        if status == 3 and operation == "upgrade":
            if self.env.get("BOT_ALLOW_MAINTENANCE_MIGRATIONS") == "1":
                return MigrationMode.MAINTENANCE
            raise RuntimeFailure("目标版本需要维护窗口，已中止升级并继续运行原版本。")
        if status in (2, 3, 4):
            raise RuntimeFailure("目标版本与当前数据库迁移不兼容。")
        raise RuntimeFailure("无法预检数据库迁移，继续运行原版本。")

    def migrate_online(self, release: Path) -> None:
        status = self.run(release, self.command(release, "-m", "bot_deploy.migrations", "online"))
        if status or self.migration_mode(release, "upgrade") is not MigrationMode.COMPATIBLE:
            raise RuntimeFailure("在线迁移未通过复核，请检查数据库和锁占用后重试。")

    def spawn(self, release: Path, *args: str) -> subprocess.Popen:
        return subprocess.Popen(
            self.command(release, *args), cwd=release, env=self.environment(release), start_new_session=True,
        )

    def _spawn_web(self, release: Path, previous: str, gate: socket.socket | None = None) -> subprocess.Popen:
        # 监听套接字始终由托管进程持有。新旧 Gunicorn 直接使用它，不引入额外的转发或请求重放。
        if self._listener is None:
            self._listener = socket.create_server(WEB_ADDRESS, backlog=2048)
            self._listener.setblocking(False)
        fd = self._listener.fileno()
        fds = [fd]
        env = self.environment(release)
        env["BOT_PREVIOUS_RELEASE"] = previous
        args = ["-m", "gunicorn", "--bind", f"fd://{fd}", "--preload",
                "--workers", str(WEB_WORKERS), "--graceful-timeout", "30", "--no-control-socket"]
        if gate is not None:
            env["BOT_HANDOFF_FD"] = str(gate.fileno())
            fds.append(gate.fileno())
            args.extend(["--config", "python:bot_deploy.handoff"])
        return subprocess.Popen(
            self.command(release, *args, "bot_deploy.web:application"),
            cwd=release, env=env, start_new_session=True, pass_fds=tuple(fds),
        )

    def start_web(self, release: Path, previous: str = "") -> None:
        self.web = self._spawn_web(release, previous)
        self._web_release = release
        self._wait_web(release, timeout=WEB_START_SECONDS)

    def _wait_web(self, release: Path, *, timeout: int) -> None:
        deadline = monotonic() + timeout
        while True:
            if self.stopping():
                raise ShutdownRequested
            if monotonic() >= deadline:
                break
            if self.web is None or self.web.poll() is not None:
                raise RuntimeFailure("目标 Web 进程在 HTTP 健康检查完成前退出。")
            version = health(deadline=deadline, stopping=self.stopping)
            if self.stopping():
                raise ShutdownRequested
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            if version == release.name and self.web.poll() is None:
                return
            sleep(min(0.25, remaining))
        raise RuntimeFailure(f"目标版本未在 {timeout} 秒内通过 HTTP 健康检查。")

    def prepare_web(self, release: Path, previous: str) -> None:
        """两个新进程均通过就绪探测后才允许交接，期间旧站正常服务。"""
        if self._pending is not None:
            raise RuntimeFailure("已有候选 Web 进程。")
        gate, child = socket.socketpair()
        try:
            with child:
                candidate = self._spawn_web(release, previous, child)
        except BaseException:
            gate.close()
            raise
        self._pending = _Candidate(candidate, gate)
        try:
            if self._pending.wait_ready(self.stopping):
                return
        except OSError:
            pass
        count = len(self._pending.workers)
        self.discard_web()
        raise RuntimeFailure(f"候选 Web 进程未全部就绪（已收到 {count}/{WEB_WORKERS} 个信号）。")

    def discard_web(self) -> None:
        if self._pending is not None:
            candidate = self._pending
            self._pending = None
            # 未放行的进程没有在途请求，先结束整个候选进程组再关闭控制端。
            try:
                _signal_group(candidate.master, signal.SIGKILL)
                candidate.master.wait()
            finally:
                candidate.close()

    def promote_web(self, release: Path) -> None:
        if self._pending is None or not self._pending.ready():
            raise RuntimeFailure("候选 Web 进程已退出。")
        candidate = self._pending
        # 先显式通知共用控制端的所有工作进程。发送失败时仍可丢弃候选并保留原站。
        candidate.gate.sendall(b"G")
        old = self.web
        self.web = candidate.master
        self._web_release = release
        self._pending = None
        candidate.close()
        if old is not None:
            self._stop_processes([old], timeout=32)
        self._wait_web(release, timeout=WEB_CONFIRM_SECONDS)

    def recover_web(self, release: Path, previous: str) -> None:
        self.discard_web()
        # 切流前失败时继续使用原进程。繁忙的旧站暂时无法响应探测不代表进程已退出。
        if self._web_release == release and self.web is not None and self.web.poll() is None:
            return
        self.stop_web()
        self.start_web(release, previous)

    def start_workers(self, release: Path) -> None:
        warmup = "warm_tron_address_cache"
        if self.env.get("REDIS_URL", "").strip() and (release / f"botcore/management/commands/{warmup}.py").is_file():
            try:
                status = self.manage(release, warmup)
            except RuntimeFailure:
                status = 1
            if status:
                print("TRON 监控地址缓存预热失败，继续启动后台进程。", flush=True)
        self.worker_release = release
        self.worker_commands = self._worker_commands(release)
        if NETWORK_SUPERVISOR not in self.worker_commands and "scan_tron_blocks" not in self.worker_commands:
            print(
                "tron.scan_disabled TRON 网络未启用，扫块器未启动。设置 ENABLE_TRON_NETWORK=1 后重新创建容器。",
                flush=True,
            )
        self.maintain_workers()

    def maintain_workers(self) -> None:
        if self.worker_release is None:
            return
        now = monotonic()
        for command in self.worker_commands.copy():
            child = self.workers.get(command)
            if child is not None:
                status = child.poll()
                if status is None:
                    continue
                if command == NETWORK_SUPERVISOR:
                    # 监督进程异常退出时，同组轮询、投递或扫块进程可能仍在运行。
                    self._stop_processes([child])
                self.workers.pop(command)
                # 无可用来源时命令返回配置错误，重启进程无法改变容器的环境变量。
                if command == "monitor_freeze_sources" and status == 78:
                    self.worker_commands.remove(command)
                    self.worker_retry_at.pop(command, None)
                    print("冻结预警来源配置不可用，请修正配置后重新创建容器。", flush=True)
                    continue
                self.worker_retry_at[command] = now + WORKER_RETRY_SECONDS
                print(f"Bot 后台命令 {command} 已退出，将重试。", flush=True)
            if self.worker_retry_at.get(command, now) <= now:
                try:
                    self.workers[command] = self.spawn(self.worker_release, "manage.py", command)
                except OSError:
                    self.worker_retry_at[command] = now + WORKER_RETRY_SECONDS
                    print(f"Bot 后台命令 {command} 启动失败，将重试。", flush=True)

    @staticmethod
    def _stop_processes(processes: list[subprocess.Popen], *, timeout: float = 12) -> None:
        for process in processes:
            _signal_group(process, signal.SIGTERM)
        deadline = monotonic() + timeout
        for process in processes:
            try:
                process.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                _signal_group(process, signal.SIGKILL)
                process.wait()
            # The group can retain workers after its leader exits.
            _signal_group(process, signal.SIGKILL)

    def stop_workers(self) -> None:
        self._stop_processes(list(self.workers.values()))
        self.worker_release = None
        self.workers.clear()
        self.worker_retry_at.clear()
        self.worker_commands.clear()

    def stop_web(self) -> None:
        if self.web is not None:
            self._stop_processes([self.web], timeout=32)
            self.web = None
            self._web_release = None

    def stop(self) -> None:
        self.discard_web()
        self.stop_workers()
        self.stop_web()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
