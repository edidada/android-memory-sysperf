#!/usr/bin/env python3
"""分组聚合结果再聚合（嵌套聚合输入；7.64）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.49 节（7.64，走查 JV ~ KA）——`memcg_global_filter` 放宽聚合输入校验并支持嵌套求值：
四类分组节点（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`）
可作任何聚合节点的输入（标量聚合作输入、权重含聚合、`count` / `count_by` 仍拒）；`_collect_arith_aggregates` 后序收集，
`compute_aggregates` 把 `aggregates` / `get_axis` 透传到全部求值函数；描述 / 归一 / 折叠 / 六个 `filter_grid` 一行不改即受益。
有意不做：分组结果作 `top_grid*` 排序键、`x / x` 等反例、CSE、`MetricCompare` 常量布尔化。
每项只在计时循环外构建一次网格 / 报告 / 合成点表与条件节点，计时循环内只调用 `filter_grid` / `filter_by_metrics` /
`describe_filter` / `normalize_filter` / `fold_constants` 并断言结构不变量（点 / 行逐 id 复用、新对象 `is not` 参照、原对象不变）：

- nested_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`、`backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：
  `avg_by(SOME, kills) > quantile(avg_by(SOME, kills), 50)`（P0 / P1，组值 0.5 > 0.0）、
  `max(avg_by(SOME, kills)) >= 0.5`（全 4 点，标量常量）、
  `quantile_by(SOME, avg_by(THRASH, kills), 50) >= 0.0`（恒 0.0 → 全 4 点）、
  `avg_by(SOME, avg_by(THRASH, kills)) >= 0.25`（恒 0.25 → 全 4 点），每轮留 2+4+4+4 = 14 点；
- nested_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250,
  3 375, 3 450, 3 475, 3 250, 3 375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `avg_by(BG_HIGH, free_kb) >= max(avg_by(BG_HIGH, free_kb))`（O2 / O3，3125 组）、
  O `min_by(BG_HIGH, avg_by(BG_HIGH, free_kb)) >= 3000`（O2 ~ O5）、
  P `avg_by(APP_MAX, free_kb) >= quantile(avg_by(APP_MAX, free_kb), 90)`（P2 / P3，3462.5）、
  P `avg_by(APP_MAX, avg_by(APP_MAX, free_kb)) >= 3462.5`（P2 / P3），每轮留 2+4+2+2 = 10 点；
- nested_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）；150 轮 × 4 次 `filter_grid`：
  G `avg_by(SOME, peak_some) >= max(avg_by(SOME, peak_some))`（行 2 / 3）、
  G `avg_by(SOME, peak_some) >= quantile(avg_by(SOME, peak_some), 90)`（行 2 / 3）、
  Q `avg_by(BG_HIGH, total_reclaimed_kb) >= quantile(avg_by(BG_HIGH, total_reclaimed_kb), 90)`（行 4 ~ 7）、
  Q `max_by(BG_HIGH, avg_by(BG_HIGH, total_reclaimed_kb)) >= 650.0`（行 4 ~ 7），每轮留 2+2+4+4 = 12 行；
- nested_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`、`h = 1(a / c / e / f)、2(b / d)`；
  `kills [4, 8, 10, 9, 6, 3]`、`steps [2, 4, 2, 4, 2, 4]`）；800 轮 × 12 次调用：
  4 次 `filter_by_metrics`（`avg_by(g, kills) >= max(avg_by(g, kills))` → c / d / f、
  `quantile(avg_by((g, h), kills), 50) >= 6.5` → 全 6 点、`min_by(h, kills) >= 6.0` → b / d、
  `avg_by((g, h), kills) >= 8.0` → b / d，每轮留 3+6+2+2 = 13 点）+
  4 次 `fold_constants`（`avg(avg_by(g, kills + 0))` → `avg(avg_by(g, kills))`、
  `quantile(quantile_by(g, kills * 1, 90), 50)` → `quantile(quantile_by(g, kills, 90), 50)`、
  `wavg(-(-avg_by(g, kills)), abs(-steps))` → `wavg(avg_by(g, kills), abs(steps))`、
  `avg(avg_by(g, kills))` 原样返回同一对象 `is`）+
  2 次 `describe_filter`（`avg_by(g, kills) >= max(avg_by(g, kills))` → `avg_by(g, kills) >= max(avg_by(g, kills))`、
  `wavg(avg_by(g, kills), steps) >= 6.5` → `wavg(avg_by(g, kills), steps) >= 6.5`）+
  2 次 `normalize_filter`（`avg(avg_by(g, abs(-kills))) >= 5` → `avg(avg_by(g, abs(kills))) >= 5`、
  `quantile(quantile_by(g, kills + 0, 50), 90) >= 5` → `quantile(quantile_by(g, kills, 50), 90) >= 5`），
  共 9 600 次调用、每轮留 13 点、合计 10 400 保留点。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_nested_aggregate.py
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
    MetricAggregate,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricNeg,
    MetricQuantile,
    MetricWeighted,
    describe_filter,
    filter_by_metrics,
    fold_constants,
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
PURE_BUDGET_MS = 3000.0  # 800 轮 × 12 次调用（4 filter + 4 fold + 2 describe + 2 normalize）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 800

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
APP_MAX = "group.app.max_kb"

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
# 夹具：走查 D / O / P / G / Q 与合成 6 点表（与 test_filter_nested_aggregate.py 同口径）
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


def _walk_d():
    return run_grid(
        _lmkd_base(),
        _lmkd_factory,
        [(0, 350), (1_000, 350)],
        {"backpressure.some_threshold": (40.0, 6.0), "ro.lmk.thrashing_limit": (50.0, 300.0)},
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


def _m_config():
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


def _n_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def _walk_o():
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _walk_p():
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        N_STEPS,
        {"group.app.max_kb": [0, 1_300, 1_600], "memcg.compress_ratio": [2.0, 4.0]},
        config=_n_config(),
        free_kb=4_000,
    )


def _cb_cfg() -> SimConfig:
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


def _walk_g():
    return run_cost_benefit_scan(
        _cb_cfg(),
        lambda: [_cb_proc()],
        [(0, 350), (1_000, 350)],
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _walk_q():
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _nested_points():
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 4, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 2, "steps": 4, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 10, "reclaimed": 4, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 9, "reclaimed": 1, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 6, "reclaimed": 2, "steps": 2, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 3, "reclaimed": 5, "steps": 4, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 基准：nested_lmkd / nested_memcg / nested_reports / nested_pure
# ---------------------------------------------------------------------------


def bench_nested_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    pts = res.points
    all_ids = _ids(pts)

    some_kills = MetricGroupAggregate("avg_by", SOME, "kills")
    thrash_kills = MetricGroupAggregate("avg_by", THRASH, "kills")
    w_q50 = MetricCompare(some_kills, ">", MetricQuantile(some_kills, 50))
    w_max = MetricCompare(MetricAggregate("max", some_kills), ">=", 0.5)
    w_qq = MetricCompare(MetricGroupQuantile(SOME, thrash_kills, 50), ">=", 0.0)
    w_nest = MetricCompare(MetricGroupAggregate("avg_by", SOME, thrash_kills), ">=", 0.25)

    assert describe_filter(w_q50) == (
        "avg_by(backpressure.some_threshold, kills) > "
        "quantile(avg_by(backpressure.some_threshold, kills), 50)"
    )
    assert describe_filter(w_max) == "max(avg_by(backpressure.some_threshold, kills)) >= 0.5"
    assert describe_filter(w_qq) == (
        "quantile_by(backpressure.some_threshold, avg_by(lmkd.thrashing_limit, kills), 50) >= 0.0"
    )
    assert describe_filter(w_nest) == (
        "avg_by(backpressure.some_threshold, avg_by(lmkd.thrashing_limit, kills)) >= 0.25"
    )
    expect = {
        id(w_q50): (0, 1),
        id(w_max): (0, 1, 2, 3),
        id(w_qq): (0, 1, 2, 3),
        id(w_nest): (0, 1, 2, 3),
    }
    wheres = (w_q50, w_max, w_qq, w_nest)
    for w in wheres:
        got = res.filter_grid(w)
        assert got is not res
        assert _ids(got.points) == tuple(id(pts[i]) for i in expect[id(w)])
    original_kills = res.values("kills")
    original_steps = res.values("backpressure_steps")

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        for w in wheres:
            got = res.filter_grid(w)
            assert got is not res
            want = expect[id(w)]
            assert _ids(got.points) == tuple(id(pts[i]) for i in want)
            kept_total += len(got.points)
            calls_total += 1

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (2 + 4 + 4 + 4) * LMKD_ROUNDS == 4200
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == original_steps == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 filter_grid on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "wheres: avg_by(SOME, kills) > quantile(avg_by(SOME, kills), 50) → P0 / P1, "
        "max(avg_by(SOME, kills)) >= 0.5 → all 4, "
        "quantile_by(SOME, avg_by(THRASH, kills), 50) >= 0.0 → all 4, "
        "avg_by(SOME, avg_by(THRASH, kills)) >= 0.25 → all 4; "
        f"kept points per round=2+4+4+4=14, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("nested_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_nested_memcg() -> None:
    og = _walk_o()
    pg = _walk_p()
    assert len(og) == 6 and len(pg) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    opt = og.points
    ppt = pg.points
    all_o = _ids(opt)
    all_p = _ids(ppt)

    o_g = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    p_g = MetricGroupAggregate("avg_by", APP_MAX, "free_kb")
    o_max = MetricCompare(o_g, ">=", MetricAggregate("max", o_g))
    o_min_by = MetricCompare(MetricGroupAggregate("min_by", BG_HIGH, o_g), ">=", 3_000)
    p_q90 = MetricCompare(p_g, ">=", MetricQuantile(p_g, 90))
    p_nest = MetricCompare(MetricGroupAggregate("avg_by", APP_MAX, p_g), ">=", 3_462.5)

    assert describe_filter(o_max) == (
        "avg_by(group.bg.high_kb, free_kb) >= max(avg_by(group.bg.high_kb, free_kb))"
    )
    assert describe_filter(o_min_by) == (
        "min_by(group.bg.high_kb, avg_by(group.bg.high_kb, free_kb)) >= 3000"
    )
    assert describe_filter(p_q90) == (
        "avg_by(group.app.max_kb, free_kb) >= quantile(avg_by(group.app.max_kb, free_kb), 90)"
    )
    assert describe_filter(p_nest) == (
        "avg_by(group.app.max_kb, avg_by(group.app.max_kb, free_kb)) >= 3462.5"
    )

    cases = (
        (og, o_max, (2, 3)),
        (og, o_min_by, (2, 3, 4, 5)),
        (pg, p_q90, (2, 3)),
        (pg, p_nest, (2, 3)),
    )
    for grid, w, idx in cases:
        got = grid.filter_grid(w)
        assert got is not grid
        base = opt if grid is og else ppt
        assert _ids(got.points) == tuple(id(base[i]) for i in idx)
    orig_o = og.values("free_kb")
    orig_p = pg.values("free_kb")

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        for grid, w, idx in cases:
            got = grid.filter_grid(w)
            assert got is not grid
            base = opt if grid is og else ppt
            assert _ids(got.points) == tuple(id(base[i]) for i in idx)
            kept_total += len(got.points)
            calls_total += 1

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (2 + 4 + 2 + 2) * MEMCG_ROUNDS == 2500
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == orig_o == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == orig_p == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 filter_grid on walkthrough O 6-point and P 6-point grids, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "wheres: O avg_by(BG_HIGH, free_kb) >= max(avg_by(BG_HIGH, free_kb)) → O2 / O3, "
        "O min_by(BG_HIGH, avg_by(BG_HIGH, free_kb)) >= 3000 → O2 ~ O5, "
        "P avg_by(APP_MAX, free_kb) >= quantile(avg_by(APP_MAX, free_kb), 90) → P2 / P3, "
        "P avg_by(APP_MAX, avg_by(APP_MAX, free_kb)) >= 3462.5 → P2 / P3; "
        f"kept points per round=2+4+2+2=10, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("nested_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_nested_reports() -> None:
    cb = _walk_g()
    mq = _walk_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    all_cb = _ids(cb.rows)
    all_q = _ids(R)

    g_avg = MetricGroupAggregate("avg_by", SOME, "peak_some")
    q_g = MetricGroupAggregate("avg_by", BG_HIGH, "total_reclaimed_kb")
    g_max = MetricCompare(g_avg, ">=", MetricAggregate("max", g_avg))
    g_q90 = MetricCompare(g_avg, ">=", MetricQuantile(g_avg, 90))
    q_q90 = MetricCompare(q_g, ">=", MetricQuantile(q_g, 90))
    q_max_by = MetricCompare(MetricGroupAggregate("max_by", BG_HIGH, q_g), ">=", 650.0)

    assert describe_filter(g_max) == (
        "avg_by(backpressure.some_threshold, peak_some) >= "
        "max(avg_by(backpressure.some_threshold, peak_some))"
    )
    assert describe_filter(g_q90) == (
        "avg_by(backpressure.some_threshold, peak_some) >= "
        "quantile(avg_by(backpressure.some_threshold, peak_some), 90)"
    )
    assert describe_filter(q_q90) == (
        "avg_by(group.bg.high_kb, total_reclaimed_kb) >= "
        "quantile(avg_by(group.bg.high_kb, total_reclaimed_kb), 90)"
    )
    assert describe_filter(q_max_by) == (
        "max_by(group.bg.high_kb, avg_by(group.bg.high_kb, total_reclaimed_kb)) >= 650.0"
    )

    cases = (
        (cb, g_max, (2, 3)),
        (cb, g_q90, (2, 3)),
        (mq, q_q90, (4, 5, 6, 7)),
        (mq, q_max_by, (4, 5, 6, 7)),
    )
    for rep, w, idx in cases:
        got = rep.filter_grid(w)
        assert got is not rep
        src = cb.rows if rep is cb else R
        assert _ids(got.rows) == tuple(id(src[i]) for i in idx)
    orig_cb_peak = [r.peak_some for r in cb.rows]
    orig_q_rec = [r.total_reclaimed_kb for r in mq.rows]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        for rep, w, idx in cases:
            got = rep.filter_grid(w)
            assert got is not rep
            src = cb.rows if rep is cb else R
            assert _ids(got.rows) == tuple(id(src[i]) for i in idx)
            kept_total += len(got.rows)
            calls_total += 1

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (2 + 2 + 4 + 4) * REPORT_ROUNDS == 1800
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == orig_q_rec
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 filter_grid on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "wheres: G avg_by(SOME, peak_some) >= max(avg_by(SOME, peak_some)) → rows 2 / 3, "
        "G avg_by(SOME, peak_some) >= quantile(avg_by(SOME, peak_some), 90) → rows 2 / 3, "
        "Q avg_by(BG_HIGH, total_reclaimed_kb) >= quantile(avg_by(BG_HIGH, total_reclaimed_kb), 90) → rows 4 ~ 7, "
        "Q max_by(BG_HIGH, avg_by(BG_HIGH, total_reclaimed_kb)) >= 650.0 → rows 4 ~ 7; "
        f"kept rows per round=2+2+4+4=12, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("nested_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_nested_pure() -> None:
    points = _nested_points()
    a, b, c, d, e, f = points
    assert len(points) == 6
    all_six = (a, b, c, d, e, f)
    G = MetricGroupAggregate("avg_by", "g", "kills")
    GH = MetricGroupAggregate("avg_by", ("g", "h"), "kills")

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    f1 = MetricCompare(G, ">=", MetricAggregate("max", G))
    f2 = MetricCompare(MetricQuantile(GH, 50), ">=", 6.5)
    f3 = MetricCompare(MetricGroupAggregate("min_by", "h", "kills"), ">=", 6.0)
    f4 = MetricCompare(GH, ">=", 8.0)

    assert keep(f1) == (c, d, f)
    assert keep(f2) == all_six
    assert keep(f3) == (b, d)
    assert keep(f4) == (b, d)

    fold1 = MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricBinary("+", "kills", 0)))
    fold2 = MetricQuantile(MetricGroupQuantile("g", MetricBinary("*", "kills", 1), 90), 50)
    fold3 = MetricWeighted("wavg", MetricNeg(MetricNeg(G)), MetricCall("abs", MetricNeg("steps")))
    fold4 = MetricAggregate("avg", G)
    want1 = MetricAggregate("avg", G)
    want2 = MetricQuantile(MetricGroupQuantile("g", "kills", 90), 50)
    want3 = MetricWeighted("wavg", G, MetricCall("abs", "steps"))
    assert fold_constants(fold1) == want1
    assert fold_constants(fold2) == want2
    assert fold_constants(fold3) == want3
    assert fold_constants(fold4) is fold4

    d1 = MetricCompare(G, ">=", MetricAggregate("max", G))
    d2 = MetricCompare(MetricWeighted("wavg", G, "steps"), ">=", 6.5)
    assert describe_filter(d1) == "avg_by(g, kills) >= max(avg_by(g, kills))"
    assert describe_filter(d2) == "wavg(avg_by(g, kills), steps) >= 6.5"

    n1 = MetricCompare(
        MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricCall("abs", MetricNeg("kills")))),
        ">=",
        5,
    )
    n2 = MetricCompare(
        MetricQuantile(MetricGroupQuantile("g", MetricBinary("+", "kills", 0), 50), 90), ">=", 5
    )
    want_n1 = MetricCompare(
        MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricCall("abs", "kills"))),
        ">=",
        5,
    )
    want_n2 = MetricCompare(
        MetricQuantile(MetricGroupQuantile("g", "kills", 50), 90), ">=", 5
    )
    assert normalize_filter(n1) == want_n1
    assert normalize_filter(n2) == want_n2

    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(f1)
        assert kept == (c, d, f)
        kept_total += len(kept)
        kept = keep(f2)
        assert kept == all_six
        kept_total += len(kept)
        kept = keep(f3)
        assert kept == (b, d)
        kept_total += len(kept)
        kept = keep(f4)
        assert kept == (b, d)
        kept_total += len(kept)
        calls_total += 4
        assert fold_constants(fold1) == want1
        assert fold_constants(fold2) == want2
        assert fold_constants(fold3) == want3
        assert fold_constants(fold4) is fold4
        calls_total += 4
        assert describe_filter(d1) == "avg_by(g, kills) >= max(avg_by(g, kills))"
        assert describe_filter(d2) == "wavg(avg_by(g, kills), steps) >= 6.5"
        calls_total += 2
        assert normalize_filter(n1) == want_n1
        assert normalize_filter(n2) == want_n2
        calls_total += 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 12 * PURE_ROUNDS == 9600
    assert kept_total == 13 * PURE_ROUNDS == 10400
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [4, 8, 10, 9, 6, 3]
    assert keep(f1) == (c, d, f) and len(all_six) == 6
    detail = (
        f"{PURE_ROUNDS} iterations × 12 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "filter_by_metrics=4 (avg_by(g, kills) >= max(avg_by(g, kills)) → c / d / f, "
        "quantile(avg_by((g, h), kills), 50) >= 6.5 → all 6, "
        "min_by(h, kills) >= 6.0 → b / d, avg_by((g, h), kills) >= 8.0 → b / d); "
        "fold_constants=4 (avg(avg_by(g, kills + 0)) → avg(avg_by(g, kills)), "
        "quantile(quantile_by(g, kills * 1, 90), 50) → quantile(quantile_by(g, kills, 90), 50), "
        "wavg(-(-avg_by(g, kills)), abs(-steps)) → wavg(avg_by(g, kills), abs(steps)), "
        "avg(avg_by(g, kills)) → same object); "
        "describe_filter=2 (avg_by(g, kills) >= max(avg_by(g, kills)), wavg(avg_by(g, kills), steps) >= 6.5); "
        "normalize_filter=2 (avg(avg_by(g, abs(-kills))) >= 5 → avg(avg_by(g, abs(kills))) >= 5, "
        "quantile(quantile_by(g, kills + 0, 50), 90) >= 5 → quantile(quantile_by(g, kills, 50), 90) >= 5); "
        f"kept points per round=3+6+2+2=13, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("nested_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_nested_lmkd()
    bench_nested_memcg()
    bench_nested_reports()
    bench_nested_pure()
    if failures:
        print("BENCH NESTED_AGG FAILED: " + "; ".join(failures))
        return 1
    print("BENCH NESTED_AGG ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
