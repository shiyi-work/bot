"""联网不单独授权。每次发起外部操作前核对所属业务模块的实时状态。"""

from django.db import Error as DjangoDatabaseError, connection

from botcore.models import ModuleSwitch
from botcore.modules import MODULES, lock_module_switch, module_states


NETWORKS = {
    "telegram": "Telegram Bot API",
    "telegram_account": "Telegram 个人账号",
    "tron": "TRON 只读网络",
    "bark": "个人 Bark 推送",
    "private_notice": "秘书模式第三方通知",
    "aws_lightsail": "AWS 光帆",
    "usdt_price": "实时 U 价",
    "price_888": "+888 价格监听",
}


# 只包含拥有独立业务模块的服务。账号登录和后台监听共用账号模块，监听另需本人授权。
SERVICE_MODULES = {"telegram_account": "accounts", "private_notice": "private_notices", "aws_lightsail": "lightsail"}


def network_snapshot(states: dict | None = None) -> dict[str, tuple[bool, int]]:
    """使用 module_states() 的完整结果，含未写入数据库的模块默认值和版本零。"""
    if states is None:
        states = {row["key"]: row for row in module_states()}
    result = {}
    for key in NETWORKS:
        row = states[SERVICE_MODULES.get(key, key)]
        result[key] = row["effective"], row["version"]
    return result


def _available(key: str) -> bool:
    if key not in NETWORKS:
        return False
    owner = SERVICE_MODULES.get(key, key)
    # 所有服务均归属顶层模块。私聊通知由 private_notices 独立调度，与依赖 telegram 的单人私聊不同。
    # 发出请求前不复用本次更新开始时的模块快照。
    configured = ModuleSwitch.objects.filter(pk=owner).values_list("enabled", flat=True).first()
    # 新库与升级库使用同一缺省值。显式暂停的业务模块仍然关闭，历史网络记录不参与判断。
    return MODULES[owner].default if configured is None else configured


def network_enabled_strict(key: str) -> bool:
    """数据库异常交给常驻任务退避重试。"""
    return _available(key)


def network_enabled(key: str) -> bool:
    """不能确认业务模块状态时，不发起新请求。"""
    try:
        return _available(key)
    except DjangoDatabaseError:
        return False


def lock_network(key: str) -> bool:
    """在业务事务内锁定并复查所属模块。缺行时可建立版本零锁行，保留原有默认值。"""
    if key not in NETWORKS or not connection.in_atomic_block:
        raise ValueError("操作锁要求已知服务和写事务。")
    return lock_module_switch(SERVICE_MODULES.get(key, key))
