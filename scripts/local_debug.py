"""为直接访问本机调试控制台的请求提供独立的审计身份。"""

import logging
import os
from ipaddress import ip_address
from pathlib import Path
from threading import RLock
from uuid import uuid4
from weakref import finalize

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import MiddlewareNotUsed
from django.db import Error as DjangoDatabaseError, connection
from django.http import JsonResponse

from botcore.api.operator_access import is_local_launcher_request, is_named_staff_admin
from botcore.services.staff import DEBUG_OPERATOR_MARKER, DEBUG_OPERATOR_NAME, is_debug_operator


logger = logging.getLogger(__name__)


def _sqlite_identity() -> tuple[int, int] | str | None:
    if connection.is_in_memory_db():
        # 仅允许真正的进程内存库，不能只根据文件名里的参数判断。
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA database_list")
            if any(name == "main" and not path for _, name, path in cursor.fetchall()):
                return ":memory:"
            return None
    expected = settings.BASE_DIR / "db.sqlite3"
    path = Path(connection.settings_dict["NAME"])
    if path != expected or path.resolve(strict=True) != expected or not path.is_file():
        return None
    info = path.stat()
    if info.st_nlink != 1 or info.st_dev != settings.BASE_DIR.stat().st_dev:
        return None
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return None
    return info.st_dev, info.st_ino


class _MySQLInstance:
    """独立会话持有进程专用的命名锁，克隆数据目录不会复制活跃会话。"""

    def __init__(self):
        self.name = f"bot.debug.{uuid4().hex}"
        owner = connection.copy()
        # 仅在本机调试时共用独立的持锁会话，串行执行核验和清理。
        owner.inc_thread_sharing()
        self._owner = owner
        self._mutex = RLock()
        # finalize 在持有者回收或解释器正常退出时关闭一次，回调不持有 self。
        self.close = finalize(self, self._close_owner, owner, self._mutex)
        try:
            with owner.cursor() as cursor:
                cursor.execute("SELECT GET_LOCK(%s, 0), CONNECTION_ID()", [self.name])
                acquired, self.owner_id = cursor.fetchone()
                if acquired != 1 or not self.owner_id:
                    raise RuntimeError("无法绑定本机 MySQL 调试实例。")
        except Exception:
            self.close()
            raise

    def check_owner(self) -> bool:
        # 访问期间刷新持锁会话的空闲计时。只用原生连接，避免 Django 在断线后重连。
        with self._mutex:
            session = self._owner.connection
            if not self.close.alive or session is None:
                return False
            try:
                with self._owner.wrap_database_errors, session.cursor() as cursor:
                    cursor.execute("SELECT CONNECTION_ID(), IS_USED_LOCK(%s)", [self.name])
                    current, holder = cursor.fetchone()
                if current == holder == self.owner_id:
                    return True
            except (DjangoDatabaseError, OSError, RuntimeError, ValueError):
                pass
            self.close()
            return False

    @staticmethod
    def _close_owner(owner, mutex):
        try:
            with mutex:
                owner.close()
        except (DjangoDatabaseError, OSError, RuntimeError):
            # 清理失败不影响普通登录，也不将连接信息写入日志。
            logger.warning("关闭本机调试数据库连接失败。")


def _registered_mysql() -> bool:
    host = connection.settings_dict["HOST"]
    if not os.getenv("BOT_LOCAL_DEBUG_MYSQL_ID") or not isinstance(host, str):
        return False
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        # 不通过解析主机别名扩大本机调试的适用范围。
        return False


def _local_database(instance=None, *, sqlite_identity=None) -> bool:
    try:
        if connection.vendor == "sqlite":
            return instance is None and sqlite_identity is not None and sqlite_identity == _sqlite_identity()
        if connection.vendor != "mysql" or instance is None or not _registered_mysql():
            return False
        # 请求连接必须能看到启动时的同一把锁。断线或切换数据库后不能自动重新绑定。
        expected = os.getenv("BOT_LOCAL_DEBUG_MYSQL_ID", "")
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid, DATABASE(), IS_USED_LOCK(%s)", [instance.name])
            server, schema, owner_id = cursor.fetchone()
        return bool(
            owner_id == instance.owner_id and server and schema and expected == f"{server}/{schema}"
            and schema == connection.settings_dict["NAME"] and instance.check_owner()
        )
    except (DjangoDatabaseError, OSError, RuntimeError, ValueError):
        return False


class DebugAdminMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        if (
            not settings.DEBUG or not settings.BOT_LOCAL_SUPPORT_SETTINGS or settings.BOT_BACKOFFICE_REQUIRE_AUTH
            or settings.DJANGO_ENV == "production" or os.getenv("BOT_DEPLOY_ROOT")
        ):
            raise MiddlewareNotUsed
        self.actor_id = None
        self.mysql_instance = None
        self.sqlite_identity = None
        try:
            if connection.vendor == "sqlite":
                # 同一路径可能已被备份文件替换。只在启动时记录一次文件身份。
                self.sqlite_identity = _sqlite_identity()
            elif connection.vendor == "mysql" and _registered_mysql():
                self.mysql_instance = _MySQLInstance()
        except (DjangoDatabaseError, OSError, RuntimeError, ValueError):
            return
        # 启动时绑定一次主键。同名账号、停用或撤权都不能触发覆盖、提权或借用。
        try:
            if not _local_database(self.mysql_instance, sqlite_identity=self.sqlite_identity):
                return
            actor, _ = get_user_model().objects.get_or_create(
                username=DEBUG_OPERATOR_NAME,
                defaults={
                    "first_name": "本机调试超级管理员", "password": DEBUG_OPERATOR_MARKER,
                    "is_staff": True, "is_superuser": True, "is_active": True,
                },
            )
            self.actor_id = actor.pk if is_debug_operator(actor) and is_named_staff_admin(actor) else None
        except DjangoDatabaseError:
            # 本进程不再尝试绑定，保留普通登录流程。异常可能含数据库连接信息。
            logger.error("本机调试身份初始化失败，请检查开发库并重启。")
        finally:
            if not self.actor_id and self.mysql_instance:
                self.mysql_instance.close()

    def __call__(self, request):
        if request.path_info.startswith("/api/") and is_local_launcher_request(request):
            # 启动和处理请求可能使用不同的数据库连接。拒绝后也不能退回受限免登录身份。
            if not self.actor_id or not _local_database(self.mysql_instance, sqlite_identity=self.sqlite_identity):
                request._bot_local_identity_blocked = True
                return self.get_response(request)
            # 登录、退出始终交给 Django 原本的会话流程。
            if request.method != "GET" and request.path_info in {
                "/api/backoffice/session/", "/api/private-support/session/",
            }:
                return self.get_response(request)
            try:
                actor = get_user_model().objects.get(pk=self.actor_id)
            except (get_user_model().DoesNotExist, DjangoDatabaseError):
                return JsonResponse({"detail": "调试身份不可用，请核对本机开发库。"}, status=503)
            # 查询员工时可能首次打开请求连接。文件在此期间变化也不能授予调试身份。
            if isinstance(self.sqlite_identity, tuple) and not _local_database(sqlite_identity=self.sqlite_identity):
                request._bot_local_identity_blocked = True
                return self.get_response(request)
            if not is_debug_operator(actor) or not is_named_staff_admin(actor):
                return JsonResponse({"detail": "调试身份已变更，请重新启动本机调试。"}, status=403)
            # 只替换当前请求的用户，不调用 login，不写入可带离回环地址的会话。
            request.user = actor
            request._bot_debug_actor_id = actor.pk
        return self.get_response(request)
