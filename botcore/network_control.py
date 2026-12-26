"""运行设置使用的许可变更与工作进程观测。查询不发起外部请求。"""

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from botcore.bot.private_lanes import SUBSCRIPTION_LANES, active_lanes
from botcore.commerce.recharges import ShopRechargeRequest
from botcore.models import (
    BroadcastDelivery, LightsailAccount, ModuleSwitch, NetworkHeartbeat, NetworkSwitch, TelegramLoginAccount,
)
from botcore.modules import ACCOUNT_LOGIN_MODULE, MODULES, disabled_modules, module_states, set_module
from botcore.network import NETWORKS, locked_switch, network_snapshot
from botcore.network_health import (
    REASONS, REQUIRED_MODULES, WORKERS, broadcast_ready, freeze_source_enabled, fresh, recharge_ready, revisions,
)
from botcore.services.telegram_accounts import login_runtime_status
from botcore.tron.freeze_config import pending_url
from botcore.tron.persistence import reserve_sqlite_write


LABELS = {**NETWORKS, ACCOUNT_LOGIN_MODULE: "Telegram 手动登录与会话检查"}
MODULE_KEYS = {
    "telegram_account": "accounts", "private_notice": "private_notices", "aws_lightsail": "lightsail",
}
PRIMARY = {
    "telegram": ("run_bot", "process_private_messages"),
    "tron": ("scan_tron_blocks",),
    "bark": ("deliver_bark_notifications",),
    "private_notice": ("deliver_private_notices",),
}
RELATED = {
    "telegram": ("deliver_tron_notifications", *SUBSCRIPTION_LANES),
    "telegram_account": ("bark_listener", "freeze_sentinel"),
    "tron": ("recharge", "monitor_tron", "monitor_freeze_sources", "freeze_pending"),
    "bark": ("bark_monitor", "bark_listener"),
}
ON_DEMAND = {"aws_lightsail", "price_888", "usdt_price"}


class NetworkConflict(Exception):
    pass


def pending_messages() -> int:
    return BroadcastDelivery.objects.filter(
        status__in=("pending", "sending"), broadcast__cancelled_at__isnull=True,
    ).count()


def active_recharges() -> int:
    return ShopRechargeRequest.objects.filter(status="pending", expires_at__gt=timezone.now()).count()


@transaction.atomic
def change_network(key: str, *, enabled: bool, version: int, operator_id: int, **confirmation) -> None:
    """和新发信、新充值单在同一网络行串行化；影响数量变化必须重新确认。"""
    reserve_sqlite_write(NetworkSwitch.objects.filter(pk=key), "version")
    operator = get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).first()
    if not operator or not operator.get_username().strip():
        raise PermissionDenied("网络设置需要具名员工超级管理员。")
    if key == ACCOUNT_LOGIN_MODULE:
        # 保持与原账号页共用的版本号，不能写出第二份登录许可。
        if not set_module(key, enabled=enabled, version=version):
            raise NetworkConflict
        row = ModuleSwitch.objects.get(pk=key)
    else:
        row = locked_switch(key)
        if row.version != version:
            raise NetworkConflict
        if key == "telegram" and enabled and confirmation.get("confirm_pending") != pending_messages():
            raise NetworkConflict
        if key == "tron" and not enabled and confirmation.get("confirm_recharges") != active_recharges():
            raise NetworkConflict
        row.enabled = enabled
        row.version = version + 1
        row.save(update_fields=["enabled", "version", "updated_at"])
    LogEntry.objects.log_actions(
        user_id=operator.pk, queryset=[row], action_flag=CHANGE,
        change_message=f"网络许可 {key} {'开启' if enabled else '关闭'}，版本 {row.version}",
    )


