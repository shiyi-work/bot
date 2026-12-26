import os
from unicodedata import category
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Coalesce
from django.utils import timezone

from botcore.commerce.models import (
    ShopAccount, ShopBalanceAdjustment, ShopLedgerEntry, ShopOrder, ShopProduct, ShopRechargeDraft, ShopSubscription,
)
from botcore.commerce.quotes import ShopQuote
from botcore.commerce.recharge_notifications import ShopRechargeNotification
from botcore.commerce.recharges import ShopReceivingAddress, ShopRechargeRequest
from botcore.crypto import decrypt_text, encrypt_text
from botcore.db_fields import ExactCharField, restrict_button_parent
from botcore.subscriptions.models import ProductPublication, SubscriptionService
from botcore.subscriptions.draft_models import ReminderDraft
from botcore.subscriptions.external_models import SubscriptionOperation
from botcore.subscriptions.group_models import SubscriptionGroup, SubscriptionGroupDigest, SubscriptionGroupNotice
from botcore.subscriptions.hold_models import SubscriptionHold, SubscriptionHoldEvent
from botcore.subscriptions.reminder_models import ReminderDelivery, ReminderPlan, ReminderSelection


DEFAULT_WELCOME_MESSAGE = "欢迎 {first_name} 加入 {group_title}！"


class TelegramBotQuerySet(models.QuerySet):
    def update(self, **kwargs):
        # 与停机在同一条 SQL 撤销旧轮询。普通热更新和重复开启保留原代际。
        if kwargs.get("enabled") is False:
            kwargs["polling_generation"] = uuid4()
        return super().update(**kwargs)


class TelegramBot(models.Model):
    objects = TelegramBotQuerySet.as_manager()
    name = models.CharField(max_length=128)
    telegram_name = models.CharField(max_length=128, null=True, blank=True, editable=False)
    username = models.CharField(max_length=64, blank=True)
    telegram_id = models.BigIntegerField(null=True, blank=True, unique=True)
    token_env_var = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_ciphertext = models.TextField(blank=True, editable=False)
    enabled = models.BooleanField(default=False)
    polling_generation = models.UUIDField(null=True, editable=False)
    welcome_enabled = models.BooleanField(default=True)
    welcome_message = models.TextField(default=DEFAULT_WELCOME_MESSAGE)
    reply_keyboard_visible = models.BooleanField(default=True, db_default=True)
    inline_buttons_visible = models.BooleanField(default=True, db_default=True)
    clone_enabled = models.BooleanField(default=True)
    tron_notification_retry_at = models.DateTimeField(null=True, blank=True, editable=False)
    private_support_retry_at = models.DateTimeField(null=True, blank=True, editable=False)
    cloned_from = models.ForeignKey(
        "self",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="clones",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]

    def save(self, *args, update_fields=None, **kwargs):
        if not self._state.adding and (update_fields is None or "enabled" in update_fields):
            if not self.enabled:
                self.polling_generation = uuid4()
                if update_fields is not None:
                    update_fields = {*update_fields, "polling_generation"}
            elif update_fields is None:
                # 管理站整行保存旧表单时不能写回已撤销的代际。
                update_fields = {
                    field.attname for field in self._meta.concrete_fields
                    if not field.primary_key and field.attname != "polling_generation" and field.attname in self.__dict__
                }
        return super().save(*args, update_fields=update_fields, **kwargs)

    @classmethod
    def load_default(cls):
        bot, _ = cls.objects.get_or_create(
            token_env_var="TELEGRAM_BOT_TOKEN",
            defaults={"name": "默认机器人"},
        )
        return bot

    def resolve_token(self) -> str:
        if self.token_ciphertext:
            return decrypt_text(self.token_ciphertext)
        if self.token_env_var:
            return os.getenv(self.token_env_var, "").strip()
        return ""

    def __str__(self) -> str:
        return self.name


class TelegramUpdateReceipt(models.Model):
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="update_receipts")
    telegram_bot_id = models.PositiveBigIntegerField(default=0)
    update_id = models.PositiveBigIntegerField()
    pending_replies = models.JSONField(default=list)
    send_lease_id = models.UUIDField(null=True)
    send_lease_until = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["bot", "created_at"], name="tg_update_bot_created_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "update_id"],
                name="unique_telegram_update_in_bot_stream",
            ),
        ]


class BotSupportSettings(models.Model):
    bot = models.OneToOneField(TelegramBot, on_delete=models.CASCADE, related_name="support_settings")
    telegram_bot_id = models.PositiveBigIntegerField()
    admin_chat_ids = models.JSONField(default=list)


