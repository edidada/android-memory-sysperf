#!/usr/bin/env python3
"""过滤表达式叶子谓词指标位接纳表达式节点微基准（7.68）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.53 节（7.68，走查 KT ~ KW）——`MetricWhere.metric` 与 `MetricBetween.metric` 的指标位由
「非空 `str`」放宽为「非空 `str` 或十类排序键表达式节点」（`_is_metric_expr`），求值期经 `_predicate_actual` →
`_arith_value` 逐点求成 `float`，`_collect_aggregates` 收集指标位里的聚合节点，`_fold_metric_slot` 归一时化简指标位，
三元组 / 映射写法首元素 `_is_triple_metric` 同步放宽。每项只在计时循环外构建一次网格 / 报告 / 合成点表，计时循环内只调用
`filter_grid` / `filter_by_metrics` / `describe_filter` / `normalize_filter` 并断言结构不变量（点 / 行逐 id 复用、轴收窄、
新对象 `is not` 参照、原对象不变）：
- filter_metric_expr_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` /
  `backpressure_steps [0, 0, 2, 2]` / `first_kill_step [2, None, None, None]`）；300 轮 × 4 次 `WhatIfResult.filter_grid`：
  `reclaimed_file_kb - kills >= 700`（P2 / P3）/ `MetricBetween(reclaimed_file_kb - kills, 599, 600)`（P0 / P1）/
  `backpressure_steps - avg_by(THRASH, backpressure_steps) >= 0`（P2 / P3）/ `reclaimed_file_kb - avg(reclaimed_file_kb) >= 0`
  （P2 / P3）；
- filter_metric_expr_global：整机联动 CP 2×2 网格（4 点，`lmkd_kills [2, 2, 1, 1]` / `lmkd_blocked_steps [0, 2, 3, 3]` /
  `first_under_min_step [None, 1, 1, 1]`）；250 轮 × 4 次 `MemcgGlobalWhatIfResult.filter_grid`：
  `lmkd_kills + lmkd_blocked_steps >= 4`（后三点）/ `MetricBetween(lmkd_blocked_steps - avg_by(MIN_ADJ, lmkd_blocked_steps), 0, 0)`
  （(850, 0) / (850, 1000)）/ `lmkd_kills - avg(lmkd_kills) >= 0`（前两点）/ 上一条叠加 `criteria={MIN_ADJ: 850}`（后两点）；
- filter_metric_expr_report：整机联动 DI 3 行 `MemcgGlobalCostBenefitReport`（`low (500,) × protect (True,) ×
  lmkd_kill_timeout_ms (0, 1 000, 2 000)`，`lmkd_kills [2, 2, 1]` / `lmkd_blocked_steps [0, 2, 3]` /
  `lmkd_blocked_kill_timeout [0, 2, 3]`）；150 轮 × 4 次 `MemcgGlobalCostBenefitReport.filter_grid`：
  `lmkd_kills + lmkd_blocked_steps >= 3`（行 1 / 2）/ `MetricBetween(lmkd_blocked_steps - avg(lmkd_blocked_steps), 0, 2)`
  （行 1 / 2）/ `lmkd_blocked_steps - avg_by(TIMEOUT, lmkd_blocked_steps) >= 0`（全 3 行，组内自比恒 0）/
  `all(lmkd_kills + 1 >= 2, not(lmkd_blocked_kill_timeout + 1 >= 4))`（行 0 / 1）；
- filter_metric_expr_pure：合成 4 点表（a(X,1) kills 2 / b(X,1) 4 / c(Y,2) 10 / d(Y,2) 8，`steps 3 / 1 / 2 / 6`）；
  1500 轮 × 5 次 `filter_by_metrics`（`kills + 1 >= 4` / `between(kills - avg_by(g, kills), 1, 1)` /
  `kills - avg(kills) >= 0` / 嵌套 `kills - avg(avg_by(g, kills)) >= 0` / `any(kills + 1 >= 9, steps + 1 >= 5)`），
  另每轮 1 次 `describe_filter`（`(kills + 1) >= 2 且 (kills - 1) between [0, 2]`）与 1 次 `normalize_filter`（三元组 → 节点）。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_metric_expr.py
"""
from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.lmkd_policy import LmkdConfig  # noqa: E402
from sysperf.lmkd_whatif import run_grid  # noqa: E402
from sysperf.memcg import (  # noqa: E402
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import (  # noqa: E402
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_filter import (  # noqa: E402
    MetricAggregate,
    MetricBetween,
    MetricBinary,
    MetricGroupAggregate,
    MetricWhere,
    describe_filter,
    filter_by_metrics,
    normalize_filter,
)
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_grid（走查 D 4 点网格）
GLOBAL_BUDGET_MS = 3000.0  # 250 轮 × 4 次 filter_grid（整机联动 CP 2×2）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 filter_grid（整机联动 DI 3 行报告）
PURE_BUDGET_MS = 3000.0  # 1500 轮 × 5 次 filter_by_metrics + describe + normalize（合成 4 点表）

LMKD_ROUNDS = 300
GLOBAL_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 1500

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"

LMKD_TITLE = (
    "walkthrough D 2x2 grid: some_threshold [40.0, 6.0] x thrashing_limit [50.0, 300.0] (4 points)"
)
GLOBAL_TITLE = (
    "global CP 2x2 grid: min_adj [800, 850] x kill_timeout_ms [0, 1000] (4 points)"
)
REPORT_TITLE = "global DI 3-row report: low (500,) x protect (True,) x kill_timeout_ms (0, 1000, 2000)"
PURE_TITLE = "synthetic 4-point table: a(X,1) kills 2 / b(X,1) 4 / c(Y,2) 10 / d(Y,2) 8, steps 3 / 1 / 2 / 6"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / 整机联动 CP / DI 报告 / 合成 4 点表（与 tests/test_filter_metric_expr.py 同口径）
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


def _lmkd_procs():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED
        )
    ]


