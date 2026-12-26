"""管理群只对原机器人、原群和仍待人工处理的订阅订单发出脱敏提醒。"""

from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.bot.transport import (
    TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected,
)
from botcore.crypto import encrypt_text
from botcore.models import (
    ModuleSwitch, NetworkSwitch, ShopAccount, ShopOrder, ShopProduct,
    TelegramBot, TelegramBotGroup, TelegramGroup, TelegramUser,
)
from botcore.subscriptions.group_models import (
    SubscriptionGroupDigest as Digest, SubscriptionGroupNotice as Notice,
)
from botcore.subscriptions import group_notices
from botcore.subscriptions.group_notices import deliver_group_batch
from botcore.subscriptions.group_queue import schedule_notifications
from botcore.subscriptions.group_settings import GroupConflict, bind_group, read_group, request_test
from botcore.subscriptions.hold_models import SubscriptionHold
from botcore.subscriptions.models import SubscriptionService


GROUP_URL = "/api/commerce/subscription-group/"
TEST_URL = f"{GROUP_URL}test/"
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


class GroupFixtures(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.admin = get_user_model().objects.create_user("groupadmin", is_staff=True, is_superuser=True)
        self.network = NetworkSwitch.objects.create(pk="telegram", enabled=True)
        self.group = TelegramGroup.objects.create(
            telegram_id=-9007199254740993, group_type="supergroup", title="内部测试群",
        )
        self.bots = []
        self.transports = {}
        for ident in (101, 103):
            bot = TelegramBot.objects.create(
                name=f"机器人{ident}", telegram_id=ident, enabled=True, token_ciphertext=encrypt_text(f"{ident}:offline"),
            )
            TelegramBotGroup.objects.create(bot=bot, group=self.group, group_type="supergroup")
            api = self.transports[bot.resolve_token()] = Mock()
            api.get_me.return_value = TelegramBotIdentity(ident, bot.name, None)
            self.bots.append(bot)
        self.bot, self.peer = self.bots
        self.api, self.other_api = self.transports.values()
        self.chat_id = str(self.group.telegram_id)
        self.user = TelegramUser.objects.create(telegram_id=7654321, first_name="私人名")
        self.config = self.bind(self.chat_id)

    def bind(self, chat_id):
        return bind_group(operator_id=self.admin.pk, version=read_group()["version"], chat_id=chat_id)

    def new_hold(self, bot=None):
        bot = bot or self.bot
        account, _ = ShopAccount.objects.get_or_create(bot=bot, telegram_bot_id=bot.telegram_id, user=self.user)
        service, _ = SubscriptionService.objects.get_or_create(
            bot=bot, telegram_bot_id=bot.telegram_id, key="demo",
            defaults={"kind": "external", "name": "外部项目"},
        )
        product = ShopProduct.objects.create(
            bot=bot, name="敏感套餐名", currency="TRX", price_sun=123456789, service=service, subscription_days=1,
        )
        order = ShopOrder.objects.create(
            product=product, account=account, product_name=product.name, currency="TRX", quantity=1,
            unit_price_sun=product.price_sun, total_sun=product.price_sun, request_id=uuid4(),
            service=service, status="pending", subscription_days=1,
        )
        return SubscriptionHold.objects.create(
            order=order, operation_id=order.public_id, amount_sun=order.total_sun, currency=order.currency,
            quantity=1, status="manual", created_at=self.now - HOUR * 2, deadline=self.now, manual_at=self.now,
        )

    def resolve(self, hold):
        hold.status, hold.resolved_at = "released", self.now
        hold.save(update_fields=["status", "resolved_at"])

    def tick(self, **kwargs):
        return deliver_group_batch(transport_factory=self.transports.__getitem__, **kwargs)

    def bot_row(self, snapshot=None):
        return next(row for row in (snapshot or read_group())["bots"] if row["id"] == self.bot.pk)

    def request_fields(self, bot=None):
        bot = bot or self.bot
        return {
            "bot": bot.pk, "telegram_bot_id": str(bot.telegram_id),
            "request_id": uuid4(), "version": read_group()["version"],
        }


class GroupDeliveryTests(GroupFixtures):
    def test_source_bots_are_independent_and_replay_cannot_repeat_or_expose_order(self):
        first = self.new_hold()
        second = self.new_hold(self.peer)
        self.assertEqual(self.tick()["sent"], 2)
        self.assertEqual(self.tick()["sent"], 0)
        for api, hold, bot in ((self.api, first, self.bot), (self.other_api, second, self.peer)):
            api.send_message.assert_called_once()
            args = api.send_message.call_args
            self.assertFalse(args.kwargs)
            chat, text = args.args
            self.assertEqual(chat, self.group.telegram_id)
            self.assertIn(f"#{bot.pk}", text)
            self.assertIn(hold.operation_id.hex[-4:], text)
            for sensitive in ("敏感套餐名", "私人名", "7654321", "123456789", str(hold.operation_id)):
                self.assertNotIn(sensitive, text)
        self.assertEqual(Notice.objects.count(), 2)
        self.assertEqual(self.bot_row()["last_notice"].status, "sent")

    def test_hour_then_daily_summary_keeps_its_original_clock_after_first_order_resolves(self):
        first = self.new_hold()
        self.tick()
        self.now += HOUR / 2
        second = self.new_hold()
        self.tick()
        self.now += HOUR / 2
        self.assertEqual(self.tick()["sent"], 1)
        self.assertIn("1 小时", self.api.send_message.call_args.args[1])
        self.now += HOUR / 2
        self.assertEqual(self.tick()["sent"], 1)
        self.assertEqual(self.api.send_message.call_count, 4)
        self.now += DAY - HOUR / 2
        self.assertEqual(self.tick()["sent"], 1)
        self.assertIn("2 笔，最长等待 25 小时", self.api.send_message.call_args.args[1])
        self.assertEqual(self.tick()["sent"], 0)
        self.resolve(first)
        self.now += DAY
        self.assertEqual(self.tick()["sent"], 1)
        self.assertIn("1 笔，最长等待 48 小时", self.api.send_message.call_args.args[1])
        self.resolve(second)
        self.now += DAY
        self.assertEqual(self.tick()["sent"], 0)
        self.assertIsNone(Digest.objects.get(bot=self.bot).next_summary_at)
        self.assertEqual(Notice.objects.filter(kind="summary").count(), 2)

    def test_restart_skips_missed_digests_and_ignores_other_resolved_orders(self):
        hold = self.new_hold()
        self.new_hold(self.peer)
        self.tick()
        self.resolve(hold)
        self.now += DAY * 5
        self.assertEqual(self.tick()["sent"], 1)
        self.assertEqual(self.other_api.send_message.call_count, 2)
        self.assertEqual(self.api.send_message.call_count, 1)
        self.assertEqual(Notice.objects.filter(kind="summary").count(), 1)
        self.assertEqual(self.tick()["sent"], 0)

    def test_no_stale_summary_when_a_new_cycle_starts_during_shutdown(self):
        old = self.new_hold()
        self.now += HOUR
        self.tick()
        self.now += HOUR
        self.resolve(old)
        self.now += DAY
        self.new_hold()
        self.assertEqual(self.tick()["sent"], 1)
        self.assertFalse(Notice.objects.filter(kind=Notice.Kind.SUMMARY).exists())
        self.now += HOUR
        self.assertEqual(self.tick()["sent"], 1)
        self.now += DAY
        self.assertEqual(self.tick()["sent"], 1)
        self.assertIn("1 笔，最长等待 25 小时", self.api.send_message.call_args.args[1])

    def test_summary_is_cancelled_when_oldest_order_resolves_before_final_check(self):
        first = self.new_hold()
        self.new_hold()
        self.now += DAY + HOUR
        schedule_notifications(self.now)
        Notice.objects.exclude(kind=Notice.Kind.SUMMARY).update(status=Notice.Status.SENT)

        original = group_notices._message

        def resolve_after_render(*args):
            text = original(*args)
            self.resolve(first)
            return text

        with patch.object(group_notices, "_message", side_effect=resolve_after_render):
            result = self.tick()

        self.assertEqual(result["cancelled"], 1)
        self.api.send_message.assert_not_called()
        summary = Notice.objects.get(kind=Notice.Kind.SUMMARY)
        self.assertEqual(summary.status, Notice.Status.CANCELLED)

    def test_summary_is_cancelled_when_queue_changes_before_transport_final_check(self):
        first = self.new_hold()
        self.new_hold()
        self.now += DAY + HOUR
        schedule_notifications(self.now)
        Notice.objects.exclude(kind=Notice.Kind.SUMMARY).update(status=Notice.Status.SENT)

        outbound = []

        def send_message(chat_id, text):
            # 模拟传输器在 HTTP 请求前再次检查 polling_permitted。
            self.resolve(first)
            if not self.api.polling_permitted():
                raise TelegramNetworkDisabled("汇总快照已变化。")
            outbound.append((chat_id, text))

        self.api.send_message.side_effect = send_message
        result = self.tick()

        self.assertEqual(result["cancelled"], 1)
        self.assertEqual(outbound, [])
        self.api.send_message.assert_called_once()
        summary = Notice.objects.get(kind=Notice.Kind.SUMMARY)
        self.assertEqual(summary.status, Notice.Status.CANCELLED)

    def test_summary_is_cancelled_when_a_new_cycle_replaces_the_old_one_before_final_check(self):
        first = self.new_hold()
        second = self.new_hold()
        self.now += DAY + HOUR
        schedule_notifications(self.now)
        Notice.objects.exclude(kind=Notice.Kind.SUMMARY).update(status=Notice.Status.SENT)

        original = group_notices._message

        def replace_after_render(*args):
            text = original(*args)
            self.resolve(first)
            self.resolve(second)
            current = self.new_hold()
            current.manual_at = self.now + HOUR
            current.save(update_fields=["manual_at"])
            self.now += HOUR
            return text

        with patch.object(group_notices, "_message", side_effect=replace_after_render):
            result = self.tick()

        self.assertEqual(result["cancelled"], 1)
        self.api.send_message.assert_not_called()
        summary = Notice.objects.get(kind=Notice.Kind.SUMMARY)
        self.assertEqual(summary.status, Notice.Status.CANCELLED)

    def test_overlapping_hold_inherits_digest_clock_after_older_hold_is_resolved(self):
        old = self.new_hold()
        self.now += HOUR
        self.tick()
        self.now += HOUR
        self.new_hold()
        self.tick()
        self.now += HOUR
        self.tick()
        self.resolve(old)
        self.now += HOUR * 22
        self.assertEqual(self.tick()["sent"], 1)
        self.assertIn("1 笔，最长等待 23 小时", self.api.send_message.call_args.args[1])

    def test_stopping_during_probe_prevents_later_delivery(self):
        stopped = False

        def stop():
            nonlocal stopped
            stopped = True
            return TelegramBotIdentity(self.bot.telegram_id, "名字", None)

        self.api.get_me.side_effect = stop
        self.new_hold()
        self.assertEqual(self.tick(stopping=lambda: stopped)["cancelled"], 1)
        self.api.send_message.assert_not_called()

    def test_switch_generation_invalidates_an_in_progress_identity_probe(self):
        def resync():
            TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
            TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=True)
            return TelegramBotIdentity(self.bot.telegram_id, "名字", None)

        self.api.get_me.side_effect = resync
        self.new_hold()
        self.assertEqual(self.tick()["cancelled"], 1)
        self.api.send_message.assert_not_called()

    def test_disabled_bot_changed_identity_and_group_invalidation(self):
        request_test(operator_id=self.admin.pk, **self.request_fields())
        TelegramBot.objects.filter(pk=self.bot.pk).update(
            telegram_id=107, token_ciphertext=encrypt_text("107:offline"),
        )
        self.assertFalse(self.bot_row()["ready"])
        self.assertEqual(self.tick()["cancelled"], 1)
        self.api.get_me.assert_not_called()
        self.bind(self.chat_id)
        request_test(operator_id=self.admin.pk, **self.request_fields(self.peer))
        TelegramGroup.objects.filter(pk=self.group.pk).update(is_active=False)
        self.assertFalse(self.bot_row()["ready"])
        self.assertEqual(self.tick()["cancelled"], 1)
        self.other_api.get_me.assert_not_called()

    def test_resolution_during_identity_probe_cancels_without_sending(self):
        hold = self.new_hold()

        def resolve_before_send():
            self.resolve(hold)
            return TelegramBotIdentity(self.bot.telegram_id, "名字", None)

        self.api.get_me.side_effect = resolve_before_send
        self.assertEqual(self.tick()["cancelled"], 1)
        self.now += DAY * 2
        self.tick()
        self.api.send_message.assert_not_called()

    def test_group_rebinding_on_an_inflight_probe_does_not_redirect_pending_orders(self):
        self.new_hold()
        self.api.get_me.side_effect = lambda: (
            self.bind(None), TelegramBotIdentity(self.bot.telegram_id, "名字", None)
        )[1]
        self.assertEqual(self.tick()["cancelled"], 1)
        self.now += timedelta(minutes=1)
        self.bind(self.chat_id)
        self.now += HOUR
        self.tick()
        self.api.send_message.assert_not_called()

    def test_forbidden_is_terminal_and_does_not_block_other_bot(self):
        self.new_hold()
        self.new_hold(self.peer)
        self.api.send_message.side_effect = TelegramReplyRejected(403)
        result = self.tick()
        self.assertEqual((result["failed"], result["sent"]), (1, 1))
        self.assertIn("发言权限", self.bot_row()["last_notice"].detail)
        self.tick()
        self.api.send_message.assert_called_once()
        self.other_api.send_message.assert_called_once()
        self.assertEqual(SubscriptionHold.objects.filter(status="manual").count(), 2)

    def test_unknown_never_retries_and_crashed_sender_is_not_reclaimed(self):
        self.new_hold()
        self.api.send_message.side_effect = TimeoutError("私密错误内容")
        self.assertEqual(self.tick()["unknown"], 1)
        self.assertNotIn("私密", Notice.objects.get().detail)
        notice, _ = request_test(operator_id=self.admin.pk, **self.request_fields())
        Notice.objects.filter(pk=notice.pk).update(status="sending")
        self.now += timedelta(minutes=2)
        self.assertEqual(self.tick()["unknown"], 1)
        self.assertEqual(Notice.objects.filter(status="unknown").count(), 2)
        self.assertEqual(self.tick()["sent"], 0)
        self.api.send_message.assert_called_once()

    def test_rate_limit_is_per_sender_and_does_not_consume_retry_budget(self):
        self.new_hold()
        self.new_hold(self.peer)
        self.api.send_message.side_effect = TelegramRateLimited(60)
        counts = self.tick()
        self.assertEqual((counts["sent"], counts["retried"]), (1, 1))
        self.assertEqual(Notice.objects.get(bot=self.bot).attempts, 0)
        self.now += timedelta(seconds=59)
        self.tick()
        self.api.send_message.assert_called_once()
        self.now += timedelta(seconds=1)
        self.assertEqual(self.tick()["retried"], 1)
        self.assertEqual(Notice.objects.get(bot=self.bot).attempts, 0)
        self.now += timedelta(seconds=120)
        self.assertEqual(self.tick()["retried"], 1)
        self.assertEqual(Notice.objects.get(bot=self.bot).attempts, 0)
        self.api.send_message.side_effect = None
        self.now += timedelta(seconds=300)
        self.assertEqual(self.tick()["sent"], 1)
        self.assertEqual(self.api.send_message.call_count, 4)

    def test_identity_reply_rate_limit_refunds_claimed_attempt(self):
        self.new_hold()
        self.api.get_me.side_effect = TelegramReplyRejected(429)

        self.assertEqual(self.tick()["retried"], 1)
        notice = Notice.objects.get()
        self.assertEqual(notice.attempts, 0)
        self.assertEqual(notice.status, Notice.Status.PENDING)
        self.api.get_me.side_effect = None
        self.now += timedelta(seconds=30)
        self.assertEqual(self.tick()["sent"], 1)
        self.api.send_message.assert_called_once()

    def test_identity_http_429_refunds_claimed_attempt(self):
        self.new_hold()
        self.api.get_me.side_effect = HTTPError("https://telegram.test", 429, "rate limited", {}, None)

        self.assertEqual(self.tick()["retried"], 1)
        notice = Notice.objects.get()
        self.assertEqual(notice.attempts, 0)
        self.assertEqual(notice.status, Notice.Status.PENDING)
        self.api.get_me.side_effect = None
        self.now += timedelta(seconds=30)
        self.assertEqual(self.tick()["sent"], 1)
        self.api.send_message.assert_called_once()

    def test_rate_limit_uses_recovery_delay_after_prior_failures(self):
        self.new_hold()
        notice = request_test(operator_id=self.admin.pk, **self.request_fields())[0]
        Notice.objects.filter(pk=notice.pk).update(
            attempts=3,
            status=Notice.Status.PENDING,
            next_attempt_at=self.now,
            expires_at=self.now + timedelta(seconds=120),
        )
        self.api.get_me.side_effect = TelegramRateLimited(30)
        self.assertEqual(self.tick()["retried"], 1)
        notice.refresh_from_db()
        self.assertEqual(notice.status, Notice.Status.PENDING)
        self.assertEqual(notice.attempts, 3)
        self.assertEqual(notice.next_attempt_at, self.now + timedelta(seconds=30))

    def test_identity_rate_limit_refunds_claimed_attempt_and_keeps_retry_budget(self):
        self.new_hold()
        self.api.get_me.side_effect = TelegramRateLimited(60)

        for attempt in range(4):
            with self.subTest(attempt=attempt + 1):
                self.assertEqual(self.tick()["retried"], 1)
                notice = Notice.objects.get()
                self.assertEqual(notice.attempts, 0)
                self.assertEqual(notice.status, Notice.Status.PENDING)
                if attempt == 0:
                    deadline = self.now + timedelta(seconds=60)
                    self.assertEqual(notice.next_attempt_at, deadline)
                    self.assertEqual(Digest.objects.get(bot=self.bot).retry_at, deadline)
                    self.bot.refresh_from_db()
                    self.assertEqual(self.bot.private_support_retry_at, deadline)
                self.now += timedelta(seconds=60)

        self.api.get_me.side_effect = None
        self.assertEqual(self.tick()["sent"], 1)
        self.api.send_message.assert_called_once()
        self.assertEqual(Notice.objects.get().attempts, 1)

    def test_switch_and_shutdown_prevent_outbound_requests(self):
        self.new_hold()
        self.tick(stopping=lambda: True)
        self.network.enabled = False
        self.network.save()
        self.tick()
        self.network.enabled = True
        self.network.save()
        for key in ("subscriptions", "commerce", "telegram"):
            ModuleSwitch.objects.create(pk=key, enabled=False)
            self.tick()
            ModuleSwitch.objects.filter(pk=key).delete()
        self.api.get_me.assert_not_called()
        self.assertEqual(self.tick()["sent"], 1)

    def test_disabled_bot_or_wrong_identity_sends_nothing(self):
        self.new_hold()
        self.new_hold(self.peer)
        self.api.get_me.return_value = TelegramBotIdentity(102, "另一身份", None)
        TelegramBot.objects.filter(pk=self.peer.pk).update(enabled=False)
        self.assertEqual(self.tick()["failed"], 2)
        self.api.send_message.assert_not_called()
        self.other_api.get_me.assert_not_called()

    def test_overlapping_batches_only_one_send(self):
        self.new_hold()
        self.api.send_message.side_effect = lambda *args: self.tick()
        self.assertEqual(self.tick()["sent"], 1)
        self.api.send_message.assert_called_once()

    def test_stale_binding_replay_and_access(self):
        args = self.request_fields()
        notice, created = request_test(operator_id=self.admin.pk, **args)
        self.assertTrue(created)
        self.assertEqual(request_test(operator_id=self.admin.pk, **args), (notice, False))
        with self.assertRaises(GroupConflict):
            request_test(
                operator_id=self.admin.pk, **{**self.request_fields(self.peer), "request_id": args["request_id"]},
            )
        self.bind(self.chat_id)
        self.assertEqual(read_group()["version"], args["version"])
        self.bind(None)
        self.assertEqual(Notice.objects.get().status, "cancelled")
        with self.assertRaises(GroupConflict):
            request_test(operator_id=self.admin.pk, **args)
        get_user_model().objects.filter(pk=self.admin.pk).update(is_superuser=False)
        with self.assertRaises(PermissionDenied):
            self.bind(self.chat_id)


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class GroupApiTests(GroupFixtures):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_login(self.admin)

    def test_config_roundtrip_and_sender_test(self):
        response = self.client.get(GROUP_URL)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        doc = response.json()
        self.assertEqual(doc["chat_id"], self.chat_id)
        self.assertEqual(len(doc["groups"]), 1)
        self.assertEqual({b["id"] for b in doc["bots"] if b["ready"]}, {self.bot.pk, self.peer.pk})
        args = self.request_fields()
        first = self.client.post(TEST_URL, args, format="json")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(self.client.post(TEST_URL, args, format="json").status_code, 200)
        self.assertEqual(self.client.post(TEST_URL, self.request_fields(), format="json").status_code, 409)
        self.assertEqual(Notice.objects.count(), 1)
        self.assertEqual(self.tick()["sent"], 1)
        self.assertIn("管理群验收测试", self.api.send_message.call_args.args[1])
        self.assertEqual(self.bot_row(self.client.get(GROUP_URL).json())["last_test"]["status"], "sent")
        response = self.client.patch(GROUP_URL, {"version": doc["version"], "chat_id": None}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["chat_id"])
        stale = self.client.patch(GROUP_URL, {"version": doc["version"], "chat_id": self.chat_id}, format="json")
        self.assertEqual(stale.status_code, 409)

    def test_module_disabled_blocks_read_write_and_test(self):
        for module in ("subscriptions", "commerce"):
            record = ModuleSwitch.objects.create(pk=module, enabled=False)
            self.assertEqual(self.client.get(GROUP_URL).status_code, 403)
            self.assertEqual(self.client.patch(GROUP_URL, {}, format="json").status_code, 403)
            self.assertEqual(self.client.post(TEST_URL, self.request_fields(), format="json").status_code, 403)
            record.delete()
        self.assertFalse(Notice.objects.exists())

    def test_validation_auth_and_network(self):
        for invalid in (0, 1, 1.2, True, "0", "-0", "-001", "-9223372036854775809", self.group.telegram_id):
            data = {"version": self.config["version"], "chat_id": invalid}
            self.assertEqual(self.client.patch(GROUP_URL, data, format="json").status_code, 400)
        self.assertEqual(self.client.post(TEST_URL, {**self.request_fields(), "text": "自定义"}, format="json").status_code, 400)
        self.network.enabled = False
        self.network.save()
        self.assertEqual(self.client.post(TEST_URL, self.request_fields(), format="json").status_code, 409)
        self.assertFalse(Notice.objects.exists())
        csrf = APIClient(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        self.assertEqual(csrf.patch(GROUP_URL, {}, format="json").status_code, 403)
        staff = get_user_model().objects.create_user("operator", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(GROUP_URL).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(GROUP_URL).status_code, 401)
