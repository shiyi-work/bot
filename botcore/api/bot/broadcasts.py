"""后台消息群发与单人私聊。群发列表不展示私聊批次和收件人。"""

from django.db.models import Count, F, Q
from django.db.models.functions import Coalesce
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from botcore.bot.broadcasts import (
    BroadcastConflict, cancel_broadcast, eligible_private_recipients, enqueue_broadcast, enqueue_private_message,
    preview_broadcast, preview_private_message, require_private_modules,
)
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER
from botcore.models import BroadcastDelivery, TelegramBot, TelegramBroadcast
from botcore.tron.telegram_message import TELEGRAM_TEXT_LIMIT, telegram_text_length


class BroadcastTarget(serializers.Serializer):
    bot = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) != self.fields.keys() or type(data.get("bot")) is not int:
            raise serializers.ValidationError({"detail": "请选择机器人并仅提交本次操作需要的字段。"})
        return super().to_internal_value(data)


class BroadcastPreview(BroadcastTarget):
    text = serializers.CharField(max_length=TELEGRAM_TEXT_LIMIT, trim_whitespace=False)

    def validate_text(self, value):
        if not isinstance(self.initial_data["text"], str) or not value.strip():
            raise serializers.ValidationError("请输入非空的消息正文。")
        if telegram_text_length(value) > TELEGRAM_TEXT_LIMIT:
            raise serializers.ValidationError(
                f"消息正文不能超过 {TELEGRAM_TEXT_LIMIT} 个 UTF-16 代码单元。",
            )
        return value


class BroadcastInput(BroadcastPreview):
    confirmation = serializers.CharField(max_length=2048, trim_whitespace=False)


class PrivateTarget(BroadcastTarget):
    user = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)

    def to_internal_value(self, data):
        if not isinstance(data, dict) or type(data.get("user")) is not int:
            raise serializers.ValidationError({"detail": "请明确选择一位私聊收件人。"})
        return super().to_internal_value(data)


class PrivatePreview(PrivateTarget, BroadcastPreview):
    pass


class PrivateInput(PrivateTarget, BroadcastInput):
    pass


class BroadcastSummary(serializers.ModelSerializer):
    bot_name = serializers.CharField(source="bot.name")
    telegram_bot_id = serializers.CharField()
    total = serializers.IntegerField()
    pending = serializers.IntegerField()
    sending = serializers.IntegerField()
    sent = serializers.IntegerField()
    failed = serializers.IntegerField()
    unknown = serializers.IntegerField()
    cancelled = serializers.IntegerField()

    class Meta:
        model = TelegramBroadcast
        fields = (
            "request_id", "bot", "bot_name", "telegram_bot_id", "text", "created_at", "cancelled_at", "retry_at",
            "total", "pending", "sending", "sent", "failed", "unknown", "cancelled",
        )


class PrivateSummary(BroadcastSummary):
    user = serializers.IntegerField(source="private_user_id")

    class Meta(BroadcastSummary.Meta):
        fields = (*BroadcastSummary.Meta.fields, "user")


def _summaries(user: int | None = None):
    return TelegramBroadcast.objects.filter(private_user_id=user).select_related("bot").defer(
        "bot__token_ciphertext",
    ).annotate(
        total=Count("deliveries"),
        **{
            status: Count("deliveries", filter=Q(deliveries__status=status))
            for status in BroadcastDelivery.Status.values
        },
    ).order_by("-id")


def _query_id(params, name: str) -> int:
    values = params.getlist(name)
    if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal() or len(values[0]) > 19:
        raise serializers.ValidationError({name: "请指定唯一的正整数编号。"})
    return serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER).run_validation(values[0])


