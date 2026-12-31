#!/usr/bin/env python3
"""LMKD 参数联合 what-if 扫描微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/lmkd_whatif.py`：
- whatif_make_config：20 000 次 `make_config`（轴名归一 + dataclass replace 生成新的
  `LmkdConfig` / `PsiBackpressureConfig`），同时覆盖 `ro.lmk.*` / `lmkd.*` / `backpressure.*` 三种写法
- whatif_joint_grid：2×2×2 = 8 点联合网格（`ro.lmk.lowmem_min_oom_score` × `ro.lmk.swap_compression_ratio`
  × `backpressure.some_threshold`），每点回放 100 进程 × 100 步（策略模式 + PSI + 反压 + 固定空闲 600_000 kB），
  含每点 `MemorySimulator.summary()` 聚合、kill 步序号提取与 `WhatIfResult` 构建

用法（在 code/python 目录下）:
    python benchmarks/bench_whatif.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import CACHED, FROZEN  # noqa: E402
from sysperf.lmkd_policy import LmkdConfig  # noqa: E402
from sysperf.lmkd_whatif import make_config, run_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
MAKE_CONFIG_BUDGET_MS = 1000.0  # 20 000 次 make_config
JOINT_GRID_BUDGET_MS = 3000.0   # 8 点 × (100 进程 × 100 步) 回放 + summary 聚合

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_make_config() -> None:
    """20 000 次 make_config：三个参数轴 + 三种写法（ro.lmk.* / lmkd.* / backpressure.*）。"""
    base = SimConfig(
        psi=PsiDynamicsConfig(),
        lmkd=LmkdConfig(),
        psi_backpressure=PsiBackpressureConfig(),
    )
    params = {
        "ro.lmk.thrashing_limit": 150.0,
        "backpressure.some_threshold": 30.0,
        "lmkd.medium_adj": 850,
    }
    iterations = 20_000
    start = time.perf_counter()
    total = 0.0
    cfg = base
    for _ in range(iterations):
        cfg = make_config(base, params)
        total += cfg.lmkd.thrashing_limit
    elapsed = (time.perf_counter() - start) * 1000.0

    assert cfg.lmkd is not None and cfg.psi_backpressure is not None
    assert cfg.lmkd.thrashing_limit == 150.0
    assert cfg.lmkd.medium_adj == 850
    assert cfg.psi_backpressure.some_threshold == 30.0
    assert base.lmkd.thrashing_limit == 100.0
    assert total == 150.0 * iterations
    check_budget(
        "whatif_make_config",
        elapsed,
        MAKE_CONFIG_BUDGET_MS,
        f"{iterations} × make_config (3 overrides), avg {elapsed / iterations * 1000.0:.2f} us/call",
    )


def _grid_config() -> SimConfig:
    return SimConfig(
        mem_total_kb=10_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=2_000_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(),
        lmkd=LmkdConfig(kill_timeout_ms=1_000),
        swap_total_kb=1_500_000,
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=40.0, full_threshold=10.0, target_margin_kb=50_000
        ),
    )


def _grid_processes() -> list[SimProcess]:
    """50 个 cached（adj 900，anon 30_000 / file 8_000）+ 50 个 frozen（adj 900，anon 20_000 / file 4_000）。"""
    procs: list[SimProcess] = []
    for i in range(100):
        if i % 2 == 0:
            procs.append(
                SimProcess(
                    f"com.example.cached{i}", i, 900, anon_kb=30_000, file_kb=8_000, state=CACHED
                )
            )
        else:
            procs.append(
                SimProcess(
                    f"com.example.frozen{i}", i, 900, anon_kb=20_000, file_kb=4_000, state=FROZEN
                )
            )
    return procs


def bench_joint_grid() -> None:
    """8 点联合网格：lowmem_min_oom_score × swap_compression_ratio × 反压 some_threshold。"""
    steps = [(i * 1_000, 12_000) for i in range(100)]
    axes = {
        "ro.lmk.lowmem_min_oom_score": (701, 1001),
        "ro.lmk.swap_compression_ratio": (1.0, 2.0),
        "backpressure.some_threshold": (20.0, 40.0),
    }
    start = time.perf_counter()
    result = run_grid(_grid_config(), _grid_processes, steps, axes, free_kb=600_000)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert result.axis_names == (
        "lmkd.lowmem_min_oom_score",
        "lmkd.swap_compression_ratio",
        "backpressure.some_threshold",
    )
    assert len(result) == 8
    assert result.axis_values["lmkd.lowmem_min_oom_score"] == (701, 1001)
    for point in result.points:
        assert point.summary["lmkd_mode"] is True
        assert point.summary["steps"] == len(steps), point.summary["steps"]
        # 策略模式每步恰好一次 decide()：所有 reason 计数之和 == 步数
        assert sum(point.summary["lmkd_reason_counts"].values()) == len(steps), point.summary[
            "lmkd_reason_counts"
        ]
    detail = (
        f"8 points (2×2×2 grid) × 100 procs × {len(steps)} steps, "
        f"avg {elapsed / len(result):.3f} ms/point, "
        f"lmkd_kills={[p.summary['lmkd_kills'] for p in result.points]} "
        f"swapped_kb={[p.summary['swapped_kb'] for p in result.points]}"
    )
    check_budget("whatif_joint_grid", elapsed, JOINT_GRID_BUDGET_MS, detail)


def main() -> int:
    bench_make_config()
    bench_joint_grid()
    if failures:
        print("BENCH WHATIF FAILED: " + "; ".join(failures))
        return 1
    print("BENCH WHATIF ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
