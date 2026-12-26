"""管理员按用户设置商城余额，调整单与流水在同一事务中落库。"""

from hashlib import sha256
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction

from botcore.commerce.models import ShopBalanceAdjustment, ShopLedgerEntry
from botcore.commerce.services import BALANCE_FIELDS, MAX_AMOUNT_SUN, ShopOwner, get_shop_account
from botcore.models import TelegramBot, TelegramBotUser, TelegramUser
from botcore.tron.persistence import reserve_sqlite_write


class AdjustmentConflict(ValueError):
    """用户、钱包快照或请求编号已经发生变化。"""


def wallet_version(
    owner: ShopOwner, trx: int, usdt: int, latest_entry: int | None, trx_frozen: int = 0, usdt_frozen: int = 0,
) -> str:
    # 余额先扣后补可能回到原值，仍需最新流水编号才能拒绝旧页面上的确认。
    state = (owner.bot_id, owner.telegram_bot_id, owner.telegram_user_id, trx, usdt, latest_entry or 0)
    # 冻结与释放不会更改账面额和消费流水，但调账确认里的可用额会变化。
    if trx_frozen or usdt_frozen:
        state += (trx_frozen, usdt_frozen)
    return sha256(":".join(map(str, state)).encode("ascii")).hexdigest()


def _lock_recipient(owner: ShopOwner, user_id: int) -> None:
    bot = TelegramBot.objects.select_for_update().only("telegram_id").get(pk=owner.bot_id)
    if bot.telegram_id != owner.telegram_bot_id:
        raise AdjustmentConflict("机器人身份已变化，请刷新列表。")
    user = TelegramUser.objects.select_for_update().get(pk=user_id, telegram_id=owner.telegram_user_id)
    relation = TelegramBotUser.objects.select_for_update().get(bot_id=owner.bot_id, user_id=user.pk)
    if user.is_bot or not user.is_active:
        raise AdjustmentConflict("只能调整有效真人用户的余额。")
    if relation.private_telegram_bot_id not in (None, owner.telegram_bot_id):
        raise AdjustmentConflict("私聊记录属于旧机器人身份，请用户先私聊当前机器人。")


@transaction.atomic
def adjust_balance(
    *, bot: int, user: int, telegram_bot_id: int, telegram_user_id: int, currency: str,
    expected_balance: int, target_balance: int, balance_version: str, request_id: UUID,
    reason: str, operator_id: int,
) -> tuple[ShopBalanceAdjustment, bool]:
    """接收最小单位整数。原请求可重放，但不能更换对象、操作人、原因或金额。"""
    if (
        currency not in BALANCE_FIELDS or expected_balance == target_balance
        or any(type(value) is not int or not 0 <= value <= MAX_AMOUNT_SUN for value in (expected_balance, target_balance))
        or not isinstance(request_id, UUID)
    ):
        raise ValidationError("请核对调账请求编号、币种和调整前后余额。")
    if not isinstance(reason, str) or not reason.isprintable() or not 1 <= len(reason.strip()) <= 200:
        raise ValidationError("请填写 1 至 200 字的单行调整原因。")
    reason = reason.strip()
    owner = ShopOwner(bot, telegram_bot_id, telegram_user_id)
    reserve_sqlite_write(TelegramBot.objects.filter(pk__isnull=True), "enabled")
    operator = get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).first()
    if operator is None or not operator.get_username().strip():
        raise PermissionDenied("请登录具名员工超级管理员账号后调整余额。")
    _lock_recipient(owner, user)
    account = get_shop_account(owner, lock=True)
    previous = ShopBalanceAdjustment.objects.select_related("ledger").filter(request_id=request_id).first()
    if previous:
        if (
            previous.operator_id != operator.pk or previous.ledger.account_id != account.pk
            or previous.ledger.currency != currency or previous.balance_version != balance_version
            or previous.balance_before_sun != expected_balance or previous.balance_after_sun != target_balance
            or previous.reason != reason
        ):
            raise AdjustmentConflict("请求编号已用于其他调整，请刷新核对。")
        return previous, False

    field = BALANCE_FIELDS[currency]
    latest = account.ledger_entries.order_by("-pk").values_list("pk", flat=True).first()
    from botcore.subscriptions.holds import frozen_amounts

    holds = frozen_amounts([account.pk])
    if target_balance < holds.get((account.pk, currency), 0):
        raise AdjustmentConflict("调整后的余额不能低于本币种的冻结金额。")
    current_version = wallet_version(
        owner, account.trx_balance_sun, account.usdt_balance_sun, latest,
        holds.get((account.pk, "TRX"), 0), holds.get((account.pk, "USDT"), 0),
    )
    if getattr(account, field) != expected_balance or balance_version != current_version:
        raise AdjustmentConflict("余额或流水已变化，请刷新后重新核对。")

    public_id = uuid4()
    entry = ShopLedgerEntry.objects.create(
        account=account, kind=ShopLedgerEntry.Kind.ADJUST, reference=str(public_id),
        currency=currency, amount_sun=target_balance - expected_balance,
    )
    try:
        with transaction.atomic():
            adjustment = ShopBalanceAdjustment.objects.create(
                public_id=public_id, request_id=request_id, balance_version=balance_version,
                balance_before_sun=expected_balance, balance_after_sun=target_balance,
                ledger=entry, reason=reason, operator=operator, operator_name=operator.get_username(),
            )
    except IntegrityError:
        # 不同操作员对不同账户并发复用请求号时，不会竞争同一行锁。唯一约束决定哪笔提交。
        if ShopBalanceAdjustment.objects.filter(request_id=request_id).exists():
            raise AdjustmentConflict("请求编号已用于其他调整，请刷新核对。") from None
        raise
    setattr(account, field, target_balance)
    account.save(update_fields=[field])
    return adjustment, True
