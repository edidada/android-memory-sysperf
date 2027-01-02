#!/usr/bin/env python3
"""过滤表达式的跨点聚合子表达式（`MetricAggregate`）微基准（7.49）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.34 节（7.49，走查 GZ ~ HD）——`memcg_global_filter` 新增 `FILTER_AGG_FUNCS` 与 frozen 节点
`MetricAggregate(name, metric)`（`min / max / sum / avg / count`，可嵌进 `MetricBinary` / `MetricCall` /
`MetricCompare`）、`_aggregate_value` / `compute_aggregates`（在候选点集上把表达式里每个不同的聚合节点只求值一次）
与 `_describe_arith` 的聚合分支，`aggregates` 经 `filter_by_metrics` → `_eval_node` → `_compare_matches` →
`_arith_value` / `_call_value` 逐层透传，六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得跨点聚合
（都经 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`）。每项只在计时循环外构建一次网格 / 报告 /
合成点表与参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter`
并断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- agg_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`reclaimed_file_kb >= avg(reclaimed_file_kb)`（P2 / P3，
  avg = 700）/ `kills > avg(kills)`（P0，avg = 0.25）/ `backpressure_steps <= avg(backpressure_steps)`（P0 / P1，
  avg = 1.0）/ `all(kills >= avg(kills), backpressure_steps <= avg(backpressure_steps))`（P0），每轮留 2+1+2+1 = 6 点；
- agg_memcg：走查 O 6 点（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb [0, 1000]`，`throttled_steps
  [0, 0, 3, 1, 2, 0]`、`swapped_kb [0, 0, 0, 900, 0, 600]`）与走查 P 6 点（`group.app.max_kb [0, 1300, 1600] ×
  memcg.compress_ratio [2.0, 4.0]`，`free_kb [3250, 3375, 3450, 3475, 3250, 3375]`）；250 轮 × 4 次
  `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `group.bg.throttled_steps > avg(group.bg.throttled_steps)`
  （O2 / O4，avg = 1.0）/ O `group.bg.swapped_kb >= avg(group.bg.swapped_kb)`（O3 / O5，avg = 250）/ P
  `free_kb > avg(free_kb)`（P1 / P2 / P3 / P5，avg = 3362.5）/ P `free_kb >= max(free_kb) - 25`（P2 / P3，
  max = 3475），每轮留 2+2+4+2 = 10 点；
- agg_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]`，avg = 28.0）与走查 Q 12 行
  `MemcgCostBenefitReport`（`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`，
  avg = 383.333…；`compress_ms` 行 7 = 4.5 / 行 11 = 3.0 其余 0.0，avg = 0.625）；150 轮 × 4 次（CB 2 次：
  `peak_some > avg(peak_some)`（C / D）/ `abs(peak_some - avg(peak_some)) >= 5`（A / D）；Memcg CB 2 次：
  `total_reclaimed_kb > avg(total_reclaimed_kb)`（行 6 / 7 / 10 / 11）/ `compress_ms > avg(compress_ms)`（行 7 / 11）），
  每轮留 2+2+4+2 = 10 行；
- agg_pure：合成 3 点表（`kills [4, 0, 2.5]`、`steps [2, 5, 2]`、`free [10, 3, 5]`、`zero [0, 0, 0]`、
  `flag [True, False, False]`、`text ['x', 'y', 'z']`、`nil` 全 `None`、`nan` 全 `NaN`）；2000 轮 × 6 次
  `filter_by_metrics`（`kills > avg(kills)` → a / c（avg = 6.5 / 3 ≈ 2.1667）、`kills - avg(kills) >= 1` → a、
  `free >= avg(free)` → a（avg = 6.0）、`all(kills >= avg(kills), free >= avg(free))` → a、
  `abs(kills - avg(kills)) >= 1` → a / b、`count(text) == 3` → 全留）并对每轮结果断言，每轮留 2+1+1+1+2+3 = 10 点，
  另每轮 1 次 `compute_aggregates`（`MetricCompare("kills", ">=", MetricAggregate("avg", "kills"))` →
  `{avg(kills): 6.5 / 3}`，12 000 → 14 000 次调用）与 1 次 `describe_filter`（`kills >= avg(kills)`）。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_agg.py
"""
from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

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
from sysperf.memcg_global_filter import (  # noqa: E402
    FILTER_AGG_FUNCS,
    MetricAggregate,
    MetricAll,
    MetricBinary,
    MetricCall,
    MetricCompare,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    normalize_filter,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 filter_grid（走查 O + 走查 P 各 6 点）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 filter_grid（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 6 次 filter_by_metrics + compute_aggregates + describe（合成 3 点表）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 2000

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
CR = "memcg.compress_ratio"

LMKD_TITLE = "walkthrough D 2×2 grid: some_threshold [40.0, 6.0] × thrashing_limit [50.0, 300.0] (4 points)"
MEMCG_TITLE = "walkthrough O 6-point grid + walkthrough P 6-point grid (bg.high_kb × zram_limit_kb / app.max_kb × compress_ratio)"
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport + walkthrough Q 12-row MemcgCostBenefitReport"
)
PURE_TITLE = "synthetic 3-point table: kills [4, 0, 2.5] × steps [2, 5, 2] × free [10, 3, 5]"

