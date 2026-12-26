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

from botcore import local_process_lock, network_health
from botcore.bot.broadcast_delivery import deliver_broadcast_batch
from botcore.bot.price_888_delivery import deliver_price_888_batch
from botcore.bot.private_lanes import LANES, SUBSCRIPTION_LANES, active_lanes
from botcore.bot.private_support_delivery import (
    PrivateSupportDelivery,
    cleanup_expired_reply_links,
    cleanup_expired_support_tasks,
)
from botcore.bot.recharge_delivery import deliver_recharge_batch
from botcore.bot.reminder_input import purge_reminder_drafts
from botcore.modules import module_enabled, module_revision, module_states
from botcore.network import network_enabled, network_enabled_strict
from botcore.runtime_logging import (
    RuntimeLogValue,
    RuntimeWarningLimiter,
    elapsed_ms,
    format_runtime_event,
    write_runtime_event,
)
from botcore.subscriptions import external, group_notices, holds, reminder_delivery

LOG_COMPONENT = "botcore.telegram"
WORKER = "process_private_messages"
POLL_INTERVAL = 2
REMINDER_INTERVAL = 1
CLEANUP_INTERVAL = 60


def _current_lanes() -> tuple[str, ...]:
    return active_lanes(frozenset(row["key"] for row in module_states() if not row["effective"]))


def _cleanup() -> dict[str, int]:
    return {"expired_links": cleanup_expired_reply_links(), "expired_tasks": cleanup_expired_support_tasks()}


def _require_network() -> None:
    try:
        if not network_enabled_strict("telegram"):
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "support.network_disabled",
                "Telegram 网络访问未启用。请在运行设置中开启 Telegram Bot API。",
            ))
    except DatabaseError:
        raise CommandError("暂时无法读取网络许可，请检查数据库连接并重试。") from None


def _delivery(lane: str) -> Callable[..., dict[str, int]]:
    if lane == "reminder":
        return reminder_delivery.deliver_reminder_batch
    if lane == "subscription_external":
        return external.process_external_batch
    if lane == "subscription_group":
        return group_notices.deliver_group_batch
    if lane == "broadcast":
        return deliver_broadcast_batch
    if lane == "price_888":
        return deliver_price_888_batch
    if lane == "recharge":
        return deliver_recharge_batch
    return partial(PrivateSupportDelivery().deliver_batch, lookup_lane=lane == "lookup")


