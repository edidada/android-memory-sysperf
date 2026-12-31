"""解析 /proc/pressure/memory（PSI）。"""
from __future__ import annotations

import re
from typing import Dict

_LINE = re.compile(
    r"^(?P<kind>some|full)\s+"
    r"avg10=(?P<avg10>[\d.]+)\s+"
    r"avg60=(?P<avg60>[\d.]+)\s+"
    r"avg300=(?P<avg300>[\d.]+)\s+"
    r"total=(?P<total>\d+)\s*$"
)


def parse_psi(text: str) -> Dict[str, Dict[str, float]]:
    """解析 PSI 文本。

    返回 {"some": {"avg10": float, "avg60": float, "avg300": float, "total": int}, "full": {...}}。
    缺失的行不会出现在结果中（例如某些平台没有 full 行）。
    """
    result: Dict[str, Dict[str, float]] = {}
    for raw_line in text.splitlines():
        match = _LINE.match(raw_line.strip())
        if not match:
            continue
        result[match.group("kind")] = {
            "avg10": float(match.group("avg10")),
            "avg60": float(match.group("avg60")),
            "avg300": float(match.group("avg300")),
            "total": int(match.group("total")),
        }
    return result
