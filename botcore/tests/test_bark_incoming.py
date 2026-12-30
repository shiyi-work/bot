"""用隔离数据库和假客户端验证本人授权、消息边界及热更新。"""

import asyncio
import os
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from telethon import events, types
from telethon.extensions.binaryreader import BinaryReader

from botcore.models import (
    BarkBinding, BarkPersonalNotice, BotSettings, NetworkHeartbeat, ModuleSwitch, TelegramBot, TelegramLoginAccount,
    TelegramUser,
)
from botcore.runtime_logging import RuntimeWarningLimiter
from botcore.services import bark_incoming as incoming
from botcore.services.telegram_accounts import TelegramAccountError


def _event(**changes):
    return SimpleNamespace(**{
        "sender": SimpleNamespace(id=901, bot=False), "chat_id": 901, "sender_id": 901,
        "is_private": True, "is_group": False, "is_channel": False, "out": False, "action": None,
        "id": 14, "date": timezone.now(), **changes,
    })


class FakeClient:
    def __init__(self):
        self.connect = AsyncMock()
        self.get_me = AsyncMock(return_value=SimpleNamespace(id=500, bot=False))
        self.get_entity = AsyncMock(return_value=None)
        self.add_event_handler = Mock()
        self.set_receive_updates = AsyncMock()
        self.disconnect = AsyncMock()
        self.while_connected = AsyncMock()

    @property
    def disconnected(self):
        handler, builder = self.add_event_handler.call_args.args
        assert builder.incoming and not builder.outgoing
        return self.while_connected(handler)


