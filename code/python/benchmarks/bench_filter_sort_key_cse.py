#!/usr/bin/env python3
"""排序键求值上下文 `SortKeyContext`（跨列 / 跨调用 CSE）微基准（7.69）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.54 节（7.69，走查 KX ~ LB）——`memcg_global_filter.SortKeyContext`（共享聚合表 + 按归一后键的整列缓存）与
`sort_key_columns`，以及 `whatif_query` 多列入口 `rows`（含节点路径）/ `pareto`（非全指标名分支）/ `score`（非全指标名分支）的节点列
共用同一上下文。每项只在计时循环外构建一次网格 / 点表 / 节点，计时循环内只调视图与查询函数并断言结构不变量（点逐 id 复用、列值、
名单顺序、原结果不变）：
- sortkey_cse_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]`）；300 轮 × 4 次 `WhatIfResult` 视图：
  `rows(["kills", avg_by(SOME, kills), avg_by(SOME, kills) - kills])` / `pareto([G, "kills"])`（前沿 p2）/
  `score({G: 0.4, D: 0.6})` / `best(G)`（p2）；
- sortkey_cse_memcg：走查 O（memcg 6 点 3×2，`free_kb [2700, 2700, 2900, 3350, 2900, 3200]`）；250 轮 × 4 次
  `MemcgWhatIfResult` 视图：`rows(["free_kb", avg_by(BG_HIGH, free_kb), avg_by(BG_HIGH, free_kb) - free_kb])` /
  `pareto([G_O, "free_kb"])`（前沿 o0）/ `score({G_O: 1.0, "free_kb": 1.0})` / `best(G_O)`（o0）；
- sortkey_cse_pure：合成 6 点表（a(X,1) / b(X,2) / c(Y,1) / d(Y,2) / e(X,1) / f(Y,1)，kills [4, 8, 10, 9, 6, 3]）；
  800 轮 × 4 次纯层调用：`rows([G, diff, H])`（取 kills 18 次）/ `pareto([G, diff])`（12 次）/
  `score({G: 0.4, diff: 0.6})`（12 次）/ `sort_key_columns([G, diff, G])`（12 次），每轮合计 54 次取数
  （同一组调用里把 `sort_key_columns` 换成逐键 `sort_key_values` ×3 是 18 + 12 + 12 + 24 = 66 次基线，见下方取数断言）；
- sortkey_cse_scaling：合成 240 点表（g 8 组 × h 5 组，kills 10 ~ 32 周期变化），6 条排序键都引用两个分组聚合
  G = avg_by(g, kills) / H = avg_by(h, kills) 与它们的组合（G, H, G - H, G + H, G * H, (G - H) + G）：
  共享上下文 `sort_key_columns` 每轮只取 kills 480 次（两个聚合各 240 次），逐键 `sort_key_values` 每轮 2 400 次
  （G 240 + H 240 + 4 条组合键各 480）→ 取数次数 5 倍差距，结果逐位一致；40 轮共享 + 40 轮逐键对照计时。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_sort_key_cse.py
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
from sysperf.memcg_global_filter import (  # noqa: E402
    MetricBinary,
    MetricGroupAggregate,
    sort_key_columns,
    sort_key_values,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.whatif_query import pareto, rows, score  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 WhatIfResult 视图（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 MemcgWhatIfResult 视图（走查 O 6 点网格）
PURE_BUDGET_MS = 3000.0  # 800 轮 × 4 次纯层调用（合成 6 点表，每轮 54 次取数）
SCALING_BUDGET_MS = 3000.0  # 40 轮共享 + 40 轮逐键对照（合成 240 点表 × 6 键）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
PURE_ROUNDS = 800
SCALING_ROUNDS = 40

SOME = "backpressure.some_threshold"
BG_HIGH = "group.bg.high_kb"
THRASH = "lmkd.thrashing_limit"

LMKD_TITLE = (
    "walkthrough D 2x2 grid: some_threshold [40.0, 6.0] x thrashing_limit [50.0, 300.0] (4 points)"
)
MEMCG_TITLE = "walkthrough O memcg 3x2 grid: bg.high_kb [0, 1000, 1600] x zram_limit_kb [0, 1000] (6 points)"
PURE_TITLE = "synthetic 6-point table: a(X,1) b(X,2) c(Y,1) d(Y,2) e(X,1) f(Y,1), kills 4 / 8 / 10 / 9 / 6 / 3"
SCALING_TITLE = "synthetic 240-point table: g 8 groups x h 5 groups, 6 aggregate-combination sort keys"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


def _close_seq(actual, expected, tol: float = 1e-9) -> bool:
    if len(actual) != len(expected):
        return False
    for a, b in zip(actual, expected):
        if abs(float(a) - float(b)) > tol:
            return False
    return True


def _close_cols(actual, expected, tol: float = 1e-9) -> bool:
    if len(actual) != len(expected):
        return False
    for col_a, col_b in zip(actual, expected):
        if not _close_seq(col_a, col_b, tol):
            return False
    return True


# ---------------------------------------------------------------------------
# 夹具：走查 D / 走查 O / 合成 6 点表 / 合成 240 点表（与 tests/test_sort_key_cse.py 同口径）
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
        {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)},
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


def _m_steps():
    return [
        (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
        (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
        (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
        (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
        (4_000, []),
    ]


def _grid_o():
    """走查 O memcg 3×2 网格 6 点。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        _m_steps(),
        {BG_HIGH: [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
        free_kb=5_000,
    )


def _nested_points():
    rows_ = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 4}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 10}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 9}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 3}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows_]


