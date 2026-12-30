"""独立处理已启用的个人 Bark 通知。"""

import signal
import threading
from argparse import SUPPRESS
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from time import monotonic

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection, connections

from botcore import local_process_lock
from botcore.bot.bark_monitoring import deliver_monitor_batch
from botcore.modules import module_enabled
from botcore.network import network_enabled
from botcore.network_health import generation, pulse
from botcore.runtime_logging import RuntimeWarningLimiter, write_runtime_event
from botcore.services.bark_incoming import run_bark_incoming
from botcore.services.bark_personal import deliver_personal_batch, prune_personal_notices
from botcore.tron.redis_store import TronRedisUnavailable


class Command(BaseCommand):
    help = "投递个人 Bark 提醒。常驻模式可监听本人主动开启的 Telegram 私聊提醒。"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="各投递一批待发通知，不连接 Telegram 账号。")
        parser.add_argument("--local-launcher", action="store_true", help=SUPPRESS)

    def _event(self, level, event, message, **fields):
        stream = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        with self.output_lock:
            write_runtime_event(stream, "botcore.bark", level, event, message, **fields)

    def handle(self, *args, once, local_launcher, **options):
        # 单次运行保留过期清理。_loop 在每条通道投递前检查模块，停用时只做清理。
        if not once and not network_enabled("bark"):
            if local_launcher:
                return
            raise CommandError("Bark 推送未启用。请在模块管理中核对 Bark 通知。")
        self.output_lock = threading.Lock()
        stop = threading.Event()
        handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        lock = nullcontext(True)
        if not once and local_process_lock.fcntl is not None:
            lock = local_process_lock.local_database_process_lock(
                "bark", stop, lambda: self._event("WARNING", "bark.waiting", "已有同库 Bark 任务，等待接管。"),
            )
        try:
            with lock as acquired:
                if not acquired:
                    return
                self._run(stop, once)
        except Exception as error:
            raise CommandError(f"Bark 通知进程退出（{type(error).__name__}）。") from None
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)

    def _run(self, stop, once):
        lanes = {"个人通知": deliver_personal_batch}
        if settings.TRON_REDIS_URL or getattr(settings, "REDIS_URL", ""):
            lanes["地址监控"] = deliver_monitor_batch
        else:
            self._event("WARNING", "bark.no_redis", "未配置持久 Redis，仅处理私聊和测试通知。")
        if once:
            for lane, deliver in lanes.items():
                self._loop(lane, deliver, stop, once=True)
            return
        self._event("INFO", "bark.started", "Bark 通知投递已启动。")
        # 两条投递通道之外还要常驻运行 Bark 私聊监听。为后续增加投递通道留出独立线程，
        # 避免监听任务排队后无法建立账号连接。
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="bark") as pool:
            try:
                workers = [pool.submit(self._loop, lane, deliver, stop) for lane, deliver in lanes.items()]
                # 监听线程根据最新账号网络和用户授权增减连接，关闭时不连接 Telegram。
                workers.append(pool.submit(run_bark_incoming, stop, self._event))
                # 任一循环意外结束时停止同组线程，交由进程管理器恢复。
                done, _ = wait(workers, return_when=FIRST_COMPLETED)
                for worker in done:
                    worker.result()
                if not stop.is_set():
                    raise CommandError("Bark 工作线程已退出。")
            finally:
                stop.set()
        self._event("INFO", "bark.stopped", "Bark 通知投递已停止。")

    def _loop(self, lane, deliver, stop, once=False):
        warnings = RuntimeWarningLimiter()
        cleanup = 0.0
        required = ("bark", "tron") if deliver is deliver_monitor_batch else ("bark",)
        task = "bark_monitor" if deliver is deliver_monitor_batch else "deliver_bark_notifications"

        def paused():
            return stop.is_set() or not network_enabled("bark") or not module_enabled(*required)

        try:
            while not stop.is_set():
                try:
                    if not connection.in_atomic_block:
                        close_old_connections()
                    revision = generation(task) if not once else None
                    if not once and task == "deliver_bark_notifications" and not (
                        settings.TRON_REDIS_URL or getattr(settings, "REDIS_URL", "")
                    ):
                        pulse("bark_monitor", state="waiting", reason="storage_error")
                    # 暂停投递时仍按隐私保留期限清理本地记录。
                    if deliver is deliver_personal_batch and monotonic() >= cleanup:
                        prune_personal_notices()
                        cleanup = monotonic() + 600
                    if paused():
                        if once:
                            return
                        reason = "module_disabled" if network_enabled("bark") else "network_disabled"
                        pulse(task, state="waiting", reason=reason, generation=revision)
                        stop.wait(2)
                        continue
                    # 个人队列逐条区分账号提醒和设备测试，监控队列统一复核所需开关。
                    counts = deliver(stopping=stop.is_set if deliver is deliver_personal_batch else paused)
                    if not once:
                        if counts["failed"] or counts.get("retried"):
                            pulse(task, state="error", reason="delivery_failed", generation=revision)
                        else:
                            pulse(task, generation=revision)
                    if once or any(counts.values()):
                        self._event(
                            "WARNING" if counts["failed"] else "INFO",
                            "bark.batch_finished", "本批 Bark 通知投递已结束。", lane=lane, **counts,
                        )
                except (DatabaseError, TronRedisUnavailable) as error:
                    if once:
                        raise
                    pulse(task, state="error", reason="storage_error")
                    if warnings.permits(lane, type(error).__name__):
                        self._event(
                            "WARNING", "bark.storage_failed", "Bark 通知存储暂不可用，将重试。",
                            lane=lane, error_type=type(error).__name__,
                        )
                if once:
                    return
                stop.wait(2)
        finally:
            if not once and stop.is_set():
                pulse(task, state="stopped")
            if not once:
                connections.close_all()
