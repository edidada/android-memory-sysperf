#!/usr/bin/env python3
"""过滤表达式跨点聚合的分位口径（`median` / `p90` / `std`）微基准（7.51）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.36 节（7.51，走查 HJ ~ HN）——`memcg_global_filter` 的 `FILTER_AGG_FUNCS` 由五个整表口径扩展为
八个：`("min", "max", "sum", "avg", "count", "median", "p90", "std")`，`_aggregate_value` 追加
`median`（升序排序奇数取正中 / 偶数取中间两数平均）、`p90`（最近秩 `rank = (90 * n + 99) // 100`）、
`std`（总体标准差 `sqrt(Σ(x − mean)² / n)`），其余（构造 / 描述 / 归一 / `compute_aggregates` 单趟求值 / 六个结果类
`filter_grid`）一行不改。每项只在计时循环外构建一次网格 / 报告 / 合成点表与参照结果，计时循环内只调用
`filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter` 并断言结构不变量（点 / 行逐 id 复用、
轴收窄、新对象 `is not` 参照、原对象不变）：
- quantile_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`reclaimed_file_kb > median(reclaimed_file_kb)`（P2 / P3，
  median = 700.0）/ `>= p90(reclaimed_file_kb)`（P2 / P3，n = 4 → rank 4 → 800.0）/
  `<= avg - std`（P0 / P1，700 − 100 = 600.0）/ `kills > median(kills)`（P0，median = 0.0），每轮留 2+2+2+1 = 7 点；
- quantile_memcg：走查 O 6 点（`throttled_steps [0, 0, 3, 1, 2, 0]`、`free_kb [2700, 2700, 2900, 3350, 2900, 3200]`）与
  走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`free_kb [3250, 3375, 3450, 3475, 3250, 3375]`）；
  250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `throttled > median`（O2 / O3 / O4，median = 0.5）/
  O `free_kb >= median`（O2 / O3 / O4 / O5，median = 2900.0）/ P `oom_kills_total > median`（P2 / P3，median = 0.0）/
  P `free_kb >= p90`（P3，3475.0），每轮留 3+4+2+1 = 10 点；
- quantile_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]`、`backpressure_steps
  [2, 2, 1, 1]`、`compress_ms` 全 6.0）与走查 Q 12 行 `MemcgCostBenefitReport`（`total_reclaimed_kb [0, 0, 0, 0, 200,
  200, 1100, 1100, 200, 200, 800, 800]`、`compress_ms` 行 7 = 4.5 / 行 11 = 3.0 其余 0.0）；150 轮 × 4 次
  `filter_grid`：CB `peak_some > median`（C / D，median = 28.0）/ CB `peak_some >= avg + std`（D，28 + √14.5 ≈ 31.808）/
  Q `total_reclaimed_kb > median`（行 6 / 7 / 10 / 11，median = 200.0）/ Q `compress_ms >= avg + 2.5 * std`
  （行 7，0.625 + 2.5 × √2.046875 ≈ 4.2017），每轮留 2+1+4+1 = 8 行；
- quantile_pure：合成 3 点表（`kills [4, 0, 2.5]`、`steps [2, 5, 2]`、`free [10, 3, 5]`）+ 合成 12 点表
  （`v = 1..12`：median 6.5 / p90 11.0 / std = √(143 / 12) ≈ 3.4521）；2000 轮 × 8 次调用：6 次 `filter_by_metrics`
  （`kills > median(kills)` → a、`kills >= p90(kills)` → a、`free >= median(free)` → a / c、
  `abs(kills - median(kills)) >= 2.5` → b、`steps > median(steps)` → b、`kills <= avg - std` → b，
  每轮留 1+1+2+1+1+1 = 7 点）+ 1 次 `compute_aggregates`（12 点表上 `median(v)` / `p90(v)` / `std(v)` 一次求出）+
  1 次 `describe_filter`（`kills >= (avg(kills) + std(kills))`），共 16 000 次调用。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_agg_quantile.py
"""
from __future__ import annotations

import math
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
    MetricBinary,
    MetricCall,
    MetricCompare,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 filter_grid（走查 O + 走查 P 各 6 点）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 filter_grid（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 6 次 filter_by_metrics + compute_aggregates + describe

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 2000

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
SWAP_COST_CB = "swap_cost.swap_cost_some_per_mb"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
CR = "memcg.compress_ratio"

