"""限时私聊输入。提醒正文仅在草稿或计划内加密保存，发送时才按归属读取。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.utils import timezone

from botcore.bot.bark_menu import contains_bark_input
from botcore.bot.cdk_input import contains_cdk
from botcore.bot.id_query import is_id_share
from botcore.bot.reminder_keys import PREFIX, STALE, ReminderCallback, key, reminder_reply
from botcore.bot.transport import is_valid_update_id
from botcore.commerce.models import ShopRechargeDraft
from botcore.commerce.services import ShopOwner
from botcore.crypto import decrypt_text, encrypt_text
from botcore.models import BarkSetupDraft, SupportReplyDraft, TelegramBot, TronSubscriptionDraft
from botcore.modules import module_revision
from botcore.subscriptions.draft_models import ReminderDraft
from botcore.subscriptions.reminder_models import ReminderPlan
from botcore.subscriptions.reminders import ReminderError, create_reminder, edit_reminder, lock_account, reminder_state
from botcore.tron.telegram_message import telegram_text_length

if TYPE_CHECKING:
    from botcore.bot.updates import Reply
    from botcore.middleware.base import MessageContext


BEIJING = ZoneInfo("Asia/Shanghai")
EXAMPLES = {
    "once": "2030-12-31 18:30 提醒内容",
    "daily": "08:30 提醒内容",
    "weekly": "周一 08:30 提醒内容",
}
WEEKDAYS = "一二三四五六日"
PROMPT = f"{PREFIX} 请回复这条提示"
DRAFT_DURATION = timedelta(minutes=10)


def purge_reminder_drafts() -> int:
    """到期清除正文，保留输入标记，拦住未正确引用原提示的迟到输入。"""
    return ReminderDraft.objects.filter(expires_at__lte=timezone.now()).exclude(
        text_ciphertext="",
    ).update(text_ciphertext="", next_at=None)


def local_time(value: datetime) -> str:
    return value.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M")


def schedule_label(kind: str, next_at: datetime) -> str:
    local = next_at.astimezone(BEIJING)
    if kind == "once":
        return f"一次 · {local_time(local)}"
    if kind == "daily":
        return f"每日 {local:%H:%M}"
    return f"每周{WEEKDAYS[local.weekday()]} {local:%H:%M}"


def parse_schedule(kind: str, value: str, now: datetime) -> tuple[datetime, str]:
    """按北京时间计算下一次未来时刻，确认时不将已过去的时间自动挪到次日。"""
    local = now.astimezone(BEIJING)
    day = local.date()
    if kind == "once":
        date, value = value.split(maxsplit=1)
        day = datetime.strptime(date, "%Y-%m-%d").date()
    elif kind == "weekly":
        weekday, value = value.split(maxsplit=1)
        match = re.fullmatch(r"(?:星期|周)?([一二三四五六日天1-7])", weekday)
        if not match:
            raise ValueError
        name = match[1].replace("天", "日")
        number = int(name) - 1 if name.isdigit() else WEEKDAYS.index(name)
        day += timedelta(days=(number - local.weekday()) % 7)
    clock, text = value.split(maxsplit=1)
    if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}", clock) or not 1 <= len(text) <= 1000:
        raise ValueError
    when = datetime.combine(day, datetime.strptime(clock, "%H:%M").time(), BEIJING)
    if when <= local:
        if kind == "once":
            raise ValueError
        when += timedelta(days=1 if kind == "daily" else 7)
    return when, text


def _prompt(draft: ReminderDraft, *, retry: bool = False) -> Reply:
    guidance = "输入无效。请使用未来时间和 1 到 1000 字纯文本。\n" if retry else ""
    return {
        "chat_id": draft.account.user.telegram_id,
        "text": (
            f"{PROMPT}\n{guidance}{ReminderPlan.Kind(draft.kind).label} · 北京时间\n"
            f"按此格式发送一条消息：{EXAMPLES[draft.kind]}\n"
            "仅限本人直接回复，请勿转发或输入密钥。10 分钟内确认，发送 /cancel 取消。\n"
            f"#{draft.nonce.hex}"
        ),
        "reply_markup": {"force_reply": True, "input_field_placeholder": EXAMPLES[draft.kind]},
    }


def begin_input(callback: ReminderCallback, term, module_versions: dict) -> Reply:
    account = term.account
    user_id = callback.sender["id"]
    scope = {"bot_id": account.bot_id, "telegram_bot_id": account.telegram_bot_id, "expires_at__gt": timezone.now()}
    if (
        SupportReplyDraft.objects.filter(**scope, admin_chat_id=user_id).exists()
        or TronSubscriptionDraft.objects.filter(**scope, telegram_user_id=user_id).exists()
        or ShopRechargeDraft.objects.filter(**scope, telegram_user_id=user_id).exists()
        or BarkSetupDraft.objects.filter(**scope, user_id=account.user_id, activated=True).exists()
    ):
        return reminder_reply(user_id, "另有待处理的输入，请先发送 /cancel 取消，再重新选择提醒。")
    draft, _ = ReminderDraft.objects.update_or_create(
        account_id=callback.account_id,
        defaults={
            "term": term, "kind": callback.action, "module_versions": module_versions,
            "expires_at": min(timezone.now() + DRAFT_DURATION, term.subscription_expires_at),
            "plan_id": callback.item or None, "plan_version": callback.version or None,
            "nonce": uuid4(), "text_ciphertext": "", "next_at": None,
        },
    )
    return _prompt(draft)


def _drafts(owner: ShopOwner):
    return ReminderDraft.objects.filter(**owner.related_account_scope)


def _locked_draft(owner: ShopOwner) -> ReminderDraft | None:
    # 与新建输入和计划更新一样先锁账户，普通私聊没有草稿时避免锁定商城账户。
    account_id = _drafts(owner).values_list("account_id", flat=True).first()
    if account_id is None:
        return None
    lock_account(account_id)
    return ReminderDraft.objects.select_for_update().filter(account_id=account_id).first()


def _valid(draft: ReminderDraft) -> bool:
    revisions = module_revision("telegram", "subscriptions")
    if not revisions or dict(revisions) != draft.module_versions or draft.expires_at <= timezone.now():
        return False
    state = reminder_state(draft.account_id, draft.term.service_id)
    return bool(state.term and state.term.pk == draft.term_id and _current_plan(draft))


def _current_plan(draft: ReminderDraft) -> bool:
    if draft.plan_id is None:
        return True
    return ReminderPlan.objects.filter(
        account_id=draft.account_id, service_id=draft.term.service_id, pk=draft.plan_id,
        version=draft.plan_version, status__in=["active", "paused"],
    ).exists()


def _content(draft: ReminderDraft) -> str:
    value = decrypt_text(draft.text_ciphertext)
    return value[1:] if value.startswith(">") else ""


def confirm_input(owner: ShopOwner, callback: ReminderCallback) -> Reply:
    draft = _locked_draft(owner)
    if not draft or draft.nonce != callback.nonce or not draft.next_at:
        return reminder_reply(owner.telegram_user_id, STALE)
    if callback.action == "cancel":
        draft.delete()
        return reminder_reply(owner.telegram_user_id, "已取消编辑，原计划不变。")
    if not _valid(draft) or not (text := _content(draft)) or draft.next_at <= timezone.now():
        draft.delete()
        return reminder_reply(owner.telegram_user_id, STALE)
    account, service = draft.account_id, draft.term.service_id
    args = {"kind": draft.kind, "next_at": draft.next_at, "text": text, "expected_term_id": draft.term_id}
    if draft.plan_id:
        plan = edit_reminder(account, service, draft.plan_id, version=draft.plan_version, **args)
        outcome = "已修改"
    else:
        plan = create_reminder(account, service, request_id=draft.nonce, **args)
        outcome = "已创建"
    draft.delete()
    label = schedule_label(plan.kind, plan.next_at)
    return reminder_reply(owner.telegram_user_id, f"{outcome}提醒 #{plan.pk} · {label}（北京时间）", [
        [key("查看提醒", "show", account, service, plan.pk), key("返回提醒列表", "list", account, service, 1)],
    ])


def _matches_prompt(quote: dict, owner: ShopOwner, draft: ReminderDraft) -> bool:
    author = quote.get("from")
    text = quote.get("text")
    return bool(
        isinstance(author, dict) and author.get("id") == owner.telegram_bot_id and author.get("is_bot") is True
        and isinstance(text, str) and text.startswith(PROMPT) and text.endswith(f"\n#{draft.nonce.hex}")
    )


def _input_reply(context: MessageContext, owner: ShopOwner, quote: dict, draft: ReminderDraft) -> Reply:
    user_id = owner.telegram_user_id
    if not _valid(draft):
        draft.delete()
        return reminder_reply(user_id, STALE)
    if draft.next_at or not _matches_prompt(quote, owner, draft):
        return reminder_reply(user_id, "请直接回复最新的输入提示，或发送 /cancel 退出。")
    message = context.message
    if (
        is_id_share(message.message) or not message.text or message.text.startswith("/")
        or contains_cdk(message.message) or contains_bark_input(message.message)
        or re.search(r"/(?:notify|cdk)(?:@|\s|$)", message.text, re.IGNORECASE)
        or "\x00" in message.text
    ):
        return _prompt(draft, retry=True)
    try:
        when, text = parse_schedule(draft.kind, message.text, timezone.now())
    except (ValueError, OverflowError):
        return _prompt(draft, retry=True)
    draft.next_at = when
    draft.text_ciphertext = encrypt_text(">" + text)
    draft.nonce = uuid4()
    draft.save(update_fields=["nonce", "next_at", "text_ciphertext"])
    reply = reminder_reply(
        user_id,
        f"请确认\n{schedule_label(draft.kind, when)}\n下次计划时间（北京时间）：{local_time(when)}"
        "\n仅在订阅有效时发送，错过不补发。",
        [[{"text": "确认保存", "callback_data": f"rm:save:{draft.nonce.hex}"},
          {"text": "取消编辑", "callback_data": f"rm:cancel:{draft.nonce.hex}"}]],
    )
    reply["reminder_preview"] = draft.nonce.hex
    return reply


def _marked(message: dict) -> bool:
    return any(
        isinstance(value, str) and (PREFIX in value or re.search(r"/reminders(?:@|\s|$)", value, re.IGNORECASE))
        for value in (message.get("text"), message.get("caption"))
    )


def reminder_input(context: MessageContext) -> bool:
    """早于命令、客服和其他草稿识别提醒内容，包括已撤销提示的迟到回复。"""
    message = context.message
    raw = message.message
    quote = raw.get("reply_to_message")
    quote = quote if isinstance(quote, dict) else {}
    marked = (
        (message.command != "/reminders" and _marked(raw)) or _marked(quote)
        or (isinstance(raw.get("quote"), dict) and _marked(raw["quote"]))
    )
    user_id = message.private_user_id
    if not user_id or not context.receipt_id or not is_valid_update_id(context.telegram_bot_id):
        return marked
    if not marked and message.command in {"/start", "/cancel"}:
        # 未引用提示的统一取消还要一并撤销其它等待输入，交给原私聊分派处理。
        return False
    owner = ShopOwner(context.bot.pk, context.telegram_bot_id, user_id)
    draft = _locked_draft(owner)
    if not draft:
        if marked:
            context.replies.append(reminder_reply(user_id, STALE))
        return marked
    if message.command == "/cancel" and _matches_prompt(quote, owner, draft):
        draft.delete()
        context.replies.append(reminder_reply(user_id, "已取消提醒输入。"))
        return True
    if not marked and message.command and (
        message.command == "/reminders" or draft.expires_at <= timezone.now()
    ):
        # 过期输入仅保护迟到正文和提示引用，不能吞掉独立发起的命令。
        draft.delete()
        return False
    try:
        reply = _input_reply(context, owner, quote, draft)
    except ReminderError:
        reply = reminder_reply(user_id, STALE)
    context.replies.append(reply)
    return True


def refresh_reminder_reply(reply: Reply, bot_id: int, telegram_bot_id: int) -> Reply:
    """回执只保存引用。超时重发仍需检查模块、机器人、买家与正文版本。"""
    nonce, detail = reply.get("reminder_preview"), reply.get("reminder_detail")
    if not nonce and not detail and not reply.get("reminder_controls"):
        return reply
    user_id = reply["chat_id"]
    owner = ShopOwner(bot_id, telegram_bot_id, user_id)
    text = ""
    revisions = module_revision("telegram", "subscriptions")
    if not revisions:
        return reminder_reply(user_id, "订阅服务已停用。")
    rendered = reply.copy()
    rendered.pop("reminder_controls", None)
    if not nonce and not detail:
        if not TelegramBot.objects.filter(pk=bot_id, telegram_id=telegram_bot_id, enabled=True).exists():
            return reminder_reply(user_id, STALE)
        return rendered
    if nonce:
        draft = _drafts(owner).filter(
            nonce=nonce, account__bot__enabled=True, account__bot__telegram_id=telegram_bot_id,
            account__user__is_active=True, account__user__is_bot=False,
        ).first()
        if (
            draft and draft.expires_at > timezone.now() and draft.module_versions == dict(revisions)
            and _current_plan(draft)
        ):
            text = _content(draft)
    elif detail:
        plan_id, version = detail
        plan = ReminderPlan.objects.filter(
            **owner.related_account_scope, pk=plan_id, version=version,
            account__bot__enabled=True, account__bot__telegram_id=telegram_bot_id,
            account__user__is_active=True, account__user__is_bot=False,
        ).exclude(status="deleted").first()
        if plan:
            text = plan.text
    if not text:
        return reminder_reply(user_id, STALE)
    rendered.pop("reminder_preview", None)
    rendered.pop("reminder_detail", None)
    # 明文使用 Telegram 实体显示，不让链接或命令在预览中被二次识别。
    rendered["text"] += "\n\n内容："
    rendered["entities"] = [{
        "type": "code", "offset": telegram_text_length(rendered["text"]), "length": telegram_text_length(text),
    }]
    rendered["text"] += text
    return rendered
