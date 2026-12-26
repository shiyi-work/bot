from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial
from typing import Any, NotRequired, TypedDict
from uuid import uuid4

from django.db import OperationalError, connection, transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from botcore.bot.button_modules import ButtonCallback, module_replies, parse_button_callback
from botcore.bot.id_query import is_id_share
from botcore.bot.price_888_quotes import resolve_price_888_reply
from botcore.bot.private_support import (
    SupportCallback,
    parse_support_callback,
    support_callback_replies,
)
from botcore.bot.reminder_input import refresh_reminder_reply
from botcore.bot.reminder_keys import ReminderCallback, parse_reminder_callback
from botcore.bot.reminder_menu import reminder_callback_reply
from botcore.bot.transport import TelegramReplyRejected, TelegramTransport, is_valid_update_id
from botcore.bot.usdt_price import resolve_price_reply
from botcore.bot.wallet_menu import refresh_recharge_reply
from botcore.middleware import MessageContext, plan_message_replies
from botcore.middleware.commands import is_known_command
from botcore.middleware.welcome import confirm_sent_keyboard, welcome_enabled
from botcore.models import (
    TelegramBot,
    TelegramBotGroup,
    TelegramBotUser,
    TelegramGroup,
    TelegramGroupMember,
    TelegramUpdateReceipt,
    TelegramUser,
)
from botcore.modules import module_enabled, module_snapshot
from botcore.private_notices.callbacks import NoticeCallback, notice_reply, parse_notice_callback
from botcore.private_notices.incoming import process_business_update


# Keep the component name used by existing runtime log readers.
logger = logging.getLogger("botcore.services.telegram")
REPLY_LEASE_DURATION = timedelta(minutes=2)
RECEIPT_RETENTION = timedelta(days=2)

MEMBER_MESSAGE_FIELDS = {
    "animation", "audio", "caption", "contact", "dice", "document", "game",
    "location", "photo", "poll", "sticker", "story", "text", "venue", "video",
    "video_note", "voice",
}


class TelegramReplyInProgress(RuntimeError):
    """其他工作单元持有回复发送权时，暂停推进该条更新的轮询 offset。"""


@dataclass(frozen=True)
class UpdateResult:
    """Summary of a persisted update and its confirmed replies."""

    user_id: int | None = None
    group_id: int | None = None
    replies_sent: int = 0
    command: str | None = None


@dataclass(frozen=True)
class MessageUpdate:
    """The message fields used by Bot processing and reply middleware."""

    message: dict[str, Any]
    sender: dict[str, Any]
    chat: dict[str, Any]
    chat_id: int
    text: str
    command: str | None
    command_target: str = ""
    for_other_bot: bool = False

    @property
    def private_user_id(self) -> int | None:
        user_id = self.sender.get("id")
        chat_id = self.chat.get("id")
        if (
            self.chat.get("type") != "private" or type(chat_id) is not int or chat_id != user_id
            or not is_valid_update_id(user_id) or self.sender.get("is_bot") is True
            or self.message.get("sender_chat")
        ):
            return None
        return user_id


class Reply(TypedDict):
    """A pending outgoing Telegram message stored on an update receipt."""

    chat_id: int
    text: str
    reply_markup: dict[str, Any] | None
    entities: NotRequired[list[dict[str, Any]]]
    price_request: NotRequired[dict[str, str]]
    price_888_request: NotRequired[str]
    edit_message_id: NotRequired[int]
    recharge_order_number: NotRequired[str]
    keyboard_parent_id: NotRequired[int]
    reminder_controls: NotRequired[bool]
    reminder_preview: NotRequired[str]
    reminder_detail: NotRequired[list[int]]


