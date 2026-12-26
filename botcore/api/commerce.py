"""查询商城订单快照、标记处理进度并确认人工交付。"""

import re
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from botcore.api.commerce_reports import (
    AmountField, CommerceFilters, CommercePagination, filter_commerce, ledger_snapshot,
)
from botcore.api.order_handling import order_handling_response
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER
from botcore.commerce.handling import HANDLING_CAPABILITIES
from botcore.commerce.models import ShopLedgerEntry, ShopOrder
from botcore.commerce.services import ShopError, format_sun, mark_order_delivered
from botcore.tron.persistence import reserve_sqlite_write

# Telegram 订单号省略了连字符，后台同时接受两种完整表示。
ORDER_NUMBER_PATTERN = r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
SUBSCRIPTION_FIELDS = ("subscription_days", "subscription_starts_at", "subscription_expires_at")


class ShopOrderSerializer(serializers.ModelSerializer):
    bot = serializers.IntegerField(source="account.bot_id")
    bot_name = serializers.CharField(source="account.bot.name")
    telegram_bot_id = serializers.CharField(source="account.telegram_bot_id")
    telegram_user_id = serializers.CharField(source="account.user.telegram_id")
    unit_price = AmountField(source="unit_price_sun")
    total = AmountField(source="total_sun")

    class Meta:
        model = ShopOrder
        fields = (
            "public_id", "bot", "bot_name", "telegram_bot_id", "telegram_user_id",
            "product_name", "quantity", "currency", "unit_price", "total", "payment_channel", "status",
            "created_at", "delivered_at",
            "handling_status", "handling_version", *SUBSCRIPTION_FIELDS,
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.subscription_days:
            for field in SUBSCRIPTION_FIELDS:
                del data[field]
        if instance.service_id is not None:
            hold = getattr(instance, "hold", None)
            data.update(
                service=instance.service_id, reminder_limit=instance.reminder_limit,
                hold_status=hold.status if hold else None,
                hold_amount=format_sun(hold.amount_sun) if hold else None,
            )
        return data


class ShopOrderDetailSerializer(ShopOrderSerializer):
    ledger = serializers.SerializerMethodField()

    class Meta(ShopOrderSerializer.Meta):
        fields = (*ShopOrderSerializer.Meta.fields, "ledger")

    def get_ledger(self, order):
        if (
            order.payment_channel != ShopOrder.PaymentChannel.BALANCE
            or order.status not in (ShopOrder.Status.PAID, ShopOrder.Status.DELIVERED)
        ):
            return None
        return ledger_snapshot(
            account_id=order.account_id, kind=ShopLedgerEntry.Kind.ORDER, reference=str(order.public_id),
            order_id=order.pk, currency=order.currency, amount_sun=-order.total_sun,
        )


class OrderFilters(CommerceFilters):
    status = serializers.ChoiceField(choices=ShopOrder.Status.choices, required=False)


def shop_order_queryset(filters=None):
    orders = ShopOrder.objects.select_related("account__bot", "account__user", "hold").only(
        "public_id", "account__bot__name", "account__telegram_bot_id", "account__user__telegram_id",
        "product_name", "quantity", "currency", "unit_price_sun", "total_sun", "status", "created_at", "delivered_at",
        "payment_channel", "handling_status", "handling_version", *SUBSCRIPTION_FIELDS,
        "service_id", "reminder_limit", "hold__status", "hold__amount_sun",
    )
    if not filters:
        return orders
    orders = filter_commerce(orders, filters)
    if search := filters.get("search"):
        matches = Q(product_name__icontains=search)
        if search.isascii() and search.isdecimal() and 0 < int(search) <= MAX_TELEGRAM_IDENTIFIER:
            matches |= Q(account__user__telegram_id=int(search))
        if re.fullmatch(ORDER_NUMBER_PATTERN, search):
            matches |= Q(public_id=UUID(search))
        orders = orders.filter(matches)
    return orders


class DeliveryConfirmation(serializers.Serializer):
    bot = serializers.IntegerField(min_value=1, max_value=2**63 - 1)

    def validate(self, attrs):
        if set(self.initial_data) != {"bot"} or type(self.initial_data["bot"]) is not int:
            raise serializers.ValidationError("请只提交订单所属机器人的整数编号。")
        return attrs


@method_decorator(never_cache, name="dispatch")
class ShopOrderViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = {
        "list": "commerce.orders.read",
        "retrieve": "commerce.orders.read",
        "handling": HANDLING_CAPABILITIES[ShopOrder],
        "deliver": "commerce.orders",
    }
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    pagination_class = CommercePagination
    serializer_class = ShopOrderSerializer
    lookup_field = "public_id"
    lookup_value_regex = ORDER_NUMBER_PATTERN
    filter_backends = ()

    def get_serializer_class(self):
        if self.action in {"retrieve", "deliver"}:
            return ShopOrderDetailSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        filters = OrderFilters.parse(self.request.query_params) if self.action == "list" else None
        return shop_order_queryset(filters)

    @action(detail=True, methods=["patch"])
    def handling(self, request, public_id, **kwargs):
        return order_handling_response(request, ShopOrder.objects.filter(public_id=public_id))

    @action(detail=True, methods=["post"])
    def deliver(self, request, public_id, **kwargs):
        confirmation = DeliveryConfirmation(data=request.data)
        confirmation.is_valid(raise_exception=True)
        with transaction.atomic():
            reserve_sqlite_write(ShopOrder.objects.filter(pk__isnull=True), "status")
            # 请求鉴权后角色仍可能被撤销，锁住当前账号至交付事务完成。
            if not get_user_model().objects.select_for_update().filter(
                pk=request.user.pk, is_active=True, is_staff=True, is_superuser=True,
            ).exists():
                raise PermissionDenied("当前账号无权确认交付。")
            try:
                order = mark_order_delivered(bot_id=confirmation.validated_data["bot"], public_id=UUID(public_id))
            except ShopError as error:
                if error.code != "missing_order":
                    return Response({"detail": str(error)}, status=409)
                raise NotFound(str(error)) from error
            return Response(self.get_serializer(self.get_queryset().get(pk=order.pk)).data)
