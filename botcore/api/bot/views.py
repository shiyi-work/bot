import logging
import re
import sqlite3

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import OperationalError, transaction
from django.db.models import BigIntegerField, Case, Count, F, FilteredRelation, OuterRef, Q, Subquery, When
from django.db.models.deletion import ProtectedError, RestrictedError
from django.db.models.functions import Coalesce
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ParseError, PermissionDenied, UnsupportedMediaType
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from botcore.api.backoffice_permissions import require_backoffice_fields
from botcore.api.bot.bark_device import BarkDeviceUpdate
from botcore.api.bot.notification_settings import NotificationSettingsUpdate, notification_settings_data
from botcore.api.bot.serializers import (
    TelegramBotButtonConflict,
    TelegramBotButtonPresetSerializer,
    TelegramBotButtonSerializer,
    TelegramBotButtonWriteQuery,
    TelegramBotSerializer,
    TelegramGroupMemberSerializer,
    TelegramGroupSerializer,
    TelegramUserSerializer,
    update_current_button,
)
from botcore.api.module_middleware import disabled_bot_fields, is_directory_selection, request_disabled_modules
from botcore.api.operator_access import backoffice_request_capabilities, has_superuser_session
from botcore.bot.admin_operations import clone_bot, lock_button_bots, save_button_preset
from botcore.bot.button_presets import SUBMENU_PRESETS
from botcore.bot.polling_status import polling_key
from botcore.commerce.models import ShopCurrency, ShopLedgerEntry
from botcore.commerce.services import frozen_balance_query
from botcore.models import (
    NetworkHeartbeat,
    TelegramBot,
    TelegramBotButton,
    TelegramBotButtonPreset,
    TelegramGroup,
    TelegramGroupMember,
    TelegramUser,
    TronSubscription,
)
from botcore.private_notices.user_settings import (
    NotificationConflict, read_notification_settings, update_notification_settings,
)
from botcore.services.bark_device import (
    BarkNetworkDisabled, DeviceConflict, PrivateChatRequired, change_device, read_device,
)

# Preserve the component name used by the existing runtime event.
logger = logging.getLogger("botcore.views")

_OPERATOR_BOT_UPDATE_FIELDS = frozenset({
    "name", "enabled", "expected_updated_at", "welcome_enabled", "welcome_message",
    "reply_keyboard_visible", "inline_buttons_visible",
})


class _DirectoryBotSerializer(TelegramBotSerializer):
    class Meta(TelegramBotSerializer.Meta):
        fields = ("id", "name", "telegram_name", "username", "telegram_id")


class _OperatorTelegramBotSerializer(TelegramBotSerializer):
    class Meta(TelegramBotSerializer.Meta):
        fields = tuple(field for field in TelegramBotSerializer.Meta.fields if field not in {"token", "token_env_var"})


