#!/usr/bin/env python3
"""dumpsys 真机状态解析与回放校验微基准：由 GitHub Actions 运行并输出性能数据。

覆盖本轮新增 `sysperf/dumpsys_state.py`：
- parse_activity_processes：300 个 Proc # 块的 dumpsys activity processes 文本解析
- replay_activity：300 进程 × 6 份快照（每 5s 一份）回放进 KeepAliveProcess 并逐进程比对
- parse_jobscheduler：200 个 Package 块的 dumpsys jobscheduler 键值子集解析
- reconcile_jobscheduler：200 个包 × 常规/加急两条通道的配额复算

用法（在 code/python 目录下）:
    python benchmarks/bench_state.py
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.dumpsys_state import (  # noqa: E402
    ActivitySnapshot,
    parse_activity_processes,
    parse_jobscheduler,
    reconcile_jobscheduler,
    replay_activity,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
PARSE_BUDGET_MS = 1000.0          # 300 进程文本 × 40 次解析
REPLAY_BUDGET_MS = 1200.0         # 300 进程 × 6 快照回放 × 15 次
JOBS_PARSE_BUDGET_MS = 1200.0     # 200 包文本 × 100 次解析（逐行正则匹配，单次约 5.5 ms，留足 CI 抖动余量）
JOBS_RECONCILE_BUDGET_MS = 800.0  # 200 包 × 2 通道 × 200 次

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def build_activity_text(n: int) -> str:
    """n 个进程：1/4 fg 顶层、1/4 svc 带 dataSync 前台服务、1/4 普通缓存、1/4 已冻结缓存。"""
    lines = ["ACTIVITY MANAGER PROCESSES (dumpsys activity processes)", ""]
    for i in range(n):
        mod = i % 4
        if mod == 0:
            kind, adj, frozen, fg, bind, jobs = "fg", 0, False, "[]", "[top]", "[]"
        elif mod == 1:
            kind, adj, frozen, fg, bind, jobs = "svc", 500, False, "[dataSync]", "[]", "[]"
        elif mod == 2:
            kind, adj, frozen, fg, bind, jobs = "cch", 900, False, "[]", "[]", "[]"
        else:
            kind, adj, frozen, fg, bind, jobs = "cch", 920, True, "[]", "[]", "[]"
        lines.append(
            f"    Proc # {i}: {kind}  F/ /P trm: 0 {1000 + i}:com.example.app{i}/u0a{i} (d)"
        )
        lines.append(f"      oom: max=1001 curRaw={adj} setRaw={adj} cur={adj} set={adj}")
        lines.append(f"      isFrozen={'true' if frozen else 'false'}")
        lines.append(f"      thawCount={i % 5}")
        lines.append(f"      fgServices={fg}")
        lines.append(f"      bindings={bind}")
        lines.append(f"      runningJobs={jobs}")
    return "\n".join(lines) + "\n"


def build_jobscheduler_text(n: int) -> str:
    lines = ["JOB SCHEDULER (dumpsys jobscheduler)", "", "  Device state:", "    inDeepDoze=false", ""]
    buckets = ("active", "working_set", "frequent", "rare")
    for i in range(n):
        lines.append(f"  Package com.example.pkg{i} (userId=0):")
        lines.append(f"    standbyBucket={buckets[i % 4]}")
        lines.append(f"    inForeground={'true' if i % 2 == 0 else 'false'}")
        lines.append(f"    regularUsedMs={i * 1000}")
        lines.append(f"    expeditedUsedMs={i * 500}")
        lines.append(f"    activeJobs=[{i}]")
    return "\n".join(lines) + "\n"


def main() -> int:
    n = 300

    # ---------- parse_activity_processes ----------
    activity_text = build_activity_text(n)
    records = parse_activity_processes(activity_text)
    assert len(records) == n, f"expect {n} records, got {len(records)}"
    assert records[0].kind == "fg" and records[0].adj == 0 and records[0].is_foreground()
    assert records[1].kind == "svc" and records[1].fg_services == ("dataSync",)
    assert records[2].kind == "cch" and records[2].adj == 900 and not records[2].frozen
    assert records[3].kind == "cch" and records[3].frozen is True and records[3].adj == 920

    parse_iters = 40
    start = time.perf_counter()
    for _ in range(parse_iters):
        parse_activity_processes(activity_text)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "dumpsys_parse_activity",
        elapsed,
        PARSE_BUDGET_MS,
        f"{n} procs × {parse_iters} iters, avg {elapsed / parse_iters:.4f} ms/parse",
    )

    # ---------- replay_activity ----------
    # 6 份快照（t=0..25000ms，每 5s 一份）：普通缓存进程在 t>=10000 时观测为冻结
    snapshots = []
    for idx in range(6):
        ts = idx * 5_000
        recs = tuple(
            replace(rec, frozen=True) if (rec.kind == "cch" and not rec.frozen and idx >= 2) else rec
            for rec in records
        )
        snapshots.append(ActivitySnapshot(ts_ms=ts, processes=recs))

    report = replay_activity(snapshots)
    assert report.snapshots == 6
    assert report.processes == n
    assert report.evaluations == n * 5, f"expect {n * 5} evaluations, got {report.evaluations}"
    assert report.matched == report.evaluations, "fixture timeline should match the model fully"
    assert report.mismatches == ()
    assert report.model_thaw_count == 0 and report.observed_thaw_delta == 0

    replay_iters = 15
    start = time.perf_counter()
    for _ in range(replay_iters):
        replay_activity(snapshots)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "dumpsys_replay_activity",
        elapsed,
        REPLAY_BUDGET_MS,
        f"{n} procs × 6 snapshots × {replay_iters} iters, "
        f"avg {elapsed / replay_iters:.4f} ms/replay, agreement={report.agreement:.3f}",
    )

    # ---------- parse_jobscheduler ----------
    n_pkgs = 200
    jobs_text = build_jobscheduler_text(n_pkgs)
    snap = parse_jobscheduler(jobs_text)
    assert len(snap.packages) == n_pkgs, f"expect {n_pkgs} packages, got {len(snap.packages)}"
    assert snap.packages[0].standby_bucket == "active"
    assert snap.packages[1].standby_bucket == "working_set"
    assert snap.packages[3].standby_bucket == "rare"
    assert snap.packages[n_pkgs - 1].regular_used_ms == (n_pkgs - 1) * 1000
    assert snap.packages[0].in_foreground is True and snap.packages[1].in_foreground is False
    assert snap.in_deep_doze is False and snap.next_maintenance_ms is None

    jobs_parse_iters = 100
    start = time.perf_counter()
    for _ in range(jobs_parse_iters):
        parse_jobscheduler(jobs_text)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "dumpsys_parse_jobscheduler",
        elapsed,
        JOBS_PARSE_BUDGET_MS,
        f"{n_pkgs} packages × {jobs_parse_iters} iters, "
        f"avg {elapsed / jobs_parse_iters:.4f} ms/parse",
    )

    # ---------- reconcile_jobscheduler ----------
    findings = reconcile_jobscheduler(snap)
    assert len(findings) == n_pkgs * 2, f"expect {n_pkgs * 2} findings, got {len(findings)}"
    assert findings[0].package == "com.example.pkg0"
    assert findings[0].standby_bucket == "active"

    reconcile_iters = 200
    start = time.perf_counter()
    for _ in range(reconcile_iters):
        reconcile_jobscheduler(snap)
    elapsed = (time.perf_counter() - start) * 1000.0
    check_budget(
        "dumpsys_reconcile_jobscheduler",
        elapsed,
        JOBS_RECONCILE_BUDGET_MS,
        f"{n_pkgs} packages × 2 kinds × {reconcile_iters} iters, "
        f"avg {elapsed / reconcile_iters:.4f} ms/iter",
    )

    if failures:
        print("BENCH STATE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH STATE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
