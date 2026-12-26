from dataclasses import dataclass
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import BigIntegerField, Count, OuterRef, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, is_valid_update_id
from botcore.commerce.models import (
    MAX_SUBSCRIPTION_DAYS, ShopAccount, ShopCurrency, ShopLedgerEntry, ShopOrder, ShopProduct, ShopSubscription,
)
from botcore.models import TelegramBot, TelegramUser
from botcore.modules import module_enabled
from botcore.subscriptions.models import SubscriptionService
from botcore.subscriptions.terms import activate
from botcore.tron.persistence import reserve_sqlite_write


MAX_AMOUNT_SUN = 2**63 - 1
MAX_QUANTITY = 2**31 - 1
BALANCE_FIELDS = {
    ShopCurrency.TRX: "trx_balance_sun",
    ShopCurrency.USDT: "usdt_balance_sun",
}


class ShopError(ValueError):
    """商城业务拒绝，错误文案可用于私聊回复。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ShopOwner:
    """由入口验证后传入的机器人及私聊用户身份。"""

    bot_id: int
    telegram_bot_id: int
    telegram_user_id: int

    def __post_init__(self) -> None:
        if not all(is_valid_update_id(value) for value in (self.bot_id, self.telegram_bot_id, self.telegram_user_id)):
            raise ShopError("identity", "机器人或用户身份尚未确认，请重新打开商城。")

    @property
    def account_scope(self) -> dict[str, int]:
        return {
            "bot_id": self.bot_id,
            "telegram_bot_id": self.telegram_bot_id,
            "user__telegram_id": self.telegram_user_id,
        }

    @property
    def related_account_scope(self) -> dict[str, int]:
        return {f"account__{field}": value for field, value in self.account_scope.items()}


@dataclass(frozen=True)
class ShopSummary:
    trx_balance_sun: int = 0
    usdt_balance_sun: int = 0
    order_count: int = 0
    trx_frozen_sun: int = 0
    usdt_frozen_sun: int = 0

    @property
    def trx_available_sun(self):
        return self.trx_balance_sun - self.trx_frozen_sun

    @property
    def usdt_available_sun(self):
        return self.usdt_balance_sun - self.usdt_frozen_sun


def format_sun(amount_sun: int) -> str:
    sign = "-" if amount_sun < 0 else ""
    units, fraction = divmod(abs(amount_sun), 1_000_000)
    return f"{sign}{units}.{fraction:06d}".rstrip("0").rstrip(".")


def frozen_balance_query(account_field: str, currency: str):
    """同一 SQL 语句读取账面和冻结额，避免两次查询恰好跨过结算边界。"""
    from botcore.subscriptions.hold_models import SubscriptionHold
    from botcore.subscriptions.holds import ACTIVE_STATUSES

    amounts = SubscriptionHold.objects.filter(
        order__account_id=OuterRef(account_field), status__in=ACTIVE_STATUSES, currency=currency,
    ).values("order__account_id").annotate(total=Sum("amount_sun")).values("total")
    return Subquery(amounts, output_field=BigIntegerField())


def shop_summary(owner: ShopOwner) -> ShopSummary:
    values = ShopAccount.objects.filter(**owner.account_scope).values(
        "pk", "trx_balance_sun", "usdt_balance_sun",
    ).annotate(
        order_count=Count("orders"),
        trx_frozen_sun=Coalesce(frozen_balance_query("pk", "TRX"), 0, output_field=BigIntegerField()),
        usdt_frozen_sun=Coalesce(frozen_balance_query("pk", "USDT"), 0, output_field=BigIntegerField()),
    ).order_by("pk").first()
    if values is None:
        return ShopSummary()
    values.pop("pk")
    return ShopSummary(**values)


def list_orders(owner: ShopOwner) -> QuerySet[ShopOrder]:
    return ShopOrder.objects.filter(**owner.related_account_scope)


def list_subscriptions(owner: ShopOwner) -> QuerySet[ShopSubscription]:
    """已下架或过期的套餐仍可由原账户查询。"""
    return ShopSubscription.objects.filter(**owner.related_account_scope).select_related("product", "latest_order", "service")


def list_ledger_entries(owner: ShopOwner) -> QuerySet[ShopLedgerEntry]:
    """按入账顺序倒序读取本人流水，保留充值和订单扣款。"""
    return ShopLedgerEntry.objects.filter(**owner.related_account_scope).order_by("-pk")


def get_order(owner: ShopOwner, public_id: UUID) -> ShopOrder | None:
    return list_orders(owner).filter(public_id=public_id).first()


def _locked_accounts(owner: ShopOwner) -> QuerySet[ShopAccount]:
    # 用户记录由 Telegram 更新流程单独加锁。账户写入只锁商城账户行。
    user_ids = TelegramUser.objects.filter(telegram_id=owner.telegram_user_id).values("pk")
    accounts = ShopAccount.objects.filter(bot_id=owner.bot_id, telegram_bot_id=owner.telegram_bot_id, user_id__in=user_ids)
    reserve_sqlite_write(accounts, "trx_balance_sun")
    return accounts.select_for_update()


def get_shop_account(owner: ShopOwner, *, lock: bool = False) -> ShopAccount:
    """读回或建立本人的账户，需要锁时由调用方持有事务。"""
    accounts = _locked_accounts(owner) if lock else ShopAccount.objects.filter(**owner.account_scope)
    account = accounts.first()
    if account is not None:
        return account
    user_id = TelegramUser.objects.filter(telegram_id=owner.telegram_user_id).values_list("pk", flat=True).first()
    if user_id is None:
        raise ShopError("unknown_user", "该用户尚未与机器人建立会话。")
    account, _ = accounts.get_or_create(bot_id=owner.bot_id, telegram_bot_id=owner.telegram_bot_id, user_id=user_id)
    return account


def _existing_credit(account: ShopAccount, currency: str, amount_sun: int, reference: str) -> ShopLedgerEntry | None:
    credit = ShopLedgerEntry.objects.filter(kind=ShopLedgerEntry.Kind.RECHARGE, reference=reference).first()
    if credit is not None and (
        credit.account_id != account.pk or credit.currency != currency or credit.amount_sun != amount_sun
    ):
        raise ShopError("credit_conflict", "该入账凭据已用于其他充值记录。")
    return credit


@transaction.atomic
def credit_balance(owner: ShopOwner, *, currency: str, amount_sun: int, reference: str) -> ShopLedgerEntry:
    """为已由可信后台确认的外部到账记账，一笔凭据只允许一次。"""
    if currency not in ShopCurrency.values or type(amount_sun) is not int or not 0 < amount_sun <= MAX_AMOUNT_SUN:
        raise ShopError("amount", "充值币种或金额无效。")
    if (
        not isinstance(reference, str) or not 1 <= len(reference) <= 160 or reference.strip() != reference
        or not reference.isprintable()
    ):
        raise ShopError("reference", "入账凭据无效。")

    account = get_shop_account(owner, lock=True)

    if (credit := _existing_credit(account, currency, amount_sun, reference)) is not None:
        return credit
    field = BALANCE_FIELDS[currency]
    balance = getattr(account, field) + amount_sun
    if balance > MAX_AMOUNT_SUN:
        raise ShopError("balance_limit", "充值超过此账户支持的余额上限。")
    try:
        with transaction.atomic():
            credit = ShopLedgerEntry.objects.create(
                account=account, kind=ShopLedgerEntry.Kind.RECHARGE, currency=currency,
                amount_sun=amount_sun, reference=reference,
            )
    except IntegrityError:
        # 跨账户使用同一凭据时，唯一约束决定哪一笔能够入账。
        credit = _existing_credit(account, currency, amount_sun, reference)
        if credit is None:
            raise
        return credit
    setattr(account, field, balance)
    account.save(update_fields=[field])
    return credit


def _sale_kind(account: ShopAccount, product: ShopProduct, payment_channel: str) -> str:
    """确认报价后重新锁定服务，已售权益不依赖当前上架状态。"""
    if product.service_id is None:
        if product.reminder_limit:
            raise ShopError("service", "商品未配置有效服务。")
        return ""
    service = SubscriptionService.objects.select_for_update().filter(
        pk=product.service_id, bot_id=account.bot_id, telegram_bot_id=account.telegram_bot_id, enabled=True,
    ).first()
    if not service or not product.subscription_days or not module_enabled("subscriptions"):
        raise ShopError("service", "该服务已停止销售。")
    product.service = service
    if service.kind == SubscriptionService.Kind.EXTERNAL:
        from botcore.subscriptions.external import provider_ready

        if payment_channel != ShopOrder.PaymentChannel.BALANCE or product.reminder_limit or not provider_ready(service):
            raise ShopError("provider", "该外部服务尚未开放此购买方式。")
    elif service.kind != SubscriptionService.Kind.REMINDER or not 1 <= product.reminder_limit <= 10000:
        raise ShopError("quota", "该服务的提醒额度无效。")
    return service.kind


def record_product_order(
    *, account: ShopAccount, product: ShopProduct, quantity: int, request_id: UUID, payment_channel: str,
) -> ShopOrder:
    """调用方已在同一事务锁定账户和商品、核对库存及支付渠道。两种渠道共用订单和订阅快照。"""
    from botcore.subscriptions.holds import reserve, reserved_quantity

    kind = _sale_kind(account, product, payment_channel)
    if product.stock is not None and product.stock - reserved_quantity(product.pk) < quantity:
        raise ShopError("insufficient_stock", "库存不足，请重新选择数量。")
    order = ShopOrder(
        account=account, request_id=request_id, product=product, product_name=product.name, quantity=quantity,
        service_id=product.service_id, reminder_limit=product.reminder_limit,
        currency=product.currency, unit_price_sun=product.price_sun, total_sun=product.price_sun * quantity,
        payment_channel=payment_channel, subscription_days=product.subscription_days, created_at=timezone.now(),
    )
    if kind == SubscriptionService.Kind.EXTERNAL:
        order.status = ShopOrder.Status.PENDING
        order.save(force_insert=True)
        reserve(order)
        return order
    if product.stock is not None:
        product.stock -= quantity
        product.save(update_fields=["stock"])
    if order.subscription_days:
        activate(order, effective_at=order.created_at)
    else:
        order.save(force_insert=True)
    return order


@transaction.atomic
def place_order(
    owner: ShopOwner, *, product_id: int, quantity: int, expected_product_name: str,
    expected_currency: str, expected_price_sun: int, request_id: UUID, expected_subscription_days: int = 0,
    expected_service_id: int | None = None, expected_reminder_limit: int = 0,
) -> ShopOrder:
    """同一购买确认只扣一次库存和余额，订单、订阅和流水一起提交。"""
    if (
        type(product_id) is not int or not 0 < product_id <= MAX_TELEGRAM_IDENTIFIER
        or (expected_service_id is not None and (type(expected_service_id) is not int or expected_service_id <= 0))
        or type(expected_reminder_limit) is not int or not 0 <= expected_reminder_limit <= 10000
        or type(quantity) is not int or not 0 < quantity <= MAX_QUANTITY
        or expected_currency not in ShopCurrency.values or type(expected_price_sun) is not int
        or not 0 < expected_price_sun <= MAX_AMOUNT_SUN or not isinstance(request_id, UUID)
        or type(expected_subscription_days) is not int or not 0 <= expected_subscription_days <= MAX_SUBSCRIPTION_DAYS
    ):
        raise ShopError("order_input", "购买确认无效，请重新选择商品。")

    from botcore.subscriptions.holds import frozen_amount, reserved_quantity

    if expected_service_id is not None:
        bots = TelegramBot.objects.filter(pk=owner.bot_id)
        reserve_sqlite_write(bots, "enabled")
        if not bots.select_for_update().filter(telegram_id=owner.telegram_bot_id, enabled=True).exists():
            raise ShopError("identity", "机器人身份已变化或已停用。")
    account = _locked_accounts(owner).first()
    if account is None:
        raise ShopError("insufficient_balance", "储值余额不足，请先提交充值。")
    order = account.orders.filter(request_id=request_id).first()
    if order is not None:
        if order.payment_channel != ShopOrder.PaymentChannel.BALANCE or (
            order.product_id, order.product_name, order.quantity, order.currency, order.unit_price_sun,
            order.subscription_days, order.service_id, order.reminder_limit,
        ) != (
            product_id, expected_product_name, quantity, expected_currency, expected_price_sun, expected_subscription_days,
            expected_service_id, expected_reminder_limit,
        ):
            raise ShopError("order_conflict", "该购买确认已用于其他订单。")
        return order

    product = ShopProduct.objects.select_for_update().filter(pk=product_id, bot_id=owner.bot_id, enabled=True).first()
    if product is None:
        raise ShopError("missing_product", "商品已下架，请重新选择商品。")
    if product.name != expected_product_name:
        raise ShopError("product_changed", "商品名称已更新，请重新确认。")
    if product.currency != expected_currency or product.price_sun != expected_price_sun:
        raise ShopError("price_changed", "商品价格已更新，请重新确认。")
    if product.subscription_days != expected_subscription_days:
        raise ShopError("subscription_changed", "商品订阅天数已更新，请重新确认。")
    if (product.service_id, product.reminder_limit) != (expected_service_id, expected_reminder_limit):
        raise ShopError("service_changed", "订阅服务或提醒额度已变更，请重新确认。")
    if product.stock is not None and product.stock - reserved_quantity(product.pk) < quantity:
        raise ShopError("insufficient_stock", "库存不足，请重新选择数量。")

    total_sun = product.price_sun * quantity
    field = BALANCE_FIELDS[product.currency]
    balance = getattr(account, field)
    if total_sun > balance - frozen_amount(account.pk, product.currency):
        raise ShopError("insufficient_balance", "储值余额不足，请先提交充值。")
    order = record_product_order(
        account=account, product=product, quantity=quantity, request_id=request_id,
        payment_channel=ShopOrder.PaymentChannel.BALANCE,
    )
    if order.status == ShopOrder.Status.PENDING:
        return order
    setattr(account, field, balance - total_sun)
    account.save(update_fields=[field])
    ShopLedgerEntry.objects.create(
        account=account, kind=ShopLedgerEntry.Kind.ORDER, currency=product.currency, amount_sun=-total_sun,
        order=order, reference=str(order.public_id),
    )
    return order


@transaction.atomic
def mark_order_delivered(*, bot_id: int, public_id: UUID) -> ShopOrder:
    """后台确认交付，同一记录保留首次交付时间。"""
    # 只更新订单表，避免 MySQL 将跨表更新拆成两次查询后覆盖首次交付时间。
    accounts = ShopAccount.objects.filter(bot_id=bot_id).values("pk")
    orders = ShopOrder.objects.filter(account_id__in=accounts, public_id=public_id)
    orders.filter(status=ShopOrder.Status.PAID, subscription_days=0).update(
        status=ShopOrder.Status.DELIVERED, delivered_at=timezone.now(),
    )
    order = orders.first()
    if order is None:
        raise ShopError("missing_order", "未找到该商城订单。")
    if order.status in (ShopOrder.Status.PENDING, ShopOrder.Status.FAILED):
        raise ShopError("external_order", "不能通过普通交付处理外部订阅订单。")
    return order
