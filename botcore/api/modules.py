"""后台模块开关管理。"""

from django.db import DatabaseError, transaction
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from botcore.api.configuration_json import SwitchParser
from botcore.api.operator_access import can_manage_network
from botcore.db_retry import retry_sqlite_write
from botcore.modules import (
    ACCOUNT_LOGIN_MODULE, MODULES, ModuleNotSwitchable, module_states, set_module, set_module_for_operator,
)
from botcore.network_control import NetworkConflict, change_network


@retry_sqlite_write
@transaction.atomic
def _save_and_snapshot(key, user, data):
    """锁竞争后整笔重试，重新校验员工权限和版本，回执只反映本次事务。"""
    if key == ACCOUNT_LOGIN_MODULE:
        # 兼容账号页旧地址，网络权限、版本及审计共用同一写入路径。
        change_network(key, operator_id=user.pk, **data)
        saved = True
    elif user.is_authenticated:
        saved = set_module_for_operator(key, operator_id=user.pk, **data)
    else:
        # 已通过本机直连开发权限与 CSRF 校验，无正式账号可关联。
        saved = set_module(key, **data)
    if not saved:
        raise NetworkConflict
    return module_states()


@method_decorator(never_cache, name="dispatch")
class ModuleList(APIView):
    backoffice_permissions = "modules.manage"

    def get(self, request):
        try:
            return Response({"modules": module_states()})
        except DatabaseError:
            return Response({"detail": "暂时无法读取模块状态，请刷新重试。", "code": "module_unavailable"}, status=503)


@method_decorator(never_cache, name="dispatch")
class ModuleDetail(APIView):
    backoffice_permissions = "modules.manage"
    parser_classes = [SwitchParser]

    def patch(self, request, key):
        if key not in MODULES:
            raise NotFound("模块不存在。")
        if key == ACCOUNT_LOGIN_MODULE and not can_manage_network(request._request):
            self.permission_denied(request, message="网络设置需要具名员工超级管理员。")
        data = request.data
        if (
            not isinstance(data, dict) or set(data) != {"enabled", "version"}
            or type(data["enabled"]) is not bool or type(data["version"]) is not int
            or not 0 <= data["version"] < 2**53 - 1
        ):
            raise ValidationError({"detail": "请提供模块开关和当前版本。"})
        try:
            result = _save_and_snapshot(key, request.user, data)
        except NetworkConflict:
            return Response({"detail": "开关已被修改，请刷新后重试。", "code": "module_conflict"}, status=409)
        except ModuleNotSwitchable:
            return Response(
                {
                    "detail": "基础平台能力常驻，不能通过业务模块开关关闭。",
                    "code": "module_not_switchable",
                },
                status=400,
            )
        except DatabaseError:
            return Response({
                "detail": "无法确认保存结果，请刷新并核对模块状态。", "code": "module_unavailable",
            }, status=503)
        return Response({"modules": result})
