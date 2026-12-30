"""Read-only TRON provider interfaces, credential resolution, and TRONGrid transport."""

from __future__ import annotations

import gzip
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from math import isfinite
from random import randint
from threading import Lock
from time import monotonic, time
from typing import Any, Protocol, TypedDict

from django.db import connection

from botcore.models import BotSettings
from botcore.network import network_enabled, network_enabled_strict
from botcore.tron.addresses import hex_to_address, is_valid_tron_address
from botcore.tron.block_transfers import (
    APPROVE_METHOD_ID,
    TRANSFER_METHOD_ID,
    parse_hex_address,
    parse_transfer_contract,
    parse_trc10_transfer,
    parse_trc20_call,
)
from botcore.tron.contracts import DEFAULT_USDT_CONTRACT
from botcore.tron.normalization import normalize_account_permission_state, normalize_tron_resource_state, snapshot_integer
from botcore.tron.transaction_indexes import normalized_tx_id
from botcore.tron.usdt_freeze import validate_multisig_input

# TIP-474 定义的主网创世块 ID，用于核验自动充值及待打包来源的主网节点。
_MAINNET_GENESIS = "00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc"
ADDRESS_LOOKUP_TIMEOUT = 30
ADDRESS_HISTORY_LIMIT = 20
# 账户流水还混有合约调用和委托操作，读取一整页后再筛选 TRX 转账。
NATIVE_HISTORY_LIMIT = 200
_KEY_REJECTION_SECONDS = 60
_INITIAL_BACKOFF_SECONDS = 30
_MAX_BACKOFF_SECONDS = 300
_MAX_RETRY_SLEEP_SECONDS = 86400
_BLOCK_ID = re.compile(r"[0-9a-fA-F]{64}")
# 扫描后还要把 number + 1 保存到有符号 64 位的游标字段。
_MAX_SCANNABLE_BLOCK = (1 << 63) - 2
_MAX_DECOMPRESSED_BLOCK_BYTES = 16 * 1024 * 1024
_REQUIRED_CONTRACT_FIELDS = {
    "TransferContract": ("owner_address", "to_address", "amount"),
    "TransferAssetContract": ("owner_address", "to_address", "amount", "asset_name"),
    "TriggerSmartContract": ("owner_address", "contract_address"),
    "AccountPermissionUpdateContract": ("owner_address", "owner"),
}


class SampleTransaction(TypedDict):
    """采样时查询到的最近确认交易，仅供参考，不能据此归因资源变化。"""

    tx_id: str
    block_number: int | None
    block_timestamp: str | None


@dataclass(frozen=True)
class TronSnapshot:
    """Point-in-time balances, transaction, resource, and permission data."""

    balance_sun: int
    usdt_balance_sun: int = 0
    latest_transaction_id: str = ""
    resource_state: dict[str, Any] = field(default_factory=dict)
    permission_state: dict[str, Any] = field(default_factory=dict)
    sample_transaction: SampleTransaction | None = None


@dataclass(frozen=True)
class TronAddressDetails:
    """用于实时地址查询的独立读取结果。"""

    account: dict[str, Any]
    resources: dict[str, Any]
    balances: dict[str, Any]
    token_transfers: list[dict[str, Any]]
    native_transactions: list[dict[str, Any]]


class TronProvider(Protocol):
    """Read account snapshots for address monitoring."""

    def get_snapshot(self, address: str) -> TronSnapshot: ...


class TronBlockProvider(Protocol):
    """Read block height and transactions for confirmed block scanning."""

    def get_latest_block_number(self) -> int: ...

    def get_block(self, number: int) -> dict[str, Any]: ...

    def get_transaction_receipt(self, tx_id: str, *, deadline: float) -> dict[str, Any]: ...


class TronSolidBlockProvider(Protocol):
    """读取指定主网固化区块，传入空高度时读取最新固化区块。"""

    def get_solid_block(self, number: int | None, *, deadline: float) -> dict[str, Any]: ...


class TronConfigurationError(Exception):
    """当前运行设置禁止执行此 TRON 操作。"""


class TronMonitoringPaused(TronConfigurationError):
    """可在运行设置中恢复的地址监控暂停状态。"""

    def __init__(self, message: str, interval: int, reason: str = "monitor_paused"):
        self.interval = interval
        self.reason = reason
        super().__init__(message)


