"""私人提醒和投递记录。提醒正文只保存一份密文，删除时清除。"""

from django.db import models
from django.utils import timezone

from botcore.crypto import decrypt_text


class ReminderPlan(models.Model):
    class Kind(models.TextChoices):
        ONCE = "once", "一次"
        DAILY = "daily", "每日"
        WEEKLY = "weekly", "每周"

    class Status(models.TextChoices):
        ACTIVE = "active", "启用"
        PAUSED = "paused", "暂停"
        ENDED = "ended", "已结束"
        DELETED = "deleted", "已删除"

    class PauseReason(models.TextChoices):
        BUYER = "buyer", "本人暂停"
        QUOTA = "quota", "额度不足"

    account = models.ForeignKey("botcore.ShopAccount", on_delete=models.PROTECT)
    service = models.ForeignKey("botcore.SubscriptionService", on_delete=models.PROTECT)
    request_id = models.UUIDField(editable=False)
    request_digest = models.CharField(max_length=64, editable=False)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    next_at = models.DateTimeField()
    ciphertext = models.TextField(editable=False)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.ACTIVE)
    pause_reason = models.CharField(max_length=8, choices=PauseReason.choices, blank=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)

    @property
    def text(self) -> str:
        # 带固定信封，避免以 fernet: 开头的自定义正文被误当作已加密。
        decoded = decrypt_text(self.ciphertext)
        return decoded[1:] if decoded.startswith(">") else ""

    class Meta:
        indexes = [
            models.Index(fields=["status", "next_at"], name="reminder_due"),
            models.Index(fields=["account", "service", "status"], name="reminder_owner"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["account", "request_id"], name="unique_reminder_request"),
            models.CheckConstraint(
                condition=(
                    models.Q(status="paused", pause_reason__in=["buyer", "quota"])
                    | models.Q(status__in=["active", "ended", "deleted"], pause_reason="")
                ) & models.Q(kind__in=["once", "daily", "weekly"], version__gt=0),
                name="valid_reminder_state",
            ),
        ]


class ReminderSelection(models.Model):
    """保留项属于下一订单时段，生效后不再重复应用到买家新设置。"""

    order = models.OneToOneField("botcore.ShopOrder", on_delete=models.PROTECT, related_name="reminder_selection")
    plan_ids = models.JSONField(default=list)
    version = models.PositiveIntegerField(default=0)
    applied_at = models.DateTimeField(null=True)


class ReminderDelivery(models.Model):
    """记录每次计划触发及实际请求，受理时间不代表买家收件时间。"""

    class Status(models.TextChoices):
        MISSED = "missed", "已错过"
        EXPIRED = "expired", "到期拦截"
        SKIPPED = "skipped", "条件失效"
        UNKNOWN = "unknown", "请求结果未知"
        FAILED = "failed", "投递被拒绝"
        SENT = "sent", "Telegram 已受理"

    plan = models.ForeignKey(ReminderPlan, on_delete=models.PROTECT, related_name="deliveries")
    scheduled_at = models.DateTimeField()
    checked_at = models.DateTimeField(default=timezone.now)
    # 领取时计划已前移。首次发出请求前，用领取版本和原定时刻参加跨期额度选择。
    reserved_version = models.PositiveBigIntegerField(null=True)
    requested_at = models.DateTimeField(null=True)
    accepted_at = models.DateTimeField(null=True)
    message_id = models.PositiveBigIntegerField(null=True)
    status = models.CharField(max_length=8, choices=Status.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["plan", "scheduled_at"], name="unique_reminder_trigger"),
        ]
