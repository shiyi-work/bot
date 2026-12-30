"""Read account snapshots and persist monitoring results and resource changes."""

import logging
import urllib.error
from collections.abc import Callable
from datetime import datetime

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import F
from django.utils import timezone

from botcore.models import TronAddress, TronAlert
from botcore.tron.notification_events import build_resource_notifications, notification_subscriptions, queue_notifications
from botcore.tron.persistence import reserve_sqlite_write
from botcore.tron.providers import TronProvider, TronRateLimited, TronSnapshot
from botcore.tron.redis_store import TronRedisStore, get_tron_store
from botcore.tron.subscriptions import eligible_addresses


logger = logging.getLogger(__name__)


class TronAddressChanged(Exception):
    """用于生成快照的地址在快照保存前发生了变化。"""


class TronSnapshotFetchError(Exception):
    """快照读取失败。共享限流只影响本轮调度，不向调用方返回节点详情。"""

    def __init__(self, message: str = "TRON address check failed.", *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


def _current_address(monitored: TronAddress, *, require_enabled: bool) -> TronAddress:
    selected = TronAddress.objects.filter(
        pk=monitored.pk, address=monitored.address, monitoring_generation=monitored.monitoring_generation,
    )
    if require_enabled:
        selected = eligible_addresses(selected)
    reserve_sqlite_write(selected, "last_checked_at")
    try:
        return selected.select_for_update().get()
    except TronAddress.DoesNotExist:
        raise TronAddressChanged("TRON address changed during the check.") from None


def _record_snapshot_error(
    monitored: TronAddress, checked_at: datetime, exc: Exception, *, require_enabled: bool
) -> None:
    with transaction.atomic():
        current = _current_address(monitored, require_enabled=require_enabled)
        if current.last_checked_at and current.last_checked_at > checked_at:
            return
        current.status = TronAddress.Status.ERROR
        reason = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
        current.last_error = f"TRON provider error ({reason})."
        current.last_checked_at = checked_at
        current.save(update_fields=["status", "last_error", "last_checked_at", "updated_at"])


def _snapshot_store(provider: TronProvider) -> TronRedisStore | None:
    # 余额专用的提供者可独立运行。包含资源的快照必须先确认持久存储就绪。
    if settings.TRON_REDIS_URL or getattr(provider, "includes_resources", False):
        return get_tron_store()
    return None


def check_address(
    monitored: TronAddress, provider: TronProvider, *, require_enabled: bool = False,
    store: TronRedisStore | None = None,
) -> TronAddress:
    """查询地址一次，并通过共用的快照写入逻辑记录结果。"""
    if store is None:
        store = _snapshot_store(provider)
    checked_at = timezone.now()
    try:
        snapshot = provider.get_snapshot(monitored.address)
    except DatabaseError:
        # 业务模块的请求前复核必须保留数据库错误，让常驻命令进入数据库退避，
        # 而不是把临时故障伪装成某一个地址的上游错误。
        raise
    except Exception as exc:
        rate_limited = isinstance(exc, TronRateLimited)
        # 批量轮询被共享限流中断时不改地址状态和排队次序。手动检查仍记录节点错误。
        if not (require_enabled and rate_limited):
            _record_snapshot_error(monitored, checked_at, exc, require_enabled=require_enabled)
        raise TronSnapshotFetchError(rate_limited=rate_limited) from None
    return apply_snapshot(monitored, snapshot, checked_at=checked_at, require_enabled=require_enabled, store=store)


def poll_enabled_addresses(
    provider: TronProvider, *, should_stop: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """先检查从未尝试过的地址，再按上次检查时间从早到晚轮询。"""
    # 普通错误也算一次检查，否则反复失败的地址可能耗尽每轮配额。
    # 先完成数据库读取，再调用数据提供方或获取写锁。
    monitored_addresses = list(
        eligible_addresses()
        .order_by(F("last_checked_at").asc(nulls_first=True), "pk")
        .only("address", "monitoring_generation")
    )
    result = {"checked": 0, "updated": 0, "errors": 0}
    # 持久存储故障影响整批，直接交给命令处理，避免继续消耗节点配额。
    store = _snapshot_store(provider) if monitored_addresses else None
    active_rate_limit = getattr(provider, "active_rate_limit", None)
    for monitored in monitored_addresses:
        if should_stop is not None and should_stop():
            break
        # 复用客户端时上一轮的冷却期可能尚未结束，未请求的地址保持原状态。
        if callable(active_rate_limit) and isinstance(active_rate_limit(), TronRateLimited):
            break
        result["checked"] += 1
        try:
            check_address(monitored, provider, require_enabled=True, store=store)
        except TronAddressChanged:
            continue
        except TronSnapshotFetchError as exc:
            result["errors"] += 1
            if exc.rate_limited:
                break
        else:
            result["updated"] += 1
    return result


def _record_resources(
    store: TronRedisStore, current: TronAddress, snapshot: TronSnapshot, sampled_at: datetime,
) -> bool:
    """先原子保存资源采样、变化及通知，保证 SQL 保存失败时也能安全重试。"""
    resources = snapshot.resource_state
    subscriptions = []
    if current.enabled:
        subscriptions = list(notification_subscriptions().filter(
            address=current, resource_started_at__isnull=False,
        ).only("resource_started_at", "energy_threshold", "bandwidth_threshold"))

    def record(redis_transaction) -> tuple[bool, int]:
        baseline = redis_transaction.get("resource_baselines", current.pk)
        if (
            baseline
            and baseline["address_value"] == current.address
            and baseline.get("generation", 0) == current.monitoring_generation
        ):
            previous = baseline["value"]
            previous_at = datetime.fromisoformat(baseline["sampled_at"])
            if previous_at >= sampled_at:
                return previous_at == sampled_at and previous == resources, 0
        else:
            previous = current.resource_snapshot
            previous_at = current.resource_sampled_at
            if previous_at and previous_at > sampled_at:
                return False, 0

        redis_transaction.put("resource_baselines", current.pk, {
            "address_value": current.address,
            "generation": current.monitoring_generation,
            "value": resources,
            "sampled_at": sampled_at.isoformat(),
        })
        if not previous or previous == resources:
            return True, 0

        identifier = redis_transaction.next_id("alerts")
        alert = TronAlert(
            id=identifier, address=current, alert_type=TronAlert.Type.RESOURCE_CHANGED,
            previous_value=previous, current_value=resources,
        )
        record_data = {
            "id": identifier,
            "address": current.pk,
            "address_value": current.address,
            "address_label": current.label,
            "alert_type": alert.alert_type,
            "block_number": None,
            "block_timestamp": None,
            "tx_id": "",
            "event_index": 0,
            "previous_value": previous,
            "current_value": resources,
            "previous_sampled_at": previous_at.isoformat() if previous_at else None,
            "sampled_at": sampled_at.isoformat(),
            "created_at": timezone.now().isoformat(),
        }
        if snapshot.sample_transaction is not None:
            record_data["sample_transaction"] = snapshot.sample_transaction
        redis_transaction.put("alerts", identifier, record_data)
        if not current.enabled:
            return True, 0
        notices = build_resource_notifications(
            alert, subscriptions, previous_sampled_at=previous_at, sampled_at=sampled_at,
        )
        return True, queue_notifications(redis_transaction, notices)

    accepted, count = store.atomic(record)
    if count:
        logger.info("tron.resource_notifications_enqueued notifications=%d 已将资源变动通知写入待发队列。", count)
    return accepted


def apply_snapshot(
    monitored: TronAddress,
    snapshot: TronSnapshot,
    *,
    checked_at: datetime | None = None,
    require_enabled: bool = False,
    store: TronRedisStore | None = None,
) -> TronAddress:
    """依据地址记录的当前状态，保存快照及其资源变动。"""
    checked_at = checked_at or timezone.now()
    with transaction.atomic():
        current = _current_address(monitored, require_enabled=require_enabled)
        if current.last_checked_at and current.last_checked_at > checked_at:
            return current
        fields = [
            "balance_sun", "usdt_balance_sun", "last_transaction_id", "status",
            "last_error", "last_checked_at", "updated_at",
        ]
        if snapshot.resource_state:
            resource_store = store if store is not None else get_tron_store()
            if not _record_resources(resource_store, current, snapshot, checked_at):
                return current
            current.resource_snapshot = snapshot.resource_state
            current.resource_sampled_at = checked_at
            fields.extend(["resource_snapshot", "resource_sampled_at"])
        if not current.permission_snapshot and snapshot.permission_state:
            current.permission_snapshot = snapshot.permission_state
            fields.append("permission_snapshot")
        current.balance_sun = snapshot.balance_sun
        current.usdt_balance_sun = snapshot.usdt_balance_sun
        current.last_transaction_id = snapshot.latest_transaction_id
        current.status = TronAddress.Status.OK
        current.last_error = ""
        current.last_checked_at = checked_at
        current.save(update_fields=fields)
    return current
