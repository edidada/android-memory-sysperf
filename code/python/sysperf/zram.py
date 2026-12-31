"""解析 zram 的 /sys/block/zram0/mm_stat 并估算压缩收益。"""
from __future__ import annotations

from typing import Dict

# 常见字段顺序（不同内核版本字段数量可能不同，多余的忽略）
MM_STAT_FIELDS = (
    "orig_data_size",
    "compr_data_size",
    "mem_limit",
    "mem_used_total",
    "mem_limit_max",
    "mem_used_max",
    "same_pages",
    "pages_compacted",
    "huge_pages",
)


def parse_mm_stat(text: str) -> Dict[str, int]:
    """按字段顺序解析 mm_stat 文本，返回 字段名 -> 数值。"""
    try:
        values = [int(token) for token in text.split()]
    except ValueError as exc:  # 非数字 token
        raise ValueError(f"mm_stat 包含非整数字段: {exc}") from exc
    return {
        name: values[i] for i, name in enumerate(MM_STAT_FIELDS) if i < len(values)
    }


def compression_ratio(stats: Dict[str, int]) -> float:
    """压缩比 = orig_data_size / compr_data_size。压缩后为 0 时抛 ValueError。"""
    compr = stats.get("compr_data_size", 0)
    if compr <= 0:
        raise ValueError("compr_data_size 为 0，无法计算压缩比")
    return stats.get("orig_data_size", 0) / compr


def saved_bytes(stats: Dict[str, int]) -> int:
    """估算节省的物理内存 = orig_data_size - mem_used_total（可能为负）。"""
    return stats.get("orig_data_size", 0) - stats.get("mem_used_total", 0)