class TronRateLimited(urllib.error.HTTPError):
    """携带下一次等待时间，省略上游地址及响应内容。"""

    def __init__(self, retry_after: int, *, status: int = 429) -> None:
        self.retry_after = retry_after
        super().__init__("", status, "TRON API rate limited", None, None)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        seconds = float(value)
        return max(1.0, seconds) if isfinite(seconds) else None
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(1.0, retry_at.timestamp() - time())
    except (ValueError, OverflowError):
        return None


def parse_tron_api_keys(raw: str | None) -> list[str]:
    """按空白、中英文逗号或分号拆分密钥，保留首次出现的顺序。"""
    parts = re.split(r"[\s,;，；]+", str(raw or "").strip())
    return list(dict.fromkeys(part for part in (item.strip() for item in parts) if part))


def resolve_tron_api_key(settings: BotSettings) -> str:
    """优先读取数据库配置，再读指定环境变量，去除首尾空白。两处均为空时返回空字符串。"""
    return settings.tron_api_key.strip() or os.getenv(settings.tron_api_key_env_var, "").strip()


def configure_tron_provider(
    *, require_monitoring: bool = False, previous: TronGridProvider | None = None,
    strict_network: bool = False,
) -> tuple[TronGridProvider, BotSettings]:
    """校验业务模块和 TRON API Key，再构造只读客户端。密钥直接读取已存配置或环境变量。"""
    network_check = network_enabled_strict if strict_network else network_enabled
    if not network_check("tron"):
        raise TronConfigurationError("TRON 模块不可用，请在模块管理中检查 TRON 地址监控。")
    settings = BotSettings.objects.filter(singleton_key=1).first() or BotSettings()
    if require_monitoring and not settings.tron_monitor_enabled:
        raise TronMonitoringPaused("TRON monitoring is disabled in settings.", settings.tron_poll_interval)
    api_key = resolve_tron_api_key(settings)
    keys = parse_tron_api_keys(api_key)
    if not keys:
        message = f"{settings.tron_api_key_env_var} is required."
        if require_monitoring:
            raise TronMonitoringPaused(message, settings.tron_poll_interval, "configuration")
        raise TronConfigurationError(message)
    contract = os.getenv("TRON_USDT_CONTRACT", "").strip() or DEFAULT_USDT_CONTRACT
    if (
        previous is not None and previous.api_url == settings.tron_api_url.rstrip("/")
        and previous.api_keys == keys and previous.usdt_contract == contract
    ):
        # 只变更轮询间隔或暂停后恢复时，继续使用现有密钥轮换和限流截止时间。
        return previous, settings
    return TronGridProvider(settings.tron_api_url, api_key, contract), settings


def _address_lookup_object(payload: Any) -> dict[str, Any]:
    if (
        not isinstance(payload, dict) or payload.get("success", True) is not True
        or "Error" in payload or "error" in payload or payload.get("statusCode", 200) not in (200, "200")
        or str(payload.get("code", 0)) not in ("0", "200", "SUCCESS")
        or ("message" in payload and "success" not in payload)
    ):
        raise ValueError("Invalid TRON address lookup response")
    return payload


def _matches_address(value: object, address: str) -> bool:
    return isinstance(value, str) and (value == address or hex_to_address(value) == address)


def _validate_address_lookup_permissions(account: dict[str, Any], *, strict: bool = False) -> None:
    active_permissions = account.get("active_permission")
    if active_permissions is None:
        active_permissions = []
    if not isinstance(active_permissions, list):
        raise ValueError("Invalid TRON address lookup active permissions")

    permissions = [
        permission for name in ("owner_permission", "witness_permission")
        if (permission := account.get(name)) is not None
    ]
    for permission in [*permissions, *active_permissions]:
        if not isinstance(permission, dict):
            raise ValueError("Invalid TRON address lookup permission")
        keys = permission.get("keys")
        if keys is not None and (not isinstance(keys, list) or any(not isinstance(key, dict) for key in keys)):
            raise ValueError("Invalid TRON address lookup permission keys")
        if strict:
            for name in ("threshold", "id", "parent_id"):
                if name in permission:
                    snapshot_integer(permission[name])
            for key in keys or []:
                if "weight" in key:
                    snapshot_integer(key["weight"])


