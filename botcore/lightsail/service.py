"""管理密钥、复核目标，在调用收费或不可逆操作前持久化请求编号。"""

import json
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from botcore.crypto import decrypt_text, encrypt_text
from botcore.lightsail.client import LightsailClient, LightsailError
from botcore.models import LightsailAccount, LightsailOperation
from botcore.modules import module_enabled
from botcore.network import lock_network, network_enabled
from botcore.network_health import pulse, request_generation


_STALE = "账号已变更或停用，请刷新后重试。"
_NETWORK = "aws_lightsail"
_ALLOWED_STATES = {
    "start": {"stopped"}, "stop": {"running"}, "reboot": {"running"}, "delete": {"running", "stopped"},
}


@sensitive_variables()
def save_account(data: dict, account_id: int | None = None) -> LightsailAccount:
    fields = data.copy()
    if "access_key_id" in fields:
        access = fields.pop("access_key_id")
        fields.update(
            access_key_ciphertext=encrypt_text(access),
            secret_key_ciphertext=encrypt_text(fields.pop("secret_access_key")),
            access_key_hint="••••" + access[-4:],
        )
    try:
        with transaction.atomic():
            if account_id is None:
                return LightsailAccount.objects.create(**fields)
            version = fields.pop("version")
            if not LightsailAccount.objects.filter(pk=account_id, version=version).update(
                **fields, version=version + 1, updated_at=timezone.now(),
            ):
                raise LightsailError(_STALE, 409)
            return LightsailAccount.objects.get(pk=account_id)
    except IntegrityError:
        raise LightsailError("账号名称已被使用，请换一个名称。", 409) from None


def remove_account(account_id: int, version: int) -> None:
    deleted, _ = LightsailAccount.objects.filter(pk=account_id, version=version).delete()
    if not deleted:
        raise LightsailError(_STALE, 409)


def check_module():
    if not module_enabled("lightsail"):
        raise LightsailError("AWS 光帆模块已关闭。", 403)


def network_allowed() -> bool:
    return network_enabled(_NETWORK)


def _require_cloud(expected: str | None = None, *, lock: bool = False) -> str:
    check_module()
    revision = request_generation(_NETWORK) if not lock or lock_network(_NETWORK) else None
    if revision is None:
        raise LightsailError("无法确认 AWS 光帆模块当前状态，请刷新并核对。", 503)
    if expected is not None and revision != expected:
        raise LightsailError("AWS 光帆模块已变更，请刷新后重新确认。", 409)
    return revision


def _cloud_call(revision: str, operation, *args):
    """只记录实际云端请求结果。读取本地账号、预检拦截和重放回执都不代表 AWS 可用。"""
    try:
        result = operation(*args)
    except LightsailError as error:
        if error.status not in (403, 503):
            pulse(_NETWORK, state="error", reason="request_failed", generation=revision)
        raise
    pulse(_NETWORK, state="running", generation=revision)
    return result


@sensitive_variables()
def _client_for(account_id: int, version: int, region: str) -> tuple[LightsailClient, str]:
    revision = _require_cloud()
    account = LightsailAccount.objects.filter(pk=account_id, enabled=True, version=version).first()
    if not account:
        raise LightsailError(_STALE, 409)
    access = decrypt_text(account.access_key_ciphertext)
    secret = decrypt_text(account.secret_key_ciphertext)
    if not access or not secret:
        raise LightsailError("无法读取账号密钥，请检查加密配置或重新填写。", 409)
    return LightsailClient(access, secret, region, before_read=lambda: _require_cloud(revision)), revision


def catalog(account_id: int, version: int, region: str) -> dict:
    client, revision = _client_for(account_id, version, region)
    return _cloud_call(revision, client.catalog)


def instances(account_id: int, version: int, region: str) -> list[dict]:
    client, revision = _client_for(account_id, version, region)
    return _cloud_call(revision, client.instances)


def _check_catalog(catalog: dict, data: dict) -> None:
    image = next((row for row in catalog["blueprints"] if row["id"] == data["blueprint_id"]), None)
    plan = next((row for row in catalog["bundles"] if row["id"] == data["bundle_id"]), None)
    if (
        data["zone"] not in catalog["zones"] or not image or not plan
        or image["platform"] not in plan["platforms"] or image["min_power"] > plan["power"]
        or Decimal(str(plan["price"])) != data["price"]
    ):
        raise LightsailError("可用区、镜像、套餐或价格已变化，请刷新后重新确认。", 409)


def _digest(*values) -> str:
    return sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def _receipt(request_id, fingerprint):
    row = LightsailOperation.objects.filter(pk=request_id).first()
    if not row:
        return None
    if row.fingerprint != fingerprint:
        raise LightsailError("请求编号已用于其他操作，请重新确认。", 409)
    if not row.operation_id:
        raise LightsailError("该请求正在处理或结果未知，请刷新实例状态，勿重复提交。", 409)
    return {"operation_id": row.operation_id, "status": row.status}


def _reserve(account_id, data, fingerprint, checked_at, operator_id, revision):
    # 从写语句开始，兼顾 SQLite 与 MySQL。预检期间被停用或换过凭据则不再提交。
    target = _digest(account_id, data["region"], data["name"])
    try:
        with transaction.atomic():
            # 预检期间出现的其他操作即使已过冷却期，也会使这份实例状态失效。
            LightsailOperation.objects.filter(
                active_target=target, reserved_until__lte=checked_at,
            ).update(active_target=None)
            if not get_user_model().objects.select_for_update().filter(
                pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
            ).exists():
                raise LightsailError("当前账号无权操作 AWS 光帆。", 403)
            if not LightsailAccount.objects.select_for_update().filter(
                pk=account_id, version=data["version"], enabled=True,
            ).exists():
                raise LightsailError(_STALE, 409)
            # 和光帆模块变更串行化。占位提交后即视为在途，停用模块不会取消这笔操作。
            _require_cloud(revision, lock=True)
            LightsailOperation.objects.create(
                request_id=data["request_id"], fingerprint=fingerprint, active_target=target,
                reserved_until=timezone.now() + timedelta(minutes=2),
            )
    except IntegrityError:
        raise LightsailError("该实例刚提交过操作或结果未知，请稍后刷新再检查。", 409) from None


def submit(account_id: int, data: dict, *, operator_id: int) -> dict:
    request_id = data["request_id"]
    fingerprint = _digest(account_id, data)
    receipt = _receipt(request_id, fingerprint)
    if receipt:
        return receipt

    client, revision = _client_for(account_id, data["version"], data["region"])
    name = data["name"]
    action = data.get("action")
    checked_at = timezone.now()
    if action:
        instance = _cloud_call(revision, client.instance, name)
        if instance["identity"] != data["identity"] or instance["state"] not in _ALLOWED_STATES[action]:
            raise LightsailError("实例已更换或状态不允许此操作，请刷新后核对。", 409)
    else:
        _check_catalog(_cloud_call(revision, client.catalog), data)

    _reserve(account_id, data, fingerprint, checked_at, operator_id, revision)
    # 不在数据库事务内等待 AWS。崩溃或超时后保留占位，同一编号永不自动重发。
    if action:
        result = _cloud_call(revision, client.act, action, name)
    else:
        result = _cloud_call(revision, client.create, name, data["zone"], data["blueprint_id"], data["bundle_id"])
    LightsailOperation.objects.filter(pk=request_id).update(
        operation_id=result["operation_id"], status=result["status"],
        reserved_until=timezone.now() + timedelta(seconds=10),
    )
    return result
