"""订阅操作与订单共用 SQL。领取后再调用受信适配器，最后在事务内核实回执。"""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from botcore.commerce.models import ShopSubscription
from botcore.db_retry import retry_sqlite_write
from botcore.modules import module_enabled
from botcore.subscriptions.external_models import SubscriptionOperation
from botcore.subscriptions.external_protocol import Operation, Receipt, SubscriptionProvider
from botcore.subscriptions.hold_models import SubscriptionHold
from botcore.tron.persistence import reserve_sqlite_write


logger = logging.getLogger(__name__)
Action = SubscriptionOperation.Action
Status = SubscriptionOperation.Status
_RETRY_SECONDS = (10, 30, 60, 120, 300)
_LEASE = timedelta(seconds=30)
_STOP_CHECK_WINDOW = timedelta(hours=2)


def _provider(service) -> SubscriptionProvider | None:
    if service is None or service.kind != "external" or not service.external_ready:
        return None
    providers = getattr(settings, "TRUSTED_SUBSCRIPTION_PROVIDERS", {})
    if not isinstance(providers, Mapping):
        return None
    adapter = providers.get((service.bot_id, service.telegram_bot_id, service.key))
    return adapter if isinstance(adapter, SubscriptionProvider) else None


def provider_ready(service) -> bool:
    """未登记适配器时，即使误设核验标记也不可销售。"""
    return _provider(service) is not None


def enqueue_open(hold: SubscriptionHold) -> None:
    """在冻结事务内固定本单动作及此前有效期。"""
    order = hold.order
    previous = ShopSubscription.objects.filter(
        account_id=order.account_id, service_id=order.service_id,
    ).values_list("expires_at", flat=True).first()
    action = Action.OPEN
    if previous:
        action = Action.RENEW if previous > hold.created_at else Action.RESUME
    SubscriptionOperation.objects.get_or_create(
        operation_id=hold.operation_id, hold=hold,
        defaults={
            "action": action, "previous_expiry": previous, "service_key": order.service.key,
            "next_attempt_at": hold.created_at, "deadline": hold.deadline,
        },
    )


def enqueue_stop(hold: SubscriptionHold) -> None:
    """结算事务内为实际已售时段安排停服与失权回查。"""
    order = hold.order
    expiry = order.subscription_expires_at
    SubscriptionOperation.objects.get_or_create(
        hold=hold, action=Action.STOP,
        defaults={
            "service_key": order.service.key, "previous_expiry": expiry,
            "next_attempt_at": expiry, "deadline": expiry + _STOP_CHECK_WINDOW,
        },
    )


def _superseded(task: SubscriptionOperation) -> bool:
    order = task.hold.order
    return ShopSubscription.objects.filter(
        account_id=order.account_id, service_id=order.service_id, latest_order_id__gt=order.pk,
    ).exists()


def _request(task: SubscriptionOperation, *, query: bool, stopping: Callable[[], bool]) -> Receipt:
    hold = task.hold
    order = hold.order
    service = order.service
    if task.action == Action.STOP:
        if _superseded(task):
            return Receipt("superseded")
        if hold.status != SubscriptionHold.Status.SETTLED or order.subscription_expires_at != task.previous_expiry:
            return Receipt("inconsistent")
    elif hold.status != SubscriptionHold.Status.PENDING:
        return Receipt("inactive")
    if timezone.now() >= task.deadline:
        return Receipt("expired")
    if (
        not service or service.key != task.service_key or service.bot_id != order.account.bot_id
        or service.telegram_bot_id != order.account.telegram_bot_id
        or service.bot.telegram_id != service.telegram_bot_id or not service.bot.enabled
        or not module_enabled("subscriptions")
    ):
        return Receipt("disabled")
    adapter = _provider(service)
    if adapter is None:
        return Receipt("unregistered")
    operation = Operation(
        operation_id=task.operation_id, action=task.action, service=task.service_key,
        account_id=order.account_id, generation=order.pk,
        duration_seconds=order.subscription_days * order.quantity * 86400,
        previous_expiry=task.previous_expiry, created_at=hold.created_at, deadline=task.deadline,
    )
    if stopping():
        return Receipt("disabled")
    return adapter.request(operation, query=query)


def _stop_status(task: SubscriptionOperation, receipt: Receipt, now) -> str:
    if receipt.state == "superseded" or _superseded(task):
        return Status.OBSOLETE
    if receipt.state == "stopped":
        return Status.VERIFIED
    if now >= task.deadline:
        transaction.on_commit(lambda: logger.error("外部订阅停服超时，未核实实际失权。操作编号=%s", task.pk))
        return Status.ALERT
    return Status.PENDING


