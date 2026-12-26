"""订阅订单管理群绑定与固定内容试发。"""

from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from botcore.api.operator_access import is_named_staff_admin
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER
from botcore.subscriptions.group_settings import GroupConflict, bind_group, read_group, request_test


class _Change(serializers.Serializer):
    version = serializers.RegexField(r"^[a-f0-9]{64}\Z", trim_whitespace=False)

    def validate(self, attrs):
        if set(self.initial_data) != set(self.fields) or any(
            type(value) is not (int if key == "bot" else str) for key, value in self.initial_data.items()
            if value is not None
        ):
            raise serializers.ValidationError({"detail": "请核对提交字段与数据类型。"})
        return attrs


class _Bind(_Change):
    chat_id = serializers.RegexField(r"^-[1-9][0-9]{0,18}\Z", allow_null=True, trim_whitespace=False)

    def validate_chat_id(self, value):
        if value is not None and int(value) < -(1 << 63):
            raise serializers.ValidationError("群 ID 超出范围。")
        return value


class _Test(_Change):
    bot = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    telegram_bot_id = serializers.RegexField(r"^[1-9][0-9]{0,18}\Z", trim_whitespace=False)
    request_id = serializers.UUIDField()

    def validate_telegram_bot_id(self, value):
        if int(value) > MAX_TELEGRAM_IDENTIFIER:
            raise serializers.ValidationError("机器人 ID 超出范围。")
        return value


class _Notice(serializers.Serializer):
    request_id = serializers.UUIDField()
    kind = serializers.CharField()
    status = serializers.CharField()
    detail = serializers.CharField()
    created_at = serializers.DateTimeField()
    finished_at = serializers.DateTimeField(allow_null=True)
    attempts = serializers.IntegerField()


def _response(snapshot):
    for bot in snapshot["bots"]:
        for key in ("last_test", "last_notice"):
            if bot[key]:
                bot[key] = _Notice(bot[key]).data
    return Response(snapshot)


@method_decorator(never_cache, name="dispatch")
class _GroupView(APIView):
    backoffice_permissions = "commerce.orders"
    parser_classes = [JSONParser]

    def check_permissions(self, request):
        super().check_permissions(request)
        if not is_named_staff_admin(request.user):
            raise PermissionDenied("请使用具名员工超级管理员账号登录。")


class SubscriptionGroupView(_GroupView):
    def get(self, request):
        return _response(read_group())

    def patch(self, request):
        serializer = _Bind(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            return _response(bind_group(operator_id=request.user.pk, **serializer.validated_data))
        except GroupConflict as exc:
            return Response({"detail": str(exc)}, status=409)


class SubscriptionGroupTestView(_GroupView):
    def post(self, request):
        serializer = _Test(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            notice, created = request_test(operator_id=request.user.pk, **serializer.validated_data)
        except GroupConflict as exc:
            return Response({"detail": str(exc)}, status=409)
        return Response(_Notice(notice).data, status=202 if created else 200)
