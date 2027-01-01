#!/usr/bin/env python3
"""`cost_benefit` 第 15 轴 `zram_compress.some_per_compress_ms` 微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `cost_benefit.run_cost_benefit_scan` 新增的 some 反馈系数轴、`CostBenefitRow.zram_compress_cost_some`
指标与轴快照、`CostBenefitReport.find / pareto / score`（knowledge/12 7.22 节）：
- cb_zram_some_scan_bj：60 轮 × 走查 BJ 的 5 点 `cost_benefit` 扫描（k ∈ 0/4/16/17/32，mem_total 4 000，1 步），
  逐轮断言 `zram_compress_cost_some = [0.0, 9.0, 36.0, 38.25, 72.0]`、
  `peak_some = [2.0, 11.0, 38.0, 40.25, 74.0]`、`kills = [0, 0, 0, 0, 1]`、`zram_used_kb = [200, 200, 200, 200, 0]`，
  累计代价 155.25×轮数、kills 1×轮数
- cb_zram_some_two_axis_bm：100 轮 × 走查 BM 的 2×2 交叉扫描（`zram_compress.compress_ms_per_mb` ×
  `zram_compress.some_per_compress_ms`）+ `pivot_n` + 两条 `marginal`，逐轮断言代价 `[0.0, 6.0, 0.0, 9.0]`、
  峰值 some `[2.0, 8.0, 2.0, 11.0]`、`marginal(some)` `{0.0: 0.0, 4.0: 7.5}`，累计代价 15.0×轮数
- cb_zram_some_query：复用一次走查 BJ 报告，5000 轮 `find(新轴快照)` + `pareto((cost_some, zram_used_kb))` +
  `score({cost_some: 1.0, kills: 1.0})`，逐轮断言 `find` 命中的行等于网格对应行、前沿 == `[rows[0], rows[4]]`、
  末位得分 2.0，累计得分 2.0×轮数

用法（在 code/python 目录下）:
    python benchmarks/bench_cost_benefit_zram_some.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.cost_benefit import run_cost_benefit_scan  # noqa: E402
from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402
from sysperf.zram_compress import ZramCompressConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
CB_ZRAM_SOME_SCAN_BUDGET_MS = 4000.0  # 60 轮 × 走查 BJ 的 5 点 cost_benefit 扫描
CB_ZRAM_SOME_TWO_AXIS_BUDGET_MS = 3000.0  # 100 轮 × 走查 BM 的 2×2 扫描 + pivot_n + marginal
CB_ZRAM_SOME_QUERY_BUDGET_MS = 2500.0  # 5000 轮 find + pareto + score（5 行报告）

SCAN_ROUNDS = 60
TWO_AXIS_ROUNDS = 100
QUERY_ROUNDS = 5000

BASE_ZC = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)
BJ_K = (0.0, 4.0, 16.0, 17.0, 32.0)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _cfg(k: float = 0.0, *, mem_total_kb: int = 4_000) -> SimConfig:
    return SimConfig(
        mem_total_kb=mem_total_kb,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=100.0, full_threshold=100.0, target_margin_kb=0
        ),
        swap_cost=SwapCostConfig(swap_cost_some_per_mb=0.0, compress_ms_per_mb=0.0, scope=SCOPE_ALL),
        swap_total_kb=0,
        zram_compress=ZramCompressConfig(some_per_compress_ms=k, **BASE_ZC),
    )


def _members() -> list[SimProcess]:
    return [
        SimProcess(
            "com.example.mid",
            100,
            900,
            anon_kb=900,
            file_kb=0,
            state=CACHED,
            compressibility=0.5,
        )
    ]


def _run_bj():
    return run_cost_benefit_scan(
        _cfg(0.0, mem_total_kb=4_000),
        _members,
        [(0, 0)],
        some_thresholds=(100.0,),
        swap_cost_some_per_mb=(0.0,),
        free_kb=400,
        zram_compress_some_per_compress_ms=BJ_K,
    )


def bench_cb_zram_some_scan_bj() -> None:
    start = time.perf_counter()
    cost_total = 0.0
    kill_total = 0
    last_report = None
    for _ in range(SCAN_ROUNDS):
        report = _run_bj()
        assert report.grid.axis_names == (
            "backpressure.some_threshold",
            "swap_cost.swap_cost_some_per_mb",
            "zram_compress.some_per_compress_ms",
        )
        assert report.zram_compress_some_per_compress_ms == BJ_K
        assert len(report.rows) == 5
        assert report.grid.values("zram_compress_cost_some") == [0.0, 9.0, 36.0, 38.25, 72.0]
        assert report.grid.values("psi_peak_some_avg10") == [2.0, 11.0, 38.0, 40.25, 74.0]
        assert report.grid.values("kills") == [0, 0, 0, 0, 1]
        assert report.grid.values("zram_used_kb") == [200, 200, 200, 200, 0]
        assert [r.zram_compress_cost_some for r in report.rows] == [0.0, 9.0, 36.0, 38.25, 72.0]
        assert [r.zram_compress_order for r in report.rows] == ["adj"] * 5
        cost_total = round(cost_total + sum(report.grid.values("zram_compress_cost_some")), 3)
        kill_total += sum(report.grid.values("kills"))
        last_report = report
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_report is not None
    assert last_report.grid.values("swapped_kb") == [300] * 5
    assert last_report.grid.values("zram_compress_ms") == [2.25] * 5
    assert cost_total == round(155.25 * SCAN_ROUNDS, 3)
    assert kill_total == SCAN_ROUNDS
    detail = (
        f"{SCAN_ROUNDS} iterations × walkthrough BJ 5-point cost_benefit scan "
        f"(zram_compress.some_per_compress_ms ∈ 0/4/16/17/32, mem_total=4000, 1 step), "
        f"avg {elapsed / SCAN_ROUNDS:.4f} ms/round; cost_some=0/9/36/38.25/72 "
        f"psi_peak=2/11/38/40.25/74 kills=0/0/0/0/1; cumulative cost={cost_total} kills={kill_total}"
    )
    check_budget("cb_zram_some_scan_bj", elapsed, CB_ZRAM_SOME_SCAN_BUDGET_MS, detail)


def bench_cb_zram_some_two_axis_bm() -> None:
    expected_pivot = {
        (0.0, 0.0): 0.0,
        (0.0, 4.0): 6.0,
        (5.12, 0.0): 0.0,
        (5.12, 4.0): 9.0,
    }
    start = time.perf_counter()
    cost_total = 0.0
    last_report = None
    for _ in range(TWO_AXIS_ROUNDS):
        report = run_cost_benefit_scan(
            _cfg(0.0, mem_total_kb=4_000),
            _members,
            [(0, 0)],
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            free_kb=400,
            zram_compress_compress_ms_per_mb=(0.0, 5.12),
            zram_compress_some_per_compress_ms=(0.0, 4.0),
        )
        assert report.grid.axis_names == (
            "backpressure.some_threshold",
            "swap_cost.swap_cost_some_per_mb",
            "zram_compress.compress_ms_per_mb",
            "zram_compress.some_per_compress_ms",
        )
        assert len(report.rows) == 4
        assert report.grid.values("zram_compress_ms") == [1.5, 1.5, 2.25, 2.25]
        assert report.grid.values("zram_compress_cost_some") == [0.0, 6.0, 0.0, 9.0]
        assert report.grid.values("psi_peak_some_avg10") == [2.0, 8.0, 2.0, 11.0]
        assert report.grid.values("swapped_kb") == [300] * 4
        assert report.grid.values("zram_used_kb") == [200] * 4
        assert report.grid.values("kills") == [0] * 4
        pivot = report.grid.pivot_n(
            ["zram_compress.compress_ms_per_mb", "zram_compress.some_per_compress_ms"],
            "zram_compress_cost_some",
        )
        assert pivot == expected_pivot
        assert report.grid.marginal(
            "zram_compress.some_per_compress_ms", "zram_compress_cost_some"
        ) == {0.0: 0.0, 4.0: 7.5}
        assert report.grid.marginal(
            "zram_compress.compress_ms_per_mb", "zram_compress_cost_some"
        ) == {0.0: 3.0, 5.12: 4.5}
        cost_total = round(cost_total + sum(report.grid.values("zram_compress_cost_some")), 3)
        last_report = report
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_report is not None
    assert [(r.zram_compress_compress_ms_per_mb, r.zram_compress_some_per_compress_ms) for r in last_report.rows] == [
        (0.0, 0.0),
        (0.0, 4.0),
        (5.12, 0.0),
        (5.12, 4.0),
    ]
    assert cost_total == round(15.0 * TWO_AXIS_ROUNDS, 3)
    detail = (
        f"{TWO_AXIS_ROUNDS} iterations × walkthrough BM 2×2 scan "
        f"(zram_compress.compress_ms_per_mb × zram_compress.some_per_compress_ms) + pivot_n + 2 marginals, "
        f"avg {elapsed / TWO_AXIS_ROUNDS:.4f} ms/round; compress_ms=1.5/1.5/2.25/2.25 "
        f"cost_some=0/6/0/9 psi_peak=2/8/2/11 margin(some)={{0.0: 0.0, 4.0: 7.5}}; "
        f"cumulative cost={cost_total}"
    )
    check_budget("cb_zram_some_two_axis_bm", elapsed, CB_ZRAM_SOME_TWO_AXIS_BUDGET_MS, detail)


def bench_cb_zram_some_query() -> None:
    report = _run_bj()
    rows = report.rows
    front = [rows[0], rows[4]]
    start = time.perf_counter()
    score_total = 0.0
    for i in range(QUERY_ROUNDS):
        k = BJ_K[i % 5]
        row = report.find(100.0, 0.0, zram_compress_some_per_compress_ms=k)
        assert row is rows[i % 5]
        assert row.zram_compress_some_per_compress_ms == k
        p = report.pareto(("zram_compress_cost_some", "zram_used_kb"))
        assert p == front
        scored = report.score({"zram_compress_cost_some": 1.0, "kills": 1.0})
        assert len(scored) == 5
        assert scored[0][0] is rows[0] and scored[0][1] == 0.0
        assert scored[3][0] is rows[3] and scored[3][1] == 0.53125
        assert scored[4][0] is rows[4] and scored[4][1] == 2.0
        score_total = round(score_total + scored[4][1], 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert score_total == round(2.0 * QUERY_ROUNDS, 3)
    detail = (
        f"{QUERY_ROUNDS} iterations × (find by zram_compress_some_per_compress_ms + "
        f"pareto(cost_some, zram_used_kb) + score({{cost_some: 1.0, kills: 1.0}})) on walkthrough BJ 5-row report, "
        f"avg {elapsed / QUERY_ROUNDS:.6f} ms/round; front=[k=0, k=32], last score=2.0; "
        f"cumulative score={score_total}"
    )
    check_budget("cb_zram_some_query", elapsed, CB_ZRAM_SOME_QUERY_BUDGET_MS, detail)


def main() -> int:
    bench_cb_zram_some_scan_bj()
    bench_cb_zram_some_two_axis_bm()
    bench_cb_zram_some_query()
    if failures:
        print("BENCH COST_BENEFIT_ZRAM_SOME FAILED: " + "; ".join(failures))
        return 1
    print("BENCH COST_BENEFIT_ZRAM_SOME ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
