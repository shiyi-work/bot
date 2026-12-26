from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone

from botcore.db_fields import ExactCharField


MAX_SUBSCRIPTION_DAYS = 3650
DEFAULT_PRODUCT_SORT_ORDER = 100
MAX_PRODUCT_ROW = 2**31 - 1
MAX_PRODUCT_POSITION = 8


class ShopCurrency(models.TextChoices):
    TRX = "TRX", "TRX"
    USDT = "USDT", "USDT"


class OrderHandlingStatus(models.TextChoices):
    UNHANDLED = "unhandled", "未处理"
    PROCESSING = "processing", "处理中"
    HANDLED = "handled", "已处理"


class ShopRechargeDraft(models.Model):
    """只保存一次私聊输入的来源和已展示的地址，提交或取消即删除。"""

    bot = models.ForeignKey("botcore.TelegramBot", on_delete=models.CASCADE)
    telegram_bot_id = models.PositiveBigIntegerField()
    telegram_user_id = models.PositiveBigIntegerField()
    # 入口被删除时仍需拦住本次输入，避免充值内容退回客服转发。
    button_id = models.PositiveBigIntegerField()
    module = models.CharField(max_length=16)
    receiving_address = ExactCharField(max_length=34)
    currency = models.CharField(max_length=4, blank=True, default="", db_default="", choices=ShopCurrency.choices)
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "telegram_user_id"], name="unique_shop_recharge_draft_owner",
            ),
        ]


class ShopAccount(models.Model):
    bot = models.ForeignKey("botcore.TelegramBot", on_delete=models.PROTECT, related_name="shop_accounts")
    telegram_bot_id = models.PositiveBigIntegerField()
    user = models.ForeignKey("botcore.TelegramUser", on_delete=models.PROTECT, related_name="shop_accounts")
    trx_balance_sun = models.PositiveBigIntegerField(default=0)
    usdt_balance_sun = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "telegram_bot_id", "user"], name="unique_shop_account_owner",
            ),
            models.CheckConstraint(condition=Q(telegram_bot_id__gt=0), name="valid_shop_account_bot_identity"),
        ]

    def __str__(self) -> str:
        return f"商城账户 #{self.pk}"


