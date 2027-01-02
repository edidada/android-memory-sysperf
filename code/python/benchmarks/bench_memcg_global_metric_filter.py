#!/usr/bin/env python3
"""`memcg_global_filter` 的跨点网格派生指标过滤（7.41）微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.26 节（7.41，走查 FE ~ FJ）：
- memcg_global_metric_filter_whatif：CP 2×2 网格 `link.lmkd.min_adj [800, 850] ×
  link.lmkd.kill_timeout_ms [0, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000；4 点，`lmkd_kills [2, 2, 1, 1]` / `lmkd_blocked_steps [0, 2, 3, 3]` /
  `first_under_min_step [None, 1, 1, 1]`）；网格只构建一次，计时循环内每轮 4 次调用：
  `filter_grid(MetricWhere("lmkd_kills", ">=", 1))`（全保留 4 点）/ `filter_grid([kills == 2,
  blocked_steps >= 2])`（仅 (800, 1000) 1 点）/ `filter_grid(blocked_steps >= 2, **{min_adj: 850})`
  （轴条件 + 指标条件 → (850, 0) / (850, 1000) 2 点，axis_values 收窄）/ `filter_grid(first_under_min_step != None)`
  （3 点）：断言点对象逐 id 复用保序、axis_values 与参照一致、每次返回新对象、原网格不变
- memcg_global_metric_filter_scale：25 点放大网格 `link.lmkd.min_adj [800, 825, 850, 875, 900] ×
  link.lmkd.kill_timeout_ms [0, 250, 500, 750, 1000]`（CI 底座，25 点）：每轮 4 次调用（全网格
  `lmkd_kills >= 0` 25 点 / 全网格 `lmkd_blocked_steps >= 0` 25 点 / `no_victim >= 0` 与 `kill_timeout >= 0` 双条件 25 点 /
  带轴条件 `**{kill_timeout_ms: 1000}` 的 `blocked_steps >= 0` 5 点）：断言点数、点 id 序列、axis_values 收窄
  （轴条件收窄到 `(1000,)`，其余保持原 25 点轴序）、原网格不变；只断言结构不变量，不手算 25 点模拟数值
- memcg_global_metric_filter_report：走查 DI 的 3 行代价-收益报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，`lmkd_kills [2, 2, 1]` / `lmkd_blocked_steps [0, 2, 3]`）：
  每轮 4 次调用（`kills >= 2` → timeout (0, 1000) 2 行 / `blocked_steps >= 2` → timeout (1000, 2000) 2 行 /
  `criteria={"lmkd_kill_timeout_ms": [0, 1000]}` + `kills >= 2` → 2 行 / 链式 `kills >= 2` 再 `blocked_steps >= 1`
  → timeout (1000,) 1 行）：断言行对象逐 id 复用、grid 点与行 1:1、轴元组属性收窄、每次返回新报告、原报告不变

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_metric_filter.py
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
from sysperf.memcg_global_filter import MetricWhere  # noqa: E402
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_grid（CP 4 点网格）
SCALE_BUDGET_MS = 3000.0  # 120 轮 × 4 次 filter_grid（25 点网格 / 5 点轴条件子网格）
REPORT_BUDGET_MS = 3000.0  # 150 轮 × 4 次 report.filter_grid（DI 3 行报告）

WHATIF_ROUNDS = 300
SCALE_ROUNDS = 120
REPORT_ROUNDS = 150

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"
PROTECT = "link.protect_low"

WHATIF_TITLE = "min_adj [800, 850] × kill_timeout_ms [0, 1000] (4-point CP grid)"
SCALE_TITLE = "min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000] (25-point grid)"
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
# CI 底座（7.29 走查 CI / 7.38 ~ 7.40 透视基准 / 7.41 过滤基准）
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


def _grid_cp():
    """CP 2×2 网格（7.41 走查 FE / FF / FG / FJ）：min_adj [800, 850] × kill_timeout_ms [0, 1000]，4 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members(),
        _ci_steps(),
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _grid_25():
    """放大网格（7.40 / 7.41 规模版）：min_adj 5 档 × kill_timeout_ms 5 档，25 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members(),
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
    """DI 报告（7.41 走查 FI）：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000]，3 行。"""
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members(),
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_timeout_ms=(0, 1000, 2000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _point_ids(res) -> tuple[int, ...]:
    return tuple(id(p) for p in res.points)


def _row_ids(rep) -> tuple[int, ...]:
    return tuple(id(r) for r in rep.rows)


# ---------------------------------------------------------------------------
# 第 1 项：CP 4 点网格上的派生指标过滤（全保留 / 多条件 / 轴条件 + 指标 / 派生 None）
# ---------------------------------------------------------------------------


def bench_metric_filter_whatif() -> None:
    """CP 网格 300 轮：每轮 4 次 filter_grid（kills>=1 全保留 / 多条件 1 点 / 轴+指标 2 点 / first_under_min_step!=None 3 点）。"""
    grid = _grid_cp()
    assert len(grid) == 4
    assert grid.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert grid.values("lmkd_kills") == [2, 2, 1, 1]
    assert grid.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert grid.values("first_under_min_step") == [None, 1, 1, 1]

    # 首轮参照（计时外算一次；点不可变，之后每轮按 id 对账对象复用）
    all_ref = grid.filter_grid(MetricWhere("lmkd_kills", ">=", 1))
    multi_ref = grid.filter_grid(
        [MetricWhere("lmkd_kills", "==", 2), ("lmkd_blocked_steps", ">=", 2)]
    )
    axis_ref = grid.filter_grid(
        MetricWhere("lmkd_blocked_steps", ">=", 2), **{MIN_ADJ: 850}
    )
    none_ref = grid.filter_grid(MetricWhere("first_under_min_step", "!=", None))

    assert len(all_ref) == 4
    assert all_ref.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}
    assert _point_ids(all_ref) == _point_ids(grid)

    assert len(multi_ref) == 1
    assert _point_ids(multi_ref) == (id(grid.points[1]),)
    assert multi_ref.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1000,)}
    assert multi_ref.values("lmkd_kills") == [2]

    assert len(axis_ref) == 2
    assert _point_ids(axis_ref) == (id(grid.points[2]), id(grid.points[3]))
    assert axis_ref.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert axis_ref.values("lmkd_blocked_steps") == [3, 3]

    assert len(none_ref) == 3
    assert _point_ids(none_ref) == (
        id(grid.points[1]),
        id(grid.points[2]),
        id(grid.points[3]),
    )
    assert none_ref.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1000)}

    all_ids = _point_ids(all_ref)
    multi_ids = _point_ids(multi_ref)
    axis_ids = _point_ids(axis_ref)
    none_ids = _point_ids(none_ref)
    axis_names_snapshot = tuple(grid.axis_names)
    axis_values_snapshot = dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(WHATIF_ROUNDS):
        # 1) 单条件全保留（4 点）
        res = grid.filter_grid(MetricWhere("lmkd_kills", ">=", 1))
        assert res is not all_ref
        assert _point_ids(res) == all_ids
        assert res.axis_values == axis_values_snapshot
        # 2) 多条件 AND 混写（1 点）
        res = grid.filter_grid(
            [MetricWhere("lmkd_kills", "==", 2), ("lmkd_blocked_steps", ">=", 2)]
        )
        assert res is not multi_ref
        assert _point_ids(res) == multi_ids
        assert len(res) == 1
        # 3) 轴条件（关键字）+ 指标条件（2 点子网格）
        res = grid.filter_grid(
            MetricWhere("lmkd_blocked_steps", ">=", 2), **{MIN_ADJ: 850}
        )
        assert res is not axis_ref
        assert _point_ids(res) == axis_ids
        assert res.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
        # 4) 派生指标 first_under_min_step != None（3 点）
        res = grid.filter_grid(MetricWhere("first_under_min_step", "!=", None))
        assert res is not none_ref
        assert _point_ids(res) == none_ids
        assert len(res) == 3
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * WHATIF_ROUNDS == 1200
    # 原网格不变
    assert tuple(grid.axis_names) == axis_names_snapshot
    assert dict(grid.axis_values) == axis_values_snapshot
    assert len(grid) == 4
    assert grid.values("lmkd_kills") == [2, 2, 1, 1]
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filters=4), kept points per round=4+1+2+3=10, "
        f"points=4 axis_values={dict(grid.axis_values)}"
    )
    check_budget("memcg_global_metric_filter_whatif", elapsed, WHATIF_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：25 点放大网格上的过滤 + 轴条件子网格（只断言结构不变量）
# ---------------------------------------------------------------------------


def bench_metric_filter_scale() -> None:
    """25 点网格 120 轮：每轮 4 次 filter_grid（全网格 kills>=0 / 全网格 blocked>=0 / 双条件 25 点 / 轴条件 timeout=1000 5 点）。"""
    grid = _grid_25()
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    assert all(k >= 0 for k in grid.values("lmkd_kills"))
    assert all(b >= 0 for b in grid.values("lmkd_blocked_steps"))
    assert all(nv >= 0 for nv in grid.values("lmkd_blocked_reason_counts.no_victim"))
    assert all(kt >= 0 for kt in grid.values("lmkd_blocked_reason_counts.kill_timeout"))

    all_ids = tuple(id(p) for p in grid.points)
    col_ids = tuple(id(p) for p in grid.points if p.params[TIMEOUT] == 1000)
    assert len(col_ids) == 5

    full_ref = grid.filter_grid(MetricWhere("lmkd_kills", ">=", 0))
    blocked_ref = grid.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 0))
    pair_ref = grid.filter_grid(
        [
            ("lmkd_blocked_reason_counts.no_victim", ">=", 0),
            {"metric": "lmkd_blocked_reason_counts.kill_timeout", "op": ">=", "value": 0},
        ]
    )
    col_ref = grid.filter_grid(
        MetricWhere("lmkd_blocked_steps", ">=", 0), **{TIMEOUT: 1000}
    )
    assert len(full_ref) == 25 and _point_ids(full_ref) == all_ids
    assert len(blocked_ref) == 25 and _point_ids(blocked_ref) == all_ids
    assert len(pair_ref) == 25 and _point_ids(pair_ref) == all_ids
    assert len(col_ref) == 5 and _point_ids(col_ref) == col_ids
    assert col_ref.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (1000,),
    }
    assert full_ref.axis_values == dict(grid.axis_values)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(SCALE_ROUNDS):
        # 1) 全网格 lmkd_kills >= 0（25 点全保留）
        res = grid.filter_grid(MetricWhere("lmkd_kills", ">=", 0))
        assert res is not full_ref
        assert _point_ids(res) == all_ids
        assert len(res) == 25
        # 2) 全网格 lmkd_blocked_steps >= 0（25 点全保留）
        res = grid.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 0))
        assert res is not blocked_ref
        assert _point_ids(res) == all_ids
        # 3) 双条件（三元组 + 映射混写，25 点全保留）
        res = grid.filter_grid(
            [
                ("lmkd_blocked_reason_counts.no_victim", ">=", 0),
                {"metric": "lmkd_blocked_reason_counts.kill_timeout", "op": ">=", "value": 0},
            ]
        )
        assert res is not pair_ref
        assert _point_ids(res) == all_ids
        # 4) 轴条件 timeout=1000 + 指标条件（收窄到 5 点 / TIMEOUT (1000,)）
        res = grid.filter_grid(
            MetricWhere("lmkd_blocked_steps", ">=", 0), **{TIMEOUT: 1000}
        )
        assert res is not col_ref
        assert _point_ids(res) == col_ids
        assert res.axis_values == {MIN_ADJ: (800, 825, 850, 875, 900), TIMEOUT: (1000,)}
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * SCALE_ROUNDS == 480
    # 原网格不变
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    assert _point_ids(grid) == all_ids
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filters=4), kept points per round=25+25+25+5=80, "
        f"points=25 timeout=1000 column=5"
    )
    check_budget("memcg_global_metric_filter_scale", elapsed, SCALE_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：DI 3 行代价-收益报告上的行级指标过滤
# ---------------------------------------------------------------------------


def bench_metric_filter_report() -> None:
    """DI 3 行报告 150 轮：每轮 4 次 filter_grid（kills>=2 / blocked>=2 / 行条件+指标 / 链式）。"""
    report = _report_di()
    assert len(report) == 3
    assert report.grid.values("lmkd_kills") == [2, 2, 1]
    assert report.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)

    kills_ref = report.filter_grid(MetricWhere("lmkd_kills", ">=", 2))
    blocked_ref = report.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2))
    slice_ref = report.filter_grid(
        MetricWhere("lmkd_kills", ">=", 2), criteria={"lmkd_kill_timeout_ms": [0, 1000]}
    )
    chain_ref = report.filter_grid(MetricWhere("lmkd_kills", ">=", 2)).filter_grid(
        MetricWhere("lmkd_blocked_steps", ">=", 1)
    )

    assert [r.lmkd_kill_timeout_ms for r in kills_ref.rows] == [0, 1000]
    assert kills_ref.lmkd_kill_timeout_ms == (0, 1000)
    assert kills_ref.low_kb == (500,) and kills_ref.protect_low == (True,)
    assert _row_ids(kills_ref) == (id(report.rows[0]), id(report.rows[1]))
    assert tuple(id(p) for p in kills_ref.grid.points) == (
        id(report.grid.points[0]),
        id(report.grid.points[1]),
    )

    assert [r.lmkd_kill_timeout_ms for r in blocked_ref.rows] == [1000, 2000]
    assert blocked_ref.lmkd_kill_timeout_ms == (1000, 2000)
    assert _row_ids(blocked_ref) == (id(report.rows[1]), id(report.rows[2]))
    assert blocked_ref.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1000, 2000)}

    assert [r.lmkd_kill_timeout_ms for r in slice_ref.rows] == [0, 1000]
    assert slice_ref.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1000)}
    assert _row_ids(slice_ref) == _row_ids(kills_ref)

    assert [r.lmkd_kill_timeout_ms for r in chain_ref.rows] == [1000]
    assert chain_ref.lmkd_kill_timeout_ms == (1000,)
    assert _row_ids(chain_ref) == (id(report.rows[1]),)
    assert chain_ref.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1000,)}

    kills_ids = _row_ids(kills_ref)
    blocked_ids = _row_ids(blocked_ref)
    slice_ids = _row_ids(slice_ref)
    chain_ids = _row_ids(chain_ref)
    kills_pt_ids = tuple(id(p) for p in kills_ref.grid.points)
    blocked_pt_ids = tuple(id(p) for p in blocked_ref.grid.points)
    slice_pt_ids = tuple(id(p) for p in slice_ref.grid.points)
    chain_pt_ids = tuple(id(p) for p in chain_ref.grid.points)

    start = time.perf_counter()
    calls_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) lmkd_kills >= 2（留 timeout 0 / 1000 两行）
        res = report.filter_grid(MetricWhere("lmkd_kills", ">=", 2))
        assert res is not kills_ref
        assert _row_ids(res) == kills_ids
        assert tuple(id(p) for p in res.grid.points) == kills_pt_ids
        assert res.lmkd_kill_timeout_ms == (0, 1000)
        assert res.low_kb == (500,) and res.protect_low == (True,)
        # 2) lmkd_blocked_steps >= 2（留 timeout 1000 / 2000 两行）
        res = report.filter_grid(MetricWhere("lmkd_blocked_steps", ">=", 2))
        assert res is not blocked_ref
        assert _row_ids(res) == blocked_ids
        assert tuple(id(p) for p in res.grid.points) == blocked_pt_ids
        assert res.lmkd_kill_timeout_ms == (1000, 2000)
        # 3) 行字段切片 criteria + 指标条件（2 行）
        res = report.filter_grid(
            MetricWhere("lmkd_kills", ">=", 2), criteria={"lmkd_kill_timeout_ms": [0, 1000]}
        )
        assert res is not slice_ref
        assert _row_ids(res) == slice_ids
        assert tuple(id(p) for p in res.grid.points) == slice_pt_ids
        assert res.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1000)}
        # 4) 链式两轮过滤（只剩 timeout 1000 一行）
        res = report.filter_grid(MetricWhere("lmkd_kills", ">=", 2)).filter_grid(
            MetricWhere("lmkd_blocked_steps", ">=", 1)
        )
        assert _row_ids(res) == chain_ids
        assert len(res) == 1
        assert res.lmkd_kill_timeout_ms == (1000,)
        calls_total += 4

    elapsed = (time.perf_counter() - start) * 1000.0
    assert calls_total == 4 * REPORT_ROUNDS == 600
    # 原报告不变（行 / 网格点 / 轴元组属性）
    assert len(report) == 3
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert [r.lmkd_kills for r in report.rows] == [2, 2, 1]
    assert [r.lmkd_blocked_steps for r in report.rows] == [0, 2, 3]
    assert tuple(id(r) for r in report.rows) == (id(report.rows[0]), id(report.rows[1]), id(report.rows[2]))
    assert len(report.grid.points) == 3
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"calls per round=4 (filters=4+1 chained), rows per round=2+2+2+1=7, "
        f"rows=3 grid_points=3"
    )
    check_budget("memcg_global_metric_filter_report", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_metric_filter_whatif()
    bench_metric_filter_scale()
    bench_metric_filter_report()
    if failures:
        print("BENCH MEMCG_GLOBAL_METRIC_FILTER FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_METRIC_FILTER ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
