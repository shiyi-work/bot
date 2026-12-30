import signal
import threading
from argparse import ArgumentParser
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection, connections

from botcore.bot.freeze_groups import FreezeGroupDelivery
from botcore.bot.tron_notification_delivery import TronNotificationDelivery
from botcore.modules import module_revision
from botcore.network_health import TTL, generation, pulse
from botcore.runtime_logging import (
    RuntimeLogValue, RuntimeWarningLimiter, elapsed_ms, format_runtime_event, write_runtime_event,
)
from botcore.tron.redis_store import TronRedisUnavailable

LOG_COMPONENT = "botcore.telegram"
POLL_INTERVAL = 2
WORKER = "deliver_tron_notifications"


def _pause_reason() -> str:
    return "module_disabled" if module_revision("telegram", "tron") is None else ""


@dataclass(frozen=True)
class _QueueState:
    revision: str
    reported_at: float
    state: str
    reason: str


class _DeliveryHealth:
    """私聊和群播独立消费，空闲队列的心跳不能掩盖另一条队列的故障。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._queues: dict[bool, _QueueState] = {}

    def report(self, groups: bool, revision: str, state: str, reason: str = "") -> None:
        with self._lock:
            now = monotonic()
            self._queues[groups] = _QueueState(revision, now, state, reason)
            other = self._queues.get(not groups)
            if state == "running":
                if other is None or other.revision != revision:
                    state, reason = "waiting", "starting"
                elif now - other.reported_at >= TTL.total_seconds():
                    state, reason = "error", "worker_error"
                else:
                    state, reason = other.state, other.reason
            pulse(WORKER, state=state, reason=reason, generation=revision)

    def batch(self, groups: bool, revision: str, counts: dict[str, int]) -> None:
        if counts.get("failed") or counts.get("retried"):
            self.report(groups, revision, "error", "delivery_failed")
        else:
            self.report(groups, revision, "running")


class Command(BaseCommand):
    help = "投递 Telegram 私聊提醒和已绑定的冻结群广播。"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--once", action="store_true", help="私聊和群组各处理一批到期任务后退出。")

    def _event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        stream = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        with self.output_lock:
            write_runtime_event(stream, LOG_COMPONENT, level, event, message, **fields)

    def handle(self, *args, once: bool, verbosity: int, **options) -> None:
        self.output_lock = threading.Lock()
        try:
            paused = _pause_reason()
            if paused:
                self._event(
                    "WARNING", "tron.delivery_paused",
                    "本批投递已暂停。请在模块管理检查机器人轮询与投递和 TRON 地址监控。",
                )
                return
        except DatabaseError:
            raise CommandError("暂时无法读取业务模块，请检查数据库连接并重试。") from None
        self.health = _DeliveryHealth()
        deliveries = (TronNotificationDelivery(emit=self._event), FreezeGroupDelivery(emit=self._event))
        stop = threading.Event()
        previous_handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        write_runtime_event(
            self.stdout, LOG_COMPONENT, "INFO", "tron.delivery_started", "TRON 通知投递已启动。",
        )
        try:
            if once:
                for index, delivery in enumerate(deliveries):
                    self._loop(delivery, stop, True, verbosity, groups=index == 1)
                return
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="tron-delivery") as pool:
                try:
                    workers = [
                        pool.submit(self._loop, worker, stop, False, verbosity, groups=index == 1)
                        for index, worker in enumerate(deliveries)
                    ]
                    done, _ = wait(workers, return_when=FIRST_COMPLETED)
                    for worker in done:
                        worker.result()
                finally:
                    # 先通知另一条队列退出，再等待线程池回收工作线程。
                    stop.set()
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            if not once:
                pulse(WORKER, state="stopped")
            write_runtime_event(
                self.stdout, LOG_COMPONENT, "INFO", "tron.delivery_stopped", "TRON 通知投递已停止。",
            )

    def _loop(self, delivery, stop: threading.Event, once: bool, verbosity: int, *, groups: bool) -> None:
        def stopping() -> bool:
            nonlocal paused
            if stop.is_set():
                return True
            paused = _pause_reason()
            # 关停后快速重开也结束旧批次，不以旧租约继续领取下一条。
            if not paused and generation(WORKER) != revision:
                paused = "starting"
            return bool(paused)

        def progress(counts: dict[str, int]) -> None:
            nonlocal last_update
            now = monotonic()
            if now - last_update >= 15 and not paused and not stopping():
                self.health.batch(groups, revision, counts)
                last_update = now

        warnings = RuntimeWarningLimiter()
        try:
            while not stop.is_set():
                started = last_update = monotonic()
                revision = ""
                try:
                    if not connection.in_atomic_block:
                        close_old_connections()
                    revision = generation(WORKER)
                    paused = _pause_reason()
                    counts = {} if paused else delivery.deliver_batch(
                        stopping=stopping, progress=None if once else progress,
                    )
                except (DatabaseError, TronRedisUnavailable) as error:
                    self._handle_storage_error(error, once, warnings)
                    if revision and not once and not stop.is_set():
                        reason = "redis_unavailable" if isinstance(error, TronRedisUnavailable) else "database_error"
                        self.health.report(groups, revision, "error", reason)
                else:
                    if paused and not stop.is_set():
                        self._event(
                            "WARNING", "tron.delivery_paused",
                            "配置已更新，本批投递已暂停。请核对运行设置和模块管理后重试。"
                            if paused == "starting" else
                            "本批投递已暂停。请在模块管理检查机器人轮询与投递和 TRON 地址监控。",
                            lane="冻结群广播" if groups else "私聊提醒", **counts,
                        )
                        if once:
                            return
                        self.health.report(groups, revision, "waiting", paused)
                        if paused == "module_disabled":
                            # 两路共用开关，任一路确认停用即唤醒另一条，退出线程池并交还连接。
                            stop.set()
                            return
                        stop.wait(POLL_INTERVAL)
                        continue
                    if not once and not stop.is_set():
                        self.health.batch(groups, revision, counts)
                    has_results = any(counts.values())
                    if (once and not groups) or verbosity >= 2 or has_results:
                        self._event(
                            "INFO" if once or has_results else "DEBUG",
                            "tron.group_batch_finished" if groups else "tron.delivery_batch_finished",
                            "本批冻结群广播投递已结束。" if groups else "本批 TRON 通知投递已结束。",
                            duration_ms=elapsed_ms(started), **counts,
                        )
                if once:
                    return
                stop.wait(POLL_INTERVAL)
        finally:
            if not once:
                connections.close_all()

    def _handle_storage_error(
        self, error: DatabaseError | TronRedisUnavailable, once: bool, warnings: RuntimeWarningLimiter,
    ) -> None:
        detail = ""
        if isinstance(error, TronRedisUnavailable):
            event = "tron.delivery_redis_failed"
            message = "TRON 通知队列暂不可用"
            if error.diagnostic:
                detail = error.diagnostic.value
            else:
                message += "，请检查持久 Redis 配置"
        else:
            event = "tron.delivery_database_failed"
            message = "TRON 通知投递暂时无法读取机器人或订阅配置"
        error_type = type(error).__name__
        if once:
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", event, f"{message}。{detail}", error_type=error_type,
            )) from None
        if warnings.permits(event, error_type, detail):
            self._event("WARNING", event, f"{message}，将重试。{detail}", error_type=error_type, retry_in_s=POLL_INTERVAL)
