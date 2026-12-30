"""使用 Telethon 消息对象和假客户端验证公开群的读取、身份及消息边界。"""

import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone
from telethon import errors, types

from botcore.models import BarkBinding, BotSettings, ModuleSwitch, TelegramBot, TelegramLoginAccount, TelegramUser
from botcore.tron.addresses import hex_to_address
from botcore.tron.freeze_sentinel import BOT_ID, GROUP_ID, SentinelUnavailable, poll_sentinel


ADDRESS = hex_to_address("41" + "23" * 20)
WARNING = f"⚠️ 地址：{ADDRESS}\n状态：🟠 即将冻结 请及时转移USDT\nUSDT余额：12.234567\nTRX余额：0"
RESULT = WARNING.replace("🟠 即将冻结 请及时转移USDT", "🔴 已冻结")


def _message(pk, **fields):
    sender = fields.pop("sender", types.User(id=BOT_ID, bot=True, username="UsdtQKbot"))
    message = types.Message(**{
        "id": pk, "from_id": types.PeerUser(BOT_ID), "peer_id": types.PeerChannel(GROUP_ID),
        "message": WARNING, "date": timezone.now() - timedelta(seconds=1), **fields,
    })
    message._sender = sender
    return message


@override_settings(CONFIG_ENCRYPTION_KEY="temporary-fake-key")
class SentinelTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"ENABLE_TELEGRAM_ACCOUNT_NETWORK": "1"}))
        self.now = timezone.now()
        self.since = self.now - timedelta(minutes=6)
        self.enterContext(patch("django.utils.timezone.now", return_value=self.now))
        BotSettings.objects.create(telegram_api_id="123", telegram_api_hash="synthetic")
        self.account = TelegramLoginAccount.objects.create(
            label="离线账号", phone="+12025550100", telegram_id=500,
            session_string="synthetic-session", status=TelegramLoginAccount.Status.LOGGED_IN,
        )
        self.group = SimpleNamespace(
            id=GROUP_ID, megagroup=True, broadcast=False, title="钱包地址冻结预警", username="tronsentinel",
        )
        # 客户端仅提供只读方法，加入、发言、标记已读等意外操作会使测试失败。
        self.client = SimpleNamespace(
            connect=AsyncMock(), get_me=AsyncMock(return_value=types.User(id=500, bot=False)),
            get_entity=AsyncMock(return_value=self.group), get_messages=AsyncMock(return_value=[]),
            disconnect=AsyncMock(),
        )
        self.factory = self.enterContext(patch(
            "botcore.services.telegram_accounts.create_telegram_client", return_value=self.client,
        ))

    def test_initial_baseline_ordered_page_duplicates_and_empty_page(self):
        warning = _message(12)
        self.client.get_messages.side_effect = [
            [_message(11)], [_message(14, message=RESULT), _message(13, message="其他消息"), warning, warning],
            [], [_message(13)],
        ]
        self.assertEqual(poll_sentinel(self.account, None, self.since), (11, []))
        self.client.get_messages.assert_awaited_once_with(self.group, limit=1)
        cursor, signals = poll_sentinel(self.account, 11, self.since)
        self.client.get_messages.assert_awaited_with(self.group, limit=100, reverse=True, min_id=11)
        self.assertEqual(cursor, 14)
        self.assertEqual(signals, [
            {
                "alert_type": kind, "address_value": ADDRESS, "message_id": pk,
                "observed_at": warning.date, "expires_at": warning.date + timedelta(minutes=5),
            }
            for pk, kind in [(12, "usdt_freeze_sentinel"), (14, "usdt_frozen_sentinel")]
        ])
        self.assertEqual(poll_sentinel(self.account, cursor, self.since), (14, []))
        self.assertEqual(poll_sentinel(self.account, cursor, self.since), (14, []))
        self.assertEqual(self.client.disconnect.await_count, 4)

    def test_skip_forged_and_expired_alerts_and_advance(self):
        tampered = ADDRESS[:-1] + ("1" if ADDRESS[-1] != "1" else "2")
        changes = [
            {"sender": None}, {"sender": types.User(id=BOT_ID, bot=False, username="UsdtQKbot")},
            {"sender": types.User(id=501, bot=True, username="UsdtQKbot")},
            {"sender": types.User(id=BOT_ID, bot=True, username="OtherBot")},
            {"from_id": types.PeerUser(501)}, {"via_bot_id": 501}, {"out": True},
            {"fwd_from": types.MessageFwdHeader(date=self.now)}, {"edit_date": self.now},
            {"date": self.now - timedelta(minutes=5)}, {"date": self.now + timedelta(seconds=31)},
            {"date": self.now - timedelta(seconds=90)}, {"date": timezone.make_naive(self.now)},
            {"message": WARNING.replace(ADDRESS, tampered)}, {"message": WARNING + "\n其他文案"},
            {"message": WARNING.replace("12.234567", "12.2345678")}, {"message": RESULT.replace("TRX余额：0", "TRX余额：-1")},
            {"message": WARNING.replace("12.234567", "1e6")}, {"message": WARNING + " "},
            {"entities": [types.MessageEntityBold(offset=1, length=2)]}, {"media": types.MessageMediaPhoto()},
        ]
        self.client.get_messages.return_value = [_message(n, **fields) for n, fields in enumerate(changes, 1)]
        self.assertEqual(poll_sentinel(self.account, 0, self.now - timedelta(seconds=90)), (len(changes), []))

    def test_network_disabled_ineligible_or_busy_account_never_opens_connection(self):
        pause = ModuleSwitch.objects.create(key="accounts", enabled=False)
        with self.assertRaises(SentinelUnavailable):
            poll_sentinel(self.account, 10, self.since)
        pause.delete()
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(status=TelegramLoginAccount.Status.PENDING)
        with self.assertRaises(SentinelUnavailable):
            poll_sentinel(self.account, 10, self.since)
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(status=TelegramLoginAccount.Status.LOGGED_IN)
        BarkBinding.objects.create(
            user=TelegramUser.objects.create(telegram_id=500),
            bot=TelegramBot.objects.create(name="离线", telegram_id=777, enabled=True),
            telegram_bot_id=777, device_key="synthetic-device",
            private_account=self.account, enabled_since=self.since, private_since=self.since,
        )
        with patch.dict(os.environ, ENABLE_BARK_NETWORK="1"), self.assertRaises(SentinelUnavailable):
            poll_sentinel(self.account, 10, self.since)
        self.factory.assert_not_called()
        ModuleSwitch.objects.create(key="bark", enabled=False)
        self.assertEqual(poll_sentinel(self.account, 10, self.since), (10, []))

    def test_wrong_account_or_group_never_reads_history(self):
        for me in (None, types.User(id=501, bot=False), types.User(id=500, bot=True)):
            self.client.get_me.return_value = me
            with self.assertRaises(SentinelUnavailable):
                poll_sentinel(self.account, 10, self.since)
        self.client.get_me.return_value = types.User(id=500, bot=False)
        for field, bad in (("id", 1), ("megagroup", False), ("broadcast", True), ("username", "other"), ("title", "仿冒")):
            with patch.object(self.group, field, bad), self.assertRaises(SentinelUnavailable):
                poll_sentinel(self.account, 10, self.since)
        self.client.get_messages.assert_not_awaited()
        self.assertEqual(self.client.disconnect.await_count, 8)

    def test_mixed_group_read_failure_and_flood_wait_preserve_caller_cursor(self):
        self.client.get_messages.side_effect = [
            [_message(11), _message(12, peer_id=types.PeerChannel(2))],
            TimeoutError("sensitive"), errors.FloodWaitError(request=None, capture=51),
        ]
        for delay in (15, 15, 51):
            with self.assertRaises(SentinelUnavailable) as ctx:
                poll_sentinel(self.account, 10, self.since)
            self.assertEqual(ctx.exception.retry_after, delay)
            self.assertEqual(ctx.exception.rate_limited, delay == 51)
            self.assertNotIn("sensitive", str(ctx.exception))
        self.assertEqual(self.client.disconnect.await_count, 3)

    def test_exactly_fifteen_second_flood_wait_is_marked_as_rate_limited(self):
        self.client.get_messages.side_effect = errors.FloodWaitError(request=None, capture=15)
        with self.assertRaises(SentinelUnavailable) as ctx:
            poll_sentinel(self.account, 10, self.since)
        self.assertEqual(ctx.exception.retry_after, 15)
        self.assertTrue(ctx.exception.rate_limited)

    def test_revoked_during_read_discards_signals(self):
        async def changed(*args, **kwargs):
            await TelegramLoginAccount.objects.filter(pk=self.account.pk).aupdate(
                status=TelegramLoginAccount.Status.SESSION_EXPIRED,
            )
            return [_message(11)]

        self.client.get_messages.side_effect = changed
        with self.assertRaises(SentinelUnavailable):
            poll_sentinel(self.account, 10, self.since)
        self.client.disconnect.assert_awaited_once()

    def test_switch_off_during_account_check_prevents_further_telegram_reads(self):
        async def close_account_network():
            await ModuleSwitch.objects.acreate(pk="accounts", enabled=False)
            return types.User(id=500, bot=False)

        self.client.get_me.side_effect = close_account_network
        with self.assertRaises(SentinelUnavailable):
            poll_sentinel(self.account, 10, self.since)
        self.client.get_entity.assert_not_awaited()
        self.client.get_messages.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    def test_switch_off_while_connecting_skips_identity_and_history_reads(self):
        async def close_account_network():
            await ModuleSwitch.objects.acreate(pk="accounts", enabled=False)

        self.client.connect.side_effect = close_account_network
        with self.assertRaises(SentinelUnavailable):
            poll_sentinel(self.account, 10, self.since)
        self.client.get_me.assert_not_awaited()
        self.client.get_entity.assert_not_awaited()
        self.client.get_messages.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    def test_invalid_cursor_or_naive_time_is_rejected_without_network(self):
        for cursor, since in [(-1, self.since), (True, self.since), (0, timezone.make_naive(self.since))]:
            with self.assertRaises(ValueError):
                poll_sentinel(self.account, cursor, since)
        self.factory.assert_not_called()
