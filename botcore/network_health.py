"""跨进程运行状态。每个常驻任务只报告自身进度，失联后不再允许依赖它的新业务。"""

from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Case, F, When
from django.utils import timezone

from botcore.bot.private_lanes import LANES, SUBSCRIPTION_LANES
from botcore.models import BotSettings, ModuleSwitch, NetworkHeartbeat, NetworkOption
from botcore.network import NETWORKS, lock_network, network_enabled, network_snapshot
from botcore.tron.redis_store import TronRedisUnavailable


TTL = timedelta(seconds=60)
WRITE_INTERVAL = timedelta(seconds=5)
BOT_POLL_PREFIX = "bot_poll:"
WORKERS = {
    "supervisor": ("任务监督", ()),
    "run_bot": ("机器人轮询", ("telegram",)),
    "process_private_messages": ("单发、群发和私聊任务", ("telegram",)),
    **{lane: (label, ("telegram",)) for lane, label in SUBSCRIPTION_LANES.items()},
    "deliver_tron_notifications": ("Telegram 链上提醒", ("telegram",)),
    "scan_tron_blocks": ("TRON 扫块", ("tron",)),
    "recharge": ("链上充值核验", ("tron",)),
    "monitor_tron": ("资源采样", ("tron",)),
    "monitor_freeze_sources": ("冻结预警采集", ("tron", "telegram_account")),
    "freeze_pending": ("待打包交易池", ("tron",)),
    "freeze_sentinel": ("TRONSentinel 群消息", ("telegram_account",)),
    "deliver_bark_notifications": ("个人 Bark 投递", ("bark",)),
    "bark_monitor": ("Bark 链上提醒", ("bark",)),
    "bark_listener": ("个人账号私聊监听", ("telegram_account", "bark")),
    "deliver_private_notices": ("秘书模式第三方投递", ("private_notice",)),
}
SCAN_WORKERS = frozenset({"scan_tron_blocks", "recharge", "monitor_tron"})
OPTION_KEYS = {
    "freeze_pending": ("pending",),
    "monitor_freeze_sources": ("pending",),
    "deliver_private_notices": ("smtp", "email", "webhook"),
}
REQUIRED_MODULES = {
    "run_bot": ("telegram",),
    "process_private_messages": ("telegram",),
    **{lane: ("telegram", "commerce", *LANES[lane]) for lane in SUBSCRIPTION_LANES},
    "deliver_tron_notifications": ("telegram", "tron"),
    "deliver_private_notices": ("private_notices",),
    "deliver_bark_notifications": ("bark",),
    "bark_monitor": ("bark", "tron"),
    "bark_listener": ("accounts", "bark"),
    "freeze_sentinel": ("accounts", "tron"),
    "freeze_pending": ("tron",),
    "monitor_freeze_sources": ("tron",),
    "scan_tron_blocks": ("tron",),
    "monitor_tron": ("tron",),
    "recharge": ("tron", "commerce", "recharge"),
}
# 共享任务也要在子功能变更时刷新心跳，但不要求所有子功能同时开启。
WORKER_MODULES = {
    **REQUIRED_MODULES,
    "process_private_messages": ("telegram", "commerce", *dict.fromkeys(k for keys in LANES.values() for k in keys)),
    "monitor_freeze_sources": ("accounts", "tron"),
    **{key: ("tron", "commerce", "recharge") for key in SCAN_WORKERS},
}


def freeze_source_enabled(flags, disabled, pending_url) -> bool:
    return "tron" not in disabled and (
        (flags["telegram_account"][0] and "accounts" not in disabled)
        or (flags["tron"][0] and bool(pending_url()))
    )


def _revision(name, flags, settings_stamp, options, modules):
    keys = WORKERS[name][1] if name in WORKERS else (name,)
    values = [flags[key] for key in keys]
    if name in SCAN_WORKERS:
        values.append(settings_stamp)
    values.extend(modules.get(key, 0) for key in WORKER_MODULES.get(name, ()))
    values.extend(options.get(key, 0) for key in OPTION_KEYS.get(name, ()))
    return sha256(repr(values).encode()).hexdigest()


def _settings_stamp():
    return BotSettings.objects.filter(singleton_key=1).values_list("updated_at", flat=True).first()


def request_generation(name: str) -> str | None:
    """同一次读取核对按需网络许可和版本，关闭或无法读取时拒绝请求。"""
    if name not in NETWORKS:
        return None
    try:
        flags = network_snapshot()
    except DatabaseError:
        return None
    return _revision(name, flags, None, {}, {}) if flags[name][0] else None


