"""仅供迁库时显式选择，输出仍由 Django 的标准 JSON 导入器读取。"""

from datetime import datetime, time

from django.core.serializers.json import Deserializer, DjangoJSONEncoder
from django.core.serializers.json import Serializer as JSONSerializer


__all__ = ["Serializer", "Deserializer"]


class TransferEncoder(DjangoJSONEncoder):
    def default(self, value):
        # 默认 JSON 只保留毫秒，会改变订阅边界和资金回执的幂等判断。
        if isinstance(value, (datetime, time)):
            return value.isoformat(timespec="microseconds")
        return super().default(value)


class Serializer(JSONSerializer):
    def start_serialization(self):
        self.options["cls"] = TransferEncoder
        super().start_serialization()
