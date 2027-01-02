#!/usr/bin/env python3
"""过滤表达式语法糖（`between` / `contains` / `startswith` / `endswith` / `regex`）微基准（7.45）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.30 节（7.45，走查 GD ~ GI）——`memcg_global_filter` 新增 `FILTER_SUGAR_OPS` 与五个 frozen 节点
`MetricBetween / MetricContains / MetricStartswith / MetricEndswith / MetricRegex`、`sugar_matches`、`_filter_from_triple`
/ `_sugar_node`，六个 what-if / 代价-收益结果类的 `filter_grid` 经 `normalize_filter` 自动支持语法糖。每项只在计时
循环外构建一次网格 / 报告 / 合成点表，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `describe_filter` 并
断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- filter_sugar_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]` /
  `first_kill_step [2, None, None, None]`）；300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`kills between
  [0, 0]`（P1 / P2 / P3）/ `MetricBetween("reclaimed_file_kb", 601, 800)`（P2 / P3）/ `reclaimed_file_kb between
  [None, 600]`（P0 / P1）/ `all(kills between [0, 0], not(reclaimed between [800, 800]))`（P1）；
- filter_sugar_memcg：走查 O 6 点（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb [0, 1000]`，`free_kb
  [2700, 2700, 2900, 3350, 2900, 3200]`）与走查 P 6 点（`group.app.max_kb [0, 1300, 1600] × memcg.compress_ratio
  [2.0, 4.0]`，`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`）；250 轮 × 4 次
  `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `free_kb between [2700, 2700]`（O0 / O1）/ O `any(throttled
  between [3, 3], swapped between [600, 600])`（O2 / O5）/ P `oom_kills_total between [1, 1]`（P2 / P3）/ P
  `all(oom between [0, 1], not(first_oom between [1, 3]))`（P0 / P1 / P4 / P5）；
- filter_sugar_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]` / `backpressure_steps
  [2, 2, 1, 1]` / `compress_ms` 全 6.0）与走查 Q 12 行 `MemcgCostBenefitReport`（`free_floor_kb` 行 6/7 = 3350、
  `compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`）；
  150 轮 × 6 次（CB 3 次：`peak_some between [23.0, 26.0]`（A / B）/ `not(backpressure_steps between [2, 2])`
  （C / D）/ `compress_ms between [6.0, 6.0]`（全 4 行）；Memcg CB 3 次：`free_floor_kb between [3350, 3350]`
  （行 6 / 7）/ `compress_ms between [3.0, 4.5]`（行 7 / 11）/ `total_reclaimed_kb between [None, 200]`（行 0 ~ 5、8、9））；
- filter_sugar_pure：合成 5 点表（`kills [0, 1, 2, 3, 4]`、`reason ["kill_timeout", "no_victim", "kill_timeout",
  "lmkd_blocked", "kill_no_victim"]`、`nil [None, None, 5, 1, None]`）；2000 轮 × 6 次 `filter_by_metrics`（between /
  contains / startswith / endswith / regex / 嵌套 all + not）并对每轮结果断言，另每轮 1 次 `describe_filter`
  （`kills between [1, 3] 且 (非(reason contains 'kill'))`）与 1 次 `normalize_filter`（三元组 → 节点）。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_sugar.py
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
    MetricBetween,
    MetricContains,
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
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 6 次 filter_grid（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 6 次 filter_by_metrics + describe + normalize（合成 5 点表）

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
PURE_TITLE = "synthetic 5-point table: kills [0..4] × reason strings × nil None/5/1"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q 与合成 5 点表（与 tests/test_filter_sugar.py 同口径）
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
        ("a", {"kills": 0, "reason": "kill_timeout", "nil": None}),
        ("b", {"kills": 1, "reason": "no_victim", "nil": None}),
        ("c", {"kills": 2, "reason": "kill_timeout", "nil": 5}),
        ("d", {"kills": 3, "reason": "lmkd_blocked", "nil": 1}),
        ("e", {"kills": 4, "reason": "kill_no_victim", "nil": None}),
    ]
    return [SimpleNamespace(name=n, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.filter_grid（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_filter_sugar_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次语法糖 filter_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 参照结果（计时外构建）
    no_kill_ref = grid.filter_grid(("kills", "between", (0, 0)))
    assert no_kill_ref is not grid
    assert _point_ids(no_kill_ref) == (id(p1), id(p2), id(p3))
    assert no_kill_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert no_kill_ref.values("kills") == [0, 0, 0]

    big_ref = grid.filter_grid(MetricBetween("reclaimed_file_kb", 601, 800))
    assert _point_ids(big_ref) == (id(p2), id(p3))
    assert big_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert big_ref.values("reclaimed_file_kb") == [800, 800]

    low_ref = grid.filter_grid(("reclaimed_file_kb", "between", (None, 600)))
    assert _point_ids(low_ref) == (id(p0), id(p1))
    assert low_ref.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low_ref.values("reclaimed_file_kb") == [600, 600]

    nested_where = {
        "all": [
            ("kills", "between", (0, 0)),
            {"not": ("reclaimed_file_kb", "between", (800, 800))},
        ]
    }
    nested_ref = grid.filter_grid(nested_where)
    assert _point_ids(nested_ref) == (id(p1),)
    assert nested_ref.axis_values == {SOME: (40.0,), THRASH: (300.0,)}
    assert nested_ref.values("kills") == [0]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) kills between [0, 0]：P1 / P2 / P3
        res = grid.filter_grid(("kills", "between", (0, 0)))
        assert res is not no_kill_ref and res is not grid
        assert _point_ids(res) == (id(p1), id(p2), id(p3))
        assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        assert res.values("kills") == [0, 0, 0]
        # 2) MetricBetween 节点：reclaimed_file_kb between [601, 800] → P2 / P3
        res = grid.filter_grid(MetricBetween("reclaimed_file_kb", 601, 800))
        assert res is not big_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [800, 800]
        # 3) 单边开界：reclaimed_file_kb between [None, 600] → P0 / P1
        res = grid.filter_grid(("reclaimed_file_kb", "between", (None, 600)))
        assert res is not low_ref
        assert _point_ids(res) == (id(p0), id(p1))
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [600, 600]
        # 4) 嵌套 all + not：只剩 P1
        res = grid.filter_grid(nested_where)
        assert res is not nested_ref
        assert _point_ids(res) == (id(p1),)
        assert res.axis_values == {SOME: (40.0,), THRASH: (300.0,)}
        assert res.values("kills") == [0]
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
        f"calls per round=4 (between=3, all+not=1), kept points per round=3+2+2+1=8, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("filter_sugar_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O + 走查 P）
# ---------------------------------------------------------------------------


def bench_filter_sugar_memcg() -> None:
    """走查 O 与走查 P 各 6 点：250 轮 × 4 次语法糖 filter_grid。"""
    grid_o = _grid_o()
    assert len(grid_o) == 6
    assert grid_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    o0, o1, o2, _o3, _o4, o5 = grid_o.points

    grid_p = _grid_p()
    assert len(grid_p) == 6
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert grid_p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = grid_p.points

    # 参照结果（计时外构建）
    low_free_ref = grid_o.filter_grid(("free_kb", "between", (2_700, 2_700)))
    assert _point_ids(low_free_ref) == (id(o0), id(o1))
    assert low_free_ref.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1000)}

    either_where_o = {
        "any": [
            ("group.bg.throttled_steps", "between", (3, 3)),
            ("group.bg.swapped_kb", "between", (600, 600)),
        ]
    }
    either_o_ref = grid_o.filter_grid(either_where_o)
    assert _point_ids(either_o_ref) == (id(o2), id(o5))
    assert either_o_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert either_o_ref.values("group.bg.throttled_steps") == [3, 0]
    assert either_o_ref.values("group.bg.swapped_kb") == [0, 600]

    oom_ref = grid_p.filter_grid(("oom_kills_total", "between", (1, 1)))
    assert _point_ids(oom_ref) == (id(p2), id(p3))
    assert oom_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert oom_ref.values("oom_kills_total") == [1, 1]

    no_oom_where_p = {
        "all": [
            ("oom_kills_total", "between", (0, 1)),
            {"not": ("first_oom_kill_step", "between", (1, 3))},
        ]
    }
    no_oom_ref = grid_p.filter_grid(no_oom_where_p)
    assert _point_ids(no_oom_ref) == (id(p0), id(p1), id(p4), id(p5))
    assert no_oom_ref.axis_values == {APP_MAX: (0, 1_600), CR: (2.0, 4.0)}
    assert no_oom_ref.values("first_oom_kill_step") == [None, None, None, None]

    original_ids_o = _point_ids(grid_o)
    original_ids_p = _point_ids(grid_p)
    axis_o_snapshot = dict(grid_o.axis_values)
    axis_p_snapshot = dict(grid_p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) O：free_kb between [2700, 2700] → O0 / O1
        res = grid_o.filter_grid(("free_kb", "between", (2_700, 2_700)))
        assert res is not low_free_ref and res is not grid_o
        assert _point_ids(res) == (id(o0), id(o1))
        assert res.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
        assert res.values("free_kb") == [2_700, 2_700]
        # 2) O：any(throttled between [3, 3], swapped between [600, 600]) → O2 / O5
        res = grid_o.filter_grid(either_where_o)
        assert res is not either_o_ref
        assert _point_ids(res) == (id(o2), id(o5))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
        assert res.values("group.bg.throttled_steps") == [3, 0]
        # 3) P：oom_kills_total between [1, 1] → P2 / P3
        res = grid_p.filter_grid(("oom_kills_total", "between", (1, 1)))
        assert res is not oom_ref and res is not grid_p
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
        assert res.values("oom_kills_total") == [1, 1]
        # 4) P：all(oom between [0, 1], not(first_oom between [1, 3])) → P0 / P1 / P4 / P5
        res = grid_p.filter_grid(no_oom_where_p)
        assert res is not no_oom_ref
        assert _point_ids(res) == (id(p0), id(p1), id(p4), id(p5))
        assert res.axis_values == {APP_MAX: (0, 1_600), CR: (2.0, 4.0)}
        assert res.values("first_oom_kill_step") == [None, None, None, None]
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
        f"calls per round=4 (between=2, any=1, all+not=1), kept points per round=2+2+2+4=10, "
        f"points=6+6 axis_values_o={axis_o_snapshot} axis_values_p={axis_p_snapshot}"
    )
    check_budget("filter_sugar_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：代价-收益报告 filter_grid（走查 G + 走查 Q）
# ---------------------------------------------------------------------------


def bench_filter_sugar_reports() -> None:
    """走查 G 4 行与走查 Q 12 行：150 轮 × 6 次语法糖 filter_grid。"""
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
    peak_low_ref = cb.filter_grid(("peak_some", "between", (23.0, 26.0)))
    assert _row_ids(peak_low_ref) == (id(c0), id(c1))
    assert peak_low_ref.some_thresholds == (6.0,)
    assert peak_low_ref.swap_cost_some_per_mb == (0.0, 2.56)

    cb_not_two_where = {"not": ("backpressure_steps", "between", (2, 2))}
    cb_not_two_ref = cb.filter_grid(cb_not_two_where)
    assert _row_ids(cb_not_two_ref) == (id(c2), id(c3))
    assert cb_not_two_ref.some_thresholds == (20.0,)
    assert [r.backpressure_steps for r in cb_not_two_ref.rows] == [1, 1]

    cb_all_where = ("compress_ms", "between", (6.0, 6.0))
    cb_all_ref = cb.filter_grid(cb_all_where)
    assert _row_ids(cb_all_ref) == (id(c0), id(c1), id(c2), id(c3))
    assert cb_all_ref.some_thresholds == (6.0, 20.0)

    mq_floor_ref = mq.filter_grid(("free_floor_kb", "between", (3_350, 3_350)))
    assert _row_ids(mq_floor_ref) == (id(R[6]), id(R[7]))
    assert mq_floor_ref.high_kb == (1_000,)
    assert mq_floor_ref.zram_limit_kb == (1_000,)
    assert mq_floor_ref.compress_ms_per_mb == (0.0, 5.12)

    mq_comp_where = {"metric": "compress_ms", "op": "between", "value": [3.0, 4.5]}
    mq_comp_ref = mq.filter_grid(mq_comp_where)
    assert _row_ids(mq_comp_ref) == (id(R[7]), id(R[11]))
    assert mq_comp_ref.high_kb == (1_000, 1_600)
    assert mq_comp_ref.zram_limit_kb == (1_000,)
    assert mq_comp_ref.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in mq_comp_ref.rows] == [4.5, 3.0]

    mq_few_where = ("total_reclaimed_kb", "between", (None, 200))
    mq_few_ref = mq.filter_grid(mq_few_where)
    mq_few_ids = tuple(id(R[i]) for i in (0, 1, 2, 3, 4, 5, 8, 9))
    assert _row_ids(mq_few_ref) == mq_few_ids
    assert len(mq_few_ref) == 8
    assert mq_few_ref.high_kb == (0, 1_000, 1_600)

    cb_row_ids = _row_ids(cb)
    cb_axis_snapshot = dict(cb.grid.axis_values)
    mq_row_ids = _row_ids(mq)
    mq_axis_snapshot = dict(mq.grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) CB：peak_some between [23.0, 26.0] → A / B
        res = cb.filter_grid(("peak_some", "between", (23.0, 26.0)))
        assert res is not peak_low_ref and res is not cb
        assert _row_ids(res) == (id(c0), id(c1))
        assert res.some_thresholds == (6.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # 2) CB：not(backpressure_steps between [2, 2]) → C / D
        res = cb.filter_grid(cb_not_two_where)
        assert res is not cb_not_two_ref
        assert _row_ids(res) == (id(c2), id(c3))
        assert res.some_thresholds == (20.0,)
        assert [r.backpressure_steps for r in res.rows] == [1, 1]
        # 3) CB：compress_ms between [6.0, 6.0] → 全 4 行
        res = cb.filter_grid(cb_all_where)
        assert res is not cb_all_ref
        assert _row_ids(res) == (id(c0), id(c1), id(c2), id(c3))
        assert res.some_thresholds == (6.0, 20.0)
        # 4) Memcg CB：free_floor_kb between [3350, 3350] → 行 6 / 7
        res = mq.filter_grid(("free_floor_kb", "between", (3_350, 3_350)))
        assert res is not mq_floor_ref and res is not mq
        assert _row_ids(res) == (id(R[6]), id(R[7]))
        assert res.high_kb == (1_000,)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 5) Memcg CB：compress_ms between [3.0, 4.5]（映射 + list 值）→ 行 7 / 11
        res = mq.filter_grid(mq_comp_where)
        assert res is not mq_comp_ref
        assert _row_ids(res) == (id(R[7]), id(R[11]))
        assert res.high_kb == (1_000, 1_600)
        assert res.compress_ms_per_mb == (5.12,)
        # 6) Memcg CB：total_reclaimed_kb between [None, 200] → 行 0 ~ 5、8、9（8 行）
        res = mq.filter_grid(mq_few_where)
        assert res is not mq_few_ref
        assert _row_ids(res) == mq_few_ids
        assert len(res) == 8
        assert res.high_kb == (0, 1_000, 1_600)
        assert res.zram_limit_kb == (0, 1_000)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * REPORT_ROUNDS == 900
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
        f"calls per round=6 (CostBenefitReport=3, MemcgCostBenefitReport=3), "
        f"kept rows per round=2+2+4+2+2+8=20, rows=4+12 grid_points=4+12"
    )
    check_budget("filter_sugar_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层文本 / 正则 / 区间语法糖（合成 5 点表）
# ---------------------------------------------------------------------------


def bench_filter_sugar_pure() -> None:
    """合成 5 点表 2000 轮 × 6 次 filter_by_metrics + describe_filter + normalize_filter。"""
    points = _synth_points()
    assert len(points) == 5
    assert [p.summary["kills"] for p in points] == [0, 1, 2, 3, 4]
    assert [p.summary["reason"] for p in points] == [
        "kill_timeout",
        "no_victim",
        "kill_timeout",
        "lmkd_blocked",
        "kill_no_victim",
    ]
    assert [p.summary["nil"] for p in points] == [None, None, 5, 1, None]
    ref_ids = tuple(id(p) for p in points)

    getter = _synth_getter
    nested_where = {
        "all": [
            ("kills", "between", (1, 3)),
            {"not": ("reason", "contains", "kill")},
        ]
    }
    nested_expected_ids = (id(points[1]), id(points[3]))
    nested_expected_text = "kills between [1, 3] 且 (非(reason contains 'kill'))"

    # 参照结果（计时外构建）
    between_ref = filter_by_metrics(points, ("kills", "between", (1, 3)), metric_getter=getter)
    assert tuple(id(p) for p in between_ref) == (id(points[1]), id(points[2]), id(points[3]))
    contains_ref = filter_by_metrics(
        points, ("reason", "contains", "kill"), metric_getter=getter
    )
    assert tuple(id(p) for p in contains_ref) == (id(points[0]), id(points[2]), id(points[4]))
    starts_ref = filter_by_metrics(
        points, ("reason", "startswith", "kill"), metric_getter=getter
    )
    assert tuple(id(p) for p in starts_ref) == (id(points[0]), id(points[2]), id(points[4]))
    ends_ref = filter_by_metrics(points, ("reason", "endswith", "victim"), metric_getter=getter)
    assert tuple(id(p) for p in ends_ref) == (id(points[1]), id(points[4]))
    regex_ref = filter_by_metrics(
        points, ("reason", "regex", r"^kill.*timeout$"), metric_getter=getter
    )
    assert tuple(id(p) for p in regex_ref) == (id(points[0]), id(points[2]))
    nested_ref = filter_by_metrics(points, nested_where, metric_getter=getter)
    assert tuple(id(p) for p in nested_ref) == nested_expected_ids
    assert describe_filter(nested_where) == nested_expected_text
    node_ref = normalize_filter(("kills", "between", [1, 3]))
    assert node_ref == MetricBetween("kills", 1, 3)
    assert normalize_filter(("reason", "contains", "kill")) == MetricContains("reason", "kill")

    start = time.perf_counter()
    calls_total = 0
    for _ in range(PURE_ROUNDS):
        # 1) 区间 between [1, 3] → b / c / d
        kept = filter_by_metrics(points, ("kills", "between", (1, 3)), metric_getter=getter)
        assert tuple(id(p) for p in kept) == (id(points[1]), id(points[2]), id(points[3]))
        # 2) 包含 contains 'kill' → a / c / e
        kept = filter_by_metrics(points, ("reason", "contains", "kill"), metric_getter=getter)
        assert tuple(id(p) for p in kept) == (id(points[0]), id(points[2]), id(points[4]))
        # 3) 前缀 startswith 'kill' → a / c / e
        kept = filter_by_metrics(points, ("reason", "startswith", "kill"), metric_getter=getter)
        assert tuple(id(p) for p in kept) == (id(points[0]), id(points[2]), id(points[4]))
        # 4) 后缀 endswith 'victim' → b / e
        kept = filter_by_metrics(points, ("reason", "endswith", "victim"), metric_getter=getter)
        assert tuple(id(p) for p in kept) == (id(points[1]), id(points[4]))
        # 5) 正则 regex '^kill.*timeout$' → a / c
        kept = filter_by_metrics(
            points, ("reason", "regex", r"^kill.*timeout$"), metric_getter=getter
        )
        assert tuple(id(p) for p in kept) == (id(points[0]), id(points[2]))
        # 6) 嵌套 all + not → b / d；附带描述与归一（同一轮内各 1 次）
        kept = filter_by_metrics(points, nested_where, metric_getter=getter)
        assert tuple(id(p) for p in kept) == nested_expected_ids
        assert describe_filter(nested_where) == nested_expected_text
        assert normalize_filter(("kills", "between", [1, 3])) == node_ref
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * PURE_ROUNDS == 12000
    # 合成点表不变
    assert tuple(id(p) for p in points) == ref_ids
    assert [p.summary["kills"] for p in points] == [0, 1, 2, 3, 4]
    assert [p.summary["nil"] for p in points] == [None, None, 5, 1, None]
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=6 filter_by_metrics (between=1, contains=1, startswith=1, endswith=1, "
        f"regex=1, all+not=1) + 1 describe_filter + 1 normalize_filter, "
        f"kept per round=3+3+3+2+2+2=15, points=5"
    )
    check_budget("filter_sugar_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_filter_sugar_lmkd()
    bench_filter_sugar_memcg()
    bench_filter_sugar_reports()
    bench_filter_sugar_pure()
    if failures:
        print("BENCH FILTER_SUGAR FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_SUGAR ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
