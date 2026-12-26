"""商城、钱包和订单的私聊分页与消息格式。"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from django.utils import timezone

from botcore.tron.address_lookup import telegram_text_length

if TYPE_CHECKING:
    from botcore.bot.updates import Reply
    from botcore.commerce.models import ShopOrder


PAGE_SIZE = 6
MAX_PAGE = 9999
MISSING_IDENTITY = "暂未确认机器人的 Telegram 身份，请稍后重试。"


def product_label(value: str) -> str:
    printable = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(printable.split()) or "未命名商品"


def subscription_time(value: datetime) -> str:
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S %z")


def subscription_term(days: int, quantity: int) -> str:
    return f"每份 {days} 天 × {quantity} 份，共 {days * quantity} 天"


def order_subscription_text(order: ShopOrder) -> str:
    """只展示本订单购买的时段，之后的续订不改写旧回执。"""
    if order.status == "pending":
        hold = order.hold
        if hold.status == "manual":
            return f"已转人工核实，原款继续冻结。转人工时间：{subscription_time(hold.manual_at)}"
        return f"正在核实开通，暂未扣款。自动核实截止：{subscription_time(hold.deadline)}"
    if order.status == "failed":
        return "已确认未开通，冻结已解除，未扣款。"
    limit = f"\n本单提醒额度：{order.reminder_limit} 条" if order.reminder_limit else ""
    return (
        f"订阅时长：{subscription_term(order.subscription_days, order.quantity)}\n"
        f"本单生效：{subscription_time(order.subscription_starts_at)}\n"
        f"本单到期：{subscription_time(order.subscription_expires_at)}{limit}"
    )


def read_page(queryset, page: int) -> tuple[list, bool]:
    start = (page - 1) * PAGE_SIZE
    entries = list(queryset[start:start + PAGE_SIZE + 1])
    return entries[:PAGE_SIZE], len(entries) > PAGE_SIZE


def menu_reply(
    chat_id: int, text: str, rows: list[list[dict[str, str]]] | None = None, *, codes: tuple[str, ...] = (),
) -> Reply:
    """用原文实体标出可复制内容，不让动态文本参与标记语言解析。"""
    reply: Reply = {"chat_id": chat_id, "text": text, "reply_markup": {"inline_keyboard": rows} if rows else None}
    entities = []
    start = 0
    for code in codes:
        index = text.find(code, start)
        if index >= 0 and code:
            entities.append({
                "type": "code", "offset": telegram_text_length(text[:index]), "length": telegram_text_length(code),
            })
            start = index + len(code)
    if entities:
        reply["entities"] = entities
    return reply
