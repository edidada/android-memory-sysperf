#!/usr/bin/env python3
"""perfetto 配置生成与 zram mm_stat 解析微基准（性能预算断言）。

由 GitHub Actions 在 code/python 目录下运行：
    python benchmarks/bench_config.py

覆盖本次 P2 修复涉及的两处代码路径：
- perfetto_config.build_trace_config（新增 target_buffer: 0 后配置行数变多）
- zram.parse_mm_stat / compression_ratio / saved_bytes（新增字段单位说明）
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.perfetto_config import build_trace_config  # noqa: E402
from sysperf.zram import compression_ratio, parse_mm_stat, saved_bytes  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
CONFIG_BUDGET_MS = 500.0     # 3000 次 build_trace_config 总耗时上限
CONFIG_ITERS = 3000
MMSTAT_BUDGET_MS = 600.0     # 20000 次 parse_mm_stat 总耗时上限
MMSTAT_ITERS = 20000

# 一份典型的 zram0 mm_stat（9 字段：前 6 bytes，后 3 pages）
MM_STAT_SAMPLE = "1048576 262144 0 524288 0 524288 12 34 0\n"


def main() -> int:
    failures = 0

    # 1) build_trace_config：3000 次（默认 3 个数据源）
    start = time.perf_counter()
    cfg = ""
    for _ in range(CONFIG_ITERS):
        cfg = build_trace_config()
    total_ms = (time.perf_counter() - start) * 1000.0
    avg_ms = total_ms / CONFIG_ITERS
    correct = (
        cfg.count("data_sources {") == 3
        and cfg.count("target_buffer: 0") == 3
        and "duration_ms: 10000" in cfg
    )
    if not correct:
        print("FAIL build_trace_config 输出缺少 target_buffer: 0 或结构不符")
        failures += 1
    status = "OK" if total_ms <= CONFIG_BUDGET_MS else "FAIL"
    print(
        f"BENCH build_trace_config iterations={CONFIG_ITERS} total_ms={total_ms:.3f} "
        f"avg_ms={avg_ms:.5f} budget_ms={CONFIG_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    # 2) parse_mm_stat + compression_ratio + saved_bytes：20000 次
    start = time.perf_counter()
    ratio = 0.0
    saved = 0
    for _ in range(MMSTAT_ITERS):
        stats = parse_mm_stat(MM_STAT_SAMPLE)
        ratio = compression_ratio(stats)
        saved = saved_bytes(stats)
    total_ms = (time.perf_counter() - start) * 1000.0
    avg_ms = total_ms / MMSTAT_ITERS
    if abs(ratio - 4.0) > 1e-9 or saved != 1048576 - 524288:
        print(f"FAIL zram 计算错误: ratio={ratio} saved={saved}")
        failures += 1
    status = "OK" if total_ms <= MMSTAT_BUDGET_MS else "FAIL"
    print(
        f"BENCH parse_mm_stat+ratio+saved iterations={MMSTAT_ITERS} total_ms={total_ms:.3f} "
        f"avg_ms={avg_ms:.5f} budget_ms={MMSTAT_BUDGET_MS:.1f} ratio={ratio:.4f} "
        f"saved={saved} status={status}"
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
