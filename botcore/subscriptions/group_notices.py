"""订阅管理群投递。只有明确未投递的临时错误才能重试，受理结果未知时停止发送。"""

from datetime import timedelta
from http.client import HTTPException
from urllib.error import HTTPError

from django.db import transaction
from django.db.models import Count, F, Min, Q
from django.utils import timezone

from botcore.bot.transport import (
    TelegramBotAPITransport, TelegramCredentialsRejected, TelegramNetworkDisabled,
    TelegramRateLimited, TelegramReplyRejected,
)
from botcore.models import TelegramBot

from .group_models import SubscriptionGroup, SubscriptionGroupDigest as Digest, SubscriptionGroupNotice as Notice
from .group_queue import BATCH_SIZE, HOUR, manual_orders, same_cycle, schedule_notifications
from .group_settings import delivery_revision, group_links, sender_problem


_BACKOFF = (30, 120, 300)
_LEASE = timedelta(seconds=90)
_REQUEST_ERRORS = (HTTPException, OSError, RuntimeError, ValueError)


def _summary_snapshot(notice, digest, now):
    """读取汇总对应的周期、待办数量和最早待办时间。"""
    orders = manual_orders(digest, now)
    summary = orders.aggregate(count=Count("pk"), first=Min("manual_at"))
    if not summary["count"] or not same_cycle(digest, summary["first"], notice.created_at):
        return None
    return notice.created_at, summary["count"], summary["first"]


def _message(notice, digest, now, expected_summary=None):
    prefix = f"来源机器人 #{notice.bot_id}"
    if notice.kind == Notice.Kind.TEST:
        return f"【管理群验收测试】{prefix}，请在后台核对测试状态。"
    orders = manual_orders(digest, now)
    if notice.kind == Notice.Kind.SUMMARY:
        snapshot = expected_summary if expected_summary is not None else _summary_snapshot(notice, digest, now)
        if snapshot is None:
            return None
        _, count, first = snapshot
        hours = (now - first) // HOUR
        return (
            f"【订阅待办汇总】{prefix}，待处理 {count} 笔，最长等待 {hours} 小时。"
            "请登录后台核实。"
        )
    hold = orders.filter(pk=notice.hold_id).first()
    if not hold:
        return None
    title = "订阅订单转人工" if notice.kind == Notice.Kind.INITIAL else "订阅订单待处理已满 1 小时"
    return f"【{title}】{prefix}，订单尾号 {hold.operation_id.hex[-4:]}，请登录后台核实。"


def _current(notice):
    return Digest.objects.select_related("bot", "bot_group__group").filter(
        binding=notice.binding, bot_id=notice.bot_id, telegram_bot_id=notice.telegram_bot_id,
        bot__telegram_id=notice.telegram_bot_id, bot_group__bot_id=notice.bot_id,
        bot_group__group__telegram_id=notice.chat_id,
        bot_group__in=group_links().order_by().values("pk"),
    ).first()


def _owned(notice):
    # 限流退回后可能沿用相同尝试次数，旧租约不能覆盖再次领取的任务。
    return Notice.objects.filter(
        pk=notice.pk, attempts=notice.attempts, status=Notice.Status.SENDING, next_attempt_at=notice.next_attempt_at,
    )


def _finish(notice, status, detail):
    changed = _owned(notice).update(status=status, detail=detail, finished_at=timezone.now())
    return status if changed else "skipped"


