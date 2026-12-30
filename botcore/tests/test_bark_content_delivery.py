"""用假 Telegram 客户端和假推送服务验证本人授权的私聊内容边界。"""

import os
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.db import transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from telethon import events, types

from botcore.crypto import decrypt_text
from botcore.models import BarkBinding, BarkPersonalNotice, ModuleSwitch, TelegramBot, TelegramLoginAccount, TelegramUser
from botcore.private_notices.models import NoticePreference
from botcore.private_notices.switches import apply_switch_changes
from botcore.runtime_logging import RuntimeWarningLimiter
from botcore.services import bark_incoming, bark_personal
from botcore.services.bark import BarkError
from botcore.services.bark_content import apply_content_change, content_owner
from botcore.services.bark_personal import deliver_personal_batch, prune_personal_notices, queue_private_notice
from botcore.services.bark_preview import render_preview
from botcore.tests.test_bark_incoming import FakeClient, _event


class NoBody(SimpleNamespace):
    @property
    def raw_text(self):
        raise AssertionError("不应读取正文")


class BarkPreviewTests(SimpleTestCase):
    def test_summary_and_protected_messages_never_read_body(self):
        sender = SimpleNamespace(first_name="合成\n测试", last_name="发件人", username="not-visible")
        summary = render_preview(NoBody(voice=True), sender, "summary")
        self.assertEqual(summary, "发件人：合成 测试 发件人\n消息类型：语音")
        self.assertEqual(render_preview(NoBody(), sender, "private"), "")
        for properties in (
            {"noforwards": True}, {"ttl_period": 60}, {"media": SimpleNamespace(ttl_seconds=1)},
            {"media": SimpleNamespace(spoiler=True)}, {"entities": [types.MessageEntitySpoiler(0, 1)]},
            {"fwd_from": object()}, {"via_bot_id": 231},
        ):
            for mode in ("summary", "full"):
                with self.subTest(mode=mode, properties=properties):
                    self.assertEqual(render_preview(NoBody(**properties), sender, mode), "")

    def test_sensitive_text_is_not_in_preview_even_beyond_truncation(self):
        sender = SimpleNamespace(first_name="甲")
        for value in (
            "验\u200b证 码：ABCD", "Login Code: sample", "１２３-４５６", "/bark example",
            "普通文字" * 400 + "密码", "one-time code: ABCDEF", "Your OTP is SAMPLE",
        ):
            with self.subTest(text=value[:16]):
                self.assertEqual(render_preview(_event(raw_text=value), sender, "full"), "")

    def test_sensitive_numbers_and_authentication_labels_in_body_or_sender(self):
        for value in (
            "订单 2026 123456", "订单２０２６－１２３４５６", "123456-789", "１２３‐４５６",
            "1 2 3 4 5 6", "1 23-456 789", "Your OTP is SAMPLE", "启用２ＦＡ完成",
        ):
            with self.subTest(value=value):
                sender = SimpleNamespace(first_name="甲")
                self.assertEqual(render_preview(_event(raw_text=value), sender, "full"), "")
                sender.first_name = value
                self.assertEqual(render_preview(NoBody(), sender, "summary"), "")
                self.assertEqual(render_preview(NoBody(), sender, "full"), "")

    def test_ordinary_digits_and_embedded_letters_remain_visible(self):
        sender = SimpleNamespace(first_name="Hotpot 12")
        text = "A2FAKE 样机，第 123 号，长编号 123456789"
        preview = render_preview(_event(raw_text=text), sender, "full")
        self.assertIn(sender.first_name, preview)
        self.assertIn(text, preview)

    def test_caption_is_limited_and_no_media_metadata_is_forwarded(self):
        sender = SimpleNamespace(first_name="甲")
        photo = types.MessageMediaPhoto()
        event = _event(raw_text="文" * 1000 + "尾部", media=photo)
        preview = render_preview(event, sender, "full")
        self.assertEqual(preview, "发件人：甲\n消息类型：图片\n" + "文" * 1000)