def _persist_user(
    data: dict[str, Any],
    bot: TelegramBot,
    *,
    private: bool = False,
    count_message: bool = True,
) -> tuple[TelegramUser, bool]:
    telegram_id = int(data["id"])
    defaults = {
        "username": data.get("username", ""),
        "first_name": data.get("first_name", ""),
        "last_name": data.get("last_name", ""),
        "language_code": data.get("language_code", ""),
        "is_bot": bool(data.get("is_bot", False)),
        "is_active": True,
    }
    user, _ = TelegramUser.objects.update_or_create(telegram_id=telegram_id, defaults=defaults)
    if count_message:
        TelegramUser.objects.filter(pk=user.pk).update(message_count=F("message_count") + 1)
    user.refresh_from_db()
    bot_user, _ = TelegramBotUser.objects.get_or_create(bot=bot, user=user)
    relation = TelegramBotUser.objects.filter(pk=bot_user.pk)
    relation_updates = {
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "language_code": user.language_code,
        "last_seen_at": timezone.now(),
    }
    if count_message:
        relation_updates["message_count"] = F("message_count") + 1
    relation.update(**relation_updates)
    # 首次私聊与计数、待发回复同事务。并发更新中只有成功翻转标记的那条可自动欢迎。
    first_private = (
        private and not bot_user.private_seen
        and relation.filter(private_seen=False).update(private_seen=True) == 1
    )
    return user, first_private


def _persist_group(chat: dict[str, Any], bot: TelegramBot) -> TelegramGroup | None:
    chat_type = chat.get("type")
    if chat_type not in {"group", "supergroup", "channel"}:
        return None
    details = {"title": chat.get("title", ""), "username": chat.get("username", ""), "group_type": chat_type}
    group, _ = TelegramGroup.objects.update_or_create(
        telegram_id=int(chat["id"]), defaults={**details, "is_active": True},
    )
    TelegramGroup.objects.filter(pk=group.pk).update(message_count=F("message_count") + 1)
    group.refresh_from_db()
    TelegramBotGroup.objects.update_or_create(
        bot=bot, group=group,
        defaults={**details, "message_count": F("message_count") + 1, "last_seen_at": timezone.now()},
        create_defaults={**details, "message_count": 1},
    )
    return group


def _persist_group_member(
    message: dict[str, Any],
    bot: TelegramBot,
    group: TelegramGroup | None,
    user: TelegramUser,
    sender: dict[str, Any],
) -> TelegramGroupMember | None:
    if not group or group.group_type not in {TelegramGroup.GroupType.GROUP, TelegramGroup.GroupType.SUPERGROUP}:
        return None
    if message.get("sender_chat") or "new_chat_members" in message or not MEMBER_MESSAGE_FIELDS.intersection(message):
        return None

    member, _ = TelegramGroupMember.objects.update_or_create(
        bot=bot,
        group=group,
        user=user,
        defaults={
            "username": sender.get("username", ""),
            "first_name": sender.get("first_name", ""),
            "last_name": sender.get("last_name", ""),
        },
    )
    TelegramGroupMember.objects.filter(pk=member.pk).update(message_count=F("message_count") + 1)
    member.refresh_from_db()
    return member


def _parse_message(update: dict[str, Any]) -> MessageUpdate | None:
    message = update.get("message") or {}
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    if not sender.get("id") or not chat.get("id"):
        return None
    text = (message.get("text") or "").strip()
    command = None
    target = ""
    if text.startswith("/") and not (chat.get("type") == "private" and is_id_share(message)):
        # 只有命令词内的 @ 指定机器人，处理器仍从原文读取区分大小写的参数。
        verb, mention, target = text.split(maxsplit=1)[0].lower().partition("@")
        if is_known_command(verb) and (not mention or (target and "@" not in target)):
            command = verb
    return MessageUpdate(message, sender, chat, int(chat["id"]), text, command, command_target=target)


def _capture_message(
    message: MessageUpdate, bot: TelegramBot, telegram_bot_id: int,
) -> tuple[UpdateResult, list[dict[str, Any]], TelegramUser]:
    private = message.private_user_id is not None and not message.for_other_bot
    user, first_private = _persist_user(message.sender, bot, private=private)
    group = _persist_group(message.chat, bot)
    _persist_group_member(message.message, bot, group, user, message.sender)

    if private and telegram_bot_id and MEMBER_MESSAGE_FIELDS.intersection(message.message):
        # 私聊证据与更新回执同事务记录，群聊活动和欢迎开关不影响已确认的身份。
        TelegramBotUser.objects.filter(bot=bot, user=user).exclude(
            private_telegram_bot_id=telegram_bot_id,
        ).update(private_telegram_bot_id=telegram_bot_id)

    welcome = welcome_enabled(bot)
    welcome_users = []
    if group and group.group_type in {TelegramGroup.GroupType.GROUP, TelegramGroup.GroupType.SUPERGROUP}:
        # 入群资料属于基础目录，既不依赖欢迎开关，也不构成发言或首次私聊。
        seen = set()
        for member in message.message.get("new_chat_members") or []:
            if not isinstance(member, dict) or member.get("is_bot") or not is_valid_update_id(member.get("id")):
                continue
            member_id = member["id"]
            if member_id in seen:
                continue
            seen.add(member_id)
            if member_id != user.telegram_id:
                _persist_user(member, bot, count_message=False)
            if welcome:
                welcome_users.append(member)
    elif welcome and first_private and not message.text.startswith("/"):
        welcome_users.append(message.sender)

    result = UpdateResult(
        user_id=user.telegram_id,
        group_id=group.telegram_id if group else None,
        command=message.command,
    )
    return result, welcome_users, user