class PrivateSupportTask(models.Model):
    class Kind(models.TextChoices):
        FORWARD = "forward", "转发用户消息"
        REPLY = "reply", "回复用户"
        LOOKUP = "lookup", "实时查询地址"
        NOTICE = "notice", "投递结果提示"

    class Status(models.TextChoices):
        PENDING = "pending", "待处理"
        SENT = "sent", "已发送"
        FAILED = "failed", "发送失败"
        CANCELLED = "cancelled", "已取消"

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="private_support_tasks")
    telegram_bot_id = models.PositiveBigIntegerField()
    # 任务可晚于更新回执完成。保留独立的回执编号，避免 Telegram 重用更新编号时串联任务。
    receipt_id = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=8, choices=Kind.choices)
    chat_id = models.PositiveBigIntegerField()
    actor_chat_id = models.PositiveBigIntegerField(default=0)
    source_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    target_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    payload = models.JSONField(default=dict)
    reference = models.UUIDField(default=uuid4, unique=True, editable=False)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_id = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    header_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "kind", "next_attempt_at"], name="private_support_due_idx"),
            # 转发与回复队列排除 lookup，不能用 kind 等值前缀定位下一项。
            models.Index(fields=["status", "next_attempt_at"], name="support_relay_due_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["receipt_id", "kind", "chat_id"], name="unique_private_support_receipt_destination",
            ),
        ]


class SupportReplyLink(models.Model):
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="support_reply_links")
    telegram_bot_id = models.PositiveBigIntegerField()
    admin_chat_id = models.PositiveBigIntegerField()
    admin_message_id = models.PositiveBigIntegerField()
    user_chat_id = models.PositiveBigIntegerField()
    user_message_id = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    forward_task = models.ForeignKey(PrivateSupportTask, on_delete=models.CASCADE, related_name="reply_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "admin_chat_id", "admin_message_id"], name="unique_support_reply_target",
            ),
        ]


class SupportReplyDraft(models.Model):
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="support_reply_drafts")
    telegram_bot_id = models.PositiveBigIntegerField()
    admin_chat_id = models.PositiveBigIntegerField()
    link = models.ForeignKey(SupportReplyLink, on_delete=models.CASCADE)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "admin_chat_id"], name="unique_support_reply_draft_owner",
            ),
        ]


class TelegramUser(models.Model):
    telegram_id = models.BigIntegerField(unique=True, db_index=True)
    username = models.CharField(max_length=64, blank=True)
    first_name = models.CharField(max_length=128, blank=True)
    last_name = models.CharField(max_length=128, blank=True)
    language_code = models.CharField(max_length=16, blank=True)
    is_bot = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    message_count = models.PositiveIntegerField(default=0)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_seen_at"]

    def __str__(self) -> str:
        return self.username or str(self.telegram_id)


class TelegramBotUser(models.Model):
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="users")
    user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE, related_name="bots")
    # 保留每台机器人最后一次看到的公开资料，空字符串代表用户已清空该字段。
    username = models.CharField(max_length=64, null=True, editable=False)
    first_name = models.CharField(max_length=128, null=True, editable=False)
    last_name = models.CharField(max_length=128, null=True, editable=False)
    language_code = models.CharField(max_length=16, null=True, editable=False)
    message_count = models.PositiveIntegerField(default=0)
    private_seen = models.BooleanField(default=False, editable=False)
    # 旧版 private_seen 还包含群组用户，只用实际私聊确认的机器人身份筛选群发对象。
    private_telegram_bot_id = models.PositiveBigIntegerField(null=True, editable=False)
    keyboard_digest = models.CharField(max_length=64, blank=True, default="", db_default="", editable=False)
    # 仅记录已确认下发的键盘。按钮删除后仍需让下次回复识别并刷新旧键盘。
    keyboard_parent_id = models.PositiveBigIntegerField(null=True, blank=True, editable=False)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_seen_at"]
        constraints = [
            models.UniqueConstraint(fields=["bot", "user"], name="unique_telegram_bot_user"),
        ]


class TelegramBroadcast(models.Model):
    """每次预览只允许提交一份正文。取消后仍保留批次以识别重放。"""

    request_id = models.UUIDField(unique=True, editable=False)
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="broadcasts")
    telegram_bot_id = models.PositiveBigIntegerField()
    # 为空表示原有群发。单人通知固定本地用户编号，实际 Telegram 目标仍由投递快照保存。
    private_user_id = models.BigIntegerField(null=True, editable=False)
    text = models.TextField(max_length=4096)
    created_at = models.DateTimeField(auto_now_add=True)
    cancelled_at = models.DateTimeField(null=True)
    retry_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-id"]


class BroadcastDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "待发送"
        SENDING = "sending", "发送中"
        SENT = "sent", "已发送"
        FAILED = "failed", "发送失败"
        UNKNOWN = "unknown", "结果未知"
        CANCELLED = "cancelled", "已取消"

    broadcast = models.ForeignKey(TelegramBroadcast, on_delete=models.CASCADE, related_name="deliveries")
    chat_id = models.PositiveBigIntegerField()
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    sending_until = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["broadcast", "chat_id"], name="unique_broadcast_recipient"),
            models.CheckConstraint(condition=models.Q(chat_id__gt=0), name="valid_broadcast_recipient"),
        ]
        indexes = [models.Index(fields=["status", "sending_until"], name="broadcast_pending_idx")]