def _binding(now):
    user = TelegramUser.objects.create(telegram_id=500)
    bot = TelegramBot.objects.create(name="合成机器人", enabled=True, telegram_id=777)
    account = TelegramLoginAccount.objects.create(
        label="合成用户", phone="synthetic-phone", telegram_id=user.telegram_id,
        status=TelegramLoginAccount.Status.LOGGED_IN, session_string="synthetic-session",
    )
    before = now - timedelta(minutes=2)
    return BarkBinding.objects.create(
        user=user, bot=bot, telegram_bot_id=bot.telegram_id, device_key="synthetic-device",
        private_account=account, private_since=before, enabled_since=before,
    )


@override_settings(CONFIG_ENCRYPTION_KEY="fake-preview-key")
@patch.dict(os.environ, ENABLE_BARK_NETWORK="1", ENABLE_TELEGRAM_ACCOUNT_NETWORK="1")
class BarkContentDeliveryTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.enterContext(patch("django.utils.timezone.now", side_effect=lambda: self.now))
        self.binding = _binding(self.now)
        self.preference = NoticePreference.objects.create(**content_owner(self.binding))
        self.send = Mock()

    def change(self, mode, *, confirmed=True):
        apply_content_change(self.binding, self.preference, mode, confirmed=confirmed)
        self.now += timedelta(seconds=1)

    def queue(self, message_id=1, *, preview=None, received=None):
        if preview is None:
            preview = partial(render_preview, _event(raw_text="合成正文"), SimpleNamespace(first_name="发件甲"))
        return queue_private_notice(
            account_id=self.binding.private_account_id, telegram_user_id=500,
            message_id=message_id, received_at=received or self.now, preview=preview,
        )

    def deliver(self):
        return deliver_personal_batch(stopping=lambda: False, send=self.send)

    def assert_cleared(self):
        self.assertFalse(BarkPersonalNotice.objects.filter(private_preview__isnull=False).exists())

    def test_default_pending_and_preconsent_do_not_collect_previews(self):
        preview = Mock(side_effect=AssertionError("未授权时不应生成预览"))
        self.assertTrue(self.queue(1, preview=preview))
        self.change("full", confirmed=False)
        self.assertTrue(self.queue(2, preview=preview))
        before = self.now
        self.change("full")
        self.assertTrue(self.queue(3, preview=preview, received=before))
        preview.assert_not_called()
        self.assert_cleared()
        self.assertEqual(self.deliver()["sent"], 3)
        for call in self.send.call_args_list:
            self.assertNotIn("发件人", call.kwargs["body"])

    def test_only_first_accepted_event_renders_and_success_wipes_preview(self):
        self.change("full")
        preview = Mock(return_value="合成正文")
        self.assertTrue(self.queue(preview=preview))
        self.assertFalse(self.queue(preview=preview))
        stored = BarkPersonalNotice.objects.get().private_preview
        self.assertNotIn("合成正文", stored)
        self.assertIn("合成正文", decrypt_text(stored))
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertIn("合成正文", self.send.call_args.kwargs["body"])
        self.assert_cleared()
        self.assertFalse(self.queue(preview=preview))
        preview.assert_called_once_with("full")

    def test_pending_expansion_cannot_elevate_an_existing_summary(self):
        self.change("summary")
        self.assertTrue(self.queue())
        self.change("full", confirmed=False)
        self.assertEqual(self.deliver()["sent"], 1)
        body = self.send.call_args.kwargs["body"]
        self.assertIn("发件甲", body)
        self.assertNotIn("合成正文", body)
        self.assert_cleared()

    def test_sensitive_message_only_sends_private_alert(self):
        self.change("full")
        preview = partial(render_preview, _event(raw_text="合成验证码 4321"), SimpleNamespace(first_name="发件甲"))
        self.assertTrue(self.queue(preview=preview))
        self.assert_cleared()
        self.assertEqual(self.deliver()["sent"], 1)
        body = self.send.call_args.kwargs["body"]
        self.assertIn("收到时间", body)
        self.assertNotIn("发件甲", body)
        self.assertNotIn("4321", body)

    def test_retry_retains_ciphertext_only_until_final_outcome(self):
        self.change("full")
        self.assertTrue(self.queue())
        self.send.side_effect = BarkError("network_error", retryable=True)
        for delay in (30, 120, 300):
            self.assertEqual(self.deliver()["retried"], 1)
            self.assertTrue(BarkPersonalNotice.objects.get().private_preview)
            self.now += timedelta(seconds=delay)
        self.assertEqual(self.deliver()["failed"], 1)
        self.assert_cleared()

    def test_settings_change_during_send_cannot_restore_ciphertext_or_retry(self):
        self.change("full")
        self.assertTrue(self.queue())

        def revoke(**kwargs):
            self.change("private")
            raise BarkError("network_error", retryable=True)

        self.send.side_effect = revoke
        self.deliver()
        self.now += timedelta(seconds=61)
        self.assertFalse(any(self.deliver().values()))
        self.assert_cleared()
        self.assertIsNone(BarkPersonalNotice.objects.get().next_attempt_at)
        self.send.assert_called_once()

    def test_network_pause_after_claim_preserves_last_attempt_and_preview(self):
        self.change("full")
        self.assertTrue(self.queue())
        notice = BarkPersonalNotice.objects.get()
        original = notice.private_preview
        self.assertIsNotNone(original)
        BarkPersonalNotice.objects.filter(pk=notice.pk).update(attempts=3)

        # 两个依赖都可能在领取租约后才暂停，不能用掉最后一次尝试。
        for check in ("bark_delivery.network_enabled", "bark_personal.background_network_enabled"):
            with self.subTest(check=check), patch(f"botcore.services.{check}", return_value=False):
                self.assertEqual(self.deliver()["skipped"], 1)
                notice.refresh_from_db()
                self.assertEqual((notice.attempts, notice.lease_id), (3, None))
                self.assertEqual(notice.private_preview, original)
                self.assertEqual(notice.next_attempt_at, self.now)
                self.send.assert_not_called()

        self.assertEqual(self.deliver()["sent"], 1)
        self.assertIn("合成正文", self.send.call_args.kwargs["body"])
        self.assert_cleared()
        self.assertFalse(any(self.deliver().values()))
        self.send.assert_called_once()

    def pause_after_claim(self, change, *, network="telegram_account"):
        push = bark_personal._push

        def pause(notice, send):
            switch = ModuleSwitch.objects.create(key="accounts" if network == "telegram_account" else network, enabled=False)
            outcome = push(notice, send)
            self.assertEqual(outcome, "skipped")
            change()
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True)
            return outcome

        with patch.object(bark_personal, "_push", side_effect=pause):
            return self.deliver()

    def assert_cancelled_after_pause(self, change, **kwargs):
        self.assertEqual(self.pause_after_claim(change, **kwargs)["cancelled"], 1)
        notice = BarkPersonalNotice.objects.get()
        self.assertIsNone(notice.lease_id)
        self.assertIsNone(notice.next_attempt_at)
        self.assertIsNone(notice.private_preview)
        self.assertFalse(any(self.deliver().values()))
        self.send.assert_not_called()

    def test_pause_rechecks_binding_version_before_releasing_notice(self):
        self.change("full")
        self.assertTrue(self.queue())
        self.assert_cancelled_after_pause(lambda: BarkBinding.objects.update(version=uuid4()))

    def test_pause_rechecks_account_session_before_releasing_notice(self):
        self.change("full")
        self.assertTrue(self.queue())
        self.assert_cancelled_after_pause(lambda: TelegramLoginAccount.objects.update(session_string=""))

    def test_pause_rechecks_private_preference_even_without_preview(self):
        self.assertTrue(self.queue())

        def mute_and_resume():
            apply_switch_changes(self.preference, {"private": False})
            apply_switch_changes(self.preference, {"private": True})

        self.assert_cancelled_after_pause(mute_and_resume)

    def test_bark_pause_rechecks_content_revision_after_preview_was_prepared(self):
        self.change("full")
        self.assertTrue(self.queue())

        def invalidate_preview():
            self.preference.rules["bark_content"]["delivery_revision"] = uuid4().hex
            self.preference.save(update_fields=["rules"])

        self.assert_cancelled_after_pause(invalidate_preview, network="bark")

    def test_pause_wipes_preview_that_expired_after_claim(self):
        self.change("full")
        self.assertTrue(self.queue())
        self.now += timedelta(minutes=14, seconds=59)

        def expire():
            self.now += timedelta(seconds=2)

        self.assert_cancelled_after_pause(expire)

    def test_pause_does_not_change_reclaimed_notice(self):
        self.change("full")
        self.assertTrue(self.queue())
        notice = BarkPersonalNotice.objects.get()
        original = notice.private_preview
        new_lease = uuid4()

        def reclaim():
            self.now += timedelta(seconds=61)
            BarkPersonalNotice.objects.update(
                lease_id=new_lease, next_attempt_at=self.now + timedelta(seconds=60), attempts=2,
            )

        self.assertFalse(any(self.pause_after_claim(reclaim).values()))
        notice.refresh_from_db()
        self.assertEqual((notice.lease_id, notice.attempts, notice.private_preview), (new_lease, 2, original))
        self.assertEqual(notice.next_attempt_at, self.now + timedelta(seconds=60))
        self.send.assert_not_called()

    def test_no_retry_past_preview_expiry(self):
        self.change("full")
        self.queue()
        self.now += timedelta(minutes=14, seconds=45)
        self.send.side_effect = BarkError("network_error", retryable=True)
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.assert_cleared()
        self.assertIsNone(BarkPersonalNotice.objects.get().next_attempt_at)

    def test_mute_clears_private_preview_without_cancelling_device_test(self):
        self.change("full")
        self.assertTrue(self.queue())
        BarkPersonalNotice.objects.create(binding=self.binding, version=self.binding.version)
        apply_switch_changes(self.preference, {"private": False})
        self.assert_cleared()
        self.assertFalse(self.queue(2))
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertIn("测试", self.send.call_args.kwargs["title"])

    def test_preview_is_bound_to_message_and_active_authorization(self):
        self.change("full")
        self.queue(1)
        self.queue(2)
        copied = BarkPersonalNotice.objects.get(message_id=1).private_preview
        BarkPersonalNotice.objects.filter(message_id=2).update(private_preview=copied)
        BarkPersonalNotice.objects.filter(message_id=1).update(private_preview="invalid")
        self.assertEqual(self.deliver()["cancelled"], 2)
        self.queue(3)
        self.preference.rules["bark_content"]["delivery_revision"] = uuid4().hex
        self.preference.save(update_fields=["rules"])
        self.assertEqual(self.deliver()["cancelled"], 1)
        self.send.assert_not_called()
        self.assert_cleared()

    def test_expired_preview_wiped_before_deduplication_record_is_deleted(self):
        self.change("full")
        self.queue()
        self.now += timedelta(minutes=16)
        prune_personal_notices()
        self.assert_cleared()
        self.assertIsNone(BarkPersonalNotice.objects.get().next_attempt_at)
        self.assertFalse(any(self.deliver().values()))
        self.send.assert_not_called()


