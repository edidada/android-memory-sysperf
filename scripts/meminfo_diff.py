#!/usr/bin/env python3
"""对比两次 dumpsys meminfo 快照，输出进程内存增量 Top 列表。

解析逻辑在 code/python/sysperf/meminfo_diff.py（只解析 Total PSS by process 段），
本脚本只负责命令行入口与表格输出。

用法:
    python3 scripts/meminfo_diff.py a.txt b.txt [--top 15]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "code", "python"))

from sysperf.meminfo_diff import diff_meminfo, parse_dumpsys_meminfo  # noqa: E402


def parse_top(argv: list) -> tuple:
    args = list(argv)
    top = 15
    if "--top" in args:
        i = args.index("--top")
        if i + 1 >= len(args):
            raise ValueError("--top 需要一个正整数参数")
        try:
            top = int(args[i + 1])
        except ValueError as exc:
            raise ValueError("--top 参数必须是正整数") from exc
        if top <= 0:
            raise ValueError("--top 参数必须是正整数")
        del args[i : i + 2]
    return args, top


def main() -> int:
    try:
        args, top = parse_top(sys.argv[1:])
    except ValueError as exc:
        print(f"参数错误: {exc}")
        print(__doc__)
        return 2
    if len(args) != 2:
        print(__doc__)
        return 2

    with open(args[0], "r", encoding="utf-8", errors="ignore") as f:
        a = parse_dumpsys_meminfo(f.read())
    with open(args[1], "r", encoding="utf-8", errors="ignore") as f:
        b = parse_dumpsys_meminfo(f.read())
    deltas = diff_meminfo(a, b)

    print(f"共比较 {len(deltas)} 个进程，增量 Top {top}（单位 kB）:\n")
    print(f"{'增量':>12}  {'前':>12}  {'后':>12}  进程")
    for row in deltas[:top]:
        print(f"{row.delta_kb:>12}  {row.before_kb:>12}  {row.after_kb:>12}  {row.name}")
    print("\n减少 Top 5:")
    for row in reversed(deltas[-5:]):
        print(f"{row.delta_kb:>12}  {row.before_kb:>12}  {row.after_kb:>12}  {row.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
