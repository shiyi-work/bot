"""为同一收款地址分配独立应付金额，并用固化凭证原子入账。"""

import re
import secrets
from collections.abc import Callable
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from botcore import network_health
from botcore.commerce.chain_receipts import begin_recharge_check, is_shop_receipt, recharge_check_claim_has_expired
from botcore.commerce.models import ShopCurrency
from botcore.commerce.recharge_notifications import enqueue_recharge_notification
from botcore.commerce.recharges import MAX_PENDING_RECHARGES, RechargeError, ShopRechargeRequest, get_receiving_address
from botcore.commerce.services import BALANCE_FIELDS, MAX_AMOUNT_SUN, ShopOwner, credit_balance, get_shop_account
from botcore.models import TelegramBot
from botcore.tron.confirmed_receipts import ConfirmedReceipt
from botcore.tron.persistence import reserve_sqlite_write
from botcore.tron.redis_store import TronRedisStore
from botcore.tron.transaction_indexes import normalized_tx_id

ORDER_LIFETIME = timedelta(minutes=30)
_CENT = 10_000
_AMOUNT = re.compile(r"[0-9]{1,13}(?:\.[0-9]{1,2})?")
Status = ShopRechargeRequest.Status


def _requested_sun(text: str) -> int:
    if not isinstance(text, str) or not _AMOUNT.fullmatch(text.strip()):
        raise RechargeError("请输入正数金额，最多保留两位小数。")
    whole, _, fraction = text.strip().partition(".")
    amount = int(whole) * 1_000_000 + int(fraction.ljust(2, "0")) * _CENT
    if not 0 < amount <= MAX_AMOUNT_SUN - (_CENT - 1):
        raise RechargeError("充值金额超出范围，请重新输入。")
    return amount


def _allocate_amount(address: str, currency: str, requested: int) -> int:
    # 同一地址、币种下永久保留尾数。延迟的提现不能命中后来创建的另一笔订单。
    occupied = set(ShopRechargeRequest.objects.filter(
        receiving_address=address, currency=currency,
        expected_amount_sun__gt=requested, expected_amount_sun__lt=requested + _CENT,
    ).order_by().values_list("expected_amount_sun", flat=True))
    # 先使用四位小数，尽量兼容交易所的提币精度。空间不足再逐位扩展。
    for step in (100, 10, 1):
        available = [requested + tail for tail in range(step, _CENT, step) if requested + tail not in occupied]
        if available:
            return secrets.choice(available)
    raise RechargeError("此金额的充值尾数已用完，请换一个充值金额。")


@transaction.atomic
def create_recharge_order(
    owner: ShopOwner, *, currency: str, amount_text: str, expected_address: str,
) -> ShopRechargeRequest:
    """从已验证的私聊草稿创建订单，调用方与 Telegram 更新回执共同提交。"""
    # 新单与停用 TRON 模块共用事务锁，旧单的到账核验仍按原订单处理。
    if not network_health.recharge_ready(lock=True):
        raise RechargeError("链上到账核验暂不可用，请勿转账。", code="verification_unavailable")
    if currency not in ShopCurrency.values:
        raise RechargeError("请选择 TRX 或 USDT。")
    requested = _requested_sun(amount_text)
    account = get_shop_account(owner, lock=True)
    if not TelegramBot.objects.filter(pk=owner.bot_id, telegram_id=owner.telegram_bot_id, enabled=True).exists():
        raise RechargeError("当前机器人暂未开放充值。", code="address_unavailable")
    address = get_receiving_address(owner, lock=True)
    if address is None:
        raise RechargeError("当前机器人暂未开放充值。", code="address_unavailable")
    if address != expected_address:
        raise RechargeError("收款地址已变更，请重新打开充值。", code="address_changed")

    now = timezone.now()
    pending = account.recharges.filter(status=Status.PENDING, expires_at__gt=now)
    if pending.count() >= MAX_PENDING_RECHARGES:
        raise RechargeError("待到账订单已达上限，请先查看充值记录。")
    expected = _allocate_amount(address, currency, requested)
    reserved = sum(pending.filter(currency=currency).values_list("expected_amount_sun", flat=True))
    if getattr(account, BALANCE_FIELDS[currency]) + reserved + expected > MAX_AMOUNT_SUN:
        raise RechargeError("含待到账订单的余额将超出上限，请减少充值金额。")
    return account.recharges.create(
        receiving_address=address, currency=currency, requested_amount_sun=requested,
        expected_amount_sun=expected, expires_at=now + ORDER_LIFETIME,
    )


