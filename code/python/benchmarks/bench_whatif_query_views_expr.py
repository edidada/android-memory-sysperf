#!/usr/bin/env python3
"""查询展示侧六入口接纳排序键表达式（`values` / `rows` / `marginal` / `pivot` / `pivot3` / `pivot_n`；7.67）的微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.52 节（7.67，走查 KN ~ KS）——`whatif_query.values / rows / marginal / pivot / pivot3 / pivot_n` 与三个
what-if 结果类的同名方法接纳 7.65 的十类排序键表达式节点（分组聚合 / 多轴分组 / 逐点算术 / 折指标名 / 折常量）：
每项只在计时循环外构建一次网格 / 合成点表与表达式节点，计时循环内只调用展示侧入口，
并断言结果（列值、主效应、交叉表键序、表格行列名与值）与输入不变量（原结果不被修改）以及线性复杂度（取数次数 O(点数 × 列数)）：

- qview_lmkd：走查 D 2×2 网格（4 点：`kills [1, 0, 0, 0]`）；300 轮 × 6 次 `WhatIfResult.*`：
  `values(avg_by(SOME, kills))` → `[0.5, 0.5, 0.0, 0.0]`、`marginal(SOME, avg_by(SOME, kills))` → `{40.0: 0.5, 6.0: 0.0}`、
  `pivot(SOME, THRASH, kills * 2)` → 4 格 `(40,50) 2 / (40,300) 0 / (6,50) 0 / (6,300) 0`、
  `pivot_n([THRASH, SOME], avg_by(SOME, kills))` → 4 格 `(50,40) 0.5 / (50,6) 0 / (300,40) 0.5 / (300,6) 0`、
  `rows(["kills", avg_by(SOME, kills)])` → 4 行、`rows([kills − kills])` → 4 行（列名 `0.0` 全 0.0），
  每轮返回 4+2+4+4+4+4 = 22 项；
- qview_memcg：走查 O 6 点（`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）；250 轮 × 6 次 `MemcgWhatIfResult.*`：
  `values(free_kb − avg_by(BG_HIGH, free_kb))` → `[0, 0, −225, 225, −150, 150]`、
  `marginal(ZRAM, free_kb − avg_by(BG_HIGH, free_kb))` → `{0: −125.0, 1 000: 125.0}`、
  `pivot(BG_HIGH, ZRAM, free_kb − avg_by(BG_HIGH, free_kb))` → 6 格、`pivot_n([ZRAM], avg_by(BG_HIGH, free_kb))` → 2 格、
  `rows(["free_kb", avg_by(BG_HIGH, free_kb)])` → 6 行、`rows([free_kb − avg_by(BG_HIGH, free_kb)])` → 6 行，
  每轮返回 6+2+6+2+6+6 = 28 项；
- qview_global：整机联动 CP 2×2 网格（4 点：`lmkd_blocked_steps [0, 2, 3, 3]`）；150 轮 × 6 次 `MemcgGlobalWhatIfResult.*`：
  `values(avg_by(MIN_ADJ, lmkd_blocked_steps))` → `[1, 1, 3, 3]`、`marginal(MIN_ADJ, avg_by(MIN_ADJ, lmkd_blocked_steps))` → `{800: 1.0, 850: 3.0}`、
  `pivot(MIN_ADJ, TIMEOUT, avg_by(MIN_ADJ, lmkd_blocked_steps))` → 4 格 `(800,0) 1 / (800,1000) 1 / (850,0) 3 / (850,1000) 3`、
  `pivot_n([TIMEOUT, MIN_ADJ], avg_by(MIN_ADJ, lmkd_blocked_steps))` → 4 格 `(0,800) 1 / (0,850) 3 / (1000,800) 1 / (1000,850) 3`、
  `rows(["lmkd_blocked_steps", avg_by(MIN_ADJ, lmkd_blocked_steps)])` → 4 行、`rows([lmkd_kills + 1])` → 4 行（列名 `(lmkd_kills + 1)` 3/3/2/2），
  每轮返回 4+2+4+4+4+4 = 22 项；
- qview_pure：合成 6 点表（`g = X(a / b / e)、Y(c / d / f)`；`kills [4, 8, 10, 9, 6, 3]`）与 8 点立方体（`g / h / k`，kills 1 ~ 8）；
  800 轮 × 8 次调用：
  `values(avg_by(g, kills))` → 6 项、`values(kills − avg_by(g, kills))` → 6 项、
  `marginal(g, h)(avg_by(h, kills))` → `{1: 5.75, 2: 8.5}`、
  `pivot(g, h, kills * 2)` → `{(X,1): 10, (X,2): 16, (Y,1): 13, (Y,2): 18}`、
  `pivot_n([h, g], kills − avg_by(g, kills))` → 4 格 `(1,X) −1 / (1,Y) −5/6 / (2,X) 2 / (2,Y) 5/3`、
  `rows([kills − avg_by(g, kills), kills − kills])` → 6 行（列名 `(kills - avg_by(g, kills))` 与 `0.0`）、
  `pivot3(g, h, k, avg_by((g, h), kills))` → 8 格 1.5 / 1.5 / 3.5 / 3.5 / 5.5 / 5.5 / 7.5 / 7.5、
  `pivot_n([h, k], avg_by((g, h), kills))` → 4 格 3.5 / 3.5 / 5.5 / 5.5；
  循环外另做线性复杂度断言：折常量列 0 次取数（与点数无关），裸指标名恰 n 次，分组 / 逐点表达式列 ≤ n / ≤ 2n 次，
  rows 多列 ≤ 2n 次（列间不做 CSE 也线性），自定义 axis_getter 表 ≤ n 次（O(点数)）。

用法（在 code/python 目录下）:
    python benchmarks/bench_whatif_query_views_expr.py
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
from sysperf.memcg_global_filter import (  # noqa: E402
    MetricBinary,
    MetricGroupAggregate,
)
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.whatif_query import (  # noqa: E402
    marginal,
    pivot,
    pivot3,
    pivot_n,
    rows,
    values,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 6 次展示侧入口（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 6 次展示侧入口（走查 O 6 点网格）
GLOBAL_BUDGET_MS = 3000.0  # 150 轮 × 6 次展示侧入口（整机联动 CP 4 点网格）
PURE_BUDGET_MS = 3000.0  # 800 轮 × 8 次纯层调用（合成 6 点表 + 8 点立方体）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
GLOBAL_ROUNDS = 150
PURE_ROUNDS = 800

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"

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


def _close(actual, expected, tol: float = 1e-6) -> bool:
    return abs(float(actual) - float(expected)) <= tol


def _close_seq(actual, expected, tol: float = 1e-6) -> bool:
    return len(actual) == len(expected) and all(
        _close(a, b, tol) for a, b in zip(actual, expected)
    )


def _eq_map(actual, expected, tol: float = 1e-6) -> bool:
    return list(actual.keys()) == list(expected.keys()) and all(
        _close(actual[k], expected[k], tol) for k in expected
    )


def _canon(name: str) -> str:
    return name


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / CP 与合成点表（与 test_whatif_query_views_expr.py 同口径）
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


def _cp_grid():
    return run_memcg_global_grid(
        [MemcgGroupConfig("app")],
        lambda: [
            MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
            MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
            MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
        ],
        [(0, [MemcgCharge(103, anon_kb=200)]), (500, []), (1000, [])],
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200,
            low_kb=500,
            lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True),
        ),
        free_kb=200,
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


def _cube_points():
    out = []
    kills = 1
    for g in ("X", "Y"):
        for h in (1, 2):
            for k in ("p", "q"):
                out.append(
                    SimpleNamespace(
                        name=f"{g}-{h}-{k}",
                        params={"n": kills - 1, "g": g, "h": h, "k": k},
                        summary={"kills": kills},
                    )
                )
                kills += 1
    return out


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 基准：qview_lmkd / qview_memcg / qview_global / qview_pure
# ---------------------------------------------------------------------------


def bench_qview_lmkd() -> None:
    res = _walk_d()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    pts = res.points
    all_ids = _ids(pts)
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    twice = MetricBinary("*", "kills", 2)
    zero = MetricBinary("-", "kills", "kills")
    g_name = "avg_by(backpressure.some_threshold, kills)"
    want_pivot = {(40.0, 50.0): 2.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0}
    want_pivot_n = {(50.0, 40.0): 0.5, (50.0, 6.0): 0.0, (300.0, 40.0): 0.5, (300.0, 6.0): 0.0}

    assert res.values(G_SOME) == [0.5, 0.5, 0.0, 0.0]
    assert _eq_map(res.marginal(SOME, G_SOME), {40.0: 0.5, 6.0: 0.0})
    assert _eq_map(res.pivot(SOME, THRASH, twice), want_pivot)
    assert _eq_map(res.pivot_n([THRASH, SOME], G_SOME), want_pivot_n)
    rr = res.rows(["kills", G_SOME])
    assert len(rr) == 4 and list(rr[0].keys())[-2:] == ["kills", g_name]
    assert [row["kills"] for row in rr] == [1, 0, 0, 0]
    assert [row[g_name] for row in rr] == [0.5, 0.5, 0.0, 0.0]
    rz = res.rows([zero])
    assert len(rz) == 4 and list(rz[0].keys())[-1] == "0.0"
    assert [row["0.0"] for row in rz] == [0.0, 0.0, 0.0, 0.0]
    original_kills = res.values("kills")

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(LMKD_ROUNDS):
        col = res.values(G_SOME)
        assert col == [0.5, 0.5, 0.0, 0.0]
        items_total += len(col)
        m = res.marginal(SOME, G_SOME)
        assert _eq_map(m, {40.0: 0.5, 6.0: 0.0})
        items_total += len(m)
        pv = res.pivot(SOME, THRASH, twice)
        assert _eq_map(pv, want_pivot)
        items_total += len(pv)
        pn = res.pivot_n([THRASH, SOME], G_SOME)
        assert _eq_map(pn, want_pivot_n)
        items_total += len(pn)
        rr = res.rows(["kills", G_SOME])
        assert len(rr) == 4 and list(rr[0].keys())[-2:] == ["kills", g_name]
        assert [row["kills"] for row in rr] == [1, 0, 0, 0]
        assert [row[g_name] for row in rr] == [0.5, 0.5, 0.0, 0.0]
        items_total += len(rr)
        rz = res.rows([zero])
        assert len(rz) == 4 and list(rz[0].keys())[-1] == "0.0"
        assert [row["0.0"] for row in rz] == [0.0, 0.0, 0.0, 0.0]
        items_total += len(rz)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * LMKD_ROUNDS == 1800
    assert items_total == (4 + 2 + 4 + 4 + 4 + 4) * LMKD_ROUNDS == 6600
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert res.values("kills") == original_kills == [1, 0, 0, 0]
    detail = (
        f"{LMKD_ROUNDS} iterations × 6 query-view calls on 4-point walkthrough D grid, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        "calls: values(avg_by(SOME, kills)) → [0.5, 0.5, 0.0, 0.0], "
        "marginal(SOME, avg_by(SOME, kills)) → {40.0: 0.5, 6.0: 0.0}, "
        "pivot(SOME, THRASH, kills * 2) → 4 cells (40,50) 2 / (40,300) 0 / (6,50) 0 / (6,300) 0, "
        "pivot_n([THRASH, SOME], avg_by(SOME, kills)) → 4 cells (50,40) 0.5 / (50,6) 0 / (300,40) 0.5 / (300,6) 0, "
        "rows(['kills', avg_by(SOME, kills)]) → 4 rows (kills 1/0/0/0, G 0.5/0.5/0/0), "
        "rows([kills - kills]) → 4 rows (column '0.0' all 0.0); "
        f"returned items per round=4+2+4+4+4+4=22, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qview_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_qview_memcg() -> None:
    o = _walk_o()
    assert len(o) == 6
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    pts = o.points
    all_ids = _ids(pts)
    G_O = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    diff = MetricBinary("-", "free_kb", G_O)
    g_name = "avg_by(group.bg.high_kb, free_kb)"
    d_name = "(free_kb - avg_by(group.bg.high_kb, free_kb))"
    want_diff = [0.0, 0.0, -225.0, 225.0, -150.0, 150.0]
    want_marg = {0: -125.0, 1_000: 125.0}
    want_pivot = {
        (0, 0): 0.0,
        (0, 1_000): 0.0,
        (1_000, 0): -225.0,
        (1_000, 1_000): 225.0,
        (1_600, 0): -150.0,
        (1_600, 1_000): 150.0,
    }
    want_g = [2_700.0, 2_700.0, 3_125.0, 3_125.0, 3_050.0, 3_050.0]

    assert o.values(diff) == want_diff
    assert _eq_map(o.marginal(ZRAM, diff), want_marg)
    assert _eq_map(o.pivot(BG_HIGH, ZRAM, diff), want_pivot)
    assert _eq_map(o.pivot_n([ZRAM], G_O), {(0,): 8_875 / 3, (1_000,): 8_875 / 3})
    rr = o.rows(["free_kb", G_O])
    assert len(rr) == 6 and list(rr[0].keys())[-2:] == ["free_kb", g_name]
    assert [row[g_name] for row in rr] == want_g
    rd = o.rows([diff])
    assert len(rd) == 6 and list(rd[0].keys())[-1] == d_name
    assert [row[d_name] for row in rd] == want_diff
    original_free = o.values("free_kb")

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(MEMCG_ROUNDS):
        col = o.values(diff)
        assert col == want_diff
        items_total += len(col)
        m = o.marginal(ZRAM, diff)
        assert _eq_map(m, want_marg)
        items_total += len(m)
        pv = o.pivot(BG_HIGH, ZRAM, diff)
        assert _eq_map(pv, want_pivot)
        items_total += len(pv)
        pn = o.pivot_n([ZRAM], G_O)
        assert _eq_map(pn, {(0,): 8_875 / 3, (1_000,): 8_875 / 3})
        items_total += len(pn)
        rr = o.rows(["free_kb", G_O])
        assert len(rr) == 6 and [row[g_name] for row in rr] == want_g
        items_total += len(rr)
        rd = o.rows([diff])
        assert len(rd) == 6 and [row[d_name] for row in rd] == want_diff
        items_total += len(rd)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * MEMCG_ROUNDS == 1500
    assert items_total == (6 + 2 + 6 + 2 + 6 + 6) * MEMCG_ROUNDS == 7000
    assert len(o) == 6 and _ids(o.points) == all_ids
    assert o.values("free_kb") == original_free == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    detail = (
        f"{MEMCG_ROUNDS} iterations × 6 query-view calls on walkthrough O 6-point grid, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        "calls: values(free_kb - avg_by(BG_HIGH, free_kb)) → [0, 0, -225, 225, -150, 150], "
        "marginal(ZRAM, diff) → {0: -125.0, 1000: 125.0}, "
        "pivot(BG_HIGH, ZRAM, diff) → 6 cells (0,0) 0 / (0,1000) 0 / (1000,0) -225 / (1000,1000) 225 / (1600,0) -150 / (1600,1000) 150, "
        "pivot_n([ZRAM], avg_by(BG_HIGH, free_kb)) → {(0,): 8875/3, (1000,): 8875/3}, "
        "rows(['free_kb', avg_by(BG_HIGH, free_kb)]) → 6 rows, "
        "rows([diff]) → 6 rows (column '(free_kb - avg_by(group.bg.high_kb, free_kb))'); "
        f"returned items per round=6+2+6+2+6+6=28, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qview_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def bench_qview_global() -> None:
    res = _cp_grid()
    assert len(res) == 4
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    pts = res.points
    all_ids = _ids(pts)
    G_CP = MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    plus1 = MetricBinary("+", "lmkd_kills", 1)
    g_name = "avg_by(link.lmkd.min_adj, lmkd_blocked_steps)"
    k_name = "(lmkd_kills + 1)"
    want_g = [1.0, 1.0, 3.0, 3.0]
    want_pivot = {(800, 0): 1.0, (800, 1_000): 1.0, (850, 0): 3.0, (850, 1_000): 3.0}
    want_pivot_n = {(0, 800): 1.0, (0, 850): 3.0, (1_000, 800): 1.0, (1_000, 850): 3.0}
    want_plus1 = [3.0, 3.0, 2.0, 2.0]

    assert res.values(G_CP) == want_g
    assert _eq_map(res.marginal(MIN_ADJ, G_CP), {800: 1.0, 850: 3.0})
    assert _eq_map(res.pivot(MIN_ADJ, TIMEOUT, G_CP), want_pivot)
    assert _eq_map(res.pivot_n([TIMEOUT, MIN_ADJ], G_CP), want_pivot_n)
    rr = res.rows(["lmkd_blocked_steps", G_CP])
    assert len(rr) == 4 and list(rr[0].keys())[-2:] == ["lmkd_blocked_steps", g_name]
    assert [row[g_name] for row in rr] == want_g
    rk = res.rows([plus1])
    assert len(rk) == 4 and list(rk[0].keys())[-1] == k_name
    assert [row[k_name] for row in rk] == want_plus1
    original_blocked = res.values("lmkd_blocked_steps")

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(GLOBAL_ROUNDS):
        col = res.values(G_CP)
        assert col == want_g
        items_total += len(col)
        m = res.marginal(MIN_ADJ, G_CP)
        assert _eq_map(m, {800: 1.0, 850: 3.0})
        items_total += len(m)
        pv = res.pivot(MIN_ADJ, TIMEOUT, G_CP)
        assert _eq_map(pv, want_pivot)
        items_total += len(pv)
        pn = res.pivot_n([TIMEOUT, MIN_ADJ], G_CP)
        assert _eq_map(pn, want_pivot_n)
        items_total += len(pn)
        rr = res.rows(["lmkd_blocked_steps", G_CP])
        assert len(rr) == 4 and [row[g_name] for row in rr] == want_g
        items_total += len(rr)
        rk = res.rows([plus1])
        assert len(rk) == 4 and [row[k_name] for row in rk] == want_plus1
        items_total += len(rk)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * GLOBAL_ROUNDS == 900
    assert items_total == (4 + 2 + 4 + 4 + 4 + 4) * GLOBAL_ROUNDS == 3300
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert res.values("lmkd_blocked_steps") == original_blocked == [0, 2, 3, 3]
    detail = (
        f"{GLOBAL_ROUNDS} iterations × 6 query-view calls on global-link CP 4-point grid, "
        f"avg {elapsed / GLOBAL_ROUNDS:.4f} ms/round; "
        "calls: values(avg_by(MIN_ADJ, lmkd_blocked_steps)) → [1, 1, 3, 3], "
        "marginal(MIN_ADJ, G_CP) → {800: 1.0, 850: 3.0}, "
        "pivot(MIN_ADJ, TIMEOUT, G_CP) → 4 cells (800,0) 1 / (800,1000) 1 / (850,0) 3 / (850,1000) 3, "
        "pivot_n([TIMEOUT, MIN_ADJ], G_CP) → 4 cells (0,800) 1 / (0,850) 3 / (1000,800) 1 / (1000,850) 3, "
        "rows(['lmkd_blocked_steps', avg_by(MIN_ADJ, lmkd_blocked_steps)]) → 4 rows, "
        "rows([lmkd_kills + 1]) → 4 rows (column '(lmkd_kills + 1)' 3/3/2/2); "
        f"returned items per round=4+2+4+4+4+4=22, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qview_global", elapsed, GLOBAL_BUDGET_MS, detail)


def bench_qview_pure() -> None:
    points = _nested_points()
    assert len(points) == 6
    cube = _cube_points()
    assert len(cube) == 8
    av = {"g": ("X", "Y"), "h": (1, 2)}
    av3 = {"g": ("X", "Y"), "h": (1, 2), "k": ("p", "q")}
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    gh_avg = MetricGroupAggregate("avg_by", ("g", "h"), "kills")
    diff = MetricBinary("-", "kills", G)
    zero = MetricBinary("-", "kills", "kills")
    twice = MetricBinary("*", "kills", 2)
    want_g = [6.0, 6.0, 22 / 3, 22 / 3, 6.0, 22 / 3]
    want_diff = [-2.0, 2.0, 8 / 3, 5 / 3, 0.0, -13 / 3]
    want_pivot = {("X", 1): 10.0, ("X", 2): 16.0, ("Y", 1): 13.0, ("Y", 2): 18.0}
    want_pivot_n = {(1, "X"): -1.0, (1, "Y"): -5 / 6, (2, "X"): 2.0, (2, "Y"): 5 / 3}
    want_p3 = {
        ("X", 1, "p"): 1.5,
        ("X", 1, "q"): 1.5,
        ("X", 2, "p"): 3.5,
        ("X", 2, "q"): 3.5,
        ("Y", 1, "p"): 5.5,
        ("Y", 1, "q"): 5.5,
        ("Y", 2, "p"): 7.5,
        ("Y", 2, "q"): 7.5,
    }
    want_pn_hk = {(1, "p"): 3.5, (1, "q"): 3.5, (2, "p"): 5.5, (2, "q"): 5.5}

    assert _close_seq(values(points, G, metric_value=_synth_getter), want_g)
    assert _close_seq(values(points, diff, metric_value=_synth_getter), want_diff)
    assert _eq_map(
        marginal(("g", "h"), av, points, "h", H, canonicalize=_canon, metric_value=_synth_getter),
        {1: 5.75, 2: 8.5},
    )
    assert _eq_map(
        pivot(("g", "h"), av, points, "g", "h", twice, canonicalize=_canon, metric_value=_synth_getter),
        want_pivot,
    )
    assert _eq_map(
        pivot_n(("g", "h"), av, points, ["h", "g"], diff, canonicalize=_canon, metric_value=_synth_getter),
        want_pivot_n,
    )
    rr = rows(points, [diff, zero], metric_value=_synth_getter)
    assert len(rr) == 6
    assert list(rr[0].keys()) == ["n", "g", "h", "(kills - avg_by(g, kills))", "0.0"]
    assert _close_seq([row["(kills - avg_by(g, kills))"] for row in rr], want_diff)
    assert [row["0.0"] for row in rr] == [0.0] * 6
    p3 = pivot3(
        ("g", "h", "k"), av3, cube, "g", "h", "k", gh_avg, canonicalize=_canon, metric_value=_synth_getter
    )
    assert len(p3) == 8 and _eq_map(p3, want_p3)
    pn_hk = pivot_n(
        ("g", "h", "k"), av3, cube, ["h", "k"], gh_avg, canonicalize=_canon, metric_value=_synth_getter
    )
    assert _eq_map(pn_hk, want_pn_hk)

    # 线性复杂度断言：折常量列 0 次取数（与点数无关），裸指标名恰 n 次，表达式列 ≤ n / ≤ 2n 次，rows 多列 ≤ 2n 次
    counts = {"n": 0}

    def counting_getter(point, metric):
        counts["n"] += 1
        return _synth_getter(point, metric)

    counts["n"] = 0
    assert values(points, zero, metric_value=counting_getter) == [0.0] * 6
    assert counts["n"] == 0
    counts["n"] = 0
    values(points, "kills", metric_value=counting_getter)
    assert counts["n"] == 6
    counts["n"] = 0
    values(points, G, metric_value=counting_getter)
    assert counts["n"] <= 6
    counts["n"] = 0
    values(points, diff, metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    marginal(("g", "h"), av, points, "g", G, canonicalize=_canon, metric_value=counting_getter)
    assert counts["n"] <= 6
    counts["n"] = 0
    marginal(("g", "h"), av, points, "g", diff, canonicalize=_canon, metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    pivot(("g", "h"), av, points, "g", "h", diff, canonicalize=_canon, metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    pivot_n(("g", "h"), av, points, ["h", "g"], diff, canonicalize=_canon, metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    pivot3(
        ("g", "h", "k"), av3, cube, "g", "h", "k", gh_avg, canonicalize=_canon, metric_value=counting_getter
    )
    assert counts["n"] <= 8
    counts["n"] = 0
    rows(points, [zero], metric_value=counting_getter)
    assert counts["n"] == 0
    counts["n"] = 0
    rows(points, [zero, zero], metric_value=counting_getter)
    assert counts["n"] == 0
    counts["n"] = 0
    rows(points, ["kills", G], metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    rows(points, [G, G], metric_value=counting_getter)
    assert counts["n"] <= 12
    counts["n"] = 0
    rows(points, [diff, zero], metric_value=counting_getter)
    assert counts["n"] <= 12
    original_kills = [p.summary["kills"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    items_total = 0
    for _ in range(PURE_ROUNDS):
        col = values(points, G, metric_value=_synth_getter)
        assert _close_seq(col, want_g)
        items_total += len(col)
        col = values(points, diff, metric_value=_synth_getter)
        assert _close_seq(col, want_diff)
        items_total += len(col)
        m = marginal(("g", "h"), av, points, "h", H, canonicalize=_canon, metric_value=_synth_getter)
        assert _eq_map(m, {1: 5.75, 2: 8.5})
        items_total += len(m)
        pv = pivot(("g", "h"), av, points, "g", "h", twice, canonicalize=_canon, metric_value=_synth_getter)
        assert _eq_map(pv, want_pivot)
        items_total += len(pv)
        pn = pivot_n(("g", "h"), av, points, ["h", "g"], diff, canonicalize=_canon, metric_value=_synth_getter)
        assert _eq_map(pn, want_pivot_n)
        items_total += len(pn)
        rr = rows(points, [diff, zero], metric_value=_synth_getter)
        assert len(rr) == 6 and [row["0.0"] for row in rr] == [0.0] * 6
        assert _close_seq([row["(kills - avg_by(g, kills))"] for row in rr], want_diff)
        items_total += len(rr)
        p3 = pivot3(
            ("g", "h", "k"), av3, cube, "g", "h", "k", gh_avg, canonicalize=_canon, metric_value=_synth_getter
        )
        assert _eq_map(p3, want_p3)
        items_total += len(p3)
        pn_hk = pivot_n(
            ("g", "h", "k"), av3, cube, ["h", "k"], gh_avg, canonicalize=_canon, metric_value=_synth_getter
        )
        assert _eq_map(pn_hk, want_pn_hk)
        items_total += len(pn_hk)
        calls_total += 8

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 8 * PURE_ROUNDS == 6400
    assert items_total == (6 + 6 + 2 + 4 + 4 + 6 + 8 + 4) * PURE_ROUNDS == 32000
    assert len(points) == 6 and len(cube) == 8
    assert [p.summary["kills"] for p in points] == original_kills == [4, 8, 10, 9, 6, 3]
    detail = (
        f"{PURE_ROUNDS} iterations × 8 query-view calls, avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        "values=2 (avg_by(g, kills) 6 items; kills − avg_by(g, kills) 6 items), "
        "marginal(g, avg_by(h, kills)) → {1: 5.75, 2: 8.5}, pivot(g, h, kills * 2) → 4 cells 10 / 16 / 13 / 18, "
        "pivot_n([h, g], kills − avg_by(g, kills)) → 4 cells -1 / -5/6 / 2 / 5/3, "
        "rows([kills − avg_by(g, kills), kills − kills]) → 6 rows (columns '(kills - avg_by(g, kills))' and '0.0'), "
        "pivot3(g, h, k, avg_by((g, h), kills)) → 8 cells 1.5 / 1.5 / 3.5 / 3.5 / 5.5 / 5.5 / 7.5 / 7.5, "
        "pivot_n([h, k], avg_by((g, h), kills)) → 4 cells 3.5 / 3.5 / 5.5 / 5.5; "
        "linearity: getter calls == 0 for kills − kills (values / rows 1 列 / rows 2 列), == 6 for kills (values), "
        "≤ 6 for avg_by(g, kills) (values / marginal), ≤ 12 for kills − avg_by(g, kills) (values / marginal / pivot / pivot_n), "
        "≤ 8 for pivot3(avg_by((g, h), kills)) on 8 cube points, ≤ 12 for rows(['kills', avg_by(g, kills)]) / rows([G, G]) / rows([diff, zero]); "
        f"returned items per round=6+6+2+4+4+6+8+4=40, total items={items_total}, total calls={calls_total}"
    )
    check_budget("qview_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_qview_lmkd()
    bench_qview_memcg()
    bench_qview_global()
    bench_qview_pure()
    if failures:
        print("BENCH QUERY_VIEWS FAILED: " + "; ".join(failures))
        return 1
    print("BENCH QUERY_VIEWS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
