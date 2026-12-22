import os
import signal
import threading
from argparse import ArgumentParser
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from queue import Empty, SimpleQueue
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection, connections

from botcore import local_process_lock
from botcore.bot.broadcast_delivery import deliver_broadcast_batch
from botcore.bot.price_888_delivery import deliver_price_888_batch
from botcore.bot.private_support_delivery import (
    PrivateSupportDelivery,
    cleanup_expired_reply_links,
    cleanup_expired_support_tasks,
)
from botcore.bot.recharge_delivery import deliver_recharge_batch
from botcore.modules import module_enabled
from botcore.network import network_enabled
from botcore.runtime_logging import (
    RuntimeLogValue,
    RuntimeWarningLimiter,
    elapsed_ms,
    format_runtime_event,
    write_runtime_event,
)

LOG_COMPONENT = "botcore.telegram"
POLL_INTERVAL = 2
CLEANUP_INTERVAL = 60
LANES = {
    "relay": "support", "lookup": "tron", "recharge": "recharge", "price_888": "price_888", "broadcast": "broadcasts",
}


def _delivery(lane: str) -> Callable[..., dict[str, int]]:
    if lane == "broadcast":
        return deliver_broadcast_batch
    if lane == "price_888":
        return deliver_price_888_batch
    if lane == "recharge":
        return deliver_recharge_batch
    return partial(PrivateSupportDelivery().deliver_batch, lookup_lane=lane == "lookup")


class Command(BaseCommand):
    help = "处理 Telegram 群发、私聊客服、TRON 查询、商城充值到账与 +888 地板价提醒（默认禁用网络）。"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.output_lock = threading.Lock()

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--once", action="store_true", help="Process a bounded batch from each queue and exit.")

    def _event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        output = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        with self.output_lock:
            write_runtime_event(output, LOG_COMPONENT, level, event, message, **fields)

    def handle(self, *args, once: bool, verbosity: int, **options) -> None:
        if not network_enabled("telegram"):
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "support.network_disabled",
                "Telegram 网络访问未启用。请在运行设置中开启 Telegram Bot API。迁移前兼容环境可设置 ENABLE_TELEGRAM_NETWORK=1。",
            ))
        stop = threading.Event()
        previous_handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[signum] = signal.signal(signum, lambda *_: stop.set())

        def report_lock_wait():
            self._event("WARNING", "support.lock_waiting", "同一个数据库已有私聊任务进程，正在等待接管。")

        # 本机启动器和独立常驻命令共享锁。跨主机和单次任务仍由数据库租约协调。
        local_worker = not once and not os.getenv("BOT_DEPLOY_ROOT") and local_process_lock.fcntl is not None
        lock = (
            local_process_lock.local_database_process_lock("private-support", stop, report_lock_wait)
            if local_worker else nullcontext(True)
        )
        try:
            with lock as acquired:
                if not acquired:
                    return
                self._event("INFO", "support.worker_started", "Telegram 私聊任务进程已启动。")
                if once:
                    for lane in LANES:
                        if stop.is_set():
                            break
                        self._tick(
                            _delivery(lane), lane, stop, show_empty=True, once=True, cleanup=lane == "relay",
                        )
                else:
                    self._supervise(stop, verbosity >= 2)
        except CommandError:
            raise
        except Exception as error:
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "support.worker_failed",
                "Telegram 私聊任务处理异常。", error_type=type(error).__name__,
            )) from None
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            self._event("INFO", "support.worker_stopped", "Telegram 私聊任务进程已停止。")

    def _supervise(self, stop: threading.Event, show_empty: bool) -> None:
        errors: SimpleQueue[str] = SimpleQueue()
        workers = []
        try:
            for lane in LANES:
                worker = threading.Thread(
                    target=self._run_lane, args=(lane, stop, show_empty, errors), name=f"private-support-{lane}",
                )
                worker.start()
                workers.append(worker)
            stop.wait()
        finally:
            stop.set()
            for worker in workers:
                worker.join()
        try:
            failure = errors.get_nowait()
        except Empty:
            return
        raise CommandError(format_runtime_event(
            LOG_COMPONENT, "ERROR", "support.worker_failed", "Telegram 私聊任务工作循环异常。",
            error_type=failure,
        ))

    def _run_lane(
        self, lane: str, stop: threading.Event, show_empty: bool, errors: SimpleQueue[str],
    ) -> None:
        warnings = RuntimeWarningLimiter()
        try:
            delivery = _delivery(lane)
            next_cleanup_at = 0.0
            while not stop.is_set():
                cleanup = lane == "relay" and monotonic() >= next_cleanup_at
                try:
                    self._tick(delivery, lane, stop, show_empty=show_empty, cleanup=cleanup)
                    if cleanup:
                        next_cleanup_at = monotonic() + CLEANUP_INTERVAL
                except DatabaseError as error:
                    error_type = type(error).__name__
                    if warnings.permits(lane, error_type):
                        self._event(
                            "WARNING", "support.database_retry", "Telegram 私聊任务数据库暂不可用，将重试。",
                            lane=lane, error_type=error_type, retry_in_s=POLL_INTERVAL,
                        )
                stop.wait(POLL_INTERVAL)
        except Exception as error:
            errors.put(type(error).__name__)
            stop.set()
        finally:
            connections.close_all()

    def _tick(
        self, delivery: Callable[..., dict[str, int]], lane: str, stop: threading.Event,
        *, show_empty: bool, once: bool = False, cleanup: bool = False,
    ) -> None:
        started = monotonic()
        # 单次命令可能由已有事务的调用方执行，不能关闭正在使用的 MySQL 连接。
        if not connection.in_atomic_block:
            close_old_connections()

        def stopping() -> bool:
            return stop.is_set() or not module_enabled("telegram", LANES[lane])

        counts = {} if stopping() else delivery(stopping=stopping)
        # 关闭客服或机器人只暂停投递，回复映射及终态任务仍沿用原保留期限。
        if cleanup and not stop.is_set():
            counts["expired_links"] = cleanup_expired_reply_links()
            counts["expired_tasks"] = cleanup_expired_support_tasks()
        if not counts:
            return
        has_results = any(counts.values())
        if show_empty or has_results:
            self._event(
                "INFO" if once or has_results else "DEBUG",
                "support.batch_finished", "本批 Telegram 私聊任务已处理。",
                lane=lane, duration_ms=elapsed_ms(started), **counts,
            )
