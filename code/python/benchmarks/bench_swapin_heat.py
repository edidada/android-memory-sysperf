#!/usr/bin/env python3
"""按访问热度的换入率（事件驱动换入）微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/swapin_heat.py`（`SwapInHeatModel`）与 `reclaim_sim.SimConfig.swap_in_heat`（knowledge/12 7.17 节）：
- swap_in_heat_model：2000 轮 × 64 个进程的纯折算（`next_heat(0.5, 100, 400)` = 0.25 + 0.25 = 0.5、
  `fault_kb(0.5, (i+1)×10, 400)`：换入率上限 `floor(400 × 0.5 × 0.5) = 100`，访问 10..90 被需求封顶（450）、
  访问 100..640 共 55 个被换入率封顶到 100（5 500）），断言每轮合计 5 950、热度与换入量逐进程不变
- swap_in_heat_sim：200 轮 × 走查 M 的 4 步单进程回放（`swap_in_heat=SwapInHeatConfig(0.5, 0.5)` +
  `swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0)`，
  访问事件 300 / 450 / 无 / 50），断言换入 150 / 225 / 0 / 50、`swap_in_kb=425`、`swap_in_pages=108`、
  `swap_in_ms=2.125`、`free_kb=787`、`zram_used_kb=88`、`heat_peak=1.0` 与累计 425 × 轮数

用法（在 code/python 目录下）:
    python benchmarks/bench_swapin_heat.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.swapin import SwapInConfig  # noqa: E402
from sysperf.swapin_heat import SwapInHeatConfig, SwapInHeatModel  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
SWAP_IN_HEAT_MODEL_BUDGET_MS = 2000.0  # 2000 轮 × 64 进程 × (next_heat + fault_kb)
SWAP_IN_HEAT_SIM_BUDGET_MS = 2500.0  # 200 轮 × 走查 M 4 步（单进程 + 访问事件）

MODEL_ITERATIONS = 2000
MODEL_PROCESSES = 64
SIM_ITERATIONS = 200

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_swapin_heat_model() -> None:
    model = SwapInHeatModel(SwapInHeatConfig(decay=0.5, fault_rate=0.5))
    start = time.perf_counter()
    per_round_total = 0
    for _ in range(MODEL_ITERATIONS):
        round_total = 0
        for i in range(MODEL_PROCESSES):
            heat = model.next_heat(0.5, 100, 400)
            round_total += model.fault_kb(heat, (i + 1) * 10, 400)
        per_round_total = round_total
    elapsed = (time.perf_counter() - start) * 1000.0

    # next_heat(0.5, 100, 400) = 0.25 + 0.25 = 0.5（仍是半热）；fault_kb(0.5, accessed, 400)：
    #   cap = floor(400 × 0.5 × 0.5) = 100 → 访问 10..90 的 i = 0..8 被需求封顶（10+20+…+90 = 450），
    #   访问 100..640 的 i = 9..63 共 55 个都被换入率封顶到 100（55 × 100 = 5 500）→ 每轮 5 950。
    assert per_round_total == 5_950
    detail = (
        f"{MODEL_ITERATIONS} iterations × {MODEL_PROCESSES} processes "
        f"(next_heat + fault_kb), per-round total={per_round_total} "
        f"(demand-capped 450 + rate-capped 55 × 100 = 5 500); "
        f"avg {elapsed / (MODEL_ITERATIONS * MODEL_PROCESSES):.6f} ms/call-pair"
    )
    check_budget(
        "swap_in_heat_model", elapsed, SWAP_IN_HEAT_MODEL_BUDGET_MS, detail
    )


def _m_process() -> SimProcess:
    return SimProcess(
        "com.example.cached",
        100,
        900,
        anon_kb=700,
        file_kb=0,
        state=CACHED,
        swapped_kb=600,
        zram_kb=300,
    )


def _m_cfg() -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )


def bench_swapin_heat_sim() -> None:
    start = time.perf_counter()
    swap_in_total = 0
    last_summary: dict = {}
    for _ in range(SIM_ITERATIONS):
        sim = MemorySimulator(_m_cfg(), [_m_process()], free_kb=1_000)
        r1 = sim.step(0, 0, accesses=[(100, 300)])
        r2 = sim.step(0, 1_000, accesses=[(100, 450)])
        r3 = sim.step(0, 2_000)
        r4 = sim.step(0, 3_000, accesses=[(100, 50)])
        assert [r.swap_in_kb for r in (r1, r2, r3, r4)] == [150, 225, 0, 50]
        assert [r.zram_used_kb for r in (r1, r2, r3, r4)] == [225, 113, 113, 88]
        assert [r.free_kb for r in (r1, r2, r3, r4)] == [925, 812, 812, 787]
        summary = sim.summary()
        swap_in_total += summary["swap_in_kb"]
        last_summary = summary
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_summary["swap_in_kb"] == 425
    assert last_summary["swap_in_pages"] == 108
    assert last_summary["swap_in_ms"] == 2.125
    assert last_summary["swap_in_cost_some"] == 0.0
    assert last_summary["swap_in_steps"] == 3
    assert last_summary["swap_in_heat_mode"] is True
    assert last_summary["swap_in_heat_peak"] == 1.0
    assert last_summary["zram_used_kb"] == 88
    assert last_summary["min_free_kb"] == 787
    assert last_summary["kills"] == 0 and last_summary["ok_steps"] == 4
    # 每轮换入 150 + 225 + 0 + 50 = 425
    assert swap_in_total == 425 * SIM_ITERATIONS
    detail = (
        f"{SIM_ITERATIONS} iterations × walkthrough M 4 steps (single process, "
        f"access events 300 / 450 / none / 50), avg {elapsed / SIM_ITERATIONS:.4f} ms/round; "
        f"swap_in_kb={last_summary['swap_in_kb']} swap_in_pages={last_summary['swap_in_pages']} "
        f"swap_in_ms={last_summary['swap_in_ms']} swap_in_steps={last_summary['swap_in_steps']} "
        f"zram_used={last_summary['zram_used_kb']} min_free={last_summary['min_free_kb']} "
        f"heat_peak={last_summary['swap_in_heat_peak']}"
    )
    check_budget("swap_in_heat_sim", elapsed, SWAP_IN_HEAT_SIM_BUDGET_MS, detail)


def main() -> int:
    bench_swapin_heat_model()
    bench_swapin_heat_sim()
    if failures:
        print("BENCH SWAP_IN_HEAT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH SWAP_IN_HEAT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
