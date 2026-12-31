#!/usr/bin/env python3
"""PSI 动态模型与 PSI 触发路径微基准：由 GitHub Actions 运行并输出性能数据。

覆盖本轮新增 `sysperf/psi_dynamics.py` 及 `reclaim_sim.py` 的 PSI 触发路径：
- psi_observe：PsiDynamics.observe 的纯循环开销（20 万次，每 64 次 relieve 一次）
- psi_decide_level：lmkd.decide_kill_level 的纯函数调用开销（10 万次）
- psi_sim_rounds：启用 PSI 的 MemorySimulator 300 进程 × 300 步回放，重复 10 轮
  （kswapd 累积 some → CRITICAL → PSI 触发 kill，验证确定性与压力峰值）

用法（在 code/python 目录下）:
    python benchmarks/bench_psi.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.lmkd import CRITICAL, decide_kill_level  # noqa: E402
from sysperf.psi_dynamics import PsiDynamics, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
OBSERVE_BUDGET_MS = 800.0        # 200000 次 observe
DECIDE_LEVEL_BUDGET_MS = 400.0   # 100000 次 decide_kill_level
PSI_SIM_BUDGET_MS = 1500.0       # 300 进程 × 300 步 × 10 轮（PSI 开启）

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_observe() -> None:
    dyn = PsiDynamics()
    actions = [DIRECT_RECLAIM, DIRECT_RECLAIM, KSWAPD, KSWAPD, OK, OK, OK, OK]
    iterations = 200_000
    start = time.perf_counter()
    for i in range(iterations):
        dyn.observe(actions[i & 7])
        if (i & 63) == 63:
            dyn.relieve()
    elapsed = (time.perf_counter() - start) * 1000.0

    assert 0.0 <= dyn.some_avg10 <= dyn.config.some_max
    assert 0.0 <= dyn.full_avg10 <= dyn.config.full_max
    assert dyn.peak_some_avg10 >= 1.0, dyn.peak_some_avg10
    check_budget(
        "psi_observe",
        elapsed,
        OBSERVE_BUDGET_MS,
        f"{iterations} observe calls (+relieve every 64), avg {elapsed / iterations * 1000.0:.3f} us/call, "
        f"peak some={dyn.peak_some_avg10} full={dyn.peak_full_avg10}",
    )


def bench_decide_level() -> None:
    iterations = 100_000
    avail_kb = 300_000
    total_kb = 8 * 1024 * 1024
    counts = [0, 0, 0, 0]
    start = time.perf_counter()
    for i in range(iterations):
        some = float((i * 7) % 100)
        full = float((i * 3) % 60)
        level = decide_kill_level(avail_kb, total_kb, some, psi_full_avg10=full)
        counts[level] += 1
    elapsed = (time.perf_counter() - start) * 1000.0

    assert sum(counts) == iterations, counts
    assert counts[CRITICAL] > 0, counts
    check_budget(
        "psi_decide_level",
        elapsed,
        DECIDE_LEVEL_BUDGET_MS,
        f"{iterations} decide_kill_level calls, avg {elapsed / iterations * 1000.0:.3f} us/call, "
        f"none/low/medium/critical={counts}",
    )


def build_psi_scenario() -> tuple[SimConfig, list[SimProcess]]:
    """300 进程：1/3 active(adj 0)、1/3 cached(adj 900)、1/3 cached(adj 920)。"""
    procs: list[SimProcess] = []
    for i in range(300):
        mod = i % 3
        if mod == 0:
            procs.append(
                SimProcess(f"com.example.active{i}", i, 0, anon_kb=60_000, file_kb=10_000, state=ACTIVE)
            )
        elif mod == 1:
            procs.append(
                SimProcess(f"com.example.cached{i}", i, 900, anon_kb=30_000, file_kb=8_000, state=CACHED)
            )
        else:
            procs.append(
                SimProcess(f"com.example.cached{i}", i, 920, anon_kb=25_000, file_kb=6_000, state=CACHED)
            )
    cfg = SimConfig(
        mem_total_kb=16_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=2_000_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(),
    )
    return cfg, procs


def bench_psi_sim_rounds() -> None:
    cfg, template = build_psi_scenario()
    rounds = 10
    steps = [(i * 1_000, 15_000) for i in range(300)]

    start = time.perf_counter()
    first_summary = None
    for r in range(rounds):
        procs = [
            SimProcess(p.name, p.pid, p.oom_score_adj, p.anon_kb, p.file_kb, p.state)
            for p in template
        ]
        sim = MemorySimulator(cfg, procs)
        if r == 0:
            assert sim.free_kb == 2_100_000, f"unexpected initial free {sim.free_kb}"
        summary = sim.run(steps)
        assert summary["steps"] == 300, summary["steps"]
        assert summary["psi_triggered_steps"] >= 1, summary["psi_triggered_steps"]
        assert summary["kills"] >= 1, summary["kills"]
        assert summary["psi_kills"] == summary["kills"], (
            summary["psi_kills"],
            summary["kills"],
        )
        assert summary["psi_peak_some_avg10"] >= 70.0, summary["psi_peak_some_avg10"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "PSI replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"300 procs × 300 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(ok={first_summary['ok_steps']} kswapd={first_summary['kswapd_steps']} "
        f"direct={first_summary['direct_reclaim_steps']} kills={first_summary['kills']} "
        f"psi_triggered_steps={first_summary['psi_triggered_steps']} "
        f"psi_peak_some={first_summary['psi_peak_some_avg10']} "
        f"psi_peak_full={first_summary['psi_peak_full_avg10']} "
        f"psi_final_some={first_summary['psi_some_avg10']})"
    )
    check_budget("psi_sim_rounds", elapsed, PSI_SIM_BUDGET_MS, detail)


def main() -> int:
    bench_observe()
    bench_decide_level()
    bench_psi_sim_rounds()
    if failures:
        print("BENCH PSI FAILED: " + "; ".join(failures))
        return 1
    print("BENCH PSI ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
