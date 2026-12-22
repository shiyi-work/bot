"""跨进程运行状态。每个常驻任务只报告自身进度，失联后不再允许依赖它的新业务。"""

from datetime import timedelta
from hashlib import sha256

from django.db import DatabaseError, transaction
from django.db.models import Case, F, When
from django.utils import timezone

from botcore.models import ModuleSwitch, NetworkHeartbeat
from botcore.network import NETWORKS, network_snapshot


TTL = timedelta(seconds=60)
WRITE_INTERVAL = timedelta(seconds=5)
WORKERS = {
    "supervisor": ("任务监督", ()),
    "run_bot": ("机器人轮询", ("telegram",)),
    "process_private_messages": ("单发、群发和私聊任务", ("telegram",)),
    "deliver_tron_notifications": ("Telegram 链上提醒", ("telegram",)),
    "scan_tron_blocks": ("TRON 扫块", ("tron",)),
    "monitor_tron": ("资源采样", ("tron",)),
}
WORKER_MODULES = {
    "run_bot": ("telegram",),
    "process_private_messages": ("telegram", "broadcasts"),
    "deliver_tron_notifications": ("telegram", "tron"),
    "scan_tron_blocks": ("tron",),
    "monitor_tron": ("tron",),
}


def _revision(name, flags, modules):
    keys = WORKERS[name][1] if name in WORKERS else (name,)
    values = [flags[key] for key in keys]
    values.extend(modules.get(key, 0) for key in WORKER_MODULES.get(name, ()))
    return sha256(repr(values).encode()).hexdigest()


def request_generation(name: str) -> str | None:
    """同一次读取核对按需网络许可和版本，关闭或无法读取时拒绝请求。"""
    if name not in NETWORKS:
        return None
    try:
        flags = network_snapshot()
    except DatabaseError:
        return None
    return _revision(name, flags, {}) if flags[name][0] else None


def generation(name: str) -> str:
    """开关重新启用和节点配置变更后，上一轮心跳不能代表新配置。"""
    flags = network_snapshot()
    modules = dict(ModuleSwitch.objects.filter(pk__in=WORKER_MODULES.get(name, ())).values_list("key", "version"))
    return _revision(name, flags, modules)


def revisions(flags) -> dict[str, str]:
    modules = dict(ModuleSwitch.objects.values_list("key", "version"))
    return {key: _revision(key, flags, modules) for key in (*WORKERS, *NETWORKS)}


@transaction.atomic
def prepare_worker_start(*names: str) -> None:
    """启动前一起撤销旧进程及其子任务的就绪状态。写入失败时由监督器退避。"""
    now = timezone.now()
    for name in names:
        NetworkHeartbeat.objects.update_or_create(pk=name, defaults={
            "generation": generation(name), "state": "waiting", "reason": "awaiting_heartbeat",
            "heartbeat_at": now, "last_success_at": None, "last_error_at": None,
        })


def _record(
    name: str, state: str, reason: str, revision: str | None, *, record_result: bool | None = None,
) -> None:
    now = timezone.now()
    current = generation(name)
    if revision is not None and revision != current:
        return
    reason = reason if reason in REASONS else "worker_error"
    fields = dict(state=state, reason=reason, heartbeat_at=now)
    if record_result is not False and state == "running":
        fields["last_success_at"] = now
    elif record_result is not False and state == "error":
        fields["last_error_at"] = now
    rows = NetworkHeartbeat.objects.filter(pk=name)
    # 等待期的心跳可能紧挨下一次采样，显式上报的结果不能被心跳限频吞掉。
    if record_result is not True and name in WORKERS and rows.filter(
        generation=current, state=state, reason=reason,
        heartbeat_at__gt=now - WRITE_INTERVAL, heartbeat_at__lte=now,
    ).exists():
        return
    with transaction.atomic():
        _, created = rows.get_or_create(pk=name, defaults={**fields, "generation": current})
        if not created:
            # 新版本不得继承旧观测。MySQL 单表更新按赋值顺序计算，版本必须在时间之后写入。
            for field in ("last_success_at", "last_error_at"):
                if field not in fields:
                    fields[field] = Case(When(generation=current, then=F(field)), default=None)
            rows.filter(heartbeat_at__lte=now).update(**fields, generation=current)


def pulse(
    name: str, *, state: str = "running", reason: str = "", generation: str | None = None,
    record_result: bool | None = None,
) -> None:
    """默认按心跳频率记录进度。显式传 True 时立即写入结果，False 时仅续心跳。"""
    if name not in WORKERS and name not in NETWORKS:
        raise ValueError("未知的网络任务。")
    if state not in {"running", "waiting", "error", "stopped"}:
        raise ValueError("未知的任务状态。")
    try:
        _record(name, state, reason, generation, record_result=record_result)
    except DatabaseError:
        # 已发出的请求不可因统计存储故障而重复。旧进度自然超时。
        return


def fresh(row: NetworkHeartbeat | None, revision: str, now) -> bool:
    return bool(row and row.generation == revision and now - TTL < row.heartbeat_at <= now)


def _ready(names, revision):
    rows = NetworkHeartbeat.objects.in_bulk(names)
    now = timezone.now()
    return all(fresh(rows.get(name), revision, now) and rows[name].state == "running" for name in names)


REASONS = {
    "awaiting_heartbeat": "等待工作循环首次心跳",
    "": "", "network_disabled": "网络已关闭", "module_disabled": "业务模块已关闭",
    "disabled": "服务已暂停", "configuration": "请检查连接配置或凭据", "redis_unavailable": "持久 Redis 不可用",
    "rate_limited": "上游限流，等待重试", "upstream_error": "上游请求失败", "monitor_paused": "未开启资源采样",
    "no_sources": "没有可用的预警来源", "storage_error": "存储暂时不可用", "no_subscribers": "暂无符合条件的授权用户",
    "connecting": "正在连接", "listener_failed": "监听连接异常", "delivery_failed": "投递异常",
    "database_error": "数据库不可用", "worker_error": "工作循环异常", "no_bots": "暂无可用机器人",
    "starting": "正在启动", "poll_failed": "轮询请求失败", "database": "数据库不可用",
    "partial": "部分任务异常", "start_failed": "启动失败，等待重试", "request_failed": "最近一次请求失败",
    "no_addresses": "暂无启用中的收款地址",
}