def _plan_replies(
    message: MessageUpdate,
    bot: TelegramBot,
    welcome_users: list[dict[str, Any]],
    telegram_bot_id: int = 0,
    *,
    receipt_id: int | None = None,
    user: TelegramUser | None = None,
) -> list[Reply]:
    if message.for_other_bot:
        return []
    ctx = MessageContext(
        message=message, bot=bot, welcome_users=list(welcome_users), telegram_bot_id=telegram_bot_id,
        receipt_id=receipt_id, user=user,
    )
    plan_message_replies(ctx)
    return ctx.replies


def _get_update_receipt(
    bot: TelegramBot, telegram_bot_id: int, update_id: int,
) -> tuple[TelegramUpdateReceipt, bool]:
    # Telegram 更新最多保留一天，长时间空闲后可能复用更新编号。
    now = timezone.now()
    TelegramUpdateReceipt.objects.filter(bot=bot, created_at__lt=now - RECEIPT_RETENTION).filter(
        Q(send_lease_until__isnull=True) | Q(send_lease_until__lte=now),
    ).delete()
    return TelegramUpdateReceipt.objects.get_or_create(
        bot=bot, telegram_bot_id=telegram_bot_id, update_id=update_id,
    )


@transaction.atomic
def _record_update(
    message: MessageUpdate, bot: TelegramBot, telegram_bot_id: int, update_id: int,
) -> tuple[TelegramUpdateReceipt, UpdateResult]:
    if message.command == "/cdk" and message.private_user_id is not None and connection.features.has_select_for_update:
        # 与调账一致先锁机器人再锁用户。MySQL 插入回执会先持有机器人外键共享锁，
        # 若两次兑换都等到核销阶段才升为排他锁，可能互相等待。
        TelegramBot.objects.select_for_update().only("pk").get(pk=bot.pk)
    receipt, created = _get_update_receipt(bot, telegram_bot_id, update_id)
    if not created:
        if not receipt.pending_replies:
            return receipt, UpdateResult()
        group_id = message.chat_id if message.chat.get("type") in TelegramGroup.GroupType.values else None
        return receipt, UpdateResult(user_id=int(message.sender["id"]), group_id=group_id, command=message.command)

    result, welcome_users, user = _capture_message(message, bot, telegram_bot_id)
    # 私聊用户行已锁定。监听变更、客服任务和待发回复沿用更新回执事务。
    receipt.pending_replies = _plan_replies(
        message, bot, welcome_users, telegram_bot_id, receipt_id=receipt.pk, user=user,
    )
    if receipt.pending_replies:
        receipt.save(update_fields=["pending_replies"])
    return receipt, result


