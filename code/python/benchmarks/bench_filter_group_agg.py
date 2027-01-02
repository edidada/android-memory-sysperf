#!/usr/bin/env python3
"""按轴分组聚合节点 MetricGroupAggregate(name, axis, metric) / MetricGroupWeighted(name, axis, metric, weight)（7.56）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.41 节（7.56，走查 IE ~ II）——`memcg_global_filter` 新增常量 `FILTER_GROUP_AGG_FUNCS = ("min_by", "max_by",
"sum_by", "avg_by", "count_by", "median_by", "p90_by", "std_by", "p50_by", "p95_by", "std_s_by")` 与
`FILTER_GROUP_WEIGHTED_FUNCS = ("wsum_by", "wavg_by")`，两个 frozen 节点：候选点集按 `axis_getter(point, axis)` 分区
（默认 `point_axis` 读 `point.params[axis]`），每组用同名基础聚合 / 加权聚合口径（共用 `_reduce_aggregate` /
`_weighted_point_value`）求一个组值，逐点取值 = 所在组的组值（窗口聚合）；`compute_aggregates` 返回 `节点 → float` 或
`节点 → {轴取值: float}` 表，`_arith_value` / `_compare_matches` / `_call_value` / `_eval_node` 逐层透传 `axis_getter`；
`describe` 写 `avg_by(g, kills)` / `wavg_by(g, kills, steps)`。每项只在计时循环外构建一次网格 / 报告 / 合成点表与
参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter` 并断言结构不变量
（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- grp_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` /
  `backpressure_steps [0, 0, 2, 2]` / `first_kill_step [2, None, None, None]`）；300 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`kills >= avg_by(backpressure.some_threshold, kills)`（P0 / P2 / P3）/
  `reclaimed_file_kb >= avg_by(backpressure.some_threshold, reclaimed_file_kb)`（全 4 点：600 / 800）/
  `backpressure_steps >= sum_by(lmkd.thrashing_limit, backpressure_steps)`（P2 / P3）/
  `count_by(backpressure.some_threshold, first_kill_step) == 1`（P0 / P1），每轮留 3+4+2+2 = 11 点；
- grp_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250, 3 375,
  3 450, 3 475, 3 250, 3 375]`、`oom_kills_total [0, 0, 1, 1, 0, 0]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `free_kb >= avg_by(group.bg.high_kb, free_kb)`（O0 / O1 / O3 / O5）/ O `free_kb > avg_by(memcg.zram_limit_kb, free_kb)`
  （O2 ~ O5）/ P `free_kb >= avg_by(group.app.max_kb, free_kb)`（P1 / P3 / P5）/
  P `free_kb >= wavg_by(memcg.compress_ratio, free_kb, oom_kills_total)`（P2 / P3），每轮留 4+4+3+2 = 13 点；
- grp_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）；150 轮 × 4 次 `filter_grid`：
  CB `peak_some >= avg_by(backpressure.some_threshold, peak_some)`（行 1 / 3）/
  CB `peak_some >= max_by(swap_cost.swap_cost_some_per_mb, peak_some)`（行 2 / 3）/
  Q `total_reclaimed_kb > avg_by(group.bg.high_kb, total_reclaimed_kb)`（行 6 / 7 / 10 / 11）/
  Q `sum_by(memcg.zram_limit_kb, total_reclaimed_kb) == 3 800`（行 2 / 3 / 6 / 7 / 10 / 11），每轮留 2+2+4+6 = 14 行；
- grp_pure：合成 6 点表（组 `g`：X = a / b / e，Y = c / d / f；组 `h`：1 = a / c / e / f，2 = b / d，`kills [5, 8, 9, 4, 7, 2]`、
  `reclaimed [3, 4, 3, 0, 2, 5]`、`steps [2, 5, 2, 4, 1, 3]`、`free [10, 3, 5, 8, 6, 9]`）+ 合成 12 点表（`params {"i": i,
  "g": i % 4}`、`v = i + 1`）；2000 轮 × 11 次调用：5 次 `filter_by_metrics`（`kills > avg_by(g, kills)` → b / c / e、
  `kills <= avg_by(h, kills)` → a / d / f、`kills >= wavg_by(g, kills, steps)` → b / c、
  `reclaimed >= wavg_by(h, reclaimed, free)` → b / f、`sum_by(g, kills) >= 18` → a / b / e，每轮留 3+3+2+2+3 = 13 点）+
  1 次 `compute_aggregates`（12 点表上一次求出 4 个分组节点：`avg_by(g, v)` = `{0: 5.0, 1: 6.0, 2: 7.0, 3: 8.0}`、
  `sum_by(g, v)` = `{0: 15.0, 1: 18.0, 2: 21.0, 3: 24.0}`、`max_by(g, v)` = `{0: 9.0, 1: 10.0, 2: 11.0, 3: 12.0}`、
  `wavg_by(g, v, 2)` = 同 `avg_by(g, v)`）+ 1 次 `describe_filter`（`kills > avg_by(g, kills)`）+ 4 次 `filter_by_metrics`
  （12 点表上各求一个节点 `>= 0` → 全 12 点，每轮留 48 点），共 22 000 次调用。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_group_agg.py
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
    MetricCompare,
    MetricGroupAggregate,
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

LMKD_TITLE = (
    "walkthrough D 2×2 grid: avg_by(backpressure.some_threshold, kills) = {40: 0.5, 6: 0.0}, "
    "sum_by(lmkd.thrashing_limit, backpressure_steps) = {50: 2.0, 300: 2.0}"
)
MEMCG_TITLE = (
    "walkthrough O 6-point grid (avg_by(group.bg.high_kb, free_kb) = {0: 2700, 1000: 3125, 1600: 3050}) + "
    "walkthrough P 6-point grid (avg_by(group.app.max_kb, free_kb) = {0: 3312.5, 1300: 3462.5, 1600: 3312.5}, "
    "wavg_by(memcg.compress_ratio, free_kb, oom_kills_total) = {2.0: 3450, 4.0: 3475})"
)
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport (avg_by(some, peak_some) = {6: 24.5, 20: 31.5}, "
    "max_by(swap_cost, peak_some) = {0: 30, 2.56: 33}) + walkthrough Q 12-row MemcgCostBenefitReport "
    "(avg_by(high, total_reclaimed_kb) = {0: 0, 1000: 650, 1600: 500}, sum_by(zram, total_reclaimed_kb) = {0: 800, 1000: 3800})"
)
PURE_TITLE = (
    "synthetic 6-point table (groups g ∈ {X, Y}, h ∈ {1, 2}) + synthetic 12-point table (i = 0..11, g = i % 4, v = i + 1)"
)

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
# grp_lmkd：走查 D 2×2 网格
# ---------------------------------------------------------------------------


def bench_grp_lmkd() -> None:
    assert FILTER_GROUP_AGG_FUNCS[0] == "min_by" and FILTER_GROUP_AGG_FUNCS[-1] == "std_s_by"
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = _ids(pts)
    assert len(all_ids) == 4

    e_avg_k = MetricCompare("kills", ">=", _gba("avg_by", SOME, "kills"))
    e_avg_r = MetricCompare("reclaimed_file_kb", ">=", _gba("avg_by", SOME, "reclaimed_file_kb"))
    e_sum_b = MetricCompare("backpressure_steps", ">=", _gba("sum_by", THRASH, "backpressure_steps"))
    e_cnt = MetricCompare(_gba("count_by", SOME, "first_kill_step"), "==", 1)

    ref = res.filter_grid(e_avg_k)
    assert ref is not res and _ids(ref.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    assert ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _ids(res.filter_grid(e_avg_r).points) == all_ids
    assert _ids(res.filter_grid(e_sum_b).points) == (id(pts[2]), id(pts[3]))
    assert _ids(res.filter_grid(e_cnt).points) == (id(pts[0]), id(pts[1]))
    assert describe_filter(e_avg_k) == "kills >= avg_by(backpressure.some_threshold, kills)"

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        got = res.filter_grid(e_avg_k)
        assert got is not res and got is not ref
        assert _ids(got.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
        kept_total += len(got.points)
        got = res.filter_grid(e_avg_r)
        assert _ids(got.points) == all_ids
        kept_total += len(got.points)
        got = res.filter_grid(e_sum_b)
        assert _ids(got.points) == (id(pts[2]), id(pts[3]))
        kept_total += len(got.points)
        got = res.filter_grid(e_cnt)
        assert _ids(got.points) == (id(pts[0]), id(pts[1]))
        kept_total += len(got.points)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (3 + 4 + 2 + 2) * LMKD_ROUNDS == 3300
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filter_grid: kills >= avg_by(some, kills) → 3 pts, "
        f"reclaimed_file_kb >= avg_by(some, reclaimed_file_kb) → 4 pts, "
        f"backpressure_steps >= sum_by(thrashing_limit, backpressure_steps) → 2 pts, "
        f"count_by(some, first_kill_step) == 1 → 2 pts), "
        f"kept points per round=3+4+2+2=11, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("grp_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# grp_memcg：走查 O 6 点 + 走查 P 6 点
# ---------------------------------------------------------------------------


def bench_grp_memcg() -> None:
    assert FILTER_GROUP_WEIGHTED_FUNCS == ("wsum_by", "wavg_by")
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    o_ids = _ids(opt)
    e_o_high = MetricCompare("free_kb", ">=", _gba("avg_by", BG_HIGH, "free_kb"))
    e_o_zram = MetricCompare("free_kb", ">", _gba("avg_by", ZRAM, "free_kb"))
    ref_o = og.filter_grid(e_o_high)
    assert ref_o is not og and _ids(ref_o.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
    assert ref_o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert _ids(og.filter_grid(e_o_zram).points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))

    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    ppt = pg.points
    p_ids = _ids(ppt)
    e_p_max = MetricCompare("free_kb", ">=", _gba("avg_by", APP_MAX, "free_kb"))
    e_p_wavg = MetricCompare("free_kb", ">=", _gbw("wavg_by", CR, "free_kb", "oom_kills_total"))
    ref_p = pg.filter_grid(e_p_max)
    assert ref_p is not pg and _ids(ref_p.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
    assert ref_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (4.0,)}
    assert _ids(pg.filter_grid(e_p_wavg).points) == (id(ppt[2]), id(ppt[3]))

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        got = og.filter_grid(e_o_high)
        assert got is not og and got is not ref_o
        assert _ids(got.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
        kept_total += len(got.points)
        got = og.filter_grid(e_o_zram)
        assert _ids(got.points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
        kept_total += len(got.points)
        got = pg.filter_grid(e_p_max)
        assert got is not pg and got is not ref_p
        assert _ids(got.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
        kept_total += len(got.points)
        got = pg.filter_grid(e_p_wavg)
        assert _ids(got.points) == (id(ppt[2]), id(ppt[3]))
        kept_total += len(got.points)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (4 + 4 + 3 + 2) * MEMCG_ROUNDS == 3250
    assert len(og) == 6 and _ids(og.points) == o_ids
    assert len(pg) == 6 and _ids(pg.points) == p_ids
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filter_grid: O free_kb >= avg_by(high_kb, free_kb) → 4 pts, "
        f"O free_kb > avg_by(zram_limit_kb, free_kb) → 4 pts, "
        f"P free_kb >= avg_by(app.max_kb, free_kb) → 3 pts, "
        f"P free_kb >= wavg_by(compress_ratio, free_kb, oom_kills_total) → 2 pts), "
        f"kept points per round=4+4+3+2=13, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("grp_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# grp_reports：走查 G 4 行 CostBenefitReport + 走查 Q 12 行 MemcgCostBenefitReport
# ---------------------------------------------------------------------------


def bench_grp_reports() -> None:
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    cb_all = _ids(cb.rows)
    e_cb_avg = MetricCompare("peak_some", ">=", _gba("avg_by", SOME, "peak_some"))
    e_cb_max = MetricCompare("peak_some", ">=", _gba("max_by", SWAP_COST_CB, "peak_some"))
    ref_cb = cb.filter_grid(e_cb_avg)
    assert ref_cb is not cb and _ids(ref_cb.rows) == (id(r1), id(r3))
    assert _ids(ref_cb.grid.points) == (id(g1), id(g3))
    assert ref_cb.some_thresholds == (6.0, 20.0)
    assert ref_cb.swap_cost_some_per_mb == (2.56,)
    ref_cb2 = cb.filter_grid(e_cb_max)
    assert _ids(ref_cb2.rows) == (id(r2), id(r3))
    assert ref_cb2.some_thresholds == (20.0,)
    assert ref_cb2.swap_cost_some_per_mb == (0.0, 2.56)

    mq = _walk_q_report()
    assert len(mq) == 12
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points
    q_all = _ids(R)
    e_q_avg = MetricCompare("total_reclaimed_kb", ">", _gba("avg_by", BG_HIGH, "total_reclaimed_kb"))
    e_q_sum = MetricCompare(_gba("sum_by", ZRAM, "total_reclaimed_kb"), "==", 3_800.0)
    ref_q = mq.filter_grid(e_q_avg)
    assert ref_q is not mq
    assert _ids(ref_q.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(ref_q.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert ref_q.high_kb == (1_000, 1_600)
    assert ref_q.zram_limit_kb == (1_000,)
    assert ref_q.compress_ms_per_mb == (0.0, 5.12)
    ref_q2 = mq.filter_grid(e_q_sum)
    assert _ids(ref_q2.rows) == tuple(id(R[i]) for i in (2, 3, 6, 7, 10, 11))
    assert ref_q2.zram_limit_kb == (1_000,)
    assert describe_filter(e_q_sum) == "sum_by(memcg.zram_limit_kb, total_reclaimed_kb) == 3800.0"

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        got = cb.filter_grid(e_cb_avg)
        assert got is not cb and got is not ref_cb
        assert _ids(got.rows) == (id(r1), id(r3))
        kept_total += len(got.rows)
        got = cb.filter_grid(e_cb_max)
        assert _ids(got.rows) == (id(r2), id(r3))
        kept_total += len(got.rows)
        got = mq.filter_grid(e_q_avg)
        assert got is not mq and got is not ref_q
        assert _ids(got.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
        kept_total += len(got.rows)
        got = mq.filter_grid(e_q_sum)
        assert _ids(got.rows) == tuple(id(R[i]) for i in (2, 3, 6, 7, 10, 11))
        kept_total += len(got.rows)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (2 + 2 + 4 + 6) * REPORT_ROUNDS == 2100
    assert len(cb) == 4 and _ids(cb.rows) == cb_all
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert len(mq) == 12 and _ids(mq.rows) == q_all
    assert mq.high_kb == (0, 1_000, 1_600)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filter_grid: CB peak_some >= avg_by(some, peak_some) → 2 rows, "
        f"CB peak_some >= max_by(swap_cost, peak_some) → 2 rows, "
        f"Q total_reclaimed_kb > avg_by(high_kb, total_reclaimed_kb) → 4 rows, "
        f"Q sum_by(zram_limit_kb, total_reclaimed_kb) == 3800 → 6 rows), "
        f"kept rows per round=2+2+4+6=14, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("grp_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# grp_pure：合成 6 点表 + 12 点表
# ---------------------------------------------------------------------------


def bench_grp_pure() -> None:
    points = _group_points()
    a, b, c, d, e, f = points
    assert [p.summary["kills"] for p in points] == [5, 8, 9, 4, 7, 2]
    assert [p.summary["reclaimed"] for p in points] == [3, 4, 3, 0, 2, 5]
    assert [p.summary["steps"] for p in points] == [2, 5, 2, 4, 1, 3]
    assert [p.summary["free"] for p in points] == [10, 3, 5, 8, 6, 9]

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    def keep12(expr):
        return filter_by_metrics(stats12, expr, metric_getter=_synth_getter)

    e_gt_avg = MetricCompare("kills", ">", _gba("avg_by", "g", "kills"))
    e_le_avg = MetricCompare("kills", "<=", _gba("avg_by", "h", "kills"))
    e_ge_wavg = MetricCompare("kills", ">=", _gbw("wavg_by", "g", "kills", "steps"))
    e_recl_wavg = MetricCompare("reclaimed", ">=", _gbw("wavg_by", "h", "reclaimed", "free"))
    e_sum_ge = MetricCompare(_gba("sum_by", "g", "kills"), ">=", 18)
    assert keep(e_gt_avg) == (b, c, e)
    assert keep(e_le_avg) == (a, d, f)
    assert keep(e_ge_wavg) == (b, c)
    assert keep(e_recl_wavg) == (b, f)
    assert keep(e_sum_ge) == (a, b, e)

    stats12 = _group_stats12()
    nodes12 = [
        _gba("avg_by", "g", "v"),
        _gba("sum_by", "g", "v"),
        _gba("max_by", "g", "v"),
        _gbw("wavg_by", "g", "v", 2),
    ]
    agg12_expr = MetricAll(tuple(MetricCompare(node, ">=", 0) for node in nodes12))
    agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
    expected = {
        0: 5.0,
        1: 6.0,
        2: 7.0,
        3: 8.0,
    }
    assert agg_map[nodes12[0]] == expected
    assert agg_map[nodes12[1]] == {0: 15.0, 1: 18.0, 2: 21.0, 3: 24.0}
    assert agg_map[nodes12[2]] == {0: 9.0, 1: 10.0, 2: 11.0, 3: 12.0}
    assert agg_map[nodes12[3]] == expected

    w12 = [MetricCompare(node, ">=", 0) for node in nodes12]
    describe_where = e_gt_avg
    assert describe_filter(describe_where) == "kills > avg_by(g, kills)"

    original_kills = [p.summary["kills"] for p in points]
    original_reclaimed = [p.summary["reclaimed"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]
    all12 = tuple(stats12)

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(e_gt_avg)
        assert kept == (b, c, e)
        kept_total += len(kept)
        kept = keep(e_le_avg)
        assert kept == (a, d, f)
        kept_total += len(kept)
        kept = keep(e_ge_wavg)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(e_recl_wavg)
        assert kept == (b, f)
        kept_total += len(kept)
        kept = keep(e_sum_ge)
        assert kept == (a, b, e)
        kept_total += len(kept)
        calls_total += 5
        agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
        assert agg_map[nodes12[0]] == expected
        assert agg_map[nodes12[1]] == {0: 15.0, 1: 18.0, 2: 21.0, 3: 24.0}
        assert agg_map[nodes12[2]] == {0: 9.0, 1: 10.0, 2: 11.0, 3: 12.0}
        assert agg_map[nodes12[3]] == expected
        calls_total += 1
        assert describe_filter(describe_where) == "kills > avg_by(g, kills)"
        calls_total += 1
        for where in w12:
            assert keep12(where) == all12
            kept_total += 12
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 11 * PURE_ROUNDS == 22000
    assert kept_total == (3 + 3 + 2 + 2 + 3 + 48) * PURE_ROUNDS == 122000
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9, 4, 7, 2]
    assert [p.summary["reclaimed"] for p in points] == original_reclaimed == [3, 4, 3, 0, 2, 5]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2, 4, 1, 3]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5, 8, 6, 9]
    assert len(stats12) == 12
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=11 (filter_by_metrics=5 on 6 points: kills > avg_by(g, kills), "
        f"kills <= avg_by(h, kills), kills >= wavg_by(g, kills, steps), "
        f"reclaimed >= wavg_by(h, reclaimed, free), sum_by(g, kills) >= 18; "
        f"compute_aggregates=1 on 12 points with 4 group nodes avg_by(g, v) / sum_by(g, v) / "
        f"max_by(g, v) / wavg_by(g, v, 2); describe_filter=1; filter_by_metrics=4 on 12 points "
        f"each node >= 0), kept points per round=3+3+2+2+3+48=61, "
        f"total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("grp_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_grp_lmkd()
    bench_grp_memcg()
    bench_grp_reports()
    bench_grp_pure()
    if failures:
        print("BENCH FILTER_GROUP_AGG FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_GROUP_AGG ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
