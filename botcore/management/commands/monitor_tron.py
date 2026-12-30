import os
import signal
import threading
import time
from argparse import SUPPRESS
from contextlib import suppress

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection

from botcore import local_process_lock
from botcore.modules import module_enabled
from botcore.network import network_enabled_strict
from botcore.network_health import generation, pulse
from botcore.runtime_logging import (
    RuntimeWarningLimiter,
    elapsed_ms,
    format_runtime_event,
    runtime_error_fields,
    write_runtime_event,
)
from botcore.tron.monitoring import poll_enabled_addresses
from botcore.tron.providers import (
    TronConfigurationError, TronGridProvider, TronMonitoringPaused, configure_tron_provider,
)
from botcore.tron.redis_store import TronRedisUnavailable


LOG_COMPONENT = "botcore.tron"
DATABASE_RETRY_SECONDS = 15
MODULE_RECHECK_SECONDS = 3
MONITOR = "monitor_tron"


def _require_module() -> None:
    if not module_enabled("tron"):
        raise TronMonitoringPaused("TRON 模块已关闭。", MODULE_RECHECK_SECONDS, "module_disabled")


def _interval(seconds: int) -> int:
    try:
        return seconds or max(5, int(os.getenv("TRON_POLL_INTERVAL", "30")))
    except ValueError:
        raise CommandError(format_runtime_event(
            LOG_COMPONENT, "ERROR", "tron.monitor_configuration_failed", "TRON_POLL_INTERVAL 必须为整数。",
        )) from None


