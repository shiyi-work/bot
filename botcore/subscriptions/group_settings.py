"""全局管理群配置。每台机器人都必须有独立的群关联和当前身份。"""

import json
from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from botcore.api.operator_access import is_named_staff_admin
from botcore.bot.transport import telegram_bot_id_from_token
from botcore.db_retry import retry_sqlite_write
from botcore.models import TelegramBot, TelegramBotGroup, TelegramGroup
from botcore.modules import module_revision
from botcore.network import network_snapshot
from botcore.tron.persistence import reserve_sqlite_write

from .group_models import SubscriptionGroup, SubscriptionGroupDigest, SubscriptionGroupNotice as Notice


_GROUP_TYPES = (TelegramGroup.GroupType.GROUP, TelegramGroup.GroupType.SUPERGROUP)
_EMPTY_VERSION = UUID(int=0)


class GroupConflict(Exception):
    """群、机器人、网络或原始请求已变更。"""


def delivery_revision():
    enabled, version = network_snapshot()["telegram"]
    modules = module_revision("subscriptions", "telegram")
    return (version, modules) if enabled and modules else None


def group_links():
    return TelegramBotGroup.objects.filter(
        group_type__in=_GROUP_TYPES, group__group_type__in=_GROUP_TYPES,
        group__is_active=True, group__telegram_id__lt=0,
    ).select_related("group", "bot").order_by("pk")


def _version(current, links):
    # 新增机器人或原记录更换 Telegram 身份时，必须重新确认群及发件人。
    state = [
        current.version.hex, current.chat_id,
        [(row.pk, row.bot_id, row.bot.telegram_id, row.group.telegram_id) for row in links],
    ]
    return salted_hmac("botcore.subscription.group", json.dumps(state), algorithm="sha256").hexdigest()


def sender_problem(bot, digest, link, chat_id):
    if chat_id is None:
        return "尚未绑定管理群。"
    if not bot.enabled:
        return "机器人已停用。"
    if not bot.telegram_id or telegram_bot_id_from_token(bot.resolve_token()) != bot.telegram_id:
        return "机器人身份未同步或凭据不可用。"
    if link is None:
        return "未找到该机器人与管理群的有效关联，请核对是否入群。"
    if not digest or digest.bot_group_id != link.pk or digest.telegram_bot_id != bot.telegram_id:
        return "群关联或机器人身份已变更，请重新确认管理群。"
    return ""


def read_group():
    current = SubscriptionGroup.objects.filter(pk=1).first() or SubscriptionGroup(version=_EMPTY_VERSION)
    links = list(group_links())
    groups = {row.group.telegram_id: row.group.title for row in links}
    selected = {row.bot_id: row for row in links if row.group.telegram_id == current.chat_id}
    bindings = {d.bot_id: d for d in SubscriptionGroupDigest.objects.all()}
    enabled = delivery_revision()
    # 只取每个现有绑定的两条最新投递记录，不能让页面轮询逐台查询全部历史。
    is_test = Q(kind=Notice.Kind.TEST)
    latest = Notice.objects.filter(
        chat_id=current.chat_id, binding__in=SubscriptionGroupDigest.objects.values("binding"),
    ).values("binding").annotate(test_id=Max("pk", filter=is_test), notice_id=Max("pk", filter=~is_test))
    ids = [pk for row in latest for pk in (row["test_id"], row["notice_id"]) if pk]
    notices = {
        (n.binding, n.kind == Notice.Kind.TEST): n for n in Notice.objects.filter(pk__in=ids)
    }
    bots = []
    for bot in TelegramBot.objects.order_by("pk"):
        digest = bindings.get(bot.pk)
        reason = sender_problem(bot, digest, selected.get(bot.pk), current.chat_id)
        if not reason and not enabled:
            reason = "请核对 Telegram 网络、机器人轮询与订阅模块。"
        binding = digest.binding if digest and digest.telegram_bot_id == bot.telegram_id else None
        bots.append({
            "id": bot.pk, "name": bot.name, "telegram_bot_id": str(bot.telegram_id) if bot.telegram_id else None,
            "ready": not reason, "reason": reason,
            "last_test": notices.get((binding, True)), "last_notice": notices.get((binding, False)),
        })
    return {
        "version": _version(current, links),
        "chat_id": str(current.chat_id) if current.chat_id else None,
        "title": groups.get(current.chat_id, ""),
        "groups": [{"chat_id": str(key), "title": title} for key, title in groups.items()],
        "bots": bots,
    }


