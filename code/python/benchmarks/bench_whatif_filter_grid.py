#!/usr/bin/env python3
"""what-if 网格 / 代价-收益报告的派生指标过滤推广（7.42）微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.27 节（7.42，走查 FK ~ FQ）——把 7.41 的 `filter_grid` 推广到其余四个 what-if / 代价-收益
结果类，每项只在计时循环外构建一次网格 / 报告，计时循环内只调用 `filter_grid` 并断言结构不变量：
- whatif_filter_grid_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × ro.lmk.thrashing_limit
  [50.0, 300.0]`，4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` /
  `backpressure_steps [0, 0, 2, 2]` / `first_kill_step [2, None, None, None]`）；200 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`MetricWhere("kills", ">=", 1)`（1 点）/ 双条件三元组
  `[reclaimed_file_kb >= 800, backpressure_steps == 2]`（2 点）/ `MetricWhere("first_kill_step", "!=", None)`
  （3 点）/ 混写 `[MetricWhere("kills", "==", 0), {"metric": "backpressure_steps", "op": ">=", "value": 1}]`
  （2 点）：断言点对象逐 id 复用保序、axis_values 收窄与参照一致、每次返回新对象、原网格 4 点不变；
- whatif_filter_grid_memcg：走查 O 6 点网格（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb
  [0, 1000]`，`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]` / `group.bg.swapped_kb [0, 0, 0, 900, 0, 600]` /
  `oom_kills_total` 全 0）；150 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  `group.bg.throttled_steps >= 1`（3 点）/ `== 0`（3 点）/ 双条件 `[throttled_steps >= 1, swapped_kb >= 1]`
  （点 3 单点）/ `oom_kills_total == 0`（全 6 点、轴值不变）；
- whatif_filter_grid_reports：走查 G 4 行 `CostBenefitReport`（`some_threshold [6.0, 20.0] ×
  swap_cost_some_per_mb [0.0, 2.56]`，`peak_some [23.0, 26.0, 30.0, 33.0]` / `backpressure_steps [2, 2, 1, 1]` /
  `backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]` / `compress_ms` 全 6.0）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`high_kb [0, 1000, 1600] × zram_limit_kb [0, 1000] × compress_ms_per_mb [0.0, 5.12]`，`compress_ms` 行 7 = 4.5 /
  行 11 = 3.0 / 其余 0.0，`free_floor_kb` 行 6/7 = 3350、行 10/11 = 3200）；120 轮 × 8 次（CB 4 次：`peak_some <= 26.0`
  → A/B 2 行 / `[backpressure_steps == 1, peak_some >= 30.0]` → C/D 2 行 / `backpressure_compress_ms >= 4.0`
  → A/B 2 行 / `compress_ms >= 6.0` → 全 4 行；Memcg CB 4 次：`compress_ms >= 3.0` → 行 7/11 2 行 / `free_floor_kb
  >= 3200` → 行 6/7/10/11 4 行 / `[group_peak_usage_kb <= 1500, swapped_kb >= 600]` → 行 6/7 2 行 /
  `total_reclaimed_kb >= 800` → 行 6/7/10/11 4 行）：断言行与 grid 点逐 id 复用、轴元组属性收窄、新对象、原报告不变

用法（在 code/python 目录下）:
    python benchmarks/bench_whatif_filter_grid.py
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
from sysperf.memcg_global_filter import MetricWhere  # noqa: E402
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 200 轮 × 4 次 filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 150 轮 × 4 次 filter_grid（走查 O 6 点网格）
REPORT_BUDGET_MS = 3000.0  # 120 轮 × 8 次 filter_grid（走查 G 4 行 + 走查 Q 12 行）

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
# 夹具：走查 D / O / G / Q（与 tests/test_whatif_filter_grid.py 同口径）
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


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.filter_grid（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_whatif_filter_grid_lmkd() -> None:
    """走查 D 4 点网格 200 轮：每轮 4 次 filter_grid（kills>=1 / 双条件 / first_kill_step!=None / MetricWhere+映射混写）。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.axis_names == (SOME, THRASH)
    assert grid.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    assert grid.values("first_kill_step") == [2, None, None, None]

    kill_ref = grid.filter_grid(MetricWhere("kills", ">=", 1))
    pair_ref = grid.filter_grid(
        [("reclaimed_file_kb", ">=", 800), ("backpressure_steps", "==", 2)]
    )
    none_ref = grid.filter_grid(MetricWhere("first_kill_step", "!=", None))
    mixed_ref = grid.filter_grid(
        [
            MetricWhere("kills", "==", 0),
            {"metric": "backpressure_steps", "op": ">=", "value": 1},
        ]
    )

    kill_ids = (id(grid.points[0]),)
    pair_ids = (id(grid.points[2]), id(grid.points[3]))
    none_ids = (id(grid.points[1]), id(grid.points[2]), id(grid.points[3]))
    assert _point_ids(kill_ref) == kill_ids
    assert kill_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert _point_ids(pair_ref) == pair_ids
    assert pair_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert _point_ids(none_ref) == none_ids
    assert none_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _point_ids(mixed_ref) == pair_ids
    assert mixed_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) 单条件 MetricWhere：kills >= 1（只留 P0）
        res = grid.filter_grid(MetricWhere("kills", ">=", 1))
        assert res is not kill_ref
        assert _point_ids(res) == kill_ids
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        # 2) 双条件三元组 AND：reclaimed_file_kb >= 800 且 backpressure_steps == 2（P2 / P3）
        res = grid.filter_grid(
            [("reclaimed_file_kb", ">=", 800), ("backpressure_steps", "==", 2)]
        )
        assert res is not pair_ref
        assert _point_ids(res) == pair_ids
        assert len(res) == 2
        # 3) 派生指标：first_kill_step != None（P1 / P2 / P3）
        res = grid.filter_grid(MetricWhere("first_kill_step", "!=", None))
        assert res is not none_ref
        assert _point_ids(res) == none_ids
        assert len(res) == 3
        # 4) MetricWhere + 映射混写：kills == 0 且 backpressure_steps >= 1（P2 / P3）
        res = grid.filter_grid(
            [
                MetricWhere("kills", "==", 0),
                {"metric": "backpressure_steps", "op": ">=", "value": 1},
            ]
        )
        assert res is not mixed_ref
        assert _point_ids(res) == pair_ids
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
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
        f"calls per round=4 (filters=4), kept points per round=1+2+3+2=8, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("whatif_filter_grid_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O 6 点网格）
