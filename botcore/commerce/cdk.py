"""提供机器人、用户和兑换用途隔离的一次性 CDK 服务。"""

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from botcore.bot.transport import is_valid_update_id
from botcore.commerce.models import (
    ShopAccount, ShopCdkBatch, ShopCdkCode, ShopCdkRedemption, ShopCdkSettings, ShopCurrency, ShopOrder, ShopProduct,
)
from botcore.commerce.services import (
    MAX_AMOUNT_SUN, ShopError, ShopOwner, credit_balance, get_shop_account, record_product_order,
)
from botcore.db_retry import retry_sqlite_write
from botcore.models import TelegramBot
from botcore.modules import module_enabled
from botcore.tron.persistence import reserve_sqlite_write


MAX_CDK_COUNT = 500
CODE_PATTERN = re.compile(r"BOT-[0-9A-F]{48}", re.IGNORECASE | re.ASCII)


class CdkError(ValueError):
    """CDK 服务可安全映射到管理端或用户回复的业务拒绝。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class IssuedCdk:
    batch: ShopCdkBatch
    codes: tuple[str, ...]


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def _require_operator(operator_id: int | None, local_access: bool) -> None:
    if not local_access and not get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).exists():
        raise PermissionDenied("当前账号无权管理 CDK。")


def _lock_issuer(
    bot_id: int, telegram_bot_id: int | None, operator_id: int | None, local_access: bool,
) -> TelegramBot:
    reserve_sqlite_write(TelegramBot.objects.filter(pk=bot_id), "enabled")
    _require_operator(operator_id, local_access)
    bot = TelegramBot.objects.select_for_update().only("telegram_id").filter(pk=bot_id).first()
    if bot is None:
        raise CdkError("target", "未找到指定机器人。")
    if telegram_bot_id is not None and telegram_bot_id != bot.telegram_id:
        raise CdkError("identity_conflict", "机器人身份已变化，请刷新后核对。")
    if not is_valid_update_id(bot.telegram_id):
        raise CdkError("identity", "请等待机器人完成 Telegram 身份同步。")
    return bot


def _validate_request(count: int, request_id: UUID, expires_at: datetime | None) -> None:
    if type(count) is not int or not 1 <= count <= MAX_CDK_COUNT or not isinstance(request_id, UUID):
        raise CdkError("input", "生成数量或请求编号无效。")
    # 超时后重试原请求，渠道关闭、过期等变化不能掩盖已生成的批次。
    if ShopCdkBatch.objects.filter(request_id=request_id).exists():
        raise CdkError("already_created", "该生成请求已处理，请先核对原批次。")
    if expires_at is not None and (timezone.is_naive(expires_at) or expires_at <= timezone.now()):
        raise CdkError("expiry", "过期时间必须晚于当前时间并包含时区。")


def _issue_batch(
    bot: TelegramBot, kind: str, count: int, request_id: UUID, expires_at: datetime | None,
    operator_id: int | None, *, product: ShopProduct | None = None,
    currency: str | None = None, amount_sun: int | None = None,
) -> IssuedCdk:
    # 同一请求编号跨不同机器人并发提交时，数据库唯一约束决定哪个批次成功。
    batch, created = ShopCdkBatch.objects.get_or_create(request_id=request_id, defaults={
        "bot": bot, "telegram_bot_id": bot.telegram_id, "kind": kind, "product": product,
        "currency": currency, "amount_sun": amount_sun, "count": count, "expires_at": expires_at,
        "created_by_id": operator_id,
    })
    if not created:
        raise CdkError("already_created", "该生成请求已处理，请先核对原批次。")
    # 作废确认只展示批次和末六位。批内不得有重尾，重试耗尽时整批回滚。
    codes_by_suffix: dict[str, str] = {}
    for _ in range(count + 8):
        code = f"BOT-{secrets.token_hex(24).upper()}"
        codes_by_suffix.setdefault(code[-6:], code)
        if len(codes_by_suffix) == count:
            break
    else:
        raise CdkError("generation_failed", "兑换码生成失败，未保存此批次，请稍后重试。")
    codes = tuple(codes_by_suffix.values())
    ShopCdkCode.objects.bulk_create([
        ShopCdkCode(batch=batch, code_digest=_digest(code), code_suffix=code[-6:]) for code in codes
    ])
    return IssuedCdk(batch, codes)


@retry_sqlite_write
@transaction.atomic
def issue_product_codes(
    *, bot_id: int, product_id: int, count: int, request_id: UUID,
    operator_id: int | None, local_access: bool, expires_at: datetime | None = None,
    telegram_bot_id: int | None = None,
) -> IssuedCdk:
    """按当前机器人商品设置生成摘要存储的一次性商品码。"""
    bot = _lock_issuer(bot_id, telegram_bot_id, operator_id, local_access)
    _validate_request(count, request_id, expires_at)
    product = ShopProduct.objects.select_for_update().filter(pk=product_id, bot_id=bot_id).first()
    if product is None:
        raise CdkError("target", "未找到指定机器人或商品。")
    if product.service_id and (
        product.service.kind != "reminder" or product.service.telegram_bot_id != bot.telegram_id
    ):
        raise CdkError("disabled", "此服务不支持商品码兑换。")
    if not product.cdk_enabled:
        raise CdkError("disabled", "该商品尚未开启商品码兑换。")
    if product.subscription_days and not module_enabled("subscriptions"):
        raise PermissionDenied("商品订阅已停用。")
    return _issue_batch(bot, ShopCdkBatch.Kind.PRODUCT, count, request_id, expires_at, operator_id, product=product)


@retry_sqlite_write
@transaction.atomic
def issue_recharge_codes(
    *, bot_id: int, currency: str, amount_sun: int, count: int, request_id: UUID,
    operator_id: int | None, local_access: bool, expires_at: datetime | None = None,
    telegram_bot_id: int | None = None,
) -> IssuedCdk:
    """按机器人充值渠道开关生成指定币种和金额的充值码。"""
    bot = _lock_issuer(bot_id, telegram_bot_id, operator_id, local_access)
    _validate_request(count, request_id, expires_at)
    if currency not in ShopCurrency.values or type(amount_sun) is not int or not 0 < amount_sun <= MAX_AMOUNT_SUN:
        raise CdkError("input", "充值码币种或金额无效。")
    if not ShopCdkSettings.objects.filter(bot=bot, telegram_bot_id=bot.telegram_id, recharge_enabled=True).exists():
        raise CdkError("disabled", "该机器人尚未开启充值码渠道。")
    return _issue_batch(
        bot, ShopCdkBatch.Kind.RECHARGE, count, request_id, expires_at, operator_id,
        currency=currency, amount_sun=amount_sun,
    )


@retry_sqlite_write
@transaction.atomic
def set_recharge_cdk_enabled(
    *, bot_id: int, enabled: bool, operator_id: int | None, local_access: bool,
    telegram_bot_id: int | None = None,
) -> ShopCdkSettings:
    """充值码开关随 Telegram 身份保存，换绑后的新身份默认关闭。"""
    if type(enabled) is not bool:
        raise CdkError("input", "充值码渠道开关无效。")
    bot = _lock_issuer(bot_id, telegram_bot_id, operator_id, local_access)
    setting, _ = ShopCdkSettings.objects.update_or_create(
        bot=bot, defaults={"telegram_bot_id": bot.telegram_id, "recharge_enabled": enabled},
    )
    return setting


def normalize_code(value: str) -> str:
    if not isinstance(value, str) or not CODE_PATTERN.fullmatch(value.strip()):
        raise CdkError("format", "兑换码格式无效。")
    return value.strip().upper()


def _product_order(batch: ShopCdkBatch, account: ShopAccount) -> ShopOrder:
    if not module_enabled("products"):
        raise CdkError("disabled", "当前机器人已暂停商品码兑换。")
    product = ShopProduct.objects.select_for_update().filter(
        pk=batch.product_id, bot_id=batch.bot_id, enabled=True, cdk_enabled=True,
    ).first()
    if product is None:
        raise CdkError("disabled", "商品已下架或关闭商品码兑换。")
    if product.subscription_days and not module_enabled("subscriptions"):
        raise CdkError("disabled", "商品订阅已停用。")
    if product.stock is not None and product.stock < 1:
        raise CdkError("stock", "商品库存不足，兑换码保持未使用。")
    return record_product_order(
        account=account, product=product, quantity=1, request_id=uuid4(), payment_channel=ShopOrder.PaymentChannel.CDK,
    )


@retry_sqlite_write
@transaction.atomic
def redeem_code(owner: ShopOwner, raw_code: str, *, return_created: bool = False):
    """核销与撤销互斥，同一身份重发时返回原结果，失败则整笔回滚。"""
    digest = _digest(normalize_code(raw_code))
    # 与发码、调账一致先锁机器人，换绑和停用须等核销事务完成。SQLite 在首次读取前取得写锁。
    bots = TelegramBot.objects.filter(pk=owner.bot_id)
    reserve_sqlite_write(bots, "enabled")
    bot = bots.select_for_update().only("telegram_id", "enabled").first()
    if bot is None or bot.telegram_id != owner.telegram_bot_id:
        raise CdkError("identity", "机器人身份已变化，请重新核对。")
    codes = ShopCdkCode.objects.filter(code_digest=digest)
    item = codes.select_for_update().first()
    if item is None:
        raise CdkError("invalid", "兑换码无效。")
    batch = item.batch
    if batch.bot_id != owner.bot_id or batch.telegram_bot_id != owner.telegram_bot_id:
        raise CdkError("foreign_bot", "该兑换码不属于当前机器人。")
    # 在途重放可核对本人的旧结果。停用、下架、关渠道或到期都不能产生新的核销。
    previous = ShopCdkRedemption.objects.filter(code=item).first()
    if previous:
        if not ShopAccount.objects.filter(pk=previous.account_id, **owner.account_scope).exists():
            raise CdkError("redeemed", "该兑换码已被其他用户使用。")
        return (previous, False) if return_created else previous
    if not bot.enabled:
        raise CdkError("disabled", "机器人已停用，请重新核对。")
    if item.revoked_at is not None:
        raise CdkError("revoked", "兑换码已作废。")
    if batch.expires_at is not None and batch.expires_at <= timezone.now():
        raise CdkError("expired", "兑换码已过期。")
    try:
        account = get_shop_account(owner, lock=True)
        if batch.kind == ShopCdkBatch.Kind.RECHARGE:
            if not module_enabled("recharge") or not ShopCdkSettings.objects.select_for_update().filter(
                bot_id=owner.bot_id, telegram_bot_id=owner.telegram_bot_id, recharge_enabled=True,
            ).exists():
                raise CdkError("disabled", "当前机器人已暂停充值码兑换。")
            credit = credit_balance(
                owner, currency=batch.currency, amount_sun=batch.amount_sun, reference=f"cdk:{item.pk}",
            )
            redemption = ShopCdkRedemption.objects.create(code=item, account=account, credit_entry=credit)
        else:
            order = _product_order(batch, account)
            redemption = ShopCdkRedemption.objects.create(code=item, account=account, product_order=order)
    except ShopError as exc:
        raise CdkError(exc.code, str(exc)) from exc
    return (redemption, True) if return_created else redemption


@retry_sqlite_write
@transaction.atomic
def revoke_code(
    *, bot_id: int, code_id: UUID, operator_id: int | None, local_access: bool,
) -> ShopCdkCode:
    """作废当前机器人下尚未兑换的单码。"""
    codes = ShopCdkCode.objects.filter(pk=code_id, batch__bot_id=bot_id)
    reserve_sqlite_write(codes, "revoked_at")
    _require_operator(operator_id, local_access)
    item = codes.select_for_update().first()
    if item is None:
        raise CdkError("missing", "未找到当前机器人的兑换码。")
    if hasattr(item, "redemption"):
        raise CdkError("redeemed", "已兑换的兑换码不能作废。")
    if item.revoked_at is None:
        item.revoked_at = timezone.now()
        item.save(update_fields=["revoked_at"])
    return item
