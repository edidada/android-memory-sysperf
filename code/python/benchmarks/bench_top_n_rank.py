#!/usr/bin/env python3
"""按指标排序取前 N 名（`top_grid` / `top_points`）微基准（7.44）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.29 节（7.44，走查 FX ~ GC）——公共查询层 `whatif_query` 新增 `rank_points / top_points /
check_top_n`，六个 what-if / 代价-收益结果类新增 `top_grid(metric, n, *, maximize=False)`。每项只在计时循环外
构建一次网格 / 报告，计时循环内只调用 `top_grid` 并断言结构不变量（点 / 行逐 id 复用、按排名顺序、轴收窄、
新对象 `is not` 参照、原对象不变）：
- top_n_lmkd：走查 D 2×2 网格（`backpressure.some_threshold [40.0, 6.0] × lmkd.thrashing_limit [50.0, 300.0]`，
  4 点，`kills [1, 0, 0, 0]` / `reclaimed_file_kb [600, 600, 800, 800]` / `backpressure_steps [0, 0, 2, 2]`）；
  300 轮 × 4 次 `lmkd_whatif.WhatIfResult.top_grid`：`kills` 升序前 2（P1 / P2）/ `reclaimed_file_kb` 降序前 2
  （P2 / P3）/ `backpressure_steps` 降序取第 1（P2，并列取先出现）/ `reclaimed_file_kb` 升序前 4（全 4 点原序）；
- top_n_memcg：走查 O 6 点网格（`group.bg.high_kb [0, 1000, 1600] × memcg.zram_limit_kb [0, 1000]`，
  `group.bg.throttled_steps [0, 0, 3, 1, 2, 0]` / `group.bg.swapped_kb [0, 0, 0, 900, 0, 600]` / `free_kb
  [2700, 2700, 2900, 3350, 2900, 3200]`）；250 轮 × 4 次 `memcg_whatif.MemcgWhatIfResult.top_grid`：`free_kb`
  升序前 2（O0 / O1）/ `free_kb` 降序前 3（O3 / O5 / O2）/ `group.bg.throttled_steps` 降序前 2（O2 / O4）/
  `group.bg.swapped_kb` 降序前 2（O3 / O5）；
- top_n_reports：走查 G 4 行 `CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]` / `compress_ms` 全 6.0）
  与走查 Q 12 行 `MemcgCostBenefitReport`（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`free_floor_kb` 行 6/7 = 3350、
  `total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`）；150 轮 × 6 次（CB 3 次：
  `peak_some` 升序前 2（A / B）/ `peak_some` 降序前 2（D / C）/ `compress_ms` 升序前 3（全并列 6.0 → A / B / C）；
  Memcg CB 3 次：`compress_ms` 降序前 3（行 7 / 11 / 0）/ `free_floor_kb` 降序前 2（行 6 / 7）/
  `total_reclaimed_kb` 降序前 10（行 6 / 7 / 10 / 11 / 4 / 5 / 8 / 9 / 0 / 1））

用法（在 code/python 目录下）:
    python benchmarks/bench_top_n_rank.py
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
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 4 次 top_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 4 次 top_grid（走查 O 6 点网格）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 6 次 top_grid（走查 G 4 行 + 走查 Q 12 行）

LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250
REPORT_ROUNDS = 150

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"

LMKD_TITLE = "walkthrough D 2×2 grid: some_threshold [40.0, 6.0] × thrashing_limit [50.0, 300.0] (4 points)"
MEMCG_TITLE = "walkthrough O 6-point grid: bg.high_kb [0, 1000, 1600] × zram_limit_kb [0, 1000]"
REPORT_TITLE = (
    "walkthrough G 4-row CostBenefitReport + walkthrough Q 12-row MemcgCostBenefitReport"
)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 夹具：走查 D / O / G / Q（与 tests/test_top_n_rank.py 同口径）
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


# ---------------------------------------------------------------------------
# 第 1 项：lmkd_whatif.WhatIfResult.top_grid（走查 D 4 点网格）
# ---------------------------------------------------------------------------


def bench_top_n_lmkd() -> None:
    """走查 D 4 点网格 300 轮 × 4 次 top_grid。"""
    grid = _grid_d()
    assert len(grid) == 4
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert grid.values("backpressure_steps") == [0, 0, 2, 2]
    p0, p1, p2, p3 = grid.points

    # 参照结果（计时外构建）：点逐 id 复用、排名顺序、轴收窄
    kills_ref = grid.top_grid("kills", 2)
    assert kills_ref is not grid
    assert _point_ids(kills_ref) == (id(p1), id(p2))
    assert kills_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert kills_ref.values("kills") == [0, 0]

    reclaimed_ref = grid.top_grid("reclaimed_file_kb", 2, maximize=True)
    assert _point_ids(reclaimed_ref) == (id(p2), id(p3))
    assert reclaimed_ref.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert reclaimed_ref.values("reclaimed_file_kb") == [800, 800]

    bp_ref = grid.top_grid("backpressure_steps", 1, maximize=True)
    assert _point_ids(bp_ref) == (id(p2),)
    assert bp_ref.axis_values == {SOME: (6.0,), THRASH: (50.0,)}
    assert bp_ref.values("backpressure_steps") == [2]

    all_ref = grid.top_grid("reclaimed_file_kb", 4)
    assert _point_ids(all_ref) == (id(p0), id(p1), id(p2), id(p3))
    assert all_ref.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert all_ref.values("reclaimed_file_kb") == [600, 600, 800, 800]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(LMKD_ROUNDS):
        # 1) kills 升序前 2：P1 / P2（并列 0 取先出现的两个）
        res = grid.top_grid("kills", 2)
        assert res is not kills_ref and res is not grid
        assert _point_ids(res) == (id(p1), id(p2))
        assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        # 2) reclaimed_file_kb 降序前 2：P2 / P3（并列 800 保原序）
        res = grid.top_grid("reclaimed_file_kb", 2, maximize=True)
        assert res is not reclaimed_ref
        assert _point_ids(res) == (id(p2), id(p3))
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        # 3) backpressure_steps 降序取第 1：P2 / P3 并列 2 → 取先出现的 P2
        res = grid.top_grid("backpressure_steps", 1, maximize=True)
        assert res is not bp_ref
        assert _point_ids(res) == (id(p2),)
        assert res.axis_values == {SOME: (6.0,), THRASH: (50.0,)}
        # 4) reclaimed_file_kb 升序前 4（n == 点数）：全 4 点原顺序
        res = grid.top_grid("reclaimed_file_kb", 4)
        assert res is not all_ref
        assert _point_ids(res) == (id(p0), id(p1), id(p2), id(p3))
        assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * LMKD_ROUNDS == 1200
    # 原网格不变
    assert len(grid) == 4
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("kills") == [1, 0, 0, 0]
    assert grid.values("reclaimed_file_kb") == [600, 600, 800, 800]
    detail = (
        f"{LMKD_ROUNDS} iterations × {LMKD_TITLE}, "
        f"avg {elapsed / LMKD_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (top_grid=4), kept points per round=2+2+1+4=9, "
        f"points=4 axis_values={axis_values_snapshot}"
    )
    check_budget("top_n_lmkd", elapsed, LMKD_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：memcg_whatif.MemcgWhatIfResult.top_grid（走查 O 6 点网格）
# ---------------------------------------------------------------------------


def bench_top_n_memcg() -> None:
    """走查 O 6 点网格 250 轮 × 4 次 top_grid。"""
    grid = _grid_o()
    assert len(grid) == 6
    assert grid.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert grid.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = grid.points

    # 参照结果（计时外构建）：点逐 id 复用、排名顺序、轴收窄
    low_fg_ref = grid.top_grid("free_kb", 2)
    assert low_fg_ref is not grid
    assert _point_ids(low_fg_ref) == (id(o0), id(o1))
    assert low_fg_ref.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert low_fg_ref.values("free_kb") == [2_700, 2_700]

    high_fg_ref = grid.top_grid("free_kb", 3, maximize=True)
    assert _point_ids(high_fg_ref) == (id(o3), id(o5), id(o2))
    assert high_fg_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert high_fg_ref.values("free_kb") == [3_350, 3_200, 2_900]

    throttled_ref = grid.top_grid("group.bg.throttled_steps", 2, maximize=True)
    assert _point_ids(throttled_ref) == (id(o2), id(o4))
    assert throttled_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert throttled_ref.values("group.bg.throttled_steps") == [3, 2]

    swapped_ref = grid.top_grid("group.bg.swapped_kb", 2, maximize=True)
    assert _point_ids(swapped_ref) == (id(o3), id(o5))
    assert swapped_ref.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped_ref.values("group.bg.swapped_kb") == [900, 600]

    original_ids = _point_ids(grid)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(MEMCG_ROUNDS):
        # 1) free_kb 升序前 2：O0 / O1（并列 2 700 保原序）
        res = grid.top_grid("free_kb", 2)
        assert res is not low_fg_ref and res is not grid
        assert _point_ids(res) == (id(o0), id(o1))
        assert res.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
        # 2) free_kb 降序前 3：O3 → O5 → 2 900 并列取先出现的 O2
        res = grid.top_grid("free_kb", 3, maximize=True)
        assert res is not high_fg_ref
        assert _point_ids(res) == (id(o3), id(o5), id(o2))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
        # 3) group.bg.throttled_steps 降序前 2：O2 (3) → O4 (2)
        res = grid.top_grid("group.bg.throttled_steps", 2, maximize=True)
        assert res is not throttled_ref
        assert _point_ids(res) == (id(o2), id(o4))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
        # 4) group.bg.swapped_kb 降序前 2：O3 (900) → O5 (600)
        res = grid.top_grid("group.bg.swapped_kb", 2, maximize=True)
        assert res is not swapped_ref
        assert _point_ids(res) == (id(o3), id(o5))
        assert res.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * MEMCG_ROUNDS == 1000
    # 原网格不变
    assert len(grid) == 6
    assert _point_ids(grid) == original_ids
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert grid.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    detail = (
        f"{MEMCG_ROUNDS} iterations × {MEMCG_TITLE}, "
        f"avg {elapsed / MEMCG_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (top_grid=4), kept points per round=2+3+2+2=9, "
        f"points=6 axis_values={axis_values_snapshot}"
    )
    check_budget("top_n_memcg", elapsed, MEMCG_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：CostBenefitReport / MemcgCostBenefitReport 的 top_grid（走查 G + 走查 Q）
# ---------------------------------------------------------------------------


def bench_top_n_reports() -> None:
    """走查 G 4 行报告 + 走查 Q 12 行报告各 150 轮 × 3 次 top_grid（共 6 次 / 轮）。"""
    cb = _report_g()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    c0, c1, c2, c3 = cb.rows
    cg0, cg1, cg2, cg3 = cb.grid.points

    cb_low_ref = cb.top_grid("peak_some", 2)
    assert cb_low_ref is not cb
    assert _row_ids(cb_low_ref) == (id(c0), id(c1))
    assert tuple(id(p) for p in cb_low_ref.grid.points) == (id(cg0), id(cg1))
    assert cb_low_ref.some_thresholds == (6.0,)
    assert cb_low_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cb_low_ref.rows] == [23.0, 26.0]

    cb_high_ref = cb.top_grid("peak_some", 2, maximize=True)
    assert _row_ids(cb_high_ref) == (id(c3), id(c2))
    assert tuple(id(p) for p in cb_high_ref.grid.points) == (id(cg3), id(cg2))
    assert cb_high_ref.some_thresholds == (20.0,)
    assert cb_high_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cb_high_ref.rows] == [33.0, 30.0]

    cb_ties_ref = cb.top_grid("compress_ms", 3)
    assert _row_ids(cb_ties_ref) == (id(c0), id(c1), id(c2))
    assert tuple(id(p) for p in cb_ties_ref.grid.points) == (id(cg0), id(cg1), id(cg2))
    assert cb_ties_ref.some_thresholds == (6.0, 20.0)
    assert cb_ties_ref.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.compress_ms for r in cb_ties_ref.rows] == [6.0, 6.0, 6.0]

    cb_axis_snapshot = dict(cb.grid.axis_values)
    cb_row_ids = _row_ids(cb)

    mq = _report_q()
    assert len(mq) == 12
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.free_floor_kb for r in mq.rows] == [
        2_700, 2_700, 2_700, 2_700, 2_900, 2_900,
        3_350, 3_350, 2_900, 2_900, 3_200, 3_200,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points

    mq_cm_ref = mq.top_grid("compress_ms", 3, maximize=True)
    assert mq_cm_ref is not mq
    assert _row_ids(mq_cm_ref) == (id(R[7]), id(R[11]), id(R[0]))
    assert tuple(id(p) for p in mq_cm_ref.grid.points) == (id(GP[7]), id(GP[11]), id(GP[0]))
    assert mq_cm_ref.high_kb == (0, 1_000, 1_600)
    assert mq_cm_ref.zram_limit_kb == (0, 1_000)
    assert mq_cm_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in mq_cm_ref.rows] == [4.5, 3.0, 0.0]

    mq_floor_ref = mq.top_grid("free_floor_kb", 2, maximize=True)
    assert _row_ids(mq_floor_ref) == (id(R[6]), id(R[7]))
    assert tuple(id(p) for p in mq_floor_ref.grid.points) == (id(GP[6]), id(GP[7]))
    assert mq_floor_ref.high_kb == (1_000,)
    assert mq_floor_ref.zram_limit_kb == (1_000,)
    assert mq_floor_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.free_floor_kb for r in mq_floor_ref.rows] == [3_350, 3_350]

    mq_top10_ids = tuple(id(R[i]) for i in (6, 7, 10, 11, 4, 5, 8, 9, 0, 1))
    mq_top10_ref = mq.top_grid("total_reclaimed_kb", 10, maximize=True)
    assert _row_ids(mq_top10_ref) == mq_top10_ids
    assert tuple(id(p) for p in mq_top10_ref.grid.points) == tuple(
        id(GP[i]) for i in (6, 7, 10, 11, 4, 5, 8, 9, 0, 1)
    )
    assert mq_top10_ref.high_kb == (0, 1_000, 1_600)
    assert mq_top10_ref.zram_limit_kb == (0, 1_000)
    assert mq_top10_ref.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in mq_top10_ref.rows] == [
        1_100, 1_100, 800, 800, 200, 200, 200, 200, 0, 0,
    ]

    mq_axis_snapshot = dict(mq.grid.axis_values)
    mq_row_ids = _row_ids(mq)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) CostBenefitReport：peak_some 升序前 2（A / B），some 轴收窄到 (6.0,)
        res = cb.top_grid("peak_some", 2)
        assert res is not cb_low_ref and res is not cb
        assert _row_ids(res) == (id(c0), id(c1))
        assert tuple(id(p) for p in res.grid.points) == (id(cg0), id(cg1))
        assert res.some_thresholds == (6.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # 2) CostBenefitReport：peak_some 降序前 2（D / C），some 轴收窄到 (20.0,)
        res = cb.top_grid("peak_some", 2, maximize=True)
        assert res is not cb_high_ref
        assert _row_ids(res) == (id(c3), id(c2))
        assert res.some_thresholds == (20.0,)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # 3) CostBenefitReport：compress_ms 全并列 6.0，升序前 3 按原序 A / B / C
        res = cb.top_grid("compress_ms", 3)
        assert res is not cb_ties_ref
        assert _row_ids(res) == (id(c0), id(c1), id(c2))
        assert res.some_thresholds == (6.0, 20.0)
        assert res.swap_cost_some_per_mb == (0.0, 2.56)
        # 4) MemcgCostBenefitReport：compress_ms 降序前 3（行 7 / 11 / 0）
        res = mq.top_grid("compress_ms", 3, maximize=True)
        assert res is not mq_cm_ref and res is not mq
        assert _row_ids(res) == (id(R[7]), id(R[11]), id(R[0]))
        assert tuple(id(p) for p in res.grid.points) == (id(GP[7]), id(GP[11]), id(GP[0]))
        assert res.high_kb == (0, 1_000, 1_600)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 5) MemcgCostBenefitReport：free_floor_kb 降序前 2（行 6 / 7），high / zram 收窄到 (1 000,)
        res = mq.top_grid("free_floor_kb", 2, maximize=True)
        assert res is not mq_floor_ref
        assert _row_ids(res) == (id(R[6]), id(R[7]))
        assert res.high_kb == (1_000,)
        assert res.zram_limit_kb == (1_000,)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        # 6) MemcgCostBenefitReport：total_reclaimed_kb 降序前 10（并列跨组稳定）
        res = mq.top_grid("total_reclaimed_kb", 10, maximize=True)
        assert res is not mq_top10_ref
        assert _row_ids(res) == mq_top10_ids
        assert len(res) == 10
        assert res.high_kb == (0, 1_000, 1_600)
        assert res.zram_limit_kb == (0, 1_000)
        assert res.compress_ms_per_mb == (0.0, 5.12)
        calls_total += 6

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 6 * REPORT_ROUNDS == 900
    # 原报告不变（行 / grid 点 / 轴元组属性）
    assert len(cb) == 4
    assert _row_ids(cb) == cb_row_ids
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert dict(cb.grid.axis_values) == cb_axis_snapshot
    assert len(cb.grid.points) == 4
    assert len(mq) == 12
    assert _row_ids(mq) == mq_row_ids
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert dict(mq.grid.axis_values) == mq_axis_snapshot
    assert len(mq.grid.points) == 12
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=6 (CostBenefitReport=3, MemcgCostBenefitReport=3), "
        f"kept rows per round=2+2+3+3+2+10=22, rows=4+12 grid_points=4+12"
    )
    check_budget("top_n_reports", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_top_n_lmkd()
    bench_top_n_memcg()
    bench_top_n_reports()
    if failures:
        print("BENCH TOP_N FAILED: " + "; ".join(failures))
        return 1
    print("BENCH TOP_N ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