class TelegramGroup(models.Model):
    class GroupType(models.TextChoices):
        GROUP = "group", "Group"
        SUPERGROUP = "supergroup", "Supergroup"
        CHANNEL = "channel", "Channel"

    telegram_id = models.BigIntegerField(unique=True, db_index=True)
    title = models.CharField(max_length=255, blank=True)
    username = models.CharField(max_length=64, blank=True)
    group_type = models.CharField(max_length=16, choices=GroupType.choices)
    is_active = models.BooleanField(default=True)
    message_count = models.PositiveIntegerField(default=0)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_seen_at"]

    def __str__(self) -> str:
        return self.title or str(self.telegram_id)


class TelegramBotGroup(models.Model):
    """记录机器人实际收到消息的群组，服务消息与匿名消息也计入群组。"""

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="groups")
    group = models.ForeignKey(TelegramGroup, on_delete=models.CASCADE, related_name="bots")
    title = models.CharField(max_length=255, blank=True)
    username = models.CharField(max_length=64, blank=True)
    group_type = models.CharField(max_length=16, choices=TelegramGroup.GroupType.choices)
    message_count = models.PositiveIntegerField(default=0)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-last_seen_at"]
        constraints = [
            models.UniqueConstraint(fields=["bot", "group"], name="unique_telegram_bot_group"),
        ]


class TelegramGroupMember(models.Model):
    bot = models.ForeignKey(
        TelegramBot,
        on_delete=models.CASCADE,
        related_name="group_members",
    )
    group = models.ForeignKey(TelegramGroup, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE, related_name="group_memberships")
    username = models.CharField(max_length=64, blank=True)
    first_name = models.CharField(max_length=128, blank=True)
    last_name = models.CharField(max_length=128, blank=True)
    message_count = models.PositiveIntegerField(default=0)
    first_spoke_at = models.DateTimeField(auto_now_add=True)
    last_spoke_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_spoke_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "group", "user"],
                name="unique_telegram_bot_group_member",
            ),
        ]
        indexes = [
            models.Index(fields=["group", "last_spoke_at"], name="tg_member_group_last_idx"),
            models.Index(fields=["user", "last_spoke_at"], name="tg_member_user_last_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.group} / {self.user}"


class TelegramLoginAccount(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CODE_SENT = "code_sent", "Code sent"
        PASSWORD_REQUIRED = "password_required", "Password required"
        LOGGED_IN = "logged_in", "Logged in"
        SESSION_EXPIRED = "session_expired", "Session expired"
        ERROR = "error", "Error"

    label = models.CharField(max_length=128)
    phone = models.CharField(max_length=32, unique=True)
    telegram_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    username = models.CharField(max_length=64, blank=True)
    first_name = models.CharField(max_length=128, blank=True)
    last_name = models.CharField(max_length=128, blank=True)
    status = models.CharField(max_length=32, choices=Status.choices, default=Status.PENDING)
    phone_code_hash = models.TextField(blank=True)
    session_string = models.TextField(blank=True)
    login_attempt_id = models.CharField(max_length=32, blank=True)
    login_attempt_started_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(phone=""),
                name="telegram_login_account_phone_not_blank",
            ),
        ]

    @property
    def phone_code_hash_plain(self) -> str:
        return decrypt_text(self.phone_code_hash)

    @property
    def session_string_plain(self) -> str:
        return decrypt_text(self.session_string)

    def save(self, *args, **kwargs):
        self.phone_code_hash = encrypt_text(self.phone_code_hash)
        self.session_string = encrypt_text(self.session_string)
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.label


class BarkBinding(models.Model):
    """用户在一台机器人下的个人设备。换绑或暂停后，旧任务不能改投新设备。"""

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE)
    telegram_bot_id = models.PositiveBigIntegerField()
    user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE)
    device_key = models.TextField(editable=False)
    version = models.UUIDField(default=uuid4, unique=True, editable=False)
    enabled = models.BooleanField(default=True)
    enabled_since = models.DateTimeField(default=timezone.now)
    private_account = models.OneToOneField(
        TelegramLoginAccount, null=True, on_delete=models.SET_NULL, related_name="bark_binding",
    )
    private_since = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["bot", "telegram_bot_id", "user"], name="unique_bark_owner"),
            models.CheckConstraint(condition=models.Q(telegram_bot_id__gt=0), name="valid_bark_bot_identity"),
        ]

    def save(self, *args, **kwargs):
        self.device_key = encrypt_text(self.device_key)
        return super().save(*args, **kwargs)


class BarkSetupDraft(models.Model):
    """记录按钮打开后的短期 Bark 密钥输入状态。"""

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="bark_setup_drafts")
    telegram_bot_id = models.PositiveBigIntegerField()
    user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE, related_name="bark_setup_drafts")
    revision = models.UUIDField(default=uuid4, unique=True, editable=False)
    activated = models.BooleanField(default=False)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "user"], name="unique_bark_setup_draft_owner",
            ),
            models.CheckConstraint(condition=models.Q(telegram_bot_id__gt=0), name="valid_bark_setup_bot_identity"),
        ]


