#!/usr/bin/env python3
"""LMKD 参数联合 what-if 扫描微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/lmkd_whatif.py`：
- whatif_make_config：20 000 次 `make_config`（轴名归一 + dataclass replace 生成新的
  `LmkdConfig` / `PsiBackpressureConfig`），同时覆盖 `ro.lmk.*` / `lmkd.*` / `backpressure.*` 三种写法
- whatif_joint_grid：2×2×2 = 8 点联合网格（`ro.lmk.lowmem_min_oom_score` × `ro.lmk.swap_compression_ratio`
  × `backpressure.some_threshold`），每点回放 100 进程 × 100 步（策略模式 + PSI + 反压 + 固定空闲 600_000 kB），
  含每点 `MemorySimulator.summary()` 聚合、kill 步序号提取与 `WhatIfResult` 构建
- whatif_sim_axis_grid：`sim.*` 轴（`sim.compress_ratio` × `sim.zram_limit_kb` × `sim.low_watermark_kb`）
  3 轴 8 点网格 × 200 轮，每轮 1 步回放（走查 H：swapped_kb [40,40,200,400,80,80,134,267]）
- whatif_pivot3_score：同一 8 点网格上 5 000 轮 `pivot3()` + `score()`（三轴交叉表 + 多指标 min–max 加权评分）
- whatif_swap_in_grid：`swap_in.*` 轴（`swap_in.fault_kb_per_step` × `swap_in.decompress_ms_per_mb`
  × `swap_in.cost_some_per_mb`）3 轴 8 点网格 × 500 轮，每轮 3 步回放（走查 K：peak some [15,15,15,15,31,32,31,32]、
  swap_in_kb [0,0,0,0,400,400,400,400]、swap_in_ms [0,0,0,0,0,0,2.0,2.0]）
- whatif_swap_in_heat_grid：`swap_in_heat.*` 轴（`swap_in_heat.decay` × `swap_in_heat.fault_rate`）2 轴 4 点
  网格 × 300 轮，每轮 3 步回放（三元组 steps 带访问事件，走查 Z：swap_in_kb [215,412,262,450]、
  swap_in_pages [55,103,66,113]、swap_in_ms [1.075,2.06,1.31,2.25]、zram_used_kb [193,94,169,75]）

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
from sysperf.swapin import SwapInConfig  # noqa: E402
from sysperf.swapin_heat import SwapInHeatConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
MAKE_CONFIG_BUDGET_MS = 1000.0  # 20 000 次 make_config
JOINT_GRID_BUDGET_MS = 3000.0   # 8 点 × (100 进程 × 100 步) 回放 + summary 聚合
SIM_AXIS_GRID_BUDGET_MS = 1500.0  # 200 轮 × 8 点 × 1 步（sim.* 三轴网格）
PIVOT3_SCORE_BUDGET_MS = 1500.0   # 5 000 轮 pivot3 + score（8 点网格）
SWAP_IN_AXIS_GRID_BUDGET_MS = 1500.0  # 500 轮 × 8 点 × 3 步（swap_in.* 三轴网格）
SWAP_IN_HEAT_AXIS_GRID_BUDGET_MS = 1500.0  # 300 轮 × 4 点 × 3 步（swap_in_heat.* 两轴网格）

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


def _sim_axis_config() -> SimConfig:
    """走查 H 基准配置：只靠水位触发 kswapd 换出，无 PSI / 无 lmkd 策略。"""
    return SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=1024,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )


def _sim_axis_processes() -> list[SimProcess]:
    return [SimProcess("com.example.cached", 100, 900, anon_kb=2_400, file_kb=0, state=CACHED)]


SIM_AXES = {
    "sim.compress_ratio": (2.0, 4.0),
    "sim.zram_limit_kb": (20, 1024),
    "sim.low_watermark_kb": (500, 600),
}
SIM_STEPS = [(0, 600)]
SIM_EXPECTED_SWAPPED = [40, 40, 200, 400, 80, 80, 134, 267]
SIM_EXPECTED_ZRAM = [20, 20, 100, 200, 20, 20, 33, 66]


def bench_sim_axis_grid() -> None:
    """sim.* 三轴 8 点网格 × 200 轮（走查 H）。"""
    iterations = 200
    start = time.perf_counter()
    total_swapped = 0
    result = None
    for _ in range(iterations):
        result = run_grid(
            _sim_axis_config(), _sim_axis_processes, SIM_STEPS, SIM_AXES, free_kb=1_000
        )
        total_swapped += sum(p.summary["swapped_kb"] for p in result.points)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert result is not None
    assert result.axis_names == (
        "sim.compress_ratio",
        "sim.zram_limit_kb",
        "sim.low_watermark_kb",
    )
    assert len(result) == 8
    assert [p.summary["swapped_kb"] for p in result.points] == SIM_EXPECTED_SWAPPED
    assert [p.summary["zram_used_kb"] for p in result.points] == SIM_EXPECTED_ZRAM
    assert [p.summary["kills"] for p in result.points] == [0] * 8
    assert total_swapped == sum(SIM_EXPECTED_SWAPPED) * iterations
    detail = (
        f"{iterations} rounds × 8 points × 1 step (sim.compress_ratio × sim.zram_limit_kb × "
        f"sim.low_watermark_kb), avg {elapsed / (iterations * 8):.3f} ms/point, "
        f"swapped_kb={SIM_EXPECTED_SWAPPED}"
    )
    check_budget("whatif_sim_axis_grid", elapsed, SIM_AXIS_GRID_BUDGET_MS, detail)


def bench_pivot3_score() -> None:
    """8 点网格上 5 000 轮 pivot3() + score()（三轴交叉表 + 多指标归一化加权评分）。"""
    result = run_grid(
        _sim_axis_config(), _sim_axis_processes, SIM_STEPS, SIM_AXES, free_kb=1_000
    )
    iterations = 5_000
    start = time.perf_counter()
    total = 0.0
    cells = {}
    ranked = []
    for _ in range(iterations):
        cells = result.pivot3(
            "sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb"
        )
        ranked = result.score({"swapped_kb": 1.0, "zram_used_kb": 1.0})
        total += cells[(4.0, 1024, 600)] + ranked[0][1]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert len(cells) == 8
    assert cells[(4.0, 1024, 600)] == 267.0
    assert cells[(2.0, 20, 500)] == 40.0
    assert ranked[0][0].params == {
        "sim.compress_ratio": 2.0,
        "sim.zram_limit_kb": 20,
        "sim.low_watermark_kb": 500,
    }
    assert ranked[0][1] == 0.0
    assert ranked[-1][1] == 2.0
    assert ranked[-1][0].params == {
        "sim.compress_ratio": 2.0,
        "sim.zram_limit_kb": 1024,
        "sim.low_watermark_kb": 600,
    }
    assert total == 267.0 * iterations
    detail = (
        f"{iterations} × (pivot3 + score) on 8-point grid, "
        f"avg {elapsed / iterations * 1000.0:.2f} us/call, "
        f"top1={ranked[0][1]} worst={ranked[-1][1]} pivot3[(4.0,1024,600)]={cells[(4.0, 1024, 600)]}"
    )
    check_budget("whatif_pivot3_score", elapsed, PIVOT3_SCORE_BUDGET_MS, detail)


def _swap_in_axis_config() -> SimConfig:
    """走查 K 基准配置：走查 J（PSI + 反压参数齐全）底配置 + 默认 swap_in（全轴可扫）。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=200,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=2.56,
        ),
    )