# ---------------------------------------------------------------------------


def bench_whatif_filter_grid_memcg() -> None:
    """走查 O 6 点网格 150 轮：每轮 4 次 filter_grid（throttled>=1 / ==0 / 双条件 / oom_kills_total==0）。"""
    grid = _grid_o()
    assert len(grid) == 6
    assert grid.axis_names == (BG_HIGH, ZRAM)
    assert grid.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert grid.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid.values("oom_kills_total") == [0, 0, 0, 0, 0, 0]

    hot_ref = grid.filter_grid(("group.bg.throttled_steps", ">=", 1))
    idle_ref = grid.filter_grid(("group.bg.throttled_steps", "==", 0))
    both_ref = grid.filter_grid(
        [("group.bg.throttled_steps", ">=", 1), ("group.bg.swapped_kb", ">=", 1)]
    )
    all_ref = grid.filter_grid(("oom_kills_total", "==", 0))

    hot_ids = (id(grid.points[2]), id(grid.points[3]), id(grid.points[4]))
    idle_ids = (id(grid.points[0]), id(grid.points[1]), id(grid.points[5]))
    both_ids = (id(grid.points[3]),)
    all_ids = _point_ids(grid)
    assert _point_ids(hot_ref) == hot_ids
    assert hot_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert _point_ids(idle_ref) == idle_ids
    assert idle_ref.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert _point_ids(both_ref) == both_ids
    assert both_ref.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert _point_ids(all_ref) == all_ids
    assert all_ref.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) throttled_steps >= 1（P2 / P3 / P4，high 收窄到 (1000, 1600)）
        res = grid.filter_grid(("group.bg.throttled_steps", ">=", 1))
        assert res is not hot_ref
        assert _point_ids(res) == hot_ids
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
        # 2) throttled_steps == 0（P0 / P1 / P5，high 收窄到 (0, 1600)）
        res = grid.filter_grid(("group.bg.throttled_steps", "==", 0))
        assert res is not idle_ref
        assert _point_ids(res) == idle_ids
        assert res.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
        # 3) 双条件 AND：throttled_steps >= 1 且 swapped_kb >= 1（只留 P3，两轴都收窄成单值）
        res = grid.filter_grid(
            [("group.bg.throttled_steps", ">=", 1), ("group.bg.swapped_kb", ">=", 1)]
        )
        assert res is not both_ref
        assert _point_ids(res) == both_ids
        assert len(res) == 1
        assert res.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
        # 4) oom_kills_total == 0（全 6 点保留、轴值不变）
        res = grid.filter_grid(("oom_kills_total", "==", 0))
        assert res is not all_ref
        assert _point_ids(res) == all_ids
        assert res.axis_values == axis_values_snapshot
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 600
    # 原网格不变
    assert len(grid) == 6
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filters=4), kept points per round=3+3+1+6=13, "
        f"points=6 axis_values={axis_values_snapshot}"
    )
    check_budget("whatif_filter_grid_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：cost_benefit.CostBenefitReport / memcg_cost_benefit.MemcgCostBenefitReport
# ---------------------------------------------------------------------------


def bench_whatif_filter_grid_reports() -> None:
    """走查 G 4 行报告 + 走查 Q 12 行报告各 120 轮 × 4 次 filter_grid。"""
    cb = _report_g()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]

    cb_peak_ref = cb.filter_grid(("peak_some", "<=", 26.0))
    cb_bp_ref = cb.filter_grid(
        [("backpressure_steps", "==", 1), ("peak_some", ">=", 30.0)]
    )
    cb_cms_ref = cb.filter_grid(("backpressure_compress_ms", ">=", 4.0))
    cb_all_ref = cb.filter_grid(("compress_ms", ">=", 6.0))

    cb_ab = (id(cb.rows[0]), id(cb.rows[1]))
    cb_cd = (id(cb.rows[2]), id(cb.rows[3]))
    cb_all = _row_ids(cb)
    cb_ab_pts = (id(cb.grid.points[0]), id(cb.grid.points[1]))
    cb_cd_pts = (id(cb.grid.points[2]), id(cb.grid.points[3]))
    assert _row_ids(cb_peak_ref) == cb_ab
    assert tuple(id(p) for p in cb_peak_ref.grid.points) == cb_ab_pts
    assert cb_peak_ref.some_thresholds == (6.0,)
    assert cb_peak_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert _row_ids(cb_bp_ref) == cb_cd
    assert tuple(id(p) for p in cb_bp_ref.grid.points) == cb_cd_pts
    assert cb_bp_ref.some_thresholds == (20.0,)
    assert _row_ids(cb_cms_ref) == cb_ab
    assert cb_cms_ref.some_thresholds == (6.0,)
    assert _row_ids(cb_all_ref) == cb_all
    assert cb_all_ref.some_thresholds == (6.0, 20.0)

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

    mq_cms_ref = mq.filter_grid(("compress_ms", ">=", 3.0))
    mq_free_ref = mq.filter_grid(("free_floor_kb", ">=", 3_200))
    mq_and_ref = mq.filter_grid(
        [("group_peak_usage_kb", "<=", 1_500), ("swapped_kb", ">=", 600)]
    )
    mq_total_ref = mq.filter_grid(("total_reclaimed_kb", ">=", 800))

    mq_7_11 = (id(mq.rows[7]), id(mq.rows[11]))
    mq_6_7_10_11 = (
        id(mq.rows[6]),
        id(mq.rows[7]),
        id(mq.rows[10]),
        id(mq.rows[11]),
    )
    mq_6_7 = (id(mq.rows[6]), id(mq.rows[7]))
    mq_7_11_pts = (id(mq.grid.points[7]), id(mq.grid.points[11]))
    mq_6_7_10_11_pts = (
        id(mq.grid.points[6]),
        id(mq.grid.points[7]),
        id(mq.grid.points[10]),
        id(mq.grid.points[11]),
    )
    assert _row_ids(mq_cms_ref) == mq_7_11
    assert tuple(id(p) for p in mq_cms_ref.grid.points) == mq_7_11_pts
    assert mq_cms_ref.high_kb == (1_000, 1_600)
    assert mq_cms_ref.zram_limit_kb == (1_000,)
    assert mq_cms_ref.compress_ms_per_mb == (5.12,)
    assert _row_ids(mq_free_ref) == mq_6_7_10_11
    assert tuple(id(p) for p in mq_free_ref.grid.points) == mq_6_7_10_11_pts
    assert mq_free_ref.high_kb == (1_000, 1_600)
    assert mq_free_ref.zram_limit_kb == (1_000,)
    assert mq_free_ref.compress_ms_per_mb == (0.0, 5.12)
    assert _row_ids(mq_and_ref) == mq_6_7
    assert tuple(id(p) for p in mq_and_ref.grid.points) == (
        id(mq.grid.points[6]),
        id(mq.grid.points[7]),
    )
    assert mq_and_ref.high_kb == (1_000,)
    assert _row_ids(mq_total_ref) == mq_6_7_10_11
    assert mq_total_ref.zram_limit_kb == (1_000,)

    mq_axis_snapshot = dict(mq.grid.axis_values)
    mq_row_ids = _row_ids(mq)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # --- 走查 G 4 行代价-收益报告 ---
        # 1) peak_some <= 26.0（A / B，some_thresholds 收窄到 (6.0,)）
        res = cb.filter_grid(("peak_some", "<=", 26.0))
        assert res is not cb_peak_ref
        assert _row_ids(res) == cb_ab
        assert tuple(id(p) for p in res.grid.points) == cb_ab_pts
        assert res.some_thresholds == (6.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # 2) 双条件 AND：backpressure_steps == 1 且 peak_some >= 30.0（C / D，some 收窄到 (20.0,)）
        res = cb.filter_grid(
            [("backpressure_steps", "==", 1), ("peak_some", ">=", 30.0)]
        )
        assert res is not cb_bp_ref
        assert _row_ids(res) == cb_cd
        assert tuple(id(p) for p in res.grid.points) == cb_cd_pts
        assert res.some_thresholds == (20.0,)
        # 3) backpressure_compress_ms >= 4.0（A / B，some 收窄到 (6.0,)）
        res = cb.filter_grid(("backpressure_compress_ms", ">=", 4.0))
        assert res is not cb_cms_ref
        assert _row_ids(res) == cb_ab
        assert res.some_thresholds == (6.0,)
        # 4) compress_ms >= 6.0（全 4 行保留，轴属性不变）
        res = cb.filter_grid(("compress_ms", ">=", 6.0))
        assert res is not cb_all_ref
        assert _row_ids(res) == cb_all
        assert res.some_thresholds == (6.0, 20.0)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # --- 走查 Q 12 行 cgroup 代价-收益报告 ---
        # 5) compress_ms >= 3.0（行 7 / 11：high (1000, 1600) / zram (1000,) / cm (5.12,)）
        res = mq.filter_grid(("compress_ms", ">=", 3.0))
        assert res is not mq_cms_ref
        assert _row_ids(res) == mq_7_11
        assert tuple(id(p) for p in res.grid.points) == mq_7_11_pts
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (5.12,)
        # 6) free_floor_kb >= 3200（行 6 / 7 / 10 / 11）
        res = mq.filter_grid(("free_floor_kb", ">=", 3_200))
        assert res is not mq_free_ref
        assert _row_ids(res) == mq_6_7_10_11
        assert tuple(id(p) for p in res.grid.points) == mq_6_7_10_11_pts
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 7) 双条件 AND：group_peak_usage_kb <= 1500 且 swapped_kb >= 600（行 6 / 7）
        res = mq.filter_grid(
            [("group_peak_usage_kb", "<=", 1_500), ("swapped_kb", ">=", 600)]
        )
        assert res is not mq_and_ref
        assert _row_ids(res) == mq_6_7
        assert res.high_kb == (1_000,)
        assert res.zram_limit_kb == (1_000,)
        # 8) total_reclaimed_kb >= 800（行 6 / 7 / 10 / 11）
        res = mq.filter_grid(("total_reclaimed_kb", ">=", 800))
        assert res is not mq_total_ref
        assert _row_ids(res) == mq_6_7_10_11
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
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
        f"kept rows per round=2+2+2+4+2+4+2+4=22, rows=4+12 grid_points=4+12"
    )
    check_budget("whatif_filter_grid_reports", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_whatif_filter_grid_lmkd()
    bench_whatif_filter_grid_memcg()
    bench_whatif_filter_grid_reports()
    if failures:
        print("BENCH WHATIF_FILTER_GRID FAILED: " + "; ".join(failures))
        return 1
    print("BENCH WHATIF_FILTER_GRID ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
