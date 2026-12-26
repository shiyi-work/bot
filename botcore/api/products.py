"""后台管理商城商品，查询按账户和商品归属的订阅。"""

import re
from decimal import Decimal
from uuid import UUID

from django.db.models import Case, OuterRef, Q, Subquery, Value, When
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import generics, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from botcore.api.commerce import ORDER_NUMBER_PATTERN
from botcore.api.commerce_reports import AmountField, CommerceSearchFilters
from botcore.api.operator_access import is_local_backoffice_request
from botcore.api.subscription_services import CatalogInput, ProductPagination, catalog_errors
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER
from botcore.commerce.models import (
    MAX_PRODUCT_POSITION, MAX_PRODUCT_ROW, MAX_SUBSCRIPTION_DAYS, ShopCurrency, ShopOrder, ShopProduct, ShopSubscription,
)
from botcore.commerce.products import product_version, publish_products, save_product
from botcore.commerce.services import MAX_AMOUNT_SUN, MAX_QUANTITY
from botcore.models import TelegramBot
from botcore.subscriptions.holds import reserved_quantities, reserved_quantity
from botcore.subscriptions.terms import terms_for


class ProductFilters(CommerceSearchFilters):
    service = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER, required=False)
    enabled = serializers.BooleanField(required=False)
    kind = serializers.ChoiceField(choices=("ordinary", "subscription"), required=False)


class ProductSerializer(serializers.ModelSerializer):
    bot_name = serializers.CharField(source="bot.name")
    telegram_bot_id = serializers.CharField(source="bot.telegram_id", read_only=True, allow_null=True)
    price = AmountField(source="price_sun")
    # 版本由当前商品快照计算，仅用于编辑冲突校验。
    version = serializers.CharField(read_only=True)

    class Meta:
        model = ShopProduct
        fields = (
            "id", "bot", "bot_name", "telegram_bot_id", "name", "description", "currency", "price", "stock",
            "sort_order", "row", "position", "subscription_days", "cdk_enabled", "enabled", "version",
        )

    def to_representation(self, product):
        row = super().to_representation(product)
        row.update(
            service=None, service_name=None, service_kind=None, service_enabled=None,
            service_telegram_bot_id=None, reminder_limit=0, reserved_stock=0,
        )
        reserved = 0
        if product.service_id:
            quantities = self.context.get("reserved")
            reserved = reserved_quantity(product.pk) if quantities is None else quantities.get(product.pk, 0)
            row.update(
                service=product.service_id, service_name=product.service.name, service_kind=product.service.kind,
                service_enabled=product.service.enabled, service_telegram_bot_id=str(product.service.telegram_bot_id),
                reminder_limit=product.reminder_limit, reserved_stock=reserved,
            )
        row["version"] = product_version(product, reserved=reserved)
        return row


class ProductInput(CatalogInput):
    bot = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    name = serializers.CharField(max_length=128)
    description = serializers.CharField(max_length=500, allow_blank=True, default="")
    currency = serializers.ChoiceField(choices=ShopCurrency.choices)
    price = serializers.RegexField(
        r"^[0-9]{1,13}(?:\.[0-9]{1,6})?\Z", source="price_sun", trim_whitespace=False,
        error_messages={"invalid": "请输入十进制价格，最多保留六位小数。"},
    )
    stock = serializers.IntegerField(min_value=0, max_value=MAX_QUANTITY, default=None, allow_null=True)
    row = serializers.IntegerField(min_value=1, max_value=MAX_PRODUCT_ROW, required=False)
    position = serializers.IntegerField(min_value=1, max_value=MAX_PRODUCT_POSITION, required=False)
    sort_order = serializers.IntegerField(min_value=0, max_value=2**31 - 1, required=False)
    subscription_days = serializers.IntegerField(min_value=0, max_value=MAX_SUBSCRIPTION_DAYS, default=0)
    service = serializers.IntegerField(
        min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER, source="service_id", allow_null=True, default=None,
    )
    reminder_limit = serializers.IntegerField(min_value=0, max_value=10000, default=0)
    cdk_enabled = serializers.BooleanField(default=False)
    enabled = serializers.BooleanField(default=True)

    def validate_price(self, value):
        amount = int(Decimal(value) * 1_000_000)
        if not 0 < amount <= MAX_AMOUNT_SUN:
            raise serializers.ValidationError("价格须大于零且不超过 9223372036854.775807。")
        return amount