def expire_recharge_orders() -> int:
    """过期停止展示付款指引，仍按区块时间接受在有效期内付款的延迟回执。"""
    return ShopRechargeRequest.objects.filter(
        status=Status.PENDING, expires_at__lte=timezone.now(),
    ).update(status=Status.EXPIRED)


def _recharge_order_for_amount(address: str, currency: str, amount_sun: int):
    return ShopRechargeRequest.objects.filter(
        receiving_address=address, currency=currency, expected_amount_sun=amount_sun,
    )


def claim_recharge_check(store: TronRedisStore, event: dict) -> str | None:
    """接管与入账按订单串行，常规领取和节点查询无需锁订单。"""
    check_id = event["id"]
    token = begin_recharge_check(store, check_id, allow_takeover=False)
    if token is not None or not recharge_check_claim_has_expired(store, check_id):
        return token
    address, currency, amount = event.get("to_address"), event.get("currency"), event.get("amount_sun")
    if (
        isinstance(address, str) and currency in ShopCurrency.values
        and type(amount) is int and 0 < amount <= MAX_AMOUNT_SUN
    ):
        with transaction.atomic():
            order = _recharge_order_for_amount(address, currency, amount)
            reserve_sqlite_write(order.filter(pk__isnull=True), "status")
            # 接管时还没有固化区块时间。同一收款地址、币种和金额永久对应同一订单。
            order.select_for_update().values_list("pk", flat=True).first()
            return begin_recharge_check(store, check_id)
    return begin_recharge_check(store, check_id)


@transaction.atomic(durable=True)
def credit_confirmed_recharge(
    receipt: ConfirmedReceipt, *, before_commit: Callable[[], None] | None = None,
) -> ShopRechargeRequest | None:
    """返回本次新入账的订单。并发重放、已结束的订单和无匹配的凭证均不改余额。"""
    tx_id = normalized_tx_id(receipt.tx_id)
    if (
        not tx_id or type(receipt.amount_sun) is not int or not 0 < receipt.amount_sun <= MAX_AMOUNT_SUN
        or not is_shop_receipt(receipt.currency, receipt.contract_address, receipt.amount_sun,
                               receipt.from_address, receipt.to_address)
    ):
        return None
    candidates = _recharge_order_for_amount(receipt.to_address, receipt.currency, receipt.amount_sun).filter(
        created_at__lte=receipt.block_timestamp, expires_at__gt=receipt.block_timestamp,
        status__in=(Status.PENDING, Status.EXPIRED),
    )
    reserve_sqlite_write(candidates.filter(pk__isnull=True), "status")
    order = candidates.select_for_update().first()
    if order is None:
        return None

    # 归属和地址以出单时为准。之后更换机器人或收款地址不能转移这笔充值。
    account = order.account
    owner = ShopOwner(account.bot_id, account.telegram_bot_id, account.user.telegram_id)
    entry = credit_balance(
        owner, currency=receipt.currency, amount_sun=receipt.amount_sun,
        reference=f"tron:{tx_id}:{receipt.event_index}",
    )
    order.status = Status.CREDITED
    order.tx_id = tx_id
    order.redis_event_index = receipt.event_index
    order.amount_sun = receipt.amount_sun
    order.block_number = receipt.block_number
    order.block_timestamp = receipt.block_timestamp
    order.credited_at = timezone.now()
    order.save(update_fields=[
        "status", "tx_id", "redis_event_index", "amount_sun", "block_number", "block_timestamp", "credited_at",
    ])
    enqueue_recharge_notification(order, balance_sun=getattr(entry.account, BALANCE_FIELDS[receipt.currency]))
    if before_commit is not None:
        before_commit()
    return order
