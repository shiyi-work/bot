"""在 Telegram 更新回执的事务内管理本人的 Bark 设备，不进行网络调用。"""

from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from botcore.crypto import decrypt_text
from botcore.models import BarkBinding, BarkPersonalNotice, TelegramBot, TelegramLoginAccount, TelegramUser
from botcore.modules import module_enabled
from botcore.network import network_enabled
from botcore.private_notices.models import NoticePreference
from botcore.private_notices.switches import is_allowed
from botcore.services.bark import parse_device_key
from botcore.services.bark_content import (
    CONTENT_ACTIONS, ContentState, activate_preselection, apply_content_change, clear_previews,
    content_owner, content_state,
)
from botcore.services.bark_device import masked_device_key
from botcore.services.telegram_accounts import background_network_enabled


PRIVATE_TOGGLES = frozenset({"private_on", "private_off"})


@dataclass(frozen=True)
class BarkState:
    bound: bool = False
    enabled: bool = False
    private_enabled: bool = False
    private_available: bool = False
    version: str = ""
    message: str = ""
    content_mode: str = "private"
    content_pending: str = ""
    content_revision: str = ""
    masked_key: str | None = None


def _state(binding: BarkBinding | None, message: str = "", *, content: ContentState | None = None) -> BarkState:
    if binding is None:
        return BarkState(message=message)
    opted_in = bool(binding.private_account_id and binding.private_since)
    available = (
        opted_in and network_enabled("bark") and background_network_enabled()
        and TelegramLoginAccount.objects.filter(
            pk=binding.private_account_id, telegram_id=binding.user.telegram_id,
            status=TelegramLoginAccount.Status.LOGGED_IN,
        ).exclude(session_string="").exists()
    )
    if available and not is_allowed(
        bot_id=binding.bot_id, telegram_bot_id=binding.telegram_bot_id, owner_id=binding.user.telegram_id,
        category="private", observed_at=timezone.now(),
    ):
        available = False
        message = "\n\n".join(filter(None, (message, "私聊提醒已在 /notifications 中关闭。")))
    content = content or content_state(binding)
    return BarkState(
        bound=True, enabled=binding.enabled, version=binding.version.hex, masked_key=masked_device_key(binding),
        private_enabled=opted_in, private_available=available, message=message,
        content_mode=content.mode, content_pending=content.pending, content_revision=content.revision,
    )


def _content_action(binding: BarkBinding | None, action: str, expected_version: str) -> BarkState:
    if not binding or not module_enabled("bark"):
        return BarkState(message="请重新打开 /bark 检查设备绑定和模块状态。")
    owner = content_owner(binding)
    preference = NoticePreference.objects.select_for_update().filter(**owner).first()
    current = content_state(binding, preference or NoticePreference(**owner))
    if not constant_time_compare(current.revision, expected_version):
        return BarkState(message="此按钮已失效，请重新打开 /bark。")
    if action in ("content", "c_summary", "c_full"):
        return _state(binding, content=current)
    if action in ("ok_summary", "ok_full") and (not binding.enabled or not module_enabled("accounts")):
        return _state(binding, "请先恢复 Bark 推送并开启 Telegram 个人账号模块。", content=current)
    if not preference:
        preference, _ = NoticePreference.objects.select_for_update().get_or_create(**owner)
        if not constant_time_compare(content_state(binding, preference).revision, expected_version):
            return BarkState(message="此按钮已失效，请重新打开 /bark。")
    mode = current.mode if action == "c_cancel" else action.split("_", 1)[1]
    changed = apply_content_change(binding, preference, mode, confirmed=True)
    message = "已取消待确认的推送内容设置。" if action == "c_cancel" else "已保存私聊推送内容设置。"
    return _state(binding, message, content=changed)


def _disable_private(binding: BarkBinding) -> None:
    if not binding.private_since and not binding.private_account_id:
        return
    # 明确关闭或更换监听目标时撤回此前授权。重新开启后仅提示时间，旧确认按钮失效。
    preference, _ = NoticePreference.objects.select_for_update().get_or_create(**content_owner(binding))
    binding.private_account = binding.private_since = None
    apply_content_change(binding, preference, "private", confirmed=True, reset=True)
    binding.save(update_fields=["private_account", "private_since"])


def _enable_private(binding: BarkBinding) -> str:
    if not background_network_enabled():
        return "Telegram 账号模块暂不可用，请联系管理员。"
    account = TelegramLoginAccount.objects.select_for_update().filter(
        telegram_id=binding.user.telegram_id, status=TelegramLoginAccount.Status.LOGGED_IN,
    ).exclude(session_string="").order_by("pk").first()
    if account is None:
        return "后台没有与本人 ID 一致的已登录 Telegram 账号。"
    if binding.private_account_id == account.pk and binding.private_since:
        return "已开启私聊提醒。"
    # 同一 Telegram 身份可能有多条登录记录。只能有一个有效目标，允许接替已停用的机器人。
    others = BarkBinding.objects.filter(user=binding.user, private_account__isnull=False).exclude(pk=binding.pk)
    if others.filter(
        bot__enabled=True, bot__telegram_id=F("telegram_bot_id"), private_account__telegram_id=binding.user.telegram_id,
        private_account__status=TelegramLoginAccount.Status.LOGGED_IN,
    ).exists():
        return "本人已在另一台机器人开启私聊提醒，请先在那里关闭。"
    # 后台同一行重新登录为其他身份后，原身份的授权不能转给新账号。
    previous_owners = BarkBinding.objects.filter(private_account=account).exclude(user=binding.user)
    for previous in (others | previous_owners).order_by("pk").select_for_update():
        _disable_private(previous)
    started_at = timezone.now()
    activate_preselection(binding, started_at)
    binding.private_account = account
    binding.private_since = started_at
    binding.save(update_fields=["private_account", "private_since"])
    return "已开启私聊提醒。"


