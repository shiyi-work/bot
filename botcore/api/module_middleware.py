"""在后台业务入口检查模块开关，保留会话退出、模块管理和健康检查。"""

from django.db import DatabaseError
from django.http import HttpRequest, JsonResponse
from django.utils.cache import add_never_cache_headers
from django.utils.deprecation import MiddlewareMixin

from botcore.api.operator_access import is_local_backoffice_request
from botcore.modules import disabled_modules


# ViewSet 通过路由器的 basename 同时覆盖集合、详情、自定义动作和格式后缀。
_RESOURCES = {
    "broadcast": "broadcasts",
    "telegram-bot": "telegram",
    "telegram-bot-button": "buttons",
    "telegram-bot-button-preset": "buttons",
    "telegram-user": "directory",
    "telegram-group": "directory",
    "telegram-group-member": "directory",
    "telegram-login-account": "accounts",
    "shop-recharge": "recharge",
    "shop-order": "orders",
    "shop-product": "products",
    "shop-cdk": "commerce",
    "tron-address": "tron",
    "tron-transfer-event": "tron",
    "tron-alert": "tron",
}
_VIEWS = {
    "telegram-bot-clone": "clone",
    "order-center": "order_center",
    "shop-balance-adjustment-list": "commerce",
    "shop-subscription-list": "subscriptions",
    "shop-recharge-review": "recharge",
    # 机器人简表也用于筛选商品、订阅和订单。
    "shop-recharge-bots": "commerce",
    "shop-recharge-address": "recharge",
    "shop-cdk-settings": "recharge",
    "shop-cdk-generate-product": "products",
    "shop-cdk-generate-recharge": "recharge",
    "private-notice-overview": "private_notices",
    "tron-freeze-settings": "tron",
    "tron-freeze-broadcast-list": "tron",
    "tron-freeze-broadcast-detail": "tron",
    "dashboard-summary": "dashboard",
    "bot-settings": "settings",
    "network-controls": "settings",
    "network-control-detail": "settings",
    "runtime-connections": "settings",
    "operation-log-list": "logs",
    "operation-log-settings": "logs",
    "private-support-session": "support",
    "private-support-settings": "support",
    "bot-deploy-state": "releases",
    "bot-deploy-session": "releases",
    "bot-deploy-jobs": "releases",
}
_BOT_FIELDS = {
    "clone": {"clone_enabled"},
    "welcome": {"welcome_enabled", "welcome_message"},
    "buttons": {"reply_keyboard_visible", "inline_buttons_visible"},
}


def is_directory_selection(request: HttpRequest) -> bool:
    return (
        request.method in {"GET", "HEAD"}
        and request.resolver_match is not None
        and request.resolver_match.view_name in {"telegram-bot-list", "telegram-bot-detail"}
        and request.GET.getlist("directory") == ["1"]
    )


def request_disabled_modules(request: HttpRequest) -> frozenset[str]:
    """同一请求的路由、列表来源和字段校验沿用同一份开关状态。"""
    if not hasattr(request, "_disabled_modules"):
        request._disabled_modules = disabled_modules()
    return request._disabled_modules


def disabled_bot_fields(request: HttpRequest) -> set[str]:
    disabled = request_disabled_modules(request)
    return {field for module, fields in _BOT_FIELDS.items() if module in disabled for field in fields}


class ModuleAccessMiddleware(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        name = request.resolver_match.view_name
        if name in {"private-support-session", "bot-deploy-session"} and request.method == "DELETE":
            return None
        resource = getattr(view_func, "initkwargs", {}).get("basename")
        module = _VIEWS.get(name) or _RESOURCES.get(resource)
        if not module:
            return None
        # 未登录访客由 DRF 的既有会话认证返回 401，不向访客展示开关状态。
        if (
            getattr(view_func, "cls", None) and not request.user.is_authenticated
            and not is_local_backoffice_request(request)
        ):
            return None
        if resource == "telegram-bot" and is_directory_selection(request):
            module = "directory"
        try:
            if module not in request_disabled_modules(request):
                return None
        except DatabaseError:
            response = JsonResponse({"detail": "暂时无法读取模块设置。"}, status=503)
        else:
            response = JsonResponse({"detail": "此模块已关闭。", "code": "module_disabled"}, status=403)
        add_never_cache_headers(response)
        return response
