"""在后台业务入口检查模块开关，保留会话退出、模块管理和健康检查。"""

from django.db import DatabaseError
from django.http import HttpRequest, JsonResponse
from django.utils.cache import add_never_cache_headers
from django.utils.deprecation import MiddlewareMixin

from botcore.api.operator_access import is_local_backoffice_request
from botcore.modules import MODULES, disabled_modules


# ViewSet 通过路由器的 basename 同时覆盖集合、详情、自定义动作和格式后缀。
_RESOURCES = {
    "broadcast": "broadcasts",
    "telegram-login-account": "accounts",
    "shop-recharge": "recharge",
    "shop-order": "orders",
    "shop-product": "products",
    "subscription-service": "subscriptions",
    "subscription-case": "subscriptions",
    "shop-cdk": "commerce",
    "tron-address": "tron",
    "tron-transfer-event": "tron",
    "staff": "staff",
    "tron-alert": "tron",
}
_VIEWS = {
    "telegram-bot-clone": "clone",
    "broadcast-private-recipients": "private_messages",
    "broadcast-private-history": "private_messages",
    "broadcast-private-preview": "private_messages",
    "broadcast-private-send": "private_messages",
    "order-center": "order_center",
    "shop-balance-adjustment-list": "commerce",
    "shop-subscription-list": "subscriptions",
    "subscription-group": "subscriptions",
    "subscription-group-test": "subscriptions",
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
    "bark-runtime-status": "bark",
    # private-support-session 也供运行设置登录，只限制客服专属配置。
    "private-support-settings": "support",
}
_BOT_FIELDS = {
    "clone": {"clone_enabled"},
    "welcome": {"welcome_enabled", "welcome_message"},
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
        resource = getattr(view_func, "initkwargs", {}).get("basename")
        module = _VIEWS.get(name) or _RESOURCES.get(resource)
        # 机器人写入含可选字段或级联删除，用户列表与可选业务共享数据源。
        # 预读同一份快照，状态存储故障时拒绝操作，避免漏掉权限检查或返回 500。
        needs_snapshot = resource == "telegram-user" or (
            resource == "telegram-bot" and request.method not in {"GET", "HEAD", "OPTIONS"}
        )
        if not module and not needs_snapshot:
            return None
        # 未登录访客由 DRF 的既有会话认证返回 401，不向访客展示开关状态。
        if (
            getattr(view_func, "cls", None) and not request.user.is_authenticated
            and not is_local_backoffice_request(request)
        ):
            return None
        try:
            disabled = request_disabled_modules(request)
            if not module or module not in disabled:
                return None
            # 先撤销再恢复，避免与工作进程抢占待发群发。原有员工权限和单发限制仍由业务层校验。
            if (name, request.method) in {
                ("broadcast-pending", "GET"), ("broadcast-pending", "HEAD"), ("broadcast-cancel", "POST"),
            }:
                return None
        except DatabaseError:
            response = JsonResponse({
                "detail": "暂时无法读取模块设置，请稍后刷新重试。", "code": "module_unavailable",
            }, status=503)
        else:
            spec = MODULES[module]
            missing = [key for key in spec.requires if key in disabled]
            detail = f"“{spec.label}”当前不可用，请联系管理员在模块管理中核对开关。"
            if missing:
                detail += "未生效的依赖为" + "、".join(MODULES[key].label for key in missing) + "。"
            response = JsonResponse({
                "detail": detail, "code": "module_disabled", "module": module, "requires": missing,
            }, status=403)
        add_never_cache_headers(response)
        return response