class Command(BaseCommand):
    help = "Poll configured TRON addresses using read-only TRONGrid endpoints."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Poll once and exit.")
        parser.add_argument("--local-launcher", action="store_true", help=SUPPRESS)

    def handle(self, *args, once: bool, verbosity: int, local_launcher: bool = False, **options) -> None:
        if local_launcher and once:
            raise CommandError("本地启动器只支持常驻资源监控。")
        try:
            enabled = network_enabled_strict("tron")
        except DatabaseError:
            if once:
                raise CommandError(format_runtime_event(
                    LOG_COMPONENT, "ERROR", "tron.monitor_database_failed",
                    "TRON 资源监控暂时无法读写数据库。",
                )) from None
            enabled = True
        if not enabled and once:
            raise CommandError("TRON 模块已关闭。请在模块管理中检查 TRON 地址监控。")
        if not enabled and local_launcher:
            write_runtime_event(
                self.stdout, LOG_COMPONENT, "INFO", "tron.monitor_disabled",
                "TRON 资源监控未启动，请在模块管理中检查 TRON 地址监控。",
            )
            return

        stop = threading.Event()
        # 托管进程由容器监督。单次检查和不支持文件锁的平台保留原入口。
        if once or os.getenv("BOT_DEPLOY_ROOT") or local_process_lock.fcntl is None:
            self._run(once, verbosity, stop)
            return

        def report_lock_wait():
            write_runtime_event(
                self.stderr, LOG_COMPONENT, "WARNING", "tron.monitor_lock_waiting",
                "同一个数据库已有资源监控进程，正在等待接管。",
            )

        previous_handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        try:
            # 手动常驻监控和本地启动器共用一把锁，扫块器独立运行。
            with local_process_lock.local_database_process_lock("tron-monitor", stop, report_lock_wait) as acquired:
                if acquired:
                    self._run(once, verbosity, stop)
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)

    def _run(self, once: bool, verbosity: int, stop: threading.Event) -> None:
        warnings = RuntimeWarningLimiter()
        provider = None
        revision = None
        try:
            while not stop.is_set():
                try:
                    if not once and not connection.in_atomic_block:
                        close_old_connections()
                    revision = generation(MONITOR) if not once else None
                    _require_module()
                    try:
                        configured, settings = configure_tron_provider(
                            require_monitoring=True, previous=provider, strict_network=True,
                        )
                    except TronConfigurationError as exc:
                        if once or isinstance(exc, TronMonitoringPaused):
                            raise
                        try:
                            enabled = network_enabled_strict("tron")
                        except DatabaseError as db_error:
                            raise TronMonitoringPaused(
                                "TRON 模块状态暂时无法读取。", DATABASE_RETRY_SECONDS, "database_error",
                            ) from db_error
                        if enabled:
                            # 检查后可能已停用模块再重开，旧配置错误不能让新一轮退出。
                            if generation(MONITOR) != revision:
                                continue
                            raise
                        raise TronMonitoringPaused(str(exc), MODULE_RECHECK_SECONDS, "module_disabled") from exc
                    interval = _interval(settings.tron_poll_interval)
                    if provider is None:
                        write_runtime_event(
                            self.stdout, LOG_COMPONENT, "INFO", "tron.monitor_started",
                            "TRON 地址监控已启动。", interval_s=interval,
                        )
                    provider = configured
                    problem = self._poll(
                        provider, interval, warnings, once=once, verbosity=verbosity, stop=stop, revision=revision,
                    )
                    if once:
                        return
                    state, reason = ("error", problem) if problem else ("running", "")
                except TronMonitoringPaused as exc:
                    if once:
                        raise
                    interval = _interval(exc.interval)
                    state, reason = "waiting", exc.reason
                    if warnings.permits("monitor_configuration", str(exc)):
                        write_runtime_event(
                            self.stderr, LOG_COMPONENT, "WARNING", "tron.monitor_configuration_waiting",
                            "TRON 地址监控已暂停，请核对模块开关、运行设置和密钥。", retry_in_s=interval,
                        )
                except DatabaseError:
                    message = "TRON 资源监控暂时无法读写数据库。"
                    if once:
                        raise CommandError(format_runtime_event(
                            LOG_COMPONENT, "ERROR", "tron.monitor_database_failed", message,
                        )) from None
                    if not connection.in_atomic_block:
                        with suppress(DatabaseError):
                            connection.close()
                    interval = DATABASE_RETRY_SECONDS
                    state, reason = "error", "database_error"
                    if warnings.permits("monitor_database"):
                        write_runtime_event(
                            self.stderr, LOG_COMPONENT, "WARNING", "tron.monitor_database_failed",
                            message, retry_in_s=interval,
                        )
                # 采样间隔可长达数小时。等待期间保留上一轮结果，配置变化立即重载。
                record_result = state in {"running", "error"}
                while not stop.is_set() and interval > 0:
                    pulse(
                        MONITOR, state=state, reason=reason, generation=revision,
                        record_result=record_result,
                    )
                    record_result = False
                    step = min(interval, 5)
                    stop.wait(step)
                    interval -= step
                    if interval and not stop.is_set():
                        try:
                            if generation(MONITOR) != revision:
                                break
                        except DatabaseError:
                            break
        except KeyboardInterrupt:
            return
        except TronConfigurationError as exc:
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "tron.monitor_configuration_failed", str(exc),
            )) from None
        finally:
            if provider is not None:
                if not once:
                    pulse(MONITOR, state="stopped", generation=revision)
                write_runtime_event(self.stdout, LOG_COMPONENT, "INFO", "tron.monitor_stopped", "TRON 地址监控已停止。")

    def _poll(
        self, provider: TronGridProvider, interval: int, warnings: RuntimeWarningLimiter, *,
        once: bool, verbosity: int, stop: threading.Event, revision: str | None,
    ) -> str:
        def should_stop() -> bool:
            if stop.is_set():
                return True
            # 允许在途快照完成，下一条地址开始前重新检查，避免整批跑完才暂停。
            _require_module()
            return revision is not None and generation(MONITOR) != revision

        started = time.monotonic()
        try:
            result = poll_enabled_addresses(provider, should_stop=should_stop)
        except (DatabaseError, TronMonitoringPaused):
            raise
        except TronRedisUnavailable as exc:
            message = exc.diagnostic.value if exc.diagnostic else "TRON Redis 持久存储暂时不可用。"
            if once:
                raise CommandError(format_runtime_event(
                    LOG_COMPONENT, "ERROR", "tron.monitor_redis_failed", message, duration_ms=elapsed_ms(started),
                )) from None
            if warnings.permits("monitor_redis", message):
                write_runtime_event(
                    self.stderr, LOG_COMPONENT, "WARNING", "tron.monitor_redis_failed", message,
                    retry_in_s=interval, duration_ms=elapsed_ms(started),
                )
            return "redis_unavailable"
        except Exception as exc:
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "tron.monitor_failed", "TRON 地址监控失败。",
                duration_ms=elapsed_ms(started), **runtime_error_fields(exc),
            )) from None
        duration_ms = elapsed_ms(started)
        if result["updated"] or verbosity >= 2 or once:
            write_runtime_event(
                self.stdout, LOG_COMPONENT, "INFO" if result["updated"] or once else "DEBUG",
                "tron.monitor_finished", "TRON 地址检查完成。", duration_ms=duration_ms, **result,
            )
        if result["errors"]:
            if once:
                write_runtime_event(
                    self.stderr, LOG_COMPONENT, "ERROR", "tron.monitor_incomplete", "部分 TRON 地址检查失败。",
                    errors=result["errors"], duration_ms=duration_ms,
                )
            elif warnings.permits("monitor_address_check"):
                write_runtime_event(
                    self.stderr, LOG_COMPONENT, "WARNING", "tron.monitor_retry_scheduled",
                    "部分 TRON 地址检查失败，将在下轮检查时重试。",
                    errors=result["errors"], retry_in_s=interval, duration_ms=duration_ms,
                )
        if provider.active_rate_limit():
            return "rate_limited"
        return "upstream_error" if result["errors"] else ""
