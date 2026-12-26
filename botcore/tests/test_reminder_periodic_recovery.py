"""验证停机恢复时周期提醒不会被纯历史批量容量吞掉。"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase

from botcore.models import ReminderSelection, ShopOrder
from botcore.subscriptions import reminder_delivery as delivery
from botcore.subscriptions.reminder_models import ReminderDelivery, ReminderPlan
from botcore.tests.test_subscription_reminders import ReminderFixture


class ReminderPeriodicRecoveryTests(ReminderFixture, TestCase):
    def test_periodic_history_enters_current_window_beyond_history_capacity(self):
        ShopOrder.objects.filter(pk=self.order.pk).update(reminder_limit=103)
        # 让本测试只覆盖停机恢复，避免待生效订单先触发整组计划结转。
        ReminderSelection.objects.create(order=self.order, applied_at=self.start)
        stale_once = self.create("once", when=self.due, text="一次性历史")
        unprocessed_once = self.create("once", when=self.due, text="另一条一次性历史")
        template = self.create("daily", when=self.due, text="周期历史")
        ReminderPlan.objects.bulk_create([
            ReminderPlan(
                account=self.account,
                service=self.service,
                request_id=uuid4(),
                request_digest="test",
                kind=ReminderPlan.Kind.DAILY,
                next_at=self.due,
                ciphertext=template.ciphertext,
            )
            for _ in range(100)
        ])
        yesterday = self.due - timedelta(days=1)
        ReminderPlan.objects.update(next_at=yesterday)

        with patch.object(delivery, "MAX_BATCH", 1):
            counts = self.tick(self.due)

        self.assertEqual(counts[delivery.Status.SENT], 101)
        self.assertEqual(self.send.call_count, 101)
        self.assertEqual(stale_once.deliveries.get().status, delivery.Status.EXPIRED)
        self.assertFalse(unprocessed_once.deliveries.exists())
        self.assertEqual(
            ReminderDelivery.objects.filter(
                plan__kind=ReminderPlan.Kind.DAILY, status=delivery.Status.SENT,
            ).count(),
            101,
        )
