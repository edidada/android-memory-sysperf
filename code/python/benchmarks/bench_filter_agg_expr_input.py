#!/usr/bin/env python3
"""聚合输入放宽为逐点算术表达式（7.54）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.39 节（7.54，走查 HU ~ HY）——`memcg_global_filter` 的 `MetricAggregate(name, metric)` /
`MetricQuantile(metric, q)` 的 `metric` 由「非空指标名」放宽为「指标名或逐点算术表达式（`MetricBinary` / `MetricCall` /
`MetricNeg`）」：表达式里再嵌聚合被拒（`聚合函数的输入不能再嵌套聚合函数，得到 ...`）、`count` 只接受指标名
（`聚合函数 'count' 只接受指标名，不支持表达式输入，得到 ...`）；求值新增 `_collect_operand_numbers`（`str` 走
`_collect_numbers` 跳过 `None`，表达式逐点走 `_arith_value` 不跳过 `None`），空数值集 / 单数值文案的主语由
`_aggregate_subject` 给出（指标名仍是 `指标 'x'`，表达式是 `表达式 (kills - reclaimed)`）；`describe` 写
`avg((kills - reclaimed))` / `quantile((kills - reclaimed), 50)`。每项只在计时循环外构建一次网格 / 报告 / 合成点表与参照结果，
计时循环内只调用 `filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter` 并断言结构不变量
（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- expr_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` /
  `backpressure_steps [0, 0, 2, 2]`），`F = reclaimed_file_kb - backpressure_steps * 50 = [600, 600, 700, 700]`；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`F >= avg(F)`（P2 / P3）/ `F > quantile(F, 50)`（P2 / P3）/
  `kills > avg(kills)`（仅 P0，旧指标名路径）/ `F == max(F)`（P2 / P3），每轮留 2+2+1+2 = 7 点；
- expr_memcg：走查 O 6 点（`throttled_steps [0, 0, 3, 1, 2, 0]`、`swapped_kb [0, 0, 0, 900, 0, 600]`、
  `F_o = throttled_steps * 10 + swapped_kb / 100 = [0, 0, 30, 19, 20, 6]`）与走查 P 6 点（`free_kb [3250, 3375, 3450, 3475,
  3250, 3375]`、`F_p = free_kb - 3250 = [0, 125, 200, 225, 0, 125]`）；250 轮 × 4 次
  `memcg_whatif.MemcgWhatIfResult.filter_grid`：O `F_o >= avg(F_o)`（O2 / O3 / O4）/ O `F_o >= quantile(F_o, 75)`（O2 / O4）/
  P `F_p >= avg(F_p)`（P1 / P2 / P3 / P5）/ P `F_p > median(F_p)`（P2 / P3），每轮留 3+2+4+2 = 11 点；
- expr_reports：走查 G 4 行 `CostBenefitReport`（`G = peak_some - backpressure_steps * 5 = [13, 16, 25, 28]`）与走查 Q
  12 行 `MemcgCostBenefitReport`（`Q = compress_ms * 2 + total_reclaimed_kb / 100 = [0, 0, 0, 0, 2, 2, 11, 20, 2, 2, 8, 14]`）；
  150 轮 × 4 次 `filter_grid`：CB `G >= avg(G)`（C / D）/ CB `G == max(G)`（仅 D）/ Q `Q >= avg(Q)`（行 6 / 7 / 10 / 11）/
  Q `Q >= quantile(Q, 90)`（行 7 / 11），每轮留 2+1+4+2 = 9 行；
- expr_pure：合成 3 点表（`kills [5, 8, 9]`、`reclaimed [3, 4, 3]`、`steps [2, 5, 2]`、`free [10, 3, 5]`，
  `F = kills - reclaimed = [2, 4, 6]`）+ 合成 12 点表（`v = 1..12`）；2000 轮 × 11 次调用：5 次 `filter_by_metrics`
  （`F >= avg(F)` → b / c、`F > quantile(F, 50)` → c、`abs(F - avg(F)) == 2` → a / c、`kills + reclaimed >= 12` → b / c、
  `round(std_s(kills + reclaimed)) == 2` → a / b / c，每轮留 2+1+2+2+3 = 10 点）+ 1 次 `compute_aggregates`
  （12 点表上一次求出 4 个表达式输入的聚合：`sum(v * 2) = 156` / `avg(v + 1) = 7.5` / `quantile(v * 2, 75) = 18` /
  `std_s(v + 1) = sqrt(13)`）+ 1 次 `describe_filter`（`F >= avg(F)`）+ 4 次 `filter_by_metrics`（12 点表上各求一个节点
  `>= 0` → 全 12 点，每轮留 48 点），共 22 000 次调用。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_agg_expr_input.py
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
    MetricAll,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricQuantile,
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
    "walkthrough D 2×2 grid: F = reclaimed_file_kb - backpressure_steps * 50 = [600, 600, 700, 700]"
)
MEMCG_TITLE = (
    "walkthrough O 6-point grid (F_o = throttled_steps * 10 + swapped_kb / 100) + "
    "walkthrough P 6-point grid (F_p = free_kb - 3250)"
)
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport (G = peak_some - backpressure_steps * 5) + "
    "walkthrough Q 12-row MemcgCostBenefitReport (Q = compress_ms * 2 + total_reclaimed_kb / 100)"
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
# 夹具：走查 D / O / P / G / Q 与合成 3 点 / 12 点表（与 tests/test_filter_agg_expr_input.py 同口径）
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


def bench_expr_lmkd() -> None:
    """走查 D 2×2 网格 300 轮 × 4 次 `filter_grid`：`F = reclaimed_file_kb - backpressure_steps * 50` 上的 avg / q50 / max。"""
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

    F = MetricBinary("-", "reclaimed_file_kb", MetricBinary("*", "backpressure_steps", 50))
    w_ge_avg = MetricCompare(F, ">=", MetricAggregate("avg", F))
    w_gt_q50 = MetricCompare(F, ">", MetricQuantile(F, 50))
    w_kills_gt_avg = MetricCompare("kills", ">", MetricAggregate("avg", "kills"))
    w_eq_max = MetricCompare(F, "==", MetricAggregate("max", F))

    # 参照结果（计时外构建）
    ref1 = res.filter_grid(w_ge_avg)
    assert ref1 is not res and _ids(ref1.points) == (id(p2), id(p3))
    assert ref1.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ref1.values("reclaimed_file_kb") == [800, 800]
    ref2 = res.filter_grid(w_gt_q50)
    assert ref2 is not res and _ids(ref2.points) == (id(p2), id(p3))
    assert ref2.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    ref3 = res.filter_grid(w_kills_gt_avg)
    assert _ids(ref3.points) == (id(p0),)
    assert ref3.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert ref3.values("first_kill_step") == [2]
    ref4 = res.filter_grid(w_eq_max)
    assert _ids(ref4.points) == (id(p2), id(p3))
    assert ref4.values("backpressure_steps") == [2, 2]
    assert (
        describe_filter(w_ge_avg)
        == "(reclaimed_file_kb - (backpressure_steps * 50)) >= "
        "avg((reclaimed_file_kb - (backpressure_steps * 50)))"
    )
    # 与「指标名路径」等价写法对照：F >= 650 ⇔ reclaimed >= 650（avg(F) = 650.0）
    ref_eq = res.filter_grid(MetricCompare("reclaimed_file_kb", ">=", 650))
    assert _ids(ref_eq.points) == _ids(ref1.points)

    exp23 = (id(p2), id(p3))
    exp0 = (id(p0),)
    axis_all = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    axis_top = {SOME: (6.0,), THRASH: (50.0, 300.0)}
    axis_p0 = {SOME: (40.0,), THRASH: (50.0,)}

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        got1 = res.filter_grid(w_ge_avg)
        assert got1 is not res and _ids(got1.points) == exp23
        assert got1.axis_values == axis_top and got1.values("reclaimed_file_kb") == [800, 800]
        kept_total += len(got1)
        got2 = res.filter_grid(w_gt_q50)
        assert got2 is not res and _ids(got2.points) == exp23 and got2.axis_values == axis_top
        kept_total += len(got2)
        got3 = res.filter_grid(w_kills_gt_avg)
        assert got3 is not res and _ids(got3.points) == exp0 and got3.axis_values == axis_p0
        assert got3.values("first_kill_step") == [2]
        kept_total += len(got3)
        got4 = res.filter_grid(w_eq_max)
        assert got4 is not res and _ids(got4.points) == exp23
        assert got4.values("backpressure_steps") == [2, 2]
        kept_total += len(got4)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (2 + 2 + 1 + 2) * LMKD_ROUNDS == 2100
    assert len(res) == 4
    assert _ids(res.points) == point_ids
    assert res.axis_values == axis_all
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (F >= avg(F), F > quantile(F, 50), kills > avg(kills), F == max(F)), "
        f"kept points per round=2+2+1+2=7, total kept={kept_total}"
    )
    check_budget("expr_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：走查 O / P 6 点网格（memcg_whatif.MemcgWhatIfResult.filter_grid）
# ---------------------------------------------------------------------------


def bench_expr_memcg() -> None:
    """走查 O + 走查 P 各 6 点，250 轮 × 4 次 `filter_grid`：逐点表达式上的 avg / q75 / median。"""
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

    F_o = MetricBinary(
        "+",
        MetricBinary("*", "group.bg.throttled_steps", 10),
        MetricBinary("/", "group.bg.swapped_kb", 100),
    )
    F_p = MetricBinary("-", "free_kb", 3_250)
    w_o_avg = MetricCompare(F_o, ">=", MetricAggregate("avg", F_o))
    w_o_q75 = MetricCompare(F_o, ">=", MetricQuantile(F_o, 75))
    w_p_avg = MetricCompare(F_p, ">=", MetricAggregate("avg", F_p))
    w_p_median = MetricCompare(F_p, ">", MetricAggregate("median", F_p))

    # 参照结果（计时外构建）
    ref_o1 = res_o.filter_grid(w_o_avg)
    assert ref_o1 is not res_o and _ids(ref_o1.points) == (id(o2), id(o3), id(o4))
    assert ref_o1.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert ref_o1.values("free_kb") == [2_900, 3_350, 2_900]
    ref_o2 = res_o.filter_grid(w_o_q75)
    assert _ids(ref_o2.points) == (id(o2), id(o4))
    assert ref_o2.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert ref_o2.values("free_kb") == [2_900, 2_900]
    ref_p1 = res_p.filter_grid(w_p_avg)
    assert ref_p1 is not res_p and _ids(ref_p1.points) == (id(p1), id(p2), id(p3), id(p5))
    assert ref_p1.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert ref_p1.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    ref_p2 = res_p.filter_grid(w_p_median)
    assert _ids(ref_p2.points) == (id(p2), id(p3))
    assert ref_p2.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert ref_p2.values("free_kb") == [3_450, 3_475]
    assert (
        describe_filter(w_o_avg)
        == "((group.bg.throttled_steps * 10) + (group.bg.swapped_kb / 100)) >= "
        "avg(((group.bg.throttled_steps * 10) + (group.bg.swapped_kb / 100)))"
    )

    exp_o1 = (id(o2), id(o3), id(o4))
    exp_o2 = (id(o2), id(o4))
    exp_p1 = (id(p1), id(p2), id(p3), id(p5))
    exp_p2 = (id(p2), id(p3))
    axis_o1 = {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    axis_o2 = {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    axis_p1 = {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    axis_p2 = {APP_MAX: (1_300,), CR: (2.0, 4.0)}

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        got1 = res_o.filter_grid(w_o_avg)
        assert got1 is not res_o and _ids(got1.points) == exp_o1 and got1.axis_values == axis_o1
        assert got1.values("free_kb") == [2_900, 3_350, 2_900]
        kept_total += len(got1)
        got2 = res_o.filter_grid(w_o_q75)
        assert got2 is not res_o and _ids(got2.points) == exp_o2 and got2.axis_values == axis_o2
        assert got2.values("free_kb") == [2_900, 2_900]
        kept_total += len(got2)
        got3 = res_p.filter_grid(w_p_avg)
        assert got3 is not res_p and _ids(got3.points) == exp_p1 and got3.axis_values == axis_p1
        assert got3.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
        kept_total += len(got3)
        got4 = res_p.filter_grid(w_p_median)
        assert got4 is not res_p and _ids(got4.points) == exp_p2 and got4.axis_values == axis_p2
        assert got4.values("free_kb") == [3_450, 3_475]
        kept_total += len(got4)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (3 + 2 + 4 + 2) * MEMCG_ROUNDS == 2750
    assert len(res_o) == 6 and len(res_p) == 6
    assert _ids(res_o.points) == o_ids and _ids(res_p.points) == p_ids
    assert res_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O F_o >= avg(F_o), O F_o >= quantile(F_o, 75), P F_p >= avg(F_p), "
        f"P F_p > median(F_p)), kept points per round=3+2+4+2=11, total kept={kept_total}"
    )
    check_budget("expr_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：走查 G 4 行 / 走查 Q 12 行报告（filter_grid）
# ---------------------------------------------------------------------------


def bench_expr_reports() -> None:
    """走查 G 4 行 + 走查 Q 12 行，150 轮 × 4 次 `filter_grid`：逐点表达式上的 avg / max / q90。"""
    cb = _walk_g_report()
    mq = _walk_q_report()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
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

    G = MetricBinary("-", "peak_some", MetricBinary("*", "backpressure_steps", 5))
    Q = MetricBinary(
        "+",
        MetricBinary("*", "compress_ms", 2),
        MetricBinary("/", "total_reclaimed_kb", 100),
    )
    w_cb_avg = MetricCompare(G, ">=", MetricAggregate("avg", G))
    w_cb_max = MetricCompare(G, "==", MetricAggregate("max", G))
    w_q_avg = MetricCompare(Q, ">=", MetricAggregate("avg", Q))
    w_q_q90 = MetricCompare(Q, ">=", MetricQuantile(Q, 90))

    # 参照结果（计时外构建）
    ref_a = cb.filter_grid(w_cb_avg)
    assert ref_a is not cb and _ids(ref_a.rows) == (id(r2), id(r3))
    assert _ids(ref_a.grid.points) == (id(g2), id(g3))
    assert ref_a.some_thresholds == (20.0,)
    assert ref_a.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ref_a.rows] == [30.0, 33.0]
    ref_b = cb.filter_grid(w_cb_max)
    assert _ids(ref_b.rows) == (id(r3),)
    assert ref_b.some_thresholds == (20.0,)
    assert ref_b.swap_cost_some_per_mb == (2.56,)
    ref_c = mq.filter_grid(w_q_avg)
    assert ref_c is not mq and _ids(ref_c.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(ref_c.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert ref_c.high_kb == (1_000, 1_600)
    assert ref_c.zram_limit_kb == (1_000,)
    ref_d = mq.filter_grid(w_q_q90)
    assert _ids(ref_d.rows) == (id(R[7]), id(R[11]))
    assert _ids(ref_d.grid.points) == (id(GP[7]), id(GP[11]))
    assert ref_d.high_kb == (1_000, 1_600)
    assert ref_d.compress_ms_per_mb == (5.12,)
    assert (
        describe_filter(w_q_avg)
        == "((compress_ms * 2) + (total_reclaimed_kb / 100)) >= "
        "avg(((compress_ms * 2) + (total_reclaimed_kb / 100)))"
    )

    exp_a = (id(r2), id(r3))
    exp_a_pts = (id(g2), id(g3))
    exp_b = (id(r3),)
    exp_c = (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    exp_c_pts = (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    exp_d = (id(R[7]), id(R[11]))
    exp_d_pts = (id(GP[7]), id(GP[11]))

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        got_a = cb.filter_grid(w_cb_avg)
        assert got_a is not cb and _ids(got_a.rows) == exp_a and _ids(got_a.grid.points) == exp_a_pts
        assert got_a.some_thresholds == (20.0,) and got_a.swap_cost_some_per_mb == (0.0, 2.56)
        kept_total += len(got_a)
        got_b = cb.filter_grid(w_cb_max)
        assert got_b is not cb and _ids(got_b.rows) == exp_b
        assert got_b.some_thresholds == (20.0,) and got_b.swap_cost_some_per_mb == (2.56,)
        kept_total += len(got_b)
        got_c = mq.filter_grid(w_q_avg)
        assert got_c is not mq and _ids(got_c.rows) == exp_c and _ids(got_c.grid.points) == exp_c_pts
        assert got_c.high_kb == (1_000, 1_600) and got_c.zram_limit_kb == (1_000,)
        kept_total += len(got_c)
        got_d = mq.filter_grid(w_q_q90)
        assert got_d is not mq and _ids(got_d.rows) == exp_d and _ids(got_d.grid.points) == exp_d_pts
        assert got_d.high_kb == (1_000, 1_600) and got_d.compress_ms_per_mb == (5.12,)
        kept_total += len(got_d)
        calls_total += 4
    elapsed = (time.perf_counter() - start) * 1000.0

    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (2 + 1 + 4 + 2) * REPORT_ROUNDS == 1350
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
        f"calls per round=4 (CB G >= avg(G), CB G == max(G), Q Q >= avg(Q), Q Q >= quantile(Q, 90)), "
        f"kept rows per round=2+1+4+2=9, total kept={kept_total}"
    )
    check_budget("expr_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics / compute_aggregates / describe_filter
# ---------------------------------------------------------------------------


def bench_expr_pure() -> None:
    """合成 3 点表 2000 轮 × 5 次 filter_by_metrics + 12 点表 compute_aggregates + describe_filter + 4 次 filter_by_metrics。"""
    points = _synth_points()
    a, b, c = points
    assert [p.summary["kills"] for p in points] == [5, 8, 9]
    assert [p.summary["reclaimed"] for p in points] == [3, 4, 3]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]

    F = MetricBinary("-", "kills", "reclaimed")
    stats12 = _stat_points(list(range(1, 13)))
    agg12_nodes = (
        MetricAggregate("sum", MetricBinary("*", "v", 2)),
        MetricAggregate("avg", MetricBinary("+", "v", 1)),
        MetricQuantile(MetricBinary("*", "v", 2), 75),
        MetricAggregate("std_s", MetricBinary("+", "v", 1)),
    )
    agg12_expr = MetricAll(
        tuple(MetricCompare(node, ">=", 0) for node in agg12_nodes)
    )

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    def keep12(where):
        return filter_by_metrics(stats12, where, metric_getter=_synth_getter)

    # 参照结果（计时外构建）
    w_ge_avg = MetricCompare(F, ">=", MetricAggregate("avg", F))
    w_gt_q50 = MetricCompare(F, ">", MetricQuantile(F, 50))
    w_abs_dev = MetricCompare(
        MetricCall("abs", MetricBinary("-", F, MetricAggregate("avg", F))), "==", 2
    )
    w_sum_ge = MetricCompare(MetricBinary("+", "kills", "reclaimed"), ">=", 12)
    w_round_std_s = MetricCompare(
        MetricCall("round", MetricAggregate("std_s", MetricBinary("+", "kills", "reclaimed"))),
        "==",
        2,
    )
    assert keep(w_ge_avg) == (b, c)
    assert keep(w_gt_q50) == (c,)
    assert keep(w_abs_dev) == (a, c)
    assert keep(w_sum_ge) == (b, c)
    assert keep(w_round_std_s) == (a, b, c)

    ref_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
    assert list(ref_map) == list(agg12_nodes)
    assert ref_map[agg12_nodes[0]] == 156.0
    assert ref_map[agg12_nodes[1]] == 7.5
    assert ref_map[agg12_nodes[2]] == 18.0
    assert math.isclose(ref_map[agg12_nodes[3]], math.sqrt(13.0))

    w12 = tuple(MetricCompare(node, ">=", 0) for node in agg12_nodes)
    for where in w12:
        assert keep12(where) == tuple(stats12)

    describe_where = w_ge_avg
    assert (
        describe_filter(describe_where)
        == "(kills - reclaimed) >= avg((kills - reclaimed))"
    )

    original_kills = [p.summary["kills"] for p in points]
    original_reclaimed = [p.summary["reclaimed"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]
    all12 = tuple(stats12)

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(w_ge_avg)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(w_gt_q50)
        assert kept == (c,)
        kept_total += len(kept)
        kept = keep(w_abs_dev)
        assert kept == (a, c)
        kept_total += len(kept)
        kept = keep(w_sum_ge)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(w_round_std_s)
        assert kept == (a, b, c)
        kept_total += len(kept)
        calls_total += 5
        agg_map = compute_aggregates(agg12_expr, stats12, metric_getter=_synth_getter)
        assert agg_map[agg12_nodes[0]] == 156.0
        assert agg_map[agg12_nodes[1]] == 7.5
        assert agg_map[agg12_nodes[2]] == 18.0
        assert math.isclose(agg_map[agg12_nodes[3]], math.sqrt(13.0))
        calls_total += 1
        assert (
            describe_filter(describe_where)
            == "(kills - reclaimed) >= avg((kills - reclaimed))"
        )
        calls_total += 1
        for where in w12:
            assert keep12(where) == all12
            kept_total += 12
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 11 * PURE_ROUNDS == 22000
    assert kept_total == (2 + 1 + 2 + 2 + 3 + 48) * PURE_ROUNDS == 116000
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9]
    assert [p.summary["reclaimed"] for p in points] == original_reclaimed == [3, 4, 3]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5]
    assert len(stats12) == 12
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=11 (filter_by_metrics=5 on 3 points: F >= avg(F), F > quantile(F, 50), "
        f"abs(F - avg(F)) == 2, kills + reclaimed >= 12, round(std_s(kills + reclaimed)) == 2; "
        f"compute_aggregates=1 on 12 points with 4 expression-input nodes sum(v * 2) / avg(v + 1) / "
        f"quantile(v * 2, 75) / std_s(v + 1); describe_filter=1; filter_by_metrics=4 on 12 points "
        f"each node >= 0), kept points per round=2+1+2+2+3+48=58, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("expr_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_expr_lmkd()
    bench_expr_memcg()
    bench_expr_reports()
    bench_expr_pure()
    if failures:
        print("BENCH FILTER_AGG_EXPR_INPUT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_AGG_EXPR_INPUT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
