from unittest.mock import patch

from django.test import TestCase

from botcore.bot.updates import _parse_message, handle_update
from botcore.middleware import (
    DEFAULT_REPLY_MIDDLEWARES,
    MessageContext,
    build_reply_pipeline,
)
from botcore.middleware.commands import CommandRegistry, command_registry
from botcore.middleware.welcome import build_reply_markup, render_welcome
from botcore.models import TelegramBot, TelegramBotButton


def _message_update(text, chat_type="private", chat_id=42, sender_id=7, **extra):
    update = {
        "update_id": 900 + abs(hash(text)) % 50,
        "message": {
            "from": {"id": sender_id, "first_name": "Ada", "username": "ada"},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
            **extra,
        },
    }
    return update, _parse_message(update)


class ReplyPipelineCompositionTests(TestCase):
    def test_middlewares_run_in_registration_order_and_share_context(self):
        calls = []

        def outer(ctx, next_handler):
            calls.append("outer:enter")
            next_handler(ctx)
            calls.append("outer:exit")
            ctx.replies.append({"chat_id": 1, "text": "outer", "reply_markup": None})

        def inner(ctx, next_handler):
            calls.append("inner:enter")
            next_handler(ctx)
            calls.append("inner:exit")

        _, message = _message_update("hello")
        ctx = MessageContext(message=message, bot=TelegramBot())
        build_reply_pipeline([outer, inner])(ctx)

        self.assertEqual(calls, ["outer:enter", "inner:enter", "inner:exit", "outer:exit"])
        self.assertEqual([r["text"] for r in ctx.replies], ["outer"])

    def test_middleware_can_short_circuit_the_chain(self):
        def blocking(ctx, next_handler):
            ctx.replies.append({"chat_id": 1, "text": "blocked", "reply_markup": None})
            # Deliberately not calling next_handler.

        _, message = _message_update("hello")
        ctx = MessageContext(message=message, bot=TelegramBot())
        build_reply_pipeline([blocking])(ctx)
        self.assertEqual([r["text"] for r in ctx.replies], ["blocked"])


class CommandRegistryTests(TestCase):
    def test_dispatch_routes_registered_commands(self):
        _, message = _message_update("/id")
        ctx = MessageContext(message=message, bot=TelegramBot())
        build_reply_pipeline(DEFAULT_REPLY_MIDDLEWARES)(ctx)
        self.assertEqual(len(ctx.replies), 1)
        self.assertIn("用户 ID", ctx.replies[0]["text"])
        self.assertEqual(ctx.replies[0]["chat_id"], 42)

    def test_chatid_command_replies_with_chat_id(self):
        _, message = _message_update("/chatid", chat_type="group", chat_id=-100)
        ctx = MessageContext(message=message, bot=TelegramBot())
        build_reply_pipeline(DEFAULT_REPLY_MIDDLEWARES)(ctx)
        self.assertEqual(ctx.replies[0]["text"], "群组 ID: -100")

    def test_start_prepends_sender_to_welcome_users(self):
        _, message = _message_update("/start")
        ctx = MessageContext(message=message, bot=TelegramBot())
        # Only exercise the command-dispatch layer; welcome middleware needs a real bot.
        from botcore.middleware.commands import dispatch_middleware
        build_reply_pipeline([dispatch_middleware])(ctx)
        self.assertEqual(ctx.welcome_users[0]["id"], 7)

    def test_registry_rejects_duplicate_commands(self):
        registry = CommandRegistry()

        @registry.register("/dup")
        def _first(ctx):
            pass

        with self.assertRaises(ValueError):
            @registry.register("/dup")
            def _second(ctx):
                pass

    def test_new_command_registered_at_runtime_is_dispatched(self):
        def ping(ctx):
            ctx.replies.append({
                "chat_id": ctx.message.chat_id, "text": "pong", "reply_markup": None,
            })

        with patch.object(command_registry, "_handlers", command_registry._handlers.copy()):
            command_registry.register("/ping")(ping)
            _, message = _message_update("/ping")
            self.assertEqual(message.command, "/ping")
            ctx = MessageContext(message=message, bot=TelegramBot(name="Test bot"))
            build_reply_pipeline(DEFAULT_REPLY_MIDDLEWARES)(ctx)

        self.assertEqual(ctx.replies[0]["text"], "pong")

    def test_get_returns_none_for_unknown_or_null_command(self):
        self.assertIsNone(command_registry.get(None))
        self.assertIsNone(command_registry.get("/nope"))

    def test_supported_commands_cover_builtins(self):
        self.assertEqual(command_registry.names(), {
            "/notify", "/notifications", "/cdk", "/reminders",
            "/start", "/id", "/chatid", "/monitor", "/shop_recharge", "/uprice", "/bark", "/888",
        })


