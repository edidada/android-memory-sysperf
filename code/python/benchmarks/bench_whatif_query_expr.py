#!/usr/bin/env python3
"""最优性查询三入口接纳排序键表达式（`best_point` / `pareto` / `score`；7.66）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.51 节（7.66，走查 KH ~ KM）——`whatif_query.best_point / pareto / score` 与六个结果类的
`best / pareto / score` 接纳 7.65 的十类排序键表达式节点（分组聚合 / 嵌套聚合 / 逐点算术 / 折指标名 / 折常量）：
每项只在计时循环外构建一次网格 / 报告 / 合成点表与表达式节点，计时循环内只调用 `best / pareto / score`，
并断言结果（原有点 / 行对象逐 id 复用、分数与顺序）与输入不变量（原结果不被修改）以及线性复杂度（取数次数 O(点数)）：

- qexpr_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`）；300 轮 × 6 次 `WhatIfResult.best / pareto / score`：
  `best(avg_by(SOME, kills))` → P2、`best(avg_by(SOME, kills), minimize=False)` → P0、
  `pareto([avg_by(SOME, kills), kills])` → P2、`pareto([avg_by(SOME, kills), kills], maximize=["kills"])` → P0 / P2、
  `score({avg_by(SOME, kills): 1.0})` → P2 / P3 / P0 / P1（0 / 0 / 1 / 1）、
  `score({avg_by(SOME, kills): 1.0, kills: 1.0})` → P2 / P3 / P1 / P0（0 / 0 / 1 / 2），
  每轮返回 1+1+1+2+4+4 = 13 项；
- qexpr_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）；250 轮 × 6 次 `MemcgWhatIfResult.*`：
  `best(avg_by(BG_HIGH, free_kb))` → O0、`best(..., minimize=False)` → O2、
  `pareto([avg_by(BG_HIGH, free_kb), free_kb])` → O0、`pareto(..., maximize=[avg_by(BG_HIGH, free_kb)])` → O0 / O2、
  `score({avg_by(BG_HIGH, free_kb): 1.0})` → O0 / O1 / O4 / O5 / O2 / O3（0 / 0 / 0.823529 / 0.823529 / 1 / 1）、
  `score({avg_by(BG_HIGH, free_kb): 1.0, free_kb: 1.0})` → O0 / O1 / O4 / O2 / O5 / O3，
  每轮返回 1+1+1+2+6+6 = 17 项；
- qexpr_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）；150 轮 × 6 次报告类 `pareto / score`：
  G `pareto([avg_by(SOME, peak_some), peak_some])` → 行 0、G `pareto(..., maximize=[avg_by(SOME, peak_some)])` → 行 0 / 2、
  G `score({avg_by(SOME, peak_some): 1.0, peak_some: 1.0})` → 4 行（0 / 0.3 / 1.7 / 2）、
  Q `pareto([avg_by(BG_HIGH, total_reclaimed_kb), total_reclaimed_kb], maximize=[avg_by(BG_HIGH, total_reclaimed_kb)])` → 行 0 / 4、
  Q `score({avg_by(BG_HIGH, total_reclaimed_kb): 1.0})` → 12 行（行 0~3 0.0 起）、
  Q `score({total_reclaimed_kb: 1.0}, maximize=["total_reclaimed_kb"])` → 12 行（行 6/7 0.0 起），
  每轮返回 1+2+4+2+12+12 = 33 项；
- qexpr_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`；`kills [4, 8, 10, 9, 6, 3]`）与无 params 5 点表（轴放 summary）；
  800 轮 × 8 次调用：
  `best_point(avg_by(g, kills))` → a、`best_point(kills − avg_by(g, kills), minimize=False)` → c、
  `pareto([avg_by(g, kills), kills − avg_by(g, kills)])` → a / f、`pareto(..., maximize=avg_by(g, kills))` → f、
  `score({avg_by(g, kills): 1.0, kills: 1.0})` → 6 项 a / e / b / f / d / c（0.142857 / 0.428571 / 0.714286 / 1 / 1.857143 / 2）、
  `score({kills − kills: 1.0})` → 6 项 a ~ f 全 0.0、
  `best_point(avg_by(g, kills), axis_getter=summary)` → p1、`score({avg_by(g, kills): 1.0}, axis_getter=summary)` → 5 项（0 / 0 / 0 / 1 / 1）；
  循环外另做线性复杂度断言：折常量键 0 次取数（与点数无关），裸指标名恰 n 次，表达式键 ≤ 2n 次 / ≤ 3n 次（O(点数)）。

用法（在 code/python 目录下）:
    python benchmarks/bench_whatif_query_expr.py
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
    MetricGroupAggregate,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402
from sysperf.whatif_query import best_point, pareto, score  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 6 次 best / pareto / score（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 6 次 best / pareto / score（走查 O 6 点网格）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 6 次报告类 pareto / score（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 800 轮 × 8 次调用（纯层 best_point / pareto / score + 自定义 axis_getter）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 800

SOME = "backpressure.some_threshold"
BG_HIGH = "group.bg.high_kb"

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


def _close_seq(actual, expected, tol: float = 1e-6) -> bool:
    return len(actual) == len(expected) and all(
        abs(float(a) - float(b)) <= tol for a, b in zip(actual, expected)
    )


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / G / Q 与合成点表（与 test_whatif_query_expr.py 同口径）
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


def _walk_o():
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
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


def _flat_axis_points():
    rows = [
        ("p1", "X", 1, 5),
        ("p2", "X", 1, 7),
        ("p3", "X", 2, 4),
        ("p4", "Y", 1, 9),
        ("p5", "Y", 1, 3),
    ]
    return [SimpleNamespace(name=n, summary={"g": g, "h": h, "kills": k}) for n, g, h, k in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _synth_axis(point, name):
    return point.summary[name]


# ---------------------------------------------------------------------------
# 基准：qexpr_lmkd / qexpr_memcg / qexpr_reports / qexpr_pure
# ---------------------------------------------------------------------------


def bench_qexpr_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    pts = res.points
    all_ids = _ids(pts)
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")

    assert res.best(G_SOME) is pts[2]
    assert res.best(G_SOME, minimize=False) is pts[0]
    assert _ids(res.pareto([G_SOME, "kills"])) == (id(pts[2]),)
    assert _ids(res.pareto([G_SOME, "kills"], maximize=["kills"])) == (id(pts[0]), id(pts[2]))
    r1 = res.score({G_SOME: 1.0})
    assert _ids([p for p, _v in r1]) == (id(pts[2]), id(pts[3]), id(pts[0]), id(pts[1]))
    assert _close_seq([v for _p, v in r1], [0.0, 0.0, 1.0, 1.0])
    r2 = res.score({G_SOME: 1.0, "kills": 1.0})
    assert _ids([p for p, _v in r2]) == (id(pts[2]), id(pts[3]), id(pts[1]), id(pts[0]))
    assert _close_seq([v for _p, v in r2], [0.0, 0.0, 1.0, 2.0])
    original_kills = res.values("kills")

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(LMKD_ROUNDS):
        assert res.best(G_SOME) is pts[2]
        items_total += 1
        assert res.best(G_SOME, minimize=False) is pts[0]
        items_total += 1
        assert _ids(res.pareto([G_SOME, "kills"])) == (id(pts[2]),)
        items_total += 1
        assert _ids(res.pareto([G_SOME, "kills"], maximize=["kills"])) == (id(pts[0]), id(pts[2]))
        items_total += 2
        ranked = res.score({G_SOME: 1.0})
        assert _ids([p for p, _v in ranked]) == (id(pts[2]), id(pts[3]), id(pts[0]), id(pts[1]))
        assert _close_seq([v for _p, v in ranked], [0.0, 0.0, 1.0, 1.0])
        items_total += len(ranked)
        ranked = res.score({G_SOME: 1.0, "kills": 1.0})
        assert _ids([p for p, _v in ranked]) == (id(pts[2]), id(pts[3]), id(pts[1]), id(pts[0]))
        assert _close_seq([v for _p, v in ranked], [0.0, 0.0, 1.0, 2.0])
        items_total += len(ranked)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * LMKD_ROUNDS == 1800
    assert items_total == (1 + 1 + 1 + 2 + 4 + 4) * LMKD_ROUNDS == 3900
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 6 best / pareto / score on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "calls: best(avg_by(SOME, kills)) → P2, best(avg_by(SOME, kills), minimize=False) → P0, "
        "pareto([avg_by(SOME, kills), kills]) → P2, "
        "pareto([avg_by(SOME, kills), kills], maximize=['kills']) → P0 / P2, "
        "score({avg_by(SOME, kills): 1.0}) → P2 / P3 / P0 / P1 (0 / 0 / 1 / 1), "
        "score({avg_by(SOME, kills): 1.0, kills: 1.0}) → P2 / P3 / P1 / P0 (0 / 0 / 1 / 2); "
        f"returned items per round=1+1+1+2+4+4=13, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qexpr_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_qexpr_memcg() -> None:
    o = _walk_o()
    assert len(o) == 6
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    pts = o.points
    all_ids = _ids(pts)
    G_O = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")

    assert o.best(G_O) is pts[0]
    assert o.best(G_O, minimize=False) is pts[2]
    assert _ids(o.pareto([G_O, "free_kb"])) == (id(pts[0]),)
    assert _ids(o.pareto([G_O, "free_kb"], maximize=[G_O])) == (id(pts[0]), id(pts[2]))
    r1 = o.score({G_O: 1.0})
    want_r1_ids = tuple(id(pts[i]) for i in (0, 1, 4, 5, 2, 3))
    want_r1_vals = [0.0, 0.0, 0.823529, 0.823529, 1.0, 1.0]
    assert _ids([p for p, _v in r1]) == want_r1_ids
    assert _close_seq([v for _p, v in r1], want_r1_vals)
    r2 = o.score({G_O: 1.0, "free_kb": 1.0})
    want_r2_ids = tuple(id(pts[i]) for i in (0, 1, 4, 2, 5, 3))
    want_r2_vals = [0.0, 0.0, 1.131222, 1.307692, 1.59276, 2.0]
    assert _ids([p for p, _v in r2]) == want_r2_ids
    assert _close_seq([v for _p, v in r2], want_r2_vals)
    original_free = o.values("free_kb")

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(MEMCG_ROUNDS):
        assert o.best(G_O) is pts[0]
        items_total += 1
        assert o.best(G_O, minimize=False) is pts[2]
        items_total += 1
        assert _ids(o.pareto([G_O, "free_kb"])) == (id(pts[0]),)
        items_total += 1
        assert _ids(o.pareto([G_O, "free_kb"], maximize=[G_O])) == (id(pts[0]), id(pts[2]))
        items_total += 2
        ranked = o.score({G_O: 1.0})
        assert _ids([p for p, _v in ranked]) == want_r1_ids
        assert _close_seq([v for _p, v in ranked], want_r1_vals)
        items_total += len(ranked)
        ranked = o.score({G_O: 1.0, "free_kb": 1.0})
        assert _ids([p for p, _v in ranked]) == want_r2_ids
        assert _close_seq([v for _p, v in ranked], want_r2_vals)
        items_total += len(ranked)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * MEMCG_ROUNDS == 1500
    assert items_total == (1 + 1 + 1 + 2 + 6 + 6) * MEMCG_ROUNDS == 4250
    assert len(o) == 6 and _ids(o.points) == all_ids
    assert o.values("free_kb") == original_free == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 6 best / pareto / score on walkthrough O 6-point grid, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "calls: best(avg_by(BG_HIGH, free_kb)) → O0, best(..., minimize=False) → O2, "
        "pareto([avg_by(BG_HIGH, free_kb), free_kb]) → O0, "
        "pareto(..., maximize=[avg_by(BG_HIGH, free_kb)]) → O0 / O2, "
        "score({avg_by(BG_HIGH, free_kb): 1.0}) → O0 / O1 / O4 / O5 / O2 / O3 (0 / 0 / 0.823529 / 0.823529 / 1 / 1), "
        "score({avg_by(BG_HIGH, free_kb): 1.0, free_kb: 1.0}) → O0 / O1 / O4 / O2 / O5 / O3 (0 / 0 / 1.131222 / 1.307692 / 1.59276 / 2); "
        f"returned items per round=1+1+1+2+6+6=17, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qexpr_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_qexpr_reports() -> None:
    cb = _walk_g()
    mq = _walk_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    R = mq.rows
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    all_cb = _ids(cb.rows)
    all_q = _ids(R)
    g_avg = MetricGroupAggregate("avg_by", SOME, "peak_some")
    q_g = MetricGroupAggregate("avg_by", BG_HIGH, "total_reclaimed_kb")

    assert _ids(cb.pareto([g_avg, "peak_some"])) == (id(cb.rows[0]),)
    assert _ids(cb.pareto([g_avg, "peak_some"], maximize=[g_avg])) == (
        id(cb.rows[0]),
        id(cb.rows[2]),
    )
    g_ranked = cb.score({g_avg: 1.0, "peak_some": 1.0})
    g_ids = _ids([row for row, _v in g_ranked])
    g_vals = [v for _r, v in g_ranked]
    assert _close_seq(g_vals, [0.0, 0.3, 1.7, 2.0])
    q_front = mq.pareto([q_g, "total_reclaimed_kb"], maximize=[q_g])
    assert _ids(q_front) == (id(R[0]), id(R[4]))
    q_ranked1 = mq.score({q_g: 1.0})
    q1_ids = _ids([row for row, _v in q_ranked1])
    q1_vals = [v for _r, v in q_ranked1]
    assert q1_ids == tuple(id(R[i]) for i in (0, 1, 2, 3, 8, 9, 10, 11, 4, 5, 6, 7))
    assert _close_seq(q1_vals, [0.0, 0.0, 0.0, 0.0, 0.769231, 0.769231, 0.769231, 0.769231, 1.0, 1.0, 1.0, 1.0])
    q_ranked2 = mq.score({"total_reclaimed_kb": 1.0}, maximize=["total_reclaimed_kb"])
    q2_ids = _ids([row for row, _v in q_ranked2])
    q2_vals = [v for _r, v in q_ranked2]
    assert q2_ids == tuple(id(R[i]) for i in (6, 7, 10, 11, 4, 5, 8, 9, 0, 1, 2, 3))
    assert _close_seq(q2_vals, [0.0, 0.0, 0.272727, 0.272727, 0.818182, 0.818182, 0.818182, 0.818182, 1.0, 1.0, 1.0, 1.0])
    orig_cb_peak = [r.peak_some for r in cb.rows]
    orig_q_rec = [r.total_reclaimed_kb for r in mq.rows]

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(REPORT_ROUNDS):
        assert _ids(cb.pareto([g_avg, "peak_some"])) == (id(cb.rows[0]),)
        items_total += 1
        assert _ids(cb.pareto([g_avg, "peak_some"], maximize=[g_avg])) == (
            id(cb.rows[0]),
            id(cb.rows[2]),
        )
        items_total += 2
        ranked = cb.score({g_avg: 1.0, "peak_some": 1.0})
        assert _ids([row for row, _v in ranked]) == g_ids and _close_seq([v for _r, v in ranked], g_vals)
        items_total += len(ranked)
        assert _ids(mq.pareto([q_g, "total_reclaimed_kb"], maximize=[q_g])) == (id(R[0]), id(R[4]))
        items_total += 2
        ranked = mq.score({q_g: 1.0})
        assert _ids([row for row, _v in ranked]) == q1_ids and _close_seq([v for _r, v in ranked], q1_vals)
        items_total += len(ranked)
        ranked = mq.score({"total_reclaimed_kb": 1.0}, maximize=["total_reclaimed_kb"])
        assert _ids([row for row, _v in ranked]) == q2_ids and _close_seq([v for _r, v in ranked], q2_vals)
        items_total += len(ranked)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * REPORT_ROUNDS == 900
    assert items_total == (1 + 2 + 4 + 2 + 12 + 12) * REPORT_ROUNDS == 4950
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == orig_q_rec
    detail = (
        f"{REPORT_ROUNDS} iterations × 6 report pareto / score on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "calls: G pareto([avg_by(SOME, peak_some), peak_some]) → row 0, "
        "G pareto(..., maximize=[avg_by(SOME, peak_some)]) → rows 0 / 2, "
        "G score({avg_by(SOME, peak_some): 1.0, peak_some: 1.0}) → rows r0~r3 (0 / 0.3 / 1.7 / 2), "
        "Q pareto([avg_by(BG_HIGH, total_reclaimed_kb), total_reclaimed_kb], maximize=[avg_by(BG_HIGH, total_reclaimed_kb)]) → rows 0 / 4, "
        "Q score({avg_by(BG_HIGH, total_reclaimed_kb): 1.0}) → rows 0~3 zeros first, rows 4~7 ones last, "
        "Q score({total_reclaimed_kb: 1.0}, maximize=['total_reclaimed_kb']) → rows 6 / 7 zeros first, rows 0~3 ones last; "
        f"returned items per round=1+2+4+2+12+12=33, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qexpr_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_qexpr_pure() -> None:
    points = _nested_points()
    a, b, c, d, e, f = points
    assert len(points) == 6
    flat = _flat_axis_points()
    assert len(flat) == 5
    G = MetricGroupAggregate("avg_by", "g", "kills")
    diff = MetricBinary("-", "kills", G)
    zero = MetricBinary("-", "kills", "kills")
    flat_g = MetricGroupAggregate("avg_by", "g", "kills")

    assert best_point(points, G, metric_value=_synth_getter) is a
    assert best_point(points, diff, minimize=False, metric_value=_synth_getter) is c
    assert pareto(points, [G, diff], metric_value=_synth_getter) == [a, f]
    assert pareto(points, [G, diff], maximize=G, metric_value=_synth_getter) == [f]
    r1 = score(points, {G: 1.0, "kills": 1.0}, metric_value=_synth_getter)
    want_names = ["a", "e", "b", "f", "d", "c"]
    want_vals = [0.142857, 0.428571, 0.714286, 1.0, 1.857143, 2.0]
    assert [p.name for p, _v in r1] == want_names and _close_seq([v for _p, v in r1], want_vals)
    r2 = score(points, {zero: 1.0}, metric_value=_synth_getter)
    assert [p.name for p, _v in r2] == ["a", "b", "c", "d", "e", "f"]
    assert _close_seq([v for _p, v in r2], [0.0] * 6)
    assert (
        best_point(flat, flat_g, metric_value=_synth_getter, axis_getter=_synth_axis) is flat[0]
    )
    r3 = score(flat, {flat_g: 1.0}, metric_value=_synth_getter, axis_getter=_synth_axis)
    assert [p.name for p, _v in r3] == ["p1", "p2", "p3", "p4", "p5"]
    assert _close_seq([v for _p, v in r3], [0.0, 0.0, 0.0, 1.0, 1.0])

    # 线性复杂度断言：常量键 0 次取数（与点数无关），裸指标名恰 n 次，表达式键 ≤ 2n / ≤ 3n 次
    counts = {"n": 0}

    def counting_getter(point, metric):
        counts["n"] += 1
        return _synth_getter(point, metric)

    counts["n"] = 0
    best_point(points, zero, metric_value=counting_getter)
    assert counts["n"] == 0
    counts["n"] = 0
    pareto(points, [zero], metric_value=counting_getter)
    assert counts["n"] == 0
    counts["n"] = 0
    score(points, {zero: 1.0}, metric_value=counting_getter)
    assert counts["n"] == 0
    counts["n"] = 0
    best_point(points, "kills", metric_value=counting_getter)
    assert counts["n"] == 6
    counts["n"] = 0
    best_point(points, diff, metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    pareto(points, [G, diff], metric_value=counting_getter)
    assert counts["n"] <= 18
    counts["n"] = 0
    pareto(points, ["kills", G], metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    score(points, {G: 1.0, "kills": 1.0}, metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    score(points, {G: 1.0}, metric_value=counting_getter)
    assert counts["n"] <= 6
    assert len(r1) == 6 and len(r2) == 6 and len(r3) == 5
    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(PURE_ROUNDS):
        assert best_point(points, G, metric_value=_synth_getter) is a
        items_total += 1
        assert best_point(points, diff, minimize=False, metric_value=_synth_getter) is c
        items_total += 1
        front = pareto(points, [G, diff], metric_value=_synth_getter)
        assert [p.name for p in front] == ["a", "f"]
        items_total += len(front)
        front = pareto(points, [G, diff], maximize=G, metric_value=_synth_getter)
        assert [p.name for p in front] == ["f"]
        items_total += len(front)
        ranked = score(points, {G: 1.0, "kills": 1.0}, metric_value=_synth_getter)
        assert [p.name for p, _v in ranked] == want_names
        assert _close_seq([v for _p, v in ranked], want_vals)
        items_total += len(ranked)
        ranked = score(points, {zero: 1.0}, metric_value=_synth_getter)
        assert [p.name for p, _v in ranked] == ["a", "b", "c", "d", "e", "f"]
        assert _close_seq([v for _p, v in ranked], [0.0] * 6)
        items_total += len(ranked)
        assert (
            best_point(flat, flat_g, metric_value=_synth_getter, axis_getter=_synth_axis)
            is flat[0]
        )
        items_total += 1
        ranked = score(flat, {flat_g: 1.0}, metric_value=_synth_getter, axis_getter=_synth_axis)
        assert [p.name for p, _v in ranked] == ["p1", "p2", "p3", "p4", "p5"]
        assert _close_seq([v for _p, v in ranked], [0.0, 0.0, 0.0, 1.0, 1.0])
        items_total += len(ranked)
        calls_total += 8

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * PURE_ROUNDS == 6400
    assert items_total == (1 + 1 + 2 + 1 + 6 + 6 + 1 + 5) * PURE_ROUNDS == 18400
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [4, 8, 10, 9, 6, 3]
    detail = (
        f"{PURE_ROUNDS} iterations × 8 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "best_point=2 (avg_by(g, kills) → a; kills − avg_by(g, kills), minimize=False → c), "
        "pareto=2 ([avg_by(g, kills), kills − avg_by(g, kills)] → a / f; maximize=avg_by(g, kills) → f), "
        "score=2 ({avg_by(g, kills): 1.0, kills: 1.0} → a / e / b / f / d / c on 6 pts; {kills − kills: 1.0} → a ~ f all 0.0), "
        "axis_getter: best_point(avg_by(g, kills)) → p1, score({avg_by(g, kills): 1.0}) → p1 / p2 / p3 / p4 / p5 (0 / 0 / 0 / 1 / 1) on 5 flat pts; "
        "linearity: getter calls == 0 for kills − kills (best / pareto / score), == 6 for kills, ≤ 12 for kills − avg_by(g, kills), "
        "≤ 18 for pareto([avg_by(g, kills), kills − avg_by(g, kills)]), ≤ 12 for pareto([kills, avg_by(g, kills)]) "
        "and score({avg_by(g, kills): 1.0, kills: 1.0}), ≤ 6 for score({avg_by(g, kills): 1.0}) on 6 points; "
        f"returned items per round=1+1+2+1+6+6+1+5=23, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qexpr_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_qexpr_lmkd()
    bench_qexpr_memcg()
    bench_qexpr_reports()
    bench_qexpr_pure()
    if failures:
        print("BENCH QUERY_EXPR FAILED: " + "; ".join(failures))
        return 1
    print("BENCH QUERY_EXPR ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
