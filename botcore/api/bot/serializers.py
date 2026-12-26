import re
from copy import copy
from datetime import timedelta

from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound

from botcore.api.recharges import AmountField
from botcore.api.telegram_ids import TelegramIdField
from botcore.bot.admin_operations import lock_button_bots
from botcore.bot.button_presets import clean_submenu, submenu_presets
from botcore.bot.polling_status import polling_statuses
from botcore.bot.transport import is_valid_update_id, telegram_bot_id_from_token
from botcore.commerce.adjustments import wallet_version
from botcore.commerce.services import ShopOwner, format_sun
from botcore.crypto import encrypt_text
from botcore.models import (
    TelegramBot,
    TelegramBotButton,
    TelegramBotButtonPreset,
    TelegramGroup,
    TelegramGroupMember,
    TelegramUser,
)


class TelegramBotConflict(APIException):
    status_code = 409
    default_detail = "机器人配置已变更，请刷新后核对再保存。"
    default_code = "bot_conflict"


class TelegramBotListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        if "runtime_state" in self.child.fields:
            data = list(data.all() if isinstance(data, models.Manager) else data)
            self.child.load_observations(data)
        return super().to_representation(data)


class TelegramBotSerializer(serializers.ModelSerializer):
    _token_pattern = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
    serializer_field_mapping = {
        **serializers.ModelSerializer.serializer_field_mapping,
        models.BigIntegerField: TelegramIdField,
    }
    token = serializers.CharField(
        source="token_ciphertext", write_only=True, required=False, allow_blank=True,
        max_length=256,
    )
    expected_updated_at = serializers.DateTimeField(
        write_only=True, required=False, input_formats=("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"),
    )
    credential_configured = serializers.SerializerMethodField()
    credential_source = serializers.SerializerMethodField()
    button_count = serializers.SerializerMethodField()
    clone_count = serializers.SerializerMethodField()
    cloned_from = serializers.PrimaryKeyRelatedField(read_only=True)
    runtime_state = serializers.SerializerMethodField()
    runtime_blocking_reason = serializers.SerializerMethodField()
    runtime_checked_at = serializers.SerializerMethodField()

    class Meta:
        model = TelegramBot
        list_serializer_class = TelegramBotListSerializer
        fields = [
            "id", "name", "telegram_name", "username", "telegram_id", "token_env_var", "token", "enabled",
            "welcome_enabled", "welcome_message", "reply_keyboard_visible", "inline_buttons_visible",
            "clone_enabled", "credential_configured",
            "credential_source", "button_count",
            "clone_count", "cloned_from", "runtime_state", "runtime_blocking_reason",
            "runtime_checked_at", "created_at", "updated_at", "expected_updated_at",
        ]
        read_only_fields = ["telegram_name", "created_at", "updated_at"]

    def load_observations(self, bots):
        # 同一条响应只解析一次，序列化器仅保留是否可用，绝不保留明文。
        self.configured = {bot.pk: bool(bot.resolve_token()) for bot in bots}
        self.observations = polling_statuses(bots, configured=self.configured)

    def get_credential_configured(self, obj):
        if not hasattr(self, "configured"):
            self.load_observations([obj])
        return self.configured[obj.pk]

    def get_credential_source(self, obj):
        if obj.token_ciphertext:
            return "stored"
        if self.get_credential_configured(obj):
            return "environment"
        return None

    def get_button_count(self, obj):
        if hasattr(obj, "button_count"):
            return obj.button_count
        return obj.buttons.count()

    def get_clone_count(self, obj):
        if hasattr(obj, "clone_count"):
            return obj.clone_count
        return obj.clones.count()

    def _runtime_observation(self, obj):
        if not hasattr(self, "observations"):
            self.load_observations([obj])
        return self.observations[obj.pk]

    def get_runtime_state(self, obj):
        return self._runtime_observation(obj).state

    def get_runtime_blocking_reason(self, obj):
        return self._runtime_observation(obj).reason

    def get_runtime_checked_at(self, obj):
        value = self._runtime_observation(obj).checked_at
        return value.isoformat() if value else None

    def validate_expected_updated_at(self, value):
        if self.instance is None:
            raise serializers.ValidationError("新增机器人无需提供旧版本。")
        return value

    @transaction.atomic
    def update(self, instance, validated_data):
        expected = validated_data.pop("expected_updated_at", None)
        other_bots = None
        if (
            instance.cloned_from_id
            and validated_data.get("enabled") is not False
            and {"enabled", "token_ciphertext", "token_env_var"} & validated_data.keys()
        ):
            # 密文无法直接查重。按固定顺序锁定配置，使用最新记录合并本次修改，避免并发启用同一身份。
            other_bots = TelegramBot.objects.select_for_update().order_by("pk").in_bulk()
            instance = other_bots.pop(instance.pk, None)
            if instance is None:
                raise NotFound()
        if expected is not None and expected != instance.updated_at:
            raise TelegramBotConflict()
        for field, value in validated_data.items():
            setattr(instance, field, value)
        if other_bots is not None and instance.enabled:
            self._check_clone_identity(instance, other_bots.values())
        if expected is None:
            instance.save(update_fields=[*validated_data, "updated_at"])
        else:
            # 将版本与写入放入同一条语句，避免校验后另一页已撤销令牌或停止机器人。
            version = max(timezone.now(), instance.updated_at + timedelta(microseconds=1))
            if not TelegramBot.objects.filter(pk=instance.pk, updated_at=expected).update(
                **validated_data, updated_at=version,
            ):
                raise TelegramBotConflict()
        instance.refresh_from_db()
        return instance

    def _check_clone_identity(self, instance, other_bots):
        token = instance.resolve_token()
        bot_id = telegram_bot_id_from_token(token)
        if not bot_id or not self._token_pattern.fullmatch(token):
            raise serializers.ValidationError({"detail": "启用副本前，请先为它配置独立有效的机器人令牌。"})
        if any(
            bot_id == other.telegram_id or bot_id == telegram_bot_id_from_token(other.resolve_token())
            for other in other_bots
        ):
            raise serializers.ValidationError({
                "detail": "该令牌对应的 Telegram 机器人已在后台配置，请为副本使用其他机器人的令牌。",
            })

    def validate_token(self, value):
        if value and not self._token_pattern.fullmatch(value):
            raise serializers.ValidationError("Enter a valid Telegram bot token.")
        return encrypt_text(value)

    def validate_token_env_var(self, value):
        if not value:
            return None
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", value):
            raise serializers.ValidationError("Use an uppercase environment variable name, for example BOT_MAIN_TOKEN.")
        return value


