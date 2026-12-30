"""用离线客户端校验个人账号申请测试币的范围与发送结果。"""

import json
import os
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from telethon import errors, functions, types

from botcore.models import ModuleSwitch, TelegramLoginAccount
from botcore.services import telegram_accounts, testnet_faucet


ADDRESS = "T9yED5xMV5ARV98BexN97aLZ1UUq7eKSxm"
GROUP = "TronOfficialDevelopersGroupEn"
# 固定测试向量对应本地模拟账号，避免与实现共用计算逻辑。
EXPECTED_COOLDOWN_DIGEST = "9f64324c9697c6c9d69acbe748562e0ec0b4410c8ee0833d1b1bc3430e7f0d87"
DENIALS = (
    (errors.UserBannedInChannelError, "user_banned_in_channel"),
    (errors.ChatRestrictedError, "chat_restricted"),
    (errors.ChatSendPlainForbiddenError, "chat_send_plain_forbidden"),
    (errors.ChatWriteForbiddenError, "write_denied"),
)


class TestnetFaucetCommandTests(TestCase):
    def setUp(self):
        self.account = TelegramLoginAccount.objects.create(
            label="本地测试账号", phone="+12025550123", telegram_id=9_000_000_001,
            status=TelegramLoginAccount.Status.LOGGED_IN,
        )
        self.client_stub = AsyncMock()
        self.client_stub.is_user_authorized.return_value = True
        self.client_stub.get_me.return_value = SimpleNamespace(
            id=self.account.telegram_id, bot=False, username="example_faucet_user",
        )
        self.group = SimpleNamespace(username=GROUP, megagroup=True, left=False)
        self.client_stub.get_entity.return_value = self.group
        self.client_stub.send_message.return_value = SimpleNamespace(id=42)
        self.prepare = self.enterContext(
            patch.object(telegram_accounts, "prepare_logged_in_client", return_value=self.client_stub)
        )
        self.enterContext(patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="1"))

    def request(self, *args, **overrides):
        output = StringIO()
        options = dict(account_id=self.account.pk, network="nile", asset="trx", address=ADDRESS)
        call_command("request_testnet_tokens", *args, stdout=output, **(options | overrides))
        body = output.getvalue()
        self.assertEqual(len(body.splitlines()), 1)
        for private in (self.account.phone, str(self.account.telegram_id), "private-detail"):
            self.assertNotIn(private, body)
        return json.loads(body)

    def test_preview_does_not_create_client(self):
        self.assertEqual(self.request(), {"status": "ready"})
        self.assertEqual(self.request("--group", "zh1"), {"status": "ready"})
        self.assertEqual(self.request("--group", "zh2", "--cooldown-key"), {
            "status": "ready", "cooldown_key": EXPECTED_COOLDOWN_DIGEST,
        })
        self.prepare.assert_not_called()

    def test_cooldown_key_preview_uses_only_account_identity(self):
        expected = {"status": "ready", "cooldown_key": EXPECTED_COOLDOWN_DIGEST}
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.request("--cooldown-key"), expected)
        # 模块和网络开关另行读取，预检只对账号表查询一次，且不取会话。
        statements = [row["sql"] for row in queries if TelegramLoginAccount._meta.db_table in row["sql"]]
        self.assertEqual(len(statements), 1)
        self.assertNotIn("session_string", statements[0])
        other = TelegramLoginAccount.objects.create(
            label="另一条测试记录", phone="+12025550124", telegram_id=self.account.telegram_id,
            status=TelegramLoginAccount.Status.LOGGED_IN,
        )
        self.assertEqual(
            self.request("--cooldown-key", account_id=other.pk, network="shasta", asset="usdt"), expected,
        )
        self.prepare.assert_not_called()

    def test_cooldown_key_requires_logged_in_account(self):
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(
            status=TelegramLoginAccount.Status.SESSION_EXPIRED,
        )
        self.assertEqual(self.request("--cooldown-key"), {"status": "blocked", "reason": "account"})
        self.prepare.assert_not_called()

    def test_cooldown_key_invalid_modes_and_formats(self):
        for args in (
            ("--send", "--cooldown-key"),
            ("--expected-account-key", EXPECTED_COOLDOWN_DIGEST),
            ("--send", "--expected-account-key", ""),
            ("--send", "--expected-account-key", "a" * 63),
            ("--send", "--expected-account-key", "a" * 65),
            ("--send", "--expected-account-key", "z" * 64),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.request(*args), {"status": "blocked", "reason": "invalid_input"})
        self.prepare.assert_not_called()

    def test_matching_key_still_requires_online_identity(self):
        self.assertEqual(self.request("--send", "--expected-account-key", EXPECTED_COOLDOWN_DIGEST), {"status": "sent"})
        self.client_stub.get_me.return_value.id += 1
        result = self.request("--send", "--expected-account-key", EXPECTED_COOLDOWN_DIGEST)
        self.assertEqual(result, {"status": "blocked", "reason": "account"})
        self.client_stub.send_message.assert_awaited_once()

    def test_account_replaced_after_preview_stops_before_connecting(self):
        key = self.request("--cooldown-key")["cooldown_key"]
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(telegram_id=self.account.telegram_id + 1)
        result = self.request("--send", "--expected-account-key", key)
        self.assertEqual(result, {"status": "blocked", "reason": "account"})
        self.prepare.assert_not_called()

    def test_account_module_suspend_also_blocks_preflight(self):
        ModuleSwitch.objects.create(key="accounts", enabled=False)
        with patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="0"):
            self.assertEqual(self.request(send=True)["status"], "blocked")
            self.assertEqual(self.request("--cooldown-key"), {"status": "blocked", "reason": "network_disabled"})
        self.client_stub.connect.assert_not_awaited()

    def test_disabling_accounts_blocks_preflight_and_send_without_touching_client(self):
        ModuleSwitch.objects.create(key="accounts", enabled=False)
        blocked = {"status": "blocked", "reason": "network_disabled"}
        self.assertEqual(self.request("--cooldown-key"), blocked)
        self.assertEqual(self.request("--send"), blocked)
        self.prepare.assert_not_called()

    def test_disabling_accounts_in_flight_blocks_final_send(self):
        async def disable(*args):
            await ModuleSwitch.objects.acreate(key="accounts", enabled=False)
            return self.group

        self.client_stub.get_entity.side_effect = disable
        self.assertEqual(self.request("--send"), {"status": "blocked", "reason": "network_disabled"})
        self.client_stub.send_message.assert_not_awaited()
        self.client_stub.disconnect.assert_awaited_once()

    def test_runtime_network_overrides_environment_and_is_rechecked_before_send(self):
        setting = ModuleSwitch.objects.create(key="accounts", enabled=True, version=1)
        with patch.dict(os.environ, ENABLE_TELEGRAM_ACCOUNT_NETWORK="0"):
            self.assertEqual(self.request(), {"status": "ready"})
        self.prepare.assert_not_called()

        async def disable(*args):
            await ModuleSwitch.objects.filter(pk=setting.pk).aupdate(enabled=False, version=2)
            return self.group

        self.client_stub.get_entity.side_effect = disable
        blocked = {"status": "blocked", "reason": "network_disabled"}
        self.assertEqual(self.request("--send"), blocked)
        self.assertEqual(self.request("--cooldown-key"), blocked)
        self.assertEqual(self.request("--send"), blocked)
        self.prepare.assert_called_once()
        self.client_stub.send_message.assert_not_awaited()
        self.client_stub.disconnect.assert_awaited_once()

    def test_disabling_accounts_after_preparation_prevents_connection(self):
        def disable(*args, **kwargs):
            ModuleSwitch.objects.create(key="accounts", enabled=False)
            return self.client_stub

        self.prepare.side_effect = disable
        self.assertEqual(self.request("--send"), {"status": "blocked", "reason": "network_disabled"})
        self.client_stub.connect.assert_not_awaited()
        self.client_stub.send_message.assert_not_awaited()

    def test_network_off_during_connect_prevents_identity_and_group_requests(self):
        async def disable():
            await ModuleSwitch.objects.acreate(key="accounts", enabled=False)

        self.client_stub.connect.side_effect = disable
        self.assertEqual(self.request("--send"), {"status": "blocked", "reason": "network_disabled"})
        self.client_stub.is_user_authorized.assert_not_awaited()
        self.client_stub.get_me.assert_not_awaited()
        self.client_stub.get_entity.assert_not_awaited()
        self.client_stub.send_message.assert_not_awaited()
        self.client_stub.disconnect.assert_awaited_once()

    def test_invalid_address(self):
        result = self.request(send=True, address=ADDRESS[:-1] + "n")
        self.assertEqual(result["status"], "blocked")
        self.prepare.assert_not_called()

    def test_login_in_progress_is_untouched(self):
        pending = TelegramLoginAccount.Status.PASSWORD_REQUIRED
        TelegramLoginAccount.objects.filter(pk=self.account.pk).update(status=pending)
        self.assertEqual(self.request(send=True)["status"], "blocked")
        self.account.refresh_from_db(fields=["status"])
        self.assertEqual(self.account.status, pending)
        self.prepare.assert_not_called()

    def test_nile_trx_only_to_official_group(self):
        self.assertEqual(self.request(send=True)["status"], "sent")
        self.client_stub.assert_not_awaited()
        self.client_stub.get_entity.assert_awaited_once_with(GROUP)
        self.client_stub.send_message.assert_awaited_once_with(
            self.group, f"!nile {ADDRESS}", parse_mode=None, link_preview=False,
        )
        self.client_stub.disconnect.assert_awaited_once()

    def test_chinese_groups_check_only_the_selected_invite(self):
        for key, invite in (("zh1", "C2AxlIxQr5Q0ZjRl"), ("zh2", "ki9p_5GV2dUwYWQ9")):
            with self.subTest(group=key):
                self.client_stub.reset_mock()
                chat = SimpleNamespace(megagroup=True, left=False, username=None)
                self.client_stub.return_value = types.ChatInviteAlready(chat=chat)
                result = self.request("--group", key, "--send", "--expected-account-key", EXPECTED_COOLDOWN_DIGEST)
                self.assertEqual(result, {"status": "sent"})
                self.client_stub.assert_awaited_once_with(functions.messages.CheckChatInviteRequest(hash=invite))
                self.client_stub.get_entity.assert_not_awaited()
                self.client_stub.send_message.assert_awaited_once_with(
                    chat, f"!nile {ADDRESS}", parse_mode=None, link_preview=False,
                )

    def test_chinese_group_requires_membership_and_permission_without_join_or_fallback(self):
        muted = types.ChatBannedRights(until_date=None, send_plain=True)
        for response, reason in (
            (types.ChatInvite(title="测试群", photo=types.PhotoEmpty(id=1), participants_count=1, color=0), "not_member"),
            (types.ChatInvitePeek(chat=self.group, expires=None), "not_member"),
            (types.ChatInviteAlready(chat=SimpleNamespace(megagroup=False, left=False)), "group_mismatch"),
            (types.ChatInviteAlready(chat=SimpleNamespace(megagroup=True, left=True)), "not_member"),
            (types.ChatInviteAlready(chat=SimpleNamespace(megagroup=True, left=False, banned_rights=muted)), "group_muted"),
        ):
            with self.subTest(reason=reason):
                self.client_stub.reset_mock()
                self.client_stub.return_value = response
                self.assertEqual(self.request("--group", "zh1", "--send"), {"status": "blocked", "reason": reason})
                self.client_stub.assert_awaited_once()
                self.assertIsInstance(self.client_stub.await_args.args[0], functions.messages.CheckChatInviteRequest)
                self.client_stub.get_entity.assert_not_awaited()
                self.client_stub.send_message.assert_not_awaited()

    def test_invalid_group_invite_blocks_sending(self):
        for error in (errors.InviteHashExpiredError, errors.InviteHashInvalidError, errors.InviteHashEmptyError):
            with self.subTest(error=error.__name__):
                self.client_stub.side_effect = error(request="private-detail")
                self.assertEqual(self.request("--group", "zh2", "--send"), {
                    "status": "blocked", "reason": "invite_invalid",
                })
                self.client_stub.get_entity.assert_not_awaited()
                self.client_stub.send_message.assert_not_awaited()

    def test_arbitrary_group_rejected_by_command_and_service(self):
        with self.assertRaises(CommandError):
            self.request("--group", "other", "--send")
        result = testnet_faucet.request_tokens(
            account_id=self.account.pk, network="nile", asset="trx", address=ADDRESS, group="other", send=True,
        )
        self.assertEqual(result, {"status": "blocked", "reason": "invalid_input"})
        self.prepare.assert_not_called()

    def test_shasta_usdt_command(self):
        self.assertEqual(self.request(send=True, network="shasta", asset="usdt")["status"], "sent")
        self.client_stub.send_message.assert_awaited_once_with(
            self.group, f"!shasta_usdt {ADDRESS}", parse_mode=None, link_preview=False,
        )

    def test_wrong_user(self):
        self.client_stub.get_me.return_value.id += 1
        self.client_stub.get_me.return_value.username = None
        self.assertEqual(self.request(send=True)["reason"], "account")
        self.client_stub.send_message.assert_not_awaited()

    def test_username_required_before_group_lookup(self):
        user = self.client_stub.get_me.return_value
        for primary, aliases in (
            (None, None),
            ("  ", []),
            ("", [types.Username("inactive_name", active=False)]),
            (None, [types.Username("  ", active=True)]),
        ):
            with self.subTest(primary=primary, aliases=aliases):
                user.username, user.usernames = primary, aliases
                self.assertEqual(self.request(send=True), {"status": "blocked", "reason": "username_required"})
                self.client_stub.get_entity.assert_not_awaited()
                self.client_stub.send_message.assert_not_awaited()

    def test_active_secondary_username_is_accepted(self):
        user = self.client_stub.get_me.return_value
        user.username = None
        user.usernames = [types.Username("inactive_name"), types.Username("active_name", active=True)]
        self.assertEqual(self.request(send=True), {"status": "sent"})
        self.client_stub.send_message.assert_awaited_once()

    def test_current_personal_text_restrictions_block_before_sending(self):
        future = datetime.now(UTC) + timedelta(hours=1)
        for flag, until in (
            ("send_messages", None),
            ("send_plain", future),
            ("view_messages", datetime.fromtimestamp(0, UTC)),
            ("send_messages", future.timestamp()),
        ):
            with self.subTest(flag=flag, until=until):
                self.group.banned_rights = types.ChatBannedRights(until_date=until, **{flag: True})
                self.assertEqual(self.request(send=True), {"status": "blocked", "reason": "group_muted"})
                self.client_stub.send_message.assert_not_awaited()

    def test_ignore_expired_personal_mute_media_only_and_default_restrictions(self):
        self.group.default_banned_rights = types.ChatBannedRights(until_date=None, send_messages=True)
        expired = datetime.now(UTC) - timedelta(hours=1)
        for personal in (
            None,
            types.ChatBannedRights(until_date=expired, send_plain=True),
            types.ChatBannedRights(until_date=expired.timestamp(), view_messages=True),
            types.ChatBannedRights(until_date=None, send_media=True),
        ):
            with self.subTest(personal=personal):
                self.client_stub.reset_mock()
                self.group.banned_rights = personal
                self.assertEqual(self.request(send=True), {"status": "sent"})
                self.client_stub.send_message.assert_awaited_once()

    def test_unexpected_group(self):
        self.group.username = "other"
        self.assertEqual(self.request(send=True), {"status": "blocked", "reason": "group_mismatch"})
        self.client_stub.send_message.assert_not_awaited()

    def test_not_a_group_member(self):
        self.group.left = True
        self.assertEqual(self.request(send=True), {"status": "blocked", "reason": "not_member"})
        self.client_stub.send_message.assert_not_awaited()

    def test_denied_while_resolving_group(self):
        for error, _ in DENIALS:
            with self.subTest(error=error.__name__):
                self.client_stub.get_entity.side_effect = error(request="private-detail")
                self.assertEqual(self.request(send=True), {"status": "blocked", "reason": "access_denied"})
                self.client_stub.send_message.assert_not_awaited()

    def test_rate_limit_is_reported_without_retry(self):
        self.client_stub.send_message.side_effect = errors.SlowModeWaitError(request=None, capture=60)
        result = self.request(send=True)
        self.assertEqual(result["status"], "limited")
        self.assertEqual(result["seconds"], 60)
        self.client_stub.send_message.assert_awaited_once()

    def test_send_timeout_does_not_imply_rejection(self):
        self.client_stub.send_message.side_effect = TimeoutError("private-detail")
        self.assertEqual(self.request(send=True)["status"], "unknown")
        self.client_stub.send_message.assert_awaited_once()
        self.client_stub.disconnect.assert_awaited_once()

    def test_revoked_login_stops_before_sending(self):
        self.client_stub.is_user_authorized.return_value = False
        self.assertEqual(self.request(send=True)["status"], "blocked")
        self.client_stub.send_message.assert_not_awaited()

    def test_account_changed_during_group_lookup(self):
        async def change(*args):
            await TelegramLoginAccount.objects.filter(pk=self.account.pk).aupdate(
                status=TelegramLoginAccount.Status.SESSION_EXPIRED
            )
            return self.group

        self.client_stub.get_entity.side_effect = change
        self.assertEqual(self.request(send=True)["status"], "blocked")
        self.client_stub.send_message.assert_not_awaited()

    def test_explicit_forbidden_is_not_an_unknown_send(self):
        for error, reason in DENIALS:
            with self.subTest(error=error.__name__):
                self.client_stub.reset_mock()
                self.client_stub.send_message.side_effect = error(request="private-detail")
                self.assertEqual(self.request(send=True), {"status": "blocked", "reason": reason})
                self.client_stub.send_message.assert_awaited_once()
                self.client_stub.disconnect.assert_awaited_once()
                self.assertEqual(self.prepare.call_args.kwargs["request_retries"], 0)

    def test_unexpected_network_and_asset_never_reach_client(self):
        for options in ({"network": "mainnet"}, {"asset": "other"}):
            with self.subTest(**options), self.assertRaises(CommandError):
                self.request(send=True, **options)
        self.prepare.assert_not_called()
