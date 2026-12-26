"""外部订单的账本、预留、两小时转人工和最终裁决。事务内不发网络请求。"""

from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Sum
from django.utils import timezone

from botcore.api.operator_access import can_resolve_subscriptions
from botcore.commerce.models import ShopAccount, ShopLedgerEntry, ShopOrder, ShopProduct
from botcore.commerce.services import BALANCE_FIELDS, MAX_AMOUNT_SUN, ShopError
from botcore.db_retry import retry_sqlite_write
from botcore.subscriptions.hold_models import SubscriptionHold, SubscriptionHoldEvent
from botcore.tron.persistence import reserve_sqlite_write


Status = SubscriptionHold.Status
ACTIVE_STATUSES = (Status.PENDING, Status.MANUAL)
VERIFY_WINDOW = timedelta(hours=2)


class HoldConflict(ValueError):
    """旧版本或冲突的处理决定不能覆盖已经落库的结果。"""


def frozen_amounts(account_ids: Iterable[int]) -> dict[tuple[int, str], int]:
    rows = SubscriptionHold.objects.filter(
        status__in=ACTIVE_STATUSES, order__account_id__in=account_ids,
    ).values("order__account_id", "currency").annotate(amount=Sum("amount_sun"))
    return {(row["order__account_id"], row["currency"]): int(row["amount"]) for row in rows}


def frozen_amount(account_id: int, currency: str) -> int:
    return frozen_amounts([account_id]).get((account_id, currency), 0)


def reserved_quantities(product_ids: Iterable[int]) -> dict[int, int]:
    # 不限库存时仍统计未结订单，防止日后改成有限库存时漏算。
    rows = SubscriptionHold.objects.filter(
        status__in=ACTIVE_STATUSES, order__product_id__in=product_ids,
    ).values("order__product_id").annotate(units=Sum("quantity"))
    return {row["order__product_id"]: int(row["units"]) for row in rows}


def reserved_quantity(product_id: int) -> int:
    return reserved_quantities([product_id]).get(product_id, 0)


def _snapshot(order: ShopOrder) -> tuple[int, int | None]:
    return getattr(order.account, BALANCE_FIELDS[order.currency]), order.product.stock


def _record(
    hold: SubscriptionHold, kind: str, now: datetime, *,
    before: tuple[int, int | None] | None = None, effective_at: datetime | None = None, note: str = "",
) -> None:
    after = _snapshot(hold.order)
    if before is None:
        before = after
    # 员工只对裁决事件负责。裁决后的接入方回执不能冒用原操作人及其核实材料。
    is_decision = kind in ("settle", "release")
    SubscriptionHoldEvent.objects.create(
        hold=hold, kind=kind, version=hold.version, created_at=now, effective_at=effective_at,
        balance_before=before[0], balance_after=after[0], stock_before=before[1], stock_after=after[1],
        operator_id=hold.operator_id if is_decision else None,
        reason=hold.reason if is_decision else note, evidence=hold.evidence if is_decision else "",
    )


def reserve(order: ShopOrder) -> SubscriptionHold:
    """仅由已按账户、商品顺序加锁的下单事务调用。外部任务与冻结必须同时提交。"""
    from botcore.subscriptions.external import enqueue_open, provider_ready

    if not connection.in_atomic_block or order.pk is None:
        raise RuntimeError("订阅冻结必须与订单一起提交。")
    existing = SubscriptionHold.objects.filter(order_id=order.pk).first()
    if existing is not None:
        return existing
    if (
        order.status != ShopOrder.Status.PENDING or order.payment_channel != ShopOrder.PaymentChannel.BALANCE
        or not order.subscription_days or not order.service_id or order.product.service_id != order.service_id
        or not order.service.enabled or not provider_ready(order.service)
        or order.service.bot_id != order.account.bot_id or order.product.bot_id != order.account.bot_id
        or order.service.telegram_bot_id != order.account.telegram_bot_id
        or order.currency not in BALANCE_FIELDS or order.currency != order.product.currency
        or not 0 < order.total_sun <= MAX_AMOUNT_SUN or order.total_sun != order.unit_price_sun * order.quantity
    ):
        raise ShopError("invalid_subscription", "外部订阅尚未就绪，请重新选择。")
    if SubscriptionHold.objects.filter(
        order__account_id=order.account_id, order__service_id=order.service_id, status__in=ACTIVE_STATUSES,
    ).exists():
        raise ShopError("subscription_pending", "该服务已有待核实订单，请先查看原订单。")

    balance, stock = _snapshot(order)
    if order.total_sun > balance - frozen_amount(order.account_id, order.currency):
        raise ShopError("insufficient_balance", "可用余额不足，请先充值。")
    if stock is not None and order.quantity > stock - reserved_quantity(order.product_id):
        raise ShopError("insufficient_stock", "可售库存不足，请重新选择数量。")
    now = timezone.now()
    hold = SubscriptionHold.objects.create(
        order=order, operation_id=order.public_id, created_at=now, deadline=now + VERIFY_WINDOW,
        currency=order.currency, amount_sun=order.total_sun, quantity=order.quantity,
    )
    _record(hold, "reserve", now)
    enqueue_open(hold)
    return hold


