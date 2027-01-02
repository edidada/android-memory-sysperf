#!/usr/bin/env python3
"""多指标字典序 Top-N 与按轴分组每组 Top-N（`top_grid_multi` / `top_grid_by`）微基准（7.46）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.31 节（7.46，走查 GJ ~ GO）——公共查询层 `whatif_query` 新增 `check_rank_metrics /
rank_points_multi / top_points_multi / top_points_by_group`，六个 what-if / 代价-收益结果类新增
`top_grid_multi(metrics, n, *, maximize=())` 与 `top_grid_by(group_by, metric, n, *, maximize=False)`。
每项只在计时循环外构建一次网格 / 报告，计时循环内只调用新方法并断言结构不变量（点 / 行逐 id 复用、排名顺序、
轴收窄、新对象 `is not` 参照、原对象不变）：
- multi_group_lmkd：走查 D 2×2 网格（4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]`）；
  200 轮 × 4 次：`top_grid_multi(("kills", "reclaimed_file_kb"), 2)`（P1 / P2）、`top_grid_multi(..., 2,
  maximize=("reclaimed_file_kb",))`（P2 / P3）、`top_grid_by([some_threshold], "kills", 1)`（P1 / P2）、
  `top_grid_by([thrashing_limit], "reclaimed_file_kb", 1, maximize=True)`（P2 / P3）；
- multi_group_memcg：走查 O 6 点网格 + 走查 P 6 点网格；150 轮 × 4 次：O `top_grid_by([bg.high_kb], "free_kb", 1,
  maximize=True)`（O0 / O3 / O5）、O `top_grid_multi(("group.bg.throttled_steps", "free_kb"), 2,
  maximize=("free_kb",))`（O5 / O0）、P `top_grid_by([app.max_kb], "free_kb", 1, maximize=True)`
  （P1 / P3 / P5）、P `top_grid_multi(("oom_kills_total", "free_kb"), 3)`（P0 / P4 / P1）；
- multi_group_reports：走查 G 4 行 `CostBenefitReport` + 走查 Q 12 行 `MemcgCostBenefitReport`；120 轮 × 4 次：
  G `top_grid_by([some_threshold], "peak_some", 1)`（A / C，swap 轴收窄到 (0.0,)）、G `top_grid_multi((
  "backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",))`（A / B）、Q `top_grid_by([bg.high_kb],
  "total_reclaimed_kb", 2, maximize=True)`（行 0 / 1 / 6 / 7 / 10 / 11）、Q `top_grid_multi(("compress_ms",
  "total_reclaimed_kb"), 3, maximize=("compress_ms", "total_reclaimed_kb"))`（行 7 / 11 / 6）；
- multi_group_global：整机联动 CP 2×2 网格 + DI 3 行报告；120 轮 × 4 次：CP `top_grid_by([min_adj], "lmkd_kills",
  1)`（(800, 0) / (850, 0)）、CP `top_grid_multi(("lmkd_kills", "lmkd_blocked_steps"), 3)`（(850, 0) / (850,
  1000) / (800, 0)）、DI `top_grid_by([low_kb], "lmkd_kills", 2)`（行 2 / 行 0，timeout 收窄 (0, 2000)）、
  DI `top_grid_multi(("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",))`（行 2 / 行 1）；
- multi_group_scale：纯层复杂度 / 规模断言——1000 点与 4000 点合成网格（4 个 arm × 2 个 tier = 8 组），
  `top_points_multi` 与 `top_points_by_group` 的结果与全排序参照逐 id 一致；4000 点（4× 数据）耗时 / 1000 点耗时
  ≤ 8.0（拦 O(N²) 退化），且 4000 点单轮预算 3000 ms。

用法（在 code/python 目录下）:
    python benchmarks/bench_top_n_multi_group.py
"""
from __future__ import annotations

