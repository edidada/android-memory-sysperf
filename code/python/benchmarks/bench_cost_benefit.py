#!/usr/bin/env python3
"""换出代价推广（scope=all）与代价-收益联合扫描预设微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/swap_cost.py` + `reclaim_sim.SimConfig.swap_cost` 与 `sysperf/cost_benefit.py`：
- swap_cost_all_rounds：1000 轮 × 2 组（`scope="backpressure"` vs `scope="all"`，系数 2.56 / 5.12）
  × 走查 E/F 的 2 步分配序列，断言两组各自的 `psi_peak_some_avg10`（25.0 / 26.0）、
  `swap_compress_ms`（4.0 / 6.0）、`swap_cost_some`（2.0 / 3.0）与一致的换出账本（`swapped_kb=1200`、`kills=0`）
- cost_benefit_grid：500 轮 × 走查 G 的 2×2 代价-收益网格（`some_threshold ∈ {6.0, 20.0}` ×
  `swap_cost_some_per_mb ∈ {0.0, 2.56}`，`compress_ms_per_mb=5.12`、`scope="all"`），
  含 `run_grid` 校验、4 点回放、`CostBenefitRow` 展开与 `pareto()` 前沿计算

用法（在 code/python 目录下）:
    python benchmarks/bench_cost_benefit.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.cost_benefit import run_cost_benefit_scan  # noqa: E402
from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SCOPE_BACKPRESSURE, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
SWAP_COST_ALL_BUDGET_MS = 1500.0  # 1000 轮 × 2 组 × 2 步（含 scope=all / backpressure 两组 MemorySimulator）
COST_BENEFIT_GRID_BUDGET_MS = 2000.0  # 500 轮 × 2×2 网格（4 点 × 2 步 + pareto）

E_STEPS = [(0, 350), (1_000, 350)]

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _e_cfg(scope: str, compress_ms_per_mb: float = 5.12) -> SimConfig:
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
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56,
            compress_ms_per_mb=compress_ms_per_mb,
            scope=scope,
        ),
        swap_total_kb=0,
    )


def _e_process() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


def bench_swap_cost_all_rounds() -> None:
    """1000 轮 × 2 组（scope=backpressure / all）× 2 步：验证全部换出计代价的只加费用不改账本。"""
    rounds = 1_000
    bp_peak = 0.0
    all_peak = 0.0
    bp_compress = 0.0
    all_compress = 0.0
    bp_cost_some = 0.0
    all_cost_some = 0.0
    start = time.perf_counter()
    for _ in range(rounds):
        sim_bp = MemorySimulator(
            _e_cfg(SCOPE_BACKPRESSURE), [_e_process()], free_kb=600
        )
        s_bp = sim_bp.run(E_STEPS)
        sim_all = MemorySimulator(_e_cfg(SCOPE_ALL), [_e_process()], free_kb=600)
        s_all = sim_all.run(E_STEPS)
        bp_peak += s_bp["psi_peak_some_avg10"]
        all_peak += s_all["psi_peak_some_avg10"]
        bp_compress += s_bp["swap_compress_ms"]
        all_compress += s_all["swap_compress_ms"]
        bp_cost_some += s_bp["swap_cost_some"]
        all_cost_some += s_all["swap_cost_some"]
    elapsed = (time.perf_counter() - start) * 1000.0

    # 逐轮累加的前提：每轮结果完全确定
    assert bp_peak == 25.0 * rounds, bp_peak
    assert all_peak == 26.0 * rounds, all_peak
    assert bp_compress == 4.0 * rounds, bp_compress
    assert all_compress == 6.0 * rounds, all_compress
    assert bp_cost_some == 2.0 * rounds, bp_cost_some
    assert all_cost_some == 3.0 * rounds, all_cost_some
    # 两组回收账本 / 反压账本完全一致（scope 只影响计费）
    for key in (
        "swapped_kb",
        "backpressure_swapped_kb",
        "reclaimed_file_kb",
        "zram_used_kb",
        "min_free_kb",
        "kills",
        "backpressure_steps",
        "backpressure_compress_ms",
        "steps",
    ):
        assert s_bp[key] == s_all[key], key
    assert s_all["swapped_kb"] == 1_200 and s_all["backpressure_swapped_kb"] == 800
    assert s_all["kills"] == 0 and s_all["psi_peak_some_avg10"] == 26.0
    detail = (
        f"{rounds} rounds × 2 groups × 2 steps, avg {elapsed / (rounds * 2):.4f} ms/2-step run; "
        f"bp: peak_some=25.0 compress=4.0 cost_some=2.0; "
        f"all: peak_some=26.0 compress=6.0 cost_some=3.0; swapped_kb=1200 bp_swapped=800 kills=0"
    )
    check_budget("swap_cost_all_rounds", elapsed, SWAP_COST_ALL_BUDGET_MS, detail)


def bench_cost_benefit_grid() -> None:
    """500 轮 × 走查 G 的 2×2 网格：run_grid 回放 + CostBenefitRow 展开 + pareto 前沿。"""
    base = _e_cfg(SCOPE_ALL)
    iterations = 500
    start = time.perf_counter()
    report = None
    for _ in range(iterations):
        report = run_cost_benefit_scan(
            base,
            lambda: [_e_process()],
            E_STEPS,
            some_thresholds=(6.0, 20.0),
            swap_cost_some_per_mb=(0.0, 2.56),
            free_kb=600,
        )
        front = report.pareto()
    elapsed = (time.perf_counter() - start) * 1000.0

    assert report is not None
    assert len(report.rows) == 4
    assert [r.peak_some for r in report.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_compress_ms for r in report.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in report.rows] == [6.0, 6.0, 6.0, 6.0]
    assert [r.swapped_kb for r in report.rows] == [1_200, 1_200, 1_200, 1_200]
    assert [r.kills for r in report.rows] == [0, 0, 0, 0]
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in front] == [
        (6.0, 0.0),
        (20.0, 0.0),
    ]
    detail = (
        f"{iterations} iterations × 2×2 grid (4 points × {len(E_STEPS)} steps + pareto), "
        f"avg {elapsed / (iterations * 4):.4f} ms/point; "
        f"peak_some={[r.peak_some for r in report.rows]} "
        f"bp_compress={[r.backpressure_compress_ms for r in report.rows]} "
        f"pareto={[(r.some_threshold, r.swap_cost_some_per_mb) for r in front]}"
    )
    check_budget("cost_benefit_grid", elapsed, COST_BENEFIT_GRID_BUDGET_MS, detail)


def main() -> int:
    bench_swap_cost_all_rounds()
    bench_cost_benefit_grid()
    if failures:
        print("BENCH COST_BENEFIT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH COST_BENEFIT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