LMKD_TITLE = "walkthrough D 2×2 grid: some_threshold [40.0, 6.0] × thrashing_limit [50.0, 300.0] (4 points)"
MEMCG_TITLE = "walkthrough O 6-point grid + walkthrough P 6-point grid (median / p90 on throttled_steps / free_kb / oom_kills_total)"
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport + walkthrough Q 12-row MemcgCostBenefitReport"
)
PURE_TITLE = (
    "synthetic 3-point table (kills [4, 0, 2.5] × steps [2, 5, 2] × free [10, 3, 5]) + "
    "synthetic 12-point table (v = 1..12)"
)

STD_12 = math.sqrt(143.0 / 12.0)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q 与合成 3 点 / 12 点表（与 tests/test_filter_agg_quantile.py 同口径）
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


def _stat_points(values, metric="v"):
    return [
        SimpleNamespace(name=f"p{i}", summary={metric: v})
        for i, v in enumerate(values)
    ]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.filter_grid（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_quantile_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次 median / p90 / std filter_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 1) reclaimed_file_kb > median(reclaimed_file_kb)（(600 + 800) / 2 = 700.0）→ P2 / P3
    above_ref = grid.filter_grid(
        MetricCompare("reclaimed_file_kb", ">", MetricAggregate("median", "reclaimed_file_kb"))
    )
    assert above_ref is not grid
    assert _point_ids(above_ref) == (id(p2), id(p3))
    assert above_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above_ref.values("reclaimed_file_kb") == [800, 800]

    # 2) reclaimed_file_kb >= p90(reclaimed_file_kb)（n = 4 → rank 4 → 800.0）→ P2 / P3
    p90_ref = grid.filter_grid(
        MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("p90", "reclaimed_file_kb"))
    )
    assert _point_ids(p90_ref) == (id(p2), id(p3))
    assert p90_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert p90_ref.values("reclaimed_file_kb") == [800, 800]

    # 3) reclaimed_file_kb <= avg - std（700 − 100 = 600.0）→ P0 / P1
    low_tail_where = MetricCompare(
        "reclaimed_file_kb",
        "<=",
        MetricBinary("-", MetricAggregate("avg", "reclaimed_file_kb"), MetricAggregate("std", "reclaimed_file_kb")),
    )
    low_tail_ref = grid.filter_grid(low_tail_where)
    assert _point_ids(low_tail_ref) == (id(p0), id(p1))
    assert low_tail_ref.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low_tail_ref.values("reclaimed_file_kb") == [600, 600]

    # 4) kills > median(kills)（排序 [0, 0, 0, 1] → 0.0）→ 仅 P0
    killed_ref = grid.filter_grid(MetricCompare("kills", ">", MetricAggregate("median", "kills")))
    assert _point_ids(killed_ref) == (id(p0),)
    assert killed_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert killed_ref.values("kills") == [1]

    assert describe_filter(low_tail_where) == "reclaimed_file_kb <= (avg(reclaimed_file_kb) - std(reclaimed_file_kb))"

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        res = grid.filter_grid(
            MetricCompare("reclaimed_file_kb", ">", MetricAggregate("median", "reclaimed_file_kb"))
        )
        assert res is not above_ref and res is not grid
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [800, 800]

        res = grid.filter_grid(
            MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("p90", "reclaimed_file_kb"))
        )
        assert res is not p90_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.values("reclaimed_file_kb") == [800, 800]

        res = grid.filter_grid(low_tail_where)
        assert res is not low_tail_ref
        assert _point_ids(res) == (id(p0), id(p1))
        assert res.values("reclaimed_file_kb") == [600, 600]

        res = grid.filter_grid(MetricCompare("kills", ">", MetricAggregate("median", "kills")))
        assert res is not killed_ref
        assert _point_ids(res) == (id(p0),)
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
        f"calls per round=4 (median(reclaimed)=1, p90(reclaimed)=1, avg-std=1, median(kills)=1), "
        f"kept points per round=2+2+2+1=7, points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("quantile_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O + 走查 P）
