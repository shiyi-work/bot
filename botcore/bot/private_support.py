"""为 Telegram 私聊分派客服转发、回复和实时地址查询。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.db.models import F, QuerySet
from django.utils import timezone

from botcore.bot.bark_menu import BARK_HELP, bark_setup_input_reply, contains_bark_input
from botcore.bot.button_layout import keyboard_parent
from botcore.bot.button_presets import MONITOR_SHORTCUTS, PRICE_888_SHORTCUTS, button_enabled
from botcore.bot.cdk_input import contains_cdk
from botcore.bot.id_query import SELECTION_FIELDS, is_id_share, shared_id_reply
from botcore.bot.recharge_drafts import recharge_drafts
from botcore.bot.recharge_input import recharge_input_reply
from botcore.bot.reminder_keys import PREFIX as REMINDER_PREFIX
from botcore.bot.support_config import support_admin_ids
from botcore.bot.transport import is_valid_update_id
from botcore.bot.tron_subscription_menu import subscription_message_replies
from botcore.models import (
    BarkSetupDraft,
    PrivateSupportTask,
    ReminderDraft,
    SupportReplyDraft,
    SupportReplyLink,
    TelegramBot,
    TelegramBotButton,
    TelegramUser,
    TronSubscriptionDraft,
)
from botcore.modules import module_enabled
from botcore.tron.addresses import is_valid_tron_address

if TYPE_CHECKING:
    from botcore.bot.updates import MessageUpdate, Reply


SUPPORT_CALLBACK_PATTERN = re.compile(r"support:reply:([0-9a-f]{32})")
ADDRESS_SHAPE = re.compile(r"T[A-Za-z0-9]{33}")
REPLY_DRAFT_DURATION = timedelta(minutes=10)
MEDIA_FIELDS = ("photo", "video", "animation", "sticker", "document", "voice", "video_note", "audio")
REPLY_LINK_UNAVAILABLE = "这条客服消息无法回复，请引用仍然有效的客服转发消息。"


@dataclass(frozen=True)
class SupportCallback:
    """一次绑定到管理员私聊和实际转发消息的回复按钮点击。"""

    callback_id: str
    admin_chat_id: int
    admin_message_id: int
    reference: UUID


def parse_support_callback(update: dict[str, Any]) -> SupportCallback | None:
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    callback_id = query.get("id")
    data = query.get("data")
    sender = query.get("from")
    message = query.get("message")
    if (
        not isinstance(callback_id, str) or not callback_id or not isinstance(data, str)
        or not isinstance(sender, dict) or not isinstance(message, dict) or sender.get("is_bot") is True
    ):
        return None
    match = SUPPORT_CALLBACK_PATTERN.fullmatch(data)
    chat = message.get("chat")
    if match is None or not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    chat_id = chat.get("id")
    message_id = message.get("message_id")
    if (
        not is_valid_update_id(chat_id) or not is_valid_update_id(sender.get("id"))
        or chat_id != sender["id"] or not is_valid_update_id(message_id)
    ):
        return None
    return SupportCallback(callback_id, chat_id, message_id, UUID(hex=match[1]))


def _active_links(bot_id: int, telegram_bot_id: int, admin_chat_id: int) -> QuerySet[SupportReplyLink]:
    return SupportReplyLink.objects.filter(
        bot_id=bot_id,
        telegram_bot_id=telegram_bot_id,
        admin_chat_id=admin_chat_id,
        expires_at__gt=timezone.now(),
        forward_task__bot_id=bot_id,
        forward_task__telegram_bot_id=telegram_bot_id,
        forward_task__kind=PrivateSupportTask.Kind.FORWARD,
        forward_task__status=PrivateSupportTask.Status.SENT,
        forward_task__chat_id=admin_chat_id,
        user_chat_id__gt=0,
        user_chat_id=F("forward_task__actor_chat_id"),
        user_message_id__gt=0,
        user_message_id=F("forward_task__source_message_id"),
    )


def _reply(chat_id: int, text: str) -> list[Reply]:
    return [{"chat_id": chat_id, "text": text, "reply_markup": None}]


def _subscription_drafts(bot_id: int, telegram_bot_id: int, chat_id: int) -> QuerySet[TronSubscriptionDraft]:
    return TronSubscriptionDraft.objects.filter(
        bot_id=bot_id, telegram_bot_id=telegram_bot_id, telegram_user_id=chat_id,
    )


def support_callback_replies(
    callback: SupportCallback, bot: TelegramBot, telegram_bot_id: int,
) -> list[Reply]:
    admin_chat_id = callback.admin_chat_id
    if not module_enabled("support"):
        return _reply(admin_chat_id, "私聊客服已停用。")
    if admin_chat_id not in support_admin_ids(bot.pk, telegram_bot_id):
        return []

    # 私聊消息处理先写同一用户行，避免同一管理员的回复草稿和实际发送交错。
    TelegramUser.objects.select_for_update().get_or_create(telegram_id=admin_chat_id)
    link = _active_links(bot.pk, telegram_bot_id, admin_chat_id).filter(
        admin_message_id=callback.admin_message_id, forward_task__reference=callback.reference,
    ).first()
    if link is None:
        return _reply(admin_chat_id, REPLY_LINK_UNAVAILABLE)

    _subscription_drafts(bot.pk, telegram_bot_id, admin_chat_id).delete()
    recharge_drafts(bot.pk, telegram_bot_id, admin_chat_id).delete()
    SupportReplyDraft.objects.update_or_create(
        bot=bot, telegram_bot_id=telegram_bot_id, admin_chat_id=admin_chat_id,
        defaults={"link": link, "expires_at": min(link.expires_at, timezone.now() + REPLY_DRAFT_DURATION)},
    )
    return _reply(admin_chat_id, "请发送一条客服回复。发送 /cancel 可取消。")


def _content_type(message: dict[str, Any], text: str) -> str | None:
    if message.get("has_protected_content") is True:
        return None
    for field in MEDIA_FIELDS:
        if message.get(field):
            return field
    return "text" if text else None


def _display_label(sender: dict[str, Any]) -> str:
    names = (sender.get("first_name"), sender.get("last_name"))
    label = " ".join(name for name in names if isinstance(name, str))
    printable = "".join(character if character.isprintable() else " " for character in label)
    return " ".join(printable.split())[:128]


@dataclass(frozen=True)
class PrivateSupportMessage:
    bot_id: int
    telegram_bot_id: int
    receipt_id: int
    chat_id: int
    source_message_id: int | None
    content_type: str | None

    def drafts(self) -> QuerySet[SupportReplyDraft]:
        return SupportReplyDraft.objects.filter(
            bot_id=self.bot_id, telegram_bot_id=self.telegram_bot_id, admin_chat_id=self.chat_id,
        )

    def enqueue(
        self,
        kind: PrivateSupportTask.Kind,
        chat_id: int,
        payload: dict[str, str],
        *,
        target_message_id: int | None = None,
    ) -> None:
        PrivateSupportTask.objects.get_or_create(
            bot_id=self.bot_id, telegram_bot_id=self.telegram_bot_id, receipt_id=self.receipt_id,
            kind=kind, chat_id=chat_id,
            defaults={
                "actor_chat_id": self.chat_id,
                "source_message_id": self.source_message_id,
                "target_message_id": target_message_id,
                "payload": payload,
            },
        )

    def send_to_user(self, link: SupportReplyLink) -> list[Reply]:
        if self.content_type is None or self.source_message_id is None:
            return _reply(self.chat_id, "这条消息无法转交，请发送可复制的文字或媒体。")
        self.enqueue(
            PrivateSupportTask.Kind.REPLY, link.user_chat_id, {"content_type": self.content_type},
            target_message_id=link.user_message_id,
        )
        self.drafts().delete()
        return _reply(self.chat_id, "客服回复已加入发送队列。")


def _admin_reply(
    message: MessageUpdate, support: PrivateSupportMessage, allowed: bool, *, enabled: bool,
) -> list[Reply] | None:
    quote = message.message.get("reply_to_message")
    quoted_id = quote.get("message_id") if isinstance(quote, dict) else None
    drafts = support.drafts()
    if not allowed:
        was_support_quote = is_valid_update_id(quoted_id) and SupportReplyLink.objects.filter(
            bot_id=support.bot_id, telegram_bot_id=support.telegram_bot_id, admin_chat_id=support.chat_id,
            admin_message_id=quoted_id,
        ).exists()
        if not enabled:
            # 普通引用仍可继续输入充值金额或查询地址。保留客服草稿，避免回复被其他功能消费。
            if was_support_quote or drafts.filter(expires_at__gt=timezone.now()).exists():
                return _reply(support.chat_id, "私聊客服已停用，发送 /cancel 可取消回复。")
            return None
        deleted, _ = drafts.delete()
        if was_support_quote or deleted:
            return _reply(support.chat_id, REPLY_LINK_UNAVAILABLE)
        return None

    links = _active_links(support.bot_id, support.telegram_bot_id, support.chat_id)
    if quote is not None:
        link = links.filter(admin_message_id=quoted_id).first() if is_valid_update_id(quoted_id) else None
        return support.send_to_user(link) if link is not None else _reply(support.chat_id, REPLY_LINK_UNAVAILABLE)

    draft = drafts.first()
    if draft is None:
        return None
    # 旧版本可能已保存两份草稿，不能猜测未引用消息要发给谁。
    deleted, _ = _subscription_drafts(support.bot_id, support.telegram_bot_id, support.chat_id).delete()
    if deleted:
        draft.delete()
        return _reply(support.chat_id, "存在两项待处理的输入，请重新选择客服回复或地址监听。")
    link = links.filter(pk=draft.link_id).first() if draft.expires_at > timezone.now() else None
    if link is None:
        draft.delete()
        return _reply(support.chat_id, REPLY_LINK_UNAVAILABLE)
    return support.send_to_user(link)


def _fallback_reply(
    message: MessageUpdate, support: PrivateSupportMessage, text: str, admins: tuple[int, ...],
) -> list[Reply] | None:
    if support.content_type is None or support.source_message_id is None:
        return None
    if support.content_type == "text" and ADDRESS_SHAPE.fullmatch(text):
        if not module_enabled("tron"):
            return _reply(support.chat_id, "地址查询已停用。")
        if not is_valid_tron_address(text):
            return _reply(support.chat_id, "请输入有效的 TRON 地址。")
        support.enqueue(PrivateSupportTask.Kind.LOOKUP, support.chat_id, {"address": text})
        return []

    if not module_enabled("support") or support.chat_id in admins:
        return None
    if not admins:
        return _reply(support.chat_id, "当前机器人暂未配置客服，请使用 /start 查看可用功能。")

    username = message.sender.get("username")
    payload = {
        "content_type": support.content_type,
        "label": _display_label(message.sender),
        "username": username if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", username) else "",
    }
    for admin_chat_id in admins:
        support.enqueue(PrivateSupportTask.Kind.FORWARD, admin_chat_id, payload)
    return _reply(support.chat_id, "已收到你的消息，正在转交客服。")


def private_message_replies(
    message: MessageUpdate, bot: TelegramBot, telegram_bot_id: int,
    receipt_id: int | None, user: TelegramUser | None,
) -> list[Reply] | None:
    """按私聊输入的优先级分派，任务写入与更新回执同事务。"""
    from botcore.bot.button_modules import keyboard_button_replies, match_keyboard_button

    chat_id = message.private_user_id
    if chat_id is None:
        return None
    if message.command in {"/notify", "/notifications", "/cdk", "/reminders"}:
        return None
    if contains_cdk(message.message):
        return _reply(chat_id, "请在私聊中直接发送 /cdk 和完整兑换码，请勿转发或附在图片说明中。")
    # 误粘、转发或媒体说明中的配置命令也不能进入客服复制和地址备注。
    if any(
        isinstance(value, str) and re.search(r"/notify(?:@|\s|$)", value, re.IGNORECASE)
        for value in (message.message.get("text"), message.message.get("caption"))
    ):
        return _reply(chat_id, "请本人在私聊中直接发送 /notify 设置通知，勿转发绑定信息。")
    if message.command == "/bark":
        return None
    if setup_reply := bark_setup_input_reply(message, bot, telegram_bot_id):
        return [setup_reply]
    if contains_bark_input(message.message):
        return _reply(chat_id, BARK_HELP if module_enabled("bark") else "Bark 通知已停用。")
    shared = is_id_share(message.message)
    if shared and (not module_enabled("id_query") or (
        any(field in message.message for field in SELECTION_FIELDS) and not module_enabled("buttons")
    )):
        # 转发来源和原生选择结果不能在关闭 ID 查询后落入客服或其他草稿。
        return _reply(chat_id, "此功能已停用。")
    if receipt_id is None or user is None or not is_valid_update_id(telegram_bot_id):
        if shared:
            return [shared_id_reply(bot, chat_id, message.message)] if bot.enabled else None
        return keyboard_button_replies(message, bot, telegram_bot_id, match_keyboard_button(message, bot))

    raw_text = message.message.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    drafts = recharge_drafts(bot.pk, telegram_bot_id, chat_id)
    if text.startswith("/") and not shared:
        recharge_cancelled = 0
        bark_cancelled = 0
        if message.command in {"/start", "/cancel"}:
            recharge_cancelled, _ = drafts.delete()
            reminder_cancelled, _ = ReminderDraft.objects.filter(
                account__bot=bot, account__telegram_bot_id=telegram_bot_id, account__user=user,
            ).delete()
            bark_cancelled, _ = BarkSetupDraft.objects.filter(
                bot=bot, telegram_bot_id=telegram_bot_id, user__telegram_id=chat_id,
            ).delete()
            deleted, _ = SupportReplyDraft.objects.filter(
                bot=bot, telegram_bot_id=telegram_bot_id, admin_chat_id=chat_id,
            ).delete()
        replies = subscription_message_replies(message, bot, telegram_bot_id, user)
        if message.command == "/cancel":
            notices: list[str] = []
            if reminder_cancelled:
                notices.append(f"{REMINDER_PREFIX} 已取消提醒输入。")
            if recharge_cancelled:
                notices.append("已取消金额输入。已创建的充值订单不受影响。")
            if replies:
                notices.extend(
                    reply["text"] for reply in replies if reply.get("text")
                )
            if deleted:
                notices.append("已取消客服回复。")
            if bark_cancelled:
                notices.append("已取消 Bark 设备设置。")
            if notices:
                return _reply(chat_id, "\n".join(notices))
            return _reply(chat_id, "当前没有可取消的输入。")
        return replies

    if not TelegramBot.objects.filter(pk=bot.pk, enabled=True).exists():
        drafts.delete()
        return subscription_message_replies(message, bot, telegram_bot_id, user)

    # 原生选择器回执是服务消息，不能复制给客服用户，也不消耗已打开的回复草稿。
    if any(field in message.message for field in SELECTION_FIELDS):
        return [shared_id_reply(bot, chat_id, message.message)]

    source_message_id = message.message.get("message_id")
    support = PrivateSupportMessage(
        bot.pk, telegram_bot_id, receipt_id, chat_id,
        source_message_id if is_valid_update_id(source_message_id) else None,
        _content_type(message.message, text),
    )
    support_enabled = module_enabled("support")
    admins = support_admin_ids(bot.pk, telegram_bot_id) if support_enabled else ()
    replies = _admin_reply(message, support, chat_id in admins, enabled=support_enabled)
    if replies is not None:
        return replies
    if shared:
        # 转发的命令、金额、地址和按键文字都不是用户的主动输入。
        if drafts.filter(expires_at__gt=timezone.now()).exists():
            return _reply(chat_id, "请直接输入充值金额，或发送 /cancel 取消输入。")
        return [shared_id_reply(bot, chat_id, message.message)]
    button = match_keyboard_button(message, bot) if support.content_type == "text" else None
    if button and (
        not button_enabled(button.module)
        or (button.module == TelegramBotButton.Module.WELCOME and not button.bot.welcome_enabled)
    ):
        # 旧键盘文字不是监听备注或阈值，单机停用时也应在草稿分派前拦住。
        return _reply(chat_id, "此功能已停用。")
    if raw_text == TelegramBotButton.BACK_TEXT and keyboard_parent(bot, chat_id):
        return keyboard_button_replies(message, bot, telegram_bot_id, button)
    # 当前键盘上的直达键允许切换监听操作，避免将按键文字保存为地址备注。
    if (
        button and (button.module in MONITOR_SHORTCUTS or button.module in PRICE_888_SHORTCUTS)
        and button.parent_id == keyboard_parent(bot, chat_id)
    ):
        return keyboard_button_replies(message, bot, telegram_bot_id, button)
    replies = subscription_message_replies(message, bot, telegram_bot_id, user)
    if replies is None and support.content_type == "text":
        replies = keyboard_button_replies(message, bot, telegram_bot_id, button)
    if replies is not None:
        return replies
    recharge = recharge_input_reply(message, bot.pk, telegram_bot_id)
    return [recharge] if recharge is not None else _fallback_reply(message, support, text, admins)