@override_settings(CONFIG_ENCRYPTION_KEY="temporary-fake-key")
class BarkIncomingTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "ENABLE_BARK_NETWORK": "1", "ENABLE_TELEGRAM_ACCOUNT_NETWORK": "1",
        }))
        BotSettings.objects.create(telegram_api_id="123", telegram_api_hash="fake-hash")
        owner = TelegramUser.objects.create(telegram_id=500)
        bot = TelegramBot.objects.create(name="Test", telegram_id=777, enabled=True)
        self.account = TelegramLoginAccount.objects.create(
            label="Test", phone="+12025550100", telegram_id=owner.telegram_id,
            session_string="fake-session", status=TelegramLoginAccount.Status.LOGGED_IN,
        )
        before = timezone.now() - timedelta(minutes=1)
        self.binding = BarkBinding.objects.create(
            user=owner, bot=bot, telegram_bot_id=777, device_key="synthetic-device",
            private_account=self.account, enabled_since=before, private_since=before,
        )
        self.target = incoming._Target(self.account.pk, 500, self.account.updated_at)
        self.emit = Mock()
        self.client = FakeClient()
        self.factory = self.enterContext(patch(
            "botcore.services.telegram_accounts.create_telegram_client", return_value=self.client,
        ))

    def listen(self):
        async_to_sync(incoming._listen)(self.target, self.emit, RuntimeWarningLimiter())

    def test_live_human_private_message_only_and_no_content_saved(self):
        async def send(handler):
            for pk, changes in enumerate([
                {"is_private": False}, {"is_group": True}, {"is_channel": True},
                {"out": True}, {"action": object()}, {"sender": None}, {"sender_id": None},
                {"sender": SimpleNamespace(id=901, bot=True)}, {"sender": SimpleNamespace(id=901)},
                {"sender": SimpleNamespace(id=901, bot=False, support=True)},
                {"date": timezone.now() - timedelta(seconds=10)},
                {"date": timezone.make_naive(timezone.now())}, {"chat_id": 200},
            ], 100):
                await handler(_event(id=pk, **changes))
            for pk, user_id in enumerate([0, 500, 777000, 333000, 42777], 200):
                await handler(_event(
                    id=pk, sender_id=user_id, chat_id=user_id, sender=SimpleNamespace(id=user_id, bot=False),
                ))
            accepted = _event(text="private-data")
            await handler(accepted)
            await handler(accepted)
            await BarkBinding.objects.filter(pk=self.binding.pk).aupdate(private_since=None)
            await handler(_event(id=15))

        self.client.while_connected.side_effect = send
        self.listen()
        self.client.set_receive_updates.assert_awaited_once_with(True)
        self.client.disconnect.assert_awaited_once()
        self.emit.assert_not_called()
        notice = BarkPersonalNotice.objects.get()
        self.assertEqual(notice.message_id, 14)
        self.assertEqual(notice.binding_id, self.binding.pk)
        self.assertNotIn("private-data", str(vars(notice)))

    def test_short_updates_fetch_only_sender_metadata_and_ignore_unknown_or_bot(self):
        def user(bot):
            original = types.User(id=901, bot=bot, bot_info_version=1 if bot else None)
            with BinaryReader(bytes(original)) as reader:
                return reader.tgread_object()

        async def send(handler):
            for pk in range(1, 6):
                update = types.UpdateShortMessage(
                    id=pk, user_id=901, pts=pk, pts_count=1, message="private-data",
                    date=timezone.now(), out=False,
                )
                await handler(events.NewMessage.build(update, self_id=500))

        self.client.get_entity.side_effect = [
            None, user(True), types.UserEmpty(id=901), ValueError("private-data"), user(None),
        ]
        self.client.while_connected.side_effect = send
        self.listen()
        self.assertEqual(self.client.get_entity.await_count, 5)
        for call in self.client.get_entity.await_args_list:
            self.assertEqual(call.args, (types.PeerUser(901),))
        self.assertEqual(BarkPersonalNotice.objects.get().message_id, 5)
        self.assertNotIn("private-data", str(self.emit.call_args_list))

    def test_network_flags_account_states_and_device_opt_in(self):
        for key in ["bark", "accounts"]:
            row = ModuleSwitch.objects.create(key=key, enabled=False)
            with self.subTest(module=key):
                self.assertEqual(async_to_sync(incoming._targets)(), (set(), "network_disabled"))
                self.listen()
            row.delete()
        for status in TelegramLoginAccount.Status:
            if status != TelegramLoginAccount.Status.LOGGED_IN:
                TelegramLoginAccount.objects.filter(pk=self.account.pk).update(status=status)
                self.listen()
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(
            status=TelegramLoginAccount.Status.LOGGED_IN, telegram_id=501,
        )
        self.listen()
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(telegram_id=500)
        BarkBinding.objects.filter(pk=self.binding.pk).update(private_since=None)
        self.listen()
        self.factory.assert_not_called()

    def test_wrong_account_bot_or_revocation_during_connect_never_subscribes(self):
        for me in [None, SimpleNamespace(id=501, bot=False), SimpleNamespace(id=500, bot=True)]:
            self.client.get_me.return_value = me
            with self.assertRaises(TelegramAccountError):
                self.listen()

        async def changed():
            await BarkBinding.objects.filter(pk=self.binding.pk).aupdate(enabled=False)
            return SimpleNamespace(id=500, bot=False)

        self.client.get_me.side_effect = changed
        self.listen()
        self.client.add_event_handler.assert_not_called()
        self.client.set_receive_updates.assert_not_called()
        self.assertEqual(self.client.disconnect.await_count, 4)

    def test_network_revoked_during_connect_prevents_the_next_call(self):
        async def disable():
            await ModuleSwitch.objects.acreate(key="accounts", enabled=False)

        self.client.connect.side_effect = disable
        self.listen()
        self.client.get_me.assert_not_awaited()
        self.client.set_receive_updates.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    def test_reenabled_network_refuses_events_from_the_previous_connection(self):
        targets, reason = async_to_sync(incoming._targets)()
        self.assertFalse(reason)
        old = targets.pop()

        async def reenable(handler):
            await ModuleSwitch.objects.acreate(key="accounts", enabled=False)
            await ModuleSwitch.objects.filter(pk="accounts").aupdate(enabled=True, version=2)
            await handler(_event(sender=None))
            await handler(_event())

        self.client.while_connected.side_effect = reenable
        async_to_sync(incoming._listen)(old, self.emit, RuntimeWarningLimiter())
        self.assertFalse(BarkPersonalNotice.objects.exists())
        self.client.get_entity.assert_not_awaited()
        targets, _ = async_to_sync(incoming._targets)()
        self.assertNotIn(old, targets)
        self.assertEqual(len(targets), 1)

    def test_mixed_listener_results_report_partial_until_every_target_is_connected(self):
        other = TelegramUser.objects.create(telegram_id=501)
        failed_account = TelegramLoginAccount.objects.create(
            label="离线", phone="+12025550101", telegram_id=other.telegram_id,
            session_string="fake-session", status=TelegramLoginAccount.Status.LOGGED_IN,
        )
        binding = BarkBinding.objects.create(
            user=other, bot=self.binding.bot, telegram_bot_id=777, device_key="second-synthetic-device",
            private_account=failed_account, private_since=timezone.now(),
        )
        stop = Event()
        failed = FakeClient()
        failed.connect.side_effect = TimeoutError()

        async def connected(handler):
            await asyncio.Event().wait()

        async def exercise():
            task = asyncio.create_task(incoming._supervise(stop, self.emit))
            rows = NetworkHeartbeat.objects.filter(key="bark_listener", state="running")
            try:
                while not await rows.filter(reason="partial").aexists():
                    await asyncio.sleep(0.01)
                failed.connect.assert_awaited()
                self.client.set_receive_updates.assert_awaited_once_with(True)
                await BarkBinding.objects.filter(pk=binding.pk).aupdate(enabled=False)
                while not await rows.filter(reason="").aexists():
                    await asyncio.sleep(0.01)
                self.client.disconnect.assert_not_awaited()
            finally:
                stop.set()
                await task

        self.client.while_connected.side_effect = connected
        with (
            patch.object(incoming, "REFRESH_SECONDS", 0.05),
            patch.object(incoming.telegram_accounts, "prepare_listener_client",
                         side_effect=lambda account: failed if account.pk == failed_account.pk else self.client),
        ):
            async_to_sync(asyncio.wait_for)(exercise(), timeout=6)
        self.client.disconnect.assert_awaited_once()

    def test_listener_hot_start_pause_resume_and_actual_connected_heartbeat(self):
        stop = Event()
        switch = ModuleSwitch.objects.create(key="accounts", enabled=False)

        async def connected(handler):
            await asyncio.Event().wait()

        async def until(state, reason=""):
            while not await NetworkHeartbeat.objects.filter(key="bark_listener", state=state, reason=reason).aexists():
                await asyncio.sleep(0.01)

        async def exercise():
            task = asyncio.create_task(incoming._supervise(stop, self.emit))
            try:
                await until("waiting", "network_disabled")
                self.client.connect.assert_not_awaited()
                await ModuleSwitch.objects.filter(pk=switch.pk).aupdate(enabled=True, version=2)
                await until("running")
                self.client.set_receive_updates.assert_awaited_once_with(True)
                await ModuleSwitch.objects.filter(pk=switch.pk).aupdate(enabled=False, version=3)
                await until("waiting", "network_disabled")
                self.client.disconnect.assert_awaited_once()
                await ModuleSwitch.objects.filter(pk=switch.pk).aupdate(enabled=True, version=4)
                await until("running")
            finally:
                stop.set()
                await task

        self.client.while_connected.side_effect = connected
        with patch.object(incoming, "REFRESH_SECONDS", 0.04), patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="0"):
            async_to_sync(asyncio.wait_for)(exercise(), timeout=6)
        self.assertEqual(self.client.connect.await_count, 2)
        self.assertEqual(self.client.disconnect.await_count, 2)
        self.assertEqual(NetworkHeartbeat.objects.get(key="bark_listener").state, "stopped")
        self.emit.assert_not_called()

    def test_supervisor_reloads_and_stops_without_duplicate_connections(self):
        stop = Event()

        async def revoke(handler):
            await handler(_event())
            await BarkBinding.objects.filter(pk=self.binding.pk).aupdate(private_since=None)
            await asyncio.Event().wait()

        self.client.while_connected.side_effect = revoke
        self.client.disconnect.side_effect = stop.set
        with patch.object(incoming, "REFRESH_SECONDS", 0.05):
            async_to_sync(asyncio.wait_for)(incoming._supervise(stop, self.emit), timeout=4)
        self.factory.assert_called_once()
        self.client.disconnect.assert_awaited_once()
        self.emit.assert_not_called()
        self.assertEqual(BarkPersonalNotice.objects.count(), 1)

    def test_failure_logs_only_type_backs_off_and_always_disconnects(self):
        self.client.connect.side_effect = TimeoutError("secret-fake-session")
        with patch.object(incoming.asyncio, "sleep", side_effect=[None, asyncio.CancelledError()]) as wait:
            with self.assertRaises(asyncio.CancelledError):
                async_to_sync(incoming._watch)(self.target, self.emit, RuntimeWarningLimiter())
        self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 10])
        self.assertEqual(self.client.disconnect.await_count, 2)
        self.assertEqual(self.emit.call_count, 1)
        self.assertNotIn("secret-fake-session", str(self.emit.call_args_list))
