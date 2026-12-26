"""交接时菜单不能替尚未运行的调度器判定连续性。"""

from datetime import timedelta

from django.test import TestCase

from botcore.models import ShopOrder
from botcore.subscriptions import reminder_delivery as delivery
from botcore.subscriptions.reminder_models import ReminderSelection
from botcore.subscriptions.reminders import (
    ReminderError, edit_reminder, pause_reminder, select_reminders,
)
from botcore.tests.test_subscription_reminders import ReminderFixture


class ReminderQuotaHandoffTests(ReminderFixture, TestCase):
    start = ReminderFixture.start + timedelta(milliseconds=500)
    cutoff = start + timedelta(days=1)
    due = cutoff - timedelta(milliseconds=500)
    following = due + timedelta(minutes=1)

    def prepare(self, kind="once", *, keep=None, restart=False):
        ShopOrder.objects.filter(pk=self.order.pk).update(reminder_limit=2)
        self.renewal = self.term(self.cutoff, 1)
        self.early = self.create(kind)
        self.future = self.create("daily", when=self.following)
        if keep:
            chosen = {"early": self.early, "future": self.future}[keep]
            select_reminders(*self.scope, order_id=self.renewal.pk, version=0, plan_ids=[chosen.pk])
        self.tick(self.due - timedelta(milliseconds=250))
        if restart:
            delivery.reset_reminder_scheduler()
        self.clock.return_value = self.cutoff

    def open_menu(self):
        state = self.state()
        self.assertEqual((state.used, state.limit), (1, 1))
        self.assertEqual([p.pk for p in state.plans if p.status == "active"], [self.future.pk])
        self.future.refresh_from_db()
        self.assertEqual((self.future.status, self.future.version), ("active", 1))
        self.assertFalse(ReminderSelection.objects.filter(order=self.renewal, applied_at__isnull=False).exists())

    def test_menu_before_restart_does_not_commit_a_missed_once_as_winner(self):
        self.prepare(restart=True)
        self.open_menu()
        self.open_menu()
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["missed"], 1)
        self.assertEqual(self.early.deliveries.get().status, "missed")
        self.assertEqual(self.state().used, 1)
        self.assertEqual(self.tick(self.following)["sent"], 1)
        self.assertEqual(self.future.deliveries.get().status, "sent")
        self.send.assert_called_once()

    def test_stopped_worker_leaves_menu_to_finalize_after_poll_window(self):
        self.prepare("daily", restart=True)
        self.clock.return_value = self.due + timedelta(seconds=2)
        self.open_menu()
        self.clock.return_value = self.due + timedelta(seconds=2, microseconds=1)
        self.assertEqual(self.state().used, 1)
        self.early.refresh_from_db()
        self.assertEqual((self.early.next_at, self.early.pause_reason), (self.due + timedelta(days=1), "quota"))
        self.assertEqual(self.early.deliveries.get().status, "missed")
        self.assertEqual(ReminderSelection.objects.get(order=self.renewal).applied_at, self.clock.return_value)
        self.assertEqual(self.tick(self.following)["sent"], 1)
        self.send.assert_called_once()

    def test_selected_once_that_was_missed_does_not_block_the_next_active_plan(self):
        self.prepare(keep="early", restart=True)
        self.open_menu()
        self.assertEqual(self.tick(self.cutoff)["missed"], 1)
        self.assertEqual(self.tick(self.following)["sent"], 1)
        self.assertEqual(self.future.deliveries.get().status, "sent")
        self.send.assert_called_once()

    def test_continuous_poll_still_uses_original_schedule_after_menu(self):
        self.prepare()
        self.open_menu()
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["sent"], 1)
        self.assertEqual(self.early.deliveries.get().status, "sent")
        self.future.refresh_from_db()
        self.assertEqual(self.future.pause_reason, "quota")
        self.assertEqual(self.tick(self.following)["sent"], 0)
        self.send.assert_called_once()

    def test_selected_future_plan_is_the_only_one_sent(self):
        self.prepare(keep="future")
        self.state()
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["sent"], 0)
        self.early.refresh_from_db()
        self.assertEqual(self.early.pause_reason, "quota")
        self.assertEqual(self.tick(self.following)["sent"], 1)
        self.send.assert_called_once()

    def test_edit_after_open_rechecks_order_and_does_not_send_old_version(self):
        self.prepare("daily")
        self.open_menu()
        edit_reminder(
            *self.scope, self.early.pk, version=1, kind="daily", next_at=self.following + timedelta(minutes=1),
            text="改期", expected_term_id=self.renewal.pk,
        )
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["sent"], 0)
        self.early.refresh_from_db()
        self.assertEqual((self.early.version, self.early.pause_reason), (3, "quota"))
        self.assertEqual(self.tick(self.following)["sent"], 1)
        self.send.assert_called_once()

    def test_buyer_pause_wins_and_pending_window_does_not_add_capacity(self):
        self.prepare("daily")
        self.open_menu()
        with self.assertRaises(ReminderError):
            self.create(when=self.following)
        pause_reminder(*self.scope, self.early.pk, version=1, expected_term_id=self.renewal.pk)
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["sent"], 0)
        self.early.refresh_from_db()
        self.assertEqual(self.early.pause_reason, "buyer")
        self.assertEqual(self.tick(self.following)["sent"], 1)
        self.send.assert_called_once()
