"""保存 Telegram 用户确认下单时看到的报价。"""

from uuid import uuid4

from django.db import models

from botcore.commerce.models import MAX_SUBSCRIPTION_DAYS


class ShopQuote(models.Model):
    public_id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    button = models.ForeignKey("botcore.TelegramBotButton", on_delete=models.CASCADE)
    telegram_bot_id = models.PositiveBigIntegerField()
    user = models.ForeignKey("botcore.TelegramUser", on_delete=models.CASCADE)
    product = models.ForeignKey("botcore.ShopProduct", on_delete=models.CASCADE)
    service = models.ForeignKey(
        "botcore.SubscriptionService", null=True, blank=True, on_delete=models.PROTECT, related_name="quotes",
    )
    reminder_limit = models.PositiveSmallIntegerField(default=0, db_default=0)
    product_name = models.CharField(max_length=128)
    quantity = models.PositiveSmallIntegerField()
    subscription_days = models.PositiveSmallIntegerField(default=0, db_default=0)
    currency = models.CharField(max_length=4)
    price_sun = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(telegram_bot_id__gt=0, quantity__gt=0, currency__in=("TRX", "USDT"), price_sun__gt=0),
                name="valid_shop_quote_terms",
            ),
            models.CheckConstraint(
                condition=models.Q(subscription_days__lte=MAX_SUBSCRIPTION_DAYS), name="valid_shop_quote_days",
            ),
        ]
