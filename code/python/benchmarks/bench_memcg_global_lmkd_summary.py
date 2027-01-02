#!/usr/bin/env python3
"""`memcg_global_whatif` / `memcg_global_cost_benefit` 的 LMKD 击杀跨点汇总视图微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.18 节（7.33，走查 DF ~ DK）：
- memcg_global_lmkd_summary_whatif：走查 DF 网格 `link.lmkd.min_adj [800, 850]`（CI 底座：单组 app、
  v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd
  min_adj 800 / timeout 1000 / heaviest True、free 200、3 步 ts 0 / 500 / 1000（步 1 charge top anon 200））；
  每轮断言 `kills_by_pid()`：键序 `[101, 102]`、101 `{kills: 2, freed_kb_total: 200, ts_ms: (0, 0)}`、
  102 `{kills: 1, freed_kb_total: 100, ts_ms: (1000,)}`；`kill_timeline()`：`[(ts 0, kills 2, freed 200,
  pids (101,), points 2), (ts 1000, kills 1, freed 100, pids (102,), points 1)]`；合计 kills 3 / freed 300 / stamps 3
  / timeline 2 行 / timeline kills 3 / timeline pids 2 / timeline points 3
- memcg_global_lmkd_summary_cost_benefit：走查 DI 网格 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，3 行）；每轮断言 `report.kills_by_pid()`：101
  `{kills: 3, freed: 300, ts_ms: (0, 0, 0)}`、102 `{kills: 2, freed: 200, ts_ms: (0, 1000)}`；`report.kill_timeline()`：
  `[(ts 0, kills 4, freed 400, pids (101, 102), points 3), (ts 1000, kills 1, freed 100, pids (102,), points 1)]`；
  两个视图与 `report.grid` 的同名视图逐字段一致；合计 kills 5 / freed 500 / stamps 5 / timeline 2 行 /
  timeline kills 5 / timeline pids 3 / timeline points 4
- memcg_global_lmkd_summary_scale：放大网格 `link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms
  [0, 1000]`（CI 底座，6 点，点序 (800,0)/(800,1000)/(850,0)/(850,1000)/(950,0)/(950,1000)）；每轮断言
  `kills_by_pid()`：101 `{kills: 4, freed: 400, ts_ms: (0, 0, 0, 0)}`、102 `{kills: 2, freed: 200, ts_ms: (0, 1000)}`；
  `kill_timeline()`：`[(ts 0, kills 5, freed 500, pids (101, 102), points 4), (ts 1000, kills 1, freed 100,
  pids (102,), points 1)]`；合计 kills 6 / freed 600 / stamps 6 / timeline 2 行 / timeline kills 6 /
  timeline pids 3 / timeline points 5（与点级 `lmkd_kills == [2, 2, 1, 1, 0, 0]` 的合计 6 对齐）

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_lmkd_summary.py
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
    KILLS_BY_PID_KEYS,
    KILL_TIMELINE_KEYS,
    run_memcg_global_grid,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 120 轮 × 2 点 what-if + kills_by_pid + kill_timeline
COST_BENEFIT_BUDGET_MS = 3000.0  # 100 轮 × 3 行代价-收益 + 报告两个跨点视图 + grid 对照
SCALE_BUDGET_MS = 3000.0  # 80 轮 × 6 点放大网格（2 轴）+ 跨点视图全量断言

WHATIF_ROUNDS = 120
COST_BENEFIT_ROUNDS = 100
SCALE_ROUNDS = 80

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.31 走查 CT / 7.32 走查 CY ~ DE / 7.33 走查 DF ~ DK）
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


def _whatif_scan():
    """走查 DF：link.lmkd.min_adj [800, 850] 2 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cost_benefit_scan():
    """走查 DI：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


WHATIF_TITLE = "DF grid (link.lmkd.min_adj [800, 850])"
COST_BENEFIT_TITLE = "DI grid (lmkd_kill_timeout_ms [0, 1000, 2000])"
SCALE_TITLE = "DK-style grid (min_adj [800, 850, 950] × kill_timeout_ms [0, 1000])"


def bench_summary_whatif() -> None:
    """走查 DF：what-if 2 点网格 120 轮——kills_by_pid + kill_timeline 全字段断言与累计。"""
    start = time.perf_counter()
    entries_total = kills_total = freed_total = stamps_total = 0
    timeline_rows_total = timeline_kills_total = 0
    timeline_pids_total = timeline_points_total = 0
    expect_pid = [
        _pid_entry(101, "v1", 900, 2, 200, (0, 0)),
        _pid_entry(102, "v2", 800, 1, 100, (1000,)),
    ]
    expect_timeline = [
        _tl_entry(0, 2, 200, (101,), 2),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    for _ in range(WHATIF_ROUNDS):
        res = _whatif_scan()
        assert res.axis_names == ("link.lmkd.min_adj",)
        assert len(res) == 2

        by_pid = res.kills_by_pid()
        assert list(by_pid) == [101, 102]
        for pid, entry in zip((101, 102), expect_pid):
            assert by_pid[pid] == entry
            assert list(by_pid[pid].keys()) == list(KILLS_BY_PID_KEYS)
            assert isinstance(by_pid[pid]["ts_ms"], tuple)

        timeline = res.kill_timeline()
        assert timeline == expect_timeline
        for row in timeline:
            assert list(row.keys()) == list(KILL_TIMELINE_KEYS)
        assert [row["ts_ms"] for row in timeline] == [0, 1000]

        entries_total += len(by_pid)
        kills_total += sum(e["kills"] for e in by_pid.values())
        freed_total += sum(e["freed_kb_total"] for e in by_pid.values())
        stamps_total += sum(len(e["ts_ms"]) for e in by_pid.values())
        timeline_rows_total += len(timeline)
        timeline_kills_total += sum(row["kills"] for row in timeline)
        timeline_pids_total += sum(len(row["pids"]) for row in timeline)
        timeline_points_total += sum(row["points"] for row in timeline)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert entries_total == 2 * WHATIF_ROUNDS
    assert kills_total == 3 * WHATIF_ROUNDS
    assert freed_total == 300 * WHATIF_ROUNDS
    assert stamps_total == 3 * WHATIF_ROUNDS
    assert timeline_rows_total == 2 * WHATIF_ROUNDS
    assert timeline_kills_total == 3 * WHATIF_ROUNDS
    assert timeline_pids_total == 2 * WHATIF_ROUNDS
    assert timeline_points_total == 3 * WHATIF_ROUNDS
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"pid_entries per round=2 kills per round=3 freed per round=300 stamps per round=3 "
        f"timeline_rows per round=2 timeline_kills per round=3 timeline_pids per round=2 "
        f"timeline_points per round=3"
    )
    check_budget(
        "memcg_global_lmkd_summary_whatif",
        elapsed,
        WHATIF_BUDGET_MS,
        detail,
    )


def bench_summary_cost_benefit() -> None:
    """走查 DI：代价-收益 3 行 100 轮——报告两个跨点视图 + 与 grid 同名视图逐字段一致。"""
    start = time.perf_counter()
    entries_total = kills_total = freed_total = stamps_total = 0
    timeline_rows_total = timeline_kills_total = 0
    timeline_pids_total = timeline_points_total = 0
    expect_pid = {
        101: _pid_entry(101, "v1", 900, 3, 300, (0, 0, 0)),
        102: _pid_entry(102, "v2", 800, 2, 200, (0, 1000)),
    }
    expect_timeline = [
        _tl_entry(0, 4, 400, (101, 102), 3),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    for _ in range(COST_BENEFIT_ROUNDS):
        report = _cost_benefit_scan()
        assert len(report.rows) == 3
        assert report.pareto() == [report.rows[0]]

        by_pid = report.kills_by_pid()
        assert list(by_pid) == [101, 102]
        assert by_pid == expect_pid
        assert by_pid == report.grid.kills_by_pid()

        timeline = report.kill_timeline()
        assert timeline == expect_timeline
        assert timeline == report.grid.kill_timeline()
        for row in timeline:
            assert list(row.keys()) == list(KILL_TIMELINE_KEYS)

        entries_total += len(by_pid)
        kills_total += sum(e["kills"] for e in by_pid.values())
        freed_total += sum(e["freed_kb_total"] for e in by_pid.values())
        stamps_total += sum(len(e["ts_ms"]) for e in by_pid.values())
        timeline_rows_total += len(timeline)
        timeline_kills_total += sum(row["kills"] for row in timeline)
        timeline_pids_total += sum(len(row["pids"]) for row in timeline)
        timeline_points_total += sum(row["points"] for row in timeline)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert entries_total == 2 * COST_BENEFIT_ROUNDS
    assert kills_total == 5 * COST_BENEFIT_ROUNDS
    assert freed_total == 500 * COST_BENEFIT_ROUNDS
    assert stamps_total == 5 * COST_BENEFIT_ROUNDS
    assert timeline_rows_total == 2 * COST_BENEFIT_ROUNDS
    assert timeline_kills_total == 5 * COST_BENEFIT_ROUNDS
    assert timeline_pids_total == 3 * COST_BENEFIT_ROUNDS
    assert timeline_points_total == 4 * COST_BENEFIT_ROUNDS
    detail = (
        f"{COST_BENEFIT_ROUNDS} iterations × {COST_BENEFIT_TITLE}, "
        f"avg {elapsed / COST_BENEFIT_ROUNDS:.4f} ms/round; "
        f"pid_entries per round=2 kills per round=5 freed per round=500 stamps per round=5 "
        f"timeline_rows per round=2 timeline_kills per round=5 timeline_pids per round=3 "
        f"timeline_points per round=4 (report view == grid view)"
    )
    check_budget(
        "memcg_global_lmkd_summary_cost_benefit",
        elapsed,
        COST_BENEFIT_BUDGET_MS,
        detail,
    )


def bench_summary_scale() -> None:
    """放大网格：min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]（6 点）80 轮——跨点视图随点数线性、空点不入视图。"""
    start = time.perf_counter()
    entries_total = kills_total = freed_total = stamps_total = 0
    timeline_rows_total = timeline_kills_total = 0
    timeline_pids_total = timeline_points_total = 0
    expect_pid = {
        101: _pid_entry(101, "v1", 900, 4, 400, (0, 0, 0, 0)),
        102: _pid_entry(102, "v2", 800, 2, 200, (0, 1000)),
    }
    expect_timeline = [
        _tl_entry(0, 5, 500, (101, 102), 4),
        _tl_entry(1000, 1, 100, (102,), 1),
    ]
    for _ in range(SCALE_ROUNDS):
        res = _scale_scan()
        assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
        assert len(res) == 6
        assert res.values("lmkd_kills") == [2, 2, 1, 1, 0, 0]

        by_pid = res.kills_by_pid()
        assert list(by_pid) == [101, 102]
        assert by_pid == expect_pid
        assert sum(e["kills"] for e in by_pid.values()) == sum(
            res.values("lmkd_kills")
        )

        timeline = res.kill_timeline()
        assert timeline == expect_timeline
        for row in timeline:
            assert list(row.keys()) == list(KILL_TIMELINE_KEYS)
        # 空点（(950, 0) / (950, 1000)）没有击杀 → 不进视图：ts 只有 2 条、points 合计 5 < 6
        assert len(timeline) == 2
        assert sum(row["points"] for row in timeline) == 5

        entries_total += len(by_pid)
        kills_total += sum(e["kills"] for e in by_pid.values())
        freed_total += sum(e["freed_kb_total"] for e in by_pid.values())
        stamps_total += sum(len(e["ts_ms"]) for e in by_pid.values())
        timeline_rows_total += len(timeline)
        timeline_kills_total += sum(row["kills"] for row in timeline)
        timeline_pids_total += sum(len(row["pids"]) for row in timeline)
        timeline_points_total += sum(row["points"] for row in timeline)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert entries_total == 2 * SCALE_ROUNDS
    assert kills_total == 6 * SCALE_ROUNDS
    assert freed_total == 600 * SCALE_ROUNDS
    assert stamps_total == 6 * SCALE_ROUNDS
    assert timeline_rows_total == 2 * SCALE_ROUNDS
    assert timeline_kills_total == 6 * SCALE_ROUNDS
    assert timeline_pids_total == 3 * SCALE_ROUNDS
    assert timeline_points_total == 5 * SCALE_ROUNDS
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"pid_entries per round=2 kills per round=6 freed per round=600 stamps per round=6 "
        f"timeline_rows per round=2 timeline_kills per round=6 timeline_pids per round=3 "
        f"timeline_points per round=5"
    )
    check_budget(
        "memcg_global_lmkd_summary_scale",
        elapsed,
        SCALE_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_summary_whatif()
    bench_summary_cost_benefit()
    bench_summary_scale()
    if failures:
        print("BENCH MEMCG_GLOBAL_LMKD_SUMMARY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_LMKD_SUMMARY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