class TelegramBotViewSet(viewsets.ModelViewSet):
    backoffice_permissions = {
        "list": "bots.read", "retrieve": "bots.read", "partial_update": "bots.operate",
        "create": "bots.manage", "update": "bots.manage", "destroy": "bots.manage", "clone": "bots.manage",
    }
    queryset = TelegramBot.objects.annotate(
        button_count=Count("buttons", distinct=True), clone_count=Count("clones", distinct=True),
    ).order_by("name", "id")
    serializer_class = TelegramBotSerializer
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    filterset_fields = ["enabled"]
    search_fields = ["name", "telegram_name", "username", "telegram_id"]
    ordering_fields = ["name", "created_at", "updated_at"]

    def check_permissions(self, request):
        super().check_permissions(request)
        if is_directory_selection(request._request):
            if "directory.read" not in backoffice_request_capabilities(request._request):
                raise PermissionDenied("当前账号无权访问用户与群组。")
        elif self.action in {"create", "update", "partial_update"} and isinstance(request.data, dict):
            if not disabled_bot_fields(request._request).isdisjoint(request.data):
                raise PermissionDenied("请求包含已关闭模块的机器人设置。")

    def get_queryset(self):
        if is_directory_selection(self.request._request):
            return TelegramBot.objects.only(*_DirectoryBotSerializer.Meta.fields).order_by("name", "id")
        return super().get_queryset()

    def get_serializer_class(self):
        if is_directory_selection(self.request._request):
            return _DirectoryBotSerializer
        if "bots.manage" in backoffice_request_capabilities(self.request._request):
            return self.serializer_class
        return _OperatorTelegramBotSerializer

    def filter_queryset(self, queryset):
        if (
            not is_directory_selection(self.request._request)
            and "bots.manage" in backoffice_request_capabilities(self.request._request)
        ):
            self.search_fields = [*type(self).search_fields, "token_env_var"]
        return super().filter_queryset(queryset)

    def partial_update(self, request, *args, **kwargs):
        require_backoffice_fields(request, "bots.manage", _OPERATOR_BOT_UPDATE_FIELDS)
        return super().partial_update(request, *args, **kwargs)

    def perform_update(self, serializer: TelegramBotSerializer) -> None:
        enabled = serializer.validated_data.get("enabled")
        bot = serializer.save()
        if enabled is None:
            return

        bot_id = bot.pk
        state = "true" if enabled else "false"
        action_label = "启动" if enabled else "停止"
        transaction.on_commit(lambda: logger.info(
            "bot.enabled_saved bot_id=%s enabled=%s 已保存机器人%s配置。",
            bot_id, state, action_label,
        ))

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {"detail": "该机器人关联商城记录，无法删除。可以停用该机器人。"},
                status=status.HTTP_409_CONFLICT,
            )

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_button_bots(instance.pk)
        key = polling_key(instance.pk)
        super().perform_destroy(instance)
        NetworkHeartbeat.objects.filter(pk=key).delete()

    @action(detail=True, methods=["post"], url_path="clone")
    def clone(self, request, *args, **kwargs):
        source = self.get_object()
        if not source.clone_enabled:
            return Response(
                {"detail": "Cloning is disabled for this bot."},
                status=status.HTTP_403_FORBIDDEN,
            )
        requested_name = str(request.data.get("name", "")).strip()
        requested_env_var = str(request.data.get("token_env_var", "")).strip().upper()
        billing_plan = str(request.data.get("billing_plan", "standard")).strip() or "standard"
        if len(requested_name) > 128:
            raise serializers.ValidationError({"name": "Name must be 128 characters or fewer."})
        if requested_env_var and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", requested_env_var):
            raise serializers.ValidationError({"token_env_var": "Use an uppercase environment variable name."})
        if requested_env_var and TelegramBot.objects.filter(token_env_var=requested_env_var).exists():
            raise serializers.ValidationError({"token_env_var": "This environment variable name is already in use."})

        try:
            clone = clone_bot(
                source, requested_name=requested_name, requested_env_var=requested_env_var,
            )
        except ModelValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc

        data = TelegramBotSerializer(clone, context=self.get_serializer_context()).data
        # TODO: 接入真实计费系统后，由计费服务提供计划与状态。
        data["billing"] = {
            "status": "reserved",
            "plan": billing_plan,
            "provider": "billing-not-configured",
            "message": "Clone billing integration is reserved and not charged in this template.",
        }
        return Response(data, status=status.HTTP_201_CREATED)


