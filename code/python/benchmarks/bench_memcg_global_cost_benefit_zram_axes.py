#!/usr/bin/env python3
"""`memcg_global_cost_benefit.py` 的非线性 zram 扫描轴微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 knowledge/04 4.13 节（7.28）：
- memcg_global_cost_benefit_compressibility：走查 CE 网格 `compressibility_group="fg"` +
  `group_compressibility` [0.25, 0.5, 1.0]（BN 底座但 fg 默认 c=1.0：bg 受 memory.low 600 保护、ratio 3.0、
  zram 1 000、link min 200 / low 500 + `ZramCompressConfig(5.12 / 10.24 / 5.12 / 0.512 / some 4.0)`、free 800、
  charge(302, anon 500)）；每轮断言 swapped `[300, 300, 299]`、free_floor `[350, 400, 500]`、
  zram_peak `[250, 200, 99]`、`zram_compress_ms [2.625, 2.25, 1.495]`、
  `zram_compress_cost_some [10.5, 9.0, 5.98]`、some `[12.5, 11.0, 7.98]`、c 轴快照 `[0.25, 0.5, 1.0]`、
  `pareto()` 只留 c=1.0 行、`score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))` 分值 `[0.0, 0.666667, 1.0]`
- memcg_global_cost_benefit_mixed：走查 CF 混合网格 `zram_compress_some_per_compress_ms` [0.0, 4.0] ×
  `group.fg.compressibility` [0.5, 1.0]（4 点）；每轮断言 some `[2.0, 2.0, 11.0, 7.98]`、
  `zram_compress_cost_some [0.0, 0.0, 9.0, 5.98]`、free_floor `[400, 500, 400, 500]`、
  zram_peak `[200, 99, 200, 99]`、swapped `[300, 299, 300, 299]`、ms `[2.25, 1.495, 2.25, 1.495]`、
  `pareto()` 只留 (k=0.0, c=1.0) 行、`score({"zram_compress_cost_some": 1.0})` 分值 `[0.0, 0.0, 0.664444, 1.0]`
- memcg_global_cost_benefit_queries：在 CF 报告上反复跑查询层（marginal × 2 / pivot / pareto / score / find）

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_cost_benefit_zram_axes.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan  # noqa: E402
from sysperf.zram_compress import ZramCompressConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
COMPRESSIBILITY_BUDGET_MS = 3000.0  # 200 轮 × 3 点代价-收益扫描（group.fg.compressibility）
MIXED_BUDGET_MS = 3000.0  # 150 轮 × 4 点混合扫描（some_per_compress_ms × compressibility）
QUERY_BUDGET_MS = 3000.0  # 2000 轮 × 报告查询层（2 marginal + pivot + pareto + score + find）

COMPRESSIBILITY_ROUNDS = 200
MIXED_ROUNDS = 150
QUERY_ROUNDS = 2000

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _zc() -> ZramCompressConfig:
    """统一的非线性 zram 配置：b=5.12、h=10.24、d=5.12、k=0.512、some=4.0/ms。"""
    return ZramCompressConfig(
        compress_ms_per_mb=5.12,
        incompressible_ms_per_mb=10.24,
        decompress_ms_per_mb=5.12,
        copy_ms_per_mb=0.512,
        some_per_compress_ms=4.0,
    )


def _groups_default_c():
    """BN 底座但 fg 不写 compressibility（默认 1.0），留给 `group.fg.compressibility` 轴扫。"""
    return [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]


def _members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def _config() -> MemcgConfig:
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)


def _link() -> GlobalLinkConfig:
    return GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())


def _rounded(mapping) -> dict:
    return {k: round(v, 6) for k, v in mapping.items()}


# 走查步序列：charge 到 fg_app（ACTIVE）→ fg 用量 900、bg 600 受 low 600 保护、free 800 → 300 → KSWAPD
STEPS = [(0, [MemcgCharge(302, anon_kb=500)])]

CE_TITLE = "CE grid (compressibility_group='fg', group_compressibility [0.25, 0.5, 1.0])"
CF_TITLE = "CF grid (some_per_compress_ms [0.0, 4.0] × group.fg.compressibility [0.5, 1.0])"


def _ce_scan():
    return run_memcg_global_cost_benefit_scan(
        _groups_default_c(),
        _members,
        STEPS,
        low_kb=(500,),
        protect_low=(True,),
        compressibility_group="fg",
        group_compressibility=(0.25, 0.5, 1.0),
        config=_config(),
        link=_link(),
        free_kb=800,
    )


def _cf_scan():
    return run_memcg_global_cost_benefit_scan(
        _groups_default_c(),
        _members,
        STEPS,
        low_kb=(500,),
        protect_low=(True,),
        zram_compress_some_per_compress_ms=(0.0, 4.0),
        compressibility_group="fg",
        group_compressibility=(0.5, 1.0),
        config=_config(),
        link=_link(),
        free_kb=800,
    )


def bench_compressibility() -> None:
    """走查 CE 网格 200 轮：代价-收益扫描 + group.fg.compressibility 轴。"""
    start = time.perf_counter()
    swapped_total = free_total = zram_total = 0
    ms_total = cost_total = some_total = 0.0
    for _ in range(COMPRESSIBILITY_ROUNDS):
        report = _ce_scan()
        rows = report.rows
        assert len(rows) == 3
        assert report.compressibility_group == "fg"
        assert report.group_compressibility == (0.25, 0.5, 1.0)
        assert [r.swapped_kb for r in rows] == [300, 300, 299]
        assert [r.free_floor_kb for r in rows] == [350, 400, 500]
        assert [r.zram_peak_kb for r in rows] == [250, 200, 99]
        assert [r.zram_compress_ms for r in rows] == [2.625, 2.25, 1.495]
        assert [r.zram_compress_cost_some for r in rows] == [10.5, 9.0, 5.98]
        assert [r.sys_psi_some_avg10 for r in rows] == [12.5, 11.0, 7.98]
        assert [r.group_compressibility for r in rows] == [0.25, 0.5, 1.0]
        assert [r.zram_compress_some_per_compress_ms for r in rows] == [4.0, 4.0, 4.0]
        assert report.pareto() == [rows[2]]
        ranked = report.score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))
        assert [s for _, s in ranked] == [0.0, 0.666667, 1.0]
        assert report.find(500, True, group_compressibility=0.5) is rows[1]

        swapped_total += sum(r.swapped_kb for r in rows)
        free_total += sum(r.free_floor_kb for r in rows)
        zram_total += sum(r.zram_peak_kb for r in rows)
        ms_total += sum(r.zram_compress_ms for r in rows)
        cost_total += sum(r.zram_compress_cost_some for r in rows)
        some_total += sum(r.sys_psi_some_avg10 for r in rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 899 * COMPRESSIBILITY_ROUNDS
    assert free_total == 1250 * COMPRESSIBILITY_ROUNDS
    assert zram_total == 549 * COMPRESSIBILITY_ROUNDS
    assert round(ms_total, 6) == round(6.37 * COMPRESSIBILITY_ROUNDS, 6)
    assert round(cost_total, 6) == round(25.48 * COMPRESSIBILITY_ROUNDS, 6)
    assert round(some_total, 6) == round(31.48 * COMPRESSIBILITY_ROUNDS, 6)
    detail = (
        f"{COMPRESSIBILITY_ROUNDS} iterations × {CE_TITLE}, "
        f"avg {elapsed / COMPRESSIBILITY_ROUNDS:.4f} ms/round; "
        f"swapped per round=899 free_floor per round=1250 zram_peak per round=549 "
        f"zram_compress_ms per round=6.37 cost_some per round=25.48 some per round=31.48 "
        f"pareto front per round=1 (c=1.0)"
    )
    check_budget(
        "memcg_global_cost_benefit_compressibility",
        elapsed,
        COMPRESSIBILITY_BUDGET_MS,
        detail,
    )


def bench_mixed() -> None:
    """走查 CF 混合网格 150 轮：some_per_compress_ms × group.fg.compressibility。"""
    start = time.perf_counter()
    swapped_total = free_total = zram_total = 0
    ms_total = cost_total = some_total = 0.0
    for _ in range(MIXED_ROUNDS):
        report = _cf_scan()
        rows = report.rows
        assert len(rows) == 4
        assert [
            (r.zram_compress_some_per_compress_ms, r.group_compressibility) for r in rows
        ] == [(0.0, 0.5), (0.0, 1.0), (4.0, 0.5), (4.0, 1.0)]
        assert [r.swapped_kb for r in rows] == [300, 299, 300, 299]
        assert [r.free_floor_kb for r in rows] == [400, 500, 400, 500]
        assert [r.zram_peak_kb for r in rows] == [200, 99, 200, 99]
        assert [r.zram_compress_ms for r in rows] == [2.25, 1.495, 2.25, 1.495]
        assert [r.zram_compress_cost_some for r in rows] == [0.0, 0.0, 9.0, 5.98]
        assert [r.sys_psi_some_avg10 for r in rows] == [2.0, 2.0, 11.0, 7.98]
        assert report.pareto() == [rows[1]]
        ranked = report.score({"zram_compress_cost_some": 1.0})
        assert [s for _, s in ranked] == [0.0, 0.0, 0.664444, 1.0]
        assert (
            report.find(
                500,
                True,
                zram_compress_some_per_compress_ms=4.0,
                group_compressibility=1.0,
            )
            is rows[3]
        )

        swapped_total += sum(r.swapped_kb for r in rows)
        free_total += sum(r.free_floor_kb for r in rows)
        zram_total += sum(r.zram_peak_kb for r in rows)
        ms_total += sum(r.zram_compress_ms for r in rows)
        cost_total += sum(r.zram_compress_cost_some for r in rows)
        some_total += sum(r.sys_psi_some_avg10 for r in rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 1198 * MIXED_ROUNDS
    assert free_total == 1800 * MIXED_ROUNDS
    assert zram_total == 598 * MIXED_ROUNDS
    assert round(ms_total, 6) == round(7.49 * MIXED_ROUNDS, 6)
    assert round(cost_total, 6) == round(14.98 * MIXED_ROUNDS, 6)
    assert round(some_total, 6) == round(22.98 * MIXED_ROUNDS, 6)
    detail = (
        f"{MIXED_ROUNDS} iterations × {CF_TITLE}, "
        f"avg {elapsed / MIXED_ROUNDS:.4f} ms/round; "
        f"swapped per round=1198 free_floor per round=1800 zram_peak per round=598 "
        f"zram_compress_ms per round=7.49 cost_some per round=14.98 some per round=22.98 "
        f"pareto front per round=1 ((0.0, 1.0))"
    )
    check_budget(
        "memcg_global_cost_benefit_mixed", elapsed, MIXED_BUDGET_MS, detail
    )


def bench_queries() -> None:
    """在 CF 报告上 2000 轮查询层：2 marginal + pivot + pareto + score + find。"""
    report = _cf_scan()
    start = time.perf_counter()
    marginal_total = pivot_total = score_total = cost_total = 0.0
    front_count = 0
    for _ in range(QUERY_ROUNDS):
        m1 = _rounded(
            report.grid.marginal("group.fg.compressibility", "sys_psi_some_avg10")
        )
        assert m1 == {0.5: 6.5, 1.0: 4.99}
        m2 = _rounded(
            report.grid.marginal(
                "link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10"
            )
        )
        assert m2 == {0.0: 2.0, 4.0: 9.49}
        pv = report.grid.pivot(
            "link.zram_compress.some_per_compress_ms",
            "group.fg.compressibility",
            "sys_psi_some_avg10",
        )
        assert len(pv) == 4
        assert pv[(0.0, 0.5)] == 2.0
        assert pv[(0.0, 1.0)] == 2.0
        assert pv[(4.0, 0.5)] == 11.0
        assert pv[(4.0, 1.0)] == 7.98
        front = report.pareto()
        assert len(front) == 1
        assert (
            front[0].zram_compress_some_per_compress_ms,
            front[0].group_compressibility,
        ) == (0.0, 1.0)
        ranked = report.score({"zram_compress_cost_some": 1.0})
        assert [s for _, s in ranked] == [0.0, 0.0, 0.664444, 1.0]
        row = report.find(
            500,
            True,
            zram_compress_some_per_compress_ms=4.0,
            group_compressibility=1.0,
        )
        assert (
            row.zram_compress_cost_some,
            row.sys_psi_some_avg10,
            row.zram_peak_kb,
            row.swapped_kb,
        ) == (5.98, 7.98, 99, 299)

        marginal_total += m1[1.0] + m2[4.0]
        pivot_total += pv[(4.0, 1.0)]
        score_total += ranked[-1][1]
        front_count += len(front)
        cost_total += row.zram_compress_cost_some
    elapsed = (time.perf_counter() - start) * 1000.0

    assert round(marginal_total, 6) == round(14.48 * QUERY_ROUNDS, 6)
    assert round(pivot_total, 6) == round(7.98 * QUERY_ROUNDS, 6)
    assert round(score_total, 6) == round(1.0 * QUERY_ROUNDS, 6)
    assert front_count == QUERY_ROUNDS
    assert round(cost_total, 6) == round(5.98 * QUERY_ROUNDS, 6)
    detail = (
        f"{QUERY_ROUNDS} iterations × queries on {CF_TITLE} report "
        f"(2 marginals + pivot + pareto + score + find), "
        f"avg {elapsed / QUERY_ROUNDS:.4f} ms/round; "
        f"marginal sum per round=14.48 pivot per round=7.98 "
        f"score(-1) sum per round=1.0 front count per round=1 cost_some per round=5.98"
    )
    check_budget(
        "memcg_global_cost_benefit_queries", elapsed, QUERY_BUDGET_MS, detail
    )


def main() -> int:
    bench_compressibility()
    bench_mixed()
    bench_queries()
    if failures:
        print("BENCH MEMCG_GLOBAL_COST_BENEFIT_ZRAM_AXES FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_COST_BENEFIT_ZRAM_AXES ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
