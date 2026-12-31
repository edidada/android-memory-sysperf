#!/usr/bin/env python3
"""LMKD 高级策略模型微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/lmkd_policy.py`（LmkdStrategy）：
- lmkd_policy_no_pressure：压力不足（NONE）路径的 decide 开销（5 万次，含抖动阈值衰减到地板）
- lmkd_policy_critical_kill：500 进程候选过滤 + select_victim，CRITICAL 下连续 1000 轮杀进程
- lmkd_policy_hysteresis：5 万次压力波动（some avg10 14.5 → 0）下的等级升降与滞回判定
- lmkd_policy_thrashing：2 万次 vmstat 增量抖动判定 + 阈值衰减/回升
- lmkd_policy_extra_attrs：1 万轮 × 5 次 decide，覆盖本轮新增 6 个属性路径（minfree 水位定级 + low_adj 杀、
  swap_compression_ratio 折算、kill 后保护门槛、lowmem 兜底、direct reclaim 卡死绕过 reclaim_effective）
- lmkd_policy_refault_thrashing：2 万次 decide 使用 `thrashing_source="refault"`（workingset refault
  窗口口径，页数每次 +25、some 半程 MEDIUM），覆盖 `WorkingsetThrashTracker.observe` 接入策略的热路径

用法（在 code/python 目录下）:
    python benchmarks/bench_lmkd_policy.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.lmkd import MEDIUM, NONE  # noqa: E402
from sysperf.lmkd_policy import LmkdConfig, LmkdStrategy, MemorySample  # noqa: E402
from sysperf.refault import RefaultConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
NO_PRESSURE_BUDGET_MS = 800.0    # 50000 次 decide（NONE 路径）
CRITICAL_KILL_BUDGET_MS = 800.0  # 500 进程 × 1000 轮（候选过滤 + select_victim）
HYSTERESIS_BUDGET_MS = 800.0     # 50000 次 decide（等级升降/滞回）
THRASHING_BUDGET_MS = 600.0      # 20000 次 decide（抖动判定 + 阈值调整）
EXTRA_ATTRS_BUDGET_MS = 2500.0   # 10000 轮 × 5 次 decide（剩余 6 属性路径）
EXTRA_ATTRS_ITERATIONS = 10_000
REFAULT_THRASHING_BUDGET_MS = 800.0  # 20000 次 decide（refault 窗口口径 thrashing）
REFAULT_THRASHING_ITERATIONS = 20_000

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def bench_no_pressure() -> None:
    s = LmkdStrategy()
    sample = MemorySample(now_ms=0, psi_some_avg10=5.0)
    iterations = 50_000
    start = time.perf_counter()
    for _ in range(iterations):
        s.decide(sample, ())
    elapsed = (time.perf_counter() - start) * 1000.0

    assert s.level == NONE and s.kill_count == 0
    assert s.thrashing_limit == 10.0, s.thrashing_limit  # 衰减到地板
    check_budget(
        "lmkd_policy_no_pressure",
        elapsed,
        NO_PRESSURE_BUDGET_MS,
        f"{iterations} decide calls (NONE), avg {elapsed / iterations * 1000.0:.3f} us/call, "
        f"thrashing_limit={s.thrashing_limit}",
    )


def make_procs(n: int) -> list[dict]:
    return [
        {
            "name": f"com.example.app{i}",
            "pid": 1000 + i,
            "oom_score_adj": (i * 37) % 1000,
            "rss_kb": 1000 + (i * 53) % 40000,
        }
        for i in range(n)
    ]


def bench_critical_kill() -> None:
    procs = make_procs(500)
    s = LmkdStrategy()
    iterations = 1000
    first_victim = None
    start = time.perf_counter()
    for i in range(iterations):
        d = s.decide(MemorySample(now_ms=i * 1000, psi_full_avg10=70.0), procs)
        if first_victim is None:
            first_victim = d.victim
        assert d.reason == "killed", d.reason
    elapsed = (time.perf_counter() - start) * 1000.0

    assert s.kill_count == iterations, s.kill_count
    assert first_victim is not None and first_victim["oom_score_adj"] == 999, first_victim
    check_budget(
        "lmkd_policy_critical_kill",
        elapsed,
        CRITICAL_KILL_BUDGET_MS,
        f"500 procs × {iterations} iters, avg {elapsed / iterations * 1000.0:.3f} us/iter, "
        f"kills={s.kill_count}, victim_adj={first_victim['oom_score_adj']}",
    )


def bench_hysteresis() -> None:
    s = LmkdStrategy()
    iterations = 50_000
    samples = [
        MemorySample(now_ms=i * 10, psi_some_avg10=round((29 - i) * 0.5, 1))
        for i in range(30)
    ]
    transitions = 0
    prev_level = s.level
    start = time.perf_counter()
    for i in range(iterations):
        d = s.decide(samples[i % 30], ())
        if d.level != prev_level:
            transitions += 1
            prev_level = d.level
    elapsed = (time.perf_counter() - start) * 1000.0

    assert transitions > 1000, transitions
    assert s.level in (NONE, MEDIUM), s.level
    check_budget(
        "lmkd_policy_hysteresis",
        elapsed,
        HYSTERESIS_BUDGET_MS,
        f"{iterations} decide calls (some avg10 14.5→0 cycles), "
        f"avg {elapsed / iterations * 1000.0:.3f} us/call, level_transitions={transitions}, "
        f"final_level={s.level}",
    )


def bench_thrashing() -> None:
    s = LmkdStrategy()
    iterations = 20_000
    pgscan = 0
    pgsteal = 0
    start = time.perf_counter()
    for i in range(iterations):
        pgscan += 100
        if i % 5 == 0:
            pgsteal += 10  # 增量 scan=100/steal=10 → 100×(90/10)=900% → 抖动
        else:
            pgsteal += 100
        some = 10.0 if (i % 20) < 10 else 0.0
        s.decide(
            MemorySample(
                now_ms=i * 10, psi_some_avg10=some, pgscan=pgscan, pgsteal=pgsteal
            ),
            (),
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert 10.0 <= s.thrashing_limit <= 100.0, s.thrashing_limit
    assert s.kill_count == 0, s.kill_count
    check_budget(
        "lmkd_policy_thrashing",
        elapsed,
        THRASHING_BUDGET_MS,
        f"{iterations} decide calls (vmstat delta, thrash every 5th), "
        f"avg {elapsed / iterations * 1000.0:.3f} us/call, "
        f"final thrashing_limit={s.thrashing_limit} pct={s.thrashing_pct} thrashing={s.thrashing}",
    )


def bench_extra_attrs() -> None:
    procs = [
        {"name": "com.cached.a", "pid": 1001, "oom_score_adj": 900, "rss_kb": 30000},
        {"name": "com.cached.b", "pid": 1002, "oom_score_adj": 850, "rss_kb": 20000},
        {"name": "com.perceptible", "pid": 1003, "oom_score_adj": 500, "rss_kb": 40000},
    ]
    # 1) minfree 水位模式 + low_adj=900 + 压缩比 2：可用 8% → LOW，swap 40×2=80 < 100 → swap_low 放行 → 杀 adj 900
    minfree = LmkdStrategy(
        LmkdConfig(
            use_minfree_levels=True, low_adj=900, swap_compression_ratio=2.0, kill_timeout_ms=0
        )
    )
    # 2) 同一配置但 swap 60×2=120 ≥ 100 → 不判紧张 → reclaim_effective（不杀）
    minfree_ok = LmkdStrategy(
        LmkdConfig(
            use_minfree_levels=True, low_adj=900, swap_compression_ratio=2.0, kill_timeout_ms=0
        )
    )
    # 3) kill 后保护：CRITICAL 第一轮 min_adj=0 杀 a，之后每轮都是“kill 后一轮”→ min_adj=850
    guard = LmkdStrategy(LmkdConfig(pressure_after_kill_min_score=850, kill_timeout_ms=0))
    # 4) 内存极低兜底：可用 1% 不看 PSI（level=NONE）直接按 lowmem_min_oom_score=850 杀
    lowmem = LmkdStrategy(LmkdConfig(lowmem_min_oom_score=850, kill_timeout_ms=0))
    # 5) direct reclaim 卡死：MEDIUM + 卡 50ms ≥ 30ms → 跳过 reclaim_effective，按 medium_adj=800 杀
    direct = LmkdStrategy(LmkdConfig(direct_reclaim_threshold_ms=30, kill_timeout_ms=0))

    start = time.perf_counter()
    for i in range(EXTRA_ATTRS_ITERATIONS):
        now = i * 10
        d1 = minfree.decide(
            MemorySample(
                now_ms=now,
                mem_available_kb=800,
                mem_total_kb=10000,
                swap_total_kb=1000,
                swap_free_kb=40,
            ),
            procs,
        )
        d2 = minfree_ok.decide(
            MemorySample(
                now_ms=now,
                mem_available_kb=800,
                mem_total_kb=10000,
                swap_total_kb=1000,
                swap_free_kb=60,
            ),
            procs,
        )
        d3 = guard.decide(MemorySample(now_ms=now, psi_full_avg10=70.0), procs)
        d4 = lowmem.decide(
            MemorySample(now_ms=now, mem_available_kb=100, mem_total_kb=10000), procs
        )
        d5 = direct.decide(
            MemorySample(now_ms=now, psi_some_avg10=10.0, direct_reclaim_ms=50.0), procs
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert d1.reason == "killed" and d1.level_name == "low" and d1.min_adj == 900, d1
    assert d1.victim["name"] == "com.cached.a" and minfree.kill_count == EXTRA_ATTRS_ITERATIONS
    assert d2.reason == "reclaim_effective" and d2.swap_low is False and d2.swappable_kb == 120, d2
    assert minfree_ok.kill_count == 0
    assert d3.reason == "killed" and d3.pressure_after_kill is True and d3.min_adj == 850, d3
    assert d3.victim["name"] == "com.cached.a" and guard.kill_count == EXTRA_ATTRS_ITERATIONS
    assert d4.reason == "killed" and d4.lowmem is True and d4.level == NONE and d4.min_adj == 850, d4
    assert d4.victim["name"] == "com.cached.a" and lowmem.kill_count == EXTRA_ATTRS_ITERATIONS
    assert d5.reason == "killed" and d5.direct_reclaim_stuck is True and d5.min_adj == 800, d5
    assert d5.victim["name"] == "com.cached.a" and direct.kill_count == EXTRA_ATTRS_ITERATIONS
    check_budget(
        "lmkd_policy_extra_attrs",
        elapsed,
        EXTRA_ATTRS_BUDGET_MS,
        f"{EXTRA_ATTRS_ITERATIONS} iters × 5 decide calls "
        "(minfree LOW kill / minfree reclaim_effective / after-kill guard / lowmem gate / "
        "direct reclaim stuck), "
        f"avg {elapsed / EXTRA_ATTRS_ITERATIONS * 1000.0:.3f} us/iter, "
        f"kill_counts=({minfree.kill_count},{guard.kill_count},{lowmem.kill_count},{direct.kill_count})",
    )


def bench_refault_thrashing() -> None:
    """thrashing_source="refault"：每次 decide 都要推进 WorkingsetThrashTracker.observe。"""
    s = LmkdStrategy(
        LmkdConfig(kill_timeout_ms=0),
        thrashing_source="refault",
        refault=RefaultConfig(page_kb=4, window_ms=60_000),
    )
    iterations = REFAULT_THRASHING_ITERATIONS
    pages = 0
    start = time.perf_counter()
    for i in range(iterations):
        pages += 25
        some = 10.0 if (i % 20) < 10 else 0.0
        s.decide(
            MemorySample(
                now_ms=i * 10,
                psi_some_avg10=some,
                workingset_refault_pages=pages,
                file_cache_pages=999,
            ),
            (),
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    tracker = s.refault_tracker
    assert tracker is not None
    assert tracker.windows >= 1, tracker.windows
    assert s.thrashing_pct > 0.0, s.thrashing_pct
    assert 10.0 <= s.thrashing_limit <= 100.0, s.thrashing_limit
    assert s.kill_count == 0, s.kill_count
    check_budget(
        "lmkd_policy_refault_thrashing",
        elapsed,
        REFAULT_THRASHING_BUDGET_MS,
        f"{iterations} decide calls (refault source: pages +25/iter, window 60s, some 10s/10s), "
        f"avg {elapsed / iterations * 1000.0:.3f} us/call, windows={tracker.windows} "
        f"pct={s.thrashing_pct} thrashing={s.thrashing} thrashing_limit={s.thrashing_limit}",
    )


def main() -> int:
    bench_no_pressure()
    bench_critical_kill()
    bench_hysteresis()
    bench_thrashing()
    bench_extra_attrs()
    bench_refault_thrashing()
    if failures:
        print("BENCH LMKD POLICY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH LMKD POLICY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
