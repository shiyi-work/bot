"""内部管理群的配置、发送身份、汇总周期和投递凭据存放在业务数据库。"""

from uuid import uuid4

from django.db import models
from django.utils import timezone


class SubscriptionGroup(models.Model):
    """全实例共用一个管理群。换群后旧任务不能改投。"""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    chat_id = models.BigIntegerField(null=True)
    version = models.UUIDField(default=uuid4)
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(pk=1) & (models.Q(chat_id__lt=0) | models.Q(chat_id__isnull=True)),
                name="sub_group_single_chat",
            ),
        ]


class SubscriptionGroupDigest(models.Model):
    """管理员确认的机器人与群关系。换绑时独立换代，避免旧任务跨身份发送。"""

    bot = models.OneToOneField("botcore.TelegramBot", on_delete=models.CASCADE, related_name="+")
    telegram_bot_id = models.PositiveBigIntegerField()
    bot_group = models.ForeignKey("botcore.TelegramBotGroup", on_delete=models.CASCADE, related_name="+")
    binding = models.UUIDField(default=uuid4)
    bound_at = models.DateTimeField(default=timezone.now)
    next_summary_at = models.DateTimeField(null=True)
    retry_at = models.DateTimeField(null=True)


class SubscriptionGroupNotice(models.Model):
    """唯一事件键保留去重证据，发送中的回执超时只允许进入结果未知。"""

    class Kind(models.TextChoices):
        TEST = "test", "测试"
        INITIAL = "initial", "转人工"
        HOUR = "hour", "满一小时"
        SUMMARY = "summary", "每日报告"

    class Status(models.TextChoices):
        PENDING = "pending", "待发"
        SENDING = "sending", "发送中"
        SENT = "sent", "已受理"
        FAILED = "failed", "失败"
        UNKNOWN = "unknown", "结果未知"
        CANCELLED = "cancelled", "已取消"

    event_key = models.CharField(max_length=128, unique=True)
    request_id = models.UUIDField(default=uuid4, unique=True)
    bot = models.ForeignKey("botcore.TelegramBot", on_delete=models.CASCADE, related_name="+")
    telegram_bot_id = models.PositiveBigIntegerField()
    chat_id = models.BigIntegerField()
    binding = models.UUIDField()
    hold = models.ForeignKey("botcore.SubscriptionHold", null=True, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    detail = models.CharField(max_length=128, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="sub_group_due"),
            models.Index(fields=["binding", "kind", "id"], name="sub_group_history"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(chat_id__lt=0, telegram_bot_id__gt=0),
                name="sub_group_target",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind__in=["initial", "hour"], hold__isnull=False)
                    | models.Q(kind__in=["summary", "test"], hold__isnull=True)
                ),
                name="sub_group_event_type",
            ),
        ]
