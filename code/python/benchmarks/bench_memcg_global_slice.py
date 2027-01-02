#!/usr/bin/env python3
"""`memcg_global_slice` 的跨点网格区间 / 多取值切片微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.22 节（7.37，走查 ED ~ EJ）：
- memcg_global_slice_whatif_multi：G3 网格 `link.lmkd.min_adj [800, 850, 900] × link.lmkd.kill_timeout_ms
  [0, 500, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、zram 上限 0 / ratio 2.0、
  link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、3 步 ts 0 / 500 / 1000；
  9 点，点序 min_adj 外层 / timeout 内层）；网格只构建一次，计时循环内每轮 12 次 `slice_grid`（共 49 个保留下来的点）：
  多取值 list / set / 两轴 / 重复元素 / 单值 / 单轴 / kwargs 覆盖 / 标量 × 多取值 / 两轴多取值 / 两层链式；
  只断言结构不变量（点数、首末点参数、收窄取值、点对象身份、与 subset 等价、原网格不变），不手算模拟数值
- memcg_global_slice_window_scale：25 点放大网格 `link.lmkd.min_adj [800, 825, 850, 875, 900] ×
  link.lmkd.kill_timeout_ms [0, 250, 500, 750, 1000]`（CI 底座，同上，25 点）；网格只构建一次，每轮 14 次
  `slice_grid`（共 165 个保留下来的点）+ 1 次 `subset` 等价核对：AxisWindow 两端闭 / 单边 / 开界组合 / 空档边界 /
  闭点区间 / 浮点边界、range 正步长 / 半开 / 负步长、两轴 AND、两层链式、单值 == subset
- memcg_global_slice_report：走查 DI 的 3 行代价-收益报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，行序 timeout 0 / 1000 / 2000）；报告只构建一次，每轮 12 次
  `report.slice_grid`（共 22 行）：列表多取值 / 关键字 + AxisWindow / range / 三字段 AND / 单值 / 单字段窗口 /
  重复元素 / set / 左闭右开窗口（只留 timeout 0）/ 子报告再切片 / 子报告窗口；断言行数、行对象身份
  （`is report.rows[i]`）、收窄轴元组与 `grid.axis_values`

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_slice.py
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
from sysperf.memcg_global_slice import AxisWindow  # noqa: E402
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 200 轮 × 12 次 slice_grid（9 点网格，49 个保留点/轮）
WINDOW_BUDGET_MS = 3000.0  # 100 轮 × 14 次 slice_grid（25 点网格，165 个保留点/轮）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 12 次 report.slice_grid（3 行报告，22 行/轮）

WHATIF_ROUNDS = 200
WINDOW_ROUNDS = 100
REPORT_ROUNDS = 150

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"

WHATIF_TITLE = "min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000] (9-point G3 grid)"
WINDOW_TITLE = "min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000] (25-point grid)"
REPORT_TITLE = "low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000] (DI 3-row report)"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.33 走查 DF ~ DI / 7.36 走查 DX ~ EC / 7.37 走查 ED ~ EJ）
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
    """G3 网格（走查 ED ~ EH）：min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]，9 点。"""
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
    """放大网格（走查 EE / EF 的规模版）：min_adj 5 档 × kill_timeout_ms 5 档，25 点。"""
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
    """走查 DI / EJ：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


def _params(result):
    return [dict(p.params) for p in result.points]


# ---------------------------------------------------------------------------
# 第 1 项：G3 9 点网格上的多取值 / 两轴 / 链式切片
# ---------------------------------------------------------------------------


