from django.apps import AppConfig, apps as django_apps
from django.core.management.base import CommandError
from django.db import router, transaction
from django.db.models.signals import post_migrate


def create_backoffice_groups(sender, *, using, apps=django_apps, **kwargs):
    from botcore.api.operator_access import BACKOFFICE_GROUP_PERMISSIONS

    try:
        group = apps.get_model("auth", "Group")
        permission = apps.get_model("auth", "Permission")
        content_type = apps.get_model("contenttypes", "ContentType")
    except LookupError:
        return
    if not router.allow_migrate_model(using, group):
        return

    groups = group.objects.using(using)
    with transaction.atomic(using=using):
        group_type, _ = content_type.objects.using(using).get_or_create(app_label="auth", model="group")
        for name, codename in BACKOFFICE_GROUP_PERMISSIONS.items():
            marker, _ = permission.objects.using(using).get_or_create(
                content_type=group_type, codename=codename, defaults={"name": f"Bot 角色标记 · {name}"},
            )
            if marker.codename != codename:
                raise CommandError(f"后台角色权限代号 {codename!r} 与已有配置冲突。")
            role, created = groups.select_for_update().get_or_create(name=name)
            if role.name != name or (not created and not role.permissions.filter(pk=marker.pk).exists()):
                raise CommandError(f"后台角色组 {name!r} 与已有配置冲突，请核对并重命名冲突组后重试。")
            if created:
                role.permissions.add(marker)


class BotCoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "botcore"
    verbose_name = "Telegram TRON Bot"

    def ready(self):
        post_migrate.connect(create_backoffice_groups, sender=self, dispatch_uid="botcore.create_backoffice_groups")
