"""个人中心、独立按钮和商城共用的私聊钱包。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from django.db.models import Count, Q
from django.utils import timezone

from botcore import network_health
from botcore.bot.button_copy import with_callback_text
from botcore.bot.button_presets import submenu_action_enabled
from botcore.bot.commerce_navigation import MAX_PAGE, menu_reply, product_label, read_page
from botcore.bot.recharge_drafts import DRAFT_MINUTES, begin_recharge, deposit_enabled, recharge_entry
from botcore.bot.transport import is_valid_update_id
from botcore.commerce.models import ShopLedgerEntry
from botcore.commerce.recharges import (
    MAX_PENDING_RECHARGES,
    ShopRechargeRequest,
    get_receiving_address,
    recharge_history,
)
from botcore.commerce.services import ShopOwner, format_sun, list_ledger_entries, shop_summary
from botcore.models import TelegramBotButton
from botcore.modules import module_enabled

if TYPE_CHECKING:
    from botcore.bot.updates import Reply


Module = TelegramBotButton.Module
SOURCES = {Module.PROFILE: "p", Module.SHOP: "s", Module.RECHARGE: "r", Module.BALANCE: "b"}
MODULES = {code: module for module, code in SOURCES.items()}
CALLBACK = re.compile(r"w:([psrb]):([1-9][0-9]{0,18}):([a-z]+)(?::([a-zA-Z0-9]+))?(?::([1-9][0-9]{0,3}))?")
PAID_NOTICE = "如已付款，请联系客服核实，请勿重复转账。"
RECHARGE_PAUSED = f"链上充值已暂停，请勿转账。{PAID_NOTICE}"
SHOP_DEPOSIT_HINT = "点击「充值」创建订单，链上确认后自动入账。"
LEGACY_RECHARGE_NOTICE = (
    "充值方式已升级，旧版付款指引已失效。\n\n"
    f"{PAID_NOTICE}\n尚未付款请打开「充值」或发送 /shop_recharge 重新创建订单。"
)


@dataclass(frozen=True)
class WalletCallback:
    button_id: int
    module: str
    action: str
    page: int = 1
    record_id: int | None = None
    address: str = ""


def parse_wallet_callback(data: str) -> WalletCallback | None:
    match = CALLBACK.fullmatch(data) if len(data) <= 64 else None
    if not match:
        return None
    source, raw_id, action, argument, page = match.groups()
    button_id = int(raw_id)
    module = MODULES[source]
    if not is_valid_update_id(button_id):
        return None
    if argument is None and (action in {"home", "deposit"} or action == "back" and source in {"p", "s"}):
        return WalletCallback(button_id, module, action)
    if action in {"add", "trx", "usdt"} and argument and len(argument) == 34 and page is None:
        return WalletCallback(button_id, module, action, address=argument)
    if not argument or not argument.isdigit() or argument.startswith("0"):
        return None
    number = int(argument)
    if action in {"ledger", "history"} and number <= MAX_PAGE and page is None:
        return WalletCallback(button_id, module, action, page=number)
    if action == "receipt" and page and is_valid_update_id(number):
        return WalletCallback(button_id, module, action, page=int(page), record_id=number)
    return None


def wallet_key(button: TelegramBotButton, text: str, action: str, *args: str | int) -> dict[str, str]:
    data = ":".join(("w", SOURCES[button.module], str(button.pk), action, *map(str, args)))
    return {"text": text, "callback_data": data}


def _profile_action(button: TelegramBotButton, action: str) -> bool:
    return button.module != Module.PROFILE or submenu_action_enabled(button, action)


def _deposit_keys(button: TelegramBotButton):
    return [wallet_key(button, "充值", "deposit")] if module_enabled("recharge") and deposit_enabled(button) else []


def _wallet_back(button: TelegramBotButton):
    if button.module in {Module.PROFILE, Module.SHOP} and not submenu_action_enabled(button, "home"):
        label = "返回个人中心" if button.module == Module.PROFILE else "返回商城"
        return [wallet_key(button, label, "back")]
    if not module_enabled("profile"):
        return []
    return [wallet_key(button, "返回钱包", "home")]


def _pagination(button: TelegramBotButton, action: str, page: int, has_next: bool):
    row = []
    if page > 1:
        row.append(wallet_key(button, "上一页", action, page - 1))
    if has_next and page < MAX_PAGE:
        row.append(wallet_key(button, "下一页", action, page + 1))
    return [row] if row else []


def _time(value: datetime) -> str:
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M %z")


def _balances(owner: ShopOwner) -> str:
    summary = shop_summary(owner)
    from botcore.bot.subscription_display import frozen_text

    return (
        f"可用余额\n{format_sun(summary.trx_available_sun)} TRX  ·  {format_sun(summary.usdt_available_sun)} USDT"
        + frozen_text(summary)
    )


def _pending(owner: ShopOwner):
    return recharge_history(owner).filter(status=ShopRechargeRequest.Status.PENDING)


def _deposit_destination(owner: ShopOwner) -> tuple[str | None, str]:
    address = get_receiving_address(owner) if recharge_entry(owner) else None
    if not address:
        return None, "当前机器人暂未开放充值。已有订单仍可在充值记录中查看。"
    if not network_health.recharge_ready():
        return None, RECHARGE_PAUSED
    if _pending(owner).filter(expires_at__gt=timezone.now()).count() >= MAX_PENDING_RECHARGES:
        return None, "待到账订单已达上限，请先查看充值记录。"
    return address, ""


def _home(owner: ShopOwner, button: TelegramBotButton) -> Reply:
    text = f"我的钱包\n\n{_balances(owner)}"
    rows = []
    if module_enabled("recharge"):
        counts = _pending(owner).aggregate(
            active=Count("pk", filter=Q(expires_at__gt=timezone.now())),
            legacy=Count("pk", filter=Q(expected_amount_sun__isnull=True)),
        )
        text += f"\n\n充值待到账：{counts['active']} 笔"
        if counts["legacy"]:
            text += f"\n旧申请待审核：{counts['legacy']} 笔"
        rows.append([*_deposit_keys(button), wallet_key(button, "充值记录", "history", 1)])
    text += "\n余额仅用于当前机器人的商城消费。"
    ledger = [wallet_key(button, "余额明细", "ledger", 1)] if _profile_action(button, "ledger") else []
    rows.append([*ledger, wallet_key(button, "刷新余额", "home")])
    if button.module in {Module.PROFILE, Module.SHOP}:
        rows.append([wallet_key(button, "返回个人中心" if button.module == Module.PROFILE else "返回商城", "back")])
    return menu_reply(owner.telegram_user_id, text, rows)


def _recharge_numbers(owner: ShopOwner, entries: list[ShopLedgerEntry]) -> dict[str, str]:
    # 仅查本页流水，兼容历史数据库事件以及后来按事件序号入账的记录。
    tx_ids = {
        match[1] for entry in entries if entry.kind == ShopLedgerEntry.Kind.RECHARGE
        if (match := re.fullmatch(r"tron:([a-f0-9]{64}):[0-9]+", entry.reference))
    }
    records = recharge_history(owner).filter(
        status=ShopRechargeRequest.Status.CREDITED, tx_id__in=tx_ids,
    ).values_list("tx_id", "redis_event_index", "event__event_index", "order_number")
    return {
        f"tron:{tx_id}:{index if index is not None else legacy_index}": number
        for tx_id, index, legacy_index, number in records
    }


def _ledger(owner: ShopOwner, button: TelegramBotButton, page: int) -> Reply:
    entries, has_next = read_page(
        list_ledger_entries(owner).select_related("order", "adjustment").defer(
            "adjustment__reason", "adjustment__operator_name", "adjustment__operator", "adjustment__balance_version",
        ), page,
    )
    lines = [f"余额明细 · 第 {page} 页", _balances(owner)]
    identifiers = []
    numbers = _recharge_numbers(owner, entries)
    for entry in entries:
        signed = ("+" if entry.amount_sun > 0 else "") + format_sun(entry.amount_sun)
        item = f"{entry.get_kind_display()}  {signed} {entry.currency}"
        if entry.kind == ShopLedgerEntry.Kind.RECHARGE and entry.reference in numbers:
            number = numbers[entry.reference]
            item += f"\n充值订单号：{number}"
            identifiers.append(number)
        elif entry.kind == ShopLedgerEntry.Kind.ADJUST and hasattr(entry, "adjustment"):
            number = entry.adjustment.public_id.hex
            item += f"\n调整单号：{number}"
            identifiers.append(number)
        elif entry.order and entry.order.account_id == entry.account_id:
            order = entry.order
            item += f"\n{product_label(order.product_name)} × {order.quantity}\n订单号：{order.public_id.hex}"
            identifiers.append(order.public_id.hex)
        lines.append(f"{item}\n{_time(entry.created_at)}")
    if not entries:
        lines.append("这一页暂无余额变动。")
    rows = _pagination(button, "ledger", page, has_next)
    rows.append([*_deposit_keys(button), *_wallet_back(button)])
    return menu_reply(owner.telegram_user_id, "\n\n".join(lines), rows, codes=tuple(identifiers))


def recharge_guide(
    owner: ShopOwner, button: TelegramBotButton, *, currency: str = "", address_seen: str = "", entry: bool = False,
) -> Reply:
    """先选币种，出单后再展示可付款的精确金额与地址。"""
    address, reason = _deposit_destination(owner)
    rows = [[wallet_key(button, "充值记录", "history", 1), *_wallet_back(button)]]
    if not address:
        return menu_reply(owner.telegram_user_id, reason, rows)
    if currency:
        if address_seen != address:
            return menu_reply(owner.telegram_user_id, "收款地址已变更，请重新打开充值。", [
                [wallet_key(button, "重新充值", "deposit")], *rows,
            ])
        begin_recharge(owner, button, address, currency)
        text = (
            f"充值 {currency}\n\n请在 {DRAFT_MINUTES} 分钟内输入充值金额，最多两位小数，例如 100 或 20.50。\n"
            "下单后会分配专属小数尾数，请按订单显示的金额转账。\n发送 /cancel 取消输入。"
        )
        return menu_reply(owner.telegram_user_id, text, [[wallet_key(button, "重选币种", "deposit")], *rows])
    text = (
        "钱包充值\n\n请选择充值币种，使用 TRON 主网转入 TRX 或 USDT（TRC20）。\n\n"
        "先创建订单，再按订单的精确金额转账。链上确认后自动入账并通知你，无需提交交易哈希。"
    )
    rows.insert(0, [wallet_key(button, coin, coin.lower(), address) for coin in ("TRX", "USDT")])
    reply = menu_reply(owner.telegram_user_id, text, rows)
    return with_callback_text(button, reply) if entry else reply


def recharge_list(owner: ShopOwner, button: TelegramBotButton, page: int, *, shop_entry: bool = False) -> Reply:
    records, has_next = read_page(recharge_history(owner), page)
    lines = [f"充值记录 · 第 {page} 页"]
    rows = []
    if shop_entry:
        _, reason = _deposit_destination(owner)
        lines.append(reason or SHOP_DEPOSIT_HINT)
    for record in records:
        status = record.display_status
        amount = record.expected_amount_sun or record.amount_sun
        if amount is not None:
            status += f" · {format_sun(amount)} {record.currency}"
        label = f"{record.order_number} · {status}"
        rows.append([wallet_key(button, label, "receipt", record.pk, page)])
    if not records:
        lines.append("这一页暂无充值记录。")
    else:
        lines.append("点击订单查看金额、收款地址和到账进度。")
    rows.extend(_pagination(button, "history", page, has_next))
    rows.append([*_deposit_keys(button), *_wallet_back(button)])
    return menu_reply(owner.telegram_user_id, "\n\n".join(lines), rows)


def _automatic_details(record: ShopRechargeRequest, lines: list[str], codes: list[str]) -> None:
    if (
        record.status == record.Status.PENDING and record.expires_at > timezone.now()
        and not network_health.recharge_ready()
    ):
        # 已付款用户仍能查单、刷新进度。暂停时不生成复制金额或收款地址的实体。
        lines.append(RECHARGE_PAUSED)
        return
    network = "TRON 主网（TRC20）" if record.currency == "USDT" else "TRON 主网"
    amount = format_sun(record.expected_amount_sun)
    lines.extend([f"网络：{network}", f"应到账金额：{amount} {record.currency}", f"收款地址\n{record.receiving_address}"])
    codes.extend([amount, record.receiving_address])
    if record.status == record.Status.CREDITED:
        lines.append(f"链上时间：{_time(record.block_timestamp)}\n入账时间：{_time(record.credited_at)}")
    elif record.status == record.Status.EXPIRED or record.expires_at <= timezone.now():
        lines.append("订单已过期，请勿再转账。有效期内已上链的转账仍会自动确认，请勿重复支付。")
    else:
        lines.append(f"请于 {timezone.localtime(record.expires_at):%Y-%m-%d %H:%M:%S %z} 前上链。")
        lines.append(
            "请单笔普通转账，保留全部小数位。交易所提现请确保扣费后实际到账金额与上方完全一致。"
            "不支持内部转账或合约批量分发。\n\n链上确认后按实际到账金额自动入账并通知你，请勿重复支付。"
        )


def recharge_detail(
    owner: ShopOwner, button: TelegramBotButton, record: ShopRechargeRequest | None, page: int = 1,
) -> Reply:
    rows = [[wallet_key(button, "充值记录", "history", page), *_wallet_back(button)]]
    if record is None:
        return menu_reply(owner.telegram_user_id, "未找到这笔充值申请。", rows)
    rows.insert(0, [wallet_key(button, "刷新进度", "receipt", record.pk, page)])
    reply = _render_recharge_detail(owner, record, rows)
    if record.is_automatic and record.status == record.Status.PENDING:
        reply["recharge_order_number"] = record.order_number
    return reply


def _payment_button(reply: Reply) -> str:
    """旧版币种按钮也带有地址，重放时不能只检查正文。"""
    rows = (reply.get("reply_markup") or {}).get("inline_keyboard", [])
    for row in rows:
        for key in row:
            data = key.get("callback_data")
            if not isinstance(data, str) or not data.startswith("w:"):
                continue
            callback = parse_wallet_callback(data)
            if callback and callback.action in {"add", "trx", "usdt"}:
                return callback.action
    return ""


def _legacy_payment_prompt(reply: Reply) -> bool:
    """旧回执没有订单号。按完整提示格式识别，保留历史申请详情与普通客服消息。"""
    text = reply["text"]
    return (
        text.startswith("提交充值凭证\n\n收款地址\n")
        or ("收款地址（点击复制）\n" in text and "转账完成后，点击下方「提交交易哈希」。" in text)
        or text.startswith("充值与记录\nTRON 主网收款地址：")
        or (text.startswith("充值记录 · 第 ") and "\n\nTRON 主网收款地址（TRX、TRC20 USDT）\n" in text)
        or text in {
            "发送 /shop_recharge 和 64 位十六进制交易哈希提交充值凭证。",
            "请直接发送 64 位十六进制交易哈希，或发送 /cancel 取消输入。",
            "本次充值输入已失效，请重新打开充值并核对收款地址。",
        }
    )


def refresh_recharge_reply(reply: Reply, bot_id: int, telegram_bot_id: int) -> Reply:
    """付款提示随回执重试时重新读取订单，避免过期或已入账后仍要求付款。"""
    if "recharge_order_number" not in reply:
        button = _payment_button(reply)
        if button == "add" or _legacy_payment_prompt(reply):
            notice = LEGACY_RECHARGE_NOTICE if network_health.recharge_ready() else RECHARGE_PAUSED
            return menu_reply(reply["chat_id"], notice)
        # 覆盖升级前已入回执的币种与金额输入提示，以及未消耗草稿的转发消息。
        text = reply["text"]
        if button or text.startswith(("充值 TRX\n\n请在 ", "充值 USDT\n\n请在 ")) or text in {
            "请直接输入充值金额，或发送 /cancel 取消输入。",
            "请直接输入 TRX 充值金额，或发送 /cancel 取消输入。",
            "请直接输入 USDT 充值金额，或发送 /cancel 取消输入。",
        }:
            if not network_health.recharge_ready():
                return menu_reply(reply["chat_id"], RECHARGE_PAUSED)
        if text.startswith("充值记录 · 第 ") and SHOP_DEPOSIT_HINT in text and not network_health.recharge_ready():
            return {**reply, "text": text.replace(SHOP_DEPOSIT_HINT, RECHARGE_PAUSED)}
        return reply
    if not module_enabled("recharge"):
        return menu_reply(reply["chat_id"], RECHARGE_PAUSED)
    owner = ShopOwner(bot_id, telegram_bot_id, reply["chat_id"])
    record = recharge_history(owner).filter(
        order_number=reply["recharge_order_number"], expected_amount_sun__isnull=False,
        account__bot__enabled=True, account__bot__telegram_id=telegram_bot_id,
    ).first()
    if record is None:
        return menu_reply(reply["chat_id"], "暂时无法确认这笔充值订单，请勿转账。")
    return _render_recharge_detail(owner, record, (reply["reply_markup"] or {}).get("inline_keyboard", []))


def _render_recharge_detail(
    owner: ShopOwner, record: ShopRechargeRequest, rows: list[list[dict[str, str]]],
) -> Reply:
    lines = [f"充值详情 · {record.display_status}", f"充值订单号\n{record.order_number}"]
    codes = [record.order_number]
    if record.is_automatic:
        _automatic_details(record, lines, codes)
    else:
        lines.append(f"提交时的收款地址\n{record.receiving_address}")
        codes.append(record.receiving_address)
        if record.reviewed_at:
            lines.append(f"审核时间：{_time(record.reviewed_at)}")
        if record.status == ShopRechargeRequest.Status.REJECTED:
            lines.append("本次申请未入账。如有疑问，请向客服提供交易哈希核实。")
        elif record.status == ShopRechargeRequest.Status.PENDING:
            lines.append("这是旧版充值申请，已登记凭证，无需重复提交。")
    if record.tx_id:
        lines.append(f"交易哈希（TXID）\n{record.tx_id}")
        codes.append(record.tx_id)
    lines.append(f"创建时间：{_time(record.created_at)}")
    if record.status == ShopRechargeRequest.Status.CREDITED:
        lines.extend([f"已入账：+{format_sun(record.amount_sun)} {record.currency}", _balances(owner)])
    return menu_reply(owner.telegram_user_id, "\n\n".join(lines), rows, codes=tuple(codes))


def wallet_menu_reply(owner: ShopOwner, button: TelegramBotButton, callback: WalletCallback | None) -> Reply:
    # 历史按钮可以从其他模块跳入，需同时核对目的功能。
    wallet = callback.action in {"home", "ledger"} if callback else button.module == Module.BALANCE
    if wallet and not module_enabled("commerce", "profile"):
        return menu_reply(owner.telegram_user_id, "钱包已停用。")
    if not wallet and not module_enabled("recharge"):
        return menu_reply(owner.telegram_user_id, RECHARGE_PAUSED)
    if callback is None:
        if button.module == Module.BALANCE:
            return with_callback_text(button, _ledger(owner, button, 1))
        return recharge_guide(owner, button, entry=True)
    match callback.action:
        case "add":
            return menu_reply(owner.telegram_user_id, LEGACY_RECHARGE_NOTICE)
        case "deposit":
            return recharge_guide(owner, button)
        case "trx" | "usdt":
            return recharge_guide(owner, button, currency=callback.action.upper(), address_seen=callback.address)
        case "ledger":
            return _ledger(owner, button, callback.page)
        case "history":
            return recharge_list(owner, button, callback.page)
        case "receipt":
            record = recharge_history(owner).filter(pk=callback.record_id).first()
            return recharge_detail(owner, button, record, callback.page)
        case _:
            return _home(owner, button)