@transaction.atomic
def _retry(notice, detail, *, rate_limit=None, refund_attempt=False):
    now = timezone.now()
    if rate_limit:
        until = now + timedelta(seconds=rate_limit)
        Digest.objects.filter(binding=notice.binding).filter(
            Q(retry_at__isnull=True) | Q(retry_at__lt=until),
        ).update(retry_at=until)
        TelegramBot.objects.filter(pk=notice.bot_id, telegram_id=notice.telegram_bot_id).filter(
            Q(private_support_retry_at__isnull=True) | Q(private_support_retry_at__lt=until),
        ).update(private_support_retry_at=until)
    attempts = notice.attempts - 1 if refund_attempt else notice.attempts
    if attempts > len(_BACKOFF):
        return _finish(notice, Notice.Status.FAILED, detail)
    backoff = _BACKOFF[min(max(notice.attempts - 1, 0), len(_BACKOFF) - 1)]
    retry_delay = rate_limit if rate_limit is not None else backoff
    retry_at = now + timedelta(seconds=retry_delay)
    if retry_at >= notice.expires_at:
        return _finish(notice, Notice.Status.FAILED, detail)
    update_fields = {"status": Notice.Status.PENDING, "detail": detail, "next_attempt_at": retry_at}
    if refund_attempt:
        update_fields["attempts"] = F("attempts") - 1
        owned = _owned(notice).filter(attempts__gt=0)
    else:
        owned = _owned(notice)
    updated = owned.update(**update_fields)
    return "retried" if updated else "skipped"


def _delayed(now):
    return Digest.objects.filter(Q(retry_at__gt=now) | Q(bot__private_support_retry_at__gt=now))


def _blocked(notice, retry_at, detail="当前绑定、订单或投递许可已失效。"):
    if retry_at is None:
        return _finish(notice, Notice.Status.CANCELLED, detail)
    # 传输器最后一次检查也可能遇到其他队列的限流。消息尚未发出，不消耗失败重试次数。
    updated = _owned(notice).update(
        status=Notice.Status.PENDING, next_attempt_at=retry_at, attempts=F("attempts") - 1,
        detail="机器人发送频率受限，等待恢复。",
    )
    return "retried" if updated else "skipped"


def _permitted_sender(notice, token, generation, now) -> Digest | None:
    if (
        now >= notice.expires_at
        or not _owned(notice).exists()
        or not SubscriptionGroup.objects.filter(pk=1, chat_id=notice.chat_id).exists()
    ):
        return None
    sender = _current(notice)
    if (
        not sender or not sender.bot.enabled or sender.bot.polling_generation != generation
        or sender.bot.resolve_token() != token
    ):
        return None
    if notice.kind == Notice.Kind.TEST:
        return sender
    orders = manual_orders(sender, now)
    if notice.hold_id:
        orders = orders.filter(pk=notice.hold_id)
    return sender if orders.exists() else None