class TelegramBotButtonConflict(APIException):
    status_code = 409
    default_detail = "按钮配置已变更，请刷新后重试。"
    default_code = "button_conflict"


class TelegramBotButtonWriteQuery(serializers.Serializer):
    bot = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    expected_updated_at = serializers.DateTimeField(
        required=False, input_formats=("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"),
    )


def update_current_button(button: TelegramBotButton, **changes) -> None:
    """把归属和版本放入同一条写语句，避免校验后再发生的移交或编辑。"""
    scope = TelegramBotButton.objects.filter(pk=button.pk, bot_id=button.bot_id)
    if not scope.filter(updated_at=button.updated_at).update(**changes):
        if not scope.exists():
            raise NotFound()
        raise TelegramBotButtonConflict()


class TelegramBotButtonPresetSerializer(serializers.ModelSerializer):
    bot = serializers.PrimaryKeyRelatedField(
        queryset=TelegramBot.objects.all(), pk_field=serializers.IntegerField(min_value=1, max_value=2**63 - 1),
    )

    class Meta:
        model = TelegramBotButtonPreset
        fields = ["id", "bot", "text", "callback_text", "url"]
        # 同名重放在写事务里比对内容，允许客户端在响应丢失后安全重试。
        validators = []

    def validate(self, attrs):
        preset = TelegramBotButtonPreset(**attrs)
        preset.clean()
        return {**attrs, "text": preset.text, "callback_text": preset.callback_text, "url": preset.url}


