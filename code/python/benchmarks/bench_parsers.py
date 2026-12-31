#!/usr/bin/env python3
"""meminfo_diff / lmkd_log 解析器微基准：由 GitHub Actions 运行并输出性能数据。

用法（在 code/python 目录下）:
    python benchmarks/bench_parsers.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.lmkd_log import parse_kill_log, summarize  # noqa: E402
from sysperf.meminfo_diff import diff_meminfo, parse_dumpsys_meminfo  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
DUMPSYS_BUDGET_MS = 30.0   # 解析 200 个进程的 dumpsys meminfo 单次平均耗时上限
KILLLOG_BUDGET_MS = 60.0   # 解析 2000 行 lmkd 日志单次平均耗时上限


def make_dumpsys(num_procs: int) -> str:
    proc_lines = "\n".join(
        f"   {1000 + i * 37} kB: com.example.app{i} (pid {10000 + i} / activities)"
        for i in range(num_procs)
    )
    oom_lines = "\n".join(
        f"   {5000 + i} kB: adj-group-{i}" for i in range(num_procs)
    )
    return (
        "Applications Memory Usage (in Kilobytes):\n\n"
        f"Total PSS by process:\n{proc_lines}\n\n"
        f"Total PSS by OOM adjustment:\n{oom_lines}\n\n"
        f"Total PSS by category:\n   99999 kB: Native\n"
    )


def make_killlog(num_lines: int) -> str:
    lines = []
    for i in range(num_lines):
        if i % 3 == 0:
            lines.append(f"12-31 11:00:{i % 60:02d}.000 1234 1300 I am_kill : [0,{i},com.app{i % 50},{900 + i % 100},empty]")
        elif i % 3 == 1:
            lines.append(f"12-31 11:01:{i % 60:02d}.000 1234 1300 I am_kill : [0,{i},{950},empty]")
        else:
            lines.append(
                f"12-31 11:02:{i % 60:02d}.000 500 500 I lmkd : Kill 'com.app{i % 50}' ({i}), uid 10123, oom_adj {900 + i % 100} to free 4096kB"
            )
    return "\n".join(lines)


def main() -> int:
    failures = 0

    # 1) parse_dumpsys_meminfo：200 个进程，200 次取平均
    text = make_dumpsys(200)
    iterations = 200
    start = time.perf_counter()
    for _ in range(iterations):
        procs = parse_dumpsys_meminfo(text)
    avg_ms = (time.perf_counter() - start) * 1000.0 / iterations
    ok = len(procs) == 200 and "Native" not in procs and "adj-group-0" not in procs
    status = "OK" if ok and avg_ms <= DUMPSYS_BUDGET_MS else "FAIL"
    print(
        f"BENCH parse_dumpsys_meminfo procs=200 iterations={iterations} "
        f"avg_ms={avg_ms:.4f} budget_ms={DUMPSYS_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    # 2) diff_meminfo：200 个进程，2000 次
    import random

    rng = random.Random(42)
    before = parse_dumpsys_meminfo(text)
    after = {k: v + rng.randint(-5000, 5000) for k, v in before.items()}
    iterations = 1000
    start = time.perf_counter()
    for _ in range(iterations):
        diff_meminfo(before, after)
    total_ms = (time.perf_counter() - start) * 1000.0
    status = "OK" if total_ms <= 400.0 else "FAIL"
    print(
        f"BENCH diff_meminfo procs=200 iterations={iterations} total_ms={total_ms:.3f} "
        f"budget_ms=400.0 status={status}"
    )
    if status == "FAIL":
        failures += 1

    # 3) parse_kill_log：2000 行，50 次取平均
    log_text = make_killlog(2000)
    iterations = 50
    start = time.perf_counter()
    for _ in range(iterations):
        records = parse_kill_log(log_text)
    avg_ms = (time.perf_counter() - start) * 1000.0 / iterations
    s = summarize(records)
    ok = s["total"] == 2000 and len(records) == 2000
    status = "OK" if ok and avg_ms <= KILLLOG_BUDGET_MS else "FAIL"
    print(
        f"BENCH parse_kill_log lines=2000 parsed={s['total']} iterations={iterations} "
        f"avg_ms={avg_ms:.4f} budget_ms={KILLLOG_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    if failures == 0:
        print("BENCH RESULT PASS")
        return 0
    print(f"BENCH RESULT FAIL ({failures})")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
