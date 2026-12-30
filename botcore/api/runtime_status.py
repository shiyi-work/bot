"""只读运行状态，按当前登录身份授权。"""

from django.db import DatabaseError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from botcore.runtime_status import bark_status, runtime_status


@method_decorator(never_cache, name="dispatch")
class RuntimeStatus(APIView):
    backoffice_permissions = "settings.manage"
    renderer_classes = [JSONRenderer]

    def get(self, request):
        try:
            return Response(runtime_status())
        except DatabaseError:
            return Response({"detail": "暂时无法读取运行状态。"}, status=503)


@method_decorator(never_cache, name="dispatch")
class BarkRuntimeStatus(APIView):
    backoffice_permissions = "settings.manage"
    renderer_classes = [JSONRenderer]

    def get(self, request):
        try:
            return Response(bark_status())
        except DatabaseError:
            return Response({"detail": "暂时无法读取 Bark 状态。"}, status=503)
