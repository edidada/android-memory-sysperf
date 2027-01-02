#!/usr/bin/env python3
"""按轴分组任意整数分位节点 MetricGroupQuantile(axis, metric, q)（7.57）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.42 节（7.57，走查 IJ ~ IN）——`memcg_global_filter` 新增 frozen 节点 `MetricGroupQuantile(axis, metric, q)`
（`quantile_by(axis, metric, q)`）：候选点集按 `axis_getter(point, axis)` 分区（默认 `point_axis` 读 `point.params[axis]`），
每组用 `_collect_operand_numbers` 取数值（指标名跳过 None、逐点表达式遇 None 报错），调用 `nearest_rank_percentile(numbers, q)`
求最近秩第 q 百分位，得到 `{组值: float}` 表；`compute_aggregates` / `_arith_value` / `describe` 与 `filter_grid` 逐层透传
`axis_getter`。每项只在计时循环外构建一次网格 / 报告 / 合成点表与参照结果，计时循环内只调用 `filter_grid` /
`filter_by_metrics` / `compute_aggregates` / `describe_filter` 并断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not`
参照、原对象不变）：
- gq_lmkd：走查 D 2×2 网格（4 点）；300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：
  `kills >= quantile_by(backpressure.some_threshold, kills, 90)`（P0 / P2 / P3）/
  `reclaimed_file_kb >= quantile_by(backpressure.some_threshold, reclaimed_file_kb, 50)`（全 4 点）/
  `backpressure_steps >= quantile_by(lmkd.thrashing_limit, backpressure_steps, 90)`（P2 / P3）/
  `kills > quantile_by(backpressure.some_threshold, kills, 50)`（仅 P0），每轮留 3+4+2+1 = 10 点；
- gq_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250, 3 375,
  3 450, 3 475, 3 250, 3 375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `free_kb >= quantile_by(group.bg.high_kb, free_kb, 90)`（O0 / O1 / O3 / O5）/
  O `free_kb >= quantile_by(memcg.zram_limit_kb, free_kb, 50)`（O2 ~ O5）/
  P `free_kb >= quantile_by(group.app.max_kb, free_kb, 90)`（P1 / P3 / P5）/
  P `free_kb > quantile_by(memcg.compress_ratio, free_kb, 50)`（P2 / P3），每轮留 4+4+3+2 = 13 点；
- gq_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`、`compress_ms` 行 7 = 4.5 / 行 11 = 3.0）；
  150 轮 × 4 次 `filter_grid`：CB `peak_some >= quantile_by(backpressure.some_threshold, peak_some, 90)`（行 1 / 3）/
  CB `peak_some > quantile_by(swap_cost.swap_cost_some_per_mb, peak_some, 50)`（行 2 / 3）/
  Q `total_reclaimed_kb > quantile_by(group.bg.high_kb, total_reclaimed_kb, 50)`（行 6 / 7 / 10 / 11）/
  Q `compress_ms > quantile_by(memcg.zram_limit_kb, compress_ms, 75)`（仅行 7），每轮留 2+2+4+1 = 9 行；
- gq_pure：合成 6 点表（组 g：X = a / b / e，Y = c / d / f；组 h：1 = a / c / e / f，2 = b / d）+ 合成 12 点表（`i = 0..11,
  g = i % 4, v = i + 1`）；2000 轮 × 11 次调用：5 次 `filter_by_metrics`（`kills > quantile_by(g, kills, 50)` → b / c、
  `kills >= quantile_by(h, kills, 90)` → b / c、`reclaimed >= quantile_by(g, reclaimed, 50)` → a / b / c / f、
  `kills - reclaimed >= quantile_by(g, kills - reclaimed, 50)` → b / c / d / e、`steps >= quantile_by(g, steps, 90)` → b / d，
  每轮留 2+2+4+4+2 = 14 点）+ 1 次 `compute_aggregates`（12 点表 4 个分组分位节点：`quantile_by(g, v, 50)` = `{0: 5, 1: 6,
  2: 7, 3: 8}`、`quantile_by(g, v, 90)` = `{0: 9, 1: 10, 2: 11, 3: 12}`、`quantile_by(g, v, 25)` = `{0: 1, 1: 2, 2: 3, 3: 4}`、
  `quantile_by(g, v * 2, 50)` = `{0: 10, 1: 12, 2: 14, 3: 16}`）+ 1 次 `describe_filter` + 4 次 `filter_by_metrics`（12 点表各
  节点 `>= 0` → 全 12 点），共 22 000 次调用、每轮留 14+48 = 62 点。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_group_quantile.py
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
    FILTER_GROUP_AGG_FUNCS,
    FILTER_GROUP_WEIGHTED_FUNCS,
    MetricAll,
    MetricBinary,
    MetricCompare,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeighted,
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
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 5 次 filter_by_metrics + compute_aggregates + describe + 4 次 filter_by_metrics(12 点)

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
# 夹具：走查 D / O / P / G / Q 与合成 6 点 / 12 点表（与 tests/test_filter_group_agg.py 同口径）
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
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _group_points():
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 4, "reclaimed": 0, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 7, "reclaimed": 2, "steps": 1, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 2, "reclaimed": 5, "steps": 3, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _group_stats12():
    return [
        SimpleNamespace(name=f"p{i}", params={"i": i, "g": i % 4}, summary={"v": i + 1})
        for i in range(12)
    ]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _gba(name, axis, metric):
    return MetricGroupAggregate(name, axis, metric)


def _gbw(name, axis, metric, weight):
    return MetricGroupWeighted(name, axis, metric, weight)

# ---------------------------------------------------------------------------
# 7.57：MetricGroupQuantile 基准标题（沿用上方预算 / 轮数 / 轴名常量）
# ---------------------------------------------------------------------------

LMKD_TITLE = (
    "walkthrough D 2×2 grid: quantile_by(backpressure.some_threshold, kills, 90) = {40: 1.0, 6: 0.0}, "
    "quantile_by(lmkd.thrashing_limit, backpressure_steps, 90) = {50: 2.0, 300: 2.0}"
)
MEMCG_TITLE = (
    "walkthrough O 6-point grid (quantile_by(group.bg.high_kb, free_kb, 50) = {0: 2700, 1000: 2900, 1600: 2900}) + "
    "walkthrough P 6-point grid (quantile_by(group.app.max_kb, free_kb, 90) = {0: 3375, 1300: 3475, 1600: 3375}, "
    "quantile_by(memcg.compress_ratio, free_kb, 50) = {2.0: 3250, 4.0: 3375})"
)
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport (quantile_by(some, peak_some, 90) = {6: 26, 20: 33}, "
    "quantile_by(swap_cost, peak_some, 50) = {0: 23, 2.56: 26}) + walkthrough Q 12-row MemcgCostBenefitReport "
    "(quantile_by(high, total_reclaimed_kb, 50) = {0: 0, 1000: 200, 1600: 200}, "
    "quantile_by(zram, compress_ms, 75) = {0: 0, 1000: 3})"
)
PURE_TITLE = (
    "synthetic 6-point table (groups g ∈ {X, Y}, h ∈ {1, 2}) + synthetic 12-point table (i = 0..11, g = i % 4, v = i + 1)"
)


def _gbq(axis: str, metric, q: int) -> MetricGroupQuantile:
    return MetricGroupQuantile(axis, metric, q)


def bench_gq_lmkd() -> None:
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    pts = res.points
    all_ids = _ids(pts)
    assert len(all_ids) == 4

    e_k90 = MetricCompare("kills", ">=", _gbq(SOME, "kills", 90))
    e_r50 = MetricCompare("reclaimed_file_kb", ">=", _gbq(SOME, "reclaimed_file_kb", 50))
    e_b90 = MetricCompare("backpressure_steps", ">=", _gbq(THRASH, "backpressure_steps", 90))
    e_k50 = MetricCompare("kills", ">", _gbq(SOME, "kills", 50))

    ref = res.filter_grid(e_k90)
    assert ref is not res and _ids(ref.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    assert ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _ids(res.filter_grid(e_r50).points) == all_ids
    assert _ids(res.filter_grid(e_b90).points) == (id(pts[2]), id(pts[3]))
    ref_k50 = res.filter_grid(e_k50)
    assert _ids(ref_k50.points) == (id(pts[0]),)
    assert ref_k50.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert describe_filter(e_k90) == "kills >= quantile_by(backpressure.some_threshold, kills, 90)"

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        got = res.filter_grid(e_k90)
        assert got is not res and got is not ref
        assert _ids(got.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
        kept_total += len(got.points)
        got = res.filter_grid(e_r50)
        assert _ids(got.points) == all_ids
        kept_total += len(got.points)
        got = res.filter_grid(e_b90)
        assert _ids(got.points) == (id(pts[2]), id(pts[3]))
        kept_total += len(got.points)
        got = res.filter_grid(e_k50)
        assert _ids(got.points) == (id(pts[0]),)
        assert got.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        kept_total += len(got.points)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (3 + 4 + 2 + 1) * LMKD_ROUNDS == 3000
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filter_grid: kills >= quantile_by(some, kills, 90) → 3 pts, "
        f"reclaimed_file_kb >= quantile_by(some, reclaimed_file_kb, 50) → 4 pts, "
        f"backpressure_steps >= quantile_by(thrashing_limit, backpressure_steps, 90) → 2 pts, "
        f"kills > quantile_by(some, kills, 50) → 1 pt), "
        f"kept points per round=3+4+2+1=10, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("gq_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_gq_memcg() -> None:
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = _ids(opt)
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    ppt = pg.points
    all_p = _ids(ppt)

    e_o_h90 = MetricCompare("free_kb", ">=", _gbq(BG_HIGH, "free_kb", 90))
    e_o_z50 = MetricCompare("free_kb", ">=", _gbq(ZRAM, "free_kb", 50))
    e_p_a90 = MetricCompare("free_kb", ">=", _gbq(APP_MAX, "free_kb", 90))
    e_p_c50 = MetricCompare("free_kb", ">", _gbq(CR, "free_kb", 50))

    ref = og.filter_grid(e_o_h90)
    assert ref is not og and _ids(ref.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
    assert _ids(og.filter_grid(e_o_z50).points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
    ref_p = pg.filter_grid(e_p_a90)
    assert ref_p is not pg and _ids(ref_p.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
    assert _ids(pg.filter_grid(e_p_c50).points) == (id(ppt[2]), id(ppt[3]))

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        got = og.filter_grid(e_o_h90)
        assert got is not og and got is not ref
        assert _ids(got.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
        kept_total += len(got.points)
        got = og.filter_grid(e_o_z50)
        assert _ids(got.points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
        kept_total += len(got.points)
        got = pg.filter_grid(e_p_a90)
        assert got is not pg and got is not ref_p
        assert _ids(got.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
        kept_total += len(got.points)
        got = pg.filter_grid(e_p_c50)
        assert _ids(got.points) == (id(ppt[2]), id(ppt[3]))
        kept_total += len(got.points)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (4 + 4 + 3 + 2) * MEMCG_ROUNDS == 3250
    assert len(og) == 6 and _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert len(pg) == 6 and _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (2 on O: free_kb >= quantile_by(high, free_kb, 90) → 4 pts, "
        f"free_kb >= quantile_by(zram, free_kb, 50) → 4 pts; 2 on P: "
        f"free_kb >= quantile_by(app_max, free_kb, 90) → 3 pts, "
        f"free_kb > quantile_by(compress_ratio, free_kb, 50) → 2 pts), "
        f"kept points per round=4+4+3+2=13, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("gq_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_gq_reports() -> None:
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    cr0, cr1, cr2, cr3 = cb.rows
    cg0, cg1, cg2, cg3 = cb.grid.points
    mq = _walk_q_report()
    assert len(mq) == 12
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points

    e_cb_s90 = MetricCompare("peak_some", ">=", _gbq(SOME, "peak_some", 90))
    e_cb_w50 = MetricCompare("peak_some", ">", _gbq(SWAP_COST_CB, "peak_some", 50))
    e_q_h50 = MetricCompare("total_reclaimed_kb", ">", _gbq(BG_HIGH, "total_reclaimed_kb", 50))
    e_q_c75 = MetricCompare("compress_ms", ">", _gbq(ZRAM, "compress_ms", 75))

    ref = cb.filter_grid(e_cb_s90)
    assert ref is not cb and _ids(ref.rows) == (id(cr1), id(cr3))
    assert _ids(ref.grid.points) == (id(cg1), id(cg3))
    assert _ids(cb.filter_grid(e_cb_w50).rows) == (id(cr2), id(cr3))
    ref_q = mq.filter_grid(e_q_h50)
    assert ref_q is not mq and _ids(ref_q.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    ref_c75 = mq.filter_grid(e_q_c75)
    assert _ids(ref_c75.rows) == (id(R[7]),)
    assert _ids(ref_c75.grid.points) == (id(GP[7]),)
    assert describe_filter(e_q_c75) == "compress_ms > quantile_by(memcg.zram_limit_kb, compress_ms, 75)"

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        got = cb.filter_grid(e_cb_s90)
        assert got is not cb and got is not ref
        assert _ids(got.rows) == (id(cr1), id(cr3))
        kept_total += len(got)
        got = cb.filter_grid(e_cb_w50)
        assert _ids(got.rows) == (id(cr2), id(cr3))
        kept_total += len(got)
        got = mq.filter_grid(e_q_h50)
        assert got is not mq and got is not ref_q
        assert _ids(got.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
        kept_total += len(got)
        got = mq.filter_grid(e_q_c75)
        assert _ids(got.rows) == (id(R[7]),)
        kept_total += len(got)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (2 + 2 + 4 + 1) * REPORT_ROUNDS == 1350
    assert len(cb) == 4 and _ids(cb.rows) == (id(cr0), id(cr1), id(cr2), id(cr3))
    assert _ids(cb.grid.points) == (id(cg0), id(cg1), id(cg2), id(cg3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert len(mq) == 12 and [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert mq.high_kb == (0, 1_000, 1_600)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CB peak_some >= quantile_by(some, peak_some, 90) → rows 1/3, "
        f"CB peak_some > quantile_by(swap_cost, peak_some, 50) → rows 2/3, "
        f"Q total_reclaimed_kb > quantile_by(high, total_reclaimed_kb, 50) → rows 6/7/10/11, "
        f"Q compress_ms > quantile_by(zram, compress_ms, 75) → row 7), "
        f"kept rows per round=2+2+4+1=9, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("gq_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_gq_pure() -> None:
    points = _group_points()
    a, b, c, d, e, f = points
    stats12 = _group_stats12()
    assert len(points) == 6 and len(stats12) == 12

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    def keep12(expr):
        return filter_by_metrics(stats12, expr, metric_getter=_synth_getter)

    e_gt50 = MetricCompare("kills", ">", _gbq("g", "kills", 50))
    e_h90 = MetricCompare("kills", ">=", _gbq("h", "kills", 90))
    e_rec50 = MetricCompare("reclaimed", ">=", _gbq("g", "reclaimed", 50))
    e_diff50 = MetricCompare(
        MetricBinary("-", "kills", "reclaimed"),
        ">=",
        _gbq("g", MetricBinary("-", "kills", "reclaimed"), 50),
    )
    e_steps90 = MetricCompare("steps", ">=", _gbq("g", "steps", 90))
    assert keep(e_gt50) == (b, c)
    assert keep(e_h90) == (b, c)
    assert keep(e_rec50) == (a, b, c, f)
    assert keep(e_diff50) == (b, c, d, e)
    assert keep(e_steps90) == (b, d)

    nodes12 = [
        _gbq("g", "v", 50),
        _gbq("g", "v", 90),
        _gbq("g", "v", 25),
        _gbq("g", MetricBinary("*", "v", 2), 50),
    ]
    agg12_expr = MetricAll(tuple(MetricCompare(node, ">=", 0) for node in nodes12))
    agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
    exp50 = {0: 5.0, 1: 6.0, 2: 7.0, 3: 8.0}
    exp90 = {0: 9.0, 1: 10.0, 2: 11.0, 3: 12.0}
    exp25 = {0: 1.0, 1: 2.0, 2: 3.0, 3: 4.0}
    exp2x = {0: 10.0, 1: 12.0, 2: 14.0, 3: 16.0}
    assert agg_map[nodes12[0]] == exp50
    assert agg_map[nodes12[1]] == exp90
    assert agg_map[nodes12[2]] == exp25
    assert agg_map[nodes12[3]] == exp2x

    w12 = [MetricCompare(node, ">=", 0) for node in nodes12]
    describe_where = e_gt50
    assert describe_filter(describe_where) == "kills > quantile_by(g, kills, 50)"

    original_kills = [p.summary["kills"] for p in points]
    original_reclaimed = [p.summary["reclaimed"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    all12 = tuple(stats12)

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(e_gt50)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(e_h90)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(e_rec50)
        assert kept == (a, b, c, f)
        kept_total += len(kept)
        kept = keep(e_diff50)
        assert kept == (b, c, d, e)
        kept_total += len(kept)
        kept = keep(e_steps90)
        assert kept == (b, d)
        kept_total += len(kept)
        calls_total += 5
        agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
        assert agg_map[nodes12[0]] == exp50
        assert agg_map[nodes12[1]] == exp90
        assert agg_map[nodes12[2]] == exp25
        assert agg_map[nodes12[3]] == exp2x
        calls_total += 1
        assert describe_filter(describe_where) == "kills > quantile_by(g, kills, 50)"
        calls_total += 1
        for where in w12:
            assert keep12(where) == all12
            kept_total += 12
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 11 * PURE_ROUNDS == 22000
    assert kept_total == (2 + 2 + 4 + 4 + 2 + 48) * PURE_ROUNDS == 124000
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9, 4, 7, 2]
    assert [p.summary["reclaimed"] for p in points] == original_reclaimed == [3, 4, 3, 0, 2, 5]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2, 4, 1, 3]
    assert len(stats12) == 12
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=11 (filter_by_metrics=5 on 6 points: kills > quantile_by(g, kills, 50), "
        f"kills >= quantile_by(h, kills, 90), reclaimed >= quantile_by(g, reclaimed, 50), "
        f"kills - reclaimed >= quantile_by(g, kills - reclaimed, 50), steps >= quantile_by(g, steps, 90); "
        f"compute_aggregates=1 on 12 points with 4 quantile_by nodes; describe_filter=1; "
        f"filter_by_metrics=4 on 12 points each node >= 0), kept points per round=2+2+4+4+2+48=62, "
        f"total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("gq_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_gq_lmkd()
    bench_gq_memcg()
    bench_gq_reports()
    bench_gq_pure()
    if failures:
        print("BENCH FILTER_GROUP_QUANTILE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_GROUP_QUANTILE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
