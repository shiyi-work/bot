"""校验本机调试请求与 Django 操作员会话。"""

from ipaddress import ip_address
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.core.exceptions import DisallowedHost
from django.http import HttpRequest


READ_ONLY_GROUP = "Bot 只读"
OPERATOR_GROUP = "Bot 运营"
COMMERCE_REVIEWER_GROUP = "Bot 商城审核"
SUBSCRIPTION_RESOLVER_GROUP = "Bot 订阅资金处理"
SUBSCRIPTION_RESOLVE = "commerce.subscriptions.resolve"
BACKOFFICE_ROLE_PERMISSIONS = {
    READ_ONLY_GROUP: "telegram_tron_bot_read_only_role",
    OPERATOR_GROUP: "telegram_tron_bot_operator_role",
    COMMERCE_REVIEWER_GROUP: "telegram_tron_bot_commerce_reviewer_role",
}
# 资金权限独立于员工表单的普通角色，旧客户端提交全部普通角色也不能授予它。
BACKOFFICE_GROUP_PERMISSIONS = {
    **BACKOFFICE_ROLE_PERMISSIONS,
    SUBSCRIPTION_RESOLVER_GROUP: "telegram_tron_bot_subscription_resolver",
}

_READ_ONLY_CAPABILITIES = frozenset({"dashboard.read", "tron.read", "logs.read"})
_OPERATOR_CAPABILITIES = _READ_ONLY_CAPABILITIES | {
    "bots.read", "bots.operate", "buttons.read", "buttons.manage", "directory.read", "tron.operate",
}
_RECHARGE_CAPABILITIES = frozenset({"commerce.recharges", "commerce.recharges.handle", "commerce.review"})
_GROUP_CAPABILITIES = {
    READ_ONLY_GROUP: _READ_ONLY_CAPABILITIES,
    OPERATOR_GROUP: _OPERATOR_CAPABILITIES,
    COMMERCE_REVIEWER_GROUP: _RECHARGE_CAPABILITIES | {"dashboard.read"},
    SUBSCRIPTION_RESOLVER_GROUP: frozenset({SUBSCRIPTION_RESOLVE}),
}
_ADMIN_CAPABILITIES = _OPERATOR_CAPABILITIES | {
    "bots.manage", "accounts.manage", "tron.manage", "logs.manage", "settings.manage",
    "support.manage", "deployment.manage",
}
# 本机调试允许查单、标记进度与管理商品，交付、审核和收款配置仍要求具名员工身份。
_ORDER_CAPABILITIES = frozenset({
    "commerce.recharges", "commerce.recharges.handle", "commerce.orders.read", "commerce.orders.handle",
    "commerce.products.manage", "commerce.subscriptions.read",
})
_LOCAL_CAPABILITIES = _ADMIN_CAPABILITIES | _ORDER_CAPABILITIES | {"modules.manage", "staff.manage"}
_STAFF_ADMIN_CAPABILITIES = _ADMIN_CAPABILITIES | _ORDER_CAPABILITIES | {
    "commerce.review", "commerce.orders", "modules.manage", "lightsail.manage", "broadcasts.manage", "staff.manage",
}

_PROXY_HEADER_PREFIXES = ("HTTP_X_FORWARDED_", "HTTP_X_ORIGINAL_FORWARDED_", "HTTP_CF_")
_PROXY_HEADERS = {
    "HTTP_FORWARDED", "HTTP_VIA", "HTTP_X_REAL_IP", "HTTP_X_CLIENT_IP", "HTTP_TRUE_CLIENT_IP",
    "HTTP_FASTLY_CLIENT_IP", "HTTP_X_CLUSTER_CLIENT_IP",
}


def _is_direct_loopback_request(request: HttpRequest, *, allow_test_client: bool = False) -> bool:
    if any(name in _PROXY_HEADERS or name.startswith(_PROXY_HEADER_PREFIXES) for name in request.META):
        return False
    try:
        peer = ip_address(request.META.get("REMOTE_ADDR", ""))
        host = urlsplit(f"//{request.get_host()}").hostname
        if allow_test_client and host == "testserver":
            # Django 测试框架将 testserver 加入允许列表，默认请求由 SERVER_NAME 提供主机名。
            return (
                peer.is_loopback and "testserver" in settings.ALLOWED_HOSTS
                and "HTTP_HOST" not in request.META and request.META.get("SERVER_NAME") == "testserver"
            )
        return peer.is_loopback and (host in {"localhost", "localhost."} or ip_address(host).is_loopback)
    except (DisallowedHost, ValueError):
        return False


