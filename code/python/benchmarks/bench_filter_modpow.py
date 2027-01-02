#!/usr/bin/env python3
"""过滤表达式的取模 / 幂 / 一元负号算术子表达式微基准（7.50）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.35 节（7.50，走查 HE ~ HI）——`memcg_global_filter` 把 `FILTER_ARITH_OPS` 扩到六元组
`("+", "-", "*", "/", "%", "**")`（`_power_value` 拦截 0 的负数次幂 / 复数结果 / 溢出）、新增 frozen 节点
`MetricNeg(operand)`（一元负号，`_arith_value` / `_collect_arith_aggregates` / `_describe_arith` 各加一个分支，
`normalize_filter` 拒直接当条件），六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即支持。每项只在计时
循环外构建一次网格 / 报告 / 合成点表与参照结果，计时循环内只调用 `filter_grid` / `filter_by_metrics` /
`describe_filter` 并断言结构不变量（点 / 行逐 id 复用、轴收窄、新对象 `is not` 参照、原对象不变）：
- modpow_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]`）；300 轮 × 4 次
  `lmkd_whatif.WhatIfResult.filter_grid`：`-kills <= -1`（P0）/ `kills ** 2 == 1`（P0）/
  `reclaimed_file_kb % 400 == 0`（P2 / P3）/ `-(reclaimed_file_kb - 800) >= 200`（P0 / P1），每轮留 1+1+2+2 = 6 点；
- modpow_memcg：走查 O 6 点与走查 P 6 点；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.filter_grid`：
  O `group.bg.throttled_steps % 2 == 0`（O0 / O1 / O4 / O5，4 点）/ O `-group.bg.throttled_steps <= -2`
  （O2 / O4，2 点）/ P `-free_kb >= -3300`（P0 / P4，2 点）/ P `oom_kills_total ** 2 == 1`（P2 / P3，2 点），
  每轮留 4+2+2+2 = 10 点；
- modpow_reports：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`；150 轮 × 4 次：CB
  `backpressure_steps ** 2 == 4`（A / B，2 行）/ CB `-peak_some <= -30`（C / D，2 行）/ Memcg CB
  `compress_ms % 2 == 1`（行 11，1 行）/ Memcg CB `-(compress_ms - 6) <= 1.5`（行 7，1 行），每轮留 2+2+1+1 = 6 行；
- modpow_pure：合成 3 点表（`kills [4, 0, 2.5]`、`steps [2, 5, 2]`、`free [10, 3, 5]`）；2000 轮 × 6 次
  `filter_by_metrics`（`kills % 2 == 0` → a / b、`-kills <= -2` → a / c、`steps ** 2 >= 9` → b、
  `-(kills - steps) >= 2` → b、`(-kills) ** 3 <= -64` → a、`-kills <= -avg(kills)` → a / c（avg = 6.5 / 3 ≈ 2.1667））
  并对每轮结果断言，每轮留 2+2+1+1+1+2 = 8 点；另每轮 1 次 `describe_filter`（`-(kills + 1) >= 0`），
  12 000 → 14 000 次调用。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_modpow.py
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
    FILTER_ARITH_OPS,
    MetricAggregate,
    MetricBinary,
    MetricCompare,
    MetricNeg,
    describe_filter,
    filter_by_metrics,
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
PURE_BUDGET_MS = 3000.0  # 2000 轮 × 7 次（6 次 filter_by_metrics + 1 次 describe_filter，合成 3 点表）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150
PURE_ROUNDS = 2000

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
CR = "memcg.compress_ratio"

LMKD_TITLE = "walkthrough D 2×2 grid: some_threshold [40.0, 6.0] × thrashing_limit [50.0, 300.0] (4 points)"
MEMCG_TITLE = "walkthrough O 6-point grid + walkthrough P 6-point grid (bg.high_kb × zram_limit_kb / app.max_kb × compress_ratio)"
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport + walkthrough Q 12-row MemcgCostBenefitReport"
)
PURE_TITLE = "synthetic 3-point table: kills [4, 0, 2.5] × steps [2, 5, 2] × free [10, 3, 5]"

AVG_KILLS = 6.5 / 3

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q 与合成 3 点表（与 tests/test_filter_modpow.py 同口径）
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


def _m_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _grid_o():
    """走查 O 6 点网格。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        _m_steps(),
        {BG_HIGH: [0, 1_000, 1_600], ZRAM: [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _n_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300)]


