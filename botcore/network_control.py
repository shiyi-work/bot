"""数据库网络许可和后台任务状态。查询只读取本地数据库，不发起外部请求。"""

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from botcore.models import ModuleSwitch, NetworkHeartbeat, NetworkSwitch
from botcore.network import NETWORKS, locked_switch, network_snapshot
from botcore.network_health import REASONS, WORKERS, fresh, revisions
from botcore.tron.persistence import reserve_sqlite_write


LABELS = NETWORKS
PRIMARY = {
    "telegram": ("run_bot", "process_private_messages"),
    "tron": ("scan_tron_blocks",),
}
RELATED = {
    "telegram": ("deliver_tron_notifications",),
    "tron": ("monitor_tron",),
}


class NetworkConflict(Exception):
    pass


@transaction.atomic
def change_network(key: str, *, enabled: bool, version: int, operator_id: int, **_ignored) -> None:
    """按版本写入网络许可。所有外部访问方从同一行读取决定。"""
    if key not in NETWORKS:
        raise NetworkConflict
    reserve_sqlite_write(NetworkSwitch.objects.filter(pk=key), "version")
    operator = get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).first()
    if not operator or not operator.get_username().strip():
        raise PermissionDenied("网络设置需要具名员工超级管理员。")
    if ModuleSwitch.objects.filter(pk="settings", enabled=False).exists():
        raise PermissionDenied("运行设置模块已关闭。")
    row = locked_switch(key)
    if row.version != version:
        raise NetworkConflict
    row.enabled = enabled
    row.version = version + 1
    row.save(update_fields=["enabled", "version", "updated_at"])
    LogEntry.objects.log_actions(
        user_id=operator.pk, queryset=[row], action_flag=CHANGE,
        change_message=f"网络许可 {key} {'开启' if enabled else '关闭'}，版本 {row.version}",
    )


def _worker(key, row, revision, now, flags):
    label, dependencies = WORKERS[key]
    permitted = all(flags[name][0] for name in dependencies)
    if not permitted and (not fresh(row, revision, now) or row.state == "stopped"):
        state, detail = "stopped", "所需网络许可已关闭"
    elif row is None:
        state, detail = "unknown", "尚无心跳"
    elif not fresh(row, revision, now):
        state = "stale"
        detail = "配置已变化，等待当前版本的心跳" if row.generation != revision else "心跳已过期"
    else:
        state = row.state
        detail = REASONS.get(row.reason) or {
            "running": "工作循环正常", "stopped": "任务已停止",
            "waiting": "等待工作条件", "error": "任务异常",
        }[state]
    return {
        "key": key, "label": label, "state": state, "detail": detail,
        "heartbeat_at": row.heartbeat_at if row and row.reason != "awaiting_heartbeat" else None,
    }


def _status(key, workers, flags):
    if not flags[key][0]:
        return "off", "网络许可已关闭"
    core = [workers[name] for name in PRIMARY.get(key, ())]
    if not core:
        return "ready", "已允许按需调用"
    if any(worker["state"] == "error" for worker in core):
        return "error", "存在异常任务，请查看下方运行状态"
    if not all(worker["state"] == "running" for worker in core):
        missing = next(worker for worker in core if worker["state"] != "running")
        status = "partial" if any(worker["state"] == "running" for worker in core) else "waiting"
        return status, f"{missing['label']} · {missing['detail']}"
    for name in (*PRIMARY.get(key, ()), *RELATED.get(key, ())):
        worker = workers.get(name)
        if worker and worker["state"] in {"error", "stale"}:
            return "partial", f"{worker['label']} · {worker['detail']}"
    return "running", "后台任务运行中"


def network_report(*, can_manage: bool) -> dict:
    flags = network_snapshot()
    versions = revisions(flags)
    beats = NetworkHeartbeat.objects.in_bulk()
    now = timezone.now()
    workers = {key: _worker(key, beats.get(key), versions[key], now, flags) for key in WORKERS}
    networks = []
    for key, label in LABELS.items():
        enabled, version = flags[key]
        tasks = [*PRIMARY.get(key, ()), *RELATED.get(key, ())]
        observations = [
            beats[name] for name in tasks
            if name in beats and name in versions and beats[name].generation == versions[name]
        ]
        state, detail = _status(key, workers, flags)
        networks.append({
            "key": key, "label": label, "enabled": enabled, "version": version,
            "source": "database" if version else "environment", "state": state, "detail": detail,
            "workers": tasks,
            "last_success_at": max((r.last_success_at for r in observations if r.last_success_at), default=None),
            "last_error_at": max((r.last_error_at for r in observations if r.last_error_at), default=None),
        })
    return {"networks": networks, "workers": list(workers.values()), "can_manage": can_manage}