def _confirm(hold: SubscriptionHold, receipt: Receipt, lease_until: datetime) -> SubscriptionHold:
    from botcore.subscriptions import holds

    return holds.confirm(
        hold.operation_id, result="success" if receipt.state == "active" else "failure",
        effective_at=receipt.effective_at, lease_until=lease_until,
    )


def _open_status(task: SubscriptionOperation, receipt: Receipt, now) -> str:
    from botcore.subscriptions import holds

    hold = task.hold
    if receipt.state in {"active", "rejected"}:
        # 截止时刻以后返回的明确回执也要写入人工核查证据，不会自动解冻或结算。
        hold = _confirm(hold, receipt, task.lease_until)
    elif hold.status == SubscriptionHold.Status.PENDING and now >= hold.deadline:
        hold = holds.expire(hold.operation_id, now=now)
    if hold.manual_at is not None:
        # 记录自动核查以转人工结束，即使员工已在进程重启前处理了原单。
        return Status.MANUAL
    return {
        SubscriptionHold.Status.SETTLED: Status.VERIFIED,
        SubscriptionHold.Status.RELEASED: Status.REJECTED,
        SubscriptionHold.Status.PENDING: Status.PENDING,
    }[hold.status]


@retry_sqlite_write
@transaction.atomic
def _finish(pk: int, lease_id: UUID, receipt: Receipt, query: bool) -> str:
    queue = SubscriptionOperation.objects.filter(pk=pk)
    reserve_sqlite_write(queue, "attempts")
    task = queue.select_for_update().first()
    if task is None:
        return "lost"
    now = timezone.now()
    if (
        task.status != Status.PENDING or task.lease_id != lease_id
        or task.lease_until is None or task.lease_until <= now
    ):
        # 失去租约不得写任务或自动处理资金。到达人工时限后只能按原操作号补充证据。
        if task.action != Action.STOP and task.deadline <= now and receipt.state in {"active", "rejected"}:
            _confirm(task.hold, receipt, now)
        return "lost"
    task.status = (
        _stop_status(task, receipt, now) if task.action == Action.STOP else _open_status(task, receipt, now)
    )
    if task.status == Status.PENDING:
        if timezone.now() >= task.lease_until:
            return "lost"
        seconds = _RETRY_SECONDS[min(task.attempts - 1, len(_RETRY_SECONDS) - 1)]
        task.next_attempt_at = min(now + timedelta(seconds=seconds), task.deadline)
        # 仅在确定未发送，或查询明确返回不存在时，才允许用相同的操作号再发。
        if receipt.state in {"disabled", "unregistered"}:
            task.query_only = query
        elif query and receipt.state == "missing":
            task.query_only = False
    task.lease_id = task.lease_until = None
    task.last_result = receipt.state
    task.save(update_fields=["status", "last_result", "next_attempt_at", "query_only", "lease_id", "lease_until"])
    return task.status


def _due(now):
    return SubscriptionOperation.objects.filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now), status=Status.PENDING, next_attempt_at__lte=now,
    )


def process_external_batch(*, stopping: Callable[[], bool] = lambda: False, limit: int = 20) -> dict[str, int]:
    """每轮优先处理冻结超时，网络失败不会延长原订单的确认期限。"""
    from botcore.subscriptions import holds

    now = timezone.now()
    counts = {"expired": holds.expire_due(now=now, limit=limit), "processed": 0}
    tasks = list(_due(now).order_by("next_attempt_at", "pk").values_list("pk", "attempts", "query_only")[:limit])
    for pk, attempts, query in tasks:
        if stopping():
            break
        if not transaction.get_autocommit():
            raise RuntimeError("必须在冻结事务提交后独立运行外部核实任务。")
        lease_id = uuid4()
        now = timezone.now()
        # 领取与“下次只查原号”原子提交。进程中途退出时，接管者也不会盲目重发。
        claimed = _due(now).filter(pk=pk, attempts=attempts).update(
            lease_id=lease_id, lease_until=now + _LEASE, attempts=F("attempts") + 1, query_only=True,
        )
        if not claimed:
            continue
        task = SubscriptionOperation.objects.select_related(
            "hold__order__account", "hold__order__service__bot",
        ).get(pk=pk)
        if task.lease_id != lease_id or task.lease_until is None or task.lease_until <= timezone.now():
            continue
        receipt = _request(task, query=query, stopping=stopping)
        status = _finish(pk, lease_id, receipt, query)
        counts["processed"] += 1
        counts[str(status)] = counts.get(status, 0) + 1
    return counts