def _clear_device_request(binding: BarkBinding) -> None:
    preference = NoticePreference.objects.select_for_update().filter(**content_owner(binding)).first()
    if preference and preference.rules.pop("bark_pending_device", None) is not None:
        preference.revision = uuid4()
        preference.save(update_fields=["rules", "revision"])


@transaction.atomic
def perform_bark_action(
    *, bot: TelegramBot, telegram_bot_id: int, telegram_user_id: int,
    action: str, value: str = "", expected_version: str = "",
) -> BarkState:
    if telegram_bot_id <= 0 or telegram_user_id <= 0 or not TelegramBot.objects.filter(
        pk=bot.pk, enabled=True, telegram_id=telegram_bot_id,
    ).exists():
        return BarkState(message="机器人身份已变化，请重新打开菜单。")
    # 同一个人并发操作不同机器人时，也要串行核对唯一的私聊提醒目标。
    user = TelegramUser.objects.select_for_update().filter(
        telegram_id=telegram_user_id, is_active=True, is_bot=False,
    ).first()
    if user is None or not user.bots.filter(bot=bot, private_seen=True).exists():
        return BarkState(message="请本人在机器人私聊中发送 /bark。")
    owner = dict(bot=bot, telegram_bot_id=telegram_bot_id, user=user)
    binding = BarkBinding.objects.select_for_update().filter(**owner).first()
    if binding:
        binding.user = user
    if action in CONTENT_ACTIONS:
        return _content_action(binding, action, expected_version)
    if expected_version or action in PRIVATE_TOGGLES:
        version = binding.version.hex if binding else ""
        if action in PRIVATE_TOGGLES and binding:
            version = content_state(binding).revision
        if not binding or not constant_time_compare(version, expected_version):
            return _state(binding, "此按钮已失效，请使用最新的 Bark 菜单。")
    if action == "unbind" and binding:
        # 解绑后仍用偏好版本区分两次未绑定状态，防止后台旧表单撤销本人的选择。
        preference, _ = NoticePreference.objects.select_for_update().get_or_create(**content_owner(binding))
        preference.rules.pop("bark_content", None)
        preference.rules.pop("bark_pending_device", None)
        preference.revision = uuid4()
        preference.save(update_fields=["rules", "revision"])
        binding.delete()
        return BarkState(message="已解除 Bark 绑定，Telegram 监控提醒不受影响。")
    if action == "private_off" and binding:
        _disable_private(binding)
        return _state(binding, "已关闭私聊提醒。")
    if action == "pause" and binding:
        if binding.enabled:
            clear_previews(binding)
            binding.enabled = False
            binding.version = uuid4()
            binding.save(update_fields=["enabled", "version"])
        return _state(binding, "已暂停 Bark 推送。")
    if not network_enabled("bark"):
        return _state(binding, "服务端尚未启用 Bark 推送。")
    if action == "bind":
        try:
            key = parse_device_key(value)
        except ValueError:
            return _state(binding, "设备密钥或官方 Bark 链接格式无效，原设置未变。")
        if binding and decrypt_text(binding.device_key) == key:
            if not binding.enabled:
                return _state(binding, "该设备已绑定且暂停，请删除含密钥的消息，点击「恢复通知」并核对后确认。")
            return _state(binding, "该设备已绑定。")
        if binding:
            _clear_device_request(binding)
            clear_previews(binding)
        binding = binding or BarkBinding(**owner)
        binding.device_key = key
        binding.version = uuid4()
        binding.enabled = True
        binding.enabled_since = timezone.now()
        # 新设备需要本人重新选择是否接收私聊提醒。
        binding.private_account = binding.private_since = None
        binding.save()
        return _state(binding, "绑定成功。请删除含设备密钥的聊天消息，并点击测试推送。")
    if not binding or action == "status":
        return _state(binding)
    if action == "resume":
        if not binding.enabled:
            _clear_device_request(binding)
            binding.version = uuid4()
            binding.enabled = True
            binding.enabled_since = timezone.now()
            binding.save(update_fields=["enabled", "enabled_since", "version"])
        return _state(binding, "已恢复 Bark 推送。")
    if not binding.enabled:
        return _state(binding, "请先恢复 Bark 推送。")
    if action == "private_on":
        return _state(binding, _enable_private(binding))
    if action == "test":
        now = timezone.now()
        if BarkPersonalNotice.objects.filter(
            binding=binding, message_id__isnull=True, received_at__gt=now - timedelta(seconds=30),
        ).exists():
            return _state(binding, "请间隔 30 秒再测试。")
        BarkPersonalNotice.objects.create(binding=binding, version=binding.version, received_at=now, next_attempt_at=now)
        return _state(binding, "测试通知已加入队列，请在 Bark 查看。")
    return _state(binding, "请重新打开 Bark 菜单。")