class ShopProduct(models.Model):
    bot = models.ForeignKey("botcore.TelegramBot", on_delete=models.PROTECT, related_name="shop_products")
    create_request_id = models.UUIDField(null=True, unique=True, editable=False)
    create_request_digest = models.CharField(max_length=64, blank=True, default="", db_default="", editable=False)
    name = models.CharField(max_length=128)
    description = models.CharField(max_length=500, blank=True)
    currency = models.CharField(max_length=4, choices=ShopCurrency.choices)
    price_sun = models.PositiveBigIntegerField()
    stock = models.PositiveIntegerField(null=True, blank=True)
    service = models.ForeignKey(
        "botcore.SubscriptionService", null=True, blank=True, on_delete=models.PROTECT, related_name="products",
    )
    reminder_limit = models.PositiveSmallIntegerField(default=0, db_default=0, validators=[MaxValueValidator(10000)])
    row = models.PositiveIntegerField(
        "行号", validators=[MinValueValidator(1), MaxValueValidator(MAX_PRODUCT_ROW)],
    )
    position = models.PositiveSmallIntegerField(
        "列号", default=1, validators=[MinValueValidator(1), MaxValueValidator(MAX_PRODUCT_POSITION)],
    )
    sort_order = models.PositiveIntegerField(
        "排序", default=DEFAULT_PRODUCT_SORT_ORDER, db_default=DEFAULT_PRODUCT_SORT_ORDER,
        validators=[MaxValueValidator(2**31 - 1)],
    )
    subscription_days = models.PositiveSmallIntegerField(
        "每份订阅天数", default=0, db_default=0, validators=[MaxValueValidator(MAX_SUBSCRIPTION_DAYS)],
    )
    cdk_enabled = models.BooleanField(default=False, db_default=False)
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["row", "position", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "row", "position"], name="unique_shop_product_slot",
                violation_error_message="该机器人的商品行列已被占用。",
            ),
            models.CheckConstraint(
                condition=Q(row__range=(1, MAX_PRODUCT_ROW), position__range=(1, MAX_PRODUCT_POSITION)),
                name="valid_shop_product_slot",
            ),
            models.CheckConstraint(
                condition=Q(currency__in=ShopCurrency.values, price_sun__gt=0), name="valid_shop_product_price",
            ),
            models.CheckConstraint(
                condition=Q(subscription_days__lte=MAX_SUBSCRIPTION_DAYS), name="valid_shop_product_days",
            ),
        ]

    @classmethod
    def next_slot(cls, bot_id: int) -> tuple[int, int]:
        """新商品优先独占下一行，下架商品保留原位置。"""
        products = cls.objects.filter(bot_id=bot_id)
        last = products.order_by("-row").values_list("row", flat=True).first() or 0
        if last < MAX_PRODUCT_ROW:
            return last + 1, 1
        # 极端行号已使用时从首行找空位，不按最大行号分配内存。
        next_row, column = 1, 1
        for row, position in products.order_by("row", "position").values_list("row", "position").iterator():
            if (row, position) != (next_row, column):
                return next_row, column
            if column == MAX_PRODUCT_POSITION:
                next_row, column = next_row + 1, 1
            else:
                column += 1
        raise ValidationError({"row": "商品位置已满。"})

    def save(self, *args, **kwargs):
        # 兼容未显式指定坐标的脚本。管理端在机器人写锁内分配，数据库约束兜底。
        if self._state.adding and self.row is None:
            self.row, self.position = self.next_slot(self.bot_id)
        return super().save(*args, **kwargs)

    def edit_snapshot(self) -> list:
        """管理端提交前核对商品配置和实时库存。"""
        return [
            self.pk, self.bot_id, self.name, self.description, self.currency,
            self.price_sun, self.stock, self.enabled, self.subscription_days, self.cdk_enabled,
            self.sort_order, self.row, self.position, self.service_id, self.reminder_limit,
        ]

    def validate_subscription_days_change(self, days: int) -> None:
        if self.pk and bool(days) != bool(self.subscription_days):
            raise ValidationError({"subscription_days": "普通商品和订阅套餐不能相互转换，请新建商品。"})

    def __str__(self) -> str:
        return self.name


