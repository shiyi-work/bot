"""用合成订单、可控时钟和假传输验证私人提醒的授权、额度和投递边界。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import sleep
from unittest.mock import patch
from uuid import uuid4

from django.db import OperationalError, connections
from django.test import TestCase, TransactionTestCase

from botcore.bot.transport import TelegramBotIdentity, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected
from botcore.crypto import encrypt_text
from botcore.models import (
    ModuleSwitch, ShopAccount, ShopOrder, ShopProduct, SubscriptionService, TelegramBot,
    TelegramBotUser, TelegramUser,
)
from botcore.subscriptions import reminder_delivery as delivery
from botcore.subscriptions.reminder_models import ReminderDelivery, ReminderPlan, ReminderSelection
from botcore.subscriptions.reminders import (
    ReminderError, create_reminder, delete_reminder, edit_reminder, pause_reminder, reminder_state, resume_reminder,
    select_reminders,
)


class ReminderFixture:
    start = datetime(2030, 1, 1, 1, tzinfo=UTC)
    due = start + timedelta(minutes=2)
    cutoff = start + timedelta(days=1)

    def setUp(self):
        super().setUp()
        delivery.reset_reminder_scheduler()
        self.addCleanup(delivery.reset_reminder_scheduler)
        self.transport = self.enterContext(patch.object(delivery, "TelegramBotAPITransport")).return_value
        self.transport.get_me.return_value = TelegramBotIdentity(301, "合成机器人", None)
        self.send = self.transport.send_message_with_id
        self.send.return_value = 53
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=self.start))
        self.bot = TelegramBot.objects.create(
            telegram_id=301, enabled=True, name="测试", token_ciphertext=encrypt_text("301:simulated"),
        )
        self.user = TelegramUser.objects.create(telegram_id=2**53 + 1)
        TelegramBotUser.objects.create(bot=self.bot, user=self.user, private_seen=True, private_telegram_bot_id=301)
        self.account = ShopAccount.objects.create(bot=self.bot, user=self.user, telegram_bot_id=301)
        self.service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=301, kind="reminder", key="alarm", name="提醒",
        )
        self.scope = (self.account.pk, self.service.pk)
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="测试日卡", currency="TRX", price_sun=1, subscription_days=1,
            reminder_limit=5, service=self.service,
        )
        self.order = self.term(self.start, 5)
        ModuleSwitch.objects.update_or_create(key="telegram", defaults={"enabled": True, "version": 1})

    def term(self, start, limit):
        return ShopOrder.objects.create(
            account=self.account, request_id=uuid4(), service=self.service, product=self.product,
            product_name="日卡", quantity=1, currency="TRX", unit_price_sun=1, total_sun=1,
            subscription_days=1, subscription_starts_at=start, subscription_expires_at=start + timedelta(days=1),
            reminder_limit=limit, status="delivered", created_at=self.start, delivered_at=self.start,
        )

    def create(self, kind="daily", when=None, text="测试正文", request=None):
        return create_reminder(
            *self.scope, request_id=request or uuid4(), kind=kind, next_at=when or self.due, text=text,
        )

    def tick(self, when):
        self.clock.return_value = when
        return delivery.deliver_reminder_batch()

    def state(self):
        return reminder_state(*self.scope)


class ReminderManagementTests(ReminderFixture, TestCase):
    def test_empty_overlong_past_naive_and_unrecognized_schedules(self):
        for args in (
            {"text": " \t"}, {"text": "a" * 1001}, {"kind": "invalid"}, {"when": self.start},
            {"when": self.start - timedelta(seconds=1)}, {"when": self.due.replace(tzinfo=None)},
        ):
            with self.subTest(args=list(args)), self.assertRaises(ReminderError):
                self.create(**args)
        self.assertFalse(ReminderPlan.objects.exists())
        self.assertEqual(self.create(text="字" * 1000).text, "字" * 1000)

    def test_create_replay_does_not_apply_a_pending_term(self):
        earlier = self.create(when=self.cutoff + timedelta(minutes=1))
        request = uuid4()
        plan = self.create(request=request, when=self.cutoff + timedelta(minutes=30))
        renewal = self.term(self.cutoff, 1)
        self.clock.return_value = self.cutoff

        replay = create_reminder(
            *self.scope, request_id=request, kind=plan.kind, next_at=plan.next_at, text=plan.text,
        )

        plan.refresh_from_db()
        earlier.refresh_from_db()
        self.assertEqual(replay.pk, plan.pk)
        self.assertEqual((plan.status, earlier.status), (ReminderPlan.Status.ACTIVE, ReminderPlan.Status.ACTIVE))
        self.assertFalse(ReminderSelection.objects.filter(order=renewal).exists())

    def test_ciphertext_replay_edit_delete_and_tombstone(self):
        request = uuid4()
        content = "fernet:测试个人内容"
        plan = self.create(request=request, text=content)
        self.assertNotIn(content, plan.ciphertext)
        self.assertEqual(plan.text, content)
        self.assertEqual(self.create(request=request, text=content), plan)
        with self.assertRaises(ReminderError):
            self.create(request=request)
        updated = edit_reminder(*self.scope, plan.pk, version=1, text="新内容", kind="once", next_at=self.due)
        self.assertEqual(self.create(request=request, text=content).text, "新内容")
        with self.assertRaises(ReminderError):
            pause_reminder(*self.scope, plan.pk, version=1)
        delete_reminder(*self.scope, plan.pk, version=updated.version)
        self.assertEqual(self.create(request=request, text=content).ciphertext, "")
        self.assertEqual(self.state().plans, [])
        self.assertEqual(ReminderPlan.objects.count(), 1)

    def test_scope_and_identity_are_checked_for_every_action(self):
        plan = self.create()
        other = ShopAccount.objects.create(
            bot=self.bot, telegram_bot_id=301, user=TelegramUser.objects.create(telegram_id=123),
        )
        self.assertEqual(reminder_state(other.pk, self.service.pk).plans, [])
        with self.assertRaises(ReminderError):
            delete_reminder(other.pk, self.service.pk, plan.pk, version=1)
        other_bot = TelegramBot.objects.create(telegram_id=302, enabled=True, name="其他")
        other_service = SubscriptionService.objects.create(
            bot=other_bot, telegram_bot_id=302, kind="reminder", key="alarm", name="提醒",
        )
        with self.assertRaises(ReminderError):
            reminder_state(self.account.pk, other_service.pk)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=303)
        with self.assertRaises(ReminderError):
            self.state()
        self.assertEqual(self.tick(self.due)["missed"], 1)
        self.transport.get_me.assert_not_called()
        self.send.assert_not_called()

    def test_full_edit_release_once_and_pause_expiry(self):
        once = self.create("once")
        daily = self.create(when=self.due + timedelta(minutes=1))
        weekly = self.create("weekly", when=self.due + timedelta(minutes=2))
        later = self.cutoff + timedelta(hours=2)
        self.create(when=later)
        self.create(when=later)
        with self.assertRaises(ReminderError):
            self.create()
        edit_reminder(*self.scope, once.pk, version=1, kind="once", next_at=self.due, text="新内容")
        pause_reminder(*self.scope, daily.pk, version=1)
        self.create(when=later)
        with self.assertRaises(ReminderError):
            resume_reminder(*self.scope, daily.pk, version=2)
        delete_reminder(*self.scope, weekly.pk, version=1)
        self.create(when=later)
        self.assertEqual(self.tick(self.due)["sent"], 1)
        self.send.assert_called_once_with(self.user.telegram_id, "【私人定时提醒】\n新内容")
        self.assertEqual(self.state().used, 4)
        self.clock.return_value = self.due + timedelta(minutes=10)
        active = resume_reminder(*self.scope, daily.pk, version=2)
        self.assertEqual(active.next_at, daily.next_at + timedelta(days=1))
        self.assertEqual(self.state().used, 5)
        with self.assertRaises(ReminderError):
            self.create(when=later)

    def test_expiry_keeps_view_and_delete_but_not_paid_actions(self):
        plan = self.create(when=self.cutoff)
        self.clock.return_value = self.cutoff
        state = self.state()
        self.assertIsNone(state.term)
        self.assertEqual(state.plans[0].text, plan.text)
        with self.assertRaises(ReminderError):
            self.create(when=self.cutoff + timedelta(minutes=10))
        with self.assertRaises(ReminderError):
            pause_reminder(*self.scope, plan.pk, version=1)
        delete_reminder(*self.scope, plan.pk, version=1)
        self.assertEqual(self.state().plans, [])

    def test_sold_out_disabled_service_and_product_do_not_revoke_paid_term(self):
        self.create()
        ShopProduct.objects.update(enabled=False, stock=0, reminder_limit=1)
        SubscriptionService.objects.update(enabled=False)
        self.assertEqual(self.state().limit, 5)
        self.assertEqual(self.tick(self.due)["sent"], 1)

    def test_menu_checked_before_renewal_cannot_mutate_after_term_switch(self):
        plan = self.create(when=self.cutoff + timedelta(minutes=30))
        renewal = self.term(self.cutoff, 5)
        self.clock.return_value = self.cutoff
        with self.assertRaises(ReminderError):
            pause_reminder(*self.scope, plan.pk, version=1, expected_term_id=self.order.pk)
        self.assertEqual(self.state().used, 1)
        pause_reminder(*self.scope, plan.pk, version=1, expected_term_id=renewal.pk)
        self.assertEqual(self.state().used, 0)

    def test_delete_confirmation_binds_to_one_term_or_one_expired_gap(self):
        plan = self.create(when=self.cutoff + timedelta(days=5))
        initial = self.state().delete_term_id
        self.clock.return_value = self.cutoff
        expired = self.state().delete_term_id
        self.assertEqual((initial, expired), (self.order.pk, -self.order.pk))

        def delete(version):
            delete_reminder(*self.scope, plan.pk, version=1, expected_term_id=version)

        with self.assertRaises(ReminderError):
            delete(initial)
        repurchase = self.term(self.cutoff + timedelta(days=1), 5)
        self.clock.return_value = repurchase.subscription_starts_at
        with self.assertRaises(ReminderError):
            delete(expired)
        self.clock.return_value = repurchase.subscription_expires_at
        with self.assertRaises(ReminderError):
            delete(expired)
        delete(self.state().delete_term_id)
        self.assertFalse(self.state().plans)


class ReminderDowngradeTests(ReminderFixture, TestCase):
    def prepare(self, quantity, new_limit):
        ShopOrder.objects.filter(pk=self.order.pk).update(reminder_limit=quantity)
        self.upcoming = self.term(self.cutoff, new_limit)
        return [self.create(when=self.cutoff + timedelta(minutes=i)) for i in range(quantity)]

    def choose(self, plans, version=0):
        select_reminders(
            *self.scope, order_id=self.upcoming.pk, plan_ids=[plan.pk for plan in plans], version=version,
        )

    def test_choose_five_first_due_omitted_and_stale_write_rejected(self):
        plans = self.prepare(6, 5)
        self.choose(plans[1:])
        self.choose(plans[1:])
        with self.assertRaises(ReminderError):
            self.choose(plans[:2])
        with self.assertRaises(ReminderError):
            self.choose(plans, 1)
        state = self.state()
        self.assertEqual((state.used, state.limit, state.selection_version), (6, 6, 1))
        self.assertEqual(state.selected_ids, [plan.pk for plan in plans[1:]])
        self.assertEqual(self.tick(self.cutoff)["sent"], 0)
        self.send.assert_not_called()
        state = self.state()
        self.assertEqual((state.used, state.limit), (5, 5))
        self.assertEqual(state.plans[0].pause_reason, "quota")
        self.assertEqual(self.tick(plans[1].next_at)["sent"], 1)
        with self.assertRaises(ReminderError):
            self.choose([], 1)

    def test_no_selection_18_to_10_stable_tie_and_quota_once(self):
        plans = self.prepare(18, 10)
        ReminderPlan.objects.update(next_at=self.cutoff + timedelta(hours=3))
        self.tick(self.cutoff)
        state = self.state()
        self.assertEqual([plan.pk for plan in state.plans if plan.status == "active"], [p.pk for p in plans[:10]])
        self.assertEqual(sum(p.pause_reason == "quota" for p in state.plans), 8)
        pause_reminder(*self.scope, plans[0].pk, version=1)
        resume_reminder(*self.scope, plans[11].pk, version=2)
        delivery.reset_reminder_scheduler()
        self.tick(self.cutoff)
        self.assertEqual(self.state().plans[11].status, "active")
        self.assertTrue(ReminderSelection.objects.filter(order=self.upcoming, applied_at=self.cutoff).exists())

    def test_partial_selection_uses_changed_times_and_only_remaining_active_plans(self):
        plans = self.prepare(18, 10)
        self.choose(plans[-6:])
        delete_reminder(*self.scope, plans[-1].pk, version=1)
        pause_reminder(*self.scope, plans[-2].pk, version=1)
        edit_reminder(
            *self.scope, plans[1].pk, version=1, kind="weekly", text="推迟", next_at=self.cutoff + timedelta(hours=1),
        )
        delivery.reset_reminder_scheduler()
        self.tick(self.cutoff)
        state = self.state()
        self.assertEqual([p.pk for p in state.plans if p.status == "active"], [
            plans[i].pk for i in (0, 2, 3, 4, 5, 6, 12, 13, 14, 15)
        ])
        self.assertEqual(state.plans[-1].pause_reason, "buyer")
        self.send.assert_called_once()

    def test_restart_crosses_low_then_higher_term_does_not_resume_auto_paused_plans(self):
        plans = self.prepare(3, 1)
        self.term(self.cutoff + timedelta(days=1), 5)
        self.tick(self.cutoff + timedelta(days=1, hours=1))
        state = self.state()
        self.assertEqual((state.used, state.limit), (1, 5))
        self.assertEqual([p.pk for p in state.plans if p.pause_reason == "quota"], [p.pk for p in plans[1:]])
        self.send.assert_not_called()


class ReminderRenewalTests(ReminderFixture, TestCase):
    # 买家下单时间精确到微秒，提醒按整分钟触发，两次正常轮询可能跨过交接点。
    start = ReminderFixture.start + timedelta(milliseconds=500)
    cutoff = start + timedelta(days=1)
    due = cutoff - timedelta(milliseconds=500)

    def test_continuous_renewal_preserves_first_poll_across_boundary(self):
        self.term(self.cutoff, 5)
        plans = [self.create(kind) for kind in ("once", "daily", "weekly")]
        self.tick(self.due - timedelta(milliseconds=250))
        result = self.tick(self.due + timedelta(milliseconds=750))
        self.assertEqual((result["sent"], result["missed"]), (3, 0))
        self.tick(self.due + timedelta(seconds=1, milliseconds=750))
        self.assertEqual(self.send.call_count, 3)
        for plan in plans:
            self.assertEqual(plan.deliveries.get().scheduled_at, self.due)

    def test_menu_does_not_consume_trigger_during_continuous_renewal(self):
        self.term(self.cutoff, 5)
        self.create()
        self.tick(self.due - timedelta(milliseconds=250))
        self.clock.return_value = self.cutoff
        self.assertEqual(self.state().used, 1)
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["sent"], 1)

    def test_repurchase_after_one_microsecond_gap_never_bridges_terms(self):
        self.term(self.cutoff + timedelta(microseconds=1), 5)
        self.create()
        self.tick(self.due - timedelta(milliseconds=250))
        self.tick(self.cutoff + timedelta(milliseconds=250))
        self.send.assert_not_called()
        self.assertEqual(ReminderDelivery.objects.get().status, "missed")

    def test_restart_at_boundary_still_skips_previous_trigger(self):
        self.term(self.cutoff, 5)
        self.create("once")
        self.tick(self.due - timedelta(milliseconds=250))
        delivery.reset_reminder_scheduler()
        self.assertEqual(self.tick(self.cutoff)["missed"], 1)
        self.send.assert_not_called()

    def test_downgrade_during_preflight_only_sends_retained_plan(self):
        renewal = self.term(self.cutoff, 1)
        excluded, retained = self.create(), self.create()
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[retained.pk], version=0)

        def cross_boundary():
            self.clock.return_value = self.cutoff
            return TelegramBotIdentity(301, "合成机器人", None)

        self.transport.get_me.side_effect = cross_boundary
        self.assertEqual(self.tick(self.due)["sent"], 1)
        excluded.refresh_from_db()
        self.assertEqual(excluded.pause_reason, "quota")
        self.assertEqual(retained.deliveries.get().status, "sent")
        self.send.assert_called_once()

    def _switch_after_reservation(self, kind, *, selected, open_menu=False):
        renewal = self.term(self.cutoff, 1)
        first, second = self.create(kind), self.create()
        if selected:
            select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[second.pk], version=0)
        reserve = delivery._reserve

        def cross_boundary(*args):
            result = reserve(*args)
            self.clock.return_value = self.cutoff
            if open_menu:
                self.state()
            return result

        with patch.object(delivery, "_reserve", side_effect=cross_boundary):
            self.assertEqual(self.tick(self.due)["sent"], 1)
        excluded, retained = (first, second) if selected else (second, first)
        excluded.refresh_from_db()
        self.assertEqual(excluded.pause_reason, "quota")
        self.assertFalse(excluded.deliveries.filter(requested_at__isnull=False).exists())
        self.assertEqual(retained.deliveries.get().status, "sent")
        self.tick(self.cutoff + timedelta(seconds=1))
        self.send.assert_called_once()

    def test_quota_is_rechecked_when_term_switches_after_reservation(self):
        self._switch_after_reservation("daily", selected=True)

    def test_claimed_once_does_not_bypass_explicit_choice(self):
        self._switch_after_reservation("once", selected=True, open_menu=True)

    def test_unselected_tie_uses_scheduled_time_before_claim(self):
        self._switch_after_reservation("daily", selected=False)

    def test_claimed_once_can_still_win_default_order(self):
        self._switch_after_reservation("once", selected=False)

    def test_attempted_once_with_unknown_result_no_longer_occupies_quota(self):
        self.term(self.cutoff, 1)
        first = self.create("once")
        second = self.create(when=self.due + timedelta(minutes=1))
        self.send.side_effect = TimeoutError()
        self.assertEqual(self.tick(self.due)["unknown"], 1)
        self.assertIsNone(first.deliveries.get().reserved_version)
        self.send.side_effect = None
        self.tick(self.cutoff)
        self.assertEqual(self.tick(second.next_at)["sent"], 1)
        self.assertEqual(self.send.call_count, 2)

    def test_last_transport_check_crossing_boundary_reapplies_quota_before_issue(self):
        renewal = self.term(self.cutoff, 1)
        first, second = self.create(), self.create()
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[second.pk], version=0)
        pending = delivery.pending_terms
        issued = []

        def during_lookup(now):
            result = pending(now)
            self.clock.return_value = self.cutoff
            return result

        def transmit(*_args):
            with patch.object(delivery, "pending_terms", side_effect=during_lookup):
                if not self.transport.polling_permitted():
                    raise TelegramNetworkDisabled()
            issued.append(self.clock.return_value)
            return 53

        self.send.side_effect = transmit
        self.tick(self.due - timedelta(milliseconds=250))
        self.assertEqual(self.tick(self.cutoff - timedelta(milliseconds=1))["sent"], 1)
        self.assertEqual(issued, [self.cutoff])
        self.assertEqual(first.deliveries.get().status, "missed")
        self.assertEqual(second.deliveries.get().status, "sent")


class ReminderDeliveryTests(ReminderFixture, TestCase):
    def test_more_than_one_batch_at_same_tick_is_fully_delivered_before_next_poll(self):
        size = delivery.MAX_BATCH + 1
        ShopOrder.objects.update(reminder_limit=size)
        template = self.create("once")
        ReminderPlan.objects.bulk_create([
            ReminderPlan(
                account=self.account, service=self.service, request_id=uuid4(), request_digest="test",
                kind="once", next_at=self.due, ciphertext=template.ciphertext,
            ) for _ in range(size - 1)
        ])
        self.tick(self.due - timedelta(milliseconds=650))
        counts = self.tick(self.due + timedelta(milliseconds=420))
        self.assertEqual((counts["sent"], counts["missed"]), (size, 0))
        self.assertEqual(ReminderDelivery.objects.filter(status="sent").values("plan_id").distinct().count(), size)
        self.tick(self.due + timedelta(seconds=1, milliseconds=420))
        self.assertEqual(self.send.call_count, size)

    def test_permission_loss_or_stop_between_pages_cannot_replay_remaining_plans(self):
        for index, reason in enumerate(("network", "bot", "restart")):
            with self.subTest(reason=reason), patch.object(delivery, "MAX_BATCH", 1):
                scheduled = self.due + timedelta(minutes=index)
                self.create("once", when=scheduled)
                second = self.create("once", when=scheduled)
                self.tick(scheduled - timedelta(milliseconds=500))
                stopped = False

                def interrupt(*_args):
                    nonlocal stopped
                    if reason == "network":
                        ModuleSwitch.objects.filter(key="telegram").update(enabled=False, version=2)
                    elif reason == "bot":
                        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
                    else:
                        stopped = True
                    return 17

                self.send.side_effect = interrupt
                self.clock.return_value = scheduled + timedelta(milliseconds=250)
                delivery.deliver_reminder_batch(stopping=lambda: stopped)
                self.assertEqual(self.send.call_count, index + 1)
                ModuleSwitch.objects.filter(key="telegram").update(enabled=True, version=3)
                TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=True)
                delivery.reset_reminder_scheduler()
                self.tick(scheduled + timedelta(milliseconds=500))
                self.assertEqual(self.send.call_count, index + 1)
                self.assertEqual(second.deliveries.get().status, "missed")

    def test_outage_records_entitled_and_expired_periods_by_scheduled_time(self):
        once = self.create("once")
        daily = self.create("daily")
        counts = self.tick(self.due + timedelta(days=3, minutes=1))
        self.assertEqual(once.deliveries.get().status, "missed")
        self.assertEqual((counts["missed"], counts["expired"]), (2, 1))
        self.assertEqual(list(daily.deliveries.order_by("scheduled_at").values_list("scheduled_at", "status")), [
            (self.due, "missed"), (self.due + timedelta(days=1), "expired"),
        ])
        self.assertFalse(ReminderDelivery.objects.filter(requested_at__isnull=False).exists())
        self.send.assert_not_called()

    def test_outage_across_repurchase_distinguishes_old_term_gap_and_new_term(self):
        plan = self.create("daily")
        self.term(self.start + timedelta(days=2), 5)
        recovery = self.due + timedelta(days=2, minutes=30)
        self.tick(recovery)
        self.assertEqual(list(plan.deliveries.order_by("scheduled_at").values_list("scheduled_at", "status")), [
            (self.due, "missed"), (self.due + timedelta(days=1), "expired"),
            (self.due + timedelta(days=2), "missed"),
        ])
        delivery.reset_reminder_scheduler()
        self.tick(recovery)
        self.assertEqual(plan.deliveries.count(), 3)
        self.send.assert_not_called()

    def test_bounded_batch_prioritizes_current_trigger_over_stale_records(self):
        missed = self.create("once")
        current = self.create("once", when=self.due + timedelta(minutes=5))
        with patch.object(delivery, "MAX_BATCH", 1):
            self.assertEqual(self.tick(current.next_at)["sent"], 1)
            self.assertFalse(missed.deliveries.exists())
            self.assertEqual(self.tick(current.next_at)["missed"], 1)
        self.assertEqual(current.deliveries.get().status, "sent")
        self.assertEqual(missed.deliveries.get().status, "missed")
        self.send.assert_called_once()

    def test_clock_interruption_or_restarts_skip_old_slots_then_send_at_next_schedule(self):
        once, daily, weekly = [self.create(kind) for kind in ("once", "daily", "weekly")]
        self.tick(self.start)
        self.assertEqual(self.tick(self.due + timedelta(minutes=3))["missed"], 3)
        delivery.reset_reminder_scheduler()
        self.tick(self.due + timedelta(minutes=4))
        self.assertEqual(ReminderDelivery.objects.count(), 3)
        self.send.assert_not_called()
        for plan in (once, daily, weekly):
            plan.refresh_from_db()
        self.assertEqual(once.status, "ended")
        self.assertEqual(daily.next_at, self.due + timedelta(days=1))
        self.assertEqual(weekly.next_at, self.due + timedelta(days=7))
        self.term(self.cutoff, 5)
        self.assertEqual(self.tick(daily.next_at)["sent"], 1)
        self.term(self.start + timedelta(days=7), 5)
        self.assertEqual(self.tick(weekly.next_at)["sent"], 2)
        self.assertEqual(self.send.call_count, 3)

    def test_startup_uses_exact_instant_and_next_healthy_tick_covers_elapsed_time(self):
        recovery = self.due + timedelta(milliseconds=900)
        late = self.create("once")
        exact = self.create("once", when=recovery)
        following = self.create("once", when=recovery + timedelta(microseconds=1))
        counts = self.tick(recovery)
        self.assertEqual((counts["missed"], counts["sent"]), (1, 1))
        self.assertEqual(late.deliveries.get().status, "missed")
        self.assertIsNone(late.deliveries.get().requested_at)
        self.assertEqual(exact.deliveries.get().status, "sent")
        self.assertEqual(self.tick(recovery + timedelta(seconds=1))["sent"], 1)
        self.assertEqual(following.deliveries.get().status, "sent")
        self.assertEqual(self.send.call_count, 2)

    def test_restart_or_permission_change_in_same_second_skips_elapsed_trigger(self):
        for i, reason in enumerate(("restart", "network", "module", "gap")):
            with self.subTest(reason=reason):
                scheduled = self.due + timedelta(minutes=i)
                plan = self.create("daily", when=scheduled)
                self.tick(scheduled - timedelta(seconds=3 if reason == "gap" else 1))
                if reason == "restart":
                    delivery.reset_reminder_scheduler()
                elif reason == "network":
                    ModuleSwitch.objects.filter(key="telegram").update(enabled=True, version=3)
                elif reason == "module":
                    ModuleSwitch.objects.create(key="subscriptions", enabled=True, version=2)
                self.assertEqual(self.tick(scheduled + timedelta(microseconds=1))["missed"], 1)
                self.assertIsNone(plan.deliveries.get().requested_at)
                plan.refresh_from_db()
                self.assertEqual(plan.next_at, scheduled + timedelta(days=1))
        self.transport.get_me.assert_not_called()
        self.send.assert_not_called()

    def test_continuous_poll_crossing_trigger_sends_once_despite_fractional_delay(self):
        self.create("once")
        self.create("daily")
        self.tick(self.due - timedelta(milliseconds=250))
        self.assertEqual(self.tick(self.due + timedelta(milliseconds=900))["sent"], 2)
        delivery.reset_reminder_scheduler()
        self.tick(self.due + timedelta(milliseconds=950))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(ReminderDelivery.objects.filter(message_id=53, status="sent").count(), 2)

    def test_network_or_module_off_and_rapid_reopen_fail_closed(self):
        self.create("once")
        ModuleSwitch.objects.filter(key="telegram").update(enabled=False)
        self.tick(self.due)
        self.transport.get_me.assert_not_called()
        ModuleSwitch.objects.filter(key="telegram").update(enabled=True, version=2)
        self.tick(self.due)
        self.send.assert_not_called()
        second = self.due + timedelta(minutes=10)
        self.create("once", when=second)

        def reopen():
            ModuleSwitch.objects.create(key="commerce", enabled=True, version=2)
            return TelegramBotIdentity(301, "合成机器人", None)

        self.transport.get_me.side_effect = reopen
        self.assertEqual(self.tick(second)["missed"], 1)
        self.send.assert_not_called()

    def test_user_private_evidence_token_and_get_me_mismatch(self):
        self.create()
        TelegramBotUser.objects.update(private_telegram_bot_id=302)
        self.tick(self.due)
        self.transport.get_me.assert_not_called()
        TelegramBotUser.objects.update(private_telegram_bot_id=301)
        self.create(when=self.due + timedelta(minutes=1))
        TelegramBot.objects.update(token_ciphertext=encrypt_text("302:simulated"))
        self.tick(self.due + timedelta(minutes=1))
        self.transport.get_me.assert_not_called()
        TelegramBot.objects.update(token_ciphertext=encrypt_text("301:simulated"))
        self.create(when=self.due + timedelta(minutes=2))
        self.transport.get_me.return_value = TelegramBotIdentity(302, "其他", None)
        self.tick(self.due + timedelta(minutes=2))
        self.send.assert_not_called()

    def test_edit_pause_delete_during_get_me_discards_old_content(self):
        edited, paused, deleted = [self.create() for _ in range(3)]
        new_time = self.due + timedelta(minutes=15)

        def change():
            edit_reminder(*self.scope, edited.pk, version=1, kind="once", text="已修改", next_at=new_time)
            pause_reminder(*self.scope, paused.pk, version=1)
            delete_reminder(*self.scope, deleted.pk, version=1)
            return TelegramBotIdentity(301, "合成机器人", None)

        self.transport.get_me.side_effect = change
        self.tick(self.due)
        self.send.assert_not_called()
        self.transport.get_me.side_effect = None
        self.tick(new_time)
        self.send.assert_called_once_with(self.user.telegram_id, "【私人定时提醒】\n已修改")

    def test_unknown_never_resent_even_after_restart_and_late_result_matches_original(self):
        plan = self.create("once")
        self.send.side_effect = TimeoutError("模拟响应丢失")
        self.assertEqual(self.tick(self.due)["unknown"], 1)
        record = plan.deliveries.get()
        self.assertIsNotNone(record.requested_at)
        self.assertIsNone(record.accepted_at)
        delivery.reset_reminder_scheduler()
        self.tick(self.due)
        self.send.assert_called_once()
        self.clock.return_value = self.cutoff + timedelta(minutes=2)
        self.assertTrue(delivery.record_acceptance(record.pk, 99))
        self.assertFalse(delivery.record_acceptance(record.pk, 100))
        record.refresh_from_db()
        self.assertEqual((record.message_id, record.status, record.accepted_at), (99, "sent", self.clock.return_value))

    def test_crash_after_send_preserves_unknown_and_does_not_retry(self):
        plan = self.create()
        with patch.object(delivery, "record_acceptance", side_effect=RuntimeError("模拟退出")):
            with self.assertRaises(RuntimeError):
                self.tick(self.due)
        self.tick(self.due)
        self.send.assert_called_once()
        self.assertEqual(plan.deliveries.get().status, "unknown")
        plan.refresh_from_db()
        self.assertGreater(plan.next_at, self.due)

    def test_rate_limit_and_hard_failure_no_retry(self):
        self.create()
        self.create("once")
        self.create("weekly")
        self.send.side_effect = [TelegramReplyRejected(403), TelegramRateLimited(30)]
        counts = self.tick(self.due)
        self.assertEqual((counts["failed"], counts["missed"]), (2, 1))
        self.tick(self.due + timedelta(seconds=32))
        self.assertEqual(self.send.call_count, 2)

    def test_expiry_exact_cutoff_and_late_receipt_separate(self):
        self.create(when=self.cutoff)
        earlier = self.create("once", when=self.cutoff - timedelta(seconds=1))

        def slow_request(*_args):
            self.clock.return_value = self.cutoff + timedelta(seconds=1)
            return 9

        self.send.side_effect = slow_request
        self.tick(earlier.next_at)
        self.assertEqual(self.tick(self.cutoff)["expired"], 1)
        self.send.assert_called_once()
        record = earlier.deliveries.get()
        self.assertLess(record.requested_at, self.cutoff)
        self.assertGreater(record.accepted_at, self.cutoff)
        self.assertIsNone(ReminderDelivery.objects.get(status="expired").requested_at)

    def test_expiry_during_preflight_blocks_send_and_rebuy_restores_only_original_active(self):
        due = self.create()
        paused, deleted = self.create(), self.create()
        pause_reminder(*self.scope, paused.pk, version=1)
        delete_reminder(*self.scope, deleted.pk, version=1)

        def expire():
            self.clock.return_value = self.cutoff
            return TelegramBotIdentity(301, "合成机器人", None)

        self.transport.get_me.side_effect = expire
        self.tick(self.due)
        self.send.assert_not_called()
        self.assertEqual(due.deliveries.get().status, "expired")
        self.transport.get_me.side_effect = None
        self.term(self.cutoff + timedelta(hours=2), 5)
        self.tick(self.cutoff + timedelta(hours=2))
        self.send.assert_not_called()
        self.tick(self.due + timedelta(days=2))
        self.send.assert_called_once()
        self.assertEqual(self.state().used, 1)
        self.assertEqual(ReminderPlan.objects.get(pk=paused.pk).pause_reason, "buyer")


class ReminderConcurrencyTests(ReminderFixture, TransactionTestCase):
    def race(self, operation):
        ready = Barrier(2, timeout=10)

        def run(index):
            try:
                ready.wait()
                for attempt in range(10):
                    try:
                        return operation(index)
                    except ReminderError as exc:
                        return str(exc)
                    except OperationalError as exc:
                        # 内存 SQLite 的共享缓存锁可能立即拒绝写入，按原请求号重放。
                        if "locked" not in str(exc) or attempt == 9:
                            raise
                        sleep(0.02)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, [0, 1]))

    def test_create_and_resume_race_for_last_slot(self):
        paused = self.create()
        pause_reminder(*self.scope, paused.pk, version=1)
        for _ in range(4):
            self.create()
        request = uuid4()

        def attempt(index):
            if index:
                return self.create(request=request).pk
            return resume_reminder(*self.scope, paused.pk, version=2).pk

        results = self.race(attempt)
        self.assertEqual(sum(isinstance(result, int) for result in results), 1)
        self.assertIn("已达当前套餐上限", next(result for result in results if isinstance(result, str)))
        self.race(attempt)
        self.assertEqual(self.state().used, 5)
        self.assertLessEqual(ReminderPlan.objects.filter(request_id=request).count(), 1)

    def test_two_workers_reserve_same_slot_only_once(self):
        plan = self.create()
        self.clock.return_value = self.due
        tick = delivery._tick(lambda: False)
        first = delivery._prepare(plan.pk, *self.scope, tick)
        second = delivery._prepare(plan.pk, *self.scope, tick)

        def reserve(index):
            return delivery._reserve((first, second)[index], tick, self.bot.resolve_token(), True)

        results = self.race(reserve)
        self.assertEqual(sum(item is not None for item in results), 1)
        self.assertEqual(plan.deliveries.get().status, "unknown")
        delivery.reset_reminder_scheduler()
        self.tick(self.due)
        self.send.assert_not_called()

    def test_switch_and_first_delivery_keep_selected_plan(self):
        due = self.create(when=self.cutoff)
        chosen = self.create(when=self.cutoff)
        order = self.term(self.cutoff, 1)
        select_reminders(*self.scope, order_id=order.pk, plan_ids=[chosen.pk], version=0)
        self.clock.return_value = self.cutoff
        tick = delivery._tick(lambda: False)

        def prepare(index):
            return delivery._prepare((chosen, due)[index].pk, *self.scope, tick)

        results = self.race(prepare)
        self.assertEqual(results, [chosen, "skipped"])
        self.assertEqual(self.tick(self.cutoff)["sent"], 1)
        self.assertEqual(ReminderDelivery.objects.get().plan_id, chosen.pk)
        due.refresh_from_db()
        self.assertEqual(due.pause_reason, "quota")
