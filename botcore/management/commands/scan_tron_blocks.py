import os
import signal
import threading
import time
from argparse import SUPPRESS

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection

from botcore.local_process_lock import local_database_process_lock
from botcore.management.recharge_worker import RechargeWorker
from botcore.modules import disabled_modules
from botcore.runtime_logging import (
    RuntimeLogValue,
    RuntimeWarningLimiter,
    elapsed_ms,
    format_runtime_event,
    runtime_error_fields,
    write_runtime_event,
)
from botcore.services.operation_logs import get_tron_scan_log_enabled
from botcore.network import network_enabled
from botcore.tron.address_cache import refresh_monitored_addresses
from botcore.tron.providers import TronConfigurationError, TronGridProvider, TronRateLimited, configure_tron_provider
from botcore.tron.redis_store import TronRedisUnavailable, get_tron_store
from botcore.tron.scanner import DEFAULT_CONFIRMATIONS, MAX_FETCH_WORKERS, MAX_SCAN_BACKLOG, scan_blocks


LOG_COMPONENT = "botcore.tron"
RETRY_SECONDS = 15
IDLE_POLL_SECONDS = 3
PROGRESS_INTERVAL_SECONDS = 10


class Command(BaseCommand):
    help = "Scan TRON blocks through the latest sampled height and store matching events in Redis."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument(
            "--confirmations", type=int, default=DEFAULT_CONFIRMATIONS,
            help="Scan this many blocks behind the chain head. The default is 0.",
        )
        parser.add_argument("--batch-size", type=int, help="Limit the number of blocks for --once.")
        parser.add_argument(
            "--fetch-workers", type=int, choices=range(1, MAX_FETCH_WORKERS + 1), default=MAX_FETCH_WORKERS,
            help="Limit concurrent block requests and blocks per continuous scan round. Use 1 to fetch sequentially.",
        )
        parser.add_argument("--local-launcher", action="store_true", help=SUPPRESS)

    def _event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        try:
            enabled = get_tron_scan_log_enabled()
        except DatabaseError:
            # 读取日志配置失败时恢复常规输出，避免影响扫块或覆盖原始错误。
            enabled = True
        if enabled:
            write_runtime_event(self.stdout, LOG_COMPONENT, level, event, message, **fields)

    def _recharge_event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        if level == "WARNING":
            write_runtime_event(self.stderr, LOG_COMPONENT, level, event, message, **fields)
        else:
            self._event(level, event, message, **fields)

    def handle(self, *args, **options):
        if not options["local_launcher"]:
            self._run(options)
            return
        if options["once"]:
            raise CommandError("本地启动器只支持常驻扫块。")
        if not network_enabled("tron"):
            write_runtime_event(
                self.stdout, LOG_COMPONENT, "INFO", "tron.scan_disabled",
                "TRON 扫块器未启动，TRON 网络访问未开启。请在运行设置中开启 TRON 只读网络。迁移前兼容环境可设置 ENABLE_TRON_NETWORK=1。",
            )
            return

        stop_event = threading.Event()
        previous_handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[signum] = signal.signal(signum, lambda *_: stop_event.set())

        def report_lock_wait():
            write_runtime_event(
                self.stderr, LOG_COMPONENT, "WARNING", "tron.scan_lock_waiting",
                "同一个数据库已有本地扫块器，正在等待接管。",
            )

        try:
            with local_database_process_lock("tron-scanner", stop_event, report_lock_wait) as acquired:
                if acquired:
                    self._run(options, stop_event=stop_event)
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)

    def _run(self, options: dict, *, stop_event: threading.Event | None = None) -> None:
        once = options["once"]
        confirmations = options["confirmations"]
        workers = options.get("fetch_workers", MAX_FETCH_WORKERS)
        provider = None
        store = None
        reload_config = True
        announced = False
        warnings = RuntimeWarningLimiter()
        next_progress_at = float("-inf")
        recharges = RechargeWorker(self._recharge_event)
        wait = stop_event.wait if stop_event is not None else time.sleep

        def log_progress(last_scanned_block: int, target_height: int) -> None:
            nonlocal next_progress_at
            now = time.monotonic()
            if now < next_progress_at:
                return
            next_progress_at = now + PROGRESS_INTERVAL_SECONDS
            self._event(
                "INFO", "tron.scan_progress", "TRON 扫块进行中。",
                latest=target_height + max(confirmations, 0),
                last_scanned_block=last_scanned_block, confirmed_height=target_height,
            )

        try:
            while stop_event is None or not stop_event.is_set():
                # 常驻命令没有 HTTP 请求边界，重试前也要回收失效连接，保留调用方事务。
                if not once and not connection.in_atomic_block:
                    close_old_connections()
                try:
                    disabled = disabled_modules()
                    if "tron" in disabled:
                        if once:
                            raise CommandError("TRON 地址监控模块已关闭。")
                        if provider is not None:
                            recharges.close()
                            provider = store = None
                            reload_config = True
                        if warnings.permits("module_disabled"):
                            self._event("INFO", "tron.scan_paused", "TRON 地址监控模块已关闭，等待恢复。")
                        wait(IDLE_POLL_SECONDS)
                        continue
                    if reload_config:
                        if provider is None:
                            configured_provider, _ = configure_tron_provider()
                        else:
                            configured_provider, _ = configure_tron_provider(previous=provider)
                        configured_store = get_tron_store()
                except (TronConfigurationError, TronRedisUnavailable, DatabaseError) as error:
                    # 无法确认配置有效时，停止使用上次的节点和存储。
                    recharges.close()
                    provider = store = None
                    reload_config = True
                    message = "无法读取 TRON 配置。" if isinstance(error, DatabaseError) else str(error)
                    if stop_event is None:
                        raise CommandError(format_runtime_event(
                            LOG_COMPONENT, "ERROR", "tron.scan_configuration_failed", message,
                        )) from None
                    if warnings.permits("configuration"):
                        write_runtime_event(
                            self.stderr, LOG_COMPONENT, "WARNING", "tron.scan_configuration_waiting",
                            message, retry_in_s=RETRY_SECONDS,
                        )
                    wait(RETRY_SECONDS)
                    continue
                if reload_config:
                    if not once and (provider is not configured_provider or store is not configured_store):
                        recharges.start(configured_provider, configured_store)
                    provider, store = configured_provider, configured_store
                    reload_config = False
                    if not announced:
                        self._event(
                            "INFO", "tron.scan_started", "TRON 扫块已启动。",
                            confirmations=confirmations,
                        )
                        announced = True

                if not once:
                    refresh_monitored_addresses()
                if stop_event is not None and stop_event.is_set():
                    return
                started = time.monotonic()
                try:
                    result = scan_blocks(
                        provider, confirmations=confirmations,
                        batch_size=options["batch_size"] if once else workers,
                        fetch_workers=workers, stop_on_conflict=not once,
                        should_stop=stop_event.is_set if stop_event is not None else None,
                        collect_recharges="recharge" not in disabled,
                        store=store, on_block_committed=None if once else log_progress,
                    )
                except Exception as error:
                    diagnostic = error.diagnostic if isinstance(error, TronRedisUnavailable) else None
                    detail = diagnostic.value if diagnostic else ""
                    # 其他在途请求可能已触发或延长退避，优先读取最终截止时间。
                    rate_limit = None
                    if isinstance(provider, TronGridProvider):
                        rate_limit = provider.active_rate_limit()
                    if rate_limit is None and isinstance(error, TronRateLimited):
                        rate_limit = error
                    if rate_limit is not None:
                        fields = {
                            "retry_in_s": rate_limit.retry_after, "duration_ms": elapsed_ms(started),
                            **runtime_error_fields(rate_limit),
                        }
                        if once:
                            raise CommandError(format_runtime_event(
                                LOG_COMPONENT, "ERROR", "tron.scan_rate_limited",
                                f"TRON 节点要求稍后重试。{detail}", **fields,
                            )) from None
                        if warnings.permits("scan_rate_limit", rate_limit.code, detail):
                            write_runtime_event(
                                self.stderr, LOG_COMPONENT, "WARNING", "tron.scan_rate_limited",
                                f"TRON 节点要求稍后重试，扫块暂时等待。{detail}", **fields,
                            )
                        wait(rate_limit.retry_after)
                        continue
                    fields = {"duration_ms": elapsed_ms(started), **runtime_error_fields(error)}
                    if once:
                        raise CommandError(format_runtime_event(
                            LOG_COMPONENT, "ERROR", "tron.scan_failed", f"TRON 扫块失败。{detail}", **fields,
                        )) from None
                    if warnings.permits("scan", detail):
                        write_runtime_event(
                            self.stderr, LOG_COMPONENT, "WARNING", "tron.scan_retry_scheduled",
                            f"TRON 扫块失败，将重试。{detail}", retry_in_s=RETRY_SECONDS, **fields,
                        )
                    # 普通扫块失败时，固化核对和过期处理仍可继续。下轮只在配置变更时换线程。
                    reload_config = True
                    wait(RETRY_SECONDS)
                    continue
                skipped = result.pop("skipped", None)
                last_scanned_block = result.get("last_scanned_block")
                if skipped and last_scanned_block is not None:
                    write_runtime_event(
                        self.stderr, LOG_COMPONENT, "WARNING", "tron.scan_backlog_skipped",
                        f"TRON 待扫超过 {MAX_SCAN_BACKLOG} 块，已跳至最新可扫区块。请人工核对跳过区间及此前尚未入账的订单。",
                        latest=result.get("latest"), last_scanned_block=last_scanned_block,
                        first_skipped_block=last_scanned_block - skipped, last_skipped_block=last_scanned_block - 1,
                        skipped=skipped,
                    )
                if result["scanned"] or options["verbosity"] >= 2 or once:
                    self._event(
                        "INFO" if result["scanned"] or once else "DEBUG",
                        "tron.scan_finished", "TRON 扫块完成。", duration_ms=elapsed_ms(started), **result,
                    )
                if once:
                    if "recharge" not in disabled:
                        recharges.tick(provider, store, once=True)
                    return
                # 本轮提交成功后立即读取新的链头，未提交时等待下一轮。
                if result["scanned"]:
                    continue
                wait(IDLE_POLL_SECONDS)
        finally:
            recharges.close()
            if announced:
                self._event("INFO", "tron.scan_stopped", "TRON 扫块已停止。")