def _deliver(notice, transport_factory, revision, stopping):
    digest = _current(notice)
    if not digest:
        return _finish(notice, Notice.Status.CANCELLED, "机器人或群组关联已变更。")
    problem = sender_problem(digest.bot, digest, digest.bot_group, notice.chat_id)
    if problem:
        return _finish(notice, Notice.Status.FAILED, problem)
    token = digest.bot.resolve_token()
    retry_at = None

    def allowed(expected_summary=None, *, check_summary=False):
        nonlocal retry_at
        if stopping() or revision != delivery_revision():
            return False
        now = timezone.now()
        sender = _permitted_sender(notice, token, digest.bot.polling_generation, now)
        if not sender:
            return False
        until = max(sender.retry_at or now, sender.bot.private_support_retry_at or now)
        if until > now:
            retry_at = until
            return False
        if check_summary and _summary_snapshot(notice, sender, now) != expected_summary:
            return False
        return True

    sending = False
    try:
        client = transport_factory(token)
        if not allowed():
            return _blocked(notice, retry_at)
        if hasattr(client, "polling_permitted"):
            client.polling_permitted = allowed
        if client.get_me().telegram_id != notice.telegram_bot_id:
            return _finish(notice, Notice.Status.FAILED, "Telegram 返回的机器人身份不符。")
        # 外部核验可能耗时，重新查询待办和绑定后才允许提交。汇总还要核对
        # 生成消息时的周期、数量和最早待办时间，避免把旧快照发到管理群。
        now = timezone.now()
        expected_summary = _summary_snapshot(notice, digest, now) if notice.kind == Notice.Kind.SUMMARY else None
        text = _message(notice, digest, now, expected_summary)
        if not text or not allowed(expected_summary, check_summary=notice.kind == Notice.Kind.SUMMARY):
            return _blocked(notice, retry_at)
        # 汇总正文生成后，传输器在真正发起 HTTP 请求前还会再次调用
        # polling_permitted。这里绑定同一快照校验，避免请求前的队列变化发送旧汇总。
        if notice.kind == Notice.Kind.SUMMARY and hasattr(client, "polling_permitted"):
            client.polling_permitted = lambda: allowed(expected_summary, check_summary=True)
        sending = True
        client.send_message(notice.chat_id, text)
    except TelegramRateLimited as exc:
        # 429 是 Telegram 明确拒绝本次请求，未受理消息，不应消耗投递重试预算。
        return _retry(
            notice, "机器人发送频率受限。", rate_limit=exc.retry_after, refund_attempt=True,
        )
    except TelegramNetworkDisabled:
        return _blocked(notice, retry_at, "投递条件已变更，未发出请求。")
    except TelegramCredentialsRejected:
        return _finish(notice, Notice.Status.FAILED, "机器人凭据已失效。")
    except (HTTPError, TelegramReplyRejected) as exc:
        code = exc.code if isinstance(exc, HTTPError) else exc.status_code
        if code in (400, 403):
            return _finish(notice, Notice.Status.FAILED, "群消息被拒绝，请检查机器人入群状态和发言权限。")
        if code == 401:
            return _finish(notice, Notice.Status.FAILED, "机器人凭据已失效。")
        if not sending or code == 429:
            return _retry(
                notice, "Telegram 暂时无法受理。", rate_limit=30 if code == 429 else None,
                refund_attempt=code == 429,
            )
        return _finish(notice, Notice.Status.UNKNOWN, "请求结果未知，需核实管理群实收。")
    except _REQUEST_ERRORS:
        if not sending:
            return _retry(notice, "机器人身份暂时无法核实。")
        return _finish(notice, Notice.Status.UNKNOWN, "请求结果未知，需核实管理群实收。")
    return _finish(notice, Notice.Status.SENT, "Telegram 已受理，请在管理群核对实收。")


def _transport(token):
    return TelegramBotAPITransport(token, send_timeout=10)


def deliver_group_batch(*, transport_factory=_transport, stopping=lambda: False) -> dict[str, int]:
    counts = dict.fromkeys(("sent", "failed", "cancelled", "unknown", "retried", "skipped"), 0)
    revision = delivery_revision()
    if stopping() or not revision:
        return counts
    now = timezone.now()
    # 无积压时不争抢 SQLite 写锁，超时只记录未知状态，不重领。
    stuck = Notice.objects.filter(status=Notice.Status.SENDING, next_attempt_at__lte=now)
    if stuck.exists():
        counts["unknown"] += stuck.update(
            status=Notice.Status.UNKNOWN, detail="发送进程中断，请核实管理群实收。", finished_at=now,
        )
    expired = Notice.objects.filter(status=Notice.Status.PENDING, expires_at__lte=now)
    if expired.exists():
        counts["cancelled"] += expired.update(
            status=Notice.Status.CANCELLED, detail="已超过本阶段提醒时限。", finished_at=now,
        )
    schedule_notifications(now)
    due = Notice.objects.filter(status=Notice.Status.PENDING, next_attempt_at__lte=now)
    delayed = _delayed(now).values("binding")
    candidates = due.exclude(binding__in=delayed).order_by("next_attempt_at", "pk")[:BATCH_SIZE]
    for notice in candidates:
        if stopping() or revision != delivery_revision():
            break
        now = timezone.now()
        if _delayed(now).filter(binding=notice.binding).exists():
            continue
        # 条件更新唯一领取，次数和租约共同标识当前尝试。崩溃后即使过期也不重新抢发。
        notice.next_attempt_at = now + _LEASE
        if not due.filter(pk=notice.pk, attempts=notice.attempts, expires_at__gt=now).update(
            status=Notice.Status.SENDING, next_attempt_at=notice.next_attempt_at, attempts=F("attempts") + 1,
        ):
            counts["skipped"] += 1
            continue
        notice.attempts += 1
        counts[_deliver(notice, transport_factory, revision, stopping)] += 1
    return counts