def _worker(key, row, revision, now, flags, disabled):
    label, dependencies = WORKERS[key]
    reason = None
    missing = [MODULES[k].label for k in REQUIRED_MODULES.get(key, ()) if k in disabled]
    if missing:
        reason = "请在模块管理开启" + "、".join(missing)
    elif key == "process_private_messages" and not active_lanes(disabled):
        reason = "私聊队列已关闭，请在模块管理开启所需业务"
    if reason:
        return {
            "key": key, "label": label, "state": "stopped", "required": False,
            "detail": reason, "heartbeat_at": None,
        }
    if key == "freeze_pending" and not pending_url():
        return {
            "key": key, "label": label, "state": "waiting",
            "detail": "请先配置待打包交易池节点", "heartbeat_at": None,
        }
    if key == "monitor_freeze_sources" and not freeze_source_enabled(flags, disabled, pending_url):
        return {
            "key": key, "label": label, "state": "waiting",
            "detail": "请在模块管理启用 Telegram 账号并开启个人账号网络，或开启 TRON 网络并配置待打包交易池节点",
            "heartbeat_at": None,
        }
    if key == "monitor_freeze_sources":
        permitted = any(flags[k][0] for k in dependencies)
    else:
        permitted = all(flags[k][0] for k in dependencies)
    # 许可关闭后，旧的有效心跳也不能继续展示为运行中。
    if not permitted:
        state, detail = "stopped", "所需网络许可已关闭"
    elif row is None:
        state, detail = "unknown", "尚无心跳"
    elif not fresh(row, revision, now):
        if row.generation != revision:
            state, detail = "stale", "配置已变化，等待当前版本的心跳"
        else:
            state, detail = "stale", "心跳已过期"
    else:
        state = row.state
        detail = REASONS.get(row.reason) or {
            "running": "工作循环正常", "stopped": "任务已停止",
            "waiting": "等待工作条件", "error": "任务异常",
        }[state]
    return {
        "key": key, "label": label, "state": state, "detail": detail,
        # 监督器的启动时间只用于判断是否超时，不能显示为工作循环的心跳。
        "heartbeat_at": row.heartbeat_at if row and row.reason != "awaiting_heartbeat" else None,
    }


def _status(key, modules, workers, recent, flags, credentials):
    if not flags[key][0]:
        return "off", "网络许可已关闭"
    module = modules[MODULE_KEYS.get(key, key)]
    if not module["effective"]:
        return "waiting", f"请在模块管理检查「{module['label']}」及其依赖"
    if key in {ACCOUNT_LOGIN_MODULE, "telegram_account"}:
        if not credentials:
            return "waiting", "请先配置 Telegram API ID 和 API Hash"
        if key == ACCOUNT_LOGIN_MODULE:
            return "ready", "可手动登录和检查会话，后台监听需单独授权"
        if not TelegramLoginAccount.objects.filter(status="logged_in").exclude(session_string="").exists():
            return "waiting", "请先登录个人账号"
        if any(workers[name]["state"] == "running" for name in RELATED[key]):
            if any(_degraded(workers[name]) for name in RELATED[key]):
                return "partial", "部分监听或采集任务异常，请查看任务状态"
            return "running", "个人账号后台任务运行中"
        if any(workers[name]["state"] == "error" for name in RELATED[key]):
            return "error", "账号监听或采集异常，请查看任务状态"
        return "ready", "已允许使用账号，尚无活跃监听或采集，请核对本人授权与来源设置"
    if key in ON_DEMAND:
        if key == "aws_lightsail" and not LightsailAccount.objects.filter(enabled=True).exists():
            return "waiting", "请添加并启用 AWS 账号"
        if recent and recent.state == "error":
            return "error", "最近一次外部调用失败"
        return "ready", "按需调用，已记录最近一次成功" if recent else "已允许按需调用，当前配置暂无调用记录"
    core = [workers[name] for name in PRIMARY[key] if workers[name].get("required", True)]
    if any(w["state"] == "error" for w in core):
        return "error", "存在异常任务，请查看下方运行状态"
    if not all(w["state"] == "running" for w in core):
        missing = next(w for w in core if w["state"] != "running")
        status = "partial" if any(w["state"] == "running" for w in core) else "waiting"
        return status, f"{missing['label']} · {missing['detail']}"
    if key == "private_notice" and (not flags["telegram"][0] or workers["run_bot"]["state"] != "running"):
        return "partial", "第三方投递已启动，接收新消息还需机器人轮询就绪"
    for name in (*PRIMARY[key], *RELATED.get(key, ())):
        if _degraded(workers[name]):
            return "partial", f"{workers[name]['label']} · {workers[name]['detail']}"
    if key == "telegram" and not workers["process_private_messages"].get("required", True):
        return "running", "轮询运行中，私聊队列已关闭"
    detail = {
        "telegram": "轮询及消息投递运行中",
        "tron": "扫块正常，充值核验和预警来源请分别查看",
        "private_notice": "投递进程运行中，接收私聊仍需本人授权",
        "bark": "个人推送运行中，私聊监听另需个人账号及本人授权",
    }
    return "running", detail[key]