def _lock(operator_id):
    settings = SubscriptionGroup.objects.filter(pk=1)
    reserve_sqlite_write(settings, "version")
    operator = get_user_model().objects.select_for_update().filter(pk=operator_id).first()
    if operator is None or not is_named_staff_admin(operator):
        raise PermissionDenied("仅具名员工超级管理员可设置管理群。")
    current, _ = settings.select_for_update().get_or_create(pk=1, defaults={"version": _EMPTY_VERSION})
    return current


def _checked_links(current, version):
    links = list(group_links())
    if not constant_time_compare(_version(current, links), version):
        raise GroupConflict("管理群或可选身份已变更，请刷新后再确认。")
    return links


@retry_sqlite_write
@transaction.atomic
def bind_group(*, operator_id: int, version: str, chat_id: str | None):
    current = _lock(operator_id)
    links = _checked_links(current, version)
    target = int(chat_id) if chat_id else None
    selected = {
        row.bot_id: row for row in links
        if row.group.telegram_id == target and row.bot.telegram_id and row.bot.telegram_id > 0
    }
    if target is not None and not selected:
        raise GroupConflict("找不到已同步身份的机器人与该群的有效关联。")
    existing = {d.bot_id: d for d in SubscriptionGroupDigest.objects.select_for_update().order_by("pk")}
    now = timezone.now()
    changed = current.chat_id != target
    for bot_id, digest in existing.items():
        link = selected.get(bot_id)
        if (
            target == current.chat_id and link and digest.bot_group_id == link.pk
            and digest.telegram_bot_id == link.bot.telegram_id
        ):
            del selected[bot_id]
            continue
        Notice.objects.filter(binding=digest.binding, status=Notice.Status.PENDING).update(
            status=Notice.Status.CANCELLED, detail="原绑定已失效。", finished_at=now,
        )
        digest.delete()
        changed = True
    for link in selected.values():
        SubscriptionGroupDigest.objects.create(
            bot_id=link.bot_id, telegram_bot_id=link.bot.telegram_id, bot_group=link, bound_at=now,
        )
    if changed or selected:
        current.chat_id, current.version, current.changed_at = target, uuid4(), now
        current.save()
    return read_group()


@retry_sqlite_write
@transaction.atomic
def request_test(*, operator_id: int, bot: int, telegram_bot_id: str, version: str, request_id: UUID):
    current = _lock(operator_id)
    links = _checked_links(current, version)
    link = next((row for row in links if row.bot_id == bot and row.group.telegram_id == current.chat_id), None)
    if not link or str(link.bot.telegram_id) != telegram_bot_id:
        raise GroupConflict("请重新核对机器人和管理群。")
    digest = SubscriptionGroupDigest.objects.filter(bot_id=bot).first()
    problem = sender_problem(link.bot, digest, link, current.chat_id)
    if problem:
        raise GroupConflict(problem)
    existing = Notice.objects.filter(request_id=request_id).first()
    if existing:
        if existing.kind != Notice.Kind.TEST or existing.binding != digest.binding:
            raise GroupConflict("该请求编号已用于其他目标。")
        return existing, False
    if Notice.objects.filter(
        binding=digest.binding, kind=Notice.Kind.TEST, status__in=[Notice.Status.PENDING, Notice.Status.SENDING],
    ).exists():
        raise GroupConflict("该机器人已有试发任务，请刷新后核对投递结果。")
    if not delivery_revision():
        raise GroupConflict("当前无法投递，请核对 Telegram 网络与业务模块。")
    now = timezone.now()
    return Notice.objects.create(
        bot_id=bot, telegram_bot_id=link.bot.telegram_id, chat_id=current.chat_id,
        kind=Notice.Kind.TEST, binding=digest.binding, request_id=request_id, event_key=f"test:{request_id}",
        created_at=now, next_attempt_at=now, expires_at=now + timedelta(minutes=10),
    ), True
