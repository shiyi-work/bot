"""后台充值与商城订单共用的筛选、分页汇总和只读流水。"""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db import connections
from django.db.models import BigIntegerField, Count, F, Sum
from django.utils.functional import cached_property
from rest_framework import serializers

from botcore.api.pagination import StandardPagination
from botcore.commerce.models import ShopCurrency, ShopLedgerEntry, ShopOrder
from botcore.commerce.recharges import ShopRechargeRequest
from botcore.commerce.services import format_sun

SHANGHAI = ZoneInfo("Asia/Shanghai")


class CommerceDateField(serializers.DateField):
    def to_internal_value(self, value):
        parsed = super().to_internal_value(value)
        if parsed.isoformat() != value:
            raise serializers.ValidationError("日期格式应为 YYYY-MM-DD。")
        return parsed


class CommerceSearchFilters(serializers.Serializer):
    bot = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    search = serializers.CharField(max_length=128, allow_blank=True, required=False)

    @classmethod
    def parse(cls, params):
        query = cls(data=params.dict())
        for field in query.fields:
            if len(params.getlist(field)) > 1:
                raise serializers.ValidationError({field: "请只传入一个值。"})
        query.is_valid(raise_exception=True)
        return query.validated_data


class CommerceFilters(CommerceSearchFilters):
    currency = serializers.ChoiceField(choices=ShopCurrency.choices, required=False)
    created_from = CommerceDateField(required=False)
    created_to = CommerceDateField(required=False)

    def validate(self, attrs):
        if attrs.get("created_from", date.min) > attrs.get("created_to", date.max):
            raise serializers.ValidationError({"created_to": "结束日期不能早于开始日期。"})
        return attrs


def filter_commerce(queryset, filters, *, status_field="status"):
    conditions = {}
    for key, column in (("bot", "account__bot_id"), ("currency", "currency"), ("status", status_field)):
        if key in filters:
            conditions[column] = filters[key]
    # 最早的本地日期已经覆盖所有可存储的 UTC 时间，避免换算到公元前。
    if filters.get("created_from", date.min) > date.min:
        conditions["created_at__gte"] = datetime.combine(filters["created_from"], time.min, SHANGHAI)
    if "created_to" in filters:
        conditions["created_at__lte"] = datetime.combine(filters["created_to"], time.max, SHANGHAI)
    return queryset.filter(**conditions)


def _amount_groups(groups, field):
    if connections[groups.db].vendor != "sqlite":
        # MySQL 对整数的 SUM 使用精确十进制，直接转为 Python 整数即可。
        for group in groups.annotate(subtotal=Sum(field, output_field=BigIntegerField())):
            yield group, group["subtotal"] or 0
        return
    # SQLite 的 SUM 只有 64 位。将非负金额的 63 位分三段求和，再按位权重组，避免转为浮点数。
    shifts = range(0, 63, 21)
    subtotals = {
        f"part_{shift}": Sum(F(field).bitrightshift(shift).bitand((1 << 21) - 1), output_field=BigIntegerField())
        for shift in shifts
    }
    for group in groups.annotate(**subtotals):
        yield group, sum((group[f"part_{shift}"] or 0) << shift for shift in shifts)


class CommercePaginator(Paginator):
    @cached_property
    def summary(self):
        records = self.object_list
        if records.model is ShopOrder:
            status_field, amount_field = "status", "total_sun"
            counted = (ShopOrder.Status.PAID, ShopOrder.Status.DELIVERED)
        else:
            status_field, amount_field = "effective_status", "amount_sun"
            counted = (ShopRechargeRequest.Status.CREDITED,)
        # 没有外部订阅时保持旧商城汇总结构，仅在出现待核实或失败订单时增加对应计数。
        status_counts = dict.fromkeys(counted if records.model is ShopOrder else records.model.Status.values, 0)
        amounts = dict.fromkeys(ShopCurrency.values, 0)
        groups = records.order_by().values(status_field, "currency").annotate(rows=Count("pk"))
        for group, subtotal in _amount_groups(groups, amount_field):
            status = group[status_field]
            status_counts[status] = status_counts.get(status, 0) + group["rows"]
            if status in counted:
                amounts[group["currency"]] += subtotal
        return {
            "status_counts": status_counts,
            "amounts": {currency: format_sun(value) for currency, value in amounts.items()},
        }

    @cached_property
    def count(self):
        # 分页总数与状态统计来自同一次查询，避免重复扫描和两次查询之间的状态变化。
        return sum(self.summary["status_counts"].values())


class CommercePagination(StandardPagination):
    page_size = 50
    django_paginator_class = CommercePaginator

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        response.data["summary"] = self.page.paginator.summary
        return response


class AmountField(serializers.Field):
    def to_representation(self, value):
        return format_sun(value)


class LedgerSerializer(serializers.Serializer):
    amount = AmountField(source="amount_sun")
    currency = serializers.CharField()
    created_at = serializers.DateTimeField()


def ledger_snapshot(*, account_id, kind, reference, order_id, currency, amount_sun):
    entry = ShopLedgerEntry.objects.filter(
        account_id=account_id, kind=kind, reference=reference, order_id=order_id,
        currency=currency, amount_sun=amount_sun,
    ).values("amount_sun", "currency", "created_at").first()
    return LedgerSerializer(entry).data if entry else None
