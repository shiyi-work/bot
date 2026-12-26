"""机器人私聊中的一份待确认提醒，明确绑定买家、服务及购买时段。"""

from uuid import uuid4

from django.db import models


class ReminderDraft(models.Model):
    account = models.OneToOneField("botcore.ShopAccount", on_delete=models.CASCADE)
    term = models.ForeignKey("botcore.ShopOrder", on_delete=models.CASCADE)
    # 修改或取消后换新编号，旧提示、旧确认键不能作用于下一份草稿。
    nonce = models.UUIDField(default=uuid4, unique=True)
    plan_id = models.PositiveBigIntegerField(null=True)
    plan_version = models.PositiveBigIntegerField(null=True)
    kind = models.CharField(max_length=8)
    next_at = models.DateTimeField(null=True)
    text_ciphertext = models.TextField(blank=True, editable=False)
    module_versions = models.JSONField(default=dict)
    expires_at = models.DateTimeField(db_index=True)
