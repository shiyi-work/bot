"""实际执行传输器的最终许可检查，仅在 HTTP 出口模拟回执和耗时。"""

from datetime import timedelta
from io import BytesIO
from threading import local
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import uuid4

from django.test import TestCase

from botcore.bot.transport import TelegramBotAPITransport
from botcore.crypto import encrypt_text
from botcore.models import (
    ShopAccount, ShopOrder, ShopProduct, SubscriptionService, TelegramBot, TelegramBotUser, TelegramUser,
)
from botcore.subscriptions import reminder_delivery as delivery
from botcore.subscriptions.reminder_models import ReminderDelivery
from botcore.subscriptions.reminders import MAX_POLL_GAP, create_reminder, pause_reminder, select_reminders
from botcore.tests.test_subscription_reminders import ReminderFixture


class ReminderBatchProgressTests(ReminderFixture, TestCase):
    delay = timedelta(milliseconds=1100)
    response = b'{"ok":false,"error_code":403}'

    def setUp(self):
        super().setUp()
        self.attempts = []
        self.enterContext(patch("urllib.request.urlopen", side_effect=self.respond))
        self.enterContext(patch.object(delivery, "TelegramBotAPITransport", TelegramBotAPITransport))

    def respond(self, url, *, data, timeout):
        if url.endswith("/getMe"):
            if "/bot301:" in url:
                return BytesIO(b'{"ok":true,"result":{"id":301,"is_bot":true,"first_name":"A"}}')
            self.assertIn("/bot302:", url)
            return BytesIO(b'{"ok":true,"result":{"id":302,"is_bot":true,"first_name":"B"}}')
        self.assertTrue(url.endswith("/sendMessage"))
        chat_id = int(parse_qs(data.decode())["chat_id"][0])
        self.attempts.append((chat_id, self.clock.return_value))
        if chat_id == self.user.telegram_id:
            self.assertIn("/bot301:", url)
            self.clock.return_value += self.delay
            return BytesIO(self.response)
        self.assertIn("/bot302:", url)
        return BytesIO(b'{"ok":true,"result":{"message_id":73}}')

    def other_bot_plan(self):
        bot = TelegramBot.objects.create(
            telegram_id=302, enabled=True, name="另一台", token_ciphertext=encrypt_text("302:simulated"),
        )
        user = TelegramUser.objects.create(telegram_id=432)
        TelegramBotUser.objects.create(bot=bot, user=user, private_seen=True, private_telegram_bot_id=302)
        account = ShopAccount.objects.create(bot=bot, user=user, telegram_bot_id=302)
        service = SubscriptionService.objects.create(
            bot=bot, telegram_bot_id=302, kind="reminder", key="alarm", name="提醒",
        )
        product = ShopProduct.objects.create(
            bot=bot, name="日卡", currency="TRX", price_sun=1, subscription_days=1, reminder_limit=1, service=service,
        )
        ShopOrder.objects.create(
            account=account, request_id=uuid4(), service=service, product=product, product_name=product.name,
            quantity=1, currency="TRX", unit_price_sun=1, total_sun=1, subscription_days=1,
            subscription_starts_at=self.start, subscription_expires_at=self.cutoff,
            reminder_limit=1, status="delivered", created_at=self.start, delivered_at=self.start,
        )
        return create_reminder(
            account.pk, service.pk, request_id=uuid4(), kind="once", next_at=self.due, text="另一台的提醒",
        )

    def test_consecutive_slow_rejections_do_not_skip_next_bot(self):
        first, second = self.create("once"), self.create("once")
        third = self.other_bot_plan()
        counts = self.tick(self.due)
        self.assertEqual((counts["failed"], counts["sent"], counts["missed"]), (2, 1, 0))
        self.tick(self.clock.return_value)
        self.assertEqual(self.attempts, [
            (self.user.telegram_id, self.due), (self.user.telegram_id, self.due + self.delay),
            (432, self.due + 2 * self.delay),
        ])
        for plan, (_, started) in zip((first, second, third), self.attempts, strict=True):
            receipt = plan.deliveries.get()
            self.assertEqual(receipt.requested_at, started)
            self.assertIsNone(receipt.reserved_version)
            self.assertEqual(receipt.status, "sent" if plan == third else "failed")
        self.assertEqual(third.deliveries.get().message_id, 73)

    def test_unknown_results_count_as_attempts_without_replay(self):
        self.response = b'{"ok":false,"error_code":500}'
        first, second = self.create("once"), self.create("once")
        self.other_bot_plan()
        counts = self.tick(self.due)
        self.assertEqual((counts["unknown"], counts["sent"], counts["missed"]), (2, 1, 0))
        self.tick(self.clock.return_value)
        self.assertEqual(len(self.attempts), 3)
        for plan in (first, second):
            self.assertEqual(plan.deliveries.get().status, "unknown")

    def tick_after_slow_check(self, first):
        permitted = delivery._permitted

        def slow_check(plan, token, tick, *, dispatch_id=None):
            if dispatch_id is not None and plan == first:
                self.clock.return_value += self.delay
            return permitted(plan, token, tick, dispatch_id=dispatch_id)

        with patch.object(delivery, "_permitted", side_effect=slow_check):
            return self.tick(self.due)

    def test_success_keeps_final_dispatch_time_after_slow_permission_check(self):
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        first = self.create("once")
        self.other_bot_plan()
        self.assertEqual(self.tick_after_slow_check(first)["sent"], 2)
        receipt = first.deliveries.get()
        self.assertEqual((receipt.checked_at, receipt.requested_at, receipt.accepted_at), (
            self.due, self.due + self.delay, self.due + 2 * self.delay,
        ))
        self.assertEqual(self.attempts, [
            (self.user.telegram_id, self.due + self.delay), (432, self.due + 2 * self.delay),
        ])

    def test_rejection_records_actual_start_after_slow_permission(self):
        first = self.create("once")
        self.assertEqual(self.tick_after_slow_check(first)["failed"], 1)
        self.assertEqual(first.deliveries.get().requested_at, self.due + self.delay)

    def test_late_receipt_preserves_unknown_request_start(self):
        first = self.create("once")
        self.response = b'{"ok":false,"error_code":500}'
        self.assertEqual(self.tick_after_slow_check(first)["unknown"], 1)
        receipt = first.deliveries.get()
        self.assertEqual(receipt.requested_at, self.due + self.delay)
        self.assertTrue(delivery.record_acceptance(receipt.pk, 81))
        receipt.refresh_from_db()
        self.assertEqual(receipt.requested_at, self.due + self.delay)
        self.assertEqual(receipt.accepted_at, self.due + 2 * self.delay)

    def test_crash_before_result_write_does_not_backdate_or_repeat_request(self):
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        first = self.create("once")
        with patch.object(delivery, "record_acceptance", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.tick_after_slow_check(first)
        self.tick(self.clock.return_value)
        receipt = first.deliveries.get()
        self.assertEqual((receipt.status, receipt.checked_at, receipt.requested_at), ("unknown", self.due, None))
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.due + self.delay)])

    def test_late_rejection_does_not_extend_dispatch_window(self):
        self.delay = MAX_POLL_GAP + timedelta(microseconds=1)
        first, next_plan = self.create("once"), self.create("once")
        counts = self.tick(self.due)
        self.assertEqual((counts["failed"], counts["missed"]), (1, 1))
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.due)])
        self.assertEqual(first.deliveries.get().requested_at, self.due)
        self.assertIsNone(next_plan.deliveries.get().requested_at)

    def test_stall_during_final_permission_commit_skips_without_issuing_request(self):
        first, later = self.create("once"), self.create("once")
        permitted = delivery._permitted

        def slow_commit(plan, token, tick, *, dispatch_id=None):
            allowed = permitted(plan, token, tick, dispatch_id=dispatch_id)
            if dispatch_id is not None and plan == first:
                self.clock.return_value += MAX_POLL_GAP + timedelta(microseconds=1)
            return allowed

        with patch.object(delivery, "_permitted", side_effect=slow_commit):
            self.assertEqual(self.tick(self.due)["missed"], 2)
        self.tick(self.clock.return_value)
        self.assertEqual(self.attempts, [])
        for plan in (first, later):
            self.assertIsNone(plan.deliveries.get().requested_at)

    def test_final_permission_denial_is_not_dispatch_progress(self):
        first, denied, later = self.create("once"), self.create("once"), self.create("once")
        permitted = delivery._permitted

        def deny_second(plan, token, tick, *, dispatch_id=None):
            if dispatch_id is not None and plan == denied:
                self.clock.return_value += self.delay
                return False
            return permitted(plan, token, tick, dispatch_id=dispatch_id)

        with patch.object(delivery, "_permitted", side_effect=deny_second):
            counts = self.tick(self.due)
        self.assertEqual((counts["failed"], counts["missed"]), (1, 2))
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.due)])
        self.assertEqual(first.deliveries.get().status, "failed")
        for plan in (denied, later):
            self.assertIsNone(plan.deliveries.get().requested_at)

    def tick_across_commit(self, first, *, gap=timedelta(0), open_menu=False):
        # 模拟最后的许可事务已提交，传输器收到其结果时刚进入下一时段。
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        self.delay = timedelta(0)
        permitted = delivery._permitted

        def slow_commit(plan, token, tick, *, dispatch_id=None):
            allowed = permitted(plan, token, tick, dispatch_id=dispatch_id)
            if dispatch_id is not None and plan == first and self.clock.return_value < self.cutoff:
                self.clock.return_value = self.cutoff + gap
                if open_menu:
                    self.state()
            return allowed

        with patch.object(delivery, "_permitted", side_effect=slow_commit):
            counts = self.tick(first.next_at)
        self.tick(self.clock.return_value)
        self.assertIsNone(first.deliveries.get().reserved_version)
        return counts

    def test_final_commit_at_expiry_blocks_request(self):
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        self.assertEqual(self.tick_across_commit(first)["expired"], 1)
        self.assertEqual(self.attempts, [])
        self.assertIsNone(first.deliveries.get().requested_at)

    def test_final_commit_cannot_cross_one_microsecond_gap(self):
        gap = timedelta(microseconds=1)
        self.term(self.cutoff + gap, 5)
        first = self.create("weekly", when=self.cutoff - timedelta(milliseconds=500))
        self.assertEqual(self.tick_across_commit(first, gap=gap)["expired"], 1)
        self.assertEqual(self.attempts, [])
        self.assertIsNone(first.deliveries.get().requested_at)

    def test_final_commit_across_continuous_renewal_sends_only_once(self):
        self.term(self.cutoff, 5)
        first = self.create("daily", when=self.cutoff - timedelta(milliseconds=500))
        self.assertEqual(self.tick_across_commit(first)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        self.assertEqual(first.deliveries.get().requested_at, self.cutoff)

    def test_final_commit_across_downgrade_respects_buyer_selection(self):
        renewal = self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=first.next_at)
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[second.pk], version=0)
        self.assertEqual(self.tick_across_commit(first)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        first.refresh_from_db()
        self.assertEqual(first.pause_reason, "quota")
        self.assertIsNone(first.deliveries.get().requested_at)
        self.assertEqual(second.deliveries.get().status, "sent")

    def test_final_commit_across_downgrade_sorts_claim_by_original_time(self):
        self.term(self.cutoff, 1)
        first = self.create("weekly", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=first.next_at)
        self.assertEqual(self.tick_across_commit(first)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        self.assertEqual(first.deliveries.get().status, "sent")
        second.refresh_from_db()
        self.assertEqual(second.pause_reason, "quota")

    def test_final_commit_does_not_bypass_downgrade_already_applied_by_menu(self):
        renewal = self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=self.cutoff + timedelta(minutes=1))
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[second.pk], version=0)
        self.assertEqual(self.tick_across_commit(first, open_menu=True)["sent"], 0)
        self.assertEqual(self.attempts, [])
        self.assertIsNone(first.deliveries.get().requested_at)
        self.assertEqual(self.tick(second.next_at)["sent"], 1)

    def test_menu_at_final_commit_keeps_only_once_plan(self):
        self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        self.assertEqual(self.tick_across_commit(first, open_menu=True)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])

    def test_menu_at_final_commit_keeps_selected_daily_plan(self):
        renewal = self.term(self.cutoff, 1)
        first = self.create("daily", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=self.cutoff + timedelta(minutes=1))
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[first.pk], version=0)
        self.assertEqual(self.tick_across_commit(first, open_menu=True)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        second.refresh_from_db()
        self.assertEqual(second.pause_reason, "quota")

    def test_menu_at_final_commit_retains_first_five_daily_plans_by_default(self):
        ShopOrder.objects.filter(pk=self.order.pk).update(reminder_limit=10)
        self.term(self.cutoff, 5)
        due = self.cutoff - timedelta(milliseconds=500)
        plans = [self.create("daily", when=due + timedelta(minutes=i)) for i in range(6)]
        self.assertEqual(self.tick_across_commit(plans[0], open_menu=True)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        for plan in plans:
            plan.refresh_from_db()
        self.assertEqual([p.status for p in plans], ["active"] * 5 + ["paused"])
        self.assertEqual(plans[-1].pause_reason, "quota")

    def test_menu_at_final_commit_ranks_claimed_once_before_future_plan(self):
        self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=self.cutoff + timedelta(minutes=1))
        self.assertEqual(self.tick_across_commit(first, open_menu=True)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        second.refresh_from_db()
        self.assertEqual(second.pause_reason, "quota")

    def test_menu_during_unknown_request_no_longer_counts_claimed_once(self):
        self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=self.cutoff + timedelta(minutes=1))

        def lose_receipt(url, *, data, timeout):
            if url.endswith("/getMe"):
                return self.respond(url, data=data, timeout=timeout)
            self.assertTrue(url.endswith("/sendMessage"))
            self.assertIsNone(first.deliveries.get().reserved_version)
            self.clock.return_value = self.cutoff
            self.assertEqual(self.state().used, 1)
            raise TimeoutError()

        with patch("urllib.request.urlopen", side_effect=lose_receipt):
            self.assertEqual(self.tick(first.next_at)["unknown"], 1)
        self.assertEqual(first.deliveries.get().status, "unknown")
        second.refresh_from_db()
        self.assertEqual(second.status, "active")
        self.response = b'{"ok":true,"result":{"message_id":43}}'
        self.assertEqual(self.tick(second.next_at)["sent"], 1)
        self.assertEqual(self.attempts, [(self.user.telegram_id, second.next_at)])

    def test_pause_during_claim_release_blocks_old_version(self):
        first = self.create("daily")
        release = delivery._release_claim

        def pause(plan, dispatch_id):
            pause_reminder(*self.scope, plan.pk, version=plan.version + 1)
            return release(plan, dispatch_id)

        with patch.object(delivery, "_release_claim", side_effect=pause):
            self.assertEqual(self.tick(self.due)["missed"], 1)
        self.assertEqual(self.attempts, [])
        self.assertIsNone(first.deliveries.get().requested_at)

    def test_claim_release_crossing_expiry_cannot_issue_request(self):
        first = self.create("daily", when=self.cutoff - timedelta(milliseconds=500))
        release = delivery._release_claim

        def slow_release(plan, dispatch_id):
            result = release(plan, dispatch_id)
            self.clock.return_value = self.cutoff
            return result

        with patch.object(delivery, "_release_claim", side_effect=slow_release):
            self.assertEqual(self.tick(first.next_at)["expired"], 1)
        self.assertEqual(self.attempts, [])
        self.assertIsNone(first.deliveries.get().requested_at)

    def test_menu_after_claim_release_defers_downgrade_until_dispatch_check(self):
        renewal = self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=self.cutoff + timedelta(minutes=1))
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[first.pk], version=0)
        release = delivery._release_claim

        def slow_release(plan, dispatch_id):
            result = release(plan, dispatch_id)
            if self.clock.return_value < self.cutoff:
                self.clock.return_value = self.cutoff
                self.assertEqual(self.state().used, 1)
                self.assertTrue(delivery.pending_terms(self.cutoff).filter(pk=renewal.pk).exists())
            return result

        self.response = b'{"ok":true,"result":{"message_id":31}}'
        with patch.object(delivery, "_release_claim", side_effect=slow_release):
            self.assertEqual(self.tick(first.next_at)["sent"], 1)
        self.assertFalse(delivery.pending_terms(self.cutoff).filter(pk=renewal.pk).exists())
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        second.refresh_from_db()
        self.assertEqual(second.pause_reason, "quota")

    def test_other_scheduler_cannot_consume_due_plan_before_owner_finishes_handoff(self):
        self.term(self.cutoff, 1)
        first = self.create("once", when=self.cutoff - timedelta(milliseconds=500))
        second = self.create("daily", when=self.cutoff)
        permitted = delivery._permitted

        def concurrent_poll(plan, token, tick, *, dispatch_id=None):
            result = permitted(plan, token, tick, dispatch_id=dispatch_id)
            if dispatch_id is not None and plan == first and self.clock.return_value < self.cutoff:
                with patch.object(delivery, "_scheduler", local()):
                    self.assertEqual(self.tick(self.cutoff)["skipped"], 1)
                    self.assertFalse(second.deliveries.exists())
            return result

        self.response = b'{"ok":true,"result":{"message_id":31}}'
        with patch.object(delivery, "_permitted", side_effect=concurrent_poll):
            self.assertEqual(self.tick(first.next_at)["sent"], 1)
        self.tick(self.clock.return_value)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)])
        second.refresh_from_db()
        self.assertEqual(second.pause_reason, "quota")

    def test_two_interrupted_requests_yield_each_page_once_then_expire_without_replay(self):
        renewal = self.term(self.cutoff, 2)
        due = self.cutoff - timedelta(milliseconds=500)
        interrupted = [self.create("once", when=due) for _ in range(2)]
        current = [self.create("daily", when=self.cutoff) for _ in range(2)]
        future = self.create("daily", when=self.cutoff + timedelta(minutes=1))
        select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[current[0].pk, future.pk], version=0)
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        self.delay = timedelta(0)
        with patch.object(delivery, "record_acceptance", side_effect=RuntimeError):
            for _ in interrupted:
                with self.assertRaises(RuntimeError):
                    self.tick(due)

        # 两个进程均未能写回结果。即使每页只有一个待处理项，也不能在同一轮重复领取。
        prepare = delivery._prepare
        seen = []

        def visit_once(plan_id, *args, **kwargs):
            self.assertNotIn(plan_id, seen)
            seen.append(plan_id)
            return prepare(plan_id, *args, **kwargs)

        for now in (self.cutoff, due + MAX_POLL_GAP):
            seen.clear()
            with patch.object(delivery, "MAX_BATCH", 1), patch.object(delivery, "_prepare", side_effect=visit_once):
                self.assertEqual(self.tick(now)["skipped"], 2)
            self.assertEqual(seen, [plan.pk for plan in current])
        self.tick(due + MAX_POLL_GAP + timedelta(microseconds=1))
        self.assertEqual(current[0].deliveries.get().status, "missed")
        current[1].refresh_from_db()
        self.assertEqual(current[1].pause_reason, "quota")
        for plan in interrupted:
            receipt = plan.deliveries.get()
            self.assertEqual((receipt.status, receipt.requested_at), ("unknown", None))
        self.assertEqual(self.tick(future.next_at)["sent"], 1)
        self.assertEqual([when for _, when in self.attempts], [due, due, future.next_at])

    def overlap(self, *, limit=1, chosen=None, kind="daily", at_release=False):
        renewal = self.term(self.cutoff, limit)
        due = self.cutoff - timedelta(milliseconds=500)
        plans = [self.create("daily", when=due, text="甲"), self.create(kind, when=due, text="乙")]
        if chosen is not None:
            select_reminders(*self.scope, order_id=renewal.pk, plan_ids=[plans[chosen].pk], version=0)
        self.delay = timedelta(0)
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        point = "_release_claim" if at_release else "_permitted"
        check = getattr(delivery, point)
        entered, issued = [], []

        def overlap_check(plan, *args, **kwargs):
            allowed = check(plan, *args, **kwargs)
            if allowed and (at_release or kwargs.get("dispatch_id")) and self.clock.return_value < self.cutoff:
                self.assertFalse(issued)
                entered.append(plan.pk)
                if plan == plans[0]:
                    # 第二个调度也通过旧期许可，先于第一个收到提交结果。
                    with patch.object(delivery, "_scheduler", local()):
                        self.tick(due)
                else:
                    self.clock.return_value = self.cutoff
            return allowed

        def capture(url, *, data, timeout):
            if url.endswith("/sendMessage"):
                issued.append(parse_qs(data.decode())["text"][0].splitlines()[-1])
            return self.respond(url, data=data, timeout=timeout)

        with patch.object(delivery, point, side_effect=overlap_check), patch(
            "urllib.request.urlopen", side_effect=capture,
        ):
            self.tick(due)
        self.tick(self.cutoff)
        self.assertEqual(entered, [plan.pk for plan in plans])
        self.assertFalse(delivery.pending_terms(self.cutoff).filter(pk=renewal.pk).exists())
        kept = [0, 1] if limit == 2 else [chosen or 0]
        self.assertCountEqual(issued, [plans[i].text for i in kept])
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.cutoff)] * len(kept))
        for i, plan in enumerate(plans):
            plan.refresh_from_db()
            receipt = plan.deliveries.get()
            self.assertEqual(receipt.requested_at, self.cutoff if i in kept else None)
            self.assertEqual(plan.pause_reason, "" if i in kept else "quota")

    def test_concurrent_permits_keep_selected_daily(self):
        self.overlap(chosen=1)

    def test_concurrent_releases_keep_selected_once(self):
        self.overlap(chosen=1, kind="once", at_release=True)

    def test_concurrent_releases_keep_first_by_original_order(self):
        self.overlap(at_release=True)

    def test_concurrent_permits_with_two_slots_send_both_once(self):
        self.overlap(limit=2)

    def during_old_request(self, *, stop=False):
        self.term(self.cutoff, 1)
        due = self.cutoff - timedelta(milliseconds=500)
        first, second = self.create("once", when=due, text="甲"), self.create("daily", when=due, text="乙")
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        reserve = delivery._reserve
        issued = []
        stopped = False

        def cross_after_second_reservation(plan, *args):
            result = reserve(plan, *args)
            if plan == second and self.clock.return_value < self.cutoff:
                self.clock.return_value = self.cutoff
            return result

        def lose_first_receipt(url, *, data, timeout):
            nonlocal stopped
            if url.endswith("/sendMessage"):
                issued.append((parse_qs(data.decode())["text"][0].splitlines()[-1], self.clock.return_value))
                if len(issued) == 1:
                    with patch.object(delivery, "_scheduler", local()):
                        self.tick(due)
                    self.assertEqual(second.deliveries.get().status, "skipped")
                    self.assertIsNone(second.deliveries.get().requested_at)
                    stopped = stop
                    raise TimeoutError()
            return self.respond(url, data=data, timeout=timeout)

        with patch.object(delivery, "_reserve", side_effect=cross_after_second_reservation), patch(
            "urllib.request.urlopen", side_effect=lose_first_receipt,
        ):
            self.clock.return_value = due
            delivery.deliver_reminder_batch(stopping=lambda: stopped)
        if stop:
            delivery.reset_reminder_scheduler()
        self.tick(self.clock.return_value)
        self.assertEqual(issued, [("甲", due)] if stop else [("甲", due), ("乙", self.cutoff)])
        self.assertEqual(first.deliveries.get().status, "unknown")
        self.assertEqual(first.deliveries.get().requested_at, due)
        self.assertEqual(second.deliveries.get().status, "missed" if stop else "sent")
        self.assertEqual(second.deliveries.get().requested_at, None if stop else self.cutoff)

    def test_old_http_request_with_lost_receipt_yields_quota_to_unissued_request(self):
        self.during_old_request()

    def test_restart_after_quota_deferral_never_replays_a_past_trigger(self):
        self.during_old_request(stop=True)

    def test_crash_before_final_permission_does_not_evict_future_plan(self):
        self.term(self.cutoff, 1)
        due = self.cutoff - timedelta(milliseconds=500)
        first = self.create("once", when=due)
        future = self.create("daily", when=due + timedelta(minutes=1))
        self.response = b'{"ok":true,"result":{"message_id":31}}'
        # RuntimeError 属于传输器可处理的网络异常。这里模拟领取事务提交后进程直接退出。
        with patch.object(delivery, "_permitted", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.tick(due)
        delivery.reset_reminder_scheduler()
        self.tick(self.cutoff)
        self.tick(due + MAX_POLL_GAP + timedelta(microseconds=1))
        self.tick(future.next_at)
        self.tick(future.next_at)
        self.assertEqual(self.attempts, [(self.user.telegram_id, future.next_at)])
        self.assertEqual(first.deliveries.get().status, "unknown")
        self.assertIsNone(first.deliveries.get().requested_at)
        self.assertEqual(future.deliveries.get().status, "sent")

    def _return_claim_at_millisecond_offset(self, *, due=None, kind="daily"):
        due = due or self.due
        plan = self.create(kind, when=due)
        self.clock.return_value = due
        initial = delivery._tick(lambda: False)
        token = plan.account.bot.resolve_token()
        dispatch = delivery._reserve(plan, initial, token, ready=True)
        self.assertIsNotNone(dispatch)
        persisted = type(plan).objects.get(pk=plan.pk)
        dispatch.refresh_from_db()
        expected_next = due + timedelta(days=1) if kind != "once" else due
        self.assertEqual((persisted.version, persisted.next_at), (2, expected_next))
        self.assertEqual((dispatch.status, dispatch.reserved_version, dispatch.checked_at), ("unknown", 2, due))
        self.clock.return_value = due + timedelta(milliseconds=250)
        self.assertEqual(delivery._current(plan, self.clock.return_value).pk, self.order.pk)
        self.assertTrue(initial.timely(self.clock.return_value))
        self.assertTrue(delivery._yield_claim(plan, dispatch.pk, initial))
        delivery._scheduler.previous = delivery._Tick(
            self.clock.return_value, due, initial.revision, lambda: False,
        )
        return plan

    def test_returned_claim_with_millisecond_offset_retries_in_same_poll_window(self):
        plan = self._return_claim_at_millisecond_offset()
        self.response = b'{"ok":true,"result":{"message_id":53}}'
        counts = self.tick(self.due + timedelta(milliseconds=500))
        self.assertEqual(counts["sent"], 1)
        receipt = plan.deliveries.get()
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(receipt.scheduled_at, self.due)
        self.assertEqual(self.attempts, [(self.user.telegram_id, self.due + timedelta(milliseconds=500))])

    def test_returned_claim_after_restart_does_not_replay_past_trigger(self):
        plan = self._return_claim_at_millisecond_offset()
        delivery.reset_reminder_scheduler()
        self.assertEqual(self.tick(self.due + timedelta(milliseconds=500))["missed"], 1)
        receipt = plan.deliveries.get()
        self.assertEqual(receipt.status, "missed")
        self.assertEqual(self.attempts, [])

    def test_returned_once_is_retried_when_timely_batch_is_full(self):
        returned = self._return_claim_at_millisecond_offset(kind="once")
        timely = self.create("once", when=self.due + timedelta(milliseconds=500), text="当前窗口")
        self.response = b'{"ok":true,"result":{"message_id":53}}'
        with patch.object(delivery, "MAX_BATCH", 1):
            counts = self.tick(self.due + timedelta(milliseconds=500))
        self.assertEqual(counts["sent"], 2)
        self.assertEqual(returned.deliveries.get().status, "sent")
        self.assertEqual(timely.deliveries.get().status, "sent")

    def test_returned_claim_does_not_extend_original_poll_window(self):
        returned = self._return_claim_at_millisecond_offset(kind="once")
        self.response = b'{"ok":true,"result":{"message_id":53}}'
        self.clock.return_value = self.due + MAX_POLL_GAP - timedelta(milliseconds=100)
        original = delivery._permitted

        def slow_final_permission(plan, token, tick, *, dispatch_id=None):
            result = original(plan, token, tick, dispatch_id=dispatch_id)
            if dispatch_id is not None and plan == returned:
                self.clock.return_value += timedelta(milliseconds=200)
            return result

        with patch.object(delivery, "_permitted", side_effect=slow_final_permission):
            counts = self.tick(self.clock.return_value)
        self.assertEqual(counts["missed"], 1)
        self.assertEqual(self.attempts, [])
        receipt = returned.deliveries.get()
        self.assertEqual(receipt.status, "missed")
        self.assertIsNone(receipt.requested_at)

    def test_skip_history_does_not_probe_delivery_for_future_plan(self):
        future = self.create("daily", when=self.due + timedelta(hours=1))
        with patch.object(ReminderDelivery.objects, "filter", side_effect=AssertionError("unexpected delivery query")):
            delivery.skip_history(
                future, before=self.due, now=self.due, allow_returned=True,
            )

    def test_returned_claim_survives_term_handoff_in_same_poll_window(self):
        self.term(self.cutoff, 5)
        due = self.cutoff - timedelta(milliseconds=500)
        plan = self._return_claim_at_millisecond_offset(due=due)
        self.response = b'{"ok":true,"result":{"message_id":53}}'
        self.assertEqual(self.tick(self.cutoff + timedelta(milliseconds=250))["sent"], 1)
        self.assertEqual(plan.deliveries.get().status, "sent")
