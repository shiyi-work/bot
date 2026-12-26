"""外部订阅订单的金额、库存预留与不可重复的状态变更记录。"""

from django.db import models
from django.utils import timezone


class SubscriptionHold(models.Model):
    """原订单号同时作为外部操作号。只有待确认和转人工状态占用可用余额及库存。"""

    class Status(models.TextChoices):
        PENDING = "pending", "核实中"
        MANUAL = "manual", "待人工处理"
        SETTLED = "settled", "已结算"
        RELEASED = "released", "已解冻"

    order = models.OneToOneField("botcore.ShopOrder", on_delete=models.PROTECT, related_name="hold")
    operation_id = models.UUIDField(unique=True, editable=False)
    currency = models.CharField(max_length=4)
    amount_sun = models.PositiveBigIntegerField()
    quantity = models.PositiveIntegerField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    deadline = models.DateTimeField()
    manual_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    effective_at = models.DateTimeField(null=True, blank=True)
    late_result = models.CharField(max_length=8, blank=True)
    operator_id = models.PositiveBigIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    evidence = models.CharField(max_length=500, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "deadline"], name="sub_hold_deadline"),
            models.Index(fields=["status", "manual_at"], name="sub_hold_manual"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    amount_sun__gt=0, quantity__gt=0, version__gt=0, currency__in=("TRX", "USDT"),
                    deadline__gt=models.F("created_at"),
                ),
                name="valid_sub_hold_terms",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="pending", manual_at__isnull=True, resolved_at__isnull=True, effective_at__isnull=True,
                    )
                    | models.Q(
                        status="manual", manual_at__isnull=False, resolved_at__isnull=True, effective_at__isnull=True,
                    )
                    | models.Q(status="settled", resolved_at__isnull=False, effective_at__isnull=False)
                    | models.Q(status="released", resolved_at__isnull=False, effective_at__isnull=True)
                ),
                name="valid_sub_hold_state",
            ),
        ]


class SubscriptionHoldEvent(models.Model):
    """单独保留资金轨迹，常规后台日志过期后仍可按原订单核对。"""

    hold = models.ForeignKey(SubscriptionHold, on_delete=models.PROTECT, related_name="events")
    version = models.PositiveIntegerField()
    kind = models.CharField(max_length=16)
    created_at = models.DateTimeField(default=timezone.now)
    effective_at = models.DateTimeField(null=True, blank=True)
    operator_id = models.PositiveBigIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    evidence = models.CharField(max_length=500, blank=True)
    balance_before = models.PositiveBigIntegerField()
    balance_after = models.PositiveBigIntegerField()
    stock_before = models.PositiveIntegerField(null=True)
    stock_after = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["hold", "version"], name="unique_sub_hold_event"),
        ]
