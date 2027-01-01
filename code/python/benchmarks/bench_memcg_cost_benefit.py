#!/usr/bin/env python3
"""cgroup v2 限额代价-收益扫描（`memcg_cost_benefit.py`）微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/memcg_cost_benefit.py`（knowledge/04 第 4.4 / 4.7 节）：
- memcg_cost_scan：60 轮 × 走查 Q 12 点扫描（`group.bg.high_kb ∈ {0,1 000,1 600}` ×
  `memcg.zram_limit_kb ∈ {0,1 000}` × `memcg.compress_ms_per_mb ∈ {0.0, 5.12}`，走查 M 的 5 步 charge），
  断言每轮关键点 `compress_ms`（4.5 / 3.0）、`free_floor_kb`（3 350 / 3 200）、`throttled_steps`（1 / 0）与
  默认帕累托前沿 2 行（0.0 档的 high=1 000 与 1 600）
- memcg_cost_queries：2 000 轮查询（`pareto` 默认 3 指标 / 体验-收益 2 指标 maximize / `score` 2 指标 /
  `find`）在预先构建好的走查 Q 12 点报告上的吞吐
- memcg_cost_swap_in（4.7 换入代价账本）：40 轮 ×（走查 Y `high_kb ∈ {0, 1 000}` × `swap_in_kb_per_group_per_step
  ∈ {0, 300}` 4 点 + 走查 X `swap_in_decompress_ms_per_mb ∈ {0.0, 5.12}` × `swap_in_cost_some_per_mb ∈ {0.0, 2.56}`
  4 点 = 每轮 8 点），断言换入指标（`swap_in_kb / swap_in_ms / swap_in_cost_some / total_swap_ms`）、
  high 事件 / PSI 峰值与 `pareto(maximize=...)` / `score` 结果

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_cost_benefit.py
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
from sysperf.memcg_cost_benefit import run_memcg_cost_benefit_scan  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
MEMCG_COST_SCAN_BUDGET_MS = 3000.0  # 60 轮 × 12 点 × 走查 M
MEMCG_COST_QUERIES_BUDGET_MS = 2500.0  # 2 000 轮查询
MEMCG_COST_SWAP_IN_BUDGET_MS = 3000.0  # 40 轮 ×（走查 Y 4 点 + 走查 X 4 点）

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


def _walk_q_report():
    return run_memcg_cost_benefit_scan(
        _groups(M_GROUPS),
        lambda: _members(M_MEMBERS),
        _steps(M_STEPS),
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
        free_kb=5_000,
    )


def bench_memcg_cost_scan() -> None:
    """60 轮 × 走查 Q 12 点扫描：代价-收益字段与帕累托前沿断言。"""
    iterations = 60
    steps = _steps(M_STEPS)
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)
    total_compress = 0.0
    start = time.perf_counter()
    for _ in range(iterations):
        report = run_memcg_cost_benefit_scan(
            _groups(M_GROUPS),
            lambda: _members(M_MEMBERS),
            steps,
            group="bg",
            compress_ms_per_mb=(0.0, 5.12),
            config=config,
            free_kb=5_000,
        )
        assert len(report) == 12
        p0 = report.find(1_000, 1_000, compress_ms_per_mb=0.0)
        assert p0.compress_ms == 0.0
        assert p0.group_peak_usage_kb == 1_500 and p0.free_floor_kb == 3_350
        assert (p0.throttled_steps, p0.swapped_kb, p0.zram_peak_kb) == (1, 900, 450)
        p1 = report.find(1_000, 1_000, compress_ms_per_mb=5.12)
        assert p1.compress_ms == 4.5 and p1.total_reclaimed_kb == 1_100
        assert p1.psi_peak_some_avg10 == 60.0
        p2 = report.find(1_600, 1_000, compress_ms_per_mb=5.12)
        assert p2.compress_ms == 3.0 and p2.free_floor_kb == 3_200
        assert p2.group_peak_usage_kb == 2_000 and p2.throttled_steps == 0
        front = report.pareto()
        assert [
            (r.high_kb, r.zram_limit_kb, r.compress_ms_per_mb) for r in front
        ] == [(1_000, 1_000, 0.0), (1_600, 1_000, 0.0)]
        total_compress += sum(r.compress_ms for r in report.rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    total_compress = round(total_compress, 3)
    assert total_compress == 7.5 * iterations
    detail = (
        f"{iterations} iterations x 12-point grid (high_kb 3 x zram_limit_kb 2 x "
        f"compress_ms_per_mb 2, {len(steps)} steps), avg "
        f"{elapsed / iterations * 1000.0:.1f} us/round; "
        f"compress_ms_by_point=[0,0,0,0,0,0,0,4.5,0,0,0,3.0] compress_ms_sum=7.5 "
        f"front=2 peak_min=1500 free_floor_max=3350"
    )
    check_budget("memcg_cost_scan", elapsed, MEMCG_COST_SCAN_BUDGET_MS, detail)


def bench_memcg_cost_queries() -> None:
    """2 000 轮查询：在预构建的走查 Q 报告上反复 pareto / score / find。"""
    iterations = 2_000
    report = _walk_q_report()
    weights = {"group_peak_usage_kb": 1.0, "throttled_steps": 1.0}
    total_rows = 0
    start = time.perf_counter()
    for _ in range(iterations):
        front = report.pareto()
        assert len(front) == 2
        front_some = report.pareto(
            ("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",)
        )
        assert len(front_some) == 3
        ranked = report.score(weights)
        assert ranked[0][1] == 0.333333 and ranked[-1][1] == 1.777778
        assert ranked[0][0].high_kb == 1_000
        assert (ranked[0][0].zram_limit_kb, ranked[0][0].compress_ms_per_mb) == (1_000, 0.0)
        row = report.find(1_000, 1_000, compress_ms_per_mb=5.12)
        assert row.compress_ms == 4.5
        total_rows += len(front) + len(front_some) + len(ranked)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_rows == (2 + 3 + 12) * iterations
    detail = (
        f"{iterations} iterations x (pareto 3 metrics + pareto 2 metrics maximize + "
        f"score 2 metrics + find), avg {elapsed / iterations * 1000.0:.2f} us/iter; "
        f"front=2 front_some=3 top_score=0.333333 worst_score=1.777778"
    )
    check_budget("memcg_cost_queries", elapsed, MEMCG_COST_QUERIES_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 4.7 换入代价账本：走查 Y（限额 × 换入预算）与走查 X（解压耗时 × some 代价）
# ---------------------------------------------------------------------------


def _u_members():
    return [MemcgMember("app_cache", 601, "app", 900, anon_kb=800, state=CACHED)]


def _v_members():
    return [
        MemcgMember(
            "app_a", 701, "app", 900, anon_kb=200, state=CACHED, swapped_kb=600, zram_kb=300
        ),
        MemcgMember(
            "app_b", 702, "app", 900, anon_kb=100, state=CACHED, swapped_kb=300, zram_kb=150
        ),
        MemcgMember(
            "app_c", 703, "app", 500, anon_kb=0, state=CACHED, swapped_kb=200, zram_kb=100
        ),
        MemcgMember("app_ui", 704, "app", 300, anon_kb=500, state=ACTIVE),
    ]


def bench_memcg_cost_swap_in() -> None:
    """40 轮 ×（走查 Y 4 点 + 走查 X 4 点）：换入代价账本字段与 pareto / score 断言。"""
    iterations = 40
    u_steps = [(0, [MemcgCharge(601, anon_kb=300)]), (1_000, []), (2_000, [])]
    v_steps = [(0, []), (1_000, []), (2_000, []), (3_000, [])]
    u_cfg = MemcgConfig(zram_limit_kb=600, compress_ratio=2.0)
    v_cfg = MemcgConfig(
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        swap_in_kb_per_group_per_step=400,
        swap_in_decompress_ms_per_mb=5.12,
        swap_in_cost_some_per_mb=2.56,
    )
    total_swap_in_kb = 0
    total_high_events = 0
    start = time.perf_counter()
    for _ in range(iterations):
        # 走查 Y：不设 high 两行零事件 / 零 PSI；high=1 000 换出 100 → free 底 2 750；
        # 再加预算 300 只换来 high 事件 3、some 峰值 45.0、swap_in_kb 200（free 底不变）
        y = run_memcg_cost_benefit_scan(
            _groups((("app", 1_000, 0),)),
            _u_members,
            u_steps,
            group="app",
            high_kb=(0, 1_000),
            zram_limit_kb=(600,),
            swap_in_kb_per_group_per_step=(0, 300),
            config=u_cfg,
            free_kb=3_000,
        )
        assert len(y) == 4
        assert [r.high_events for r in y.rows] == [0, 0, 1, 3]
        assert [r.swapped_kb for r in y.rows] == [0, 0, 100, 300]
        assert [r.swap_in_kb for r in y.rows] == [0, 0, 0, 200]
        assert [r.free_floor_kb for r in y.rows] == [2_700, 2_700, 2_750, 2_750]
        assert [r.psi_peak_some_avg10 for r in y.rows] == [0.0, 0.0, 15.0, 45.0]
        y_front = y.pareto(
            ("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",)
        )
        assert [(r.high_kb, r.swap_in_kb_per_group_per_step) for r in y_front] == [
            (0, 0),
            (1_000, 0),
        ]
        y_ranked = y.score({"psi_peak_some_avg10": 1.0})
        assert y_ranked[0][1] == 0.0 and y_ranked[-1][1] == 1.0
        assert y_ranked[2][1] == 0.333333
        total_high_events += sum(r.high_events for r in y.rows)

        # 走查 X：走查 V 的 1 100 kB 换入 × 解压 / some 代价 2 × 2；解压轴只动 swap_in_ms / total_swap_ms，
        # some 代价轴才动 swap_in_cost_some 与 PSI 峰值
        x = run_memcg_cost_benefit_scan(
            [MemcgGroupConfig("app", high_kb=0, max_kb=0)],
            _v_members,
            v_steps,
            group="app",
            high_kb=(0,),
            zram_limit_kb=(2_000,),
            swap_in_decompress_ms_per_mb=(0.0, 5.12),
            swap_in_cost_some_per_mb=(0.0, 2.56),
            config=v_cfg,
            free_kb=4_000,
        )
        assert len(x) == 4
        assert [r.swap_in_kb for r in x.rows] == [1_100, 1_100, 1_100, 1_100]
        assert [r.swap_in_ms for r in x.rows] == [0.0, 0.0, 5.5, 5.5]
        assert [r.swap_in_cost_some for r in x.rows] == [0.0, 2.75, 0.0, 2.75]
        assert [r.total_swap_ms for r in x.rows] == [0.0, 0.0, 5.5, 5.5]
        assert [r.psi_peak_some_avg10 for r in x.rows] == [0.0, 1.5, 0.0, 1.5]
        x_ranked = x.score({"swap_in_ms": 1.0, "swap_in_cost_some": 1.0})
        assert [s for _, s in x_ranked] == [0.0, 1.0, 1.0, 2.0]
        total_swap_in_kb += sum(r.swap_in_kb for r in x.rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_swap_in_kb == 4_400 * iterations
    assert total_high_events == 4 * iterations
    detail = (
        f"{iterations} iterations x (walkthrough Y 2x2 high_kb x swap_in_kb_per_group_per_step + "
        f"walkthrough X 2x2 swap_in_decompress_ms_per_mb x swap_in_cost_some_per_mb = 8 points/round), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"y_high_events=[0,0,1,3] y_swap_in_kb=[0,0,0,200] y_free_floor=[2700,2700,2750,2750] "
        f"y_some_peak=[0.0,0.0,15.0,45.0] y_front=2 "
        f"x_swap_in_ms=5.5 x_swap_in_cost_some=2.75 x_total_swap_ms=[0.0,0.0,5.5,5.5] "
        f"swap_in_kb_sum={total_swap_in_kb // iterations}"
    )
    check_budget("memcg_cost_swap_in", elapsed, MEMCG_COST_SWAP_IN_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_cost_scan()
    bench_memcg_cost_queries()
    bench_memcg_cost_swap_in()
    if failures:
        print("BENCH MEMCG COST BENEFIT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG COST BENEFIT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