class BarkPersonalNotice(models.Model):
    """默认仅记录去重和进度，授权的临时预览仅保存密文，投递结束即清空。"""

    binding = models.ForeignKey(BarkBinding, on_delete=models.CASCADE)
    version = models.UUIDField()
    message_id = models.PositiveBigIntegerField(null=True)
    private_preview = models.TextField(null=True, editable=False)
    received_at = models.DateTimeField(default=timezone.now, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, null=True, db_index=True)
    lease_id = models.UUIDField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["binding", "message_id"], name="unique_bark_private_message"),
        ]


class BotSettings(models.Model):
    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    telegram_api_id = models.CharField(max_length=32, blank=True)
    telegram_api_hash = models.TextField(blank=True)
    tron_monitor_enabled = models.BooleanField(default=False)
    tron_api_url = models.URLField(default="https://api.trongrid.io", max_length=255)
    tron_api_key_env_var = models.CharField(max_length=64, default="TRONGRID_API_KEY")
    # 按项目配置要求以明文保存，严禁通过 API 返回。
    tron_api_key = models.TextField(blank=True, default="")
    tron_poll_interval = models.PositiveIntegerField(default=30)
    tron_default_energy_threshold = models.PositiveBigIntegerField(default=1, db_default=1)
    tron_default_bandwidth_threshold = models.PositiveBigIntegerField(default=1, db_default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Bot settings"

    @property
    def telegram_api_hash_plain(self) -> str:
        return decrypt_text(self.telegram_api_hash)

    def save(self, *args, **kwargs):
        self.telegram_api_hash = encrypt_text(self.telegram_api_hash)
        return super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(singleton_key=1)
        return obj

    def __str__(self) -> str:
        return "Bot settings"


class OperationLogSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    operation_log_enabled = models.BooleanField(default=True)
    tron_scan_log_enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="operation_log_settings_singleton"),
        ]


class OperationLog(models.Model):
    class Resource(models.TextChoices):
        BOTS = "bots", "机器人"
        BROADCASTS = "broadcasts", "消息群发"
        BOT_BUTTONS = "bot-buttons", "机器人按钮"
        TELEGRAM_ACCOUNTS = "telegram-accounts", "Telegram 账号"
        TRON_ADDRESSES = "tron-addresses", "TRON 地址"
        SHOP_PRODUCTS = "shop-products", "商城商品"
        SHOP_BALANCES = "shop-balances", "余额调整"
        SETTINGS = "settings", "运行设置"
        MODULES = "modules", "模块管理"
        AWS_ACCOUNTS = "aws-accounts", "AWS 账号"
        LIGHTSAIL = "lightsail", "AWS 光帆"
        STAFF = "staff", "员工与权限"

    class Action(models.TextChoices):
        CREATE = "create", "创建"
        UPDATE = "update", "更新"
        DELETE = "delete", "删除"
        CLONE = "clone", "克隆"
        CANCEL = "cancel", "取消"
        LOGIN_START = "login_start", "发起登录"
        LOGIN_CODE = "login_code", "提交验证码"
        LOGIN_PASSWORD = "login_password", "提交二级密码"
        CHECK = "check", "检查"
        INSTANCE_ACTION = "instance_action", "实例操作"
        UPDATE_SETTINGS = "update_settings", "更新设置"

    resource = models.CharField(max_length=20, choices=Resource.choices)
    action = models.CharField(max_length=20, choices=Action.choices)
    status_code = models.PositiveSmallIntegerField()
    duration_ms = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class TelegramBotButtonPreset(models.Model):
    """按机器人保存可复用的入口内容，放置后每个按钮独立编辑。"""

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="button_presets")
    text = ExactCharField(max_length=64)
    callback_text = models.TextField("回调文案", max_length=4096, blank=True, default="")
    url = models.URLField(max_length=500, blank=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["bot", "text"], name="unique_bot_button_preset_text"),
        ]

    @staticmethod
    def clean_content(text: str, url: str) -> str:
        text = text.strip() if isinstance(text, str) else ""
        if not text or any(category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in text):
            raise ValidationError({"text": "预设按钮文字应为单行文本。"})
        if url and not url.lower().startswith(("https://", "http://")):
            raise ValidationError({"url": "请输入 HTTP 或 HTTPS 链接。"})
        return text

    def clean(self) -> None:
        self.text = self.clean_content(self.text, self.url)
        self.callback_text = TelegramBotButton.clean_callback_text(
            self.callback_text, module=TelegramBotButton.Module.PRESET, placement=TelegramBotButton.Placement.INLINE,
        )

    def __str__(self) -> str:
        return f"#{self.bot_id} · {self.text}"