def _swap_in_axis_processes() -> list[SimProcess]:
    return [SimProcess("com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED)]


SWAP_IN_AXES = {
    "swap_in.fault_kb_per_step": (0, 200),
    "swap_in.decompress_ms_per_mb": (0.0, 5.12),
    "swap_in.cost_some_per_mb": (0.0, 2.56),
}
SWAP_IN_STEPS = [(0, 350), (1_000, 0), (2_000, 0)]
SWAP_IN_EXPECTED_PEAK = [15.0, 15.0, 15.0, 15.0, 31.0, 32.0, 31.0, 32.0]
SWAP_IN_EXPECTED_IN_KB = [0, 0, 0, 0, 400, 400, 400, 400]
SWAP_IN_EXPECTED_MS = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 2.0]
SWAP_IN_EXPECTED_SWAPPED = [500, 500, 500, 500, 900, 900, 900, 900]


def bench_swap_in_axis_grid() -> None:
    """`swap_in.*` 三轴 8 点网格 × 500 轮（走查 K：fault × decompress × cost_some）。"""
    iterations = 500
    start = time.perf_counter()
    total_peak = 0.0
    result = None
    for _ in range(iterations):
        result = run_grid(
            _swap_in_axis_config(),
            _swap_in_axis_processes,
            SWAP_IN_STEPS,
            SWAP_IN_AXES,
            free_kb=600,
        )
        total_peak += sum(p.summary["psi_peak_some_avg10"] for p in result.points)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert result is not None
    assert result.axis_names == (
        "swap_in.fault_kb_per_step",
        "swap_in.decompress_ms_per_mb",
        "swap_in.cost_some_per_mb",
    )
    assert len(result) == 8
    assert [p.summary["psi_peak_some_avg10"] for p in result.points] == SWAP_IN_EXPECTED_PEAK
    assert [p.summary["swap_in_kb"] for p in result.points] == SWAP_IN_EXPECTED_IN_KB
    assert [p.summary["swap_in_ms"] for p in result.points] == SWAP_IN_EXPECTED_MS
    assert [p.summary["swapped_kb"] for p in result.points] == SWAP_IN_EXPECTED_SWAPPED
    assert [p.summary["kills"] for p in result.points] == [0] * 8
    assert total_peak == sum(SWAP_IN_EXPECTED_PEAK) * iterations
    detail = (
        f"{iterations} rounds × 8 points × {len(SWAP_IN_STEPS)} steps "
        f"(swap_in.fault_kb_per_step × swap_in.decompress_ms_per_mb × swap_in.cost_some_per_mb), "
        f"avg {elapsed / (iterations * 8):.3f} ms/point, "
        f"peak_some={SWAP_IN_EXPECTED_PEAK} swap_in_kb={SWAP_IN_EXPECTED_IN_KB} "
        f"swap_in_ms={SWAP_IN_EXPECTED_MS} swapped_kb={SWAP_IN_EXPECTED_SWAPPED}"
    )
    check_budget("whatif_swap_in_grid", elapsed, SWAP_IN_AXIS_GRID_BUDGET_MS, detail)


def _swap_in_heat_axis_config() -> SimConfig:
    """走查 Z 基准配置：swap_in（解压 5.12 ms/MB、fault 0）+ 热度默认 0.5 / 0.5，无 PSI。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=0,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=0.0,
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )


def _swap_in_heat_axis_processes() -> list[SimProcess]:
    return [
        SimProcess(
            "com.example.cached",
            100,
            900,
            anon_kb=700,
            file_kb=0,
            state=CACHED,
            swapped_kb=600,
            zram_kb=300,
        )
    ]


SWAP_IN_HEAT_AXES = {
    "swap_in_heat.decay": (0.5, 1.0),
    "swap_in_heat.fault_rate": (0.25, 0.5),
}
SWAP_IN_HEAT_STEPS = [(0, 0, [(100, 600)]), (1_000, 0), (2_000, 0, [(100, 150)])]
SWAP_IN_HEAT_EXPECTED_IN_KB = [215, 412, 262, 450]
SWAP_IN_HEAT_EXPECTED_PAGES = [55, 103, 66, 113]
SWAP_IN_HEAT_EXPECTED_MS = [1.075, 2.06, 1.31, 2.25]
SWAP_IN_HEAT_EXPECTED_ZRAM = [193, 94, 169, 75]


def bench_swap_in_heat_axis_grid() -> None:
    """`swap_in_heat.*` 两轴 4 点网格 × 300 轮（走查 Z：decay × fault_rate，三元组 steps 带访问事件）。"""
    iterations = 300
    start = time.perf_counter()
    total_in_kb = 0
    result = None
    for _ in range(iterations):
        result = run_grid(
            _swap_in_heat_axis_config(),
            _swap_in_heat_axis_processes,
            SWAP_IN_HEAT_STEPS,
            SWAP_IN_HEAT_AXES,
            free_kb=1_000,
        )
        total_in_kb += sum(p.summary["swap_in_kb"] for p in result.points)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert result is not None
    assert result.axis_names == ("swap_in_heat.decay", "swap_in_heat.fault_rate")
    assert len(result) == 4
    assert [p.summary["swap_in_kb"] for p in result.points] == SWAP_IN_HEAT_EXPECTED_IN_KB
    assert [p.summary["swap_in_pages"] for p in result.points] == SWAP_IN_HEAT_EXPECTED_PAGES
    assert [p.summary["swap_in_ms"] for p in result.points] == SWAP_IN_HEAT_EXPECTED_MS
    assert [p.summary["zram_used_kb"] for p in result.points] == SWAP_IN_HEAT_EXPECTED_ZRAM
    assert [p.summary["swap_in_heat_peak"] for p in result.points] == [1.0] * 4
    assert [p.summary["kills"] for p in result.points] == [0] * 4
    # 每轮换入合计 215 + 412 + 262 + 450 = 1 339
    assert total_in_kb == 1_339 * iterations
    detail = (
        f"{iterations} rounds × 4 points × {len(SWAP_IN_HEAT_STEPS)} steps "
        f"(swap_in_heat.decay × swap_in_heat.fault_rate, access-event steps), "
        f"avg {elapsed / (iterations * 4):.3f} ms/point, "
        f"swap_in_kb={SWAP_IN_HEAT_EXPECTED_IN_KB} swap_in_pages={SWAP_IN_HEAT_EXPECTED_PAGES} "
        f"swap_in_ms={SWAP_IN_HEAT_EXPECTED_MS} zram_used={SWAP_IN_HEAT_EXPECTED_ZRAM}"
    )
    check_budget(
        "whatif_swap_in_heat_grid",
        elapsed,
        SWAP_IN_HEAT_AXIS_GRID_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_make_config()
    bench_joint_grid()
    bench_sim_axis_grid()
    bench_pivot3_score()
    bench_swap_in_axis_grid()
    bench_swap_in_heat_axis_grid()
    if failures:
        print("BENCH WHATIF FAILED: " + "; ".join(failures))
        return 1
    print("BENCH WHATIF ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
