"""本机启动器专用的调试超管与常规登录隔离。"""

import gc
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.db import ConnectionHandler, InterfaceError, OperationalError, connection
from django.test import Client, RequestFactory, TestCase, override_settings

from botcore.api.operator_access import READ_ONLY_GROUP, backoffice_user_capabilities, is_local_backoffice_request
from scripts.local_debug import DebugAdminMiddleware


SESSION = "/api/backoffice/session/"
LOCAL = {"HTTP_HOST": "127.0.0.1:2000", "REMOTE_ADDR": "127.0.0.1"}
DEBUG_MIDDLEWARE = [*settings.MIDDLEWARE, "scripts.local_debug.DebugAdminMiddleware"]


@override_settings(
    BOT_BACKOFFICE_REQUIRE_AUTH=False, DEBUG=True, BOT_LOCAL_SUPPORT_SETTINGS=True, DJANGO_ENV="",
    ALLOWED_HOSTS=["127.0.0.1", "[::1]", "other.example.test", "testserver"],
    MIDDLEWARE=DEBUG_MIDDLEWARE,
)
class LocalDebugAdminTests(TestCase):
    def setUp(self):
        # 本组默认模拟开发启动器。生产和托管拒绝场景由各自的用例单独开启。
        env = self.enterContext(patch.dict("os.environ", DJANGO_ENV=""))
        env.pop("BOT_DEPLOY_ROOT", None)
        self.browser = Client(enforce_csrf_checks=True, **LOCAL)
        if connection.vendor == "mysql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT @@server_uuid, DATABASE()")
                server, schema = cursor.fetchone()
            self.enterContext(patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID=f"{server}/{schema}"))

    def test_debug_operator_is_named_and_cannot_sign_in_or_modify_its_own_record(self):
        state = self.browser.get(SESSION).json()
        self.assertTrue(state["local_debug_admin"])
        self.assertTrue(state["authenticated"])
        self.assertFalse(state["local_access"])
        user = get_user_model().objects.get(pk=state["user"]["id"])
        self.assertTrue(user.is_staff and user.is_active and user.is_superuser)
        self.assertFalse(user.has_usable_password())
        self.assertNotIn(settings.SESSION_COOKIE_NAME, self.browser.cookies)
        self.assertCountEqual(state["capabilities"], backoffice_user_capabilities(user))
        self.assertIn("commerce.subscriptions.resolve", state["capabilities"])
        self.assertIn("broadcasts.manage", state["capabilities"])
        self.assertTrue(state["can_manage_network_options"])
        self.assertEqual(self.browser.get("/api/commerce/services/").status_code, 200)
        again = Client(**LOCAL).get(SESSION).json()
        self.assertEqual(again["user"], state["user"])
        self.assertEqual(get_user_model().objects.count(), 1)
        staff = self.browser.get("/api/staff/").json()
        self.assertTrue(staff["can_manage_subscription_grants"])
        self.assertFalse(staff["has_active_superuser"])
        self.assertTrue(staff["results"][0]["is_debug_operator"])
        response = self.browser.patch(
            f"/api/staff/{user.pk}/", {"password": "synthetic-disabled-change"},
            content_type="application/json", HTTP_X_CSRFTOKEN=state["csrf_token"],
        )
        self.assertEqual(response.status_code, 403)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())

    def test_permission_writes_require_csrf_and_audit_the_debug_operator(self):
        target = get_user_model().objects.create_user("local-staff", is_staff=True)
        path = f"/api/staff/{target.pk}/"
        state = self.browser.get(SESSION).json()
        payload = {"can_resolve_subscriptions": True}
        self.assertEqual(self.browser.patch(path, payload, content_type="application/json").status_code, 403)
        write = {"content_type": "application/json", "HTTP_X_CSRFTOKEN": state["csrf_token"]}
        self.assertEqual(self.browser.patch(path, payload, HTTP_ORIGIN="https://other.example.test", **write).status_code, 403)
        self.assertFalse(target.groups.exists())
        self.assertEqual(self.browser.patch(path, payload, **write).status_code, 200)
        self.assertIn("commerce.subscriptions.resolve", backoffice_user_capabilities(target))
        self.assertEqual(str(LogEntry.objects.get(object_id=str(target.pk)).user_id), state["user"]["id"])
        owner = get_user_model().objects.create_superuser("local-owner")
        self.assertEqual(self.browser.delete(f"/api/staff/{owner.pk}/", **write).status_code, 400)
        owner.refresh_from_db()
        self.assertTrue(owner.is_active)

    def test_identity_is_request_scoped_and_never_overrides_an_employee_session(self):
        self.assertTrue(self.browser.get(SESSION, HTTP_HOST="[::1]:2000", REMOTE_ADDR="::1").json()["local_debug_admin"])
        for attrs in (
            {"HTTP_X_FORWARDED_FOR": "127.0.0.1"}, {"HTTP_FORWARDED": "for=127.0.0.1"},
            {"HTTP_VIA": "1.1 proxy"}, {"REMOTE_ADDR": "192.0.2.5"}, {"HTTP_HOST": "other.example.test"},
        ):
            with self.subTest(attrs=attrs):
                self.assertFalse(self.browser.get(SESSION, **attrs).json()["authenticated"])
                self.assertEqual(self.browser.get("/api/staff/", **attrs).status_code, 401)
        self.assertFalse(self.client.get(SESSION).json()["authenticated"])
        self.assertEqual(self.browser.get("/admin/").status_code, 302)
        reader = get_user_model().objects.create_user("local-reader", is_staff=True)
        reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        self.browser.force_login(reader)
        state = self.browser.get(SESSION).json()
        self.assertEqual(state["user"]["id"], str(reader.pk))
        self.assertFalse(state.get("local_debug_admin"))
        self.assertNotIn("staff.manage", state["capabilities"])
        self.assertEqual(self.browser.get("/api/staff/").status_code, 403)
        support = self.browser.get("/api/private-support/session/").json()
        self.assertFalse(support["local_access"] or support["authenticated"])
        self.assertEqual(self.browser.get("/api/private-support/bots/1/settings/").status_code, 403)
        reader.is_active = False
        reader.save()
        self.assertFalse(self.browser.get(SESSION).json()["authenticated"])
        self.browser.cookies[settings.SESSION_COOKIE_NAME] = "expired"
        self.assertFalse(self.browser.get(SESSION).json()["authenticated"])

    def test_disabled_or_replaced_operator_does_not_gain_privileges(self):
        state = self.browser.get(SESSION).json()
        users = get_user_model().objects
        users.filter(pk=state["user"]["id"]).update(is_active=False)
        self.assertNotEqual(self.browser.get("/api/commerce/services/").status_code, 200)
        self.assertFalse(Client(**LOCAL).get(SESSION).json()["authenticated"])
        self.assertFalse(users.get().is_active)

    def test_stale_session_does_not_fall_back_to_anonymous_local_privileges(self):
        reader = get_user_model().objects.create_user("old-reader", is_staff=True)
        reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        self.browser.force_login(reader)
        old_cookie = self.browser.cookies[settings.SESSION_COOKIE_NAME].value
        self.browser.logout()
        for cookie in (old_cookie, "expired"):
            with self.subTest(revoked=cookie == old_cookie):
                self.browser.cookies[settings.SESSION_COOKIE_NAME] = cookie
                state = self.browser.get(SESSION).json()
                self.assertFalse(state["authenticated"] or state["local_access"])
                self.assertEqual(state["capabilities"], [])
                # 模拟客户端保留失效会话时的并行请求，避免依赖响应清理 Cookie 的先后顺序。
                self.browser.cookies[settings.SESSION_COOKIE_NAME] = cookie
                self.assertEqual(self.browser.get("/api/staff/").status_code, 401)
        del self.browser.cookies[settings.SESSION_COOKIE_NAME]
        self.assertTrue(self.browser.get(SESSION).json()["local_debug_admin"])

    def test_no_auto_promotion_or_creation_outside_debug_launcher(self):
        for changes in (
            {"DEBUG": False}, {"BOT_LOCAL_SUPPORT_SETTINGS": False}, {"BOT_BACKOFFICE_REQUIRE_AUTH": True},
            {"DJANGO_ENV": "production"}, {"MIDDLEWARE": settings.MIDDLEWARE[:-1]},
        ):
            with self.subTest(changes=changes), override_settings(**changes):
                self.assertFalse(Client(**LOCAL).get(SESSION).json()["authenticated"])
                self.assertFalse(get_user_model().objects.exists())

    def test_existing_account_with_reserved_name_is_not_adopted(self):
        person = get_user_model().objects.create_user("bot-local-debug", is_staff=True)
        self.assertFalse(self.browser.get(SESSION).json()["authenticated"])
        person.refresh_from_db()
        self.assertFalse(person.is_superuser)
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_bootstrap_database_error_blocks_debug_access_but_keeps_staff_login_available(self):
        reader = get_user_model().objects.create_user("local-reader", password="synthetic-reader", is_staff=True)
        reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        with (
            patch("scripts.local_debug._local_database", return_value=True),
            patch.object(get_user_model().objects, "get_or_create", side_effect=OperationalError("private-db-detail")),
            self.assertLogs("scripts.local_debug", level="ERROR") as captured,
        ):
            state = self.browser.get(SESSION).json()
        self.assertNotIn("private-db-detail", " ".join(captured.output))
        self.assertFalse(state["authenticated"] or state["local_access"] or state.get("local_debug_admin"))
        self.assertEqual(self.browser.get("/api/staff/").status_code, 401)
        self.assertFalse(get_user_model().objects.filter(username="bot-local-debug").exists())
        login = self.browser.post(
            SESSION, {"username": reader.username, "password": "synthetic-reader"},
            content_type="application/json", HTTP_X_CSRFTOKEN=state["csrf_token"],
        )
        self.assertEqual(login.status_code, 200)
        state = self.browser.get(SESSION).json()
        self.assertEqual(state["user"]["id"], str(reader.pk))
        self.assertFalse(state.get("local_debug_admin"))
        self.assertNotIn("staff.manage", state["capabilities"])
        self.assertEqual(self.browser.get("/api/staff/").status_code, 403)
        self.assertTrue(Client(**LOCAL).get(SESSION).json()["local_debug_admin"])

    def test_connection_failure_during_development_database_check_leaves_identity_unbound(self):
        with patch.object(connection, "cursor", side_effect=InterfaceError("private-connection-detail")):
            middleware = DebugAdminMiddleware(lambda request: request)
        self.assertIsNone(middleware.actor_id)
        self.assertFalse(get_user_model().objects.exists())

    def test_connection_failure_during_debug_identity_creation_does_not_grant_local_access(self):
        with (
            patch.object(get_user_model().objects, "get_or_create", side_effect=InterfaceError("private-detail")),
            self.assertLogs("scripts.local_debug", level="ERROR") as captured,
        ):
            state = self.browser.get(SESSION).json()
        self.assertNotIn("private-detail", " ".join(captured.output))
        self.assertEqual(state["capabilities"], [])
        self.assertFalse(state["authenticated"] or state["local_access"])
        self.assertEqual(self.browser.get("/api/staff/").status_code, 401)

    def test_connection_failure_reading_bound_operator_is_temporary_and_redacted(self):
        initial = self.browser.get(SESSION).json()
        self.assertTrue(initial["local_debug_admin"])
        with patch.object(get_user_model().objects, "get", side_effect=InterfaceError("private-detail")):
            response = self.browser.get(SESSION)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"private-detail", response.content)
        self.assertEqual(self.browser.get(SESSION).json()["user"]["id"], initial["user"]["id"])

    def test_already_authenticated_request_without_cookie_keeps_its_employee(self):
        employee = get_user_model().objects.create_user("local-operator", is_staff=True)
        request = RequestFactory().get(SESSION, **LOCAL)
        request.session = {}
        request.user = employee
        self.assertFalse(request.COOKIES)
        self.assertFalse(is_local_backoffice_request(request))
        middleware = DebugAdminMiddleware(lambda current: current.user)
        self.assertIs(middleware(request), employee)
        self.assertFalse(hasattr(request, "_bot_debug_actor_id"))

    def test_unbound_process_requires_restart_even_after_debug_identity_is_restored(self):
        actor = get_user_model().objects.get(pk=self.browser.get(SESSION).json()["user"]["id"])
        original = actor.password
        actor.set_unusable_password()
        actor.save(update_fields=["password"])
        unbound = Client(**LOCAL)
        self.assertFalse(unbound.get(SESSION).json()["authenticated"])
        actor.refresh_from_db()
        self.assertNotEqual(actor.password, original)

        # 只恢复隔离库的夹具。未绑定的中间件不能在运行期间自动接管同名账号。
        actor.password = original
        actor.save(update_fields=["password"])
        self.assertFalse(unbound.get(SESSION).json()["authenticated"])
        restarted = Client(**LOCAL).get(SESSION).json()
        self.assertTrue(restarted["local_debug_admin"])
        self.assertEqual(restarted["user"]["id"], str(actor.pk))

    def test_deployment_and_nonlocal_database_do_not_bootstrap_an_operator(self):
        with patch.dict("os.environ", BOT_DEPLOY_ROOT="/synthetic"):
            self.assertFalse(Client(**LOCAL).get(SESSION).json()["authenticated"])
        self.assertFalse(get_user_model().objects.exists())

    def test_registered_mysql_requires_localhost_or_a_numeric_loopback_host(self):
        from scripts.local_debug import _registered_mysql

        with (
            patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID="dev/db"),
            patch("scripts.local_debug.connection") as db,
            patch("socket.getaddrinfo") as resolve,
        ):
            db.vendor = "mysql"
            for host in ("localhost", "127.0.0.1", "127.0.0.42", "::1"):
                db.settings_dict = {"HOST": host}
                self.assertTrue(_registered_mysql(), host)
            for host in ("db", "localhost.example.test", "", "192.0.2.1", "2001:db8::1"):
                db.settings_dict = {"HOST": host}
                self.assertFalse(_registered_mysql(), host)
                self.assertIsNone(DebugAdminMiddleware(lambda request: request).actor_id)
            db.copy.assert_not_called()
            resolve.assert_not_called()

    def test_same_mysql_uuid_and_schema_cannot_replace_the_bound_instance(self):
        from scripts.local_debug import _local_database

        instance = Mock(owner_id=17)
        instance.check_owner.return_value = True
        instance.name = "test-binding"
        with (
            patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID="same-db/dev"),
            patch("scripts.local_debug.connection") as db,
        ):
            db.vendor = "mysql"
            db.settings_dict = {"HOST": "127.0.0.1", "NAME": "dev"}
            cursor = db.cursor.return_value.__enter__.return_value
            for owner, allowed in ((17, True), (None, False), (18, False)):
                with self.subTest(owner=owner):
                    cursor.fetchone.return_value = ("same-db", "dev", owner)
                    self.assertIs(_local_database(instance), allowed)
                    self.assertIn("IS_USED_LOCK", cursor.execute.call_args.args[0])
                    self.assertEqual(cursor.execute.call_args.args[1], [instance.name])
            db.settings_dict["HOST"] = "192.0.2.1"
            self.assertFalse(_local_database(instance))
            instance.check_owner.assert_called_once_with()

    def test_successful_mysql_binding_has_an_exit_hook_and_closes_when_middleware_is_released(self):
        with (
            patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID="same-db/dev"),
            patch("scripts.local_debug.connection") as db,
        ):
            db.vendor = "mysql"
            db.settings_dict = {"HOST": "127.0.0.1", "NAME": "dev"}
            owner = db.copy.return_value
            owner.cursor.return_value.__enter__.return_value.fetchone.return_value = (1, 17)
            owner.connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (17, 17)
            db.cursor.return_value.__enter__.return_value.fetchone.return_value = ("same-db", "dev", 17)
            middleware = DebugAdminMiddleware(lambda request: request)
            self.assertIsNotNone(middleware.actor_id)
            cleanup = middleware.mysql_instance.close
            self.assertTrue(cleanup.alive and cleanup.atexit)
            owner.close.assert_not_called()
            del middleware
            gc.collect()
            self.assertFalse(cleanup.alive)
            owner.close.assert_called_once_with()

    def test_mysql_owner_check_never_reconnects_or_reacquires_a_lost_lock(self):
        from scripts.local_debug import _MySQLInstance

        for result in ((18, 17), (17, None), InterfaceError("disconnected")):
            with self.subTest(result=result), patch("scripts.local_debug.connection") as db:
                owner = db.copy.return_value
                startup = owner.cursor.return_value.__enter__.return_value
                startup.fetchone.return_value = (1, 17)
                instance = _MySQLInstance()
                cursor = owner.connection.cursor.return_value.__enter__.return_value
                cursor.fetchone.side_effect = [result]
                self.assertFalse(instance.check_owner())
                self.assertFalse(instance.check_owner())
                startup.execute.assert_called_once_with("SELECT GET_LOCK(%s, 0), CONNECTION_ID()", [instance.name])
                cursor.execute.assert_called_once_with("SELECT CONNECTION_ID(), IS_USED_LOCK(%s)", [instance.name])
                owner.cursor.assert_called_once_with()
                owner.close.assert_called_once_with()

    def test_mysql_close_error_does_not_break_normal_login_or_log_connection_details(self):
        with (
            patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID="same-db/dev"),
            patch("scripts.local_debug.connection") as db,
            self.assertLogs("scripts.local_debug", level="WARNING") as messages,
        ):
            db.vendor = "mysql"
            db.settings_dict = {"HOST": "127.0.0.1", "NAME": "dev"}
            owner = db.copy.return_value
            owner.cursor.return_value.__enter__.return_value.fetchone.return_value = (1, 17)
            owner.close.side_effect = InterfaceError("synthetic-connection-details")
            db.cursor.return_value.__enter__.return_value.fetchone.return_value = ("different", "dev", None)
            middleware = DebugAdminMiddleware(lambda request: request)
            self.assertIsNone(middleware.actor_id)
            middleware.mysql_instance.close()
            owner.close.assert_called_once_with()
            request = RequestFactory().get("/admin/login/")
            self.assertIs(middleware(request), request)
        self.assertNotIn("synthetic-connection-details", str(messages.output))

    @skipUnless(connection.vendor == "mysql", "需要两个独立的 MySQL 会话")
    def test_active_mysql_debug_requests_keep_only_the_original_session_alive(self):
        owner = connection.copy()
        self.addCleanup(owner.close)
        with owner.cursor() as cursor:
            cursor.execute("SET SESSION wait_timeout = 3")
            cursor.execute("SELECT CONNECTION_ID()")
            original = cursor.fetchone()[0]
        with patch.object(connection, "copy", return_value=owner):
            middleware = DebugAdminMiddleware(lambda request: request)
        self.addCleanup(middleware.mysql_instance.close)
        self.assertEqual(middleware.mysql_instance.owner_id, original)
        self.assertIsNotNone(middleware.actor_id)

        def visit():
            request = RequestFactory().get(SESSION, **LOCAL)
            request.session = {}
            request.user = AnonymousUser()
            return middleware(request)

        # 只缩短持锁会话的空闲期限。持续访问超过一个期限，随后模拟该会话断开。
        deadline = monotonic() + 4
        with patch.object(owner, "connect", wraps=owner.connect) as reconnect:
            while True:
                request = visit()
                self.assertEqual(getattr(request, "_bot_debug_actor_id", None), middleware.actor_id)
                if monotonic() >= deadline:
                    break
                sleep(0.25)
            owner.close()
            for _ in range(2):
                request = visit()
                self.assertTrue(request._bot_local_identity_blocked)
                self.assertFalse(hasattr(request, "_bot_debug_actor_id"))
            reconnect.assert_not_called()

    @skipUnless(connection.vendor == "mysql", "需要两个独立的 MySQL 会话")
    def test_mysql_binding_loss_blocks_the_existing_middleware(self):
        middleware = DebugAdminMiddleware(lambda request: request)
        self.assertIsNotNone(middleware.actor_id)
        binding = middleware.mysql_instance
        self.addCleanup(binding.close)
        with connection.cursor() as cursor:
            cursor.execute("SELECT IS_USED_LOCK(%s), CONNECTION_ID()", [binding.name])
            owner, current = cursor.fetchone()
            self.assertEqual(owner, binding.owner_id)
            self.assertNotEqual(owner, current)
        binding.close()
        # 客户端关闭返回时，服务端可能仍在释放会话持有的锁。
        deadline = monotonic() + 5
        with connection.cursor() as cursor:
            while True:
                cursor.execute("SELECT IS_USED_LOCK(%s)", [binding.name])
                if cursor.fetchone()[0] is None:
                    break
                if monotonic() >= deadline:
                    self.fail("MySQL 会话关闭后命名锁未释放")
                sleep(0.02)
        for _ in range(2):
            request = RequestFactory().get(SESSION, **LOCAL)
            request.session = {}
            request.user = AnonymousUser()
            middleware(request)
            self.assertTrue(request._bot_local_identity_blocked)
            self.assertFalse(hasattr(request, "_bot_debug_actor_id"))

    def test_sqlite_debug_binding_survives_reconnect_but_rejects_replacement(self):
        from botcore.services.staff import DEBUG_OPERATOR_MARKER, DEBUG_OPERATOR_NAME

        project = Path(self.enterContext(TemporaryDirectory())).resolve()
        database = project / "db.sqlite3"
        replacement = project / "replacement.sqlite3"
        database.touch()
        replacement.touch()
        databases = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": database}})
        self.addCleanup(databases.close_all)
        db = databases["default"]
        self.enterContext(override_settings(BASE_DIR=project))
        self.enterContext(patch("scripts.local_debug.connection", db))

        # 两份文件均无表。仅用未保存的合成对象模拟启动绑定和员工查询。
        actor = get_user_model()(
            pk=17, username=DEBUG_OPERATOR_NAME, password=DEBUG_OPERATOR_MARKER,
            is_active=True, is_staff=True, is_superuser=True,
        )
        model = self.enterContext(patch("scripts.local_debug.get_user_model"))
        employees = model.return_value.objects
        employees.get_or_create.return_value = (actor, False)
        employees.get.return_value = actor
        db.ensure_connection()
        middleware = DebugAdminMiddleware(lambda request: request)
        self.assertEqual(middleware.actor_id, actor.pk)

        def visit():
            db.close()
            db.ensure_connection()
            request = RequestFactory().get(SESSION, **LOCAL)
            request.session = {}
            request.user = AnonymousUser()
            return middleware(request)

        self.assertEqual(visit()._bot_debug_actor_id, actor.pk)
        employees.get_or_create.assert_called_once()
        employees.get.assert_called_once_with(pk=actor.pk)

        def replace_during_lookup(*, pk):
            self.assertEqual(pk, actor.pk)
            db.close()
            replacement.replace(database)
            return actor

        def assert_blocked(request):
            self.assertTrue(getattr(request, "_bot_local_identity_blocked", False))
            self.assertFalse(request.user.is_authenticated)
            self.assertFalse(hasattr(request, "_bot_debug_actor_id"))
            self.assertFalse(is_local_backoffice_request(request))

        employees.get.side_effect = replace_during_lookup
        assert_blocked(visit())
        employees.reset_mock()
        employees.get.side_effect = None
        # 相同员工数据不能使后面的请求在新文件上自动重绑。
        for _ in range(2):
            assert_blocked(visit())
        self.assertEqual(employees.mock_calls, [])

    def test_sqlite_only_accepts_the_project_file_and_rejects_links_and_external_paths(self):
        from scripts.local_debug import _local_database

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        project = root / "project"
        project.mkdir()
        database = project / "db.sqlite3"
        other = root / "shared.sqlite3"
        other.touch()

        def check(path, expected):
            databases = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": path}})
            try:
                with override_settings(BASE_DIR=project), patch("scripts.local_debug.connection", databases["default"]):
                    info = path.stat() if path.exists() else None
                    identity = (info.st_dev, info.st_ino) if info else (0, 0)
                    self.assertEqual(_local_database(sqlite_identity=identity), expected)
                    if not expected:
                        state = Client(**LOCAL).get(SESSION).json()
                        self.assertEqual(state["capabilities"], [])
                        self.assertFalse(get_user_model().objects.exists())
            finally:
                databases.close_all()

        check(database, False)
        self.assertFalse(database.exists())
        database.touch()
        check(database, True)
        check(other, False)
        database.unlink()
        database.symlink_to(other)
        check(database, False)
        database.unlink()
        database.hardlink_to(other)
        check(database, False)

    @skipUnless(connection.vendor == "mysql", "使用 MySQL 实例核对服务标识和当前库")
    def test_loopback_mysql_requires_matching_server_and_schema_even_after_startup(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid, DATABASE()")
            server, schema = cursor.fetchone()
        for identity in ("", f"{server}/another_schema", f"00000000-0000-0000-0000-000000000000/{schema}"):
            with patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID=identity):
                browser = Client(**LOCAL)
                self.assertEqual(browser.get(SESSION).json()["capabilities"], [])
                self.assertEqual(browser.get("/api/staff/").status_code, 401)
                self.assertFalse(get_user_model().objects.exists())
        self.assertTrue(self.browser.get(SESSION).json()["local_debug_admin"])
        with patch.dict("os.environ", BOT_LOCAL_DEBUG_MYSQL_ID=""):
            self.assertEqual(self.browser.get(SESSION).json()["capabilities"], [])

    def test_login_switches_to_staff_and_logout_does_not_issue_a_debug_cookie(self):
        user = get_user_model().objects.create_user("debug-reader", password="synthetic-reader", is_staff=True)
        user.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        initial = self.browser.get(SESSION).json()
        signed_in = self.browser.post(
            SESSION, {"username": "debug-reader", "password": "synthetic-reader"},
            content_type="application/json", HTTP_X_CSRFTOKEN=initial["csrf_token"],
        ).json()
        self.assertEqual(signed_in["user"]["id"], str(user.pk))
        self.assertFalse(signed_in.get("local_debug_admin"))
        self.assertEqual(self.browser.get("/api/staff/").status_code, 403)
        self.assertEqual(self.browser.delete(SESSION, HTTP_X_CSRFTOKEN=signed_in["csrf_token"]).status_code, 200)
        self.assertFalse(self.browser.cookies[settings.SESSION_COOKIE_NAME].value)
        del self.browser.cookies[settings.SESSION_COOKIE_NAME]
        self.assertEqual(self.browser.get(SESSION).json()["user"], initial["user"])
