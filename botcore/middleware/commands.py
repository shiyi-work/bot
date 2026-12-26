"""Built-in Telegram command handlers and the command registry.

The ``command_registry`` is the global registry that ``dispatch_middleware``
uses to route incoming commands.  Register additional handlers with
:meth:`CommandRegistry.register`::

    from botcore.middleware.commands import command_registry

    @command_registry.register("/ping")
    def ping_command(context):
        context.replies.append({
            "chat_id": context.message.chat_id,
            "text": "pong",
            "reply_markup": None,
        })

The message parser and runtime log filter consult the same registry.
"""

from __future__ import annotations

from collections.abc import Callable

from botcore.middleware.base import Handler, MessageContext
from botcore.modules import module_enabled


class CommandRegistry:
    """Maps command strings (``"/foo"``) to handler callables.

    Each handler receives the current :class:`MessageContext` and may append
    entries to ``context.replies`` or mutate ``context.welcome_users``.
    Handlers are plain functions — they do *not* receive a ``next_handler``
    argument; use a full :class:`ReplyMiddleware` if you need that control.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, command: str) -> Callable[[Handler], Handler]:
        """Decorator that registers *handler* for *command*.

        Raises:
            ValueError: If *command* is already registered.
        """
        def decorator(handler: Handler) -> Handler:
            if command in self._handlers:
                raise ValueError(f"Command {command!r} is already registered")
            self._handlers[command] = handler
            return handler
        return decorator

    def get(self, command: str | None) -> Handler | None:
        """Return the handler for *command*, or ``None`` if not registered."""
        if command is None:
            return None
        return self._handlers.get(command)

    def names(self) -> frozenset[str]:
        """Return the set of currently registered command names."""
        return frozenset(self._handlers)


command_registry = CommandRegistry()
_COMMAND_MODULES = {
    "/id": "id_query", "/chatid": "id_query", "/monitor": "tron",
    "/notify": "private_notices", "/notifications": "notifications", "/bark": "bark",
    "/888": "price_888", "/uprice": "usdt_price", "/shop_recharge": "recharge", "/cdk": "commerce",
    "/reminders": "subscriptions",
}


def is_known_command(command: str | None) -> bool:
    """取消操作由私聊中间件按当前草稿分派，与注册命令共用识别和日志规则。"""
    return command == "/cancel" or command_registry.get(command) is not None


@command_registry.register("/id")
def _id_command(context: MessageContext) -> None:
    """Reply with the sender's Telegram user ID."""
    context.replies.append({
        "chat_id": context.message.chat_id,
        "text": f"用户 ID: {int(context.message.sender['id'])}",
        "reply_markup": None,
    })


@command_registry.register("/chatid")
def _chatid_command(context: MessageContext) -> None:
    """Reply with the current chat ID."""
    context.replies.append({
        "chat_id": context.message.chat_id,
        "text": f"群组 ID: {context.message.chat['id']}",
        "reply_markup": None,
    })


@command_registry.register("/start")
def _start_command(context: MessageContext) -> None:
    """Prepend the sender to the welcome recipients on /start."""
    context.welcome_users = [context.message.sender, *context.welcome_users]


@command_registry.register("/notify")
def _notify_command(context: MessageContext) -> None:
    """由用户本人管理第三方私信提醒。"""
    from botcore.private_notices.menu import command_reply

    context.replies.append(command_reply(context))


@command_registry.register("/notifications")
def _notification_settings(context: MessageContext) -> None:
    """逐项设置当前机器人发给本人的提醒。"""
    from botcore.private_notices.switches import switches_reply

    message = context.message
    if message.private_user_id is None:
        context.replies.append({"chat_id": message.chat_id, "text": "请在机器人私聊中管理通知。", "reply_markup": None})
        return
    context.replies.append(switches_reply(context.bot, context.telegram_bot_id, message.private_user_id))


@command_registry.register("/monitor")
def _monitor_command(context: MessageContext) -> None:
    """查询用户输入的地址在当前私聊中可见的快照。"""
    from botcore.bot.button_modules import monitor_address_reply

    message = context.message
    text = monitor_address_reply(
        message.message["text"], context.bot, message.chat.get("type", ""),
        telegram_bot_id=context.telegram_bot_id, telegram_user_id=message.private_user_id,
    )
    context.replies.append({"chat_id": message.chat_id, "text": text, "reply_markup": None})


@command_registry.register("/bark")
def _bark_command(context: MessageContext) -> None:
    """只允许当前私聊管理自己的 Bark 设备。"""
    from botcore.bot.bark_menu import bark_command_reply

    context.replies.append(bark_command_reply(context.message, context.bot, context.telegram_bot_id))


@command_registry.register("/888")
def _price_888_command(context: MessageContext) -> None:
    """进入个人号码行情与到价提醒菜单。"""
    from botcore.bot.price_888_menu import price_888_reply

    message = context.message
    if message.private_user_id is None:
        context.replies.append({"chat_id": message.chat_id, "text": "请在机器人私聊中使用此功能。", "reply_markup": None})
    elif context.bot.enabled:
        context.replies.append(price_888_reply(context.bot, context.telegram_bot_id, message.private_user_id, "home"))


@command_registry.register("/uprice")
def _price_command(context: MessageContext) -> None:
    """接收人民币金额，由报价模块处理买卖方向和换算。"""
    from botcore.bot.usdt_price import price_command

    parts = context.message.text.split(maxsplit=1)
    context.replies.append(price_command(context.message.chat_id, parts[1] if len(parts) > 1 else ""))


@command_registry.register("/shop_recharge")
def _shop_recharge_command(context: MessageContext) -> None:
    """在私聊选择充值币种，或只读查询本人已有的交易。"""
    from botcore.bot.recharge_input import recharge_command_reply

    context.replies.append(recharge_command_reply(context.message, context.bot, context.telegram_bot_id))


@command_registry.register("/cdk")
def _cdk_command(context: MessageContext) -> None:
    """在当前机器人的私聊中校验并兑换一次性 CDK。"""
    from botcore.bot.cdk_input import cdk_command_reply

    context.replies.append(cdk_command_reply(context.message, context.bot, context.telegram_bot_id))


@command_registry.register("/reminders")
def _reminders_command(context: MessageContext) -> None:
    """已购提醒也可在商品下架后从私聊进入。"""
    from botcore.bot.reminder_menu import reminder_command_reply

    context.replies.append(reminder_command_reply(context))


def dispatch_middleware(context: MessageContext, next_handler: Handler) -> None:
    """Route the incoming command to its registered handler, then continue."""
    handler = command_registry.get(context.message.command)
    module = _COMMAND_MODULES.get(context.message.command)
    if module and not module_enabled(module):
        if context.message.command == "/reminders":
            from botcore.bot.reminder_keys import reminder_reply

            context.replies.append(reminder_reply(context.message.chat_id, "订阅服务已停用。"))
        else:
            context.replies.append({
                "chat_id": context.message.chat_id, "text": "此功能已停用。", "reply_markup": None,
            })
    elif handler is not None:
        handler(context)
    next_handler(context)
