#!/usr/bin/env python3
"""LMKD 高级策略模型微基准：由 GitHub Actions 运行并输出性能数据。

覆盖本轮新增 `sysperf/lmkd_policy.py`（LmkdStrategy）：
- lmkd_policy_no_pressure：压力不足（NONE）路径的 decide 开销（5 万次，含抖动阈值衰减到地板）
- lmkd_policy_critical_kill：500 进程候选过滤 + select_victim，CRITICAL 下连续 1000 轮杀进程
- lmkd_policy_hysteresis：5 万次压力波动（some avg10 14.5 → 0）下的等级升降与滞回判定
- lmkd_policy_thrashing：2 万次 vmstat 增量抖动判定 + 阈值衰减/回升

用法（在 code/python 目录下）:
    python benchmarks/bench_lmkd_policy.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.lmkd import MEDIUM, NONE  # noqa: E402
from sysperf.lmkd_policy import LmkdStrategy, MemorySample  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
NO_PRESSURE_BUDGET_MS = 800.0    # 50000 次 decide（NONE 路径）
CRITICAL_KILL_BUDGET_MS = 800.0  # 500 进程 × 1000 轮（候选过滤 + select_victim）
HYSTERESIS_BUDGET_MS = 800.0     # 50000 次 decide（等级升降/滞回）
THRASHING_BUDGET_MS = 600.0      # 20000 次 decide（抖动判定 + 阈值调整）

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


def main() -> int:
    bench_no_pressure()
    bench_critical_kill()
    bench_hysteresis()
    bench_thrashing()
    if failures:
        print("BENCH LMKD POLICY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH LMKD POLICY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
