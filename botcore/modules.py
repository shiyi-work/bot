"""按数据库中的独立开关计算各模块实际可用状态。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction

from botcore.models import ModuleSwitch
from botcore.tron.persistence import reserve_sqlite_write


@dataclass(frozen=True)
class Module:
    label: str
    group: str
    description: str
    requires: tuple[str, ...] = ()
    default: bool = True
    switchable: bool = True


MODULES = {
    "telegram": Module(
        "机器人轮询与投递", "Telegram", "关闭后保留机器人编辑和启停设置。重开后还需启用对应机器人并等待新心跳。",
    ),
    "accounts": Module("Telegram 账号", "Telegram", "关闭个人账号管理及账号网络功能。"),
    "buttons": Module(
        "按钮设置", "Telegram", "机器人按钮和键盘设置常驻。按钮实际执行仍按所属可选业务模块判断。",
        switchable=False,
    ),
    "directory": Module(
        "用户与群组", "Telegram", "用户、群组和公开资料管理常驻。实时采集仍需轮询任务就绪。",
        switchable=False,
    ),
    "welcome": Module("欢迎消息", "Telegram", "暂停首次欢迎和 /start 欢迎消息。", ("telegram",)),
    "clone": Module("机器人克隆", "Telegram", "停止通过后台或机器人创建克隆。", ("telegram",)),
    "id_query": Module("ID 查询", "Telegram", "停用用户、群组和频道 ID 查询。", ("telegram",)),
    "broadcasts": Module("消息群发", "Telegram", "暂停后台群发和待发消息，保留已确认的私聊关系与进度。", ("telegram",)),
    "private_messages": Module(
        "单人私聊发送", "Telegram", "暂停新建与待发单人私聊，重开后将继续发送待发消息。普通群发和用户目录不受影响。",
        ("broadcasts", "private_notices"),
    ),
    "support": Module("私聊客服", "Telegram", "暂停私聊客服转发、回复和客服接收者配置。", ("telegram",)),
    "profile": Module("个人中心", "Telegram", "停用个人中心及余额明细入口。"),
    "private_notices": Module("私聊通知", "通知", "暂停秘书模式私聊消息的接收和第三方投递。"),
    "notifications": Module("通知管理", "通知", "停用机器人内的通知偏好设置，已保存偏好继续生效。"),
    "bark": Module("Bark 通知", "通知", "暂停 Bark 设备管理、监听和投递。"),
    "tron": Module("TRON 地址监控", "监控与行情", "暂停扫块、资源采样、链上查询、监控提醒和充值核验。积压超过 50 块时可能漏单，恢复后请人工核对。"),
    "price_888": Module("+888 价格监听", "监控与行情", "暂停号码行情、汇率查询及到价提醒。"),
    "usdt_price": Module("实时 U 价", "监控与行情", "停止查询 C2C 参考价格。"),
    "commerce": Module("商城与订单系统", "商城", "暂停商城交易、充值核验和订单管理。暂停期间的充值可能漏单，恢复后请人工核对。"),
    "products": Module("商品管理", "商城", "暂停商品维护、商品展示和购买。", ("commerce",)),
    "subscriptions": Module("商品订阅", "商城", "暂停订阅购买和查询，已购期限仍按原时间计算。", ("commerce",)),
    "orders": Module("商城订单", "商城", "暂停商城订单查询及处理。", ("commerce",)),
    "recharge": Module("充值管理", "商城", "控制站内充值码和充值业务。链上充值另需 TRON 扫块及到账核验。暂停期间可能漏单，恢复后请人工核对。", ("commerce",)),
    "order_center": Module("订单中心", "商城", "关闭跨订单类型的汇总页面和接口。", ("commerce",)),
    "lightsail": Module("AWS 光帆", "云服务", "关闭后保留加密凭据，云端实例继续运行和计费。仅登录的员工超级管理员可管理。", default=False),
    "dashboard": Module("运行总览", "系统", "关闭后台首页统计。"),
    "settings": Module("运行设置", "系统", "运行配置、连接状态和安全设置常驻。", switchable=False),
    "logs": Module("日志管理", "系统", "日志查询常驻。操作日志和扫块日志分别在日志设置中控制。", switchable=False),
    "releases": Module("版本管理", "系统", "版本管理入口常驻。可用操作取决于托管环境和管理员权限。", switchable=False),
    "staff": Module("员工与权限", "系统", "管理员可以创建、停用员工并分配后台角色。关闭后员工管理页面和接口不可用。"),
}

CORE_MODULES = frozenset(key for key, spec in MODULES.items() if not spec.switchable)


def _configured(rows, key):
    if not MODULES[key].switchable:
        return True
    if key in rows:
        return rows[key].enabled
    # 原目录开关曾暂停单发。独立保存前继承原值，避免升级后自动发送积压消息。
    if key == "private_messages" and "directory" in rows:
        return rows["directory"].enabled
    return MODULES[key].default


def _disabled(rows):
    off = {key for key, spec in MODULES.items() if spec.switchable and not _configured(rows, key)}
    while True:
        blocked = {key for key, spec in MODULES.items() if not off.isdisjoint(spec.requires)}
        if blocked <= off:
            return frozenset(off)
        off.update(blocked)


_snapshot = ContextVar("module_switches", default=None)


def disabled_modules() -> frozenset[str]:
    snapshot = _snapshot.get()
    return snapshot if snapshot is not None else _disabled(ModuleSwitch.objects.in_bulk())


@contextmanager
def module_snapshot():
    """一次更新内统一读取开关，下一次更新重新查询。"""
    token = _snapshot.set(disabled_modules())
    try:
        yield
    finally:
        _snapshot.reset(token)


def module_enabled(*keys: str) -> bool:
    if CORE_MODULES.issuperset(keys):
        return True
    return all(key in MODULES for key in keys) and disabled_modules().isdisjoint(keys)


def _reserve_mysql_switch(key: str, enabled: bool) -> None:
    """在当前事务中取得排他锁，已有模块的开关和版本均保持原样。"""
    # 普通插入发生主键冲突时会先取得共享锁。并发首次写入再升级排他锁可能互相等待。
    table = connection.ops.quote_name(ModuleSwitch._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} (`key`, `enabled`, `version`) VALUES (%s, %s, 0) "
            "ON DUPLICATE KEY UPDATE `version` = `version`",
            (key, enabled),
        )


def lock_module_switch(key: str) -> bool:
    """在业务事务内锁定一个独立开关，返回其当前配置。上级开关由调用方先锁定。"""
    if not connection.in_atomic_block or key not in MODULES or not MODULES[key].switchable:
        raise ValueError("模块锁要求可配置的模块和写事务。")
    if key == "private_messages":
        # 首次显式保存前必须继续继承原目录设置，不能用默认锁行覆盖历史意图。
        raise ValueError("单人私聊开关使用继承设置，不能预建默认行。")
    rows = ModuleSwitch.objects.filter(pk=key)
    reserve_sqlite_write(rows, "version")
    if connection.vendor == "mysql":
        _reserve_mysql_switch(key, MODULES[key].default)
        return rows.select_for_update().values_list("enabled", flat=True).get()
    if connection.features.has_select_for_update:
        # READ COMMITTED 锁不到缺行。版本 0 与首次保存串行，不代表操作员已保存。
        row, _ = ModuleSwitch.objects.select_for_update().get_or_create(
            pk=key, defaults={"enabled": MODULES[key].default, "version": 0},
        )
        return row.enabled
    value = rows.values_list("enabled", flat=True).first()
    return MODULES[key].default if value is None else value


def module_revision(*keys: str) -> tuple[tuple[str, int], ...] | None:
    """任务按当前开关和所有上级版本复核，不沿用菜单快照或无关模块的版本。"""
    rows = ModuleSwitch.objects.in_bulk()
    versions = {}
    pending = list(keys)
    while pending:
        key = pending.pop()
        if key in versions:
            continue
        if key not in MODULES or not _configured(rows, key):
            return None
        versions[key] = rows[key].version if key in rows else 0
        pending.extend(MODULES[key].requires)
    return tuple(sorted(versions.items()))


class ModuleNotSwitchable(ValueError):
    """旧客户端仍可能尝试修改已常驻的模块。"""


def module_states() -> list[dict]:
    rows = ModuleSwitch.objects.in_bulk()
    disabled = _disabled(rows)
    result = []
    for key, spec in MODULES.items():
        configured = _configured(rows, key)
        effective = key not in disabled
        missing = [required for required in spec.requires if required in disabled]
        if not spec.switchable:
            state = "core"
            blocking_reason = None
        elif key == "private_messages" and key not in rows and not configured:
            state = "disabled"
            blocking_reason = {
                "code": "legacy_directory_disabled",
                "message": "旧用户目录开关曾暂停单发。请先核对待发消息，再开启单人私聊发送。",
            }
        elif not configured:
            state = "disabled"
            blocking_reason = {"code": "operator_disabled", "message": "操作者已关闭此模块。"}
        elif missing:
            state = "waiting_dependency"
            blocking_reason = {
                "code": "dependency_disabled",
                "message": "等待依赖模块开启。",
                "requires": missing,
            }
        else:
            state = "enabled"
            blocking_reason = None
        result.append({
            "key": key, "label": spec.label, "group": spec.group, "description": spec.description,
            "requires": list(spec.requires), "effective": effective,
            "enabled": configured, "switchable": spec.switchable, "state": state,
            "blocking_reason": blocking_reason,
            # 旧行仅供核对升级前意图，缺行与显式关闭分别返回 null、false。
            "legacy_enabled": rows[key].enabled if not spec.switchable and key in rows else None,
            "version": rows[key].version if key in rows else 0,
        })
    return result


def set_module(key: str, *, enabled: bool, version: int) -> bool:
    """按旧版本原子写入，两个管理员同时保存时只允许一方成功。"""
    if key not in MODULES:
        raise KeyError(key)
    if not MODULES[key].switchable:
        raise ModuleNotSwitchable(key)
    if version == 0:
        # 并发业务可能已建立默认锁行。只有版本仍为 0 的首次保存能转为版本 1。
        if connection.vendor == "mysql":
            with transaction.atomic():
                _reserve_mysql_switch(key, enabled)
                return bool(ModuleSwitch.objects.filter(pk=key, version=0).update(enabled=enabled, version=1))
        _, created = ModuleSwitch.objects.get_or_create(pk=key, defaults={"enabled": enabled, "version": 1})
        if created:
            return True
    return bool(ModuleSwitch.objects.filter(pk=key, version=version).update(enabled=enabled, version=version + 1))


@transaction.atomic
def set_module_for_operator(key: str, *, enabled: bool, version: int, operator_id: int) -> bool:
    """正式账号的变更和审计记录共同提交，权限撤销或审计失败均不生效。"""
    if not MODULES[key].switchable:
        raise ModuleNotSwitchable(key)
    target = ModuleSwitch.objects.filter(pk=key)
    reserve_sqlite_write(target, "version")
    if not get_user_model().objects.select_for_update().filter(
        pk=operator_id, is_active=True, is_staff=True, is_superuser=True,
    ).exists():
        raise PermissionDenied("模块管理需要已启用的员工超级管理员。")
    previous = target.select_for_update().first()
    prior = {key: previous} if previous else {}
    if key == "private_messages" and previous is None:
        prior = ModuleSwitch.objects.in_bulk(["directory"])
    before = _configured(prior, key)
    if not set_module(key, enabled=enabled, version=version):
        return False
    current = ModuleSwitch(pk=key, enabled=enabled, version=version + 1)
    LogEntry.objects.log_actions(
        user_id=operator_id, queryset=[current], action_flag=CHANGE if version else ADDITION,
        change_message=(
            f"模块 {key} 从{'开启' if before else '关闭'}改为{'开启' if enabled else '关闭'}，"
            f"版本 {version} → {current.version}"
        ),
    )
    return True
