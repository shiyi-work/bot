"""Serve the currently installed Bot release and the stable operator routes."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from bot_deploy import releases
from bot_deploy.schema_lock import guard_requests
from bot_deploy.state import State, StateError
from django.conf import settings
from django.core.wsgi import get_wsgi_application
from django.urls import resolve
from whitenoise import WhiteNoise

if TYPE_CHECKING:
    from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment


# Vben 按扩展名分目录输出带 8 位哈希的资源，入口脚本单独放在 jse 下。
_ASSET_SUFFIXES = releases.FRONTEND_SUFFIXES - {".html", ".json", ".txt"}
_HASHED_STEM = re.compile(r"[\w@+-][\w.@+-]*-[\w-]{8}", re.ASCII)


def _previous_dist(root: Path, version: str) -> Path | None:
    if not releases.VERSION.fullmatch(version):
        return None
    folder = root.resolve() / "releases" / version
    dist = folder / "frontend-dist"
    marker = folder / ".installed.json"
    try:
        if not dist.is_dir() or dist.resolve() != dist or not stat.S_ISREG(marker.lstat().st_mode):
            return None
        installed = releases.Release(**json.loads(marker.read_bytes()))
        if (
            installed.version != version
            or not releases.REVISION.fullmatch(installed.revision)
            or not releases.SHA256.fullmatch(installed.manifest_sha256)
        ):
            return None
        releases._release_repository(version, installed.manifest_sha256)
    except (OSError, TypeError, ValueError, RecursionError, releases.ReleaseError):
        return None
    return dist


def _add_previous_assets(frontend: WhiteNoise, dist: Path) -> None:
    """仅在启动时补齐上一版已打开页面可能延迟加载的资源。"""
    for folder in dist.iterdir():
        suffix = ".js" if folder.name == "jse" else "." + folder.name
        if suffix not in _ASSET_SUFFIXES or folder.is_symlink() or not folder.is_dir():
            continue
        for file in folder.iterdir():
            if file.suffix != suffix or not _HASHED_STEM.fullmatch(file.stem):
                continue
            url = f"/{folder.name}/{file.name}"
            if url in frontend.files:
                continue
            info = file.lstat()
            if stat.S_ISREG(info.st_mode):
                # 不让 WhiteNoise 自动打开未登记的 .gz / .br 旁路文件。
                frontend.add_file_to_dictionary(url, str(file), stat_cache={str(file): info})


def create_application() -> WSGIApplication:
    settings.ROOT_URLCONF = "bot_deploy.operator"
    root = Path(os.environ.get("BOT_DEPLOY_ROOT", "/var/lib/bot"))
    django_app = guard_requests(get_wsgi_application(), root)
    # 在主进程预加载完整路由，避免两个工作进程第一次探测时同时导入业务依赖。
    # 此处只解析路由，各工作进程仍需自行执行真实的应用和数据库检查。
    resolve("/deployment-health/", urlconf=settings.ROOT_URLCONF)

    from django.contrib import admin

    frontend_app = WhiteNoise(
        django_app, root=Path(settings.BASE_DIR) / "frontend-dist", index_file=True, max_age=0,
    )
    version_ui = WhiteNoise(django_app, index_file=True, max_age=0)
    version_ui.add_files(Path("/opt/bot-version-ui"), prefix="/version-management/")
    admin_static = WhiteNoise(django_app, max_age=0)
    admin_static.add_files(Path(admin.__file__).parent / "static" / "admin", prefix="/static/admin/")
    previous_dist = _previous_dist(root, os.environ.get("BOT_PREVIOUS_RELEASE", ""))
    if previous_dist is not None:
        try:
            _add_previous_assets(frontend_app, previous_dist)
        except OSError as error:
            logging.getLogger(__name__).warning(
                "bot.previous_assets_unavailable error_type=%s 上一版静态资源读取失败，继续提供新版服务。",
                type(error).__name__,
            )
    state = State(root)

    def dispatch(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        path = environ["PATH_INFO"]
        method = environ["REQUEST_METHOD"]
        health_probe = path == "/deployment-health/" and method == "GET"
        if not health_probe:
            try:
                switching = state.journal() is not None
            except (StateError, OSError):
                switching = True
            if switching:
                start_response(
                    "503 Service Unavailable",
                    [
                        ("Content-Type", "text/plain; charset=utf-8"),
                        ("Retry-After", "2"),
                        ("Cache-Control", "no-store"),
                    ],
                )
                return [b"Bot is switching versions. Retry shortly.\n"]

        if path.startswith("/static/admin/"):
            return admin_static(environ, start_response)
        if path == "/version-management" or path.startswith("/version-management/"):
            return version_ui(environ, start_response)
        if path.strip("/").split("/", 1)[0] in {"operator", "api", "admin", "deployment-health"}:
            return django_app(environ, start_response)
        return frontend_app(environ, start_response)

    return dispatch


application = create_application()
