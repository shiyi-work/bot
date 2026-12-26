"""员工订阅资金授权、撤权、独立会话与并发停用。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import sleep
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, OperationalError, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from botcore.api.operator_access import (
    BACKOFFICE_GROUP_PERMISSIONS, BACKOFFICE_ROLE_PERMISSIONS, OPERATOR_GROUP, READ_ONLY_GROUP,
    SUBSCRIPTION_RESOLVE, SUBSCRIPTION_RESOLVER_GROUP, backoffice_user_capabilities, can_resolve_subscriptions,
)
from botcore.services.staff import save_staff


STAFF = "/api/staff/"
SESSION = "/api/backoffice/session/"
GRANT = "can_resolve_subscriptions"


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class SubscriptionGrantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("staff-owner")
        cls.employee = users.create_user("subscription-employee", is_staff=True, password="synthetic-staff-password")
        cls.employee.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        cls.group = Group.objects.get(name=SUBSCRIPTION_RESOLVER_GROUP)
        cls.url = f"{STAFF}{cls.employee.pk}/"

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(BOT_LOGIN_RATE_LIMIT_PATH=directory / "staff-login.sqlite3"))
        self.client = APIClient()
        self.client.force_login(self.admin)

    def change(self, **data):
        return self.client.patch(self.url, data, format="json")

    def test_separate_grant_never_inherits_extra_access(self):
        meta = self.client.get(STAFF, {"search": "no-match"}).json()
        self.assertIs(meta["can_manage_subscription_grants"], True)
        self.assertEqual(meta["results"], [])
        self.assertTrue(can_resolve_subscriptions(self.admin))
        self.assertFalse(can_resolve_subscriptions(self.employee))
        self.assertEqual(self.change(roles=list(BACKOFFICE_ROLE_PERMISSIONS)).status_code, 200)
        self.assertFalse(can_resolve_subscriptions(self.employee))
        self.assertEqual(self.change(roles=[SUBSCRIPTION_RESOLVER_GROUP]).status_code, 400)
        response = self.client.post(STAFF, {
            "username": "funds-only", "password": "synthetic-funds-password", GRANT: True,
        }, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertIs(response.json()[GRANT], True)
        self.assertEqual(response.json()["roles"], [])
        self.assertNotIn("password", response.json())
        user = get_user_model().objects.get(pk=response.json()["id"])
        self.assertEqual(backoffice_user_capabilities(user), {SUBSCRIPTION_RESOLVE})
        self.assertTrue(can_resolve_subscriptions(user, lock=True))
        self.client.force_login(user)
        self.assertEqual(self.client.get(STAFF).status_code, 403)
        self.assertEqual(self.change(**{GRANT: True}).status_code, 403)
        self.assertEqual(self.client.get("/api/network-controls/").status_code, 403)

    def test_grant_requires_csrf_and_is_unavailable_for_an_unnamed_account(self):
        admin = APIClient(enforce_csrf_checks=True)
        admin.force_login(self.admin)
        self.assertEqual(admin.patch(self.url, {GRANT: True}, format="json").status_code, 403)
        self.assertFalse(can_resolve_subscriptions(self.employee))
        admin.credentials(HTTP_X_CSRFTOKEN=admin.get(SESSION).json()["csrf_token"])
        get_user_model().objects.filter(pk=self.employee.pk).update(username="   ")
        self.assertEqual(admin.patch(self.url, {GRANT: True}, format="json").status_code, 400)
        self.assertEqual(admin.patch(self.url, {
            "username": "named-employee", GRANT: True,
        }, format="json").status_code, 200)

    def test_ordinary_role_changes_keep_other_groups_and_grant_until_explicit_revocation(self):
        extra = Group.objects.create(name="现有工作组")
        self.employee.groups.add(extra)
        session = APIClient()
        session.force_login(self.employee)
        self.assertNotIn(SUBSCRIPTION_RESOLVE, session.get(SESSION).json()["capabilities"])
        self.assertIs(self.change(**{GRANT: True}).json()[GRANT], True)
        self.assertIn(SUBSCRIPTION_RESOLVE, session.get(SESSION).json()["capabilities"])
        self.assertIs(self.change(**{GRANT: True}).json()[GRANT], True)
        self.assertEqual(LogEntry.objects.count(), 1)
        result = self.change(roles=[OPERATOR_GROUP], name="操作员").json()
        self.assertEqual(result["roles"], [OPERATOR_GROUP])
        self.assertIs(result[GRANT], True)
        self.assertIs(self.change(**{GRANT: False}).json()[GRANT], False)
        self.assertCountEqual(self.employee.groups.values_list("name", flat=True), [extra.name, OPERATOR_GROUP])
        snapshot = session.get(SESSION).json()
        self.assertNotIn(SUBSCRIPTION_RESOLVE, snapshot["capabilities"])
        self.assertIn("bots.operate", snapshot["capabilities"])
        entries = LogEntry.objects.filter(user=self.admin, object_id=str(self.employee.pk))
        self.assertEqual(entries.filter(change_message__contains="授予全局订阅资金处理权限").count(), 1)
        self.assertEqual(entries.filter(change_message__contains="撤销全局订阅资金处理权限").count(), 1)

    def test_disable_blocks_existing_session_and_allows_explicit_removal(self):
        self.employee.groups.add(self.group)
        session = APIClient()
        session.force_login(self.employee)
        self.assertIn(SUBSCRIPTION_RESOLVE, session.get(SESSION).json()["capabilities"])
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(session.get(SESSION).json()["authenticated"])
        self.assertEqual(APIClient().post(SESSION, {
            "username": self.employee.username, "password": "synthetic-staff-password",
        }, format="json").status_code, 403)
        self.assertIs(self.client.get(self.url).json()[GRANT], True)
        self.assertEqual(self.change(**{GRANT: False, "roles": []}).status_code, 200)
        self.assertEqual(self.change(**{GRANT: True}).status_code, 400)
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)
        self.assertFalse(self.employee.groups.exists())

    def test_wrong_types_or_invalid_authority_do_not_grant_access(self):
        for invalid in (1, "false", None):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.change(**{GRANT: invalid}).status_code, 400)
        self.assertEqual(self.client.patch(f"{STAFF}{self.admin.pk}/", {GRANT: False}, format="json").status_code, 400)
        marker = self.group.permissions.get(codename=BACKOFFICE_GROUP_PERMISSIONS[self.group.name])
        self.employee.user_permissions.add(marker)
        self.assertFalse(can_resolve_subscriptions(self.employee))
        self.group.permissions.remove(marker)
        self.assertEqual(self.change(**{GRANT: True, "name": "应回滚"}).status_code, 400)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.first_name, "")
        self.employee.groups.add(self.group)
        self.assertFalse(can_resolve_subscriptions(self.employee))
        self.group.permissions.add(marker)
        for attr, value in (("is_staff", False), ("is_active", False), ("username", "  ")):
            with self.subTest(attr=attr):
                self.employee.refresh_from_db()
                setattr(self.employee, attr, value)
                self.assertFalse(can_resolve_subscriptions(self.employee))

    @override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_local_access_cannot_grant_or_take_over_funds_employee(self):
        local = APIClient(enforce_csrf_checks=True)
        session = local.get(SESSION).json()
        self.assertNotIn(SUBSCRIPTION_RESOLVE, session["capabilities"])
        local.credentials(HTTP_X_CSRFTOKEN=session["csrf_token"])
        self.assertIs(local.get(STAFF).json()["can_manage_subscription_grants"], False)
        self.assertEqual(local.patch(self.url, {GRANT: True}, format="json").status_code, 403)
        self.assertEqual(local.post(STAFF, {
            "username": "local-funds", "password": "synthetic-new-password", GRANT: True,
        }, format="json").status_code, 403)
        self.assertFalse(get_user_model().objects.filter(username="local-funds").exists())
        self.employee.groups.add(self.group)
        for data in ({GRANT: False}, {"password": "synthetic-replacement"}, {"roles": []}, {"is_active": False}):
            with self.subTest(field=next(iter(data))):
                self.assertEqual(local.patch(self.url, data, format="json").status_code, 403)
        self.assertEqual(local.put(self.url, {"username": "changed"}, format="json").status_code, 403)
        self.assertEqual(local.delete(self.url).status_code, 403)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password("synthetic-staff-password"))
        self.assertTrue(can_resolve_subscriptions(self.employee))
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertEqual(local.patch(self.url, {"is_active": True}, format="json").status_code, 403)

    def test_audit_failure_rolls_back_password_roles_and_grant(self):
        with patch.object(LogEntry.objects, "log_actions", side_effect=DatabaseError):
            result = self.change(**{GRANT: True, "password": "synthetic-replacement", "roles": []})
        self.assertEqual(result.status_code, 503)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password("synthetic-staff-password"))
        self.assertEqual(self.employee.groups.get().name, READ_ONLY_GROUP)
        self.assertFalse(can_resolve_subscriptions(self.employee))

    def test_password_rotation_only_invalidates_affected_session(self):
        other = get_user_model().objects.create_user("other-employee", is_staff=True)
        other.groups.add(self.group)
        first, second = APIClient(), APIClient()
        first.force_login(self.employee)
        second.force_login(other)
        self.assertEqual(self.change(password="synthetic-replacement").status_code, 200)
        self.assertFalse(first.get(SESSION).json()["authenticated"])
        for password, expected in (("synthetic-staff-password", 403), ("synthetic-replacement", 200)):
            with self.subTest(expected=expected):
                response = first.post(SESSION, {
                    "username": self.employee.username, "password": password,
                }, format="json")
                self.assertEqual(response.status_code, expected)
        self.assertIn(SUBSCRIPTION_RESOLVE, second.get(SESSION).json()["capabilities"])
        log = LogEntry.objects.get(user=self.admin, object_id=str(self.employee.pk))
        self.assertIn("修改密码", log.change_message)
        self.assertNotIn("synthetic", log.change_message)

    @override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=False)
    def test_rechecks_grant_and_actor_after_request_authorization(self):
        def grant_before_write(**kwargs):
            self.employee.groups.add(self.group)
            return save_staff(**kwargs)

        with patch("botcore.api.staff.save_staff", side_effect=grant_before_write):
            response = APIClient().patch(self.url, {"password": "synthetic-replacement"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password("synthetic-staff-password"))
        get_user_model().objects.filter(pk=self.admin.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            save_staff(operator=self.admin, local_access=False, target_id=self.employee.pk, changes={GRANT: False})
        self.assertTrue(can_resolve_subscriptions(self.employee))


class StaffAccountConcurrencyTests(TransactionTestCase):
    def test_two_superusers_cannot_disable_each_other(self):
        admins = [get_user_model().objects.create_superuser(f"concurrent-admin-{n}") for n in (0, 1)]
        barrier = Barrier(2, timeout=15)

        def disable(index):
            try:
                barrier.wait()
                for attempt in range(20):
                    try:
                        save_staff(
                            operator=admins[index], local_access=False,
                            target_id=admins[1 - index].pk, changes={"is_active": False},
                        )
                        return "done"
                    except PermissionDenied:
                        return "denied"
                    except OperationalError as exc:
                        if connection.vendor != "sqlite" or "locked" not in str(exc) or attempt == 19:
                            raise
                        sleep(0.05)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(disable, (0, 1)), ["done", "denied"])
        self.assertEqual(get_user_model().objects.filter(is_active=True, is_staff=True, is_superuser=True).count(), 1)
        self.assertEqual(LogEntry.objects.count(), 1)
