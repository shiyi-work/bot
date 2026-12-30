"""展示业务服务及工作进程的真实运行状态。查询不发起外部请求。"""

from django.utils import timezone

from botcore.bot.private_lanes import SUBSCRIPTION_LANES, active_lanes
from botcore.commerce.recharges import ShopRechargeRequest
from botcore.models import (
    BroadcastDelivery, LightsailAccount, NetworkHeartbeat, TelegramLoginAccount,
)
from botcore.modules import MODULES, disabled_modules, module_states
from botcore.network import NETWORKS, SERVICE_MODULES, network_snapshot
from botcore.network_health import (
    REASONS, REQUIRED_MODULES, WORKERS, broadcast_ready, freeze_source_enabled, fresh, recharge_ready, revisions,
)
from botcore.services.telegram_accounts import login_runtime_status
from botcore.tron.freeze_config import pending_url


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


def pending_messages() -> int:
    return BroadcastDelivery.objects.filter(
        status__in=("pending", "sending"), broadcast__cancelled_at__isnull=True,
    ).count()


def active_recharges() -> int:
    return ShopRechargeRequest.objects.filter(status="pending", expires_at__gt=timezone.now()).count()


def _worker(key, row, revision, now, disabled):
    label, _ = WORKERS[key]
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
    if key == "monitor_freeze_sources" and not freeze_source_enabled(disabled, pending_url):
        return {
            "key": key, "label": label, "state": "waiting",
            "detail": "请在模块管理启用 Telegram 账号，或在运行设置中配置待打包交易池节点",
            "heartbeat_at": None,
        }
    if row is None:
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
    module = modules[SERVICE_MODULES.get(key, key)]
    if not module["effective"]:
        return "waiting", f"请在模块管理检查「{module['label']}」及其依赖"
    if key == "telegram_account":
        if not credentials:
            return "waiting", "请先配置 Telegram API ID 和 API Hash"
        if not TelegramLoginAccount.objects.filter(status="logged_in").exclude(session_string="").exists():
            return "waiting", "请先登录个人账号"
        if any(workers[name]["state"] == "running" for name in RELATED[key]):
            if any(_degraded(workers[name]) for name in RELATED[key]):
                return "partial", "部分监听或采集任务异常，请查看任务状态"
            return "running", "个人账号后台任务运行中"
        if any(workers[name]["state"] == "error" for name in RELATED[key]):
            return "error", "账号监听或采集异常，请查看任务状态"
        return "ready", "尚无活跃监听或采集，请核对本人授权与来源设置"
    if key in ON_DEMAND:
        if key == "aws_lightsail" and not LightsailAccount.objects.filter(enabled=True).exists():
            return "waiting", "请添加并启用 AWS 账号"
        if recent and recent.state == "error":
            return "error", "最近一次外部调用失败"
        return "ready", "按需调用，已记录最近一次成功" if recent else "按需调用，当前配置暂无调用记录"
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


def runtime_status() -> dict:
    modules = {m["key"]: m for m in module_states()}
    flags = network_snapshot(modules)
    versions = revisions(flags)
    # 单台轮询观测只由机器人列表分页读取。
    beats = NetworkHeartbeat.objects.in_bulk(versions)
    now = timezone.now()
    disabled = frozenset(key for key, module in modules.items() if not module["effective"])
    workers = {key: _worker(key, beats.get(key), versions[key], now, disabled) for key in WORKERS}
    credentials = login_runtime_status()["credentials_configured"] if "accounts" not in disabled else False
    services = []
    for key, label in NETWORKS.items():
        tasks = [*PRIMARY.get(key, ()), *RELATED.get(key, ())]
        observations = [
            beats[name] for name in [key, *tasks]
            if name in versions and name in beats and beats[name].generation == versions[name]
            and workers.get(name, {}).get("required", True)
        ]
        recent = observations[0] if key in ON_DEMAND and observations else None
        state, detail = _status(key, modules, workers, recent, flags, credentials)
        services.append({
            "key": key, "label": label, "state": state, "detail": detail,
            "workers": tasks,
            "last_success_at": max((r.last_success_at for r in observations if r.last_success_at), default=None),
            "last_error_at": max((r.last_error_at for r in observations if r.last_error_at), default=None),
        })
    return {
        "services": services, "workers": list(workers.values()),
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
