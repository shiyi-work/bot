import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError

from django.db import DatabaseError, close_old_connections, connections
from django.db.models import QuerySet

from botcore.bot.identity import save_bot_identity
from botcore.bot.polling_status import report_polling
from botcore.bot.transport import (
    TelegramBotAPITransport,
    TelegramBotIdentity,
    TelegramCredentialsRejected,
    TelegramNetworkDisabled,
    TelegramTransport,
    telegram_bot_id_from_token,
)
from botcore.bot.updates import handle_update
from botcore.middleware.update import build_update_pipeline
from botcore.models import TelegramBot
from botcore.modules import module_snapshot
from botcore.network import network_enabled_strict
from botcore.network_health import generation, pulse
from botcore.runtime_logging import RuntimeEventSink, RuntimeWarningLimiter, elapsed_ms, runtime_error_fields

BOT_REFRESH_INTERVAL = 2
BOT_RETRY_INTERVAL = 5
BOT_IDENTITY_REFRESH_INTERVAL = 300
BOT_IDENTITY_RETRY_INTERVAL = 60
# 长轮询的 HTTP 超时为 60 秒。线程仍存活但超过此窗口没有进展时也要报告异常。
POLL_PROGRESS_TIMEOUT = 65


@dataclass(repr=False)
class BotPoller:
    """Track one bot worker and its shutdown state."""

    bot: TelegramBot
    token: str
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread = field(init=False)
    username: str = field(init=False, default="")
    started_at: float = field(init=False, default_factory=time.monotonic)
    last_poll: float | None = field(init=False, default=None)
    failed: bool = field(init=False, default=False)
    # 请求可能跨越保存配置的时刻。一次替换整条结果，避免把旧请求归给新配置。
    result: tuple[TelegramBot, str, str] | None = field(init=False, default=None)

    def observation(self, cutoff: float) -> tuple[TelegramBot, str, str]:
        if not self.thread.is_alive():
            return self.bot, "stopped", "worker_stopped"
        if self.stop_event.is_set():
            return self.bot, "waiting", "stopping"
        result = self.result
        if result and result[1] == "error":
            return result
        if (self.last_poll if self.last_poll is not None else self.started_at) < cutoff:
            return self.bot, "error", "poll_failed"
        return result or (self.bot, "waiting", "starting")


def _polling_enabled() -> bool:
    return network_enabled_strict("telegram")


def _enabled_binding(bot: TelegramBot) -> QuerySet[TelegramBot]:
    """核对在途请求所属的配置，避免在监督循环再次采样前用撤销的身份处理或发送消息。"""
    return TelegramBot.objects.filter(
        pk=bot.pk, enabled=True, polling_generation=bot.polling_generation,
        token_ciphertext=bot.token_ciphertext, token_env_var=bot.token_env_var,
    )


def enabled_bots(bot_ids: list[int] | None) -> list[TelegramBot]:
    """关闭轮询时保留每台机器人的启用配置，由监督循环等待恢复。"""
    if not _polling_enabled():
        return []
    queryset = TelegramBot.objects.filter(enabled=True)
    if bot_ids:
        queryset = queryset.filter(id__in=bot_ids)
    return list(queryset.order_by("id"))