def bench_slice_whatif_multi() -> None:
    """G3 网格 200 轮：每轮 12 次 slice_grid，共保留 49 个点（6+6+4+6+3+6+3+3+2+4+4+2）。"""
    grid = _grid_9()
    assert len(grid) == 9
    all_values = {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}
    point_ids = {id(p) for p in grid.points}
    assert grid.axis_values == all_values

    start = time.perf_counter()
    slices_total = kept_total = 0
    for _ in range(WHATIF_ROUNDS):
        # 1) list [900, 800]：保留点按原网格顺序，收窄按原 axis_values 顺序
        s1 = grid.slice_grid({MIN_ADJ: [900, 800]})
        assert len(s1) == 6
        assert s1.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500, 1000)}
        assert _params(s1)[0] == {MIN_ADJ: 800, TIMEOUT: 0}
        assert _params(s1)[-1] == {MIN_ADJ: 900, TIMEOUT: 1000}
        assert all(id(p) in point_ids for p in s1.points)

        # 2) set（** 关键字展开轴名）
        s2 = grid.slice_grid(**{MIN_ADJ: {800, 850}})
        assert len(s2) == 6
        assert s2.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 500, 1000)}

        # 3) 两轴 tuple 多取值 AND
        s3 = grid.slice_grid({MIN_ADJ: (800, 900), TIMEOUT: (0, 1000)})
        assert len(s3) == 4
        assert s3.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 1000)}
        assert _params(s3) == [
            {MIN_ADJ: 800, TIMEOUT: 0},
            {MIN_ADJ: 800, TIMEOUT: 1000},
            {MIN_ADJ: 900, TIMEOUT: 0},
            {MIN_ADJ: 900, TIMEOUT: 1000},
        ]

        # 4) 重复元素不重复留点
        s4 = grid.slice_grid({MIN_ADJ: [800, 800, 850]})
        assert len(s4) == 6
        assert s4.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 500, 1000)}

        # 5) 单值标量：轴取值只剩选中那一档
        s5 = grid.slice_grid({MIN_ADJ: 850})
        assert len(s5) == 3
        assert s5.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 500, 1000)}

        # 6) 另一轴多取值 list
        s6 = grid.slice_grid({TIMEOUT: [0, 1000]})
        assert len(s6) == 6
        assert s6.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 1000)}

        # 7) 另一轴 tuple 单值：整轴只剩一个取值
        s7 = grid.slice_grid({TIMEOUT: (500,)})
        assert len(s7) == 3
        assert s7.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (500,)}

        # 8) criteria + kwargs：关键字覆盖同名轴
        s8 = grid.slice_grid({MIN_ADJ: [800, 900]}, **{MIN_ADJ: 850})
        assert len(s8) == 3
        assert s8.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 500, 1000)}

        # 9) 标量 × 多取值
        s9 = grid.slice_grid({MIN_ADJ: [850, 900], TIMEOUT: 500})
        assert len(s9) == 2
        assert _params(s9) == [{MIN_ADJ: 850, TIMEOUT: 500}, {MIN_ADJ: 900, TIMEOUT: 500}]
        assert s9.axis_values == {MIN_ADJ: (850, 900), TIMEOUT: (500,)}

        # 10) 两轴多取值：收窄到 2 × 2
        s10 = grid.slice_grid({MIN_ADJ: [800, 900], TIMEOUT: (500, 1000)})
        assert len(s10) == 4
        assert s10.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (500, 1000)}

        # 11) 链式：在 s1 上切 timeout [0, 500]
        s11 = s1.slice_grid({TIMEOUT: [0, 500]})
        assert len(s11) == 4
        assert s11.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (0, 500)}

        # 12) 三层：在 s11 上切 timeout 500
        s12 = s11.slice_grid({TIMEOUT: 500})
        assert len(s12) == 2
        assert _params(s12) == [{MIN_ADJ: 800, TIMEOUT: 500}, {MIN_ADJ: 900, TIMEOUT: 500}]
        assert s12.axis_values == {MIN_ADJ: (800, 900), TIMEOUT: (500,)}
        assert s12.points[0] is grid.find({MIN_ADJ: 800, TIMEOUT: 500})

        slices_total += 12
        kept_total += 6 + 6 + 4 + 6 + 3 + 6 + 3 + 3 + 2 + 4 + 4 + 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert slices_total == 12 * WHATIF_ROUNDS == 2400
    assert kept_total == 49 * WHATIF_ROUNDS == 9800
    # 原网格不变
    assert len(grid) == 9 and grid.axis_values == all_values
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"slices per round=12 kept points per round=49 (6+6+4+6+3+6+3+3+2+4+4+2)"
    )
    check_budget("memcg_global_slice_whatif_multi", elapsed, WHATIF_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：25 点放大网格上的 AxisWindow / range 区间切片
# ---------------------------------------------------------------------------


def bench_slice_window_scale() -> None:
    """25 点网格 100 轮：每轮 14 次 slice_grid（共保留 165 个点）+ 1 次 subset 等价核对。"""
    grid = _grid_25()
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    all_timeout = (0, 250, 500, 750, 1000)

    start = time.perf_counter()
    slices_total = kept_total = 0
    for _ in range(WINDOW_ROUNDS):
        # 1) 两端闭：825 <= min_adj <= 875 → 825 / 850 / 875
        w1 = grid.slice_grid({MIN_ADJ: AxisWindow(825, 875)})
        assert len(w1) == 15
        assert w1.axis_values == {MIN_ADJ: (825, 850, 875), TIMEOUT: all_timeout}

        # 2) 单边下界：min_adj >= 875
        w2 = grid.slice_grid({MIN_ADJ: AxisWindow(lo=875)})
        assert len(w2) == 10
        assert w2.axis_values == {MIN_ADJ: (875, 900), TIMEOUT: all_timeout}

        # 3) 左开右闭：850 < min_adj <= 900
        w3 = grid.slice_grid({MIN_ADJ: AxisWindow(lo=850, hi=900, lo_inclusive=False)})
        assert len(w3) == 10
        assert w3.axis_values == {MIN_ADJ: (875, 900), TIMEOUT: all_timeout}

        # 4) 两端开：825 < min_adj < 875 → 只有 850
        w4 = grid.slice_grid(
            {MIN_ADJ: AxisWindow(lo=825, hi=875, lo_inclusive=False, hi_inclusive=False)}
        )
        assert len(w4) == 5
        assert w4.axis_values == {MIN_ADJ: (850,), TIMEOUT: all_timeout}

        # 5) range 正步长：range(825, 876, 25) → 825 / 850 / 875
        w5 = grid.slice_grid({MIN_ADJ: range(825, 876, 25)})
        assert len(w5) == 15
        assert w5.axis_values == {MIN_ADJ: (825, 850, 875), TIMEOUT: all_timeout}

        # 6) range 半开：timeout range(0, 1000) → 0 / 250 / 500 / 750（不含 1000）
        w6 = grid.slice_grid({TIMEOUT: range(0, 1000)})
        assert len(w6) == 20
        assert w6.axis_values == {
            MIN_ADJ: (800, 825, 850, 875, 900),
            TIMEOUT: (0, 250, 500, 750),
        }

        # 7) range 负步长：range(1000, 0, -250) → 1000 / 750 / 500 / 250（收窄仍按原轴序）
        w7 = grid.slice_grid({TIMEOUT: range(1000, 0, -250)})
        assert len(w7) == 20
        assert w7.axis_values == {
            MIN_ADJ: (800, 825, 850, 875, 900),
            TIMEOUT: (250, 500, 750, 1000),
        }

        # 8) 两轴 AND：min_adj >= 850 × timeout <= 500 → 3 × 3
        w8 = grid.slice_grid({MIN_ADJ: AxisWindow(lo=850), TIMEOUT: AxisWindow(hi=500)})
        assert len(w8) == 9
        assert w8.axis_values == {MIN_ADJ: (850, 875, 900), TIMEOUT: (0, 250, 500)}

        # 9) 浮点边界：849.5 <= min_adj <= 875.5 → 850 / 875
        w9 = grid.slice_grid({MIN_ADJ: AxisWindow(849.5, 875.5)})
        assert len(w9) == 10
        assert w9.axis_values == {MIN_ADJ: (850, 875), TIMEOUT: all_timeout}

        # 10) 闭点区间：min_adj == 850
        w10 = grid.slice_grid({MIN_ADJ: AxisWindow(850, 850)})
        assert len(w10) == 5
        assert w10.axis_values == {MIN_ADJ: (850,), TIMEOUT: all_timeout}

        # 11) 链式：min_adj 825~900 → timeout [250, 750] → min_adj >= 850
        wa = grid.slice_grid({MIN_ADJ: AxisWindow(825, 900)})
        assert len(wa) == 20
        assert wa.axis_values == {MIN_ADJ: (825, 850, 875, 900), TIMEOUT: all_timeout}
        wb = wa.slice_grid({TIMEOUT: range(250, 751, 250)})
        assert len(wb) == 12
        assert wb.axis_values == {MIN_ADJ: (825, 850, 875, 900), TIMEOUT: (250, 500, 750)}
        wc = wb.slice_grid({MIN_ADJ: AxisWindow(lo=850)})
        assert len(wc) == 9
        assert wc.axis_values == {MIN_ADJ: (850, 875, 900), TIMEOUT: (250, 500, 750)}

        # 12) 单值标量切片 == subset（轴取值 / 保留点逐一相同）
        eq = grid.slice_grid({MIN_ADJ: 850})
        sub = grid.subset({MIN_ADJ: 850})
        assert len(eq) == 5
        assert eq.axis_values == sub.axis_values
        assert all(a is b for a, b in zip(eq.points, sub.points))

        slices_total += 14
        kept_total += 15 + 10 + 10 + 5 + 15 + 20 + 20 + 9 + 10 + 5 + 20 + 12 + 9 + 5

    elapsed = (time.perf_counter() - start) * 1000.0
    assert slices_total == 14 * WINDOW_ROUNDS == 1400
    assert kept_total == 165 * WINDOW_ROUNDS == 16500
    assert len(grid) == 25
    detail = (
        f"{WINDOW_ROUNDS} iterations × {WINDOW_TITLE}, "
        f"avg {elapsed / WINDOW_ROUNDS:.4f} ms/round; "
        f"slices per round=14 kept points per round=165 (15+10+10+5+15+20+20+9+10+5+20+12+9+5) "
        f"+ 1 subset equivalence check"
    )
    check_budget("memcg_global_slice_window_scale", elapsed, WINDOW_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：DI 3 行代价-收益报告上的多取值 / 区间 / 链式切片
# ---------------------------------------------------------------------------


def bench_slice_report() -> None:
    """DI 3 行报告 150 轮：每轮 12 次 report.slice_grid，共保留 22 行。"""
    report = _report_di()
    assert len(report.rows) == 3
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    r0, r1, r2 = report.rows

    start = time.perf_counter()
    slices_total = rows_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) 列表多取值 [0, 2000]：留第 1 / 第 3 行
        s1 = report.slice_grid({"lmkd_kill_timeout_ms": [0, 2000]})
        assert len(s1) == 2
        assert s1.rows[0] is r0 and s1.rows[1] is r2
        assert s1.lmkd_kill_timeout_ms == (0, 2000)
        assert s1.grid.axis_values[TIMEOUT] == (0, 2000)

        # 2) 关键字 + AxisWindow：timeout >= 1000 → 1000 / 2000
        s2 = report.slice_grid(lmkd_kill_timeout_ms=AxisWindow(lo=1000))
        assert s2.rows == (r1, r2)
        assert s2.lmkd_kill_timeout_ms == (1000, 2000)

        # 3) range(0, 1001, 1000) → 0 / 1000
        s3 = report.slice_grid({"lmkd_kill_timeout_ms": range(0, 1001, 1000)})
        assert s3.rows == (r0, r1)
        assert s3.lmkd_kill_timeout_ms == (0, 1000)

        # 4) 三字段 AND：low_kb [500] × protect_low (True,) × timeout [0, 2000]
        s4 = report.slice_grid(
            {"low_kb": [500], "protect_low": (True,), "lmkd_kill_timeout_ms": [0, 2000]}
        )
        assert len(s4) == 2
        assert s4.rows[0] is r0 and s4.rows[1] is r2
        assert s4.low_kb == (500,) and s4.protect_low == (True,)
        assert s4.lmkd_kill_timeout_ms == (0, 2000)

        # 5) 单值标量：只留 timeout 1000 那一行，轴收窄成单档
        s5 = report.slice_grid({"lmkd_kill_timeout_ms": 1000})
        assert len(s5) == 1 and s5.rows[0] is r1
        assert s5.lmkd_kill_timeout_ms == (1000,)
        assert s5.low_kb == (500,) and s5.protect_low == (True,)

        # 6) 单字段窗口：low_kb <= 600 → 三行全留
        s6 = report.slice_grid({"low_kb": AxisWindow(hi=600)})
        assert len(s6) == 3
        assert s6.rows == (r0, r1, r2)
        assert s6.low_kb == (500,) and s6.lmkd_kill_timeout_ms == (0, 1000, 2000)

        # 7) 区间 + 多取值 + 多取值 AND
        s7 = report.slice_grid(
            {
                "low_kb": AxisWindow(lo=400, hi=600),
                "protect_low": [True],
                "lmkd_kill_timeout_ms": [0, 2000],
            }
        )
        assert len(s7) == 2
        assert s7.rows[0] is r0 and s7.rows[1] is r2

        # 8) 重复元素去重：[2000, 0, 2000] → 收窄按原行序 (0, 2000)
        s8 = report.slice_grid({"lmkd_kill_timeout_ms": [2000, 0, 2000]})
        assert len(s8) == 2
        assert s8.rows[0] is r0 and s8.rows[1] is r2
        assert s8.lmkd_kill_timeout_ms == (0, 2000)

        # 9) set 多取值：{0, 1000}
        s9 = report.slice_grid(lmkd_kill_timeout_ms={0, 1000})
        assert len(s9) == 2
        assert s9.rows == (r0, r1)
        assert s9.lmkd_kill_timeout_ms == (0, 1000)

        # 10) 左闭右开窗口：[0, 1000) → 只有 timeout 0
        s10 = report.slice_grid(
            {"lmkd_kill_timeout_ms": AxisWindow(lo=0, hi=1000, hi_inclusive=False)}
        )
        assert len(s10) == 1 and s10.rows[0] is r0
        assert s10.lmkd_kill_timeout_ms == (0,)

        # 11) 子报告再切片：s5（timeout 1000）上切 protect_low [True]
        s11 = s5.slice_grid({"protect_low": [True]})
        assert len(s11) == 1 and s11.rows[0] is r1
        assert s11.lmkd_kill_timeout_ms == (1000,)
        assert s11.grid.axis_values[TIMEOUT] == (1000,)

        # 12) 子报告窗口：s1（timeout 0/2000）上切 low_kb >= 500
        s12 = s1.slice_grid({"low_kb": AxisWindow(lo=500)})
        assert len(s12) == 2
        assert s12.rows[0] is r0 and s12.rows[1] is r2
        assert s12.lmkd_kill_timeout_ms == (0, 2000)

        slices_total += 12
        rows_total += 2 + 2 + 2 + 2 + 1 + 3 + 2 + 2 + 2 + 1 + 1 + 2

    elapsed = (time.perf_counter() - start) * 1000.0
    assert slices_total == 12 * REPORT_ROUNDS == 1800
    assert rows_total == 22 * REPORT_ROUNDS == 3300
    # 原报告不变
    assert len(report.rows) == 3
    assert report.rows == (r0, r1, r2)
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"slices per round=12 rows per round=22 (2+2+2+2+1+3+2+2+2+1+1+2)"
    )
    check_budget("memcg_global_slice_cost_benefit", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_slice_whatif_multi()
    bench_slice_window_scale()
    bench_slice_report()
    if failures:
        print("BENCH MEMCG_GLOBAL_SLICE FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_SLICE ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