@transaction.atomic
def _record_button_callback(
    callback: ButtonCallback | SupportCallback | NoticeCallback | ReminderCallback,
    bot: TelegramBot, telegram_bot_id: int, update_id: int,
) -> TelegramUpdateReceipt:
    # 模块操作和待发回复一并提交，发送失败时只重试回复。
    if (
        isinstance(callback, ButtonCallback) and callback.shop_action
        and callback.shop_action.action == "commit" and connection.features.has_select_for_update
    ):
        # 订单也会锁机器人。写入带外键的回执前先取排他锁，避免两个买家同时升级共享锁。
        TelegramBot.objects.select_for_update().only("pk").get(pk=bot.pk)
    receipt, created = _get_update_receipt(bot, telegram_bot_id, update_id)
    if created:
        if isinstance(callback, NoticeCallback):
            receipt.pending_replies = [notice_reply(callback, bot, telegram_bot_id)]
        elif isinstance(callback, ReminderCallback):
            receipt.pending_replies = [reminder_callback_reply(callback, bot, telegram_bot_id)]
        elif isinstance(callback, SupportCallback):
            receipt.pending_replies = support_callback_replies(callback, bot, telegram_bot_id)
        else:
            receipt.pending_replies = module_replies(callback, bot, telegram_bot_id)
        if receipt.pending_replies:
            receipt.save(update_fields=["pending_replies"])
    return receipt


def _resolve_quote(reply: Reply) -> Reply:
    # 发送超时留下的查价请求重放时也必须复核，不能从回执绕过外部访问开关。
    if ("price_888_request" in reply and not module_enabled("price_888")) or (
        "price_request" in reply and not module_enabled("usdt_price")
    ):
        return {"chat_id": reply["chat_id"], "text": "行情查询已停用。", "reply_markup": None}
    if "price_888_request" in reply:
        return resolve_price_888_reply(reply)
    if "price_request" in reply:
        return resolve_price_reply(reply)
    return reply


def _send_reply(transport: TelegramTransport, reply: Reply) -> None:
    """菜单位置仅用于确认回执，不能作为 Bot API 的参数发送。"""
    outgoing = reply.copy()
    outgoing.pop("keyboard_parent_id", None)
    if "edit_message_id" in outgoing:
        message_id = outgoing.pop("edit_message_id")
        transport.edit_message_text(message_id=message_id, **outgoing)
    else:
        transport.send_message(**outgoing)


