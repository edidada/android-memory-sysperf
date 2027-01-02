#!/usr/bin/env python3
"""派生指标过滤的布尔组合表达式（all / any / not 嵌套）微基准（7.43）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.28 节（7.43，走查 FR ~ FW）——`memcg_global_filter` 新增 `MetricNot / MetricAll / MetricAny`
与 `normalize_filter / check_filter_expr / describe_filter`，六个 `filter_grid` 改按表达式短路求值。每项只在计时
循环外构建一次网格 / 报告，计时循环内只调用 `filter_grid` 并断言结构不变量：
- filter_logic_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit
  [50.0, 300.0]`，4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` /
  `backpressure_steps [0, 0, 2, 2]` / `first_kill_step [2, None, None, None]`）；200 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`{"any": [kills >= 1, reclaimed_file_kb >= 800]}`（P0 / P2 / P3）/
  `{"not": kills >= 1}`（P1 / P2 / P3）/ 嵌套 `{"all": [{"any": [...]}, {"not": backpressure_steps >= 2}]}`
  （P0）/ 嵌套 `{"any": [{"all": [kills >= 1, backpressure_steps == 0]}, first_kill_step == None]}`（全 4 点）；
- filter_logic_memcg：走查 O 6 点网格（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb [0, 1000]`，
  `group.bg.throttled_steps [0, 0, 3, 1, 2, 0]` / `group.bg.swapped_kb [0, 0, 0, 900, 0, 600]` / `free_kb
  [2700, 2700, 2900, 3350, 2900, 3200]`）；150 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：OR
  `[throttled_steps >= 2, swapped_kb >= 600]`（P2 / P3 / P4 / P5）/ NOT `throttled_steps == 0`（P2 / P3 / P4）/
  嵌套 `any(all(throttled >= 1, swapped == 0), throttled == 0)`（P0 / P1 / P2 / P4 / P5）/
  `all(not(throttled == 0), free_kb >= 2900)`（P2 / P3 / P4）；
- filter_logic_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]` /
  `backpressure_steps [2, 2, 1, 1]` / `backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`）与走查 Q 12 行
  `MemcgCostBenefitReport`（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`free_floor_kb` 行 6/7 = 3350、行 10/11 =
  3200、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`）；120 轮 × 8 次（CB 4 次：
  OR `peak_some <= 23.0 或 >= 33.0`（A / D 2 行）/ NOT `backpressure_steps >= 2`（C / D 2 行）/
  `all(any(bp_cms >= 4.0, peak_some >= 30.0), swap_cost_some_per_mb == 2.56)`（B / D 2 行）/
  `any(all(peak_some <= 26.0, backpressure_steps >= 2), peak_some >= 33.0)`（A / B / D 3 行）；Memcg CB 4 次：
  OR `compress_ms >= 3.0 或 total_reclaimed_kb >= 800`（行 6/7/10/11 4 行）/ NOT `high_kb == 0`（行 4~11 8 行）/
  `all(not(high_kb == 0), free_floor_kb >= 3200)`（行 6/7/10/11 4 行）/ 嵌套
  `any(all(zram == 1000, cm == 5.12), compress_ms >= 3.0)`（行 3/7/11 3 行））；断言行与 grid 点逐 id 复用、
  轴元组属性收窄、新对象、原报告不变

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_logic.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.cost_benefit import run_cost_benefit_scan  # noqa: E402
from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.lmkd_policy import LmkdConfig  # noqa: E402
from sysperf.lmkd_whatif import run_grid  # noqa: E402
from sysperf.memcg import (  # noqa: E402
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_cost_benefit import run_memcg_cost_benefit_scan  # noqa: E402
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 200 轮 × 4 次布尔表达式 filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 150 轮 × 4 次布尔表达式 filter_grid（走查 O 6 点网格）
REPORT_BUDGET_MS = 3000.0  # 120 轮 × 8 次布尔表达式 filter_grid（走查 G 4 行 + 走查 Q 12 行）

LMKD_ROUNDS = 200
MEMCG_ROUNDS = 150
REPORT_ROUNDS = 120

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"

LMKD_TITLE = "walkthrough D 2×2 grid: some_threshold [40.0, 6.0] × thrashing_limit [50.0, 300.0] (4 points)"
MEMCG_TITLE = "walkthrough O 6-point grid: bg.high_kb [0, 1000, 1600] × zram_limit_kb [0, 1000]"
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport + walkthrough Q 12-row MemcgCostBenefitReport"
)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / G / Q（与 tests/test_filter_logic_expr.py 同口径）
# ---------------------------------------------------------------------------


def _lmkd_base() -> SimConfig:
    return SimConfig(
        mem_total_kb=40_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        lmkd=LmkdConfig(kill_timeout_ms=0, medium_adj=800, critical_adj=0),
        swap_total_kb=0,
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=40.0, full_threshold=10.0, target_margin_kb=200
        ),
    )


def _lmkd_procs():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED
        )
    ]


def _grid_d():
    """走查 D 2×2 网格 4 点。"""
    return run_grid(
        _lmkd_base(),
        _lmkd_procs,
        [(0, 350), (1_000, 350)],
        {SOME: (40.0, 6.0), "ro.lmk.thrashing_limit": (50.0, 300.0)},
        free_kb=600,
    )


def _m_groups():
    return [MemcgGroupConfig("bg", high_kb=1_000, max_kb=0), MemcgGroupConfig("fg")]


def _m_members():
    return [
        MemcgMember("bg_ui", 101, "bg", 500, anon_kb=300, state=ACTIVE),
        MemcgMember("bg_worker", 102, "bg", 900, anon_kb=400, file_kb=200, state=CACHED),
        MemcgMember("fg_app", 201, "fg", 0, anon_kb=500, state=ACTIVE),
    ]


M_STEPS = [
    (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
    (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
    (4_000, []),
]


def _m_config() -> MemcgConfig:
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _grid_o():
    """走查 O 6 点网格。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _cb_base() -> SimConfig:
    return SimConfig(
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
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0,
            compress_ms_per_mb=5.12,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def _cb_procs():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
        )
    ]


