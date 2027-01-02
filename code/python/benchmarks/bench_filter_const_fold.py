#!/usr/bin/env python3
"""常量折叠与整除 `//`（7.59）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.44 节（7.59，走查 IT ~ IX）——`memcg_global_filter` 把 `FILTER_ARITH_OPS` 扩到七元组（追加整除 `//`，
右侧为 0 报 `算术表达式整除的除数不能为 0`，Python 向下取整）并新增公开纯函数 `fold_constants(node)`（六个结果类模块同导出）；
`normalize_filter` 归一时自动经 `_fold_constants_expr` / `_fold_operand` 折叠两侧都是数值常量的 `MetricBinary` / `MetricCall` /
`MetricNeg`（结果恒 `float` 且有限、求值报错或非有限保持不折叠、聚合类节点的 `metric` 输入不整体折成常量、`weight` 可折成常量），
`describe_filter` / `check_filter_expr` / `filter_by_metrics` / `compute_aggregates` 与六个 `filter_grid` 一行不改即自动受益。
每项只在计时循环外构建一次网格 / 报告 / 合成点表与参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` /
`fold_constants` / `describe_filter` / `compute_aggregates` 并断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、
原对象不变）：
- fold_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`）；300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：
  `kills >= (1 // 2)`（全 4 点）/ `reclaimed_file_kb // (50 + 50) >= (2 * 4)`（P2 / P3）/
  `kills > (1 // 2)`（仅 P0）/ `(backpressure_steps // 2) == (1 + 0)`（P2 / P3），每轮留 4+2+1+2 = 9 点；
- fold_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250, 3 375,
  3 450, 3 475, 3 250, 3 375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `free_kb // 100 == (10 + 19)`（O2 / O4）/ O `free_kb >= (3000 + 50)`（O3 / O5）/
  P `free_kb // 25 >= (140 - 1)`（仅 P3）/ P `free_kb > (13000 // 4)`（P1 / P2 / P3 / P5），每轮留 2+2+1+4 = 9 点；
- fold_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`、`compress_ms` 行 7 = 4.5 / 行 11 = 3.0）；
  150 轮 × 4 次 `filter_grid`：CB `peak_some // 2 <= ((6 + 6) + 1)`（行 0 / 1）/ CB `peak_some >= (15 * 2)`（行 2 / 3）/
  Q `compress_ms // 2 == (3 - 2)`（仅行 11）/ Q `total_reclaimed_kb // 100 == (5 + 6)`（行 6 / 7），每轮留 2+2+1+2 = 7 行；
- fold_pure：合成 6 点表（`kills [5, 8, 9, 4, 7, 2]`、`steps [2, 5, 2, 4, 1, 3]`、`reclaimed [3, 4, 3, 0, 2, 5]`、
  `free [10, 3, 5, 8, 6, 9]`）；800 轮 × 12 次调用：6 次 `fold_constants`（`(2 * 3) + (7 // 2)` → 9.0、
  `clamp((10 - 3), 0, 5)` → 5.0、`-(2 ** 3)` → -8.0、`kills // 2 >= (1 + 3)` 只折右侧 → 4.0、
  `avg((kills + (1 + 2)))` 只折内部 → `kills + 3.0`、`wavg(kills, (1 + 2))` 权重 → 3.0）+
  4 次 `filter_by_metrics`（`kills // 2 >= 4` → b / c、`kills > (7 // 2)` → a / b / c / d / e、
  `(-kills // 2) >= -2` → d / f、`((1 + 2) * 2) >= free` → b / c / e，每轮留 2+5+2+3 = 12 点）+
  1 次 `describe_filter`（`(kills // 2) >= 4`）+ 1 次 `compute_aggregates`（`avg(kills + (1 + 2))` = 53 / 6、
  `quantile(free // 2, 50)` = 3.0），共 9 600 次调用、每轮留 12 点、合计 9 600 保留点。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_const_fold.py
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
    MetricAggregate,
    MetricAll,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricNeg,
    MetricQuantile,
    MetricWeighted,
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
PURE_BUDGET_MS = 3000.0  # 800 轮 × 12 次调用（6 fold_constants + 4 filter_by_metrics + describe + compute_aggregates）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 800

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
# 夹具：走查 D / O / P / G / Q 与合成 6 点表（与 test_filter_const_fold.py 同口径）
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
        ("a", {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
        ("d", {"kills": 4, "reclaimed": 0, "steps": 4, "free": 8}),
        ("e", {"kills": 7, "reclaimed": 2, "steps": 1, "free": 6}),
        ("f", {"kills": 2, "reclaimed": 5, "steps": 3, "free": 9}),
    ]
    return [SimpleNamespace(name=n, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 基准：fold_lmkd / fold_memcg / fold_reports / fold_pure
# ---------------------------------------------------------------------------


def bench_fold_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    pts = res.points
    all_ids = _ids(pts)

    w_all = MetricCompare("kills", ">=", MetricBinary("//", 1, 2))  # 折成 kills >= 0.0 → 全 4 点
    w_pair = MetricCompare(
        MetricBinary("//", "reclaimed_file_kb", MetricBinary("+", 50, 50)),
        ">=",
        MetricBinary("*", 2, 4),
    )  # 折成 (reclaimed_file_kb // 100.0) >= 8.0 → P2 / P3
    w_one = MetricCompare("kills", ">", MetricBinary("//", 1, 2))  # 折成 kills > 0.0 → 仅 P0
    w_bp = MetricCompare(
        MetricBinary("//", "backpressure_steps", 2), "==", MetricBinary("+", 1, 0)
    )  # 折成 (backpressure_steps // 2) == 1.0 → P2 / P3

    assert describe_filter(w_all) == "kills >= 0.0"
    assert describe_filter(w_pair) == "(reclaimed_file_kb // 100.0) >= 8.0"
    assert describe_filter(w_one) == "kills > 0.0"
    assert describe_filter(w_bp) == "(backpressure_steps // 2) == 1.0"
    expect = {
        id(w_all): (0, 1, 2, 3),
        id(w_pair): (2, 3),
        id(w_one): (0,),
        id(w_bp): (2, 3),
    }
    wheres = (w_all, w_pair, w_one, w_bp)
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
    assert kept_total == (4 + 2 + 1 + 2) * LMKD_ROUNDS == 2700
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 filter_grid on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "wheres: kills >= (1 // 2) → all 4, "
        "reclaimed_file_kb // (50 + 50) >= (2 * 4) → P2 / P3, "
        "kills > (1 // 2) → P0, "
        "(backpressure_steps // 2) == (1 + 0) → P2 / P3; "
        f"kept points per round=4+2+1+2=9, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("fold_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_fold_memcg() -> None:
    og = _walk_o()
    pg = _walk_p()
    assert len(og) == 6 and len(pg) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    opt = og.points
    ppt = pg.points
    all_o = _ids(opt)
    all_p = _ids(ppt)

    o_pair = MetricCompare(MetricBinary("//", "free_kb", 100), "==", MetricBinary("+", 10, 19))
    o_hi = MetricCompare("free_kb", ">=", MetricBinary("+", 3000, 50))
    p_one = MetricCompare(MetricBinary("//", "free_kb", 25), ">=", MetricBinary("-", 140, 1))
    p_four = MetricCompare("free_kb", ">", MetricBinary("//", 13000, 4))

    assert describe_filter(o_pair) == "(free_kb // 100) == 29.0"
    assert describe_filter(o_hi) == "free_kb >= 3050.0"
    assert describe_filter(p_one) == "(free_kb // 25) >= 139.0"
    assert describe_filter(p_four) == "free_kb > 3250.0"

    cases = (
        (og, o_pair, (2, 4)),
        (og, o_hi, (3, 5)),
        (pg, p_one, (3,)),
        (pg, p_four, (1, 2, 3, 5)),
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
    assert kept_total == (2 + 2 + 1 + 4) * MEMCG_ROUNDS == 2250
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == orig_o == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == orig_p == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 filter_grid on walkthrough O / P 6-point grids, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "wheres: O free_kb // 100 == (10 + 19) → O2 / O4, "
        "O free_kb >= (3000 + 50) → O3 / O5, "
        "P free_kb // 25 >= (140 - 1) → P3, "
        "P free_kb > (13000 // 4) → P1 / P2 / P3 / P5; "
        f"kept points per round=2+2+1+4=9, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("fold_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_fold_reports() -> None:
    cb = _walk_g()
    mq = _walk_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    R = mq.rows
    all_cb = _ids(cb.rows)
    all_q = _ids(R)

    cb_lo = MetricCompare(
        MetricBinary("//", "peak_some", 2), "<=", MetricBinary("+", MetricBinary("+", 6, 6), 1)
    )
    cb_hi = MetricCompare("peak_some", ">=", MetricBinary("*", 15, 2))
    q_three = MetricCompare(MetricBinary("//", "compress_ms", 2), "==", MetricBinary("-", 3, 2))
    q_rec = MetricCompare(
        MetricBinary("//", "total_reclaimed_kb", 100), "==", MetricBinary("+", 5, 6)
    )

    assert describe_filter(cb_lo) == "(peak_some // 2) <= 13.0"
    assert describe_filter(cb_hi) == "peak_some >= 30.0"
    assert describe_filter(q_three) == "(compress_ms // 2) == 1.0"
    assert describe_filter(q_rec) == "(total_reclaimed_kb // 100) == 11.0"

    cases = (
        (cb, cb_lo, (0, 1)),
        (cb, cb_hi, (2, 3)),
        (mq, q_three, (11,)),
        (mq, q_rec, (6, 7)),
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
    assert kept_total == (2 + 2 + 1 + 2) * REPORT_ROUNDS == 1050
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == orig_q_c
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 filter_grid on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "wheres: G peak_some // 2 <= ((6 + 6) + 1) → rows 0 / 1, "
        "G peak_some >= (15 * 2) → rows 2 / 3, "
        "Q compress_ms // 2 == (3 - 2) → row 11, "
        "Q total_reclaimed_kb // 100 == (5 + 6) → rows 6 / 7; "
        f"kept rows per round=2+2+1+2=7, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("fold_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_fold_pure() -> None:
    points = _synth_points()
    a, b, c, d, e, f = points
    assert len(points) == 6

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    f1 = MetricBinary("+", MetricBinary("*", 2, 3), MetricBinary("//", 7, 2))
    f2 = MetricCall("clamp", MetricBinary("-", 10, 3), 0, 5)
    f3 = MetricNeg(MetricBinary("**", 2, 3))
    f4 = MetricCompare(MetricBinary("//", "kills", 2), ">=", MetricBinary("+", 1, 3))
    f5 = MetricAggregate("avg", MetricBinary("+", "kills", MetricBinary("+", 1, 2)))
    f6 = MetricWeighted("wavg", "kills", MetricBinary("+", 1, 2))
    assert fold_constants(f1) == 9.0
    assert fold_constants(f2) == 5.0
    assert fold_constants(f3) == -8.0
    folded_f4 = MetricCompare(MetricBinary("//", "kills", 2), ">=", 4.0)
    assert fold_constants(f4) == folded_f4
    folded_f5 = MetricAggregate("avg", MetricBinary("+", "kills", 3.0))
    assert fold_constants(f5) == folded_f5
    folded_f6 = MetricWeighted("wavg", "kills", 3.0)
    assert fold_constants(f6) == folded_f6

    g1 = MetricCompare(MetricBinary("//", "kills", 2), ">=", 4)
    g2 = MetricCompare("kills", ">", MetricBinary("//", 7, 2))
    g3 = MetricCompare(MetricBinary("//", MetricNeg("kills"), 2), ">=", -2)
    g4 = MetricCompare(MetricBinary("*", MetricBinary("+", 1, 2), 2), ">=", "free")
    assert keep(g1) == (b, c)
    assert keep(g2) == (a, b, c, d, e)
    assert keep(g3) == (d, f)
    assert keep(g4) == (b, c, e)
    assert describe_filter(g1) == "(kills // 2) >= 4"

    agg_a = MetricAggregate("avg", f5.metric)
    agg_b = MetricQuantile(MetricBinary("//", "free", 2), 50)
    agg_expr = MetricAll(
        (MetricCompare(agg_a, ">=", 0), MetricCompare(agg_b, ">=", 0))
    )
    agg_map = compute_aggregates(agg_expr, points, metric_getter=_synth_getter)
    assert list(agg_map) == [folded_f5, MetricQuantile(MetricBinary("//", "free", 2), 50)]
    assert math.isclose(agg_map[folded_f5], 53.0 / 6.0)
    assert agg_map[agg_b] == 3.0

    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        assert fold_constants(f1) == 9.0
        assert fold_constants(f2) == 5.0
        assert fold_constants(f3) == -8.0
        assert fold_constants(f4) == folded_f4
        assert fold_constants(f5) == folded_f5
        assert fold_constants(f6) == folded_f6
        calls_total += 6
        kept = keep(g1)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(g2)
        assert kept == (a, b, c, d, e)
        kept_total += len(kept)
        kept = keep(g3)
        assert kept == (d, f)
        kept_total += len(kept)
        kept = keep(g4)
        assert kept == (b, c, e)
        kept_total += len(kept)
        calls_total += 4
        assert describe_filter(g1) == "(kills // 2) >= 4"
        calls_total += 1
        agg_map = compute_aggregates(agg_expr, points, metric_getter=_synth_getter)
        assert math.isclose(agg_map[folded_f5], 53.0 / 6.0)
        assert agg_map[agg_b] == 3.0
        calls_total += 1

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 12 * PURE_ROUNDS == 9600
    assert kept_total == 12 * PURE_ROUNDS == 9600
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9, 4, 7, 2]
    detail = (
        f"{PURE_ROUNDS} iterations × 12 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "fold_constants=6 ((2 * 3) + (7 // 2) → 9.0, clamp((10 - 3), 0, 5) → 5.0, "
        "-(2 ** 3) → -8.0, kills // 2 >= (1 + 3) → right 4.0, avg(kills + (1 + 2)) → kills + 3.0, "
        "wavg(kills, (1 + 2)) → weight 3.0); "
        "filter_by_metrics=4 (kills // 2 >= 4 → b / c, kills > (7 // 2) → a / b / c / d / e, "
        "(-kills // 2) >= -2 → d / f, ((1 + 2) * 2) >= free → b / c / e); "
        "describe_filter=1 ((kills // 2) >= 4); "
        "compute_aggregates=1 (avg(kills + (1 + 2)) = 53 / 6, quantile(free // 2, 50) = 3.0); "
        f"kept points per round=2+5+2+3=12, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("fold_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_fold_lmkd()
    bench_fold_memcg()
    bench_fold_reports()
    bench_fold_pure()
    if failures:
        print("BENCH FILTER_CONST_FOLD FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_CONST_FOLD ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
