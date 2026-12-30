"""仅用假传输验证第三方通知的目标、受理条件、错误分类及脱敏。"""

import json
import os
import smtplib
import ssl
import traceback
from unittest.mock import Mock, patch

from django.db import DatabaseError
from django.test import TestCase

from botcore import network_options
from botcore.models import ModuleSwitch
from botcore.private_notices import providers
from botcore.private_notices.providers import DeliveryError, normalize_target, send_notice


TOKEN = "synthetic_token_for_offline_test"
ALIAS = "example_binding_code"
URL = "https://notify.example.org:8443/hook?key=sample"
EMAIL = "reader@example.org"
NOTICE = {"title": "私聊提醒", "body": "收到一条消息\n<示例>", "event_id": "notice-1"}


class PrivateNoticeProviderTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "ENABLE_PRIVATE_NOTICE_NETWORK": "1", "ENABLE_BARK_NETWORK": "1",
            "PRIVATE_NOTICE_WEBHOOKS": json.dumps({ALIAS: URL}),
            "PRIVATE_NOTICE_EMAILS": json.dumps({ALIAS: EMAIL}),
            "PRIVATE_NOTICE_SMTP_HOST": "smtp.example.org",
            "PRIVATE_NOTICE_SMTP_PORT": "465",
            "PRIVATE_NOTICE_SMTP_USER": "sender",
            "PRIVATE_NOTICE_SMTP_PASSWORD": TOKEN,
            "PRIVATE_NOTICE_SMTP_FROM": "sender@example.org",
        }))
        self.https = self.enterContext(patch.object(providers, "HTTPSConnection"))
        self.client = self.https.return_value
        self.response = self.client.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.ssl_smtp = self.enterContext(patch.object(smtplib, "SMTP_SSL"))
        self.smtp = self.ssl_smtp.return_value

    def assert_error(self, channel, target, code, *, retry=False):
        try:
            send_notice(channel=channel, target=target, **NOTICE)
        except DeliveryError as exc:
            self.assertEqual((exc.code, exc.retryable), (code, retry))
            for secret in (TOKEN, ALIAS, EMAIL, URL):
                self.assertNotIn(secret, traceback.format_exc())
        else:
            self.fail("投递失败应上报脱敏错误")

    def test_disabled_modules_reject_unavailable_routes(self):
        pause = ModuleSwitch.objects.create(pk="private_notices", enabled=False)
        with patch.object(providers, "bark") as bark:
            for channel in ("bark", "pushplus", "email", "webhook"):
                self.assert_error(channel, TOKEN, "disabled")
            pause.delete()
            ModuleSwitch.objects.create(pk="bark", enabled=False)
            self.assert_error("bark", TOKEN, "disabled")
            bark.send_bark.assert_not_called()
        self.https.assert_not_called()
        self.ssl_smtp.assert_not_called()

    def test_network_disabled_while_preparing_request_prevents_connection(self):
        switch = ModuleSwitch.objects.create(pk="private_notices", enabled=True, version=1)
        for channel, owner, method, target in (
            ("webhook", network_options, "notice_targets", normalize_target("webhook", ALIAS)),
            ("email", network_options, "smtp_settings", normalize_target("email", ALIAS)),
            ("pushplus", providers, "normalize_target", TOKEN),
        ):
            original = getattr(owner, method)

            def disable_after_read(*args):
                result = original(*args)
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False)
                return result

            with self.subTest(channel=channel), patch.object(owner, method, side_effect=disable_after_read) as read:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=True)
                self.assert_error(channel, target, "disabled")
                read.assert_called_once()
                self.https.assert_not_called()
                self.ssl_smtp.assert_not_called()

    def test_mail_rechecks_permission_after_connect_and_login(self):
        bound = normalize_target("email", ALIAS)

        def pause(*args, **kwargs):
            ModuleSwitch.objects.create(pk="private_notices", enabled=False, version=1)
            return self.smtp

        self.ssl_smtp.side_effect = pause
        self.assert_error("email", bound, "disabled")
        self.smtp.login.assert_not_called()
        self.smtp.send_message.assert_not_called()
        self.smtp.close.assert_called_once()

        ModuleSwitch.objects.filter(pk="private_notices").delete()
        self.ssl_smtp.side_effect = None
        self.smtp.reset_mock()
        self.smtp.login.side_effect = pause
        self.assert_error("email", bound, "disabled")
        self.smtp.login.assert_called_once()
        self.smtp.send_message.assert_not_called()
        self.smtp.close.assert_called_once()

    def test_mail_rechecks_bound_target_before_sending(self):
        for target_map in ({}, {ALIAS: "new@example.org"}):
            with self.subTest(target_map=target_map):
                os.environ["PRIVATE_NOTICE_EMAILS"] = json.dumps({ALIAS: EMAIL})
                self.smtp.reset_mock()
                bound = normalize_target("email", ALIAS)

                def replace_target(*args, **kwargs):
                    os.environ["PRIVATE_NOTICE_EMAILS"] = json.dumps(target_map)

                self.smtp.login.side_effect = replace_target
                self.assert_error("email", bound, "invalid_target")
                self.smtp.login.assert_called_once_with("sender", TOKEN)
                self.smtp.send_message.assert_not_called()
                self.smtp.close.assert_called_once()

    def test_mail_rechecks_smtp_configuration_before_sending(self):
        def rotate_password(*args, **kwargs):
            os.environ["PRIVATE_NOTICE_SMTP_PASSWORD"] = "rotated-password"
            return self.smtp

        for stage in ("connect", "login"):
            with self.subTest(stage=stage):
                os.environ["PRIVATE_NOTICE_SMTP_PASSWORD"] = TOKEN
                self.ssl_smtp.reset_mock()
                self.ssl_smtp.side_effect = None
                self.smtp.reset_mock()
                bound = normalize_target("email", ALIAS)
                if stage == "connect":
                    self.ssl_smtp.side_effect = rotate_password
                else:
                    self.smtp.login.side_effect = rotate_password

                self.assert_error("email", bound, "unavailable", retry=True)
                if stage == "connect":
                    self.smtp.login.assert_not_called()
                else:
                    self.smtp.login.assert_called_once_with("sender", TOKEN)
                self.smtp.send_message.assert_not_called()
                self.smtp.close.assert_called_once()

    def test_mail_rechecks_bound_target_after_final_configuration_read(self):
        bound = normalize_target("email", ALIAS)
        original = network_options.smtp_settings
        calls = 0

        def replace_target_after_final_read():
            nonlocal calls
            calls += 1
            config = original()
            if calls == 3:
                os.environ["PRIVATE_NOTICE_EMAILS"] = json.dumps({ALIAS: "new@example.org"})
            return config

        with patch.object(network_options, "smtp_settings", side_effect=replace_target_after_final_read):
            self.assert_error("email", bound, "invalid_target")
        self.assertEqual(calls, 3)
        self.smtp.login.assert_called_once_with("sender", TOKEN)
        self.smtp.send_message.assert_not_called()
        self.smtp.close.assert_called_once()

    def test_mail_does_not_login_when_permission_closes_during_post_connect_config_read(self):
        switch = ModuleSwitch.objects.create(pk="private_notices", enabled=True, version=1)
        bound = normalize_target("email", ALIAS)
        original = network_options.smtp_settings
        calls = 0

        def disable_after_post_connect_read():
            nonlocal calls
            calls += 1
            config = original()
            if calls == 2:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            return config

        with patch.object(network_options, "smtp_settings", side_effect=disable_after_post_connect_read):
            self.assert_error("email", bound, "disabled")
        self.assertEqual(calls, 2)
        self.smtp.login.assert_not_called()
        self.smtp.send_message.assert_not_called()
        self.smtp.close.assert_called_once()

    def test_mail_rechecks_permission_after_final_configuration_read(self):
        switch = ModuleSwitch.objects.create(pk="private_notices", enabled=True, version=1)
        bound = normalize_target("email", ALIAS)
        original = network_options.smtp_settings
        calls = 0

        def disable_after_final_read():
            nonlocal calls
            calls += 1
            config = original()
            if calls == 3:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            return config

        with patch.object(network_options, "smtp_settings", side_effect=disable_after_final_read):
            self.assert_error("email", bound, "disabled")
        self.assertEqual(calls, 3)
        self.smtp.login.assert_called_once_with("sender", TOKEN)
        self.smtp.send_message.assert_not_called()
        self.smtp.close.assert_called_once()

    def test_mail_rechecks_permission_after_final_target_read(self):
        switch = ModuleSwitch.objects.create(pk="private_notices", enabled=True, version=1)
        bound = normalize_target("email", ALIAS)
        original = providers._mapped_target
        calls = 0

        def disable_after_final_target_read(channel, alias):
            nonlocal calls
            calls += 1
            result = original(channel, alias)
            if calls == 3:
                ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            return result

        with patch.object(providers, "_mapped_target", side_effect=disable_after_final_target_read):
            self.assert_error("email", bound, "disabled")
        self.assertEqual(calls, 3)
        self.smtp.login.assert_called_once_with("sender", TOKEN)
        self.smtp.send_message.assert_not_called()
        self.smtp.close.assert_called_once()

    def test_rejects_arbitrary_destinations_and_ciphertext(self):
        for channel, value in (
            ("unknown", TOKEN), ("pushplus", "bad"), ("pushplus", URL), ("email", EMAIL),
            ("webhook", URL), ("webhook", "not_registered_here"),
            ("webhook", "fernet:" + TOKEN), ("pushplus", "fernet:" + TOKEN),
        ):
            with self.subTest(channel=channel, value=value):
                with self.assertRaises(ValueError) as error:
                    normalize_target(channel, value)
                self.assertNotIn(value, str(error.exception))
                self.assert_error(channel, value, "invalid_target")
        self.https.assert_not_called()
        self.ssl_smtp.assert_not_called()

    def test_rejects_invalid_target_map_and_destination_changes(self):
        for channel, variable, invalid in (
            ("email", "PRIVATE_NOTICE_EMAILS", ["user", f"{EMAIL}\nBcc: {EMAIL}", f"{EMAIL},{EMAIL}"]),
            ("webhook", "PRIVATE_NOTICE_WEBHOOKS", [
                "http://example.org", URL + "#private", "https://user@example.org", URL + "\n",
            ]),
        ):
            bound = normalize_target(channel, ALIAS)
            for config in ["{", "[]", *[json.dumps({ALIAS: target}) for target in invalid]]:
                os.environ[variable] = config
                with self.assertRaises(ValueError):
                    normalize_target(channel, ALIAS)
                self.assert_error(channel, bound, "invalid_target")
            new_target = URL + "new" if channel == "webhook" else "new@example.org"
            os.environ[variable] = json.dumps({ALIAS: new_target})
            self.assertNotEqual(normalize_target(channel, ALIAS), bound)
            self.assert_error(channel, bound, "invalid_target")
        self.https.assert_not_called()
        self.ssl_smtp.assert_not_called()

    def test_webhook_contains_only_notice_with_stable_event_id(self):
        bound = normalize_target("webhook", ALIAS)
        self.assertNotIn(URL, bound)
        self.response.status = 204
        send_notice(channel="webhook", target=bound, **NOTICE)
        self.https.assert_called_once_with("notify.example.org", 8443, timeout=5)
        request = self.client.request.call_args
        self.assertEqual(request.args, ("POST", "/hook?key=sample"))
        self.assertEqual(json.loads(request.kwargs["body"]), NOTICE)
        self.response.read.assert_not_called()
        self.client.close.assert_called_once()

    def test_webhook_rechecks_bound_target_after_connect(self):
        bound = normalize_target("webhook", ALIAS)

        for target_map in ({}, {ALIAS: "https://new.example.org/hook"}):
            with self.subTest(target_map=target_map):
                os.environ["PRIVATE_NOTICE_WEBHOOKS"] = json.dumps({ALIAS: URL})
                self.https.reset_mock()
                self.client.reset_mock()

                def replace_target_during_connect(*args, **kwargs):
                    os.environ["PRIVATE_NOTICE_WEBHOOKS"] = json.dumps(target_map)
                    return None

                self.client.connect.side_effect = replace_target_during_connect
                self.assert_error("webhook", bound, "invalid_target")
                self.https.assert_called_once_with("notify.example.org", 8443, timeout=5)
                self.client.connect.assert_called_once()
                self.client.request.assert_not_called()
                self.client.close.assert_called_once()
                self.client.connect.side_effect = None

    def test_webhook_rechecks_permission_after_connect(self):
        switch = ModuleSwitch.objects.create(pk="private_notices", enabled=True, version=1)
        bound = normalize_target("webhook", ALIAS)

        def disable_during_connect(*args, **kwargs):
            ModuleSwitch.objects.filter(pk=switch.pk).update(enabled=False, version=2)
            return None

        self.client.connect.side_effect = disable_during_connect
        self.assert_error("webhook", bound, "disabled")
        self.https.assert_called_once_with("notify.example.org", 8443, timeout=5)
        self.client.connect.assert_called_once()
        self.client.request.assert_not_called()
        self.client.close.assert_called_once()

    def test_pushplus_uses_personal_text_and_requires_acceptance_reference(self):
        self.response.read.return_value = b'{"code":200,"data":"message-id"}'
        send_notice(channel="pushplus", target=normalize_target("pushplus", TOKEN), **NOTICE)
        self.https.assert_called_once_with("www.pushplus.plus", 443, timeout=5)
        request = self.client.request.call_args
        self.assertEqual(request.args, ("POST", "/send"))
        self.assertEqual(json.loads(request.kwargs["body"]), {
            "token": TOKEN, "title": NOTICE["title"], "content": NOTICE["body"],
            "template": "txt", "channel": "wechat",
        })
        for raw in (b"[]", b"{", b'{"code":"200"}', b'{"code":200}', b"x" * 8193):
            self.response.read.return_value = raw
            self.assert_error("pushplus", TOKEN, "invalid_response", retry=True)
            self.response.read.assert_called_with(8193)
        for code in (500, 900, 903):
            self.response.read.return_value = json.dumps({"code": code, "msg": TOKEN}).encode()
            self.assert_error("pushplus", TOKEN, "unavailable" if code == 500 else "rejected", retry=code == 500)

    def test_pushplus_uses_private_notice_network_gate(self):
        self.response.read.return_value = b'{"code":200,"data":"message-id"}'
        with patch.object(providers, "network_enabled", return_value=True) as enabled:
            send_notice(channel="pushplus", target=normalize_target("pushplus", TOKEN), **NOTICE)
        enabled.assert_any_call("private_notice")

    def test_https_does_not_follow_redirects_or_leak_remote_errors(self):
        for status, code, retry in (
            (302, "rejected", False), (400, "rejected", False), (429, "rate_limited", True),
            (408, "unavailable", True), (500, "unavailable", True),
        ):
            self.client.reset_mock()
            self.response.status = status
            self.assert_error("pushplus", TOKEN, code, retry=retry)
            self.client.request.assert_called_once()
            self.response.read.assert_not_called()
            self.client.close.assert_called_once()
        self.client.request.side_effect = TimeoutError(TOKEN)
        self.assert_error("pushplus", TOKEN, "network_error", retry=True)

    def test_mail_uses_verified_tls_and_one_configured_recipient(self):
        bound = normalize_target("email", ALIAS)
        send_notice(channel="email", target=bound, **NOTICE)
        args = self.ssl_smtp.call_args
        self.assertEqual(args.args, ("smtp.example.org", 465))
        self.assertEqual(args.kwargs["timeout"], 5)
        self.assertEqual(args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(args.kwargs["context"].check_hostname)
        self.smtp.login.assert_called_once_with("sender", TOKEN)
        message = self.smtp.send_message.call_args.args[0]
        self.assertEqual(self.smtp.send_message.call_args.kwargs["to_addrs"], [EMAIL])
        self.assertEqual(message["Subject"], NOTICE["title"])
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertEqual(message.get_content().strip(), NOTICE["body"])
        self.smtp.close.assert_called_once()

    def test_mail_configuration_and_temporary_errors_are_distinct(self):
        bound = normalize_target("email", ALIAS)
        os.environ["PRIVATE_NOTICE_SMTP_PORT"] = "0"
        self.assert_error("email", bound, "not_configured")
        self.ssl_smtp.assert_not_called()
        os.environ.pop("PRIVATE_NOTICE_SMTP_PORT")
        self.smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused({EMAIL: (450, TOKEN.encode())})
        self.assert_error("email", bound, "unavailable", retry=True)
        self.smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, TOKEN.encode())
        self.assert_error("email", bound, "rejected")
        self.smtp.login.side_effect = TimeoutError(TOKEN)
        self.assert_error("email", bound, "network_error", retry=True)

    def test_database_failure_cannot_restore_an_environment_destination(self):
        webhook = normalize_target("webhook", ALIAS)
        email = normalize_target("email", ALIAS)
        with patch("botcore.network_options.notice_targets", side_effect=DatabaseError("synthetic")):
            self.assert_error("webhook", webhook, "unavailable", retry=True)
        with patch("botcore.network_options.smtp_settings", side_effect=DatabaseError("synthetic")):
            self.assert_error("email", email, "unavailable", retry=True)
        self.https.assert_not_called()
        self.ssl_smtp.assert_not_called()

    def test_bark_delegates_to_available_adapter_only(self):
        with patch.object(providers, "bark", None):
            with self.assertRaises(ValueError):
                normalize_target("bark", TOKEN)
            self.assert_error("bark", TOKEN, "not_configured")
            self.assertEqual(normalize_target("pushplus", TOKEN), TOKEN)
        adapter = Mock(BarkError=DeliveryError)
        adapter.parse_device_key.return_value = TOKEN
        with patch.object(providers, "bark", adapter):
            key = normalize_target("bark", f"https://api.day.app/{TOKEN}")
            send_notice(channel="bark", target=key, **NOTICE)
            adapter.send_bark.assert_called_once_with(
                device_key=TOKEN, title=NOTICE["title"], body=NOTICE["body"], group="Telegram 私聊",
            )
            adapter.send_bark.side_effect = DeliveryError("network_error", retryable=True)
            self.assert_error("bark", key, "network_error", retry=True)
        self.assertEqual(DeliveryError(TOKEN, retryable=False).code, "unknown_error")
