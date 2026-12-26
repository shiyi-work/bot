from django.urls import include, path, re_path
from rest_framework.routers import APIRootView, DefaultRouter

from botcore.api.accounts.views import TelegramLoginAccountViewSet
from botcore.api.backoffice_session import backoffice_session
from botcore.api.balance_adjustments import BalanceAdjustmentList
from botcore.api.bot.broadcasts import BroadcastViewSet
from botcore.api.bot.views import (
    TelegramBotButtonPresetViewSet,
    TelegramBotButtonViewSet,
    TelegramBotViewSet,
    TelegramGroupMemberViewSet,
    TelegramGroupViewSet,
    TelegramUserViewSet,
)
from botcore.api.commerce import ShopOrderViewSet
from botcore.api.cdks import CdkSettingsView, ShopCdkViewSet
from botcore.api.lightsail import views as lightsail
from botcore.api.modules import ModuleDetail, ModuleList
from botcore.api.network_controls import BarkRuntimeStatus, NetworkControlDetail, NetworkControls
from botcore.api.network_options import NetworkOptionsView
from botcore.api.order_center import OrderCenterView
from botcore.api.subscription_cases import SubscriptionCaseViewSet
from botcore.api.subscription_services import SubscriptionServiceViewSet
from botcore.api.subscription_group import SubscriptionGroupView, SubscriptionGroupTestView
from botcore.api.private_notices import PrivateNoticeOverview
from botcore.api.private_support import support_session, support_settings
from botcore.api.products import ProductViewSet, SubscriptionList
from botcore.api.recharge_review import RechargeReviewView
from botcore.api.recharges import RechargeAddressView, RechargeBotList, RechargeViewSet
from botcore.api.runtime_connections import runtime_connections
from botcore.api.staff import StaffViewSet
from botcore.api.system.views import (
    BotSettingsView,
    DashboardSummaryView,
    OperationLogListView,
    OperationLogSettingsView,
)
from botcore.api.tron.freeze_settings import FreezeBroadcastDetail, FreezeBroadcastList, FreezeSettingsView
from botcore.api.tron.views import TronAddressViewSet, TronAlertViewSet, TronTransferEventViewSet

class _BackofficeAPIRootView(APIRootView):
    backoffice_permissions = "settings.manage"


class _BackofficeRouter(DefaultRouter):
    APIRootView = _BackofficeAPIRootView


router = _BackofficeRouter()
router.register("broadcasts", BroadcastViewSet, basename="broadcast")
router.register("bots", TelegramBotViewSet, basename="telegram-bot")
router.register("bot-buttons", TelegramBotButtonViewSet, basename="telegram-bot-button")
router.register("button-presets", TelegramBotButtonPresetViewSet, basename="telegram-bot-button-preset")
router.register("users", TelegramUserViewSet, basename="telegram-user")
router.register("groups", TelegramGroupViewSet, basename="telegram-group")
router.register("members", TelegramGroupMemberViewSet, basename="telegram-group-member")
router.register("telegram-accounts", TelegramLoginAccountViewSet, basename="telegram-login-account")
router.register("commerce/recharges", RechargeViewSet, basename="shop-recharge")
router.register("commerce/cdks", ShopCdkViewSet, basename="shop-cdk")
router.register("commerce/services", SubscriptionServiceViewSet, basename="subscription-service")
router.register("commerce/subscription-cases", SubscriptionCaseViewSet, basename="subscription-case")
router.register("commerce/orders", ShopOrderViewSet, basename="shop-order")
router.register("commerce/products", ProductViewSet, basename="shop-product")
router.register("tron/addresses", TronAddressViewSet, basename="tron-address")
router.register("tron/events", TronTransferEventViewSet, basename="tron-transfer-event")
router.register("tron/alerts", TronAlertViewSet, basename="tron-alert")
router.register("staff", StaffViewSet, basename="staff")

urlpatterns = [
    path("modules/", ModuleList.as_view(), name="module-list"),
    path("modules/<slug:key>/", ModuleDetail.as_view(), name="module-detail"),
    path("lightsail/accounts/", lightsail.Accounts.as_view(), name="lightsail-accounts"),
    path("lightsail/accounts/<int:account_id>/", lightsail.Account.as_view(), name="lightsail-account"),
    path("lightsail/accounts/<int:account_id>/instances/", lightsail.Instances.as_view(), name="lightsail-instances"),
    path("lightsail/accounts/<int:account_id>/catalog/", lightsail.Catalog.as_view(), name="lightsail-catalog"),
    path("lightsail/accounts/<int:account_id>/actions/", lightsail.Actions.as_view(), name="lightsail-actions"),
    path("tron/freeze-settings/", FreezeSettingsView.as_view(), name="tron-freeze-settings"),
    path("tron/freeze-settings/broadcasts/", FreezeBroadcastList.as_view(), name="tron-freeze-broadcast-list"),
    path(
        "tron/freeze-settings/broadcasts/<int:pk>/", FreezeBroadcastDetail.as_view(),
        name="tron-freeze-broadcast-detail",
    ),
    path("commerce/order-center/", OrderCenterView.as_view(), name="order-center"),
    path("commerce/balance-adjustments/", BalanceAdjustmentList.as_view(), name="shop-balance-adjustment-list"),
    path("commerce/cdk-bots/<int:bot_id>/settings/", CdkSettingsView.as_view(), name="shop-cdk-settings"),
    path("commerce/subscription-group/", SubscriptionGroupView.as_view(), name="subscription-group"),
    path("commerce/subscription-group/test/", SubscriptionGroupTestView.as_view(), name="subscription-group-test"),
    path("commerce/subscriptions/", SubscriptionList.as_view(), name="shop-subscription-list"),
    re_path(
        r"^commerce/recharges/(?P<order_number>[A-Z0-9]{1,32})/review/$",
        RechargeReviewView.as_view(), name="shop-recharge-review",
    ),
    path("commerce/recharge-bots/", RechargeBotList.as_view(), name="shop-recharge-bots"),
    path("commerce/recharge-bots/<int:bot_id>/address/", RechargeAddressView.as_view(), name="shop-recharge-address"),
    path("backoffice/session/", backoffice_session, name="backoffice-session"),
    path("private-notices/overview/", PrivateNoticeOverview.as_view(), name="private-notice-overview"),
    path("dashboard/summary/", DashboardSummaryView.as_view(), name="dashboard-summary"),
    path("settings/", BotSettingsView.as_view(), name="bot-settings"),
    path("network-controls/", NetworkControls.as_view(), name="network-controls"),
    path("network-controls/<slug:key>/", NetworkControlDetail.as_view(), name="network-control-detail"),
    path("bark/runtime-status/", BarkRuntimeStatus.as_view(), name="bark-runtime-status"),
    path("network-options/", NetworkOptionsView.as_view(), name="network-options"),
    path("network-options/<slug:key>/", NetworkOptionsView.as_view(), name="network-option-detail"),
    path("runtime-connections/", runtime_connections, name="runtime-connections"),
    path("logs/", OperationLogListView.as_view(), name="operation-log-list"),
    path("logs/settings/", OperationLogSettingsView.as_view(), name="operation-log-settings"),
    path("private-support/session/", support_session, name="private-support-session"),
    path("private-support/bots/<int:bot_id>/settings/", support_settings, name="private-support-settings"),
    path("", include(router.urls)),
]
