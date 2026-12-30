"""在员工账号、普通角色、订阅资金授权及具名审计间保持一致。"""

from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.functions import Trim
from django.utils.crypto import constant_time_compare

from botcore.api.operator_access import (
    BACKOFFICE_GROUP_PERMISSIONS, BACKOFFICE_ROLE_PERMISSIONS, SUBSCRIPTION_RESOLVER_GROUP, is_named_staff_admin,
)
from botcore.tron.persistence import reserve_sqlite_write


# 调试身份只用于本机操作归属，不能使用密码登录，也不计入可接管后台的正式超管。
DEBUG_OPERATOR_NAME = "bot-local-debug"
DEBUG_OPERATOR_MARKER = UNUSABLE_PASSWORD_PREFIX + "bot-local-debug"


def is_debug_operator(user):
    return user.username == DEBUG_OPERATOR_NAME and user.password == DEBUG_OPERATOR_MARKER


class StaffValidationError(ValueError):
    def __init__(self, field, message):
        self.field = field
        super().__init__(message)


def active_superusers():
    return (
        get_user_model().objects.filter(is_staff=True, is_active=True, is_superuser=True)
        .exclude(username=DEBUG_OPERATOR_NAME, password=DEBUG_OPERATOR_MARKER)
        .alias(login_name=Trim("username")).exclude(login_name="")
    )


def _locked_target(operator, target_id, local_access):
    users = get_user_model().objects
    reserve_sqlite_write(users.filter(pk__isnull=True), "is_active")
    # 防止两位超管互相停用时出现相反的加锁顺序。等待期间操作者也可能被停用或改密。
    ids = {target_id, operator.pk} - {None}
    rows = {user.pk: user for user in users.select_for_update().filter(pk__in=ids).order_by("pk")}
    if local_access:
        if operator.is_authenticated:
            raise PermissionDenied("已登录账号不能借用本机开发身份。")
    else:
        actor = rows.get(operator.pk)
        if (
            not actor or not is_named_staff_admin(actor)
            or not constant_time_compare(actor.get_session_auth_hash(), operator.get_session_auth_hash())
        ):
            raise PermissionDenied("当前账号无权管理员工，请重新登录。")
    if target_id is None:
        return None
    target = rows.get(target_id)
    if not target or not target.is_staff:
        raise StaffValidationError("id", "员工已变更，请刷新后重试。")
    if is_debug_operator(target):
        raise PermissionDenied("本机调试身份不可通过员工管理修改。")
    return target


def _add_group(user, name):
    # 仅接受迁移初始化的准确组名、权限标记组合，不就地修补历史同名组。
    marker = BACKOFFICE_GROUP_PERMISSIONS[name]
    group = Group.objects.select_for_update().filter(name=name).first()
    if not group or group.name != name or marker not in group.permissions.select_for_update().filter(
        content_type__app_label="auth", content_type__model="group", codename=marker,
    ).values_list("codename", flat=True):
        raise StaffValidationError("roles", "后台角色未正确初始化，请先核对角色配置。")
    user.groups.add(group)


@transaction.atomic
def save_staff(*, operator, local_access, target_id, changes):
    """省略的字段保留最新值。写入失败时，账号、权限及具名审计一起回滚。"""
    target = _locked_target(operator, target_id, local_access)
    existing = {g.name: g for g in target.groups.select_for_update()} if target else {}
    granted = SUBSCRIPTION_RESOLVER_GROUP in existing
    changes = changes.copy()
    grant = changes.pop("can_resolve_subscriptions", None)
    roles = changes.pop("roles", None)
    password = changes.pop("password", None)
    if changes.keys() - {"username", "first_name", "email", "is_active"}:
        raise PermissionDenied("提交了不允许修改的员工属性。")
    if local_access and (grant is not None or granted or (target and target.is_superuser)):
        raise PermissionDenied("修改超级管理员或订阅资金授权账号需要登录员工超级管理员。")
    if grant is not None and type(grant) is not bool:
        raise StaffValidationError("can_resolve_subscriptions", "请明确选择是否授权。")
    if grant is not None and target and target.is_superuser:
        raise StaffValidationError("can_resolve_subscriptions", "超级管理员的资金权限无需另行分配。")
    if grant and (
        not changes.get("is_active", target.is_active if target else True)
        or not changes.get("username", target.username if target else "").strip()
    ):
        raise StaffValidationError("can_resolve_subscriptions", "仅能授予已启用的具名员工资金处理权限。")
    if roles is not None and not set(roles).issubset(BACKOFFICE_ROLE_PERMISSIONS):
        raise StaffValidationError("roles", "普通角色不包含资金处理权限。")
    creating = target is None
    if creating:
        if not password:
            raise StaffValidationError("password", "新增员工必须设置密码。")
        target = get_user_model().objects.create_user(password=password, is_staff=True, **changes)
    else:
        if changes.get("is_active") is False:
            if operator.pk == target.pk:
                raise StaffValidationError("is_active", "不能停用当前登录账号。")
            if target.is_superuser and not active_superusers().exclude(pk=target.pk).exists():
                raise StaffValidationError("is_active", "不能停用最后一个超级管理员。")
        changes = {key: value for key, value in changes.items() if getattr(target, key) != value}
        for field, value in changes.items():
            setattr(target, field, value)
        if password is not None:
            target.set_password(password)
        fields = set(changes) | ({"password"} if password is not None else set())
        if fields:
            target.save(update_fields=fields)

    actions = ["创建员工" if creating else "更新员工"]
    if roles is not None:
        # 仅变更当前接口管理的普通组，不覆盖独立资金授权或其他 Django 工作组。
        ordinary = existing.keys() & BACKOFFICE_ROLE_PERMISSIONS.keys()
        requested = set(roles)
        if ordinary != requested:
            for name in sorted(ordinary - requested):
                target.groups.remove(existing[name])
            for name in sorted(requested - ordinary):
                _add_group(target, name)
            actions.append("调整普通角色")
    if grant is not None and grant != granted:
        if grant:
            _add_group(target, SUBSCRIPTION_RESOLVER_GROUP)
        else:
            target.groups.remove(existing[SUBSCRIPTION_RESOLVER_GROUP])
        actions.append("授予全局订阅资金处理权限" if grant else "撤销全局订阅资金处理权限")
    if not local_access and (creating or changes or password is not None or len(actions) > 1):
        if "is_active" in changes:
            actions.append("启用账号" if changes["is_active"] else "停用账号")
        if password is not None and not creating:
            actions.append("修改密码")
        LogEntry.objects.log_actions(
            user_id=operator.pk, queryset=[target], action_flag=ADDITION if creating else CHANGE,
            change_message="，".join(actions),
        )
    return target
