"""在 Telegram 私聊展示商城与提交余额订单。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from django.utils import timezone

from botcore.bot.button_copy import with_callback_text
from botcore.bot.button_presets import render_submenu, submenu_action_enabled
from botcore.bot.commerce_navigation import (
    MAX_PAGE, MISSING_IDENTITY, menu_reply, order_subscription_text, product_label,
    read_page, subscription_term, subscription_time,
)
from botcore.bot.order_menu import order_key, order_menu_reply
from botcore.bot.subscription_display import (
    active_plan_text, available_inventory, frozen_text, listed_products, schedule_hint,
)
from botcore.bot.transport import is_valid_update_id
from botcore.bot.wallet_menu import recharge_list, wallet_key
from botcore.commerce.models import ShopOrder, ShopProduct, ShopSubscription
from botcore.commerce.quotes import ShopQuote
from botcore.commerce.services import (
    ShopError,
    ShopOwner,
    format_sun,
    list_subscriptions,
    place_order,
    shop_summary,
)
from botcore.models import TelegramBotButton, TelegramUser
from botcore.modules import module_enabled
from botcore.tron.telegram_message import TELEGRAM_TEXT_LIMIT, telegram_text_length

if TYPE_CHECKING:
    from botcore.bot.updates import Reply


QUANTITIES = (1, 2, 5, 10)
QUOTE_LIFETIME = timedelta(minutes=10)
QUOTE_CLEANUP_LIMIT = 50
CALLBACK_PATTERN = re.compile(r"shop:([1-9][0-9]{0,18}):([a-z]{1,10})(?::([0-9a-f]+))?(?::([0-9]{1,2}))?")
PAGE_ACTIONS = {"products", "orders", "recharges", "subs"}


@dataclass(frozen=True)
class ShopCallback:
    button_id: int
    action: str
    argument: int | UUID | None = None
    quantity: int = 0


def parse_shop_callback(data: str) -> ShopCallback | None:
    """识别商城会话动作并拒绝超出 Telegram 回调上限的数据。"""
    match = CALLBACK_PATTERN.fullmatch(data) if len(data) <= 64 else None
    if match is None:
        return None
    button, action, argument, quantity = match.groups()
    button_id = int(button)
    if not is_valid_update_id(button_id):
        return None
    if action == "home" and argument is None and quantity is None:
        return ShopCallback(button_id, action)
    if action in {"commit", "detail"} and argument and len(argument) == 32 and quantity is None:
        return ShopCallback(button_id, action, UUID(hex=argument))
    if not argument or not argument.isdigit() or len(argument) > 19:
        return None
    identifier = int(argument)
    if action in PAGE_ACTIONS and 1 <= identifier <= MAX_PAGE and quantity is None:
        return ShopCallback(button_id, action, identifier)
    if action in {"pick", "renew"} and is_valid_update_id(identifier) and quantity is None:
        return ShopCallback(button_id, action, identifier)
    if action in {"quote", "plan"} and is_valid_update_id(identifier) and quantity and int(quantity) in QUANTITIES:
        return ShopCallback(button_id, action, identifier, int(quantity))
    return None


def _key(button_id: int, text: str, action: str, *arguments: int | str) -> dict[str, str]:
    data = ":".join(["shop", str(button_id), action, *map(str, arguments)])
    return {"text": text, "callback_data": data}


def _page_rows(button_id: int, action: str, page: int, has_next: bool) -> list[list[dict[str, str]]]:
    navigation = []
    if page > 1:
        navigation.append(_key(button_id, "上一页", action, page - 1))
    if has_next and page < MAX_PAGE:
        navigation.append(_key(button_id, "下一页", action, page + 1))
    home = [_key(button_id, "返回商城", "home")]
    return [navigation, home] if navigation else [home]


def _home(owner: ShopOwner, button: TelegramBotButton) -> Reply:
    summary = shop_summary(owner)
    text = (
        f"商城\nUSDT 储值余额：{format_sun(summary.usdt_balance_sun)}\n"
        f"TRX 储值余额：{format_sun(summary.trx_balance_sun)}"
    )
    text += frozen_text(summary)
    rows = render_submenu(button, {
        "products": _key(button.pk, "商品列表", "products", 1)["callback_data"],
        "orders": order_key(button)["callback_data"],
        "home": wallet_key(button, "我的钱包", "home")["callback_data"],
        "recharges": _key(button.pk, "充值与记录", "recharges", 1)["callback_data"],
    })
    if module_enabled("subscriptions") and submenu_action_enabled(button, "products") and (
        _products(owner).filter(subscription_days__gt=0).exists()
        or (summary.order_count and list_subscriptions(owner).exists())
    ):
        rows.append([_key(button.pk, "我的订阅", "subs", 1)])
    return with_callback_text(button, menu_reply(owner.telegram_user_id, text, rows))


def _products(owner: ShopOwner):
    products = listed_products(owner)
    if not module_enabled("subscriptions"):
        products = products.filter(subscription_days=0)
    return products.order_by("row", "position", "pk")


def _product_list_text(entries: list[tuple[str, str]]) -> str:
    heading = "商品列表"
    if not entries:
        return f"{heading}\n这一页暂无上架商品。"
    text = heading + "".join(f"\n{name}{details}" for name, details in entries)
    if telegram_text_length(text) <= TELEGRAM_TEXT_LIMIT:
        return text

    # 一页最多 6 行 × 8 件，先完整保留价格、期限和库存提示，再均分名称可用的 UTF-16 长度。
    reserved = telegram_text_length(heading) + sum(1 + telegram_text_length(details) for _, details in entries)
    name_limit = (TELEGRAM_TEXT_LIMIT - reserved) // len(entries)
    lines = [heading]
    for name, details in entries:
        if telegram_text_length(name) > name_limit:
            prefix = name.encode("utf-16-le")[:2 * (name_limit - 1)]
            name = prefix.decode("utf-16-le", errors="ignore") + "…"
        lines.append(name + details)
    return "\n".join(lines)


def _product_list(owner: ShopOwner, button_id: int, page: int) -> Reply:
    products = _products(owner)
    # 按有上架商品的行号分页，空行不占位置，同一行的按钮不会被拆到两页。
    row_numbers, has_next = read_page(products.order_by("row").values_list("row", flat=True).distinct(), page)
    rows: dict[int, list[dict[str, str]]] = {}
    entries = []
    visible = list(products.filter(row__in=row_numbers))
    available = available_inventory(visible)
    for product in visible:
        name = product_label(product.name)
        rows.setdefault(product.row, []).append(_key(button_id, name[:48], "pick", product.pk))
        price = f"{format_sun(product.price_sun)} {product.currency}"
        status = " · 已售罄" if available[product.pk] == 0 else ""
        term = f" · 订阅 {product.subscription_days} 天" if product.subscription_days else ""
        entries.append((name, f"{term} · {price}{status}"))
    keyboard = list(rows.values()) + _page_rows(button_id, "products", page, has_next)
    return menu_reply(owner.telegram_user_id, _product_list_text(entries), keyboard)


def _subscriptions(owner: ShopOwner, button_id: int, page: int) -> Reply:
    subscriptions, has_next = read_page(list_subscriptions(owner), page)
    lines = [f"我的订阅 · 第 {page} 页"]
    rows = []
    now = timezone.now()
    visible_ids = set(_products(owner).filter(
        pk__in=[item.product_id for item in subscriptions],
    ).values_list("pk", flat=True))
    available = available_inventory([item.product for item in subscriptions])
    for subscription in subscriptions:
        product = subscription.product
        name = product_label(subscription.latest_order.product_name)
        status = "生效中" if subscription.expires_at > now else "已过期"
        if product.pk not in visible_ids or not product.subscription_days:
            status += " · 套餐已下架"
        elif available[product.pk] == 0:
            status += " · 已售罄"
        else:
            rows.append([_key(button_id, f"续订 · {name[:48]}", "renew", product.pk)])
        lines.append(
            f"{name} · {status}\n生效：{subscription_time(subscription.starts_at)}\n"
            f"到期：{subscription_time(subscription.expires_at)}"
        )
        if subscription.service_id:
            from botcore.bot.reminder_menu import reminder_key

            # 最近购买的套餐可能尚未生效，列表标题使用服务名。
            label = product_label(subscription.service.name)
            detail = active_plan_text(subscription, now)
            lines[-1] = (
                f"{label} · {status}\n到期：{subscription_time(subscription.expires_at)}"
                + (f"\n{detail}" if detail else "")
            )
            if subscription.service.kind == "reminder":
                rows.append([reminder_key(subscription.account_id, subscription.service_id)])
    if not subscriptions:
        lines.append("这一页暂无订阅。")
    rows.extend(_page_rows(button_id, "subs", page, has_next))
    return menu_reply(owner.telegram_user_id, "\n\n".join(lines), rows)


def _subscription_hint(subscription: ShopSubscription | None) -> str:
    if subscription is None:
        return "购买后立即开通，有效期内续订从原到期时间顺延。"
    if subscription.expires_at <= timezone.now():
        return "原订阅已过期，购买后立即开通。"
    return (
        f"当前到期时间：{subscription_time(subscription.expires_at)}\n"
        "有效期内续订从原到期时间顺延，过期后从购买时起算。"
    )


def _pick_product(owner: ShopOwner, button_id: int, callback: ShopCallback) -> Reply:
    product = _products(owner).filter(pk=callback.argument).first()
    quantity = callback.quantity
    back = [_key(button_id, "返回商品列表", "products", 1)]
    if product is None:
        return menu_reply(owner.telegram_user_id, "商品已下架或不存在。", [back])
    # 历史套餐按钮不能在商品改成普通商品后继续生成普通订单报价。
    if callback.action in {"renew", "plan"} and not product.subscription_days:
        return menu_reply(owner.telegram_user_id, "订阅套餐已下架，请重新选择商品。", [back])
    subscription = None
    if product.subscription_days:
        scope = {"service_id": product.service_id} if product.service_id else {"product_id": product.pk}
        subscription = list_subscriptions(owner).filter(**scope).first()
        if callback.action == "renew" and subscription is None:
            return menu_reply(owner.telegram_user_id, "未找到该订阅。", [back])
        back.append(_key(button_id, "我的订阅", "subs", 1))
    remaining = available_inventory([product])[product.pk]
    stock = "不限" if remaining is None else str(remaining)
    price = f"{format_sun(product.price_sun)} {product.currency}"
    if quantity == 0:
        details = [product_label(product.name), f"单价：{price}", f"库存：{stock}"]
        if product.reminder_limit:
            details.append(f"私人定时提醒：同时启用上限 {product.reminder_limit} 条，续订不叠加额度。")
        if product.description:
            details.insert(1, product.description[:900])
        if product.subscription_days:
            details.extend([
                f"订阅套餐：每份 {product.subscription_days} 天，每天按 24 小时计算。",
                _subscription_hint(subscription),
            ])
        unit, action = ("份", "plan") if product.subscription_days else ("件", "quote")
        options = [
            _key(button_id, f"{option} {unit}", action, product.pk, option)
            for option in QUANTITIES if remaining is None or option <= remaining
        ]
        if options:
            details.append("请选择购买数量。")
        return menu_reply(owner.telegram_user_id, "\n".join(details), [options, back] if options else [back])
    if remaining is not None and remaining < quantity:
        return menu_reply(owner.telegram_user_id, "商品库存不足。", [back])

    return _quote(owner, button_id, product, quantity, subscription, back)


def _quote(
    owner: ShopOwner, button_id: int, product: ShopProduct, quantity: int,
    subscription: ShopSubscription | None, back: list[dict[str, str]],
) -> Reply:
    now = timezone.now()
    expired = list(ShopQuote.objects.filter(expires_at__lte=now).order_by("expires_at").values_list(
        "pk", flat=True,
    )[:QUOTE_CLEANUP_LIMIT])
    if expired:
        ShopQuote.objects.filter(pk__in=expired).delete()
    user, _ = TelegramUser.objects.get_or_create(telegram_id=owner.telegram_user_id)
    quote = ShopQuote.objects.create(
        button_id=button_id, telegram_bot_id=owner.telegram_bot_id, user=user, product=product,
        product_name=product.name, subscription_days=product.subscription_days,
        service_id=product.service_id, reminder_limit=product.reminder_limit,
        quantity=quantity, currency=product.currency, price_sun=product.price_sun, expires_at=now + QUOTE_LIFETIME,
    )
    total = f"{format_sun(quote.price_sun * quote.quantity)} {quote.currency}"
    lines = ["确认订单", f"商品：{product_label(quote.product_name)}"]
    if quote.subscription_days:
        lines.extend([
            subscription_term(quote.subscription_days, quote.quantity),
            _subscription_hint(subscription),
            "到期不会自动续费。",
        ])
    else:
        lines.append(f"数量：{quote.quantity}")
    if quote.service_id:
        lines.append(schedule_hint(subscription, quote, now))
    action_label = "应冻结储值余额" if quote.service_id and not quote.reminder_limit else "应扣储值余额"
    lines.extend([f"{action_label}：{total}", "报价保留 10 分钟。"])
    confirm = "确认续订" if subscription else "确认下单"
    rows = [[_key(button_id, confirm, "commit", quote.pk.hex)], back]
    return menu_reply(owner.telegram_user_id, "\n".join(lines), rows)


def _confirm_order(owner: ShopOwner, button: TelegramBotButton, quote_id: UUID) -> Reply:
    button_id = button.pk
    quote = ShopQuote.objects.filter(
        pk=quote_id, button_id=button_id, telegram_bot_id=owner.telegram_bot_id,
        user__telegram_id=owner.telegram_user_id, expires_at__gt=timezone.now(),
    ).first()
    back = [_key(button_id, "返回商城", "home")]
    if quote is None:
        return menu_reply(owner.telegram_user_id, "报价已失效，请重新选择商品。", [back])
    # 关停订阅前生成的报价仍可能有效，扣款前必须按原报价类型复核。
    if quote.subscription_days and not module_enabled("subscriptions"):
        return menu_reply(owner.telegram_user_id, "商品订阅已停用。", [back])
    try:
        order = place_order(
            owner, product_id=quote.product_id, quantity=quote.quantity,
            expected_product_name=quote.product_name, expected_currency=quote.currency,
            expected_price_sun=quote.price_sun, expected_subscription_days=quote.subscription_days, request_id=quote.pk,
            expected_service_id=quote.service_id, expected_reminder_limit=quote.reminder_limit,
        )
    except ShopError as exc:
        if exc.code == "insufficient_balance":
            rows = [[wallet_key(button, "充值", "deposit")]] if submenu_action_enabled(button, "recharges") else []
            return menu_reply(owner.telegram_user_id, str(exc), [*rows, back])
        return menu_reply(owner.telegram_user_id, str(exc), [back])
    heading = "订单已记账。"
    amount_label = "实付"
    if order.status == ShopOrder.Status.PENDING:
        heading, amount_label = "正在核实开通，请勿重复下单。", "冻结"
    elif order.status == ShopOrder.Status.FAILED:
        heading, amount_label = "未开通，已解冻。", "已释放"
    elif order.subscription_days:
        heading = "续订成功。" if order.subscription_starts_at > order.delivered_at else "订阅已开通。"
    text = (
        f"{heading}\n订单号：{order.public_id.hex}\n状态：{order.get_status_display()}\n\n"
        f"{product_label(order.product_name)} × {order.quantity}\n{amount_label}：{format_sun(order.total_sun)} {order.currency}"
    )
    if order.subscription_days:
        text += f"\n\n{order_subscription_text(order)}"
        back.insert(0, _key(button_id, "我的订阅", "subs", 1))
    links = []
    if module_enabled("orders"):
        links.append(order_key(button, "查看订单", public_id=order.public_id))
    if module_enabled("profile"):
        links.append(wallet_key(button, "余额明细", "ledger", 1))
    return menu_reply(owner.telegram_user_id, text, [links, back] if links else [back], codes=(order.public_id.hex,))


def shop_menu_reply(
    button: TelegramBotButton, telegram_bot_id: int, telegram_user_id: int, callback: ShopCallback | None,
) -> Reply:
    """路由已验证私聊商城入口及子操作。"""
    if not is_valid_update_id(telegram_bot_id):
        return menu_reply(telegram_user_id, MISSING_IDENTITY)
    owner = ShopOwner(button.bot_id, telegram_bot_id, telegram_user_id)
    if callback is None or callback.action == "home":
        return _home(owner, button)
    if callback.action in {"subs", "renew", "plan"} and not module_enabled("subscriptions"):
        return menu_reply(telegram_user_id, "商品订阅已停用。")
    match callback.action:
        case "products":
            return _product_list(owner, button.pk, callback.argument)
        case "subs":
            return _subscriptions(owner, button.pk, callback.argument)
        case "pick" | "quote" | "renew" | "plan":
            return _pick_product(owner, button.pk, callback)
        case "commit":
            return _confirm_order(owner, button, callback.argument)
        case "orders":
            return order_menu_reply(owner, button, page=callback.argument)
        case "detail":
            return order_menu_reply(owner, button, public_id=callback.argument)
        case "recharges":
            return recharge_list(owner, button, callback.argument, shop_entry=True)
    return menu_reply(telegram_user_id, "商城菜单已失效，请重新打开。")
