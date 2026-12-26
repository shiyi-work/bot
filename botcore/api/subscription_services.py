"""订阅服务目录的查询、创建和版本化修改。"""

import sqlite3
from contextlib import contextmanager

from django.core.exceptions import ValidationError as ModelValidationError
from django.db import OperationalError
from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, viewsets
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from botcore.api.commerce_reports import CommerceSearchFilters
from botcore.api.operator_access import has_superuser_session
from botcore.api.pagination import StandardPagination
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER
from botcore.commerce.models import ShopProduct
from botcore.commerce.subscription_services import CatalogConflict, save_service
from botcore.models import TelegramBot
from botcore.subscriptions.models import SubscriptionService


class ProductPagination(StandardPagination):
    page_size = 50


class ConflictResponse(APIException):
    status_code = 409


@contextmanager
def catalog_errors():
    try:
        yield
    except (TelegramBot.DoesNotExist, ShopProduct.DoesNotExist, SubscriptionService.DoesNotExist):
        raise NotFound("未找到指定机器人或其商品、服务。") from None
    except ModelValidationError as error:
        raise serializers.ValidationError(error.message_dict) from error
    except CatalogConflict as error:
        raise ConflictResponse(str(error)) from error
    except OperationalError as error:
        code = getattr(error.__cause__, "sqlite_errorcode", None)
        if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ConflictResponse("商品或服务更新冲突，请刷新后重试。") from error
        raise


class ServiceFilters(CommerceSearchFilters):
    kind = serializers.ChoiceField(choices=("reminder", "external"), required=False)
    enabled = serializers.BooleanField(required=False)


class ServiceSerializer(serializers.ModelSerializer):
    telegram_bot_id = serializers.CharField(read_only=True)
    bot_name = serializers.CharField(source="bot.name")

    class Meta:
        model = SubscriptionService
        fields = (
            "id", "bot", "bot_name", "telegram_bot_id", "key", "name", "description",
            "kind", "enabled", "external_ready", "revision", "created_at",
        )


class CatalogInput(serializers.Serializer):
    """阻止未声明的输入以及 JSON 数字、字符串和布尔值之间的隐式转换。"""

    def to_internal_value(self, data):
        if not isinstance(data, dict) or data.keys() - self.fields.keys():
            raise serializers.ValidationError({"detail": "请只提交允许的字段。"})
        for key, value in data.items():
            field = self.fields[key]
            if field.allow_null and value is None:
                continue
            if isinstance(field, serializers.ListSerializer):
                continue
            expected = str
            if isinstance(field, serializers.IntegerField):
                expected = int
            elif isinstance(field, serializers.BooleanField):
                expected = bool
            if type(value) is not expected:
                raise serializers.ValidationError({key: "请核对字段类型。"})
        return super().to_internal_value(data)


class ServiceInput(CatalogInput):
    bot = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    name = serializers.CharField(max_length=128)
    description = serializers.CharField(max_length=500, allow_blank=True, default="")
    enabled = serializers.BooleanField()


class ServiceCreate(ServiceInput):
    key = serializers.SlugField(max_length=64)
    kind = serializers.ChoiceField(choices=("reminder", "external"))
    telegram_bot_id = serializers.RegexField(r"^[1-9][0-9]{0,18}\Z", trim_whitespace=False)

    def validate_telegram_bot_id(self, value):
        if int(value) > MAX_TELEGRAM_IDENTIFIER:
            raise serializers.ValidationError("机器人身份超出范围。")
        return int(value)


class ServiceEdit(ServiceInput):
    revision = serializers.UUIDField()

    def validate(self, attrs):
        if not {"bot", "revision"}.issubset(attrs) or len(attrs) == 2:
            raise serializers.ValidationError("请提交所属机器人、版本及待修改字段。")
        return attrs


@method_decorator(never_cache, name="dispatch")
class SubscriptionServiceViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = "commerce.products.manage"
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    serializer_class = ServiceSerializer
    pagination_class = ProductPagination
    filter_backends = ()
    lookup_value_regex = r"[1-9][0-9]{0,18}"

    def check_permissions(self, request):
        super().check_permissions(request)
        if not has_superuser_session(request) or not request.user.is_staff or not request.user.get_username().strip():
            raise PermissionDenied("请使用具名员工超级管理员管理服务。")

    def get_queryset(self):
        filters = ServiceFilters.parse(self.request.query_params)
        search = filters.pop("search", "")
        if "bot" in filters:
            filters["bot_id"] = filters.pop("bot")
        services = SubscriptionService.objects.select_related("bot").filter(**filters).order_by("-pk")
        if search:
            services = services.filter(
                Q(name__icontains=search) | Q(key__icontains=search) | Q(description__icontains=search)
            )
        return services

    def create(self, request, **kwargs):
        return self._save(request, ServiceCreate(data=request.data))

    def partial_update(self, request, pk, **kwargs):
        return self._save(request, ServiceEdit(data=request.data, partial=True), int(pk))

    def _save(self, request, payload, service_id=None):
        payload.is_valid(raise_exception=True)
        with catalog_errors():
            service, created = save_service(
                operator_id=request.user.pk, service_id=service_id, **payload.validated_data,
            )
        return Response(self.get_serializer(service).data, status=201 if created else 200)