class ShopOrder(models.Model):
    class PaymentChannel(models.TextChoices):
        BALANCE = "balance", "储值余额"
        CDK = "cdk", "商品码"

    class Status(models.TextChoices):
        PENDING = "pending", "开通核实中"
        FAILED = "failed", "未开通已解冻"
        PAID = "paid", "待交付"
        DELIVERED = "delivered", "已交付"

    account = models.ForeignKey(ShopAccount, on_delete=models.PROTECT, related_name="orders")
    public_id = models.UUIDField(default=uuid4, unique=True, editable=False)
    request_id = models.UUIDField(editable=False)
    product = models.ForeignKey(ShopProduct, on_delete=models.PROTECT, related_name="orders")
    product_name = models.CharField(max_length=128)
    quantity = models.PositiveIntegerField()
    currency = models.CharField(max_length=4, choices=ShopCurrency.choices)
    unit_price_sun = models.PositiveBigIntegerField()
    total_sun = models.PositiveBigIntegerField()
    payment_channel = models.CharField(
        max_length=8, choices=PaymentChannel.choices, default=PaymentChannel.BALANCE,
        db_default=PaymentChannel.BALANCE,
    )
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PAID)
    handling_status = models.CharField(
        max_length=10, choices=OrderHandlingStatus.choices, editable=False,
        default=OrderHandlingStatus.UNHANDLED, db_default=OrderHandlingStatus.UNHANDLED,
    )
    handling_version = models.PositiveIntegerField(default=0, db_default=0, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    delivered_at = models.DateTimeField(null=True, blank=True)
    subscription_days = models.PositiveSmallIntegerField(default=0, db_default=0)
    service = models.ForeignKey(
        "botcore.SubscriptionService", null=True, blank=True, on_delete=models.PROTECT, related_name="orders",
    )
    reminder_limit = models.PositiveSmallIntegerField(default=0, db_default=0, validators=[MaxValueValidator(10000)])
    subscription_starts_at = models.DateTimeField(null=True, blank=True)
    subscription_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["account", "service", "subscription_starts_at"], name="shop_service_terms"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["account", "request_id"], name="unique_shop_order_request"),
            models.CheckConstraint(
                condition=Q(handling_status__in=OrderHandlingStatus.values), name="valid_shop_order_handling",
            ),
            models.CheckConstraint(
                condition=Q(currency__in=ShopCurrency.values, quantity__gt=0, unit_price_sun__gt=0, total_sun__gt=0),
                name="valid_shop_order_amounts",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["paid", "pending", "failed"], delivered_at__isnull=True)
                | Q(status="delivered", delivered_at__isnull=False),
                name="valid_shop_order_delivery",
            ),
            models.CheckConstraint(
                condition=Q(
                    service__isnull=True, subscription_days=0, status__in=["paid", "delivered"],
                    subscription_starts_at__isnull=True, subscription_expires_at__isnull=True,
                )
                | Q(
                    service__isnull=False, status__in=["pending", "failed"], payment_channel="balance",
                    subscription_days__range=(1, MAX_SUBSCRIPTION_DAYS),
                    subscription_starts_at__isnull=True, subscription_expires_at__isnull=True,
                )
                | Q(
                    subscription_days__range=(1, MAX_SUBSCRIPTION_DAYS), status="delivered",
                    subscription_starts_at__isnull=False, subscription_expires_at__isnull=False,
                    subscription_starts_at__gte=models.F("delivered_at"),
                    subscription_expires_at__gt=models.F("subscription_starts_at"),
                ),
                name="valid_shop_order_subscription",
            ),
        ]

    def __str__(self) -> str:
        return str(self.public_id)


class ShopSubscription(models.Model):
    """同一服务连续生效的起止时间。未关联服务的历史套餐仍按商品单独计期。"""

    service = models.ForeignKey(
        "botcore.SubscriptionService", null=True, blank=True, on_delete=models.PROTECT, related_name="subscriptions",
    )

    account = models.ForeignKey(ShopAccount, on_delete=models.PROTECT, related_name="subscriptions")
    product = models.ForeignKey(ShopProduct, on_delete=models.PROTECT, related_name="subscriptions")
    starts_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    latest_order = models.OneToOneField(ShopOrder, on_delete=models.PROTECT, related_name="subscription")

    class Meta:
        ordering = ["-expires_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["account", "product"], name="unique_shop_subscription"),
            models.UniqueConstraint(fields=["account", "service"], name="unique_shop_service_subscription"),
            models.CheckConstraint(condition=Q(expires_at__gt=models.F("starts_at")), name="valid_shop_subscription"),
        ]


class ShopLedgerEntry(models.Model):
    class Kind(models.TextChoices):
        RECHARGE = "recharge", "充值入账"
        ORDER = "order", "订单扣账"
        ADJUST = "adjust", "余额调整"

    account = models.ForeignKey(ShopAccount, on_delete=models.PROTECT, related_name="ledger_entries")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    currency = models.CharField(max_length=4, choices=ShopCurrency.choices)
    amount_sun = models.BigIntegerField()
    reference = ExactCharField(max_length=160)
    order = models.OneToOneField(
        ShopOrder, on_delete=models.PROTECT, related_name="ledger_entry", null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "reference"], name="unique_shop_ledger_kind_reference",
            ),
            models.CheckConstraint(
                condition=Q(currency__in=ShopCurrency.values) & (
                    Q(kind="recharge", amount_sun__gt=0, order__isnull=True)
                    | Q(kind="order", amount_sun__lt=0, order__isnull=False)
                    | (Q(kind="adjust", order__isnull=True) & ~Q(amount_sun=0))
                ),
                name="valid_shop_ledger_entry",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} #{self.pk}"


