"""管理群通知遇到其他任务设置的限流时，保留原事件并在许可恢复后仅发一次。"""

from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from botcore.models import ModuleSwitch, TelegramBot
from botcore.subscriptions.group_models import (
    SubscriptionGroupDigest as Digest, SubscriptionGroupNotice as Notice,
)
from botcore.subscriptions.group_notices import deliver_group_batch
from botcore.tests.test_subscription_group import GroupFixtures


class GroupRateLimitTests(GroupFixtures):
    def setUp(self):
        super().setUp()
        self.hold = self.new_hold()
        self.until = self.now + timedelta(seconds=45)

    def limit_bot(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(private_support_retry_at=self.until)

    def assert_resumes_once(self, notice, *, expected_next, sent=0):
        self.assertEqual(notice.status, Notice.Status.PENDING)
        self.assertEqual(notice.next_attempt_at, expected_next)
        self.assertIsNone(notice.finished_at)
        self.assertEqual(notice.attempts, 0)
        self.assertEqual(self.api.send_message.call_count, sent)
        self.now = self.until - timedelta(microseconds=1)
        self.assertEqual(self.tick()["sent"], 0)
        self.now = self.until
        self.assertEqual(self.tick()["sent"], 1)
        self.assertEqual(self.tick()["sent"], 0)
        notice.refresh_from_db()
        self.assertEqual((notice.status, notice.attempts), (Notice.Status.SENT, 1))
        self.assertEqual(self.api.send_message.call_count, sent + 1)
        self.assertEqual(Notice.objects.count(), sent + 1)

    def test_shared_limit_after_candidate_selection_blocks_second_claim(self):
        second = self.new_hold()
        # 首条发出时，另一队列设置同一机器人的共享限流。第二条已在本批候选列表内。
        self.api.send_message.side_effect = lambda *args: self.limit_bot()
        self.assertEqual(self.tick()["sent"], 1)
        self.api.send_message.side_effect = None
        self.api.get_me.assert_called_once()
        self.assert_resumes_once(Notice.objects.get(hold=second), expected_next=self.now, sent=1)

    def test_shared_limit_after_claim_preserves_retry_budget(self):
        def transport(token):
            self.assertEqual(Notice.objects.get().status, Notice.Status.SENDING)
            self.limit_bot()
            return self.transports[token]

        self.assertEqual(deliver_group_batch(transport_factory=transport)["retried"], 1)
        self.api.get_me.assert_not_called()
        self.assert_resumes_once(Notice.objects.get(), expected_next=self.until)

    def test_digest_limit_during_identity_check_delays_group_only(self):
        def limit_group():
            Digest.objects.filter(bot=self.bot).update(retry_at=self.until)
            return self.api.get_me.return_value

        self.api.get_me.side_effect = limit_group
        self.tick()
        self.api.get_me.side_effect = None
        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.private_support_retry_at)
        self.assert_resumes_once(Notice.objects.get(), expected_next=self.until)

    def test_last_transport_check_uses_later_deadline_without_extending_shared_limit(self):
        earlier = self.until - timedelta(seconds=20)

        def throttle():
            TelegramBot.objects.filter(pk=self.bot.pk).update(private_support_retry_at=earlier)
            Digest.objects.filter(bot=self.bot).update(retry_at=self.until)

        # 使用真实传输的请求前许可检查，只有身份查询可以抵达假 HTTP 接收端。
        profile = BytesIO(b'{"ok":true,"result":{"is_bot":true,"id":101,"first_name":"offline"}}')
        with (
            patch("botcore.bot.transport.urllib.request.urlopen", return_value=profile) as http,
            patch("botcore.bot.transport.check_telegram_runtime") as check,
        ):
            check.side_effect = lambda: throttle() if check.call_count == 2 else None
            deliver_group_batch()
            http.assert_called_once()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.private_support_retry_at, earlier)
        self.assert_resumes_once(Notice.objects.get(), expected_next=self.until)

    def assert_cancelled_during_probe(self, invalidate):
        def probe():
            self.limit_bot()
            invalidate()
            return self.api.get_me.return_value

        self.api.get_me.side_effect = probe
        self.assertEqual(self.tick()["cancelled"], 1)
        self.assertEqual(Notice.objects.get().status, Notice.Status.CANCELLED)
        self.api.send_message.assert_not_called()

    def test_unbinding_overrides_shared_limit(self):
        self.assert_cancelled_during_probe(lambda: self.bind(None))

    def test_revoked_permission_overrides_shared_limit(self):
        self.assert_cancelled_during_probe(lambda: ModuleSwitch.objects.create(pk="subscriptions", enabled=False))

    def test_bot_restart_overrides_shared_limit(self):
        def restart():
            sender = TelegramBot.objects.filter(pk=self.bot.pk)
            sender.update(enabled=False)
            sender.update(enabled=True)

        self.assert_cancelled_during_probe(restart)

    def test_resolved_order_overrides_shared_limit(self):
        self.assert_cancelled_during_probe(lambda: self.resolve(self.hold))

    def test_stale_sender_cannot_cancel_or_defer_another_lease_with_same_attempt_count(self):
        new_lease = self.now + timedelta(minutes=2)

        def replace_lease():
            self.limit_bot()
            Notice.objects.filter(hold=self.hold).update(next_attempt_at=new_lease)
            return self.api.get_me.return_value

        self.api.get_me.side_effect = replace_lease
        self.assertEqual(self.tick()["skipped"], 1)
        notice = Notice.objects.get()
        self.assertEqual((notice.status, notice.next_attempt_at), (Notice.Status.SENDING, new_lease))
        self.api.send_message.assert_not_called()

    def test_unknown_send_result_is_not_requeued_on_shared_limit(self):
        def timeout(*args):
            self.limit_bot()
            raise TimeoutError()

        self.api.send_message.side_effect = timeout
        self.assertEqual(self.tick()["unknown"], 1)
        self.now = self.until
        self.assertEqual(self.tick()["sent"], 0)
        self.api.send_message.assert_called_once()
