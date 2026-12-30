"""Prepare release artifacts and switch the SQLite-backed runtime in place."""

import fcntl
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep

from .releases import Release, ReleaseError, ReleaseSource
from .runtime import MigrationMode, Runtime, RuntimeFailure, ShutdownRequested
from .state import TERMINAL_STATUSES, Job, State, StateError, sync_directory


@contextmanager
def deployment_lock(path: Path, mode: int) -> Iterator[None]:
    with path.open("a+b") as lock:
        fcntl.flock(lock, mode)
        yield


def _remove_private_previews(copy: sqlite3.Connection) -> None:
    """旧版没有预览列。新版只保留去重记录，不可从备份恢复或重发短期私信内容。"""
    columns = copy.execute("PRAGMA table_xinfo('botcore_barkpersonalnotice')").fetchall()
    if not any(row[1].lower() == "private_preview" for row in columns):
        return
    with copy:
        copy.execute("""
            UPDATE botcore_barkpersonalnotice SET
                private_preview = NULL, next_attempt_at = NULL, lease_id = NULL
            WHERE private_preview IS NOT NULL
        """)
        if copy.execute("SELECT 1 FROM botcore_barkpersonalnotice WHERE private_preview IS NOT NULL LIMIT 1").fetchone():
            raise RuntimeFailure("无法清理 SQLite 备份中的私聊预览。")
    # 重建副本，去掉空闲页和已更新记录中残留的旧密文。
    copy.execute("VACUUM")


def snapshot(database: Path, destination: Path) -> None:
    # SQLite 的匿名临时库由连接管理，出错或进程中断不会留下含预览的具名快照。
    with closing(sqlite3.connect("")) as staging:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
            source.backup(staging)
        _remove_private_previews(staging)
        _publish_snapshot(staging, destination)


def _publish_snapshot(staging: sqlite3.Connection, destination: Path) -> None:
    with NamedTemporaryFile(dir=destination.parent, prefix=".snapshot-") as temporary:
        path = Path(temporary.name)
        with closing(sqlite3.connect(path)) as target:
            staging.backup(target)
            if target.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeFailure("SQLite 备份未通过完整性检查。")
        os.fsync(temporary.fileno())
        os.link(path, destination)
        sync_directory(destination.parent)


