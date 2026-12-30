"""后台群发和单人私聊的预览、确认与收件人快照。网络投递由私聊进程负责。"""

from hashlib import sha256
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, QuerySet
from django.utils import timezone

from botcore import network_health
from botcore.bot.transport import is_valid_update_id, telegram_bot_id_from_token
from botcore.models import BroadcastDelivery, TelegramBot, TelegramBotUser, TelegramBroadcast
from botcore.modules import lock_module_switch, module_enabled, module_revision
from botcore.network import lock_network
from botcore.services.managed_writes import managed_write
from botcore.tron.persistence import reserve_sqlite_write

PREVIEW_TTL = 600
PREVIEW_SALT = "botcore.telegram.broadcast"
PRIVATE_PREVIEW_SALT = "botcore.telegram.private-message"
PRIVATE_MODULE = "private_messages"
SNAPSHOT_BATCH_SIZE = 500


class BroadcastConflict(ValueError):
    """原预览已失效，不能沿用旧确认发送。"""


def _require_delivery(*, submitting: bool = False) -> None:
    # 先锁轮询再锁群发，直至收件人快照提交。暂停成功后必须能查到先提交的批次。
    allowed = not submitting or (lock_network("telegram") and lock_module_switch("broadcasts"))
    if not allowed or not network_health.broadcast_ready():
        raise BroadcastConflict("消息投递服务未就绪，请在模块管理中核对后重新预览。")


def audience(bot_id: int, identity: int) -> QuerySet[TelegramBotUser]:
    return TelegramBotUser.objects.filter(
        bot_id=bot_id, private_seen=True, private_telegram_bot_id=identity,
        user__is_active=True, user__is_bot=False, user__telegram_id__gt=0,
    ).exclude(user__telegram_id=identity)


def _require_ready(bot: TelegramBot) -> None:
    if not bot.enabled:
        raise BroadcastConflict("机器人已停用，请先启动机器人。")
    if not is_valid_update_id(bot.telegram_id) or telegram_bot_id_from_token(bot.resolve_token()) != bot.telegram_id:
        raise BroadcastConflict("请检查机器人令牌，等待轮询同步 Telegram 身份后再试。")


def require_private_modules() -> tuple[tuple[str, int], ...]:
    revision = module_revision(PRIVATE_MODULE)
    if revision is None:
        raise PermissionDenied("请在模块管理中核对单人私聊发送、消息群发、私聊通知和机器人轮询与投递开关。")
    return revision


def eligible_private_recipients(bot: int) -> QuerySet[TelegramBotUser]:
    require_private_modules()
    owner = TelegramBot.objects.get(pk=bot)
    _require_ready(owner)
    return audience(bot, owner.telegram_id).filter(bot__telegram_id=owner.telegram_id, bot__enabled=True)


def _snapshot(bot: TelegramBot, *, user: int | None, job: TelegramBroadcast | None = None) -> tuple[int, str]:
    """预览和提交按相同顺序计算摘要。提交只遍历一次，摘要不符时整笔回滚。"""
    recipients = audience(bot.pk, bot.telegram_id)
    if user is not None:
        recipients = recipients.filter(user_id=user)
    rows = recipients.order_by("pk").values_list("user__telegram_id", flat=True)
    digest = sha256()
    batch = []
    count = 0
    for chat_id in rows.iterator(chunk_size=SNAPSHOT_BATCH_SIZE):
        digest.update(chat_id.to_bytes(8, "big"))
        count += 1
        if job is not None:
            batch.append(BroadcastDelivery(broadcast=job, chat_id=chat_id))
            if len(batch) == SNAPSHOT_BATCH_SIZE:
                BroadcastDelivery.objects.bulk_create(batch)
                batch.clear()
    if batch:
        BroadcastDelivery.objects.bulk_create(batch)
    return count, digest.hexdigest()


def preview_broadcast(*, bot: int, text: str, operator_id: int) -> dict:
    return _preview(bot=bot, text=text, operator_id=operator_id, user=None)


def preview_private_message(*, bot: int, user: int, text: str, operator_id: int) -> dict:
    if not is_valid_update_id(user):
        raise BroadcastConflict("请先选择一位收件人。")
    return _preview(bot=bot, text=text, operator_id=operator_id, user=user)


def _preview(*, bot: int, text: str, operator_id: int, user: int | None) -> dict:
    revision = require_private_modules() if user is not None else module_revision("broadcasts")
    if revision is None:
        raise PermissionDenied("发送模块已停用，请在模块管理中核对。")
    owner = TelegramBot.objects.get(pk=bot)
    _require_ready(owner)
    _require_delivery()
    total, digest = _snapshot(owner, user=user)
    if user is not None and total != 1:
        raise BroadcastConflict("该用户未与当前机器人私聊或已停用，请重新选择。")
    target = {"user": user} if user is not None else {}
    confirmation = signing.dumps({
        "request": uuid4().hex, "operator": operator_id, "bot": bot, "identity": owner.telegram_id,
        "modules": dict(revision),
        "audience": digest, "text": sha256(text.encode()).hexdigest(), **target,
    }, salt=PRIVATE_PREVIEW_SALT if user is not None else PREVIEW_SALT)
    return {
        "bot": bot, "bot_name": owner.name, "telegram_bot_id": str(owner.telegram_id),
        "total": total, "text": text, "confirmation": confirmation if total else None, **target,
    }


