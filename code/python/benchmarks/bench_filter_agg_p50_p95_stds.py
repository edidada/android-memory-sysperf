#!/usr/bin/env python3
"""过滤表达式跨点聚合的口径族补全（`p50` / `p95` / `std_s` + `nearest_rank_percentile`）微基准（7.52）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.37 节（7.52，走查 HO ~ HS）——`memcg_global_filter` 的 `FILTER_AGG_FUNCS` 由八个口径扩展为
十一个：`("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")`，`_aggregate_value`
追加 `p50` / `p95`（`_AGG_PERCENTILES` → 新增公开纯函数 `nearest_rank_percentile(numbers, q)`，`rank = (q * n + 99) // 100`）
与 `std_s`（样本标准差 `sqrt(Σ(x − mean)² / (n − 1))`，只有 1 个数值时报专属错），其余（构造 / 描述 / 归一 /
`compute_aggregates` 单趟去重 / 六个结果类 `filter_grid`）一行不改。每项只在计时循环外构建一次网格 / 报告 / 合成点表与
参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter` /
`nearest_rank_percentile` 并断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- stds_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`reclaimed_file_kb > p50(reclaimed_file_kb)`（P2 / P3，
  下中位数 600.0）/ `>= p95(reclaimed_file_kb)`（P2 / P3，n = 4 → rank 4 → 800.0）/ `kills > p50(kills)`（仅 P0，
  p50 = 0.0）/ `std_s(backpressure_steps) >= 1.15`（全 4 点，sqrt(4 / 3) ≈ 1.1547），每轮留 2+2+1+4 = 9 点；
- stds_memcg：走查 O 6 点（`throttled_steps [0, 0, 3, 1, 2, 0]`、`free_kb [2700, 2700, 2900, 3350, 2900, 3200]`）与
  走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`free_kb [3250, 3375, 3450, 3475, 3250, 3375]`）；
  250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `throttled_steps > p50`（O2 / O3 / O4，p50 = 0.0）/
  O `free_kb >= p95`（仅 O3，3350.0）/ P `oom_kills_total >= p95`（P2 / P3，1.0）/ P `free_kb >= avg + std_s`
  （仅 P3，3362.5 + sqrt(9187.5) ≈ 3458.35），每轮留 3+1+2+1 = 7 点；
- stds_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]`）与走查 Q 12 行
  `MemcgCostBenefitReport`（`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`、
  `compress_ms` 行 7 = 4.5 / 行 11 = 3.0 其余 0.0）；150 轮 × 4 次 `filter_grid`：CB `peak_some >= p50(peak_some)`
  （B / C / D，26.0）/ CB `peak_some >= p95(peak_some)`（D，33.0）/ Q `total_reclaimed_kb > p50`（行 6 / 7 / 10 / 11，
  200.0）/ Q `compress_ms >= p95`（仅行 7，4.5），每轮留 3+1+4+1 = 9 行；
- stds_pure：合成 3 点表（`kills [4, 0, 2.5]`、`steps [2, 5, 2]`、`free [10, 3, 5]`）+ 合成 12 点表（`v = 1..12`：
  p50 6.0 / p95 12.0 / std_s = sqrt(13) ≈ 3.6056）与 12 点序列上的 `nearest_rank_percentile`；2000 轮 × 11 次调用：
  5 次 `filter_by_metrics`（`kills >= p50(kills)` → a / c、`kills >= p95(kills)` → a、`free <= p50(free)` → b / c、
  `kills <= avg - std_s` → b、`abs(kills - p50(kills)) >= 1.5` → a / b，每轮留 2+1+2+1+2 = 8 点）+
  1 次 `compute_aggregates`（12 点表上 `p50(v)` / `p95(v)` / `std_s(v)` 一次求出）+ 1 次 `describe_filter`
  （`kills >= (p50(kills) + std_s(kills))`）+ 4 次 `nearest_rank_percentile`（12 点序列 q = 25 / 60 / 75 / 100 →
  3.0 / 8.0 / 9.0 / 12.0），共 22 000 次调用。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_agg_p50_p95_stds.py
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
    nearest_rank_percentile,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 filter_grid（走查 O + 走查 P 各 6 点）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 filter_grid（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 5 次 filter_by_metrics + compute_aggregates + describe + 4 次 nearest_rank_percentile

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
MEMCG_TITLE = "walkthrough O 6-point grid + walkthrough P 6-point grid (p50 / p95 / std_s)"
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport + walkthrough Q 12-row MemcgCostBenefitReport"
)
PURE_TITLE = (
    "synthetic 3-point table (kills [4, 0, 2.5] × steps [2, 5, 2] × free [10, 3, 5]) + "
    "synthetic 12-point table (v = 1..12) + nearest_rank_percentile"
)

STD_S_12 = math.sqrt(13.0)  # 1..12：平方和 143、除以 11 → sqrt(13)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _ids(items) -> tuple:
    return tuple(id(x) for x in items)


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q 与合成 3 点 / 12 点表（与 tests/test_filter_agg_p50_p95_stds.py 同口径）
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


def _lmkd_factory():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED
        )
    ]


LMKD_STEPS = [(0, 350), (1_000, 350)]


def _walk_d_grid():
    return run_grid(
        _lmkd_base(),
        _lmkd_factory,
        LMKD_STEPS,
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


def _n_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300)]


def _n_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


N_STEPS = [
    (0, [MemcgCharge(303, file_kb=300)]),
    (1_000, [MemcgCharge(301, anon_kb=500)]),
    (2_000, [MemcgCharge(301, anon_kb=500)]),
    (3_000, [MemcgCharge(301, anon_kb=100)]),
    (4_000, []),
]


def _n_config() -> MemcgConfig:
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def _walk_o_grid():
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], ZRAM: [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _walk_p_grid():
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        N_STEPS,
        {"group.app.max_kb": [0, 1_300, 1_600], CR: [2.0, 4.0]},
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


CB_STEPS = [(0, 350), (1_000, 350)]


def _walk_g_report():
    return run_cost_benefit_scan(
        _cb_scan_cfg(),
        lambda: [_cb_proc()],
        CB_STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _walk_q_report():
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members(),
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _synth_points():
    rows = [
        ("a", {"kills": 4, "steps": 2, "free": 10}),
        ("b", {"kills": 0, "steps": 5, "free": 3}),
        ("c", {"kills": 2.5, "steps": 2, "free": 5}),
    ]
    return [SimpleNamespace(name=n, params={"n": n}, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _stat_points(values, metric="v"):
    return [
        SimpleNamespace(name=f"p{i}", params={"i": i}, summary={metric: v})
        for i, v in enumerate(values)
    ]


# ---------------------------------------------------------------------------
# 第 1 项：走查 D 2×2 网格（lmkd_whatif.WhatIfResult.filter_grid）
# ---------------------------------------------------------------------------


def bench_stds_lmkd() -> None:
    """走查 D 2×2 网格 300 轮 × 4 次 `filter_grid`：`p50` / `p95` / `std_s`。"""
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = res.points
    point_ids = _ids(res.points)

    w_above_p50 = MetricCompare(
        "reclaimed_file_kb", ">", MetricAggregate("p50", "reclaimed_file_kb")
    )
    w_top_p95 = MetricCompare(
        "reclaimed_file_kb", ">=", MetricAggregate("p95", "reclaimed_file_kb")
    )
    w_kills_p50 = MetricCompare("kills", ">", MetricAggregate("p50", "kills"))
    w_bp_stds = MetricCompare(MetricAggregate("std_s", "backpressure_steps"), ">=", 1.15)

    # 参照结果（计时外构建）
    ref1 = res.filter_grid(w_above_p50)
    assert ref1 is not res and _ids(ref1.points) == (id(p2), id(p3))
    assert ref1.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    ref2 = res.filter_grid(w_top_p95)
    assert _ids(ref2.points) == (id(p2), id(p3))
    ref2b = res.filter_grid(MetricCompare(MetricAggregate("p95", "kills"), ">=", 0))
    assert _ids(ref2b.points) == point_ids
    ref3 = res.filter_grid(w_kills_p50)
    assert _ids(ref3.points) == (id(p0),)
    assert ref3.values("first_kill_step") == [2]
    ref4 = res.filter_grid(w_bp_stds)
    assert _ids(ref4.points) == (id(p0), id(p1), id(p2), id(p3))
    assert ref4.values("backpressure_steps") == [0, 0, 2, 2]

    exp12 = (id(p2), id(p3))
    exp3 = (id(p0),)
    exp4 = point_ids
    axis_all = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    axis_top = {SOME: (6.0,), THRASH: (50.0, 300.0)}
    axis_p0 = {SOME: (40.0,), THRASH: (50.0,)}

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        got1 = res.filter_grid(w_above_p50)
        assert got1 is not res and _ids(got1.points) == exp12
        assert got1.axis_values == axis_top and got1.values("reclaimed_file_kb") == [800, 800]
        kept_total += len(got1)
        got2 = res.filter_grid(w_top_p95)
        assert got2 is not res and _ids(got2.points) == exp12 and got2.axis_values == axis_top
        kept_total += len(got2)
        got3 = res.filter_grid(w_kills_p50)
        assert got3 is not res and _ids(got3.points) == exp3 and got3.axis_values == axis_p0
        assert got3.values("first_kill_step") == [2]
        kept_total += len(got3)
        got4 = res.filter_grid(w_bp_stds)
        assert got4 is not res and _ids(got4.points) == exp4 and got4.axis_values == axis_all
        assert got4.values("backpressure_steps") == [0, 0, 2, 2]
        kept_total += len(got4)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (2 + 2 + 1 + 4) * LMKD_ROUNDS == 2700
    assert len(res) == 4
    assert _ids(res.points) == point_ids
    assert res.axis_values == axis_all
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (reclaimed > p50=1, reclaimed >= p95=1, kills > p50=1, std_s(bp) >= 1.15=1), "
        f"kept points per round=2+2+1+4=9, total kept={kept_total}"
    )
    check_budget("stds_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：走查 O / P 6 点网格（memcg_whatif.MemcgWhatIfResult.filter_grid）
# ---------------------------------------------------------------------------


def bench_stds_memcg() -> None:
    """走查 O + 走查 P 各 6 点，250 轮 × 4 次 `filter_grid`：`p50` / `p95` / `std_s`。"""
    res_o = _walk_o_grid()
    res_p = _walk_p_grid()
    assert len(res_o) == 6 and len(res_p) == 6
    assert res_o.axis_names == (BG_HIGH, ZRAM)
    assert res_p.axis_names == (APP_MAX, CR)
    assert res_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    o0, o1, o2, o3, o4, o5 = res_o.points
    p0, p1, p2, p3, p4, p5 = res_p.points
    o_ids = _ids(res_o.points)
    p_ids = _ids(res_p.points)

    w_o_thr_p50 = MetricCompare(
        "group.bg.throttled_steps", ">", MetricAggregate("p50", "group.bg.throttled_steps")
    )
    w_o_free_p95 = MetricCompare("free_kb", ">=", MetricAggregate("p95", "free_kb"))
    w_p_oom_p95 = MetricCompare(
        "oom_kills_total", ">=", MetricAggregate("p95", "oom_kills_total")
    )
    w_p_tail = MetricCompare(
        "free_kb",
        ">=",
        MetricBinary("+", MetricAggregate("avg", "free_kb"), MetricAggregate("std_s", "free_kb")),
    )

    # 参照结果（计时外构建）
    ref_o1 = res_o.filter_grid(w_o_thr_p50)
    assert ref_o1 is not res_o and _ids(ref_o1.points) == (id(o2), id(o3), id(o4))
    assert ref_o1.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    ref_o2 = res_o.filter_grid(w_o_free_p95)
    assert _ids(ref_o2.points) == (id(o3),)
    assert ref_o2.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    ref_o3 = res_o.filter_grid(MetricCompare(MetricAggregate("std_s", "group.bg.throttled_steps"), ">=", 1.26))
    assert _ids(ref_o3.points) == o_ids
    ref_p1 = res_p.filter_grid(w_p_oom_p95)
    assert ref_p1 is not res_p and _ids(ref_p1.points) == (id(p2), id(p3))
    assert ref_p1.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    ref_p2 = res_p.filter_grid(w_p_tail)
    assert _ids(ref_p2.points) == (id(p3),)
    assert ref_p2.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}

    exp_o1 = (id(o2), id(o3), id(o4))
    exp_o2 = (id(o3),)
    exp_p1 = (id(p2), id(p3))
    exp_p2 = (id(p3),)
    axis_o1 = {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    axis_o2 = {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    axis_p1 = {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    axis_p2 = {APP_MAX: (1_300,), CR: (4.0,)}

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        got1 = res_o.filter_grid(w_o_thr_p50)
        assert got1 is not res_o and _ids(got1.points) == exp_o1 and got1.axis_values == axis_o1
        assert got1.values("group.bg.throttled_steps") == [3, 1, 2]
        kept_total += len(got1)
        got2 = res_o.filter_grid(w_o_free_p95)
        assert got2 is not res_o and _ids(got2.points) == exp_o2 and got2.axis_values == axis_o2
        assert got2.values("free_kb") == [3_350]
        kept_total += len(got2)
        got3 = res_p.filter_grid(w_p_oom_p95)
        assert got3 is not res_p and _ids(got3.points) == exp_p1 and got3.axis_values == axis_p1
        assert got3.values("oom_kills_total") == [1, 1]
        kept_total += len(got3)
        got4 = res_p.filter_grid(w_p_tail)
        assert got4 is not res_p and _ids(got4.points) == exp_p2 and got4.axis_values == axis_p2
        assert got4.values("free_kb") == [3_475]
        kept_total += len(got4)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (3 + 1 + 2 + 1) * MEMCG_ROUNDS == 1750
    assert len(res_o) == 6 and len(res_p) == 6
    assert _ids(res_o.points) == o_ids and _ids(res_p.points) == p_ids
    assert res_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O throttled > p50=1, O free >= p95=1, P oom_kills >= p95=1, P free >= avg + std_s=1), "
        f"kept points per round=3+1+2+1=7, total kept={kept_total}"
    )
    check_budget("stds_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：走查 G 4 行 / 走查 Q 12 行报告（filter_grid）
# ---------------------------------------------------------------------------


def bench_stds_reports() -> None:
    """走查 G 4 行 + 走查 Q 12 行，150 轮 × 4 次 `filter_grid`：`p50` / `p95`。"""
    cb = _walk_g_report()
    mq = _walk_q_report()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    R = mq.rows
    GP = mq.grid.points
    cb_row_ids = _ids(cb.rows)
    cb_point_ids = _ids(cb.grid.points)
    mq_row_ids = _ids(mq.rows)
    mq_point_ids = _ids(mq.grid.points)

    w_ge_p50 = MetricCompare("peak_some", ">=", MetricAggregate("p50", "peak_some"))
    w_ge_p95 = MetricCompare("peak_some", ">=", MetricAggregate("p95", "peak_some"))
    w_q_total_p50 = MetricCompare(
        "total_reclaimed_kb", ">", MetricAggregate("p50", "total_reclaimed_kb")
    )
    w_q_ms_p95 = MetricCompare("compress_ms", ">=", MetricAggregate("p95", "compress_ms"))

    # 参照结果（计时外构建）
    ref_a = cb.filter_grid(w_ge_p50)
    assert ref_a is not cb and _ids(ref_a.rows) == (id(r1), id(r2), id(r3))
    assert _ids(ref_a.grid.points) == (id(g1), id(g2), id(g3))
    assert ref_a.some_thresholds == (6.0, 20.0)
    assert ref_a.swap_cost_some_per_mb == (0.0, 2.56)
    ref_b = cb.filter_grid(w_ge_p95)
    assert _ids(ref_b.rows) == (id(r3),)
    assert ref_b.swap_cost_some_per_mb == (2.56,)
    ref_c = mq.filter_grid(w_q_total_p50)
    assert ref_c is not mq and _ids(ref_c.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(ref_c.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert ref_c.high_kb == (1_000, 1_600)
    ref_d = mq.filter_grid(w_q_ms_p95)
    assert _ids(ref_d.rows) == (id(R[7]),)
    assert _ids(ref_d.grid.points) == (id(GP[7]),)

    exp_a = (id(r1), id(r2), id(r3))
    exp_a_pts = (id(g1), id(g2), id(g3))
    exp_b = (id(r3),)
    exp_c = (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    exp_c_pts = (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    exp_d = (id(R[7]),)
    exp_d_pts = (id(GP[7]),)

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        got_a = cb.filter_grid(w_ge_p50)
        assert got_a is not cb and _ids(got_a.rows) == exp_a and _ids(got_a.grid.points) == exp_a_pts
        assert got_a.some_thresholds == (6.0, 20.0) and got_a.swap_cost_some_per_mb == (0.0, 2.56)
        kept_total += len(got_a)
        got_b = cb.filter_grid(w_ge_p95)
        assert got_b is not cb and _ids(got_b.rows) == exp_b
        assert got_b.some_thresholds == (20.0,) and got_b.swap_cost_some_per_mb == (2.56,)
        kept_total += len(got_b)
        got_c = mq.filter_grid(w_q_total_p50)
        assert got_c is not mq and _ids(got_c.rows) == exp_c and _ids(got_c.grid.points) == exp_c_pts
        assert got_c.high_kb == (1_000, 1_600) and got_c.zram_limit_kb == (1_000,)
        kept_total += len(got_c)
        got_d = mq.filter_grid(w_q_ms_p95)
        assert got_d is not mq and _ids(got_d.rows) == exp_d and _ids(got_d.grid.points) == exp_d_pts
        assert got_d.compress_ms_per_mb == (5.12,) and got_d.zram_limit_kb == (1_000,)
        kept_total += len(got_d)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (3 + 1 + 4 + 1) * REPORT_ROUNDS == 1350
    assert _ids(cb.rows) == cb_row_ids and _ids(cb.grid.points) == cb_point_ids
    assert _ids(mq.rows) == mq_row_ids and _ids(mq.grid.points) == mq_point_ids
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CB peak_some >= p50=1, CB peak_some >= p95=1, Q total_reclaimed > p50=1, Q compress_ms >= p95=1), "
        f"kept rows per round=3+1+4+1=9, total kept={kept_total}"
    )
    check_budget("stds_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics / compute_aggregates / describe_filter / nearest_rank_percentile
# ---------------------------------------------------------------------------


def bench_stds_pure() -> None:
    """合成 3 点表 2000 轮 × 5 次 filter_by_metrics + 12 点表 compute_aggregates + describe_filter + 4 次 nearest_rank_percentile。"""
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    points = _synth_points()
    a, b, c = points
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]

    stats12 = _stat_points(list(range(1, 13)))
    vec12 = [float(x) for x in range(1, 13)]
    p50_12 = MetricAggregate("p50", "v")
    p95_12 = MetricAggregate("p95", "v")
    stds_12 = MetricAggregate("std_s", "v")
    agg12_expr = MetricCompare(
        MetricBinary("+", p50_12, MetricBinary("+", p95_12, stds_12)),
        ">=",
        0,
    )
    assert describe_filter(agg12_expr) == "(p50(v) + (p95(v) + std_s(v))) >= 0"

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    # 参照结果（计时外构建）
    w_kills_p50 = MetricCompare("kills", ">=", MetricAggregate("p50", "kills"))
    w_kills_p95 = MetricCompare("kills", ">=", MetricAggregate("p95", "kills"))
    w_free_p50 = MetricCompare("free", "<=", MetricAggregate("p50", "free"))
    w_tail = MetricCompare(
        "kills",
        "<=",
        MetricBinary("-", MetricAggregate("avg", "kills"), MetricAggregate("std_s", "kills")),
    )
    w_abs = MetricCompare(
        MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("p50", "kills"))), ">=", 1.5
    )
    assert keep(w_kills_p50) == (a, c)
    assert keep(w_kills_p95) == (a,)
    assert keep(w_free_p50) == (b, c)
    assert keep(w_tail) == (b,)
    assert keep(w_abs) == (a, b)

    ref_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
    assert list(ref_map) == [p50_12, p95_12, stds_12]
    assert ref_map[p50_12] == 6.0
    assert ref_map[p95_12] == 12.0
    assert math.isclose(ref_map[stds_12], STD_S_12, rel_tol=1e-12)
    assert nearest_rank_percentile(vec12, 25) == 3.0
    assert nearest_rank_percentile(vec12, 60) == 8.0
    assert nearest_rank_percentile(vec12, 75) == 9.0
    assert nearest_rank_percentile(vec12, 100) == 12.0

    describe_where = MetricCompare(
        "kills",
        ">=",
        MetricBinary("+", MetricAggregate("p50", "kills"), MetricAggregate("std_s", "kills")),
    )
    assert describe_filter(describe_where) == "kills >= (p50(kills) + std_s(kills))"

    original_kills = [p.summary["kills"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(w_kills_p50)
        assert kept == (a, c)
        kept_total += len(kept)
        kept = keep(w_kills_p95)
        assert kept == (a,)
        kept_total += len(kept)
        kept = keep(w_free_p50)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(w_tail)
        assert kept == (b,)
        kept_total += len(kept)
        kept = keep(w_abs)
        assert kept == (a, b)
        kept_total += len(kept)
        calls_total += 5
        agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
        assert agg_map[p50_12] == 6.0 and agg_map[p95_12] == 12.0
        assert math.isclose(agg_map[stds_12], STD_S_12, rel_tol=1e-12)
        assert describe_filter(describe_where) == "kills >= (p50(kills) + std_s(kills))"
        calls_total += 2
        assert nearest_rank_percentile(vec12, 25) == 3.0
        assert nearest_rank_percentile(vec12, 60) == 8.0
        assert nearest_rank_percentile(vec12, 75) == 9.0
        assert nearest_rank_percentile(vec12, 100) == 12.0
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 11 * PURE_ROUNDS == 22000
    assert kept_total == (2 + 1 + 2 + 1 + 2) * PURE_ROUNDS == 16000
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == original_kills == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5]
    assert len(stats12) == 12
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=11 (filter_by_metrics=5: kills >= p50(kills), kills >= p95(kills), free <= p50(free), "
        f"kills <= avg - std_s, abs(kills - p50(kills)) >= 1.5; compute_aggregates=1 on 12 points with "
        f"p50/p95/std_s; describe_filter=1; nearest_rank_percentile=4 on 12 points q=25/60/75/100), "
        f"kept points per round=2+1+2+1+2=8, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("stds_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_stds_lmkd()
    bench_stds_memcg()
    bench_stds_reports()
    bench_stds_pure()
    if failures:
        print("BENCH FILTER_AGG_P50_P95_STDS FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_AGG_P50_P95_STDS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
