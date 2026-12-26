"""Compose middleware around Telegram update handling."""

from __future__ import annotations

import time
from collections.abc import Sequence
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

from botcore.bot.button_modules import MONITOR_MENU_ACTIONS, parse_button_callback
from botcore.bot.button_presets import MONITOR_SHORTCUTS, PRICE_888_SHORTCUTS
from botcore.bot.log_identity import telegram_log_identity
from botcore.bot.private_support import parse_support_callback
from botcore.bot.tron_subscription_menu import KIND_LABELS, METRICS, STATUS_ACTIONS
from botcore.middleware.commands import is_known_command
from botcore.runtime_logging import RuntimeEventSink, elapsed_ms
from botcore.tron.addresses import is_valid_tron_address

if TYPE_CHECKING:
    from botcore.bot.transport import TelegramTransport
    from botcore.bot.updates import UpdateResult
    from botcore.models import TelegramBot


CHAT_LABELS = {"private": "私聊", "group": "群组", "supergroup": "超级群组", "channel": "频道"}
COMMAND_LABELS = {
    "/notify": "私聊通知", "/notifications": "通知管理",
    "/bark": "Bark 通知",
    "/888": "888 价格监控", "/uprice": "查询实时 U 价",
    "/start": "开始会话", "/id": "查询用户 ID", "/chatid": "查询会话 ID", "/monitor": "查询监听快照",
    "/shop_recharge": "商城充值", "/cdk": "CDK 兑换", "/cancel": "取消操作",
    "/reminders": "私人定时提醒",
}
MESSAGE_LABELS = {
    "users_shared": "分享用户", "user_shared": "分享用户", "chat_shared": "分享群组或频道",
    "forward_origin": "转发消息",
    "new_chat_members": "新成员加入", "left_chat_member": "成员离开", "photo": "图片消息", "video": "视频消息",
    "voice": "语音消息", "document": "文件消息", "sticker": "贴纸消息", "audio": "音频消息",
    "animation": "动图消息", "video_note": "圆形视频消息", "contact": "联系人消息", "location": "位置消息",
    "venue": "地点消息", "poll": "投票消息", "dice": "骰子消息", "game": "游戏消息", "story": "动态消息",
    "text": "文字消息",
}
MODULE_LABELS = {
    **{module: module.label for module in MONITOR_SHORTCUTS},
    **{module: module.label for module in PRICE_888_SHORTCUTS},
    "notifications": "通知管理",
    "menu": "自定义菜单",
    "preset": "自定义预设",
    "user_id": "查询用户 ID", "group_id": "查询群组 ID", "channel_id": "查询频道 ID",
    "usdt_price": "实时 U 价",
    "recharge": "充值", "balance": "余额明细", "orders": "我的订单",
    "tron_monitor": "地址监听", "profile": "个人中心", "shop": "商城", "welcome": "欢迎消息", "clone": "机器人克隆",
}
SUBSCRIPTION_LABELS = {
    "manage": "管理地址", "metrics": "设置监听阈值", "delete": "删除监听", "confirm": "确认删除", "cancel": "取消删除",
    "remark": "编辑监听备注", "incoming": "仅提醒入账", "both": "提醒收入和支出",
}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _describe_callback(update: dict[str, Any]) -> str:
    if parse_support_callback(update) is not None:
        return "点击「回复用户」按钮"
    callback = parse_button_callback(update)
    if callback is None:
        return "点击按钮"
    label = "返回上级" if callback.back else MODULE_LABELS[callback.module]
    if callback.price_888_action:
        label = "888价格监听"
    elif callback.monitor_action is not None:
        label = MONITOR_MENU_ACTIONS[callback.monitor_action][0]
    elif callback.subscription_action is not None:
        action = callback.subscription_action.action
        if action in STATUS_ACTIONS:
            kind, enabled = STATUS_ACTIONS[action]
            label = f"{'恢复' if enabled else '暂停'}{KIND_LABELS[kind]}"
        elif action in METRICS:
            label = f"设置{METRICS[action][0]}阈值"
        else:
            label = SUBSCRIPTION_LABELS.get(action, label)
    elif callback.confirmation is not None:
        label = "确认克隆"
    return f"点击「{label}」按钮"


def _describe_message(message: dict[str, Any], command: str | None) -> str:
    if command is not None:
        return f"命令 {command}（{COMMAND_LABELS.get(command, '机器人命令')}）"
    raw_text = message.get("text")
    if isinstance(raw_text, str):
        text = raw_text.strip()
        if is_valid_tron_address(text):
            return "TRON 地址消息"
    return next((label for key, label in MESSAGE_LABELS.items() if key in message), "服务消息")


def _processed_message_text(
    update: dict[str, Any], result: UpdateResult, command: str | None, duration_ms: int,
) -> str:
    query = _object(update.get("callback_query"))
    message = _object(query.get("message") if query else update.get("message"))
    chat = _object(message.get("chat"))
    chat_label = CHAT_LABELS.get(str(chat.get("type")), "会话")
    sender_chat = _object(message.get("sender_chat")) if not query else {}
    sender = sender_chat or _object((query or message).get("from"))
    sender_label = telegram_log_identity(sender, result.user_id, as_chat=bool(sender_chat))
    if query:
        try:
            description = _describe_callback(update)
        except Exception:
            # 更新已经处理完成，日志描述失败时保留通用消息，避免影响轮询确认。
            description = "点击按钮"
    else:
        description = _describe_message(message, command)
    reply_label = "欢迎消息" if command == "/start" else "回复"
    outcome = f"已发送 {result.replies_sent} 条{reply_label}" if result.replies_sent else "本次未发送回复"
    return f"{chat_label}｜发送者 {sender_label}｜{description}｜{outcome}｜耗时 {duration_ms} 毫秒。"


class TelegramUpdateHandler(Protocol):
    def __call__(
        self, update: dict[str, Any], transport: TelegramTransport, /, *, bot: TelegramBot,
    ) -> UpdateResult: ...


class TelegramUpdateMiddleware(Protocol):
    """正常放行时调用一次下游处理器，并继续传播其异常。"""

    def __call__(
        self,
        next_handler: TelegramUpdateHandler,
        update: dict[str, Any],
        transport: TelegramTransport,
        /,
        *,
        bot: TelegramBot,
    ) -> UpdateResult: ...


def compose_update_handler(
    handler: TelegramUpdateHandler, middleware: Sequence[TelegramUpdateMiddleware],
) -> TelegramUpdateHandler:
    """按注册顺序包裹处理器，最先注册的中间件位于最外层。"""
    for layer in reversed(middleware):
        handler = partial(layer, handler)
    return handler


def log_processed_message(
    next_handler: TelegramUpdateHandler,
    update: dict[str, Any],
    transport: TelegramTransport,
    *,
    bot: TelegramBot,
    emit: RuntimeEventSink,
) -> UpdateResult:
    """用中文记录已处理消息的发送者、类型和实际回复数。"""
    started = time.monotonic()
    result = next_handler(update, transport, bot=bot)
    if result.user_id is not None:
        command = result.command if is_known_command(result.command) else None
        duration_ms = elapsed_ms(started)
        emit(
            "INFO", "bot.message_processed", _processed_message_text(update, result, command, duration_ms), bot_id=bot.id,
            command=command,
            replies_sent=result.replies_sent, duration_ms=duration_ms,
        )
    return result


def build_update_pipeline(
    handler: TelegramUpdateHandler, *, emit: RuntimeEventSink,
) -> TelegramUpdateHandler:
    """Install the default middleware for single-pass and continuous polling."""
    return compose_update_handler(handler, [partial(log_processed_message, emit=emit)])
