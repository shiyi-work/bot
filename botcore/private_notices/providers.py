"""向本人指定的渠道发送一次私聊提醒。仅返回脱敏结果，由投递任务决定重试。"""

import json
import re
import smtplib
import ssl
from contextlib import closing
from email.message import EmailMessage
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from django.db import DatabaseError

from botcore.network import network_enabled as network_permitted

try:
    from botcore.services import bark
except ImportError:
    bark = None


ERROR_CODES = frozenset({
    "disabled", "invalid_target", "unavailable", "network_error", "invalid_response",
    "rate_limited", "rejected", "not_configured", "unknown_error",
})
_MAPPED_CHANNELS = frozenset({"webhook", "email"})
_TIMEOUT = 5
_MAX_RESPONSE = 8192


class DeliveryError(Exception):
    """只允许有限的错误类别进入投递记录，禁止携带远端响应。"""

    def __init__(self, code: str, *, retryable: bool):
        self.code = code if code in ERROR_CODES else "unknown_error"
        self.retryable = retryable
        super().__init__(self.code)


def bark_worker_enabled() -> bool:
    """读取个人 Bark 通知的模块状态。"""
    return network_permitted("bark")


def network_enabled(channel: str = "") -> bool:
    """绑定、入队和最终投递均复查业务模块。

    秘书模式的 Bark 渠道同时受私聊通知和 Bark 通知模块约束。
    """
    return network_permitted("private_notice") and (
        channel != "bark" or bark_worker_enabled()
    )


def _require_network(channel: str) -> None:
    if not network_enabled(channel):
        raise DeliveryError("disabled", retryable=False)


def validate_notice_target(channel: str, alias: str, address: str) -> None:
    """后台保存、本人绑定和真实投递都按同一规则核对目标。"""
    if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", alias):
        raise ValueError
    if not isinstance(address, str) or not address.isascii() or re.search(r"[\x00-\x20\x7f\\]", address):
        raise ValueError
    if channel == "webhook":
        URLValidator(schemes=["https"])(address)
        parsed = urlsplit(address)
        if parsed.username is not None or parsed.fragment or parsed.port == 0:
            raise ValueError
    elif channel == "email":
        validate_email(address)
    else:
        raise ValueError


def _mapped_target(channel: str, alias: str) -> tuple[str, str]:
    """用户只能选择预设的目标。将本次授权绑定到确切目标，避免同名配置被替换后误发。"""
    from botcore.network_options import notice_targets

    try:
        address = notice_targets(channel)[alias]
        validate_notice_target(channel, alias, address)
    except (ValueError, TypeError, KeyError, RecursionError, ValidationError):
        raise ValueError("通知目标不可用，请核对服务端分配的绑定码。") from None
    digest = sha256(f"{channel}:{address}".encode()).hexdigest()
    return f"{alias}:{digest}", address


def normalize_target(channel: str, value: str) -> str:
    """绑定时校验输入，返回值需要整体加密保存，不可展示给用户。"""
    value = value.strip() if isinstance(value, str) else ""
    if channel in _MAPPED_CHANNELS:
        return _mapped_target(channel, value)[0]
    if channel == "pushplus" and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value):
        return value
    if channel == "bark":
        if bark is None:
            raise ValueError("当前版本未安装 Bark 推送服务。")
        return bark.parse_device_key(value)
    raise ValueError("通知渠道或令牌格式无效。")


def _pushplus_result(raw: bytes) -> None:
    try:
        if len(raw) > _MAX_RESPONSE:
            raise ValueError
        payload = json.loads(raw.decode())
        code = payload["code"]
        if type(code) is not int:
            raise ValueError
        if code == 200:
            if not isinstance(payload.get("data"), str) or not payload["data"].strip():
                raise ValueError
            return
    except (ValueError, TypeError, KeyError, RecursionError):
        raise DeliveryError("invalid_response", retryable=True) from None
    # 平台业务码 900 要求停止请求，不能按 HTTP 限流自动重试。
    if code == 500:
        raise DeliveryError("unavailable", retryable=True)
    raise DeliveryError("rejected", retryable=False)


def _post(
    url: str, payload: dict[str, str], *, pushplus: bool = False, target: str | None = None,
) -> None:
    # 单次直连，不跟随重定向。Webhook 地址仅来自服务端配置。
    parsed = urlsplit(url)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    data = json.dumps(payload, ensure_ascii=False).encode()
    # PushPlus 使用秘书通知网络预算，显式映射避免未来增加独立开关时绕过闸门。
    _require_network("private_notice" if pushplus else "webhook")
    with closing(HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=_TIMEOUT)) as client:
        # HTTPSConnection 的实际 DNS、TCP 和 TLS 建连发生在 connect/request 阶段。
        # 先显式完成建连，再在请求前复核授权和模块状态，避免握手期间沿用旧目标。
        client.connect()
        _require_network("private_notice" if pushplus else "webhook")
        if not pushplus and target is not None:
            expected, current_address = _mapped_target("webhook", target.partition(":")[0])
            if expected != target or current_address != url:
                raise DeliveryError("invalid_target", retryable=False)
        _require_network("private_notice" if pushplus else "webhook")
        client.request(
            "POST", path, body=data,
            headers={"Content-Type": "application/json"},
        )
        with client.getresponse() as response:
            status = response.status
            if status == 429:
                raise DeliveryError("rate_limited", retryable=True)
            if status in (408, 425) or 500 <= status < 600:
                raise DeliveryError("unavailable", retryable=True)
            if not 200 <= status < 300:
                raise DeliveryError("rejected", retryable=False)
            if pushplus:
                _pushplus_result(response.read(_MAX_RESPONSE + 1))


