"""按机器人身份维护服务，服务开关仅控制新销售。"""

from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from botcore.models import TelegramBot
from botcore.modules import module_enabled
from botcore.subscriptions.models import SubscriptionService
from botcore.tron.persistence import reserve_sqlite_write


class CatalogConflict(ValueError):
    """配置版本、绑定身份或请求编号已变化。"""


def require_catalog_operator(operator_id: int | None) -> None:
    operator = get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).first()
    if operator is None or not operator.get_username().strip():
        raise PermissionDenied("请使用已启用的具名员工超级管理员管理商品与服务。")


def require_services() -> None:
    if not module_enabled("subscriptions"):
        raise PermissionDenied("订阅模块已停用，请刷新后重试。")


def validate_service_sale(service: SubscriptionService, owner: TelegramBot) -> None:
    if not owner.enabled or service.bot_id != owner.pk or service.telegram_bot_id != owner.telegram_id:
        raise CatalogConflict("请核对并启用服务所属的机器人后再启售。")
    if not service.enabled:
        raise ValidationError({"enabled": "所属服务尚未启用，请先保存为下架商品。"})
    if service.kind == "external":
        from botcore.subscriptions.external import provider_ready

        if not provider_ready(service):
            raise ValidationError({"enabled": "外部服务尚未完成接入验证，只能保存为草稿。"})


@transaction.atomic
def save_service(
    *, bot: int, operator_id: int, service_id: int | None = None,
    telegram_bot_id: int | None = None, revision: UUID | None = None, **changes,
) -> tuple[SubscriptionService, bool]:
    reserve_sqlite_write(TelegramBot.objects.filter(pk__isnull=True), "enabled")
    require_catalog_operator(operator_id)
    require_services()
    owner = TelegramBot.objects.select_for_update().get(pk=bot)
    entries = SubscriptionService.objects.select_for_update().filter(bot=owner)
    if service_id is None:
        if not telegram_bot_id or telegram_bot_id != owner.telegram_id:
            raise CatalogConflict("机器人身份已变化，请重新选择机器人。")
        # 同一服务编号只创建一次，重复请求不能覆盖后来对服务的修改。
        key = changes["key"]
        existing = entries.filter(telegram_bot_id=telegram_bot_id, key=key).first()
        if existing is not None:
            if any(getattr(existing, field) != value for field, value in changes.items()):
                raise CatalogConflict("当前机器人已有同编号的服务，请刷新后核对。")
            existing.bot = owner
            return existing, False
        service = SubscriptionService(bot=owner, telegram_bot_id=telegram_bot_id, **changes)
    else:
        service = entries.get(pk=service_id)
        if service.revision != revision or service.telegram_bot_id != owner.telegram_id:
            raise CatalogConflict("服务或机器人身份已变化，请刷新后核对。")
        if not changes or changes.keys() - {"name", "description", "enabled"}:
            raise ValidationError({"detail": "只能修改服务名称、说明及启用状态。"})
        for field, value in changes.items():
            setattr(service, field, value)
        service.revision = uuid4()
        service.bot = owner
    if service.enabled:
        validate_service_sale(service, owner)
    service.save()
    return service, service_id is None