def generation(name: str) -> str:
    """开关重新启用和节点配置变更后，上一轮心跳不能代表新配置。"""
    flags = network_snapshot()
    options = {}
    if name in OPTION_KEYS:
        options = dict(NetworkOption.objects.filter(pk__in=OPTION_KEYS[name]).values_list("key", "version"))
    modules = dict(ModuleSwitch.objects.filter(pk__in=WORKER_MODULES.get(name, ())).values_list("key", "version"))
    return _revision(name, flags, _settings_stamp() if name in SCAN_WORKERS else None, options, modules)


def revisions(flags) -> dict[str, str]:
    stamp = _settings_stamp()
    options = dict(NetworkOption.objects.values_list("key", "version"))
    modules = dict(ModuleSwitch.objects.values_list("key", "version"))
    return {key: _revision(key, flags, stamp, options, modules) for key in (*WORKERS, *NETWORKS)}


@transaction.atomic
def prepare_worker_start(*names: str) -> None:
    """启动前一起撤销旧进程及其子任务的就绪状态。写入失败时由监督器退避。"""
    now = timezone.now()
    if "run_bot" in names:
        # 避免进程重启后、首次成功轮询前短暂展示上一进程的运行结果。
        NetworkHeartbeat.objects.filter(key__startswith=BOT_POLL_PREFIX, state="running").update(
            state="waiting", reason="awaiting_heartbeat", heartbeat_at=now,
        )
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
        if name == "run_bot" and state == "error" and reason == "start_failed":
            # 监督器已确认整组进程退出。单独指定 --bot-id 的进程停止时不能撤销其他轮询。
            NetworkHeartbeat.objects.filter(
                key__startswith=BOT_POLL_PREFIX, state__in=("running", "waiting"), heartbeat_at__lte=now,
            ).update(state="stopped", reason="worker_stopped", heartbeat_at=now)
        _, created = rows.get_or_create(pk=name, defaults={**fields, "generation": current})
        if not created:
            if name == "process_private_messages" and state == "waiting" and reason == "module_disabled":
                # 群发退出时，客服等队列可能已在关闭后的同一版本报告进度。
                rows = rows.exclude(generation=current, state="running", heartbeat_at__gt=now - TTL)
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


def broadcast_ready() -> bool:
    try:
        name = "process_private_messages"
        # 在检查开关前固定版本，避免将群发关闭后新写入的客服心跳当作群发就绪。
        revision = generation(name)
        if not network_enabled("telegram"):
            return False
        # 私聊进程仍可能为其他功能上报心跳，群发提交不能沿用菜单读取时的模块快照。
        if ModuleSwitch.objects.filter(pk__in=("telegram", "broadcasts"), enabled=False).exists():
            return False
        return _ready([name], revision)
    except DatabaseError:
        return False


def recharge_ready(*, lock: bool = False) -> bool:
    """确认充值闸门。未解决的持久回执错误始终优先保持关闭。"""
    try:
        # 网络已关闭时直接拒绝，不能为了读取持久错误索引而连接 Redis。
        # 写入边界由同一事务中的网络行锁确认，避免等待期间开关被切换。
        if not (lock_network("tron") if lock else network_enabled("tron")):
            return False
        # 不沿用 Telegram 菜单快照。任一上级关闭时不应为就绪检查打开持久连接。
        if ModuleSwitch.objects.filter(pk__in=REQUIRED_MODULES["recharge"], enabled=False).exists():
            return False
        # 回执查询错误会先写入持久 Redis，再尝试更新本地心跳。即使错误
        # 心跳因数据库短暂故障未能覆盖旧的 running 记录，开单边界也必须
        # 看到这个持久阻断标记。取得网络许可后再读取 Redis，避免停网时
        # 触发不必要的连接和超时。锁等待期间新写入的阻断标记仍会在后续
        # 复核中被发现。
        from botcore.commerce.chain_receipts import (
            has_recharge_sweep_failure,
            has_unresolved_recharge_check_errors,
        )
        from botcore.tron.redis_store import get_tron_store

        store = get_tron_store()
        if has_unresolved_recharge_check_errors(store):
            return False
        from botcore.tron.providers import parse_tron_api_keys, resolve_tron_api_key

        config = BotSettings.objects.filter(singleton_key=1).first() or BotSettings()
        if not settings.TRON_REDIS_URL or not parse_tron_api_keys(resolve_tron_api_key(config)):
            return False
        revision = generation("recharge")
        if has_recharge_sweep_failure(store, revision):
            return False
        if not _ready(["scan_tron_blocks", "recharge"], revision):
            return False
        # 持久错误标记是开单边界的最终依据。网络锁和心跳检查完成后必须复读，
        # 因为工作线程可能在等待网络锁期间记录新的核验失败。
        return not has_unresolved_recharge_check_errors(store) and not has_recharge_sweep_failure(store, revision)
    except (DatabaseError, TronRedisUnavailable):
        return False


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
