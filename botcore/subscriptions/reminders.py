"""私人定时提醒。与购买共用账户锁，按已交付订单时段判定权益。"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from botcore.bot.transport import is_valid_update_id
from botcore.commerce.models import ShopAccount, ShopOrder
from botcore.crypto import encrypt_text
from botcore.modules import module_revision
from botcore.subscriptions import terms
from botcore.subscriptions.models import SubscriptionService
from botcore.subscriptions.reminder_models import ReminderDelivery, ReminderPlan, ReminderSelection
from botcore.tron.persistence import reserve_sqlite_write


MAX_POLL_GAP = timedelta(seconds=2)


class ReminderError(ValueError):
    """仅返回可展示给本人的错误，不拼接私聊输入。"""


_REMINDER_PLAN_FIELDS = (
    "pk", "account_id", "service_id", "kind", "next_at", "status", "pause_reason", "version",
)


def reminder_plan_queryset(account_id: int, service_id: int):
    """按展示字段读取计划，正文密文只在详情或投递边界显式读取。"""
    return (
        ReminderPlan.objects.filter(account_id=account_id, service_id=service_id)
        .exclude(status=ReminderPlan.Status.DELETED)
        .order_by("pk")
        .only(*_REMINDER_PLAN_FIELDS)
    )


class ReminderPlanCollection:
    """保留列表式接口，但把计划查询延迟到访问、切片时执行。"""

    def __init__(self, queryset, *, overrides: dict[int, ReminderPlan] | None = None):
        self._queryset = queryset
        self._overrides = overrides or {}

    def _apply(self, plan: ReminderPlan) -> ReminderPlan:
        return self._overrides.get(plan.pk, plan)

    def __iter__(self) -> Iterator[ReminderPlan]:
        for plan in self._queryset.iterator():
            yield self._apply(plan)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self._apply(plan) for plan in self._queryset[index]]
        if index < 0:
            index += self._queryset.count()
            if index < 0:
                raise IndexError("提醒计划索引超出范围")
        return self._apply(self._queryset[index])

    def __len__(self) -> int:
        return self._queryset.count()

    def __bool__(self) -> bool:
        return self._queryset.exists()

    def __eq__(self, other) -> bool:
        if isinstance(other, (list, tuple)):
            return list(self) == list(other)
        return NotImplemented

    def page(self, page: int, page_size: int) -> tuple[list[ReminderPlan], bool]:
        start = (page - 1) * page_size
        entries = [self._apply(plan) for plan in self._queryset[start:start + page_size + 1]]
        return entries[:page_size], len(entries) > page_size

    def get(self, plan_id: int) -> ReminderPlan | None:
        plan = self._queryset.filter(pk=plan_id).first()
        return self._apply(plan) if plan else None

    def active_queryset(self):
        excluded = [
            pk for pk, plan in self._overrides.items() if plan.status != ReminderPlan.Status.ACTIVE
        ]
        queryset = self._queryset.filter(status=ReminderPlan.Status.ACTIVE)
        return queryset.exclude(pk__in=excluded) if excluded else queryset

    def active_ids(self, ids: list[int]) -> list[int]:
        if not ids:
            return []
        active = set(self.active_queryset().filter(pk__in=ids).values_list("pk", flat=True))
        for pk, plan in self._overrides.items():
            if pk not in ids:
                continue
            if plan.status == ReminderPlan.Status.ACTIVE:
                active.add(pk)
            else:
                active.discard(pk)
        return [pk for pk in ids if pk in active]


@dataclass(frozen=True)
class ReminderState:
    plans: ReminderPlanCollection
    term: ShopOrder | None
    next_term: ShopOrder | None
    selected_ids: list[int]
    selection_version: int
    delete_term_id: int
    used_count: int | None = None

    @property
    def used(self) -> int:
        return self.used_count if self.used_count is not None else sum(
            plan.status == ReminderPlan.Status.ACTIVE for plan in self.plans
        )

    @property
    def limit(self) -> int:
        return self.term.reminder_limit if self.term else 0


def lock_account(account_id: int) -> ShopAccount:
    accounts = ShopAccount.objects.filter(pk=account_id)
    reserve_sqlite_write(accounts, "trx_balance_sun")
    account = accounts.select_for_update().first()
    if account is None:
        raise ReminderError("请重新打开我的订阅。")
    return account


def owner_available(account: ShopAccount, service_id: int) -> bool:
    # 服务下架不影响已售权益。机器人重绑后，旧账户不可随新身份访问。
    return (
        account.bot.enabled and account.bot.telegram_id == account.telegram_bot_id
        and account.user.is_active and not account.user.is_bot and is_valid_update_id(account.user.telegram_id)
        and SubscriptionService.objects.filter(
            pk=service_id, kind="reminder", bot_id=account.bot_id, telegram_bot_id=account.telegram_bot_id,
        ).exists()
    )


def following_time(plan: ReminderPlan, after: datetime) -> datetime | None:
    """首版使用北京时间，保留原时分和星期，不按本次实际处理时间顺延。"""
    if plan.next_at > after:
        return plan.next_at
    if plan.kind == ReminderPlan.Kind.ONCE:
        return None
    step = timedelta(days=1 if plan.kind == ReminderPlan.Kind.DAILY else 7)
    try:
        return plan.next_at + ((after - plan.next_at) // step + 1) * step
    except OverflowError:
        return None


def consume_trigger(plan: ReminderPlan, *, through: datetime, status: str, now: datetime) -> ReminderDelivery | None:
    """持有账户写锁，记录与推进在同一事务内完成。"""
    reserved = plan.version + 1 if status == ReminderDelivery.Status.UNKNOWN else None
    delivery, created = ReminderDelivery.objects.get_or_create(
        plan=plan, scheduled_at=plan.next_at,
        defaults={"status": status, "checked_at": now, "reserved_version": reserved},
    )
    # 只有传输器明确未放行、原子退回且版本未变的触发可以再次判定，未知结果一律不能重试。
    if (
        not created and delivery.status == ReminderDelivery.Status.SKIPPED
        and delivery.reserved_version == plan.version and delivery.requested_at is None
    ):
        # 沿用首次检查时间，不能因多次让出而延长原轮询窗口。
        if reserved and not timedelta(0) <= now - delivery.checked_at <= MAX_POLL_GAP:
            status, reserved = ReminderDelivery.Status.MISSED, None
        delivery.status, delivery.reserved_version = status, reserved
        delivery.save(update_fields=["status", "reserved_version"])
        created = True
    next_at = following_time(plan, through)
    if next_at is None:
        plan.status = ReminderPlan.Status.ENDED
    else:
        plan.next_at = next_at
    plan.version += 1
    plan.save(update_fields=["status", "next_at", "version"])
    # 即使误恢复了旧计划指针，已领取的任务也不能再发。
    return delivery if created else None


def skip_history(
    plan: ReminderPlan, *, before: datetime, now: datetime, counts: dict[str, int] | None = None,
    allow_returned: bool = False,
) -> None:
    """每个权益时段和空档分别记下首个历史触发点，不能拿恢复时的订阅状态代替历史。"""
    # 传输器明确未放行时，原调度会把领取退回为 SKIPPED 并保留原定时刻。
    # 同一连续轮询窗口内必须让它重新参与裁定，不能被历史推进直接记成 MISSED。
    # 冷启动时 before 与 now 相同，仍遵循错过触发点不补发。
    if (
        allow_returned
        and plan.status == ReminderPlan.Status.ACTIVE
        and plan.next_at < before
        and ReminderDelivery.objects.filter(
            plan=plan, scheduled_at=plan.next_at, status=ReminderDelivery.Status.SKIPPED,
            reserved_version=plan.version, requested_at=None,
            checked_at__gte=now - MAX_POLL_GAP, checked_at__lte=now,
        ).exists()
    ):
        return
    while plan.status == ReminderPlan.Status.ACTIVE and plan.next_at < before:
        scope = (plan.account_id, plan.service_id)
        term = terms.current_term(*scope, at=plan.next_at)
        if term:
            boundary = term.subscription_expires_at
        else:
            following = terms.next_term(*scope, at=plan.next_at)
            boundary = following.subscription_starts_at if following else before
        status = ReminderDelivery.Status.MISSED if term and term.reminder_limit else ReminderDelivery.Status.EXPIRED
        recorded = consume_trigger(
            plan, through=min(before, boundary) - timedelta(microseconds=1), now=now, status=status,
        )
        if recorded and counts is not None:
            counts[status] += 1


def _pause(plan: ReminderPlan, reason: str) -> None:
    plan.status = ReminderPlan.Status.PAUSED
    plan.pause_reason = reason
    plan.version += 1
    plan.save(update_fields=["status", "pause_reason", "version"])


def pending_terms(now: datetime):
    return ShopOrder.objects.filter(
        status=ShopOrder.Status.DELIVERED, reminder_limit__gt=0, subscription_starts_at__lte=now,
        service__kind="reminder", reminder_selection__applied_at__isnull=True,
    ).order_by("subscription_starts_at", "pk")


def _recent_claims(order: ShopOrder, now: datetime) -> tuple[dict[int, datetime], set[int]]:
    """旧期已发的请求不占额。保留新期已发的原定时刻，并单独列出仍待判定的旧领取。"""
    start = order.subscription_starts_at
    pending = Q(
        status=ReminderDelivery.Status.UNKNOWN, requested_at=None, checked_at__gte=now - MAX_POLL_GAP,
    ) & (Q(reserved_version=None) | Q(reserved_version=F("plan__version")))
    claims = ReminderDelivery.objects.filter(
        pending | Q(requested_at__gte=start),
        plan__account_id=order.account_id, plan__service_id=order.service_id,
        plan__status__in=[ReminderPlan.Status.ACTIVE, ReminderPlan.Status.ENDED],
        checked_at__gte=start - MAX_POLL_GAP, checked_at__lt=start,
    ).values_list("plan_id", "scheduled_at", "requested_at")
    reserved, unsettled = {}, set()
    for plan_id, scheduled_at, requested_at in claims:
        reserved[plan_id] = scheduled_at
        if requested_at is None:
            unsettled.add(plan_id)
    return reserved, unsettled


def _over_quota(
    active: list[ReminderPlan], selected: set[int], reserved: dict[int, datetime], limit: int,
) -> list[ReminderPlan]:
    active.sort(key=lambda plan: (plan.pk not in selected, reserved.get(plan.pk, plan.next_at), plan.pk))
    return active[limit:]


def _preview_quota(
    active: list[ReminderPlan], selected: set[int], reserved: dict[int, datetime], order: ShopOrder,
) -> dict[int, ReminderPlan]:
    """菜单只预览新时段内的未来计划，保留库中旧触发点及版本供调度和买家修改。"""
    cutoff = order.subscription_starts_at - timedelta(microseconds=1)
    for plan in active:
        if plan.pk in reserved or plan.next_at > cutoff:
            continue
        future = following_time(plan, cutoff)
        if future is None:
            plan.status = ReminderPlan.Status.ENDED
        else:
            plan.next_at = future
    eligible = [plan for plan in active if plan.status == ReminderPlan.Status.ACTIVE or plan.pk in reserved]
    for plan in _over_quota(eligible, selected, reserved, order.reminder_limit):
        plan.status = ReminderPlan.Status.PAUSED
        plan.pause_reason = ReminderPlan.PauseReason.QUOTA
    return {plan.pk: plan for plan in active}


def apply_terms(
    account_id: int, service_id: int, now: datetime, *,
    counts: dict[str, int] | None = None, poll_start: datetime | None = None,
    preview: dict[int, ReminderPlan] | None = None, claiming: int | None = None,
    allow_returned: bool = False,
) -> bool:
    """持有账户写锁逐段结转。返回 False 表示仍待原调度裁定，其他调度不能消费触发。"""
    plans = ReminderPlan.objects.filter(account_id=account_id, service_id=service_id).only(*_REMINDER_PLAN_FIELDS)
    for order in pending_terms(now).filter(account_id=account_id, service_id=service_id):
        selection, _ = ReminderSelection.objects.get_or_create(order=order)
        selected = set(selection.plan_ids)
        before = order.subscription_starts_at
        # 续期可能落在两次轮询之间。菜单也会结转额度，须给调度器留出尚未判定的触发点。
        # 只有调度器能确定本轮是否连续，重启、断网仍按实际窗口跳过历史。
        earliest = poll_start if poll_start is not None else now - MAX_POLL_GAP
        reserved, unsettled = {}, set()
        previous = terms.terms_for(account_id, service_id).filter(
            subscription_expires_at=before, reminder_limit__gt=0,
        ).first()
        if previous:
            if previous.reminder_limit > order.reminder_limit:
                reserved, unsettled = _recent_claims(order, now)
            before = min(earliest, before)
        # 领取使一次性计划暂时显示为结束，周期计划已指向下一次。两者都按原时刻排序。
        active = list(plans.filter(Q(status=ReminderPlan.Status.ACTIVE) | Q(pk__in=reserved)))
        # 菜单和旁路调度都不能代替领取者判定旧期是否已发。多个领取者同刻跨期时，
        # 即使全部按原时刻参与排序仍能入选的可以先发，等其余领取明确后再永久结转。
        if unsettled and unsettled != {claiming}:
            if claiming in unsettled:
                excluded = _over_quota(active, selected, reserved, order.reminder_limit)
                return all(plan.pk != claiming for plan in excluded)
            if preview is not None:
                confirmed = {pk: at for pk, at in reserved.items() if pk not in unsettled}
                preview.update(_preview_quota(active, selected, confirmed, order))
            return False
        for plan in active:
            # 过期重购时先去掉历史触发，避免过期的一次性计划占用新额度。
            skip_history(plan, before=before, now=now, counts=counts, allow_returned=allow_returned)
        active = [plan for plan in active if plan.status == ReminderPlan.Status.ACTIVE or plan.pk in reserved]
        # 菜单不知道上一轮轮询是否连续。若仍有待判定的旧触发参与降额，留给实际轮询
        # 或窗口结束后的下一次访问结转，避免重启跳过旧触发后永久占掉新套餐的名额。
        if poll_start is None and len(active) > order.reminder_limit and any(
            plan.pk not in reserved and plan.next_at < order.subscription_starts_at for plan in active
        ):
            if preview is not None:
                preview.update(_preview_quota(active, selected, reserved, order))
            return False
        for plan in _over_quota(active, selected, reserved, order.reminder_limit):
            _pause(plan, ReminderPlan.PauseReason.QUOTA)
        selection.applied_at = now
        selection.save(update_fields=["applied_at"])
    return True


def _delete_term_id(account_id: int, service_id: int, term: ShopOrder | None, now: datetime) -> int:
    if term:
        return term.pk
    # 每段到期窗口独立绑定，重购后再次到期不能复用上一次的删除确认。
    last_id = terms.terms_for(account_id, service_id).filter(
        subscription_expires_at__lte=now,
    ).order_by("-subscription_expires_at", "-pk").values_list("pk", flat=True).first()
    return -(last_id or 0)


def _locked_scope(
    account_id: int, service_id: int, at: datetime | None, *,
    allow_expired: bool = False, expected_term_id: int | None = None,
    preview: dict[int, ReminderPlan] | None = None,
) -> tuple[datetime, ShopOrder | None]:
    account = lock_account(account_id)
    if module_revision("telegram", "subscriptions") is None or not owner_available(account, service_id):
        raise ReminderError("提醒服务暂不可用，请重新打开我的订阅。")
    now = at or timezone.now()
    term = terms.current_term(account_id, service_id, at=now)
    if not allow_expired and not (term and term.reminder_limit > 0):
        raise ReminderError("订阅已失效，请先续订。")
    if expected_term_id is not None and expected_term_id != _delete_term_id(account_id, service_id, term, now):
        raise ReminderError("本期订阅已结束，请刷新后重试。")
    apply_terms(account_id, service_id, now, preview=preview)
    return now, term


@transaction.atomic
def reminder_state(account_id: int, service_id: int, *, at=None) -> ReminderState:
    preview = {}
    now, term = _locked_scope(account_id, service_id, at, allow_expired=True, preview=preview)
    upcoming = terms.next_term(account_id, service_id, at=now)
    choice = ReminderSelection.objects.filter(order=upcoming).first() if upcoming else None
    plans = reminder_plan_queryset(account_id, service_id)
    plan_collection = ReminderPlanCollection(plans, overrides=preview)
    # 额度统计走聚合查询，避免为菜单加载所有计划正文。
    used_count = ReminderPlan.objects.filter(
        account_id=account_id, service_id=service_id, status=ReminderPlan.Status.ACTIVE,
    ).count()
    if preview:
        # 预览只保存状态差异，按状态列校正额度，不重新读取正文。
        persisted = dict(ReminderPlan.objects.filter(pk__in=preview).values_list("pk", "status"))
        used_count += sum(
            (persisted.get(pk) != ReminderPlan.Status.ACTIVE) - (plan.status != ReminderPlan.Status.ACTIVE)
            for pk, plan in preview.items()
            if pk in persisted
        )
    selected = plan_collection.active_ids(choice.plan_ids) if choice and choice.plan_ids else []
    return ReminderState(
        plan_collection, term, upcoming, selected,
        choice.version if choice else 0, _delete_term_id(account_id, service_id, term, now), used_count,
    )


def _check_space(account_id, service_id, term):
    used = ReminderPlan.objects.filter(
        account_id=account_id, service_id=service_id, status=ReminderPlan.Status.ACTIVE,
    ).count()
    if used >= term.reminder_limit:
        raise ReminderError("启用的提醒已达当前套餐上限，请先暂停或删除其他提醒。")


def _validate(kind, next_at, text):
    if kind not in ReminderPlan.Kind.values:
        raise ReminderError("请选择一次性、每日或每周提醒。")
    if not isinstance(next_at, datetime) or timezone.is_naive(next_at):
        raise ReminderError("请重新填写提醒时间。")
    if not isinstance(text, str) or not text.strip() or len(text) > 1000:
        raise ReminderError("请输入 1 至 1000 字的提醒正文。")
    try:
        timezone.localtime(next_at, timezone.get_default_timezone())
        return next_at.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ReminderError("提醒时间超出支持范围。") from None


@transaction.atomic
def create_reminder(
    account_id: int, service_id: int, *, request_id: UUID, kind: str, next_at: datetime, text: str, at=None,
    expected_term_id: int | None = None,
) -> ReminderPlan:
    next_at = _validate(kind, next_at, text)
    if not isinstance(request_id, UUID):
        raise ReminderError("确认已过期，请重新创建提醒。")
    now, term = _locked_scope(account_id, service_id, at, expected_term_id=expected_term_id)
    digest = salted_hmac(
        "reminder.create", f"{request_id}:{service_id}:{kind}:{next_at.isoformat()}:{text}", algorithm="sha256",
    ).hexdigest()
    previous = ReminderPlan.objects.filter(account_id=account_id, request_id=request_id).first()
    if previous:
        if previous.request_digest != digest:
            raise ReminderError("这次确认已用于其他内容，请重新创建提醒。")
        return previous
    if next_at <= now:
        raise ReminderError("请选择未来的提醒时间。")
    _check_space(account_id, service_id, term)
    return ReminderPlan.objects.create(
        account_id=account_id, service_id=service_id, request_id=request_id, request_digest=digest, kind=kind,
        next_at=next_at, ciphertext=encrypt_text(">" + text), created_at=now,
    )


def _owned_plan(account_id, service_id, plan_id, version):
    plan = ReminderPlan.objects.filter(pk=plan_id, account_id=account_id, service_id=service_id).first()
    if not plan or plan.status == ReminderPlan.Status.DELETED or plan.version != version:
        raise ReminderError("提醒已变化，请刷新后重试。")
    return plan


@transaction.atomic
def edit_reminder(
    account_id: int, service_id: int, plan_id: int, *, version: int, kind: str, next_at: datetime, text: str, at=None,
    expected_term_id: int | None = None,
) -> ReminderPlan:
    now, _ = _locked_scope(account_id, service_id, at, expected_term_id=expected_term_id)
    plan = _owned_plan(account_id, service_id, plan_id, version)
    if plan.status == ReminderPlan.Status.ENDED:
        raise ReminderError("该提醒已结束，请重新创建。")
    plan.next_at = _validate(kind, next_at, text)
    if plan.next_at <= now:
        raise ReminderError("请选择未来的提醒时间。")
    plan.kind = kind
    plan.ciphertext = encrypt_text(">" + text)
    plan.version += 1
    plan.save(update_fields=["kind", "next_at", "ciphertext", "version"])
    return plan


@transaction.atomic
def pause_reminder(
    account_id: int, service_id: int, plan_id: int, *, version: int, at=None, expected_term_id: int | None = None,
) -> ReminderPlan:
    _locked_scope(account_id, service_id, at, expected_term_id=expected_term_id)
    plan = _owned_plan(account_id, service_id, plan_id, version)
    if plan.status != ReminderPlan.Status.ACTIVE:
        raise ReminderError("只能暂停已启用的提醒。")
    _pause(plan, ReminderPlan.PauseReason.BUYER)
    return plan


@transaction.atomic
def resume_reminder(
    account_id: int, service_id: int, plan_id: int, *, version: int, at=None, expected_term_id: int | None = None,
) -> ReminderPlan:
    now, term = _locked_scope(account_id, service_id, at, expected_term_id=expected_term_id)
    plan = _owned_plan(account_id, service_id, plan_id, version)
    if plan.status != ReminderPlan.Status.PAUSED:
        raise ReminderError("只能恢复已暂停的提醒。")
    _check_space(account_id, service_id, term)
    next_at = following_time(plan, now)
    if next_at is None:
        raise ReminderError("原定时间已过，请先修改提醒时间。")
    plan.status = ReminderPlan.Status.ACTIVE
    plan.pause_reason = ""
    plan.next_at = next_at
    plan.version += 1
    plan.save(update_fields=["status", "pause_reason", "next_at", "version"])
    return plan


@transaction.atomic
def delete_reminder(
    account_id: int, service_id: int, plan_id: int, *, version: int, at=None, expected_term_id: int | None = None,
) -> ReminderPlan:
    _locked_scope(account_id, service_id, at, allow_expired=True, expected_term_id=expected_term_id)
    plan = _owned_plan(account_id, service_id, plan_id, version)
    plan.status = ReminderPlan.Status.DELETED
    plan.pause_reason = ""
    plan.ciphertext = ""
    plan.version += 1
    plan.save(update_fields=["status", "pause_reason", "ciphertext", "version"])
    return plan


@transaction.atomic
def select_reminders(
    account_id: int, service_id: int, *, order_id: int, plan_ids: list[int], version: int, at=None,
) -> None:
    now, term = _locked_scope(account_id, service_id, at)
    upcoming = terms.next_term(account_id, service_id, at=now)
    if not upcoming or upcoming.pk != order_id or not 0 < upcoming.reminder_limit < term.reminder_limit:
        raise ReminderError("本次选择已失效，请查看最新套餐。")
    if (
        not isinstance(plan_ids, list) or not all(is_valid_update_id(pk) for pk in plan_ids)
        or len(plan_ids) != len(set(plan_ids)) or len(plan_ids) > upcoming.reminder_limit
    ):
        raise ReminderError("请在新套餐额度内选择保留的提醒。")
    active = ReminderPlan.objects.filter(
        account_id=account_id, service_id=service_id, pk__in=plan_ids, status=ReminderPlan.Status.ACTIVE,
    )
    if active.count() != len(plan_ids):
        raise ReminderError("可选提醒已变化，请刷新后重试。")
    choice, _ = ReminderSelection.objects.get_or_create(order=upcoming)
    if choice.version != version or choice.applied_at:
        if not choice.applied_at and choice.plan_ids == sorted(plan_ids):
            return
        raise ReminderError("选择已更新，请刷新后重试。")
    choice.plan_ids = sorted(plan_ids)
    choice.version += 1
    choice.save(update_fields=["version", "plan_ids"])
