"""每笔已交付订单就是一个不可重叠的权益时段，起点包含、终点不包含。"""

from datetime import datetime, timedelta

from django.db.models import QuerySet
from django.utils import timezone

from botcore.commerce.models import ShopOrder, ShopSubscription


def terms_for(account_id, service_id) -> QuerySet[ShopOrder]:
    return ShopOrder.objects.filter(
        account_id=account_id, service_id=service_id, service__isnull=False,
        status=ShopOrder.Status.DELIVERED,
    ).order_by("subscription_starts_at", "pk")


def current_term(account_id: int, service_id: int, at: datetime | None = None) -> ShopOrder | None:
    at = at or timezone.now()
    return terms_for(account_id, service_id).filter(
        subscription_starts_at__lte=at, subscription_expires_at__gt=at,
    ).first()


def next_term(account_id: int, service_id: int, at: datetime | None = None) -> ShopOrder | None:
    return terms_for(account_id, service_id).filter(subscription_starts_at__gt=at or timezone.now()).first()


def activate(order: ShopOrder, *, effective_at: datetime) -> ShopSubscription:
    """由下单或外部结算事务持有账户与商品锁。首次生效和续订共用同一计期逻辑。"""
    from botcore.commerce.services import ShopError

    if not order.subscription_days or (order.pk and order.status != ShopOrder.Status.PENDING):
        raise ShopError("invalid_term", "此订单不可再次开通。")
    products = {"service_id": order.service_id}
    if not order.service_id:
        products["product_id"] = order.product_id
    subscription = ShopSubscription.objects.select_for_update().filter(
        account_id=order.account_id, **products,
    ).first()
    if subscription is None:
        subscription = ShopSubscription(
            account_id=order.account_id, service_id=order.service_id, starts_at=effective_at,
        )
    elif subscription.expires_at < effective_at or (
        order.service_id is None and subscription.expires_at == effective_at
    ):
        # 服务套餐首尾相接仍连续。旧商品沿用到期即重新起算的规则。
        subscription.starts_at = effective_at

    start = max(effective_at, subscription.expires_at or effective_at)
    try:
        end = start + timedelta(days=order.subscription_days * order.quantity)
        timezone.localtime(end, timezone.get_default_timezone())
    except OverflowError as exc:
        raise ShopError("subscription_limit", "订阅到期时间超出支持范围，请减少购买数量。") from exc
    order.subscription_starts_at = start
    order.subscription_expires_at = end
    order.delivered_at = effective_at
    order.status = ShopOrder.Status.DELIVERED
    if order.pk is None:
        order.save(force_insert=True)
    else:
        order.save(update_fields=["subscription_starts_at", "subscription_expires_at", "delivered_at", "status"])
    subscription.product_id = order.product_id
    subscription.latest_order = order
    subscription.expires_at = end
    subscription.save()
    return subscription
