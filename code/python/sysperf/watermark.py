"""Linux 内存水位线（min/low/high）、kswapd 与 direct reclaim 判定模型。

对应内核源码：mm/page_alloc.c（__setup_per_zone_wmarks、get_page_from_freelist）、
mm/vmscan.c（kswapd 回收路径）。

本模块是教学模型：
- 水位比例采用经典近似 1 : 1.25 : 1.5（min : low : high）；
- watermark_scale_factor 只体现为对 min 水位的抬升；
实际内核实现会随版本变化，细节以目标内核源码为准（详见
knowledge/10-zone-watermark-and-reclaim.md）。
"""
from __future__ import annotations

import re
from typing import Dict, List

OK = "ok"
KSWAPD = "kswapd"
DIRECT_RECLAIM = "direct_reclaim"

_ZONE_HEADER = re.compile(r"^Node\s+(\d+),\s+zone\s+(\S+)")
_PAGES_FREE = re.compile(r"^\s*pages\s+free\s+(\d+)\s*$")
_SINGLE_FIELD = re.compile(r"^\s*([A-Za-z_]+)\s+(\d+)\s*$")


def compute_watermarks(
    managed_kb: int, min_free_kb: int, scale_factor: int = 0
) -> Dict[str, int]:
    """按 zone 的 managed 内存计算 min/low/high 水位（单位与入参一致，默认 kB）。

    - min = max(min_free_kb, managed * scale_factor / 10000)
    - gap = min // 4
    - low = min + gap
    - high = low + gap
    """
    if managed_kb <= 0:
        raise ValueError("managed_kb 必须 > 0")
    if min_free_kb < 0 or scale_factor < 0:
        raise ValueError("min_free_kb / scale_factor 不能为负")

    scaled = managed_kb * scale_factor // 10000
    min_wm = max(min_free_kb, scaled)
    gap = min_wm // 4
    low_wm = min_wm + gap
    high_wm = low_wm + gap
    return {"min": min_wm, "low": low_wm, "high": high_wm}


def reclaim_action(free_kb: int, watermarks: Dict[str, int]) -> str:
    """根据空闲内存与水位判断回收动作。

    - free < min：分配路径触发 direct reclaim（同步回收，可能造成卡顿）；
    - min <= free < low：唤醒 kswapd 后台回收；
    - free >= low：正常（ok）。
    """
    if free_kb < watermarks["min"]:
        return DIRECT_RECLAIM
    if free_kb < watermarks["low"]:
        return KSWAPD
    return OK


def parse_zoneinfo(text: str) -> List[Dict[str, object]]:
    """解析 /proc/zoneinfo。

    返回每个 zone 一个 dict：{"node": int, "zone": str, "free_pages": int,
    "min": int, "low": int, "high": int, ...}；"pages free" 存为 free_pages。
    无法识别的行（如 protection: (...)）会被忽略。
    """
    zones: List[Dict[str, object]] = []
    current: Dict[str, object] | None = None

    for raw_line in text.splitlines():
        header = _ZONE_HEADER.match(raw_line)
        if header:
            current = {"node": int(header.group(1)), "zone": header.group(2)}
            zones.append(current)
            continue
        if current is None:
            continue

        pages_free = _PAGES_FREE.match(raw_line)
        if pages_free:
            current["free_pages"] = int(pages_free.group(1))
            continue

        field = _SINGLE_FIELD.match(raw_line)
        if field:
            current[field.group(1)] = int(field.group(2))

    return zones


def evaluate_zone(zone: Dict[str, object]) -> str:
    """对一个已解析的 zone 做回收动作判定；缺少 free_pages/min/low 时抛 ValueError。"""
    free_pages = zone.get("free_pages")
    min_pg = zone.get("min")
    low_pg = zone.get("low")
    if not (
        isinstance(free_pages, int)
        and isinstance(min_pg, int)
        and isinstance(low_pg, int)
    ):
        raise ValueError("zone 缺少 int 类型的 free_pages/min/low 字段")

    if free_pages < min_pg:
        return DIRECT_RECLAIM
    if free_pages < low_pg:
        return KSWAPD
    return OK
