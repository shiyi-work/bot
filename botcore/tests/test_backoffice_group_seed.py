from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from botcore.api.operator_access import (
    BACKOFFICE_GROUP_PERMISSIONS,
    BACKOFFICE_ROLE_PERMISSIONS,
    COMMERCE_REVIEWER_GROUP,
    SUBSCRIPTION_RESOLVER_GROUP,
    backoffice_user_capabilities,
    can_resolve_subscriptions,
    can_review_commerce,
)


class BackofficeGroupSeedTests(TransactionTestCase):
    def test_migrate_initializes_groups_without_changing_history_or_existing_memberships(self):
        role_names = tuple(BACKOFFICE_GROUP_PERMISSIONS)
        reviewer_group = Group.objects.get(name=COMMERCE_REVIEWER_GROUP)
        unrelated_group = Group.objects.create(name="现有工作组")
        reviewer = get_user_model().objects.create_user(username="existing-reviewer", is_staff=True)
        reviewer.groups.add(reviewer_group, unrelated_group)
        recorder = MigrationRecorder(connection)
        applied = recorder.applied_migrations()

        for _ in range(2):
            call_command("migrate", interactive=False, verbosity=0)
            self.assertCountEqual(Group.objects.filter(name__in=role_names).values_list("name", flat=True), role_names)
            self.assertEqual(Group.objects.get(name=COMMERCE_REVIEWER_GROUP).pk, reviewer_group.pk)
            self.assertCountEqual(
                reviewer.groups.values_list("name", flat=True), [COMMERCE_REVIEWER_GROUP, "现有工作组"],
            )
            self.assertEqual(
                dict(Group.objects.filter(name__in=role_names).values_list("name", "permissions__codename")),
                BACKOFFICE_GROUP_PERMISSIONS,
            )
            self.assertTrue(can_review_commerce(reviewer))
            self.assertFalse(can_resolve_subscriptions(reviewer))
            self.assertEqual(recorder.applied_migrations(), applied)

    def test_unmarked_existing_funds_group_is_not_promoted(self):
        group = Group.objects.get(name=SUBSCRIPTION_RESOLVER_GROUP)
        group.permissions.clear()
        employee = get_user_model().objects.create_user("existing-employee", is_staff=True)
        employee.groups.add(group)
        with self.assertRaisesRegex(CommandError, "后台角色组.*冲突"):
            call_command("migrate", interactive=False, verbosity=0)
        self.assertFalse(can_resolve_subscriptions(employee))
        self.assertEqual(employee.groups.get(), group)
        self.assertFalse(group.permissions.exists())
        group.name = "原有工作组"
        group.save(update_fields=["name"])
        call_command("migrate", interactive=False, verbosity=0)
        self.assertFalse(can_resolve_subscriptions(employee))
        self.assertFalse(Group.objects.get(name=SUBSCRIPTION_RESOLVER_GROUP).user_set.exists())

    def test_legacy_exact_name_never_grants_role_and_can_be_renamed(self):
        role_names = tuple(BACKOFFICE_ROLE_PERMISSIONS)
        Group.objects.filter(name__in=role_names).delete()
        legacy_role = Group.objects.create(name=COMMERCE_REVIEWER_GROUP)
        legacy_permission = Permission.objects.get(content_type__app_label="auth", codename="view_user")
        legacy_role.permissions.add(legacy_permission)
        reviewer = get_user_model().objects.create_user(username="legacy-member", is_staff=True)
        reviewer.groups.add(legacy_role)
        marker = Permission.objects.get(
            content_type__app_label="auth", content_type__model="group",
            codename=BACKOFFICE_ROLE_PERMISSIONS[COMMERCE_REVIEWER_GROUP],
        )
        reviewer.user_permissions.add(marker)

        self.assertFalse(backoffice_user_capabilities(reviewer))
        self.assertFalse(can_review_commerce(reviewer))
        with self.assertRaisesRegex(CommandError, "后台角色组.*冲突"):
            call_command("migrate", interactive=False, verbosity=0)

        self.assertCountEqual(Group.objects.filter(name__in=role_names), [legacy_role])
        self.assertCountEqual(legacy_role.permissions.all(), [legacy_permission])
        self.assertEqual(reviewer.groups.get(), legacy_role)

        legacy_role.name = "现有商城工作组"
        legacy_role.save(update_fields=["name"])
        call_command("migrate", interactive=False, verbosity=0)
        self.assertFalse(can_review_commerce(reviewer))
        reviewer.groups.add(Group.objects.get(name=COMMERCE_REVIEWER_GROUP))
        self.assertTrue(can_review_commerce(reviewer))

    def test_existing_collation_alias_does_not_grant_role_or_leave_partial_seed(self):
        role_names = tuple(BACKOFFICE_ROLE_PERMISSIONS)
        Group.objects.filter(name__in=role_names).delete()
        alias = Group.objects.create(name=COMMERCE_REVIEWER_GROUP.lower())
        if not Group.objects.filter(name=COMMERCE_REVIEWER_GROUP).exists():
            self.skipTest("该数据库的组名比较区分大小写。")
        alias.permissions.add(Permission.objects.get(
            content_type__app_label="auth", content_type__model="group",
            codename=BACKOFFICE_ROLE_PERMISSIONS[COMMERCE_REVIEWER_GROUP],
        ))
        reviewer = get_user_model().objects.create_user(username="alias-member", is_staff=True)
        reviewer.groups.add(alias)
        self.assertFalse(backoffice_user_capabilities(reviewer))
        self.assertFalse(can_review_commerce(reviewer))

        with self.assertRaisesRegex(CommandError, "后台角色组.*冲突"):
            call_command("migrate", interactive=False, verbosity=0)

        self.assertFalse(Group.objects.filter(name__in=role_names[:2]).exists())
        self.assertEqual(reviewer.groups.get().name, COMMERCE_REVIEWER_GROUP.lower())
