"""区分调度停顿、连续投递和请求发出后的迟到回执。"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase

from botcore.subscriptions import reminder_delivery as delivery
from botcore.tests.test_subscription_reminders import ReminderFixture


class ReminderDelayTests(ReminderFixture, TestCase):
    def test_preflight_at_continuous_poll_boundary_is_still_timely(self):
        plan = self.create("once")

        def profile():
            self.clock.return_value = self.due + timedelta(seconds=2)
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = profile
        self.assertEqual(self.tick(self.due)["sent"], 1)
        self.assertEqual(plan.deliveries.get().requested_at, self.clock.return_value)
        self.send.assert_called_once()

    def test_preflight_stall_skips_once_and_advances_daily_without_replay(self):
        once, daily = self.create("once"), self.create("daily")

        def stalled_profile():
            self.clock.return_value = self.due + timedelta(minutes=3)
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = stalled_profile
        self.assertEqual(self.tick(self.due)["missed"], 2)
        delivery.reset_reminder_scheduler()
        self.tick(self.clock.return_value)
        self.send.assert_not_called()
        for plan in (once, daily):
            row = plan.deliveries.get()
            self.assertEqual((row.status, row.scheduled_at, row.requested_at), ("missed", self.due, None))
            plan.refresh_from_db()
        self.assertEqual(once.status, "ended")
        self.assertEqual(daily.next_at, self.due + timedelta(days=1))
        self.transport.get_me.side_effect = None
        self.term(self.cutoff, 5)
        self.assertEqual(self.tick(daily.next_at)["sent"], 1)
        self.send.assert_called_once()

    def test_pause_after_reservation_clears_request_before_send(self):
        plan = self.create("once")
        reserve = delivery._reserve

        def delayed(*args, **kwargs):
            row = reserve(*args, **kwargs)
            self.assertEqual(row.status, "unknown")
            self.clock.return_value += timedelta(minutes=3)
            return row

        with patch.object(delivery, "_reserve", side_effect=delayed):
            self.assertEqual(self.tick(self.due)["missed"], 1)
        self.send.assert_not_called()
        row = plan.deliveries.get()
        self.assertEqual((row.status, row.requested_at, row.accepted_at), ("missed", None, None))

    def test_slow_final_entitlement_read_does_not_authorize_late_send(self):
        plan = self.create("once")
        current = delivery._current

        def delayed(*args):
            allowed = current(*args)
            if plan.deliveries.filter(status="unknown").exists():
                self.clock.return_value = self.due + timedelta(seconds=2, microseconds=1)
            return allowed

        with patch.object(delivery, "_current", side_effect=delayed):
            self.assertEqual(self.tick(self.due)["missed"], 1)
        self.assertIsNone(plan.deliveries.get().requested_at)
        self.send.assert_not_called()

    def test_continuous_batch_can_span_multiple_poll_intervals(self):
        for _ in range(4):
            self.create("once")

        def accepted(*_args):
            self.clock.return_value += timedelta(seconds=1)
            return 53

        self.send.side_effect = accepted
        self.tick(self.due - timedelta(milliseconds=500))
        self.assertEqual(self.tick(self.due + timedelta(milliseconds=500))["sent"], 4)
        self.assertEqual(self.send.call_count, 4)

    def test_late_acceptance_keeps_sent_receipt_without_reopening_stale_batch(self):
        first, second = self.create("once"), self.create("once")

        def slow_ack(*_args):
            self.clock.return_value += timedelta(minutes=3)
            return 53

        self.send.side_effect = slow_ack
        counts = self.tick(self.due)
        self.assertEqual((counts["sent"], counts["missed"]), (1, 1))
        self.send.assert_called_once()
        receipt = first.deliveries.get()
        self.assertEqual((receipt.status, receipt.requested_at, receipt.accepted_at), (
            "sent", self.due, self.due + timedelta(minutes=3),
        ))
        self.assertIsNone(second.deliveries.get().requested_at)
