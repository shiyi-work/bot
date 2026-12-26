"""仅为购买者本人生成 Telegram 提醒菜单；每次点击都重新读取所属订阅。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from botcore.bot.commerce_navigation import MAX_PAGE, PAGE_SIZE, product_label, read_page
from botcore.bot.reminder_input import begin_input, confirm_input, local_time, schedule_label
from botcore.bot.reminder_keys import STALE, ReminderCallback, key, reminder_reply
from botcore.commerce.services import ShopError, ShopOwner, list_subscriptions
from botcore.modules import module_revision
from botcore.subscriptions.reminder_models import ReminderPlan
from botcore.subscriptions.reminders import (
    ReminderError, ReminderState, delete_reminder, pause_reminder, reminder_state, resume_reminder, select_reminders,
)

if TYPE_CHECKING:
    from botcore.bot.updates import Reply
    from botcore.middleware.base import MessageContext
    from botcore.models import TelegramBot


def reminder_key(account_id: int, service_id: int) -> dict[str, str]:
    return key("私人定时提醒", "list", account_id, service_id, 1)


def _subscriptions(owner: ShopOwner):
    # 商品售罄、下架和服务停止新售均不撤销已交付的期限。
    return list_subscriptions(owner).filter(
        service__kind="reminder", service__bot_id=owner.bot_id, service__telegram_bot_id=owner.telegram_bot_id,
        account__bot__enabled=True, account__bot__telegram_id=owner.telegram_bot_id,
        account__user__is_active=True, account__user__is_bot=False,
    ).select_related("service")


def _pages(rows, action: str, account: int, service: int, page: int, more: bool):
    controls = []
    if page > 1:
        controls.append(key("上一页", action, account, service, page - 1))
    if more and page < MAX_PAGE:
        controls.append(key("下一页", action, account, service, page + 1))
    if controls:
        rows.append(controls)


def _services(owner: ShopOwner, page: int) -> Reply:
    subscriptions, more = read_page(_subscriptions(owner), page)
    rows = [[key(product_label(sub.service.name)[:42], "list", sub.account_id, sub.service_id, 1)]
            for sub in subscriptions]
    _pages(rows, "mine", 0, 0, page, more)
    text = "请选择订阅服务。" if rows else "请从商城购买私人定时提醒套餐。"
    return reminder_reply(owner.telegram_user_id, f"我的订阅 · 第 {page} 页\n{text}", rows)


def reminder_command_reply(context: MessageContext) -> Reply:
    user_id = context.message.private_user_id
    if not user_id or not context.receipt_id:
        return reminder_reply(context.message.chat_id, "请在购买所用机器人的私聊中发送 /reminders。")
    if not module_revision("telegram", "subscriptions"):
        return reminder_reply(user_id, "订阅服务已停用。")
    try:
        owner = ShopOwner(context.bot.pk, context.telegram_bot_id, user_id)
    except ShopError:
        return reminder_reply(user_id, STALE)
    return _services(owner, 1)


def _status(plan: ReminderPlan) -> str:
    return "降额暂停" if plan.pause_reason == "quota" else plan.get_status_display()


def _downgrade(state: ReminderState) -> bool:
    return bool(state.next_term and 0 < state.next_term.reminder_limit < state.limit)


def _list(user_id: int, account: int, service: int, page: int, state: ReminderState, note: str = "") -> Reply:
    # 计划列表只读取当前页的展示字段，正文密文由详情查询按需读取。
    plans, more = state.plans.page(page, PAGE_SIZE)
    lines = [f"第 {page} 页 · 北京时间"]
    rows = []
    if note:
        lines.append(note)
    if state.term:
        lines.append(f"已启用 {state.used}/{state.limit} 条 · 本期截至 {local_time(state.term.subscription_expires_at)}")
        rows.append([key("新建提醒", "new", account, service, term_id=state.term.pk)])
    else:
        lines.append("订阅已到期，提醒停止发送。可查看或删除计划，续订后不补发。")
    if _downgrade(state):
        upcoming = state.next_term
        lines.append(
            f"{local_time(upcoming.subscription_starts_at)} 起额度降至 {upcoming.reminder_limit} 条，"
            f"按当前数量预计暂停 {max(0, state.used - upcoming.reminder_limit)} 条。"
            "未选满时优先保留下次触发最近的提醒。"
        )
        rows.append([key("选择降额保留项", "keep", account, service, 1)])
    if not state.plans:
        lines.append("还没有提醒计划。")
    for plan in plans:
        text = f"#{plan.pk} · {_status(plan)} · {schedule_label(plan.kind, plan.next_at)}"
        rows.append([key(text, "show", account, service, plan.pk)])
    _pages(rows, "list", account, service, page, more)
    rows.append([key("我的提醒服务", "mine", 0, 0, 1)])
    return reminder_reply(user_id, "\n".join(lines), rows)


def _selection(user_id: int, callback: ReminderCallback, state: ReminderState) -> Reply:
    account, service = callback.account_id, callback.service_id
    upcoming = state.next_term
    if not _downgrade(state):
        return reminder_reply(user_id, STALE)
    active = state.plans.active_queryset()
    page = callback.item
    if callback.action == "toggle":
        if (
            not upcoming or upcoming.pk != callback.term_id
            or state.selection_version != callback.version
            or not active.filter(pk=callback.item).exists()
        ):
            return reminder_reply(user_id, STALE)
        index = active.filter(pk__lt=callback.item).count()
        page = index // PAGE_SIZE + 1
        selected = set(state.selected_ids)
        selected.symmetric_difference_update({callback.item})
        select_reminders(account, service, order_id=upcoming.pk, plan_ids=sorted(selected), version=callback.version)
        state = reminder_state(account, service)
        if not _downgrade(state) or not state.next_term or state.next_term.pk != upcoming.pk:
            return reminder_reply(user_id, STALE)
        active = state.plans.active_queryset()
    plans, more = read_page(active, page)
    rows = []
    for plan in plans:
        label = "✓" if plan.pk in state.selected_ids else "○"
        rows.append([key(
            f"{label} #{plan.pk} · {schedule_label(plan.kind, plan.next_at)}", "toggle",
            account, service, plan.pk, state.selection_version, upcoming.pk,
        )])
    _pages(rows, "keep", account, service, page, more)
    rows.append([key("返回提醒列表", "list", account, service, 1)])
    return reminder_reply(user_id, (
        f"降额保留项 · 第 {page} 页\n"
        f"北京时间 {local_time(upcoming.subscription_starts_at)} 起最多启用 {upcoming.reminder_limit} 条。"
        f"已选 {len(state.selected_ids)}/{upcoming.reminder_limit} 条。\n"
        "点选或取消即保存。未选满时按下次触发时间由近到远补足，超额的计划会暂停。"
    ), rows)


def _detail(user_id: int, plan: ReminderPlan, state: ReminderState) -> Reply:
    account, service = plan.account_id, plan.service_id
    term_id = state.term.pk if state.term else 0
    args = (account, service, plan.pk, plan.version, term_id)
    rows = []
    lines = [f"#{plan.pk} · {_status(plan)}", f"{schedule_label(plan.kind, plan.next_at)}（北京时间）"]
    if not state.term:
        lines.append("本期已过期，暂停发送。")
    elif plan.status != "ended":
        if plan.status == "active":
            lines.append(f"下次计划时间：{local_time(plan.next_at)}（仅在订阅有效时发送）")
            toggle = key("暂停", "pause", *args)
        else:
            toggle = key("恢复", "resume", *args)
        rows.append([key("修改提醒", "edit", *args), toggle])
    rows.append([
        key("删除提醒", "delete", account, service, plan.pk, plan.version, state.delete_term_id),
        key("返回提醒列表", "list", account, service, 1),
    ])
    reply = reminder_reply(user_id, "\n".join(lines), rows)
    reply["reminder_detail"] = [plan.pk, plan.version]
    return reply


def _action(owner: ShopOwner, callback: ReminderCallback, revisions: dict) -> Reply:
    user_id = owner.telegram_user_id
    action, account, service = callback.action, callback.account_id, callback.service_id
    if action in {"save", "cancel"}:
        return confirm_input(owner, callback)
    if action in {"list", "keep", "mine"} and not 1 <= callback.item <= MAX_PAGE:
        return reminder_reply(user_id, STALE)
    if action == "mine":
        return _services(owner, callback.item)
    if not _subscriptions(owner).filter(account_id=account, service_id=service).exists():
        return reminder_reply(user_id, STALE)
    state = reminder_state(account, service)
    if action == "list":
        return _list(user_id, account, service, callback.item, state)
    if action in {"keep", "toggle"}:
        return _selection(user_id, callback, state)

    # 详情和写操作按主键重新读取，并始终绑定账户与服务归属。
    plan = state.plans.get(callback.item) if callback.item else None
    if action == "show":
        return _detail(user_id, plan, state) if plan else reminder_reply(user_id, STALE)
    if callback.item and (not plan or plan.version != callback.version):
        return reminder_reply(user_id, STALE)
    if action in {"delete", "drop"} and plan:
        if not callback.term_id or callback.term_id != state.delete_term_id:
            return reminder_reply(user_id, STALE)
        if action == "delete":
            return reminder_reply(user_id, f"确认删除提醒 #{plan.pk}？删除后无法恢复。", [[
                key("确认删除", "drop", account, service, plan.pk, plan.version, state.delete_term_id),
                key("保留", "show", account, service, plan.pk),
            ]])
        delete_reminder(account, service, plan.pk, version=plan.version, expected_term_id=callback.term_id)
        return _list(user_id, account, service, 1, reminder_state(account, service), "提醒已删除。")

    if not state.term or state.term.pk != callback.term_id:
        return reminder_reply(user_id, "本期订阅已结束，请发送 /reminders 查看最新状态。")
    if action in {"pause", "resume"} and plan:
        change = pause_reminder if action == "pause" else resume_reminder
        plan = change(account, service, plan.pk, version=plan.version, expected_term_id=callback.term_id)
        return _detail(user_id, plan, state)
    if not plan and state.used >= state.limit:
        return reminder_reply(user_id, "当前提醒额度已满，请先暂停或删除其他提醒。")
    if plan and plan.status == "ended":
        return reminder_reply(user_id, "该提醒已结束，请重新创建。")
    if (action == "new" and not plan) or (action == "edit" and plan):
        args = (account, service, callback.item, callback.version, callback.term_id)
        return reminder_reply(user_id, "请选择提醒频率，时间均为北京时间。", [
            [key("一次性", "once", *args), key("每日", "daily", *args), key("每周", "weekly", *args)],
            [key("返回提醒列表", "list", account, service, 1)],
        ])
    if action in ReminderPlan.Kind.values:
        return begin_input(callback, state.term, revisions)
    return reminder_reply(user_id, STALE)


def reminder_callback_reply(callback: ReminderCallback, bot: TelegramBot, telegram_bot_id: int) -> Reply:
    user_id = callback.sender["id"]
    revisions = module_revision("subscriptions", "telegram")
    if not revisions:
        return reminder_reply(user_id, "订阅服务已停用。")
    try:
        owner = ShopOwner(bot.pk, telegram_bot_id, user_id)
        return _action(owner, callback, dict(revisions))
    except ShopError:
        return reminder_reply(user_id, STALE)
    except ReminderError as error:
        return reminder_reply(user_id, f"{error}\n发送 /reminders 可重新查看。")
