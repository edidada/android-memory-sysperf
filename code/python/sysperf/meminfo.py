"""解析 /proc/meminfo。"""
from __future__ import annotations

import re
from typing import Dict

_KB = 1024
_LINE = re.compile(
    r"^(?P<key>[A-Za-z0-9_()]+):\s+(?P<value>\d+)(?:\s+(?P<unit>kB))?\s*$"
)


def parse_meminfo(text: str) -> Dict[str, int]:
    """解析 /proc/meminfo 文本。

    返回 dict：字段名 -> 字节数。
    带 ``kB`` 单位的字段乘 1024；无单位字段（如 HugePages_Total）保持原始整数。
    格式不匹配的行（空行、注释、异常行）会被忽略。
    """
    result: Dict[str, int] = {}
    for raw_line in text.splitlines():
        match = _LINE.match(raw_line.strip())
        if not match:
            continue
        value = int(match.group("value"))
        if match.group("unit") == "kB":
            value *= _KB
        result[match.group("key")] = value
    return result


def available_ratio(mem: Dict[str, int]) -> float:
    """返回 MemAvailable / MemTotal（0~1）。MemTotal 缺失时抛 ValueError。"""
    total = mem.get("MemTotal", 0)
    if total <= 0:
        raise ValueError("MemTotal 缺失或为 0，无法计算可用内存比例")
    return mem.get("MemAvailable", 0) / total