class TelegramBotButton(models.Model):
    CALLBACK_CONTENT = "{content}"
    BACK_TEXT = "↩️ 返回上级"

    class Placement(models.TextChoices):
        INLINE = "inline", "消息按钮"
        KEYBOARD = "keyboard", "底部键盘"

    class Module(models.TextChoices):
        MENU = "menu", "自定义菜单"
        PRESET = "preset", "自定义预设"
        TRON_MONITOR = "tron_monitor", "TRON 地址监控"
        TRON_TRANSFER = "tron_transfer", "转账监听"
        TRON_RESOURCE = "tron_resource", "资源监听"
        TRON_GRAM = "tron_gram", "gram地址监听"
        TRON_PRICE_888 = "tron_price_888", "888价格监听"
        TRON_THRESHOLD = "tron_threshold", "监听阈值设置"
        TRON_ADDRESSES = "tron_addresses", "地址管理"
        TRON_BARK = "tron_bark", "Bark 通知"
        PRICE_888_FLOOR = "price_888_floor", "地板价"
        PRICE_888_RATE = "price_888_rate", "汇率"
        PRICE_888_MINE = "price_888_mine", "我的监控"
        NOTIFICATIONS = "notifications", "通知管理"
        USDT_PRICE = "usdt_price", "实时 U 价"
        USER_ID = "user_id", "查询用户 ID"
        GROUP_ID = "group_id", "查询群组 ID"
        CHANNEL_ID = "channel_id", "查询频道 ID"
        PROFILE = "profile", "个人中心"
        RECHARGE = "recharge", "充值"
        BALANCE = "balance", "余额明细"
        ORDERS = "orders", "我的订单"
        SHOP = "shop", "商城"
        WELCOME = "welcome", "欢迎消息"
        CLONE = "clone", "机器人克隆"

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="buttons")
    preset = models.ForeignKey(
        TelegramBotButtonPreset, verbose_name="预设入口", on_delete=models.RESTRICT,
        related_name="buttons", blank=True, null=True,
    )
    # MySQL 对自引用外键逐行检查，整台机器人删除时无法保证先删除叶子。
    # 同一机器人内的写入加锁校验层级，仅允许随整棵子树一同删除。
    parent = models.ForeignKey(
        "self", verbose_name="上级键盘或按钮", on_delete=restrict_button_parent, related_name="children",
        blank=True, null=True, db_constraint=False,
    )
    text = ExactCharField(max_length=64)
    callback_text = models.TextField("回调文案", max_length=4096, blank=True, default="", db_default="")
    submenu = models.JSONField("预设按钮", blank=True, default=dict, db_default={})
    url = models.URLField(max_length=500, blank=True)
    module = models.CharField(max_length=16, choices=Module.choices, blank=True, default="")
    placement = models.CharField(max_length=8, choices=Placement.choices, default=Placement.INLINE)
    row = models.PositiveSmallIntegerField(default=1)
    position = models.PositiveSmallIntegerField(default=1)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["row", "position", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(module="preset", preset__isnull=False)
                | (~models.Q(module="preset") & models.Q(preset__isnull=True)),
                name="telegram_button_preset_matches_module",
            ),
            models.UniqueConstraint(
                # 两种数据库均允许多个 NULL。把 /start 映射到保留的 0，一级按钮也受唯一约束。
                "bot", Coalesce("parent", 0, output_field=models.BigIntegerField()), "placement", "row", "position",
                name="unique_telegram_bot_menu_slot",
                violation_error_message="同一上级下该显示位置的行列已被使用。",
            ),
            models.UniqueConstraint(
                "bot",
                models.Case(models.When(enabled=True, placement="keyboard", then=models.F("text"))),
                name="unique_enabled_telegram_bot_keyboard_text",
            ),
        ]

    @property
    def parent_text(self) -> str:
        return self.parent.text if self.parent_id is not None else "/start"

    @classmethod
    def parent_choices(cls):
        return cls.objects.filter(
            models.Q(url="") | models.Q(module=cls.Module.PRESET),
            module__in=cls.Module.values, placement__in=cls.Placement.values,
        )

    def resolve_preset(self) -> TelegramBotButtonPreset | None:
        if self.module != self.Module.PRESET:
            if self.preset_id is not None:
                raise ValidationError({"preset": "仅自定义预设按钮可选择预设入口。"})
            return None
        preset = TelegramBotButtonPreset.objects.filter(pk=self.preset_id, bot_id=self.bot_id).first()
        if preset is None:
            raise ValidationError({"preset": "请选择当前机器人已保存的预设入口。"})
        return preset

    def clean_parent(self) -> None:
        """一次读取候选上级关系，检查整条路径，避免深层菜单逐级查询。"""
        if self.pk:
            if self.children.exclude(bot_id=self.bot_id).exists():
                raise ValidationError({"bot": "请先移走或删除子按钮，再更换机器人。"})
            if not self.module and self.children.exists():
                raise ValidationError({"module": "请先移走或删除子按钮，再改为链接。"})
        if self.parent_id is None:
            return
        if self.placement == self.Placement.KEYBOARD and self.text == self.BACK_TEXT:
            raise ValidationError({"text": f"下级键盘的「{self.BACK_TEXT}」已用于返回上级。"})
        parents = dict(
            self.parent_choices().filter(bot_id=self.bot_id).order_by().values_list("pk", "parent_id")
        )
        ancestor = self.parent_id
        seen = {self.pk}
        while ancestor is not None:
            if ancestor in seen:
                raise ValidationError({"parent": "不能选择自己或下级按钮作为上级。"})
            if ancestor not in parents:
                raise ValidationError({"parent": "请选择当前机器人下的非链接按钮或 /start。"})
            seen.add(ancestor)
            ancestor = parents[ancestor]

    @classmethod
    def clean_callback_text(cls, value: str, *, module: str, placement: str) -> str:
        """管理后台和接口使用相同的文案长度、占位符及按钮目标校验。"""
        # 地址查询依赖机器人设置模型，待模型加载完成后再复用消息长度计算。
        from botcore.tron.address_lookup import TELEGRAM_TEXT_LIMIT, telegram_text_length

        if not isinstance(value, str):
            raise ValidationError({"callback_text": "请输入有效的回调文案。"})
        text = value.strip()
        if text and not module and placement == cls.Placement.INLINE:
            raise ValidationError({"callback_text": "链接消息按钮直接打开网址，不能设置回调文案。"})
        try:
            length = telegram_text_length(text)
        except UnicodeEncodeError:
            raise ValidationError({"callback_text": "回调文案包含无效字符。"}) from None
        if length > TELEGRAM_TEXT_LIMIT:
            raise ValidationError({"callback_text": f"回调文案不能超过 {TELEGRAM_TEXT_LIMIT} 个 UTF-16 代码单元。"})
        if text.count(cls.CALLBACK_CONTENT) > 1:
            raise ValidationError({"callback_text": f"回调文案最多可使用一次 {cls.CALLBACK_CONTENT}。"})
        return text

    def clean(self) -> None:
        """校验按钮目标、回调文案、预设按钮及底部键盘文字。"""
        from botcore.bot.button_presets import clean_submenu

        if self.resolve_preset() is not None:
            self.text = TelegramBotButtonPreset.clean_content(self.text, self.url)
        elif bool(self.url) == bool(self.module):
            raise ValidationError({"url": "Choose exactly one button destination."})
        self.clean_parent()
        self.callback_text = self.clean_callback_text(
            self.callback_text, module=self.module, placement=self.placement,
        )
        self.submenu = clean_submenu(self.module, self.submenu if self.submenu is not None else {})
        if (
            self.placement == self.Placement.KEYBOARD
            and isinstance(self.text, str)
            and self.text.lstrip().startswith("/")
        ):
            raise ValidationError({"text": "底部键盘文字不能以 / 开头。"})

    def __str__(self) -> str:
        return f"{self.bot}: {self.text}"


