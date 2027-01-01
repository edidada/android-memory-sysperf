#!/usr/bin/env python3
"""cgroup v2 限额调参 what-if 扫描（`memcg_whatif.py`）微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/memcg_whatif.py`（knowledge/04 第 4.3 节）：
- memcg_whatif_high_grid：100 轮 × 走查 O 6 点网格（`group.bg.high_kb ∈ {0,1 000,1 600}` ×
  `memcg.zram_limit_kb ∈ {0,1 000}`，走查 M 的 5 步 charge），断言每轮关键点 `bg` 峰值 / 节流 / 换出与
  宿主 `free_kb / zram_used_kb` 与手算表一致
- memcg_whatif_max_grid：100 轮 × 走查 P 6 点网格（`group.app.max_kb ∈ {0,1 300,1 600}` ×
  `memcg.compress_ratio ∈ {2.0, 4.0}`，走查 N 的 5 步 charge），断言每轮 `max=1 300` 两点在步 3 组内
  OOM kill（`killed_pids=[302]`）、`max=1 600` 与不设 max 完全等价、压缩比 4.0 的 `free_kb` 主效应 +125
- memcg_whatif_queries：2 000 轮查询（`pareto` / `score` / `pivot` / `pivot3` / `marginal` / `find`）在预先
  回放好的走查 O 网格上的吞吐
- memcg_whatif_oom_group：200 轮 × 2 点 bool 轴网格（走查 S：`group.app.oom_group ∈ {False, True}`，
  3 步 charge），断言 False 点 `kill_steps=(1, 2) / max_events=2 / free_floor_kb=3 500`、True 点
  `kill_steps=(1,) / max_events=1 / oom_group_kills=1 / psi_some_avg10=1.5 / free_floor_kb=4 000`，
  `values("group.app.oom_group_kills") == [0, 1]`、`marginal("group.app.oom_group", "free_floor_kb") == {False: 3 500.0, True: 4 000.0}`
- memcg_whatif_swap_in_axis：200 轮 × 3 点数值轴网格（走查 U：`memcg.swap_in_kb_per_group_per_step ∈ {0, 100, 300}`，
  3 步 charge），断言 `values("group.app.swap_in_kb") == [0, 200, 200]`、
  `values("group.app.high_events") == [1, 3, 3]`、`values("group.app.psi_some_avg10") == [3.75, 45.0, 45.0]`、
  预算轴 `marginal("memcg.swap_in_kb_per_group_per_step", "group.app.high_events") == {0: 1.0, 100: 3.0, 300: 3.0}`、
  `pareto(("group.app.high_events", "group.app.psi_some_avg10"))` 只剩预算 0 点

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_whatif.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import (  # noqa: E402
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
MEMCG_WHATIF_HIGH_GRID_BUDGET_MS = 2500.0  # 100 轮 × 6 点 × 走查 M
MEMCG_WHATIF_MAX_GRID_BUDGET_MS = 2500.0  # 100 轮 × 6 点 × 走查 N
MEMCG_WHATIF_QUERIES_BUDGET_MS = 2000.0  # 2 000 轮查询
MEMCG_WHATIF_OOM_GROUP_BUDGET_MS = 1500.0  # 200 轮 × 2 点 bool 轴网格（走查 S）
MEMCG_WHATIF_SWAP_IN_AXIS_BUDGET_MS = 1500.0  # 200 轮 × 3 点预算轴网格（走查 U）

# 走查 M 场景（与 tests/test_memcg.py 同口径）
M_GROUPS = (("bg", 1_000, 0), ("fg", 0, 0))
M_MEMBERS = (
    ("bg_ui", 101, "bg", 500, 300, 0, ACTIVE),
    ("bg_worker", 102, "bg", 900, 400, 200, CACHED),
    ("fg_app", 201, "fg", 0, 500, 0, ACTIVE),
)
M_STEPS = (
    (0, ((101, 300, 0), (201, 200, 0))),
    (1_000, ((102, 500, 0), (201, 300, 0))),
    (2_000, ((101, 300, 0), (201, 200, 0))),
    (3_000, ((101, 400, 0), (201, 100, 0))),
    (4_000, ()),
)

# 走查 N 场景
N_GROUPS = (("app", 1_000, 1_300),)
N_MEMBERS = (
    ("app_ui", 301, "app", 300, 400, 0, ACTIVE),
    ("app_cache", 302, "app", 900, 400, 0, CACHED),
    ("app_service", 303, "app", 600, 100, 100, CACHED),
)
N_STEPS = (
    (0, ((303, 0, 300),)),
    (1_000, ((301, 500, 0),)),
    (2_000, ((301, 500, 0),)),
    (3_000, ((301, 100, 0),)),
    (4_000, ()),
)

# 走查 S 场景（memory.oom.group：只有 max=1 000，两次触顶）
S_GROUPS = (("app", 0, 1_000),)
S_MEMBERS = (
    ("app_cache_hi", 401, "app", 900, 600, 0, CACHED),
    ("app_cache_lo", 402, "app", 600, 600, 0, CACHED),
    ("app_ui", 403, "app", 300, 600, 0, ACTIVE),
)
S_STEPS = (
    (0, ((403, 100, 0),)),
    (1_000, ((403, 100, 0),)),
    (2_000, ()),
)

# 走查 U 场景（组内换入 → 再超 high → 又被换出，与 tests/test_memcg_swap_in.py 同口径）
U_GROUPS = (("app", 1_000, 0),)
U_MEMBERS = (("app_cache", 601, "app", 900, 800, 0, CACHED),)
U_STEPS = (
    (0, ((601, 300, 0),)),
    (1_000, ()),
    (2_000, ()),
)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _groups(specs):
    return [MemcgGroupConfig(name, high_kb=h, max_kb=m) for name, h, m in specs]


def _members(specs):
    return [
        MemcgMember(name, pid, group, adj, anon_kb=anon, file_kb=file, state=state)
        for name, pid, group, adj, anon, file, state in specs
    ]


def _steps(specs):
    return [
        (ts_ms, [MemcgCharge(pid, anon_kb=anon, file_kb=file) for pid, anon, file in charges])
        for ts_ms, charges in specs
    ]


def bench_memcg_whatif_high_grid() -> None:
    """100 轮 × 走查 O 6 点网格：high × zram 上限扫描的吞吐与关键点断言。"""
    iterations = 100
    steps = _steps(M_STEPS)
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)
    total_free = 0
    start = time.perf_counter()
    for _ in range(iterations):
        result = run_memcg_grid(
            _groups(M_GROUPS),
            lambda: _members(M_MEMBERS),
            steps,
            {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
            config=config,
            free_kb=5_000,
        )
        assert len(result) == 6
        p00 = result.find({"group.bg.high_kb": 0, "memcg.zram_limit_kb": 0})
        assert p00.summary["group.bg.peak_usage_kb"] == 2_400
        assert p00.summary["free_kb"] == 2_700
        assert p00.summary["free_floor_kb"] == 2_700
        p10 = result.find({"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 0})
        assert p10.summary["group.bg.peak_usage_kb"] == 2_200
        assert p10.summary["group.bg.throttled_steps"] == 3
        assert p10.summary["free_kb"] == 2_900
        p11 = result.find({"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000})
        assert p11.summary["group.bg.peak_usage_kb"] == 1_500
        assert p11.summary["group.bg.throttled_steps"] == 1
        assert p11.summary["group.bg.swapped_kb"] == 900
        assert p11.summary["free_kb"] == 3_350
        assert p11.summary["zram_used_kb"] == 450
        assert p11.summary["zram_peak_kb"] == 450
        assert p11.summary["group.bg.psi_peak_some_avg10"] == 60.0
        p16_0 = result.find({"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 0})
        assert p16_0.summary["group.bg.throttled_steps"] == 2
        assert p16_0.summary["free_kb"] == 2_900
        p16_1 = result.find({"group.bg.high_kb": 1_600, "memcg.zram_limit_kb": 1_000})
        assert p16_1.summary["group.bg.peak_usage_kb"] == 2_000
        assert p16_1.summary["group.bg.throttled_steps"] == 0
        assert p16_1.summary["group.bg.swapped_kb"] == 600
        assert p16_1.summary["free_kb"] == 3_200
        assert p16_1.summary["group.bg.psi_peak_some_avg10"] == 45.0
        total_free += sum(result.values("free_kb"))
    elapsed = (time.perf_counter() - start) * 1000.0

    per_round = 2_700 + 2_700 + 2_900 + 3_350 + 2_900 + 3_200  # 17 750
    assert total_free == per_round * iterations
    detail = (
        f"{iterations} iterations x 6-point grid (high_kb 3 x zram_limit_kb 2, "
        f"{len(steps)} steps), avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"free_by_point=[2700, 2700, 2900, 3350, 2900, 3200] free_sum={per_round}"
    )
    check_budget(
        "memcg_whatif_high_grid", elapsed, MEMCG_WHATIF_HIGH_GRID_BUDGET_MS, detail
    )


def bench_memcg_whatif_max_grid() -> None:
    """100 轮 × 走查 P 6 点网格：max × compress_ratio 扫描的吞吐与 OOM kill 断言。"""
    iterations = 150
    steps = _steps(N_STEPS)
    config = MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)
    total_kills = 0
    start = time.perf_counter()
    for _ in range(iterations):
        result = run_memcg_grid(
            _groups(N_GROUPS),
            lambda: _members(N_MEMBERS),
            steps,
            {"group.app.max_kb": [0, 1_300, 1_600], "memcg.compress_ratio": [2.0, 4.0]},
            config=config,
            free_kb=4_000,
        )
        assert len(result) == 6
        p0 = result.find({"group.app.max_kb": 0, "memcg.compress_ratio": 2.0})
        p1 = result.find({"group.app.max_kb": 0, "memcg.compress_ratio": 4.0})
        p2 = result.find({"group.app.max_kb": 1_300, "memcg.compress_ratio": 2.0})
        p3 = result.find({"group.app.max_kb": 1_300, "memcg.compress_ratio": 4.0})
        p4 = result.find({"group.app.max_kb": 1_600, "memcg.compress_ratio": 2.0})
        p5 = result.find({"group.app.max_kb": 1_600, "memcg.compress_ratio": 4.0})
        assert p0.kill_steps == () and p0.summary["free_kb"] == 3_250
        assert p1.kill_steps == () and p1.summary["free_kb"] == 3_375
        assert p1.summary["zram_used_kb"] == 125
        assert p2.kill_steps == (3,) and p2.summary["free_kb"] == 3_450
        assert p2.summary["group.app.killed_pids"] == [302]
        assert p2.summary["group.app.psi_peak_some_avg10"] == 45.0
        assert p3.kill_steps == (3,) and p3.summary["free_kb"] == 3_475
        assert p3.summary["zram_used_kb"] == 25 and p3.summary["zram_peak_kb"] == 125
        assert p4.summary == p0.summary and p5.summary == p1.summary
        marg = result.marginal("memcg.compress_ratio", "free_kb")
        assert abs(marg[4.0] - marg[2.0] - 275.0 / 3.0) < 1e-6
        total_kills += result.points[2].summary["oom_kills_total"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_kills == iterations
    detail = (
        f"{iterations} iterations x 6-point grid (max_kb 3 x compress_ratio 2, "
        f"{len(steps)} steps), avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"kill_point=(max=1300, ratio 2.0/4.0) kill_step=3 killed=[302] "
        f"free_ratio2=[3250, 3250, 3450] free_ratio4=[3375, 3375, 3475] "
        f"marginal_diff=275/3"
    )
    check_budget(
        "memcg_whatif_max_grid", elapsed, MEMCG_WHATIF_MAX_GRID_BUDGET_MS, detail
    )


def bench_memcg_whatif_queries() -> None:
    """2 000 轮查询：在预回放好的走查 O 网格上反复调用 pareto / score / pivot / pivot3 / marginal / find。"""
    iterations = 2_000
    steps = _steps(M_STEPS)
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)
    groups = _groups(M_GROUPS)
    result = run_memcg_grid(
        groups,
        lambda: _members(M_MEMBERS),
        steps,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=config,
        free_kb=5_000,
    )
    grid3 = run_memcg_grid(
        groups,
        lambda: _members(M_MEMBERS),
        steps,
        {
            "group.bg.high_kb": [1_000, 1_600],
            "memcg.zram_limit_kb": [0, 1_000],
            "group.fg.max_kb": [0],
        },
        config=config,
        free_kb=5_000,
    )
    weights = {"group.bg.peak_usage_kb": 1.0, "group.bg.throttled_steps": 1.0}
    start = time.perf_counter()
    for _ in range(iterations):
        front = result.pareto(
            ("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb")
        )
        assert len(front) == 4
        ranked = result.score(weights)
        assert ranked[0][1] == 0.333333 and ranked[-1][1] == 1.777778
        table = result.pivot("group.bg.high_kb", "memcg.zram_limit_kb", "group.bg.peak_usage_kb")
        assert table[(1_000, 1_000)] == 1_500.0
        cube = grid3.pivot3(
            "group.bg.high_kb", "memcg.zram_limit_kb", "group.fg.max_kb", "free_kb"
        )
        assert cube[(1_000, 1_000, 0)] == 3_350.0
        assert result.marginal("group.bg.high_kb", "free_kb")[1_000] == 3_125.0
        point = result.find({"group.bg.high_kb": 1_000, "memcg.zram_limit_kb": 1_000})
        assert point.kill_steps == ()
    elapsed = (time.perf_counter() - start) * 1000.0

    detail = (
        f"{iterations} iterations x (pareto 3 metrics + score 2 metrics + pivot + pivot3 + "
        f"marginal + find), avg {elapsed / iterations:.2f} us/iter; "
        f"front=4 top_score=0.333333 worst_score=1.777778"
    )
    check_budget(
        "memcg_whatif_queries", elapsed, MEMCG_WHATIF_QUERIES_BUDGET_MS, detail
    )


def bench_memcg_whatif_oom_group() -> None:
    """200 轮 × 2 点 bool 轴网格：`group.app.oom_group ∈ {False, True}`（走查 S）扫描吞吐与断言。"""
    iterations = 200
    steps = _steps(S_STEPS)
    config = MemcgConfig(zram_limit_kb=0, compress_ratio=2.0, kill_adj=500)
    total_floor = 0.0
    start = time.perf_counter()
    for _ in range(iterations):
        result = run_memcg_grid(
            _groups(S_GROUPS),
            lambda: _members(S_MEMBERS),
            steps,
            {"group.app.oom_group": [False, True]},
            config=config,
            free_kb=3_000,
        )
        assert len(result) == 2
        assert result.axis_names == ("group.app.oom_group",)
        p_false = result.find({"group.app.oom_group": False})
        p_true = result.find({"group.app.oom_group": True})
        assert p_false.kill_steps == (1, 2) and p_true.kill_steps == (1,)
        assert p_false.summary["group.app.max_events"] == 2
        assert p_false.summary["group.app.oom_kills"] == 2
        assert p_false.summary["group.app.oom_group_kills"] == 0
        assert p_false.summary["free_floor_kb"] == 3_500
        assert p_true.summary["group.app.max_events"] == 1
        assert p_true.summary["group.app.oom_kills"] == 2
        assert p_true.summary["group.app.oom_group_kills"] == 1
        assert p_true.summary["group.app.killed_pids"] == [401, 402]
        assert p_true.summary["group.app.psi_some_avg10"] == 1.5
        assert p_true.summary["free_floor_kb"] == 4_000
        assert result.values("group.app.oom_group_kills") == [0, 1]
        marg = result.marginal("group.app.oom_group", "free_floor_kb")
        assert marg == {False: 3_500.0, True: 4_000.0}
        total_floor += sum(marg.values())
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_floor == 7_500.0 * iterations
    detail = (
        f"{iterations} iterations x 2-point bool grid (group.app.oom_group False/True, "
        f"{len(steps)} steps), avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"kill_steps=False:(1,2) True:(1,) max_events=False:2 True:1 "
        f"oom_group_kills=[0,1] free_floor=[3500,4000]"
    )
    check_budget(
        "memcg_whatif_oom_group", elapsed, MEMCG_WHATIF_OOM_GROUP_BUDGET_MS, detail
    )


def bench_memcg_whatif_swap_in_axis() -> None:
    """200 轮 × 3 点数值轴网格：`memcg.swap_in_kb_per_group_per_step ∈ {0, 100, 300}`（走查 U）吞吐与断言。"""
    iterations = 200
    steps = _steps(U_STEPS)
    config = MemcgConfig(zram_limit_kb=600, compress_ratio=2.0)
    total_psi = 0.0
    start = time.perf_counter()
    for _ in range(iterations):
        result = run_memcg_grid(
            _groups(U_GROUPS),
            lambda: _members(U_MEMBERS),
            steps,
            {"memcg.swap_in_kb_per_group_per_step": [0, 100, 300]},
            config=config,
            free_kb=3_000,
        )
        assert len(result) == 3
        assert result.axis_names == ("memcg.swap_in_kb_per_group_per_step",)
        assert result.values("group.app.swap_in_kb") == [0, 200, 200]
        assert result.values("group.app.high_events") == [1, 3, 3]
        assert result.values("group.app.swapped_kb") == [100, 300, 300]
        assert result.values("group.app.psi_some_avg10") == [3.75, 45.0, 45.0]
        assert result.values("group.app.psi_full_avg10") == [0.0, 24.0, 24.0]
        assert result.marginal(
            "memcg.swap_in_kb_per_group_per_step", "group.app.high_events"
        ) == {0: 1.0, 100: 3.0, 300: 3.0}
        front = result.pareto(("group.app.high_events", "group.app.psi_some_avg10"))
        assert [p.params["memcg.swap_in_kb_per_group_per_step"] for p in front] == [0]
        total_psi += sum(result.values("group.app.psi_some_avg10"))
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_psi == 93.75 * iterations
    detail = (
        f"{iterations} iterations x 3-point swap-in budget grid (0/100/300, "
        f"{len(steps)} steps), avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"swap_in_kb=[0,200,200] high_events=[1,3,3] psi_some=[3.75,45.0,45.0] front=1"
    )
    check_budget(
        "memcg_whatif_swap_in_axis", elapsed, MEMCG_WHATIF_SWAP_IN_AXIS_BUDGET_MS, detail
    )


def main() -> int:
    bench_memcg_whatif_high_grid()
    bench_memcg_whatif_max_grid()
    bench_memcg_whatif_queries()
    bench_memcg_whatif_oom_group()
    bench_memcg_whatif_swap_in_axis()
    if failures:
        print("BENCH MEMCG WHATIF FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG WHATIF ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
