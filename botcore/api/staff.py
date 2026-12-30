"""后台员工账号和角色管理。"""

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from rest_framework import serializers, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response

from botcore.api.operator_access import (
    BACKOFFICE_ROLE_PERMISSIONS, SUBSCRIPTION_RESOLVER_GROUP, is_local_backoffice_request, is_named_staff_admin,
)
from botcore.api.pagination import StandardPagination
from botcore.services.staff import StaffValidationError, active_superusers, is_debug_operator, save_staff


ROLE_NAMES = tuple(BACKOFFICE_ROLE_PERMISSIONS)


class StaffSerializer(serializers.ModelSerializer):
    roles = serializers.ListField(
        child=serializers.ChoiceField(choices=ROLE_NAMES), required=False,
    )
    can_resolve_subscriptions = serializers.BooleanField(required=False)
    password = serializers.CharField(write_only=True, required=False, min_length=10)
    name = serializers.CharField(source="first_name", required=False, allow_blank=True, max_length=150)

    class Meta:
        model = get_user_model()
        fields = (
            "id", "username", "name", "email", "is_active", "is_superuser",
            "roles", "can_resolve_subscriptions", "password", "date_joined", "last_login",
        )
        read_only_fields = ("id", "date_joined", "last_login", "is_superuser")
        extra_kwargs = {"username": {"max_length": 150}}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if is_debug_operator(instance):
            data["is_debug_operator"] = True
        groups = {group.name for group in instance.groups.all()}
        data["roles"] = sorted(groups.intersection(ROLE_NAMES))
        data["can_resolve_subscriptions"] = SUBSCRIPTION_RESOLVER_GROUP in groups
        return data

    def validate_username(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("用户名不能为空。")
        return value

    def validate_roles(self, value):
        return list(dict.fromkeys(value))

    def validate(self, attrs):
        if self.instance is None and not attrs.get("password"):
            raise serializers.ValidationError({"password": "新员工必须设置初始密码。"})
        if "can_resolve_subscriptions" in self.initial_data:
            if type(self.initial_data["can_resolve_subscriptions"]) is not bool:
                raise serializers.ValidationError({"can_resolve_subscriptions": "请明确选择是否授权。"})
        else:
            # 旧客户端未传授权字段时，表单解析产生的默认 false 不能触发撤权。
            attrs.pop("can_resolve_subscriptions", None)
        return attrs

    def _save(self, instance, changes):
        request = self.context["request"]
        try:
            return save_staff(
                operator=request.user, local_access=is_local_backoffice_request(request._request),
                target_id=instance.pk if instance else None, changes=changes,
            )
        except StaffValidationError as error:
            raise serializers.ValidationError({error.field: str(error)}) from error

    def create(self, validated_data):
        return self._save(None, validated_data)

    def update(self, instance, validated_data):
        return self._save(instance, validated_data)


class StaffViewSet(viewsets.ModelViewSet):
    """仅管理具名后台员工，删除操作执行可审计的停用。"""

    backoffice_permissions = {
        "list": "staff.manage", "retrieve": "staff.manage", "create": "staff.manage",
        "update": "staff.manage", "partial_update": "staff.manage", "destroy": "staff.manage",
    }
    serializer_class = StaffSerializer
    pagination_class = StandardPagination
    search_fields = ("username", "first_name", "email")
    lookup_value_regex = r"[1-9][0-9]*"

    def get_queryset(self):
        return get_user_model().objects.filter(is_staff=True).prefetch_related("groups").order_by("username")

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        # 首次创建提示取决于全体员工，不能随搜索结果或当前页改变。
        response.data["has_active_superuser"] = active_superusers().exists()
        response.data["can_manage_subscription_grants"] = is_named_staff_admin(self.request.user)
        return response

    def check_object_permissions(self, request, obj):
        super().check_object_permissions(request, obj)
        if request.method not in SAFE_METHODS and not is_named_staff_admin(request.user):
            if obj.is_superuser or any(group.name == SUBSCRIPTION_RESOLVER_GROUP for group in obj.groups.all()):
                raise PermissionDenied("修改超级管理员或订阅资金授权账号需要登录员工超级管理员。")

    def handle_exception(self, exc):
        if isinstance(exc, DatabaseError) and self.request.method not in SAFE_METHODS:
            return Response({"detail": "未能确认保存结果，请刷新并核对员工和权限。"}, status=503)
        return super().handle_exception(exc)

    def destroy(self, request, *args, **kwargs):
        user = self.get_object()
        try:
            save_staff(
                operator=request.user, local_access=is_local_backoffice_request(request._request),
                target_id=user.pk, changes={"is_active": False},
            )
        except StaffValidationError as error:
            return Response({"detail": str(error)}, status=400)
        return Response(status=204)
