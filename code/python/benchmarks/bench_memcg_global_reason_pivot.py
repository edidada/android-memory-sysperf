#!/usr/bin/env python3
"""`memcg_global_reason_pivot` 的跨点视图阻断原因 × 参数轴透视微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.23 节（7.38，走查 EK ~ EP）：
- memcg_global_reason_pivot_whatif：G3 9 点网格 `link.lmkd.min_adj [800, 850, 900] ×
  link.lmkd.kill_timeout_ms [0, 500, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000；9 点，点序 min_adj 外层 / timeout 内层）；网格只构建一次，计时循环内每轮 4 次
  `blocked_reason_pivot`（min_adj 单轴 3 列 / 两轴 9 列 / 轴序颠倒 9 列 / timeout 单轴 3 列，共 24 列）：
  断言原因键序 == `blocked_reasons()`、列键序 == `axis_values` 展开顺序、各原因列合计 == 该原因 `steps`、
  两轴转置不变量 `p3[r][(t, m)] == p2[r][(m, t)]`、列合计 == 全网格被挡步数
- memcg_global_reason_pivot_scale：25 点放大网格 `link.lmkd.min_adj [800, 825, 850, 875, 900] ×
  link.lmkd.kill_timeout_ms [0, 250, 500, 750, 1000]`（CI 底座，25 点）；网格只构建一次，每轮 4 次
  `blocked_reason_pivot`（min_adj 单轴 5 列 / timeout 单轴 5 列 / 两轴 25 列 / 先 `slice_grid(min_adj=[800, 850, 900])`
  再两轴 15 列，共 50 列）：断言列数、列键序、原因键序 == `blocked_reasons()`、各原因列合计 == 该原因 `steps`、
  子网格透视只含子网格的原因与列（与 `sub.blocked_reasons()` 对账）
- memcg_global_reason_pivot_report：走查 DI 的 3 行代价-收益报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，行序 timeout 0 / 1000 / 2000）；报告只构建一次，每轮 4 次
  `report.blocked_reason_pivot`（timeout 单轴 3 列 / timeout × low 两轴 3 列 / low × protect × timeout 三轴 3 列 /
  `slice_grid(lmkd_kill_timeout_ms=[0, 2000])` 子报告 timeout 单轴 2 列，共 11 列）：断言原因键序、列键序、
  各原因列合计 == `blocked_reasons()` 的 `steps`、子报告只含子网格的列与阻断

只断言结构不变量（原因键序 / 列展开 / 补零 / 合计对账 / 转置 / 原对象不变），不手算模拟数值。

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_reason_pivot.py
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
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 150 轮 × 4 次 blocked_reason_pivot（9 点网格，24 列/轮）
SCALE_BUDGET_MS = 3000.0  # 100 轮 × 4 次 blocked_reason_pivot（25 点网格，50 列/轮）
REPORT_BUDGET_MS = 3000.0  # 120 轮 × 4 次 report.blocked_reason_pivot（3 行报告，11 列/轮）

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
# CI 底座（7.29 走查 CI / 7.33 走查 DF ~ DI / 7.37 走查 ED ~ EJ / 7.38 走查 EK ~ EP）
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
    """G3 网格（走查 ED ~ EH / EK）：min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]，9 点。"""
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
    """放大网格（走查 EE / EF / EL 的规模版）：min_adj 5 档 × kill_timeout_ms 5 档，25 点。"""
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
    """走查 DI / EN：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


# ---------------------------------------------------------------------------
# 第 1 项：G3 9 点网格上的单轴 / 两轴 / 轴序颠倒透视
# ---------------------------------------------------------------------------