def _address_lookup_rows(payload: Any, limit: int) -> list[dict[str, Any]]:
    rows = _address_lookup_object(payload).get("data")
    if not isinstance(rows, list):
        raise ValueError("Invalid TRON address lookup records")
    rows = rows[:limit]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid TRON address lookup record")
    return rows


def _sample_transaction(row: dict[str, Any]) -> SampleTransaction | None:
    tx_id = row.get("txID")
    if normalized_tx_id(tx_id) is None:
        return None
    # 两项都是可选信息。单项缺失或格式异常时，保留同一笔交易的其他有效字段。
    try:
        height = snapshot_integer(row.get("blockNumber", 0))
    except ValueError:
        height = 0
    block_time = None
    try:
        milliseconds = snapshot_integer(row.get("block_timestamp", 0))
        if milliseconds:
            block_time = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)
    except (ValueError, OverflowError):
        pass
    return {
        "tx_id": tx_id,
        "block_number": height if 0 < height <= _MAX_SCANNABLE_BLOCK else None,
        "block_timestamp": block_time.isoformat() if block_time else None,
    }


def _block_number(payload: Any) -> int:
    if not isinstance(payload, dict) or payload.get("success") is False or "Error" in payload or "error" in payload:
        raise ValueError("无效的 TRON 区块响应。")
    header = payload.get("block_header")
    raw_data = header.get("raw_data") if isinstance(header, dict) else None
    if not isinstance(raw_data, dict) or not raw_data:
        raise ValueError("无效的 TRON 区块头。")

    id_number = None
    if "blockID" in payload:
        block_id = payload["blockID"]
        if not isinstance(block_id, str) or not _BLOCK_ID.fullmatch(block_id):
            raise ValueError("无效的 TRON 区块 ID。")
        id_number = int(block_id[:16], 16)

    # 创世区块的高度为零，节点可能省略区块头中的默认值。
    number = raw_data.get("number", 0 if id_number == 0 else None)
    if isinstance(number, str) and re.fullmatch(r"[0-9]{1,19}", number):
        number = int(number)
    if type(number) is not int or not 0 <= number <= _MAX_SCANNABLE_BLOCK:
        raise ValueError("无效的 TRON 区块高度。")
    if id_number is not None and number != id_number:
        raise ValueError("TRON 区块头和区块 ID 的高度不一致。")
    return number


def _validate_block_time(block: dict[str, Any]) -> None:
    timestamp = block["block_header"]["raw_data"].get("timestamp")
    if type(timestamp) is not int or not 10**12 <= timestamp <= 253_402_300_799_999:
        raise ValueError("无效的 TRON 区块时间。")


def solid_block_number(block: dict[str, Any]) -> int:
    """补扫依赖固化时间划定窗口，拒绝秒级或越界时间戳。"""
    number = _block_number(block)
    _validate_block_time(block)
    return number


