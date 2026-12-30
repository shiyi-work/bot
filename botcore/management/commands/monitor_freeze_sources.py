"""独立读取可选的两种冻结预警来源。"""

import signal
import threading
from argparse import SUPPRESS
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from http.client import HTTPException

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connections

from botcore import local_process_lock
from botcore.models import TronFreezeSettings
from botcore.network import network_enabled
from botcore.network_health import TTL, generation, pulse
from botcore.runtime_logging import RuntimeWarningLimiter, write_runtime_event
from botcore.tron.freeze_config import PENDING, SENTINEL_WARNING, availability
from botcore.tron.freeze_sentinel import SentinelUnavailable
from botcore.tron.freeze_sources import FreezeSource
from botcore.tron.redis_store import TronRedisUnavailable


def _failure_reason(error):
    if isinstance(error, TronRedisUnavailable):
        return "redis_unavailable"
    if isinstance(error, DatabaseError):
        return "database_error"
    limited = getattr(error, "rate_limited", None)
    if limited is True or getattr(error, "code", None) == 429 or (
        limited is None and getattr(error, "retry_after", 0) > 15
    ):
        return "rate_limited"
    return "upstream_error"


def _sentinel_identity():
    """返回 TRONSentinel 当前绑定身份，用于中断旧账号的退避等待。"""

    config = TronFreezeSettings.objects.select_related("sentinel_account").filter(pk=1).first()
    account = config.sentinel_account if config else None
    return (
        config.sentinel_account_id if config else None,
        config.sentinel_telegram_id if config else None,
        account.telegram_id if account else None,
        account.status if account else None,
    )


