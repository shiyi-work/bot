"""将充值核验替身限定在钱包菜单和发单入口。"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch


@contextmanager
def simulate_recharge_worker(*, ready=True):
    # 首次解析 URL 时运行状态会直接导入就绪函数，不能替换共享模块上的函数。
    health = SimpleNamespace(recharge_ready=Mock(return_value=ready))
    with (
        patch("botcore.bot.wallet_menu.network_health", health),
        patch("botcore.commerce.auto_recharge.network_health", health),
    ):
        yield health.recharge_ready