class WelcomeMiddlewareTests(TestCase):
    def _bot(self, *, with_button=False):
        bot = TelegramBot.objects.create(
            name="Test bot", welcome_enabled=True, welcome_message="Hello {first_name}!",
        )
        if with_button:
            TelegramBotButton.objects.create(bot=bot, row=0, position=0, text="Docs", url="https://example.com")
        return bot

    def test_welcome_appended_for_each_welcome_user(self):
        bot = self._bot()
        update, message = _message_update("/start")
        ctx = MessageContext(message=message, bot=bot)
        build_reply_pipeline(DEFAULT_REPLY_MIDDLEWARES)(ctx)
        self.assertEqual(len(ctx.replies), 1)
        self.assertEqual(ctx.replies[0]["text"], "Hello Ada!")
        self.assertEqual(ctx.replies[0]["chat_id"], 42)

    def test_welcome_includes_inline_keyboard_when_buttons_exist(self):
        bot = self._bot(with_button=True)
        _, message = _message_update("/start")
        ctx = MessageContext(message=message, bot=bot)
        build_reply_pipeline(DEFAULT_REPLY_MIDDLEWARES)(ctx)
        self.assertEqual(
            ctx.replies[0]["reply_markup"],
            {"inline_keyboard": [[{"text": "Docs", "url": "https://example.com"}]]},
        )

    def test_no_welcome_without_welcome_users(self):
        bot = self._bot()
        _, message = _message_update("plain text")
        ctx = MessageContext(message=message, bot=bot)
        build_reply_pipeline(DEFAULT_REPLY_MIDDLEWARES)(ctx)
        self.assertEqual(ctx.replies, [])

    def test_render_welcome_falls_back_on_bad_template(self):
        for placeholder in (
            "{unknown}", "{last_name[0]}", "{first_name[0]}", "{user_id.real}",
            "{user_id:04d}", "{first_name:}", "{first_name!r}", "{first_name", "}", "{}",
        ):
            with self.subTest(placeholder=placeholder):
                template = f"欢迎 {{first_name}} {placeholder}"
                self.assertEqual(render_welcome(template, {"first_name": "小明", "id": 7}, {}), template)

    def test_render_welcome_substitutes_only_once_and_supports_literal_braces(self):
        self.assertEqual(
            render_welcome(
                "{{first_name}} {{{first_name}}} {last_name} {username} {user_id} {group_title} {group_id}",
                {"id": 7, "first_name": "{last_name}", "last_name": "李", "username": "example"},
                {"id": -9, "title": "测试群"},
            ),
            "{first_name} {{last_name}} 李 example 7 测试群 -9",
        )

    def test_build_reply_markup_returns_none_without_buttons(self):
        bot = self._bot()
        self.assertIsNone(build_reply_markup(bot))


class EndToEndDispatchTests(TestCase):
    """The middleware pipeline produces the same behavior as the old if/elif chain."""

    def _bot(self):
        return TelegramBot.objects.create(
            name="E2E bot", welcome_enabled=True, welcome_message="Welcome, {first_name}!",
        )

    def test_id_command_end_to_end(self):
        bot = self._bot()
        update = {"update_id": 500, "message": {
            "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "/id",
        }}

        class FakeTransport:
            def __init__(self):
                self.messages = []

            def send_message(self, chat_id, text, reply_markup=None):
                self.messages.append((chat_id, text, reply_markup))

        transport = FakeTransport()
        result = handle_update(update, transport, bot=bot)
        self.assertEqual(result.command, "/id")
        self.assertEqual(result.replies_sent, 1)
        self.assertIn("用户 ID", transport.messages[0][1])

    def test_start_renders_welcome_end_to_end(self):
        bot = self._bot()
        update = {"update_id": 501, "message": {
            "from": {"id": 42, "first_name": "Ada"}, "chat": {"id": 42, "type": "private"}, "text": "/start",
        }}

        class FakeTransport:
            def __init__(self):
                self.messages = []

            def send_message(self, chat_id, text, reply_markup=None):
                self.messages.append((chat_id, text, reply_markup))

        transport = FakeTransport()
        result = handle_update(update, transport, bot=bot)
        self.assertEqual(result.replies_sent, 1)
        self.assertEqual(transport.messages[0][1], "Welcome, Ada!")

    def test_send_failure_keeps_pending_reply_for_replay(self):
        bot = self._bot()
        update = {"update_id": 502, "message": {
            "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "/start",
        }}

        class FailingTransport:
            def send_message(self, chat_id, text, reply_markup=None):
                raise TimeoutError("send timed out")

        with self.assertRaises(TimeoutError):
            handle_update(update, FailingTransport(), bot=bot)
        from botcore.models import TelegramUser, TelegramUpdateReceipt

        receipt = TelegramUpdateReceipt.objects.get(bot=bot, update_id=502)
        self.assertEqual(receipt.pending_replies, [
            {"chat_id": 42, "text": "Welcome, 42!", "reply_markup": None},
        ])
        self.assertEqual(TelegramUser.objects.get(telegram_id=42).message_count, 1)
