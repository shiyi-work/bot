"""商城展示使用成交快照，当前权益与已购买的未来时段分开显示。"""

from datetime import timedelta

from django.db.models import Q

from botcore.bot.commerce_navigation import product_label, subscription_time
from botcore.commerce.models import ShopProduct
from botcore.commerce.services import format_sun
from botcore.subscriptions.external import provider_ready
from botcore.subscriptions.holds import reserved_quantities
from botcore.subscriptions.models import SubscriptionService
from botcore.subscriptions.terms import current_term, next_term


def listed_products(owner):
    # 即便服务误设为已核验，也须能匹配当前机器人身份下登记的适配器。
    external = SubscriptionService.objects.filter(
        bot_id=owner.bot_id, telegram_bot_id=owner.telegram_bot_id, kind="external",
        enabled=True, external_ready=True,
    )
    return ShopProduct.objects.filter(
        Q(service__isnull=True)
        | Q(service__kind="reminder", service__enabled=True, service__telegram_bot_id=owner.telegram_bot_id,
            service__bot_id=owner.bot_id)
        | Q(service_id__in=[item.pk for item in external if provider_ready(item)]),
        bot_id=owner.bot_id, enabled=True,
    ).select_related("service")


def available_inventory(products) -> dict[int, int | None]:
    held = reserved_quantities([item.pk for item in products if item.service_id and item.stock is not None])
    return {
        item.pk: None if item.stock is None else max(0, item.stock - held.get(item.pk, 0))
        for item in products
    }


def schedule_hint(subscription, quote, now) -> str:
    if not quote.service_id:
        return ""
    if not quote.reminder_limit:
        return "将先冻结订单金额。确认开通后扣款，超过 2 小时仍未确认则保持冻结并转人工。"
    start = max(now, subscription.expires_at) if subscription else now
    try:
        end = start + timedelta(days=quote.quantity * quote.subscription_days)
        interval = f"{subscription_time(start)} 至 {subscription_time(end)}"
    except OverflowError:
        return "预计期限超过可用范围，请减少份数。"
    hint = f"本期最多同时启用 {quote.reminder_limit} 条提醒。预计时段：{interval}。"
    if subscription and subscription.expires_at > now and subscription.latest_order.reminder_limit > quote.reminder_limit:
        hint += "新额度生效前可在私人定时提醒中选择保留项，未选则优先保留最近触发的提醒。超额项暂停。"
    return hint


def active_plan_text(subscription, now):
    current = current_term(subscription.account_id, subscription.service_id, now)
    future = next_term(subscription.account_id, subscription.service_id, now)
    lines = []
    for label, order in (("当前", current), ("下一期", future)):
        if order:
            quota = f" · {order.reminder_limit} 条提醒" if order.reminder_limit else ""
            lines.append(
                f"{label}：{product_label(order.product_name)}{quota} · 至 {subscription_time(order.subscription_expires_at)}"
            )
    return "\n".join(lines)


def frozen_text(summary) -> str:
    held = []
    for label, frozen, available in (
        ("TRX", summary.trx_frozen_sun, summary.trx_available_sun),
        ("USDT", summary.usdt_frozen_sun, summary.usdt_available_sun),
    ):
        if frozen:
            held.append(f"\n{label} 冻结：{format_sun(frozen)} · 可用：{format_sun(available)}")
    return "".join(held)