def restore(database: Path, source: Path) -> None:
    with source.open("rb") as backup, NamedTemporaryFile(dir=database.parent, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            shutil.copyfileobj(backup, temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
            for suffix in ("-wal", "-shm", "-journal"):
                database.with_name(database.name + suffix).unlink(missing_ok=True)
            path.replace(database)
            sync_directory(database.parent)
        finally:
            path.unlink(missing_ok=True)


class Supervisor:
    def __init__(self, state: State, source: ReleaseSource, runtime: Runtime):
        self.state = state
        self.source = source
        self.runtime = runtime
        self.maintenance_lock = state.root / ".maintenance.lock"

    def prepare(self, release: Release) -> Path:
        target = self.state.releases / release.version
        marker = target / ".installed.json"
        identity = asdict(release)
        if marker.is_file():
            if json.loads(marker.read_bytes()) != identity:
                raise RuntimeFailure("目标版本与已下载的发行记录不一致。")
            return target
        if target.exists():
            if self.state.current_version() == release.version:
                raise RuntimeFailure("当前版本的本地发行记录缺失。")
            shutil.rmtree(target)
        self.source.materialize(release, target)
        self.runtime.install(target)
        with NamedTemporaryFile(dir=target, prefix=".installed-", delete=False) as output:
            path = Path(output.name)
            try:
                output.write(json.dumps(identity).encode())
                output.flush()
                os.fsync(output.fileno())
                path.replace(marker)
                sync_directory(target)
            finally:
                path.unlink(missing_ok=True)
        return target

    def lookup(self, version: str) -> Release:
        for release in self.source.versions():
            if release.version == version:
                return release
        raise RuntimeFailure("已发布版本列表中没有目标版本。")

    def backup_path(self, job: Job) -> Path:
        return self.state.backups / f"{job.id}.sqlite3"

    def restore_source(self, job: Job) -> None:
        self.runtime.stop()
        restore(self.state.database, self.backup_path(job))
        self.state.activate(job.source_version)
        self.runtime.start_web(self.state.releases / job.source_version, self.state.previous_version())

    def open_current(self) -> None:
        version = self.state.current_version()
        job = self.state.job()
        journal = self.state.journal()
        if journal is not None:
            if job is None or journal != {"job_id": job.id}:
                raise RuntimeFailure("恢复记录与版本任务不一致。")
            if job.status == "succeeded" and version == job.target_version:
                self.runtime.start_web(self.state.releases / version, self.state.previous_version())
            else:
                if job.status not in {"switching", "failed"}:
                    raise RuntimeFailure("恢复记录中的任务状态无效。")
                self.restore_source(job)
                version = job.source_version
                if job.status == "switching":
                    self.state.mark(job, "failed", "切换中断，已恢复原版本和数据库。")
            self.state.clear_journal()
        elif version is None:
            requested = os.getenv("BOT_INITIAL_VERSION", "")
            release = self.lookup(requested) if requested else self.source.latest()
            print("首次启动，准备发行包和锁定依赖。", flush=True)
            target = self.prepare(release)
            print("发行包已就绪，开始数据库迁移。", flush=True)
            self.runtime.migrate(target, "install")
            print("迁移完成，等待 Web 进程通过 HTTP 健康检查。", flush=True)
            self.runtime.start_web(target)
            # 首次安装在探测成功后才提交版本指针。最终进程检查期间仍可能收到停机请求。
            if self.runtime.stopping():
                raise ShutdownRequested
            self.state.activate(release.version)
            version = release.version
        elif job is not None and job.status == "switching" and version == job.target_version:
            # 无维护日志时旧站始终允许写入。包括已提交的在线扩展在内，保留当前数据库。
            source = self.state.releases / job.source_version
            target = self.state.releases / version
            try:
                self.runtime.start_web(target, job.source_version)
            except (RuntimeFailure, OSError):
                self.runtime.stop()
                self.state.activate(job.source_version)
                self.runtime.start_web(source, self.state.previous_version())
                version = job.source_version
                self.state.mark(job, "failed", "目标版本重启失败，已切回原版本并保留当前数据。")
            else:
                self.state.mark(job, "succeeded", "已完成版本交接并通过 HTTP 健康检查。")
        else:
            self.runtime.start_web(self.state.releases / version, self.state.previous_version())
            if job is not None and job.status == "switching":
                self.state.mark(job, "failed", "切换中断，原版本仍在运行。")
        if self.runtime.stopping():
            raise ShutdownRequested
        self.runtime.start_workers(self.state.releases / version)
        print(f"Bot {version} 已通过 HTTP 健康检查。", flush=True)

    def process(self, job: Job) -> None:
        self.state.mark(job, "preparing")
        try:
            release = self.source.latest() if job.action == "upgrade" else self.lookup(job.target_version)
            if release.version != job.target_version:
                raise RuntimeFailure("稳定渠道已变化，请刷新后重试。")
            target = self.prepare(release)
        except (ReleaseError, RuntimeFailure, OSError, ValueError) as error:
            self.state.mark(job, "failed", failure_message(error))
            return

        with deployment_lock(self.maintenance_lock, fcntl.LOCK_EX):
            try:
                if self.state.current_version() != job.source_version:
                    raise RuntimeFailure("当前版本已变化，请刷新后重试。")
                mode = self.runtime.migration_mode(target, job.action)
            except (RuntimeFailure, StateError, OSError) as error:
                self.state.mark(job, "failed", failure_message(error))
                return
            if mode is not MigrationMode.MAINTENANCE:
                self.switch_compatible(job, target, online=mode is MigrationMode.ONLINE)
                return

            # 仅在显式开放的维护窗口执行不兼容的正向迁移。
            self.state.mark(job, "switching")
            self.runtime.stop()
            try:
                snapshot(self.state.database, self.backup_path(job))
                self.state.write_journal({"job_id": job.id})
                self.runtime.migrate(target, job.action)
                self.state.activate(job.target_version)
                self.runtime.start_web(target, job.source_version)
            except (RuntimeFailure, StateError, OSError, sqlite3.Error) as error:
                if self.state.journal() is not None:
                    self.restore_source(job)
                else:
                    self.runtime.start_web(self.state.releases / job.source_version, self.state.previous_version())
                self.state.mark(job, "failed", f"{failure_message(error)} 原版本已恢复运行。")
                self.state.clear_journal()
                self.runtime.start_workers(self.state.releases / job.source_version)
                return

            self.state.mark(job, "succeeded", "目标版本已通过 HTTP 健康检查。")
            self.state.clear_journal()
            self.runtime.start_workers(target)
            print(f"Bot {job.source_version} → {job.target_version} 切换成功。", flush=True)

    def switch_compatible(self, job: Job, target: Path, *, online: bool = False) -> None:
        """旧 Web 持续响应，在线扩展先提交再启动依赖新结构的候选进程。"""
        source = self.state.releases / job.source_version
        workers_stopped = False
        try:
            if not online:
                self.runtime.prepare_web(target, job.source_version)
            snapshot(self.state.database, self.backup_path(job))
            self.state.mark(job, "switching")
            if online or job.action == "rollback":
                self.runtime.stop_workers()
                workers_stopped = True
            if online:
                self.runtime.migrate_online(target)
                self.runtime.prepare_web(target, job.source_version)
            elif job.action == "rollback":
                # 预热和备份期间监听仍可能入队。最后一个写入者退出后再复核旧版能否接管。
                if self.runtime.migration_mode(target, job.action) is not MigrationMode.COMPATIBLE:
                    raise RuntimeFailure("回退前数据库状态已变化，继续运行当前版本。")
        except (RuntimeFailure, StateError, OSError, sqlite3.Error) as error:
            self.runtime.discard_web()
            if workers_stopped:
                self.runtime.start_workers(source)
            self.state.mark(job, "failed", failure_message(error))
            return

        if not workers_stopped:
            self.runtime.stop_workers()
        try:
            self.state.activate(job.target_version)
            self.runtime.promote_web(target)
        except (RuntimeFailure, StateError, OSError) as error:
            self.runtime.discard_web()
            if self.state.current_version() != job.source_version:
                self.state.activate(job.source_version)
            # 旧站一直可以写库，故障时只回切应用，绝不覆盖交接期间的写入。
            self.runtime.recover_web(source, job.target_version)
            self.runtime.start_workers(source)
            self.state.mark(job, "failed", f"{failure_message(error)} 已切回原版本并保留当前数据。")
            return
        self.runtime.start_workers(target)
        self.state.mark(job, "succeeded", "目标版本已通过 HTTP 健康检查，已完成平滑切换。")
        print(f"Bot {job.source_version} → {job.target_version} 平滑切换成功。", flush=True)

    def run(self, stopping: Callable[[], bool]) -> None:
        self.runtime.stopping = stopping
        try:
            with deployment_lock(self.maintenance_lock, fcntl.LOCK_EX):
                self.open_current()
            while not stopping():
                job = self.state.job()
                if job is not None and job.status not in TERMINAL_STATUSES:
                    self.process(job)
                if self.runtime.web.poll() is not None:
                    raise RuntimeFailure("Bot HTTP 进程意外退出。")
                self.runtime.maintain_workers()
                sleep(0.5)
        except ShutdownRequested:
            return
        finally:
            self.runtime.stop()


def failure_message(error: Exception) -> str:
    if isinstance(error, (ReleaseError, RuntimeFailure, StateError)):
        return str(error)
    return f"更新处理失败（{type(error).__name__}）。"
