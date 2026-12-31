#!/usr/bin/env python3
"""对比两次 dumpsys meminfo 快照，输出进程内存增量 Top 列表。

用法:
    python3 scripts/meminfo_diff.py a.txt b.txt [--top 15]
"""
import re
import sys
from collections import defaultdict

# 行格式示例:
#   12345 kB: com.example.app (pid 6789 / activities)
#   12345 kB: com.example.app
ROW = re.compile(r"^\s*([\d,]+)\s+kB:\s+(\S+)")
TOTAL_ROW = re.compile(r"^\s*(Total PSS|TOTAL PSS)[:\s]+([\d,]+)")


def parse(path: str):
    procs = {}
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = ROW.match(line)
            if m:
                kb = int(m.group(1).replace(",", ""))
                name = m.group(2)
                # 同名进程（多进程）累加
                procs[name] = procs.get(name, 0) + kb
    return procs


def main() -> int:
    args = sys.argv[1:]
    top = 15
    if "--top" in args:
        i = args.index("--top")
        top = int(args[i + 1])
        del args[i : i + 2]
    if len(args) != 2:
        print(__doc__)
        return 2

    a, b = parse(args[0]), parse(args[1])
    deltas = []
    for name in set(a) | set(b):
        pa, pb = a.get(name, 0), b.get(name, 0)
        deltas.append((pb - pa, name, pa, pb))

    deltas.sort(reverse=True)
    print(f"共比较 {len(deltas)} 个进程，增量 Top {top}（单位 kB）:\n")
    print(f"{'增量':>12}  {'前':>12}  {'后':>12}  进程")
    for d, name, pa, pb in deltas[:top]:
        print(f"{d:>12}  {pa:>12}  {pb:>12}  {name}")
    print("\n减少 Top 5:")
    for d, name, pa, pb in deltas[-5:]:
        print(f"{d:>12}  {pa:>12}  {pb:>12}  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