def _lock(operation_id: UUID) -> SubscriptionHold:
    # 先只读不可变归属。所有资金路径按同一顺序加锁，避免与另一个报价的下单事务互锁。
    account_id, product_id, order_id = SubscriptionHold.objects.values_list(
        "order__account_id", "order__product_id", "order_id",
    ).get(operation_id=operation_id)
    account = ShopAccount.objects.select_for_update().get(pk=account_id)
    product = ShopProduct.objects.select_for_update().get(pk=product_id)
    order = ShopOrder.objects.select_for_update().get(pk=order_id, account_id=account_id, product_id=product_id)
    hold = SubscriptionHold.objects.select_for_update().get(operation_id=operation_id, order_id=order.pk)
    if (
        order.public_id != hold.operation_id or order.currency != hold.currency or order.total_sun != hold.amount_sun
        or order.quantity != hold.quantity or order.service_id != product.service_id
        or account.bot_id != product.bot_id or order.payment_channel != ShopOrder.PaymentChannel.BALANCE
        or (hold.status in ACTIVE_STATUSES and order.status != ShopOrder.Status.PENDING)
    ):
        raise HoldConflict("原订单与冻结记录不一致，请核对。")
    order.account, order.product = account, product
    hold.order = order
    return hold


def _manual_if_due(hold: SubscriptionHold, now: datetime) -> bool:
    if hold.status != Status.PENDING or now < hold.deadline:
        return False
    # 持久化原截止时间，重启和查询均不能延长自动处理窗口。
    hold.status = Status.MANUAL
    hold.manual_at = hold.deadline
    hold.version += 1
    hold.save(update_fields=["status", "manual_at", "version"])
    _record(hold, "manual", now)
    return True


@retry_sqlite_write
@transaction.atomic
def _expire(operation_id: UUID, now: datetime | None) -> tuple[SubscriptionHold, bool]:
    reserve_sqlite_write(SubscriptionHold.objects.filter(operation_id=operation_id), "version")
    hold = _lock(operation_id)
    return hold, _manual_if_due(hold, now or timezone.now())


def expire(operation_id: UUID, *, now: datetime | None = None) -> SubscriptionHold:
    return _expire(operation_id, now)[0]


def expire_due(*, now: datetime | None = None, limit: int = 100) -> int:
    now = now or timezone.now()
    due = SubscriptionHold.objects.filter(status=Status.PENDING, deadline__lte=now).order_by(
        "deadline", "pk",
    ).values_list("operation_id", flat=True)[:limit]
    return sum(_expire(operation_id, now)[1] for operation_id in list(due))


def _validate_result(hold: SubscriptionHold, settle: bool, effective_at: datetime | None, now: datetime) -> None:
    if settle:
        if (
            not isinstance(effective_at, datetime) or timezone.is_naive(effective_at)
            or not max(hold.order.created_at, hold.created_at) <= effective_at <= now
        ):
            raise ValueError("实际开通时间不能早于下单或冻结时间，也不能晚于当前时间。")
    elif effective_at is not None:
        raise ValueError("确认未开通时不能提供生效时间。")


def _finish(
    hold: SubscriptionHold, *, settle: bool, effective_at: datetime | None, now: datetime,
) -> None:
    """冻结转消费一次或原样释放。余额、库存、订阅、操作任务与审计在同一事务。"""
    order = hold.order
    before = _snapshot(order)
    if settle:
        from botcore.subscriptions.external import enqueue_stop
        from botcore.subscriptions.terms import activate

        balance, stock = before
        if (
            balance < frozen_amount(order.account_id, hold.currency)
            or (stock is not None and stock < reserved_quantity(order.product_id))
        ):
            raise HoldConflict("冻结款或库存预留不足，请核对账本。")
        field = BALANCE_FIELDS[hold.currency]
        setattr(order.account, field, balance - hold.amount_sun)
        order.account.save(update_fields=[field])
        if stock is not None:
            order.product.stock = stock - hold.quantity
            order.product.save(update_fields=["stock"])
        activate(order, effective_at=effective_at)
        ShopLedgerEntry.objects.create(
            account=order.account, order=order, kind=ShopLedgerEntry.Kind.ORDER, currency=hold.currency,
            amount_sun=-hold.amount_sun, reference=str(order.public_id),
        )
        hold.status = Status.SETTLED
    else:
        order.status = ShopOrder.Status.FAILED
        order.save(update_fields=["status"])
        hold.status = Status.RELEASED
    hold.resolved_at = now
    hold.effective_at = effective_at
    hold.version += 1
    hold.save(update_fields=[
        "status", "resolved_at", "effective_at", "operator_id", "reason", "evidence", "version",
    ])
    _record(hold, "settle" if settle else "release", now, before=before, effective_at=effective_at)
    if settle:
        enqueue_stop(hold)


