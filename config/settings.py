import os
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from botcore.runtime_logging.django import LOGGING
from config.database import database_settings
from config.database_identity import database_identity
from config.runtime_connections import (
    RuntimeConnections,
    RuntimeConnectionStorageError,
    runtime_connections_path,
)

BASE_DIR = Path(__file__).resolve().parent.parent
_connection_env = {name: os.environ.get(name) for name in ("DATABASE_URL", "TRON_REDIS_URL", "REDIS_URL")}
load_dotenv(BASE_DIR / ".env", override=False)
# Django 自动重载子进程会继承环境。只留调用方传入的连接值，子进程自行读取 .env。
_connection_dotenv = {name: os.environ.pop(name, "") for name, value in _connection_env.items() if value is None}

DEBUG = os.getenv("DEBUG", "0") == "1"
ENABLE_AWS_LIGHTSAIL_NETWORK = os.getenv("ENABLE_AWS_LIGHTSAIL_NETWORK") == "1"
ENABLE_PRICE_888_NETWORK = os.getenv("ENABLE_PRICE_888_NETWORK", os.getenv("ENABLE_TELEGRAM_NETWORK", "0")) == "1"
DJANGO_ENV = os.getenv("DJANGO_ENV", "").strip().casefold()
if DEBUG and DJANGO_ENV == "production":
    raise ImproperlyConfigured("DJANGO_ENV=production 时必须关闭 DEBUG。")
BOT_LOCAL_SUPPORT_SETTINGS = os.getenv("BOT_LOCAL_SUPPORT_SETTINGS") == "1"
BOT_BACKOFFICE_REQUIRE_AUTH = DJANGO_ENV == "production" or os.getenv("BOT_BACKOFFICE_REQUIRE_AUTH") == "1"
_deploy_root = os.getenv("BOT_DEPLOY_ROOT")
_login_limit_dir = Path(_deploy_root) / "data" if _deploy_root else BASE_DIR
BOT_LOGIN_RATE_LIMIT_PATH = Path(
    os.getenv("BOT_LOGIN_RATE_LIMIT_PATH") or _login_limit_dir / ".bot-login-attempts.sqlite3"
)
SESSION_COOKIE_SECURE = DJANGO_ENV == "production"
CSRF_COOKIE_SECURE = DJANGO_ENV == "production"
CSRF_TRUSTED_ORIGINS = [
    origin.strip() for origin in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()
]
SECRET_KEY = os.getenv("SECRET_KEY", "")
CONFIG_ENCRYPTION_KEY = os.getenv("CONFIG_ENCRYPTION_KEY", "")
if SECRET_KEY.strip().casefold() in {"", "dev-only-secret-key", "change-me-in-production"}:
    raise ImproperlyConfigured("必须设置 SECRET_KEY，并替换旧版占位值。")
if not DEBUG and not CONFIG_ENCRYPTION_KEY.strip():
    raise ImproperlyConfigured("DEBUG=0 时必须设置 CONFIG_ENCRYPTION_KEY。")

ALLOWED_HOSTS = [value.strip() for value in os.getenv("ALLOWED_HOSTS", "127.0.0.1,localhost").split(",") if value.strip()]
if BOT_LOCAL_SUPPORT_SETTINGS and DJANGO_ENV != "production":
    for _host in os.getenv("BOT_DEV_LOOPBACK_HOSTS", "").split(","):
        try:
            _address = ip_address(_host.strip("[]"))
        except ValueError:
            continue
        if _address.is_loopback and _host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(_host)

INSTALLED_APPS = [
    "botcore.backoffice_admin.BackofficeAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "django_filters",
    "botcore",
    "botcore.private_notices",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "botcore.api.login_rate_limit.LoginRateLimitMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "botcore.api.operation_log_middleware.OperationLogMiddleware",
    "botcore.api.module_middleware.ModuleAccessMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

redis_url = (_connection_env["REDIS_URL"] or _connection_dotenv.get("REDIS_URL", "")).strip()
_connections_path = runtime_connections_path(BASE_DIR, os.environ)
try:
    RUNTIME_CONNECTIONS = RuntimeConnections(
        _connections_path,
        database_env=_connection_env["DATABASE_URL"],
        tron_redis_env=_connection_env["TRON_REDIS_URL"],
        database_dotenv=_connection_dotenv.get("DATABASE_URL", ""),
        tron_redis_dotenv=_connection_dotenv.get("TRON_REDIS_URL", ""),
        redis_fallback=redis_url,
        redis_fallback_is_environment=_connection_env["REDIS_URL"] is not None,
    )
except RuntimeConnectionStorageError:
    raise ImproperlyConfigured(
        "无法读取连接设置文件。请保持停服并保留原文件，核对格式和文件权限。"
        "需要回滚时，请由部署者恢复已验证的启动配置并核对数据库和 Redis 配对后再重启。"
    ) from None
DATABASES = {"default": database_settings(
    BASE_DIR, os.getenv("SQLITE_NAME", "db.sqlite3"), RUNTIME_CONNECTIONS.database_url,
)}

TRON_REDIS_URL = RUNTIME_CONNECTIONS.tron_redis_url
TRON_REDIS_PREFIX = (
    os.getenv("TRON_REDIS_PREFIX", "").strip()
    or f"telegram-tron-bot:{sha256(database_identity(DATABASES['default'])).hexdigest()[:16]}"
)
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "dashboard": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
    "tron_addresses": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
}
if redis_url:
    redis_cache = {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": [redis_url],
        "KEY_PREFIX": os.getenv("REDIS_CACHE_KEY_PREFIX", "").strip() or "telegram-tron-bot:local",
    }
    redis_timeouts = {"socket_connect_timeout": 0.25, "socket_timeout": 0.25}
    CACHES["dashboard"] = {
        **redis_cache,
        "TIMEOUT": 10,
        "OPTIONS": {
            **redis_timeouts,
            "serializer": "botcore.services.dashboard.DashboardCacheSerializer",
        },
    }
    CACHES["tron_addresses"] = {
        **redis_cache,
        "VERSION": 1,
        "TIMEOUT": 60,
        "OPTIONS": {
            **redis_timeouts,
            "serializer": "botcore.tron.address_cache.MonitoredAddressSerializer",
        },
    }

DEFAULT_EXCEPTION_REPORTER_FILTER = "botcore.runtime_logging.django.ExceptionReporterFilter"

AUTH_PASSWORD_VALIDATORS = []
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SERIALIZATION_MODULES = {"transfer_json": "botcore.transfer_json"}

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["botcore.api.backoffice_permissions.BackofficeSessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["botcore.api.backoffice_permissions.BackofficePermission"],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_PAGINATION_CLASS": "botcore.api.pagination.StandardPagination",
    "PAGE_SIZE": 20,
}
