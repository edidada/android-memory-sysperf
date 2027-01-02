#!/usr/bin/env python3
"""`memcg_global_whatif` / `memcg_global_cost_benefit` 的子网格过滤与按点归属微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.19 节（7.34，走查 DL ~ DQ）：
- memcg_global_subset_attribution_whatif：走查 CP / CU / DL 的 2×2 网格 `link.lmkd.min_adj [800, 850] ×
  link.lmkd.kill_timeout_ms [0, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000（步 1 charge top anon 200）；点序 (800,0)/(800,1000)/(850,0)/(850,1000)）；
  每轮断言全网格 `values("lmkd_kills") == [2, 2, 1, 1]`、`values("lmkd_blocked_steps") == [0, 2, 3, 3]`；
  `subset({"link.lmkd.min_adj": 800})`：2 点、`axis_values` 收窄为 `{min_adj: (800,), kill_timeout_ms: (0, 1000)}`、
  `values("lmkd_kills") == [2, 2]`、`kills_by_pid()` 101 `{kills 2, freed 200, ts (0, 0)}` / 102 `{kills 2, freed 200,
  ts (0, 1000)}`、`kill_timeline()` `[(ts 0, kills 3, freed 300, pids (101, 102), points 2), (ts 1000, kills 1,
  freed 100, pids (102,), points 1)]`、`kill_attribution()` 4 行（pids [101, 102, 101, 102]）；
  `subset(min_adj=850, kill_timeout_ms=1000)`：1 点、`kills_by_pid()` 只有 101 `{kills 1, freed 100, ts (0,)}`、
  `kill_timeline()` 1 条、`kill_attribution()` 1 行；每轮 2 次 subset / 留 3 点 / 5 条归属行
- memcg_global_subset_attribution_cost_benefit：走查 DI / DO / DQ 的 3 行报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，行序 timeout 0 / 1000 / 2000）；每轮断言 `[r.lmkd_kills for r in
  report.rows] == [2, 2, 1]`；`report.subset(lmkd_kill_timeout_ms=1000)`：1 行（复用 `report.rows[1]`）、
  `low_kb == (500,)` / `protect_low == (True,)` / `lmkd_min_adj == ()`（快照轴未扫 → 空元组） /
  `lmkd_kill_timeout_ms == (1000,)` / `lmkd_kill_heaviest == ()`、`grid.axis_values == {low (500,), protect (True,),
  timeout (1000,)}`、
  `kills_by_pid()` 101 `{kills 1, freed 100, ts (0,)}` + 102 `{kills 1, freed 100, ts (1000,)}`、`kill_timeline()`
  2 条、`kill_attribution()` 2 行；`report.subset(low_kb=500, protect_low=True)`：3 行、视图与全报告逐字段一致；
  `report.kill_attribution()` 5 行（pids [101, 102, 101, 102, 101]、timeout [0, 0, 1000, 1000, 2000]）；
  每轮 2 次 subset / 留 4 行 / 7 条归属行
- memcg_global_subset_attribution_scale：放大网格 `link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms
  [0, 1000]`（CI 底座，6 点）；每轮断言 `values("lmkd_kills") == [2, 2, 1, 1, 0, 0]`；
  `kill_attribution()` 6 行（pids [101, 102, 101, 102, 101, 101]、min_adj [800, 800, 800, 800, 850, 850]、timeout
  [0, 0, 1000, 1000, 0, 1000]（点序 (800,0) 两刀同在 timeout 0 / (800,1000) 两刀 timeout 1000 /
  (850,0) 与 (850,1000) 各一刀）、Σ freed 600）；`subset({"link.lmkd.kill_timeout_ms": 0})`：3 点（含空点 (950, 0)）、
  `values("lmkd_kills") == [2, 1, 0]`、`kills_by_pid()` 101 `{kills 2, freed 200, ts (0, 0)}` + 102 `{kills 1,
  freed 100, ts (0,)}`、`kill_timeline()` 单条 `(ts 0, kills 3, freed 300, pids (101, 102), points 2)`、
  `kill_attribution()` 3 行（空点不出行）；`subset({"link.lmkd.min_adj": 800})`：2 点、`values("lmkd_kills") == [2, 2]`、
  `kills_by_pid()` 101 `{kills 2, ts (0, 0)}` + 102 `{kills 2, ts (0, 1000)}`、`kill_timeline()` ts 0 `kills 3 /
  points 2` + ts 1000 `kills 1 / points 1`、`kill_attribution()` 4 行；每轮 2 次 subset / 留 5 点 / 13 条归属行

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_subset_attribution.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan  # noqa: E402
from sysperf.memcg_global_whatif import (  # noqa: E402
    KILL_RECORD_KEYS,
    run_memcg_global_grid,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 120 轮 × 2×2 网格 + 2 次 subset + 跨点视图 / 归属明细
COST_BENEFIT_BUDGET_MS = 3000.0  # 100 轮 × 3 行报告 + 2 次 subset + 报告视图 / 归属明细
SCALE_BUDGET_MS = 3000.0  # 80 轮 × 6 点放大网格 + 2 次 subset + 归属明细

WHATIF_ROUNDS = 120
COST_BENEFIT_ROUNDS = 100
SCALE_ROUNDS = 80

WHATIF_TITLE = "min_adj [800, 850] × kill_timeout_ms [0, 1000] (CP 2×2 grid)"
COST_BENEFIT_TITLE = "low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000] (DI report)"
SCALE_TITLE = "min_adj [800, 850, 950] × kill_timeout_ms [0, 1000] (6-point grid)"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.30 走查 CP / 7.31 走查 CT ~ CU / 7.33 走查 DF ~ DI / 7.34 走查 DL ~ DQ）
# ---------------------------------------------------------------------------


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


def _ci_config() -> MemcgConfig:
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link() -> GlobalLinkConfig:
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True),
    )


def _cp_scan():
    """走查 CP / DL：link.lmkd.min_adj [800, 850] × link.lmkd.kill_timeout_ms [0, 1000] 2×2 网格。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850], "link.lmkd.kill_timeout_ms": [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cost_benefit_scan():
    """走查 DI / DO / DQ：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


def _scale_scan():
    """放大网格：link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms [0, 1000] 6 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850, 950], "link.lmkd.kill_timeout_ms": [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _pid_entry(pid, name, adj, kills, freed_total, ts_ms):
    """与 `aggregate_kills_by_pid` 条目同键序（`KILLS_BY_PID_KEYS`）的期望字典。"""
    return {
        "pid": pid,
        "name": name,
        "group": "app",
        "oom_score_adj": adj,
        "kills": kills,
        "freed_kb_total": freed_total,
        "ts_ms": ts_ms,
    }


def _tl_entry(ts_ms, kills, freed_total, pids, points):
    """与 `aggregate_kill_timeline` 每条同键序（`KILL_TIMELINE_KEYS`）的期望字典。"""
    return {
        "ts_ms": ts_ms,
        "kills": kills,
        "freed_kb_total": freed_total,
        "pids": pids,
        "points": points,
    }


def _ci_kill_row(ts_ms, pid, name, adj, freed_kb, **point_params):
    """what-if `kill_attribution()` 的期望行：点参数在前、`KILL_RECORD_KEYS` 7 键在后。"""
    row = dict(point_params)
    row.update(
        {
            "ts_ms": ts_ms,
            "group": "app",
            "pid": pid,
            "name": name,
            "oom_score_adj": adj,
            "freed_kb": freed_kb,
            "reason": "lmkd_under_min",
        }
    )
    return row


def _report_kill_row(timeout_ms, ts_ms, pid, name, adj, freed_kb):
    """代价-收益报告 `kill_attribution()` 的期望行（CI 底座 + 只扫 lmkd_kill_timeout_ms 的 3 行网格）。"""
    row = {
        "low_kb": 500,
        "protect_low": True,
        "compress_ms_per_mb": 0.0,
        "swap_cost_some_per_mb": 0.0,
        "zram_compress_ms_per_mb": None,
        "zram_compress_incompressible_ms_per_mb": None,
        "zram_compress_some_per_compress_ms": None,
        "group_compressibility": None,
        "lmkd_min_adj": 800,
        "lmkd_kill_timeout_ms": timeout_ms,
        "lmkd_kill_heaviest": True,
    }
    row.update(
        {
            "ts_ms": ts_ms,
            "group": "app",
            "pid": pid,
            "name": name,
            "oom_score_adj": adj,
            "freed_kb": freed_kb,
            "reason": "lmkd_under_min",
        }
    )
    return row


# ---------------------------------------------------------------------------
# 第 1 项：what-if 2×2 网格的 subset() + 子网格上的跨点视图 / 归属明细
# ---------------------------------------------------------------------------


def bench_subset_whatif() -> None:
    """CP 2×2 网格 120 轮：subset(min_adj=800) → 2 点 / 4 条归属行；subset(850,1000) → 1 点 / 1 条归属行。"""
    start = time.perf_counter()
    subset_calls_total = kept_points_total = attr_rows_total = 0
    pid_entries_total = timeline_rows_total = 0

    expect_sub_pid = {
        101: _pid_entry(101, "v1", 900, 2, 200, (0, 0)),
        102: _pid_entry(102, "v2", 800, 2, 200, (0, 1000)),
    }
    expect_sub_timeline = [
        _tl_entry(0, 3, 300, (101, 102), 2),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    expect_sub_attr = [
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0}),
        _ci_kill_row(0, 102, "v2", 800, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0}),
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000}),
        _ci_kill_row(1000, 102, "v2", 800, 100, **{"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 1000}),
    ]
    expect_one_pid = {101: _pid_entry(101, "v1", 900, 1, 100, (0,))}
    expect_one_timeline = [_tl_entry(0, 1, 100, (101,), 1)]
    expect_one_attr = [
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000})
    ]

    for _ in range(WHATIF_ROUNDS):
        res = _cp_scan()
        assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
        assert len(res) == 4
        assert res.values("lmkd_kills") == [2, 2, 1, 1]
        assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]

        sub = res.subset({"link.lmkd.min_adj": 800})
        assert sub.axis_values == {
            "link.lmkd.min_adj": (800,),
            "link.lmkd.kill_timeout_ms": (0, 1000),
        }
        assert len(sub) == 2
        assert sub.points[0] is res.points[0] and sub.points[1] is res.points[1]
        assert sub.values("lmkd_kills") == [2, 2]
        sub_pid = sub.kills_by_pid()
        assert list(sub_pid) == [101, 102]
        assert sub_pid == expect_sub_pid
        sub_timeline = sub.kill_timeline()
        assert sub_timeline == expect_sub_timeline
        sub_attr = sub.kill_attribution()
        assert sub_attr == expect_sub_attr
        for row in sub_attr:
            assert list(row.keys()) == [
                "link.lmkd.min_adj",
                "link.lmkd.kill_timeout_ms",
                *KILL_RECORD_KEYS,
            ]

        one = res.subset(**{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000})
        assert one.axis_values == {
            "link.lmkd.min_adj": (850,),
            "link.lmkd.kill_timeout_ms": (1000,),
        }
        assert len(one) == 1
        assert one.points[0] is res.points[3]
        one_pid = one.kills_by_pid()
        assert one_pid == expect_one_pid
        one_timeline = one.kill_timeline()
        assert one_timeline == expect_one_timeline
        one_attr = one.kill_attribution()
        assert one_attr == expect_one_attr
        # 原结果不被子网格改动
        assert len(res) == 4
        assert res.values("lmkd_kills") == [2, 2, 1, 1]

        subset_calls_total += 2
        kept_points_total += len(sub) + len(one)
        attr_rows_total += len(sub_attr) + len(one_attr)
        pid_entries_total += len(sub_pid) + len(one_pid)
        timeline_rows_total += len(sub_timeline) + len(one_timeline)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert subset_calls_total == 2 * WHATIF_ROUNDS
    assert kept_points_total == 3 * WHATIF_ROUNDS
    assert attr_rows_total == 5 * WHATIF_ROUNDS
    assert pid_entries_total == 3 * WHATIF_ROUNDS
    assert timeline_rows_total == 3 * WHATIF_ROUNDS
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"subset_calls per round=2 kept_points per round=3 attr_rows per round=5 "
        f"pid_entries per round=3 timeline_rows per round=3"
    )
    check_budget(
        "memcg_global_subset_attribution_whatif",
        elapsed,
        WHATIF_BUDGET_MS,
        detail,
    )


