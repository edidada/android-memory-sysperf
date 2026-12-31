#!/usr/bin/env python3
"""解析 logcat events 中的 am_kill / lmkd kill 记录并做聚合统计。

解析逻辑在 code/python/sysperf/lmkd_log.py，本脚本只负责命令行入口与输出。

用法:
    python3 scripts/parse_lmkd.py out/20260101_120000/lmkd_events.txt
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "code", "python"))

from sysperf.lmkd_log import parse_kill_log, summarize  # noqa: E402


def main(path: str) -> int:
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()
    kills = parse_kill_log(text)
    if not kills:
        print("未匹配到 kill 记录，请确认日志来自 `adb logcat -b events` 或 lmkd 主日志")
        return 1

    s = summarize(kills)
    print(f"总 kill 次数: {s['total']}")
    print("\n按 reason 统计:")
    for reason, cnt in s["by_reason"].most_common():
        print(f"  {reason:<16} {cnt}")
    print("\n按 oom_adj 统计（Top 10）:")
    for adj, cnt in s["by_adj"].most_common(10):
        print(f"  adj={adj:<8} {cnt}")
    print("\n被杀最多的进程（Top 10）:")
    for name, cnt in s["by_name"].most_common(10):
        print(f"  {name:<40} {cnt}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
