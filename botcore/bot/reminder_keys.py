"""私人提醒回调只传归属和版本，不带正文或 Telegram 用户标识。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from struct import Struct
from uuid import UUID

from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode

from botcore.bot.commerce_navigation import menu_reply
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, is_valid_update_id

# 五个 64 位整数编码后占 54 字节，最长动作也能放进 Telegram 的 64 字节上限。
# 删除时负数代表最近已过期订单，避免旧确认跨过重购和再次到期。
_FIELDS = Struct(">QQQQq")
_ACTIONS = {
    "mine", "list", "new", "once", "daily", "weekly", "show", "edit", "pause", "resume",
    "delete", "drop", "keep", "toggle",
}
PREFIX = "【私人定时提醒】"
STALE = "本次操作已失效，请发送 /reminders 重新查看。"


def reminder_reply(chat_id: int, text: str, rows: list[list[dict[str, str]]] | None = None):
    """所有提醒回复均有固定标记，引用错误或取消提示的重试仍能在客服前识别。"""
    reply = menu_reply(chat_id, f"{PREFIX} {text}", rows)
    if rows:
        reply["reminder_controls"] = True
    return reply


@dataclass(frozen=True)
class ReminderCallback:
    callback_id: str
    sender: dict
    action: str
    account_id: int = 0
    service_id: int = 0
    item: int = 0
    version: int = 0
    term_id: int = 0
    nonce: UUID | None = None


def key(
    text: str, action: str, account_id: int, service_id: int,
    item: int = 0, version: int = 0, term_id: int = 0,
) -> dict[str, str]:
    data = urlsafe_base64_encode(_FIELDS.pack(account_id, service_id, item, version, term_id))
    return {"text": text, "callback_data": f"rm:{action}:{data}"}


def parse_reminder_callback(update: dict) -> ReminderCallback | None:
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    callback_id, data = query.get("id"), query.get("data")
    sender, message = query.get("from"), query.get("message")
    if (
        not isinstance(callback_id, str) or not callback_id or not isinstance(data, str) or len(data) > 64
        or not data.startswith("rm:") or not isinstance(sender, dict) or not isinstance(message, dict)
        or sender.get("is_bot") or not is_valid_update_id(sender.get("id"))
    ):
        return None
    chat = message.get("chat")
    if (
        not isinstance(chat, dict) or chat.get("type") != "private"
        or not is_valid_update_id(chat.get("id")) or chat["id"] != sender["id"]
    ):
        return None
    action, _, encoded = data[3:].partition(":")
    if action in {"save", "cancel"} and re.fullmatch("[a-f0-9]{32}", encoded):
        return ReminderCallback(callback_id, sender, action, nonce=UUID(hex=encoded))
    if action not in _ACTIONS or not re.fullmatch("[A-Za-z0-9_-]{54}", encoded):
        return None
    raw = urlsafe_base64_decode(encoded)
    if urlsafe_base64_encode(raw) != encoded:
        return None
    fields = _FIELDS.unpack(raw)
    if max(map(abs, fields)) > MAX_TELEGRAM_IDENTIFIER:
        return None
    if fields[-1] < 0 and action not in {"delete", "drop"}:
        return None
    return ReminderCallback(callback_id, sender, action, *fields)