class TelegramBotButtonViewSet(viewsets.ModelViewSet):
    backoffice_permissions = {
        "list": "buttons.read", "retrieve": "buttons.read", "create": "buttons.manage",
        "submenu_presets": "buttons.read",
        "update": "buttons.manage", "partial_update": "buttons.manage", "destroy": "buttons.manage",
    }
    queryset = TelegramBotButton.objects.select_related("bot", "parent")
    serializer_class = TelegramBotButtonSerializer
    filterset_fields = ["bot", "enabled", "placement"]
    search_fields = ["text", "url", "bot__name"]
    ordering_fields = ["row", "position", "created_at", "updated_at"]

    @action(detail=False, methods=["get"], url_path="submenu-presets")
    def submenu_presets(self, request):
        return Response(SUBMENU_PRESETS)

    def get_object(self):
        if self.action not in {"update", "partial_update", "destroy"}:
            return super().get_object()

        params = self.request.query_params
        conditions = TelegramBotButtonWriteQuery(data=params.dict())
        for field in conditions.fields:
            if len(params.getlist(field)) > 1:
                raise serializers.ValidationError({field: "请只传入一个值。"})
        conditions.is_valid(raise_exception=True)
        expected = conditions.validated_data

        # 写入按原归属比对。原机器人已删除时也应返回 404，避免筛选器先校验外键。
        self.filterset_fields = ["enabled", "placement"]
        button = super().get_object()
        if "bot" in expected and button.bot_id != expected["bot"]:
            raise NotFound()
        if "expected_updated_at" in expected and button.updated_at != expected["expected_updated_at"]:
            raise TelegramBotButtonConflict()
        return button

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_button_bots(instance.bot_id)
        update_current_button(instance, updated_at=F("updated_at"))
        try:
            super().perform_destroy(instance)
        except RestrictedError as exc:
            raise serializers.ValidationError({"detail": "请先移走或删除子按钮，再删除该按钮。"}) from exc


def _directory_bot_id(request) -> int | None:
    values = request.query_params.getlist("bot")
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", values[0]) or int(values[0]) >= 1 << 63:
        raise serializers.ValidationError({"bot": "请选择一个有效的机器人编号。"})
    return int(values[0])


class TelegramBotButtonPresetViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    backoffice_permissions = {"list": "buttons.read", "create": "buttons.manage"}
    serializer_class = TelegramBotButtonPresetSerializer
    filter_backends = []

    def get_queryset(self):
        bot_id = _directory_bot_id(self.request)
        if bot_id is None:
            raise serializers.ValidationError({"bot": "请选择一个机器人。"})
        return TelegramBotButtonPreset.objects.filter(bot_id=bot_id)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            preset, created = save_button_preset(**serializer.validated_data)
        except ModelValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc
        return Response(
            self.get_serializer(preset).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


def _bot_directory_rows(queryset, bot_id, *identity_fields):
    # 保留原目录主键，展示、筛选与排序统一读取该机器人的观察记录。
    return (
        queryset.filter(bots__bot_id=bot_id)
        .values("id", "telegram_id", "is_active", *identity_fields)
        .annotate(
            bot=F("bots__bot_id"), bot_name=F("bots__bot__name"),
            message_count=F("bots__message_count"),
            first_seen_at=F("bots__first_seen_at"), last_seen_at=F("bots__last_seen_at"),
        )
        .order_by("-last_seen_at", "id")
    )


def _wallet_balance(field: str | Subquery) -> Case:
    # 身份未绑定时余额未知。已绑定但尚无钱包的用户与私聊个人中心一样显示零。
    return Case(When(wallet_bot_id__gt=0, then=Coalesce(field, 0, output_field=BigIntegerField())))


@method_decorator(never_cache, name="dispatch")
class TelegramUserViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = "directory.read"
    queryset = TelegramUser.objects.all()
    serializer_class = TelegramUserSerializer
    filterset_fields = ["is_active", "is_bot", "language_code"]
    search_fields = ["telegram_id", "username", "first_name", "last_name"]
    ordering_fields = ["telegram_id", "first_seen_at", "last_seen_at", "message_count"]

    @action(
        detail=True, methods=["get", "patch"], url_path="bark-device", backoffice_permissions="settings.manage",
        parser_classes=[JSONParser], renderer_classes=[JSONRenderer], serializer_class=BarkDeviceUpdate,
    )
    @sensitive_variables()
    def bark_device(self, request, pk=None):
        if "bark" in request_disabled_modules(request._request):
            return Response({"detail": "Bark 通知模块已关闭。", "code": "module_disabled"}, status=403)
        can_edit = has_superuser_session(request._request) and request.user.is_staff
        if request.method == "PATCH" and not can_edit:
            raise PermissionDenied("请登录员工超级管理员账号后修改 Bark 设备。")
        bot_id = _directory_bot_id(request)
        if bot_id is None or set(request.query_params) != {"bot"}:
            raise serializers.ValidationError({"detail": "请仅指定一个机器人编号。"})
        if not re.fullmatch(r"[1-9][0-9]{0,18}", pk) or int(pk) >= 1 << 63:
            raise NotFound()
        try:
            if request.method == "PATCH":
                update = self.get_serializer(data=request.data)
                if not update.is_valid():
                    return Response({"detail": "请核对版本以及新的 Bark 设备密钥或官方链接。"}, status=400)
                device = change_device(bot_id, int(pk), operator_id=request.user.pk, **update.validated_data)
            else:
                device = read_device(bot_id, int(pk))
            return Response(device.public_data(can_edit=can_edit))
        except (TelegramBot.DoesNotExist, TelegramUser.DoesNotExist):
            raise NotFound("未找到可用的机器人或用户。") from None
        except PrivateChatRequired:
            return Response({"detail": "请先由本人私聊当前机器人。", "code": "private_chat_required"}, status=404)
        except DeviceConflict as error:
            return Response({"detail": str(error)}, status=409)
        except BarkNetworkDisabled:
            return Response({"detail": "服务端尚未开启 Bark 推送。"}, status=503)
        except DjangoPermissionDenied:
            raise PermissionDenied("当前账号或模块不允许修改 Bark 设备。") from None
        except (ParseError, ValueError):
            return Response({"detail": "请核对 Bark 设备请求格式。"}, status=400)
        except UnsupportedMediaType:
            return Response({"detail": "请使用 JSON 提交 Bark 设备设置。"}, status=415)
        except Exception as error:
            # 该入口可能持有原始密钥。未知错误仅记录类型，不让调试错误页输出请求和堆栈。
            code = getattr(error.__cause__, "sqlite_errorcode", None)
            if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return Response({"detail": "设备正在更新，请刷新后再试。"}, status=409)
            logger.error("bark.device_unavailable error_type=%s 无法读取或保存 Bark 设备。", type(error).__name__)
            return Response({"detail": "暂时无法处理 Bark 设备设置，请刷新核对。"}, status=503)

    @action(
        detail=True, methods=["get", "patch"], url_path="notification-settings",
        backoffice_permissions="settings.manage", parser_classes=[JSONParser], renderer_classes=[JSONRenderer],
        serializer_class=NotificationSettingsUpdate,
    )
    def notification_settings(self, request, pk=None):
        bot_id = _directory_bot_id(request)
        if bot_id is None:
            raise serializers.ValidationError({"detail": "请先选择机器人。"})
        if not re.fullmatch(r"[1-9][0-9]{0,18}", pk) or int(pk) >= 1 << 63:
            raise NotFound()
        try:
            if request.method == "PATCH":
                update = self.get_serializer(data=request.data)
                update.is_valid(raise_exception=True)
                if "bark_content" in update.validated_data and request_disabled_modules(request._request) & {
                    "bark", "accounts",
                }:
                    return Response(
                        {"detail": "Bark 或 Telegram 个人账号模块已关闭。", "code": "module_disabled"},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                settings = update_notification_settings(bot_id, int(pk), **update.validated_data)
            else:
                settings = read_notification_settings(bot_id, int(pk))
        except (TelegramBot.DoesNotExist, TelegramUser.DoesNotExist, TronSubscription.DoesNotExist):
            raise NotFound("未找到该机器人下的用户或订阅。") from None
        except ValueError as error:
            raise serializers.ValidationError({"detail": str(error)}) from error
        except NotificationConflict as error:
            return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
        except OperationalError as error:
            code = getattr(error.__cause__, "sqlite_errorcode", None)
            if not isinstance(code, int) or (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            return Response({"detail": "通知参数正在更新，请重新加载后再试。"}, status=status.HTTP_409_CONFLICT)
        return Response(notification_settings_data(settings))

    def get_queryset(self):
        bot_id = _directory_bot_id(self.request)
        users = super().get_queryset()
        if bot_id is None:
            return users
        rows = _bot_directory_rows(users, bot_id, "is_bot").annotate(
            username=Coalesce("bots__username", "username"),
            first_name=Coalesce("bots__first_name", "first_name"),
            last_name=Coalesce("bots__last_name", "last_name"),
            language_code=Coalesce("bots__language_code", "language_code"),
        )
        if (
            "commerce.orders" not in backoffice_request_capabilities(self.request._request)
            or "commerce" in request_disabled_modules(self.request._request)
        ):
            return rows
        # 只关联当前身份的钱包，避免切换令牌后展示历史余额或重复目录行。
        return rows.alias(
            wallet_bot_id=F("bots__bot__telegram_id"),
            wallet=FilteredRelation("shop_accounts", condition=Q(
                shop_accounts__bot_id=bot_id, shop_accounts__telegram_bot_id=F("wallet_bot_id"),
            )),
        ).annotate(
            trx_balance_sun=_wallet_balance("wallet__trx_balance_sun"),
            usdt_balance_sun=_wallet_balance("wallet__usdt_balance_sun"),
            trx_frozen_sun=_wallet_balance(frozen_balance_query("wallet__pk", ShopCurrency.TRX)),
            usdt_frozen_sun=_wallet_balance(frozen_balance_query("wallet__pk", ShopCurrency.USDT)),
            telegram_bot_id=F("wallet_bot_id"),
            private_identity=F("bots__private_telegram_bot_id"),
            latest_entry=Subquery(
                ShopLedgerEntry.objects.filter(account_id=OuterRef("wallet__pk")).order_by("-pk").values("pk")[:1],
            ),
        )


class TelegramGroupViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = "directory.read"
    queryset = TelegramGroup.objects.annotate(
        member_count=Count("members__user", distinct=True),
    ).order_by("-last_seen_at")
    serializer_class = TelegramGroupSerializer
    filterset_fields = ["is_active", "group_type"]
    search_fields = ["telegram_id", "title", "username"]
    ordering_fields = ["telegram_id", "first_seen_at", "last_seen_at", "message_count"]

    def get_queryset(self):
        bot_id = _directory_bot_id(self.request)
        if bot_id is None:
            return super().get_queryset()
        return _bot_directory_rows(TelegramGroup.objects.all(), bot_id).annotate(
            title=F("bots__title"), username=F("bots__username"), group_type=F("bots__group_type"),
            member_count=Count("members__user", filter=Q(members__bot_id=bot_id), distinct=True),
        )


class TelegramGroupMemberViewSet(viewsets.ReadOnlyModelViewSet):
    backoffice_permissions = "directory.read"
    queryset = TelegramGroupMember.objects.select_related("bot", "group", "user")
    serializer_class = TelegramGroupMemberSerializer
    filterset_fields = {
        "group": ["exact"],
        "group__telegram_id": ["exact"],
        "user": ["exact"],
        "user__telegram_id": ["exact"],
    }
    search_fields = [
        "group__telegram_id", "group_title", "user__telegram_id",
        "username", "first_name", "last_name",
    ]
    ordering_fields = ["first_spoke_at", "last_spoke_at", "message_count"]

    def get_queryset(self):
        bot_id = _directory_bot_id(self.request)
        members = super().get_queryset()
        if bot_id is None:
            return members.annotate(group_title=F("group__title"))
        return members.filter(bot_id=bot_id).alias(
            observed_group=FilteredRelation("group__bots", condition=Q(group__bots__bot_id=bot_id)),
        ).annotate(group_title=Coalesce("observed_group__title", "group__title"))