@override_settings(CONFIG_ENCRYPTION_KEY="fake-preview-key")
@patch.dict(os.environ, ENABLE_BARK_NETWORK="1", ENABLE_TELEGRAM_ACCOUNT_NETWORK="1")
class BarkPreviewListenerTests(TransactionTestCase):
    def test_short_update_uses_verified_sender_without_fetching_message_history(self):
        with transaction.atomic():
            binding = _binding(timezone.now())
            preference = NoticePreference.objects.create(**content_owner(binding))
            apply_content_change(binding, preference, "full", confirmed=True)
        account = binding.private_account
        target = bark_incoming._Target(account.pk, account.telegram_id, account.updated_at)
        client = FakeClient()
        client.get_entity.return_value = SimpleNamespace(id=901, bot=False, first_name="合成用户")

        async def simulate(handler):
            update = types.UpdateShortMessage(
                id=5, user_id=901, pts=5, pts_count=1, message="合成短消息", date=timezone.now(), out=False,
            )
            await handler(events.NewMessage.build(update, self_id=500))

        client.while_connected.side_effect = simulate
        emit = Mock()
        with patch.object(bark_incoming.telegram_accounts, "prepare_listener_client", return_value=client):
            async_to_sync(bark_incoming._listen)(target, emit, RuntimeWarningLimiter())
        emit.assert_not_called()
        client.get_entity.assert_awaited_once_with(types.PeerUser(901))
        send = Mock()
        self.assertEqual(deliver_personal_batch(stopping=lambda: False, send=send)["sent"], 1)
        self.assertIn("合成用户", send.call_args.kwargs["body"])
        self.assertIn("合成短消息", send.call_args.kwargs["body"])
        self.assertIsNone(BarkPersonalNotice.objects.get().private_preview)