class Command(BaseCommand):
    help = "处理 Telegram 私聊、群发、查询、商城到账、价格提醒及订阅提醒、核验与管理群通知（默认禁用网络）。"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.output_lock = threading.Lock()
        self.heartbeat_lock = threading.Lock()

    def _pulse(self, stop: threading.Event, *, worker: str = WORKER, **kwargs) -> bool:
        """串行写入 worker 心跳，停机后拒绝新的运行态写入。"""
        with self.heartbeat_lock:
            if stop.is_set() and kwargs.get("state", "running") not in {"stopped", "error"}:
                return False
            network_health.pulse(worker, **kwargs)
            return True

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--once", action="store_true", help="Process a bounded batch from each queue and exit.")

    def _event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        output = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        with self.output_lock:
            write_runtime_event(output, LOG_COMPONENT, level, event, message, **fields)

    def handle(self, *args, once: bool, verbosity: int, **options) -> None:
        _require_network()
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
                if not acquired or stop.is_set():
                    return
                if local_worker:
                    _require_network()
                lanes = _current_lanes()
                if not lanes:
                    self._event(
                        "WARNING", "support.worker_paused",
                        "私聊队列已暂停，请在模块管理检查机器人轮询与投递及对应业务模块。",
                    )
                    return
                self._event("INFO", "support.worker_started", "Telegram 私聊任务进程已启动。")
                if once:
                    self._once(lanes, stop)
                else:
                    self._supervise(stop, verbosity >= 2, initial=lanes)
        except CommandError:
            raise
        except DatabaseError:
            raise CommandError("暂时无法读取私聊队列或开关，请检查数据库连接并重试。") from None
        except Exception as error:
            raise CommandError(format_runtime_event(
                LOG_COMPONENT, "ERROR", "support.worker_failed",
                "Telegram 私聊任务处理异常。", error_type=type(error).__name__,
            )) from None
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            self._event("INFO", "support.worker_stopped", "Telegram 私聊任务进程已停止。")

    def _once(self, lanes: tuple[str, ...], stop: threading.Event) -> None:
        # 单次执行沿用调用方的数据库连接。提醒先于可能耗时的其他批次，不沿用上次执行的时间窗。
        failed = []
        for lane in sorted(lanes, key=lambda key: key != "reminder"):
            if stop.is_set():
                break
            if lane == "reminder":
                reminder_delivery.reset_reminder_scheduler()
            try:
                self._tick(None, lane, stop, show_empty=True, once=True, cleanup=lane == "relay")
            except Exception as error:
                if lane not in SUBSCRIPTION_LANES:
                    raise
                failed.append(SUBSCRIPTION_LANES[lane])
                self._event("ERROR", "subscription.batch_failed", "订阅任务处理失败。",
                            lane=lane, error_type=type(error).__name__)
            finally:
                if lane == "reminder":
                    reminder_delivery.reset_reminder_scheduler()
        if not stop.is_set():
            purge_reminder_drafts()
        if failed:
            raise CommandError("订阅任务处理失败：" + "、".join(failed))

    def _supervise(self, stop: threading.Event, show_empty: bool, *, initial: tuple[str, ...] | None = None) -> None:
        errors: SimpleQueue[str] = SimpleQueue()
        workers: dict[str, threading.Thread] = {}
        warnings = RuntimeWarningLimiter()
        next_cleanup_at = 0.0
        next_subscription_cleanup = 0.0
        lanes: tuple[str, ...] | None = _current_lanes() if initial is None else initial
        try:
            while not stop.is_set():
                try:
                    if lanes is None:
                        close_old_connections()
                        lanes = _current_lanes() if network_enabled_strict("telegram") else ()
                    if not lanes:
                        self._event(
                            "WARNING", "support.worker_paused",
                            "私聊任务已暂停，请在运行设置和模块管理核对 Telegram 许可及队列开关。",
                        )
                        break
                    # 停用时工作线程自行结束当前批次。重开须先回收旧线程，不能并发接管。
                    for lane, worker in list(workers.items()):
                        if not worker.is_alive():
                            worker.join()
                            del workers[lane]
                    for lane in lanes:
                        if lane in workers or stop.is_set():
                            continue
                        worker = threading.Thread(
                            target=self._run_lane, args=(lane, stop, show_empty, errors),
                            name=f"private-support-{lane}",
                        )
                        worker.start()
                        workers[lane] = worker
                    # 客服线程退出后由主循环接管到期清理，不再为停用的业务保留线程和连接。
                    if "relay" not in workers and not stop.is_set() and monotonic() >= next_cleanup_at:
                        _cleanup()
                        next_cleanup_at = monotonic() + CLEANUP_INTERVAL
                    # 订阅暂停或外部适配器迟滞时，草稿保留期与冻结期限仍按原时间推进。
                    if not stop.is_set() and monotonic() >= next_subscription_cleanup:
                        next_subscription_cleanup = monotonic() + CLEANUP_INTERVAL
                        for cleanup in (purge_reminder_drafts, holds.expire_due):
                            try:
                                cleanup()
                            except Exception as error:
                                self._event("WARNING", "subscription.cleanup_failed", "订阅到期清理暂时失败。",
                                            error_type=type(error).__name__, retry_in_s=CLEANUP_INTERVAL)
                except DatabaseError as error:
                    if warnings.permits("supervisor", type(error).__name__):
                        self._event(
                            "WARNING", "support.database_retry", "私聊队列配置或清理暂不可用，将重试。",
                            error_type=type(error).__name__, retry_in_s=POLL_INTERVAL,
                        )
                lanes = None
                stop.wait(POLL_INTERVAL)
        finally:
            with self.heartbeat_lock:
                stop.set()
                # 停止接单后可能仍需等待其它队列中的在途请求结束。
                network_health.pulse(WORKER, state="stopped")
            for worker in workers.values():
                worker.join()
            # 最后一个在途批次可能在上一次 stopped 心跳之后完成，退出前再次
            # 写入最终状态，避免已结束的投递进程短暂保留 running 心跳。
            with self.heartbeat_lock:
                network_health.pulse(WORKER, state="stopped")
        try:
            failure = errors.get_nowait()
        except Empty:
            return
        network_health.pulse(WORKER, state="error", reason="worker_error")
        raise CommandError(format_runtime_event(
            LOG_COMPONENT, "ERROR", "support.worker_failed", "Telegram 私聊任务工作循环异常。",
            error_type=failure,
        ))

    def _run_lane(
        self, lane: str, stop: threading.Event, show_empty: bool, errors: SimpleQueue[str],
    ) -> None:
        warnings = RuntimeWarningLimiter()
        try:
            if lane == "reminder":
                reminder_delivery.reset_reminder_scheduler()
            next_cleanup_at = 0.0
            while not stop.is_set():
                started = monotonic()
                cleanup = lane == "relay" and monotonic() >= next_cleanup_at
                try:
                    if not self._tick(None, lane, stop, show_empty=show_empty, cleanup=cleanup):
                        return
                    if cleanup:
                        next_cleanup_at = monotonic() + CLEANUP_INTERVAL
                except Exception as error:
                    if lane in SUBSCRIPTION_LANES:
                        if lane == "reminder":
                            reminder_delivery.reset_reminder_scheduler()
                        reason = "database_error" if isinstance(error, DatabaseError) else "worker_error"
                        self._pulse(stop, worker=lane, state="error", reason=reason)
                        if warnings.permits(lane, type(error).__name__):
                            self._event("WARNING", "subscription.batch_retry", "订阅任务异常，稍后独立重试。",
                                        lane=lane, error_type=type(error).__name__, retry_in_s=POLL_INTERVAL)
                        stop.wait(POLL_INTERVAL)
                        continue
                    if not isinstance(error, DatabaseError):
                        raise
                    if lane == "broadcast":
                        self._pulse(stop, state="error", reason="database_error")
                    error_type = type(error).__name__
                    if warnings.permits(lane, error_type):
                        self._event(
                            "WARNING", "support.database_retry", "Telegram 私聊任务数据库暂不可用，将重试。",
                            lane=lane, error_type=error_type, retry_in_s=POLL_INTERVAL,
                        )
                # 按开始时刻间隔一秒；批次过慢时只处理当前时刻，不连续追跑缺失轮次。
                stop.wait(max(0, REMINDER_INTERVAL - (monotonic() - started)) if lane == "reminder" else POLL_INTERVAL)
        except Exception as error:
            errors.put(type(error).__name__)
            stop.set()
        finally:
            if lane == "reminder":
                reminder_delivery.reset_reminder_scheduler()
            if lane in SUBSCRIPTION_LANES:
                self._pulse(stop, worker=lane, state="stopped")
            connections.close_all()

    def _tick(
        self, delivery: Callable[..., dict[str, int]] | None, lane: str, stop: threading.Event,
        *, show_empty: bool, once: bool = False, cleanup: bool = False,
    ) -> bool:
        """返回当前队列是否仍启用，停用时由工作线程释放自己的连接。"""
        started = monotonic()
        # 单次命令可能由已有事务的调用方执行，不能关闭正在使用的 MySQL 连接。
        if not connection.in_atomic_block:
            close_old_connections()

        # 先固定版本再选择心跳来源。群发停用时由第一条活跃队列报告进度，
        # 即使群发随后重开，其他队列的旧版本也不能放行新的发送。
        revision = None if once else network_health.generation(WORKER)
        if revision is not None and lane != "broadcast":
            lanes = _current_lanes()
            if "broadcast" in lanes or lanes[:1] != (lane,):
                revision = None
        beats = {WORKER: revision} if revision is not None else {}
        if not once and lane in SUBSCRIPTION_LANES:
            beats[lane] = network_health.generation(lane)
        network_version = network_health.request_generation("telegram")
        module_version = module_revision("telegram", *LANES[lane])
        last_progress = started
        pause_reason = ""

        def stopping() -> bool:
            nonlocal last_progress, pause_reason
            if stop.is_set():
                return True
            current_network = network_health.request_generation("telegram")
            if current_network is None:
                pause_reason = "network_disabled"
                return True
            current_modules = module_revision("telegram", *LANES[lane])
            if current_modules is None:
                pause_reason = "module_disabled"
                return True
            if current_network != network_version or current_modules != module_version:
                pause_reason = "starting"
                return True
            # 多个接收方顺序投递可能超过心跳有效期。仅在实际任务取得进展时续报。
            if beats and monotonic() - last_progress >= 20:
                for worker, version in beats.items():
                    self._pulse(stop, worker=worker, generation=version)
                last_progress = monotonic()
            return False

        if not network_enabled("telegram") or network_version is None:
            pause_reason = "network_disabled"
        elif module_version is None:
            pause_reason = "module_disabled"
        delivery_started = not pause_reason and not stop.is_set()
        counts = (delivery or _delivery(lane))(stopping=stopping) if delivery_started else {}
        if beats and not stop.is_set():
            # 许可在批次内恢复时，仍需下一轮真实执行后才能报告就绪。
            waiting = ""
            if not network_enabled("telegram"):
                waiting = "network_disabled"
            elif not module_enabled("telegram", *LANES[lane]):
                waiting = "module_disabled"
            elif not delivery_started or pause_reason:
                waiting = "starting"
            for worker, version in beats.items():
                if waiting:
                    self._pulse(stop, worker=worker, state="waiting", reason=waiting, generation=version)
                else:
                    self._pulse(stop, worker=worker, generation=version)
        # 关闭客服或机器人只暂停投递，回复映射及终态任务仍沿用原保留期限。
        if cleanup and not stop.is_set():
            counts.update(_cleanup())
        if pause_reason and (once or delivery_started):
            if once and delivery_started and any(counts.values()):
                self._event(
                    "INFO", "support.batch_progress", "本批 Telegram 私聊任务暂停前的实际进度。",
                    lane=lane, duration_ms=elapsed_ms(started), **counts,
                )
            self._event(
                "WARNING", "support.batch_paused",
                "配置已更新，当前队列已暂停。请核对运行设置和模块管理后重试。"
                if pause_reason == "starting" else
                "当前队列已暂停。请在运行设置检查 Telegram Bot API 许可。"
                if pause_reason == "network_disabled" else
                "当前队列已暂停。请在模块管理检查机器人轮询与投递及该队列的业务模块。",
                lane=lane, duration_ms=elapsed_ms(started), **counts,
            )
            return False
        if not counts:
            return not pause_reason
        has_results = any(counts.values())
        if show_empty or has_results:
            self._event(
                "INFO" if once or has_results else "DEBUG",
                "support.batch_finished",
                "本批 Telegram 私聊任务已处理。" if delivery_started else "仅完成过期私聊记录清理。",
                lane=lane, duration_ms=elapsed_ms(started), **counts,
            )
        return not pause_reason
