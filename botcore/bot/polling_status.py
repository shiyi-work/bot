"""单机轮询观测。只保存本地编号、非敏感配置版本、固定状态码和时间。"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from django.db import Error as DjangoDatabaseError, connection, transaction
from django.utils import timezone

from botcore.models import NetworkHeartbeat, TelegramBot
from botcore.network import network_enabled_strict
from botcore.network_health import BOT_POLL_PREFIX, TTL, WRITE_INTERVAL, generation


@dataclass(frozen=True)
class PollingStatus:
    state: str
    reason: str | None = None
    checked_at: datetime | None = None


# 拒绝将异常文本、外部响应或未识别的数据库值透传到管理端。
_STATES = {
    "waiting": {"awaiting_heartbeat", "starting", "identity_conflict", "credential_unavailable", "stopping"},
    "running": {""},
    "error": {"poll_failed", "identity_failed", "credential_rejected", "update_failed"},
    "stopped": {"worker_stopped"},
}
_UNKNOWN = PollingStatus("unknown", "status_unavailable")


def polling_key(bot_id: int) -> str:
    return f"{BOT_POLL_PREFIX}{bot_id}"


def _revision(bot: TelegramBot, worker_revision: str) -> str:
    # 时间戳绑定的是本地配置版本。不能将令牌或令牌摘要写入心跳。
    revision = f"{worker_revision}:{bot.pk}:{bot.polling_generation}:{bot.updated_at.isoformat()}"
    return sha256(revision.encode()).hexdigest()


def report_polling(observations: Iterable[tuple[TelegramBot, str, str]], worker_revision: str) -> bool:
    """监督器按轮批量刷新。状态变化立即落库，采样写入失败不影响回复与 offset。"""
    current = {
        polling_key(bot.pk): (bot.pk, _revision(bot, worker_revision), state, reason)
        for bot, state, reason in observations
    }
    if not current:
        return True
    try:
        now = timezone.now()
        previous = NetworkHeartbeat.objects.in_bulk(current)
        pending = {}
        for key, (bot_id, revision, state, reason) in current.items():
            if reason not in _STATES.get(state, ()):
                raise ValueError("未知的单机轮询状态。")
            row = previous.get(key)
            if (
                row and (row.generation, row.state, row.reason) == (revision, state, reason)
                and now - WRITE_INTERVAL < row.heartbeat_at <= now
            ):
                continue
            pending[bot_id] = NetworkHeartbeat(
                key=key, generation=revision, state=state, reason=reason, heartbeat_at=now,
            )
        if pending:
            with transaction.atomic():
                # 与删除操作按相同顺序锁定仍存在的机器人，防止在途线程重建孤立心跳。
                existing = TelegramBot.objects.select_for_update().filter(pk__in=pending).order_by("pk")
                NetworkHeartbeat.objects.bulk_create(
                    [pending[pk] for pk in existing.values_list("pk", flat=True)], update_conflicts=True,
                    update_fields=["generation", "state", "reason", "heartbeat_at"],
                    unique_fields=["key"] if connection.features.supports_update_conflicts_with_target else None,
                )
        return True
    except DjangoDatabaseError:
        # 下一轮重采，旧观测最多保留一个 TTL，禁止以统计失败触发网络重试。
        return False


def _status(bot, row, now, revision, blocked, configured) -> PollingStatus:
    checked_at = row.heartbeat_at if row else None
    if not bot.enabled:
        if row is None:
            return PollingStatus("stopped", "operator_stopped")
        if row.reason not in _STATES.get(row.state, ()):
            return _UNKNOWN
        if checked_at > now:
            return PollingStatus("unknown", "heartbeat_stale")
        if row.state == "stopped" or row.reason in {"identity_conflict", "credential_unavailable"}:
            return PollingStatus("stopped", "operator_stopped", checked_at)
        if row.reason == "awaiting_heartbeat":
            return PollingStatus("stopped", "operator_stopped")
        if now - TTL < checked_at:
            return PollingStatus("stopping", "stopping", checked_at)
        return PollingStatus("unknown", "heartbeat_stale", checked_at)
    if not configured:
        return PollingStatus("blocked", "credential_unavailable")
    if blocked:
        return PollingStatus("blocked", blocked)
    if row is None:
        return PollingStatus("waiting", "awaiting_heartbeat")
    if row.reason not in _STATES.get(row.state, ()):
        return _UNKNOWN
    if checked_at > now:
        return PollingStatus("unknown", "heartbeat_stale")
    if checked_at <= now - TTL:
        # 监督器写入的启动标记即使过期也不能作为单机心跳时间返回。
        observed = None if row.reason == "awaiting_heartbeat" else checked_at
        return PollingStatus("unknown", "heartbeat_stale", observed)
    if row.reason == "awaiting_heartbeat":
        return PollingStatus("waiting", "awaiting_heartbeat")
    if row.reason == "stopping":
        return PollingStatus("stopping", row.reason, checked_at)
    if row.generation != _revision(bot, revision):
        return PollingStatus("waiting", "configuration_changed", checked_at)
    if row.reason in {"identity_conflict", "credential_unavailable"}:
        return PollingStatus("blocked", row.reason, checked_at)
    return PollingStatus(row.state, row.reason or None, checked_at)


def polling_statuses(bots: list[TelegramBot], *, configured: dict[int, bool]) -> dict[int, PollingStatus]:
    """一次读取当前页的所有心跳。全局任务、群发或其他机器人的成功不作单机证据。"""
    if not bots:
        return {}
    try:
        rows = NetworkHeartbeat.objects.in_bulk([polling_key(bot.pk) for bot in bots])
        # 直接复核当前轮询模块，不使用菜单快照，也不再判断第二层联网许可。
        blocked = None if network_enabled_strict("telegram") else "module_disabled"
        revision = generation("run_bot") if not blocked else None
    except DjangoDatabaseError:
        return {bot.pk: _UNKNOWN for bot in bots}
    now = timezone.now()
    return {
        bot.pk: _status(bot, rows.get(polling_key(bot.pk)), now, revision, blocked, configured[bot.pk])
        for bot in bots
    }
