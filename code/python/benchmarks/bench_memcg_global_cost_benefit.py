#!/usr/bin/env python3
"""`memcg_global_cost_benefit.py` 整机联动代价-收益预设扫描微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `run_memcg_global_cost_benefit_scan` 与整机换出代价记账（knowledge/04 4.10 节）：
- memcg_global_cost_scan：走查 AH 场景上的默认 6 点预设网格（`link.low_kb` [400, 500, 600] ×
  `link.protect_low` [True, False]），基础 link = min 200 / low 500 / compress_ms_per_mb 4.0 /
  swap_cost_some_per_mb 8.0；每轮断言 6 点的 (swapped, free_floor, compress_ms, swap_cost_some,
  sys_psi_some_avg10) 序列、受保护步 / 供体步 / zram 峰值序列，以及每轮合计 swapped 1996 kB、free 2800 kB、
  compress 7.797 ms、swap_cost_some 15.595 点、some 27.595
- memcg_global_cost_psi_steps：走查 AJ 的 5 步场景（charge 400 / 400 / 400 / 100 / 空）+ 换出系数 4.0 / 8.0，
  每轮断言逐步 compress / swap_cost_some / some / full 序列与 summary（swapped 2300、compress 8.984 ms、
  swap_cost_some 17.969 点、some 53.969 / full 3.0、峰值 some 53.969 / full 12.0）

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_cost_benefit.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, MemcgGlobalLink  # noqa: E402
from sysperf.memcg_global_cost_benefit import (  # noqa: E402
    run_memcg_global_cost_benefit_scan,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
SCAN_BUDGET_MS = 3000.0  # 200 轮 × 6 点预设网格（每点 2 组 3 成员 1 步 + 整机换出代价记账）
PSI_STEPS_BUDGET_MS = 3000.0  # 200 轮 × 5 步整机联动（含代价累计与整机 PSI 逐 step 记账）

SCAN_ROUNDS = 200
PSI_STEPS_ROUNDS = 200

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 基准 1：走查 AH 场景的默认 6 点预设网格（整机换出代价随 low_kb / protect_low 变化）
# ---------------------------------------------------------------------------


def _ah_groups():
    return [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]


def _ah_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def bench_memcg_global_cost_scan() -> None:
    steps = [(0, [MemcgCharge(302, anon_kb=500)])]
    link = GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        compress_ms_per_mb=4.0,
        swap_cost_some_per_mb=8.0,
    )
    start = time.perf_counter()
    swapped_total = 0
    free_total = 0
    compress_total = 0.0
    swap_cost_total = 0.0
    some_total = 0.0
    for _ in range(SCAN_ROUNDS):
        report = run_memcg_global_cost_benefit_scan(
            _ah_groups(),
            _ah_members,
            steps,
            low_kb=(400, 500, 600),
            protect_low=(True, False),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
            link=link,
            free_kb=800,
        )
        assert len(report) == 6
        assert report.axis_names == ("link.low_kb", "link.protect_low")
        assert report.find(400, True) is report.rows[0]
        assert report.find(600, False) is report.rows[5]

        swapped = [r.swapped_kb for r in report.rows]
        assert swapped == [199, 199, 300, 399, 300, 599]
        assert [r.free_floor_kb for r in report.rows] == [400, 400, 450, 500, 450, 600]
        assert [r.compress_ms for r in report.rows] == [
            0.777,
            0.777,
            1.172,
            1.559,
            1.172,
            2.34,
        ]
        assert [r.swap_cost_some for r in report.rows] == [
            1.555,
            1.555,
            2.344,
            3.117,
            2.344,
            4.68,
        ]
        assert [r.sys_psi_some_avg10 for r in report.rows] == [
            3.555,
            3.555,
            4.344,
            5.117,
            4.344,
            6.68,
        ]
        assert [r.protected_steps_total for r in report.rows] == [1, 0, 1, 0, 1, 0]
        assert [r.donor_steps_total for r in report.rows] == [1, 1, 1, 2, 1, 2]
        assert [r.zram_peak_kb for r in report.rows] == [99, 99, 150, 199, 150, 299]
        assert all(r.under_min_steps == 0 and r.under_min_peak_kb == 0 for r in report.rows)
        assert all(r.reclaimed_file_kb == 0 for r in report.rows)
        assert all((r.compress_ms_per_mb, r.swap_cost_some_per_mb) == (4.0, 8.0) for r in report.rows)
        assert all(r.sys_psi_full_avg10 == 0.0 for r in report.rows)
        # 整机换出代价（compress 4.0 ms/MB、some 8.0 点/MB）下 low 400 / 保护开 是默认帕累托唯一前沿点
        front = report.pareto()
        assert [(r.low_kb, r.protect_low) for r in front] == [(400, True)]

        swapped_total += sum(swapped)
        free_total += sum(r.free_floor_kb for r in report.rows)
        compress_total = round(compress_total + sum(r.compress_ms for r in report.rows), 3)
        swap_cost_total = round(
            swap_cost_total + sum(r.swap_cost_some for r in report.rows), 3
        )
        some_total = round(some_total + sum(r.sys_psi_some_avg10 for r in report.rows), 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 1996 * SCAN_ROUNDS
    assert free_total == 2800 * SCAN_ROUNDS
    assert compress_total == round(7.797 * SCAN_ROUNDS, 3)
    assert swap_cost_total == round(15.595 * SCAN_ROUNDS, 3)
    assert some_total == round(27.595 * SCAN_ROUNDS, 3)
    detail = (
        f"{SCAN_ROUNDS} iterations × 6-point preset scan on walkthrough AH "
        f"(link.low_kb [400,500,600] × link.protect_low [True,False], "
        f"compress 4.0 ms/MB / swap_cost_some 8.0/MB), avg {elapsed / SCAN_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // SCAN_ROUNDS} "
        f"free_kb per round={free_total // SCAN_ROUNDS} "
        f"compress_ms per round={compress_total / SCAN_ROUNDS:.3f} "
        f"swap_cost_some per round={swap_cost_total / SCAN_ROUNDS:.3f} "
        f"psi some end per round={some_total / SCAN_ROUNDS:.3f}; "
        f"best swapped=199 (low 400 / protect on) worst swapped=599 (low 600 / protect off)"
    )
    check_budget("memcg_global_cost_scan", elapsed, SCAN_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 基准 2：走查 AJ 5 步场景的整机换出代价累计（逐步代价 → 整机 PSI）
# ---------------------------------------------------------------------------


def _aj_groups():
    return [MemcgGroupConfig("app")]


def _aj_members():
    return [MemcgMember("app_cache", 101, "app", 500, anon_kb=1_000, state=CACHED)]


def bench_memcg_global_cost_psi_steps() -> None:
    steps = [
        (0, [MemcgCharge(101, anon_kb=400)]),
        (1_000, [MemcgCharge(101, anon_kb=400)]),
        (2_000, [MemcgCharge(101, anon_kb=400)]),
        (3_000, [MemcgCharge(101, anon_kb=100)]),
        (4_000, []),
    ]
    link_config = GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        compress_ms_per_mb=4.0,
        swap_cost_some_per_mb=8.0,
    )
    start = time.perf_counter()
    swapped_sum = 0
    compress_sum = 0.0
    swap_cost_sum = 0.0
    some_sum = 0.0
    for _ in range(PSI_STEPS_ROUNDS):
        link = MemcgGlobalLink(
            _aj_groups(),
            _aj_members(),
            config=MemcgConfig(zram_limit_kb=5_000, compress_ratio=2.0),
            link=link_config,
            free_kb=600,
        )
        out = link.run(steps)
        assert [s.swapped_kb for s in out] == [599, 799, 799, 103, 0]
        assert [s.compress_ms for s in out] == [2.34, 3.121, 3.121, 0.402, 0.0]
        assert [s.swap_cost_some for s in out] == [4.68, 6.242, 6.242, 0.805, 0.0]
        assert [s.sys_psi_some_avg10 for s in out] == [6.68, 27.922, 49.164, 51.969, 53.969]
        assert [s.sys_psi_full_avg10 for s in out] == [0.0, 0.0, 12.0, 6.0, 3.0]
        summary = link.summary()
        assert summary["global_swapped_kb"] == 2_300
        assert summary["global_compress_ms"] == 8.984
        assert summary["global_swap_cost_some"] == 17.969
        assert summary["global_compress_ms_per_mb"] == 4.0
        assert summary["global_swap_cost_some_per_mb"] == 8.0
        assert summary["sys_psi_some_avg10"] == 53.969
        assert summary["sys_psi_full_avg10"] == 3.0
        assert summary["sys_psi_peak_some_avg10"] == 53.969
        assert summary["sys_psi_peak_full_avg10"] == 12.0
        assert summary["groups"]["app"]["compress_ms"] == 0.0
        assert summary["groups"]["app"]["psi_some_avg10"] == 0.0

        swapped_sum += summary["global_swapped_kb"]
        compress_sum = round(compress_sum + summary["global_compress_ms"], 3)
        swap_cost_sum = round(swap_cost_sum + summary["global_swap_cost_some"], 3)
        some_sum = round(some_sum + summary["sys_psi_some_avg10"], 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_sum == 2_300 * PSI_STEPS_ROUNDS
    assert compress_sum == round(8.984 * PSI_STEPS_ROUNDS, 3)
    assert swap_cost_sum == round(17.969 * PSI_STEPS_ROUNDS, 3)
    assert some_sum == round(53.969 * PSI_STEPS_ROUNDS, 3)
    detail = (
        f"{PSI_STEPS_ROUNDS} iterations × walkthrough AJ 5 steps with swap cost "
        f"(compress 4.0 ms/MB / swap_cost_some 8.0/MB), avg {elapsed / PSI_STEPS_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_sum // PSI_STEPS_ROUNDS} "
        f"compress_ms per round={compress_sum / PSI_STEPS_ROUNDS:.3f} "
        f"swap_cost_some per round={swap_cost_sum / PSI_STEPS_ROUNDS:.3f} "
        f"psi some end per round={some_sum / PSI_STEPS_ROUNDS:.3f} "
        f"(full end 3.0, peak some 53.969 / peak full 12.0)"
    )
    check_budget("memcg_global_cost_psi_steps", elapsed, PSI_STEPS_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_global_cost_scan()
    bench_memcg_global_cost_psi_steps()
    if failures:
        print("BENCH MEMCG_GLOBAL_COST_BENEFIT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_COST_BENEFIT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
