"""提供后台同源会话及当前账号的有效能力。"""

import json

from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.db import DatabaseError
from django.http import HttpRequest, JsonResponse
from django.middleware.csrf import get_token, rotate_token
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from botcore.api.operator_access import (
    backoffice_request_capabilities,
    backoffice_user_capabilities,
    can_manage_network,
    is_local_backoffice_request,
)
from botcore.modules import disabled_modules


def _modules_unavailable() -> JsonResponse:
    return JsonResponse({
        "detail": "暂时无法读取模块状态，请刷新后重试。", "code": "module_unavailable",
    }, status=503)


def _status(request: HttpRequest, *, disabled: frozenset[str] | None = None) -> JsonResponse:
    capabilities = backoffice_request_capabilities(request)
    if capabilities and disabled is None:
        try:
            disabled = disabled_modules()
        except DatabaseError:
            return _modules_unavailable()
    local_access = is_local_backoffice_request(request)
    user = request.user
    authenticated = user.is_authenticated and bool(capabilities)
    profile = {
        "id": str(user.pk), "username": user.get_username(), "name": user.get_full_name() or user.get_username(),
    } if authenticated else None
    debug_admin = authenticated and getattr(request, "_bot_debug_actor_id", None) == user.pk
    return JsonResponse({
        "authenticated": authenticated,
        **({"local_debug_admin": True} if debug_admin else {}),
        "local_access": local_access,
        "user": profile,
        "capabilities": sorted(capabilities),
        "can_manage_network_options": can_manage_network(request),
        "disabled_modules": sorted(disabled) if capabilities else [],
        "csrf_token": get_token(request),
    })


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST", "DELETE"])
@sensitive_variables()
def backoffice_session(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        return _status(request)
    if request.method == "DELETE":
        logout(request)
        rotate_token(request)
        return _status(request)
    try:
        payload = json.loads(request.body) if request.content_type == "application/json" else None
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict) or not all(isinstance(payload.get(key), str) for key in ("username", "password")):
        return JsonResponse({"detail": "请输入账号和密码。"}, status=400)
    form = AuthenticationForm(request, data=payload)
    if not form.is_valid() or not backoffice_user_capabilities(form.get_user()):
        return JsonResponse({"detail": "账号或密码无效，或账号没有后台访问权限。"}, status=403)
    # 确认能返回完整权限和开关快照后再切换会话，避免 503 后客户端不确定是否已登录。
    try:
        disabled = disabled_modules()
    except DatabaseError:
        return _modules_unavailable()
    login(request, form.get_user())
    return _status(request, disabled=disabled)