def _retry_receipt_write(write: Callable[[], object]) -> None:
    """只重试已结束事务的本地回执写入，发送请求始终在重试范围外。"""
    if connection.vendor != "sqlite" or connection.in_atomic_block:
        write()
        return
    deadline = time.monotonic() + 0.5
    for delay in (0.01, 0.02, 0.04, 0.08, 0.16, 0):
        try:
            write()
            return
        except OperationalError as error:
            # 共享缓存的表锁使用扩展错误码，低八位是 SQLite 主错误码。
            code = getattr(error.__cause__, "sqlite_errorcode", 0)
            if not isinstance(code, int) or (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            if not delay or time.monotonic() + delay > deadline:
                raise
            time.sleep(delay)


@transaction.atomic
def _confirm_reply(
    owned: QuerySet[TelegramUpdateReceipt], receipt: TelegramUpdateReceipt,
    remaining: list[Reply], sent: Reply | None,
) -> None:
    if not owned.update(pending_replies=remaining, send_lease_until=timezone.now() + REPLY_LEASE_DURATION):
        raise TelegramReplyInProgress("Reply lease expired before the outcome could be recorded")
    if sent is not None:
        confirm_sent_keyboard(receipt.bot_id, receipt.telegram_bot_id, sent)


def _send_pending_replies(receipt: TelegramUpdateReceipt, transport: TelegramTransport) -> int:
    if not receipt.pending_replies:
        return 0

    lease_id = uuid4()
    now = timezone.now()
    claimed = TelegramUpdateReceipt.objects.filter(pk=receipt.pk).filter(
        Q(send_lease_until__isnull=True) | Q(send_lease_until__lte=now),
    ).update(send_lease_id=lease_id, send_lease_until=now + REPLY_LEASE_DURATION)
    if not claimed:
        raise TelegramReplyInProgress("Another worker is sending replies for this update")

    owned = TelegramUpdateReceipt.objects.filter(pk=receipt.pk, send_lease_id=lease_id)
    replies_sent = 0
    try:
        # 获取租约后再读取，以便纳入并发重放已记录的发送进度。
        pending = owned.values_list("pending_replies", flat=True).get()
        for index, reply in enumerate(pending, start=1):
            # 取得发送租约后再查价，发送前固定报价和时间，超时重试保持相同内容。
            resolved = _resolve_quote(reply)
            if resolved is not reply:
                reply = resolved
                if not owned.update(
                    pending_replies=[reply, *pending[index:]], send_lease_until=timezone.now() + REPLY_LEASE_DURATION,
                ):
                    raise TelegramReplyInProgress("报价发送租约已失效")
            reply = refresh_recharge_reply(reply, receipt.bot_id, receipt.telegram_bot_id)
            reply = refresh_reminder_reply(reply, receipt.bot_id, receipt.telegram_bot_id)
            rejected_status = None
            try:
                _send_reply(transport, reply)
            except TelegramReplyRejected as exc:
                rejected_status = exc.status_code
            else:
                replies_sent += 1
            # Telegram 接收消息与本次写入之间若中断，只重发已保存的回复，业务操作由更新回执去重。
            _retry_receipt_write(partial(
                _confirm_reply, owned, receipt, pending[index:], reply if rejected_status is None else None,
            ))
            if rejected_status is not None:
                logger.error(
                    "bot.reply_rejected bot_id=%d http_status=%d Telegram 拒绝了这条回复。",
                    receipt.bot_id, rejected_status,
                )
    finally:
        _retry_receipt_write(partial(owned.update, send_lease_id=None, send_lease_until=None))
    return replies_sent


@module_snapshot()
def handle_update(
    update: dict[str, Any],
    transport: TelegramTransport,
    bot: TelegramBot | None = None,
) -> UpdateResult:
    """记录消息或按钮的处理结果，并续发尚未确认的回复。"""
    if not module_enabled("telegram"):
        return UpdateResult()
    if "business_connection" in update or "business_message" in update:
        update_id = update.get("update_id")
        if not is_valid_update_id(update_id):
            raise ValueError("无效的 Telegram 更新编号")
        bot = bot or TelegramBot.load_default()
        telegram_bot_id = _public_bot_id(transport)
        with transaction.atomic():
            _, created = _get_update_receipt(bot, telegram_bot_id, update_id)
            if created:
                process_business_update(bot, telegram_bot_id, update)
        return UpdateResult()

    callback = (
        parse_button_callback(update) or parse_support_callback(update)
        or parse_notice_callback(update) or parse_reminder_callback(update)
    )
    if callback is not None:
        update_id = update.get("update_id")
        if not is_valid_update_id(update_id):
            raise ValueError("Invalid Telegram update identifier")
        bot = bot or TelegramBot.load_default()
        receipt = _record_button_callback(callback, bot, _public_bot_id(transport), update_id)
        try:
            transport.answer_callback_query(callback.callback_id)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("bot.callback_answer_failed bot_id=%d error_type=%s", bot.pk, type(exc).__name__)
        user_id = callback.admin_chat_id if isinstance(callback, SupportCallback) else callback.sender["id"]
        return UpdateResult(
            user_id=user_id,
            replies_sent=_send_pending_replies(receipt, transport),
        )

    message = _parse_message(update)
    if message is None:
        return UpdateResult()

    bot = bot or TelegramBot.load_default()
    username = bot.username.strip().removeprefix("@").lower()
    if message.command_target and username and message.command_target != username:
        # 保留公开的用户和群组发言记录，跳过本机器人的命令、欢迎及草稿处理。
        message = replace(message, command=None, for_other_bot=True)
    update_id = update.get("update_id")
    if update_id is None:
        # 本地调用方无需完整的更新封装，也能单独执行消息处理。
        with transaction.atomic():
            result, welcome_users, _ = _capture_message(message, bot, _public_bot_id(transport))
            replies = _plan_replies(message, bot, welcome_users)
        for reply in replies:
            reply = _resolve_quote(reply)
            telegram_bot_id = _public_bot_id(transport)
            reply = refresh_recharge_reply(reply, bot.pk, telegram_bot_id)
            _send_reply(transport, reply)
            confirm_sent_keyboard(bot.pk, telegram_bot_id, reply)
        return replace(result, replies_sent=len(replies))
    if not is_valid_update_id(update_id):
        raise ValueError("Invalid Telegram update identifier")

    receipt, result = _record_update(message, bot, _public_bot_id(transport), update_id)
    return replace(result, replies_sent=_send_pending_replies(receipt, transport))


def _public_bot_id(transport: TelegramTransport) -> int:
    bot_id = getattr(transport, "telegram_bot_id", 0)
    return bot_id if is_valid_update_id(bot_id) else 0
