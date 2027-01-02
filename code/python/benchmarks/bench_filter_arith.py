#!/usr/bin/env python3
"""过滤表达式的算术子表达式与跨指标比较（`MetricBinary` / `MetricCompare`）微基准（7.47）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.32 节（7.47，走查 GP ~ GT）——`memcg_global_filter` 新增 `FILTER_ARITH_OPS` 与两个 frozen 节点
`MetricBinary(op, left, right)` / `MetricCompare(left, op, right)`、`_arith_value` / `_compare_matches` /
`_describe_arith`、`_check_arith_operand`，六个 what-if / 代价-收益结果类的 `filter_grid` 经 `normalize_filter` /
`check_filter_expr` + `filter_by_metrics` 自动支持算术子表达式与跨指标比较。每项只在计时循环外构建一次网格 /
报告 / 合成点表，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `describe_filter` / `normalize_filter` 并
断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- filter_arith_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`(kills + backpressure_steps) >= 2`（P2 / P3）/
  `backpressure_steps >= kills * 2`（P1 / P2 / P3）/ `any(kills == 1, backpressure_steps == 0)`（P0 / P1）/
  `all((kills + bp) >= 2, not(kills >= 1))`（P2 / P3）；
- filter_arith_memcg：走查 O 6 点（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb [0, 1000]`，`throttled_steps
  [0, 0, 3, 1, 2, 0]`、`swapped_kb [0, 0, 0, 900, 0, 600]`）与走查 P 6 点（`group.app.max_kb [0, 1300, 1600] ×
  memcg.compress_ratio [2.0, 4.0]`，`oom_kills_total [0, 0, 1, 1, 0, 0]`、`free_kb [3250, 3375, 3450, 3475, 3250,
  3375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `(throttled + swapped / 300) >= 3`
  （O2 / O3）/ O `all(throttled >= 1, not(swapped >= 900))`（O2 / O4）/ P `oom_kills_total >= free_kb / 4000`
  （P2 / P3）/ P `[oom_kills_total >= 1, free_kb + 0 < 3470]`（P2）；
- filter_arith_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]` / `backpressure_steps
  [2, 2, 1, 1]` / `compress_ms` 全 6.0）与走查 Q 12 行 `MemcgCostBenefitReport`（`free_floor_kb` 行 6/7 = 3350、
  `compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`）；
  150 轮 × 4 次（CB 2 次：`(peak_some + backpressure_steps) >= 30`（C / D）/ `peak_some / compress_ms >= 5.1`（D）；
  Memcg CB 2 次：`total_reclaimed_kb / free_floor_kb >= 0.3`（行 6 / 7）/ `compress_ms * 2 > compress_ms`（行 7 / 11））；
- filter_arith_pure：合成 3 点表（`kills [4, 0, 2.5]`、`steps [2, 5, 2]`、`free [10, 3, 5]`、`zero [0, 0, 0]`、
  `flag [True, False, False]`、`text ['x', 'y', 'z']`、`nil` 全 `None`、`nan` 全 `NaN`）；2000 轮 × 6 次
  `filter_by_metrics`（`+ - * /` 与跨指标比较）并对每轮结果断言，另每轮 1 次 `describe_filter`
  （`kills >= 1 且 (kills + steps) >= 5`）与 1 次 `normalize_filter`（`MetricCompare` 原样返回）。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_arith.py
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
    MetricBinary,
    MetricCompare,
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
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 6 次 filter_by_metrics + describe + normalize（合成 3 点表）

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

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q 与合成 3 点表（与 tests/test_filter_arith.py 同口径）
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


def bench_filter_arith_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次算术子表达式 / 跨指标比较 filter_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 参照结果（计时外构建）
    added_ref = grid.filter_grid(
        MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">=", 2)
    )
    assert added_ref is not grid
    assert _point_ids(added_ref) == (id(p2), id(p3))
    assert added_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert added_ref.values("backpressure_steps") == [2, 2]

    scaled_ref = grid.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricBinary("*", "kills", 2))
    )
    assert _point_ids(scaled_ref) == (id(p1), id(p2), id(p3))
    assert scaled_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert scaled_ref.values("kills") == [0, 0, 0]

    either_where = {
        "any": [MetricCompare("kills", "==", 1), MetricCompare("backpressure_steps", "==", 0)]
    }
    either_ref = grid.filter_grid(either_where)
    assert _point_ids(either_ref) == (id(p0), id(p1))
    assert either_ref.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert either_ref.values("kills") == [1, 0]

    nested_where = {
        "all": [
            MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">=", 2),
            {"not": MetricCompare("kills", ">=", 1)},
        ]
    }
    nested_ref = grid.filter_grid(nested_where)
    assert _point_ids(nested_ref) == (id(p2), id(p3))
    assert nested_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert nested_ref.values("backpressure_steps") == [2, 2]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) (kills + backpressure_steps) >= 2 → P2 / P3
        res = grid.filter_grid(
            MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">=", 2)
        )
        assert res is not added_ref and res is not grid
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("backpressure_steps") == [2, 2]
        # 2) backpressure_steps >= kills * 2 → P1 / P2 / P3
        res = grid.filter_grid(
            MetricCompare("backpressure_steps", ">=", MetricBinary("*", "kills", 2))
        )
        assert res is not scaled_ref
        assert _point_ids(res) == (id(p1), id(p2), id(p3))
        assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        assert res.values("kills") == [0, 0, 0]
        # 3) any(kills == 1, backpressure_steps == 0) → P0 / P1
        res = grid.filter_grid(either_where)
        assert res is not either_ref
        assert _point_ids(res) == (id(p0), id(p1))
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
        assert res.values("kills") == [1, 0]
        # 4) all((kills + bp) >= 2, not(kills >= 1)) → P2 / P3
        res = grid.filter_grid(nested_where)
        assert res is not nested_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("backpressure_steps") == [2, 2]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    # 原网格不变
    assert len(grid) == 4
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (binary+compare=2, any=1, all+not=1), kept points per round=2+3+2+2=9, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("filter_arith_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O + 走查 P）
# ---------------------------------------------------------------------------


def bench_filter_arith_memcg() -> None:
    """走查 O 与走查 P 各 6 点：250 轮 × 4 次算术子表达式 / 跨指标比较 filter_grid。"""
    grid_o = _grid_o()
    assert len(grid_o) == 6
    assert grid_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    o0, o1, o2, o3, o4, o5 = grid_o.points

    grid_p = _grid_p()
    assert len(grid_p) == 6
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert grid_p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = grid_p.points

    # 参照结果（计时外构建）
    weighted_ref = grid_o.filter_grid(
        MetricCompare(
            MetricBinary(
                "+", "group.bg.throttled_steps", MetricBinary("/", "group.bg.swapped_kb", 300)
            ),
            ">=",
            3,
        )
    )
    assert _point_ids(weighted_ref) == (id(o2), id(o3))
    assert weighted_ref.axis_values == {BG_HIGH: (1_000,), ZRAM: (0, 1_000)}
    assert weighted_ref.values("group.bg.throttled_steps") == [3, 1]

    both_where_o = {
        "all": [
            MetricCompare("group.bg.throttled_steps", ">=", 1),
            {"not": MetricCompare("group.bg.swapped_kb", ">=", 900)},
        ]
    }
    both_ref = grid_o.filter_grid(both_where_o)
    assert _point_ids(both_ref) == (id(o2), id(o4))
    assert both_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert both_ref.values("group.bg.throttled_steps") == [3, 2]
    assert both_ref.values("group.bg.swapped_kb") == [0, 0]

    per_free_ref = grid_p.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricBinary("/", "free_kb", 4000))
    )
    assert _point_ids(per_free_ref) == (id(p2), id(p3))
    assert per_free_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert per_free_ref.values("oom_kills_total") == [1, 1]

    seq_where_p = [
        MetricCompare("oom_kills_total", ">=", 1),
        MetricCompare(MetricBinary("+", "free_kb", 0), "<", 3_470),
    ]
    seq_ref = grid_p.filter_grid(seq_where_p)
    assert _point_ids(seq_ref) == (id(p2),)
    assert seq_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0,)}
    assert seq_ref.values("free_kb") == [3_450]

    original_ids_o = _point_ids(grid_o)
    original_ids_p = _point_ids(grid_p)
    axis_o_snapshot = dict(grid_o.axis_values)
    axis_p_snapshot = dict(grid_p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) O：(throttled + swapped / 300) >= 3 → O2 / O3
        res = grid_o.filter_grid(
            MetricCompare(
                MetricBinary(
                    "+", "group.bg.throttled_steps", MetricBinary("/", "group.bg.swapped_kb", 300)
                ),
                ">=",
                3,
            )
        )
        assert res is not weighted_ref and res is not grid_o
        assert _point_ids(res) == (id(o2), id(o3))
        assert res.axis_values == {BG_HIGH: (1_000,), ZRAM: (0, 1_000)}
        assert res.values("group.bg.throttled_steps") == [3, 1]
        # 2) O：all(throttled >= 1, not(swapped >= 900)) → O2 / O4
        res = grid_o.filter_grid(both_where_o)
        assert res is not both_ref
        assert _point_ids(res) == (id(o2), id(o4))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
        assert res.values("group.bg.throttled_steps") == [3, 2]
        # 3) P：oom_kills_total >= free_kb / 4000 → P2 / P3
        res = grid_p.filter_grid(
            MetricCompare("oom_kills_total", ">=", MetricBinary("/", "free_kb", 4000))
        )
        assert res is not per_free_ref and res is not grid_p
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
        assert res.values("oom_kills_total") == [1, 1]
        # 4) P：[oom_kills_total >= 1, free_kb + 0 < 3470] → P2
        res = grid_p.filter_grid(seq_where_p)
        assert res is not seq_ref
        assert _point_ids(res) == (id(p2),)
        assert res.axis_values == {APP_MAX: (1_300,), CR: (2.0,)}
        assert res.values("free_kb") == [3_450]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    # 原网格不变
    assert len(grid_o) == 6 and _point_ids(grid_o) == original_ids_o
    assert dict(grid_o.axis_values) == axis_o_snapshot
    assert len(grid_p) == 6 and _point_ids(grid_p) == original_ids_p
    assert dict(grid_p.axis_values) == axis_p_snapshot
    assert grid_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O weighted=1, O all+not=1, P cross=1, P seq=1), kept points per round=2+2+2+1=7, "
        f"points=6+6 axis_values_o={axis_o_snapshot} axis_values_p={axis_p_snapshot}"
    )
    check_budget("filter_arith_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：代价-收益报告 filter_grid（走查 G + 走查 Q）
# ---------------------------------------------------------------------------


def bench_filter_arith_reports() -> None:
    """走查 G 4 行与走查 Q 12 行：150 轮 × 4 次算术子表达式 / 跨指标比较 filter_grid。"""
    cb = _report_g()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    c0, c1, c2, c3 = cb.rows
    cg0, cg1, cg2, cg3 = cb.grid.points

    mq = _report_q()
    assert len(mq) == 12
    assert [r.free_floor_kb for r in mq.rows][6:8] == [3_350, 3_350]
    assert [r.compress_ms for r in mq.rows][7] == 4.5
    assert [r.compress_ms for r in mq.rows][11] == 3.0
    R = mq.rows
    GP = mq.grid.points

    # 参照结果（计时外构建）
    cb_total_ref = cb.filter_grid(
        MetricCompare(MetricBinary("+", "peak_some", "backpressure_steps"), ">=", 30)
    )
    assert _row_ids(cb_total_ref) == (id(c2), id(c3))
    assert cb_total_ref.some_thresholds == (20.0,)
    assert cb_total_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cb_total_ref.rows] == [30.0, 33.0]

    cb_ratio_ref = cb.filter_grid(
        MetricCompare(MetricBinary("/", "peak_some", "compress_ms"), ">=", 5.1)
    )
    assert _row_ids(cb_ratio_ref) == (id(c3),)
    assert cb_ratio_ref.some_thresholds == (20.0,)
    assert cb_ratio_ref.swap_cost_some_per_mb == (2.56,)

    mq_share_ref = mq.filter_grid(
        MetricCompare(MetricBinary("/", "total_reclaimed_kb", "free_floor_kb"), ">=", 0.3)
    )
    assert _row_ids(mq_share_ref) == (id(R[6]), id(R[7]))
    assert mq_share_ref.high_kb == (1_000,)
    assert mq_share_ref.zram_limit_kb == (1_000,)
    assert mq_share_ref.compress_ms_per_mb == (0.0, 5.12)

    mq_doubled_ref = mq.filter_grid(
        MetricCompare(MetricBinary("*", "compress_ms", 2), ">", "compress_ms")
    )
    assert _row_ids(mq_doubled_ref) == (id(R[7]), id(R[11]))
    assert mq_doubled_ref.high_kb == (1_000, 1_600)
    assert mq_doubled_ref.zram_limit_kb == (1_000,)
    assert mq_doubled_ref.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in mq_doubled_ref.rows] == [4.5, 3.0]

    cb_row_ids = _row_ids(cb)
    cb_axis_snapshot = dict(cb.grid.axis_values)
    mq_row_ids = _row_ids(mq)
    mq_axis_snapshot = dict(mq.grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) CB：(peak_some + backpressure_steps) >= 30 → C / D
        res = cb.filter_grid(
            MetricCompare(MetricBinary("+", "peak_some", "backpressure_steps"), ">=", 30)
        )
        assert res is not cb_total_ref and res is not cb
        assert _row_ids(res) == (id(c2), id(c3))
        assert res.some_thresholds == (20.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.peak_some for r in res.rows] == [30.0, 33.0]
        # 2) CB：peak_some / compress_ms >= 5.1 → D
        res = cb.filter_grid(
            MetricCompare(MetricBinary("/", "peak_some", "compress_ms"), ">=", 5.1)
        )
        assert res is not cb_ratio_ref
        assert _row_ids(res) == (id(c3),)
        assert res.some_thresholds == (20.0,)
        assert res.swap_cost_some_per_mb == (2.56,)
        # 3) Memcg CB：total_reclaimed_kb / free_floor_kb >= 0.3 → 行 6 / 7
        res = mq.filter_grid(
            MetricCompare(MetricBinary("/", "total_reclaimed_kb", "free_floor_kb"), ">=", 0.3)
        )
        assert res is not mq_share_ref and res is not mq
        assert _row_ids(res) == (id(R[6]), id(R[7]))
        assert res.high_kb == (1_000,)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 4) Memcg CB：compress_ms * 2 > compress_ms → 行 7 / 11
        res = mq.filter_grid(MetricCompare(MetricBinary("*", "compress_ms", 2), ">", "compress_ms"))
        assert res is not mq_doubled_ref
        assert _row_ids(res) == (id(R[7]), id(R[11]))
        assert res.high_kb == (1_000, 1_600)
        assert res.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in res.rows] == [4.5, 3.0]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    # 原报告不变（行 / grid 点 / 轴元组属性）
    assert len(cb) == 4
    assert _row_ids(cb) == cb_row_ids
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert dict(cb.grid.axis_values) == cb_axis_snapshot
    assert tuple(id(p) for p in cb.grid.points) == (id(cg0), id(cg1), id(cg2), id(cg3))
    assert len(mq) == 12
    assert _row_ids(mq) == mq_row_ids
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert dict(mq.grid.axis_values) == mq_axis_snapshot
    assert tuple(id(p) for p in mq.grid.points) == tuple(id(p) for p in GP)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CostBenefitReport=2, MemcgCostBenefitReport=2), "
        f"kept rows per round=2+1+2+2=7, rows=4+12 grid_points=4+12"
    )
    check_budget("filter_arith_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层算术子表达式与跨指标比较（合成 3 点表）
# ---------------------------------------------------------------------------


def bench_filter_arith_pure() -> None:
    """合成 3 点表 2000 轮 × 6 次 filter_by_metrics + describe_filter + normalize_filter。"""
    points = _synth_points()
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]
    assert [p.summary["zero"] for p in points] == [0, 0, 0]
    assert [p.summary["flag"] for p in points] == [True, False, False]
    assert [p.summary["text"] for p in points] == ["x", "y", "z"]
    assert [p.summary["nil"] for p in points] == [None, None, None]
    assert all(p.summary["nan"] != p.summary["nan"] for p in points)
    ref_ids = tuple(id(p) for p in points)

    getter = _synth_getter
    describe_where = [
        MetricCompare("kills", ">=", 1),
        MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5),
    ]
    describe_text = "kills >= 1 且 (kills + steps) >= 5"
    cmp_node = MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5)

    # 参照结果（计时外构建）
    add_ref = filter_by_metrics(
        points, MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5), metric_getter=getter
    )
    assert tuple(id(p) for p in add_ref) == (id(points[0]), id(points[1]))
    sub_ref = filter_by_metrics(
        points, MetricCompare(MetricBinary("-", "kills", "steps"), "<", 0), metric_getter=getter
    )
    assert tuple(id(p) for p in sub_ref) == (id(points[1]),)
    mul_ref = filter_by_metrics(
        points, MetricCompare(MetricBinary("*", "steps", 2), "==", 4), metric_getter=getter
    )
    assert tuple(id(p) for p in mul_ref) == (id(points[0]), id(points[2]))
    div_ref = filter_by_metrics(
        points, MetricCompare(MetricBinary("/", "kills", "steps"), ">=", 1.0), metric_getter=getter
    )
    assert tuple(id(p) for p in div_ref) == (id(points[0]), id(points[2]))
    nested_ref = filter_by_metrics(
        points,
        MetricCompare(MetricBinary("+", MetricBinary("*", "kills", 2), "steps"), ">", 8),
        metric_getter=getter,
    )
    assert tuple(id(p) for p in nested_ref) == (id(points[0]),)
    cross_ref = filter_by_metrics(
        points, MetricCompare("kills", ">=", MetricBinary("/", "free", 2)), metric_getter=getter
    )
    assert tuple(id(p) for p in cross_ref) == (id(points[2]),)
    assert describe_filter(describe_where) == describe_text
    assert normalize_filter(cmp_node) is cmp_node

    start = time.perf_counter()
    calls_total = 0
    for _ in range(PURE_ROUNDS):
        # 1) (kills + steps) >= 5 → a / b
        kept = filter_by_metrics(
            points, MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5), metric_getter=getter
        )
        assert tuple(id(p) for p in kept) == (id(points[0]), id(points[1]))
        # 2) (kills - steps) < 0 → b
        kept = filter_by_metrics(
            points, MetricCompare(MetricBinary("-", "kills", "steps"), "<", 0), metric_getter=getter
        )
        assert tuple(id(p) for p in kept) == (id(points[1]),)
        # 3) steps * 2 == 4 → a / c
        kept = filter_by_metrics(
            points, MetricCompare(MetricBinary("*", "steps", 2), "==", 4), metric_getter=getter
        )
        assert tuple(id(p) for p in kept) == (id(points[0]), id(points[2]))
        # 4) kills / steps >= 1.0 → a / c
        kept = filter_by_metrics(
            points, MetricCompare(MetricBinary("/", "kills", "steps"), ">=", 1.0), metric_getter=getter
        )
        assert tuple(id(p) for p in kept) == (id(points[0]), id(points[2]))
        # 5) ((kills * 2) + steps) > 8 → a
        kept = filter_by_metrics(
            points,
            MetricCompare(MetricBinary("+", MetricBinary("*", "kills", 2), "steps"), ">", 8),
            metric_getter=getter,
        )
        assert tuple(id(p) for p in kept) == (id(points[0]),)
        # 6) kills >= free / 2 → c；附带描述与归一（同一轮内各 1 次）
        kept = filter_by_metrics(
            points, MetricCompare("kills", ">=", MetricBinary("/", "free", 2)), metric_getter=getter
        )
        assert tuple(id(p) for p in kept) == (id(points[2]),)
        assert describe_filter(describe_where) == describe_text
        assert normalize_filter(cmp_node) is cmp_node
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * PURE_ROUNDS == 12000
    # 合成点表不变
    assert tuple(id(p) for p in points) == ref_ids
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    assert [p.summary["free"] for p in points] == [10, 3, 5]
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=6 filter_by_metrics (add=1, sub=1, mul=1, div=1, nested=1, cross=1) "
        f"+ 1 describe_filter + 1 normalize_filter, "
        f"kept per round=2+1+2+2+1+1=9, points=3"
    )
    check_budget("filter_arith_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_filter_arith_lmkd()
    bench_filter_arith_memcg()
    bench_filter_arith_reports()
    bench_filter_arith_pure()
    if failures:
        print("BENCH FILTER_ARITH FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_ARITH ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
