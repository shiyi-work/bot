"""网络访问许可。每次操作从共享数据库读取，未保存的项目按旧部署配置启动。"""

import os

from django.conf import settings
from django.db import DatabaseError, connection

from botcore.models import NetworkSwitch
from botcore.tron.persistence import reserve_sqlite_write


NETWORKS = {
    "telegram": "Telegram Bot API",
    "telegram_account": "Telegram 个人账号后台网络",
    "tron": "TRON 只读网络",
    "bark": "个人 Bark 推送",
    "private_notice": "秘书模式第三方通知",
    "aws_lightsail": "AWS 光帆",
    "usdt_price": "实时 U 价",
    "price_888": "+888 价格监听",
}


def _default(key: str) -> bool:
    # 两个行情源沿用旧部署的初始值，不随后台的 Bot 许可自动扩大授权。
    if key == "aws_lightsail":
        return settings.ENABLE_AWS_LIGHTSAIL_NETWORK
    if key == "price_888":
        return settings.ENABLE_PRICE_888_NETWORK
    default = os.getenv("ENABLE_TELEGRAM_NETWORK", "0") if key == "usdt_price" else "0"
    return os.getenv(f"ENABLE_{key.upper()}_NETWORK", default) == "1"


def network_snapshot() -> dict[str, tuple[bool, int]]:
    rows = {row.pk: row for row in NetworkSwitch.objects.filter(version__gt=0)}
    return {
        key: (rows[key].enabled, rows[key].version) if key in rows else (_default(key), 0)
        for key in NETWORKS
    }


def _network_table_exists() -> bool:
    try:
        return NetworkSwitch._meta.db_table in connection.introspection.table_names()
    except DatabaseError:
        return True


def _network_enabled(key: str, *, strict: bool) -> bool:
    if key not in NETWORKS:
        return False
    try:
        value = NetworkSwitch.objects.filter(pk=key, version__gt=0).values_list("enabled", flat=True).first()
    except DatabaseError:
        # 迁移前的旧发行包没有开关表，继续使用环境默认值完成兼容启动。
        # 表已存在时不能用旧环境变量掩盖数据库故障。
        if not _network_table_exists():
            return _default(key)
        # 不能确认是否已有明确关闭时，不回退到可能仍为 1 的旧环境。
        if strict:
            raise
        return False
    return _default(key) if value is None else value


def network_enabled(key: str) -> bool:
    """读取网络许可，数据库暂时不可用时对普通调用方保持失败关闭。"""
    return _network_enabled(key, strict=False)


def network_enabled_strict(key: str) -> bool:
    """读取网络许可并保留数据库错误，让可恢复的常驻任务进入重试路径。"""
    return _network_enabled(key, strict=True)


def locked_switch(key: str) -> NetworkSwitch:
    """写入开关及接收新任务使用同一个事务锁，首次创建也由主键约束串行化。"""
    if key not in NETWORKS or not connection.in_atomic_block:
        raise ValueError("网络开关锁要求已知服务和写事务。")
    reserve_sqlite_write(NetworkSwitch.objects.filter(pk=key), "version")
    row, _ = NetworkSwitch.objects.select_for_update().get_or_create(
        pk=key, defaults={"enabled": False, "version": 0},
    )
    return row


def lock_network(key: str) -> bool:
    row = locked_switch(key)
    return row.enabled if row.version else _default(key)
