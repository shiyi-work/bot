from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def protect_network_controls(apps, schema_editor):
    database = schema_editor.connection.alias
    switches = apps.get_model("botcore", "NetworkSwitch").objects.using(database)
    # 版本零的开关只用作并发锁。显式关闭或清空配置也必须阻止旧环境重新接管。
    if switches.filter(version__gt=0).exists():
        raise IrreversibleError("已保存网络开关或连接配置，请保留新结构并向前修复，禁止直接回退。")


class Migration(migrations.Migration):

    dependencies = [
        ('botcore', '0059_shop_balance_adjustments'),
    ]

    operations = [
        migrations.CreateModel(
            name='NetworkHeartbeat',
            fields=[
                ('key', models.CharField(max_length=40, primary_key=True, serialize=False)),
                ('generation', models.CharField(max_length=64)),
                ('state', models.CharField(max_length=16)),
                ('reason', models.CharField(blank=True, max_length=40)),
                ('heartbeat_at', models.DateTimeField()),
                ('last_success_at', models.DateTimeField(null=True)),
                ('last_error_at', models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name='NetworkSwitch',
            fields=[
                ('key', models.CharField(max_length=40, primary_key=True, serialize=False)),
                ('enabled', models.BooleanField()),
                ('version', models.PositiveBigIntegerField(default=1)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
        # 逆序回退先检查所有决定，再进行任何 DDL，兼容不能回滚 DDL 的数据库。
        migrations.RunPython(migrations.RunPython.noop, protect_network_controls),
    ]