def _grid_d():
    """走查 D 2×2 网格 4 点。"""
    return run_grid(
        _lmkd_base(),
        _lmkd_procs,
        [(0, 350), (1_000, 350)],
        {SOME: (40.0, 6.0), "ro.lmk.thrashing_limit": (50.0, 300.0)},
        free_kb=600,
    )


def _ci_groups():
    return [MemcgGroupConfig("app")]


def _ci_members():
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps():
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config():
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link():
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True),
    )


def _cp_scan():
    """整机联动 CP 2×2：min_adj [800, 850] × kill_timeout_ms [0, 1000]。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _di_report():
    """整机联动 DI 3 行报告：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000)。"""
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_timeout_ms=(0, 1000, 2000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _synth_points():
    rows = [
        ("a", "X", 1, {"kills": 2, "steps": 3}),
        ("b", "X", 1, {"kills": 4, "steps": 1}),
        ("c", "Y", 2, {"kills": 10, "steps": 2}),
        ("d", "Y", 2, {"kills": 8, "steps": 6}),
    ]
    return [
        SimpleNamespace(name=n, params={"g": g, "h": h}, summary=s)
        for n, g, h, s in rows
    ]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


# ---------------------------------------------------------------------------
# 1) 走查 D 2×2 LMKD：表达式节点作指标位
# ---------------------------------------------------------------------------


def bench_filter_metric_expr_lmkd() -> None:
    res = _grid_d()
    p0, p1, p2, p3 = res.points
    ref_ids = _ids(res.points)
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]

    w_diff = MetricWhere(MetricBinary("-", "reclaimed_file_kb", "kills"), ">=", 700)
    w_between = MetricBetween(MetricBinary("-", "reclaimed_file_kb", "kills"), 599, 600)
    w_group = MetricWhere(
        MetricBinary("-", "backpressure_steps", MetricGroupAggregate("avg_by", THRASH, "backpressure_steps")),
        ">=",
        0,
    )
    w_agg = MetricWhere(
        MetricBinary("-", "reclaimed_file_kb", MetricAggregate("avg", "reclaimed_file_kb")), ">=", 0
    )

    big = res.filter_grid(w_diff)
    assert _ids(big.points) == (id(p2), id(p3))
    assert big.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    low = res.filter_grid(w_between)
    assert _ids(low.points) == (id(p0), id(p1))
    assert low.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    above = res.filter_grid(w_group)
    assert _ids(above.points) == (id(p2), id(p3))
    above_avg = res.filter_grid(w_agg)
    assert _ids(above_avg.points) == (id(p2), id(p3))
    assert [p.params[SOME] for p in res.points] == [40.0, 40.0, 6.0, 6.0]

    start = time.perf_counter()
    for _ in range(LMKD_ROUNDS):
        kept = res.filter_grid(w_diff)
        assert _ids(kept.points) == (id(p2), id(p3))
        assert kept.values("reclaimed_file_kb") == [800, 800]
        kept = res.filter_grid(w_between)
        assert _ids(kept.points) == (id(p0), id(p1))
        assert kept.values("kills") == [1, 0]
        kept = res.filter_grid(w_group)
        assert _ids(kept.points) == (id(p2), id(p3))
        assert kept.values("backpressure_steps") == [2, 2]
        kept = res.filter_grid(w_agg)
        assert _ids(kept.points) == (id(p2), id(p3))
        assert kept.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}

    elapsed = (time.perf_counter() - start) * 1000.0
    assert _ids(res.points) == ref_ids
    assert len(big) == 2 and len(low) == 2 and len(above) == 2 and len(above_avg) == 2
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 filter_grid / {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (diff>=700, between[599,600], group-dev>=0, agg-dev>=0), "
        f"kept per round=2+2+2+2=8, points=4"
    )
    check_budget("filter_metric_expr_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 2) 整机联动 CP 2×2：表达式节点作指标位（含 criteria 叠加）
# ---------------------------------------------------------------------------


def bench_filter_metric_expr_global() -> None:
    res = _cp_scan()
    pts = res.points
    ref_params = [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in pts]
    assert len(res) == 4
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    w_sum = MetricWhere(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 4)
    w_dev = MetricBetween(
        MetricBinary("-", "lmkd_blocked_steps", MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")),
        0,
        0,
    )
    w_agg = MetricWhere(MetricBinary("-", "lmkd_kills", MetricAggregate("avg", "lmkd_kills")), ">=", 0)

    total = res.filter_grid(w_sum)
    assert _ids(total.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    flat = res.filter_grid(w_dev)
    assert _ids(flat.points) == (id(pts[2]), id(pts[3]))
    assert flat.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    above = res.filter_grid(w_agg)
    assert _ids(above.points) == (id(pts[0]), id(pts[1]))
    sliced = res.filter_grid(w_dev, criteria={MIN_ADJ: 850})
    assert _ids(sliced.points) == (id(pts[2]), id(pts[3]))

    start = time.perf_counter()
    for _ in range(GLOBAL_ROUNDS):
        kept = res.filter_grid(w_sum)
        assert _ids(kept.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
        assert kept.values("lmkd_blocked_steps") == [2, 3, 3]
        kept = res.filter_grid(w_dev)
        assert _ids(kept.points) == (id(pts[2]), id(pts[3]))
        kept = res.filter_grid(w_agg)
        assert _ids(kept.points) == (id(pts[0]), id(pts[1]))
        kept = res.filter_grid(w_dev, criteria={MIN_ADJ: 850})
        assert _ids(kept.points) == (id(pts[2]), id(pts[3]))
        assert kept.values("lmkd_blocked_steps") == [3, 3]

    elapsed = (time.perf_counter() - start) * 1000.0
    assert [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points] == ref_params
    assert len(total) == 3 and len(flat) == 2 and len(above) == 2 and len(sliced) == 2
    detail = (
        f"{GLOBAL_ROUNDS} iterations × 4 filter_grid / {GLOBAL_TITLE}, "
        f"avg {elapsed / GLOBAL_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (sum>=4, group-dev between[0,0], agg-dev>=0, group-dev+criteria), "
        f"kept per round=3+2+2+2=9, points=4"
    )
    check_budget("filter_metric_expr_global", elapsed, GLOBAL_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 3) 整机联动 DI 3 行报告：表达式节点作指标位
# ---------------------------------------------------------------------------


def bench_filter_metric_expr_report() -> None:
    rep = _di_report()
    assert len(rep) == 3
    R = rep.rows
    GP = rep.grid.points
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]

    w_sum = MetricWhere(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 3)
    w_dev = MetricBetween(
        MetricBinary("-", "lmkd_blocked_steps", MetricAggregate("avg", "lmkd_blocked_steps")), 0, 2
    )
    w_group = MetricWhere(
        MetricBinary("-", "lmkd_blocked_steps", MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_blocked_steps")),
        ">=",
        0,
    )
    w_nested = {
        "all": [
            (MetricBinary("+", "lmkd_kills", 1), ">=", 2),
            {"not": (MetricBinary("+", "lmkd_blocked_kill_timeout", 1), ">=", 4)},
        ]
    }

    two = rep.filter_grid(w_sum)
    assert _ids(two.rows) == (id(R[1]), id(R[2]))
    assert _ids(two.grid.points) == (id(GP[1]), id(GP[2]))
    dev = rep.filter_grid(w_dev)
    assert _ids(dev.rows) == (id(R[1]), id(R[2]))
    every = rep.filter_grid(w_group)
    assert _ids(every.rows) == (id(R[0]), id(R[1]), id(R[2]))
    nested = rep.filter_grid(w_nested)
    assert _ids(nested.rows) == (id(R[0]), id(R[1]))

    start = time.perf_counter()
    for _ in range(REPORT_ROUNDS):
        kept = rep.filter_grid(w_sum)
        assert _ids(kept.rows) == (id(R[1]), id(R[2]))
        assert kept.lmkd_kill_timeout_ms == (1000, 2000)
        kept = rep.filter_grid(w_dev)
        assert _ids(kept.rows) == (id(R[1]), id(R[2]))
        kept = rep.filter_grid(w_group)
        assert _ids(kept.rows) == (id(R[0]), id(R[1]), id(R[2]))
        assert kept.lmkd_kill_timeout_ms == (0, 1000, 2000)
        kept = rep.filter_grid(w_nested)
        assert _ids(kept.rows) == (id(R[0]), id(R[1]))
        assert kept.lmkd_kill_timeout_ms == (0, 1000)

    elapsed = (time.perf_counter() - start) * 1000.0
    assert _ids(rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert len(rep) == 3
    assert len(two) == 2 and len(dev) == 2 and len(every) == 3 and len(nested) == 2
    detail = (
        f"{REPORT_ROUNDS} iterations × 4 filter_grid / {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (sum>=3, agg-dev between[0,2], group-dev>=0, all+not), "
        f"kept per round=2+2+3+2=9, rows=3"
    )
    check_budget("filter_metric_expr_report", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 4) 纯层：合成 4 点表上的表达式节点指标位
# ---------------------------------------------------------------------------


def bench_filter_metric_expr_pure() -> None:
    points = _synth_points()
    getter = _synth_getter
    a, b, c, d = points
    ref_ids = _ids(points)
    G = MetricGroupAggregate("avg_by", "g", "kills")
    OUTER = MetricAggregate("avg", G)

    w_arith = MetricWhere(MetricBinary("+", "kills", 1), ">=", 4)
    w_between = MetricBetween(MetricBinary("-", "kills", G), 1, 1)
    w_agg = MetricWhere(MetricBinary("-", "kills", MetricAggregate("avg", "kills")), ">=", 0)
    w_nested = MetricWhere(MetricBinary("-", "kills", OUTER), ">=", 0)
    w_any = {
        "any": [
            (MetricBinary("+", "kills", 1), ">=", 9),
            (MetricBinary("+", "steps", 1), ">=", 5),
        ]
    }
    desc_node = {
        "all": [
            MetricWhere(MetricBinary("+", "kills", 1), ">=", 2),
            MetricBetween(MetricBinary("-", "kills", 1), 0, 2),
        ]
    }
    norm_source = (MetricBinary("+", "kills", 1), ">=", 4)

    assert _ids(filter_by_metrics(points, w_arith, metric_getter=getter)) == (id(b), id(c), id(d))
    assert _ids(filter_by_metrics(points, w_between, metric_getter=getter)) == (id(b), id(c))
    assert _ids(filter_by_metrics(points, w_agg, metric_getter=getter)) == (id(c), id(d))
    assert _ids(filter_by_metrics(points, w_nested, metric_getter=getter)) == (id(c), id(d))
    assert _ids(filter_by_metrics(points, w_any, metric_getter=getter)) == (id(c), id(d))
    assert describe_filter(desc_node) == "(kills + 1) >= 2 且 (kills - 1) between [0, 2]"
    node_ref = normalize_filter(norm_source)
    assert node_ref == w_arith

    start = time.perf_counter()
    for _ in range(PURE_ROUNDS):
        kept = filter_by_metrics(points, w_arith, metric_getter=getter)
        assert _ids(kept) == (id(b), id(c), id(d))
        kept = filter_by_metrics(points, w_between, metric_getter=getter)
        assert _ids(kept) == (id(b), id(c))
        kept = filter_by_metrics(points, w_agg, metric_getter=getter)
        assert _ids(kept) == (id(c), id(d))
        kept = filter_by_metrics(points, w_nested, metric_getter=getter)
        assert _ids(kept) == (id(c), id(d))
        kept = filter_by_metrics(points, w_any, metric_getter=getter)
        assert _ids(kept) == (id(c), id(d))
        assert describe_filter(desc_node) == "(kills + 1) >= 2 且 (kills - 1) between [0, 2]"
        assert normalize_filter(norm_source) == node_ref

    elapsed = (time.perf_counter() - start) * 1000.0
    assert _ids(points) == ref_ids
    assert [p.summary["kills"] for p in points] == [2, 4, 10, 8]
    assert [p.summary["steps"] for p in points] == [3, 1, 2, 6]
    detail = (
        f"{PURE_ROUNDS} iterations × 5 filter_by_metrics / {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=5 filter_by_metrics (arith=1, between+group=1, agg=1, nested agg=1, any=1) "
        f"+ 1 describe_filter + 1 normalize_filter, kept per round=3+2+2+2+2=11, points=4"
    )
    check_budget("filter_metric_expr_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_filter_metric_expr_lmkd()
    bench_filter_metric_expr_global()
    bench_filter_metric_expr_report()
    bench_filter_metric_expr_pure()
    if failures:
        print("BENCH FILTER_METRIC_EXPR FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_METRIC_EXPR ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