class TelegramModuleClone(models.Model):
    """记录每个请求者通过模块为源机器人创建的唯一副本。"""

    source = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="module_clone_requests")
    telegram_user_id = models.PositiveBigIntegerField()
    clone = models.OneToOneField(TelegramBot, on_delete=models.CASCADE, related_name="module_clone_request")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "telegram_user_id"], name="unique_telegram_module_clone_request",
            ),
        ]


class TronAddress(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        OK = "ok", "OK"
        ERROR = "error", "Error"

    address = ExactCharField(max_length=34, unique=True, db_index=True)
    label = models.CharField(max_length=128, blank=True)
    enabled = models.BooleanField(default=True)
    admin_managed = models.BooleanField(default=True, editable=False)
    monitoring_generation = models.PositiveIntegerField(default=0, db_default=0, editable=False)
    balance_sun = models.BigIntegerField(default=0)
    usdt_balance_sun = models.BigIntegerField(default=0)
    resource_snapshot = models.JSONField(default=dict, blank=True)
    permission_snapshot = models.JSONField(default=dict, blank=True)
    last_transaction_id = models.CharField(max_length=128, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    last_error = models.TextField(blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    resource_sampled_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.label or self.address


class TronFreezeSettings(models.Model):
    """外部预警源默认关闭。绑定个人账号时保留身份，禁止换号后自动接管。"""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    version = models.UUIDField(default=uuid4, editable=False)
    pending_enabled = models.BooleanField(default=False)
    pending_since = models.DateTimeField(null=True)
    sentinel_account = models.ForeignKey(TelegramLoginAccount, null=True, on_delete=models.SET_NULL)
    sentinel_telegram_id = models.PositiveBigIntegerField(null=True)
    sentinel_since = models.DateTimeField(null=True)
    # 仅记录 Redis 未确认的限流期限，换绑时保留各 Telegram 身份的独立等待时间。
    sentinel_retry_pending = models.TextField(null=True, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="single_freeze_configuration"),
        ]


class TronFreezeBroadcast(models.Model):
    """仅对指定机器人、群组与公开地址广播。删除绑定后旧任务不再投递。"""

    address = models.ForeignKey(TronAddress, on_delete=models.CASCADE, related_name="freeze_broadcasts")
    bot_group = models.ForeignKey(TelegramBotGroup, on_delete=models.CASCADE, related_name="freeze_broadcasts")
    telegram_bot_id = models.PositiveBigIntegerField()
    chat_id = models.BigIntegerField()
    address_value = ExactCharField(max_length=34)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["address", "bot_group"], name="unique_freeze_broadcast"),
            models.CheckConstraint(
                condition=models.Q(telegram_bot_id__gt=0, chat_id__lt=0), name="valid_freeze_broadcast_ids",
            ),
        ]


