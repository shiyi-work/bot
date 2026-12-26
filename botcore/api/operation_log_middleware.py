import logging
import time
from collections.abc import Callable
from uuid import uuid4

from django.db import DatabaseError
from django.http import HttpRequest
from django.http.response import HttpResponseBase

from botcore.runtime_logging import RuntimeWarningLimiter, elapsed_ms, runtime_error_fields
from botcore.services.operation_logs import record_operation_log


logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("botcore.control_audit")

# 只采集受控路由和结果。连接替换可能早于读回失败，5xx 必须按未知结果核对。
_CONTROL_CHANGES = {
    "runtime-connections": "connection_save",
    "operation-log-settings": "log_settings",
    "bot-settings": "bot_settings",
    "module-detail": "module_switch",
    "network-control-detail": "network_switch",
    "network-option-detail": "network_options",
}


def _audit_control(request: HttpRequest, response: HttpResponseBase, action: str) -> None:
    if action == "connection_save" and getattr(request, "_restore_connections", False):
        action = "connection_restore"
    reference = uuid4().hex
    response["X-Control-Audit-Id"] = reference
    status = response.status_code
    outcome = "acknowledged" if 200 <= status < 300 else "rejected" if 400 <= status < 500 else "unknown"
    audit_logger.info(
        "control.change ref=%s action=%s status_code=%d outcome=%s 控制面变更请求已处理。",
        reference, action, status, outcome,
    )

# 按已注册的路由名和方法记录后台操作，避免读取请求内容和原始路径。
_OPERATIONS = {
    ("broadcast-list", "POST"): ("broadcasts", "create"),
    ("broadcast-private-send", "POST"): ("broadcasts", "create"),
    ("broadcast-cancel", "POST"): ("broadcasts", "cancel"),
    ("module-detail", "PATCH"): ("modules", "update"),
    ("lightsail-accounts", "POST"): ("aws-accounts", "create"),
    ("lightsail-account", "PATCH"): ("aws-accounts", "update"),
    ("lightsail-account", "DELETE"): ("aws-accounts", "delete"),
    ("lightsail-instances", "POST"): ("lightsail", "create"),
    ("lightsail-actions", "POST"): ("lightsail", "instance_action"),
    ("telegram-bot-list", "POST"): ("bots", "create"),
    ("telegram-bot-detail", "PUT"): ("bots", "update"),
    ("telegram-bot-detail", "PATCH"): ("bots", "update"),
    ("telegram-bot-detail", "DELETE"): ("bots", "delete"),
    ("telegram-bot-clone", "POST"): ("bots", "clone"),
    ("telegram-bot-button-list", "POST"): ("bot-buttons", "create"),
    ("telegram-bot-button-preset-list", "POST"): ("bot-buttons", "create"),
    ("telegram-bot-button-detail", "PUT"): ("bot-buttons", "update"),
    ("telegram-bot-button-detail", "PATCH"): ("bot-buttons", "update"),
    ("telegram-bot-button-detail", "DELETE"): ("bot-buttons", "delete"),
    ("telegram-login-account-detail", "DELETE"): ("telegram-accounts", "delete"),
    ("telegram-login-account-check", "POST"): ("telegram-accounts", "check"),
    ("telegram-login-account-login-start", "POST"): ("telegram-accounts", "login_start"),
    ("telegram-login-account-login-code", "POST"): ("telegram-accounts", "login_code"),
    ("telegram-login-account-login-password", "POST"): ("telegram-accounts", "login_password"),
    ("tron-address-list", "POST"): ("tron-addresses", "create"),
    ("tron-address-detail", "PUT"): ("tron-addresses", "update"),
    ("tron-address-detail", "PATCH"): ("tron-addresses", "update"),
    ("tron-address-detail", "DELETE"): ("tron-addresses", "delete"),
    ("tron-address-check", "POST"): ("tron-addresses", "check"),
    ("shop-recharge-address", "PUT"): ("settings", "update_settings"),
    ("shop-product-list", "POST"): ("shop-products", "create"),
    ("shop-product-batch-publish", "POST"): ("shop-products", "update"),
    ("subscription-service-list", "POST"): ("shop-products", "create"),
    ("subscription-service-detail", "PATCH"): ("shop-products", "update"),
    ("subscription-case-resolve", "POST"): ("shop-balances", "update"),
    ("subscription-group", "PATCH"): ("settings", "update_settings"),
    ("subscription-group-test", "POST"): ("settings", "check"),
    ("shop-product-detail", "PATCH"): ("shop-products", "update"),
    ("shop-balance-adjustment-list", "POST"): ("shop-balances", "create"),
    ("bot-settings", "PATCH"): ("settings", "update_settings"),
    ("network-option-detail", "PATCH"): ("settings", "update_settings"),
    ("network-control-detail", "PATCH"): ("settings", "update_settings"),
    ("tron-freeze-settings", "PATCH"): ("settings", "update_settings"),
    ("tron-freeze-broadcast-list", "POST"): ("settings", "update_settings"),
    ("tron-freeze-broadcast-detail", "DELETE"): ("settings", "update_settings"),
    ("telegram-user-notification-settings", "PATCH"): ("settings", "update_settings"),
    ("staff-list", "POST"): ("staff", "create"),
    ("staff-detail", "PUT"): ("staff", "update"),
    ("staff-detail", "PATCH"): ("staff", "update"),
    ("staff-detail", "DELETE"): ("staff", "delete"),
    ("telegram-user-bark-device", "PATCH"): ("settings", "update_settings"),
}
_LOGGED_METHODS = frozenset(method for _, method in _OPERATIONS)


class OperationLogMiddleware:
    """在后台操作得到 HTTP 结果后保存脱敏事件。"""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response
        self.warning_limiter = RuntimeWarningLimiter()

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        if request.method not in _LOGGED_METHODS:
            return self.get_response(request)

        started = time.monotonic()
        response = self.get_response(request)
        match = request.resolver_match
        if match and request.method == "PATCH" and match.view_name in _CONTROL_CHANGES:
            _audit_control(request, response, _CONTROL_CHANGES[match.view_name])
        operation = _OPERATIONS.get((match.view_name, request.method)) if match else None
        if operation is None:
            return response

        resource, action = operation
        duration_ms = elapsed_ms(started)
        try:
            recorded = record_operation_log(
                resource=resource, action=action, status_code=response.status_code, duration_ms=duration_ms,
            )
        except DatabaseError as error:
            error_type = runtime_error_fields(error)["error_type"]
            if self.warning_limiter.permits(error_type):
                logger.warning("operation.log_unavailable error_type=%s 操作日志暂不可写入。", error_type)
            return response

        if recorded:
            logger.info(
                "operation.completed resource=%s action=%s status_code=%d duration_ms=%d 后台操作已处理。",
                resource, action, response.status_code, duration_ms,
            )
        return response
