"""商城商品的幂等创建与库存快照校验。"""

import json
from hashlib import sha256
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from botcore.commerce.models import DEFAULT_PRODUCT_SORT_ORDER, MAX_PRODUCT_ROW, ShopProduct
from botcore.commerce.subscription_services import (
    CatalogConflict, require_catalog_operator, require_services, validate_service_sale,
)
from botcore.models import TelegramBot
from botcore.modules import module_enabled
from botcore.subscriptions.holds import reserved_quantities, reserved_quantity
from botcore.subscriptions.models import ProductPublication, SubscriptionService
from botcore.tron.persistence import reserve_sqlite_write


class ProductConflict(CatalogConflict):
    """商品创建请求已被使用，或编辑时的商品快照已过期。"""


def _digest(data) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def product_version(product: ShopProduct, *, reserved: int | None = None) -> str:
    snapshot = product.edit_snapshot()
    if product.service_id:
        if reserved is None:
            reserved = reserved_quantity(product.pk)
        snapshot.extend([product.bot.telegram_id, str(product.service.revision), reserved])
    return _digest(snapshot)


def _lock_service(owner: TelegramBot, service_id: int, local_access: bool) -> SubscriptionService:
    if local_access:
        raise PermissionDenied("请登录具名员工超级管理员后再管理服务套餐。")
    require_services()
    service = SubscriptionService.objects.select_for_update().get(pk=service_id, bot=owner)
    if service.telegram_bot_id != owner.telegram_id:
        raise ProductConflict("机器人身份已变化，请重新选择服务。")
    return service


def _validate_plan(product: ShopProduct, reserved: int) -> None:
    if product.stock is not None and product.stock < reserved:
        raise ValidationError({"stock": "库存不能低于已被订单预留的数量。"})
    if not product.service_id:
        if product.reminder_limit:
            raise ValidationError({"reminder_limit": "请选择私人定时提醒服务后再设置额度。"})
        return
    service = product.service
    if not product.subscription_days:
        raise ValidationError({"subscription_days": "绑定服务的商品必须设置订阅天数。"})
    if service.kind == SubscriptionService.Kind.REMINDER:
        if not 1 <= product.reminder_limit <= 10000:
            raise ValidationError({"reminder_limit": "私人定时提醒额度须为 1 至 10000 的整数。"})
    else:
        if product.reminder_limit:
            raise ValidationError({"reminder_limit": "外部服务不能设置私人定时提醒额度。"})
        if product.cdk_enabled:
            raise ValidationError({"cdk_enabled": "外部服务不支持商品码兑换。"})
    if product.enabled:
        validate_service_sale(service, product.bot)


def _resolve_slot(owner: TelegramBot, changes: dict, product: ShopProduct | None = None) -> None:
    # 旧客户端的排序从 0 起算，新行号从 1 起算。普通资料修改不移动商品。
    if "sort_order" in changes:
        if "row" in changes or "position" in changes:
            raise ValidationError({"sort_order": "请使用行号和列号，不要同时提交旧排序值。"})
        if not product or changes["sort_order"] != product.sort_order:
            changes["row"] = min(changes["sort_order"] + 1, MAX_PRODUCT_ROW)
            changes["position"] = 1
    if "row" not in changes and "position" not in changes:
        if product is None:
            changes["row"], changes["position"] = ShopProduct.next_slot(owner.pk)
        return
    if product is not None:
        row = changes.get("row", product.row)
        position = changes.get("position", product.position)
    else:
        if "row" not in changes or "position" not in changes:
            raise ValidationError({"position": "请同时填写商品行号和列号。"})
        row, position = changes["row"], changes["position"]
    occupied = ShopProduct.objects.filter(bot=owner, row=row, position=position)
    if product:
        occupied = occupied.exclude(pk=product.pk)
    if occupied.exists():
        raise ValidationError({"position": f"第 {row} 行第 {position} 列已被占用，请选择其他位置。"})


