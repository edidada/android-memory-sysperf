#!/usr/bin/env python3
"""过滤表达式的标量函数子表达式（`MetricCall`）微基准（7.48）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.33 节（7.48，走查 GU ~ GY）——`memcg_global_filter` 新增 `FILTER_FUNC_ARITY` /
`FILTER_FUNC_NAMES` 与 frozen 节点 `MetricCall(name, *args)`（`abs / round / floor / ceil / sqrt / min / max /
clamp`，可嵌套并嵌进 `MetricBinary` / `MetricCompare`）、`_call_value`（实参先左后右求成 `float`）与
`_describe_arith` 的函数分支，六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得标量函数（都经
`normalize_filter` / `check_filter_expr` + `filter_by_metrics`）。每项只在计时循环外构建一次网格 / 报告 / 合成
点表与参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `describe_filter` / `normalize_filter`
并断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- filter_func_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`min(reclaimed_file_kb, 700) >= 700`（P2 / P3）/
  `max(reclaimed_file_kb, 700) == 700`（P0 / P1）/ `abs(kills - backpressure_steps) >= 1`（P0 / P2 / P3）/
  `all(clamp(backpressure_steps, 0, 1) == 1, not(kills >= 1))`（P2 / P3）；
- filter_func_memcg：走查 O 6 点（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb [0, 1000]`，`throttled_steps
  [0, 0, 3, 1, 2, 0]`、`swapped_kb [0, 0, 0, 900, 0, 600]`）与走查 P 6 点（`group.app.max_kb [0, 1300, 1600] ×
  memcg.compress_ratio [2.0, 4.0]`，`oom_kills_total [0, 0, 1, 1, 0, 0]`、`free_kb [3250, 3375, 3450, 3475, 3250,
  3375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `max(throttled, swapped) >= 600`（O3 / O5）/
  O `any(clamp(throttled, 0, 2) == 2, ceil(swapped / 600) == 1)`（O2 / O4 / O5）/ P `sqrt(free_kb / 100) >= 5.8`
  （P1 / P2 / P3 / P5）/ P `all(min(oom_kills_total, 1) == 1, clamp(free_kb, 3300, 3400) >= 3400)`（P2 / P3）；
- filter_func_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]` /
  `backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`）与走查 Q 12 行 `MemcgCostBenefitReport`（`free_floor_kb` 行 6/7 =
  3350、`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800,
  800]`）；150 轮 × 4 次（CB 2 次：`abs(peak_some - backpressure_compress_ms) >= 27`（C / D）/
  `round(peak_some / 10) == 3`（B / C / D）；Memcg CB 2 次：`sqrt(total_reclaimed_kb) >= 30`（行 6 / 7）/
  `all(ceil(total_reclaimed_kb / free_floor_kb) == 1, not(max(compress_ms, 3) > 3))`（行 4 / 5 / 6 / 8 / 9 / 10 / 11））；
- filter_func_pure：合成 3 点表（`kills [4, 0, 2.5]`、`steps [2, 5, 2]`、`free [10, 3, 5]`、`zero [0, 0, 0]`、
  `flag [True, False, False]`、`text ['x', 'y', 'z']`、`nil` 全 `None`、`nan` 全 `NaN`）；2000 轮 × 6 次
  `filter_by_metrics`（`abs(kills - steps) >= 2` → a / b、`clamp(kills, 1, 3) == 3` → a（4 → 3；2.5 在区间内保持 2.5）、
  `floor(free / steps) >= 2` → a / c、`round(2.5) == 2` → 全留（银行家舍入）、`sqrt(steps) >= 2` → b、
  `min(kills, free) >= 3` → a）并对每轮结果断言，另每轮 1 次 `describe_filter`
  （`kills >= 1 且 clamp((kills + steps), 0, 10) >= 5`）与 1 次 `normalize_filter`（含 `MetricCall` 的 `MetricCompare`
  原样返回）。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_func.py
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
    FILTER_FUNC_ARITY,
    FILTER_FUNC_NAMES,
    MetricBinary,
    MetricCall,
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
# 夹具：走查 D / O / P / G / Q 与合成 3 点表（与 tests/test_filter_func.py 同口径）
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


def bench_filter_func_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次标量函数 filter_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 参照结果（计时外构建）
    min_ref = grid.filter_grid(MetricCompare(MetricCall("min", "reclaimed_file_kb", 700), ">=", 700))
    assert min_ref is not grid
    assert _point_ids(min_ref) == (id(p2), id(p3))
    assert min_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert min_ref.values("reclaimed_file_kb") == [800, 800]

    max_ref = grid.filter_grid(MetricCompare(MetricCall("max", "reclaimed_file_kb", 700), "==", 700))
    assert _point_ids(max_ref) == (id(p0), id(p1))
    assert max_ref.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert max_ref.values("reclaimed_file_kb") == [600, 600]

    abs_ref = grid.filter_grid(
        MetricCompare(MetricCall("abs", MetricBinary("-", "kills", "backpressure_steps")), ">=", 1)
    )
    assert _point_ids(abs_ref) == (id(p0), id(p2), id(p3))
    assert abs_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert abs_ref.values("backpressure_steps") == [0, 2, 2]

    nested_where = {
        "all": [
            MetricCompare(MetricCall("clamp", "backpressure_steps", 0, 1), "==", 1),
            {"not": MetricCompare("kills", ">=", 1)},
        ]
    }
    nested_ref = grid.filter_grid(nested_where)
    assert _point_ids(nested_ref) == (id(p2), id(p3))
    assert nested_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert nested_ref.values("backpressure_steps") == [2, 2]
    assert nested_ref.values("kills") == [0, 0]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) min(reclaimed_file_kb, 700) >= 700 → P2 / P3
        res = grid.filter_grid(
            MetricCompare(MetricCall("min", "reclaimed_file_kb", 700), ">=", 700)
        )
        assert res is not min_ref and res is not grid
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [800, 800]
        # 2) max(reclaimed_file_kb, 700) == 700 → P0 / P1
        res = grid.filter_grid(
            MetricCompare(MetricCall("max", "reclaimed_file_kb", 700), "==", 700)
        )
        assert res is not max_ref
        assert _point_ids(res) == (id(p0), id(p1))
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [600, 600]
        # 3) abs(kills - backpressure_steps) >= 1 → P0 / P2 / P3
        res = grid.filter_grid(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", "kills", "backpressure_steps")), ">=", 1
            )
        )
        assert res is not abs_ref
        assert _point_ids(res) == (id(p0), id(p2), id(p3))
        assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        assert res.values("backpressure_steps") == [0, 2, 2]
        # 4) all(clamp(bp, 0, 1) == 1, not(kills >= 1)) → P2 / P3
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
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (min=1, max=1, abs+sub=1, all+not+clamp=1), kept points per round=2+2+3+2=9, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("filter_func_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O + 走查 P）
# ---------------------------------------------------------------------------


def bench_filter_func_memcg() -> None:
    """走查 O 6 点与走查 P 6 点网格 250 轮 × 4 次标量函数 filter_grid。"""
    grid_o = _grid_o()
    grid_p = _grid_p()
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    o0, o1, o2, o3, o4, o5 = grid_o.points
    p0, p1, p2, p3, p4, p5 = grid_p.points

    # 参照结果（计时外构建）
    max_o_ref = grid_o.filter_grid(
        MetricCompare(MetricCall("max", "group.bg.throttled_steps", "group.bg.swapped_kb"), ">=", 600)
    )
    assert max_o_ref is not grid_o
    assert _point_ids(max_o_ref) == (id(o3), id(o5))
    assert max_o_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert max_o_ref.values("group.bg.throttled_steps") == [1, 0]
    assert max_o_ref.values("group.bg.swapped_kb") == [900, 600]

    either_where = {
        "any": [
            MetricCompare(MetricCall("clamp", "group.bg.throttled_steps", 0, 2), "==", 2),
            MetricCompare(
                MetricCall("ceil", MetricBinary("/", "group.bg.swapped_kb", 600)), "==", 1
            ),
        ]
    }
    either_ref = grid_o.filter_grid(either_where)
    assert _point_ids(either_ref) == (id(o2), id(o4), id(o5))
    assert either_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert either_ref.values("group.bg.throttled_steps") == [3, 2, 0]
    assert either_ref.values("group.bg.swapped_kb") == [0, 0, 600]

    sqrt_p_ref = grid_p.filter_grid(
        MetricCompare(MetricCall("sqrt", MetricBinary("/", "free_kb", 100)), ">=", 5.8)
    )
    assert sqrt_p_ref is not grid_p
    assert _point_ids(sqrt_p_ref) == (id(p1), id(p2), id(p3), id(p5))
    assert sqrt_p_ref.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert sqrt_p_ref.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    assert sqrt_p_ref.values("oom_kills_total") == [0, 1, 1, 0]

    nested_p_where = {
        "all": [
            MetricCompare(MetricCall("min", "oom_kills_total", 1), "==", 1),
            MetricCompare(MetricCall("clamp", "free_kb", 3_300, 3_400), ">=", 3_400),
        ]
    }
    nested_p_ref = grid_p.filter_grid(nested_p_where)
    assert _point_ids(nested_p_ref) == (id(p2), id(p3))
    assert nested_p_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert nested_p_ref.values("free_kb") == [3_450, 3_475]
    assert nested_p_ref.values("oom_kills_total") == [1, 1]

    original_o_ids = _point_ids(grid_o)
    original_p_ids = _point_ids(grid_p)
    axis_o_snapshot = dict(grid_o.axis_values)
    axis_p_snapshot = dict(grid_p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) O: max(throttled, swapped) >= 600 → O3 / O5
        res = grid_o.filter_grid(
            MetricCompare(
                MetricCall("max", "group.bg.throttled_steps", "group.bg.swapped_kb"), ">=", 600
            )
        )
        assert res is not max_o_ref and res is not grid_o
        assert _point_ids(res) == (id(o3), id(o5))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        assert res.values("group.bg.swapped_kb") == [900, 600]
        # 2) O: any(clamp(throttled, 0, 2) == 2, ceil(swapped / 600) == 1) → O2 / O4 / O5
        res = grid_o.filter_grid(either_where)
        assert res is not either_ref
        assert _point_ids(res) == (id(o2), id(o4), id(o5))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
        assert res.values("group.bg.throttled_steps") == [3, 2, 0]
        # 3) P: sqrt(free_kb / 100) >= 5.8 → P1 / P2 / P3 / P5
        res = grid_p.filter_grid(
            MetricCompare(MetricCall("sqrt", MetricBinary("/", "free_kb", 100)), ">=", 5.8)
        )
        assert res is not sqrt_p_ref and res is not grid_p
        assert _point_ids(res) == (id(p1), id(p2), id(p3), id(p5))
        assert res.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
        assert res.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
        # 4) P: all(min(oom_kills_total, 1) == 1, clamp(free_kb, 3300, 3400) >= 3400) → P2 / P3
        res = grid_p.filter_grid(nested_p_where)
        assert res is not nested_p_ref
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
    assert dict(grid_o.axis_values) == axis_o_snapshot
    assert dict(grid_p.axis_values) == axis_p_snapshot
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O max=1, O any+clamp+ceil=1, P sqrt+div=1, P all+min+clamp=1), "
        f"kept points per round=2+3+4+2=11, points=6+6 "
        f"axis_o={axis_o_snapshot} axis_p={axis_p_snapshot}"
    )
    check_budget("filter_func_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：cost_benefit.CostBenefitReport + memcg_cost_benefit.MemcgCostBenefitReport
# ---------------------------------------------------------------------------


def bench_filter_func_reports() -> None:
    """走查 G 4 行与走查 Q 12 行报告 150 轮 × 4 次标量函数 filter_grid。"""
    cb = _report_g()
    mq = _report_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    R = mq.rows
    GP = mq.grid.points

    # 参照结果（计时外构建）
    abs_ref = cb.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "peak_some", "backpressure_compress_ms")), ">=", 27
        )
    )
    assert abs_ref is not cb
    assert _row_ids(abs_ref) == (id(r2), id(r3))
    assert _point_ids(abs_ref.grid) == (id(g2), id(g3))
    assert abs_ref.some_thresholds == (20.0,)
    assert abs_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in abs_ref.rows] == [30.0, 33.0]

    round_ref = cb.filter_grid(
        MetricCompare(MetricCall("round", MetricBinary("/", "peak_some", 10)), "==", 3)
    )
    assert _row_ids(round_ref) == (id(r1), id(r2), id(r3))
    assert _point_ids(round_ref.grid) == (id(g1), id(g2), id(g3))
    assert round_ref.some_thresholds == (6.0, 20.0)
    assert round_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in round_ref.rows] == [26.0, 30.0, 33.0]

    sqrt_ref = mq.filter_grid(MetricCompare(MetricCall("sqrt", "total_reclaimed_kb"), ">=", 30))
    assert sqrt_ref is not mq
    assert _row_ids(sqrt_ref) == (id(R[6]), id(R[7]))
    assert _point_ids(sqrt_ref.grid) == (id(GP[6]), id(GP[7]))
    assert sqrt_ref.high_kb == (1_000,)
    assert sqrt_ref.zram_limit_kb == (1_000,)
    assert sqrt_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in sqrt_ref.rows] == [1_100, 1_100]
    assert [r.compress_ms for r in sqrt_ref.rows] == [0.0, 4.5]

    culled_where = {
        "all": [
            MetricCompare(
                MetricCall("ceil", MetricBinary("/", "total_reclaimed_kb", "free_floor_kb")), "==", 1
            ),
            {"not": MetricCompare(MetricCall("max", "compress_ms", 3), ">", 3)},
        ]
    }
    culled_ref = mq.filter_grid(culled_where)
    assert _row_ids(culled_ref) == tuple(id(R[i]) for i in (4, 5, 6, 8, 9, 10, 11))
    assert _point_ids(culled_ref.grid) == tuple(id(GP[i]) for i in (4, 5, 6, 8, 9, 10, 11))
    assert culled_ref.high_kb == (1_000, 1_600)
    assert culled_ref.zram_limit_kb == (0, 1_000)
    assert culled_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in culled_ref.rows] == [200, 200, 1_100, 200, 200, 800, 800]
    assert [r.compress_ms for r in culled_ref.rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0]

    original_cb_rows = _row_ids(cb)
    original_mq_rows = _row_ids(mq)
    cb_axis_snapshot = (cb.some_thresholds, cb.swap_cost_some_per_mb)
    mq_axis_snapshot = (mq.high_kb, mq.zram_limit_kb, mq.compress_ms_per_mb)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) CB: abs(peak_some - backpressure_compress_ms) >= 27 → C / D
        res = cb.filter_grid(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", "peak_some", "backpressure_compress_ms")), ">=", 27
            )
        )
        assert res is not abs_ref and res is not cb
        assert _row_ids(res) == (id(r2), id(r3))
        assert _point_ids(res.grid) == (id(g2), id(g3))
        assert res.some_thresholds == (20.0,)
        assert [r.peak_some for r in res.rows] == [30.0, 33.0]
        # 2) CB: round(peak_some / 10) == 3 → B / C / D
        res = cb.filter_grid(
            MetricCompare(MetricCall("round", MetricBinary("/", "peak_some", 10)), "==", 3)
        )
        assert res is not round_ref
        assert _row_ids(res) == (id(r1), id(r2), id(r3))
        assert res.some_thresholds == (6.0, 20.0)
        assert [r.peak_some for r in res.rows] == [26.0, 30.0, 33.0]
        # 3) Memcg CB: sqrt(total_reclaimed_kb) >= 30 → R6 / R7
        res = mq.filter_grid(MetricCompare(MetricCall("sqrt", "total_reclaimed_kb"), ">=", 30))
        assert res is not sqrt_ref and res is not mq
        assert _row_ids(res) == (id(R[6]), id(R[7]))
        assert res.high_kb == (1_000,)
        assert [r.compress_ms for r in res.rows] == [0.0, 4.5]
        # 4) Memcg CB: all(ceil(total / free_floor) == 1, not(max(compress_ms, 3) > 3)) → 7 行
        res = mq.filter_grid(culled_where)
        assert res is not culled_ref
        assert _row_ids(res) == tuple(id(R[i]) for i in (4, 5, 6, 8, 9, 10, 11))
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (0, 1_000)
        assert [r.compress_ms for r in res.rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    # 原报告不变
    assert len(cb) == 4 and len(mq) == 12
    assert _row_ids(cb) == original_cb_rows
    assert _row_ids(mq) == original_mq_rows
    assert (cb.some_thresholds, cb.swap_cost_some_per_mb) == cb_axis_snapshot
    assert (mq.high_kb, mq.zram_limit_kb, mq.compress_ms_per_mb) == mq_axis_snapshot
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CB abs+sub=1, CB round+div=1, Memcg CB sqrt=1, Memcg CB all+not+ceil+max=1), "
        f"kept rows per round=2+3+2+7=14, rows=4+12 "
        f"cb_axes=({cb_axis_snapshot[0]}, {cb_axis_snapshot[1]}) "
        f"mq_axes=({mq_axis_snapshot[0]}, {mq_axis_snapshot[1]}, {mq_axis_snapshot[2]})"
    )
    check_budget("filter_func_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics + describe_filter + normalize_filter（合成 3 点表）
# ---------------------------------------------------------------------------


def bench_filter_func_pure() -> None:
    """合成 3 点表 2000 轮 × 6 次标量函数 filter_by_metrics + describe + normalize。"""
    points = _synth_points()
    a, b, c = points
    assert FILTER_FUNC_NAMES == ("abs", "round", "floor", "ceil", "sqrt", "min", "max", "clamp")
    assert FILTER_FUNC_ARITY["clamp"] == 3

    abs_diff_where = MetricCompare(
        MetricCall("abs", MetricBinary("-", "kills", "steps")), ">=", 2
    )
    clamp_where = MetricCompare(MetricCall("clamp", "kills", 1, 3), "==", 3)
    floor_div_where = MetricCompare(MetricCall("floor", MetricBinary("/", "free", "steps")), ">=", 2)
    banker_where = MetricCompare(MetricCall("round", 2.5), "==", 2)
    sqrt_where = MetricCompare(MetricCall("sqrt", "steps"), ">=", 2)
    min_where = MetricCompare(MetricCall("min", "kills", "free"), ">=", 3)
    describe_node = {
        "all": [
            MetricCompare("kills", ">=", 1),
            MetricCompare(MetricCall("clamp", MetricBinary("+", "kills", "steps"), 0, 10), ">=", 5),
        ]
    }
    normalize_node = MetricCompare(MetricCall("sqrt", "steps"), ">=", 1)

    # 参照结果（计时外构建）
    keep = lambda where: filter_by_metrics(points, where, metric_getter=_synth_getter)  # noqa: E731
    assert keep(abs_diff_where) == (a, b)
    assert keep(clamp_where) == (a,)
    assert keep(floor_div_where) == (a, c)
    assert keep(banker_where) == (a, b, c)
    assert keep(sqrt_where) == (b,)
    assert keep(min_where) == (a,)
    described_ref = describe_filter(describe_node)
    assert described_ref == "kills >= 1 且 clamp((kills + steps), 0, 10) >= 5"
    assert normalize_filter(normalize_node) is normalize_node

    original_ids = tuple(id(p) for p in points)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(PURE_ROUNDS):
        # 1) abs(kills - steps) >= 2 → a / b
        kept = filter_by_metrics(points, abs_diff_where, metric_getter=_synth_getter)
        assert len(kept) == 2 and kept[0] is a and kept[1] is b
        # 2) clamp(kills, 1, 3) == 3 → a（4 夹到 3；2.5 保持 2.5）
        kept = filter_by_metrics(points, clamp_where, metric_getter=_synth_getter)
        assert len(kept) == 1 and kept[0] is a
        # 3) floor(free / steps) >= 2 → a / c
        kept = filter_by_metrics(points, floor_div_where, metric_getter=_synth_getter)
        assert len(kept) == 2 and kept[0] is a and kept[1] is c
        # 4) round(2.5) == 2 → 全留（银行家舍入）
        kept = filter_by_metrics(points, banker_where, metric_getter=_synth_getter)
        assert len(kept) == 3 and kept[0] is a and kept[1] is b and kept[2] is c
        # 5) sqrt(steps) >= 2 → b
        kept = filter_by_metrics(points, sqrt_where, metric_getter=_synth_getter)
        assert len(kept) == 1 and kept[0] is b
        # 6) min(kills, free) >= 3 → a
        kept = filter_by_metrics(points, min_where, metric_getter=_synth_getter)
        assert len(kept) == 1 and kept[0] is a
        # 7) describe_filter（嵌套函数 + 算术）
        assert describe_filter(describe_node) == described_ref
        # 8) normalize_filter（含 MetricCall 的 MetricCompare 原样返回）
        assert normalize_filter(normalize_node) is normalize_node
        calls_total += 8

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * PURE_ROUNDS == 16_000
    assert tuple(id(p) for p in points) == original_ids
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=6 filter_by_metrics (abs+sub=1, clamp=1, floor+div=1, round-const=1, sqrt=1, min=1) "
        f"+ 1 describe_filter + 1 normalize_filter, "
        f"kept per round=2+1+2+3+1+1=10, points=3"
    )
    check_budget("filter_func_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_filter_func_lmkd()
    bench_filter_func_memcg()
    bench_filter_func_reports()
    bench_filter_func_pure()
    if failures:
        print("BENCH FILTER_FUNC FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_FUNC ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
