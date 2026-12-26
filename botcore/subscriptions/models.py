"""按机器人身份固定服务，不用可变的套餐名称判断权益。"""

from uuid import uuid4

from django.db import models
from django.utils import timezone


class SubscriptionService(models.Model):
    class Kind(models.TextChoices):
        REMINDER = "reminder", "私人定时提醒"
        EXTERNAL = "external", "标准外部 API"

    bot = models.ForeignKey("botcore.TelegramBot", on_delete=models.PROTECT, related_name="subscription_services")
    telegram_bot_id = models.PositiveBigIntegerField()
    key = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    description = models.CharField(max_length=500, blank=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    enabled = models.BooleanField(default=True)
    external_ready = models.BooleanField(default=False, editable=False)
    revision = models.UUIDField(default=uuid4, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["bot", "telegram_bot_id", "key"], name="unique_service_identity"),
            models.CheckConstraint(
                condition=models.Q(telegram_bot_id__gt=0, kind__in=["external", "reminder"]),
                name="valid_service_identity",
            ),
        ]

    def __str__(self):
        return self.name


class ProductPublication(models.Model):
    """一次统一启售的不可变确认凭据。响应丢失后不重新写库存。"""

    request_id = models.UUIDField(unique=True, editable=False)
    request_digest = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
