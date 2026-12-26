"""与冻结或结算一并提交的外部服务操作。"""

from uuid import uuid4

from django.db import models


class SubscriptionOperation(models.Model):
    class Action(models.TextChoices):
        OPEN = "open", "开通"
        RENEW = "renew", "续期"
        RESUME = "resume", "恢复"
        STOP = "stop", "停服"

    class Status(models.TextChoices):
        PENDING = "pending", "等待核实"
        VERIFIED = "verified", "已核实"
        REJECTED = "rejected", "明确失败"
        MANUAL = "manual", "转人工"
        OBSOLETE = "obsolete", "已被新时段替代"
        ALERT = "alert", "停服未核实"

    hold = models.ForeignKey("botcore.SubscriptionHold", on_delete=models.PROTECT, related_name="operations")
    operation_id = models.UUIDField(unique=True, default=uuid4, editable=False)
    action = models.CharField(max_length=8, choices=Action.choices)
    service_key = models.CharField(max_length=128)
    # 续订的原截止时间或停服所针对的时段截止时间，不能从最新订阅反推。
    previous_expiry = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    next_attempt_at = models.DateTimeField()
    deadline = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    query_only = models.BooleanField(default=False)
    lease_id = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_result = models.CharField(max_length=32, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="sub_operation_due"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["hold", "action"], name="unique_sub_operation"),
            models.CheckConstraint(
                condition=(
                    models.Q(action="open", previous_expiry__isnull=True)
                    | models.Q(action__in=("renew", "resume", "stop"), previous_expiry__isnull=False)
                ),
                name="valid_sub_operation_term",
            ),
        ]
