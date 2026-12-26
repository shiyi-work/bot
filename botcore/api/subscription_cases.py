"""外部订阅转人工待办。核实人员只能查看转人工的订单及决定记录。"""

import re
import sqlite3
from uuid import UUID

from django.db import OperationalError
from django.db.models import Prefetch, Q
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from botcore.api.commerce import ORDER_NUMBER_PATTERN
from botcore.api.commerce_reports import AmountField, CommerceSearchFilters
from botcore.api.operator_access import SUBSCRIPTION_RESOLVE
from botcore.api.pagination import StandardPagination
from botcore.subscriptions.hold_models import SubscriptionHold, SubscriptionHoldEvent
from botcore.subscriptions.holds import HoldConflict, resolve


class CaseFilters(CommerceSearchFilters):
    status = serializers.ChoiceField(
        choices=(
            SubscriptionHold.Status.MANUAL, SubscriptionHold.Status.SETTLED, SubscriptionHold.Status.RELEASED, "all",
        ),
        default=SubscriptionHold.Status.MANUAL,
    )


class CaseSerializer(serializers.ModelSerializer):
    bot = serializers.IntegerField(source="order.account.bot_id")
    bot_name = serializers.CharField(source="order.account.bot.name")
    product_name = serializers.CharField(source="order.product_name")
    service_name = serializers.CharField(source="order.service.name")
    amount = AmountField(source="amount_sun")

    class Meta:
        model = SubscriptionHold
        fields = (
            "operation_id", "bot", "bot_name", "product_name", "service_name", "currency", "amount", "quantity",
            "status", "version", "created_at", "deadline", "manual_at", "resolved_at", "effective_at", "late_result",
        )


class CaseEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = SubscriptionHoldEvent
        fields = ("kind", "version", "created_at", "effective_at", "operator_id", "reason", "evidence")


class CaseDetailSerializer(CaseSerializer):
    order_created_at = serializers.DateTimeField(source="order.created_at")
    events = CaseEventSerializer(many=True, read_only=True)

    class Meta(CaseSerializer.Meta):
        fields = (*CaseSerializer.Meta.fields, "order_created_at", "operator_id", "reason", "evidence", "events")


class EffectiveAtField(serializers.DateTimeField):
    def to_internal_value(self, data):
        # ISO 解析器会截断多余的小数位，同一订单的不同生效时刻不能被视为重放。
        if isinstance(data, str) and re.search(r"[.,][0-9]{7}", data):
            raise serializers.ValidationError("实际开通时间最多保留六位小数。")
        return super().to_internal_value(data)

    def enforce_timezone(self, value):
        if timezone.is_naive(value):
            raise serializers.ValidationError("实际开通时间必须包含时区。")
        return super().enforce_timezone(value)


class CaseDecision(serializers.Serializer):
    version = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    decision = serializers.ChoiceField(choices=("settle", "release"))
    confirmed = serializers.BooleanField()
    reason = serializers.CharField(max_length=500)
    evidence = serializers.CharField(max_length=500)
    effective_at = EffectiveAtField(required=False)

    def to_internal_value(self, data):
        if not isinstance(data, dict) or data.keys() - self.fields.keys():
            raise serializers.ValidationError({"detail": "请仅提交原订单的处理决定和核实材料。"})
        if data.get("confirmed") is not True:
            raise serializers.ValidationError({"confirmed": "请核对金额及处理决定后再次确认。"})
        for key, value in data.items():
            if key != "confirmed" and type(value) is not (int if key == "version" else str):
                raise serializers.ValidationError({key: "请核对字段类型。"})
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs["decision"] == "settle" and "effective_at" not in attrs:
            raise serializers.ValidationError({"effective_at": "结算时请提供含时区的实际生效时间。"})
        if attrs["decision"] == "release" and "effective_at" in attrs:
            raise serializers.ValidationError({"effective_at": "解冻时请勿提交生效时间。"})
        return attrs


@method_decorator(never_cache, name="dispatch")
class SubscriptionCaseViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = SUBSCRIPTION_RESOLVE
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    pagination_class = StandardPagination
    lookup_field = "operation_id"
    lookup_value_regex = ORDER_NUMBER_PATTERN
    filter_backends = ()

    def get_serializer_class(self):
        return CaseSerializer if self.action == "list" else CaseDetailSerializer

    def get_queryset(self):
        # 未转人工的自动核实记录不属于资金处理专员的权限范围。
        cases = SubscriptionHold.objects.filter(manual_at__isnull=False).select_related(
            "order__account__bot", "order__service",
        )
        columns = (
            "order__account__bot__name", "order__service__name", "order__product_name",
            "operation_id", "currency", "amount_sun", "quantity", "status", "version", "created_at", "deadline",
            "manual_at", "resolved_at", "effective_at", "late_result",
        )
        if self.action != "list":
            events = SubscriptionHoldEvent.objects.only("hold_id", *CaseEventSerializer.Meta.fields).order_by("version")
            return cases.only(*columns, "order__created_at", "operator_id", "reason", "evidence").prefetch_related(
                Prefetch("events", queryset=events),
            )
        filters = CaseFilters.parse(self.request.query_params)
        if filters["status"] != "all":
            cases = cases.filter(status=filters["status"])
        if bot := filters.get("bot"):
            cases = cases.filter(order__account__bot_id=bot)
        if search := filters.get("search"):
            match = Q(order__product_name__icontains=search)
            if re.fullmatch(ORDER_NUMBER_PATTERN, search):
                match |= Q(operation_id=UUID(search))
            cases = cases.filter(match)
        return cases.only(*columns).order_by("manual_at", "pk")

    @action(detail=True, methods=["post"])
    def resolve(self, request, operation_id, **kwargs):
        if request.query_params:
            raise serializers.ValidationError({"detail": "请仅在请求正文中提交处理决定。"})
        decision = CaseDecision(data=request.data)
        decision.is_valid(raise_exception=True)
        try:
            # 仅凭成功处理过的操作号不能将普通自动结算当作员工处理结果回放。
            target = SubscriptionHold.objects.only("operation_id").get(
                operation_id=operation_id, manual_at__isnull=False,
            )
            resolve(target.operation_id, operator_id=request.user.pk, **decision.validated_data)
        except SubscriptionHold.DoesNotExist as error:
            raise NotFound("未找到转人工的订阅订单。") from error
        except HoldConflict as error:
            return Response({"detail": str(error)}, status=409)
        except ValueError as error:
            raise serializers.ValidationError({"detail": str(error)}) from error
        except OperationalError as error:
            code = getattr(error.__cause__, "sqlite_errorcode", None)
            if not isinstance(code, int) or (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            return Response({"detail": "订单正在更新，请重新核对结果。"}, status=409)
        return Response(self.get_serializer(self.get_object()).data)
