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
- psi_backpressure_cost_helpers：反压换出代价折算（`swap_cost_some / compress_ms`）20 万次调用
- psi_backpressure_cost_rounds：走查 E（2 步反压换出 800 kB）有/无代价系数各 1000 轮，核对 some 峰值
  23→25、`backpressure_compress_ms` 0→4.0 并给带代价的反压路径计时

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
    PsiBackpressure,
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
COST_HELPERS_BUDGET_MS = 800.0   # 200000 次 swap_cost_some + compress_ms
COST_ROUNDS_BUDGET_MS = 1500.0   # 1000 轮 × 2 配置（有/无代价系数）× 2 步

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


def bench_psi_backpressure_cost_helpers() -> None:
    """反压换出代价折算：swap_cost_some + compress_ms 各 10 万次（共 20 万次调用）。"""
    bp = PsiBackpressure(
        PsiBackpressureConfig(
            some_threshold=6.0,
            full_threshold=100.0,
            target_margin_kb=200,
            swap_cost_some_per_mb=2.56,
            compress_ms_per_mb=5.12,
        )
    )
    iterations = 200_000
    paired = iterations // 2
    some_total = 0.0
    compress_total = 0.0
    start = time.perf_counter()
    for i in range(paired):
        swapped_kb = 400 + (i % 7) * 64
        some_total += bp.swap_cost_some(swapped_kb)
        compress_total += bp.compress_ms(swapped_kb)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert bp.swap_cost_some(400) == 1.0 and bp.compress_ms(400) == 2.0
    assert some_total > 0.0 and compress_total > some_total
    check_budget(
        "psi_backpressure_cost_helpers",
        elapsed,
        COST_HELPERS_BUDGET_MS,
        f"{iterations} calls (swap_cost_some + compress_ms), "
        f"avg {elapsed / iterations * 1000.0:.3f} us/call, "
        f"some_total={some_total:.1f} compress_total={compress_total:.1f}",
    )


def _run_backpressure_cost_series(cost_some: float, cost_ms: float) -> dict:
    """走查 E：单 cached 进程（200 kB 文件页 + 1200 kB 匿名页）2 步各分配 350 kB，初始空闲 600 kB。"""
    proc = SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )
    cfg = SimConfig(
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
            some_threshold=6.0,
            full_threshold=100.0,
            target_margin_kb=200,
            swap_cost_some_per_mb=cost_some,
            compress_ms_per_mb=cost_ms,
        ),
        swap_total_kb=0,
    )
    sim = MemorySimulator(cfg, [proc], free_kb=600)
    return sim.run([(0, 350), (1_000, 350)])


def bench_psi_backpressure_cost_rounds() -> None:
    """反压换出代价走查 E：无代价基线 vs 代价系数 2.56 / 5.12，各跑 rounds 轮并计时。"""
    rounds = 1_000
    start = time.perf_counter()
    first_base = None
    first_cost = None
    for r in range(rounds):
        base = _run_backpressure_cost_series(0.0, 0.0)
        cost = _run_backpressure_cost_series(2.56, 5.12)
        # 基线：some 峰值 23.0（observe only），压缩耗时 0.0
        assert base["psi_peak_some_avg10"] == 23.0 and base["psi_some_avg10"] == 23.0
        assert base["backpressure_compress_ms"] == 0.0
        assert base["backpressure_steps"] == 2 and base["backpressure_swapped_kb"] == 800
        # 带代价：两次反压换出 400 kB → 每次 some +1.0，峰值 25.0；压缩耗时 2.0×2 = 4.0 ms
        assert cost["psi_peak_some_avg10"] == 25.0 and cost["psi_some_avg10"] == 25.0
        assert cost["backpressure_compress_ms"] == 4.0
        assert cost["backpressure_steps"] == 2 and cost["backpressure_swapped_kb"] == 800
        # 换出总量 / 空闲 / zram 与基线一致，只有 some 与压缩耗时变化
        for key in ("swapped_kb", "reclaimed_file_kb", "zram_used_kb", "min_free_kb"):
            assert cost[key] == base[key], key
        assert cost["kills"] == 0 and base["kills"] == 0
        if first_base is None:
            first_base, first_cost = base, cost
        else:
            assert base == first_base and cost == first_cost, (
                "backpressure cost replay is not deterministic"
            )
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"{rounds} rounds × 2 configs × 2 steps, avg {elapsed / (2 * rounds):.4f} ms per 2-step run "
        f"(baseline: peak_some={first_base['psi_peak_some_avg10']} compress_ms={first_base['backpressure_compress_ms']}; "
        f"with_cost: peak_some={first_cost['psi_peak_some_avg10']} "
        f"compress_ms={first_cost['backpressure_compress_ms']} bp_swapped={first_cost['backpressure_swapped_kb']})"
    )
    check_budget("psi_backpressure_cost_rounds", elapsed, COST_ROUNDS_BUDGET_MS, detail)


def main() -> int:
    bench_observe()
    bench_decide_level()
    bench_psi_sim_rounds()
    bench_psi_direct_full_rounds()
    bench_psi_backpressure_rounds()
    bench_psi_backpressure_cost_helpers()
    bench_psi_backpressure_cost_rounds()
    if failures:
        print("BENCH PSI FAILED: " + "; ".join(failures))
        return 1
    print("BENCH PSI ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
