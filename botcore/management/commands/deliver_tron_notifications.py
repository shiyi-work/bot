import os
import signal
import threading
from argparse import ArgumentParser
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection, connections

from botcore.bot.freeze_groups import FreezeGroupDelivery
from botcore.bot.tron_notification_delivery import TronNotificationDelivery
from botcore.modules import module_enabled
from botcore.network import network_enabled
from botcore.runtime_logging import (
    RuntimeLogValue, RuntimeWarningLimiter, elapsed_ms, format_runtime_event, write_runtime_event,
)
from botcore.tron.redis_store import TronRedisUnavailable

LOG_COMPONENT = "botcore.telegram"
POLL_INTERVAL = 2


class Command(BaseCommand):
    help = "投递 Telegram 私聊提醒和已绑定的冻结群广播，默认关闭网络。"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--once", action="store_true", help="私聊和群组各处理一批到期任务后退出。")

    def _event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        stream = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        with self.output_lock:
            write_runtime_event(stream, LOG_COMPONENT, level, event, message, **fields)

    def handle(self, *args, once: bool, verbosity: int, **options) -> None:
        if not network_enabled("telegram"):
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "tron.delivery_network_disabled",
                "Telegram 网络访问未启用。请在运行设置中开启 Telegram Bot API。迁移前兼容环境可设置 ENABLE_TELEGRAM_NETWORK=1。",
            ))

        self.output_lock = threading.Lock()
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
            write_runtime_event(
                self.stdout, LOG_COMPONENT, "INFO", "tron.delivery_stopped", "TRON 通知投递已停止。",
            )

    def _loop(self, delivery, stop: threading.Event, once: bool, verbosity: int, *, groups: bool) -> None:
        def stopping() -> bool:
            return stop.is_set() or not module_enabled("telegram", "tron")

        warnings = RuntimeWarningLimiter()
        try:
            while not stop.is_set():
                started = monotonic()
                try:
                    if not connection.in_atomic_block:
                        close_old_connections()
                    if stopping():
                        if once:
                            return
                        stop.wait(POLL_INTERVAL)
                        continue
                    counts = delivery.deliver_batch(stopping=stopping)
                except (DatabaseError, TronRedisUnavailable) as error:
                    self._handle_storage_error(error, once, warnings)
                else:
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