def _degraded(worker):
    return worker["state"] in {"error", "stale"} or worker["detail"] == REASONS["partial"]


def network_report(*, can_manage: bool) -> dict:
    flags = network_snapshot()
    versions = revisions(flags)
    modules = {m["key"]: m for m in module_states()}
    login = modules[ACCOUNT_LOGIN_MODULE]
    flags[ACCOUNT_LOGIN_MODULE] = login["enabled"], login["version"]
    # 单台轮询观测只由机器人列表分页读取。
    beats = NetworkHeartbeat.objects.in_bulk(versions)
    now = timezone.now()
    disabled = frozenset(key for key, module in modules.items() if not module["effective"])
    workers = {key: _worker(key, beats.get(key), versions[key], now, flags, disabled) for key in WORKERS}
    credentials = login_runtime_status()["credentials_configured"] if (
        flags["telegram_account"][0] or flags[ACCOUNT_LOGIN_MODULE][0]
    ) else False
    networks = []
    for key, label in LABELS.items():
        enabled, version = flags[key]
        tasks = [*PRIMARY.get(key, ()), *RELATED.get(key, ())]
        observations = [
            beats[name] for name in [key, *tasks]
            if name in versions and name in beats and beats[name].generation == versions[name]
            and workers.get(name, {}).get("required", True)
        ]
        recent = observations[0] if key in ON_DEMAND and observations else None
        state, detail = _status(key, modules, workers, recent, flags, credentials)
        networks.append({
            "key": key, "label": label, "enabled": enabled, "version": version,
            "source": "database" if version else "environment", "state": state, "detail": detail,
            "workers": tasks,
            "last_success_at": max((r.last_success_at for r in observations if r.last_success_at), default=None),
            "last_error_at": max((r.last_error_at for r in observations if r.last_error_at), default=None),
        })
    return {
        "networks": networks, "workers": list(workers.values()), "can_manage": can_manage,
        "pending_messages": pending_messages(), "active_recharges": active_recharges(),
        "broadcast_ready": broadcast_ready(), "recharge_ready": recharge_ready(),
    }


def bark_status() -> dict[str, bool]:
    flags = network_snapshot()
    versions = revisions(flags)
    disabled = disabled_modules()
    rows = NetworkHeartbeat.objects.in_bulk(["deliver_bark_notifications", "bark_listener"])
    now = timezone.now()

    def active(key):
        return (
            disabled.isdisjoint(REQUIRED_MODULES[key])
            and fresh(rows.get(key), versions[key], now) and rows[key].state == "running"
        )

    return {
        "network_enabled": flags["bark"][0], "account_network_enabled": flags["telegram_account"][0],
        "worker_running": flags["bark"][0] and active("deliver_bark_notifications"),
        "listener_running": flags["bark"][0] and flags["telegram_account"][0] and active("bark_listener"),
    }