def _scale_points():
    out = []
    for i in range(240):
        out.append(
            SimpleNamespace(
                name=f"p{i}",
                params={"g": f"g{i % 8}", "h": f"h{i % 5}"},
                summary={"kills": 10 + (i * 7) % 23, "steps": 1 + (i % 4)},
            )
        )
    return out


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _counting_getter():
    """不记名字的计数 getter：返回 (counter, getter)，counter[0] 是取数总次数。"""
    counter = [0]

    def getter(point, metric):
        counter[0] += 1
        return _synth_getter(point, metric)

    return counter, getter


# ---------------------------------------------------------------------------
# 1) 走查 D 2×2 LMKD：WhatIfResult 视图共用 SortKeyContext
# ---------------------------------------------------------------------------


def bench_sortkey_cse_lmkd() -> None:
    res = _grid_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    p0, p1, p2, p3 = res.points
    ref_ids = _ids(res.points)
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    D_SOME = MetricBinary("-", G_SOME, "kills")
    g_name = "avg_by(backpressure.some_threshold, kills)"
    d_name = "(avg_by(backpressure.some_threshold, kills) - kills)"

    rr = res.rows(["kills", G_SOME, D_SOME])
    assert len(rr) == 4
    assert rr[0]["kills"] == 1 and rr[0][g_name] == 0.5 and rr[0][d_name] == -0.5
    assert rr[1]["kills"] == 0 and rr[1][g_name] == 0.5 and rr[1][d_name] == 0.5
    front = res.pareto([G_SOME, "kills"])
    assert _ids(front) == (id(p2),)
    scored = res.score({G_SOME: 0.4, D_SOME: 0.6})
    order = [id(p) for p, _v in scored]
    best = res.best(G_SOME)
    assert id(best) == id(p2)

    start = time.perf_counter()
    for _ in range(LMKD_ROUNDS):
        got_rows = res.rows(["kills", G_SOME, D_SOME])
        assert len(got_rows) == 4 and got_rows[0][d_name] == -0.5
        got_front = res.pareto([G_SOME, "kills"])
        assert _ids(got_front) == (id(p2),)
        got_scored = res.score({G_SOME: 0.4, D_SOME: 0.6})
        assert tuple(id(p) for p, _v in got_scored) == tuple(order)
        got_best = res.best(G_SOME)
        assert id(got_best) == id(p2)

    elapsed = (time.perf_counter() - start) * 1000.0
    assert _ids(res.points) == ref_ids
    assert res.values("kills") == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 4 view calls / {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (rows[3 cols], pareto[2 cols], score[2 cols, 0.4/0.6], best[G]), "
        f"rows=4, front=1, best=p2"
    )
    check_budget("sortkey_cse_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 2) 走查 O memcg 3×2：MemcgWhatIfResult 视图共用 SortKeyContext
# ---------------------------------------------------------------------------


def bench_sortkey_cse_memcg() -> None:
    o = _grid_o()
    assert len(o) == 6
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points
    ref_ids = _ids(o.points)
    G_O = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    D_O = MetricBinary("-", G_O, "free_kb")
    g_name = "avg_by(group.bg.high_kb, free_kb)"
    d_name = "(avg_by(group.bg.high_kb, free_kb) - free_kb)"

    rr = o.rows(["free_kb", G_O, D_O])
    assert len(rr) == 6
    assert rr[0]["free_kb"] == 2_700 and rr[0][g_name] == 2_700.0 and rr[0][d_name] == 0.0
    assert rr[2]["free_kb"] == 2_900 and rr[2][g_name] == 3_125.0 and rr[2][d_name] == 225.0
    assert rr[3]["free_kb"] == 3_350 and rr[3][g_name] == 3_125.0 and rr[3][d_name] == -225.0
    front = o.pareto([G_O, "free_kb"])
    assert _ids(front) == (id(o0),)
    scored = o.score({G_O: 1.0, "free_kb": 1.0})
    order = [id(p) for p, _v in scored]
    best = o.best(G_O)
    assert id(best) == id(o0)

    start = time.perf_counter()
    for _ in range(MEMCG_ROUNDS):
        got_rows = o.rows(["free_kb", G_O, D_O])
        assert len(got_rows) == 6 and got_rows[2][d_name] == 225.0
        got_front = o.pareto([G_O, "free_kb"])
        assert _ids(got_front) == (id(o0),)
        got_scored = o.score({G_O: 1.0, "free_kb": 1.0})
        assert tuple(id(p) for p, _v in got_scored) == tuple(order)
        got_best = o.best(G_O)
        assert id(got_best) == id(o0)

    elapsed = (time.perf_counter() - start) * 1000.0
    assert _ids(o.points) == ref_ids
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 4 view calls / {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (rows[3 cols], pareto[G_O + free_kb], score[G_O + free_kb], best[G_O]), "
        f"rows=6, front=1, best=o0"
    )
    check_budget("sortkey_cse_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 3) 纯层：rows / pareto / score / sort_key_columns 共用 SortKeyContext（取数次数断言）
# ---------------------------------------------------------------------------


def bench_sortkey_cse_pure() -> None:
    pts = _nested_points()
    a, b, c, d, e, f = pts
    ref_ids = _ids(pts)
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    diff = MetricBinary("-", "kills", G)
    col_g = sort_key_values(pts, G, metric_getter=_synth_getter)
    col_h = sort_key_values(pts, H, metric_getter=_synth_getter)
    assert _close_seq(col_g, [6.0, 6.0, 22 / 3, 22 / 3, 6.0, 22 / 3])
    assert _close_seq(col_h, [5.75, 8.5, 5.75, 8.5, 5.75, 5.75])

    # 取数次数基线：三个多列入口已自带调用内 CSE —— rows 三节点列 6 + 6 + 6 = 18；pareto 6 + 6 = 12；score 6 + 6 = 12；
    # 再把 sort_key_columns([G, diff, G]) 换成逐键 sort_key_values ×3 = 6 + 12 + 6 = 24 → 基线 18 + 12 + 12 + 24 = 66
    base_counter, base_getter = _counting_getter()
    rows(pts, [G, diff, H], metric_value=base_getter)
    assert base_counter[0] == 18, base_counter[0]
    pareto(pts, [G, diff], metric_value=base_getter)
    assert base_counter[0] == 18 + 12, base_counter[0]
    score(pts, {G: 0.4, diff: 0.6}, metric_value=base_getter)
    assert base_counter[0] == 18 + 12 + 12, base_counter[0]
    sort_key_values(pts, G, metric_getter=base_getter)
    sort_key_values(pts, diff, metric_getter=base_getter)
    sort_key_values(pts, G, metric_getter=base_getter)
    assert base_counter[0] == 18 + 12 + 12 + 24, base_counter[0]
    assert base_counter[0] == 66, base_counter[0]

    # 共享上下文：rows 18 + pareto 12 + score 12 + sort_key_columns 12 = 54（比基线 66 少 12 次取数）
    counter, getter = _counting_getter()
    got_rows = rows(pts, [G, diff, H], metric_value=getter)
    assert counter[0] == 18
    assert _close_seq([row["avg_by(g, kills)"] for row in got_rows], col_g)
    assert _close_seq([row["(kills - avg_by(g, kills))"] for row in got_rows], [x - y for x, y in zip([4.0, 8.0, 10.0, 9.0, 6.0, 3.0], col_g)])
    assert _close_seq([row["avg_by(h, kills)"] for row in got_rows], col_h)
    got_front = pareto(pts, [G, diff], metric_value=getter)
    assert got_front == [a, f]
    assert counter[0] == 18 + 12
    got_scored = score(pts, {G: 0.4, diff: 0.6}, metric_value=getter)
    assert len(got_scored) == 6
    assert counter[0] == 18 + 12 + 12
    got_cols = sort_key_columns(pts, [G, diff, G], metric_getter=getter)
    assert got_cols[0] is got_cols[2]
    assert counter[0] == 18 + 12 + 12 + 12
    assert counter[0] == 54

    start = time.perf_counter()
    for _ in range(PURE_ROUNDS):
        got_rows = rows(pts, [G, diff, H], metric_value=getter)
        assert len(got_rows) == 6 and got_rows[0]["avg_by(h, kills)"] == 5.75
        got_front = pareto(pts, [G, diff], metric_value=getter)
        assert got_front == [a, f]
        got_scored = score(pts, {G: 0.4, diff: 0.6}, metric_value=getter)
        assert len(got_scored) == 6
        got_cols = sort_key_columns(pts, [G, diff, G], metric_getter=getter)
        assert got_cols[0] is got_cols[2] and len(got_cols) == 3

    elapsed = (time.perf_counter() - start) * 1000.0
    assert counter[0] == 54 + PURE_ROUNDS * 54
    assert _ids(pts) == ref_ids
    detail = (
        f"{PURE_ROUNDS} iterations × 4 calls / {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"kills getter calls per round=54 (rows 18, pareto 12, score 12, sort_key_columns 12) vs 66 baseline "
        f"(same three views + per-key sort_key_values 24 instead of sort_key_columns 12), "
        f"points=6"
    )
    check_budget("sortkey_cse_pure", elapsed, PURE_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 4) 规模断言：240 点 × 6 条聚合组合键 —— 共享上下文 5 倍取数差距
# ---------------------------------------------------------------------------


def bench_sortkey_cse_scaling() -> None:
    pts = _scale_points()
    ref_ids = _ids(pts)
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    keys = [
        G,
        H,
        MetricBinary("-", G, H),
        MetricBinary("+", G, H),
        MetricBinary("*", G, H),
        MetricBinary("+", MetricBinary("-", G, H), G),
    ]

    shared_counter, shared_getter = _counting_getter()
    shared_cols = sort_key_columns(pts, keys, metric_getter=shared_getter)
    assert shared_counter[0] == 480, shared_counter[0]
    assert len(shared_cols) == 6 and all(len(col) == 240 for col in shared_cols)

    perkey_counter, perkey_getter = _counting_getter()
    perkey_cols = tuple(sort_key_values(pts, key, metric_getter=perkey_getter) for key in keys)
    assert perkey_counter[0] == 2_400, perkey_counter[0]
    assert _close_cols(shared_cols, perkey_cols)
    assert shared_counter[0] * 5 == perkey_counter[0]

    shared_rounds = 0
    start = time.perf_counter()
    for _ in range(SCALING_ROUNDS):
        got = sort_key_columns(pts, keys, metric_getter=shared_getter)
        shared_rounds += len(got)
    shared_ms = (time.perf_counter() - start) * 1000.0
    assert shared_rounds == SCALING_ROUNDS * 6

    perkey_rounds = 0
    start = time.perf_counter()
    for _ in range(SCALING_ROUNDS):
        got = tuple(sort_key_values(pts, key, metric_getter=perkey_getter) for key in keys)
        perkey_rounds += len(got)
    perkey_ms = (time.perf_counter() - start) * 1000.0
    assert perkey_rounds == SCALING_ROUNDS * 6

    elapsed = shared_ms + perkey_ms
    assert shared_counter[0] == 480 + SCALING_ROUNDS * 480
    assert perkey_counter[0] == 2_400 + SCALING_ROUNDS * 2_400
    assert _close_cols(shared_cols, perkey_cols)
    assert _ids(pts) == ref_ids
    detail = (
        f"shared {SCALING_ROUNDS} rounds {shared_ms:.3f} ms ({shared_ms / SCALING_ROUNDS:.4f} ms/round) + "
        f"per-key {SCALING_ROUNDS} rounds {perkey_ms:.3f} ms ({perkey_ms / SCALING_ROUNDS:.4f} ms/round) / "
        f"{SCALING_TITLE}; "
        f"kills getter calls per round=480 shared vs 2400 per-key (5x fewer), points=240, keys=6"
    )
    check_budget("sortkey_cse_scaling", elapsed, SCALING_BUDGET_MS, detail)


def main() -> int:
    bench_sortkey_cse_lmkd()
    bench_sortkey_cse_memcg()
    bench_sortkey_cse_pure()
    bench_sortkey_cse_scaling()
    if failures:
        print("BENCH SORT_KEY_CSE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH SORT_KEY_CSE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
