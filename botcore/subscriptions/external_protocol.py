"""订阅接入方 v1 契约。传输由后端显式提供，业务数据不能指定网络目标。"""

import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from django.utils import timezone


PATH = "/v1/subscriptions/operations"
TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 8192


class ProviderTransport(Protocol):
    def __call__(
        self, path: str, *, headers: dict[str, str], body: bytes, timeout: int,
    ) -> tuple[int, bytes, str]:
        """向固定的受信 HTTPS 服务 POST，返回状态码、原始响应字节和响应认证码。"""


@dataclass(frozen=True)
class Operation:
    operation_id: UUID
    action: str
    service: str
    account_id: int
    generation: int
    duration_seconds: int
    previous_expiry: datetime | None
    created_at: datetime
    deadline: datetime


@dataclass(frozen=True)
class Receipt:
    state: str
    effective_at: datetime | None = None


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError
    result = datetime.fromisoformat(value)
    if _utc(result) != value:
        raise ValueError
    return result


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _validate(operation: Operation, payload: dict, now: datetime) -> Receipt:
    observed_at = _parse_utc(payload["observed_at"])
    if abs(now - observed_at) > timedelta(seconds=30):
        return Receipt("stale")
    state = payload.get("state")
    if state in ("accepted", "missing"):
        return Receipt(state)
    if operation.action == "stop":
        # 即使回执足够新，到期前的观察也不能证明到期后已失权。
        expiry = operation.previous_expiry
        if (
            state == "stopped" and payload.get("has_access") is False
            and expiry is not None
            and operation.deadline >= observed_at >= expiry
            and expiry <= now <= operation.deadline
        ):
            return Receipt("stopped")
        return Receipt("unverified")
    if state == "rejected" and payload.get("never_effective") is True:
        # 冻结操作创建前的观察不能证明本次操作从未生效。
        # 本地在截止时刻之后才收到的拒绝同样不能自动解冻，必须转人工核实。
        if observed_at < operation.created_at or now > operation.deadline:
            return Receipt("unverified")
        return Receipt("rejected")
    if state == "active" and payload.get("has_access") is True:
        effective = _parse_utc(payload["effective_at"])
        expiry = _parse_utc(payload["expires_at"])
        start = max(effective, operation.previous_expiry or effective)
        if (
            operation.created_at <= effective <= min(observed_at, now)
            and max(observed_at, now) < expiry
            and expiry == start + timedelta(seconds=operation.duration_seconds)
        ):
            return Receipt("active", effective)
        return Receipt("invalid_term")
    return Receipt("unverified")


@dataclass(frozen=True)
class SubscriptionProvider:
    transport: ProviderTransport = field(repr=False)
    secret: bytes = field(repr=False)

    def __post_init__(self):
        if not callable(self.transport) or not isinstance(self.secret, bytes) or len(self.secret) < 32:
            raise ValueError("订阅接入方配置无效。")

    def request(self, operation: Operation, *, query: bool) -> Receipt:
        issued = timezone.now()
        if issued >= operation.deadline:
            return Receipt("expired")
        stamp = {
            "version": "1",
            "operation_id": str(operation.operation_id),
            "action": "query" if query else str(operation.action),
            "operation": str(operation.action),
            "service": operation.service,
            "account_id": str(operation.account_id),
            "generation": str(operation.generation),
            "nonce": uuid4().hex,
        }
        data = {
            **stamp,
            "duration_seconds": operation.duration_seconds,
            "previous_expiry": _utc(operation.previous_expiry) if operation.previous_expiry else None,
            "created_at": _utc(operation.created_at),
            "deadline": _utc(operation.deadline),
            "issued_at": _utc(issued),
        }
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
        headers = {
            "Content-Type": "application/json",
            "X-Subscription-MAC": hmac.digest(self.secret, b"request\n" + body, "sha256").hex(),
        }
        try:
            status, raw, mac = self.transport(PATH, headers=headers, body=body, timeout=TIMEOUT_SECONDS)
        except Exception:
            # 第三方异常可能含凭据、原始地址或正文。调用结果不明，只允许按原号回查。
            return Receipt("transport_error")
        if status != 200:
            return Receipt("http_error")
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE_BYTES:
            return Receipt("invalid_response")
        if (
            not isinstance(mac, str) or not re.fullmatch(r"[a-f0-9]{64}", mac)
            or not hmac.compare_digest(mac, hmac.digest(self.secret, b"response\n" + raw, "sha256").hex())
        ):
            return Receipt("invalid_mac")
        try:
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(payload, dict) or any(payload.get(k) != v for k, v in stamp.items()):
                return Receipt("mismatch")
            return _validate(operation, payload, timezone.now())
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
            return Receipt("invalid_response")