class ProductSlotQuery(serializers.Serializer):
    bot = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class ProductCreate(ProductInput):
    request_id = serializers.UUIDField()


class ProductEdit(ProductInput):
    version = serializers.CharField(max_length=128, trim_whitespace=False)

    def validate(self, attrs):
        if not {"bot", "version"}.issubset(attrs) or len(attrs) == 2:
            raise serializers.ValidationError("请提交商品所属机器人、版本及待修改字段。")
        return attrs


class PublishItem(CatalogInput):
    id = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    bot = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    version = serializers.CharField(max_length=128, trim_whitespace=False)


class PublishBatch(CatalogInput):
    request_id = serializers.UUIDField()
    items = PublishItem(many=True, allow_empty=False, max_length=100)


@method_decorator(never_cache, name="dispatch")
class ProductViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = "commerce.products.manage"
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    serializer_class = ProductSerializer
    pagination_class = ProductPagination
    filter_backends = ()
    lookup_value_regex = r"[1-9][0-9]{0,18}"

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action == "list" and hasattr(self.paginator, "page"):
            ids = [p.pk for p in self.paginator.page if p.service_id]
            context["reserved"] = reserved_quantities(ids) if ids else {}
        return context

    def get_queryset(self):
        filters = ProductFilters.parse(self.request.query_params)
        products = ShopProduct.objects.select_related("bot", "service").only(
            "bot__name", "bot__telegram_id", "name", "description", "currency", "price_sun", "stock",
            "sort_order", "row", "position", "subscription_days", "cdk_enabled", "enabled",
            "reminder_limit", "service__name", "service__kind", "service__enabled", "service__revision",
            "service__telegram_bot_id",
        )
        if "service" in filters:
            products = products.filter(service_id=filters["service"])
        if "bot" in filters:
            products = products.filter(bot_id=filters["bot"])
        if "enabled" in filters:
            products = products.filter(enabled=filters["enabled"])
        if filters.get("kind") == "subscription":
            products = products.filter(subscription_days__gt=0)
        elif filters.get("kind") == "ordinary":
            products = products.filter(subscription_days=0)
        if search := filters.get("search"):
            products = products.filter(Q(name__icontains=search) | Q(description__icontains=search))
        return products

    @action(detail=False, methods=["get"], url_path="next-slot")
    def next_slot(self, request):
        query = ProductSlotQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        bot = query.validated_data["bot"]
        if len(request.query_params.getlist("bot")) != 1:
            raise serializers.ValidationError({"bot": "请只选择一个机器人。"})
        if not TelegramBot.objects.filter(pk=bot).exists():
            raise NotFound("未找到指定机器人。")
        row, position = ShopProduct.next_slot(bot)
        return Response({"bot": bot, "row": row, "position": position})

    @action(detail=False, methods=["post"], url_path="batch-publish")
    def batch_publish(self, request, **kwargs):
        payload = PublishBatch(data=request.data)
        payload.is_valid(raise_exception=True)
        with catalog_errors():
            ids, replayed = publish_products(operator_id=request.user.pk, **payload.validated_data)
        return Response({"published": ids, "replayed": replayed})

    def create(self, request, **kwargs):
        return self._save(request, ProductCreate(data=request.data))

    def partial_update(self, request, pk, **kwargs):
        return self._save(request, ProductEdit(data=request.data, partial=True), int(pk))

    def _save(self, request, payload, product_id=None):
        payload.is_valid(raise_exception=True)
        with catalog_errors():
            product, created = save_product(
                product_id=product_id, operator_id=request.user.pk,
                local_access=is_local_backoffice_request(request._request), **payload.validated_data,
            )
        return Response(self.get_serializer(product).data, status=201 if created else 200)


class SubscriptionFilters(CommerceSearchFilters):
    service = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER, required=False)
    status = serializers.ChoiceField(choices=("active", "expired"), required=False)


