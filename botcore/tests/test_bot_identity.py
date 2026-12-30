from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from django.db import OperationalError
from django.test import TransactionTestCase

from botcore.bot.identity import save_bot_identity
from botcore.bot.polling import BotPoller, BotPolling
from botcore.bot.transport import TelegramBotIdentity
from botcore.bot.updates import UpdateResult
from botcore.crypto import encrypt_text
from botcore.models import TelegramBot


@patch.dict("os.environ", ENABLE_TELEGRAM_NETWORK="1")
class BotIdentitySyncTests(TransactionTestCase):
    # 轮询线程结束会关闭数据库连接，测试同步调用时需要保留相同的生命周期。
    token = "12345678901:synthetic-bot-token"

    def setUp(self):
        self.bot = TelegramBot.objects.create(
            name="Local alias",
            enabled=True,
            token_ciphertext=encrypt_text(self.token),
        )
        self.poller = BotPoller(self.bot, self.token)
        self.emit = Mock()
        self.transport = Mock()
        self.transport.get_me.return_value = TelegramBotIdentity(
            12345678901, "Telegram display name", "example_bot",
        )
        self.transport.get_updates.side_effect = self.finish_poll

    def finish_poll(self, **_kwargs):
        self.poller.stop_event.set()
        return []

    def run_poller(self):
        with (
            patch("botcore.bot.polling.TelegramBotAPITransport", return_value=self.transport),
            patch.object(self.poller.stop_event, "wait", side_effect=AssertionError("Poll retry triggered")),
        ):
            BotPolling(emit=self.emit)._poll_forever(self.poller, timeout=10)

    def test_startup_saves_public_identity_and_preserves_local_configuration(self):
        saved_at = self.bot.updated_at

        self.run_poller()

        self.transport.get_me.assert_called_once()
        self.transport.get_updates.assert_called_once_with(offset=None, timeout=0)
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.name, "Local alias")
        self.assertEqual(self.bot.telegram_name, "Telegram display name")
        self.assertEqual(self.bot.username, "example_bot")
        self.assertEqual(self.bot.telegram_id, 12345678901)
        self.assertEqual(self.bot.updated_at, saved_at)
        self.assertTrue(self.bot.enabled)

    def test_startup_write_lock_keeps_polling_and_retries_public_identity_when_due(self):
        clock = Mock(return_value=0)
        saved_ids = []
        attempts = []

        def save(bot, token, identity):
            attempts.append(clock())
            if len(attempts) == 1:
                raise OperationalError("database table is locked")
            return save_bot_identity(bot, token, identity)

        def updates(**_kwargs):
            self.bot.refresh_from_db()
            saved_ids.append(self.bot.telegram_id)
            if len(saved_ids) == 3:
                return self.finish_poll()
            clock.return_value = 59 if len(saved_ids) == 1 else 60
            return []

        self.transport.get_updates.side_effect = updates
        with (
            patch("botcore.bot.polling.time.monotonic", new=clock),
            patch("botcore.bot.polling.save_bot_identity", side_effect=save),
        ):
            self.run_poller()

        self.assertEqual(attempts, [0, 60])
        self.assertEqual(saved_ids, [None, None, self.transport.get_me.return_value.telegram_id])
        self.assertEqual(self.transport.get_me.call_count, 2)
        self.transport.send_message.assert_not_called()

    def test_first_batch_and_refresh_route_commands_by_live_identity_even_if_save_is_delayed(self):
        self.bot.username = "old_bot"
        self.bot.save(update_fields=["username"])
        now = Mock(return_value=0)
        self.transport.get_me.side_effect = [
            TelegramBotIdentity(12345678901, "当前身份", "current_bot"),
            TelegramBotIdentity(12345678901, "新身份", "renamed_bot"),
        ]
        batches = iter((("old_bot", "current_bot"), ("current_bot", "renamed_bot")))

        def get_updates(**_kwargs):
            targets = next(batches, None)
            if targets is None:
                return self.finish_poll()
            now.return_value = 300
            return [
                {"update_id": self.transport.get_updates.call_count * 10 + index, "message": {
                    "chat": {"id": -7, "type": "group"}, "from": {"id": index}, "text": f"/id@{target}",
                }}
                for index, target in enumerate(targets, start=1)
            ]

        self.transport.get_updates.side_effect = get_updates
        with (
            patch("botcore.bot.polling.save_bot_identity", return_value=False),
            patch("botcore.bot.polling.time.monotonic", new=now),
        ):
            self.run_poller()

        self.assertEqual(
            [sent.kwargs["text"] for sent in self.transport.send_message.call_args_list],
            ["用户 ID: 2", "用户 ID: 2"],
        )
        self.assertEqual(self.transport.get_me.call_count, 2)
        self.assertEqual(self.bot.update_receipts.count(), 4)

    def test_periodic_refresh_retries_after_failure_while_processing_updates(self):
        now = Mock(return_value=0)
        next_times = iter((299, 300, 359, 360))
        lookups = []
        observed_profiles = []
        private_text = "sensitive error details"

        def lookup_identity():
            lookups.append(now.return_value)
            if now.return_value == 300:
                raise HTTPError(f"https://example.test/bot{self.token}", 429, private_text, None, None)
            if now.return_value == 360:
                return TelegramBotIdentity(12345678901, "Renamed by Telegram", None)
            return TelegramBotIdentity(12345678901, "Telegram display name", "example_bot")

        def get_updates(**_kwargs):
            bot = TelegramBot.objects.get(pk=self.bot.pk)
            observed_profiles.append((bot.telegram_name, bot.username))
            next_time = next(next_times, None)
            if next_time is None:
                return self.finish_poll()
            now.return_value = next_time
            return [{"update_id": len(observed_profiles)}]

        self.transport.get_me.side_effect = lookup_identity
        self.transport.get_updates.side_effect = get_updates
        with (
            patch("botcore.bot.polling.time.monotonic", new=now),
            patch("botcore.bot.polling.handle_update", return_value=UpdateResult()) as handle_update,
        ):
            self.run_poller()

        self.assertEqual(lookups, [0, 300, 360])
        self.assertEqual(
            observed_profiles, [("Telegram display name", "example_bot")] * 4 + [("Renamed by Telegram", "")],
        )
        self.assertEqual(handle_update.call_count, 4)
        self.assertEqual(self.transport.get_updates.call_args_list, [
            call(offset=None, timeout=0), call(offset=2, timeout=10), call(offset=3, timeout=10),
            call(offset=4, timeout=10), call(offset=5, timeout=10),
        ])
        warnings = [event for event in self.emit.call_args_list if event.args[0] == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].kwargs["http_status"], 429)
        self.assertNotIn(self.token, repr(warnings))
        self.assertNotIn(private_text, repr(warnings))

    def test_identity_response_does_not_overwrite_changes_made_during_request(self):
        previous_profile = {"telegram_name": "Previous name", "username": "previous_bot", "telegram_id": 21}
        changed_profile = {**previous_profile, "username": "edited_bot", "telegram_id": 31}
        bots = TelegramBot.objects.filter(pk=self.bot.pk)
        cases = (
            ({"token_ciphertext": encrypt_text("987654321:synthetic-replacement-token")}, previous_profile),
            ({"enabled": False}, previous_profile),
            (changed_profile, changed_profile),
        )
        for change, expected in cases:
            with self.subTest(changed_fields=tuple(change)):
                bots.update(enabled=True, token_ciphertext=encrypt_text(self.token), **previous_profile)
                self.bot.refresh_from_db()
                self.poller.stop_event.clear()

                def get_identity():
                    bots.update(**change)
                    return self.transport.get_me.return_value

                self.transport.get_me.side_effect = get_identity
                self.run_poller()

                self.assertEqual(bots.values(*previous_profile).get(), expected)

    def test_stop_requested_during_identity_lookup_skips_profile_write(self):
        def stop_during_lookup():
            self.poller.stop_event.set()
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = stop_during_lookup

        self.run_poller()

        self.transport.get_updates.assert_not_called()
        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.telegram_name)
        self.assertIsNone(self.bot.telegram_id)

    def test_deleted_bot_is_not_recreated_by_in_flight_identity_lookup(self):
        bots = TelegramBot.objects.filter(pk=self.bot.pk)

        def delete_during_lookup():
            bots.delete()
            return self.transport.get_me.return_value

        self.transport.get_me.side_effect = delete_during_lookup

        self.run_poller()

        self.assertFalse(bots.exists())

    def test_duplicate_telegram_id_keeps_current_identity_and_polling(self):
        existing = TelegramBot.objects.create(name="Existing binding", telegram_id=12345678901)
        TelegramBot.objects.filter(pk=self.bot.pk).update(
            telegram_id=21, telegram_name="Previous name", username="previous_bot",
        )
        self.bot.refresh_from_db()

        self.run_poller()

        self.transport.get_updates.assert_called_once_with(offset=None, timeout=0)
        self.bot.refresh_from_db()
        existing.refresh_from_db()
        self.assertEqual(
            (self.bot.telegram_id, self.bot.telegram_name, self.bot.username), (21, "Previous name", "previous_bot"),
        )
        self.assertEqual(existing.telegram_id, 12345678901)