def _can_use_local_identity(request: HttpRequest) -> bool:
    """过期或已注销的会话可能只剩 Cookie，两种本机身份都不能被这样的请求借用。"""
    return (
        not settings.BOT_BACKOFFICE_REQUIRE_AUTH and not getattr(request, "_bot_local_identity_blocked", False)
        and settings.SESSION_COOKIE_NAME not in request.COOKIES
        and SESSION_KEY not in request.session and not request.user.is_authenticated
    )


def is_local_launcher_request(request: HttpRequest) -> bool:
    return (
        settings.DEBUG and settings.BOT_LOCAL_SUPPORT_SETTINGS
        and _can_use_local_identity(request) and _is_direct_loopback_request(request)
    )


def is_local_backoffice_request(request: HttpRequest) -> bool:
    """正式环境和持有账号会话的请求始终依照账号授权。"""
    if not _can_use_local_identity(request):
        return False
    if request.META.get("SERVER_NAME") == "testserver" and "HTTP_HOST" not in request.META:
        return _is_direct_loopback_request(request, allow_test_client=True)
    return (settings.DEBUG or settings.BOT_LOCAL_SUPPORT_SETTINGS) and _is_direct_loopback_request(request)


def _backoffice_group_names(user, permissions, *, lock: bool = False):
    groups = user.groups.filter(
        name__in=permissions,
        permissions__content_type__app_label="auth",
        permissions__content_type__model="group",
        permissions__codename__in=permissions.values(),
    )
    if lock:
        groups = groups.select_for_update()
    # 再核对精确组名和标记，避免数据库排序规则将不同大小写视为同名。
    return {
        name
        for name, codename in groups.values_list("name", "permissions__codename")
        if permissions.get(name) == codename
    }


def backoffice_user_capabilities(user, *, lock: bool = False) -> frozenset[str]:
    if not user.is_authenticated or not user.is_active:
        return frozenset()
    named_staff = user.is_staff and bool(user.get_username().strip())
    if user.is_superuser:
        # 已登录账号只按自身角色授权，不继承本机免登录身份。
        if not user.is_staff:
            return _ADMIN_CAPABILITIES
        return _STAFF_ADMIN_CAPABILITIES | {SUBSCRIPTION_RESOLVE} if named_staff else _STAFF_ADMIN_CAPABILITIES
    permissions = BACKOFFICE_GROUP_PERMISSIONS if named_staff else BACKOFFICE_ROLE_PERMISSIONS
    groups = _backoffice_group_names(user, permissions, lock=lock)
    capabilities = frozenset().union(*(_GROUP_CAPABILITIES[name] for name in groups))
    return capabilities if user.is_staff else capabilities - _RECHARGE_CAPABILITIES


def can_resolve_subscriptions(user, *, lock: bool = False) -> bool:
    """结算或解冻前，调用方应先在同一事务内锁定并重新读取员工账号。"""
    return SUBSCRIPTION_RESOLVE in backoffice_user_capabilities(user, lock=lock)


def is_named_staff_admin(user) -> bool:
    return bool(
        user.is_authenticated and user.is_active and user.is_staff and user.is_superuser
        and user.get_username().strip()
    )


def backoffice_request_capabilities(request: HttpRequest) -> frozenset[str]:
    if not hasattr(request, "_bot_backoffice_capabilities"):
        request._bot_backoffice_capabilities = (
            _LOCAL_CAPABILITIES if is_local_backoffice_request(request)
            else backoffice_user_capabilities(request.user)
        )
    return request._bot_backoffice_capabilities


def can_review_commerce(user, *, lock: bool = False) -> bool:
    if not user.is_active or not user.is_staff:
        return False
    if user.is_superuser:
        return True
    role = {COMMERCE_REVIEWER_GROUP: BACKOFFICE_ROLE_PERMISSIONS[COMMERCE_REVIEWER_GROUP]}
    return COMMERCE_REVIEWER_GROUP in _backoffice_group_names(user, role, lock=lock)


def has_superuser_session(request: HttpRequest) -> bool:
    user = request.user
    return user.is_authenticated and user.is_active and user.is_superuser


def can_manage_network(request: HttpRequest) -> bool:
    return is_named_staff_admin(request.user)