def _lock_operator(operator_id: int) -> None:
    reserve_sqlite_write(TelegramBroadcast.objects.filter(pk__isnull=True), "retry_at")
    if not get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).exists():
        raise PermissionDenied("当前账号无权操作群发。")


@transaction.atomic
def enqueue_broadcast(*, bot: int, text: str, confirmation: str, operator_id: int) -> tuple[TelegramBroadcast, bool]:
    return _enqueue(bot=bot, text=text, confirmation=confirmation, operator_id=operator_id, user=None)


def enqueue_private_message(
    *, bot: int, user: int, text: str, confirmation: str, operator_id: int,
) -> tuple[TelegramBroadcast, bool]:
    if not is_valid_update_id(user):
        raise BroadcastConflict("请先选择一位收件人。")
    with managed_write(BroadcastConflict):
        return _enqueue(bot=bot, text=text, confirmation=confirmation, operator_id=operator_id, user=user)


def _enqueue(
    *, bot: int, text: str, confirmation: str, operator_id: int, user: int | None,
) -> tuple[TelegramBroadcast, bool]:
    _lock_operator(operator_id)
    if not module_enabled("broadcasts"):
        raise PermissionDenied("群发模块已停用。")
    if user is not None:
        require_private_modules()
    # 即便群发名单恰好只有一人，两种用途的确认凭证也不可互换。
    salt = PRIVATE_PREVIEW_SALT if user is not None else PREVIEW_SALT
    try:
        preview = signing.loads(confirmation, salt=salt)
    except signing.BadSignature:
        raise BroadcastConflict("无效的发送确认，请重新预览。") from None
    if (
        preview["operator"] != operator_id or preview["bot"] != bot or preview.get("user") != user
        or preview["text"] != sha256(text.encode()).hexdigest()
    ):
        raise BroadcastConflict("账号、机器人、收件人或消息内容已变更，请重新预览。")
    owner = TelegramBot.objects.select_for_update().get(pk=bot)
    if user is not None and preview["identity"] != owner.telegram_id:
        raise BroadcastConflict("机器人身份已变更，请重新选择收件人。")
    request_id = UUID(preview["request"])
    # 首次提交可能已成功但浏览器没收到响应。过期后也允许用原凭证读取同一批次。
    existing = TelegramBroadcast.objects.filter(request_id=request_id).first()
    if existing:
        if (
            existing.bot_id != bot or existing.private_user_id != user
            or existing.telegram_bot_id != preview["identity"] or existing.text != text
        ):
            raise BroadcastConflict("原发送记录与确认信息不一致，请核对记录。")
        return existing, False
    try:
        signing.loads(confirmation, salt=salt, max_age=PREVIEW_TTL)
    except signing.SignatureExpired:
        raise BroadcastConflict("预览已超过 10 分钟，请重新预览。") from None
    _require_ready(owner)
    if preview["identity"] != owner.telegram_id:
        raise BroadcastConflict("机器人身份已变更，请重新预览。")
    # 已提交的确认始终可以核对原结果，只有首次入队需要投递进程健康。
    _require_delivery(submitting=True)
    # 已入队的原请求允许核对。尚未提交的旧预览不能在关闭后又重开时触发新外发。
    module = PRIVATE_MODULE if user is not None else "broadcasts"
    revision = module_revision(module)
    if revision is None or preview.get("modules") != dict(revision):
        raise BroadcastConflict("发送模块已变更，请重新预览并确认。")
    job = TelegramBroadcast.objects.create(
        request_id=request_id, bot=owner, telegram_bot_id=owner.telegram_id, text=text, private_user_id=user,
    )
    total, digest = _snapshot(owner, user=user, job=job)
    if user is not None and (total != 1 or digest != preview["audience"]):
        raise BroadcastConflict("收件人已变化，请重新选择并预览。")
    if not total or digest != preview["audience"]:
        raise BroadcastConflict("接收名单已变化，请重新预览并确认人数。")
    # 单发另有独立依赖。名单分段入库后再核对所有版本，变更则整批回滚。
    if module_revision(module) != revision:
        raise BroadcastConflict("发送模块已变更，请重新预览并确认。")
    return job, True


@transaction.atomic
def cancel_broadcast(*, request_id: UUID, bot: int, operator_id: int, user: int | None = None) -> TelegramBroadcast:
    _lock_operator(operator_id)
    jobs = TelegramBroadcast.objects.select_for_update()
    if user is not None:
        require_private_modules()
        jobs = jobs.filter(telegram_bot_id=F("bot__telegram_id"))
    job = jobs.get(request_id=request_id, bot_id=bot, private_user_id=user)
    if not job.cancelled_at and job.deliveries.filter(
        status__in=[BroadcastDelivery.Status.PENDING, BroadcastDelivery.Status.SENDING],
    ).exists():
        job.cancelled_at = timezone.now()
        job.save(update_fields=["cancelled_at"])
        job.deliveries.filter(status=BroadcastDelivery.Status.PENDING).update(status=BroadcastDelivery.Status.CANCELLED)
    return job
