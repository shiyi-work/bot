"""管理后台网络许可和运行状态，按当前登录身份授权，不接受任意环境变量名。"""

from django.db import DatabaseError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import NotFound, ParseError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from botcore.api.operator_access import has_superuser_session
from botcore.network_control import LABELS, NetworkConflict, change_network, network_report


def _can_manage(request):
    return bool(has_superuser_session(request._request) and request.user.is_staff and request.user.get_username().strip())


@method_decorator(never_cache, name="dispatch")
class NetworkControls(APIView):
    backoffice_permissions = "settings.manage"
    renderer_classes = [JSONRenderer]

    def get(self, request):
        try:
            return Response(network_report(can_manage=_can_manage(request)))
        except DatabaseError:
            return Response({"detail": "暂时无法读取网络状态。"}, status=503)


@method_decorator(never_cache, name="dispatch")
class NetworkControlDetail(APIView):
    backoffice_permissions = "settings.manage"
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]

    def patch(self, request, key):
        if not _can_manage(request):
            self.permission_denied(request, message="网络设置需要具名员工超级管理员。")
        if key not in LABELS:
            raise NotFound("网络服务不存在。")
        data = request.data
        if request.query_params or not isinstance(data, dict) or type(data.get("enabled")) is not bool:
            raise ParseError("请提交明确的网络开关。")
        fields = {"version"}
        if data.keys() != fields | {"enabled"} or any(
            type(data[k]) is not int or not 0 <= data[k] < 2**53 - 1 for k in fields
        ):
            raise ParseError("请提交当前版本。")
        try:
            change_network(key, operator_id=request.user.pk, **data)
            return Response(network_report(can_manage=True))
        except NetworkConflict:
            return Response({"detail": "开关或待处理数量已变化，请刷新后重新确认。"}, status=409)
        except DatabaseError:
            return Response({"detail": "未能确认保存结果，请刷新并核对当前状态。"}, status=503)
