#!/usr/bin/env python3
"""解析 logcat events 中的 am_kill / lmkd kill 记录并做聚合统计。

用法:
    python3 scripts/parse_lmkd.py out/20260101_120000/lmkd_events.txt
"""
import re
import sys
from collections import Counter

# 例: I/am_kill ( 1234): [0,5678,900,empty]  或  lmkd: Kill 'com.foo' (1234), uid 10123, oom_adj 900 to free 51200kB
AM_KILL = re.compile(r"am_kill.*?:\s*\[(\d+),(\d+),(-?\d+),([^\]]+)\]")
LMKD_KILL = re.compile(
    r"Kill '([^']+)' \((\d+)\), uid (\d+), oom_adj (-?\d+)"
)


def main(path: str) -> int:
    kills = []
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = AM_KILL.search(line)
            if m:
                user, pid, adj, reason = m.groups()
                kills.append({"pid": pid, "adj": int(adj), "reason": reason.strip()})
                continue
            m = LMKD_KILL.search(line)
            if m:
                name, pid, uid, adj = m.groups()
                kills.append(
                    {"pid": pid, "name": name, "uid": uid, "adj": int(adj), "reason": "lmkd"}
                )

    if not kills:
        print("未匹配到 kill 记录，请确认日志来自 `adb logcat -b events` 或 lmkd 主日志")
        return 1

    print(f"总 kill 次数: {len(kills)}")
    print("\n按 reason 统计:")
    for reason, cnt in Counter(k["reason"] for k in kills).most_common():
        print(f"  {reason:<16} {cnt}")
    print("\n按 oom_adj 统计（Top 10）:")
    for adj, cnt in Counter(k["adj"] for k in kills).most_common(10):
        print(f"  adj={adj:<8} {cnt}")
    names = Counter(k.get("name", k["pid"]) for k in kills)
    print("\n被杀最多的进程（Top 10）:")
    for name, cnt in names.most_common(10):
        print(f"  {name:<40} {cnt}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