def _has_block_field(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_scan_parameters(kind: str, value: dict[str, Any], *, tip: bool, usdt_contract: str) -> None:
    """复用事件解析规则，避免将交易字段不完整的链头当成零事件区块提交。"""
    if kind == "TransferContract":
        if parse_transfer_contract(kind, value, frozenset()) is None:
            raise ValueError("TRX 转账参数无效。")
        return
    sender = parse_hex_address(value.get("owner_address"))
    if not sender:
        raise ValueError("交易发起地址无效。")
    if kind == "TransferAssetContract" and tip and parse_trc10_transfer(sender, value) is None:
        raise ValueError("链头缺少可解析的 TRC10 转账参数。")
    if kind != "TriggerSmartContract":
        return
    contract = parse_hex_address(value.get("contract_address"))
    if not contract:
        raise ValueError("交易合约地址无效。")
    data = value.get("data")
    if data is None or data == "":
        # 合约可以合法地不带调用数据。先按高度确认，不能因此卡住其他合约的区块。
        if tip:
            raise ValueError("链头缺少合约调用数据。")
        return
    if not isinstance(data, str):
        raise ValueError("合约调用数据类型无效。")
    validate_multisig_input(contract, data)
    if tip and (len(data) < 8 or len(data) % 2 or not re.fullmatch("[a-fA-F0-9]+", data)):
        raise ValueError("链头合约调用数据不完整。")
    method = data[:8].lower()
    if method in (TRANSFER_METHOD_ID, APPROVE_METHOD_ID) and parse_trc20_call(data, method) is None:
        # 其他合约可能同名但参数规则不同，按高度确认后仍交给事件解析器逐项处理。
        if tip or contract in (usdt_contract, DEFAULT_USDT_CONTRACT):
            raise ValueError("合约转账或授权参数不完整。")


def _validate_block_transactions(
    block: dict[str, Any], *, tip: bool = False, usdt_contract: str | None = None,
) -> None:
    """区块交易不能只返回哈希，缺少完整交易会导致补扫跳过有效收款。"""
    transactions = block.get("transactions", [])
    root = block["block_header"]["raw_data"].get("txTrieRoot")
    if not isinstance(transactions, list) or (not transactions and root not in (None, "0" * 64)):
        raise ValueError("无效的 TRON 区块交易列表。")
    seen = set()
    for tx in transactions:
        tx_id = normalized_tx_id(tx.get("txID")) if isinstance(tx, dict) else None
        if tx_id is None or tx_id in seen:
            raise ValueError("无效或重复的 TRON 交易编号。")
        seen.add(tx_id)
        raw = tx.get("raw_data")
        contracts = raw.get("contract") if isinstance(raw, dict) else None
        results = tx.get("ret")
        if (
            not isinstance(contracts, list) or not contracts or not isinstance(results, list) or not results
            or any(not isinstance(row, dict) or not _has_block_field(row.get("contractRet")) for row in results)
        ):
            raise ValueError("TRON 区块缺少交易原文或执行结果。")
        successful = all(row["contractRet"].upper() == "SUCCESS" for row in results)
        for contract in contracts:
            if not isinstance(contract, dict) or not _has_block_field(contract.get("type")):
                raise ValueError("TRON 区块缺少交易合约类型。")
            parameter = contract.get("parameter")
            value = parameter.get("value") if isinstance(parameter, dict) else None
            required = _REQUIRED_CONTRACT_FIELDS.get(contract["type"], ())
            if not isinstance(value, dict) or any(value.get(key) in (None, "") for key in required):
                raise ValueError("TRON 区块缺少交易合约参数。")
            if required and successful and usdt_contract is not None:
                _validate_scan_parameters(contract["type"], value, tip=tip, usdt_contract=usdt_contract)


def _read_response_json(response: Any) -> dict[str, Any]:
    headers = getattr(response, "headers", None) or {}
    if headers.get("Content-Encoding", "").lower() != "gzip":
        return json.load(response)
    # 流式解压并限制输出，损坏、截断或超限时整块重试。
    try:
        with gzip.GzipFile(fileobj=response, mode="rb") as stream:
            data = stream.read(_MAX_DECOMPRESSED_BLOCK_BYTES + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error):
        raise ValueError("无效的 TRON 压缩响应。") from None
    if len(data) > _MAX_DECOMPRESSED_BLOCK_BYTES:
        raise ValueError("TRON 区块响应解压后超过大小限制。")
    return json.loads(data)


def _require_request_network() -> None:
    # 按请求复核已缓存的客户端，包括轮换密钥后的重试。预取线程原本不接触 ORM，
    # 复核新建的连接应在发起 HTTP 前释放，不影响其他任务自己的连接和事务。
    owns_connection = connection.connection is None
    try:
        if not network_enabled_strict("tron"):
            raise OSError("TRON 地址监控模块已关闭。")
    finally:
        if owns_connection and connection.connection is not None:
            connection.close()


class TronGridProvider:
    """访问 TRON 公开账户和交易接口的只读数据提供方。"""

    includes_resources = True

    def __init__(self, api_url: str, api_key: str, usdt_contract: str = DEFAULT_USDT_CONTRACT):
        self.api_url = api_url.rstrip("/")
        self.api_keys = parse_tron_api_keys(api_key)
        self.usdt_contract = usdt_contract.strip() or DEFAULT_USDT_CONTRACT
        self._request_lock = Lock()
        self._mainnet_lock = Lock()
        self._verified_mainnet_url = ""
        self._key_index = 0
        self._rejected_until: dict[str, float] = {}
        self._rate_limited_until = 0.0
        self._rate_limit_status = 429
        self._rate_limit_generation = 0
        self._backoff_ceiling = _INITIAL_BACKOFF_SECONDS

    def _rate_limit_error(self, now: float) -> TronRateLimited:
        # 调用方持锁。单次等待设上限，服务端冷却截止时间仍完整保留。
        # 用截止时间判断是否还差不足一秒，避免浮点相减后把整秒误进位。
        seconds = int(self._rate_limited_until - now)
        if now + seconds < self._rate_limited_until:
            seconds += 1
        return TronRateLimited(max(1, min(seconds, _MAX_RETRY_SLEEP_SECONDS)), status=self._rate_limit_status)

    def active_rate_limit(self) -> TronRateLimited | None:
        """返回客户端当前的退避剩余时间。"""
        with self._request_lock:
            now = monotonic()
            return self._rate_limit_error(now) if self._rate_limited_until > now else None

    def _defer_requests(
        self, status: int, seconds: float | None, next_key_index: int,
    ) -> TronRateLimited:
        with self._request_lock:
            now = monotonic()
            if self._rate_limited_until <= now:
                self._rate_limit_generation += 1
                self._key_index = next_key_index
                if seconds is None:
                    ceiling = self._backoff_ceiling
                    seconds = randint(ceiling // 2, ceiling)
                    self._backoff_ceiling = min(ceiling * 2, _MAX_BACKOFF_SECONDS)
            # 冷却期间只接受更晚的 Retry-After 截止时间。
            if seconds is not None and now + seconds > self._rate_limited_until:
                self._rate_limited_until = now + seconds
                self._rate_limit_status = status
            return self._rate_limit_error(now)

    def _get(
        self, path: str, params: dict[str, str] | None = None, *, deadline: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.api_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        return self._request_json(url, deadline=deadline)

    def _request_json(
        self, url: str, *, data: bytes | None = None, deadline: float | None = None,
    ) -> dict[str, Any]:
        keys = self.api_keys or [""]
        attempted_keys = set()
        while len(attempted_keys) < len(keys):
            with self._request_lock:
                now = monotonic()
                timeout = min(20, deadline - now) if deadline is not None else 20
                if timeout <= 0:
                    raise TimeoutError("TRON address lookup timed out")
                if self._rate_limited_until > now:
                    raise self._rate_limit_error(now)
                for offset in range(len(keys)):
                    index = (self._key_index + offset) % len(keys)
                    key = keys[index]
                    if key not in attempted_keys and self._rejected_until.get(key, 0) <= now:
                        break
                else:
                    break
                attempted_keys.add(key)
                next_key_index = (index + 1) % len(keys)
                self._key_index = next_key_index
                generation = self._rate_limit_generation
            headers = {"Content-Type": "application/json"} if data is not None else {}
            if url.endswith(("/wallet/getnowblock", "/wallet/getblockbynum")):
                headers["Accept-Encoding"] = "gzip"
            request = urllib.request.Request(url, data=data, headers=headers)
            if key:
                # 密钥只随初始请求发送，避免标准库复制到重定向请求。
                request.add_unredirected_header("TRON-PRO-API-KEY", key)
            _require_request_network()
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    result = _read_response_json(response)
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    with self._request_lock:
                        self._rejected_until[key] = monotonic() + _KEY_REJECTION_SECONDS
                    exc.close()
                    continue
                if exc.code in (403, 429):
                    delay = _retry_after_seconds(exc.headers.get("Retry-After") if exc.headers is not None else None)
                    if exc.code == 429 or delay is not None:
                        # 限流可能由账号共享，在退避结束前停用当前客户端的全部密钥。
                        exc.close()
                        raise self._defer_requests(exc.code, delay, next_key_index) from None
                raise
            if isinstance(result, dict) and result.get("success") is False and result.get("statusCode") == 429:
                response_headers = getattr(response, "headers", None) or {}
                delay = _retry_after_seconds(response_headers.get("Retry-After"))
                raise self._defer_requests(429, delay, next_key_index)
            with self._request_lock:
                # 更早发出的成功响应不能清除并发请求刚触发的退避。
                if generation == self._rate_limit_generation:
                    self._backoff_ceiling = _INITIAL_BACKOFF_SECONDS
            return result
        raise urllib.error.HTTPError("", 401, "TRON API credentials rejected", None, None)

    def _account_balances(self, account_data: dict[str, Any], *, contract: str | None = None) -> dict[str, int]:
        """只返回节点明确提供的余额，缺省值由具体调用方决定。"""
        balances = {}
        contract = contract or self.usdt_contract
        if "balance" in account_data:
            balances["TRX"] = snapshot_integer(account_data["balance"])
        tokens = account_data.get("trc20", [])
        if not isinstance(tokens, list):
            raise ValueError("无效的 TRON 代币余额列表。")
        for token in tokens:
            if not isinstance(token, dict) or not token:
                raise ValueError("无效的 TRON 代币余额记录。")
            if contract in token:
                if "USDT" in balances:
                    raise ValueError("重复的 TRON 代币余额记录。")
                balances["USDT"] = snapshot_integer(token[contract])
        return balances

    def get_freeze_balances(self, address: str, *, deadline: float) -> dict[str, int]:
        """冻结目标通常不是交易发起人。按地址独立查询当前余额，不推定未知值为零。"""
        if not is_valid_tron_address(address):
            return {}
        rows = _address_lookup_rows(self._get(f"/v1/accounts/{address}", deadline=deadline), 2)
        if len(rows) != 1 or not _matches_address(rows[0].get("address"), address):
            return {}
        return self._account_balances(_address_lookup_object(rows[0]), contract=DEFAULT_USDT_CONTRACT)

    def get_snapshot(self, address: str) -> TronSnapshot:
        account_rows = _address_lookup_rows(self._get(f"/v1/accounts/{address}"), 1)
        account_data = _address_lookup_object(account_rows[0]) if account_rows else {}
        _validate_address_lookup_permissions(account_data, strict=True)
        balances = self._account_balances(account_data)
        transactions = self._get(
            f"/v1/accounts/{address}/transactions",
            {"limit": "1", "order_by": "block_timestamp,desc", "only_confirmed": "true"},
        )
        rows = _address_lookup_rows(transactions, 1)
        transaction_id = rows[0].get("txID") if rows else ""
        if rows and (not isinstance(transaction_id, str) or not transaction_id.strip() or len(transaction_id) > 128):
            raise ValueError("无效的 TRON 最近交易编号。")
        resources = _address_lookup_object(
            self._post("/wallet/getaccountresource", {"address": address, "visible": True})
        )
        return TronSnapshot(
            balance_sun=balances.get("TRX", 0),
            usdt_balance_sun=balances.get("USDT", 0),
            latest_transaction_id=transaction_id,
            sample_transaction=_sample_transaction(rows[0]) if rows else None,
            resource_state=normalize_tron_resource_state(resources, strict=True),
            permission_state=normalize_account_permission_state(account_data),
        )

    def get_transaction_receipt(self, tx_id: str, *, deadline: float) -> dict[str, Any]:
        """读取交易回执，具体归属和执行结果由调用方校验。"""
        if normalized_tx_id(tx_id) is None:
            raise ValueError("无效的 TRON 交易编号。")
        return _address_lookup_object(
            self._post("/wallet/gettransactioninfobyid", {"value": tx_id}, deadline=deadline)
        )

    def _solid_post(self, method: str, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        """只对当前客户端成功校验过的自定义节点复用结果，失败留给下次重试。"""
        if not self.api_url.startswith("https://"):
            raise ValueError("自动充值需要可信的 HTTPS 主网节点。")
        result = _address_lookup_object(self._post(f"/walletsolidity/{method}", payload, deadline=deadline))
        if not result or self.api_url in ("https://api.trongrid.io", self._verified_mainnet_url):
            return result
        if not self._mainnet_lock.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError("等待 TRON 主网校验超时。")
        try:
            if self._verified_mainnet_url != self.api_url:
                genesis = result if method == "getblockbynum" and payload.get("num") == 0 else _address_lookup_object(
                    self._post("/walletsolidity/getblockbynum", {"num": 0}, deadline=deadline)
                )
                if str(genesis.get("blockID", "")).lower() != _MAINNET_GENESIS:
                    raise ValueError("无法确认当前 TRON 节点为主网。")
                self._verified_mainnet_url = self.api_url
        finally:
            self._mainnet_lock.release()
        return result

    def get_solid_block(self, number: int | None, *, deadline: float) -> dict[str, Any]:
        """读取带交易原文的主网已固化区块，不回退到未固化区块。"""
        if number is None:
            block = self._solid_post("getnowblock", {}, deadline)
        else:
            if type(number) is not int or not 0 <= number <= _MAX_SCANNABLE_BLOCK:
                raise ValueError("无效的 TRON 固化区块高度。")
            block = self._solid_post("getblockbynum", {"num": number}, deadline)
        height = solid_block_number(block)
        if number is not None and height != number:
            raise ValueError("TRON 节点返回的固化区块高度与请求不一致。")
        _validate_block_transactions(block)
        return block

    def get_confirmed_transaction_receipt(self, tx_id: str, *, deadline: float) -> dict[str, Any]:
        """读取主网已固化的交易回执。未固化时不回退到普通节点。"""
        if normalized_tx_id(tx_id) is None:
            raise ValueError("无效的 TRON 交易编号。")
        return self._solid_post("gettransactioninfobyid", {"value": tx_id}, deadline)

    def get_confirmed_transaction(self, tx_id: str, *, deadline: float) -> dict[str, Any]:
        """读取固化交易原文，供核对同一笔回执的实际调用。"""
        if normalized_tx_id(tx_id) is None:
            raise ValueError("无效的 TRON 交易编号。")
        return self._solid_post("gettransactionbyid", {"value": tx_id}, deadline)

    def get_transaction_balances(
        self, address: str, tx_id: str, block_number: int, *, deadline: float,
    ) -> dict[str, int]:
        """只读交易后的两币余额，避免单项转账额外查询账户资源。"""
        return self.get_transaction_availability(
            address, tx_id, block_number, deadline=deadline, include_resources=False,
        )

    def get_transaction_availability(
        self, address: str, tx_id: str, block_number: int, *, deadline: float, include_resources: bool = True,
    ) -> dict[str, int]:
        """仅在读取前后最新交易均为目标交易时返回本次直接查询的可用值。"""
        expected = normalized_tx_id(tx_id)
        if (
            expected is None or not isinstance(address, str) or not is_valid_tron_address(address)
            or type(block_number) is not int or not 0 < block_number <= _MAX_SCANNABLE_BLOCK
        ):
            return {}
        path = f"/v1/accounts/{address}"

        def is_latest() -> bool:
            # 零确认扫块时，尚未固化的新交易也会使旧交易的余额失去依据。
            params = {"limit": "1", "order_by": "block_timestamp,desc"}
            rows = _address_lookup_rows(self._get(f"{path}/transactions", params, deadline=deadline), 2)
            if len(rows) != 1:
                return False
            row = _address_lookup_object(rows[0])
            height = row.get("blockNumber")
            return type(height) is int and height == block_number and normalized_tx_id(row.get("txID")) == expected

        try:
            if not is_latest():
                return {}
            accounts = _address_lookup_rows(self._get(path, deadline=deadline), 2)
            if len(accounts) != 1:
                return {}
            account = _address_lookup_object(accounts[0])
            if not _matches_address(account.get("address"), address):
                return {}
            values = self._account_balances(account)
            if not include_resources:
                return values if is_latest() else {}
            resources = _address_lookup_object(
                self._post("/wallet/getaccountresource", {"address": address, "visible": True}, deadline=deadline)
            )
            if "address" in resources and not _matches_address(resources["address"], address):
                return {}
            state = normalize_tron_resource_state(resources, strict=True)
            if "EnergyLimit" in resources:
                values["energy_available"] = state["energy_available"]
            if "NetLimit" in resources or "freeNetLimit" in resources:
                values["bandwidth_available"] = state["bandwidth_available"]
            return values if is_latest() else {}
        except ValueError:
            # 畸形响应无法证明交易后的余额，不使用定时快照或缺省零值代替。
            return {}

    def get_address_details(self, address: str) -> TronAddressDetails | None:
        """在同一超时窗口内只读查询账户与近期确认交易。"""
        deadline = monotonic() + ADDRESS_LOOKUP_TIMEOUT
        account_request = {"address": address, "visible": True}
        account = _address_lookup_object(self._post("/wallet/getaccount", account_request, deadline=deadline))
        if not account:
            return None
        if not _matches_address(account.get("address"), address):
            raise ValueError("TRON 查询账户与请求地址不符。")
        _validate_address_lookup_permissions(account, strict=True)

        resources = _address_lookup_object(self._post("/wallet/getaccountresource", account_request, deadline=deadline))
        account_path = f"/v1/accounts/{address}"
        balance_rows = _address_lookup_rows(self._get(account_path, deadline=deadline), 2)
        if len(balance_rows) > 1:
            raise ValueError("TRON 查询返回多条账户记录。")
        balances = _address_lookup_object(balance_rows[0]) if balance_rows else {}
        for row in (resources, balances):
            if "address" in row and not _matches_address(row["address"], address):
                raise ValueError("TRON 查询数据与请求地址不符。")
        history_params = {
            "limit": str(ADDRESS_HISTORY_LIMIT), "only_confirmed": "true", "order_by": "block_timestamp,desc",
        }
        token_transfers = _address_lookup_rows(self._get(
            f"{account_path}/transactions/trc20",
            {**history_params, "contract_address": self.usdt_contract},
            deadline=deadline,
        ), ADDRESS_HISTORY_LIMIT)
        native_transactions = _address_lookup_rows(self._get(
            f"{account_path}/transactions", {**history_params, "limit": str(NATIVE_HISTORY_LIMIT)}, deadline=deadline,
        ), NATIVE_HISTORY_LIMIT)
        return TronAddressDetails(account, resources, balances, token_transfers, native_transactions)

    def iter_prior_transactions(
        self, address: str, before_ms: int, *, deadline: float,
    ) -> Iterator[dict[str, Any]]:
        """按区块时间倒序读取指定时刻之前的发起交易，最多三页，共用一次查询时限。"""
        if type(before_ms) is not int or before_ms <= 0:
            raise ValueError("无效的 TRON 历史交易查询时间。")
        # 零确认扫块时，较早区块中的交易可能尚未固化，交由调用方核对区块与执行结果。
        limit = 100
        latest = before_ms - 1
        last_height = None
        params = {
            "limit": str(limit), "only_from": "true", "order_by": "block_timestamp,desc",
            "max_timestamp": str(latest),
        }
        seen: set[str] = set()
        for _ in range(3):
            payload = self._get(f"/v1/accounts/{address}/transactions", params, deadline=deadline)
            rows = _address_lookup_rows(payload, limit + 1)
            if not rows:
                return
            if len(rows) > limit:
                raise ValueError("TRON 历史交易页超出请求上限。")
            # 先校验整页，避免遇到第一个匹配项便返回时漏掉同页更晚的记录。
            for row in rows:
                timestamp = snapshot_integer(row.get("block_timestamp"))
                if not 0 < timestamp <= latest:
                    raise ValueError("无效的 TRON 历史交易时间或顺序。")
                height = row.get("blockNumber")
                if type(height) is not int or not 0 < height <= _MAX_SCANNABLE_BLOCK:
                    raise ValueError("无效的 TRON 历史交易区块高度。")
                if last_height is not None and (
                    (timestamp == latest and height != last_height)
                    or (timestamp < latest and height >= last_height)
                ):
                    raise ValueError("TRON 历史交易区块高度与时间顺序不符。")
                latest = timestamp
                last_height = height
            meta = payload.get("meta", {})
            if not isinstance(meta, dict):
                raise ValueError("无效的 TRON 历史交易分页信息。")
            cursor = meta.get("fingerprint")
            if cursor is not None and (not isinstance(cursor, str) or not cursor.strip() or cursor in seen):
                raise ValueError("无效或重复的 TRON 历史交易游标。")
            yield from rows
            if cursor is None:
                return
            seen.add(cursor)
            params = {**params, "fingerprint": cursor}
        # 第三页可能在同一区块中途截断，不能让调用方把最后一组当作完整历史。
        raise ValueError("TRON 历史交易达到分页上限，末尾区块可能不完整。")

    def get_latest_block_number(self) -> int:
        return self.get_scan_tip()[0]

    def get_scan_tip(self) -> tuple[int, dict[str, Any] | None]:
        """只在本轮复用带完整交易的链头。兼容仅返回区块头或交易哈希的节点。"""
        block = self._post("/wallet/getnowblock", {})
        number = _block_number(block)
        if not block.get("transactions"):
            return number, None
        try:
            _validate_block_time(block)
            _validate_block_transactions(block, tip=True, usdt_contract=self.usdt_contract)
        except ValueError:
            return number, None
        return number, block

    def get_block(self, number: int) -> dict[str, Any]:
        block = self._post("/wallet/getblockbynum", {"num": number})
        if _block_number(block) != number:
            raise ValueError("TRON 节点返回的区块高度与请求不一致。")
        if block.get("transactions"):
            _validate_block_time(block)
        _validate_block_transactions(block, usdt_contract=self.usdt_contract)
        return block

    def _post(self, path: str, payload: dict[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
        return self._request_json(f"{self.api_url}{path}", data=json.dumps(payload).encode(), deadline=deadline)
