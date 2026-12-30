import os
import signal
import threading
from argparse import SUPPRESS
from contextlib import nullcontext

from django.core.management.base import BaseCommand, CommandError

from botcore.bot.polling import BOT_REFRESH_INTERVAL, BotPolling, enabled_bots
from botcore.bot.transport import TelegramNetworkDisabled, check_telegram_runtime
from botcore.local_process_lock import local_database_process_lock
from botcore.models import TelegramBot
from botcore.network import network_enabled
from botcore.runtime_logging import RuntimeLogValue, format_runtime_event, runtime_error_fields, write_runtime_event

LOG_COMPONENT = "botcore.telegram"


class Command(BaseCommand):
    help = "轮询已启用且具备可用凭据的 Telegram 机器人。"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.polling = BotPolling(emit=self._event)

    def _event(self, level: str, event: str, message: str, **fields: RuntimeLogValue) -> None:
        if level == "DEBUG" and not self.polling.debug_logs:
            return
        output = self.stderr if level in {"WARNING", "ERROR"} else self.stdout
        write_runtime_event(output, LOG_COMPONENT, level, event, message, **fields)

    def _command_error(self, event: str, message: str, **fields: RuntimeLogValue) -> CommandError:
        return CommandError(format_runtime_event(LOG_COMPONENT, "ERROR", event, message, **fields))

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Fetch one update batch per bot and exit.")
        parser.add_argument("--local-launcher", action="store_true", help=SUPPRESS)
        parser.add_argument(
            "--bot-id",
            action="append",
            type=int,
            dest="bot_ids",
            help="Manage only this bot. Repeat to select multiple bots.",
        )

    def _load_bots(self, bot_ids: list[int] | None) -> list[tuple[TelegramBot, str]]:
        bots = enabled_bots(bot_ids)
        if bot_ids and len(bots) != len(set(bot_ids)):
            found = {bot.id for bot in bots}
            missing = sorted(set(bot_ids) - found)
            raise self._command_error(
                "bot.selection_unavailable", "找不到指定的已启用机器人。", bot_ids=",".join(map(str, missing)),
            )
        if not bots:
            raise self._command_error("bot.selection_empty", "当前没有已启用的 Telegram 机器人。")

        configured: list[tuple[TelegramBot, str]] = []
        for bot in bots:
            token = bot.resolve_token()
            if token:
                configured.append((bot, token))
            else:
                self._event("WARNING", "bot.credential_unavailable", "没有可用令牌，已跳过。", bot_id=bot.id)
        if not configured:
            raise self._command_error("bot.credentials_empty", "已启用的 Telegram 机器人均没有可用令牌。")
        return configured

    def handle(self, *args, **options):
        if not network_enabled("telegram"):
            raise self._command_error(
                "bot.network_disabled", "机器人轮询不可用。请在模块管理中核对机器人轮询与投递。",
            )

        local_launcher = options["local_launcher"]
        if local_launcher and (options["once"] or options["bot_ids"]):
            raise self._command_error(
                "bot.invalid_local_launcher_options", "本地启动器只支持常驻轮询，不能使用 --once 或 --bot-id。",
            )

        self.polling.debug_logs = options["verbosity"] >= 2
        try:
            timeout = max(1, int(os.getenv("TELEGRAM_POLL_TIMEOUT", "30")))
        except ValueError:
            raise self._command_error("bot.invalid_poll_timeout", "TELEGRAM_POLL_TIMEOUT 必须为整数。") from None

        if options["once"]:
            try:
                check_telegram_runtime()
            except TelegramNetworkDisabled as exc:
                raise self._command_error("bot.module_unavailable", str(exc)) from None
            bots = self._load_bots(options["bot_ids"])
            self._event("INFO", "bot.once_started", "开始单次轮询。", bots=len(bots))
            for bot, token in bots:
                try:
                    completed = self.polling.poll_once(bot, token, timeout)
                except TelegramNetworkDisabled:
                    completed = False
                except Exception as exc:
                    raise self._command_error(
                        "bot.once_failed", "Telegram 单次轮询失败。", bot_id=bot.id, **runtime_error_fields(exc),
                    ) from None
                if not completed:
                    raise self._command_error(
                        "bot.once_interrupted",
                        "单次轮询已中断。请在机器人管理核对启停和凭证，在模块管理检查机器人轮询与投递。"
                        "模块重新开启后需重新轮询。",
                        bot_id=bot.id,
                    )
            self._event("INFO", "bot.once_finished", "单次轮询已完成。", bots=len(bots))
            return

        self._event("INFO", "bot.supervisor_started", "Telegram 轮询管理进程已启动。")
        if self.polling.debug_logs:
            scope = ",".join(map(str, options["bot_ids"] or ())) or "all"
            self._event(
                "DEBUG", "bot.supervisor_configured", "Telegram 轮询管理配置。", bot_ids=scope,
                refresh_interval_s=BOT_REFRESH_INTERVAL, timeout_s=timeout,
            )
        stop_event = threading.Event()
        previous_handlers = {}
        if threading.current_thread() is threading.main_thread():
            signals = (signal.SIGTERM, signal.SIGINT) if local_launcher else (signal.SIGTERM,)
            for signum in signals:
                previous_handlers[signum] = signal.signal(signum, lambda *_: stop_event.set())
        try:
            def report_lock_wait():
                self._event("WARNING", "bot.supervisor_lock_waiting", "同一个数据库已有本地轮询进程，正在等待接管。")

            lock = (
                local_database_process_lock("polling", stop_event, report_lock_wait)
                if local_launcher else nullcontext(True)
            )
            with lock as acquired:
                if acquired:
                    self.polling.supervise(options["bot_ids"], timeout, stop_event, local_launcher=local_launcher)
        except KeyboardInterrupt:
            pass
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            self._event("INFO", "bot.supervisor_stopped", "Telegram 轮询管理进程已停止。")