def _n_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


def _n_steps():
    return [
        (0, [MemcgCharge(303, file_kb=300)]),
        (1_000, [MemcgCharge(301, anon_kb=500)]),
        (2_000, [MemcgCharge(301, anon_kb=500)]),
        (3_000, [MemcgCharge(301, anon_kb=100)]),
        (4_000, []),
    ]


def _n_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def _grid_p():
    """走查 P 6 点网格。"""
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        _n_steps(),
        {APP_MAX: [0, 1_300, 1_600], CR: [2.0, 4.0]},
        config=_n_config(),
        free_kb=4_000,
    )


def _cb_scan_cfg() -> SimConfig:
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


def _report_g():
    """走查 G 2×2 报告 4 行。"""
    return run_cost_benefit_scan(
        _cb_scan_cfg(),
        lambda: [_cb_proc()],
        [(0, 350), (1_000, 350)],
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _report_q():
    """走查 Q 12 行报告。"""
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        _m_steps(),
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _point_ids(res) -> tuple:
    return tuple(id(p) for p in res.points)


def _row_ids(rep) -> tuple:
    return tuple(id(r) for r in rep.rows)


def _synth_points():
    rows = [
        (
            "a",
            {
                "kills": 4,
                "steps": 2,
                "free": 10,
                "zero": 0,
                "flag": True,
                "text": "x",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "b",
            {
                "kills": 0,
                "steps": 5,
                "free": 3,
                "zero": 0,
                "flag": False,
                "text": "y",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "c",
            {
                "kills": 2.5,
                "steps": 2,
                "free": 5,
                "zero": 0,
                "flag": False,
                "text": "z",
                "nil": None,
                "nan": float("nan"),
            },
        ),
    ]
    return [SimpleNamespace(name=n, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.filter_grid（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_filter_modpow_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次 `%` / `**` / `MetricNeg` filter_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 参照结果（计时外构建）
    # 1) -kills <= -1 → P0
    neg_ref = grid.filter_grid(MetricCompare(MetricNeg("kills"), "<=", -1))
    assert neg_ref is not grid
    assert _point_ids(neg_ref) == (id(p0),)
    assert neg_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert neg_ref.values("kills") == [1]

    # 2) kills ** 2 == 1 → P0
    pow_ref = grid.filter_grid(MetricCompare(MetricBinary("**", "kills", 2), "==", 1))
    assert _point_ids(pow_ref) == (id(p0),)
    assert pow_ref.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert pow_ref.values("kills") == [1]

    # 3) reclaimed_file_kb % 400 == 0 → P2 / P3（600 % 400 = 200；800 % 400 = 0）
    mod_ref = grid.filter_grid(MetricCompare(MetricBinary("%", "reclaimed_file_kb", 400), "==", 0))
    assert _point_ids(mod_ref) == (id(p2), id(p3))
    assert mod_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert mod_ref.values("reclaimed_file_kb") == [800, 800]

    # 4) -(reclaimed_file_kb - 800) >= 200 → reclaimed <= 600 → P0 / P1
    shifted_ref = grid.filter_grid(
        MetricCompare(MetricNeg(MetricBinary("-", "reclaimed_file_kb", 800)), ">=", 200)
    )
    assert _point_ids(shifted_ref) == (id(p0), id(p1))
    assert shifted_ref.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert shifted_ref.values("reclaimed_file_kb") == [600, 600]
    assert shifted_ref.values("kills") == [1, 0]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) -kills <= -1 → P0
        res = grid.filter_grid(MetricCompare(MetricNeg("kills"), "<=", -1))
        assert res is not neg_ref and res is not grid
        assert _point_ids(res) == (id(p0),)
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert res.values("kills") == [1]
        # 2) kills ** 2 == 1 → P0
        res = grid.filter_grid(MetricCompare(MetricBinary("**", "kills", 2), "==", 1))
        assert res is not pow_ref
        assert _point_ids(res) == (id(p0),)
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert res.values("kills") == [1]
        # 3) reclaimed_file_kb % 400 == 0 → P2 / P3
        res = grid.filter_grid(
            MetricCompare(MetricBinary("%", "reclaimed_file_kb", 400), "==", 0)
        )
        assert res is not mod_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [800, 800]
        # 4) -(reclaimed_file_kb - 800) >= 200 → P0 / P1
        res = grid.filter_grid(
            MetricCompare(MetricNeg(MetricBinary("-", "reclaimed_file_kb", 800)), ">=", 200)
        )
        assert res is not shifted_ref
        assert _point_ids(res) == (id(p0), id(p1))
        assert res.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
        assert res.values("reclaimed_file_kb") == [600, 600]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    # 原网格不变
    assert len(grid) == 4
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (-kills=1, kills**2=1, reclaimed%400=1, -(reclaimed-800)=1), "
        f"kept points per round=1+1+2+2=6, points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("modpow_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.filter_grid（走查 O + 走查 P）
# ---------------------------------------------------------------------------


def bench_filter_modpow_memcg() -> None:
    """走查 O 6 点与走查 P 6 点网格 250 轮 × 4 次 `%` / `**` / `MetricNeg` filter_grid。"""
    grid_o = _grid_o()
    grid_p = _grid_p()
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_o.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    o0, o1, o2, o3, o4, o5 = grid_o.points
    p0, p1, p2, p3, p4, p5 = grid_p.points

    # 参照结果（计时外构建）
    # 1) O：throttled_steps % 2 == 0 → O0 / O1 / O4 / O5
    even_ref = grid_o.filter_grid(
        MetricCompare(MetricBinary("%", "group.bg.throttled_steps", 2), "==", 0)
    )
    assert even_ref is not grid_o
    assert _point_ids(even_ref) == (id(o0), id(o1), id(o4), id(o5))
    assert even_ref.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert even_ref.values("group.bg.throttled_steps") == [0, 0, 2, 0]

    # 2) O：-throttled_steps <= -2 → O2 / O4
    neg_ref = grid_o.filter_grid(MetricCompare(MetricNeg("group.bg.throttled_steps"), "<=", -2))
    assert _point_ids(neg_ref) == (id(o2), id(o4))
    assert neg_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert neg_ref.values("group.bg.throttled_steps") == [3, 2]

    # 3) P：-free_kb >= -3300 → free <= 3300 → P0 / P4
    free_ref = grid_p.filter_grid(MetricCompare(MetricNeg("free_kb"), ">=", -3_300))
    assert free_ref is not grid_p
    assert _point_ids(free_ref) == (id(p0), id(p4))
    assert free_ref.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert free_ref.values("free_kb") == [3_250, 3_250]

    # 4) P：oom_kills_total ** 2 == 1 → P2 / P3
    pow_ref = grid_p.filter_grid(
        MetricCompare(MetricBinary("**", "oom_kills_total", 2), "==", 1)
    )
    assert _point_ids(pow_ref) == (id(p2), id(p3))
    assert pow_ref.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert pow_ref.values("first_oom_kill_step") == [3, 3]

    original_o_ids = _point_ids(grid_o)
    original_p_ids = _point_ids(grid_p)
    o_axes_snapshot = dict(grid_o.axis_values)
    p_axes_snapshot = dict(grid_p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) O：throttled_steps % 2 == 0 → O0 / O1 / O4 / O5
        res = grid_o.filter_grid(
            MetricCompare(MetricBinary("%", "group.bg.throttled_steps", 2), "==", 0)
        )
        assert res is not even_ref and res is not grid_o
        assert _point_ids(res) == (id(o0), id(o1), id(o4), id(o5))
        assert res.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
        assert res.values("group.bg.throttled_steps") == [0, 0, 2, 0]
        # 2) O：-throttled_steps <= -2 → O2 / O4
        res = grid_o.filter_grid(MetricCompare(MetricNeg("group.bg.throttled_steps"), "<=", -2))
        assert res is not neg_ref
        assert _point_ids(res) == (id(o2), id(o4))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
        assert res.values("group.bg.throttled_steps") == [3, 2]
        # 3) P：-free_kb >= -3300 → P0 / P4
        res = grid_p.filter_grid(MetricCompare(MetricNeg("free_kb"), ">=", -3_300))
        assert res is not free_ref and res is not grid_p
        assert _point_ids(res) == (id(p0), id(p4))
        assert res.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
        assert res.values("free_kb") == [3_250, 3_250]
        # 4) P：oom_kills_total ** 2 == 1 → P2 / P3
        res = grid_p.filter_grid(
            MetricCompare(MetricBinary("**", "oom_kills_total", 2), "==", 1)
        )
        assert res is not pow_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
        assert res.values("first_oom_kill_step") == [3, 3]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    # 原网格不变
    assert len(grid_o) == 6 and len(grid_p) == 6
    assert _point_ids(grid_o) == original_o_ids
    assert _point_ids(grid_p) == original_p_ids
    assert dict(grid_o.axis_values) == o_axes_snapshot
    assert dict(grid_p.axis_values) == p_axes_snapshot
    assert grid_o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert grid_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O throttled%2=1, O -throttled=1, P -free=1, P oom**2=1), "
        f"kept points per round=4+2+2+2=10, points=6+6 "
        f"axis_values=O{o_axes_snapshot} P{p_axes_snapshot}"
    )
    check_budget("modpow_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：CostBenefitReport（走查 G）+ MemcgCostBenefitReport（走查 Q）
# ---------------------------------------------------------------------------


def bench_filter_modpow_reports() -> None:
    """走查 G 4 行与走查 Q 12 行报告 150 轮 × 4 次 `%` / `**` / `MetricNeg` filter_grid。"""
    cb = _report_g()
    mq = _report_q()
    assert len(cb) == 4 and len(mq) == 12
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    r0, r1, r2, r3 = cb.rows
    R = mq.rows

    # 参照结果（计时外构建）
    # 1) CB：backpressure_steps ** 2 == 4 → A / B（steps 2 → 4；C / D steps 1 → 1）
    steps_ref = cb.filter_grid(MetricCompare(MetricBinary("**", "backpressure_steps", 2), "==", 4))
    assert steps_ref is not cb
    assert _row_ids(steps_ref) == (id(r0), id(r1))
    assert steps_ref.some_thresholds == (6.0,)
    assert steps_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in steps_ref.rows] == [2, 2]

    # 2) CB：-peak_some <= -30 → peak >= 30 → C / D
    peak_ref = cb.filter_grid(MetricCompare(MetricNeg("peak_some"), "<=", -30))
    assert _row_ids(peak_ref) == (id(r2), id(r3))
    assert peak_ref.some_thresholds == (20.0,)
    assert peak_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in peak_ref.rows] == [30.0, 33.0]

    # 3) Memcg CB：compress_ms % 2 == 1 → 行 11（3.0 % 2 = 1.0；行 7 的 4.5 % 2 = 0.5）
    odd_ref = mq.filter_grid(MetricCompare(MetricBinary("%", "compress_ms", 2), "==", 1))
    assert odd_ref is not mq
    assert _row_ids(odd_ref) == (id(R[11]),)
    assert odd_ref.high_kb == (1_600,)
    assert odd_ref.zram_limit_kb == (1_000,)
    assert odd_ref.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in odd_ref.rows] == [3.0]

    # 4) Memcg CB：-(compress_ms - 6) <= 1.5 → compress >= 4.5 → 行 7
    shifted_ref = mq.filter_grid(
        MetricCompare(MetricNeg(MetricBinary("-", "compress_ms", 6)), "<=", 1.5)
    )
    assert _row_ids(shifted_ref) == (id(R[7]),)
    assert shifted_ref.high_kb == (1_000,)
    assert shifted_ref.zram_limit_kb == (1_000,)
    assert shifted_ref.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in shifted_ref.rows] == [4.5]

    cb_row_ids = _row_ids(cb)
    mq_row_ids = _row_ids(mq)
    cb_axes_snapshot = (cb.some_thresholds, cb.swap_cost_some_per_mb)
    mq_axes_snapshot = (mq.high_kb, mq.zram_limit_kb, mq.compress_ms_per_mb)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) CB：backpressure_steps ** 2 == 4 → A / B
        res = cb.filter_grid(MetricCompare(MetricBinary("**", "backpressure_steps", 2), "==", 4))
        assert res is not steps_ref and res is not cb
        assert _row_ids(res) == (id(r0), id(r1))
        assert res.some_thresholds == (6.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.backpressure_steps for r in res.rows] == [2, 2]
        # 2) CB：-peak_some <= -30 → C / D
        res = cb.filter_grid(MetricCompare(MetricNeg("peak_some"), "<=", -30))
        assert res is not peak_ref
        assert _row_ids(res) == (id(r2), id(r3))
        assert res.some_thresholds == (20.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.peak_some for r in res.rows] == [30.0, 33.0]
        # 3) Memcg CB：compress_ms % 2 == 1 → 行 11
        res = mq.filter_grid(MetricCompare(MetricBinary("%", "compress_ms", 2), "==", 1))
        assert res is not odd_ref and res is not mq
        assert _row_ids(res) == (id(R[11]),)
        assert res.high_kb == (1_600,)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in res.rows] == [3.0]
        # 4) Memcg CB：-(compress_ms - 6) <= 1.5 → 行 7
        res = mq.filter_grid(
            MetricCompare(MetricNeg(MetricBinary("-", "compress_ms", 6)), "<=", 1.5)
        )
        assert res is not shifted_ref
        assert _row_ids(res) == (id(R[7]),)
        assert res.high_kb == (1_000,)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in res.rows] == [4.5]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    # 原报告不变
    assert len(cb) == 4 and len(mq) == 12
    assert _row_ids(cb) == cb_row_ids
    assert _row_ids(mq) == mq_row_ids
    assert (cb.some_thresholds, cb.swap_cost_some_per_mb) == cb_axes_snapshot
    assert (mq.high_kb, mq.zram_limit_kb, mq.compress_ms_per_mb) == mq_axes_snapshot
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CB bp**2=1, CB -peak_some=1, Memcg CB compress%2=1, "
        f"Memcg CB -(compress-6)=1), kept rows per round=2+2+1+1=6, rows=4+12 "
        f"CB{cb_axes_snapshot} MQ{mq_axes_snapshot}"
    )
    check_budget("modpow_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：纯层 filter_by_metrics / describe_filter（合成 3 点表）
# ---------------------------------------------------------------------------


def bench_filter_modpow_pure() -> None:
    """合成 3 点表 2000 轮 × 6 次 `%` / `**` / `MetricNeg` filter_by_metrics + 1 次 describe_filter。"""
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    points = _synth_points()
    a, b, c = points
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == [2, 5, 2]
    assert [p.summary["free"] for p in points] == [10, 3, 5]

    avg_kills = MetricAggregate("avg", "kills")

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    # 参照结果（计时外构建）
    # 1) kills % 2 == 0 → a（4 % 2 = 0）/ b（0 % 2 = 0）；c 2.5 % 2 = 0.5 不满足
    mod_ref = keep(MetricCompare(MetricBinary("%", "kills", 2), "==", 0))
    assert mod_ref == (a, b)
    # 2) -kills <= -2 → a（-4）/ c（-2.5）；b 为 -0.0 不满足
    neg_ref = keep(MetricCompare(MetricNeg("kills"), "<=", -2))
    assert neg_ref == (a, c)
    # 3) steps ** 2 >= 9 → b（25）；a / c 为 4
    pow_ref = keep(MetricCompare(MetricBinary("**", "steps", 2), ">=", 9))
    assert pow_ref == (b,)
    # 4) -(kills - steps) >= 2 → b（-(0 - 5) = 5）；a 为 -2、c 为 -0.5
    diff_ref = keep(MetricCompare(MetricNeg(MetricBinary("-", "kills", "steps")), ">=", 2))
    assert diff_ref == (b,)
    # 5) (-kills) ** 3 <= -64 → a（(-4) ** 3 = -64）；b 为 -0.0、c 为 -15.625
    cube_ref = keep(MetricCompare(MetricBinary("**", MetricNeg("kills"), 3), "<=", -64))
    assert cube_ref == (a,)
    # 6) -kills <= -avg(kills)（avg = 6.5 / 3 ≈ 2.1667）→ kills >= 2.1667 → a / c
    agg_ref = keep(MetricCompare(MetricNeg("kills"), "<=", MetricNeg(avg_kills)))
    assert agg_ref == (a, c)

    # describe_filter 参照
    assert (
        describe_filter(MetricCompare(MetricNeg(MetricBinary("+", "kills", 1)), ">=", 0))
        == "-(kills + 1) >= 0"
    )
    assert describe_filter(MetricCompare(MetricBinary("%", "kills", 2), "==", 0)) == "(kills % 2) == 0"
    assert describe_filter(MetricCompare(MetricBinary("**", "steps", 2), ">=", 9)) == "(steps ** 2) >= 9"

    original_kills = [p.summary["kills"] for p in points]
    original_steps = [p.summary["steps"] for p in points]
    original_free = [p.summary["free"] for p in points]

    start = time.perf_counter()
    calls_total = 0
    for _ in range(PURE_ROUNDS):
        # 1) kills % 2 == 0 → a / b
        kept = keep(MetricCompare(MetricBinary("%", "kills", 2), "==", 0))
        assert kept == (a, b)
        # 2) -kills <= -2 → a / c
        kept = keep(MetricCompare(MetricNeg("kills"), "<=", -2))
        assert kept == (a, c)
        # 3) steps ** 2 >= 9 → b
        kept = keep(MetricCompare(MetricBinary("**", "steps", 2), ">=", 9))
        assert kept == (b,)
        # 4) -(kills - steps) >= 2 → b
        kept = keep(MetricCompare(MetricNeg(MetricBinary("-", "kills", "steps")), ">=", 2))
        assert kept == (b,)
        # 5) (-kills) ** 3 <= -64 → a
        kept = keep(MetricCompare(MetricBinary("**", MetricNeg("kills"), 3), "<=", -64))
        assert kept == (a,)
        # 6) -kills <= -avg(kills) → a / c
        kept = keep(MetricCompare(MetricNeg("kills"), "<=", MetricNeg(avg_kills)))
        assert kept == (a, c)
        calls_total += 6
        # 7) describe_filter：-(kills + 1) >= 0
        assert describe_filter(MetricCompare(MetricNeg(MetricBinary("+", "kills", 1)), ">=", 0)) == (
            "-(kills + 1) >= 0"
        )
        calls_total += 1

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 7 * PURE_ROUNDS == 14000
    # 原表与归一不变
    assert len(points) == 3
    assert [p.summary["kills"] for p in points] == original_kills == [4, 0, 2.5]
    assert [p.summary["steps"] for p in points] == original_steps == [2, 5, 2]
    assert [p.summary["free"] for p in points] == original_free == [10, 3, 5]
    dup_node = MetricCompare(MetricNeg("kills"), "<=", MetricNeg(avg_kills))
    assert normalize_filter(dup_node) is dup_node
    detail = (
        f"{PURE_ROUNDS} iterations × {PURE_TITLE}, "
        f"avg {elapsed / PURE_ROUNDS:.4f} ms/round; "
        f"calls per round=7 (filter_by_metrics=6: kills%2=1, -kills=1, steps**2=1, "
        f"-(kills-steps)=1, (-kills)**3=1, -kills<=-avg(kills)=1; describe_filter=1), "
        f"kept points per round=2+2+1+1+1+2=8, filter_by_metrics calls=12000, total calls=14000"
    )
    check_budget("modpow_pure", elapsed, PURE_BUDGET_MS, detail)


def main() -> int:
    bench_filter_modpow_lmkd()
    bench_filter_modpow_memcg()
    bench_filter_modpow_reports()
    bench_filter_modpow_pure()
    if failures:
        print("BENCH FILTER_MODPOW FAILED: " + "; ".join(failures))
        return 1
    print("BENCH FILTER_MODPOW ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
