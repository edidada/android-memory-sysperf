"""解析 cgroup 相关信息。"""
from __future__ import annotations

from typing import Dict, List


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
    """从 parse_proc_cgroup 结果中找出内存控制器所在的路径。"""
    for entry in entries:
        controllers = entry["controllers"].split(",")
        if "memory" in controllers or entry["hierarchy"] == "0":
            return entry["path"]
    raise ValueError("未找到 memory 控制器对应的 cgroup 路径")