class TelegramBotButtonSerializer(serializers.ModelSerializer):
    bot_name = serializers.CharField(source="bot.name", read_only=True)
    parent = serializers.IntegerField(
        source="parent_id", required=False, allow_null=True, min_value=1, max_value=2**63 - 1,
    )
    parent_text = serializers.CharField(read_only=True)
    preset = serializers.IntegerField(
        source="preset_id", required=False, allow_null=True, min_value=1, max_value=2**63 - 1,
    )
    placement_label = serializers.CharField(source="get_placement_display", read_only=True)
    submenu_presets = serializers.SerializerMethodField()

    class Meta:
        model = TelegramBotButton
        fields = [
            "id", "bot", "bot_name", "parent", "parent_text", "preset", "text", "callback_text", "url", "module",
            "placement", "placement_label",
            "row", "position", "enabled", "submenu", "submenu_presets", "created_at", "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]
        extra_kwargs = {"text": {"required": False}}
        validators = []

    def get_submenu_presets(self, button):
        return submenu_presets(button.module, button.submenu)

    def validate(self, attrs):
        """合并原值与更新值后校验按钮目标。"""
        button = self.instance or TelegramBotButton()
        module = attrs.get("module", button.module)
        if module != TelegramBotButton.Module.PRESET and button.preset_id:
            attrs.setdefault("preset_id", None)
        preset = self._candidate(attrs).resolve_preset()
        if preset is not None and preset.pk != button.preset_id:
            # 只在新选预设时带入默认值，编辑其他字段不覆盖已有快照。
            attrs.setdefault("text", preset.text)
            attrs.setdefault("callback_text", preset.callback_text)
            attrs.setdefault("url", preset.url)
        if preset is None and not self.partial and "text" not in attrs:
            raise serializers.ValidationError({"text": "请输入按钮文字。"})
        url = attrs.get("url", button.url)
        if preset is not None:
            TelegramBotButtonPreset.clean_content(attrs.get("text", button.text), url)
        elif module and url:
            raise serializers.ValidationError({"url": "Clear the URL when choosing a module."})
        if not module and not url:
            raise serializers.ValidationError({"url": "Enter a URL or choose a module."})
        placement = attrs.get("placement", button.placement)
        if "callback_text" in attrs:
            attrs["callback_text"] = TelegramBotButton.clean_callback_text(
                attrs["callback_text"], module=module, placement=placement,
            )
        elif not module and placement == TelegramBotButton.Placement.INLINE and button.callback_text:
            # 旧客户端将模块或键盘改为直接链接时，清除已无触发入口的回复。
            attrs["callback_text"] = ""
        if "submenu" in attrs:
            attrs["submenu"] = clean_submenu(module, attrs["submenu"])
        elif module != button.module and button.submenu:
            attrs["submenu"] = {}
        candidate = self._candidate(attrs)
        candidate.clean_parent()
        self._validate_layout(candidate)
        return attrs

    def _candidate(self, attrs):
        button = copy(self.instance) if self.instance is not None else TelegramBotButton()
        for field, value in attrs.items():
            setattr(button, field, value)
        return button

    @staticmethod
    def _validate_layout(button):
        is_keyboard = button.placement == TelegramBotButton.Placement.KEYBOARD
        if is_keyboard and button.text.lstrip().startswith("/"):
            raise serializers.ValidationError({"text": "底部键盘文字不能以 / 开头。"})

        buttons = TelegramBotButton.objects.filter(
            bot_id=button.bot_id, placement=button.placement,
        ).exclude(pk=button.pk)
        if buttons.filter(parent_id=button.parent_id, row=button.row, position=button.position).exists():
            raise serializers.ValidationError({"position": "同一上级下该显示位置的行列已被使用。"})
        if is_keyboard and button.enabled and buttons.filter(text=button.text, enabled=True).exists():
            raise serializers.ValidationError({"text": "该机器人已启用相同文字的底部键盘按钮。"})

    def save(self, **kwargs):
        candidate = self._candidate({**self.validated_data, **kwargs})
        bot_ids = {candidate.bot_id}
        if self.instance is not None:
            bot_ids.add(self.instance.bot_id)
        try:
            with transaction.atomic():
                if lock_button_bots(*bot_ids) != bot_ids:
                    raise NotFound()
                candidate.resolve_preset()
                # 从表单校验到保存期间，上级可能已被移交、改成链接、删除或挂到本按钮下。
                candidate.clean_parent()
                return super().save(**kwargs)
        except ModelValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc
        except IntegrityError:
            # 事务回滚后重新检查数据库，给并发占用返回对应的表单错误。
            self._validate_layout(candidate)
            raise

    def update(self, instance, validated_data):
        # 同一微秒内的连续保存或系统时钟回拨也需要产生新版本。
        version = max(timezone.now(), instance.updated_at + timedelta(microseconds=1))
        update_current_button(instance, **validated_data, updated_at=version)
        instance.refresh_from_db()
        return instance

    def validate_row(self, value):
        if not 1 <= value <= 20:
            raise serializers.ValidationError("Row must be between 1 and 20.")
        return value

    def validate_position(self, value):
        if not 1 <= value <= 8:
            raise serializers.ValidationError("Position must be between 1 and 8.")
        return value


class TelegramUserSerializer(serializers.ModelSerializer):
    bot = serializers.IntegerField(read_only=True)
    bot_name = serializers.CharField(read_only=True)
    telegram_id = TelegramIdField(read_only=True)
    display_name = serializers.SerializerMethodField()
    trx_balance = AmountField(source="trx_balance_sun", read_only=True)
    usdt_balance = AmountField(source="usdt_balance_sun", read_only=True)

    class Meta:
        model = TelegramUser
        fields = [
            "id", "bot", "bot_name", "telegram_id", "username", "first_name", "last_name", "display_name",
            "language_code", "is_bot", "is_active", "message_count", "first_seen_at", "last_seen_at",
            "trx_balance", "usdt_balance",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "trx_balance" not in data:
            return data
        for currency in ("trx", "usdt"):
            balance = instance[f"{currency}_balance_sun"]
            frozen = instance[f"{currency}_frozen_sun"]
            data[f"{currency}_frozen"] = format_sun(frozen) if frozen is not None else None
            data[f"{currency}_available"] = format_sun(balance - frozen) if balance is not None else None
        # 只有具备财务权限的单机器人目录带有这组注解。缺失身份时不签发可编辑版本。
        identity = instance["telegram_bot_id"]
        data["telegram_bot_id"] = str(identity) if is_valid_update_id(identity) else None
        data["balance_version"] = None
        if (
            data["telegram_bot_id"] and is_valid_update_id(instance["telegram_id"])
            and instance["is_active"] and not instance["is_bot"]
            and instance["private_identity"] in (None, identity)
        ):
            data["balance_version"] = wallet_version(
                ShopOwner(instance["bot"], identity, instance["telegram_id"]),
                instance["trx_balance_sun"], instance["usdt_balance_sun"], instance["latest_entry"],
                trx_frozen=instance["trx_frozen_sun"], usdt_frozen=instance["usdt_frozen_sun"],
            )
        return data

    def get_display_name(self, obj):
        profile = obj if isinstance(obj, dict) else vars(obj)
        name = " ".join(part for part in (profile["first_name"], profile["last_name"]) if part)
        return name or profile["username"] or str(profile["telegram_id"])


class TelegramGroupSerializer(serializers.ModelSerializer):
    bot = serializers.IntegerField(read_only=True)
    bot_name = serializers.CharField(read_only=True)
    telegram_id = TelegramIdField(read_only=True)
    member_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = TelegramGroup
        fields = [
            "id", "bot", "bot_name", "telegram_id", "title", "username", "group_type", "is_active",
            "message_count", "member_count", "first_seen_at", "last_seen_at",
        ]
        read_only_fields = fields


class TelegramGroupMemberSerializer(serializers.ModelSerializer):
    bot_name = serializers.CharField(source="bot.name", read_only=True, default="")
    group_telegram_id = TelegramIdField(source="group.telegram_id", read_only=True)
    group_title = serializers.CharField(read_only=True)
    telegram_user_id = TelegramIdField(source="user.telegram_id", read_only=True)

    class Meta:
        model = TelegramGroupMember
        fields = [
            "id", "bot", "bot_name", "group", "group_telegram_id", "group_title", "user", "telegram_user_id",
            "username", "first_name", "last_name", "message_count", "first_spoke_at", "last_spoke_at",
        ]
        read_only_fields = fields