def _record_late(
    hold: SubscriptionHold, result: str, effective_at: datetime | None, now: datetime,
) -> None:
    """保留每个不同的确认结果和实际开通时间，已裁决订单也要保留冲突证据。"""
    kind = f"late_{result}"
    if hold.events.filter(kind=kind, effective_at=effective_at).exists():
        return
    note = ""
    if hold.status == Status.MANUAL:
        if hold.late_result:
            note = "与先前的迟到回执冲突，请人工核对。"
    elif hold.status != (Status.SETTLED if result == "success" else Status.RELEASED):
        note = "外部结果与人工裁决冲突，请复核。原裁决和账目未变。"
    elif hold.effective_at != effective_at:
        note = "外部生效时间与人工裁决冲突，请复核。原权益时段未变。"
    hold.late_result = result
    hold.version += 1
    hold.save(update_fields=["late_result", "version"])
    _record(hold, kind, now, effective_at=effective_at, note=note)


@retry_sqlite_write
@transaction.atomic
def confirm(
    operation_id: UUID, *, result: str, effective_at: datetime | None = None, now: datetime | None = None,
    lease_until: datetime | None = None,
) -> SubscriptionHold:
    """仅接受适配器已核实的开通或最终失败。迟到结果只补充待办证据。"""
    if result not in ("success", "failure"):
        raise ValueError("外部服务结果尚未确认。")
    reserve_sqlite_write(SubscriptionHold.objects.filter(operation_id=operation_id), "version")
    hold = _lock(operation_id)
    now = now or timezone.now()
    settle = result == "success"
    _validate_result(hold, settle, effective_at, now)
    _manual_if_due(hold, now)
    if hold.manual_at is not None:
        _record_late(hold, result, effective_at, now)
    # 等待钱包、库存锁期间租约也可能到期，失去租约后不得再自动扣款或释放。
    elif hold.status == Status.PENDING and (lease_until is None or now < lease_until):
        _finish(hold, settle=settle, effective_at=effective_at, now=now)
    return hold


@retry_sqlite_write
@transaction.atomic
def resolve(
    operation_id: UUID, *, operator_id: int, version: int, decision: str, reason: str, evidence: str,
    confirmed: bool, effective_at: datetime | None = None,
) -> SubscriptionHold:
    """仅具名获授权员工可裁决。撤权、停用、旧页面及并发相反决定都不能变更账目。"""
    reserve_sqlite_write(SubscriptionHold.objects.filter(pk__isnull=True), "version")
    if type(operator_id) is not int or not 0 < operator_id <= 2**63 - 1:
        raise PermissionDenied("请使用有权限的员工账号。")
    operator = get_user_model().objects.select_for_update().filter(pk=operator_id).first()
    if operator is None or not can_resolve_subscriptions(operator, lock=True):
        raise PermissionDenied("当前员工无权处理订阅订单资金。")
    if (
        confirmed is not True or decision not in ("settle", "release") or type(version) is not int or version < 1
        or any(
            not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 500
            for value in (reason, evidence)
        )
    ):
        raise ValueError("请核实处理决定，填写单行原因和脱敏依据，再次确认。")
    hold = _lock(operation_id)
    settle = decision == "settle"
    now = timezone.now()
    _validate_result(hold, settle, effective_at, now)
    if hold.status != Status.MANUAL or hold.version != version:
        # 原裁决提交后仍可能追加回执，重试要对照首次裁决版本，不能只看当前版本。
        if (
            hold.manual_at is not None and hold.status == (Status.SETTLED if settle else Status.RELEASED)
            and hold.effective_at == effective_at and version <= hold.version
            and hold.events.filter(kind=decision, version__lte=version + 1).exists()
        ):
            return hold
        raise HoldConflict("待办已更新或已处理，请刷新后核对。")
    hold.operator_id = operator.pk
    hold.reason, hold.evidence = reason.strip(), evidence.strip()
    _finish(hold, settle=settle, effective_at=effective_at, now=now)
    return hold
