#!/usr/bin/env python3
"""端到端内存回收仿真微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/reclaim_sim.py`：
- sim_ok_steps：2000 进程规模下大量"分配未触水位"的 OK 步开销
- sim_reclaim_cycle：200 进程 × 200 步分配回放（文件页回收 → zram 换出），重复 30 轮
- sim_victim_scan：2000 进程全为 active 时，每步判定 no_victim 的全量扫描开销
- sim_lmkd_strategy_cycle：同一 200 进程 × 200 步回放，开启 `SimConfig.lmkd`（LmkdStrategy）
  + `SimConfig.psi` 策略模式，重复 10 轮（每步一次 decide + 候选构造 + 策略状态机）

用法（在 code/python 目录下）:
    python benchmarks/bench_sim.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED, FROZEN  # noqa: E402
from sysperf.lmkd_policy import LmkdConfig  # noqa: E402
from sysperf.psi_dynamics import PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
OK_STEPS_BUDGET_MS = 800.0       # 2000 进程 / 20000 步 OK 路径
RECLAIM_CYCLE_BUDGET_MS = 1500.0  # 200 进程 × 200 步 × 30 轮回放
VICTIM_SCAN_BUDGET_MS = 1500.0   # 2000 进程 × 1000 步 no_victim 全量扫描
STRATEGY_CYCLE_BUDGET_MS = 2000.0  # 200 进程 × 200 步 × 10 轮 LmkdStrategy 策略模式回放

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_ok_steps() -> None:
    procs = [
        SimProcess(f"com.example.ok{i}", i, 900, anon_kb=20_000, file_kb=5_000, state=CACHED)
        for i in range(2000)
    ]
    cfg = SimConfig(
        mem_total_kb=100_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=1_000_000,
    )
    sim = MemorySimulator(cfg, procs)
    assert sim.free_kb == 50_000_000, f"unexpected initial free {sim.free_kb}"

    steps = 20_000
    start = time.perf_counter()
    for i in range(steps):
        sim.step(0, i)
    elapsed = (time.perf_counter() - start) * 1000.0

    summary = sim.summary()
    assert summary["ok_steps"] == steps, f"expect {steps} ok steps, got {summary['ok_steps']}"
    assert summary["reclaimed_file_kb"] == 0 and summary["kills"] == 0
    check_budget(
        "sim_ok_steps",
        elapsed,
        OK_STEPS_BUDGET_MS,
        f"2000 procs × {steps} ok steps, avg {elapsed / steps * 1000.0:.3f} us/step",
    )


def build_cycle_scenario() -> tuple[SimConfig, list[SimProcess]]:
    """1/4 active、1/4 cached(adj 900)、1/4 cached(adj 920)、1/4 frozen，各 50 个。"""
    procs: list[SimProcess] = []
    for i in range(200):
        mod = i % 4
        if mod == 0:
            procs.append(
                SimProcess(f"com.example.active{i}", i, 0, anon_kb=60_000, file_kb=10_000, state=ACTIVE)
            )
        elif mod == 1:
            procs.append(
                SimProcess(f"com.example.cached{i}", i, 900, anon_kb=30_000, file_kb=8_000, state=CACHED)
            )
        elif mod == 2:
            procs.append(
                SimProcess(f"com.example.cached{i}", i, 920, anon_kb=25_000, file_kb=6_000, state=CACHED)
            )
        else:
            procs.append(
                SimProcess(f"com.example.frozen{i}", i, 900, anon_kb=20_000, file_kb=4_000, state=FROZEN)
            )
    cfg = SimConfig(
        mem_total_kb=10_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=2_000_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
    )
    return cfg, procs


def bench_reclaim_cycle() -> None:
    cfg, template = build_cycle_scenario()
    rounds = 30
    steps = [(i * 1_000, 12_000) for i in range(200)]

    start = time.perf_counter()
    first_summary = None
    for r in range(rounds):
        procs = [
            SimProcess(
                p.name, p.pid, p.oom_score_adj, p.anon_kb, p.file_kb, p.state
            )
            for p in template
        ]
        sim = MemorySimulator(cfg, procs)
        if r == 0:
            assert sim.free_kb == 1_850_000, f"unexpected initial free {sim.free_kb}"
        summary = sim.run(steps)
        assert summary["kills"] == 0, f"round {r}: expect no kill, got {summary['kills']}"
        assert summary["reclaimed_file_kb"] == 900_000, summary["reclaimed_file_kb"]
        assert summary["swapped_kb"] == 300_000, summary["swapped_kb"]
        assert summary["zram_used_kb"] == 150_000, summary["zram_used_kb"]
        assert summary["min_free_kb"] == 500_000, summary["min_free_kb"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"200 procs × 200 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(ok={first_summary['ok_steps']} kswapd={first_summary['kswapd_steps']} "
        f"direct={first_summary['direct_reclaim_steps']} kills={first_summary['kills']})"
    )
    check_budget("sim_reclaim_cycle", elapsed, RECLAIM_CYCLE_BUDGET_MS, detail)


def bench_victim_scan() -> None:
    procs = [
        SimProcess(f"com.example.act{i}", i, 0, anon_kb=1_000, file_kb=0, state=ACTIVE)
        for i in range(2000)
    ]
    cfg = SimConfig(
        mem_total_kb=10_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=500_000,
    )
    sim = MemorySimulator(cfg, procs, free_kb=1_000)

    steps = 1_000
    start = time.perf_counter()
    last = None
    for i in range(steps):
        last = sim.step(0, i)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last is not None and last.blocked_reason == "no_victim"
    summary = sim.summary()
    assert summary["blocked_steps"] == steps, summary["blocked_steps"]
    assert summary["kills"] == 0 and summary["alive"] == 2000
    check_budget(
        "sim_victim_scan",
        elapsed,
        VICTIM_SCAN_BUDGET_MS,
        f"2000 active procs × {steps} blocked steps, avg {elapsed / steps * 1000.0:.3f} us/step",
    )


def bench_lmkd_strategy_cycle() -> None:
    cfg, template = build_cycle_scenario()
    cfg = SimConfig(
        mem_total_kb=cfg.mem_total_kb,
        low_watermark_kb=cfg.low_watermark_kb,
        min_watermark_kb=cfg.min_watermark_kb,
        zram_limit_kb=cfg.zram_limit_kb,
        compress_ratio=cfg.compress_ratio,
        kill_timeout_ms=cfg.kill_timeout_ms,
        psi=PsiDynamicsConfig(),
        lmkd=LmkdConfig(),
        swap_total_kb=1_500_000,
    )
    rounds = 10
    steps = [(i * 1_000, 12_000) for i in range(200)]

    start = time.perf_counter()
    first_summary = None
    for r in range(rounds):
        procs = [
            SimProcess(p.name, p.pid, p.oom_score_adj, p.anon_kb, p.file_kb, p.state)
            for p in template
        ]
        sim = MemorySimulator(cfg, procs)
        if r == 0:
            assert sim.free_kb == 1_850_000, f"unexpected initial free {sim.free_kb}"
            assert sim.strategy is not None
        summary = sim.run(steps)
        assert summary["lmkd_mode"] is True
        assert summary["steps"] == len(steps), summary["steps"]
        # 策略模式每步恰好一次 decide()：所有 reason 计数之和 == 步数
        assert sum(summary["lmkd_reason_counts"].values()) == len(steps), summary["lmkd_reason_counts"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "strategy replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"200 procs × 200 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(ok={first_summary['ok_steps']} kswapd={first_summary['kswapd_steps']} "
        f"direct={first_summary['direct_reclaim_steps']} lmkd_kills={first_summary['lmkd_kills']} "
        f"peak={first_summary['lmkd_peak_level']} reasons={first_summary['lmkd_reason_counts']})"
    )
    check_budget("sim_lmkd_strategy_cycle", elapsed, STRATEGY_CYCLE_BUDGET_MS, detail)


def main() -> int:
    bench_ok_steps()
    bench_reclaim_cycle()
    bench_victim_scan()
    bench_lmkd_strategy_cycle()
    if failures:
        print("BENCH SIM FAILED: " + "; ".join(failures))
        return 1
    print("BENCH SIM ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