import os
import sys
import time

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
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import (  # noqa: E402
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402
from sysperf.whatif_query import top_points_by_group, top_points_multi  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 200 轮 × 4 次（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 150 轮 × 4 次（走查 O 6 点 + 走查 P 6 点）
REPORT_BUDGET_MS = 3000.0  # 120 轮 × 4 次（走查 G 4 行 + 走查 Q 12 行）
GLOBAL_BUDGET_MS = 3000.0  # 120 轮 × 4 次（走查 CP 4 点 + 走查 DI 3 行）
SCALE_BUDGET_MS = 3000.0  # 4000 点单轮（top_points_multi + top_points_by_group）
SCALE_RATIO_MAX = 8.0  # 4000 点 / 1000 点耗时比上限（线性 ~4，拦 O(N^2) 的 ~16）

LMKD_ROUNDS = 200
MEMCG_ROUNDS = 150
REPORT_ROUNDS = 120
GLOBAL_ROUNDS = 120
SCALE_SMALL_N = 1000
SCALE_BIG_N = 4000
SCALE_SMALL_ROUNDS = 30
SCALE_BIG_ROUNDS = 12

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"

LMKD_TITLE = "walkthrough D 2×2 grid (4 points): multi Top-N + group Top-N"
MEMCG_TITLE = "walkthrough O (6 points) + walkthrough P (6 points): multi Top-N + group Top-N"
REPORT_TITLE = "walkthrough G 4-row report + walkthrough Q 12-row report: multi Top-N + group Top-N"
GLOBAL_TITLE = "walkthrough CP 2×2 grid (4 points) + walkthrough DI 3-row report: multi Top-N + group Top-N"
SCALE_TITLE = "synthetic 4-arm × 2-tier grid: top_points_multi + top_points_by_group"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / P / G / Q / CP / DI（与 tests/test_top_n_multi_group.py 同口径）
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


def _grid_p():
    """走查 P 6 点网格。"""
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        _n_steps(),
        {APP_MAX: [0, 1_300, 1_600], "memcg.compress_ratio": [2.0, 4.0]},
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


def _ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True):
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


def _cp_grid():
    """走查 CP 2×2 网格。"""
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
    """走查 DI 3 行报告。"""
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


def _point_ids(res) -> tuple:
    return tuple(id(p) for p in res.points)


def _row_ids(rep) -> tuple:
    return tuple(id(r) for r in rep.rows)


def _cp_params(res) -> list:
    return [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points]