class TronSubscription(models.Model):
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="tron_subscriptions")
    telegram_bot_id = models.PositiveBigIntegerField()
    user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE, related_name="tron_subscriptions")
    address = models.ForeignKey(TronAddress, on_delete=models.CASCADE, related_name="subscriptions")
    remark = models.CharField(max_length=80, blank=True, default="")
    incoming_only = models.BooleanField(default=False)
    transfer_started_at = models.DateTimeField(null=True, blank=True)
    resource_started_at = models.DateTimeField(null=True, blank=True)
    usdt_threshold_sun = models.PositiveBigIntegerField(default=1_000_000)
    trx_threshold_sun = models.PositiveBigIntegerField(default=1_000_000)
    energy_threshold = models.PositiveBigIntegerField(default=1)
    bandwidth_threshold = models.PositiveBigIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "user", "address"], name="unique_tron_subscription_owner_address",
            ),
            models.CheckConstraint(
                condition=models.Q(telegram_bot_id__gt=0, usdt_threshold_sun__gt=0, trx_threshold_sun__gt=0),
                name="valid_tron_subscription_identity_amounts",
            ),
        ]


class Price888Watch(models.Model):
    """同一用户的两种号码和两个计价单位分别监控，互不覆盖。"""

    class Currency(models.TextChoices):
        TON = "TON", "TON"
        USD = "USD", "美元"

    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="price_888_watches")
    telegram_bot_id = models.PositiveBigIntegerField()
    user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE, related_name="price_888_watches")
    no_four = models.BooleanField(default=False)
    currency = models.CharField(max_length=3, choices=Currency.choices)
    threshold = models.DecimalField(max_digits=14, decimal_places=2)
    enabled = models.BooleanField(default=True)
    triggered = models.BooleanField(default=False)
    # 配置版本只随用户操作更新，采样和发送租约不会让用户刚打开的按钮失效。
    revision = models.UUIDField(default=uuid4, unique=True, editable=False)
    next_check_at = models.DateTimeField(default=timezone.now)
    lease_id = models.UUIDField(null=True)

    class Meta:
        indexes = [models.Index(fields=["enabled", "next_check_at"], name="price888_due_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "user", "no_four", "currency"], name="unique_price888_watch",
            ),
            models.CheckConstraint(
                condition=models.Q(telegram_bot_id__gt=0, threshold__gt=0, currency__in=["TON", "USD"]),
                name="valid_price888_watch",
            ),
        ]


class TronSubscriptionDraft(models.Model):
    bot = models.ForeignKey(TelegramBot, on_delete=models.CASCADE, related_name="tron_subscription_drafts")
    telegram_bot_id = models.PositiveBigIntegerField()
    telegram_user_id = models.PositiveBigIntegerField()
    # 仅通过私聊命令或关键词打开的 +888 阈值输入没有来源按钮。
    button = models.ForeignKey(TelegramBotButton, on_delete=models.CASCADE, null=True)
    # 原有草稿全部来自地址监控菜单。保存入口类型，改配按钮后不能沿用上次输入。
    button_module = models.CharField(max_length=16, default="tron_monitor", db_default="tron_monitor")
    action = models.CharField(max_length=20)
    expires_at = models.DateTimeField()
    subscription = models.ForeignKey(TronSubscription, null=True, blank=True, on_delete=models.CASCADE)
    metric = models.CharField(max_length=16, blank=True)
    nonce = models.UUIDField(default=uuid4, unique=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "telegram_user_id"], name="unique_tron_subscription_draft_owner",
            ),
            models.CheckConstraint(
                condition=models.Q(button__isnull=False) | models.Q(action="price_888", button_module=""),
                name="subscription_draft_source",
            ),
        ]


class TronNotification(models.Model):
    class Kind(models.TextChoices):
        TRANSFER = "transfer", "转账提醒"
        RESOURCE = "resource", "资源提醒"

    class Status(models.TextChoices):
        PENDING = "pending", "待发送"
        SENT = "sent", "已发送"
        FAILED = "failed", "发送失败"
        CANCELLED = "cancelled", "已取消"

    subscription = models.ForeignKey(TronSubscription, on_delete=models.CASCADE, related_name="notifications")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    source_id = models.PositiveBigIntegerField()
    observed_at = models.DateTimeField()
    text = models.TextField()
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_id = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["status", "next_attempt_at"], name="tron_notice_due_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["subscription", "kind", "source_id"], name="unique_tron_notice_subscription_event",
            ),
        ]


