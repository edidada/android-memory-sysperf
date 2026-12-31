#!/usr/bin/env python3
"""PSI 动态模型与 PSI 触发路径微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/psi_dynamics.py` 及 `reclaim_sim.py` 的 PSI 触发路径 / PSI 反压回收（knowledge/12 7.4）：
- psi_observe：PsiDynamics.observe 的纯循环开销（20 万次，每 64 次 relieve 一次）
- psi_decide_level：lmkd.decide_kill_level 的纯函数调用开销（10 万次）
- psi_sim_rounds：启用 PSI 的 MemorySimulator 300 进程 × 300 步回放，重复 10 轮
  （kswapd 累积 some → CRITICAL → PSI 触发 kill，验证确定性与压力峰值）
- psi_direct_full_rounds：连续 direct_reclaim → full 累积 → `psi_critical` kill 的高压力场景，
  重复 200 轮（5 步 × 每步分配 1000 kB：连续 5 个 direct 让 some/full 到 75/48，杀占 1000 kB zram 的 victim）
- psi_backpressure_rounds：PSI 反压回收（`SimConfig.psi_backpressure`）有/无反压各 1000 轮 × 10 步，
  验证反压把 some 峰值从 18 摊平到 4、backpressure_steps=4 且换出总量不变，并给反压路径计时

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
from sysperf.psi_dynamics import (  # noqa: E402
    PsiBackpressureConfig,
    PsiDynamics,
    PsiDynamicsConfig,
)
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
OBSERVE_BUDGET_MS = 800.0        # 200000 次 observe
DECIDE_LEVEL_BUDGET_MS = 400.0   # 100000 次 decide_kill_level
PSI_SIM_BUDGET_MS = 1500.0       # 300 进程 × 300 步 × 10 轮（PSI 开启）
DIRECT_FULL_BUDGET_MS = 800.0    # 200 轮 × 5 步 direct → full 累积 → psi_critical kill
BACKPRESSURE_BUDGET_MS = 1500.0  # 1000 轮 × 2 配置（有/无反压）× 10 步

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


def bench_psi_direct_full_rounds() -> None:
    """连续 direct_reclaim → full 累积 → CRITICAL `psi_critical` kill（无反压的基线场景）。

    5 步、每步分配 1000 kB，初始空闲 2600 kB，zram 上限 20000 kB（压缩后）：
    swapper（adj 500，anon 30000）负责换出，victim（adj 950）初始占 zram 1000 kB、不被换出；
    连续 5 个 direct_reclaim 让 some/full 累积到 75/48 → CRITICAL → 在第 5 步杀掉 victim（relieve 30.0/19.2）。
    """
    cfg = SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=2_600,
        min_watermark_kb=2_000,
        zram_limit_kb=20_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(),
    )
    rounds = 200
    steps = [(i * 1_000, 1_000) for i in range(5)]

    start = time.perf_counter()
    first_summary = None
    for r in range(rounds):
        swapper = SimProcess(
            "com.example.swapper", 100, 500, anon_kb=30_000, file_kb=0, state=CACHED
        )
        victim = SimProcess(
            "com.example.victim", 300, 950, anon_kb=0, file_kb=0, state=CACHED, zram_kb=1_000
        )
        sim = MemorySimulator(cfg, [swapper, victim], free_kb=2_600)
        summary = sim.run(steps)
        assert summary["direct_reclaim_steps"] == 5, summary["direct_reclaim_steps"]
        assert summary["ok_steps"] == 0 and summary["kswapd_steps"] == 0
        assert summary["psi_peak_some_avg10"] == 75.0, summary["psi_peak_some_avg10"]
        assert summary["psi_peak_full_avg10"] == 48.0, summary["psi_peak_full_avg10"]
        assert summary["psi_triggered_steps"] == 1, summary["psi_triggered_steps"]
        assert summary["kills"] == 1 and summary["psi_kills"] == 1, (
            summary["kills"],
            summary["psi_kills"],
        )
        assert summary["killed_names"] == ["com.example.victim"]
        assert summary["psi_some_avg10"] == 30.0 and summary["psi_full_avg10"] == 19.2
        assert summary["swapped_kb"] == 10_000 and summary["zram_used_kb"] == 5_000
        assert summary["backpressure_steps"] == 0
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "direct->full replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"{rounds} rounds × 5 steps (direct streak → full accumulation), "
        f"avg {elapsed / rounds:.4f} ms/round "
        f"(direct={first_summary['direct_reclaim_steps']} kills={first_summary['kills']} "
        f"psi_kills={first_summary['psi_kills']} psi_triggered_steps={first_summary['psi_triggered_steps']} "
        f"peak_some={first_summary['psi_peak_some_avg10']} peak_full={first_summary['psi_peak_full_avg10']} "
        f"final_some={first_summary['psi_some_avg10']} final_full={first_summary['psi_full_avg10']})"
    )
    check_budget("psi_direct_full_rounds", elapsed, DIRECT_FULL_BUDGET_MS, detail)


def _run_backpressure_series(with_backpressure: bool) -> dict:
    """单进程 10 步分配序列（每步 400 kB，初始空闲 3000 kB）：有/无反压对比用。"""
    app = SimProcess("com.example.app", 100, 500, anon_kb=30_000, file_kb=0, state=CACHED)
    kwargs = dict(
        mem_total_kb=10_000,
        low_watermark_kb=2_600,
        min_watermark_kb=2_000,
        zram_limit_kb=10_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(),
    )
    if with_backpressure:
        kwargs["psi_backpressure"] = PsiBackpressureConfig(
            some_threshold=4.0, full_threshold=100.0, target_margin_kb=400
        )
    sim = MemorySimulator(SimConfig(**kwargs), [app], free_kb=3_000)
    return sim.run([(i * 1_000, 400) for i in range(10)])


def bench_psi_backpressure_rounds() -> None:
    """PSI 反压回收路径：同一分配序列有/无反压各跑 rounds 轮，核对汇总并计时。"""
    rounds = 1_000
    start = time.perf_counter()
    first_off = None
    first_on = None
    for r in range(rounds):
        off = _run_backpressure_series(False)
        on = _run_backpressure_series(True)
        # 无反压：some 每步 +2 一路涨到 18
        assert off["ok_steps"] == 1 and off["kswapd_steps"] == 9, (
            off["ok_steps"],
            off["kswapd_steps"],
        )
        assert off["psi_peak_some_avg10"] == 18.0 and off["psi_some_avg10"] == 18.0
        assert off["psi_triggered_steps"] == 0 and off["kills"] == 0
        assert off["backpressure_steps"] == 0 and off["backpressure_swapped_kb"] == 0
        # 有反压：some 到 4 就额外换出 800 垫到 3000，下一步回到 OK 衰减到 2
        assert on["ok_steps"] == 5 and on["kswapd_steps"] == 5, (
            on["ok_steps"],
            on["kswapd_steps"],
        )
        assert on["psi_peak_some_avg10"] == 4.0 and on["psi_some_avg10"] == 2.0
        assert on["backpressure_steps"] == 4 and on["backpressure_swapped_kb"] == 3_200
        assert on["backpressure_file_kb"] == 0
        assert on["swapped_kb"] == 7_200 and off["swapped_kb"] == 7_200
        assert on["zram_used_kb"] == 3_600 and on["kills"] == 0
        if first_off is None:
            first_off, first_on = off, on
        else:
            assert off == first_off and on == first_on, "backpressure replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"{rounds} rounds × 2 configs × 10 steps, avg {elapsed / (2 * rounds):.4f} ms per 10-step run "
        f"(with_bp: ok={first_on['ok_steps']} kswapd={first_on['kswapd_steps']} "
        f"bp_steps={first_on['backpressure_steps']} bp_swapped={first_on['backpressure_swapped_kb']} "
        f"peak_some={first_on['psi_peak_some_avg10']}; without_bp: ok={first_off['ok_steps']} "
        f"kswapd={first_off['kswapd_steps']} peak_some={first_off['psi_peak_some_avg10']})"
    )
    check_budget("psi_backpressure_rounds", elapsed, BACKPRESSURE_BUDGET_MS, detail)


def main() -> int:
    bench_observe()
    bench_decide_level()
    bench_psi_sim_rounds()
    bench_psi_direct_full_rounds()
    bench_psi_backpressure_rounds()
    if failures:
        print("BENCH PSI FAILED: " + "; ".join(failures))
        return 1
    print("BENCH PSI ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
