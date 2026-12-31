"""解析 cgroup 相关信息。"""
from __future__ import annotations

from typing import Dict, List, Optional


def parse_memory_events(text: str) -> Dict[str, int]:
    """解析 cgroup v2 的 memory.events 文本，返回 {"low": n, "high": n, "max": n, ...}。"""
    result: Dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("-").isdigit():
            result[parts[0]] = int(parts[1])
    return result


def parse_proc_cgroup(text: str) -> List[Dict[str, str]]:
    """解析 /proc/<pid>/cgroup。

    每行格式：hierarchy-id:controller-list:cgroup-path
    返回 [{"hierarchy": "5", "controllers": "memory", "path": "/uid_10123/pid_5678"}, ...]。
    cgroup v2 的统一行形如 "0::/path"，此时 controllers 为空字符串。
    """
    entries: List[Dict[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        entries.append(
            {"hierarchy": parts[0], "controllers": parts[1], "path": parts[2]}
        )
    return entries


def find_memory_cgroup(entries: List[Dict[str, str]]) -> str:
    """从 parse_proc_cgroup 结果中找出内存控制器所在的路径。

    hybrid（v1 与 v2 统一层级并存）环境里，``/proc/<pid>/cgroup`` 可能同时出现
    ``5:memory:/...`` 与 ``0::/...``（顺序不固定）。因此：
    1. 优先返回 ``controllers`` 显式包含 ``memory`` 的 v1 条目；
    2. 找不到时再回退到 ``hierarchy == "0"`` 的 v2 统一层级条目；
    3. 都没有则抛 ValueError。
    """
    v2_fallback: Optional[str] = None
    for entry in entries:
        controllers = [c.strip() for c in entry["controllers"].split(",") if c.strip()]
        if "memory" in controllers:
            return entry["path"]
        if v2_fallback is None and entry["hierarchy"] == "0":
            v2_fallback = entry["path"]
    if v2_fallback is not None:
        return v2_fallback
    raise ValueError("未找到 memory 控制器对应的 cgroup 路径")
