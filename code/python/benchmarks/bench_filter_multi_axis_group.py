#!/usr/bin/env python3
"""多轴分组 `g × h × ...`（7.60）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.45 节（7.60，走查 IY ~ JC）——`memcg_global_filter` 把四类分组节点
（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`）的 `axis` 放宽为
「非空轴名字符串 或 轴元组」：元组 = 多轴分组 `g × h × ...`（至少 2 个非空且不重复的轴名、顺序有意义），轴校验
`_check_group_axis(axis)`、分组键 `_point_group_key(point, axis, axis_getter)` 逐轴校验可哈希、描述 `_describe_group_axis(axis)`
把轴元组写成 `(g, h)`；单轴口径与报错逐字不变；归一 / 常量折叠 / `compute_aggregates` / `filter_by_metrics` / 六个 `filter_grid`
一行不改即支持（三个报告类经 `point_axis` 逐轴读取值）。每项只在计时循环外构建一次网格 / 报告 / 合成点表与条件节点，
计时循环内只调用 `filter_grid` / `filter_by_metrics` / `compute_aggregates` / `describe_filter` / `fold_constants` 并断言结构不变量
（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：

- multi_axis_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`、`backpressure_steps [0, 0, 2, 2]`）；300 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`kills >= avg_by((SOME, THRASH), kills)`（全 4 点）/
  `kills >= count_by((SOME, THRASH), kills)`（仅 P0）/ `backpressure_steps >= avg_by((SOME, THRASH), backpressure_steps)`
  （全 4 点）/ `(kills + backpressure_steps) >= (avg_by((SOME, THRASH), kills) + 1)`（P2 / P3），每轮留 4+1+4+2 = 11 点；
- multi_axis_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250,
  3 375, 3 450, 3 475, 3 250, 3 375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `free_kb >= avg_by((BG_HIGH, ZRAM), free_kb)`（全 6 点）/ O `avg_by((BG_HIGH, ZRAM), free_kb) >= 3200`（O3 / O5）/
  P `avg_by((APP_MAX, CR), free_kb) >= 3375`（P1 / P2 / P3 / P5）/ P `avg_by((APP_MAX, CR), free_kb) >= 3450`（P2 / P3），
  每轮留 6+2+4+2 = 14 点；
- multi_axis_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb` 行 6 / 7 = 1 100）；150 轮 × 4 次 `filter_grid`：
  G `peak_some >= avg_by((SOME, SWAP), peak_some)`（全 4 行）/ G `avg_by((SOME, SWAP), peak_some) >= 30`（行 2 / 3）/
  Q `wavg_by((BG_HIGH, ZRAM), compress_ms, total_reclaimed_kb + 1) >= 2.25`（行 6 / 7）/
  Q `compress_ms > quantile_by((BG_HIGH, ZRAM), compress_ms, 50)`（行 7 / 11），每轮留 4+2+2+2 = 10 行；
- multi_axis_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`、`h = 1(a / c / e / f)、2(b / d)`；`kills [5, 8, 9, 4, 7, 2]`、
  `reclaimed [3, 4, 3, 0, 2, 5]`、`steps [2, 5, 2, 4, 1, 3]`、`free [10, 3, 5, 8, 6, 9]`）；800 轮 × 12 次调用：
  4 次 `filter_by_metrics`（`kills >= avg_by((g, h), kills)` → b / c / d / e、`kills > avg_by((g, h), kills)` → c / e、
  `free > min_by((g, h), free)` → a / f、`reclaimed >= wsum_by((g, h), reclaimed, steps)` → d，每轮留 4+2+2+1 = 9 点）+
  4 次 `compute_aggregates`（`avg_by((g, h), kills)` = X1 6.0 / X2 8.0 / Y1 5.5 / Y2 4.0、
  `quantile_by((g, h), kills, 90)` = 7.0 / 8.0 / 9.0 / 4.0、`wavg_by((g, h), kills, steps)` = 17 / 3 / 8.0 / 4.8 / 4.0、
  `wquantile_by((g, h), kills, steps, 50)` = 5.0 / 8.0 / 2.0 / 4.0）+ 2 次 `describe_filter`（`kills >= avg_by((g, h), kills)`、
  `kills > wquantile_by((h, g), kills, steps, 50)`）+ 2 次 `fold_constants`（`wavg_by((g, h), kills, (1 + 2))` 权重 → 3.0、
  `wquantile_by((g, h), kills, (2 * 3), 50)` 权重 → 6.0），共 9 600 次调用、每轮留 9 点、合计 7 200 保留点。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_multi_axis_group.py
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
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeighted,
    MetricGroupWeightedQuantile,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    fold_constants,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 filter_grid（走查 O + 走查 P 各 6 点）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 filter_grid（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 800 轮 × 12 次调用（4 filter + 4 compute_aggregates + 2 describe + 2 fold）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 800

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
SWAP = "swap_cost.swap_cost_some_per_mb"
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
# 夹具：走查 D / O / P / G / Q 与合成 6 点表（与 test_filter_multi_axis_group.py 同口径）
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


def _synth_points():
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 4, "reclaimed": 0, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 7, "reclaimed": 2, "steps": 1, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 2, "reclaimed": 5, "steps": 3, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 基准：multi_axis_lmkd / multi_axis_memcg / multi_axis_reports / multi_axis_pure
# ---------------------------------------------------------------------------


def bench_multi_axis_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    pts = res.points
    all_ids = _ids(pts)
    axes2 = (SOME, THRASH)

    w_all = MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", axes2, "kills"))
    w_cnt = MetricCompare("kills", ">=", MetricGroupAggregate("count_by", axes2, "kills"))
    w_bp = MetricCompare(
        "backpressure_steps",
        ">=",
        MetricGroupAggregate("avg_by", axes2, "backpressure_steps"),
    )
    # P0: (1 + 0) >= (1 + 1) 假；P1: (0 + 0) >= (0 + 1) 假；P2 / P3: (0 + 2) >= (0 + 1) 真
    w_sum = MetricCompare(
        MetricBinary("+", "kills", "backpressure_steps"),
        ">=",
        MetricBinary("+", MetricGroupAggregate("avg_by", axes2, "kills"), 1),
    )

    assert describe_filter(w_all) == (
        "kills >= avg_by((backpressure.some_threshold, lmkd.thrashing_limit), kills)"
    )
    assert describe_filter(w_cnt) == (
        "kills >= count_by((backpressure.some_threshold, lmkd.thrashing_limit), kills)"
    )
    assert describe_filter(w_bp) == (
        "backpressure_steps >= avg_by((backpressure.some_threshold, lmkd.thrashing_limit), "
        "backpressure_steps)"
    )
    assert describe_filter(w_sum) == (
        "(kills + backpressure_steps) >= "
        "(avg_by((backpressure.some_threshold, lmkd.thrashing_limit), kills) + 1)"
    )
    expect = {
        id(w_all): (0, 1, 2, 3),
        id(w_cnt): (0,),
        id(w_bp): (0, 1, 2, 3),
        id(w_sum): (2, 3),
    }
    wheres = (w_all, w_cnt, w_bp, w_sum)
    for w in wheres:
        got = res.filter_grid(w)
        assert got is not res
        assert _ids(got.points) == tuple(id(pts[i]) for i in expect[id(w)])
    original_kills = res.values("kills")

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
    assert kept_total == (4 + 1 + 4 + 2) * LMKD_ROUNDS == 3300
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 filter_grid on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "wheres: kills >= avg_by((SOME, THRASH), kills) → all 4, "
        "kills >= count_by((SOME, THRASH), kills) → P0, "
        "backpressure_steps >= avg_by((SOME, THRASH), backpressure_steps) → all 4, "
        "(kills + backpressure_steps) >= (avg_by((SOME, THRASH), kills) + 1) → P2 / P3; "
        f"kept points per round=4+1+4+2=11, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("multi_axis_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_multi_axis_memcg() -> None:
    og = _walk_o()
    pg = _walk_p()
    assert len(og) == 6 and len(pg) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    opt = og.points
    ppt = pg.points
    all_o = _ids(opt)
    all_p = _ids(ppt)
    axes_o = (BG_HIGH, ZRAM)
    axes_p = (APP_MAX, CR)

    o_all = MetricCompare("free_kb", ">=", MetricGroupAggregate("avg_by", axes_o, "free_kb"))
    o_hi = MetricCompare(MetricGroupAggregate("avg_by", axes_o, "free_kb"), ">=", 3_200)
    p_mid = MetricCompare(MetricGroupAggregate("avg_by", axes_p, "free_kb"), ">=", 3_375)
    p_hi = MetricCompare(MetricGroupAggregate("avg_by", axes_p, "free_kb"), ">=", 3_450)

    assert describe_filter(o_all) == (
        "free_kb >= avg_by((group.bg.high_kb, memcg.zram_limit_kb), free_kb)"
    )
    assert describe_filter(o_hi) == (
        "avg_by((group.bg.high_kb, memcg.zram_limit_kb), free_kb) >= 3200"
    )
    assert describe_filter(p_mid) == (
        "avg_by((group.app.max_kb, memcg.compress_ratio), free_kb) >= 3375"
    )
    assert describe_filter(p_hi) == (
        "avg_by((group.app.max_kb, memcg.compress_ratio), free_kb) >= 3450"
    )

    cases = (
        (og, o_all, (0, 1, 2, 3, 4, 5)),
        (og, o_hi, (3, 5)),
        (pg, p_mid, (1, 2, 3, 5)),
        (pg, p_hi, (2, 3)),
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
    assert kept_total == (6 + 2 + 4 + 2) * MEMCG_ROUNDS == 3500
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == orig_o == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == orig_p == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 filter_grid on walkthrough O 6-point and P 6-point grids, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "wheres: O free_kb >= avg_by((BG_HIGH, ZRAM), free_kb) → all 6, "
        "O avg_by((BG_HIGH, ZRAM), free_kb) >= 3200 → O3 / O5, "
        "P avg_by((APP_MAX, CR), free_kb) >= 3375 → P1 / P2 / P3 / P5, "
        "P avg_by((APP_MAX, CR), free_kb) >= 3450 → P2 / P3; "
        f"kept points per round=6+2+4+2=14, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("multi_axis_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_multi_axis_reports() -> None:
    cb = _walk_g()
    mq = _walk_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    all_cb = _ids(cb.rows)
    all_q = _ids(R)
    axes_g = (SOME, SWAP)
    axes_q = (BG_HIGH, ZRAM)

    cb_all = MetricCompare("peak_some", ">=", MetricGroupAggregate("avg_by", axes_g, "peak_some"))
    cb_hi = MetricCompare(MetricGroupAggregate("avg_by", axes_g, "peak_some"), ">=", 30)
    q_wavg = MetricCompare(
        MetricGroupWeighted(
            "wavg_by", axes_q, "compress_ms", MetricBinary("+", "total_reclaimed_kb", 1)
        ),
        ">=",
        2.25,
    )
    q_wq = MetricCompare(
        "compress_ms", ">", MetricGroupQuantile(axes_q, "compress_ms", 50)
    )

    assert describe_filter(cb_all) == (
        "peak_some >= avg_by((backpressure.some_threshold, swap_cost.swap_cost_some_per_mb), "
        "peak_some)"
    )
    assert describe_filter(cb_hi) == (
        "avg_by((backpressure.some_threshold, swap_cost.swap_cost_some_per_mb), peak_some) >= 30"
    )
    assert describe_filter(q_wavg) == (
        "wavg_by((group.bg.high_kb, memcg.zram_limit_kb), compress_ms, "
        "(total_reclaimed_kb + 1)) >= 2.25"
    )
    assert describe_filter(q_wq) == (
        "compress_ms > quantile_by((group.bg.high_kb, memcg.zram_limit_kb), compress_ms, 50)"
    )

    cases = (
        (cb, cb_all, (0, 1, 2, 3)),
        (cb, cb_hi, (2, 3)),
        (mq, q_wavg, (6, 7)),
        (mq, q_wq, (7, 11)),
    )
    for rep, w, idx in cases:
        got = rep.filter_grid(w)
        assert got is not rep
        src = cb.rows if rep is cb else R
        assert _ids(got.rows) == tuple(id(src[i]) for i in idx)
    orig_cb_peak = [r.peak_some for r in cb.rows]
    orig_q_c = [r.compress_ms for r in mq.rows]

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
    assert kept_total == (4 + 2 + 2 + 2) * REPORT_ROUNDS == 1500
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == orig_q_c
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 filter_grid on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "wheres: G peak_some >= avg_by((SOME, SWAP), peak_some) → all 4 rows, "
        "G avg_by((SOME, SWAP), peak_some) >= 30 → rows 2 / 3, "
        "Q wavg_by((BG_HIGH, ZRAM), compress_ms, total_reclaimed_kb + 1) >= 2.25 → rows 6 / 7, "
        "Q compress_ms > quantile_by((BG_HIGH, ZRAM), compress_ms, 50) → rows 7 / 11; "
        f"kept rows per round=4+2+2+2=10, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("multi_axis_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_multi_axis_pure() -> None:
    points = _synth_points()
    a, b, c, d, e, f = points
    assert len(points) == 6
    axes2 = ("g", "h")

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    g1 = MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", axes2, "kills"))
    g2 = MetricCompare("kills", ">", MetricGroupAggregate("avg_by", axes2, "kills"))
    g3 = MetricCompare("free", ">", MetricGroupAggregate("min_by", axes2, "free"))
    g4 = MetricCompare(
        "reclaimed", ">=", MetricGroupWeighted("wsum_by", axes2, "reclaimed", "steps")
    )
    assert keep(g1) == (b, c, d, e)
    assert keep(g2) == (c, e)
    assert keep(g3) == (a, f)
    assert keep(g4) == (d,)
    assert describe_filter(g1) == "kills >= avg_by((g, h), kills)"
    assert describe_filter(
        MetricCompare("kills", ">", MetricGroupWeightedQuantile(("h", "g"), "kills", "steps", 50))
    ) == "kills > wquantile_by((h, g), kills, steps, 50)"

    n_avg = MetricGroupAggregate("avg_by", axes2, "kills")
    n_q = MetricGroupQuantile(axes2, "kills", 90)
    n_wavg = MetricGroupWeighted("wavg_by", axes2, "kills", "steps")
    n_wq = MetricGroupWeightedQuantile(axes2, "kills", "steps", 50)

    t_avg = compute_aggregates(
        MetricCompare(n_avg, ">=", 0), points, metric_getter=_synth_getter
    )
    t_q = compute_aggregates(
        MetricCompare(n_q, ">=", 0), points, metric_getter=_synth_getter
    )
    t_wavg = compute_aggregates(
        MetricCompare(n_wavg, ">=", 0), points, metric_getter=_synth_getter
    )
    t_wq = compute_aggregates(
        MetricCompare(n_wq, ">=", 0), points, metric_getter=_synth_getter
    )
    want_avg = {("X", 1): 6.0, ("X", 2): 8.0, ("Y", 1): 5.5, ("Y", 2): 4.0}
    want_q = {("X", 1): 7.0, ("X", 2): 8.0, ("Y", 1): 9.0, ("Y", 2): 4.0}
    want_wavg = {("X", 1): 17 / 3, ("X", 2): 8.0, ("Y", 1): 4.8, ("Y", 2): 4.0}
    want_wq = {("X", 1): 5.0, ("X", 2): 8.0, ("Y", 1): 2.0, ("Y", 2): 4.0}
    assert list(t_avg) == [n_avg] and list(t_avg[n_avg]) == [("X", 1), ("X", 2), ("Y", 1), ("Y", 2)]
    assert t_avg[n_avg] == want_avg
    assert t_q[n_q] == want_q
    assert t_wavg[n_wavg] == want_wavg
    assert t_wq[n_wq] == want_wq

    fold1 = MetricGroupWeighted("wavg_by", axes2, "kills", MetricBinary("+", 1, 2))
    fold2 = MetricGroupWeightedQuantile(axes2, "kills", MetricBinary("*", 2, 3), 50)
    want_fold1 = MetricGroupWeighted("wavg_by", axes2, "kills", 3.0)
    want_fold2 = MetricGroupWeightedQuantile(axes2, "kills", 6.0, 50)
    assert fold_constants(fold1) == want_fold1
    assert fold_constants(fold2) == want_fold2

    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(g1)
        assert kept == (b, c, d, e)
        kept_total += len(kept)
        kept = keep(g2)
        assert kept == (c, e)
        kept_total += len(kept)
        kept = keep(g3)
        assert kept == (a, f)
        kept_total += len(kept)
        kept = keep(g4)
        assert kept == (d,)
        kept_total += len(kept)
        calls_total += 4
        assert compute_aggregates(
            MetricCompare(n_avg, ">=", 0), points, metric_getter=_synth_getter
        )[n_avg] == want_avg
        assert compute_aggregates(
            MetricCompare(n_q, ">=", 0), points, metric_getter=_synth_getter
        )[n_q] == want_q
        assert compute_aggregates(
            MetricCompare(n_wavg, ">=", 0), points, metric_getter=_synth_getter
        )[n_wavg] == want_wavg
        assert compute_aggregates(
            MetricCompare(n_wq, ">=", 0), points, metric_getter=_synth_getter
        )[n_wq] == want_wq
        calls_total += 4
        assert describe_filter(g1) == "kills >= avg_by((g, h), kills)"
        assert describe_filter(
            MetricCompare("kills", ">", MetricGroupWeightedQuantile(("h", "g"), "kills", "steps", 50))
        ) == "kills > wquantile_by((h, g), kills, steps, 50)"
        calls_total += 2
        assert fold_constants(fold1) == want_fold1
        assert fold_constants(fold2) == want_fold2
        calls_total += 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 12 * PURE_ROUNDS == 9600
    assert kept_total == 9 * PURE_ROUNDS == 7200
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9, 4, 7, 2]
    detail = (
        f"{PURE_ROUNDS} iterations × 12 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "filter_by_metrics=4 (kills >= avg_by((g, h), kills) → b / c / d / e, "
        "kills > avg_by((g, h), kills) → c / e, free > min_by((g, h), free) → a / f, "
        "reclaimed >= wsum_by((g, h), reclaimed, steps) → d); "
        "compute_aggregates=4 (avg_by((g, h), kills) = 6.0 / 8.0 / 5.5 / 4.0, "
        "quantile_by((g, h), kills, 90) = 7.0 / 8.0 / 9.0 / 4.0, "
        "wavg_by((g, h), kills, steps) = 17/3 / 8.0 / 4.8 / 4.0, "
        "wquantile_by((g, h), kills, steps, 50) = 5.0 / 8.0 / 2.0 / 4.0); "
        "describe_filter=2 (kills >= avg_by((g, h), kills), "
        "kills > wquantile_by((h, g), kills, steps, 50)); "
        "fold_constants=2 (wavg_by((g, h), kills, (1 + 2)) → weight 3.0, "
        "wquantile_by((g, h), kills, (2 * 3), 50) → weight 6.0); "
        f"kept points per round=4+2+2+1=9, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("multi_axis_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_multi_axis_lmkd()
    bench_multi_axis_memcg()
    bench_multi_axis_reports()
    bench_multi_axis_pure()
    if failures:
        print("BENCH FILTER_MULTI_AXIS_GROUP FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_MULTI_AXIS_GROUP ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
