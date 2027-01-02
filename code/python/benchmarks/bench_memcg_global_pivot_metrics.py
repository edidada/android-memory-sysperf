#!/usr/bin/env python3
"""`memcg_global_reason_pivot` 的阻断原因透视多口径（7.40）微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.25 节（7.40，走查 EW ~ FD）：
- memcg_global_pivot_metrics_whatif：G3 9 点网格 `link.lmkd.min_adj [800, 850, 900] ×
  link.lmkd.kill_timeout_ms [0, 500, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000；9 点）；网格只构建一次，计时循环内每轮 4 次调用：
  `blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")` / `... metric="share"` / `blocked_reason_pivot([MIN_ADJ],
  metric="share")` / `export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", fmt="csv")`：断言与首轮参照表
  逐字段一致（每次调用都是新对象）、`points` 各原因列合计 == `blocked_reasons()[原因]["points"]`、`share` 逐格 ==
  `round(steps / 列合计, 6)` 且非零列占比之和 ≈ 1.0、零阻断列全 0.0、CSV 行数 == 1 + 原因数 × 9 且表头正确
- memcg_global_pivot_metrics_scale：25 点放大网格 `link.lmkd.min_adj [800, 825, 850, 875, 900] ×
  link.lmkd.kill_timeout_ms [0, 250, 500, 750, 1000]`（CI 底座，25 点；子网格 `slice_grid(min_adj=[800, 850, 900])`
  只构建一次，15 点）：每轮 4 次调用（全网格 share / 全网格 points / 子网格 share / 子网格 share CSV）：断言记录数
  == 原因数 × 列数、全网格与子网格各原因 `points` 合计分别对账、`share` 表与参照逐字段一致、子网格 CSV 行数只含
  15 列、原网格 / 子网格不变
- memcg_global_pivot_metrics_report：走查 DI 的 3 行代价-收益报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座；子报告 `slice_grid(lmkd_kill_timeout_ms=[0, 2000])` 2 行只构建
  一次）：每轮 4 次调用（`report.blocked_reason_pivot([TIMEOUT], metric="points")` / `metric="share"` /
  `report.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv")` / 子报告同名 CSV）：断言精确表值
  （points 0 / 1 / 1、share 0.0 / 1.0 / 1.0、CSV 行 `kill_timeout,0,0.0` 等）、报告与 `report.grid` 同名透视一致、
  各原因 `points` 列合计 == `report.blocked_reasons()[原因]["points"]`

只断言结构不变量（记录数 / 键序 / 口径换算 / 合计对账 / 原对象不变）与 DI 报告已知基线，不手算 G3 模拟数值。

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_pivot_metrics.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan  # noqa: E402
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 150 轮 × 4 次透视 / 导出（9 点网格）
SCALE_BUDGET_MS = 3000.0  # 100 轮 × 4 次透视 / 导出（25 点网格 + 15 点子网格）
REPORT_BUDGET_MS = 3000.0  # 120 轮 × 4 次 report 透视 / 导出（DI 3 行报告）

WHATIF_ROUNDS = 150
SCALE_ROUNDS = 100
REPORT_ROUNDS = 120

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"
PROTECT = "link.protect_low"

WHATIF_TITLE = "min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000] (9-point G3 grid)"
SCALE_TITLE = "min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000] (25-point grid)"
REPORT_TITLE = "low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000] (DI 3-row report)"

SCALE_MIN_ADJ_3 = [800, 850, 900]

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.38 走查 EK ~ EP / 7.39 走查 EQ ~ EV / 7.40 走查 EW ~ FD）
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


def _grid_9():
    """G3 网格（走查 ED ~ EH / EK / EW）：min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]，9 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850, 900], TIMEOUT: [0, 500, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _grid_25():
    """放大网格（走查 EE / EF / EL / EX 的规模版）：min_adj 5 档 × kill_timeout_ms 5 档，25 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {
            MIN_ADJ: [800, 825, 850, 875, 900],
            TIMEOUT: [0, 250, 500, 750, 1000],
        },
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _report_di():
    """走查 DI / EN / ET / EZ：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


def _blocked_steps_total(agg) -> int:
    return sum(entry["steps"] for entry in agg.values())


def _assert_share_invariants(table, steps_table, n_cols: int) -> None:
    """share 表结构不变量：每原因 n_cols 格、逐格 == round(steps / 列合计, 6)、列合计 0 的列全 0.0、非零列和 ≈ 1.0。"""
    reasons = list(table.keys())
    assert reasons == list(steps_table.keys())
    for cells in table.values():
        assert len(cells) == n_cols
        assert all(type(v) is float for v in cells.values())
    combos = list(next(iter(table.values())).keys())
    for combo in combos:
        col_steps = sum(steps_table[r][combo] for r in reasons)
        for r in reasons:
            expected = round(steps_table[r][combo] / col_steps, 6) if col_steps else 0.0
            assert table[r][combo] == expected
        if col_steps:
            assert abs(sum(table[r][combo] for r in reasons) - 1.0) <= 1e-6 * len(reasons)
        else:
            assert all(table[r][combo] == 0.0 for r in reasons)


# ---------------------------------------------------------------------------
# 第 1 项：G3 9 点网格上的三种透视口径 + share CSV 导出
# ---------------------------------------------------------------------------


def bench_pivot_metrics_whatif() -> None:
    """G3 网格 150 轮：每轮 4 次（两轴 points / 两轴 share / 单轴 min_adj share / 两轴 share CSV）。"""
    grid = _grid_9()
    assert len(grid) == 9
    assert grid.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}
    agg = grid.blocked_reasons()
    reason_n = len(agg)
    total_blocked = _blocked_steps_total(agg)
    total_points = sum(entry["points"] for entry in agg.values())
    assert total_blocked == sum(grid.values("lmkd_blocked_steps"))
    n_cols_two = 9
    n_cols_one = 3
    cells_per_round = reason_n * n_cols_two + reason_n * n_cols_two + reason_n * n_cols_one

    # 首轮参照（口径换算 / 对账都在计时外算一次）
    steps_ref = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="steps")
    points_ref = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
    share_ref = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
    share_one_ref = grid.blocked_reason_pivot([MIN_ADJ], metric="share")
    csv_ref = grid.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", fmt="csv")
    assert list(points_ref.keys()) == list(agg.keys()) == list(share_ref.keys())
    for r in agg:
        assert len(points_ref[r]) == n_cols_two
        assert sum(points_ref[r].values()) == agg[r]["points"]
        assert all(type(v) is int for v in points_ref[r].values())
        assert sum(steps_ref[r].values()) == agg[r]["steps"]
    assert sum(sum(cells.values()) for cells in points_ref.values()) == total_points
    _assert_share_invariants(share_ref, steps_ref, n_cols_two)
    steps_one = grid.blocked_reason_pivot([MIN_ADJ], metric="steps")
    _assert_share_invariants(share_one_ref, steps_one, n_cols_one)
    csv_lines = csv_ref.splitlines()
    csv_header = "reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count"
    assert csv_lines[0] == csv_header
    assert len(csv_lines) == 1 + reason_n * n_cols_two
    assert csv_ref.endswith("\n")
    rec_ref = json.loads(grid.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share"))
    assert len(rec_ref) == reason_n * n_cols_two
    assert all(type(r["count"]) is float for r in rec_ref)
    assert list(rec_ref[0].keys()) == ["reason", MIN_ADJ, TIMEOUT, "count"]

    axis_values_snapshot = dict(grid.axis_values)
    axis_names_snapshot = tuple(grid.axis_names)

    start = time.perf_counter()
    calls_total = csv_total = 0
    for _ in range(WHATIF_ROUNDS):
        # 1) 两轴 points（整数）
        points = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
        assert points == points_ref
        assert points is not points_ref
        # 2) 两轴 share（浮点，逐格 round 6）
        share = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
        assert share == share_ref
        assert share is not share_ref
        # 3) 单轴 min_adj share
        share_one = grid.blocked_reason_pivot([MIN_ADJ], metric="share")
        assert share_one == share_one_ref
        # 4) 两轴 share CSV 导出（表头 + reason_n × 9 行，浮点按 str(float)）
        csv_text = grid.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", fmt="csv")
        assert csv_text == csv_ref
        assert csv_text.splitlines()[0] == csv_header
        assert len(csv_text.splitlines()) == 1 + reason_n * n_cols_two
        calls_total += 4
        csv_total += 1

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * WHATIF_ROUNDS == 600
    assert csv_total == WHATIF_ROUNDS == 150
    # 原网格不变
    assert tuple(grid.axis_names) == axis_names_snapshot
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.blocked_reasons() == agg
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (pivots=3, exports=1), cells per round={cells_per_round} "
        f"({reason_n}x{n_cols_two}+{reason_n}x{n_cols_two}+{reason_n}x{n_cols_one}), "
        f"reasons={reason_n} blocked_steps={total_blocked} blocked_points={total_points}"
    )
    check_budget("memcg_global_pivot_metrics_whatif", elapsed, WHATIF_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：25 点放大网格 + 15 点子网格上的 points / share
# ---------------------------------------------------------------------------


def bench_pivot_metrics_scale() -> None:
    """25 点网格 100 轮：每轮 4 次（全网格 share / 全网格 points / 子网格 share / 子网格 share CSV）。"""
    grid = _grid_25()
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    agg = grid.blocked_reasons()
    reason_n = len(agg)
    total_blocked = _blocked_steps_total(agg)
    total_points = sum(entry["points"] for entry in agg.values())

    sub = grid.slice_grid({MIN_ADJ: SCALE_MIN_ADJ_3})
    assert len(sub) == 15
    sub_agg = sub.blocked_reasons()
    sub_reason_n = len(sub_agg)
    sub_total = _blocked_steps_total(sub_agg)
    sub_total_points = sum(entry["points"] for entry in sub_agg.values())

    n_full = reason_n * 25
    n_sub = sub_reason_n * 15
    cells_per_round = n_full + n_full + n_sub

    steps_ref = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="steps")
    points_ref = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
    share_ref = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
    sub_steps_ref = sub.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="steps")
    sub_points_ref = sub.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
    sub_share_ref = sub.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
    sub_csv_ref = sub.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", fmt="csv")
    assert sum(points_ref[r][c] for r in points_ref for c in points_ref[r]) == total_points
    assert sum(sub_points_ref[r][c] for r in sub_points_ref for c in sub_points_ref[r]) == sub_total_points
    _assert_share_invariants(share_ref, steps_ref, 25)
    _assert_share_invariants(sub_share_ref, sub_steps_ref, 15)
    sub_cols = [(m, t) for m in SCALE_MIN_ADJ_3 for t in (0, 250, 500, 750, 1000)]
    assert list(next(iter(sub_share_ref.values())).keys()) == sub_cols
    sub_csv_lines = sub_csv_ref.splitlines()
    assert sub_csv_lines[0] == "reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count"
    assert len(sub_csv_lines) == 1 + n_sub

    start = time.perf_counter()
    calls_total = 0
    for _ in range(SCALE_ROUNDS):
        # 1) 全网格 two-axis share
        share = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
        assert share == share_ref
        assert len(next(iter(share.values()))) == 25
        # 2) 全网格 two-axis points
        points = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="points")
        assert points == points_ref
        assert sum(points[r][c] for r in points for c in points[r]) == total_points
        # 3) 子网格 two-axis share：只含 15 列
        sub_share = sub.blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share")
        assert sub_share == sub_share_ref
        assert list(next(iter(sub_share.values())).keys()) == sub_cols
        # 4) 子网格 share CSV：1 + sub_reason_n × 15 行
        sub_csv = sub.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], metric="share", fmt="csv")
        assert sub_csv == sub_csv_ref
        assert len(sub_csv.splitlines()) == 1 + n_sub
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * SCALE_ROUNDS == 400
    # 原网格 / 子网格不变
    assert len(grid) == 25
    assert grid.blocked_reasons() == agg
    assert len(sub) == 15
    assert sub.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 250, 500, 750, 1000)}
    assert sub.blocked_reasons() == sub_agg
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (pivots=3, exports=1), cells per round={cells_per_round} "
        f"({n_full}+{n_full}+{n_sub}), "
        f"reasons={reason_n} sub_reasons={sub_reason_n} blocked_steps={total_blocked} "
        f"sub_blocked_steps={sub_total} blocked_points={total_points}"
    )
    check_budget("memcg_global_pivot_metrics_scale", elapsed, SCALE_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：DI 3 行代价-收益报告上的 points / share 透视与 share 导出
# ---------------------------------------------------------------------------


def bench_pivot_metrics_report() -> None:
    """DI 3 行报告 120 轮：每轮 4 次（points / share / 报告 share CSV / 子报告 share CSV）。"""
    report = _report_di()
    assert len(report) == 3
    agg = report.blocked_reasons()
    reason_n = len(agg)
    total_blocked = _blocked_steps_total(agg)
    total_points = sum(entry["points"] for entry in agg.values())
    assert list(agg.keys()) == ["kill_timeout"]
    assert agg["kill_timeout"]["steps"] == total_blocked == 5
    assert agg["kill_timeout"]["points"] == total_points == 2

    points_ref = report.blocked_reason_pivot([TIMEOUT], metric="points")
    share_ref = report.blocked_reason_pivot([TIMEOUT], metric="share")
    assert points_ref == {"kill_timeout": {(0,): 0, (1000,): 1, (2000,): 1}}
    assert share_ref == {"kill_timeout": {(0,): 0.0, (1000,): 1.0, (2000,): 1.0}}
    # 与 grid 层同口径
    assert points_ref == report.grid.blocked_reason_pivot([TIMEOUT], metric="points")
    assert share_ref == report.grid.blocked_reason_pivot([TIMEOUT], metric="share")
    assert sum(points_ref["kill_timeout"].values()) == total_points

    csv_ref = report.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv")
    assert csv_ref == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0.0\n"
        "kill_timeout,1000,1.0\n"
        "kill_timeout,2000,1.0\n"
    )
    points_json_ref = report.export_blocked_reason_pivot([TIMEOUT], metric="points")
    points_records = json.loads(points_json_ref)
    assert len(points_records) == reason_n * 3 == 3
    assert [r["count"] for r in points_records] == [0, 1, 1]
    assert all(type(r["count"]) is int for r in points_records)

    sub = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    assert len(sub) == 2
    sub_agg = sub.blocked_reasons()
    sub_total = _blocked_steps_total(sub_agg)
    sub_csv_ref = sub.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv")
    assert sub_csv_ref == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0.0\n"
        "kill_timeout,2000,1.0\n"
    )
    sub_points_ref = sub.blocked_reason_pivot([TIMEOUT], metric="points")
    assert sub_points_ref == {"kill_timeout": {(0,): 0, (2000,): 1}}

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) 报告 points 透视（整数）
        points = report.blocked_reason_pivot([TIMEOUT], metric="points")
        assert points == points_ref
        # 2) 报告 share 透视（浮点）
        share = report.blocked_reason_pivot([TIMEOUT], metric="share")
        assert share == share_ref
        # 3) 报告 share CSV：表头 + 3 行
        csv_text = report.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv")
        assert csv_text == csv_ref
        assert len(csv_text.splitlines()) == 4
        # 4) 子报告 share CSV：表头 + 2 行
        sub_csv = sub.export_blocked_reason_pivot([TIMEOUT], metric="share", fmt="csv")
        assert sub_csv == sub_csv_ref
        assert len(sub_csv.splitlines()) == 3
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 480
    # 原报告 / 子报告不变
    assert len(report.rows) == 3
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert report.blocked_reasons() == agg
    assert len(sub) == 2
    assert sub.blocked_reasons() == sub_agg
    assert sum(points_ref["kill_timeout"].values()) == 2
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (pivots=2, exports=2), rows per round={reason_n * 3} "
        f"(report=3, sub=2), "
        f"reasons={reason_n} sub_reasons={len(sub_agg)} blocked_steps={total_blocked} "
        f"sub_blocked_steps={sub_total} blocked_points={total_points}"
    )
    check_budget("memcg_global_pivot_metrics_report", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_pivot_metrics_whatif()
    bench_pivot_metrics_scale()
    bench_pivot_metrics_report()
    if failures:
        print("BENCH MEMCG_GLOBAL_PIVOT_METRICS FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_PIVOT_METRICS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