@method_decorator(never_cache, name="dispatch")
class BroadcastViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    backoffice_permissions = "broadcasts.manage"
    serializer_class = BroadcastSummary
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    filter_backends = []
    lookup_field = "request_id"
    lookup_value_regex = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

    def get_queryset(self):
        return _summaries().filter(bot_id=_query_id(self.request.query_params, "bot"))

    @action(detail=False, methods=["get"])
    def pending(self, request):
        # 停用期间只显示仍可取消的普通群发，不开放完整历史或单人私聊。
        # 仅剩发送中的批次也能停止后续重试。限流等明确未受理的结果会在归队前检查取消标记。
        rows = self.get_queryset().filter(Q(pending__gt=0) | Q(sending__gt=0), cancelled_at__isnull=True)
        return self.get_paginated_response(self.get_serializer(self.paginate_queryset(rows), many=True).data)

    def handle_exception(self, exc):
        if isinstance(exc, BroadcastConflict):
            return Response({"detail": str(exc)}, status=409)
        if isinstance(exc, (TelegramBot.DoesNotExist, TelegramBroadcast.DoesNotExist)):
            exc = NotFound("机器人或发送记录不存在。")
        return super().handle_exception(exc)

    def _input(self, serializer):
        data = serializer(data=self.request.data)
        data.is_valid(raise_exception=True)
        return {**data.validated_data, "operator_id": self.request.user.pk}

    @action(detail=False, methods=["post"])
    def preview(self, request):
        return Response(preview_broadcast(**self._input(BroadcastPreview)))

    def create(self, request):
        job, created = enqueue_broadcast(**self._input(BroadcastInput))
        return Response(self.get_serializer(_summaries().get(pk=job.pk)).data, status=201 if created else 200)

    @action(detail=False, methods=["get"], url_path="private-recipients")
    def private_recipients(self, request):
        params = request.query_params
        user = _query_id(params, "user") if "user" in params else None
        rows = eligible_private_recipients(_query_id(params, "bot"))
        if user is not None:
            rows = rows.filter(user_id=user)
        # 与用户目录一致，优先使用此机器人最后看到的资料，保留用户主动清空的空字符串。
        rows = rows.values("user_id", "user__telegram_id").annotate(
            username=Coalesce("username", "user__username"),
            first_name=Coalesce("first_name", "user__first_name"),
            last_name=Coalesce("last_name", "user__last_name"),
        ).order_by("-last_seen_at", "user_id")
        term = params.get("search", "").strip()
        if len(params.getlist("search")) > 1 or len(term) > 128:
            raise serializers.ValidationError({"search": "请只指定一个不超过 128 个字符的搜索词。"})
        if term.isascii() and term.isdecimal():
            number = int(term)
            rows = rows.filter(user__telegram_id=number) if 0 < number <= MAX_TELEGRAM_IDENTIFIER else rows.none()
        elif term.startswith("@"):
            rows = rows.filter(username__icontains=term[1:]) if len(term) > 1 else rows.none()
        elif term:
            rows = rows.filter(
                Q(username__icontains=term) | Q(first_name__icontains=term) | Q(last_name__icontains=term),
            )
        return self.get_paginated_response([
            {
                "id": row["user_id"], "telegram_id": str(row["user__telegram_id"]),
                "username": row["username"], "first_name": row["first_name"], "last_name": row["last_name"],
            }
            for row in self.paginate_queryset(rows)
        ])

    @action(detail=False, methods=["get"], url_path="private-history")
    def private_history(self, request):
        require_private_modules()
        params = request.query_params
        rows = _summaries(_query_id(params, "user")).filter(
            bot_id=_query_id(params, "bot"), telegram_bot_id=F("bot__telegram_id"),
        )
        return self.get_paginated_response(PrivateSummary(self.paginate_queryset(rows), many=True).data)

    @action(detail=False, methods=["post"], url_path="private-preview")
    def private_preview(self, request):
        return Response(preview_private_message(**self._input(PrivatePreview)))

    @action(detail=False, methods=["post"], url_path="private-send")
    def private_send(self, request):
        job, created = enqueue_private_message(**self._input(PrivateInput))
        row = _summaries(job.private_user_id).get(pk=job.pk)
        return Response(PrivateSummary(row).data, status=201 if created else 200)

    @action(detail=True, methods=["post"])
    def cancel(self, request, request_id):
        private = isinstance(request.data, dict) and "user" in request.data
        payload = self._input(PrivateTarget if private else BroadcastTarget)
        job = cancel_broadcast(request_id=request_id, **payload)
        row = _summaries(job.private_user_id).get(pk=job.pk)
        return Response(PrivateSummary(row).data if private else self.get_serializer(row).data)