class TronBlockCursor(models.Model):
    network = models.CharField(max_length=32, unique=True, default="mainnet")
    next_block = models.BigIntegerField(default=0)
    last_scanned_block = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.network}: {self.next_block}"


class TronTransferEvent(models.Model):
    block_number = models.BigIntegerField(db_index=True)
    block_timestamp = models.DateTimeField(null=True, blank=True)
    tx_id = ExactCharField(max_length=128)
    event_index = models.PositiveIntegerField(default=0)
    currency = models.CharField(max_length=16)
    contract_address = ExactCharField(max_length=34, blank=True)
    from_address = ExactCharField(max_length=34)
    to_address = ExactCharField(max_length=34)
    amount_sun = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-block_number", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["tx_id", "event_index"], name="unique_tron_transfer_event"),
        ]

    def __str__(self) -> str:
        return f"{self.currency} {self.tx_id}"


class TronAlert(models.Model):
    class Type(models.TextChoices):
        RESOURCE_CHANGED = "resource_changed", "Resource changed"
        AUTHORIZATION_CHANGED = "authorization_changed", "Authorization changed"
        PERMISSION_CHANGED = "permission_changed", "Permission changed"
        TRC10_TRANSFER = "trc10_transfer", "TRC10 transfer"
        USDT_FREEZE_PROPOSED = "usdt_freeze_proposed", "USDT 冻结提案"
        USDT_FROZEN = "usdt_frozen", "USDT 已冻结"
        USDT_FREEZE_PENDING = "usdt_freeze_pending", "USDT 冻结调用待打包"
        USDT_FREEZE_SENTINEL = "usdt_freeze_sentinel", "TRONSentinel 冻结预警"
        USDT_FROZEN_SENTINEL = "usdt_frozen_sentinel", "TRONSentinel 报告已冻结"

    address = models.ForeignKey(TronAddress, on_delete=models.CASCADE, related_name="alerts")
    alert_type = models.CharField(max_length=32, choices=Type.choices, db_index=True)
    block_number = models.BigIntegerField(null=True, blank=True, db_index=True)
    block_timestamp = models.DateTimeField(null=True, blank=True)
    tx_id = ExactCharField(max_length=128, blank=True, db_index=True)
    event_index = models.PositiveIntegerField(default=0)
    previous_value = models.JSONField(default=dict, blank=True)
    current_value = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                "address", "alert_type", "event_index",
                models.Case(models.When(~models.Q(tx_id=""), then=models.F("tx_id"))),
                name="unique_tron_chain_alert",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_alert_type_display()}: {self.address}"


class ModuleSwitch(models.Model):
    """未设置的模块使用注册表默认值，首次编辑从版本 0 开始。"""

    key = models.CharField(max_length=40, primary_key=True)
    enabled = models.BooleanField()
    version = models.PositiveBigIntegerField(default=1)


class NetworkSwitch(models.Model):
    """网络许可。版本零仅用作并发锁，读操作继续继承原部署的默认值。"""

    key = models.CharField(max_length=40, primary_key=True)
    enabled = models.BooleanField()
    version = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


class NetworkOption(models.Model):
    """一组加密连接参数和一个并发版本，空配置也可显式覆盖旧环境。"""

    key = models.CharField(max_length=40, primary_key=True)
    ciphertext = models.TextField(editable=False)
    version = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


class NetworkHeartbeat(models.Model):
    """每个工作循环的最近观测。仅存固定状态码和时间，不保存响应、密钥或地址。"""

    key = models.CharField(max_length=40, primary_key=True)
    generation = models.CharField(max_length=64)
    state = models.CharField(max_length=16)
    reason = models.CharField(max_length=40, blank=True)
    heartbeat_at = models.DateTimeField()
    last_success_at = models.DateTimeField(null=True)
    last_error_at = models.DateTimeField(null=True)


class LightsailAccount(models.Model):
    name = models.CharField(max_length=80, unique=True)
    region = models.CharField(max_length=40)
    enabled = models.BooleanField(default=True)
    access_key_ciphertext = models.TextField(editable=False)
    secret_key_ciphertext = models.TextField(editable=False)
    access_key_hint = models.CharField(max_length=8, editable=False)
    version = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


class LightsailOperation(models.Model):
    """仅保存请求摘要和回执，删除凭据后仍能拒绝过期重放。"""

    request_id = models.UUIDField(primary_key=True)
    fingerprint = models.CharField(max_length=64)
    active_target = models.CharField(max_length=64, unique=True, null=True)
    reserved_until = models.DateTimeField()
    operation_id = models.CharField(max_length=128, blank=True)
    status = models.CharField(max_length=32, blank=True)