# ---------------------------------------------------------------------------
# 第 2 项：代价-收益 3 行报告的 subset() + 归属明细 + grid 对照
# ---------------------------------------------------------------------------


def bench_subset_cost_benefit() -> None:
    """DI 3 行报告 100 轮：subset(timeout=1000) → 1 行 / 2 条归属；subset(low=500,protect=True) → 3 行；全报告 5 条归属。"""
    start = time.perf_counter()
    subset_calls_total = kept_rows_total = attr_rows_total = 0
    sub_pid_entries_total = 0

    expect_report_pid = {
        101: _pid_entry(101, "v1", 900, 3, 300, (0, 0, 0)),
        102: _pid_entry(102, "v2", 800, 2, 200, (0, 1000)),
    }
    expect_sub_pid = {
        101: _pid_entry(101, "v1", 900, 1, 100, (0,)),
        102: _pid_entry(102, "v2", 800, 1, 100, (1000,)),
    }
    expect_sub_timeline = [
        _tl_entry(0, 1, 100, (101,), 1),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    expect_sub_attr = [
        _report_kill_row(1000, 0, 101, "v1", 900, 100),
        _report_kill_row(1000, 1000, 102, "v2", 800, 100),
    ]
    expect_full_attr_timeout = [0, 0, 1000, 1000, 2000]
    expect_full_attr_pids = [101, 102, 101, 102, 101]

    for _ in range(COST_BENEFIT_ROUNDS):
        report = _cost_benefit_scan()
        assert len(report.rows) == 3
        assert [r.lmkd_kills for r in report.rows] == [2, 2, 1]

        sub = report.subset(lmkd_kill_timeout_ms=1000)
        assert len(sub) == 1
        assert sub.rows[0] is report.rows[1]
        assert sub.low_kb == (500,)
        assert sub.protect_low == (True,)
        assert sub.lmkd_min_adj == ()  # 快照字段不是本次扫描轴 → 轴元组恒空
        assert sub.lmkd_kill_timeout_ms == (1000,)
        assert sub.lmkd_kill_heaviest == ()
        assert sub.grid.axis_values == {
            "link.low_kb": (500,),
            "link.protect_low": (True,),
            "link.lmkd.kill_timeout_ms": (1000,),
        }
        sub_pid = sub.kills_by_pid()
        assert sub_pid == expect_sub_pid
        assert sub.kill_timeline() == expect_sub_timeline
        sub_attr = sub.kill_attribution()
        assert sub_attr == expect_sub_attr
        for row in sub_attr:
            assert list(row.keys())[-7:] == list(KILL_RECORD_KEYS)

        same = report.subset(low_kb=500, protect_low=True)
        assert len(same) == 3
        assert same.rows == report.rows
        assert same.grid.axis_values == {
            "link.low_kb": (500,),
            "link.protect_low": (True,),
            "link.lmkd.kill_timeout_ms": (0, 1000, 2000),
        }
        full_pid = report.kills_by_pid()
        assert full_pid == expect_report_pid
        assert same.kills_by_pid() == full_pid
        assert same.kills_by_pid() is not full_pid

        full_attr = report.kill_attribution()
        assert len(full_attr) == 5
        assert [row["lmkd_kill_timeout_ms"] for row in full_attr] == expect_full_attr_timeout
        assert [row["pid"] for row in full_attr] == expect_full_attr_pids
        assert sum(row["freed_kb"] for row in full_attr) == 500
        # 与 grid.kill_attribution() 的 7 个击杀键逐行一致
        grid_attr = report.grid.kill_attribution()
        assert len(grid_attr) == len(full_attr) == 5
        kill_keys = list(KILL_RECORD_KEYS)
        assert [{k: r[k] for k in kill_keys} for r in full_attr] == [
            {k: r[k] for k in kill_keys} for r in grid_attr
        ]

        subset_calls_total += 2
        kept_rows_total += len(sub) + len(same)
        attr_rows_total += len(sub_attr) + len(full_attr)
        sub_pid_entries_total += len(sub_pid)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert subset_calls_total == 2 * COST_BENEFIT_ROUNDS
    assert kept_rows_total == 4 * COST_BENEFIT_ROUNDS
    assert attr_rows_total == 7 * COST_BENEFIT_ROUNDS
    assert sub_pid_entries_total == 2 * COST_BENEFIT_ROUNDS
    detail = (
        f"{COST_BENEFIT_ROUNDS} iterations × {COST_BENEFIT_TITLE}, "
        f"avg {elapsed / COST_BENEFIT_ROUNDS:.4f} ms/round; "
        f"subset_calls per round=2 kept_rows per round=4 attr_rows per round=7 "
        f"sub_pid_entries per round=2"
    )
    check_budget(
        "memcg_global_subset_attribution_cost_benefit",
        elapsed,
        COST_BENEFIT_BUDGET_MS,
        detail,
    )


# ---------------------------------------------------------------------------
# 第 3 项：6 点放大网格的归属明细与按单轴 subset
# ---------------------------------------------------------------------------


def bench_subset_attribution_scale() -> None:
    """放大网格 6 点 80 轮：kill_attribution 6 行；(timeout=0) 3 点 3 行；(min_adj=800) 2 点 4 行。"""
    start = time.perf_counter()
    subset_calls_total = kept_points_total = attr_rows_total = 0
    timeline_rows_total = 0

    expect_attr_pids = [101, 102, 101, 102, 101, 101]
    expect_attr_min_adj = [800, 800, 800, 800, 850, 850]
    expect_attr_timeout = [0, 0, 1000, 1000, 0, 1000]

    expect_t_pid = {
        101: _pid_entry(101, "v1", 900, 2, 200, (0, 0)),
        102: _pid_entry(102, "v2", 800, 1, 100, (0,)),
    }
    expect_t_timeline = [_tl_entry(0, 3, 300, (101, 102), 2)]
    expect_t_attr_pids = [101, 102, 101]

    expect_m_pid = {
        101: _pid_entry(101, "v1", 900, 2, 200, (0, 0)),
        102: _pid_entry(102, "v2", 800, 2, 200, (0, 1000)),
    }
    expect_m_timeline = [
        _tl_entry(0, 3, 300, (101, 102), 2),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    expect_m_attr_pids = [101, 102, 101, 102]

    for _ in range(SCALE_ROUNDS):
        res = _scale_scan()
        assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
        assert len(res) == 6
        assert res.values("lmkd_kills") == [2, 2, 1, 1, 0, 0]

        attr = res.kill_attribution()
        assert len(attr) == 6
        assert [row["pid"] for row in attr] == expect_attr_pids
        assert [row["link.lmkd.min_adj"] for row in attr] == expect_attr_min_adj
        assert [row["link.lmkd.kill_timeout_ms"] for row in attr] == expect_attr_timeout
        assert sum(row["freed_kb"] for row in attr) == 600
        assert len(attr) == sum(res.values("lmkd_kills"))

        sub_t = res.subset({"link.lmkd.kill_timeout_ms": 0})
        assert sub_t.axis_values == {
            "link.lmkd.min_adj": (800, 850, 950),
            "link.lmkd.kill_timeout_ms": (0,),
        }
        assert len(sub_t) == 3
        assert sub_t.values("lmkd_kills") == [2, 1, 0]
        t_pid = sub_t.kills_by_pid()
        assert t_pid == expect_t_pid
        t_timeline = sub_t.kill_timeline()
        assert t_timeline == expect_t_timeline
        t_attr = sub_t.kill_attribution()
        assert [row["pid"] for row in t_attr] == expect_t_attr_pids
        assert [row["link.lmkd.min_adj"] for row in t_attr] == [800, 800, 850]
        for row in t_attr:
            assert row["link.lmkd.kill_timeout_ms"] == 0

        sub_m = res.subset({"link.lmkd.min_adj": 800})
        assert sub_m.axis_values == {
            "link.lmkd.min_adj": (800,),
            "link.lmkd.kill_timeout_ms": (0, 1000),
        }
        assert len(sub_m) == 2
        assert sub_m.values("lmkd_kills") == [2, 2]
        m_pid = sub_m.kills_by_pid()
        assert m_pid == expect_m_pid
        m_timeline = sub_m.kill_timeline()
        assert m_timeline == expect_m_timeline
        m_attr = sub_m.kill_attribution()
        assert [row["pid"] for row in m_attr] == expect_m_attr_pids
        assert [row["link.lmkd.kill_timeout_ms"] for row in m_attr] == [0, 0, 1000, 1000]

        subset_calls_total += 2
        kept_points_total += len(sub_t) + len(sub_m)
        attr_rows_total += len(attr) + len(t_attr) + len(m_attr)
        timeline_rows_total += len(t_timeline) + len(m_timeline)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert subset_calls_total == 2 * SCALE_ROUNDS
    assert kept_points_total == 5 * SCALE_ROUNDS
    assert attr_rows_total == 13 * SCALE_ROUNDS
    assert timeline_rows_total == 3 * SCALE_ROUNDS
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"subset_calls per round=2 kept_points per round=5 attr_rows per round=13 "
        f"timeline_rows per round=3"
    )
    check_budget(
        "memcg_global_subset_attribution_scale",
        elapsed,
        SCALE_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_subset_whatif()
    bench_subset_cost_benefit()
    bench_subset_attribution_scale()
    if failures:
        print(
            "BENCH MEMCG_GLOBAL_SUBSET_ATTRIBUTION FAILED: " + "; ".join(failures)
        )
        return 1
    print("BENCH MEMCG_GLOBAL_SUBSET_ATTRIBUTION ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
