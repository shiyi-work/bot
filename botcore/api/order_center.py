"""在授权范围内按创建时间合并商城订单和充值订单。"""

from django.core.paginator import Paginator
from django.db.models import Value
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from botcore.api.commerce import ShopOrderSerializer, shop_order_queryset
from botcore.api.commerce_reports import CommerceFilters, CommercePagination, CommercePaginator
from botcore.api.module_middleware import request_disabled_modules
from botcore.api.operator_access import backoffice_request_capabilities
from botcore.api.recharges import RechargeSerializer, recharge_queryset
from botcore.commerce.models import ShopOrder
from botcore.commerce.recharges import ShopRechargeRequest


class OrderCenterFilters(CommerceFilters):
    pending = serializers.BooleanField(required=False)


class OrderCenterPaginator(Paginator):
    def __init__(self, sources, per_page):
        self.summary = {"shop": None, "recharge": None}
        self.count = 0
        keys = []
        for kind, orders in sources.items():
            report = CommercePaginator(orders, per_page)
            self.summary[kind] = report.summary
            self.count += report.count
            # SQLite 要求 UNION 各分支不带默认排序。仅合并排序键，详情在分页后按类型批量取出。
            keys.append(orders.order_by().values("id", "created_at", kind=Value(kind)))
        combined = keys[0].union(*keys[1:], all=True) if len(keys) > 1 else keys[0]
        # 同一时刻按类型倒序，shop 在 recharge 前，再按各表主键倒序。
        super().__init__(combined.order_by("-created_at", "-kind", "-id"), per_page)


class OrderCenterPagination(CommercePagination):
    django_paginator_class = OrderCenterPaginator


def order_sources(capabilities, filters, disabled):
    sources = {}
    if "commerce.orders.read" in capabilities and "orders" not in disabled:
        orders = shop_order_queryset(filters)
        if filters.get("pending"):
            orders = orders.filter(status__in=(ShopOrder.Status.PAID, ShopOrder.Status.PENDING))
        sources["shop"] = orders
    if "commerce.recharges" in capabilities and "recharge" not in disabled:
        recharges = recharge_queryset(filters)
        if filters.get("pending"):
            recharges = recharges.filter(effective_status=ShopRechargeRequest.Status.PENDING)
        sources["recharge"] = recharges
    return sources


def serialize_page(sources, page):
    rows = {}
    for kind, orders in sources.items():
        ids = [key["id"] for key in page if key["kind"] == kind]
        serializer = ShopOrderSerializer() if kind == "shop" else RechargeSerializer()
        for order in orders.filter(pk__in=ids):
            rows[kind, order.pk] = {"kind": kind, **serializer.to_representation(order)}
    # 并发交付或审核后不再符合筛选条件的订单留待刷新，不能用另一张表的同号记录代替。
    keys = ((key["kind"], key["id"]) for key in page)
    return [rows[key] for key in keys if key in rows]


@method_decorator(never_cache, name="dispatch")
class OrderCenterView(APIView):
    backoffice_permissions = frozenset({"commerce.orders.read", "commerce.recharges"})
    renderer_classes = [JSONRenderer]

    def get(self, request):
        filters = OrderCenterFilters.parse(request.query_params)
        sources = order_sources(
            backoffice_request_capabilities(request._request), filters, request_disabled_modules(request._request),
        )
        if not sources:
            raise PermissionDenied("当前账号可查询的订单模块均已关闭。")
        pagination = OrderCenterPagination()
        page = pagination.paginate_queryset(sources, request)
        return pagination.get_paginated_response(serialize_page(sources, page))
