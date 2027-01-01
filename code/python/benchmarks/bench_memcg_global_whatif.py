#!/usr/bin/env python3
"""`memcg_global_whatif.py` 整机联动 what-if 扫描微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `run_memcg_global_grid`（knowledge/04 4.9 节）：
- memcg_global_grid_scan：走查 AH 场景上的 18 点三轴网格（`link.low_kb` [400, 500, 600] × `link.protect_low`
  [True, False] × `group.bg.low_kb` [0, 300, 600]），每轮断言 18 点、换出合计 6784 kB、宿主空闲合计 8800 kB 与
  4 个代表点的 (swapped, free)
- memcg_global_psi_grid：走查 AJ 的 5 步场景（charge 400 / 400 / 400 / 100 / 空）上的 4 点网格
  （`link.min_kb` [200, 300] × `link.low_kb` [400, 500]），每轮断言 4 点的 `global_swapped_kb` / `free_kb` /
  `sys_psi_some_avg10` / `sys_psi_full_avg10` / 峰值 / 动作计数 / `free_floor_kb`，换出合计 8992 kB、some 峰合计 166.0

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_whatif.py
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

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
GRID_SCAN_BUDGET_MS = 3000.0  # 200 轮 × 18 点三轴网格（每点 2 组 3 成员 1 步）
PSI_GRID_BUDGET_MS = 3000.0  # 200 轮 × 4 点两轴网格（每点 1 组 1 成员 5 步）

GRID_SCAN_ROUNDS = 200
PSI_GRID_ROUNDS = 200

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 基准 1：走查 AH 场景的 18 点三轴网格
# ---------------------------------------------------------------------------


def _ah_groups():
    return [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]


def _ah_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def bench_memcg_global_grid_scan() -> None:
    steps = [(0, [MemcgCharge(302, anon_kb=500)])]
    axes = {
        "link.low_kb": [400, 500, 600],
        "link.protect_low": [True, False],
        "group.bg.low_kb": [0, 300, 600],
    }
    start = time.perf_counter()
    swapped_total = 0
    free_total = 0
    for _ in range(GRID_SCAN_ROUNDS):
        res = run_memcg_global_grid(
            _ah_groups(),
            _ah_members,
            steps,
            axes,
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
        assert len(res) == 18
        swapped = res.values("global_swapped_kb")
        free = res.values("free_kb")
        assert sum(swapped) == 6784
        assert sum(free) == 8800
        # 18 点里只挑 6 个代表点逐字段断言，其余点由合计 6784 / 8800 锁定
        p = res.find({"link.low_kb": 400, "link.protect_low": True, "group.bg.low_kb": 600})
        assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (199, 400)
        p = res.find({"link.low_kb": 500, "link.protect_low": True, "group.bg.low_kb": 600})
        assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (300, 450)
        assert p.summary["protected_steps_total"] == 1
        p = res.find({"link.low_kb": 500, "link.protect_low": True, "group.bg.low_kb": 300})
        assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (399, 500)
        p = res.find({"link.low_kb": 500, "link.protect_low": False, "group.bg.low_kb": 600})
        assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (399, 500)
        assert p.summary["global_donor_steps.bg"] == 1
        p = res.find({"link.low_kb": 600, "link.protect_low": True, "group.bg.low_kb": 300})
        assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (599, 600)
        p = res.find({"link.low_kb": 600, "link.protect_low": False, "group.bg.low_kb": 300})
        assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (599, 600)
        assert p.summary["global_donor_steps_total"] == 2
        swapped_total += sum(swapped)
        free_total += sum(free)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 6784 * GRID_SCAN_ROUNDS
    assert free_total == 8800 * GRID_SCAN_ROUNDS
    detail = (
        f"{GRID_SCAN_ROUNDS} iterations × 18-point grid on walkthrough AH "
        f"(link.low_kb [400,500,600] × link.protect_low [True,False] × group.bg.low_kb [0,300,600]), "
        f"avg {elapsed / GRID_SCAN_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // GRID_SCAN_ROUNDS} free_kb per round={free_total // GRID_SCAN_ROUNDS}; "
        f"best swapped=199 (low 400 / protect on / bg.low 600) worst swapped=599 (low 600 / protect off)"
    )
    check_budget("memcg_global_grid_scan", elapsed, GRID_SCAN_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 基准 2：走查 AJ 5 步场景的 4 点两轴网格（整机 PSI 随 min_kb / low_kb 变化）
# ---------------------------------------------------------------------------


def _aj_groups():
    return [MemcgGroupConfig("app")]


def _aj_members():
    return [MemcgMember("app_cache", 101, "app", 500, anon_kb=1_000, state=CACHED)]


def bench_memcg_global_psi_grid() -> None:
    steps = [
        (0, [MemcgCharge(101, anon_kb=400)]),
        (1_000, [MemcgCharge(101, anon_kb=400)]),
        (2_000, [MemcgCharge(101, anon_kb=400)]),
        (3_000, [MemcgCharge(101, anon_kb=100)]),
        (4_000, []),
    ]
    axes = {"link.min_kb": [200, 300], "link.low_kb": [400, 500]}
    start = time.perf_counter()
    swapped_total = 0
    some_end_total = 0.0
    some_peak_total = 0.0
    for _ in range(PSI_GRID_ROUNDS):
        res = run_memcg_global_grid(
            _aj_groups(),
            _aj_members(),
            steps,
            axes,
            config=MemcgConfig(zram_limit_kb=5_000, compress_ratio=2.0),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=600,
        )
        assert len(res) == 4
        swapped = res.values("global_swapped_kb")
        assert swapped == [2196, 2300, 2196, 2300]
        assert res.values("free_kb") == [400, 452, 400, 452]
        assert res.values("zram_peak_kb") == [1096, 1148, 1096, 1148]
        assert res.values("free_floor_kb") == [400, 452, 400, 452]
        assert res.values("sys_psi_some_avg10") == [17.0, 36.0, 23.5, 49.0]
        assert res.values("sys_psi_full_avg10") == [3.0, 3.0, 6.0, 6.0]
        assert res.values("sys_psi_peak_some_avg10") == [34.0, 36.0, 47.0, 49.0]
        assert res.values("sys_psi_peak_full_avg10") == [12.0, 12.0, 24.0, 24.0]
        assert res.values("global_ok_steps") == [1, 0, 1, 0]
        assert res.values("global_kswapd_steps") == [2, 3, 1, 2]
        assert res.values("global_direct_steps") == [2, 2, 3, 3]
        assert res.values("global_donor_steps.app") == [4, 4, 4, 4]
        assert res.values("under_min_steps") == [0, 0, 0, 0]
        swapped_total += sum(swapped)
        some_end_total = round(some_end_total + sum(res.values("sys_psi_some_avg10")), 3)
        some_peak_total = round(
            some_peak_total + sum(res.values("sys_psi_peak_some_avg10")), 3
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 8992 * PSI_GRID_ROUNDS
    assert some_end_total == round(125.5 * PSI_GRID_ROUNDS, 3)
    assert some_peak_total == round(166.0 * PSI_GRID_ROUNDS, 3)
    detail = (
        f"{PSI_GRID_ROUNDS} iterations × 4-point grid on walkthrough AJ 5 steps "
        f"(link.min_kb [200,300] × link.low_kb [400,500]), "
        f"avg {elapsed / PSI_GRID_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // PSI_GRID_ROUNDS} "
        f"psi some end per round={some_end_total / PSI_GRID_ROUNDS:.1f} "
        f"psi some peak per round={some_peak_total / PSI_GRID_ROUNDS:.1f} "
        f"(peak full 12.0 / 12.0 / 24.0 / 24.0)"
    )
    check_budget("memcg_global_psi_grid", elapsed, PSI_GRID_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_global_grid_scan()
    bench_memcg_global_psi_grid()
    if failures:
        print("BENCH MEMCG_GLOBAL_WHATIF FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_WHATIF ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
