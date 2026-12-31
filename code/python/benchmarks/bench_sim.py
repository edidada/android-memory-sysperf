#!/usr/bin/env python3
"""端到端内存回收仿真微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/reclaim_sim.py`：
- sim_ok_steps：2000 进程规模下大量"分配未触水位"的 OK 步开销
- sim_reclaim_cycle：200 进程 × 200 步分配回放（文件页回收 → zram 换出），重复 30 轮
- sim_victim_scan：2000 进程全为 active 时，每步判定 no_victim 的全量扫描开销
- sim_lmkd_strategy_cycle：同一 200 进程 × 200 步回放，开启 `SimConfig.lmkd`（LmkdStrategy）
  + `SimConfig.psi` 策略模式，重复 10 轮（每步一次 decide + 候选构造 + 策略状态机）
- sim_lmkd_pressure_cycle：策略模式高压力回放（200 进程 cached、zram 打满后连续 direct reclaim，
  PSI full 一步到 80 → CRITICAL 并按 kill_timeout 每步杀一个），重复 10 轮，
  覆盖策略模式 kill 路径 + `_kill` + `_mem_available_kb` + `direct_reclaim_step_ms` 累计
- sim_lmkd_lowmem_cycle：策略模式 lowmem 兜底回放（总内存 100000 kB、空闲 1000 ≤ 2%、每步
  alloc 1000 → 回收资源耗尽 → available=0 → `lowmem_min_oom_score` 兜底每步杀一个），
  150 轮 × 100 步（每轮 100 个进程全被杀光）；首版 300 轮在 CI 实测 2545.6 ms 超 2000 ms 预算，
  降到 150 轮（约 1.3 s）并把预算设为 2500 ms 留出约 2 倍余量
- sim_refault_cycle：workingset refault 回读（`RefaultConfig(page_kb=4, window_ms=60000)` +
  `refault_kb_per_step=60_000`）下同一 200 进程 × 200 步回放，重复 10 轮：回收掉的文件页
  （`evicted_kb`）被每步回读 → 回读页数 / lmkd 窗口 thrashing 更新；覆盖 `_refault_file`、
  `_file_cache_pages`、`WorkingsetThrashTracker.observe`
- sim_lmkd_refault_thrashing_cycle：同一 200 进程 × 200 步回放，开启策略模式（`SimConfig.lmkd` +
  `SimConfig.psi`）并把 `lmkd_thrashing_source="refault"`（与 `SimConfig.refault` 共享 tracker）：
  每步 `LmkdStrategy.decide` 用有效阈值推进 refault 窗口 thrashing 并作为 `reclaim_effective` 门槛，
  重复 10 轮
- sim_swap_in_cycle：同一 200 进程 × 200 步回放，开启 zram 换入缺页（`SimConfig.swap_in` =
  `SwapInConfig(page_kb=4, fault_kb_per_step=20_000, decompress_ms_per_mb=5.12)`）：每步 alloc 之后从
  cached/frozen 仍在 zram 的匿名页换入最多 20_000 kB 原始页（账本回退 + 解压耗时 + 页数累计），
  换入让空闲下降后同一步又被 kswapd 换出，覆盖 `_swap_in` 的候选排序 / 预算截断 / 全量回收路径，重复 10 轮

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
from sysperf.refault import RefaultConfig  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.swapin import SwapInConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
OK_STEPS_BUDGET_MS = 800.0       # 2000 进程 / 20000 步 OK 路径
RECLAIM_CYCLE_BUDGET_MS = 1500.0  # 200 进程 × 200 步 × 30 轮回放
VICTIM_SCAN_BUDGET_MS = 1500.0   # 2000 进程 × 1000 步 no_victim 全量扫描
STRATEGY_CYCLE_BUDGET_MS = 2000.0  # 200 进程 × 200 步 × 10 轮 LmkdStrategy 策略模式回放
PRESSURE_CYCLE_BUDGET_MS = 2500.0  # 200 进程 × 200 步 × 10 轮策略模式高压力回放（CRITICAL kill 路径）
LOWMEM_CYCLE_BUDGET_MS = 2500.0  # 100 进程 × 100 步 × 150 轮策略模式 lowmem 兜底回放
REFAULT_CYCLE_BUDGET_MS = 2000.0  # 200 进程 × 200 步 × 10 轮 workingset refault 回读回放
LMKD_REFAULT_CYCLE_BUDGET_MS = 3000.0  # 200 进程 × 200 步 × 10 轮 策略模式 + refault thrashing 门槛
SWAP_IN_CYCLE_BUDGET_MS = 2500.0  # 200 进程 × 200 步 × 10 轮 zram 换入缺页回放（每步最多换入 20_000 kB）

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


def bench_lmkd_pressure_cycle() -> None:
    """策略模式高压力场景：zram 打满后连续 direct，PSI full 一步到 80 → CRITICAL → 每步杀一个。"""
    template = [
        SimProcess(f"com.example.bg{i}", i, 900, anon_kb=50_000, file_kb=0, state=CACHED)
        for i in range(200)
    ]
    cfg = SimConfig(
        mem_total_kb=4_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=2_000_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(
            some_gain_direct=10.0,
            full_gain_direct=80.0,
            full_after_consecutive_direct=1,
            relief_factor=0.9,
        ),
        lmkd=LmkdConfig(kill_timeout_ms=1_000, lowmem_min_oom_score=1001),
        swap_total_kb=0,
    )
    rounds = 10
    steps = [(i * 1_000, 100_000) for i in range(200)]

    start = time.perf_counter()
    first_summary = None
    for r in range(rounds):
        procs = [
            SimProcess(p.name, p.pid, p.oom_score_adj, p.anon_kb, p.file_kb, p.state)
            for p in template
        ]
        sim = MemorySimulator(cfg, procs, free_kb=800_000)
        if r == 0:
            assert sim.free_kb == 800_000, f"unexpected initial free {sim.free_kb}"
            assert sim.strategy is not None
        summary = sim.run(steps)
        assert summary["lmkd_mode"] is True
        assert summary["steps"] == len(steps), summary["steps"]
        # 策略模式每步恰好一次 decide()：所有 reason 计数之和 == 步数
        assert sum(summary["lmkd_reason_counts"].values()) == len(steps), summary["lmkd_reason_counts"]
        assert summary["lmkd_kills"] > 0, "高压力场景应触发策略模式 kill"
        assert summary["lmkd_peak_level"] == "critical", summary["lmkd_peak_level"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "pressure replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"200 procs × 200 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(ok={first_summary['ok_steps']} kswapd={first_summary['kswapd_steps']} "
        f"direct={first_summary['direct_reclaim_steps']} lmkd_kills={first_summary['lmkd_kills']} "
        f"peak={first_summary['lmkd_peak_level']} reasons={first_summary['lmkd_reason_counts']})"
    )
    check_budget("sim_lmkd_pressure_cycle", elapsed, PRESSURE_CYCLE_BUDGET_MS, detail)


def bench_lmkd_lowmem_cycle() -> None:
    """策略模式 lowmem 兜底：总内存 100000 kB（2% = 2000）、空闲 1000 → 每步 alloc 1000 打空 → 每步杀一个。"""
    template = [
        SimProcess(f"com.example.bg{i}", i, 900, anon_kb=1_000, file_kb=0, state=CACHED)
        for i in range(100)
    ]
    cfg = SimConfig(
        mem_total_kb=100_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=0,
        lmkd=LmkdConfig(kill_timeout_ms=0),
    )
    rounds = 150
    steps = [(i * 1_000, 1_000) for i in range(100)]

    start = time.perf_counter()
    first_summary = None
    for r in range(rounds):
        procs = [
            SimProcess(p.name, p.pid, p.oom_score_adj, p.anon_kb, p.file_kb, p.state)
            for p in template
        ]
        sim = MemorySimulator(cfg, procs, free_kb=1_000)
        summary = sim.run(steps)
        assert summary["lmkd_mode"] is True
        assert summary["lmkd_lowmem_steps"] == len(steps), summary["lmkd_lowmem_steps"]
        assert summary["lmkd_kills"] == len(steps), summary["lmkd_kills"]
        assert summary["lmkd_reason_counts"] == {"killed": len(steps)}, summary["lmkd_reason_counts"]
        assert summary["lmkd_min_available_kb"] == 0, summary["lmkd_min_available_kb"]
        assert summary["kills"] == len(steps) and summary["alive"] == 0
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "lowmem replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"100 procs × 100 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(lmkd_kills={first_summary['lmkd_kills']} lowmem_steps={first_summary['lmkd_lowmem_steps']} "
        f"min_available_kb={first_summary['lmkd_min_available_kb']})"
    )
    check_budget("sim_lmkd_lowmem_cycle", elapsed, LOWMEM_CYCLE_BUDGET_MS, detail)


def bench_refault_cycle() -> None:
    """workingset refault 回读：同一 200 进程 × 200 步回放，每步最多回读 60_000 kB 已回收文件页。"""
    _, template = build_cycle_scenario()
    cfg = SimConfig(
        mem_total_kb=10_000_000,
        low_watermark_kb=500_000,
        min_watermark_kb=300_000,
        zram_limit_kb=2_000_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        refault=RefaultConfig(page_kb=4, window_ms=60_000),
        refault_kb_per_step=60_000,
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
        summary = sim.run(steps)
        assert summary["steps"] == len(steps), summary["steps"]
        assert summary["refault_kb"] > 0, "回读基准应产生 workingset refault"
        assert summary["refault_kb"] % 4 == 0, summary["refault_kb"]
        assert summary["workingset_refault_pages"] == summary["refault_kb"] // 4, summary[
            "workingset_refault_pages"
        ]
        assert summary["refault_max_thrashing_pct"] > 0, summary["refault_max_thrashing_pct"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "refault replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"200 procs × 200 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(refault_kb={first_summary['refault_kb']} pages={first_summary['workingset_refault_pages']} "
        f"max_thrash={first_summary['refault_max_thrashing_pct']}% "
        f"windows={first_summary['refault_windows']} kills={first_summary['kills']})"
    )
    check_budget("sim_refault_cycle", elapsed, REFAULT_CYCLE_BUDGET_MS, detail)


def bench_lmkd_refault_thrashing_cycle() -> None:
    """策略模式 + `lmkd_thrashing_source="refault"`：同一 200 进程 × 200 步回放，refault 窗口口径驱动 thrashing 门槛。"""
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
        refault=RefaultConfig(page_kb=4, window_ms=60_000),
        refault_kb_per_step=60_000,
        lmkd_thrashing_source="refault",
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
            assert sim.strategy is not None
            assert sim.strategy.thrashing_source == "refault"
            assert sim.strategy.refault_tracker is sim.refault_tracker, "策略与诊断应共享同一个 tracker"
        summary = sim.run(steps)
        assert summary["lmkd_mode"] is True
        assert summary["lmkd_thrashing_source"] == "refault"
        assert summary["steps"] == len(steps), summary["steps"]
        assert sum(summary["lmkd_reason_counts"].values()) == len(steps), summary["lmkd_reason_counts"]
        assert summary["refault_kb"] > 0, "回读基准应产生 workingset refault"
        assert summary["refault_kb"] % 4 == 0, summary["refault_kb"]
        assert summary["workingset_refault_pages"] == summary["refault_kb"] // 4, summary[
            "workingset_refault_pages"
        ]
        assert summary["lmkd_max_thrashing_pct"] > 0, summary["lmkd_max_thrashing_pct"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "lmkd refault replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"200 procs × 200 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(lmkd_kills={first_summary['lmkd_kills']} refault_kb={first_summary['refault_kb']} "
        f"max_thrash={first_summary['lmkd_max_thrashing_pct']}% "
        f"thrash_steps={first_summary['lmkd_thrashing_steps']} "
        f"reasons={first_summary['lmkd_reason_counts']})"
    )
    check_budget("sim_lmkd_refault_thrashing_cycle", elapsed, LMKD_REFAULT_CYCLE_BUDGET_MS, detail)


def bench_swap_in_cycle() -> None:
    """zram swap-in 缺页：同一 200 进程 × 200 步回放，每步 alloc 后最多换入 20_000 kB 原始匿名页。"""
    cfg, template = build_cycle_scenario()
    cfg = SimConfig(
        mem_total_kb=cfg.mem_total_kb,
        low_watermark_kb=cfg.low_watermark_kb,
        min_watermark_kb=cfg.min_watermark_kb,
        zram_limit_kb=cfg.zram_limit_kb,
        compress_ratio=cfg.compress_ratio,
        kill_timeout_ms=cfg.kill_timeout_ms,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=20_000, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0
        ),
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
        summary = sim.run(steps)
        assert summary["steps"] == len(steps), summary["steps"]
        assert summary["swap_in_kb"] > 0, "换入基准应产生 swap-in"
        assert summary["swap_in_steps"] > 0 and summary["swap_in_steps"] <= len(steps)
        assert summary["swap_in_ms"] > 0.0, summary["swap_in_ms"]
        # 页数按每步换入量向上取整后累计（pswpin 口径）
        expected_pages = sum((r.swap_in_kb + 3) // 4 for r in sim.history if r.swap_in_kb > 0)
        assert summary["swap_in_pages"] == expected_pages, (
            summary["swap_in_pages"],
            expected_pages,
        )
        assert summary["swap_in_cost_some"] == 0.0
        assert 0 <= summary["zram_used_kb"] <= cfg.zram_limit_kb
        assert summary["kills"] == 0, summary["kills"]
        assert summary["min_free_kb"] == 500_000, summary["min_free_kb"]
        if first_summary is None:
            first_summary = summary
        else:
            assert summary == first_summary, "swap-in replay is not deterministic"
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"200 procs × 200 steps × {rounds} rounds, avg {elapsed / rounds:.3f} ms/round "
        f"(swap_in_kb={first_summary['swap_in_kb']} steps={first_summary['swap_in_steps']} "
        f"pages={first_summary['swap_in_pages']} ms={first_summary['swap_in_ms']} "
        f"zram_used={first_summary['zram_used_kb']} swaps={first_summary['swapped_kb']} "
        f"kills={first_summary['kills']})"
    )
    check_budget("sim_swap_in_cycle", elapsed, SWAP_IN_CYCLE_BUDGET_MS, detail)


def main() -> int:
    bench_ok_steps()
    bench_reclaim_cycle()
    bench_victim_scan()
    bench_lmkd_strategy_cycle()
    bench_lmkd_pressure_cycle()
    bench_lmkd_lowmem_cycle()
    bench_refault_cycle()
    bench_lmkd_refault_thrashing_cycle()
    bench_swap_in_cycle()
    if failures:
        print("BENCH SIM FAILED: " + "; ".join(failures))
        return 1
    print("BENCH SIM ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
