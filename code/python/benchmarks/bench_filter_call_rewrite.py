#!/usr/bin/env python3
"""含指标名的代数化简（第三期：标量函数跨函数改写 + 整数值吸收；7.63）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.48 节（7.63，走查 JP ~ JU）——`memcg_global_filter._simplify_call` 6 → 18 条（7.62 的 6 条之外新增 12 条）：
整数值吸收 10 条（`abs(abs(x)) → abs(x)` + `round` / `floor` / `ceil` 九种互套保留内层调用原对象 `is`）、负号外提 / 偶函数 4 条
（`abs(-x) → abs(x)`、`round(-x) → -round(x)`、`floor(-x) → -ceil(x)`、`ceil(-x) → -floor(x)`）、同负号改极值 2 条
（`min(-a, -b) → -max(a, b)`、`max(-a, -b) → -min(a, b)`）；改写出的新调用经 `_fold_operand` 再归一到不动点；
有意不做 `sqrt(-x)` / `clamp(-x, lo, hi)`、只有一侧带负号的 `min(-a, b)` / `max(b, -a)`、`abs(floor(x))` / `floor(abs(x))`、
`sqrt(sqrt(x))`、CSE、`MetricCompare` 两侧常量布尔化。
每项只在计时循环外构建一次网格 / 报告 / 合成点表与条件节点，计时循环内只调用 `filter_grid` / `filter_by_metrics` /
`describe_filter` / `normalize_filter` / `fold_constants` 并断言结构不变量（点 / 行逐 id 复用、新对象 `is not` 参照、原对象不变）：

- call_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`、`backpressure_steps [0, 0, 2, 2]`、`reclaimed_file_kb [600, 600, 800, 800]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.filter_grid`：`abs(-kills) >= 1`（仅 P0）/ `round(-kills) <= -1`（仅 P0）/
  `floor(-backpressure_steps) <= -2`（P2 / P3）/ `min(-reclaimed_file_kb, -backpressure_steps) <= -800`（P2 / P3），每轮留 1+1+2+2 = 6 点；
- call_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`free_kb [3 250,
  3 375, 3 450, 3 475, 3 250, 3 375]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `floor(-free_kb) <= -3200`（O3 / O5）/ O `abs(-free_kb) >= 3300`（仅 O3）/ P `ceil(-free_kb) <= -3450`（P2 / P3）/
  P `round(floor(free_kb)) >= 3450`（P2 / P3），每轮留 2+1+2+2 = 7 点；
- call_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`total_reclaimed_kb` 行 6 / 7 = 1 100）；150 轮 × 4 次 `filter_grid`：
  G `round(-peak_some) <= -30`（行 2 / 3）/ Q `ceil(-compress_ms) <= -3.0`（行 7 / 11）/
  Q `round(ceil(total_reclaimed_kb)) >= 1100`（行 6 / 7）/ Q `floor(-compress_ms) <= -4.0`（仅行 7），每轮留 2+2+2+1 = 7 行；
- call_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`、`h = 1(a / c / e / f)、2(b / d)`；`kills [5, 8, 9, 4, 7, 2]`、
  `steps [2, 5, 2, 4, 1, 3]`）；800 轮 × 12 次调用：
  4 次 `filter_by_metrics`（`abs(kills * -1) >= 8` → b / c、`floor(steps * -1) <= -3` → b / d / f、
  `min(-kills, -steps) <= -8` → b / c、`round(floor(steps / 2)) >= 2` → b / d，每轮留 2+3+2+2 = 9 点）+
  4 次 `fold_constants`（`abs(kills * -1)` → `MetricCall("abs", "kills")`、`floor(steps * -1)` → `MetricNeg(MetricCall("ceil", "steps"))`、
  `min(-kills, -steps)` → `MetricNeg(MetricCall("max", "kills", "steps"))`、`round(floor(steps))` → `MetricCall("floor", "steps")`）+
  2 次 `describe_filter`（`abs(kills * -1) >= 8` → `abs(kills) >= 8`、`min(-kills, -steps) <= -8` → `-max(kills, steps) <= -8`）+
  2 次 `normalize_filter`（`floor(kills * -1) <= -8` → `MetricCompare(MetricNeg(MetricCall("ceil", "kills")), "<=", -8)`、
  `ceil(floor(steps)) >= 5` → `MetricCompare(MetricCall("floor", "steps"), ">=", 5)`），共 9 600 次调用、每轮留 9 点、合计 7 200 保留点。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_call_rewrite.py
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
    MetricCall,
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
# 夹具：走查 D / O / P / G / Q 与合成 6 点表（与 test_filter_call_rewrite.py 同口径）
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
# 基准：call_lmkd / call_memcg / call_reports / call_pure
# ---------------------------------------------------------------------------


def bench_call_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    pts = res.points
    all_ids = _ids(pts)

    w_abs_neg = MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 1)
    w_round_neg = MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -1)
    w_floor_neg = MetricCompare(MetricCall("floor", MetricNeg("backpressure_steps")), "<=", -2)
    w_min_neg = MetricCompare(
        MetricCall("min", MetricNeg("reclaimed_file_kb"), MetricNeg("backpressure_steps")), "<=", -800
    )

    assert describe_filter(w_abs_neg) == "abs(kills) >= 1"
    assert describe_filter(w_round_neg) == "-round(kills) <= -1"
    assert describe_filter(w_floor_neg) == "-ceil(backpressure_steps) <= -2"
    assert describe_filter(w_min_neg) == "-max(reclaimed_file_kb, backpressure_steps) <= -800"
    expect = {
        id(w_abs_neg): (0,),
        id(w_round_neg): (0,),
        id(w_floor_neg): (2, 3),
        id(w_min_neg): (2, 3),
    }
    wheres = (w_abs_neg, w_round_neg, w_floor_neg, w_min_neg)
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
    assert kept_total == (1 + 1 + 2 + 2) * LMKD_ROUNDS == 1800
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == original_steps == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 filter_grid on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "wheres: abs(-kills) >= 1 → P0, round(-kills) <= -1 → P0, "
        "floor(-backpressure_steps) <= -2 → P2 / P3, "
        "min(-reclaimed_file_kb, -backpressure_steps) <= -800 → P2 / P3; "
        f"kept points per round=1+1+2+2=6, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("call_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_call_memcg() -> None:
    og = _walk_o()
    pg = _walk_p()
    assert len(og) == 6 and len(pg) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    opt = og.points
    ppt = pg.points
    all_o = _ids(opt)
    all_p = _ids(ppt)

    o_floor_neg = MetricCompare(MetricCall("floor", MetricNeg("free_kb")), "<=", -3_200)
    o_abs_neg = MetricCompare(MetricCall("abs", MetricNeg("free_kb")), ">=", 3_300)
    p_ceil_neg = MetricCompare(MetricCall("ceil", MetricNeg("free_kb")), "<=", -3_450)
    p_round_floor = MetricCompare(MetricCall("round", MetricCall("floor", "free_kb")), ">=", 3_450)

    assert describe_filter(o_floor_neg) == "-ceil(free_kb) <= -3200"
    assert describe_filter(o_abs_neg) == "abs(free_kb) >= 3300"
    assert describe_filter(p_ceil_neg) == "-floor(free_kb) <= -3450"
    assert describe_filter(p_round_floor) == "floor(free_kb) >= 3450"

    cases = (
        (og, o_floor_neg, (3, 5)),
        (og, o_abs_neg, (3,)),
        (pg, p_ceil_neg, (2, 3)),
        (pg, p_round_floor, (2, 3)),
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
    assert kept_total == (2 + 1 + 2 + 2) * MEMCG_ROUNDS == 1750
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == orig_o == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == orig_p == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 filter_grid on walkthrough O 6-point and P 6-point grids, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "wheres: O floor(-free_kb) <= -3200 → O3 / O5, O abs(-free_kb) >= 3300 → O3, "
        "P ceil(-free_kb) <= -3450 → P2 / P3, P round(floor(free_kb)) >= 3450 → P2 / P3; "
        f"kept points per round=2+1+2+2=7, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("call_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_call_reports() -> None:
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

    g_round_neg = MetricCompare(MetricCall("round", MetricNeg("peak_some")), "<=", -30)
    q_ceil_neg = MetricCompare(MetricCall("ceil", MetricNeg("compress_ms")), "<=", -3.0)
    q_round_ceil = MetricCompare(
        MetricCall("round", MetricCall("ceil", "total_reclaimed_kb")), ">=", 1_100
    )
    q_floor_neg = MetricCompare(MetricCall("floor", MetricNeg("compress_ms")), "<=", -4.0)

    assert describe_filter(g_round_neg) == "-round(peak_some) <= -30"
    assert describe_filter(q_ceil_neg) == "-floor(compress_ms) <= -3.0"
    assert describe_filter(q_round_ceil) == "ceil(total_reclaimed_kb) >= 1100"
    assert describe_filter(q_floor_neg) == "-ceil(compress_ms) <= -4.0"

    cases = (
        (cb, g_round_neg, (2, 3)),
        (mq, q_ceil_neg, (7, 11)),
        (mq, q_round_ceil, (6, 7)),
        (mq, q_floor_neg, (7,)),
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
    assert kept_total == (2 + 2 + 2 + 1) * REPORT_ROUNDS == 1050
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in mq.rows] == orig_q_c
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 filter_grid on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "wheres: G round(-peak_some) <= -30 → rows 2 / 3, Q ceil(-compress_ms) <= -3.0 → rows 7 / 11, "
        "Q round(ceil(total_reclaimed_kb)) >= 1100 → rows 6 / 7, Q floor(-compress_ms) <= -4.0 → row 7; "
        f"kept rows per round=2+2+2+1=7, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("call_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_call_pure() -> None:
    points = _synth_points()
    a, b, c, d, e, f = points
    assert len(points) == 6
    all_six = (a, b, c, d, e, f)

    def keep(expr):
        return filter_by_metrics(points, expr, metric_getter=_synth_getter)

    f_abs = MetricCompare(MetricCall("abs", MetricBinary("*", "kills", -1)), ">=", 8)
    f_floor = MetricCompare(MetricCall("floor", MetricBinary("*", "steps", -1)), "<=", -3)
    f_min = MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    f_round_floor = MetricCompare(
        MetricCall("round", MetricCall("floor", MetricBinary("/", "steps", 2))), ">=", 2
    )

    assert keep(f_abs) == (b, c)
    assert keep(f_floor) == (b, d, f)
    assert keep(f_min) == (b, c)
    assert keep(f_round_floor) == (b, d)

    fold_abs = MetricCall("abs", MetricBinary("*", "kills", -1))
    fold_floor = MetricCall("floor", MetricBinary("*", "steps", -1))
    fold_min = MetricCall("min", MetricNeg("kills"), MetricNeg("steps"))
    fold_int = MetricCall("round", MetricCall("floor", "steps"))
    want_abs = MetricCall("abs", "kills")
    want_floor = MetricNeg(MetricCall("ceil", "steps"))
    want_min = MetricNeg(MetricCall("max", "kills", "steps"))
    want_int = MetricCall("floor", "steps")
    assert fold_constants(fold_abs) == want_abs
    assert fold_constants(fold_floor) == want_floor
    assert fold_constants(fold_min) == want_min
    assert fold_constants(fold_int) == want_int

    d_abs = MetricCompare(MetricCall("abs", MetricBinary("*", "kills", -1)), ">=", 8)
    d_min = MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    assert describe_filter(d_abs) == "abs(kills) >= 8"
    assert describe_filter(d_min) == "-max(kills, steps) <= -8"

    n_floor = MetricCompare(MetricCall("floor", MetricBinary("*", "kills", -1)), "<=", -8)
    n_ceil = MetricCompare(MetricCall("ceil", MetricCall("floor", "steps")), ">=", 5)
    want_n_floor = MetricCompare(MetricNeg(MetricCall("ceil", "kills")), "<=", -8)
    want_n_ceil = MetricCompare(MetricCall("floor", "steps"), ">=", 5)
    assert normalize_filter(n_floor) == want_n_floor
    assert normalize_filter(n_ceil) == want_n_ceil

    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(PURE_ROUNDS):
        kept = keep(f_abs)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(f_floor)
        assert kept == (b, d, f)
        kept_total += len(kept)
        kept = keep(f_min)
        assert kept == (b, c)
        kept_total += len(kept)
        kept = keep(f_round_floor)
        assert kept == (b, d)
        kept_total += len(kept)
        calls_total += 4
        assert fold_constants(fold_abs) == want_abs
        assert fold_constants(fold_floor) == want_floor
        assert fold_constants(fold_min) == want_min
        assert fold_constants(fold_int) == want_int
        calls_total += 4
        assert describe_filter(d_abs) == "abs(kills) >= 8"
        assert describe_filter(d_min) == "-max(kills, steps) <= -8"
        calls_total += 2
        assert normalize_filter(n_floor) == want_n_floor
        assert normalize_filter(n_ceil) == want_n_ceil
        calls_total += 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 12 * PURE_ROUNDS == 9600
    assert kept_total == 9 * PURE_ROUNDS == 7200
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [5, 8, 9, 4, 7, 2]
    assert keep(f_abs) == (b, c) and len(all_six) == 6
    detail = (
        f"{PURE_ROUNDS} iterations × 12 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "filter_by_metrics=4 (abs(kills * -1) >= 8 → b / c, floor(steps * -1) <= -3 → b / d / f, "
        "min(-kills, -steps) <= -8 → b / c, round(floor(steps / 2)) >= 2 → b / d); "
        "fold_constants=4 (abs(kills * -1) → MetricCall('abs', 'kills'), floor(steps * -1) → "
        "MetricNeg(MetricCall('ceil', 'steps')), min(-kills, -steps) → MetricNeg(MetricCall('max', 'kills', 'steps')), "
        "round(floor(steps)) → MetricCall('floor', 'steps')); "
        "describe_filter=2 (abs(kills * -1) >= 8 → 'abs(kills) >= 8', min(-kills, -steps) <= -8 → '-max(kills, steps) <= -8'); "
        "normalize_filter=2 (floor(kills * -1) <= -8 → MetricCompare(MetricNeg(MetricCall('ceil', 'kills')), '<=', -8), "
        "ceil(floor(steps)) >= 5 → MetricCompare(MetricCall('floor', 'steps'), '>=', 5)); "
        f"kept points per round=2+3+2+2=9, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("call_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_call_lmkd()
    bench_call_memcg()
    bench_call_reports()
    bench_call_pure()
    if failures:
        print("BENCH FILTER_CALL_REWRITE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_CALL_REWRITE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