AVG_KILLS = 6.5 / 3

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q 与合成 3 点表（与 tests/test_filter_agg.py 同口径）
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
        {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)},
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


def _m_steps():
    return [
        (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
        (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
        (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
        (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
        (4_000, []),
    ]


def _m_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _grid_o():
    """走查 O 6 点网格。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        _m_steps(),
        {BG_HIGH: [0, 1_000, 1_600], ZRAM: [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _n_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300)]


def _n_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


def _n_steps():
    return [
        (0, [MemcgCharge(303, file_kb=300)]),
        (1_000, [MemcgCharge(301, anon_kb=500)]),
        (2_000, [MemcgCharge(301, anon_kb=500)]),
        (3_000, [MemcgCharge(301, anon_kb=100)]),
        (4_000, []),
    ]


def _n_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def _grid_p():
    """走查 P 6 点网格。"""
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        _n_steps(),
        {APP_MAX: [0, 1_300, 1_600], CR: [2.0, 4.0]},
        config=_n_config(),
        free_kb=4_000,
    )


def _cb_scan_cfg() -> SimConfig:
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


def _cb_proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


def _report_g():
    """走查 G 2×2 报告 4 行。"""
    return run_cost_benefit_scan(
        _cb_scan_cfg(),
        lambda: [_cb_proc()],
        [(0, 350), (1_000, 350)],
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _report_q():
    """走查 Q 12 行报告。"""
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        _m_steps(),
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _point_ids(res) -> tuple:
    return tuple(id(p) for p in res.points)


def _row_ids(rep) -> tuple:
    return tuple(id(r) for r in rep.rows)


def _synth_points():
    rows = [
        (
            "a",
            {
                "kills": 4,
                "steps": 2,
                "free": 10,
                "zero": 0,
                "flag": True,
                "text": "x",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "b",
            {
                "kills": 0,
                "steps": 5,
                "free": 3,
                "zero": 0,
                "flag": False,
                "text": "y",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "c",
            {
                "kills": 2.5,
                "steps": 2,
                "free": 5,
                "zero": 0,
                "flag": False,
                "text": "z",
                "nil": None,
                "nan": float("nan"),
            },
        ),
    ]
    return [SimpleNamespace(name=n, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.filter_grid（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_filter_agg_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次跨点聚合 filter_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 参照结果（计时外构建）
    # 1) reclaimed_file_kb >= avg(reclaimed_file_kb)（avg = 2800 / 4 = 700）→ P2 / P3
    above_ref = grid.filter_grid(
        MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("avg", "reclaimed_file_kb"))
    )
    assert above_ref is not grid
    assert _point_ids(above_ref) == (id(p2), id(p3))
    assert above_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above_ref.values("reclaimed_file_kb") == [800, 800]

    # 2) kills > avg(kills)（avg = 1 / 4 = 0.25）→ 仅 P0
    killed_ref = grid.filter_grid(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))
    assert _point_ids(killed_ref) == (id(p0),)
    assert killed_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert killed_ref.values("kills") == [1]

    # 3) backpressure_steps <= avg(backpressure_steps)（avg = 4 / 4 = 1.0）→ P0 / P1
    low_bp_ref = grid.filter_grid(
        MetricCompare("backpressure_steps", "<=", MetricAggregate("avg", "backpressure_steps"))
    )
    assert _point_ids(low_bp_ref) == (id(p0), id(p1))
    assert low_bp_ref.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low_bp_ref.values("backpressure_steps") == [0, 0]

    # 4) all(kills >= avg(kills), backpressure_steps <= avg(backpressure_steps)) → 仅 P0
    combo_where = {
        "all": [
            MetricCompare("kills", ">=", MetricAggregate("avg", "kills")),
            MetricCompare("backpressure_steps", "<=", MetricAggregate("avg", "backpressure_steps")),
        ]
    }
    combo_ref = grid.filter_grid(combo_where)
    assert _point_ids(combo_ref) == (id(p0),)
    assert combo_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert combo_ref.values("kills") == [1]
    assert combo_ref.values("backpressure_steps") == [0]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) reclaimed_file_kb >= avg(reclaimed_file_kb) → P2 / P3
        res = grid.filter_grid(
            MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("avg", "reclaimed_file_kb"))
        )
        assert res is not above_ref and res is not grid
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [800, 800]
        # 2) kills > avg(kills) → P0
        res = grid.filter_grid(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))
        assert res is not killed_ref
        assert _point_ids(res) == (id(p0),)
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert res.values("kills") == [1]
        # 3) backpressure_steps <= avg(backpressure_steps) → P0 / P1
        res = grid.filter_grid(
            MetricCompare("backpressure_steps", "<=", MetricAggregate("avg", "backpressure_steps"))
        )
        assert res is not low_bp_ref
        assert _point_ids(res) == (id(p0), id(p1))
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
        assert res.values("backpressure_steps") == [0, 0]
        # 4) all(kills >= avg(kills), bp <= avg(bp)) → P0
        res = grid.filter_grid(combo_where)
        assert res is not combo_ref
        assert _point_ids(res) == (id(p0),)
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert res.values("kills") == [1]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    # 原网格不变
    assert len(grid) == 4
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (avg(reclaimed)=1, avg(kills)=1, avg(bp)<=1, all+2 avgs=1), kept points per round=2+1+2+1=6, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("agg_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O + 走查 P）
# ---------------------------------------------------------------------------


def bench_filter_agg_memcg() -> None:
    """走查 O 6 点与走查 P 6 点网格 250 轮 × 4 次跨点聚合 filter_grid。"""
    grid_o = _grid_o()
    grid_p = _grid_p()
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    o0, o1, o2, o3, o4, o5 = grid_o.points
    p0, p1, p2, p3, p4, p5 = grid_p.points

    # 参照结果（计时外构建）
    # 1) O：throttled > avg(throttled)（avg = 6 / 6 = 1.0）→ O2 / O4
    over_ref = grid_o.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("avg", "group.bg.throttled_steps"))
    )
    assert over_ref is not grid_o
    assert _point_ids(over_ref) == (id(o2), id(o4))
    assert over_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert over_ref.values("group.bg.throttled_steps") == [3, 2]

    # 2) O：swapped >= avg(swapped)（avg = 1500 / 6 = 250）→ O3 / O5
    swapped_ref = grid_o.filter_grid(
        MetricCompare("group.bg.swapped_kb", ">=", MetricAggregate("avg", "group.bg.swapped_kb"))
    )
    assert _point_ids(swapped_ref) == (id(o3), id(o5))
    assert swapped_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped_ref.values("group.bg.swapped_kb") == [900, 600]

    # 3) P：free_kb > avg(free_kb)（avg = 20175 / 6 = 3362.5）→ P1 / P2 / P3 / P5
    free_ref = grid_p.filter_grid(MetricCompare("free_kb", ">", MetricAggregate("avg", "free_kb")))
    assert _point_ids(free_ref) == (id(p1), id(p2), id(p3), id(p5))
    assert free_ref.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert free_ref.values("free_kb") == [3_375, 3_450, 3_475, 3_375]

    # 4) P：free_kb >= max(free_kb) - 25（3475 - 25 = 3450）→ P2 / P3
    near_max_ref = grid_p.filter_grid(
        MetricCompare("free_kb", ">=", MetricBinary("-", MetricAggregate("max", "free_kb"), 25))
    )
    assert _point_ids(near_max_ref) == (id(p2), id(p3))
    assert near_max_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert near_max_ref.values("free_kb") == [3_450, 3_475]

    original_o_ids = _point_ids(grid_o)
    original_p_ids = _point_ids(grid_p)
    o_axes_snapshot = dict(grid_o.axis_values)
    p_axes_snapshot = dict(grid_p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) O：throttled > avg(throttled) → O2 / O4
        res = grid_o.filter_grid(
            MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("avg", "group.bg.throttled_steps"))
        )
        assert res is not over_ref and res is not grid_o
        assert _point_ids(res) == (id(o2), id(o4))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
        assert res.values("group.bg.throttled_steps") == [3, 2]
        # 2) O：swapped >= avg(swapped) → O3 / O5
        res = grid_o.filter_grid(
            MetricCompare("group.bg.swapped_kb", ">=", MetricAggregate("avg", "group.bg.swapped_kb"))
        )
        assert res is not swapped_ref
        assert _point_ids(res) == (id(o3), id(o5))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        assert res.values("group.bg.swapped_kb") == [900, 600]
        # 3) P：free_kb > avg(free_kb) → P1 / P2 / P3 / P5
        res = grid_p.filter_grid(MetricCompare("free_kb", ">", MetricAggregate("avg", "free_kb")))
        assert res is not free_ref
        assert _point_ids(res) == (id(p1), id(p2), id(p3), id(p5))
        assert res.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
        assert res.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
        # 4) P：free_kb >= max(free_kb) - 25 → P2 / P3
        res = grid_p.filter_grid(
            MetricCompare("free_kb", ">=", MetricBinary("-", MetricAggregate("max", "free_kb"), 25))
        )
        assert res is not near_max_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
        assert res.values("free_kb") == [3_450, 3_475]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    # 原网格不变
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert _point_ids(grid_o) == original_o_ids
    assert _point_ids(grid_p) == original_p_ids
    assert dict(grid_o.axis_values) == o_axes_snapshot
    assert dict(grid_p.axis_values) == p_axes_snapshot
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O avg(throttled)=1, O avg(swapped)=1, P avg(free)=1, P max(free)-25=1), "
        f"kept points per round=2+2+4+2=10, points=6+6 "
        f"axis_values=O{o_axes_snapshot} P{p_axes_snapshot}"
    )
    check_budget("agg_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：CostBenefitReport（走查 G）+ MemcgCostBenefitReport（走查 Q）
# ---------------------------------------------------------------------------


def bench_filter_agg_reports() -> None:
    """走查 G 4 行与走查 Q 12 行报告 150 轮 × 4 次跨点聚合 filter_grid。"""
    cb = _report_g()
    mq = _report_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    r0, r1, r2, r3 = cb.rows
    R = mq.rows

    # 参照结果（计时外构建）
    # 1) CB：peak_some > avg(peak_some)（avg = 112 / 4 = 28.0）→ C / D
    peak_ref = cb.filter_grid(MetricCompare("peak_some", ">", MetricAggregate("avg", "peak_some")))
    assert peak_ref is not cb
    assert _row_ids(peak_ref) == (id(r2), id(r3))
    assert peak_ref.some_thresholds == (20.0,)
    assert peak_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in peak_ref.rows] == [30.0, 33.0]

    # 2) CB：abs(peak_some - avg(peak_some)) >= 5 → A（|23 - 28| = 5）/ D（|33 - 28| = 5）
    spread_ref = cb.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "peak_some", MetricAggregate("avg", "peak_some"))), ">=", 5
        )
    )
    assert _row_ids(spread_ref) == (id(r0), id(r3))
    assert spread_ref.some_thresholds == (6.0, 20.0)
    assert spread_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in spread_ref.rows] == [23.0, 33.0]

    # 3) Memcg CB：total_reclaimed_kb > avg(total_reclaimed_kb)（avg = 4600 / 12 = 383.333…）→ R6 / R7 / R10 / R11
    total_ref = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">", MetricAggregate("avg", "total_reclaimed_kb"))
    )
    assert total_ref is not mq
    assert _row_ids(total_ref) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert total_ref.high_kb == (1_000, 1_600)
    assert total_ref.zram_limit_kb == (1_000,)
    assert total_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in total_ref.rows] == [1_100, 1_100, 800, 800]

    # 4) Memcg CB：compress_ms > avg(compress_ms)（avg = 7.5 / 12 = 0.625）→ R7（4.5）/ R11（3.0）
    compress_ref = mq.filter_grid(
        MetricCompare("compress_ms", ">", MetricAggregate("avg", "compress_ms"))
    )
    assert _row_ids(compress_ref) == (id(R[7]), id(R[11]))
    assert compress_ref.high_kb == (1_000, 1_600)
    assert compress_ref.zram_limit_kb == (1_000,)
    assert compress_ref.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in compress_ref.rows] == [4.5, 3.0]

    cb_row_ids = _row_ids(cb)
    mq_row_ids = _row_ids(mq)
    cb_axes_snapshot = (cb.some_thresholds, cb.swap_cost_some_per_mb)
    mq_axes_snapshot = (mq.high_kb, mq.zram_limit_kb, mq.compress_ms_per_mb)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) CB：peak_some > avg(peak_some) → C / D
        res = cb.filter_grid(MetricCompare("peak_some", ">", MetricAggregate("avg", "peak_some")))
        assert res is not peak_ref and res is not cb
        assert _row_ids(res) == (id(r2), id(r3))
        assert res.some_thresholds == (20.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.peak_some for r in res.rows] == [30.0, 33.0]
        # 2) CB：abs(peak_some - avg(peak_some)) >= 5 → A / D
        res = cb.filter_grid(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", "peak_some", MetricAggregate("avg", "peak_some"))), ">=", 5
            )
        )
        assert res is not spread_ref
        assert _row_ids(res) == (id(r0), id(r3))
        assert res.some_thresholds == (6.0, 20.0)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.peak_some for r in res.rows] == [23.0, 33.0]
        # 3) Memcg CB：total_reclaimed_kb > avg(total_reclaimed_kb) → R6 / R7 / R10 / R11
        res = mq.filter_grid(
            MetricCompare("total_reclaimed_kb", ">", MetricAggregate("avg", "total_reclaimed_kb"))
        )
        assert res is not total_ref and res is not mq
        assert _row_ids(res) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        assert [r.total_reclaimed_kb for r in res.rows] == [1_100, 1_100, 800, 800]
        # 4) Memcg CB：compress_ms > avg(compress_ms) → R7 / R11
        res = mq.filter_grid(MetricCompare("compress_ms", ">", MetricAggregate("avg", "compress_ms")))
        assert res is not compress_ref
        assert _row_ids(res) == (id(R[7]), id(R[11]))
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in res.rows] == [4.5, 3.0]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    # 原报告不变
    assert len(cb) == 4 and len(mq) == 12
    assert _row_ids(cb) == cb_row_ids
    assert _row_ids(mq) == mq_row_ids
    assert (cb.some_thresholds, cb.swap_cost_some_per_mb) == cb_axes_snapshot
    assert (mq.high_kb, mq.zram_limit_kb, mq.compress_ms_per_mb) == mq_axes_snapshot
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CB avg(peak_some)=1, CB abs(peak_some - avg)=1, "
        f"Memcg CB avg(total_reclaimed_kb)=1, Memcg CB avg(compress_ms)=1), "
        f"kept rows per round=2+2+4+2=10, rows=4+12 "
        f"CB{cb_axes_snapshot} MQ{mq_axes_snapshot}"
    )
    check_budget("agg_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics / compute_aggregates / describe_filter（合成 3 点表）
# ---------------------------------------------------------------------------


def bench_filter_agg_pure() -> None:
    """合成 3 点表 2000 轮 × 6 次跨点聚合 filter_by_metrics + 1 次 compute_aggregates + 1 次 describe_filter。"""
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    points = _synth_points()
    a, b, c = points
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]

    agg_kills = MetricAggregate("avg", "kills")

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    # 参照结果（计时外构建）
    # 1) kills > avg(kills)（avg = 6.5 / 3 ≈ 2.1667）→ a / c
    gt_ref = keep(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))
    assert gt_ref == (a, c)
    # 2) kills - avg(kills) >= 1 → a（4 − 2.1667 = 1.8333；b 为 −2.1667；c 为 0.3333）
    diff_ref = keep(MetricCompare(MetricBinary("-", "kills", MetricAggregate("avg", "kills")), ">=", 1))
    assert diff_ref == (a,)
    # 3) free >= avg(free)（avg = 18 / 3 = 6.0）→ a（10）；b 3、c 5 不满足
    free_ref = keep(MetricCompare("free", ">=", MetricAggregate("avg", "free")))
    assert free_ref == (a,)
    # 4) all(kills >= avg(kills), free >= avg(free)) → a（c 的 kills 2.5 过、free 5 不过）
    combo_where = {
        "all": [
            MetricCompare("kills", ">=", MetricAggregate("avg", "kills")),
            MetricCompare("free", ">=", MetricAggregate("avg", "free")),
        ]
    }
    combo_ref = keep(combo_where)
    assert combo_ref == (a,)
    assert (
        keep(
            MetricAll(
                (
                    MetricCompare("kills", ">=", MetricAggregate("avg", "kills")),
                    MetricCompare("free", ">=", MetricAggregate("avg", "free")),
                )
            )
        )
        == combo_ref
    )
    # 5) abs(kills - avg(kills)) >= 1 → a（1.8333）/ b（2.1667）；c（0.3333）不满足
    abs_ref = keep(
        MetricCompare(MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("avg", "kills"))), ">=", 1)
    )
    assert abs_ref == (a, b)
    # 6) count(text) == 3 → 全留（字符串不参与数值聚合，count 照数非 None 点）
    count_ref = keep(MetricCompare(MetricAggregate("count", "text"), "==", 3))
    assert count_ref == (a, b, c)

    # compute_aggregates 参照：avg(kills) = 6.5 / 3
    assert compute_aggregates(MetricCompare("kills", ">=", agg_kills), points, metric_getter=_synth_getter) == {
        agg_kills: AVG_KILLS
    }

    # describe_filter 参照
    assert (
        describe_filter(MetricCompare("kills", ">=", MetricAggregate("avg", "kills")))
        == "kills >= avg(kills)"
    )
    assert describe_filter(MetricCompare("kills", ">", agg_kills)) == "kills > avg(kills)"
    assert describe_filter(MetricCompare(MetricAggregate("count", "kills"), "==", 4)) == "count(kills) == 4"

    original_kills = [p.summary["kills"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    for _ in range(PURE_ROUNDS):
        # 1) kills > avg(kills) → a / c
        kept = keep(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))
        assert kept == (a, c)
        # 2) kills - avg(kills) >= 1 → a
        kept = keep(MetricCompare(MetricBinary("-", "kills", MetricAggregate("avg", "kills")), ">=", 1))
        assert kept == (a,)
        # 3) free >= avg(free) → a
        kept = keep(MetricCompare("free", ">=", MetricAggregate("avg", "free")))
        assert kept == (a,)
        # 4) all(kills >= avg(kills), free >= avg(free)) → a
        kept = keep(combo_where)
        assert kept == (a,)
        # 5) abs(kills - avg(kills)) >= 1 → a / b
        kept = keep(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("avg", "kills"))), ">=", 1
            )
        )
        assert kept == (a, b)
        # 6) count(text) == 3 → 全留
        kept = keep(MetricCompare(MetricAggregate("count", "text"), "==", 3))
        assert kept == (a, b, c)
        calls_total += 6
        # 7) compute_aggregates：expr 里一个 avg(kills) → {avg(kills): 6.5 / 3}
        agg_map = compute_aggregates(
            MetricCompare("kills", ">=", agg_kills), points, metric_getter=_synth_getter
        )
        assert agg_map == {agg_kills: AVG_KILLS}
        # 8) describe_filter：kills >= avg(kills)
        assert describe_filter(MetricCompare("kills", ">=", MetricAggregate("avg", "kills"))) == (
            "kills >= avg(kills)"
        )
        calls_total += 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * PURE_ROUNDS == 16000
    # 原表与归一不变
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == original_kills == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5]
    dup_node = MetricCompare("kills", ">=", MetricAggregate("avg", "kills"))
    assert normalize_filter(dup_node) is dup_node
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=8 (filter_by_metrics=6: avg(kills)=1, kills-avg(kills)=1, avg(free)=1, "
        f"all+2 avgs=1, abs(kills-avg(kills))=1, count(text)=1; compute_aggregates=1; describe_filter=1), "
        f"kept points per round=2+1+1+1+2+3=10, filter_by_metrics calls=12000, total calls=16000"
    )
    check_budget("agg_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_filter_agg_lmkd()
    bench_filter_agg_memcg()
    bench_filter_agg_reports()
    bench_filter_agg_pure()
    if failures:
        print("BENCH FILTER_AGG FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_AGG ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
