#!/usr/bin/env python3
"""cgroup / lmkd 策略模型微基准：由 GitHub Actions 运行并输出性能数据。

覆盖本轮 P1 修复涉及的路径：
- cgroup: hybrid 模式下 parse_proc_cgroup / find_memory_cgroup
- lmkd: decide_kill_level（含 PSI full）、select_victim（跳过缺字段条目）、simulate_reclaim

用法（在 code/python 目录下）:
    python benchmarks/bench_policy.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.cgroup import find_memory_cgroup, parse_proc_cgroup  # noqa: E402
from sysperf.lmkd import (  # noqa: E402
    CRITICAL,
    NONE,
    decide_kill_level,
    select_victim,
    simulate_reclaim,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
CGROUP_PARSE_BUDGET_MS = 400.0   # 解析 1000 行 /proc/<pid>/cgroup × 300 次
CGROUP_FIND_BUDGET_MS = 300.0    # 20 条条目中定位 memory 路径 × 10000 次
DECIDE_LEVEL_BUDGET_MS = 400.0   # 压力等级判定 × 200000 次
SELECT_VICTIM_BUDGET_MS = 400.0  # 500 个进程里选 victim × 200 次
RECLAIM_BUDGET_MS = 800.0        # 500 进程回收模拟 × 50 次

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def make_proc_cgroup(lines: int) -> str:
    out = ["0::/user.slice/user-0.slice"]
    out.append("3:cpu,io:/uid_10123/pid_5678")
    for i in range(lines - 3):
        out.append(f"{10 + i}:cpu,blkio:/uid_{10100 + (i % 50)}/pid_{5000 + i}")
    # memory 条目故意放在最后，检验 hybrid 优先级扫描完整列表
    out.append("5:memory:/uid_10123/pid_5678")
    return "\n".join(out) + "\n"


def make_procs(n: int) -> list[dict]:
    procs = []
    for i in range(n):
        procs.append(
            {
                "name": f"com.example.app{i}",
                "pid": 1000 + i,
                "oom_score_adj": (i * 37) % 1000,
                "rss_kb": 1000 + (i * 53) % 40000,
            }
        )
    return procs


def main() -> int:
    # ---------- cgroup: parse_proc_cgroup ----------
    text = make_proc_cgroup(1000)
    parse_iters = 300
    entries = parse_proc_cgroup(text)
    assert len(entries) == 1000, f"expect 1000 entries, got {len(entries)}"
    assert entries[0]["hierarchy"] == "0" and entries[1]["controllers"] == "cpu,io"
    assert entries[-1]["controllers"] == "memory"

    start = time.perf_counter()
    for _ in range(parse_iters):
        parse_proc_cgroup(text)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "parse_proc_cgroup",
        elapsed,
        CGROUP_PARSE_BUDGET_MS,
        f"1000 lines × {parse_iters} iters, avg {elapsed / parse_iters:.4f} ms/iter",
    )

    # ---------- cgroup: find_memory_cgroup (hybrid, memory 在末尾) ----------
    # 用 20 条目的 hybrid 列表（0:: 在最前、memory 在最后）做重复定位
    small_entries = parse_proc_cgroup(make_proc_cgroup(20))
    assert find_memory_cgroup(small_entries) == "/uid_10123/pid_5678"
    find_iters = 10000
    start = time.perf_counter()
    for _ in range(find_iters):
        find_memory_cgroup(small_entries)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "find_memory_cgroup_hybrid",
        elapsed,
        CGROUP_FIND_BUDGET_MS,
        f"20 entries × {find_iters} iters, avg {elapsed / find_iters:.5f} ms/iter",
    )

    # ---------- lmkd: decide_kill_level ----------
    decide_iters = 200000
    assert decide_kill_level(4000, 8000, 1.0, psi_full_avg10=45.0) == CRITICAL
    assert decide_kill_level(4000, 8000, 1.0, psi_full_avg10=25.0) == NONE
    start = time.perf_counter()
    for i in range(decide_iters):
        decide_kill_level(4000, 8000, float(i % 100), psi_full_avg10=float((i * 3) % 80))
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "decide_kill_level",
        elapsed,
        DECIDE_LEVEL_BUDGET_MS,
        f"{decide_iters} iters, avg {elapsed / decide_iters:.6f} ms/iter",
    )

    # ---------- lmkd: select_victim ----------
    procs = make_procs(500)
    procs.insert(0, {"name": "broken_no_adj", "pid": 1, "rss_kb": 999999})
    select_iters = 200
    victim = select_victim(procs, kill_heaviest=True)
    assert victim is not None and victim["name"] != "broken_no_adj"
    assert victim["oom_score_adj"] == max(p["oom_score_adj"] for p in procs[1:])
    start = time.perf_counter()
    for _ in range(select_iters):
        select_victim(procs, kill_heaviest=True)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "select_victim",
        elapsed,
        SELECT_VICTIM_BUDGET_MS,
        f"500 procs × {select_iters} iters, avg {elapsed / select_iters:.4f} ms/iter",
    )

    # ---------- lmkd: simulate_reclaim ----------
    # 目标空闲量设为初始空闲 + 约前 50 个最重候选的 rss 之和，保证回收次数稳定
    ranked = sorted(
        procs[1:],
        key=lambda p: (p["oom_score_adj"], p.get("rss_kb", 0), p.get("pid", 0)),
        reverse=True,
    )
    target_free = 0
    for p in ranked[:50]:
        target_free += p["rss_kb"]
    reclaim_iters = 20
    killed, free = simulate_reclaim(procs, free_kb=0, target_free_kb=target_free)
    assert free >= target_free and len(killed) > 0
    assert all(k["name"] != "broken_no_adj" for k in killed)
    start = time.perf_counter()
    for _ in range(reclaim_iters):
        simulate_reclaim(procs, free_kb=0, target_free_kb=target_free)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "simulate_reclaim",
        elapsed,
        RECLAIM_BUDGET_MS,
        f"500 procs, {len(killed)} kills × {reclaim_iters} iters, avg {elapsed / reclaim_iters:.4f} ms/iter",
    )

    if failures:
        print("BENCH POLICY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH POLICY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
