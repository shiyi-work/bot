"""把已获授权的私聊提醒从数据库队列投递到指定渠道。"""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from botcore.crypto import decrypt_text
from botcore.modules import disabled_modules
from botcore.private_notices import providers
from botcore.private_notices.models import NoticeChannel, NoticePreference, PrivateDelivery


LEASE_TIME = timedelta(seconds=90)
LIFETIME = timedelta(hours=1)
RETENTION = timedelta(days=7)
RETRY_DELAYS = (30, 120, 300)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1


def _available(now: datetime) -> QuerySet[PrivateDelivery]:
    return PrivateDelivery.objects.filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now), status="pending",
    )


def _finish(tasks: QuerySet[PrivateDelivery], status: str, code: str = "") -> int:
    return tasks.update(
        status=status, error_code=code, finished_at=timezone.now(), body="", lease_id=None, lease_until=None,
    )


def prune_deliveries() -> dict[str, int]:
    """允许禁网时单独清理。正在发送的通知等租约结束后再处理。"""
    now = timezone.now()
    expired = _available(now).filter(created_at__lte=now - LIFETIME)
    cancelled = _finish(expired, "cancelled", "expired")
    deleted, _ = PrivateDelivery.objects.filter(
        status__in=("sent", "failed", "cancelled"), finished_at__lte=now - RETENTION,
    ).delete()
    return {"cancelled": cancelled, "expired_tasks": deleted}


def _reserve(owned: QuerySet[PrivateDelivery], task: PrivateDelivery) -> bool:
    # 把授权复核、续租和预扣次数放进同一条 UPDATE。使用 EXISTS 避免 MySQL 拆成先查再改。
    routes = NoticeChannel.objects.filter(
        pk=OuterRef("route_id"), revision=OuterRef("revision"),
        connection__active=True, connection__owner_id__gt=0, connection__bot__enabled=True,
        connection__telegram_bot_id__gt=0, connection__telegram_bot_id=F("connection__bot__telegram_id"),
    )
    if not task.is_test:
        muted = NoticePreference.objects.filter(
            bot_id=OuterRef("connection__bot_id"), telegram_bot_id=OuterRef("connection__telegram_bot_id"),
            owner_id=OuterRef("connection__owner_id"), rules__private="off",
        )
        routes = routes.filter(~Exists(muted), enabled=True, enabled_at__lte=OuterRef("created_at"))
    now = timezone.now()
    return bool(owned.filter(
        Exists(routes), revision=task.route.revision, lease_until__gt=now, created_at__gt=now - LIFETIME,
        attempts=task.attempts,
    ).update(attempts=F("attempts") + 1, lease_until=now + LEASE_TIME))


def _deliver(pk: int) -> str | None:
    now = timezone.now()
    lease = uuid4()
    if not _available(now).filter(pk=pk, next_attempt_at__lte=now).update(
        lease_id=lease, lease_until=now + LEASE_TIME,
    ):
        return None

    owned = PrivateDelivery.objects.filter(pk=pk, lease_id=lease, status="pending")
    task = owned.select_related("route").first()
    if task is None:
        return None
    if task.created_at <= now - LIFETIME:
        return "cancelled" if _finish(owned, "cancelled", "expired") else None
    if task.attempts >= MAX_ATTEMPTS:
        return "failed" if _finish(owned, "failed", "attempts_exhausted") else None
    if not providers.network_enabled(task.route.channel):
        owned.update(lease_id=None, lease_until=None)
        return None

    target = decrypt_text(task.route.target)
    body = decrypt_text(task.body)
    if not target or not body:
        return "failed" if _finish(owned, "failed", "invalid_payload") else None
    if not _reserve(owned, task):
        return "cancelled" if _finish(owned, "cancelled", "authorization_changed") else None

    # 外部调用不占用数据库事务。结果未知时重试沿用同一个事件编号，旧租约不可覆盖新结果。
    try:
        providers.send_notice(
            channel=task.route.channel, target=target, event_id=str(task.event_id),
            title="私聊通知测试" if task.is_test else "Telegram 私聊提醒", body=body,
        )
    except providers.DeliveryError as error:
        if error.code == "disabled":
            # 适配器在发出请求前拒绝。即使此时已重新启用，也按本次未发送处理。
            owned.filter(attempts=task.attempts + 1).update(
                attempts=F("attempts") - 1, lease_id=None, lease_until=None,
            )
            return None
        if error.retryable and task.attempts < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[task.attempts]
            updated = owned.update(
                next_attempt_at=timezone.now() + timedelta(seconds=delay),
                error_code=error.code, lease_id=None, lease_until=None,
            )
            return "retried" if updated else None
        return "failed" if _finish(owned, "failed", error.code) else None
    return "sent" if _finish(owned, "sent") else None


def deliver_due(*, limit: int = 20, stopping: Callable[[], bool] = lambda: False) -> dict[str, int]:
    """按到期时间逐条领取，停机时不再领取下一条。"""
    results = dict.fromkeys(("sent", "retried", "failed", "cancelled"), 0)
    if not providers.network_enabled():
        return results
    disabled = disabled_modules()
    if "private_notices" in disabled:
        return results
    now = timezone.now()
    due = _available(now).filter(next_attempt_at__lte=now).order_by("next_attempt_at", "pk")
    # 当前更新可能沿用更早的模块快照。切分批次前复查 Bark，避免暂停任务占用其他渠道的名额。
    if "bark" in disabled or not providers.bark_worker_enabled():
        due = due.exclude(route__channel=NoticeChannel.Channel.BARK)
    for pk, channel in list(due.values_list("pk", "route__channel")[:limit]):
        if stopping() or not providers.network_enabled():
            break
        disabled = disabled_modules()
        if "private_notices" in disabled:
            break
        if channel == NoticeChannel.Channel.BARK and "bark" in disabled:
            continue
        outcome = _deliver(pk)
        if outcome:
            results[outcome] += 1
    return results
