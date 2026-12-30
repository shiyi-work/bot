"""业务模块与连接参数的 JSON 写入边界。"""

import json

from django.core.exceptions import RequestDataTooBig
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # 开关、版本、待处理数量或绑定码重复时，不能静默选择最后一个值。
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


class SwitchParser(JSONParser):
    max_bytes = 16_384

    @sensitive_variables()
    def parse(self, stream, media_type=None, parser_context=None):
        try:
            raw = stream.read(self.max_bytes + 1)
            if len(raw) > self.max_bytes:
                raise ParseError("配置请求过大。")
            return json.loads(raw, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError, RequestDataTooBig):
            raise ParseError("请提交有效的 JSON，字段和绑定码不能重复。") from None
