#!/usr/bin/env python3
"""跨点加权聚合节点 MetricWeighted(name, metric, weight)（7.55）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.40 节（7.55，走查 HZ ~ ID）——`memcg_global_filter` 新增常量 `FILTER_WEIGHTED_FUNCS = ("wsum", "wavg")`
与 frozen 节点 `MetricWeighted(name, metric, weight)`：`wsum(metric, weight) = Σ(取值 × 权重)`、`wavg(metric, weight) =
Σ(取值 × 权重) / Σ 权重`，聚合基准是调用时的候选点集；权重非负且逐点为数值（指标名权重遇 `None` 报错、负权重报
`加权聚合 'wavg' 的权重不能为负，得到 -1.0`），`wavg` 的 Σ 权重为 0 报 `加权聚合 'wavg' 的权重之和为 0，无法求加权平均`；
`describe` 写 `wavg(kills, steps)` / `wsum((kills - reclaimed), steps)`。每项只在计时循环外构建一次网格 / 报告 / 合成点表与
参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter` 并断言结构不变量
（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- wgt_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` /
  `backpressure_steps [0, 0, 2, 2]`），`W1 = wavg(reclaimed_file_kb, backpressure_steps) = 3 200 / 4 = 800`、
  `wavg(reclaimed_file_kb - backpressure_steps, backpressure_steps) = 3 192 / 4 = 798`、
  `wavg(kills, backpressure_steps + 1) = 1 / 8 = 0.125`、`wsum(kills, kills) = 1`；300 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`reclaimed_file_kb >= wavg(reclaimed_file_kb, backpressure_steps)`（P2 / P3）/
  `wavg(reclaimed_file_kb - backpressure_steps, backpressure_steps) == 798`（全 4 点）/
  `kills >= wavg(kills, backpressure_steps + 1)`（仅 P0）/ `wsum(kills, kills) == 1`（全 4 点），每轮留 2+4+1+4 = 11 点；
- wgt_memcg：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、
  `free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`，`wavg(swapped_kb, throttled_steps) = 900 / 6 = 150`、
  `wavg(free_kb, throttled_steps) = 17 850 / 6 = 2 975`）与走查 P 6 点（`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`、
  `oom_kills_total [0, 0, 1, 1, 0, 0]`，`wavg(free_kb, oom_kills_total) = 6 925 / 2 = 3 462.5`）；250 轮 × 4 次
  `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `group.bg.swapped_kb >= wavg(group.bg.swapped_kb, group.bg.throttled_steps)`
  （O3 / O5）/ O `free_kb <= wavg(free_kb, group.bg.throttled_steps)`（O0 / O1 / O2 / O4）/
  P `free_kb >= wavg(free_kb, oom_kills_total)`（仅 P3）/ P `free_kb < wavg(free_kb, oom_kills_total)`（其余 5 点），
  每轮留 2+4+1+5 = 12 点；
- wgt_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、
  `compress_ms` 全 6.0，`wavg(peak_some, backpressure_steps) = 161 / 6`、`wavg(peak_some, compress_ms) = 672 / 24 = 28`）与
  走查 Q 12 行 `MemcgCostBenefitReport`（`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`、
  `compress_ms [0, 0, 0, 0, 0, 0, 0, 4.5, 0, 0, 0, 3.0]`，`wavg(total_reclaimed_kb, compress_ms) = 7 350 / 7.5 = 980`）；
  150 轮 × 4 次 `filter_grid`：CB `peak_some >= wavg(peak_some, backpressure_steps)`（行 2 / 3）/
  CB `wavg(peak_some, compress_ms) == 28`（全 4 行）/ Q `total_reclaimed_kb >= wavg(total_reclaimed_kb, compress_ms)`
  （行 6 / 7）/ Q `wavg(total_reclaimed_kb, compress_ms) == 980`（全 12 行），每轮留 2+4+2+12 = 20 行；
- wgt_pure：合成 3 点表（`kills [5, 8, 9]`、`reclaimed [3, 4, 3]`、`steps [2, 5, 2]`、`free [10, 3, 5]`，
  `wavg(kills, steps) = 68 / 9`、`wavg(reclaimed, free) = 57 / 18`、`wavg(steps, free) = 45 / 18 = 2.5`、`wavg(kills, 2) = 22 / 3`）
  + 合成 12 点表（`v = 1..12`）；2000 轮 × 11 次调用：5 次 `filter_by_metrics`（`kills > wavg(kills, steps)` → b / c、
  `reclaimed <= wavg(reclaimed, free)` → a / c、`steps >= wavg(steps, free)` → b、`kills >= wsum(kills, steps) / 9` → b / c、
  `kills >= wavg(kills, 2)` → b / c，每轮留 2+2+1+2+2 = 9 点）+ 1 次 `compute_aggregates`（12 点表上一次求出 4 个加权节点：
  `wavg(v * 2, v) = 50 / 3` / `wsum(v, v) = 650` / `wavg(v, 1) = 6.5` / `wsum(v + 1, v) = 728`）+ 1 次 `describe_filter`
  （`kills > wavg(kills, steps)`）+ 4 次 `filter_by_metrics`（12 点表上各求一个节点 `>= 0` → 全 12 点，每轮留 48 点），
  共 22 000 次调用。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_weighted_agg.py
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
    FILTER_WEIGHTED_FUNCS,
    MetricAggregate,
    MetricAll,
    MetricBinary,
    MetricCompare,
    MetricWeighted,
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
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
CR = "memcg.compress_ratio"

LMKD_TITLE = (
    "walkthrough D 2×2 grid: W1 = wavg(reclaimed_file_kb, backpressure_steps) = 3200 / 4 = 800, "
    "wavg(reclaimed_file_kb - backpressure_steps, backpressure_steps) = 3192 / 4 = 798"
)
MEMCG_TITLE = (
    "walkthrough O 6-point grid (wavg(swapped_kb, throttled_steps) = 900 / 6 = 150, "
    "wavg(free_kb, throttled_steps) = 17850 / 6 = 2975) + walkthrough P 6-point grid "
    "(wavg(free_kb, oom_kills_total) = 6925 / 2 = 3462.5)"
)
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport (wavg(peak_some, backpressure_steps) = 161 / 6, "
    "wavg(peak_some, compress_ms) = 672 / 24 = 28) + walkthrough Q 12-row MemcgCostBenefitReport "
    "(wavg(total_reclaimed_kb, compress_ms) = 7350 / 7.5 = 980)"
)
PURE_TITLE = (
    "synthetic 3-point table (kills [5, 8, 9] × reclaimed [3, 4, 3] × steps [2, 5, 2] × free [10, 3, 5]) + "
    "synthetic 12-point table (v = 1..12)"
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
# 夹具：走查 D / O / P / G / Q 与合成 3 点 / 12 点表（与 tests/test_filter_weighted_agg.py 同口径）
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


def _synth_points():
    rows = [
        ("a", {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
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


def bench_wgt_lmkd() -> None:
    """走查 D 2×2 网格 300 轮 × 4 次 `filter_grid`：`wavg` / `wsum` 作阈值与 `==` 断言。"""
    assert FILTER_WEIGHTED_FUNCS == ("wsum", "wavg")
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = res.points
    point_ids = _ids(res.points)

    W1 = MetricWeighted("wavg", "reclaimed_file_kb", "backpressure_steps")
    diff = MetricBinary("-", "reclaimed_file_kb", "backpressure_steps")
    plus1 = MetricBinary("+", "backpressure_steps", 1)
    w_ge_w1 = MetricCompare("reclaimed_file_kb", ">=", W1)
    w_diff_eq = MetricCompare(MetricWeighted("wavg", diff, "backpressure_steps"), "==", 798.0)
    w_kills_ge = MetricCompare("kills", ">=", MetricWeighted("wavg", "kills", plus1))
    w_ksum_eq = MetricCompare(MetricWeighted("wsum", "kills", "kills"), "==", 1.0)

    # 参照结果（计时外构建）
    ref1 = res.filter_grid(w_ge_w1)
    assert ref1 is not res and _ids(ref1.points) == (id(p2), id(p3))
    assert ref1.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ref1.values("reclaimed_file_kb") == [800, 800]
    ref2 = res.filter_grid(w_diff_eq)
    assert ref2 is not res and _ids(ref2.points) == point_ids
    assert ref2.values("backpressure_steps") == [0, 0, 2, 2]
    ref3 = res.filter_grid(w_kills_ge)
    assert _ids(ref3.points) == (id(p0),)
    assert ref3.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert ref3.values("first_kill_step") == [2]
    ref4 = res.filter_grid(w_ksum_eq)
    assert _ids(ref4.points) == point_ids
    assert ref4.values("kills") == [1, 0, 0, 0]
    assert describe_filter(w_ge_w1) == "reclaimed_file_kb >= wavg(reclaimed_file_kb, backpressure_steps)"

    exp23 = (id(p2), id(p3))
    exp0 = (id(p0),)
    axis_all = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    axis_top = {SOME: (6.0,), THRASH: (50.0, 300.0)}
    axis_p0 = {SOME: (40.0,), THRASH: (50.0,)}

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        got1 = res.filter_grid(w_ge_w1)
        assert got1 is not res and _ids(got1.points) == exp23
        assert got1.axis_values == axis_top and got1.values("reclaimed_file_kb") == [800, 800]
        kept_total += len(got1)
        got2 = res.filter_grid(w_diff_eq)
        assert got2 is not res and _ids(got2.points) == point_ids
        assert got2.values("backpressure_steps") == [0, 0, 2, 2]
        kept_total += len(got2)
        got3 = res.filter_grid(w_kills_ge)
        assert got3 is not res and _ids(got3.points) == exp0 and got3.axis_values == axis_p0
        assert got3.values("first_kill_step") == [2]
        kept_total += len(got3)
        got4 = res.filter_grid(w_ksum_eq)
        assert got4 is not res and _ids(got4.points) == point_ids
        assert got4.values("kills") == [1, 0, 0, 0]
        kept_total += len(got4)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (2 + 4 + 1 + 4) * LMKD_ROUNDS == 3300
    assert len(res) == 4
    assert _ids(res.points) == point_ids
    assert res.axis_values == axis_all
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (reclaimed_file_kb >= wavg(reclaimed_file_kb, backpressure_steps), "
        f"wavg(reclaimed_file_kb - backpressure_steps, backpressure_steps) == 798, "
        f"kills >= wavg(kills, backpressure_steps + 1), wsum(kills, kills) == 1), "
        f"kept points per round=2+4+1+4=11, total kept={kept_total}"
    )
    check_budget("wgt_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：走查 O / P 6 点网格（memcg_whatif.MemcgWhatIfResult.filter_grid）
# ---------------------------------------------------------------------------


def bench_wgt_memcg() -> None:
    """走查 O + 走查 P 各 6 点，250 轮 × 4 次 `filter_grid`：`wavg` 作阈值。"""
    res_o = _walk_o_grid()
    res_p = _walk_p_grid()
    assert len(res_o) == 6 and len(res_p) == 6
    assert res_o.axis_names == (BG_HIGH, ZRAM)
    assert res_p.axis_names == (APP_MAX, CR)
    assert res_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    o0, o1, o2, o3, o4, o5 = res_o.points
    p0, p1, p2, p3, p4, p5 = res_p.points
    o_ids = _ids(res_o.points)
    p_ids = _ids(res_p.points)

    THR = "group.bg.throttled_steps"
    w_o_swapped = MetricCompare(
        "group.bg.swapped_kb", ">=", MetricWeighted("wavg", "group.bg.swapped_kb", THR)
    )
    w_o_free_le = MetricCompare("free_kb", "<=", MetricWeighted("wavg", "free_kb", THR))
    W_p = MetricWeighted("wavg", "free_kb", "oom_kills_total")
    w_p_ge = MetricCompare("free_kb", ">=", W_p)
    w_p_lt = MetricCompare("free_kb", "<", W_p)

    # 参照结果（计时外构建）
    ref_o1 = res_o.filter_grid(w_o_swapped)
    assert ref_o1 is not res_o and _ids(ref_o1.points) == (id(o3), id(o5))
    assert ref_o1.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert ref_o1.values("group.bg.swapped_kb") == [900, 600]
    ref_o2 = res_o.filter_grid(w_o_free_le)
    assert ref_o2 is not res_o and _ids(ref_o2.points) == (id(o0), id(o1), id(o2), id(o4))
    assert ref_o2.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert ref_o2.values("free_kb") == [2_700, 2_700, 2_900, 2_900]
    ref_p1 = res_p.filter_grid(w_p_ge)
    assert ref_p1 is not res_p and _ids(ref_p1.points) == (id(p3),)
    assert ref_p1.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert ref_p1.values("free_kb") == [3_475]
    ref_p2 = res_p.filter_grid(w_p_lt)
    assert ref_p2 is not res_p and _ids(ref_p2.points) == (id(p0), id(p1), id(p2), id(p4), id(p5))
    assert ref_p2.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert ref_p2.values("free_kb") == [3_250, 3_375, 3_450, 3_250, 3_375]
    assert (
        describe_filter(w_p_ge) == "free_kb >= wavg(free_kb, oom_kills_total)"
    )

    exp_o1 = (id(o3), id(o5))
    exp_o2 = (id(o0), id(o1), id(o2), id(o4))
    exp_p1 = (id(p3),)
    exp_p2 = (id(p0), id(p1), id(p2), id(p4), id(p5))
    axis_o1 = {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    axis_o2 = {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    axis_p1 = {APP_MAX: (1_300,), CR: (4.0,)}
    axis_p2 = {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        got1 = res_o.filter_grid(w_o_swapped)
        assert got1 is not res_o and _ids(got1.points) == exp_o1 and got1.axis_values == axis_o1
        assert got1.values("group.bg.swapped_kb") == [900, 600]
        kept_total += len(got1)
        got2 = res_o.filter_grid(w_o_free_le)
        assert got2 is not res_o and _ids(got2.points) == exp_o2 and got2.axis_values == axis_o2
        assert got2.values("free_kb") == [2_700, 2_700, 2_900, 2_900]
        kept_total += len(got2)
        got3 = res_p.filter_grid(w_p_ge)
        assert got3 is not res_p and _ids(got3.points) == exp_p1 and got3.axis_values == axis_p1
        assert got3.values("free_kb") == [3_475]
        kept_total += len(got3)
        got4 = res_p.filter_grid(w_p_lt)
        assert got4 is not res_p and _ids(got4.points) == exp_p2 and got4.axis_values == axis_p2
        assert got4.values("free_kb") == [3_250, 3_375, 3_450, 3_250, 3_375]
        kept_total += len(got4)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (2 + 4 + 1 + 5) * MEMCG_ROUNDS == 3000
    assert len(res_o) == 6 and len(res_p) == 6
    assert _ids(res_o.points) == o_ids and _ids(res_p.points) == p_ids
    assert res_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O group.bg.swapped_kb >= wavg(group.bg.swapped_kb, group.bg.throttled_steps), "
        f"O free_kb <= wavg(free_kb, group.bg.throttled_steps), P free_kb >= wavg(free_kb, oom_kills_total), "
        f"P free_kb < wavg(free_kb, oom_kills_total)), kept points per round=2+4+1+5=12, total kept={kept_total}"
    )
    check_budget("wgt_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：走查 G 4 行 / 走查 Q 12 行报告（filter_grid）
# ---------------------------------------------------------------------------


def bench_wgt_reports() -> None:
    """走查 G 4 行 + 走查 Q 12 行，150 轮 × 4 次 `filter_grid`：`wavg` 作阈值与 `==` 断言。"""
    cb = _walk_g_report()
    mq = _walk_q_report()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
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

    w_cb_ge = MetricCompare(
        "peak_some", ">=", MetricWeighted("wavg", "peak_some", "backpressure_steps")
    )
    w_cb_avg = MetricCompare(MetricWeighted("wavg", "peak_some", "compress_ms"), "==", 28.0)
    w_q_ge = MetricCompare(
        "total_reclaimed_kb", ">=", MetricWeighted("wavg", "total_reclaimed_kb", "compress_ms")
    )
    w_q_avg = MetricCompare(MetricWeighted("wavg", "total_reclaimed_kb", "compress_ms"), "==", 980.0)

    # 参照结果（计时外构建）
    ref_a = cb.filter_grid(w_cb_ge)
    assert ref_a is not cb and _ids(ref_a.rows) == (id(r2), id(r3))
    assert _ids(ref_a.grid.points) == (id(g2), id(g3))
    assert ref_a.some_thresholds == (20.0,)
    assert ref_a.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ref_a.rows] == [30.0, 33.0]
    ref_b = cb.filter_grid(w_cb_avg)
    assert _ids(ref_b.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert ref_b.some_thresholds == (6.0, 20.0)
    assert [r.peak_some for r in ref_b.rows] == [23.0, 26.0, 30.0, 33.0]
    ref_c = mq.filter_grid(w_q_ge)
    assert ref_c is not mq and _ids(ref_c.rows) == (id(R[6]), id(R[7]))
    assert _ids(ref_c.grid.points) == (id(GP[6]), id(GP[7]))
    assert ref_c.high_kb == (1_000,)
    assert ref_c.zram_limit_kb == (1_000,)
    assert ref_c.compress_ms_per_mb == (0.0, 5.12)
    ref_d = mq.filter_grid(w_q_avg)
    assert _ids(ref_d.rows) == mq_row_ids
    assert _ids(ref_d.grid.points) == mq_point_ids
    assert ref_d.high_kb == (0, 1_000, 1_600)
    assert describe_filter(w_cb_ge) == "peak_some >= wavg(peak_some, backpressure_steps)"
    assert describe_filter(w_q_ge) == "total_reclaimed_kb >= wavg(total_reclaimed_kb, compress_ms)"

    exp_a = (id(r2), id(r3))
    exp_a_pts = (id(g2), id(g3))
    exp_b = (id(r0), id(r1), id(r2), id(r3))
    exp_b_pts = (id(g0), id(g1), id(g2), id(g3))
    exp_c = (id(R[6]), id(R[7]))
    exp_c_pts = (id(GP[6]), id(GP[7]))

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        got_a = cb.filter_grid(w_cb_ge)
        assert got_a is not cb and _ids(got_a.rows) == exp_a and _ids(got_a.grid.points) == exp_a_pts
        assert got_a.some_thresholds == (20.0,) and got_a.swap_cost_some_per_mb == (0.0, 2.56)
        kept_total += len(got_a)
        got_b = cb.filter_grid(w_cb_avg)
        assert got_b is not cb and _ids(got_b.rows) == exp_b and _ids(got_b.grid.points) == exp_b_pts
        assert got_b.some_thresholds == (6.0, 20.0)
        kept_total += len(got_b)
        got_c = mq.filter_grid(w_q_ge)
        assert got_c is not mq and _ids(got_c.rows) == exp_c and _ids(got_c.grid.points) == exp_c_pts
        assert got_c.high_kb == (1_000,) and got_c.zram_limit_kb == (1_000,)
        kept_total += len(got_c)
        got_d = mq.filter_grid(w_q_avg)
        assert got_d is not mq and _ids(got_d.rows) == mq_row_ids and _ids(got_d.grid.points) == mq_point_ids
        assert got_d.high_kb == (0, 1_000, 1_600)
        kept_total += len(got_d)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (2 + 4 + 2 + 12) * REPORT_ROUNDS == 3000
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
        f"calls per round=4 (CB peak_some >= wavg(peak_some, backpressure_steps), "
        f"CB wavg(peak_some, compress_ms) == 28, Q total_reclaimed_kb >= wavg(total_reclaimed_kb, compress_ms), "
        f"Q wavg(total_reclaimed_kb, compress_ms) == 980), "
        f"kept rows per round=2+4+2+12=20, total kept={kept_total}"
    )
    check_budget("wgt_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics / compute_aggregates / describe_filter
# ---------------------------------------------------------------------------


def bench_wgt_pure() -> None:
    """合成 3 点表 2000 轮 × 5 次 filter_by_metrics + 12 点表 compute_aggregates + describe_filter + 4 次 filter_by_metrics。"""
    points = _synth_points()
    a, b, c = points
    assert [p.summary["kills"] for p in points] == [5, 8, 9]
    assert [p.summary["reclaimed"] for p in points] == [3, 4, 3]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]

    stats12 = _stat_points(list(range(1, 13)))
    agg12_nodes = (
        MetricWeighted("wavg", MetricBinary("*", "v", 2), "v"),
        MetricWeighted("wsum", "v", "v"),
        MetricWeighted("wavg", "v", 1),
        MetricWeighted("wsum", MetricBinary("+", "v", 1), "v"),
    )
    agg12_expr = MetricAll(
        tuple(MetricCompare(node, ">=", 0) for node in agg12_nodes)
    )

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    def keep12(where):
        return filter_by_metrics(stats12, where, metric_getter=_synth_getter)

    # 参照结果（计时外构建）
    w_gt_avg = MetricCompare("kills", ">", MetricWeighted("wavg", "kills", "steps"))
    w_recl_le = MetricCompare(
        "reclaimed", "<=", MetricWeighted("wavg", "reclaimed", "free")
    )
    w_steps_ge = MetricCompare("steps", ">=", MetricWeighted("wavg", "steps", "free"))
    w_sum_div = MetricCompare(
        "kills", ">=", MetricBinary("/", MetricWeighted("wsum", "kills", "steps"), 9)
    )
    w_kills_const = MetricCompare("kills", ">=", MetricWeighted("wavg", "kills", 2))
    assert keep(w_gt_avg) == (b, c)
    assert keep(w_recl_le) == (a, c)
    assert keep(w_steps_ge) == (b,)
    assert keep(w_sum_div) == (b, c)
    assert keep(w_kills_const) == (b, c)

    ref_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
    assert list(ref_map) == list(agg12_nodes)
    assert ref_map[agg12_nodes[0]] == 50 / 3
    assert ref_map[agg12_nodes[1]] == 650.0
    assert ref_map[agg12_nodes[2]] == 6.5
    assert ref_map[agg12_nodes[3]] == 728.0

    w12 = tuple(MetricCompare(node, ">=", 0) for node in agg12_nodes)
    for where in w12:
        assert keep12(where) == tuple(stats12)

    describe_where = w_gt_avg
    assert describe_filter(describe_where) == "kills > wavg(kills, steps)"

    original_kills = [p.summary["kills"] for p in points]
    original_reclaimed = [p.summary["reclaimed"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]
    all12 = tuple(stats12)

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(w_gt_avg)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(w_recl_le)
        assert kept == (a, c)
        kept_total += len(kept)
        kept = keep(w_steps_ge)
        assert kept == (b,)
        kept_total += len(kept)
        kept = keep(w_sum_div)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(w_kills_const)
        assert kept == (b, c)
        kept_total += len(kept)
        calls_total += 5
        agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
        assert agg_map[agg12_nodes[0]] == 50 / 3
        assert agg_map[agg12_nodes[1]] == 650.0
        assert agg_map[agg12_nodes[2]] == 6.5
        assert agg_map[agg12_nodes[3]] == 728.0
        calls_total += 1
        assert describe_filter(describe_where) == "kills > wavg(kills, steps)"
        calls_total += 1
        for where in w12:
            assert keep12(where) == all12
            kept_total += 12
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 11 * PURE_ROUNDS == 22000
    assert kept_total == (2 + 2 + 1 + 2 + 2 + 48) * PURE_ROUNDS == 114000
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9]
    assert [p.summary["reclaimed"] for p in points] == original_reclaimed == [3, 4, 3]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5]
    assert len(stats12) == 12
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=11 (filter_by_metrics=5 on 3 points: kills > wavg(kills, steps), "
        f"reclaimed <= wavg(reclaimed, free), steps >= wavg(steps, free), "
        f"kills >= wsum(kills, steps) / 9, kills >= wavg(kills, 2); "
        f"compute_aggregates=1 on 12 points with 4 weighted nodes wavg(v * 2, v) / wsum(v, v) / "
        f"wavg(v, 1) / wsum(v + 1, v); describe_filter=1; filter_by_metrics=4 on 12 points "
        f"each node >= 0), kept points per round=2+2+1+2+2+48=57, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("wgt_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_wgt_lmkd()
    bench_wgt_memcg()
    bench_wgt_reports()
    bench_wgt_pure()
    if failures:
        print("BENCH FILTER_WEIGHTED_AGG FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_WEIGHTED_AGG ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
