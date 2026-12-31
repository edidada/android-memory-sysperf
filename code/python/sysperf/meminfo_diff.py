"""dumpsys meminfo 快照解析与增量对比。

对应审核报告 docs/05-repo-audit.md 的 P0-1：真实 `dumpsys meminfo` 输出里有多个
形如 "<数值> kB: <名称>" 的段落：

    Total PSS by process:         每行一个进程（可能带 pid / activities）
    Total PSS by OOM adjustment:  同一进程按 adj 分类再列一次
    Total PSS by category:        Native / Dalvik / .so 等内存分类

旧版 scripts/meminfo_diff.py 对整份文本套用同一条正则，会把同一进程重复累加
（PSS 翻倍）并把分类名当成进程。这里只解析 `Total PSS by process:` 段落，
遇到第一个非数据行（空行或下一个段落标题）即停止。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

PROCESS_HEADER = re.compile(r"^\s*Total PSS by process:\s*$")
ROW = re.compile(r"^\s*([\d,]+)\s+kB:\s+(\S+)")


@dataclass(frozen=True)
class ProcessDelta:
    """单个进程两次快照之间的 PSS 变化（单位 kB）。"""

    name: str
    before_kb: int
    after_kb: int
    delta_kb: int


def parse_dumpsys_meminfo(text: str) -> dict[str, int]:
    """解析 `dumpsys meminfo` 文本，返回 {进程名: PSS kB}。

    只读取 `Total PSS by process:` 段；同名多进程行累加；空输入返回 {}。
    """
    procs: dict[str, int] = {}
    in_process_section = False
    for line in text.splitlines():
        if PROCESS_HEADER.match(line):
            in_process_section = True
            continue
        if not in_process_section:
            continue
        m = ROW.match(line)
        if not m:
            if procs:
                # 段结束：空行或下一个 "Total PSS by ..." 段落标题
                break
            # 标题下方可能还有空行，继续找第一条数据行
            continue
        kb = int(m.group(1).replace(",", ""))
        name = m.group(2)
        procs[name] = procs.get(name, 0) + kb
    return procs


def diff_meminfo(
    before: dict[str, int], after: dict[str, int]
) -> list[ProcessDelta]:
    """对比两次快照，按增量从大到小返回（同增量按进程名升序，保证确定性）。"""
    names = set(before) | set(after)
    rows = [
        ProcessDelta(
            name=name,
            before_kb=before.get(name, 0),
            after_kb=after.get(name, 0),
            delta_kb=after.get(name, 0) - before.get(name, 0),
        )
        for name in names
    ]
    rows.sort(key=lambda r: (-r.delta_kb, r.name))
    return rows