@transaction.atomic
def save_product(
    *, bot: int, operator_id: int | None, local_access: bool,
    product_id: int | None = None, request_id: UUID | None = None, version: str | None = None, **changes,
) -> tuple[ShopProduct, bool]:
    if not changes or changes.keys() - {
        "name", "description", "currency", "price_sun", "stock", "sort_order", "row", "position",
        "subscription_days", "cdk_enabled", "enabled", "service_id", "reminder_limit",
    }:
        raise ValidationError({"detail": "请只提交可编辑的商品字段。"})
    reserve_sqlite_write(ShopProduct.objects.filter(pk__isnull=True), "stock")
    if not local_access:
        require_catalog_operator(operator_id)
    owner = TelegramBot.objects.select_for_update().only("name", "telegram_id", "enabled").get(pk=bot)
    products = ShopProduct.objects.select_for_update()
    if product_id is None:
        if request_id is None:
            raise ValidationError({"request_id": "请提交创建请求编号。"})
        # 先核对重放，再检查位置。重试时原商品可能已经移动或原位置已另作他用。
        if changes.get("sort_order") == DEFAULT_PRODUCT_SORT_ORDER and not ({"row", "position"} & changes.keys()):
            del changes["sort_order"]
        # 关闭商品码等同于旧版未提供该字段，只有显式开启才改变创建请求摘要。
        if changes.get("cdk_enabled") is False:
            del changes["cdk_enabled"]
        # 历史请求没有服务和提醒额度，空绑定与零额度不改变旧创建摘要。
        if changes.get("service_id") is None:
            changes.pop("service_id", None)
        if changes.get("reminder_limit") == 0:
            del changes["reminder_limit"]
        service_id = changes.get("service_id")
        service = _lock_service(owner, service_id, local_access) if service_id else None
        digest = _digest({"bot": bot, **changes})
        product = products.filter(create_request_id=request_id).first()
        if product is None:
            _resolve_slot(owner, changes)
            proposed = ShopProduct(bot=owner, **changes)
            if service is not None:
                proposed.service = service
            _validate_plan(proposed, 0)
            product, created = products.get_or_create(
                create_request_id=request_id, defaults={"bot": owner, "create_request_digest": digest, **changes},
            )
        else:
            created = False
        if product.bot_id != bot or product.create_request_digest != digest:
            raise ProductConflict("该请求编号已用于其他商品内容，请刷新后核对。")
    else:
        product = products.get(pk=product_id, bot_id=bot)
        product.bot = owner
        reserved = 0
        if product.service_id:
            product.service = _lock_service(owner, product.service_id, local_access)
            reserved = reserved_quantity(product.pk)
        if "service_id" in changes and changes["service_id"] != product.service_id:
            raise ValidationError({"service": "商品不能改绑服务，请新建商品。"})
        if version != product_version(product, reserved=reserved):
            raise ProductConflict("商品资料或库存已变化，请刷新后重新编辑。")
        if "subscription_days" in changes:
            product.validate_subscription_days_change(changes["subscription_days"])
        _resolve_slot(owner, changes, product)
        for field, value in changes.items():
            setattr(product, field, value)
        _validate_plan(product, reserved)
        product.save(update_fields=changes.keys())
        created = False
    product.bot = owner
    return product, created


@transaction.atomic
def publish_products(*, operator_id: int, request_id: UUID, items: list[dict]) -> tuple[list[int], bool]:
    """只有整个批次都能启售时才写入。原请求重放只确认原结果，不重新上架。"""
    by_id = {item["id"]: item for item in items}
    if not items or len(items) != len(by_id):
        raise ValidationError({"items": "请选择商品且不要重复提交同一商品。"})
    ids = sorted(by_id)
    digest = _digest([by_id[pk] for pk in ids])
    reserve_sqlite_write(ShopProduct.objects.filter(pk__isnull=True), "stock")
    require_catalog_operator(operator_id)
    require_services()
    if not module_enabled("products"):
        raise PermissionDenied("商品管理已停用。")
    receipt, created = ProductPublication.objects.get_or_create(
        request_id=request_id, defaults={"request_digest": digest},
    )
    if not created:
        if receipt.request_digest != digest:
            raise ProductConflict("该批次编号已用于其他商品或版本，请核对原请求。")
        return ids, True

    # 所有批次按相同顺序持锁。其他销售或管理员修改任一行后，整批回滚。
    bot_ids = {item["bot"] for item in items}
    owners = {
        bot.pk: bot for bot in TelegramBot.objects.select_for_update().filter(pk__in=bot_ids).order_by("pk")
    }
    products = list(ShopProduct.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if len(products) != len(ids) or len(owners) != len(bot_ids):
        raise ShopProduct.DoesNotExist
    services = {
        service.pk: service for service in SubscriptionService.objects.select_for_update().filter(
            pk__in={p.service_id for p in products if p.service_id},
        ).order_by("pk")
    }
    held = reserved_quantities(ids)
    for product in products:
        item = by_id[product.pk]
        if item["bot"] != product.bot_id:
            raise ShopProduct.DoesNotExist
        owner = owners[product.bot_id]
        service = services.get(product.service_id)
        if not service or service.bot_id != owner.pk or service.telegram_bot_id != owner.telegram_id:
            raise ProductConflict("请核对套餐的服务和机器人身份。")
        product.bot, product.service = owner, service
        reserved = held.get(product.pk, 0)
        if item["version"] != product_version(product, reserved=reserved) or product.enabled:
            raise ProductConflict("批次中有商品已更新或已上架，请重新核对。")
        if product.stock is not None and product.stock <= reserved:
            raise ProductConflict("请核实可售库存。")
        product.enabled = True
        _validate_plan(product, reserved)
    ShopProduct.objects.filter(pk__in=ids).update(enabled=True)
    return ids, False