def _smtp_config() -> dict[str, str | int]:
    from botcore.network_options import smtp_settings

    try:
        config = smtp_settings()
        host, port = config["host"], config["port"]
        user, password, sender = config["user"], config["password"], config["sender"]
        if not all((host, user, password)) or not 0 < port < 65536 or not sender.isascii():
            raise ValueError
        validate_email(sender)
    except (KeyError, ValueError, ValidationError):
        raise DeliveryError("not_configured", retryable=False) from None
    return config


def _verify_email_target(target: str | None, address: str) -> None:
    if target is None:
        return
    expected, current_address = _mapped_target("email", target.partition(":")[0])
    if expected != target or current_address != address:
        raise DeliveryError("invalid_target", retryable=False)


def _send_email(address: str, title: str, body: str, *, target: str | None = None) -> None:
    config = _smtp_config()
    host, port = config["host"], config["port"]
    user, password, sender = config["user"], config["password"], config["sender"]
    message = EmailMessage()
    message["From"] = sender
    message["To"] = address
    message["Subject"] = title
    message.set_content(body)
    try:
        # 读取设置、建立 TLS 连接和登录都可能耗时，停网后不再启动下一步。
        context = ssl.create_default_context()
        _require_network("email")
        with closing(smtplib.SMTP_SSL(host, port, timeout=_TIMEOUT, context=context)) as smtp:
            _require_network("email")
            if _smtp_config() != config:
                raise DeliveryError("unavailable", retryable=True)
            # 配置复核可能在读取期间观察到网络关闭，登录前再次确认许可状态。
            _require_network("email")
            smtp.login(user, password)
            _require_network("email")
            _verify_email_target(target, address)
            if _smtp_config() != config:
                raise DeliveryError("unavailable", retryable=True)
            # 配置读取期间可能替换绑定目标，发送边界再次确认摘要和地址一致。
            _verify_email_target(target, address)
            # 目标复核可能读取数据库，在实际发送前再次确认许可仍有效。
            _require_network("email")
            smtp.send_message(message, from_addr=sender, to_addrs=[address])
    except smtplib.SMTPRecipientsRefused as exc:
        code = exc.recipients.get(address, (0,))[0]
    except smtplib.SMTPResponseException as exc:
        code = exc.smtp_code
    else:
        return
    if 400 <= code < 500:
        raise DeliveryError("unavailable", retryable=True)
    raise DeliveryError("rejected", retryable=False)


def send_notice(*, channel: str, target: str, title: str, body: str, event_id: str) -> None:
    """使用绑定时的规范化目标。请求获受理即返回，无法确认用户手机是否实际收到。"""
    _require_network(channel)
    if not all(isinstance(field, str) and field for field in (target, title, body, event_id)):
        raise DeliveryError("invalid_target", retryable=False)
    try:
        if channel in _MAPPED_CHANNELS:
            expected, address = _mapped_target(channel, target.partition(":")[0])
            if expected != target:
                raise DeliveryError("invalid_target", retryable=False)
            if channel == "webhook":
                _post(address, {"event_id": event_id, "title": title, "body": body}, target=target)
            else:
                _send_email(address, title, body, target=target)
        elif channel == "bark":
            if bark is None:
                raise DeliveryError("not_configured", retryable=False)
            try:
                bark.send_bark(device_key=target, title=title, body=body, group="Telegram 私聊")
            except bark.BarkError as exc:
                code = "invalid_target" if exc.code == "invalid_key" else exc.code
                raise DeliveryError(code, retryable=exc.retryable) from None
        elif channel == "pushplus" and normalize_target(channel, target) == target:
            _post("https://www.pushplus.plus/send", {
                "token": target, "title": title, "content": body, "template": "txt", "channel": "wechat",
            }, pushplus=True)
        else:
            raise DeliveryError("invalid_target", retryable=False)
    except DatabaseError:
        # 运行设置暂时不可读时保持原投递编号，稍后再核对目标，不能回落到旧地址。
        raise DeliveryError("unavailable", retryable=True) from None
    except ValueError:
        raise DeliveryError("invalid_target", retryable=False) from None
    except (HTTPException, OSError):
        raise DeliveryError("network_error", retryable=True) from None