class Command(BaseCommand):
    help = "只读轮询待打包交易池和 TRONSentinel 冻结线索。"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="各来源读取一轮后退出。")
        parser.add_argument("--local-launcher", action="store_true", help=SUPPRESS)

    def handle(self, *args, once, local_launcher, **options):
        available = availability()
        sources = {PENDING: available["pending_available"], SENTINEL_WARNING: available["sentinel_available"]}
        if not any(sources.values()):
            if local_launcher:
                return
            if once:
                raise CommandError(
                    "请在运行设置核对待打包节点及 HTTPS 主机名单，并检查 TRON 和 Telegram 账号模块。",
                    returncode=78,
                )
            # 常驻模式保留本地检查循环，网络或来源配置恢复后即可重新发现来源。
        stop = threading.Event()
        self.output_lock = threading.Lock()
        # 常驻时保留两个独立循环。未配置的来源只复核开关，不连接第三方。
        lanes = [FreezeSource(kind) for kind, enabled in sources.items() if enabled or not once]
        if once:
            results = [self._loop(lane, stop, once=True) for lane in lanes]
            if not all(results):
                raise CommandError("部分冻结预警来源核验失败，请检查上方诊断。")
            return
        self.source_states = {}
        handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        lock = nullcontext(True)
        if local_process_lock.fcntl is not None:
            lock = local_process_lock.local_database_process_lock(
                "freeze-sources", stop, lambda: self.stderr.write("同库已有冻结采集进程，等待接管。"),
            )
        try:
            with lock as acquired:
                if not acquired:
                    return
                self._run_sources(lanes, stop)
        finally:
            for signum, previous in handlers.items():
                signal.signal(signum, previous)

    def _run_sources(self, lanes, stop):
        try:
            with ThreadPoolExecutor(max_workers=len(lanes), thread_name_prefix="freeze-source") as pool:
                try:
                    workers = [pool.submit(self._loop, lane, stop) for lane in lanes]
                    done, _ = wait(workers, return_when=FIRST_COMPLETED)
                    for worker in done:
                        worker.result()
                finally:
                    stop.set()
        finally:
            pulse("monitor_freeze_sources", state="stopped")

    def _report(self, name, revisions, state, reason, *, record_result=None):
        overall, revision = revisions
        pulse(name, state=state, reason=reason, generation=revision, record_result=record_result)
        with self.output_lock:
            self.source_states[name] = revision, state
            # 只有仍属当前配置的故障能压过健康来源。空闲线程不能替另一线程续期。
            priority = {"waiting": 0, "running": 1, "error": 2}
            for other, (previous, status) in tuple(self.source_states.items()):
                if priority[status] <= priority[state]:
                    continue
                # 读取代际失败时没有任何版本依据。这个错误不能永久压住
                # 另一个来源已经确认的当前状态，下一次有效上报即可清除。
                if previous is None:
                    del self.source_states[other]
                    continue
                try:
                    if generation(other) == previous:
                        return
                except DatabaseError:
                    return
                del self.source_states[other]
            if state == "waiting":
                reason = "no_sources"
            pulse("monitor_freeze_sources", state=state, reason=reason, generation=overall, record_result=record_result)

    def _retry_wait(self, stop, name, revisions, delay, reason, *, identity=None):
        refresh = TTL.total_seconds() * 0.8
        pending = name == "freeze_pending"
        interval = 2 if pending else refresh
        elapsed = 0
        # Keep the process stoppable while preserving the upstream retry deadline.
        # The supervisor only gives children a short shutdown window, so a single
        # long Event.wait() could otherwise leave this worker alive past reaping.
        probe_elapsed = 0
        while delay > 0:
            step = min(delay, 2)
            if stop.wait(step):
                return
            delay -= step
            elapsed += step
            probe_elapsed += step
            if name == "freeze_sentinel" and identity is not None:
                try:
                    if _sentinel_identity() != identity:
                        return
                except DatabaseError:
                    # 配置暂时不可读时继续遵守上游退避期限，避免提前访问 Telegram。
                    pass
            if delay <= 0 or probe_elapsed < interval:
                continue
            probe_elapsed = 0
            try:
                current = generation(name)
                # 交易池换节点后允许提前检查新配置，同节点仍由客户端执行限流。
                if pending and revisions[1] is not None and current != revisions[1]:
                    return
                if elapsed < refresh:
                    continue
                elapsed = 0
                overall = generation("monitor_freeze_sources")
                state, detail = "error", reason
                if not pending and current != revisions[1]:
                    # 网络切换不能缩短 Telegram 的 FloodWait，也不能把旧错误写成新配置的结果。
                    state = "waiting"
                    detail = "rate_limited" if network_enabled("telegram_account") else "network_disabled"
                self._report(name, (overall, current), state, detail, record_result=False)
            except DatabaseError:
                # 读取配置失败时仍须遵守上游要求的等待时长。
                continue

    def _loop(self, lane, stop, once=False):
        name = "freeze_pending" if lane.kind == PENDING else "freeze_sentinel"
        warnings = RuntimeWarningLimiter()
        try:
            while not stop.is_set():
                delay = 1 if lane.kind == PENDING else 15
                revisions = (None, None)
                identity = None
                try:
                    if not once:
                        close_old_connections()
                        revisions = generation("monitor_freeze_sources"), generation(name)
                    alerts, notices = lane.poll()
                    if not once and lane.waiting_reason == "configuration":
                        # 当前配置尚未完成采集。等待心跳登记在当前代际，采集结果仍归原代际。
                        revisions = generation("monitor_freeze_sources"), generation(name)
                except (SentinelUnavailable, HTTPException, OSError, ValueError, DatabaseError, TronRedisUnavailable) as exc:
                    if name == "freeze_sentinel":
                        identity = getattr(lane, "identity", None)
                    delay = max(15, getattr(exc, "retry_after", 0))
                    if once or warnings.permits(lane.kind, type(exc).__name__):
                        with self.output_lock:
                            write_runtime_event(
                                self.stderr, "botcore.tron", "WARNING", "tron.freeze_source_failed",
                                "冻结预警来源读取失败。", source=lane.kind, error_type=type(exc).__name__,
                                retry_in_s=delay,
                            )
                    if once:
                        return False
                    reason = _failure_reason(exc)
                    self._report(name, revisions, "error", reason, record_result=True)
                    self._retry_wait(stop, name, revisions, delay, reason, identity=identity)
                else:
                    if once and lane.waiting_reason:
                        with self.output_lock:
                            write_runtime_event(
                                self.stderr, "botcore.tron", "WARNING", "tron.freeze_source_incomplete",
                                "冻结预警来源尚未完成本轮核验。", source=lane.kind,
                                reason=lane.waiting_reason,
                            )
                        return False
                    if once or alerts:
                        with self.output_lock:
                            write_runtime_event(
                                self.stdout, "botcore.tron", "INFO", "tron.freeze_source_checked",
                                "冻结线索检查完成。", source=lane.kind, alerts=alerts, notifications=notices,
                            )
                    if once:
                        return True
                    if lane.waiting_reason:
                        self._report(name, revisions, "waiting", lane.waiting_reason)
                        delay = 2
                    else:
                        self._report(name, revisions, "running", "")
                    stop.wait(delay)
        finally:
            if not once:
                pulse(name, state="stopped")
                connections.close_all()