def bench_reason_pivot_whatif() -> None:
    """G3 网格 150 轮：每轮 4 次 blocked_reason_pivot，共 24 列（3+9+9+3）。"""
    grid = _grid_9()
    assert len(grid) == 9
    assert grid.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}
    agg = grid.blocked_reasons()
    reasons = list(agg.keys())
    total_blocked = _blocked_steps_total(agg)
    # 行内合计只与点序无关：全网格被挡步数 = 各原因 steps 之和 = 各点 lmkd_blocked_steps 之和
    assert total_blocked == sum(grid.values("lmkd_blocked_steps"))
    point_counts = [dict(p.lmkd_blocked_reason_counts) for p in grid.points]
    axis_values_snapshot = dict(grid.axis_values)
    axis_names_snapshot = tuple(grid.axis_names)

    start = time.perf_counter()
    calls_total = cols_total = 0
    for _ in range(WHATIF_ROUNDS):
        # 1) min_adj 单轴 3 列：键序 = axis_values 顺序，原因键序 == blocked_reasons()，列合计对账
        p1 = grid.blocked_reason_pivot([MIN_ADJ])
        assert list(p1.keys()) == reasons
        for reason, cells in p1.items():
            assert list(cells.keys()) == [(800,), (850,), (900,)]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 2) 两轴 9 列：列序 = product(min_adj 外层, timeout 内层)
        p2 = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT])
        assert list(p2.keys()) == reasons
        expected_cols = [
            (m, t) for m in (800, 850, 900) for t in (0, 500, 1000)
        ]
        for reason, cells in p2.items():
            assert list(cells.keys()) == expected_cols
            assert sum(cells.values()) == agg[reason]["steps"]

        # 3) 轴序颠倒 9 列：转置不变量 p3[r][(t, m)] == p2[r][(m, t)]，列合计仍 == blocked_reasons
        p3 = grid.blocked_reason_pivot([TIMEOUT, MIN_ADJ])
        assert list(p3.keys()) == reasons
        for reason in reasons:
            assert len(p3[reason]) == 9
            assert sum(p3[reason].values()) == agg[reason]["steps"]
            for (m, t), value in p2[reason].items():
                assert p3[reason][(t, m)] == value

        # 4) timeout 单轴 3 列
        p4 = grid.blocked_reason_pivot([TIMEOUT])
        assert list(p4.keys()) == reasons
        for reason, cells in p4.items():
            assert list(cells.keys()) == [(0,), (500,), (1000,)]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 列合计（原因合计）== 全网格被挡步数
        col_sum: dict[tuple, int] = {}
        for cells in p2.values():
            for col, value in cells.items():
                col_sum[col] = col_sum.get(col, 0) + value
        assert sum(col_sum.values()) == total_blocked
        assert sum(sum(c.values()) for c in p1.values()) == total_blocked

        calls_total += 4
        cols_total += 3 + 9 + 9 + 3

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * WHATIF_ROUNDS == 600
    assert cols_total == 24 * WHATIF_ROUNDS == 3600
    # 原网格不变
    assert tuple(grid.axis_names) == axis_names_snapshot
    assert dict(grid.axis_values) == axis_values_snapshot
    assert [dict(p.lmkd_blocked_reason_counts) for p in grid.points] == point_counts
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"pivots per round=4 columns per round=24 (3+9+9+3), "
        f"reasons={len(reasons)} blocked_steps={total_blocked}"
    )
    check_budget("memcg_global_reason_pivot_whatif", elapsed, WHATIF_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：25 点放大网格 + slice_grid 子网格上的透视
# ---------------------------------------------------------------------------


def bench_reason_pivot_scale() -> None:
    """25 点网格 100 轮：每轮 4 次 blocked_reason_pivot，共 50 列（5+5+25+15）。"""
    grid = _grid_25()
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    agg = grid.blocked_reasons()
    reasons = list(agg.keys())
    total_blocked = _blocked_steps_total(agg)
    assert total_blocked == sum(grid.values("lmkd_blocked_steps"))

    start = time.perf_counter()
    calls_total = cols_total = 0
    sub_reason_sets: list[tuple[str, ...]] = []
    for _ in range(SCALE_ROUNDS):
        # 1) min_adj 单轴 5 列
        p1 = grid.blocked_reason_pivot([MIN_ADJ])
        assert list(p1.keys()) == reasons
        for reason, cells in p1.items():
            assert list(cells.keys()) == [(800,), (825,), (850,), (875,), (900,)]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 2) timeout 单轴 5 列
        p2 = grid.blocked_reason_pivot([TIMEOUT])
        assert list(p2.keys()) == reasons
        for reason, cells in p2.items():
            assert list(cells.keys()) == [(0,), (250,), (500,), (750,), (1000,)]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 3) 两轴 25 列（min_adj 外层 5 × timeout 内层 5）
        p3 = grid.blocked_reason_pivot([MIN_ADJ, TIMEOUT])
        assert list(p3.keys()) == reasons
        for reason, cells in p3.items():
            assert len(cells) == 25
            assert sum(cells.values()) == agg[reason]["steps"]

        # 4) 先 slice_grid(min_adj 3 档) 再两轴透视：15 列，只含子网格的原因与阻断
        sub = grid.slice_grid({MIN_ADJ: SCALE_MIN_ADJ_3})
        assert len(sub) == 15
        sub_agg = sub.blocked_reasons()
        sub_reasons = list(sub_agg.keys())
        sub_reason_sets.append(tuple(sub_reasons))
        p4 = sub.blocked_reason_pivot([MIN_ADJ, TIMEOUT])
        assert list(p4.keys()) == sub_reasons
        assert [r for r in p4 if r in reasons] == sub_reasons  # 子网格原因 ⊆ 全网格原因（同序子集）
        for reason, cells in p4.items():
            assert len(cells) == 15
            assert list(cells.keys()) == [
                (m, t) for m in (800, 850, 900) for t in (0, 250, 500, 750, 1000)
            ]
            assert sum(cells.values()) == sub_agg[reason]["steps"]

        # 全网格列合计 == 全网格被挡步数；子网格列合计 == 子网格被挡步数
        assert sum(sum(c.values()) for c in p3.values()) == total_blocked
        sub_total = sum(sub.values("lmkd_blocked_steps"))
        assert sum(sum(c.values()) for c in p4.values()) == sub_total
        assert sum(entry["steps"] for entry in sub_agg.values()) == sub_total

        calls_total += 4
        cols_total += 5 + 5 + 25 + 15

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * SCALE_ROUNDS == 400
    assert cols_total == 50 * SCALE_ROUNDS == 5000
    assert len(set(sub_reason_sets)) == 1  # 子网格原因集合在每轮都相同
    # 原网格不变
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"pivots per round=4 columns per round=50 (5+5+25+15), "
        f"reasons={len(reasons)} sub_reasons={len(sub_reason_sets[0])} blocked_steps={total_blocked}"
    )
    check_budget("memcg_global_reason_pivot_scale", elapsed, SCALE_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：DI 3 行代价-收益报告上的阻断原因透视
# ---------------------------------------------------------------------------


def bench_reason_pivot_report() -> None:
    """DI 3 行报告 120 轮：每轮 4 次 report.blocked_reason_pivot，共 11 列（3+3+3+2）。"""
    report = _report_di()
    assert len(report) == 3
    agg = report.blocked_reasons()
    reasons = list(agg.keys())
    total_blocked = _blocked_steps_total(agg)

    start = time.perf_counter()
    calls_total = cols_total = 0
    sub_reason_sets: list[tuple[str, ...]] = []
    for _ in range(REPORT_ROUNDS):
        # 1) timeout 单轴 3 列
        r1 = report.blocked_reason_pivot([TIMEOUT])
        assert list(r1.keys()) == reasons
        for reason, cells in r1.items():
            assert list(cells.keys()) == [(0,), (1000,), (2000,)]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 2) timeout × low 两轴 3 列（timeout 外层）
        r2 = report.blocked_reason_pivot([TIMEOUT, LOW])
        assert list(r2.keys()) == reasons
        for reason, cells in r2.items():
            assert list(cells.keys()) == [(0, 500), (1000, 500), (2000, 500)]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 3) low × protect × timeout 三轴 3 列
        r3 = report.blocked_reason_pivot([LOW, PROTECT, TIMEOUT])
        assert list(r3.keys()) == reasons
        for reason, cells in r3.items():
            assert list(cells.keys()) == [
                (500, True, 0),
                (500, True, 1000),
                (500, True, 2000),
            ]
            assert sum(cells.values()) == agg[reason]["steps"]

        # 4) slice_grid 子报告：timeout 保留 0 / 2000 → 2 列，只含子网格的原因与阻断
        sub = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
        assert len(sub) == 2
        sub_agg = sub.blocked_reasons()
        sub_reasons = list(sub_agg.keys())
        sub_reason_sets.append(tuple(sub_reasons))
        r4 = sub.blocked_reason_pivot([TIMEOUT])
        assert list(r4.keys()) == sub_reasons
        for reason, cells in r4.items():
            assert list(cells.keys()) == [(0,), (2000,)]
            assert sum(cells.values()) == sub_agg[reason]["steps"]

        # 列合计 == 被挡步数
        assert sum(sum(c.values()) for c in r3.values()) == total_blocked
        sub_total = sum(entry["steps"] for entry in sub_agg.values())
        assert sum(sum(c.values()) for c in r4.values()) == sub_total

        calls_total += 4
        cols_total += 3 + 3 + 3 + 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 480
    assert cols_total == 11 * REPORT_ROUNDS == 1320
    assert len(set(sub_reason_sets)) == 1
    # 原报告不变
    assert len(report.rows) == 3
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert report.blocked_reasons() == agg
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"pivots per round=4 columns per round=11 (3+3+3+2), "
        f"reasons={len(reasons)} sub_reasons={len(sub_reason_sets[0])} blocked_steps={total_blocked}"
    )
    check_budget("memcg_global_reason_pivot_report", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_reason_pivot_whatif()
    bench_reason_pivot_scale()
    bench_reason_pivot_report()
    if failures:
        print("BENCH MEMCG_GLOBAL_REASON_PIVOT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_REASON_PIVOT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
