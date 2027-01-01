#!/usr/bin/env python3
"""zram 非线性压缩 CPU 代价 → some 反馈微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `zram_compress.ZramCompressModel.cost_some` + `reclaim_sim` 的压缩代价 some 反馈
（knowledge/12 7.21 节）：
- zram_some_cost_helper：2000 轮 × 64 进程的 `compress_ms(300, c)` → `cost_some(ms)` 纯折算
  （系数 4.0，c = (1.0, 0.75, 0.5)[i % 3]：1.5→6.0（22 个）、1.875→7.5（21 个）、2.25→9.0（21 个）
  → 每轮 478.5、2000 轮累计 957 000）
- zram_some_feedback_sim：200 轮 × 走查 BD 的 2 步单进程回放（默认 PSI + 系数 4.0 + c=0.5），逐轮断言
  步 1 `cost 9.0 / some 11.0`、步 2 `cost 3.06 / some 16.06`，汇总 `swapped_kb=402 / zram_compress_ms=3.015 /
  zram_compress_cost_some=12.06 / psi_peak_some_avg10=16.06 / psi_some_avg10=16.06 / min_free_kb=500`，
  累计 swapped 402×轮数、代价 12.06×轮数（round 3）
- zram_some_escalation_scan：100 轮 × 走查 BG 的 what-if 扫描（`zram_compress.some_per_compress_ms` ∈
  (0.0, 4.0, 16.0, 17.0, 32.0)，mem_total 4 000，1 步），逐轮断言代价 `[0.0, 9.0, 36.0, 38.25, 72.0]`、
  峰值 some `[2.0, 11.0, 38.0, 40.25, 74.0]`、kills `[0, 0, 0, 0, 1]`，累计代价 155.25×轮数、kills 1×轮数
- zram_some_backpressure_sim：200 轮 × 走查 BH 的 2 步反压回路（some_threshold 10.0 / 余量 100 / 系数 4.0），
  逐轮断言 `backpressure_steps=1 / swapped_kb=702 / zram_used_kb=402 / zram_compress_ms=5.265 /
  zram_compress_cost_some=21.06 / psi_peak_some_avg10=25.06`，累计 swapped 702×轮数、代价 21.06×轮数

用法（在 code/python 目录下）:
    python benchmarks/bench_zram_compress_some.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.lmkd_whatif import run_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.swapin import SwapInConfig  # noqa: E402
from sysperf.zram_compress import ZramCompressConfig, ZramCompressModel  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
ZRAM_SOME_HELPER_BUDGET_MS = 2000.0  # 2000 轮 × 64 进程 × 2 个纯折算方法
ZRAM_SOME_FEEDBACK_SIM_BUDGET_MS = 2500.0  # 200 轮 × 走查 BD 2 步（单进程 + 换出/换入 + PSI）
ZRAM_SOME_ESCALATION_SCAN_BUDGET_MS = 3000.0  # 100 轮 × 走查 BG 的 5 点 what-if 扫描
ZRAM_SOME_BACKPRESSURE_SIM_BUDGET_MS = 2500.0  # 200 轮 × 走查 BH 2 步（反压回路）

HELPER_ROUNDS = 2000
HELPER_PROCESSES = 64
SIM_ROUNDS = 200
SCAN_ROUNDS = 100

BASE = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)
SOME_K = 4.0

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_zram_some_cost_helper() -> None:
    model = ZramCompressModel(ZramCompressConfig(some_per_compress_ms=SOME_K, **BASE))
    cs = (1.0, 0.75, 0.5)
    start = time.perf_counter()
    acc = 0.0
    last_round = 0.0
    for _ in range(HELPER_ROUNDS):
        total = 0.0
        for i in range(HELPER_PROCESSES):
            c = cs[i % 3]
            total += model.cost_some(model.compress_ms(300, c))
        last_round = round(total, 6)
        acc += last_round
    elapsed = (time.perf_counter() - start) * 1000.0

    # c=1.0：compress 1.5 → 6.0（i%3==0 共 22 个）；c=0.75：1.875 → 7.5（21 个）；c=0.5：2.25 → 9.0（21 个）
    # 每轮 22×6.0 + 21×7.5 + 21×9.0 = 132 + 157.5 + 189 = 478.5
    assert last_round == 478.5
    assert abs(acc - 478.5 * HELPER_ROUNDS) < 1e-3
    detail = (
        f"{HELPER_ROUNDS} iterations × {HELPER_PROCESSES} processes "
        f"(compress_ms(300, c) → cost_some, k={SOME_K}), per-round total={last_round} "
        f"(22×6.0 + 21×7.5 + 21×9.0), cumulative={acc:.1f}; "
        f"avg {elapsed / (HELPER_ROUNDS * HELPER_PROCESSES):.6f} ms/process-round"
    )
    check_budget("zram_some_cost_helper", elapsed, ZRAM_SOME_HELPER_BUDGET_MS, detail)


def _cfg(
    k: float,
    *,
    mem_total_kb: int = 20_000,
    psi: bool = True,
    psi_backpressure: PsiBackpressureConfig | None = None,
) -> SimConfig:
    return SimConfig(
        mem_total_kb=mem_total_kb,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig() if psi else None,
        swap_total_kb=0,
        psi_backpressure=psi_backpressure,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0
        ),
        zram_compress=ZramCompressConfig(some_per_compress_ms=k, **BASE),
    )


def _members() -> list[SimProcess]:
    return [
        SimProcess(
            "com.example.mid",
            100,
            900,
            anon_kb=900,
            file_kb=0,
            state=CACHED,
            compressibility=0.5,
        )
    ]


def bench_zram_some_feedback_sim() -> None:
    start = time.perf_counter()
    swapped_total = 0
    cost_total = 0.0
    some_total = 0.0
    last_summary: dict = {}
    for _ in range(SIM_ROUNDS):
        sim = MemorySimulator(_cfg(SOME_K), _members(), free_kb=400)
        r1 = sim.step(0, 0)
        assert r1.zram_compress_ms == 2.25 and r1.zram_compress_cost_some == 9.0
        assert r1.psi_some_avg10 == 11.0 and r1.psi_level == "medium" and r1.kills == ()
        r2 = sim.step(0, 1_000)
        assert r2.zram_decompress_ms == 0.275 and r2.zram_compress_ms == 0.765
        assert r2.zram_compress_cost_some == 3.06 and r2.psi_some_avg10 == 16.06
        assert r2.psi_level == "medium" and r2.kills == ()
        summary = sim.summary()
        swapped_total += summary["swapped_kb"]
        cost_total = round(cost_total + summary["zram_compress_cost_some"], 3)
        some_total = round(some_total + summary["psi_some_avg10"], 3)
        last_summary = summary
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_summary["swapped_kb"] == 402
    assert last_summary["zram_used_kb"] == 202
    assert last_summary["zram_compress_ms"] == 3.015
    assert last_summary["zram_decompress_ms"] == 0.275
    assert last_summary["zram_compress_cost_some"] == 12.06
    assert last_summary["psi_some_avg10"] == 16.06
    assert last_summary["psi_peak_some_avg10"] == 16.06
    assert last_summary["min_free_kb"] == 500
    assert last_summary["kills"] == 0
    assert swapped_total == 402 * SIM_ROUNDS
    assert cost_total == round(12.06 * SIM_ROUNDS, 3)
    assert some_total == round(16.06 * SIM_ROUNDS, 3)
    detail = (
        f"{SIM_ROUNDS} iterations × walkthrough BD 2 steps (c=0.5, k={SOME_K}, default PSI), "
        f"avg {elapsed / SIM_ROUNDS:.4f} ms/round; swapped_kb={last_summary['swapped_kb']} "
        f"zram_compress_ms={last_summary['zram_compress_ms']} "
        f"cost_some={last_summary['zram_compress_cost_some']} "
        f"psi_some={last_summary['psi_some_avg10']} psi_peak={last_summary['psi_peak_some_avg10']} "
        f"min_free={last_summary['min_free_kb']}"
    )
    check_budget("zram_some_feedback_sim", elapsed, ZRAM_SOME_FEEDBACK_SIM_BUDGET_MS, detail)


def bench_zram_some_escalation_scan() -> None:
    start = time.perf_counter()
    cost_total = 0.0
    kill_total = 0
    last_grid = None
    for _ in range(SCAN_ROUNDS):
        grid = run_grid(
            _cfg(0.0, mem_total_kb=4_000),
            _members,
            [(0, 0)],
            {"zram_compress.some_per_compress_ms": (0.0, 4.0, 16.0, 17.0, 32.0)},
            free_kb=400,
        )
        assert grid.axis_names == ("zram_compress.some_per_compress_ms",)
        assert grid.values("zram_compress_cost_some") == [0.0, 9.0, 36.0, 38.25, 72.0]
        assert grid.values("psi_peak_some_avg10") == [2.0, 11.0, 38.0, 40.25, 74.0]
        assert grid.values("psi_some_avg10") == [2.0, 11.0, 38.0, 40.25, 29.6]
        assert grid.values("kills") == [0, 0, 0, 0, 1]
        assert [p.kill_steps for p in grid.points] == [(), (), (), (), (1,)]
        cost_total = round(cost_total + sum(grid.values("zram_compress_cost_some")), 3)
        kill_total += sum(grid.values("kills"))
        last_grid = grid
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_grid is not None
    assert last_grid.values("swapped_kb") == [300] * 5
    assert last_grid.values("zram_used_kb") == [200, 200, 200, 200, 0]
    assert cost_total == round(155.25 * SCAN_ROUNDS, 3)
    assert kill_total == SCAN_ROUNDS
    detail = (
        f"{SCAN_ROUNDS} iterations × walkthrough BG 5-point what-if scan "
        f"(zram_compress.some_per_compress_ms ∈ 0/4/16/17/32, mem_total=4000, 1 step), "
        f"avg {elapsed / SCAN_ROUNDS:.4f} ms/round; cost_some=0/9/36/38.25/72 "
        f"psi_peak=2/11/38/40.25/74 kills=0/0/0/0/1; cumulative cost={cost_total} kills={kill_total}"
    )
    check_budget("zram_some_escalation_scan", elapsed, ZRAM_SOME_ESCALATION_SCAN_BUDGET_MS, detail)


def bench_zram_some_backpressure_sim() -> None:
    bp = PsiBackpressureConfig(some_threshold=10.0, full_threshold=100.0, target_margin_kb=100)
    start = time.perf_counter()
    swapped_total = 0
    cost_total = 0.0
    last_summary: dict = {}
    for _ in range(SIM_ROUNDS):
        sim = MemorySimulator(_cfg(SOME_K, psi_backpressure=bp), _members(), free_kb=400)
        r1 = sim.step(0, 0)
        assert r1.backpressure is False and r1.psi_some_avg10 == 11.0
        r2 = sim.step(0, 1_000)
        assert r2.backpressure is True and r2.backpressure_swapped_kb == 300
        assert r2.swapped_kb == 402 and r2.zram_compress_ms == 3.015
        assert r2.zram_compress_cost_some == 12.06 and r2.psi_some_avg10 == 25.06
        summary = sim.summary()
        swapped_total += summary["swapped_kb"]
        cost_total = round(cost_total + summary["zram_compress_cost_some"], 3)
        last_summary = summary
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_summary["swapped_kb"] == 702
    assert last_summary["zram_used_kb"] == 402
    assert last_summary["zram_peak_kb"] == 402
    assert last_summary["backpressure_steps"] == 1
    assert last_summary["zram_compress_ms"] == 5.265
    assert last_summary["zram_compress_cost_some"] == 21.06
    assert last_summary["psi_some_avg10"] == 25.06
    assert last_summary["psi_peak_some_avg10"] == 25.06
    assert last_summary["min_free_kb"] == 500  # 步 1 末 free 500 < 步 2 末 600
    assert last_summary["kills"] == 0
    assert swapped_total == 702 * SIM_ROUNDS
    assert cost_total == round(21.06 * SIM_ROUNDS, 3)
    detail = (
        f"{SIM_ROUNDS} iterations × walkthrough BH 2 steps (some_threshold=10.0, margin=100, k={SOME_K}), "
        f"avg {elapsed / SIM_ROUNDS:.4f} ms/round; backpressure_steps=1 swapped_kb=702 "
        f"zram_used={last_summary['zram_used_kb']} zram_compress_ms={last_summary['zram_compress_ms']} "
        f"cost_some={last_summary['zram_compress_cost_some']} psi_peak={last_summary['psi_peak_some_avg10']} "
        f"min_free={last_summary['min_free_kb']}"
    )
    check_budget("zram_some_backpressure_sim", elapsed, ZRAM_SOME_BACKPRESSURE_SIM_BUDGET_MS, detail)


def main() -> int:
    bench_zram_some_cost_helper()
    bench_zram_some_feedback_sim()
    bench_zram_some_escalation_scan()
    bench_zram_some_backpressure_sim()
    if failures:
        print("BENCH ZRAM_COMPRESS_SOME FAILED: " + "; ".join(failures))
        return 1
    print("BENCH ZRAM_COMPRESS_SOME ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
