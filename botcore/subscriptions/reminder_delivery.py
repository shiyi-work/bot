"""按私人提醒的计划时刻投递。每个触发点只允许一次外发尝试。"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import local
from urllib.error import HTTPError

from django.db import transaction
from django.db.models import Exists, F, Q
from django.utils import timezone

from botcore.bot.private_support_delivery import NETWORK_ERRORS
from botcore.bot.transport import (
    DEFAULT_RATE_LIMIT_SECONDS, TelegramBotAPITransport, TelegramCredentialsRejected,
    TelegramNetworkDisabled, TelegramReplyRejected, is_valid_update_id, telegram_bot_id_from_token,
)
from botcore.commerce.models import ShopOrder
from botcore.models import TelegramBot, TelegramBotUser
from botcore.modules import module_revision
from botcore.subscriptions import terms
from botcore.subscriptions.reminder_models import ReminderDelivery, ReminderPlan
from botcore.subscriptions.reminders import (
    MAX_POLL_GAP, apply_terms, consume_trigger, lock_account, owner_available, pending_terms, skip_history,
)


Status = ReminderDelivery.Status
MAX_BATCH = 100
# 历史周期提醒不能无限占用同一轮调度。保留一半轮询窗口给实时到期扫描，
# 这样停机恢复仍会继续推进历史，而新到期提醒不会因为历史积压跨过整段窗口。
HISTORY_BUDGET = MAX_POLL_GAP / 2
_scheduler = local()


class _PendingQuota(Exception):
    """尚未放行，另一领取的实际请求时间会影响本次降额排序。"""


def reset_reminder_scheduler() -> None:
    """新工作线程、单次模式或停机恢复均从本次调度开始，不追补旧消息。"""
    _scheduler.previous = None


def _revision():
    return module_revision("telegram", "subscriptions")


def _continuous(start: datetime, end: datetime) -> bool:
    return timedelta(0) <= end - start <= MAX_POLL_GAP


@dataclass
class _Tick:
    now: datetime
    start: datetime
    revision: tuple | None
    stopping: Callable[[], bool]
    last_dispatch: datetime | None = None
    batch_started: datetime | None = None
    history_started: datetime | None = None

    def timely(self, at: datetime | None = None) -> bool:
        # 同批顺序投递可能持续多轮。按最近一次发起请求的时刻判断停顿，迟到回执不能续期。
        return _continuous(self.last_dispatch or self.now, at or timezone.now())

    def valid(self) -> bool:
        return self.revision is not None and not self.stopping() and self.revision == _revision() and self.timely()


def _tick(stopping: Callable[[], bool]) -> _Tick:
    previous = getattr(_scheduler, "previous", None)
    reset_reminder_scheduler()
    revision = _revision()
    now = timezone.now()
    # 恢复点前即便只错过一微秒也不补发。只有同一许可下的连续轮询才覆盖上一轮之后的时刻。
    start = now
    if (
        previous and revision is not None and previous.revision == revision
        and _continuous(previous.now, now)
    ):
        start = previous.now
    return _Tick(now, start, revision, stopping, batch_started=now)


@transaction.atomic
def _switch(account_id, service_id, counts, poll_start, allow_returned=False):
    lock_account(account_id)
    apply_terms(
        account_id, service_id, timezone.now(), counts=counts, poll_start=poll_start,
        allow_returned=allow_returned,
    )


def _current(plan: ReminderPlan, now: datetime) -> ShopOrder | None:
    term = terms.current_term(plan.account_id, plan.service_id, at=now)
    if not term or not term.reminder_limit:
        return None
    if term.subscription_starts_at <= plan.next_at:
        return term
    # 首次正常调度可跨越连续续订点。即使只有一微秒空档也不能跨期发送。
    continuous = terms.terms_for(plan.account_id, plan.service_id).filter(
        subscription_starts_at__lte=plan.next_at, subscription_expires_at=term.subscription_starts_at,
        reminder_limit__gt=0,
    ).exists()
    return term if continuous else None


def _deferred_claim_started_at(account_id: int, service_id: int, now: datetime) -> datetime | None:
    """读取本次额度交接仍未裁定领取的原始检查时间。"""
    for order in pending_terms(now).filter(account_id=account_id, service_id=service_id):
        claim = ReminderDelivery.objects.filter(
            plan__account_id=account_id,
            plan__service_id=service_id,
            plan__status__in=(ReminderPlan.Status.ACTIVE, ReminderPlan.Status.ENDED),
            status=Status.UNKNOWN,
            requested_at=None,
            checked_at__gte=max(now - MAX_POLL_GAP, order.subscription_starts_at - MAX_POLL_GAP),
            checked_at__lt=order.subscription_starts_at,
        ).filter(
            Q(reserved_version=None) | Q(reserved_version=F("plan__version")),
        ).order_by("checked_at").values_list("checked_at", flat=True).first()
        if claim is not None:
            return claim
    return None


@transaction.atomic
def _defer_term_handoff(plan_id: int, checked_at: datetime) -> None:
    """记录额度交接期间的待裁定触发，保留同一连续轮询窗口的复核入口。"""
    plan = ReminderPlan.objects.filter(
        pk=plan_id, status=ReminderPlan.Status.ACTIVE,
    ).first()
    if plan is None:
        return
    # 不推进计划指针。下一轮确认旧领取结束后，consume_trigger 会把这条记录
    # 从 SKIPPED 重新转为 UNKNOWN 并推进原触发点。
    ReminderDelivery.objects.get_or_create(
        plan=plan,
        scheduled_at=plan.next_at,
        defaults={
            "checked_at": checked_at,
            "reserved_version": plan.version,
            "status": Status.SKIPPED,
        },
    )


def _recipient(plan: ReminderPlan, now: datetime) -> bool:
    account = plan.account
    if not owner_available(account, plan.service_id):
        return False
    retry_at = account.bot.private_support_retry_at
    if retry_at and retry_at > now:
        return False
    return TelegramBotUser.objects.filter(
        user_id=account.user_id, bot_id=account.bot_id, private_seen=True,
        private_telegram_bot_id=account.telegram_bot_id,
    ).exists()


@transaction.atomic
def _prepare(
    plan_id: int, account_id: int, service_id: int, tick: _Tick, *, counts: dict[str, int] | None = None,
) -> ReminderPlan | str | None:
    lock_account(account_id)
    now = timezone.now()
    if not apply_terms(
        account_id, service_id, now, counts=counts, poll_start=tick.start,
        allow_returned=tick.start < tick.now,
    ):
        # 额度交接被旧期未决领取暂时阻塞时，先留下可重判定的领取记录。
        # 冷启动或超出连续轮询窗口不保留，后续按历史错过处理。
        if tick.start < tick.now:
            checked_at = _deferred_claim_started_at(account_id, service_id, now)
            if checked_at is not None:
                _defer_term_handoff(plan_id, checked_at)
        return Status.SKIPPED
    plan = ReminderPlan.objects.select_related("account__user", "account__bot").filter(
        pk=plan_id, status=ReminderPlan.Status.ACTIVE, next_at__lte=tick.now,
    ).first()
    if plan is None:
        return Status.SKIPPED
    if plan.next_at < tick.start:
        skip_history(
            plan, before=tick.start, now=now, counts=counts,
            allow_returned=tick.start < tick.now,
        )
        if plan.status != ReminderPlan.Status.ACTIVE or plan.next_at > tick.now:
            return None
    if not _current(plan, now):
        status = Status.EXPIRED
    elif not tick.valid() or not _recipient(plan, now):
        status = Status.MISSED
    else:
        return plan
    consume_trigger(plan, through=tick.now, status=status, now=now)
    return status


def _limit(bot: TelegramBot, error: HTTPError) -> None:
    retry = timezone.now() + timedelta(seconds=getattr(error, "retry_after", DEFAULT_RATE_LIMIT_SECONDS))
    TelegramBot.objects.filter(
        Q(private_support_retry_at=None) | Q(private_support_retry_at__lt=retry),
        pk=bot.pk, polling_generation=bot.polling_generation, token_ciphertext=bot.token_ciphertext,
        token_env_var=bot.token_env_var,
    ).update(private_support_retry_at=retry)


def _profile(plan: ReminderPlan, token: str, profiles: dict) -> TelegramBotAPITransport | None:
    if not token or telegram_bot_id_from_token(token) != plan.account.telegram_bot_id:
        return None
    if token not in profiles:
        # 同批共用身份核验结果，连接故障时不让同一令牌的超时阻塞后续机器人。
        profiles[token] = None
        try:
            transport = TelegramBotAPITransport(token, send_timeout=10)
            if transport.get_me().telegram_id != plan.account.telegram_bot_id:
                return None
            profiles[token] = transport
        except NETWORK_ERRORS as error:
            if isinstance(error, HTTPError) and error.code == 429:
                _limit(plan.account.bot, error)
            return None
    return profiles[token]


def _unchanged(current: ReminderPlan, original: ReminderPlan, token: str, tick: _Tick, now: datetime) -> bool:
    return (
        tick.valid() and _recipient(current, now)
        and current.account.bot.polling_generation == original.account.bot.polling_generation
        and current.account.bot.resolve_token() == token
        and current.account.user.telegram_id == original.account.user.telegram_id
    )


@transaction.atomic
def _reserve(original: ReminderPlan, tick: _Tick, token: str, ready: bool) -> ReminderDelivery | None:
    """网络预检后再次取锁。即使外发后崩溃，未知结果和下次触发时间也已共同提交。"""
    lock_account(original.account_id)
    now = timezone.now()
    if not apply_terms(
        original.account_id, original.service_id, now, poll_start=tick.start,
        allow_returned=tick.start < tick.now,
    ):
        return None
    plan = ReminderPlan.objects.select_related("account__user", "account__bot").filter(
        pk=original.pk, version=original.version, status=ReminderPlan.Status.ACTIVE, next_at=original.next_at,
    ).first()
    if plan is None:
        return None
    if not _current(plan, now):
        status = Status.EXPIRED
    elif not ready or not _unchanged(plan, original, token, tick, now):
        status = Status.MISSED
    else:
        status = Status.UNKNOWN
    return consume_trigger(plan, through=tick.now, status=status, now=now)


@transaction.atomic
def _permitted(
    original: ReminderPlan, token: str, tick: _Tick, *, dispatch_id: int | None = None,
) -> ShopOrder | None:
    lock_account(original.account_id)
    # 查额度期间也可能跨期。只允许在相同有效时段内完成复核，跨期时重新取一次。
    for _ in range(2):
        now = timezone.now()
        if pending_terms(now).filter(account_id=original.account_id, service_id=original.service_id).exists():
            if not apply_terms(
                original.account_id, original.service_id, now, poll_start=tick.start,
                claiming=original.pk, allow_returned=tick.start < tick.now,
            ):
                raise _PendingQuota
        current = ReminderPlan.objects.select_related("account__user", "account__bot").filter(
            pk=original.pk, version=original.version + 1,
        ).first()
        if not current or not _unchanged(current, original, token, tick, now):
            return None
        term = _current(original, now)
        if not term or not tick.timely():
            return None
        if timezone.now() >= term.subscription_expires_at:
            continue
        if dispatch_id is not None and not _release_claim(original, dispatch_id):
            return None
        return term
    return None


def _release_claim(plan: ReminderPlan, dispatch_id: int) -> bool:
    # 最终许可事务内校验计划与领取版本。提交后未知或迟到的回执不能占用下期名额。
    unchanged = ReminderPlan.objects.filter(pk=plan.pk, version=plan.version + 1)
    return bool(ReminderDelivery.objects.filter(
        Exists(unchanged), pk=dispatch_id, plan=plan, status=Status.UNKNOWN, reserved_version=plan.version + 1,
    ).update(reserved_version=None))


@transaction.atomic
def _yield_claim(plan: ReminderPlan, dispatch_id: int, tick: _Tick) -> bool:
    """仅原调度可在传输器明确未放行时退回本次领取。等候期间不持锁、不轮询。"""
    lock_account(plan.account_id)
    now = timezone.now()
    if not tick.timely(now) or not _current(plan, now):
        return False
    current = ReminderPlan.objects.filter(pk=plan.pk, version=plan.version + 1)
    if not current.exists() or not ReminderDelivery.objects.filter(
        Q(reserved_version=None) | Q(reserved_version=plan.version + 1),
        pk=dispatch_id, plan=plan, scheduled_at=plan.next_at, status=Status.UNKNOWN, requested_at=None,
        checked_at__gte=now - MAX_POLL_GAP, checked_at__lte=now,
    ).update(status=Status.SKIPPED, reserved_version=plan.version + 2):
        return False
    current.update(version=plan.version + 2, next_at=plan.next_at, status=ReminderPlan.Status.ACTIVE)
    return True


@transaction.atomic
def _renew_permission(
    plan: ReminderPlan, token: str, tick: _Tick, dispatch_id: int, previous: ShopOrder,
) -> ShopOrder | None:
    """仅在最终许可提交跨期、传输器尚未发起请求时，按原领取时间重新参与新期选择。"""
    lock_account(plan.account_id)
    now = timezone.now()
    term = _current(plan, now)
    if not term or not tick.timely():
        return None
    # 菜单会等待本次复核。如其他调度已完成降额，不再重新分配它已确定的名额。
    if term.reminder_limit < previous.reminder_limit and not pending_terms(now).filter(pk=term.pk).exists():
        return None
    if not ReminderDelivery.objects.filter(
        pk=dispatch_id, plan=plan, status=Status.UNKNOWN, reserved_version=None,
    ).update(reserved_version=plan.version + 1):
        return None
    return _permitted(plan, token, tick, dispatch_id=dispatch_id)


def record_acceptance(delivery_id: int, message_id: int, *, requested_at: datetime | None = None) -> bool:
    """只用原投递编号关联迟到的受理回执，不重发也不修改后续时段。"""
    if not is_valid_update_id(message_id):
        return False
    timing = {"requested_at": requested_at} if requested_at is not None else {}
    return bool(ReminderDelivery.objects.filter(pk=delivery_id, status=Status.UNKNOWN).update(
        status=Status.SENT, accepted_at=timezone.now(), message_id=message_id, reserved_version=None, **timing,
    ))


def _deliver(plan: ReminderPlan, tick: _Tick, profiles: dict) -> str:
    token = plan.account.bot.resolve_token()
    text = plan.text
    transport = _profile(plan, token, profiles) if text and tick.valid() else None
    delivery = _reserve(plan, tick, token, transport is not None)
    if not delivery:
        return Status.SKIPPED
    if delivery.status != Status.UNKNOWN:
        return delivery.status

    def permit_dispatch() -> bool:
        term = _permitted(plan, token, tick, dispatch_id=delivery.pk)
        now = timezone.now()
        if term and now >= term.subscription_expires_at and tick.timely(now):
            term = _renew_permission(plan, token, tick, delivery.pk, term)
            now = timezone.now()
        # 最终许可事务提交也可能停顿。只在即将外发时记进展，拒绝或回执未知同样计入。
        if (
            not term
            or now >= term.subscription_expires_at
            or not tick.timely(now)
            or not _continuous(delivery.checked_at, now)
        ):
            return False
        delivery.requested_at = now
        tick.last_dispatch = now
        return True

    try:
        transport.polling_permitted = permit_dispatch
        if not _permitted(plan, token, tick):
            raise TelegramNetworkDisabled()
        # 未提供最终回调的传输器只能用调用开始时刻。回执写回前崩溃则只保留领取时间。
        delivery.requested_at = timezone.now()
        message_id = transport.send_message_with_id(plan.account.user.telegram_id, f"【私人定时提醒】\n{text}")
    except (_PendingQuota, TelegramNetworkDisabled) as error:
        if isinstance(error, _PendingQuota) and _yield_claim(plan, delivery.pk, tick):
            return Status.SKIPPED
        status = Status.MISSED if _current(plan, timezone.now()) else Status.EXPIRED
    except (TelegramReplyRejected, TelegramCredentialsRejected):
        status = Status.FAILED
    except HTTPError as error:
        if error.code == 429:
            _limit(plan.account.bot, error)
        status = Status.FAILED if 400 <= error.code < 500 else Status.UNKNOWN
    except NETWORK_ERRORS:
        # 异常可能含令牌、网址和私聊内容。任何不确定的发送结果都不能重试。
        status = Status.UNKNOWN
    else:
        tick.last_dispatch = delivery.requested_at
        if record_acceptance(delivery.pk, message_id, requested_at=delivery.requested_at):
            return Status.SENT
        status = Status.UNKNOWN
    ReminderDelivery.objects.filter(pk=delivery.pk, status=Status.UNKNOWN).update(
        status=status, requested_at=None if status in (Status.MISSED, Status.EXPIRED) else delivery.requested_at,
        reserved_version=None,
    )
    return status


def _due_plans(tick: _Tick) -> Iterator[tuple[int, int, int]]:
    """先取当前窗口，再结转周期历史，最后才限制纯历史积压。"""
    due = ReminderPlan.objects.filter(
        status=ReminderPlan.Status.ACTIVE, next_at__lte=tick.now,
    ).values_list("pk", "account_id", "service_id")
    timely = due.filter(next_at__gte=tick.start).order_by("pk")
    page = list(timely[:MAX_BATCH])
    spare = MAX_BATCH - len(page)
    while page:
        yield from page
        if len(page) < MAX_BATCH or tick.stopping():
            break
        page = list(timely.filter(pk__gt=page[-1][0])[:MAX_BATCH])
    if tick.stopping():
        return
    # 传输器明确未放行后退回的单次触发，仍属于当前连续轮询窗口。
    # 即使本轮已有 MAX_BATCH 条准时提醒，也必须优先重新参与额度裁定，不能被历史容量吞掉。
    returned = ReminderPlan.objects.filter(
        status=ReminderPlan.Status.ACTIVE, next_at__lt=tick.start, next_at__lte=tick.now,
        kind=ReminderPlan.Kind.ONCE,
        deliveries__scheduled_at=F("next_at"), deliveries__status=Status.SKIPPED,
        deliveries__reserved_version=F("version"), deliveries__requested_at=None,
        deliveries__checked_at__gte=tick.now - MAX_POLL_GAP,
        deliveries__checked_at__lte=tick.now,
    ).order_by("next_at", "pk").values_list("pk", "account_id", "service_id")
    returned_rows = list(returned)
    yield from returned_rows
    returned_ids = [row[0] for row in returned_rows]
    # 每日和每周计划要先由 _prepare 跳过停机期间，才知道是否进入本次窗口。
    # 在这次判定前不能把它们当成可丢弃的纯历史记录而受一次性批量上限限制。
    periodic = ReminderPlan.objects.filter(
        status=ReminderPlan.Status.ACTIVE, next_at__lt=tick.start, next_at__lte=tick.now,
        kind__in=(ReminderPlan.Kind.DAILY, ReminderPlan.Kind.WEEKLY),
    ).order_by("next_at", "pk").values_list("pk", "account_id", "service_id")
    # 使用数据库游标分块读取。周期计划仍持续推进，避免漏掉恢复窗口，
    # 但每轮最多占用半个轮询窗口，给处理期间新到期的计划留出实时扫描机会。
    budget_started = tick.batch_started or timezone.now()
    tick.history_started = budget_started
    for row in periodic.iterator(chunk_size=MAX_BATCH):
        if tick.stopping():
            return
        if timezone.now() - tick.history_started >= HISTORY_BUDGET:
            # 历史推进期间可能有新计划到点。将当前轮询时刻前移并立即补扫这段
            # 实时窗口，避免下一轮因 previous.now 与当前时间间隔过大而跳过触发点。
            previous_now = tick.now
            tick.now = timezone.now()
            fresh = ReminderPlan.objects.filter(
                status=ReminderPlan.Status.ACTIVE,
                next_at__gt=previous_now,
                next_at__lte=tick.now,
            ).order_by("next_at", "pk").values_list("pk", "account_id", "service_id")
            tick.history_started = None
            yield from fresh
            # 保留预算耗尽前的轮询水位。新鲜计划已按推进后的时刻处理，
            # 尚未扫描的周期计划则必须在下一轮沿用原连续窗口推进到当前触发点。
            tick.now = previous_now
            return
        yield row
    tick.history_started = None
    # 仅对仍然纯历史的一次性计划使用首批空余容量，避免停机积压阻塞当前窗口。
    if spare:
        yield from list(due.filter(
            next_at__lt=tick.start, kind=ReminderPlan.Kind.ONCE,
        ).exclude(pk__in=returned_ids).order_by("next_at", "pk")[:spare])


def deliver_reminder_batch(*, stopping: Callable[[], bool] = lambda: False) -> dict[str, int]:
    """常驻每秒调用。即使本秒无人到点，也按期切换新额度。"""
    counts = dict.fromkeys(Status.values, 0)
    tick = _tick(stopping)
    profiles = {}
    for account_id, service_id in list(pending_terms(tick.now).values_list("account_id", "service_id")[:MAX_BATCH]):
        if stopping():
            return counts
        _switch(account_id, service_id, counts, tick.start, tick.start < tick.now)
    for plan_id, account_id, service_id in _due_plans(tick):
        if stopping():
            return counts
        result = _prepare(plan_id, account_id, service_id, tick, counts=counts)
        if result is None:
            continue
        if isinstance(result, ReminderPlan):
            result = _deliver(result, tick, profiles)
        counts[result] += 1
    if not stopping():
        _scheduler.previous = tick
    return counts
