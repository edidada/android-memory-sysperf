#!/usr/bin/env python3
"""保活/冻结策略与 JobScheduler 配额模型微基准：由 GitHub Actions 运行并输出性能数据。

覆盖本轮新增 `sysperf/keepalive_policy.py`：
- advance_all：批量推进带前台服务/运行中作业/普通缓存进程的冻结判定
- 保活状态迁移：进入 cached → 冻结 → 绑定解冻 → 解除保活重新计时
- JobQuotaTracker.reserve：按包/窗口的常规作业配额预留与耗尽判定
- JobWakeScheduler.request + complete_job：冻结进程唤醒→解冻→执行→释放全链路

用法（在 code/python 目录下）:
    python benchmarks/bench_keepalive.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import CACHED, FROZEN  # noqa: E402
from sysperf.keepalive_policy import (  # noqa: E402
    JobQuotaPolicy,
    JobQuotaTracker,
    JobRequest,
    JobWakeScheduler,
    KeepAliveConfig,
    KeepAliveProcess,
    advance_all,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
TICK_BATCH_BUDGET_MS = 1000.0    # 2000 进程批量判定 × 200 次
TRANSITION_BUDGET_MS = 1000.0    # 500 进程 × 40 轮保活迁移（2 万次进程轮回，每次 3~4 个事件）
RESERVE_BUDGET_MS = 800.0        # 配额预留 100000 次
WAKE_BUDGET_MS = 800.0           # 唤醒+完成 20000 次

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def make_mixed_procs(n: int) -> list[KeepAliveProcess]:
    """1/4 带前台服务、1/4 执行作业、1/4 带顶层绑定、1/4 普通缓存进程。"""
    procs: list[KeepAliveProcess] = []
    for i in range(n):
        proc = KeepAliveProcess(f"com.example.app{i}")
        proc.on_background(0)
        mod = i % 4
        if mod == 0:
            proc.start_foreground_service("dataSync", 1_000)
        elif mod == 1:
            proc.job_started(i, 1_000)
        elif mod == 2:
            proc.add_binding("top", 1_000)
        procs.append(proc)
    return procs


def main() -> int:
    # ---------- advance_all: 批量冻结判定 ----------
    procs = make_mixed_procs(2000)
    frozen, blocked = advance_all(procs, 10_000)
    assert len(frozen) == 500, f"expect 500 frozen, got {len(frozen)}"
    assert len(blocked) == 1500, f"expect 1500 blocked, got {len(blocked)}"
    assert all(procs[i].state == FROZEN for i in range(3, 2000, 4))
    assert all(procs[i].state != FROZEN for i in range(0, 2000) if i % 4 != 3)

    tick_iters = 200
    start = time.perf_counter()
    for _ in range(tick_iters):
        advance_all(procs, 10_000)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "keepalive_advance_all",
        elapsed,
        TICK_BATCH_BUDGET_MS,
        f"2000 procs × {tick_iters} iters, avg {elapsed / tick_iters:.4f} ms/iter "
        f"(frozen={len(frozen)} blocked={len(blocked)})",
    )

    # ---------- 保活状态迁移：缓存→冻结→绑定解冻→解除保活→再冻结 ----------
    churn_procs = [
        KeepAliveProcess(f"com.example.t{i}", KeepAliveConfig(debounce_ms=1_000, reenter_defer_ms=500))
        for i in range(500)
    ]
    rounds = 40
    start = time.perf_counter()
    for r in range(rounds):
        base = r * 10_000
        for idx, proc in enumerate(churn_procs):
            if r % 3 == 0:
                proc.on_background(base)
                proc.tick(base + 2_000)
                proc.add_binding("top", base + 3_000)
                proc.remove_binding("top", base + 4_000)
            elif r % 3 == 1:
                proc.start_foreground_service("camera", base)
                proc.on_background(base + 100)
                proc.tick(base + 5_000)
                proc.stop_foreground_service("camera", base + 6_000)
            else:
                proc.job_started(idx, base)
                proc.tick(base + 4_000)
                proc.job_finished(idx, base + 3_000)
    elapsed = (time.perf_counter() - start) * 1000.0
    # 最后一轮 r=39 是 39%3==0：add_binding 解冻后 remove_binding 落回 CACHED；每进程解冻 14 次（r=0,3,...,39）
    assert all(p.state == CACHED for p in churn_procs), "final state should be CACHED"
    thaw_expected = len([r for r in range(rounds) if r % 3 == 0])
    assert thaw_expected == 14
    assert all(p.thaw_count == thaw_expected for p in churn_procs), "thaw_count mismatch"
    check_budget(
        "keepalive_transitions",
        elapsed,
        TRANSITION_BUDGET_MS,
        f"500 procs × {rounds} rounds, thaw_count={thaw_expected} each",
    )

    # ---------- JobQuotaTracker.reserve ----------
    tracker = JobQuotaTracker()
    pkg = "com.example.bench"
    reserve_iters = 100_000
    allowed = 0
    start = time.perf_counter()
    for i in range(reserve_iters):
        d = tracker.reserve(JobRequest(i, pkg, 10), i)
        if d.allowed:
            allowed += 1
    elapsed = (time.perf_counter() - start) * 1000.0
    assert allowed == 60_000, f"expect 60000 allowed (600000ms / 10ms), got {allowed}"
    check_budget(
        "job_quota_reserve",
        elapsed,
        RESERVE_BUDGET_MS,
        f"{reserve_iters} reserves, allowed={allowed}, avg {elapsed / reserve_iters:.6f} ms/iter",
    )

    # ---------- JobWakeScheduler: 冻结唤醒 → 执行 → 释放 ----------
    big_quota = JobQuotaPolicy(
        window_ms=1_000_000_000_000,
        regular_quota_ms=1_000_000_000,
        expedited_quota_ms=1_000_000_000,
    )
    wake_tracker = JobQuotaTracker(big_quota)
    sched = JobWakeScheduler(wake_tracker, thaw_latency_ms=50)
    wake_procs: list[KeepAliveProcess] = []
    for i in range(50):
        proc = KeepAliveProcess(
            f"com.example.wake{i}", KeepAliveConfig(debounce_ms=1_000, reenter_defer_ms=100)
        )
        proc.on_background(0)
        proc.tick(1_000)
        assert proc.is_frozen()
        wake_procs.append(proc)

    wake_iters = 20_000
    accepted = 0
    thawed = 0
    start = time.perf_counter()
    for i in range(wake_iters):
        proc = wake_procs[i % 50]
        now = 10_000 + i
        d = sched.request(proc, JobRequest(i, proc.name, 10), now)
        if d.accepted:
            accepted += 1
            if d.thawed:
                thawed += 1
            sched.complete_job(proc, i, now)
    elapsed = (time.perf_counter() - start) * 1000.0
    # 每个进程只在第一轮被解冻一次（之后处于 CACHED 且没有被 tick 回冻结）
    assert accepted == wake_iters, f"expect {wake_iters} accepted, got {accepted}"
    assert thawed == 50, f"expect 50 thaws, got {thawed}"
    assert all(p.thaw_count == 1 for p in wake_procs)
    check_budget(
        "job_wake_scheduler",
        elapsed,
        WAKE_BUDGET_MS,
        f"{wake_iters} wake+complete iters (accepted={accepted}, thawed={thawed}), "
        f"avg {elapsed / wake_iters:.6f} ms/iter",
    )

    if failures:
        print("BENCH KEEPALIVE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH KEEPALIVE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
