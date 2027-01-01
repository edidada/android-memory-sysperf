#!/usr/bin/env python3
"""`memcg_global_whatif.py` 的 zram / 可压缩性新轴微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 knowledge/04 4.12 节（7.27）：
- memcg_global_zram_whatif_compressibility：走查 BV 网格 `group.fg.compressibility` [0.25, 0.5, 1.0]
  （BN 底座：bg 受 memory.low 600 保护、fg 默认 c=1.0、ratio 3.0、zram 1 000、link min 200 / low 500 +
  `ZramCompressConfig(5.12 / 10.24 / 5.12 / 0.512 / some 4.0)`、free 800、charge(302, anon 500)）；
  每轮断言 swapped `[300, 300, 299]`、free_floor `[350, 400, 500]`、zram_peak `[250, 200, 99]`、
  `zram_compress_ms [2.625, 2.25, 1.495]`、`zram_compress_cost_some [10.5, 9.0, 5.98]`、some `[12.5, 11.0, 7.98]`、
  `best(free_floor_kb, minimize=False)` 与 `pareto((global_zram_compress_ms, free_floor_kb), maximize=(free_floor_kb,))`
  都只留 c=1.0 点
- memcg_global_zram_whatif_mixed：走查 BX 混合网格 `link.zram_compress.some_per_compress_ms` [0.0, 4.0] ×
  `group.fg.compressibility` [0.5, 1.0]（4 点）；每轮断言 some `[2.0, 2.0, 11.0, 7.98]`、
  `zram_compress_cost_some [0.0, 0.0, 9.0, 5.98]`、free_floor `[400, 500, 400, 500]`、zram_peak `[200, 99, 200, 99]`、
  主效应（round 6）`{0.5: 6.5, 1.0: 4.99}` / `{0.0: 2.0, 4.0: 9.49}`、`pareto((sys_psi_peak_some_avg10, zram_peak_kb))`
  只留 (k=0.0, c=1.0)、`score({sys_psi_some_avg10: 1.0})` 分值 `[0.0, 0.0, 0.664444, 1.0]`
- memcg_global_zram_whatif_queries：在 BX 网格结果上反复跑查询层（marginal × 2 / pivot / pareto / score / find）

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_zram_whatif.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig  # noqa: E402
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402
from sysperf.zram_compress import ZramCompressConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
COMPRESSIBILITY_BUDGET_MS = 3000.0  # 200 轮 × 3 点网格（group.fg.compressibility）
MIXED_BUDGET_MS = 3000.0  # 150 轮 × 4 点混合网格（link.zram_compress.some_per_compress_ms × compressibility）
QUERY_BUDGET_MS = 3000.0  # 2000 轮 × 查询层（2 marginal + pivot + pareto + score + find）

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
    """走查统一的非线性 zram 配置：b=5.12、h=10.24、d=5.12、k=0.512、some=4.0/ms。"""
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


def _link() -> GlobalLinkConfig:
    return GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())


def _rounded(mapping) -> dict:
    return {k: round(v, 6) for k, v in mapping.items()}


# 走查步序列：charge 到 fg_app（ACTIVE）→ fg 用量 900、bg 600 受 low 600 保护、free 800 → 300 → KSWAPD
STEPS = [(0, [MemcgCharge(302, anon_kb=500)])]

BX_TITLE = "walkthrough BX mixed grid (some_per_compress_ms [0.0,4.0] × fg compressibility [0.5,1.0])"


# ---------------------------------------------------------------------------
# 基准 1：走查 BV 网格（group.fg.compressibility [0.25, 0.5, 1.0]）
# ---------------------------------------------------------------------------


def bench_memcg_global_zram_whatif_compressibility() -> None:
    base_groups = _groups_default_c()
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)
    link_config = _link()
    start = time.perf_counter()
    swapped_total = 0
    free_total = 0
    zram_total = 0
    ms_total = 0.0
    cost_some_total = 0.0
    some_total = 0.0
    for _ in range(COMPRESSIBILITY_ROUNDS):
        res = run_memcg_global_grid(
            base_groups,
            _members,
            STEPS,
            {"group.fg.compressibility": [0.25, 0.5, 1.0]},
            config=config,
            link=link_config,
            free_kb=800,
        )
        assert len(res) == 3
        assert res.axis_names == ("group.fg.compressibility",)
        swapped = res.values("global_swapped_kb")
        free_floor = res.values("free_floor_kb")
        zram_peak = res.values("zram_peak_kb")
        ms = res.values("global_zram_compress_ms")
        cost_some = res.values("global_zram_compress_cost_some")
        some = res.values("sys_psi_some_avg10")
        assert swapped == [300, 300, 299]
        assert free_floor == [350, 400, 500]
        assert zram_peak == [250, 200, 99]
        assert ms == [2.625, 2.25, 1.495]
        assert cost_some == [10.5, 9.0, 5.98]
        assert some == [12.5, 11.0, 7.98]
        best_free = res.best("free_floor_kb", minimize=False)
        assert best_free.params["group.fg.compressibility"] == 1.0
        front = res.pareto(
            ("global_zram_compress_ms", "free_floor_kb"), maximize=("free_floor_kb",)
        )
        assert len(front) == 1
        assert front[0].params["group.fg.compressibility"] == 1.0
        assert _rounded(res.marginal("group.fg.compressibility", "global_zram_compress_ms")) == {
            0.25: 2.625,
            0.5: 2.25,
            1.0: 1.495,
        }

        swapped_total += sum(swapped)
        free_total += sum(free_floor)
        zram_total += sum(zram_peak)
        ms_total = round(ms_total + round(sum(ms), 3), 3)
        cost_some_total = round(cost_some_total + round(sum(cost_some), 3), 3)
        some_total = round(some_total + round(sum(some), 3), 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 899 * COMPRESSIBILITY_ROUNDS
    assert free_total == 1250 * COMPRESSIBILITY_ROUNDS
    assert zram_total == 549 * COMPRESSIBILITY_ROUNDS
    assert ms_total == round(6.37 * COMPRESSIBILITY_ROUNDS, 3)
    assert cost_some_total == round(25.48 * COMPRESSIBILITY_ROUNDS, 3)
    assert some_total == round(31.48 * COMPRESSIBILITY_ROUNDS, 3)
    detail = (
        f"{COMPRESSIBILITY_ROUNDS} iterations × 3-point grid on walkthrough BV base "
        f"(group.fg.compressibility [0.25, 0.5, 1.0] on BN groups, bg low 600 protects, fg cached 300 kB only), "
        f"avg {elapsed / COMPRESSIBILITY_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // COMPRESSIBILITY_ROUNDS} "
        f"free_floor_kb per round={free_total // COMPRESSIBILITY_ROUNDS} "
        f"zram_peak_kb per round={zram_total // COMPRESSIBILITY_ROUNDS} "
        f"zram_compress_ms per round={ms_total / COMPRESSIBILITY_ROUNDS:.3f} "
        f"zram_compress_cost_some per round={cost_some_total / COMPRESSIBILITY_ROUNDS:.3f} "
        f"psi some end per round={some_total / COMPRESSIBILITY_ROUNDS:.3f}; "
        f"best(free_floor_kb) and pareto((global_zram_compress_ms, free_floor_kb)) keep c=1.0"
    )
    check_budget(
        "memcg_global_zram_whatif_compressibility",
        elapsed,
        COMPRESSIBILITY_BUDGET_MS,
        detail,
    )


# ---------------------------------------------------------------------------
# 基准 2：走查 BX 混合网格（link.zram_compress.some_per_compress_ms × group.fg.compressibility）
# ---------------------------------------------------------------------------


def bench_memcg_global_zram_whatif_mixed() -> None:
    base_groups = _groups_default_c()
    config = MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)
    link_config = _link()
    axes = {
        "link.zram_compress.some_per_compress_ms": [0.0, 4.0],
        "group.fg.compressibility": [0.5, 1.0],
    }
    start = time.perf_counter()
    swapped_total = 0
    free_total = 0
    zram_total = 0
    ms_total = 0.0
    cost_some_total = 0.0
    some_total = 0.0
    for _ in range(MIXED_ROUNDS):
        res = run_memcg_global_grid(
            base_groups, _members, STEPS, axes, config=config, link=link_config, free_kb=800
        )
        assert len(res) == 4
        assert res.axis_names == (
            "link.zram_compress.some_per_compress_ms",
            "group.fg.compressibility",
        )
        swapped = res.values("global_swapped_kb")
        free_floor = res.values("free_floor_kb")
        zram_peak = res.values("zram_peak_kb")
        ms = res.values("global_zram_compress_ms")
        cost_some = res.values("global_zram_compress_cost_some")
        some = res.values("sys_psi_some_avg10")
        assert swapped == [300, 299, 300, 299]
        assert free_floor == [400, 500, 400, 500]
        assert zram_peak == [200, 99, 200, 99]
        assert ms == [2.25, 1.495, 2.25, 1.495]
        assert cost_some == [0.0, 0.0, 9.0, 5.98]
        assert some == [2.0, 2.0, 11.0, 7.98]
        assert _rounded(res.marginal("group.fg.compressibility", "sys_psi_some_avg10")) == {
            0.5: 6.5,
            1.0: 4.99,
        }
        assert _rounded(
            res.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")
        ) == {0.0: 2.0, 4.0: 9.49}
        front = res.pareto(("sys_psi_peak_some_avg10", "zram_peak_kb"))
        assert len(front) == 1
        assert front[0].params == {
            "link.zram_compress.some_per_compress_ms": 0.0,
            "group.fg.compressibility": 1.0,
        }
        ranked = res.score({"sys_psi_some_avg10": 1.0})
        assert [s for _, s in ranked] == [0.0, 0.0, 0.664444, 1.0]

        swapped_total += sum(swapped)
        free_total += sum(free_floor)
        zram_total += sum(zram_peak)
        ms_total = round(ms_total + round(sum(ms), 3), 3)
        cost_some_total = round(cost_some_total + round(sum(cost_some), 3), 3)
        some_total = round(some_total + round(sum(some), 3), 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 1198 * MIXED_ROUNDS
    assert free_total == 1800 * MIXED_ROUNDS
    assert zram_total == 698 * MIXED_ROUNDS
    assert ms_total == round(7.49 * MIXED_ROUNDS, 3)
    assert cost_some_total == round(14.98 * MIXED_ROUNDS, 3)
    assert some_total == round(22.98 * MIXED_ROUNDS, 3)
    detail = (
        f"{MIXED_ROUNDS} iterations × 4-point {BX_TITLE}, "
        f"avg {elapsed / MIXED_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // MIXED_ROUNDS} "
        f"free_floor_kb per round={free_total // MIXED_ROUNDS} "
        f"zram_peak_kb per round={zram_total // MIXED_ROUNDS} "
        f"zram_compress_ms per round={ms_total / MIXED_ROUNDS:.3f} "
        f"zram_compress_cost_some per round={cost_some_total / MIXED_ROUNDS:.3f} "
        f"psi some end per round={some_total / MIXED_ROUNDS:.3f}; "
        f"pareto keeps (k=0.0, c=1.0), score [0.0, 0.0, 0.664444, 1.0]"
    )
    check_budget(
        "memcg_global_zram_whatif_mixed", elapsed, MIXED_BUDGET_MS, detail
    )


# ---------------------------------------------------------------------------
# 基准 3：查询层（marginal / pivot / pareto / score / find on BX grid）
# ---------------------------------------------------------------------------


def bench_memcg_global_zram_whatif_queries() -> None:
    res = run_memcg_global_grid(
        _groups_default_c(),
        _members,
        STEPS,
        {
            "link.zram_compress.some_per_compress_ms": [0.0, 4.0],
            "group.fg.compressibility": [0.5, 1.0],
        },
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0),
        link=_link(),
        free_kb=800,
    )
    start = time.perf_counter()
    marginal_total = 0.0
    pivot_total = 0.0
    score_total = 0.0
    front_count = 0
    swapped_seen = 0
    for _ in range(QUERY_ROUNDS):
        m1 = res.marginal("group.fg.compressibility", "sys_psi_some_avg10")
        m2 = res.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")
        assert _rounded(m1) == {0.5: 6.5, 1.0: 4.99}
        assert _rounded(m2) == {0.0: 2.0, 4.0: 9.49}
        pv = res.pivot(
            "link.zram_compress.some_per_compress_ms",
            "group.fg.compressibility",
            "sys_psi_some_avg10",
        )
        assert len(pv) == 4
        assert pv[(0.0, 0.5)] == 2.0
        assert pv[(0.0, 1.0)] == 2.0
        assert pv[(4.0, 0.5)] == 11.0
        assert pv[(4.0, 1.0)] == 7.98
        front = res.pareto(("sys_psi_peak_some_avg10", "zram_peak_kb"))
        assert len(front) == 1
        assert front[0].params == {
            "link.zram_compress.some_per_compress_ms": 0.0,
            "group.fg.compressibility": 1.0,
        }
        ranked = res.score({"sys_psi_some_avg10": 1.0})
        assert [s for _, s in ranked] == [0.0, 0.0, 0.664444, 1.0]
        point = res.find(
            {
                "group.fg.compressibility": 0.5,
                "link.zram_compress.some_per_compress_ms": 4.0,
            }
        )
        assert (
            point.summary["global_zram_compress_cost_some"],
            point.summary["sys_psi_some_avg10"],
            point.summary["zram_peak_kb"],
            point.summary["global_swapped_kb"],
        ) == (9.0, 11.0, 200, 300)

        marginal_total += m1[1.0] + m2[4.0]
        pivot_total += pv[(4.0, 0.5)] + pv[(4.0, 1.0)]
        score_total += ranked[-1][1]
        front_count += len(front)
        swapped_seen += point.summary["global_swapped_kb"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert round(marginal_total, 6) == round(14.48 * QUERY_ROUNDS, 6)
    assert round(pivot_total, 6) == round(18.98 * QUERY_ROUNDS, 6)
    assert round(score_total, 6) == 1.0 * QUERY_ROUNDS
    assert front_count == QUERY_ROUNDS
    assert swapped_seen == 300 * QUERY_ROUNDS
    detail = (
        f"{QUERY_ROUNDS} iterations × queries on {BX_TITLE} result "
        f"(2 marginals + pivot + pareto + score + find), "
        f"avg {elapsed / QUERY_ROUNDS:.4f} ms/round; "
        f"marginal sum per round=14.48 pivot sum per round=18.98 "
        f"score(-1) sum per round=1.0 front count per round=1 swapped_kb per round=300"
    )
    check_budget(
        "memcg_global_zram_whatif_queries", elapsed, QUERY_BUDGET_MS, detail
    )


def main() -> int:
    bench_memcg_global_zram_whatif_compressibility()
    bench_memcg_global_zram_whatif_mixed()
    bench_memcg_global_zram_whatif_queries()
    if failures:
        print("BENCH MEMCG_GLOBAL_ZRAM_WHATIF FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_ZRAM_WHATIF ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