class ShopBalanceAdjustment(models.Model):
    """调账单以唯一流水绑定账户、币种和差额，单独保存调整前后余额和具名审计。"""

    public_id = models.UUIDField(default=uuid4, unique=True, editable=False)
    request_id = models.UUIDField(unique=True, editable=False)
    balance_version = models.CharField(max_length=64, editable=False)
    ledger = models.OneToOneField(ShopLedgerEntry, on_delete=models.PROTECT, related_name="adjustment")
    balance_before_sun = models.PositiveBigIntegerField()
    balance_after_sun = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=200)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    operator_name = models.CharField(max_length=150)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(balance_before_sun=models.F("balance_after_sun")) & ~Q(reason="") & ~Q(operator_name=""),
                name="valid_shop_balance_adjustment",
            ),
        ]

    def __str__(self) -> str:
        return str(self.public_id)


class ShopCdkSettings(models.Model):
    """保存单个机器人的充值码渠道开关。"""

    bot = models.OneToOneField("botcore.TelegramBot", on_delete=models.CASCADE, related_name="cdk_settings")
    telegram_bot_id = models.PositiveBigIntegerField()
    recharge_enabled = models.BooleanField(default=False, db_default=False)


class ShopCdkBatch(models.Model):
    """保存一批一次性商品码或充值码的不可变用途。"""

    class Kind(models.TextChoices):
        PRODUCT = "product", "商品码"
        RECHARGE = "recharge", "充值码"

    bot = models.ForeignKey("botcore.TelegramBot", on_delete=models.PROTECT, related_name="cdk_batches")
    telegram_bot_id = models.PositiveBigIntegerField(editable=False)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    product = models.ForeignKey(
        ShopProduct, null=True, blank=True, on_delete=models.PROTECT, related_name="cdk_batches",
    )
    currency = models.CharField(max_length=4, choices=ShopCurrency.choices, null=True, blank=True)
    amount_sun = models.PositiveBigIntegerField(null=True, blank=True)
    count = models.PositiveSmallIntegerField()
    request_id = models.UUIDField(unique=True, editable=False)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="shop_cdk_batches",
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(kind="product", product__isnull=False, currency__isnull=True, amount_sun__isnull=True)
                    | Q(
                        kind="recharge", product__isnull=True, currency__isnull=False, currency__in=ShopCurrency.values,
                        amount_sun__isnull=False, amount_sun__range=(1, 2**63 - 1),
                    )
                ),
                name="valid_shop_cdk_batch_target",
            ),
            models.CheckConstraint(
                condition=Q(count__range=(1, 500), telegram_bot_id__gt=0), name="valid_shop_cdk_batch",
            ),
        ]


class ShopCdkCode(models.Model):
    """仅保存 CDK 摘要，明文只在生成接口的首次响应中返回。"""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    batch = models.ForeignKey(ShopCdkBatch, on_delete=models.PROTECT, related_name="codes")
    code_digest = models.CharField(max_length=64, unique=True, editable=False)
    code_suffix = models.CharField(max_length=6, editable=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["pk"]


class ShopCdkRedemption(models.Model):
    """不可变记录一次 CDK 兑换及其实际业务结果。"""

    code = models.OneToOneField(ShopCdkCode, on_delete=models.PROTECT, related_name="redemption")
    account = models.ForeignKey(ShopAccount, on_delete=models.PROTECT, related_name="cdk_redemptions")
    product_order = models.OneToOneField(
        ShopOrder, null=True, blank=True, on_delete=models.PROTECT, related_name="cdk_redemption",
    )
    credit_entry = models.OneToOneField(
        ShopLedgerEntry, null=True, blank=True, on_delete=models.PROTECT, related_name="cdk_redemption",
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(product_order__isnull=False, credit_entry__isnull=True)
                    | Q(product_order__isnull=True, credit_entry__isnull=False)
                ),
                name="valid_shop_cdk_redemption_result",
            ),
        ]
