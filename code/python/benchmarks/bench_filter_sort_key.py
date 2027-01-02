#!/usr/bin/env python3
"""排序键表达式（分组 / 嵌套聚合结果作 `top_grid*` 排序键；7.65）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.50 节（7.65，走查 KB ~ KG）——`memcg_global_filter.sort_key_values` +
`whatif_query` 的 `rank_points*` / `top_points*` / `check_rank_metrics` 接纳十类排序键节点，六个结果类的
`top_grid` / `top_grid_multi` / `top_grid_by` 原签名透传 `axis_getter`：
每项只在计时循环外构建一次网格 / 报告 / 合成点表与条件节点，计时循环内只调用 `top_grid*` / `sort_key_values` /
`rank_points_multi` / `top_points_by_group` / `check_rank_metrics` / `describe_sort_key` / `normalize_sort_key`，
并断言结构不变量（点 / 行逐 id 复用、子结果 `is not` 参照、原对象不变）与线性复杂度（取数次数 O(点数)）：

- sortkey_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`）；300 轮 × 4 次 `WhatIfResult.top_grid*`：
  `top_grid(avg_by(SOME, kills), 2)` → P2 / P3（组 6 值 0.0）、
  `top_grid(avg_by(SOME, kills), 2, maximize=True)` → P0 / P1（组 40 值 0.5）、
  `top_grid_by([SOME], avg_by(SOME, kills), 1)` → P0 / P2、`top_grid_multi([avg_by(SOME, kills), kills], 3)` → P2 / P3 / P1，
  每轮留 2+2+2+3 = 9 点；
- sortkey_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）；250 轮 × 4 次 `MemcgWhatIfResult.top_grid*`：
  `top_grid(avg_by(BG_HIGH, free_kb), 2)` → O0 / O1、
  `top_grid(quantile_by(BG_HIGH, free_kb, 90), 3)` → O0 / O1 / O4、
  `top_grid_by([ZRAM], avg_by(BG_HIGH, free_kb), 2)` → O0 / O2 / O1 / O5、
  `top_grid_multi([avg_by(BG_HIGH, free_kb), free_kb], 2, maximize=[avg_by(BG_HIGH, free_kb)])` → O2 / O3，
  每轮留 2+3+4+2 = 11 点；
- sortkey_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23, 26, 30, 33]`）与走查 Q 12 行 `MemcgCostBenefitReport`
  （`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）；150 轮 × 4 次 `top_grid*`：
  G `top_grid(avg_by(SOME, peak_some), 2)` → 行 0 / 1、`top_grid(avg_by(SOME, peak_some), 2, maximize=True)` → 行 2 / 3、
  Q `top_grid(avg_by(BG_HIGH, total_reclaimed_kb), 4)` → 行 0 ~ 3、
  Q `top_grid_by([ZRAM], avg_by(BG_HIGH, total_reclaimed_kb), 2)` → 行 0 ~ 3，每轮留 2+2+4+4 = 12 行；
- sortkey_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`、`h = 1(a / c / e / f)、2(b / d)`；
  `kills [4, 8, 10, 9, 6, 3]`）与无 params 5 点表（轴放 summary）；800 轮 × 8 次调用：
  `sort_key_values(kills − avg_by(g, kills))` → [−2, 2, 8/3, 5/3, 0, −13/3]、
  `rank_points_multi([avg_by(g, kills), kills])` → a / e / b / f / d / c、
  `top_points_by_group(max_by(h, kills), 3, [g])`（组内重算）→ a / e / b / d / c / f、
  `sort_key_values(avg_by(g, kills), axis_getter=summary)`（无 params 表）→ [16/3 × 3, 6.0 × 2]、
  `check_rank_metrics([avg_by(g, kills), kills])` → `(G, "kills")`、
  `describe_sort_key(kills − avg_by(g, kills))` → `(kills - avg_by(g, kills))`、
  `normalize_sort_key(avg_by(g, kills + 0))` → `avg_by(g, kills)`（新对象）、`normalize_sort_key(kills + 0)` → `"kills"`、`normalize_sort_key(kills − avg_by(g, kills))` → 同一对象 `is`；
  循环外另做线性复杂度断言：`sort_key_values` 对裸指标名 / 分组聚合分别只取数 6 次 / ≤ 6 次（O(点数)）。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_sort_key.py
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
    MetricGroupQuantile,
    describe_sort_key,
    normalize_sort_key,
    sort_key_values,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402
from sysperf.whatif_query import (  # noqa: E402
    check_rank_metrics,
    rank_points_multi,
    top_points_by_group,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 top_grid*（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 top_grid*（走查 O 6 点网格）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 top_grid*（走查 G 4 行 + 走查 Q 12 行）
PURE_BUDGET_MS = 3000.0  # 800 轮 × 8 次调用（排序键纯层 + 查询层）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 800

SOME = "backpressure.some_threshold"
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
# 夹具：走查 D / O / G / Q 与合成点表（与 test_filter_sort_key.py 同口径）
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


def _close_seq(actual, expected, tol: float = 1e-9) -> bool:
    return len(actual) == len(expected) and all(
        abs(float(a) - float(b)) <= tol for a, b in zip(actual, expected)
    )


# ---------------------------------------------------------------------------
# 基准：sortkey_lmkd / sortkey_memcg / sortkey_reports / sortkey_pure
# ---------------------------------------------------------------------------


def bench_sortkey_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    pts = res.points
    all_ids = _ids(pts)

    G = MetricGroupAggregate("avg_by", SOME, "kills")
    assert _ids(res.top_grid(G, 2).points) == (id(pts[2]), id(pts[3]))
    assert _ids(res.top_grid(G, 2, maximize=True).points) == (id(pts[0]), id(pts[1]))
    assert _ids(res.top_grid_by([SOME], G, 1).points) == (id(pts[0]), id(pts[2]))
    assert _ids(res.top_grid_multi([G, "kills"], 3).points) == (id(pts[2]), id(pts[3]), id(pts[1]))
    original_kills = res.values("kills")

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(LMKD_ROUNDS):
        a = res.top_grid(G, 2)
        assert _ids(a.points) == (id(pts[2]), id(pts[3]))
        kept_total += len(a.points)
        b = res.top_grid(G, 2, maximize=True)
        assert _ids(b.points) == (id(pts[0]), id(pts[1]))
        kept_total += len(b.points)
        c = res.top_grid_by([SOME], G, 1)
        assert _ids(c.points) == (id(pts[0]), id(pts[2]))
        kept_total += len(c.points)
        d = res.top_grid_multi([G, "kills"], 3)
        assert _ids(d.points) == (id(pts[2]), id(pts[3]), id(pts[1]))
        kept_total += len(d.points)
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    assert kept_total == (2 + 2 + 2 + 3) * LMKD_ROUNDS == 2700
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 top_grid* on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "calls: top_grid(avg_by(SOME, kills), 2) → P2 / P3, "
        "top_grid(avg_by(SOME, kills), 2, maximize=True) → P0 / P1, "
        "top_grid_by([SOME], avg_by(SOME, kills), 1) → P0 / P2, "
        "top_grid_multi([avg_by(SOME, kills), kills], 3) → P2 / P3 / P1; "
        f"kept points per round=2+2+2+3=9, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("sortkey_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_sortkey_memcg() -> None:
    o = _walk_o()
    assert len(o) == 6
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    pts = o.points
    all_ids = _ids(pts)

    G = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    Q = MetricGroupQuantile(BG_HIGH, "free_kb", 90)
    assert _ids(o.top_grid(G, 2).points) == (id(pts[0]), id(pts[1]))
    assert _ids(o.top_grid(Q, 3).points) == (id(pts[0]), id(pts[1]), id(pts[4]))
    assert _ids(o.top_grid_by([ZRAM], G, 2).points) == (
        id(pts[0]),
        id(pts[2]),
        id(pts[1]),
        id(pts[5]),
    )
    assert _ids(o.top_grid_multi([G, "free_kb"], 2, maximize=[G]).points) == (
        id(pts[2]),
        id(pts[3]),
    )
    original_free = o.values("free_kb")

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(MEMCG_ROUNDS):
        a = o.top_grid(G, 2)
        assert _ids(a.points) == (id(pts[0]), id(pts[1]))
        kept_total += len(a.points)
        b = o.top_grid(Q, 3)
        assert _ids(b.points) == (id(pts[0]), id(pts[1]), id(pts[4]))
        kept_total += len(b.points)
        c = o.top_grid_by([ZRAM], G, 2)
        assert _ids(c.points) == (id(pts[0]), id(pts[2]), id(pts[1]), id(pts[5]))
        kept_total += len(c.points)
        d = o.top_grid_multi([G, "free_kb"], 2, maximize=[G])
        assert _ids(d.points) == (id(pts[2]), id(pts[3]))
        kept_total += len(d.points)
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    assert kept_total == (2 + 3 + 4 + 2) * MEMCG_ROUNDS == 2750
    assert len(o) == 6 and _ids(o.points) == all_ids
    assert o.values("free_kb") == original_free == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 top_grid* on walkthrough O 6-point grid, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "calls: top_grid(avg_by(BG_HIGH, free_kb), 2) → O0 / O1, "
        "top_grid(quantile_by(BG_HIGH, free_kb, 90), 3) → O0 / O1 / O4, "
        "top_grid_by([ZRAM], avg_by(BG_HIGH, free_kb), 2) → O0 / O2 / O1 / O5, "
        "top_grid_multi([avg_by(BG_HIGH, free_kb), free_kb], 2, maximize=[avg_by(BG_HIGH, free_kb)]) → O2 / O3; "
        f"kept points per round=2+3+4+2=11, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("sortkey_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_sortkey_reports() -> None:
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
    assert _ids(cb.top_grid(g_avg, 2).rows) == (id(cb.rows[0]), id(cb.rows[1]))
    assert _ids(cb.top_grid(g_avg, 2, maximize=True).rows) == (id(cb.rows[2]), id(cb.rows[3]))
    assert _ids(mq.top_grid(q_g, 4).rows) == tuple(id(R[i]) for i in (0, 1, 2, 3))
    assert _ids(mq.top_grid_by([ZRAM], q_g, 2).rows) == tuple(id(R[i]) for i in (0, 1, 2, 3))
    orig_cb_peak = [r.peak_some for r in cb.rows]
    orig_q_rec = [r.total_reclaimed_kb for r in mq.rows]

    start = time.perf_counter()
    calls_total = 0
    kept_total = 0
    for _ in range(REPORT_ROUNDS):
        a = cb.top_grid(g_avg, 2)
        assert _ids(a.rows) == (id(cb.rows[0]), id(cb.rows[1]))
        kept_total += len(a.rows)
        b = cb.top_grid(g_avg, 2, maximize=True)
        assert _ids(b.rows) == (id(cb.rows[2]), id(cb.rows[3]))
        kept_total += len(b.rows)
        c = mq.top_grid(q_g, 4)
        assert _ids(c.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3))
        kept_total += len(c.rows)
        d = mq.top_grid_by([ZRAM], q_g, 2)
        assert _ids(d.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3))
        kept_total += len(d.rows)
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    assert kept_total == (2 + 2 + 4 + 4) * REPORT_ROUNDS == 1800
    assert len(cb) == 4 and len(mq) == 12
    assert _ids(cb.rows) == all_cb and _ids(mq.rows) == all_q
    assert [r.peak_some for r in cb.rows] == orig_cb_peak == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == orig_q_rec
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 top_grid* on walkthrough G 4-row report and Q 12-row report, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        "calls: G top_grid(avg_by(SOME, peak_some), 2) → rows 0 / 1, "
        "G top_grid(avg_by(SOME, peak_some), 2, maximize=True) → rows 2 / 3, "
        "Q top_grid(avg_by(BG_HIGH, total_reclaimed_kb), 4) → rows 0 ~ 3, "
        "Q top_grid_by([ZRAM], avg_by(BG_HIGH, total_reclaimed_kb), 2) → rows 0 ~ 3; "
        f"kept rows per round=2+2+4+4=12, total kept={kept_total}, total calls={calls_total}"
    )
    check_budget("sortkey_reports", elapsed, REPORT_BUDGET_MS, detail)


def bench_sortkey_pure() -> None:
    points = _nested_points()
    a, b, c, d, e, f = points
    assert len(points) == 6
    flat = _flat_axis_points()
    assert len(flat) == 5
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("max_by", "h", "kills")
    diff = MetricBinary("-", "kills", G)
    flat_g = MetricGroupAggregate("avg_by", "g", "kills")
    fold_in = MetricGroupAggregate("avg_by", "g", MetricBinary("+", "kills", 0))

    want_diff = [-2.0, 2.0, 8 / 3, 5 / 3, 0.0, -13 / 3]
    want_flat = [16 / 3, 16 / 3, 16 / 3, 6.0, 6.0]
    assert _close_seq(sort_key_values(points, diff, metric_getter=_synth_getter), want_diff)
    multi = rank_points_multi(points, [G, "kills"], metric_value=_synth_getter)
    assert tuple(p.name for p, _v in multi) == ("a", "e", "b", "f", "d", "c")
    grouped = top_points_by_group(
        points,
        H,
        3,
        ["g"],
        axis_names=("g",),
        axis_values={"g": ("X", "Y")},
        canonicalize=lambda name: name,
        metric_value=_synth_getter,
    )
    assert tuple(p.name for p, _v in grouped) == ("a", "e", "b", "d", "c", "f")
    assert _close_seq(
        sort_key_values(flat, flat_g, metric_getter=_synth_getter, axis_getter=_synth_axis),
        want_flat,
    )
    assert check_rank_metrics([G, "kills"]) == (G, "kills")
    assert describe_sort_key(diff) == "(kills - avg_by(g, kills))"
    assert normalize_sort_key(fold_in) == G and normalize_sort_key(fold_in) is not G
    assert normalize_sort_key(MetricBinary("+", "kills", 0)) == "kills"
    assert normalize_sort_key(diff) is diff

    # 线性复杂度断言：sort_key_values 对 n 点只取数 O(n) 次（裸指标名恰 n 次；分组聚合 ≤ n 次）；
    # rank_points_multi 两键各求一次（指标名逐点 1 次 + 分组聚合 ≤ n 次）
    counts = {"n": 0}

    def counting_getter(point, metric):
        counts["n"] += 1
        return _synth_getter(point, metric)

    counts["n"] = 0
    sort_key_values(points, MetricBinary("*", "kills", 2), metric_getter=counting_getter)
    assert counts["n"] == 6
    counts["n"] = 0
    sort_key_values(points, G, metric_getter=counting_getter)
    assert counts["n"] <= 6
    counts["n"] = 0
    sort_key_values(points, diff, metric_getter=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    rank_points_multi(points, [G, "kills"], metric_value=counting_getter)
    assert counts["n"] <= 12
    assert len(multi) == 6 and len(grouped) == 6
    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    points_total = 0
    for _ in range(PURE_ROUNDS):
        got = sort_key_values(points, diff, metric_getter=_synth_getter)
        assert _close_seq(got, want_diff)
        points_total += len(got)
        got = rank_points_multi(points, [G, "kills"], metric_value=_synth_getter)
        assert tuple(p.name for p, _v in got) == ("a", "e", "b", "f", "d", "c")
        points_total += len(got)
        got = top_points_by_group(
            points,
            H,
            3,
            ["g"],
            axis_names=("g",),
            axis_values={"g": ("X", "Y")},
            canonicalize=lambda name: name,
            metric_value=_synth_getter,
        )
        assert tuple(p.name for p, _v in got) == ("a", "e", "b", "d", "c", "f")
        points_total += len(got)
        got = sort_key_values(flat, flat_g, metric_getter=_synth_getter, axis_getter=_synth_axis)
        assert _close_seq(got, want_flat)
        points_total += len(got)
        calls_total += 4
        assert check_rank_metrics([G, "kills"]) == (G, "kills")
        assert describe_sort_key(diff) == "(kills - avg_by(g, kills))"
        assert normalize_sort_key(fold_in) == G and normalize_sort_key(fold_in) is not G
        assert normalize_sort_key(diff) is diff
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * PURE_ROUNDS == 6400
    assert points_total == (6 + 6 + 6 + 5) * PURE_ROUNDS == 18400
    assert len(points) == 6
    assert [p.summary["kills"] for p in points] == original_kills == [4, 8, 10, 9, 6, 3]
    assert len(multi) == 6 and len(grouped) == 6
    detail = (
        f"{PURE_ROUNDS} iterations × 8 calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "sort_key_values=2 (kills − avg_by(g, kills) → [−2, 2, 8/3, 5/3, 0, −13/3] on 6 pts; "
        "avg_by(g, kills) with summary axis_getter → [16/3 × 3, 6.0 × 2] on 5 flat pts), "
        "rank_points_multi=1 ([avg_by(g, kills), kills] → a / e / b / f / d / c), "
        "top_points_by_group=1 (max_by(h, kills), 3, [g], per-group recompute → a / e / b / d / c / f), "
        "check_rank_metrics=1, describe_sort_key=1, normalize_sort_key=2 (avg_by(g, kills + 0) → avg_by(g, kills) 新对象; kills + 0 → 'kills'; 未变的 kills − avg_by(g, kills) 返回原对象 is); "
        "linearity: getter calls == 6 for kills * 2, ≤ 6 for avg_by(g, kills), ≤ 12 for kills − avg_by(g, kills) "
        "and for rank_points_multi([G, kills]) on 6 points; "
        f"rows scored per round=6+6+6+5=23, total scored={points_total}, total calls={calls_total}"
    )
    check_budget("sortkey_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_sortkey_lmkd()
    bench_sortkey_memcg()
    bench_sortkey_reports()
    bench_sortkey_pure()
    if failures:
        print("BENCH SORT_KEY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH SORT_KEY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
