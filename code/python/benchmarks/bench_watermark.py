#!/usr/bin/env python3
"""watermark 模块微基准：由 GitHub Actions 运行并输出可量化性能数据。

用法（在 code/python 目录下）:
    python benchmarks/bench_watermark.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.watermark import (  # noqa: E402
    compute_watermarks,
    evaluate_zone,
    parse_zoneinfo,
    reclaim_action,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
PARSE_BUDGET_MS = 50.0      # 解析 256 个 zone 的单次平均耗时上限
COMPUTE_BUDGET_MS = 500.0   # 10000 次水位计算的总耗时上限
EVAL_BUDGET_MS = 100.0      # 10000 次 zone 判定的总耗时上限


def make_zoneinfo(num_zones: int) -> str:
    parts = []
    for index in range(num_zones):
        parts.append(
            f"Node {index % 4}, zone   Zone{index}\n"
            f"  pages free     {10000 + index}\n"
            f"        min      1000\n"
            f"        low      1250\n"
            f"        high     1500\n"
            f"        spanned  262144\n"
            f"        present  262144\n"
            f"        managed  250000\n"
        )
    return "\n".join(parts)


def main() -> int:
    failures = 0

    # 1) parse_zoneinfo：规模 8 / 64 / 256，各 200 次取平均
    for num_zones in (8, 64, 256):
        text = make_zoneinfo(num_zones)
        iterations = 200
        start = time.perf_counter()
        for _ in range(iterations):
            zones = parse_zoneinfo(text)
        avg_ms = (time.perf_counter() - start) * 1000.0 / iterations
        if len(zones) != num_zones:
            print(f"FAIL parse_zoneinfo 解析数量错误: {len(zones)} != {num_zones}")
            failures += 1
        budget = PARSE_BUDGET_MS if num_zones == 256 else PARSE_BUDGET_MS / 4
        status = "OK" if avg_ms <= budget else "FAIL"
        print(
            f"BENCH parse_zoneinfo zones={num_zones} iterations={iterations} "
            f"avg_ms={avg_ms:.4f} budget_ms={budget:.1f} status={status}"
        )
        if status == "FAIL":
            failures += 1

    # 2) compute_watermarks：10000 次
    iterations = 10000
    start = time.perf_counter()
    last = None
    for i in range(iterations):
        last = compute_watermarks(250000 + i, 1000)
    total_ms = (time.perf_counter() - start) * 1000.0
    status = "OK" if total_ms <= COMPUTE_BUDGET_MS else "FAIL"
    print(
        f"BENCH compute_watermarks iterations={iterations} total_ms={total_ms:.3f} "
        f"budget_ms={COMPUTE_BUDGET_MS:.1f} status={status} sample={last}"
    )
    if status == "FAIL":
        failures += 1

    # 3) evaluate_zone + reclaim_action：10000 次
    zones = parse_zoneinfo(make_zoneinfo(16))
    start = time.perf_counter()
    for _ in range(iterations):
        evaluate_zone(zones[0])
        reclaim_action(1200, {"min": 1000, "low": 1250, "high": 1500})
    total_ms = (time.perf_counter() - start) * 1000.0
    status = "OK" if total_ms <= EVAL_BUDGET_MS else "FAIL"
    print(
        f"BENCH evaluate_zone+reclaim_action iterations={iterations} total_ms={total_ms:.3f} "
        f"budget_ms={EVAL_BUDGET_MS:.1f} status={status}"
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
