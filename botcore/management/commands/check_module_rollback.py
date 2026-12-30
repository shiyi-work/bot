"""人工回退前只读检查旧版模块保存接口的兼容性。"""

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from botcore.models import ModuleSwitch
from botcore.modules import MODULES


class Command(BaseCommand):
    help = "停写后检查回退至 2.7.8 的模块版本。只读，不切换版本或修改开关。"

    def handle(self, *args, **options):
        try:
            keys = list(ModuleSwitch.objects.filter(version=0).order_by("pk").values_list("pk", flat=True))
        except DatabaseError:
            raise CommandError("无法核对模块版本，请停止回退并检查数据库连接与迁移状态。") from None
        if keys:
            # 只输出应用公布的模块标识。未知记录也要阻断，不能把数据库原文写入终端。
            editable = [key for key in keys if key in MODULES and MODULES[key].switchable]
            steps = []
            if editable:
                steps.append(f"请在当前版本核对并显式保存 {'、'.join(editable)} 的预期状态。")
            if len(editable) != len(keys):
                steps.append("另有不可编辑或未知模块，请先核查数据来源，不要直接删除记录。")
            raise CommandError(
                f"停止回退至 2.7.8。发现 {len(keys)} 条版本 0 模块记录，旧版无法首次保存。"
                + "".join(steps) + "保持停写并重新执行检查。"
            )
        self.stdout.write("未发现版本 0 模块记录。仅确认模块版本兼容性，仍需核对其他回退条件。")
