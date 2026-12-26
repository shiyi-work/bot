"""格式化运行日志，保留适合输出到控制台的诊断字段。"""

import json
import os
import re
import time
from datetime import datetime
from typing import Protocol, TextIO
from urllib.error import HTTPError

from botcore.bot.private_lanes import SUBSCRIPTION_LANES


RuntimeLogValue = int | str | None
_UNQUOTED_VALUE = re.compile(r"[a-zA-Z0-9_./:@+-]+\Z")
_LEVEL_LABELS = {
    "DEBUG": "调试",
    "INFO": "信息",
    "WARNING": "警告",
    "ERROR": "错误",
    "CRITICAL": "严重",
}
_COMPONENT_LABELS = {
    "botcore.telegram": "Telegram",
    "botcore.bark": "Bark",
    "botcore.tron": "TRON",
    "launcher": "启动器",
}
_FIELD_LABELS = {
    "bot_id": "机器人编号",
    "notification_id": "通知编号",
    "recipient": "通知人",
    "notice_event": "事件",
    "outcome": "结果",
    "bot_ids": "机器人编号列表",
    "bots": "机器人数量",
    "telegram_bot_id": "Telegram 机器人 ID",
    "username": "用户名",
    "name": "名称",
    "command": "命令",
    "updates": "更新数",
    "replies_sent": "回复数",
    "phase": "阶段",
    "duration_ms": "耗时",
    "retry_in_s": "重试等待",
    "interval_s": "检查间隔",
    "refresh_interval_s": "配置刷新间隔",
    "timeout_s": "请求超时",
    "error_type": "错误类型",
    "http_status": "HTTP 状态码",
    "confirmations": "确认区块数",
    "batch_size": "批次大小",
    "latest": "最新区块",
    "confirmed_height": "本轮扫描上限",
    "last_scanned_block": "当前区块",
    "first_skipped_block": "首个跳过区块",
    "last_skipped_block": "最后跳过区块",
    "scanned": "已扫描区块",
    "events": "转账事件",
    "matched": "匹配事件",
    "alerts": "新增提醒",
    "notifications": "新增通知任务",
    "credited": "充值入账",
    "addresses": "监控地址数",
    "checked": "已检查地址",
    "observed": "无需提醒",
    "updated": "已更新地址",
    "errors": "失败地址",
    "lane": "队列",
    "sent": "已发送",
    "failed": "已失败",
    "unknown": "结果未知",
    "cancelled": "已取消",
    "retried": "已安排重试",
    "deferred": "已推迟",
    "skipped": "已跳过",
    "expired_links": "已清理过期关联",
    "expired_tasks": "已清理过期任务",
    "missed": "已错过",
    "expired": "已过期",
    "processed": "已处理",
    "expired_drafts": "已清理提醒草稿",
    "manual": "转人工",
}
_FIELD_UNITS = {
    "duration_ms": " 毫秒",
    "retry_in_s": " 秒",
    "interval_s": " 秒",
    "refresh_interval_s": " 秒",
    "timeout_s": " 秒",
}
_FIELD_VALUE_LABELS = {
    "bot_ids": {"all": "全部"},
    "phase": {"identity": "查询机器人身份", "poll": "轮询", "process_update": "处理更新"},
    "lane": {
        "broadcast": "消息群发", "relay": "客服转发", "lookup": "地址查询", "recharge": "充值到账",
        "price_888": "+888 地板价", **SUBSCRIPTION_LANES,
    },
    "outcome": {"failed": "终止投递", "retried": "安排重试", "deferred": "推迟投递"},
    "error_type": {
        "TimeoutError": "超时",
        "URLError": "网络请求失败",
        "HTTPError": "HTTP 请求失败",
        "ConnectionError": "连接失败",
        "ConnectionResetError": "连接被重置",
        "SSLError": "TLS 连接失败",
        "DatabaseError": "数据库错误",
        "OperationalError": "数据库操作失败",
        "TelegramRateLimited": "Telegram 请求受限",
        "TelegramCredentialsRejected": "Telegram 凭据被拒绝",
        "TelegramReplyRejected": "Telegram 回复被拒绝",
    },
}


class RuntimeEventSink(Protocol):
    """Accept a structured event from a runtime component."""

    def __call__(
        self, level: str, event: str, message: str, /, **fields: RuntimeLogValue,
    ) -> None: ...


def _escape_control_characters(text: str) -> str:
    return "".join(
        character if character.isprintable() else json.dumps(character)[1:-1]
        for character in text
    )


def _format_value(value: RuntimeLogValue) -> str:
    if isinstance(value, str) and _UNQUOTED_VALUE.fullmatch(value):
        return value
    return _escape_control_characters(json.dumps(value, ensure_ascii=False))


def _format_chinese_field(name: str, value: RuntimeLogValue) -> str:
    label = _escape_control_characters(_FIELD_LABELS.get(name, name))
    if value is None:
        return f"{label}=无"
    shown = _FIELD_VALUE_LABELS.get(name, {}).get(value) if isinstance(value, str) else None
    if shown is None:
        shown = _format_value(value)
    unit = _FIELD_UNITS.get(name, "") if isinstance(value, int) else ""
    return f"{label}={shown}{unit}"


def format_runtime_event(
    component: str, level: str, event: str, message: str, **fields: RuntimeLogValue,
) -> str:
    """默认输出单行中文，允许旧日志采集器继续使用原有格式。"""
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    message = _escape_control_characters(message)
    if os.getenv("BOT_RUNTIME_LOG_FORMAT") == "structured":
        values = [f"{name}={_format_value(value)}" for name, value in fields.items()]
        return " ".join((timestamp, level, component, event, *values, message))
    if event == "tron.scan_progress":
        fields.pop("confirmed_height", None)
    level_label = _LEVEL_LABELS.get(level, level)
    component_label = _COMPONENT_LABELS.get(component, component)
    values = [_format_chinese_field(name, value) for name, value in fields.items()]
    return " ".join((timestamp, level_label, f"[{component_label}]", message, *values))


def write_runtime_event(
    output: TextIO, component: str, level: str, event: str, message: str, **fields: RuntimeLogValue,
) -> None:
    """写入一条命令行事件并立即刷新输出。"""
    output.write(f"{format_runtime_event(component, level, event, message, **fields)}\n")
    output.flush()


def runtime_error_fields(error: Exception) -> dict[str, RuntimeLogValue]:
    """描述失败原因，同时隐藏请求 URL 和响应内容。"""
    if isinstance(error, HTTPError):
        return {"error_type": type(error).__name__, "http_status": error.code}
    return {"error_type": type(error).__name__}


def elapsed_ms(started: float) -> int:
    """使用单调时钟计算从开始到现在经过的毫秒数。"""
    return round((time.monotonic() - started) * 1000)