# ---------------------------------------------------------------------------


def bench_quantile_memcg() -> None:
    """走查 O 6 点与走查 P 6 点网格 250 轮 × 4 次 median / p90 filter_grid。"""
    grid_o = _grid_o()
    grid_p = _grid_p()
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    o0, o1, o2, o3, o4, o5 = grid_o.points
    p0, p1, p2, p3, p4, p5 = grid_p.points

    # 1) O：throttled > median（排序 [0, 0, 0, 1, 2, 3] → 0.5）→ O2 / O3 / O4
    o_throttled_ref = grid_o.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("median", "group.bg.throttled_steps"))
    )
    assert o_throttled_ref is not grid_o
    assert _point_ids(o_throttled_ref) == (id(o2), id(o3), id(o4))
    assert o_throttled_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert o_throttled_ref.values("group.bg.throttled_steps") == [3, 1, 2]

    # 2) O：free_kb >= median（2900.0）→ O2 / O3 / O4 / O5
    o_free_ref = grid_o.filter_grid(
        MetricCompare("free_kb", ">=", MetricAggregate("median", "free_kb"))
    )
    assert _point_ids(o_free_ref) == (id(o2), id(o3), id(o4), id(o5))
    assert o_free_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert o_free_ref.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

    # 3) P：oom_kills_total > median（0.0）→ P2 / P3
    p_kills_ref = grid_p.filter_grid(
        MetricCompare("oom_kills_total", ">", MetricAggregate("median", "oom_kills_total"))
    )
    assert _point_ids(p_kills_ref) == (id(p2), id(p3))
    assert p_kills_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert p_kills_ref.values("oom_kills_total") == [1, 1]

    # 4) P：free_kb >= p90（n = 6 → rank 6 → 3475.0）→ 仅 P3
    p_free_ref = grid_p.filter_grid(
        MetricCompare("free_kb", ">=", MetricAggregate("p90", "free_kb"))
    )
    assert _point_ids(p_free_ref) == (id(p3),)
    assert p_free_ref.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert p_free_ref.values("free_kb") == [3_475]

    original_o_ids = _point_ids(grid_o)
    original_p_ids = _point_ids(grid_p)
    o_axis_snapshot = dict(grid_o.axis_values)
    p_axis_snapshot = dict(grid_p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        res = grid_o.filter_grid(
            MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("median", "group.bg.throttled_steps"))
        )
        assert res is not o_throttled_ref and res is not grid_o
        assert _point_ids(res) == (id(o2), id(o3), id(o4))
        assert res.values("group.bg.throttled_steps") == [3, 1, 2]

        res = grid_o.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("median", "free_kb")))
        assert res is not o_free_ref
        assert _point_ids(res) == (id(o2), id(o3), id(o4), id(o5))
        assert res.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

        res = grid_p.filter_grid(
            MetricCompare("oom_kills_total", ">", MetricAggregate("median", "oom_kills_total"))
        )
        assert res is not p_kills_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.values("oom_kills_total") == [1, 1]

        res = grid_p.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("p90", "free_kb")))
        assert res is not p_free_ref
        assert _point_ids(res) == (id(p3),)
        assert res.values("free_kb") == [3_475]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert _point_ids(grid_o) == original_o_ids and _point_ids(grid_p) == original_p_ids
    assert dict(grid_o.axis_values) == o_axis_snapshot
    assert dict(grid_p.axis_values) == p_axis_snapshot
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O median(throttled)=1, O median(free)=1, P median(oom_kills)=1, P p90(free)=1), "
        f"kept points per round=3+4+2+1=10"
    )
    check_budget("quantile_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：CostBenefitReport / MemcgCostBenefitReport.filter_grid（走查 G / Q）
# ---------------------------------------------------------------------------


def bench_quantile_reports() -> None:
    """走查 G 4 行与走查 Q 12 行报告 150 轮 × 4 次 median / p90 / std 组合 filter_grid。"""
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
    g0, g1, g2, g3 = cb.grid.points
    R = mq.rows
    GP = mq.grid.points

    # 1) CB：peak_some > median(peak_some)（(26 + 30) / 2 = 28.0）→ C / D
    cb_above_ref = cb.filter_grid(
        MetricCompare("peak_some", ">", MetricAggregate("median", "peak_some"))
    )
    assert cb_above_ref is not cb
    assert _row_ids(cb_above_ref) == (id(r2), id(r3))
    assert _point_ids(cb_above_ref.grid) == (id(g2), id(g3))
    assert cb_above_ref.some_thresholds == (20.0,)
    assert cb_above_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cb_above_ref.rows] == [30.0, 33.0]

    # 2) CB：peak_some >= avg + std（28 + √14.5 ≈ 31.808）→ 仅 D
    cb_tail_where = MetricCompare(
        "peak_some",
        ">=",
        MetricBinary("+", MetricAggregate("avg", "peak_some"), MetricAggregate("std", "peak_some")),
    )
    cb_tail_ref = cb.filter_grid(cb_tail_where)
    assert _row_ids(cb_tail_ref) == (id(r3),)
    assert _point_ids(cb_tail_ref.grid) == (id(g3),)
    assert cb_tail_ref.some_thresholds == (20.0,)
    assert cb_tail_ref.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in cb_tail_ref.rows] == [33.0]

    # 3) Q：total_reclaimed_kb > median（200.0）→ 行 6 / 7 / 10 / 11
    mq_above_ref = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">", MetricAggregate("median", "total_reclaimed_kb"))
    )
    assert mq_above_ref is not mq
    assert _row_ids(mq_above_ref) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _point_ids(mq_above_ref.grid) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert mq_above_ref.high_kb == (1_000, 1_600)
    assert mq_above_ref.zram_limit_kb == (1_000,)
    assert mq_above_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in mq_above_ref.rows] == [1_100, 1_100, 800, 800]

    # 4) Q：compress_ms >= avg + 2.5 * std（0.625 + 2.5 × √2.046875 ≈ 4.2017）→ 仅行 7
    mq_tail_where = MetricCompare(
        "compress_ms",
        ">=",
        MetricBinary(
            "+",
            MetricAggregate("avg", "compress_ms"),
            MetricBinary("*", 2.5, MetricAggregate("std", "compress_ms")),
        ),
    )
    mq_tail_ref = mq.filter_grid(mq_tail_where)
    assert _row_ids(mq_tail_ref) == (id(R[7]),)
    assert _point_ids(mq_tail_ref.grid) == (id(GP[7]),)
    assert mq_tail_ref.high_kb == (1_000,)
    assert mq_tail_ref.zram_limit_kb == (1_000,)
    assert mq_tail_ref.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in mq_tail_ref.rows] == [4.5]

    assert describe_filter(cb_tail_where) == "peak_some >= (avg(peak_some) + std(peak_some))"
    assert (
        describe_filter(mq_tail_where)
        == "compress_ms >= (avg(compress_ms) + (2.5 * std(compress_ms)))"
    )

    cb_row_ids = _row_ids(cb)
    cb_point_ids = _point_ids(cb.grid)
    mq_row_ids = _row_ids(mq)
    mq_point_ids = _point_ids(mq.grid)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        res = cb.filter_grid(
            MetricCompare("peak_some", ">", MetricAggregate("median", "peak_some"))
        )
        assert res is not cb_above_ref and res is not cb
        assert _row_ids(res) == (id(r2), id(r3))
        assert [r.peak_some for r in res.rows] == [30.0, 33.0]

        res = cb.filter_grid(cb_tail_where)
        assert res is not cb_tail_ref
        assert _row_ids(res) == (id(r3),)
        assert res.some_thresholds == (20.0,)
        assert res.swap_cost_some_per_mb == (2.56,)

        res = mq.filter_grid(
            MetricCompare("total_reclaimed_kb", ">", MetricAggregate("median", "total_reclaimed_kb"))
        )
        assert res is not mq_above_ref and res is not mq
        assert _row_ids(res) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)

        res = mq.filter_grid(mq_tail_where)
        assert res is not mq_tail_ref
        assert _row_ids(res) == (id(R[7]),)
        assert res.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in res.rows] == [4.5]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert len(cb) == 4 and len(mq) == 12
    assert _row_ids(cb) == cb_row_ids and _point_ids(cb.grid) == cb_point_ids
    assert _row_ids(mq) == mq_row_ids and _point_ids(mq.grid) == mq_point_ids
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CB median(peak_some)=1, CB avg+std=1, Q median(total_reclaimed)=1, Q avg+2.5*std=1), "
        f"kept rows per round=2+1+4+1=8"
    )
    check_budget("quantile_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics / compute_aggregates / describe_filter（合成 3 点 + 12 点表）
# ---------------------------------------------------------------------------


def bench_quantile_pure() -> None:
    """合成 3 点表 2000 轮 × 6 次 filter_by_metrics + 12 点表 compute_aggregates + describe_filter。"""
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    points = _synth_points()
    a, b, c = points
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]

    stats12 = _stat_points(list(range(1, 13)))
    agg12 = MetricAggregate("median", "v")
    p90_12 = MetricAggregate("p90", "v")
    std_12 = MetricAggregate("std", "v")
    agg12_expr = MetricCompare(
        MetricBinary(
            "+",
            agg12,
            MetricBinary("+", p90_12, std_12),
        ),
        ">=",
        0,
    )
    assert describe_filter(agg12_expr) == "(median(v) + (p90(v) + std(v))) >= 0"

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    # 参照结果（计时外构建）
    assert keep(MetricCompare("kills", ">", MetricAggregate("median", "kills"))) == (a,)
    assert keep(MetricCompare("kills", ">=", MetricAggregate("p90", "kills"))) == (a,)
    assert keep(MetricCompare("free", ">=", MetricAggregate("median", "free"))) == (a, c)
    abs_where = MetricCompare(
        MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("median", "kills"))), ">=", 2.5
    )
    assert keep(abs_where) == (b,)
    assert keep(MetricCompare("steps", ">", MetricAggregate("median", "steps"))) == (b,)
    tail_where = MetricCompare(
        "kills",
        "<=",
        MetricBinary("-", MetricAggregate("avg", "kills"), MetricAggregate("std", "kills")),
    )
    assert keep(tail_where) == (b,)

    ref_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
    assert list(ref_map) == [agg12, p90_12, std_12]
    assert ref_map[agg12] == 6.5
    assert ref_map[p90_12] == 11.0
    assert math.isclose(ref_map[std_12], STD_12, rel_tol=1e-12)

    describe_where = MetricCompare(
        "kills",
        ">=",
        MetricBinary("+", MetricAggregate("avg", "kills"), MetricAggregate("std", "kills")),
    )
    assert describe_filter(describe_where) == "kills >= (avg(kills) + std(kills))"

    original_kills = [p.summary["kills"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(MetricCompare("kills", ">", MetricAggregate("median", "kills")))
        assert kept == (a,)
        kept = keep(MetricCompare("kills", ">=", MetricAggregate("p90", "kills")))
        assert kept == (a,)
        kept = keep(MetricCompare("free", ">=", MetricAggregate("median", "free")))
        assert kept == (a, c)
        kept = keep(abs_where)
        assert kept == (b,)
        kept = keep(MetricCompare("steps", ">", MetricAggregate("median", "steps")))
        assert kept == (b,)
        kept = keep(tail_where)
        assert kept == (b,)
        calls_total += 6
        agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
        assert agg_map[agg12] == 6.5 and agg_map[p90_12] == 11.0
        assert math.isclose(agg_map[std_12], STD_12, rel_tol=1e-12)
        assert describe_filter(describe_where) == "kills >= (avg(kills) + std(kills))"
        calls_total += 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * PURE_ROUNDS == 16000
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == original_kills == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5]
    assert len(stats12) == 12
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=8 (filter_by_metrics=6: median(kills), p90(kills), median(free), "
        f"abs(kills-median(kills)), median(steps), avg-std; compute_aggregates=1 on 12 points "
        f"with median/p90/std; describe_filter=1), "
        f"kept points per round=1+1+2+1+1+1=7, filter_by_metrics calls=12000, total calls=16000"
    )
    check_budget("quantile_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_quantile_lmkd()
    bench_quantile_memcg()
    bench_quantile_reports()
    bench_quantile_pure()
    if failures:
        print("BENCH FILTER_AGG_QUANTILE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_AGG_QUANTILE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
