"""外部预警来源的模块检查、节点校验与订阅生效边界。"""

from datetime import datetime
from ipaddress import ip_address
from urllib.parse import urlsplit

from botcore.models import TelegramLoginAccount, TronAlert, TronFreezeSettings
from botcore.network import network_enabled
from botcore.services.bark_personal import private_accounts


PENDING = TronAlert.Type.USDT_FREEZE_PENDING
SENTINEL_WARNING = TronAlert.Type.USDT_FREEZE_SENTINEL
SENTINEL_RESULT = TronAlert.Type.USDT_FROZEN_SENTINEL
EXTERNAL_TYPES = (PENDING, SENTINEL_WARNING, SENTINEL_RESULT)


def sentinel_accounts():
    """Bark 停用时仅保留了绑定，不会启动私聊客户端。启用后私聊监听优先。"""
    accounts = TelegramLoginAccount.objects.filter(
        status=TelegramLoginAccount.Status.LOGGED_IN, telegram_id__gt=0,
    ).exclude(session_string="")
    if network_enabled("bark"):
        accounts = accounts.exclude(pk__in=private_accounts().values("pk"))
    return accounts


def validate_pending_url(url: str, allowed_hosts: str) -> str:
    """仅对固定节点发起请求，不使用普通扫块器的密钥。内网节点可直接使用 HTTP。"""
    url = url.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        if (
            not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or parts.port == 0 or any(c.isspace() for c in url)
        ):
            return ""
        if parts.scheme == "https":
            allowed = {item.strip().casefold() for item in allowed_hosts.split(",") if item.strip()}
            return url if parts.hostname.casefold() in allowed else ""
        if parts.scheme == "http" and (parts.hostname == "localhost" or ip_address(parts.hostname).is_private):
            return url
    except ValueError:
        pass
    return ""


def pending_url() -> str:
    from botcore.network_options import pending_connection

    return pending_connection()[0]


def availability() -> dict[str, bool]:
    """兼容原 API，只表示业务模块与节点配置，不推断进程在线。"""
    return {
        "pending_available": network_enabled("tron") and bool(pending_url()),
        "sentinel_available": network_enabled("telegram_account"),
        "broadcast_available": network_enabled("telegram"),
    }


def source_since(config: TronFreezeSettings | None, kind: str) -> datetime | None:
    if not config:
        return None
    if kind == PENDING:
        return config.pending_since if config.pending_enabled else None
    if kind in (SENTINEL_WARNING, SENTINEL_RESULT):
        account = config.sentinel_account
        if (
            account and account.telegram_id and account.telegram_id == config.sentinel_telegram_id
            and account.status == TelegramLoginAccount.Status.LOGGED_IN
        ):
            return config.sentinel_since
    return None


def source_active(kind: str, observed_at: datetime) -> bool:
    """投递前复核数据库，关闭及重开均使旧任务失效。投递端不需要节点或个人账号网络。"""
    config = TronFreezeSettings.objects.select_related("sentinel_account").filter(pk=1).first()
    since = source_since(config, kind)
    return bool(since and since < observed_at)
