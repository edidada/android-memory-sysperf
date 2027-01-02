#!/usr/bin/env python3
"""含指标名的代数化简（7.61）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.46 节（7.61，走查 JD ~ JI）——`memcg_global_filter` 的 `_fold_operand`（`MetricBinary` 分支）
在「两侧不都是数值常量」时调用 `_simplify_binary(op, left, right)`（12 条规则：恒等 7 条 `x + 0 / 0 + x / x - 0 /
x * 1 / 1 * x / x / 1 / x ** 1 → x`、常量化 4 条 `x - x / x * 0 / 0 * x → 0.0` 与 `x ** 0 → 1.0`、改写 1 条
`0 - x → MetricNeg(x)`；两侧都是常量仍常量求值优先；不做 `x / x` / `0 / x` / `x // 1` / `x % 1` / 双重取反消去）。
每项只在计时循环外构建一次网格 / 报告 / 合成点表与条件节点，计时循环内只调用 `filter_grid` / `filter_by_metrics` /
`describe_filter` / `normalize_filter` / `fold_constants` 并断言结构不变量（点 / 行逐 id 复用、新对象 `is not` 参照、原对象不变）：

- alg_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`、`backpressure_steps [0, 0, 2, 2]`）；300 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`kills + 0 >= 1`（仅 P0）/ `backpressure_steps * 1 >= 2`（P2 / P3）/
  `kills - kills == 0`（全 4 点）/ `backpressure_steps ** 0 == 1`（全 4 点），每轮留 1+2+4+4 = 11 点；
- alg_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250,
  3 375, 3 450, 3 475, 3 250, 3 375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `free_kb + 0 >= 2900`（O2 / O3 / O4 / O5）/ O `free_kb * 1 >= 3150`（O3 / O5）/
  P `free_kb / 1 >= 3375`（P1 / P2 / P3 / P5）/ P `0 - free_kb <= -3450`（P2 / P3），每轮留 4+2+4+2 = 12 点；
- alg_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb` 行 6 / 7 = 1 100）；150 轮 × 4 次 `filter_grid`：
  G `peak_some + 0 >= 30`（行 2 / 3）/ Q `compress_ms * 1 > 0`（行 7 / 11）/ Q `compress_ms - 0 >= 3.0`（行 7 / 11）/
  Q `total_reclaimed_kb * 1 >= 1100`（行 6 / 7），每轮留 2+2+2+2 = 8 行；
- alg_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`、`h = 1(a / c / e / f)、2(b / d)`；`kills [5, 8, 9, 4, 7, 2]`、
  `reclaimed [3, 4, 3, 0, 2, 5]`、`steps [2, 5, 2, 4, 1, 3]`、`free [10, 3, 5, 8, 6, 9]`）；800 轮 × 12 次调用：
  4 次 `filter_by_metrics`（`kills + 0 >= 8` → b / c、`kills * 1 >= 8` → b / c、`0 - kills >= -5` → a / d / f、
  `kills - kills == 0` → 全 6 点，每轮留 2+2+3+6 = 13 点）+ 4 次 `fold_constants`（`kills + 0` → `"kills"`、
  `(kills + steps) * 1` → 原 `inner` 对象、`kills - kills` → `0.0`、`0 - kills` → `MetricNeg("kills")`）+
  2 次 `describe_filter`（`kills + 0 >= 1` → `kills >= 1`、`kills - kills == 0` → `0.0 == 0`）+
  2 次 `normalize_filter`（`kills * 1 >= 1` → `MetricCompare("kills", ">=", 1)`、`0 - kills <= -2` →
  `MetricCompare(MetricNeg("kills"), "<=", -2)`），共 9 600 次调用、每轮留 13 点、合计 10 400 保留点。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_algebra_simplify.py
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
    MetricNeg,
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
ZRAM = "memcg.zram_limit_kb"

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
# 夹具：走查 D / O / P / G / Q 与合成 6 点表（与 test_filter_algebra_simplify.py 同口径）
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
# 基准：alg_lmkd / alg_memcg / alg_reports / alg_pure
# ---------------------------------------------------------------------------


def bench_alg_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    pts = res.points
    all_ids = _ids(pts)

    w_plus = MetricCompare(MetricBinary("+", "kills", 0), ">=", 1)
    w_mul = MetricCompare(MetricBinary("*", "backpressure_steps", 1), ">=", 2)
    w_cancel = MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)
    w_pow = MetricCompare(MetricBinary("**", "backpressure_steps", 0), "==", 1)

    assert describe_filter(w_plus) == "kills >= 1"
    assert describe_filter(w_mul) == "backpressure_steps >= 2"
    assert describe_filter(w_cancel) == "0.0 == 0"
    assert describe_filter(w_pow) == "1.0 == 1"
    expect = {
        id(w_plus): (0,),
        id(w_mul): (2, 3),
        id(w_cancel): (0, 1, 2, 3),
        id(w_pow): (0, 1, 2, 3),
    }
    wheres = (w_plus, w_mul, w_cancel, w_pow)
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
    assert kept_total == (1 + 2 + 4 + 4) * LMKD_ROUNDS == 3300
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 filter_grid on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "wheres: kills + 0 >= 1 → P0, backpressure_steps * 1 >= 2 → P2 / P3, "
        "kills - kills == 0 → all 4, backpressure_steps ** 0 == 1 → all 4; "
        f"kept points per round=1+2+4+4=11, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("alg_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_alg_memcg() -> None:
    og = _walk_o()
    pg = _walk_p()
    assert len(og) == 6 and len(pg) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    opt = og.points
    ppt = pg.points
    all_o = _ids(opt)
    all_p = _ids(ppt)

    o_plus = MetricCompare(MetricBinary("+", "free_kb", 0), ">=", 2_900)
    o_mul = MetricCompare(MetricBinary("*", "free_kb", 1), ">=", 3_150)
    p_div = MetricCompare(MetricBinary("/", "free_kb", 1), ">=", 3_375)
    p_neg = MetricCompare(MetricBinary("-", 0, "free_kb"), "<=", -3_450)

    assert describe_filter(o_plus) == "free_kb >= 2900"
    assert describe_filter(o_mul) == "free_kb >= 3150"
    assert describe_filter(p_div) == "free_kb >= 3375"
    assert describe_filter(p_neg) == "-free_kb <= -3450"

    cases = (
        (og, o_plus, (2, 3, 4, 5)),
        (og, o_mul, (3, 5)),
        (pg, p_div, (1, 2, 3, 5)),
        (pg, p_neg, (2, 3)),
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
    assert kept_total == (4 + 2 + 4 + 2) * MEMCG_ROUNDS == 3000
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == orig_o == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == orig_p == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 filter_grid on walkthrough O 6-point and P 6-point grids, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "wheres: O free_kb + 0 >= 2900 → O2 / O3 / O4 / O5, O free_kb * 1 >= 3150 → O3 / O5, "
        "P free_kb / 1 >= 3375 → P1 / P2 / P3 / P5, P 0 - free_kb <= -3450 → P2 / P3; "
        f"kept points per round=4+2+4+2=12, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("alg_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_alg_reports() -> None:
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

    g_plus = MetricCompare(MetricBinary("+", "peak_some", 0), ">=", 30)
    q_mul = MetricCompare(MetricBinary("*", "compress_ms", 1), ">", 0)
    q_sub = MetricCompare(MetricBinary("-", "compress_ms", 0), ">=", 3.0)
    q_rec = MetricCompare(MetricBinary("*", "total_reclaimed_kb", 1), ">=", 1_100)

    assert describe_filter(g_plus) == "peak_some >= 30"
    assert describe_filter(q_mul) == "compress_ms > 0"
    assert describe_filter(q_sub) == "compress_ms >= 3.0"
    assert describe_filter(q_rec) == "total_reclaimed_kb >= 1100"

    cases = (
        (cb, g_plus, (2, 3)),
        (mq, q_mul, (7, 11)),
        (mq, q_sub, (7, 11)),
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
    assert kept_total == (2 + 2 + 2 + 2) * REPORT_ROUNDS == 1200
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == orig_q_c
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 filter_grid on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "wheres: G peak_some + 0 >= 30 → rows 2 / 3, Q compress_ms * 1 > 0 → rows 7 / 11, "
        "Q compress_ms - 0 >= 3.0 → rows 7 / 11, Q total_reclaimed_kb * 1 >= 1100 → rows 6 / 7; "
        f"kept rows per round=2+2+2+2=8, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("alg_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_alg_pure() -> None:
    points = _synth_points()
    a, b, c, d, e, f = points
    assert len(points) == 6
    all_six = (a, b, c, d, e, f)

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    f_plus = MetricCompare(MetricBinary("+", "kills", 0), ">=", 8)
    f_mul = MetricCompare(MetricBinary("*", "kills", 1), ">=", 8)
    f_neg = MetricCompare(MetricBinary("-", 0, "kills"), ">=", -5)
    f_cancel = MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)

    assert keep(f_plus) == (b, c)
    assert keep(f_mul) == (b, c)
    assert keep(f_neg) == (a, d, f)
    assert keep(f_cancel) == all_six

    inner = MetricBinary("+", "kills", "steps")
    fold_plus = MetricBinary("+", "kills", 0)
    fold_mul = MetricBinary("*", inner, 1)
    fold_cancel = MetricBinary("-", "kills", "kills")
    fold_neg = MetricBinary("-", 0, "kills")
    assert fold_constants(fold_plus) == "kills"
    assert fold_constants(fold_mul) is inner
    assert fold_constants(fold_cancel) == 0.0
    assert fold_constants(fold_neg) == MetricNeg("kills")

    d_plus = MetricCompare(MetricBinary("+", "kills", 0), ">=", 1)
    d_cancel = MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)
    assert describe_filter(d_plus) == "kills >= 1"
    assert describe_filter(d_cancel) == "0.0 == 0"

    n_mul = MetricCompare(MetricBinary("*", "kills", 1), ">=", 1)
    n_neg = MetricCompare(MetricBinary("-", 0, "kills"), "<=", -2)
    want_n_mul = MetricCompare("kills", ">=", 1)
    want_n_neg = MetricCompare(MetricNeg("kills"), "<=", -2)
    assert normalize_filter(n_mul) == want_n_mul
    assert normalize_filter(n_neg) == want_n_neg

    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(f_plus)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(f_mul)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(f_neg)
        assert kept == (a, d, f)
        kept_total += len(kept)
        kept = keep(f_cancel)
        assert kept == all_six
        kept_total += len(kept)
        calls_total += 4
        assert fold_constants(fold_plus) == "kills"
        assert fold_constants(fold_mul) is inner
        assert fold_constants(fold_cancel) == 0.0
        assert fold_constants(fold_neg) == MetricNeg("kills")
        calls_total += 4
        assert describe_filter(d_plus) == "kills >= 1"
        assert describe_filter(d_cancel) == "0.0 == 0"
        calls_total += 2
        assert normalize_filter(n_mul) == want_n_mul
        assert normalize_filter(n_neg) == want_n_neg
        calls_total += 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 12 * PURE_ROUNDS == 9600
    assert kept_total == 13 * PURE_ROUNDS == 10400
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9, 4, 7, 2]
    detail = (
        f"{PURE_ROUNDS} iterations × 12 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "filter_by_metrics=4 (kills + 0 >= 8 → b / c, kills * 1 >= 8 → b / c, "
        "0 - kills >= -5 → a / d / f, kills - kills == 0 → all 6); "
        "fold_constants=4 (kills + 0 → 'kills', (kills + steps) * 1 → inner object, "
        "kills - kills → 0.0, 0 - kills → MetricNeg('kills')); "
        "describe_filter=2 (kills + 0 >= 1 → 'kills >= 1', kills - kills == 0 → '0.0 == 0'); "
        "normalize_filter=2 (kills * 1 >= 1 → MetricCompare('kills', '>=', 1), "
        "0 - kills <= -2 → MetricCompare(MetricNeg('kills'), '<=', -2)); "
        f"kept points per round=2+2+3+6=13, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("alg_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_alg_lmkd()
    bench_alg_memcg()
    bench_alg_reports()
    bench_alg_pure()
    if failures:
        print("BENCH FILTER_ALGEBRA_SIMPLIFY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_ALGEBRA_SIMPLIFY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
