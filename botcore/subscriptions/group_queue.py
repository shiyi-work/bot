"""按原订单记录一次转人工提醒、一次满时提醒，按来源机器人维持每日汇总周期。"""

from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, Min, OuterRef, Q

from botcore.db_retry import retry_sqlite_write
from botcore.tron.persistence import reserve_sqlite_write

from .group_models import SubscriptionGroup, SubscriptionGroupDigest as Digest, SubscriptionGroupNotice as Notice
from .hold_models import SubscriptionHold as Hold


HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
BATCH_SIZE = 20
_STAGES = (
    (Notice.Kind.INITIAL, timedelta(0), HOUR),
    (Notice.Kind.HOUR, HOUR, DAY + HOUR),
)


def manual_orders(digest, now):
    # 换群、换机器人身份后，不能把旧绑定下的待办转投新目的地。
    return Hold.objects.filter(
        status=Hold.Status.MANUAL, manual_at__gte=digest.bound_at, manual_at__lte=now,
        order__account__bot_id=digest.bot_id, order__account__telegram_bot_id=digest.telegram_bot_id,
    )


def _due_orders(rows, now, kind, age, expiry):
    existing = Notice.objects.filter(hold_id=OuterRef("pk"), kind=kind)
    return rows.filter(manual_at__lte=now - age, manual_at__gt=now - expiry).filter(~Exists(existing))


def _order_notices(rows, now, target):
    for kind, age, expiry in _STAGES:
        due = _due_orders(rows, now, kind, age, expiry)
        for hold_id, start in due.order_by("manual_at", "id").values_list("id", "manual_at")[:BATCH_SIZE]:
            Notice.objects.get_or_create(
                event_key=f"{kind}:{hold_id}",
                defaults={**target, "hold_id": hold_id, "kind": kind, "expires_at": start + expiry},
            )


def same_cycle(digest, earliest, since):
    # 进程可能错过清零瞬间。仅在当前最早待办晚于上次周期时，回溯相接的待办时段。
    if earliest <= since:
        return True
    intervals = Hold.objects.filter(
        order__account__bot_id=digest.bot_id, order__account__telegram_bot_id=digest.telegram_bot_id,
        manual_at__gte=digest.bound_at, manual_at__lt=earliest, resolved_at__gte=since,
    ).order_by("-manual_at").values_list("manual_at", "resolved_at")
    for start, end in intervals.iterator():
        if end >= earliest:
            earliest = start
            if earliest <= since:
                return True
    return False


def _summary(digest, earliest, now, target):
    due = digest.next_summary_at
    if earliest is None:
        due = None
    elif due and due <= now and not same_cycle(digest, earliest, due - DAY):
        due = None
    if due is None and earliest and earliest + HOUR <= now:
        due = earliest + HOUR + DAY
    if due and due <= now:
        # 停机多日只保留最近一个周期的当前汇总，下一期仍按原时间表。
        due += ((now - due) // DAY) * DAY
        Notice.objects.get_or_create(
            event_key=f"summary:{digest.binding.hex}:{due.isoformat()}",
            defaults={**target, "kind": Notice.Kind.SUMMARY, "expires_at": due + DAY},
        )
        due += DAY
    if due != digest.next_summary_at:
        digest.next_summary_at = due
        digest.save(update_fields=["next_summary_at"])


@retry_sqlite_write
@transaction.atomic
def _schedule_one(binding, now):
    query = Digest.objects.filter(binding=binding)
    reserve_sqlite_write(query, "next_summary_at")
    digest = query.select_for_update().first()
    if not digest:
        return
    # 锁定原绑定后再读关联群，配置变更不会把任务指向错误的群组。
    chat_id = digest.bot_group.group.telegram_id
    if not SubscriptionGroup.objects.filter(pk=1, chat_id=chat_id).exists():
        return
    orders = manual_orders(digest, now)
    target = {
        "bot_id": digest.bot_id, "telegram_bot_id": digest.telegram_bot_id,
        "binding": binding, "chat_id": chat_id, "next_attempt_at": now, "created_at": now,
    }
    earliest = orders.aggregate(first=Min("manual_at"))["first"]
    if earliest:
        _order_notices(orders, now, target)
    else:
        Notice.objects.filter(binding=binding, status=Notice.Status.PENDING).exclude(kind=Notice.Kind.TEST).update(
            status=Notice.Status.CANCELLED, finished_at=now, detail="该机器人的待办已清零。",
        )
    _summary(digest, earliest, now, target)


def schedule_notifications(now):
    # 长期待办每天只需要一次汇总，先只读筛选，避免每秒对每个机器人加写锁。
    pending = Hold.objects.filter(
        status=Hold.Status.MANUAL, manual_at__gte=OuterRef("bound_at"), manual_at__lte=now,
        order__account__bot_id=OuterRef("bot_id"), order__account__telegram_bot_id=OuterRef("telegram_bot_id"),
    )
    ready = (
        Q(next_summary_at__lte=now)
        | (Q(next_summary_at__isnull=False) & ~Exists(pending))
        | (Q(next_summary_at__isnull=True) & Exists(pending.filter(manual_at__lte=now - HOUR)))
    )
    for stage in _STAGES:
        ready |= Exists(_due_orders(pending, now, *stage))
    senders = Digest.objects.filter(ready)
    for binding in senders.values_list("binding", flat=True):
        _schedule_one(binding, now)
