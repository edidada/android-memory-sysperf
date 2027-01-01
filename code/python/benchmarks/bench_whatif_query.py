#!/usr/bin/env python3
"""what-if 查询层公共实现（`whatif_query.py`）微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/whatif_query.py`（knowledge/12 第 7.15 节）：
- whatif_query_pivot_n：2 000 轮 × 4 轴合成网格（a,b,c,d ∈ {0,1}，16 点；`y = 1 + a + 10b + 100c + 1000d`）上的
  通用 N 轴交叉表 `pivot_n`（1 / 2 / 3 / 4 个轴各一次），断言每轮手算格值与累加和
- whatif_query_pareto_score：2 000 轮 × 同一合成网格上的 `pareto(("y", "k"), maximize=("k",))` 三档权衡前沿 +
  `score({"y": 1.0, "k": 1.0}, maximize=("k",))` 加权评分排名，断言前沿 (y, k) = (1,0)/(2,1)/(12,2) 与
  最优 / 最差得分 0.009901 / 1.990099
- whatif_query_shared_results：1 000 轮 × 两个真实 what-if 结果（`memcg_whatif` 走查 O 6 点 + 3 轴 8 点；
  `lmkd_whatif` 走查 H 8 点）上交叉调用 `pivot_n / marginal / pivot3 / pareto / score / find`，断言两边委托到
  同一公共层后的关键格值（含 lmkd 侧新增的 `pareto`）

用法（在 code/python 目录下）:
    python benchmarks/bench_whatif_query.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.lmkd_whatif import run_grid  # noqa: E402
from sysperf.memcg import (  # noqa: E402
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.whatif_query import pareto, pivot_n, score  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_QUERY_PIVOT_N_BUDGET_MS = 2000.0  # 2 000 轮 × 4 次 pivot_n（16 点合成网格）
WHATIF_QUERY_PARETO_SCORE_BUDGET_MS = 2500.0  # 2 000 轮 × (pareto + score)（16 点合成网格）
WHATIF_QUERY_SHARED_RESULTS_BUDGET_MS = 2000.0  # 1 000 轮 × 两边真实 Result 的交叉查询

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 合成网格：a,b,c,d ∈ {0,1}（16 点）；y = 1 + a + 10b + 100c + 1000d；k = a + b
# ---------------------------------------------------------------------------


class _GridPoint:
    __slots__ = ("params", "summary")

    def __init__(self, params: dict, summary: dict) -> None:
        self.params = params
        self.summary = summary


def _synth_points() -> list[_GridPoint]:
    points = []
    for a in (0, 1):
        for b in (0, 1):
            for c in (0, 1):
                for d in (0, 1):
                    y = 1 + a + 10 * b + 100 * c + 1000 * d
                    points.append(
                        _GridPoint({"a": a, "b": b, "c": c, "d": d}, {"y": y, "k": a + b})
                    )
    return points


SYNTH_AXES = {"a": (0, 1), "b": (0, 1), "c": (0, 1), "d": (0, 1)}
SYNTH_AXIS_NAMES = ("a", "b", "c", "d")
_IDENTITY = lambda name: name  # noqa: E731
_METRIC = lambda point, name: point.summary[name]  # noqa: E731


# ---------------------------------------------------------------------------
# 真实 what-if 结果：memcg 走查 O（6 点 2 轴 + 8 点 3 轴）与 lmkd 走查 H（8 点 3 轴）
# ---------------------------------------------------------------------------


def _memcg_grid():
    groups = [MemcgGroupConfig("bg", high_kb=1_000, max_kb=0), MemcgGroupConfig("fg")]

    def members():
        return [
            MemcgMember("bg_ui", 101, "bg", 500, anon_kb=300, state=ACTIVE),
            MemcgMember("bg_worker", 102, "bg", 900, anon_kb=400, file_kb=200, state=CACHED),
            MemcgMember("fg_app", 201, "fg", 0, anon_kb=500, state=ACTIVE),
        ]

    steps = [
        (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
        (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
        (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
        (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
        (4_000, []),
    ]
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)
    two_axis = run_memcg_grid(
        groups,
        members,
        steps,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=config,
        free_kb=5_000,
    )
    three_axis = run_memcg_grid(
        groups,
        members,
        steps,
        {
            "group.bg.high_kb": [1_000, 1_600],
            "memcg.zram_limit_kb": [0, 1_000],
            "group.fg.max_kb": [0],
        },
        config=config,
        free_kb=5_000,
    )
    return two_axis, three_axis


def _lmkd_grid():
    config = SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=1024,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )

    def processes():
        return [SimProcess("com.example.cached", 100, 900, anon_kb=2_400, file_kb=0, state=CACHED)]

    return run_grid(
        config,
        processes,
        [(0, 600)],
        {
            "sim.compress_ratio": (2.0, 4.0),
            "sim.zram_limit_kb": (20, 1024),
            "sim.low_watermark_kb": (500, 600),
        },
        free_kb=1_000,
    )


# ---------------------------------------------------------------------------
# 基准 1：pivot_n（1 / 2 / 3 / 4 个轴）
# ---------------------------------------------------------------------------


def bench_whatif_query_pivot_n() -> None:
    """2 000 轮 × 4 次 pivot_n（16 点合成网格，1 / 2 / 3 / 4 个轴）。"""
    iterations = 2_000
    points = _synth_points()
    total = 0.0
    start = time.perf_counter()
    for _ in range(iterations):
        one = pivot_n(
            SYNTH_AXIS_NAMES, SYNTH_AXES, points, ["a"], "y",
            canonicalize=_IDENTITY, metric_value=_METRIC,
        )
        assert one[(0,)] == 556.0 and one[(1,)] == 557.0
        two = pivot_n(
            SYNTH_AXIS_NAMES, SYNTH_AXES, points, ["a", "b"], "y",
            canonicalize=_IDENTITY, metric_value=_METRIC,
        )
        assert len(two) == 4 and two[(0, 0)] == 551.0 and two[(1, 1)] == 562.0
        three = pivot_n(
            SYNTH_AXIS_NAMES, SYNTH_AXES, points, ["a", "b", "c"], "y",
            canonicalize=_IDENTITY, metric_value=_METRIC,
        )
        assert len(three) == 8 and three[(0, 1, 1)] == 611.0 and three[(1, 1, 1)] == 612.0
        four = pivot_n(
            SYNTH_AXIS_NAMES, SYNTH_AXES, points, ["a", "b", "c", "d"], "y",
            canonicalize=_IDENTITY, metric_value=_METRIC,
        )
        assert len(four) == 16 and four[(1, 0, 1, 0)] == 102.0 and four[(1, 1, 1, 1)] == 1112.0
        total += one[(0,)] + two[(0, 0)]
    elapsed = (time.perf_counter() - start) * 1000.0

    per_round = 556.0 + 551.0  # 1 107.0
    assert abs(total - per_round * iterations) < 1e-6
    detail = (
        f"{iterations} iterations x (pivot_n 1/2/3/4 axes on 16-point grid), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"cells=2/4/8/16 a0_mean=556.0 ab00=551.0 sum={per_round * iterations:.0f}"
    )
    check_budget(
        "whatif_query_pivot_n", elapsed, WHATIF_QUERY_PIVOT_N_BUDGET_MS, detail
    )


# ---------------------------------------------------------------------------
# 基准 2：pareto + score（16 点合成网格）
# ---------------------------------------------------------------------------


def bench_whatif_query_pareto_score() -> None:
    """2 000 轮 × (pareto 双指标 + score 双指标)（16 点合成网格）。"""
    iterations = 2_000
    points = _synth_points()
    total_y = 0
    start = time.perf_counter()
    for _ in range(iterations):
        front = pareto(points, ("y", "k"), maximize=("k",), metric_value=_METRIC)
        assert len(front) == 3
        assert [p.summary["y"] for p in front] == [1, 2, 12]
        assert [p.summary["k"] for p in front] == [0, 1, 2]
        ranked = score(
            points, {"y": 1.0, "k": 1.0}, maximize=("k",), metric_value=_METRIC
        )
        assert len(ranked) == 16
        assert ranked[0][1] == 0.009901 and ranked[-1][1] == 1.990099
        assert ranked[0][0].params == {"a": 1, "b": 1, "c": 0, "d": 0}
        assert ranked[-1][0].params == {"a": 0, "b": 0, "c": 1, "d": 1}
        total_y += sum(p.summary["y"] for p in front)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_y == 15 * iterations
    detail = (
        f"{iterations} iterations x (pareto 2 metrics + score 2 metrics on 16-point grid), "
        f"avg {elapsed / iterations * 1000.0:.2f} us/round; "
        f"front_y=[1, 2, 12] front_sum=15 best_score=0.009901 worst_score=1.990099 "
        f"total_front_y={total_y}"
    )
    check_budget(
        "whatif_query_pareto_score", elapsed, WHATIF_QUERY_PARETO_SCORE_BUDGET_MS, detail
    )


# ---------------------------------------------------------------------------
# 基准 3：两边真实 Result 交叉查询（memcg 走查 O + lmkd 走查 H）
# ---------------------------------------------------------------------------


def bench_whatif_query_shared_results() -> None:
    """1 000 轮 ×（memcg 走查 O / 3 轴 + lmkd 走查 H）上的 pivot_n / marginal / pivot3 / pareto / score / find。"""
    iterations = 1_000
    memcg_two, memcg_three = _memcg_grid()
    lmkd = _lmkd_grid()
    mem_weights = {"group.bg.peak_usage_kb": 1.0, "group.bg.throttled_steps": 1.0}
    total = 0.0
    start = time.perf_counter()
    for _ in range(iterations):
        # memcg：2 轴 pivot_n == pivot；1 轴 == marginal；3 轴 == pivot3
        m_table = memcg_two.pivot_n(
            ["group.bg.high_kb", "memcg.zram_limit_kb"], "free_kb"
        )
        assert m_table[(1_000, 1_000)] == 3_350.0 and len(m_table) == 6
        m_marg = memcg_two.pivot_n(["group.bg.high_kb"], "free_kb")
        assert m_marg[(1_000,)] == 3_125.0
        m_cube = memcg_three.pivot_n(
            ["group.bg.high_kb", "memcg.zram_limit_kb", "group.fg.max_kb"], "free_kb"
        )
        assert m_cube[(1_000, 1_000, 0)] == 3_350.0 and len(m_cube) == 4
        m_front = memcg_two.pareto(
            ("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb")
        )
        assert len(m_front) == 4
        m_ranked = memcg_two.score(mem_weights)
        assert m_ranked[0][1] == 0.333333 and m_ranked[-1][1] == 1.777778

        # lmkd：1 轴 pivot_n == marginal；2 轴 pivot_n == pivot；pareto 为 lmkd 侧新增能力
        h_table = lmkd.pivot_n(["sim.zram_limit_kb", "sim.low_watermark_kb"], "swapped_kb")
        assert h_table[(1024, 600)] == 333.5 and len(h_table) == 4
        h_marg = lmkd.pivot_n(["sim.compress_ratio"], "swapped_kb")
        assert h_marg[(2.0,)] == 170.0 and h_marg[(4.0,)] == 140.25
        assert lmkd.marginal("sim.compress_ratio", "swapped_kb") == {
            2.0: 170.0,
            4.0: 140.25,
        }
        h_front = lmkd.pareto(("swapped_kb", "zram_used_kb"), maximize=("zram_used_kb",))
        assert len(h_front) == 4
        assert [p.summary["swapped_kb"] for p in h_front] == [40, 200, 400, 134]
        h_point = lmkd.find(
            {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600}
        )
        assert h_point.summary["swapped_kb"] == 267

        total += m_table[(1_000, 1_000)] + h_table[(1024, 600)]
    elapsed = (time.perf_counter() - start) * 1000.0

    per_round = 3_350.0 + 333.5  # 3 683.5
    assert abs(total - per_round * iterations) < 1e-6
    detail = (
        f"{iterations} iterations x (memcg walk O 6+8 points: pivot_n 2/1/3 axes + pareto + score; "
        f"lmkd walk H 8 points: pivot_n 2/1 axes + marginal + pareto + find), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"memcg_cell=3350.0 memcg_marg=3125.0 lmkd_cell=333.5 lmkd_front=4 "
        f"sum={per_round * iterations:.0f}"
    )
    check_budget(
        "whatif_query_shared_results", elapsed, WHATIF_QUERY_SHARED_RESULTS_BUDGET_MS, detail
    )


def main() -> int:
    bench_whatif_query_pivot_n()
    bench_whatif_query_pareto_score()
    bench_whatif_query_shared_results()
    if failures:
        print("BENCH WHATIF QUERY FAILED: " + "; ".join(failures))
        return 1
    print("BENCH WHATIF QUERY ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
