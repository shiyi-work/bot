"""仅回环启动器的 Web 进程加载此配置。发行归档不包含 scripts。"""

from config.settings import *  # noqa: F403


if DEBUG and BOT_LOCAL_SUPPORT_SETTINGS and not BOT_BACKOFFICE_REQUIRE_AUTH:
    MIDDLEWARE = [*MIDDLEWARE, "scripts.local_debug.DebugAdminMiddleware"]