class SubscriptionSerializer(serializers.ModelSerializer):
    bot = serializers.IntegerField(source="account.bot_id")
    bot_name = serializers.CharField(source="account.bot.name")
    telegram_bot_id = serializers.CharField(source="account.telegram_bot_id")
    telegram_user_id = serializers.CharField(source="account.user.telegram_id")
    product_name = serializers.CharField(source="latest_order.product_name")
    latest_order = serializers.UUIDField(source="latest_order.public_id")
    latest_quantity = serializers.IntegerField(source="latest_order.quantity")
    subscription_days = serializers.IntegerField(source="latest_order.subscription_days")
    status = serializers.CharField()

    def to_representation(self, subscription):
        row = super().to_representation(subscription)
        if not subscription.service_id:
            return row
        row.update(
            service=subscription.service_id, service_name=subscription.service.name,
            service_kind=subscription.service.kind, reminder_limit=subscription.latest_order.reminder_limit,
        )
        for prefix in ("current", "next"):
            term = self.context.get("terms", {}).get(getattr(subscription, f"{prefix}_id"))
            row[f"{prefix}_product_name"] = term.product_name if term else None
            row[f"{prefix}_reminder_limit"] = term.reminder_limit if term else 0
            row[f"{prefix}_starts_at"] = self.fields["starts_at"].to_representation(
                term.subscription_starts_at if term else None
            )
            row[f"{prefix}_expires_at"] = self.fields["expires_at"].to_representation(
                term.subscription_expires_at if term else None
            )
        return row

    class Meta:
        model = ShopSubscription
        fields = (
            "id", "bot", "bot_name", "telegram_bot_id", "telegram_user_id", "product", "product_name",
            "starts_at", "expires_at", "status", "latest_order", "latest_quantity", "subscription_days",
        )


@method_decorator(never_cache, name="dispatch")
class SubscriptionList(generics.ListAPIView):
    backoffice_permissions = "commerce.subscriptions.read"
    renderer_classes = [JSONRenderer]
    serializer_class = SubscriptionSerializer
    pagination_class = ProductPagination
    filter_backends = ()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if hasattr(self.paginator, "page"):
            # 每页只读取当前与下一时段的订单快照，避免逐行查询或加载全部历史。
            ids = {pk for row in self.paginator.page for pk in (row.current_id, row.next_id) if pk}
            context["terms"] = ShopOrder.objects.only(
                "product_name", "reminder_limit", "subscription_starts_at", "subscription_expires_at",
            ).in_bulk(ids)
        return context

    def get_queryset(self):
        filters = SubscriptionFilters.parse(self.request.query_params)
        now = timezone.now()
        terms = terms_for(OuterRef("account_id"), OuterRef("service_id")).filter(subscription_expires_at__gt=now)
        subscriptions = ShopSubscription.objects.select_related(
            "account__bot", "account__user", "latest_order", "service",
        ).only(
            "account__bot__name", "account__telegram_bot_id", "account__user__telegram_id", "product_id",
            "starts_at", "expires_at", "latest_order__public_id", "latest_order__product_name",
            "latest_order__subscription_days", "latest_order__quantity", "latest_order__reminder_limit",
            "service__name", "service__kind",
        ).annotate(
            status=Case(When(expires_at__gt=now, then=Value("active")), default=Value("expired")),
            current_id=Subquery(terms.filter(subscription_starts_at__lte=now).values("pk")[:1]),
            next_id=Subquery(terms.filter(subscription_starts_at__gt=now).values("pk")[:1]),
        )
        if "service" in filters:
            subscriptions = subscriptions.filter(service_id=filters["service"])
        if "bot" in filters:
            subscriptions = subscriptions.filter(account__bot_id=filters["bot"])
        if status := filters.get("status"):
            subscriptions = subscriptions.filter(status=status)
        if search := filters.get("search"):
            matches = (
                Q(product__name__icontains=search) | Q(latest_order__product_name__icontains=search)
                | Q(service__name__icontains=search)
            )
            if search.isascii() and search.isdecimal() and 0 < int(search) <= MAX_TELEGRAM_IDENTIFIER:
                matches |= Q(account__user__telegram_id=int(search))
            if re.fullmatch(ORDER_NUMBER_PATTERN, search):
                matches |= Q(latest_order__public_id=UUID(search))
            subscriptions = subscriptions.filter(matches)
        return subscriptions
