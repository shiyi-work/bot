"""用真实 WhiteNoise 验证切换时已打开页面的分块资源加载。"""

import json
import os
import runpy
import warnings
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.urls import resolve


@skipUnless(find_spec("whitenoise"), "静态站点测试需要托管镜像使用的 WhiteNoise。")
class AssetContinuityTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.previous = self.root / "releases/2.6.7/frontend-dist"
        self.current = self.root / "releases/2.6.8/frontend-dist"
        self.write(self.current, "index.html", b"new site")
        self.write(self.previous, "index.html", b"old site")
        self.marker = self.previous.parent / ".installed.json"
        self.identity = {"version": "2.6.7", "revision": "a" * 40, "manifest_sha256": "b" * 64}
        self.marker.write_text(json.dumps(self.identity))
        self.enterContext(override_settings(BASE_DIR=self.current.parent, ROOT_URLCONF="bot_deploy.operator"))
        self.django = Mock(side_effect=self.missing)

    @staticmethod
    def write(root, path, body):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(body)

    @staticmethod
    def missing(environ, start_response):
        start_response("404 Not Found", [])
        return [b"django"]

    def test_preload_resolves_health_route_without_dispatching_or_reading_database(self):
        with patch("django.urls.resolve", wraps=resolve) as lookup:
            self.build()
        lookup.assert_any_call("/deployment-health/", urlconf="bot_deploy.operator")
        self.django.assert_not_called()

    def build(self, previous="2.6.7"):
        with (
            patch.dict(os.environ, BOT_DEPLOY_ROOT=str(self.root), BOT_PREVIOUS_RELEASE=previous),
            patch("django.core.wsgi.get_wsgi_application", return_value=self.django),
            warnings.catch_warnings(),
        ):
            warnings.filterwarnings("ignore", message="No directory at: /opt/bot-version-ui/")
            return runpy.run_module("bot_deploy.web")["application"]

    def request(self, app, path, method="GET", **headers):
        respond = Mock()
        result = app({"REQUEST_METHOD": method, "PATH_INFO": path, **headers}, respond)
        if hasattr(result, "close"):
            self.addCleanup(result.close)
        respond.assert_called_once()
        return int(respond.call_args.args[0][:3]), b"".join(result)

    def test_current_release_wins_and_previous_hashed_assets_are_still_served(self):
        old_only = (
            "js/chunk-D4t-G7_z.js", "jse/index-index-Ca8_xa-z.js", "css/main-hRX4c3zt.css",
            "woff2/font-GF1fS0cA.woff2", "png/logo-Qc4F2gXV.png",
        )
        for path in (*old_only, "js/shared-abcdefgh.js"):
            self.write(self.previous, path, b"old asset")
        self.write(self.previous, old_only[0] + ".gz", b"bad")
        self.write(self.current, "js/shared-abcdefgh.js", b"new asset")
        self.write(self.root / "releases/2.6.6/frontend-dist", "js/older-abcdefgh.js", b"too old")
        app = self.build()
        self.assertEqual(self.request(app, "/"), (200, b"new site"))
        self.assertEqual(self.request(app, "/js/shared-abcdefgh.js"), (200, b"new asset"))
        for path in old_only:
            with self.subTest(path=path):
                self.assertEqual(self.request(app, "/" + path), (200, b"old asset"))
        self.assertEqual(self.request(app, "/" + old_only[0], "HEAD"), (200, b""))
        self.assertEqual(self.request(app, "/" + old_only[0], HTTP_ACCEPT_ENCODING="gzip"), (200, b"old asset"))
        self.assertEqual(self.request(app, "/" + old_only[0], "POST"), (405, b""))
        self.assertEqual(self.request(app, "/js/older-abcdefgh.js"), (404, b"django"))
        self.django.assert_called_once()

    def test_non_assets_and_reserved_routes_do_not_fall_back(self):
        paths = (
            "_app.config.js", "index-abcdefgh.html", "js/app.js", "js/config-abcdefgh.json",
            "js/app-abcdefgh.css", "api/a-abcdefgh.js", "admin/a-abcdefgh.js",
            "deployment-health/a-abcdefgh.js", "version-management/a-abcdefgh.js",
        )
        for path in paths:
            self.write(self.previous, path, b"never serve")
        app = self.build()
        for path in paths:
            with self.subTest(path=path):
                self.django.reset_mock()
                self.assertEqual(self.request(app, "/" + path), (404, b"django"))
                self.django.assert_called_once()

    def test_invalid_release_and_linked_assets_are_excluded(self):
        asset = "js/old-abcdefgh.js"
        self.write(self.previous, asset, b"old asset")
        for version in ("", "2.6.9", "../releases/2.6.7", str(self.previous.parent)):
            with self.subTest(version=version):
                self.assertEqual(self.request(self.build(version), "/" + asset), (404, b"django"))

        external = self.root / "outside"
        self.write(external, "style-abcdefgh.css", b"external")
        (self.previous / "css").symlink_to(external, target_is_directory=True)
        (self.previous / "js/link-abcdefgh.js").symlink_to(external / "style-abcdefgh.css")
        app = self.build()
        self.assertEqual(self.request(app, "/css/style-abcdefgh.css"), (404, b"django"))
        self.assertEqual(self.request(app, "/js/link-abcdefgh.js"), (404, b"django"))

    def test_only_complete_installations_with_matching_identity_are_used(self):
        self.write(self.previous, "js/old-abcdefgh.js", b"old asset")
        for marker in (
            "{", "{}", json.dumps({**self.identity, "version": "2.6.9"}),
            json.dumps({**self.identity, "revision": "broken"}),
            json.dumps({**self.identity, "manifest_sha256": "broken"}),
        ):
            with self.subTest(marker=marker):
                self.marker.write_text(marker)
                app = self.build()
                self.assertEqual(self.request(app, "/js/old-abcdefgh.js"), (404, b"django"))
                self.assertEqual(self.request(app, "/"), (200, b"new site"))
        self.marker.unlink()
        self.assertEqual(self.request(self.build(), "/js/old-abcdefgh.js"), (404, b"django"))
        self.write(self.root, "foreign-marker", json.dumps(self.identity).encode())
        self.marker.symlink_to(self.root / "foreign-marker")
        self.assertEqual(self.request(self.build(), "/js/old-abcdefgh.js"), (404, b"django"))

    def test_legacy_release_requires_pinned_manifest(self):
        from bot_deploy.releases import LEGACY_MANIFEST_SHA256

        path = self.root / "releases/2.6.6"
        self.write(path / "frontend-dist", "js/legacy-abcdefgh.js", b"legacy")
        marker = path / ".installed.json"
        identity = {**self.identity, "version": "2.6.6"}
        marker.write_text(json.dumps(identity))
        self.assertEqual(self.request(self.build("2.6.6"), "/js/legacy-abcdefgh.js"), (404, b"django"))
        marker.write_text(json.dumps({**identity, "manifest_sha256": LEGACY_MANIFEST_SHA256["2.6.6"]}))
        self.assertEqual(self.request(self.build("2.6.6"), "/js/legacy-abcdefgh.js"), (200, b"legacy"))

    def test_unavailable_previous_assets_do_not_prevent_serving_current_site(self):
        with patch.object(Path, "iterdir", side_effect=PermissionError("synthetic private path")), \
             self.assertLogs("bot_deploy.web", level="WARNING") as logs:
            app = self.build()
        self.assertNotIn("synthetic private path", str(logs.output))
        self.assertEqual(self.request(app, "/"), (200, b"new site"))

    def test_maintenance_precedes_previous_assets(self):
        self.write(self.previous, "js/old-abcdefgh.js", b"old asset")
        app = self.build()
        (self.root / "journal.json").write_text('{"job_id":"test"}')
        self.assertEqual(self.request(app, "/js/old-abcdefgh.js")[0], 503)
        self.django.assert_not_called()