class BotPolling:
    """Process single batches and supervise long-running Telegram pollers."""

    def __init__(self, *, emit: RuntimeEventSink) -> None:
        self.debug_logs = False
        self.warnings = RuntimeWarningLimiter()
        self._unconfigured = False
        self._generation: str | None = None
        self._inactive: dict[int, tuple[TelegramBot, str, str]] = {}
        self._event = emit
        self._handle_update = build_update_pipeline(handle_update, emit=emit)

    def poll_once(self, bot: TelegramBot, token: str, timeout: int) -> bool:
        """只有正常完成一批或成功空轮询才计作完成。中途停用不确认未处理的更新。"""
        if not _polling_enabled():
            return False
        # 单次命令没有监督循环。快速关闭再开启也必须令已开始的批次失效。
        revision = generation("run_bot")

        def permitted() -> bool:
            return _enabled_binding(bot).exists() and generation("run_bot") == revision

        transport = TelegramBotAPITransport(token)
        transport.polling_permitted = permitted
        updates = self._get_updates(transport, bot.id, offset=None, timeout=timeout)
        if not permitted() or not _polling_enabled():
            return False
        started = time.monotonic()
        replies = 0
        for index, update in enumerate(updates):
            if index and generation("run_bot") != revision:
                return False
            sent = self._process_update(update, transport, bot)
            if sent is None:
                return False
            replies += sent
        self._log_batch_result(bot.id, len(updates), replies, started)
        return True

    @module_snapshot()
    def _process_update(
        self, update: dict[str, Any], transport: TelegramTransport, bot: TelegramBot, *, username: str | None = None,
    ) -> int | None:
        # 长轮询在暂停后才返回时，未处理的更新不能计作零回复并推进 offset。
        if not _polling_enabled():
            return None
        # 逐条读取最新单机开关，命令目标优先使用本线程已确认的公开身份。
        current = _enabled_binding(bot).order_by("pk").first()
        if current is None:
            return None
        if username is not None:
            current.username = username
        return self._handle_update(update, transport, bot=current).replies_sent

    def _get_updates(
        self, transport: TelegramBotAPITransport, bot_id: int, offset: int | None, timeout: int,
    ) -> list[dict[str, Any]]:
        if not self.debug_logs:
            return transport.get_updates(offset=offset, timeout=timeout)
        self._event("DEBUG", "bot.poll_started", "开始请求 Telegram 更新。", bot_id=bot_id, timeout_s=timeout)
        started = time.monotonic()
        updates = transport.get_updates(offset=offset, timeout=timeout)
        self._event(
            "DEBUG", "bot.poll_finished", "更新请求完成。" if updates else "空轮询完成。",
            bot_id=bot_id, updates=len(updates), duration_ms=elapsed_ms(started),
        )
        return updates

    def _log_batch_result(self, bot_id: int, count: int, replies: int, started: float) -> None:
        if self.debug_logs and count:
            self._event(
                "DEBUG", "bot.batch_processed", "已处理本批更新。", bot_id=bot_id, updates=count,
                replies_sent=replies, duration_ms=elapsed_ms(started),
            )

    def _sync_identity(
        self, poller: BotPoller, transport: TelegramBotAPITransport,
        startup_profile: tuple[TelegramBot, TelegramBotIdentity] | None = None,
    ) -> int:
        started = time.monotonic()
        try:
            if startup_profile is None:
                close_old_connections()
                bot = _enabled_binding(poller.bot).order_by("pk").first()
                if bot is None or bot.resolve_token() != poller.token or poller.stop_event.is_set():
                    return BOT_IDENTITY_RETRY_INTERVAL
                identity = transport.get_me()
            else:
                bot, identity = startup_profile
            # 同步入库可能晚于首批消息，或因配置正在变更而需要重试。
            poller.username = identity.username or ""
            if poller.stop_event.is_set() or not save_bot_identity(bot, poller.token, identity):
                return BOT_IDENTITY_RETRY_INTERVAL
        except Exception as exc:
            fields = runtime_error_fields(exc)
            if self.warnings.permits("identity_sync", poller.bot.id, *fields.values()):
                self._event(
                    "WARNING", "bot.identity_sync_failed", "同步 Telegram 机器人资料失败，将重试。",
                    bot_id=poller.bot.id, retry_in_s=BOT_IDENTITY_RETRY_INTERVAL,
                    duration_ms=elapsed_ms(started), **fields,
                )
            return BOT_IDENTITY_RETRY_INTERVAL
        return BOT_IDENTITY_REFRESH_INTERVAL

    def _poll_forever(self, poller: BotPoller, timeout: int) -> None:
        stop_event = poller.stop_event
        offset = None
        identity = None
        revision = self._generation
        next_identity_sync = 0.0
        ready = False
        try:
            transport = TelegramBotAPITransport(poller.token)
            # 轮询器持有的初始身份只在重建线程时替换。普通配置热更新不应阻断回复。
            original = poller.bot

            def permitted() -> bool:
                return (
                    not stop_event.is_set() and _enabled_binding(original).exists()
                    and generation("run_bot") == revision
                )

            transport.polling_permitted = permitted
            while not stop_event.is_set():
                requested_bot = poller.bot
                phase = "identity" if identity is None else "poll"
                started = time.monotonic()
                try:
                    close_old_connections()
                    if not _polling_enabled():
                        return
                    if revision is None:
                        revision = generation("run_bot")
                    if identity is None:
                        identity = transport.get_me()
                        if not permitted():
                            return
                        sync_interval = self._sync_identity(poller, transport, (requested_bot, identity))
                        next_identity_sync = time.monotonic() + sync_interval
                    elif time.monotonic() >= next_identity_sync:
                        sync_interval = self._sync_identity(poller, transport)
                        next_identity_sync = time.monotonic() + sync_interval
                    if stop_event.is_set() or not _polling_enabled():
                        return
                    # 首次请求不等待，先确认轮询可用，再进入常规长轮询。
                    phase = "poll"
                    started = time.monotonic()
                    updates = self._get_updates(transport, requested_bot.id, offset, timeout if ready else 0)
                    # 成功请求已确认上批的 offset，即使本批为空也可清除。逐条处理成功后再为下次请求推进。
                    offset = None
                    # 长轮询可跨过一次完整关开，迟到的更新不能再处理或带着新 offset 发出下一次请求。
                    if not permitted() or not _polling_enabled():
                        return
                    if not ready:
                        self._event(
                            "INFO", "bot.started", "机器人启动成功，已进入轮询。", bot_id=poller.bot.id,
                            telegram_bot_id=identity.telegram_id,
                            username=f"@{identity.username}" if identity.username else None,
                            name=identity.name,
                        )
                        ready = True
                    phase = "process_update"
                    started = time.monotonic()
                    if updates:
                        close_old_connections()
                    replies = 0
                    for index, update in enumerate(updates):
                        if stop_event.is_set() or (index and generation("run_bot") != revision):
                            return
                        sent = self._process_update(update, transport, original, username=poller.username)
                        if sent is None:
                            return
                        replies += sent
                        offset = int(update["update_id"]) + 1
                        poller.last_poll = time.monotonic()
                    if not updates:
                        poller.last_poll = time.monotonic()
                    poller.result = (requested_bot, "running", "")
                    poller.failed = False
                    self._log_batch_result(poller.bot.id, len(updates), replies, started)
                except TelegramNetworkDisabled:
                    # 发送回复前关网时不推进 offset，下一次启动依托已提交的回执继续。
                    return
                except Exception as exc:
                    if isinstance(exc, TelegramCredentialsRejected) or (isinstance(exc, HTTPError) and exc.code == 401):
                        reason = "credential_rejected"
                    else:
                        reason = {
                            "identity": "identity_failed", "poll": "poll_failed", "process_update": "update_failed",
                        }[phase]
                    poller.result = (requested_bot, "error", reason)
                    poller.failed = True
                    fields = runtime_error_fields(exc)
                    if self.warnings.permits("poll", poller.bot.id, phase, *fields.values()):
                        self._event(
                            "WARNING", "bot.retry_scheduled", "机器人操作失败，将重试。", bot_id=poller.bot.id,
                            phase=phase, retry_in_s=BOT_RETRY_INTERVAL, duration_ms=elapsed_ms(started), **fields,
                        )
                    stop_event.wait(BOT_RETRY_INTERVAL)
        finally:
            connections.close_all()
            self._event("INFO", "bot.stopped", "机器人轮询已停止。", bot_id=poller.bot.id)

    def _reconcile_pollers(
        self, pollers: dict[int, BotPoller], bot_ids: list[int] | None, timeout: int,
    ) -> bool | None:
        close_old_connections()
        # 线程退出后不再有主动采样。保留未成功写入的停止结果，直到重采成功或新线程接管。
        self._inactive = {pk: data for pk, data in self._inactive.items() if data[1] == "stopped"}
        try:
            revision = generation("run_bot")
            desired: dict[int, tuple[TelegramBot, str, int]] = {}
            claimed_ids: set[int] = set()
            self._unconfigured = False
            # 部署环境变量可以绕过后台校验。身份冲突时优先保留原机器人，再按配置编号选择。
            for bot in sorted(enabled_bots(bot_ids), key=lambda item: item.cloned_from_id is not None):
                token = bot.resolve_token()
                if not token:
                    self._unconfigured = True
                    self._inactive[bot.id] = (bot, "waiting", "credential_unavailable")
                    if self.warnings.permits("credential_unavailable", bot.id):
                        self._event("WARNING", "bot.credential_unavailable", "没有可用令牌，已跳过。", bot_id=bot.id)
                    continue
                telegram_id = telegram_bot_id_from_token(token)
                if telegram_id in claimed_ids or (bot.cloned_from_id and not telegram_id):
                    self._unconfigured = True
                    self._inactive[bot.id] = (bot, "waiting", "identity_conflict")
                    if self.warnings.permits("identity_conflict", bot.id):
                        self._event(
                            "WARNING", "bot.identity_conflict", "机器人身份无效或重复，已跳过轮询，请检查令牌。",
                            bot_id=bot.id,
                        )
                    continue
                if telegram_id:
                    claimed_ids.add(telegram_id)
                desired[bot.id] = (bot, token, telegram_id)
        except DatabaseError as exc:
            # 无法确认模块和机器人配置时，撤下旧线程，恢复后按最新配置重建。
            for poller in pollers.values():
                poller.stop_event.set()
            if self.warnings.permits("refresh", type(exc).__name__):
                self._event(
                    "WARNING", "bot.config_refresh_failed", "刷新 Telegram 机器人配置失败，将重试。",
                    retry_in_s=BOT_REFRESH_INTERVAL, **runtime_error_fields(exc),
                )
            return None

        # 短时间内关网再开启时，即使监督器没有采样到中间的关闭状态，也要重新核验轮询。
        if self._generation is not None and self._generation != revision:
            for poller in pollers.values():
                poller.stop_event.set()
        self._generation = revision
        for bot_id, poller in list(pollers.items()):
            if not poller.thread.is_alive():
                self._inactive.setdefault(bot_id, (poller.bot, "stopped", "worker_stopped"))
                del pollers[bot_id]
                continue
            # 正在停止的线程须等当前请求结束后才会从注册表中移除。
            bot, token, _ = desired.get(bot_id, (None, "", 0))
            if bot is None or poller.token != token or poller.bot.polling_generation != bot.polling_generation:
                if poller.stop_event.is_set():
                    continue
                if bot is None:
                    self._event(
                        "INFO", "bot.stop_requested", "机器人已停用、已删除或没有可用令牌，正在停止轮询。",
                        bot_id=bot_id,
                    )
                else:
                    change = "令牌已变更" if poller.token != token else "机器人已重新启用"
                    self._event(
                        "INFO", "bot.restart_requested", f"{change}，轮询将在旧线程退出后重启。", bot_id=bot_id,
                    )
                poller.stop_event.set()
            else:
                poller.bot = bot

        # 即使配置编号已经变化，旧线程的长轮询结束前也不能复用同一 Telegram 身份。
        occupied_ids = {telegram_bot_id_from_token(poller.token) for poller in pollers.values()}
        for bot_id, (bot, token, telegram_id) in desired.items():
            if bot_id in pollers:
                continue
            if telegram_id and telegram_id in occupied_ids:
                self._inactive[bot_id] = (bot, "waiting", "stopping")
                continue
            poller = BotPoller(bot, token)
            poller.thread = threading.Thread(
                target=self._poll_forever, args=(poller, timeout),
                name=f"telegram-bot-{bot_id}", daemon=True,
            )
            poller.thread.start()
            pollers[bot_id] = poller
        return not pollers

    def _report_bots(self, pollers: dict[int, BotPoller], cutoff: float) -> None:
        if self._generation is None:
            return
        observations = self._inactive.copy()
        observations.update((key, poller.observation(cutoff)) for key, poller in pollers.items())
        if report_polling(observations.values(), self._generation):
            self._inactive.clear()

    def _report_health(self, pollers: dict[int, BotPoller], idle: bool | None) -> None:
        cutoff = time.monotonic() - POLL_PROGRESS_TIMEOUT
        self._report_bots(pollers, cutoff)
        if idle is None:
            pulse("run_bot", state="error", reason="database")
            return
        active = [p for p in pollers.values() if not p.stop_event.is_set() and p.thread.is_alive()]
        if not active:
            pulse("run_bot", state="waiting", reason="starting" if pollers else "no_bots")
            return
        ready = sum(not p.failed and p.last_poll is not None and p.last_poll >= cutoff for p in active)
        if ready == len(active) and not self._unconfigured:
            pulse("run_bot", generation=self._generation)
        elif ready:
            pulse("run_bot", state="waiting", reason="partial")
        elif any(p.failed or p.last_poll is not None or p.started_at < cutoff for p in active):
            pulse("run_bot", state="error", reason="poll_failed")
        else:
            pulse("run_bot", state="waiting", reason="starting")

    def supervise(
        self, bot_ids: list[int] | None, timeout: int, stop_event: threading.Event, *, local_launcher: bool = False,
    ) -> None:
        """Maintain active pollers until stopped, then join their threads."""
        pollers: dict[int, BotPoller] = {}
        was_idle = False
        try:
            while not stop_event.is_set():
                idle = self._reconcile_pollers(pollers, bot_ids, timeout)
                self._report_health(pollers, idle)
                if idle and not was_idle:
                    self._event("WARNING", "bot.config_waiting", "当前没有可轮询的机器人，正在等待配置。")
                if idle is not None:
                    was_idle = idle
                stop_event.wait(BOT_REFRESH_INTERVAL)
        finally:
            for poller in pollers.values():
                poller.stop_event.set()
            # Local takeover must wait until the previous launcher has finished polling.
            join_timeout = None if local_launcher else timeout + 2
            for poller in pollers.values():
                poller.thread.join(timeout=join_timeout)
            self._report_bots(pollers, time.monotonic() - POLL_PROGRESS_TIMEOUT)
            pulse("run_bot", state="stopped")
