"""LMKD / AMS kill 日志解析。

对应审核报告 docs/05-repo-audit.md 的 P0-2：现代 AOSP 的 `am_kill` event log
是 5 元组 `[User,PID,Process Name,OOM Adj,Reason]`（第 3 个字段是进程名，不是 adj），
旧版 scripts/parse_lmkd.py 只认 4 元组 `[user,pid,adj,reason]`，真机日志会匹配失败。

这里同时兼容：
- am_kill 5 元组：`am_kill: [0,1234,com.example,900,empty]`
- am_kill 4 元组：`am_kill: [0,1234,900,empty]`
- lmkd 主日志：`lmkd: Kill 'com.example' (1234), uid 10123, oom_adj 950 to free 51234kB`
  （新版也可能写 oom_score_adj）
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

AM_KILL_TAG = re.compile(r"am_kill.*?:\s*\[([^\]]*)\]")
_AM_KILL_5 = re.compile(r"^(\d+),(\d+),([^,]+),(-?\d+),(.*)$")
_AM_KILL_4 = re.compile(r"^(\d+),(\d+),(-?\d+),(.*)$")
LMKD_KILL = re.compile(
    r"Kill '([^']+)' \((\d+)\), uid (\d+), oom_(?:score_)?adj (-?\d+)"
)


@dataclass(frozen=True)
class KillRecord:
    """一条 kill 记录。am_kill 4 元组拿不到进程名时 name 为 None。"""

    pid: int
    adj: int
    reason: str
    source: str  # "am_kill" 或 "lmkd"
    name: str | None = None
    uid: str | None = None


def parse_am_kill(line: str) -> KillRecord | None:
    """解析含 am_kill 的一行日志；不匹配返回 None。"""
    m = AM_KILL_TAG.search(line)
    if not m:
        return None
    body = m.group(1).strip()
    m5 = _AM_KILL_5.match(body)
    if m5:
        _user, pid, name, adj, reason = m5.groups()
        return KillRecord(
            pid=int(pid),
            adj=int(adj),
            reason=reason.strip() or "unknown",
            source="am_kill",
            name=name.strip(),
        )
    m4 = _AM_KILL_4.match(body)
    if m4:
        _user, pid, adj, reason = m4.groups()
        return KillRecord(
            pid=int(pid),
            adj=int(adj),
            reason=reason.strip() or "unknown",
            source="am_kill",
        )
    return None


def parse_lmkd_kill(line: str) -> KillRecord | None:
    """解析 lmkd 主日志里的 Kill 行；不匹配返回 None。"""
    m = LMKD_KILL.search(line)
    if not m:
        return None
    name, pid, uid, adj = m.groups()
    return KillRecord(
        pid=int(pid),
        adj=int(adj),
        reason="lmkd",
        source="lmkd",
        name=name,
        uid=uid,
    )


def parse_kill_log(text: str) -> list[KillRecord]:
    """逐行解析混合日志，返回所有 kill 记录（保持原顺序）。"""
    records: list[KillRecord] = []
    for line in text.splitlines():
        rec = parse_am_kill(line) or parse_lmkd_kill(line)
        if rec is not None:
            records.append(rec)
    return records


def summarize(records: list[KillRecord]) -> dict:
    """聚合统计：总数、按 reason、按 adj、按进程名（无名字回退为 pid 字符串）。"""
    return {
        "total": len(records),
        "by_reason": Counter(r.reason for r in records),
        "by_adj": Counter(r.adj for r in records),
        "by_name": Counter(r.name if r.name else str(r.pid) for r in records),
    }
