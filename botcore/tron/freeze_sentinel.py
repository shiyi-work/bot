"""通过已登录的个人账号只读采集 TRONSentinel 公开群的第三方提示。"""

import asyncio
import re
from contextlib import suppress
from datetime import datetime, timedelta

from asgiref.sync import async_to_sync, sync_to_async
from django.utils import timezone
from telethon import errors, types

from botcore.models import TelegramLoginAccount, TronAlert
from botcore.modules import module_enabled
from botcore.network import network_enabled
from botcore.services import telegram_accounts
from botcore.tron.addresses import is_valid_tron_address
from botcore.tron.freeze_config import sentinel_accounts


GROUP_USERNAME = "TRONSentinel"
GROUP_ID = 2766291089
BOT_ID = 7795899016
PAGE_SIZE = 100
LIFETIME = timedelta(minutes=5)

# 只识别观察到的四行格式，不转发原文、余额、用户资料或第三方操作建议。
_MESSAGE = re.compile(
    r"⚠\ufe0f? 地址：(T[1-9A-HJ-NP-Za-km-z]{33})\n"
    r"状态：(🟠 即将冻结 请及时转移USDT|🔴 已冻结)\n"
    r"USDT余额：(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,6})?\n"
    r"TRX余额：(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,6})?"
)


class SentinelUnavailable(RuntimeError):
    """外层只记录固定诊断，限流时至少等待 Telegram 要求的时长。"""

    def __init__(self, retry_after: int = 15, *, rate_limited: bool | None = None):
        super().__init__("TRONSentinel 暂时无法读取，请核对账号、群组身份及网络状态。")
        self.retry_after = retry_after
        # FloodWait 可能恰好要求 15 秒，不能仅由等待时长判断来源。
        self.rate_limited = retry_after > 15 if rate_limited is None else rate_limited


def _eligible(account: TelegramLoginAccount) -> bool:
    # 私聊监听可能运行在其他进程，依据同库的有效绑定避开正在监听的账号。
    return (
        network_enabled("telegram_account")
        and module_enabled("tron", "accounts")
        and sentinel_accounts().filter(
            pk=account.pk, telegram_id=account.telegram_id, updated_at=account.updated_at,
        ).exists()
    )


def _signal(message, since: datetime, now: datetime) -> dict | None:
    sender = message.sender
    observed = message.date
    if (
        message.sender_id != BOT_ID or getattr(sender, "id", None) != BOT_ID
        or getattr(sender, "bot", None) is not True or (sender.username or "").casefold() != "usdtqkbot"
        or message.out or message.action or message.edit_date or message.fwd_from
        or message.via_bot_id or message.media or message.entities or message.reply_markup
        or not isinstance(observed, datetime) or timezone.is_naive(observed)
        or observed <= since or not now - LIFETIME < observed <= now + timedelta(seconds=30)
    ):
        return None
    match = _MESSAGE.fullmatch(message.message or "")
    if not match or not is_valid_tron_address(match[1]):
        return None
    return {
        "alert_type": TronAlert.Type.USDT_FROZEN_SENTINEL if match[2] == "🔴 已冻结" else TronAlert.Type.USDT_FREEZE_SENTINEL,
        "address_value": match[1], "message_id": message.id, "observed_at": observed,
        "expires_at": observed + LIFETIME,
    }


async def _read(client, account: TelegramLoginAccount, after_id: int | None, since: datetime):
    try:
        async with asyncio.timeout(telegram_accounts.OPERATION_TIMEOUT_SECONDS):
            await client.connect()
            # 连接建立期间管理员可能已停用账号模块。身份查询也是外部请求，
            # 必须在发起前重新核对许可，避免旧轮次继续访问 Telegram。
            if not await sync_to_async(_eligible)(account):
                raise SentinelUnavailable()
            me = await client.get_me()
            if not me or me.id != account.telegram_id or me.bot or not await sync_to_async(_eligible)(account):
                raise SentinelUnavailable()
            group = await client.get_entity(GROUP_USERNAME)
            if (
                group.id != GROUP_ID or not group.megagroup or group.broadcast
                or (group.username or "").casefold() != GROUP_USERNAME.casefold()
                or group.title != "钱包地址冻结预警" or not await sync_to_async(_eligible)(account)
            ):
                raise SentinelUnavailable()
            if after_id is None:
                messages = await client.get_messages(group, limit=1)
            else:
                messages = await client.get_messages(group, limit=PAGE_SIZE, min_id=after_id, reverse=True)
    finally:
        with suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=5)

    cursor = after_id or 0
    signals = []
    now = timezone.now()
    for message in sorted(messages, key=lambda row: row.id):
        if (
            type(message.id) is not int or not 0 < message.id < 2**31
            or not isinstance(message.peer_id, types.PeerChannel) or message.peer_id.channel_id != GROUP_ID
        ):
            raise SentinelUnavailable()
        if message.id <= cursor:
            continue
        cursor = message.id
        # 首轮仅建立基线。即使是无关消息也推进游标，以免重复读取同一页。
        if after_id is not None and (signal := _signal(message, since, now)):
            signals.append(signal)
    return cursor, signals


def poll_sentinel(
    account: TelegramLoginAccount, after_id: int | None, since: datetime,
) -> tuple[int, list[dict]]:
    """从上次已提交的消息号继续，调用方将返回游标与本批告警一起提交。"""
    if (
        (after_id is not None and (type(after_id) is not int or not 0 <= after_id < 2**31))
        or not isinstance(since, datetime) or timezone.is_naive(since)
    ):
        raise ValueError("无效的 TRONSentinel 读取范围。")
    try:
        if not _eligible(account):
            raise SentinelUnavailable()
        client = telegram_accounts.prepare_logged_in_client(account, request_retries=0)
        result = async_to_sync(_read)(client, account, after_id, since)
        if not _eligible(account):
            raise SentinelUnavailable()
        return result
    except (errors.FloodWaitError, errors.FloodPremiumWaitError, errors.SlowModeWaitError) as error:
        raise SentinelUnavailable(max(1, error.seconds), rate_limited=True) from None
    except Exception:
        raise SentinelUnavailable() from None
