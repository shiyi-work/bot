"""在 Django 后台管理商品和订单，查阅商城账户和流水。"""

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core import signing
from django.db import connection, transaction

from botcore.backoffice_admin import ModuleModelAdmin
from botcore.commerce.models import MAX_SUBSCRIPTION_DAYS, ShopAccount, ShopLedgerEntry, ShopOrder, ShopProduct
from botcore.commerce.services import ShopError, mark_order_delivered
from botcore.models import TelegramBot
from botcore.tron.persistence import reserve_sqlite_write


class ReadOnlyAdmin(ModuleModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ShopAdmin(ModuleModelAdmin):
    module_key = "commerce"

    def has_module_permission(self, request):
        return request.user.is_superuser and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


class ShopReadOnlyAdmin(ReadOnlyAdmin, ShopAdmin):
    pass


class ProductAdminForm(forms.ModelForm):
    edit_snapshot = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = ShopProduct
        exclude = ("sort_order", "service", "reminder_limit")
        help_texts = {
            "price_sun": "按最小单位填写。1 TRX 或 1 USDT 对应 1,000,000 个最小单位。",
            "stock": "填写当前库存数量，留空表示不限。",
            "row": "行号从 1 开始，数字小的靠前。",
            "position": "同一行从左到右，列号为 1 至 8。",
            "subscription_days": (
                f"普通商品填 0，订阅套餐填 1 到 {MAX_SUBSCRIPTION_DAYS}。每份按天累计，购买后自动开通。"
                "保存后不能切换商品类型，调整套餐天数只影响新订单。"
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        product = self.instance
        if product.service_id:
            return
        self.fields["subscription_days"].required = False
        self.fields["row"].required = False
        self.fields["position"].required = False
        if not product.pk:
            self.initial.setdefault("position", None)
            self.fields["position"].help_text = "列号为 1 至 8。行列均留空时自动选择空位。"
        self.snapshot = product.edit_snapshot()
        if product.pk and not self.is_bound:
            self.initial["edit_snapshot"] = signing.dumps(self.snapshot, salt="botcore.shop.product")

    def clean(self):
        cleaned = super().clean()
        if not self.instance.pk and cleaned.get("bot") and "row" in cleaned and cleaned["row"] is None:
            cleaned["row"], suggested_position = ShopProduct.next_slot(cleaned["bot"].pk)
            if "position" in cleaned and cleaned["position"] is None:
                cleaned["position"] = suggested_position
        for field in ("subscription_days", "row", "position"):
            if field in cleaned and cleaned[field] is None:
                cleaned[field] = getattr(self.instance, field)
        if not self.instance.pk:
            return cleaned
        try:
            submitted = signing.loads(cleaned.get("edit_snapshot", ""), salt="botcore.shop.product")
        except signing.BadSignature:
            submitted = None
        if submitted != self.snapshot:
            raise forms.ValidationError("商品资料或库存已变化，请刷新页面后重新编辑。")
        if "subscription_days" in cleaned:
            self.instance.validate_subscription_days_change(cleaned["subscription_days"])
        # 编辑时机器人为只读字段，ModelForm 不会自动验证包含它的唯一约束。
        if "row" in cleaned and "position" in cleaned and ShopProduct.objects.filter(
            bot_id=self.instance.bot_id, row=cleaned["row"], position=cleaned["position"],
        ).exclude(pk=self.instance.pk).exists():
            self.add_error("position", "该机器人的商品行列已被占用。")
        return cleaned


@admin.register(ShopProduct)
class ShopProductAdmin(ShopAdmin):
    module_key = "products"
    form = ProductAdminForm
    list_display = ("name", "bot", "currency", "price_sun", "stock", "row", "position", "subscription_days", "enabled")
    list_filter = ("bot", "currency", "enabled")
    search_fields = ("name",)

    def get_readonly_fields(self, request, obj=None):
        return ("bot",) if obj is not None else ()

    def get_fields(self, request, obj=None):
        if obj is not None and obj.service_id:
            return (
                "bot", "service", "name", "description", "currency", "price_sun", "stock",
                "subscription_days", "reminder_limit", "cdk_enabled", "enabled",
            )
        return super().get_fields(request, obj)

    def has_change_permission(self, request, obj=None):
        # 服务套餐必须经商品接口核对身份、订阅额度及预留库存，旧表单只供查阅。
        return (obj is None or obj.service_id is None) and super().has_change_permission(request, obj)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method != "POST" or not self.has_change_permission(request):
            return super().changeform_view(request, object_id, form_url, extra_context)
        with transaction.atomic():
            # 保存前的快照比较和写入需要一起持锁，避免下单扣库存后被旧表单覆盖。
            if connection.vendor == "sqlite":
                reserve_sqlite_write(ShopProduct.objects.filter(pk__isnull=True), "stock")
            else:
                product = self.get_object(request, unquote(object_id)) if object_id else None
                bot_id = str(product.bot_id) if product else request.POST.get("bot", "")
                if bot_id.isascii() and bot_id.isdecimal() and len(bot_id) <= 19 and int(bot_id) < 2**63:
                    TelegramBot.objects.select_for_update().filter(pk=bot_id).exists()
                if product is not None:
                    ShopProduct.objects.select_for_update().filter(pk=product.pk).exists()
            return super().changeform_view(request, object_id, form_url, extra_context)


@admin.register(ShopAccount)
class ShopAccountAdmin(ShopReadOnlyAdmin):
    list_display = ("id", "bot", "telegram_bot_id", "user", "trx_balance_sun", "usdt_balance_sun")
    list_select_related = ("bot", "user")
    search_fields = ("=user__telegram_id", "user__username")


@admin.register(ShopLedgerEntry)
class ShopLedgerEntryAdmin(ShopReadOnlyAdmin):
    list_display = ("created_at", "account", "kind", "currency", "amount_sun", "reference")
    list_filter = ("kind", "currency")
    list_select_related = ("account__bot", "account__user")
    search_fields = ("=account__user__telegram_id", "=reference")


@admin.register(ShopOrder)
class ShopOrderAdmin(ShopReadOnlyAdmin):
    module_key = "orders"
    list_display = ("public_id", "account", "product_name", "quantity", "total_sun", "currency", "status", "created_at")
    list_filter = ("status", "currency")
    list_select_related = ("account__bot", "account__user")
    search_fields = ("=public_id", "=account__user__telegram_id", "product_name")
    actions = ("mark_delivered",)

    def has_deliver_permission(self, request):
        return self.has_view_permission(request)

    @admin.action(description="将所选已支付订单标记为已交付", permissions=["deliver"])
    def mark_delivered(self, request, queryset):
        for order in queryset:
            if order.service_id or order.status != ShopOrder.Status.PAID:
                self.message_user(request, f"订单 {order.public_id} 不属于待交付的普通商品。", messages.WARNING)
                continue
            try:
                mark_order_delivered(bot_id=order.account.bot_id, public_id=order.public_id)
            except ShopError as exc:
                self.message_user(request, f"订单 {order.public_id}：{exc}", messages.ERROR)
            else:
                self.message_user(request, f"订单 {order.public_id} 已标记交付。", messages.SUCCESS)
