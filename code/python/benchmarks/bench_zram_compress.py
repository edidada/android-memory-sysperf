#!/usr/bin/env python3
"""zram 非线性压缩 / 解压耗时 + 按代价选换出对象微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/zram_compress.py`（`ZramCompressModel`）与 `reclaim_sim.SimConfig.zram_compress`
（knowledge/12 7.19 节）：
- zram_compress_model：2000 轮 × 64 个进程的纯折算（c = (1.0, 0.75, 0.5)[i % 3]，每进程
  `effective_ratio(3.0,c) + compress_ms(300,c) + decompress_ms(200,c) + cost_per_freed_kb(3.0,c)`）：
  c=1.0 → 3.0 + 1.5 + 1.0 + 0.0075 = 5.5075（22 个）、c=0.75 → 2.0 + 1.875 + 0.775 + 0.0125 = 4.6625（21 个）、
  c=0.5 → 1.5 + 2.25 + 0.55 + 0.0225 = 4.3225（21 个）→ 每轮合计 309.85、2000 轮累计 619 700
- zram_compress_sim：200 轮 × 走查 AB 的 2 步单进程回放（`zram_compress=ZramCompressConfig(5.12, 10.24,
  5.12, 0.512)` + `swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0,
  cost_some_per_mb=0.0)`，c=0.5），断言步 1 换出 300（compress 2.25）、步 2 换入 100（decompress 0.275）
  再换出 102（compress 0.765），汇总 `swapped_kb=402 / zram_compress_ms=3.015 / zram_decompress_ms=0.275 /
  zram_used_kb=202 / min_free_kb=500 / swap_in_kb=100` 与累计 402 × 轮数
- zram_cost_order_sim：200 轮 × 走查 AC（costly c=0.5 adj 950 vs cheap c=1.0 adj 900，各跑一次
  order="adj" 与 "cost"），断言 adj `swapped_kb=300 / zram_used_kb=200 / zram_compress_ms=2.25`、
  cost `swapped_kb=150 / zram_used_kb=50 / zram_compress_ms=0.75`，累计 300 × 轮数 / 150 × 轮数

用法（在 code/python 目录下）:
    python benchmarks/bench_zram_compress.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.swapin import SwapInConfig  # noqa: E402
from sysperf.zram_compress import (  # noqa: E402
    ORDER_ADJ,
    ORDER_COST,
    ZramCompressConfig,
    ZramCompressModel,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
ZRAM_COMPRESS_MODEL_BUDGET_MS = 2000.0  # 2000 轮 × 64 进程 × 4 个纯折算方法
ZRAM_COMPRESS_SIM_BUDGET_MS = 2500.0  # 200 轮 × 走查 AB 2 步（单进程 + 换出/换入）
ZRAM_COST_ORDER_SIM_BUDGET_MS = 2000.0  # 200 轮 × 走查 AC（adj / cost 各一次单步回放）

MODEL_ROUNDS = 2000
MODEL_PROCESSES = 64
SIM_ROUNDS = 200

BASE = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_zram_compress_model() -> None:
    model = ZramCompressModel(ZramCompressConfig(**BASE))
    cs = (1.0, 0.75, 0.5)
    start = time.perf_counter()
    acc = 0.0
    last_round = 0.0
    for _ in range(MODEL_ROUNDS):
        total = 0.0
        for i in range(MODEL_PROCESSES):
            c = cs[i % 3]
            total += (
                model.effective_ratio(3.0, c)
                + model.compress_ms(300, c)
                + model.decompress_ms(200, c)
                + model.cost_per_freed_kb(3.0, c)
            )
        last_round = round(total, 6)
        acc += last_round
    elapsed = (time.perf_counter() - start) * 1000.0

    # c=1.0：3.0 + 1.5 + 1.0 + 0.0075 = 5.5075（i%3==0 共 22 个）
    # c=0.75：2.0 + 1.875 + 0.775 + 0.0125 = 4.6625（21 个）
    # c=0.5：1.5 + 2.25 + 0.55 + 0.0225 = 4.3225（21 个）
    # 每轮 22×5.5075 + 21×4.6625 + 21×4.3225 = 121.165 + 97.9125 + 90.7725 = 309.85
    assert last_round == 309.85
    assert abs(acc - 309.85 * MODEL_ROUNDS) < 1e-3
    detail = (
        f"{MODEL_ROUNDS} iterations × {MODEL_PROCESSES} processes "
        f"(effective_ratio + compress_ms + decompress_ms + cost_per_freed_kb), "
        f"per-round total={last_round} (22×5.5075 + 21×4.6625 + 21×4.3225), "
        f"cumulative={acc:.1f}; avg {elapsed / (MODEL_ROUNDS * MODEL_PROCESSES):.6f} ms/process-round"
    )
    check_budget("zram_compress_model", elapsed, ZRAM_COMPRESS_MODEL_BUDGET_MS, detail)


def _ab_cfg() -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0
        ),
        zram_compress=ZramCompressConfig(**BASE),
    )


def _ab_process() -> SimProcess:
    return SimProcess(
        "com.example.mid",
        100,
        900,
        anon_kb=900,
        file_kb=0,
        state=CACHED,
        compressibility=0.5,
    )


def bench_zram_compress_sim() -> None:
    start = time.perf_counter()
    swapped_total = 0
    last_summary: dict = {}
    for _ in range(SIM_ROUNDS):
        sim = MemorySimulator(_ab_cfg(), [_ab_process()], free_kb=400)
        r1 = sim.step(0, 0)
        r2 = sim.step(0, 1_000)
        # 步 1：r=1.5、x=300、cost=200、free=500、compress=2.25
        assert r1.swapped_kb == 300 and r1.zram_used_kb == 200 and r1.free_kb == 500
        assert r1.zram_compress_ms == 2.25 and r1.zram_decompress_ms == 0.0
        # 步 2：换入 100（c=66、decompress 0.275）→ free 466 → kswapd 换出 102（cost=68、compress 0.765）
        assert r2.swap_in_kb == 100 and r2.swap_in_pages == 25
        assert r2.zram_decompress_ms == 0.275
        assert r2.swapped_kb == 102 and r2.zram_used_kb == 202
        assert r2.free_kb == 500 and r2.zram_compress_ms == 0.765
        summary = sim.summary()
        swapped_total += summary["swapped_kb"]
        last_summary = summary
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_summary["swapped_kb"] == 402
    assert last_summary["zram_used_kb"] == 202
    assert last_summary["zram_peak_kb"] == 202
    assert last_summary["zram_compress_ms"] == 3.015
    assert last_summary["zram_decompress_ms"] == 0.275
    assert last_summary["swap_in_kb"] == 100
    assert last_summary["swap_in_pages"] == 25
    assert last_summary["min_free_kb"] == 500
    assert last_summary["kswapd_steps"] == 2
    assert last_summary["kills"] == 0 and last_summary["ok_steps"] == 0
    # 每轮换出 300 + 102 = 402
    assert swapped_total == 402 * SIM_ROUNDS
    detail = (
        f"{SIM_ROUNDS} iterations × walkthrough AB 2 steps (single process c=0.5), "
        f"avg {elapsed / SIM_ROUNDS:.4f} ms/round; swapped_kb={last_summary['swapped_kb']} "
        f"zram_used={last_summary['zram_used_kb']} zram_compress_ms={last_summary['zram_compress_ms']} "
        f"zram_decompress_ms={last_summary['zram_decompress_ms']} "
        f"swap_in_kb={last_summary['swap_in_kb']} min_free={last_summary['min_free_kb']}"
    )
    check_budget("zram_compress_sim", elapsed, ZRAM_COMPRESS_SIM_BUDGET_MS, detail)


def _ac_cfg(order: str) -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        zram_compress=ZramCompressConfig(order=order, **BASE),
    )


def _ac_processes() -> list[SimProcess]:
    return [
        SimProcess(
            "com.example.costly",
            100,
            950,
            anon_kb=600,
            file_kb=0,
            state=CACHED,
            compressibility=0.5,
        ),
        SimProcess(
            "com.example.cheap",
            101,
            900,
            anon_kb=600,
            file_kb=0,
            state=CACHED,
            compressibility=1.0,
        ),
    ]


def bench_zram_cost_order_sim() -> None:
    start = time.perf_counter()
    adj_swapped_total = 0
    cost_swapped_total = 0
    adj_zram_total = 0
    cost_zram_total = 0
    adj_compress_total = 0.0
    cost_compress_total = 0.0
    for _ in range(SIM_ROUNDS):
        sim_adj = MemorySimulator(_ac_cfg(ORDER_ADJ), _ac_processes(), free_kb=400)
        r_adj = sim_adj.step(0, 0)
        assert r_adj.swapped_kb == 300 and r_adj.zram_used_kb == 200
        assert r_adj.free_kb == 500 and r_adj.zram_compress_ms == 2.25
        s_adj = sim_adj.summary()
        assert s_adj["zram_peak_kb"] == 200 and s_adj["min_free_kb"] == 500 and s_adj["kills"] == 0
        adj_swapped_total += s_adj["swapped_kb"]
        adj_zram_total += s_adj["zram_used_kb"]
        adj_compress_total += s_adj["zram_compress_ms"]

        sim_cost = MemorySimulator(_ac_cfg(ORDER_COST), _ac_processes(), free_kb=400)
        r_cost = sim_cost.step(0, 0)
        assert r_cost.swapped_kb == 150 and r_cost.zram_used_kb == 50
        assert r_cost.free_kb == 500 and r_cost.zram_compress_ms == 0.75
        s_cost = sim_cost.summary()
        assert s_cost["zram_peak_kb"] == 50 and s_cost["min_free_kb"] == 500 and s_cost["kills"] == 0
        cost_swapped_total += s_cost["swapped_kb"]
        cost_zram_total += s_cost["zram_used_kb"]
        cost_compress_total += s_cost["zram_compress_ms"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert adj_swapped_total == 300 * SIM_ROUNDS
    assert cost_swapped_total == 150 * SIM_ROUNDS
    assert adj_zram_total == 200 * SIM_ROUNDS
    assert cost_zram_total == 50 * SIM_ROUNDS
    assert adj_compress_total == 2.25 * SIM_ROUNDS
    assert cost_compress_total == 0.75 * SIM_ROUNDS
    detail = (
        f"{SIM_ROUNDS} iterations × walkthrough AC (adj vs cost, 2 processes each), "
        f"avg {elapsed / SIM_ROUNDS:.4f} ms/round(pair); "
        f"adj swapped={adj_swapped_total // SIM_ROUNDS} zram_used={adj_zram_total // SIM_ROUNDS} "
        f"compress_ms={adj_compress_total / SIM_ROUNDS}; "
        f"cost swapped={cost_swapped_total // SIM_ROUNDS} zram_used={cost_zram_total // SIM_ROUNDS} "
        f"compress_ms={cost_compress_total / SIM_ROUNDS}"
    )
    check_budget("zram_cost_order_sim", elapsed, ZRAM_COST_ORDER_SIM_BUDGET_MS, detail)


def main() -> int:
    bench_zram_compress_model()
    bench_zram_compress_sim()
    bench_zram_cost_order_sim()
    if failures:
        print("BENCH ZRAM_COMPRESS FAILED: " + "; ".join(failures))
        return 1
    print("BENCH ZRAM_COMPRESS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