def _report_g():
    """走查 G 2×2 代价-收益报告 4 行（A / B / C / D）。"""
    return run_cost_benefit_scan(
        _cb_base(),
        _cb_procs,
        [(0, 350), (1_000, 350)],
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _report_q():
    """走查 Q 12 行 cgroup 代价-收益报告（high × zram × compress_ms_per_mb）。"""
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _point_ids(result) -> tuple[int, ...]:
    return tuple(id(p) for p in result.points)


def _row_ids(report) -> tuple[int, ...]:
    return tuple(id(r) for r in report.rows)


# 走查 D / O 上的四个布尔表达式（映射写法，每轮重复使用同一份字面量）
D_ANY = {"any": [("kills", ">=", 1), ("reclaimed_file_kb", ">=", 800)]}
D_NOT = {"not": ("kills", ">=", 1)}
D_NEST_ALL = {
    "all": [
        {"any": [("kills", ">=", 1), ("reclaimed_file_kb", ">=", 800)]},
        {"not": ("backpressure_steps", ">=", 2)},
    ]
}
D_NEST_ANY = {
    "any": [
        {"all": [("kills", ">=", 1), ("backpressure_steps", "==", 0)]},
        ("first_kill_step", "==", None),
    ]
}

O_ANY = {"any": [("group.bg.throttled_steps", ">=", 2), ("group.bg.swapped_kb", ">=", 600)]}
O_NOT = {"not": ("group.bg.throttled_steps", "==", 0)}
O_NEST_ANY = {
    "any": [
        {"all": [("group.bg.throttled_steps", ">=", 1), ("group.bg.swapped_kb", "==", 0)]},
        ("group.bg.throttled_steps", "==", 0),
    ]
}
O_NOT_ALL = {
    "all": [{"not": ("group.bg.throttled_steps", "==", 0)}, ("free_kb", ">=", 2_900)]
}

CB_ANY = {"any": [("peak_some", "<=", 23.0), ("peak_some", ">=", 33.0)]}
CB_NOT = {"not": ("backpressure_steps", ">=", 2)}
CB_NEST_ALL = {
    "all": [
        {"any": [("backpressure_compress_ms", ">=", 4.0), ("peak_some", ">=", 30.0)]},
        ("swap_cost_some_per_mb", "==", 2.56),
    ]
}
CB_NEST_ANY = {
    "any": [
        {"all": [("peak_some", "<=", 26.0), ("backpressure_steps", ">=", 2)]},
        ("peak_some", ">=", 33.0),
    ]
}

MQ_ANY = {"any": [("compress_ms", ">=", 3.0), ("total_reclaimed_kb", ">=", 800)]}
MQ_NOT = {"not": ("high_kb", "==", 0)}
MQ_NOT_ALL = {
    "all": [{"not": ("high_kb", "==", 0)}, ("free_floor_kb", ">=", 3_200)]
}
MQ_NEST_ANY = {
    "any": [
        {"all": [("zram_limit_kb", "==", 1_000), ("compress_ms_per_mb", "==", 5.12)]},
        ("compress_ms", ">=", 3.0),
    ]
}


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.filter_grid 的布尔组合（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_filter_logic_lmkd() -> None:
    """走查 D 4 点网格 200 轮：每轮 4 次布尔表达式 filter_grid（OR / NOT / 嵌套 all / 嵌套 any）。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.axis_names == (SOME, THRASH)
    assert grid.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    assert grid.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = grid.points

    any_ids = (id(p0), id(p2), id(p3))
    not_ids = (id(p1), id(p2), id(p3))
    nest_all_ids = (id(p0),)
    nest_any_ids = (id(p0), id(p1), id(p2), id(p3))

    any_ref = grid.filter_grid(D_ANY)
    not_ref = grid.filter_grid(D_NOT)
    nest_all_ref = grid.filter_grid(D_NEST_ALL)
    nest_any_ref = grid.filter_grid(D_NEST_ANY)
    assert _point_ids(any_ref) == any_ids
    assert any_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _point_ids(not_ref) == not_ids
    assert not_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _point_ids(nest_all_ref) == nest_all_ids
    assert nest_all_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert _point_ids(nest_any_ref) == nest_any_ids
    assert nest_any_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) OR：kills >= 1 或 reclaimed_file_kb >= 800（P0 / P2 / P3）
        res = grid.filter_grid(D_ANY)
        assert res is not any_ref
        assert _point_ids(res) == any_ids
        assert len(res) == 3
        # 2) NOT：非(kills >= 1)（P1 / P2 / P3）
        res = grid.filter_grid(D_NOT)
        assert res is not not_ref
        assert _point_ids(res) == not_ids
        assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        # 3) 嵌套 all(any(...), not(...))：只留 P0，两轴都收窄成单值
        res = grid.filter_grid(D_NEST_ALL)
        assert res is not nest_all_ref
        assert _point_ids(res) == nest_all_ids
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        # 4) 嵌套 any(all(...), first_kill_step == None)：全 4 点保留、轴值不变
        res = grid.filter_grid(D_NEST_ANY)
        assert res is not nest_any_ref
        assert _point_ids(res) == nest_any_ids
        assert len(res) == 4
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 800
    # 原网格不变
    assert len(grid) == 4
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("kills") == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filters=4), kept points per round=3+3+1+4=11, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("filter_logic_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid 的布尔组合（走查 O 6 点网格）
# ---------------------------------------------------------------------------


def bench_filter_logic_memcg() -> None:
    """走查 O 6 点网格 150 轮：每轮 4 次布尔表达式 filter_grid（OR / NOT / 嵌套 any / not+all）。"""
    grid = _grid_o()
    assert len(grid) == 6
    assert grid.axis_names == (BG_HIGH, ZRAM)
    assert grid.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert grid.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = grid.points

    any_ids = (id(o2), id(o3), id(o4), id(o5))
    not_ids = (id(o2), id(o3), id(o4))
    nest_any_ids = (id(o0), id(o1), id(o2), id(o4), id(o5))
    not_all_ids = (id(o2), id(o3), id(o4))

    any_ref = grid.filter_grid(O_ANY)
    not_ref = grid.filter_grid(O_NOT)
    nest_any_ref = grid.filter_grid(O_NEST_ANY)
    not_all_ref = grid.filter_grid(O_NOT_ALL)
    assert _point_ids(any_ref) == any_ids
    assert any_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert _point_ids(not_ref) == not_ids
    assert not_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert _point_ids(nest_any_ref) == nest_any_ids
    assert nest_any_ref.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert _point_ids(not_all_ref) == not_all_ids
    assert not_all_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) OR：throttled_steps >= 2 或 swapped_kb >= 600（P2 / P3 / P4 / P5）
        res = grid.filter_grid(O_ANY)
        assert res is not any_ref
        assert _point_ids(res) == any_ids
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
        # 2) NOT：非(throttled_steps == 0)（P2 / P3 / P4）
        res = grid.filter_grid(O_NOT)
        assert res is not not_ref
        assert _point_ids(res) == not_ids
        assert len(res) == 3
        # 3) 嵌套 any(all(throttled >= 1, swapped == 0), throttled == 0)（P0 / P1 / P2 / P4 / P5）
        res = grid.filter_grid(O_NEST_ANY)
        assert res is not nest_any_ref
        assert _point_ids(res) == nest_any_ids
        assert res.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
        # 4) all(not(throttled == 0), free_kb >= 2900)（P2 / P3 / P4）
        res = grid.filter_grid(O_NOT_ALL)
        assert res is not not_all_ref
        assert _point_ids(res) == not_all_ids
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 600
    # 原网格不变
    assert len(grid) == 6
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filters=4), kept points per round=4+3+5+3=15, "
        f"points=6 axis_values={axis_values_snapshot}"
    )
    check_budget("filter_logic_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：CostBenefitReport / MemcgCostBenefitReport 的布尔组合（走查 G + 走查 Q）
# ---------------------------------------------------------------------------


def bench_filter_logic_reports() -> None:
    """走查 G 4 行报告 + 走查 Q 12 行报告各 120 轮 × 4 次布尔表达式 filter_grid。"""
    cb = _report_g()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    c0, c1, c2, c3 = cb.rows
    cg0, cg1, cg2, cg3 = cb.grid.points

    cb_any_ids = (id(c0), id(c3))
    cb_not_ids = (id(c2), id(c3))
    cb_nest_all_ids = (id(c1), id(c3))
    cb_nest_any_ids = (id(c0), id(c1), id(c3))

    cb_any_ref = cb.filter_grid(CB_ANY)
    cb_not_ref = cb.filter_grid(CB_NOT)
    cb_nest_all_ref = cb.filter_grid(CB_NEST_ALL)
    cb_nest_any_ref = cb.filter_grid(CB_NEST_ANY)
    assert _row_ids(cb_any_ref) == cb_any_ids
    assert tuple(id(p) for p in cb_any_ref.grid.points) == (id(cg0), id(cg3))
    assert cb_any_ref.some_thresholds == (6.0, 20.0)
    assert cb_any_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert _row_ids(cb_not_ref) == cb_not_ids
    assert tuple(id(p) for p in cb_not_ref.grid.points) == (id(cg2), id(cg3))
    assert cb_not_ref.some_thresholds == (20.0,)
    assert cb_not_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert _row_ids(cb_nest_all_ref) == cb_nest_all_ids
    assert tuple(id(p) for p in cb_nest_all_ref.grid.points) == (id(cg1), id(cg3))
    assert cb_nest_all_ref.some_thresholds == (6.0, 20.0)
    assert cb_nest_all_ref.swap_cost_some_per_mb == (2.56,)
    assert _row_ids(cb_nest_any_ref) == cb_nest_any_ids
    assert tuple(id(p) for p in cb_nest_any_ref.grid.points) == (id(cg0), id(cg1), id(cg3))
    assert cb_nest_any_ref.some_thresholds == (6.0, 20.0)
    assert cb_nest_any_ref.swap_cost_some_per_mb == (0.0, 2.56)

    cb_axis_snapshot = dict(cb.grid.axis_values)
    cb_row_ids = _row_ids(cb)

    mq = _report_q()
    assert len(mq) == 12
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.free_floor_kb for r in mq.rows] == [
        2_700, 2_700, 2_700, 2_700, 2_900, 2_900,
        3_350, 3_350, 2_900, 2_900, 3_200, 3_200,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    mr = mq.rows
    mp = mq.grid.points

    mq_any_ids = (id(mr[6]), id(mr[7]), id(mr[10]), id(mr[11]))
    mq_not_ids = tuple(id(mr[i]) for i in range(4, 12))
    mq_nest_any_ids = (id(mr[3]), id(mr[7]), id(mr[11]))

    mq_any_ref = mq.filter_grid(MQ_ANY)
    mq_not_ref = mq.filter_grid(MQ_NOT)
    mq_not_all_ref = mq.filter_grid(MQ_NOT_ALL)
    mq_nest_any_ref = mq.filter_grid(MQ_NEST_ANY)
    assert _row_ids(mq_any_ref) == mq_any_ids
    assert tuple(id(p) for p in mq_any_ref.grid.points) == (
        id(mp[6]), id(mp[7]), id(mp[10]), id(mp[11]),
    )
    assert mq_any_ref.high_kb == (1_000, 1_600)
    assert mq_any_ref.zram_limit_kb == (1_000,)
    assert mq_any_ref.compress_ms_per_mb == (0.0, 5.12)
    assert _row_ids(mq_not_ref) == mq_not_ids
    assert tuple(id(p) for p in mq_not_ref.grid.points) == tuple(id(mp[i]) for i in range(4, 12))
    assert mq_not_ref.high_kb == (1_000, 1_600)
    assert mq_not_ref.zram_limit_kb == (0, 1_000)
    assert mq_not_ref.compress_ms_per_mb == (0.0, 5.12)
    assert _row_ids(mq_not_all_ref) == mq_any_ids
    assert tuple(id(p) for p in mq_not_all_ref.grid.points) == (
        id(mp[6]), id(mp[7]), id(mp[10]), id(mp[11]),
    )
    assert mq_not_all_ref.high_kb == (1_000, 1_600)
    assert mq_not_all_ref.zram_limit_kb == (1_000,)
    assert _row_ids(mq_nest_any_ref) == mq_nest_any_ids
    assert tuple(id(p) for p in mq_nest_any_ref.grid.points) == (
        id(mp[3]), id(mp[7]), id(mp[11]),
    )
    assert mq_nest_any_ref.high_kb == (0, 1_000, 1_600)
    assert mq_nest_any_ref.zram_limit_kb == (1_000,)
    assert mq_nest_any_ref.compress_ms_per_mb == (5.12,)

    mq_axis_snapshot = dict(mq.grid.axis_values)
    mq_row_ids = _row_ids(mq)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # --- 走查 G 4 行代价-收益报告 ---
        # 1) OR：peak_some <= 23.0 或 peak_some >= 33.0（A / D）
        res = cb.filter_grid(CB_ANY)
        assert res is not cb_any_ref
        assert _row_ids(res) == cb_any_ids
        assert res.some_thresholds == (6.0, 20.0)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # 2) NOT：非(backpressure_steps >= 2)（C / D）
        res = cb.filter_grid(CB_NOT)
        assert res is not cb_not_ref
        assert _row_ids(res) == cb_not_ids
        assert res.some_thresholds == (20.0,)
        assert tuple(id(p) for p in res.grid.points) == (id(cg2), id(cg3))
        # 3) all(any(bp_cms >= 4.0, peak_some >= 30.0), swap_cost == 2.56)（B / D）
        res = cb.filter_grid(CB_NEST_ALL)
        assert res is not cb_nest_all_ref
        assert _row_ids(res) == cb_nest_all_ids
        assert res.swap_cost_some_per_mb == (2.56,)
        assert res.some_thresholds == (6.0, 20.0)
        # 4) any(all(peak_some <= 26.0, backpressure_steps >= 2), peak_some >= 33.0)（A / B / D）
        res = cb.filter_grid(CB_NEST_ANY)
        assert res is not cb_nest_any_ref
        assert _row_ids(res) == cb_nest_any_ids
        assert res.some_thresholds == (6.0, 20.0)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # --- 走查 Q 12 行 cgroup 代价-收益报告 ---
        # 5) OR：compress_ms >= 3.0 或 total_reclaimed_kb >= 800（行 6 / 7 / 10 / 11）
        res = mq.filter_grid(MQ_ANY)
        assert res is not mq_any_ref
        assert _row_ids(res) == mq_any_ids
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 6) NOT：非(high_kb == 0)（行 4 ~ 11）
        res = mq.filter_grid(MQ_NOT)
        assert res is not mq_not_ref
        assert _row_ids(res) == mq_not_ids
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (0, 1_000)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 7) all(not(high_kb == 0), free_floor_kb >= 3200)（行 6 / 7 / 10 / 11）
        res = mq.filter_grid(MQ_NOT_ALL)
        assert res is not mq_not_all_ref
        assert _row_ids(res) == mq_any_ids
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        # 8) any(all(zram == 1000, cm == 5.12), compress_ms >= 3.0)（行 3 / 7 / 11）
        res = mq.filter_grid(MQ_NEST_ANY)
        assert res is not mq_nest_any_ref
        assert _row_ids(res) == mq_nest_any_ids
        assert res.high_kb == (0, 1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (5.12,)
        calls_total += 8

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * REPORT_ROUNDS == 960
    # 原报告不变（行 / grid 点 / 轴元组属性）
    assert len(cb) == 4
    assert _row_ids(cb) == cb_row_ids
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert dict(cb.grid.axis_values) == cb_axis_snapshot
    assert len(cb.grid.points) == 4
    assert len(mq) == 12
    assert _row_ids(mq) == mq_row_ids
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert dict(mq.grid.axis_values) == mq_axis_snapshot
    assert len(mq.grid.points) == 12
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=8 (CostBenefitReport=4, MemcgCostBenefitReport=4), "
        f"kept rows per round=2+2+2+3+4+8+4+3=28, rows=4+12 grid_points=4+12"
    )
    check_budget("filter_logic_reports", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_filter_logic_lmkd()
    bench_filter_logic_memcg()
    bench_filter_logic_reports()
    if failures:
        print("BENCH FILTER_LOGIC FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_LOGIC ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