# ---------------------------------------------------------------------------
# 第 1 项：lmkd WhatIfResult（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_multi_group_lmkd() -> None:
    """走查 D 4 点网格 200 轮 × 4 次（top_grid_multi × 2 + top_grid_by × 2）。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    p0, p1, p2, p3 = grid.points
    all_axes = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    m_asc_ref = grid.top_grid_multi(("kills", "reclaimed_file_kb"), 2)
    assert m_asc_ref is not grid
    assert _point_ids(m_asc_ref) == (id(p1), id(p2))
    assert m_asc_ref.axis_values == all_axes
    assert m_asc_ref.values("kills") == [0, 0]
    assert m_asc_ref.values("reclaimed_file_kb") == [600, 800]

    m_max_ref = grid.top_grid_multi(
        ("kills", "reclaimed_file_kb"), 2, maximize=("reclaimed_file_kb",)
    )
    assert _point_ids(m_max_ref) == (id(p2), id(p3))
    assert m_max_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert m_max_ref.values("reclaimed_file_kb") == [800, 800]

    g_some_ref = grid.top_grid_by([SOME], "kills", 1)
    assert g_some_ref is not grid
    assert _point_ids(g_some_ref) == (id(p1), id(p2))
    assert g_some_ref.axis_values == all_axes
    assert g_some_ref.values("kills") == [0, 0]

    g_thrash_ref = grid.top_grid_by(["lmkd.thrashing_limit"], "reclaimed_file_kb", 1, maximize=True)
    assert _point_ids(g_thrash_ref) == (id(p2), id(p3))
    assert g_thrash_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert g_thrash_ref.values("reclaimed_file_kb") == [800, 800]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        res = grid.top_grid_multi(("kills", "reclaimed_file_kb"), 2)
        assert res is not m_asc_ref and res is not grid
        assert _point_ids(res) == (id(p1), id(p2))
        assert res.axis_values == all_axes
        assert res.values("reclaimed_file_kb") == [600, 800]
        res = grid.top_grid_multi(
            ("kills", "reclaimed_file_kb"), 2, maximize="reclaimed_file_kb"
        )
        assert res is not m_max_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        res = grid.top_grid_by([SOME], "kills", 1)
        assert res is not g_some_ref
        assert _point_ids(res) == (id(p1), id(p2))
        assert res.axis_values == all_axes
        res = grid.top_grid_by(["ro.lmk.thrashing_limit"], "reclaimed_file_kb", 1, maximize=True)
        assert res is not g_thrash_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 800
    assert len(grid) == 4
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (top_grid_multi=2, top_grid_by=2), "
        f"kept points per round=2+2+2+2=8, points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("multi_group_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg WhatIfResult（走查 O 6 点 + 走查 P 6 点）
# ---------------------------------------------------------------------------


def bench_multi_group_memcg() -> None:
    """走查 O / P 各 6 点网格 150 轮 × 4 次（O 2 次 + P 2 次）。"""
    o = _grid_o()
    assert len(o) == 6
    assert o.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points

    o_high_ref = o.top_grid_by([BG_HIGH], "free_kb", 1, maximize=True)
    assert o_high_ref is not o
    assert _point_ids(o_high_ref) == (id(o0), id(o3), id(o5))
    assert o_high_ref.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert o_high_ref.values("free_kb") == [2_700, 3_350, 3_200]

    o_multi_ref = o.top_grid_multi(
        ("group.bg.throttled_steps", "free_kb"), 2, maximize=("free_kb",)
    )
    assert _point_ids(o_multi_ref) == (id(o5), id(o0))
    assert o_multi_ref.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert o_multi_ref.values("group.bg.throttled_steps") == [0, 0]
    assert o_multi_ref.values("free_kb") == [3_200, 2_700]

    p = _grid_p()
    assert len(p) == 6
    assert p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = p.points

    p_max_ref = p.top_grid_by([APP_MAX], "free_kb", 1, maximize=True)
    assert p_max_ref is not p
    assert _point_ids(p_max_ref) == (id(p1), id(p3), id(p5))
    assert p_max_ref.axis_values == {
        APP_MAX: (0, 1_300, 1_600),
        "memcg.compress_ratio": (4.0,),
    }
    assert p_max_ref.values("free_kb") == [3_375, 3_475, 3_375]

    p_multi_ref = p.top_grid_multi(("oom_kills_total", "free_kb"), 3)
    assert _point_ids(p_multi_ref) == (id(p0), id(p4), id(p1))
    assert p_multi_ref.axis_values == {
        APP_MAX: (0, 1_600),
        "memcg.compress_ratio": (2.0, 4.0),
    }
    assert p_multi_ref.values("oom_kills_total") == [0, 0, 0]
    assert p_multi_ref.values("free_kb") == [3_250, 3_250, 3_375]

    o_ids = _point_ids(o)
    p_ids = _point_ids(p)
    o_axes = dict(o.axis_values)
    p_axes = dict(p.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        res = o.top_grid_by([BG_HIGH], "free_kb", 1, maximize=True)
        assert res is not o_high_ref and res is not o
        assert _point_ids(res) == (id(o0), id(o3), id(o5))
        assert res.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
        res = o.top_grid_multi(
            ("group.bg.throttled_steps", "free_kb"), 2, maximize="free_kb"
        )
        assert res is not o_multi_ref
        assert _point_ids(res) == (id(o5), id(o0))
        assert res.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
        res = p.top_grid_by([APP_MAX], "free_kb", 1, maximize=True)
        assert res is not p_max_ref and res is not p
        assert _point_ids(res) == (id(p1), id(p3), id(p5))
        assert res.axis_values == {APP_MAX: (0, 1_300, 1_600), "memcg.compress_ratio": (4.0,)}
        res = p.top_grid_multi(("oom_kills_total", "free_kb"), 3)
        assert res is not p_multi_ref
        assert _point_ids(res) == (id(p0), id(p4), id(p1))
        assert res.axis_values == {APP_MAX: (0, 1_600), "memcg.compress_ratio": (2.0, 4.0)}
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 600
    assert len(o) == 6 and _point_ids(o) == o_ids and dict(o.axis_values) == o_axes
    assert len(p) == 6 and _point_ids(p) == p_ids and dict(p.axis_values) == p_axes
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (O top_grid_by/top_grid_multi=2, P top_grid_by/top_grid_multi=2), "
        f"kept points per round=3+2+3+3=11, points=6+6"
    )
    check_budget("multi_group_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：CostBenefitReport / MemcgCostBenefitReport（走查 G + 走查 Q）
# ---------------------------------------------------------------------------


def bench_multi_group_reports() -> None:
    """走查 G 4 行报告 + 走查 Q 12 行报告各 120 轮 × 2 次（共 4 次 / 轮）。"""
    cb = _report_g()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    c0, c1, c2, c3 = cb.rows
    cg0, cg1, cg2, cg3 = cb.grid.points

    cb_by_ref = cb.top_grid_by([SOME], "peak_some", 1)
    assert cb_by_ref is not cb
    assert _row_ids(cb_by_ref) == (id(c0), id(c2))
    assert tuple(id(p) for p in cb_by_ref.grid.points) == (id(cg0), id(cg2))
    assert cb_by_ref.some_thresholds == (6.0, 20.0)
    assert cb_by_ref.swap_cost_some_per_mb == (0.0,)
    assert [r.peak_some for r in cb_by_ref.rows] == [23.0, 30.0]

    cb_multi_ref = cb.top_grid_multi(
        ("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",)
    )
    assert _row_ids(cb_multi_ref) == (id(c0), id(c1))
    assert tuple(id(p) for p in cb_multi_ref.grid.points) == (id(cg0), id(cg1))
    assert cb_multi_ref.some_thresholds == (6.0,)
    assert cb_multi_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cb_multi_ref.rows] == [23.0, 26.0]

    cb_row_ids = _row_ids(cb)
    cb_axes = dict(cb.grid.axis_values)

    mq = _report_q()
    assert len(mq) == 12
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points

    mq_by_ref = mq.top_grid_by([BG_HIGH], "total_reclaimed_kb", 2, maximize=True)
    assert mq_by_ref is not mq
    assert _row_ids(mq_by_ref) == tuple(id(R[i]) for i in (0, 1, 6, 7, 10, 11))
    assert tuple(id(p) for p in mq_by_ref.grid.points) == tuple(
        id(GP[i]) for i in (0, 1, 6, 7, 10, 11)
    )
    assert mq_by_ref.high_kb == (0, 1_000, 1_600)
    assert mq_by_ref.zram_limit_kb == (0, 1_000)
    assert mq_by_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in mq_by_ref.rows] == [0, 0, 1_100, 1_100, 800, 800]

    mq_multi_ref = mq.top_grid_multi(
        ("compress_ms", "total_reclaimed_kb"),
        3,
        maximize=("compress_ms", "total_reclaimed_kb"),
    )
    assert _row_ids(mq_multi_ref) == (id(R[7]), id(R[11]), id(R[6]))
    assert tuple(id(p) for p in mq_multi_ref.grid.points) == (
        id(GP[7]),
        id(GP[11]),
        id(GP[6]),
    )
    assert mq_multi_ref.high_kb == (1_000, 1_600)
    assert mq_multi_ref.zram_limit_kb == (1_000,)
    assert mq_multi_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in mq_multi_ref.rows] == [4.5, 3.0, 0.0]
    assert [r.total_reclaimed_kb for r in mq_multi_ref.rows] == [1_100, 800, 1_100]

    mq_row_ids = _row_ids(mq)
    mq_axes = dict(mq.grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        res = cb.top_grid_by([SOME], "peak_some", 1)
        assert res is not cb_by_ref and res is not cb
        assert _row_ids(res) == (id(c0), id(c2))
        assert tuple(id(p) for p in res.grid.points) == (id(cg0), id(cg2))
        assert res.some_thresholds == (6.0, 20.0)
        assert res.swap_cost_some_per_mb == (0.0,)
        res = cb.top_grid_multi(
            ("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",)
        )
        assert res is not cb_multi_ref
        assert _row_ids(res) == (id(c0), id(c1))
        assert res.some_thresholds == (6.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        res = mq.top_grid_by([BG_HIGH], "total_reclaimed_kb", 2, maximize=True)
        assert res is not mq_by_ref and res is not mq
        assert _row_ids(res) == tuple(id(R[i]) for i in (0, 1, 6, 7, 10, 11))
        assert res.high_kb == (0, 1_000, 1_600)
        assert res.zram_limit_kb == (0, 1_000)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        res = mq.top_grid_multi(
            ("compress_ms", "total_reclaimed_kb"),
            3,
            maximize=("compress_ms", "total_reclaimed_kb"),
        )
        assert res is not mq_multi_ref
        assert _row_ids(res) == (id(R[7]), id(R[11]), id(R[6]))
        assert tuple(id(p) for p in res.grid.points) == (id(GP[7]), id(GP[11]), id(GP[6]))
        assert res.high_kb == (1_000, 1_600)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 480
    assert len(cb) == 4 and _row_ids(cb) == cb_row_ids and dict(cb.grid.axis_values) == cb_axes
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert len(mq) == 12 and _row_ids(mq) == mq_row_ids and dict(mq.grid.axis_values) == mq_axes
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CostBenefitReport=2, MemcgCostBenefitReport=2), "
        f"kept rows per round=2+2+6+3=13, rows=4+12 grid_points=4+12"
    )
    check_budget("multi_group_reports", elapsed, REPORT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 4 项：整机联动 WhatIfResult / CostBenefitReport（走查 CP + 走查 DI）
# ---------------------------------------------------------------------------


def bench_multi_group_global() -> None:
    """整机联动 CP 2×2 网格 + DI 3 行报告 120 轮 × 4 次（CP 2 次 + DI 2 次）。"""
    cp = _cp_grid()
    assert len(cp) == 4
    assert _cp_params(cp) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert cp.values("lmkd_kills") == [2, 2, 1, 1]
    assert cp.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    pts = cp.points

    cp_by_ref = cp.top_grid_by([MIN_ADJ], "lmkd_kills", 1)
    assert cp_by_ref is not cp
    assert _point_ids(cp_by_ref) == (id(pts[0]), id(pts[2]))
    assert cp_by_ref.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0,)}
    assert _cp_params(cp_by_ref) == [(800, 0), (850, 0)]
    assert cp_by_ref.values("lmkd_kills") == [2, 1]

    cp_multi_ref = cp.top_grid_multi(("lmkd_kills", "lmkd_blocked_steps"), 3)
    assert _point_ids(cp_multi_ref) == (id(pts[2]), id(pts[3]), id(pts[0]))
    assert cp_multi_ref.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert _cp_params(cp_multi_ref) == [(850, 0), (850, 1000), (800, 0)]
    assert cp_multi_ref.values("lmkd_kills") == [1, 1, 2]
    assert cp_multi_ref.values("lmkd_blocked_steps") == [3, 3, 0]

    cp_ids = _point_ids(cp)
    cp_axes = dict(cp.axis_values)

    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    R = rep.rows
    GP = rep.grid.points

    rep_by_ref = rep.top_grid_by([LOW], "lmkd_kills", 2)
    assert rep_by_ref is not rep
    assert _row_ids(rep_by_ref) == (id(R[2]), id(R[0]))
    assert tuple(id(p) for p in rep_by_ref.grid.points) == (id(GP[2]), id(GP[0]))
    assert rep_by_ref.lmkd_kill_timeout_ms == (0, 2000)
    assert rep_by_ref.low_kb == (500,)
    assert rep_by_ref.protect_low == (True,)
    assert rep_by_ref.grid.axis_values == {LOW: (500,), "link.protect_low": (True,), TIMEOUT: (0, 2000)}
    assert [r.lmkd_kills for r in rep_by_ref.rows] == [1, 2]

    rep_multi_ref = rep.top_grid_multi(
        ("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",)
    )
    assert _row_ids(rep_multi_ref) == (id(R[2]), id(R[1]))
    assert tuple(id(p) for p in rep_multi_ref.grid.points) == (id(GP[2]), id(GP[1]))
    assert rep_multi_ref.lmkd_kill_timeout_ms == (1000, 2000)
    assert rep_multi_ref.low_kb == (500,)
    assert rep_multi_ref.protect_low == (True,)
    assert [r.lmkd_blocked_steps for r in rep_multi_ref.rows] == [3, 2]
    assert [r.lmkd_kills for r in rep_multi_ref.rows] == [1, 2]

    rep_row_ids = _row_ids(rep)
    rep_axes = dict(rep.grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(GLOBAL_ROUNDS):
        res = cp.top_grid_by([MIN_ADJ], "lmkd_kills", 1)
        assert res is not cp_by_ref and res is not cp
        assert _point_ids(res) == (id(pts[0]), id(pts[2]))
        assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0,)}
        res = cp.top_grid_multi(("lmkd_kills", "lmkd_blocked_steps"), 3)
        assert res is not cp_multi_ref
        assert _point_ids(res) == (id(pts[2]), id(pts[3]), id(pts[0]))
        assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
        res = rep.top_grid_by([LOW], "lmkd_kills", 2)
        assert res is not rep_by_ref and res is not rep
        assert _row_ids(res) == (id(R[2]), id(R[0]))
        assert res.lmkd_kill_timeout_ms == (0, 2000)
        assert res.low_kb == (500,) and res.protect_low == (True,)
        res = rep.top_grid_multi(
            ("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",)
        )
        assert res is not rep_multi_ref
        assert _row_ids(res) == (id(R[2]), id(R[1]))
        assert res.lmkd_kill_timeout_ms == (1000, 2000)
        assert [r.lmkd_blocked_steps for r in res.rows] == [3, 2]
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * GLOBAL_ROUNDS == 480
    assert len(cp) == 4 and _point_ids(cp) == cp_ids and dict(cp.axis_values) == cp_axes
    assert len(rep) == 3 and _row_ids(rep) == rep_row_ids and dict(rep.grid.axis_values) == rep_axes
    assert rep.lmkd_kill_timeout_ms == (0, 1000, 2000)
    detail = (
        f"{GLOBAL_ROUNDS} iterations × {GLOBAL_TITLE}, "
        f"avg {elapsed / GLOBAL_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (CP top_grid_by/top_grid_multi=2, DI top_grid_by/top_grid_multi=2), "
        f"kept points per round=2+3+2+2=9, points=4+3"
    )
    check_budget("multi_group_global", elapsed, GLOBAL_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 5 项：纯层规模 / 复杂度断言（合成 4 arm × 2 tier 网格：1000 点 vs 4000 点）
# ---------------------------------------------------------------------------


class _SynthPoint:
    """合成网格点：具备 `params`（分组键）与 `summary`（指标值，`tier` 同时作为指标与分组键），口径与 WhatIfPoint 一致。"""

    __slots__ = ("idx", "params", "summary")

    def __init__(self, idx: int, arm: int, tier: int, cost: int, gain: int) -> None:
        self.idx = idx
        self.params = {"arm": arm, "tier": tier}
        self.summary = {"tier": tier, "cost": cost, "gain": gain}


def _synth_points(n: int) -> list:
    return [
        _SynthPoint(i, i % 4, (i // 4) % 2, (i * 37) % 1_000, (i * 53) % 500)
        for i in range(n)
    ]


def _synth_getter(point, metric):
    return point.summary[metric]


def _scale_axis_values():
    return {"arm": (0, 1, 2, 3), "tier": (0, 1)}


def _canon_axis(axis):
    if axis not in ("arm", "tier"):
        raise ValueError(f"无法识别的轴名 {axis!r}")
    return axis


def _expected_multi(points, n: int) -> tuple:
    """参照：(tier, cost, -gain) 升序（并列按原索引保序）取前 n 个的 idx。"""
    ordered = sorted(
        points,
        key=lambda p: (p.params["tier"], p.summary["cost"], -p.summary["gain"], p.idx),
    )
    return tuple(p.idx for p in ordered[:n])


def _expected_group(points, n: int) -> tuple:
    buckets: dict = {}
    for p in points:
        buckets.setdefault((p.params["arm"], p.params["tier"]), []).append(p)
    out: list = []
    for arm in (0, 1, 2, 3):
        for tier in (0, 1):
            ordered = sorted(
                buckets.get((arm, tier), []),
                key=lambda p: (p.summary["cost"], p.idx),
            )
            out.extend(p.idx for p in ordered[:n])
    return tuple(out)


def _run_scale_round(points, small_axes, group_n: int, multi_n: int) -> tuple:
    multi = top_points_multi(
        points, ("tier", "cost", "gain"), multi_n, maximize="gain", metric_value=_synth_getter
    )
    grouped = top_points_by_group(
        points,
        "cost",
        group_n,
        ["arm", "tier"],
        axis_names=("arm", "tier"),
        axis_values=small_axes,
        canonicalize=_canon_axis,
        maximize=False,
        metric_value=_synth_getter,
    )
    return tuple(p.idx for p, _v in multi), tuple(p.idx for p, _v in grouped)


def bench_multi_group_scale() -> None:
    """合成 1000 点 / 4000 点网格：结果与全排序参照逐 id 一致 + 耗时比 ≤ 8.0 + 绝对预算。"""
    axes = _scale_axis_values()
    small = _synth_points(SCALE_SMALL_N)
    big = _synth_points(SCALE_BIG_N)
    group_n = 5
    multi_n = 10

    # 参照结果（计时外）：逐 id 与全排序参照一致
    exp_small_multi = _expected_multi(small, multi_n)
    exp_small_group = _expected_group(small, group_n)
    exp_big_multi = _expected_multi(big, multi_n)
    exp_big_group = _expected_group(big, group_n)
    assert len(exp_big_group) == 8 * group_n == 40
    assert len(exp_big_multi) == multi_n == 10
    assert len(set(exp_big_group)) == 40  # 8 组 × 5 名互不重复

    got = _run_scale_round(small, axes, group_n, multi_n)
    assert got == (exp_small_multi, exp_small_group)
    got_big = _run_scale_round(big, axes, group_n, multi_n)
    assert got_big == (exp_big_multi, exp_big_group)

    # 计时：小 / 大各跑多轮取平均（各先预热 1 轮）
    _run_scale_round(small, axes, group_n, multi_n)
    start = time.perf_counter()
    for _ in range(SCALE_SMALL_ROUNDS):
        out = _run_scale_round(small, axes, group_n, multi_n)
        assert out == (exp_small_multi, exp_small_group)
    small_elapsed = (time.perf_counter() - start) * 1000.0
    small_per_round = small_elapsed / SCALE_SMALL_ROUNDS

    _run_scale_round(big, axes, group_n, multi_n)
    start = time.perf_counter()
    for _ in range(SCALE_BIG_ROUNDS):
        out = _run_scale_round(big, axes, group_n, multi_n)
        assert out == (exp_big_multi, exp_big_group)
    big_elapsed = (time.perf_counter() - start) * 1000.0
    big_per_round = big_elapsed / SCALE_BIG_ROUNDS

    ratio = big_per_round / small_per_round if small_per_round > 0 else float("inf")
    ratio_ok = ratio <= SCALE_RATIO_MAX
    print(
        f"BENCH multi_group_scale: {big_per_round:.3f} ms/round (budget {SCALE_BUDGET_MS:.1f} ms) "
        f"[{'PASS' if ratio_ok and big_per_round <= SCALE_BUDGET_MS else 'FAIL'}] "
        f"{SCALE_SMALL_N} pts {small_per_round:.4f} ms/round ({SCALE_SMALL_ROUNDS} rounds) vs "
        f"{SCALE_BIG_N} pts {big_per_round:.4f} ms/round ({SCALE_BIG_ROUNDS} rounds), "
        f"ratio={ratio:.2f} (max {SCALE_RATIO_MAX:.1f}) {SCALE_TITLE}; "
        f"grouped=8 groups × {group_n} kept=40, multi kept={multi_n}"
    )
    if big_per_round > SCALE_BUDGET_MS:
        failures.append(
            f"multi_group_scale {big_per_round:.3f} ms > {SCALE_BUDGET_MS:.1f} ms"
        )
    if not ratio_ok:
        failures.append(
            f"multi_group_scale ratio {ratio:.2f} > {SCALE_RATIO_MAX:.1f} "
            f"(small {small_per_round:.4f} ms, big {big_per_round:.4f} ms)"
        )


def main() -> int:
    bench_multi_group_lmkd()
    bench_multi_group_memcg()
    bench_multi_group_reports()
    bench_multi_group_global()
    bench_multi_group_scale()
    if failures:
        print("BENCH MULTI_GROUP FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MULTI_GROUP ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
