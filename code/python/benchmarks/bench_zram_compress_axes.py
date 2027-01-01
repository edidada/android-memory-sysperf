#!/usr/bin/env python3
"""`zram_compress.*` what-if 轴 + 整机 `cost_benefit` 内置 zram 压缩轴微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `lmkd_whatif.run_grid` 的第八种轴写法 `zram_compress.<字段>` 与
`cost_benefit.run_cost_benefit_scan` 的 5 个 zram 压缩可选轴（knowledge/12 7.20 节）：
- zram_compress_axis_grid：走查 AD 的 4 点网格（`zram_compress.order ∈ {adj, cost}` ×
  `zram_compress.compress_ms_per_mb ∈ {0.0, 5.12}`，costly c=0.5 adj 950 / cheap c=1.0 adj 900，
  free 500、alloc 100）：断言 `swapped_kb == [300, 300, 150, 150]`、
  `zram_compress_ms == [1.5, 2.25, 0.0, 0.75]`；每轮换出 300×2 + 150×2 = 900 kB、压缩 4.5 ms
- zram_compress_cost_benefit：走查 AF 的 cost_benefit 4 行（同两轴，psi 每步 kswapd +8.0、反压阈值 100
  不触发、swap_cost 系数全 0）：断言行 `zram_compress_ms == [1.5, 2.25, 0.0, 0.75]`、
  `zram_peak_kb == [200, 200, 50, 50]`、`peak_some == 8.0`、`compress_ms == 0.0` 与 5 个轴快照；
  每轮 zram 压缩合计 4.5 ms、换出合计 900 kB

用法（在 code/python 目录下）:
    python benchmarks/bench_zram_compress_axes.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.cost_benefit import run_cost_benefit_scan  # noqa: E402
from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.lmkd_whatif import run_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig  # noqa: E402
from sysperf.zram_compress import ZramCompressConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
ZRAM_AXIS_GRID_BUDGET_MS = 3000.0  # 200 轮 × 走查 AD 4 点网格（2 进程 1 步）
ZRAM_COST_BENEFIT_BUDGET_MS = 4000.0  # 100 轮 × 走查 AF cost_benefit 4 行（含 psi 动态）

GRID_ROUNDS = 200
COST_BENEFIT_ROUNDS = 100

BASE = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)
# 走查 AD / AF 期望值：换出 [300, 300, 150, 150]、zram [200, 200, 50, 50]、
# 非线性压缩 [1.5, 2.25, 0.0, 0.75]（合计 4.5 ms / 900 kB 每轮）
EXPECTED_SWAPPED = [300, 300, 150, 150]
EXPECTED_ZRAM = [200, 200, 50, 50]
EXPECTED_COMPRESS_MS = [1.5, 2.25, 0.0, 0.75]

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _pair() -> list[SimProcess]:
    """costly（adj 950、c=0.5）与 cheap（adj 900、c=1.0）各 600 kB 匿名页。"""
    return [
        SimProcess(
            "com.example.costly",
            100,
            950,
            anon_kb=600,
            file_kb=0,
            state=CACHED,
            compressibility=0.5,
        ),
        SimProcess(
            "com.example.cheap",
            101,
            900,
            anon_kb=600,
            file_kb=0,
            state=CACHED,
            compressibility=1.0,
        ),
    ]


def _whatif_cfg() -> SimConfig:
    """走查 AD 底座（无 psi）：mem 20 000、low 500、min 300、zram 2 000、ratio 3.0、zram_compress 基准系数。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_total_kb=0,
        zram_compress=ZramCompressConfig(order="adj", **BASE),
    )


def bench_zram_compress_axis_grid() -> None:
    axes = {
        "zram_compress.order": ("adj", "cost"),
        "zram_compress.compress_ms_per_mb": (0.0, 5.12),
    }
    start = time.perf_counter()
    swapped_total = 0
    compress_total = 0.0
    last_points = None
    for _ in range(GRID_ROUNDS):
        grid = run_grid(_whatif_cfg(), _pair, [(0, 100)], axes, free_kb=500)
        assert grid.axis_names == ("zram_compress.order", "zram_compress.compress_ms_per_mb")
        assert grid.values("swapped_kb") == EXPECTED_SWAPPED
        assert grid.values("zram_used_kb") == EXPECTED_ZRAM
        assert grid.values("zram_peak_kb") == EXPECTED_ZRAM
        assert grid.values("zram_compress_ms") == EXPECTED_COMPRESS_MS
        assert grid.values("zram_decompress_ms") == [0.0, 0.0, 0.0, 0.0]
        assert grid.values("min_free_kb") == [500, 500, 500, 500]
        assert grid.values("kills") == [0, 0, 0, 0]
        swapped_total += sum(grid.values("swapped_kb"))
        compress_total += sum(grid.values("zram_compress_ms"))
        last_points = len(grid)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_points == 4
    assert swapped_total == 900 * GRID_ROUNDS
    assert abs(compress_total - 4.5 * GRID_ROUNDS) < 1e-6
    detail = (
        f"{GRID_ROUNDS} iterations × walkthrough AD 4-point grid "
        f"(order × compress_ms_per_mb, 2 processes, 1 step), "
        f"avg {elapsed / GRID_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // GRID_ROUNDS} "
        f"zram_compress_ms per round={compress_total / GRID_ROUNDS:.1f} "
        f"values compress={EXPECTED_COMPRESS_MS} swapped={EXPECTED_SWAPPED}"
    )
    check_budget("zram_compress_axis_grid", elapsed, ZRAM_AXIS_GRID_BUDGET_MS, detail)


def _cost_benefit_cfg() -> SimConfig:
    """走查 AF 底座：psi 每步 kswapd +8.0、反压阈值 100（不触发）、swap_cost 系数全 0。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=100.0, full_threshold=100.0, target_margin_kb=0
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0, compress_ms_per_mb=0.0, scope=SCOPE_ALL
        ),
        swap_total_kb=0,
        zram_compress=ZramCompressConfig(order="adj", **BASE),
    )


def bench_zram_compress_cost_benefit() -> None:
    start = time.perf_counter()
    swapped_total = 0
    compress_total = 0.0
    last_rows = 0
    for _ in range(COST_BENEFIT_ROUNDS):
        report = run_cost_benefit_scan(
            _cost_benefit_cfg(),
            _pair,
            [(0, 100)],
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            zram_compress_order=("adj", "cost"),
            zram_compress_compress_ms_per_mb=(0.0, 5.12),
            free_kb=500,
        )
        assert report.zram_compress_order == ("adj", "cost")
        assert report.zram_compress_compress_ms_per_mb == (0.0, 5.12)
        assert report.zram_compress_incompressible_ms_per_mb == ()
        rows = report.rows
        assert [r.zram_compress_ms for r in rows] == EXPECTED_COMPRESS_MS
        assert [r.zram_decompress_ms for r in rows] == [0.0, 0.0, 0.0, 0.0]
        assert [r.swapped_kb for r in rows] == EXPECTED_SWAPPED
        assert [r.zram_peak_kb for r in rows] == EXPECTED_ZRAM
        assert [r.zram_compress_order for r in rows] == ["adj", "adj", "cost", "cost"]
        assert [r.zram_compress_compress_ms_per_mb for r in rows] == [0.0, 5.12, 0.0, 5.12]
        assert [r.zram_compress_incompressible_ms_per_mb for r in rows] == [10.24] * 4
        assert [r.peak_some for r in rows] == [8.0] * 4
        assert [r.compress_ms for r in rows] == [0.0] * 4
        assert [r.kills for r in rows] == [0] * 4
        swapped_total += sum(r.swapped_kb for r in rows)
        compress_total += sum(r.zram_compress_ms for r in rows)
        last_rows = len(rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last_rows == 4
    assert swapped_total == 900 * COST_BENEFIT_ROUNDS
    assert abs(compress_total - 4.5 * COST_BENEFIT_ROUNDS) < 1e-6
    detail = (
        f"{COST_BENEFIT_ROUNDS} iterations × walkthrough AF cost_benefit 4 rows "
        f"(zram_compress_order × zram_compress_compress_ms_per_mb), "
        f"avg {elapsed / COST_BENEFIT_ROUNDS:.4f} ms/round; "
        f"zram_compress_ms per round={compress_total / COST_BENEFIT_ROUNDS:.1f} "
        f"swapped_kb per round={swapped_total // COST_BENEFIT_ROUNDS} "
        f"peak_some=8.0 compress_ms=0.0 snapshot incompressible=10.24"
    )
    check_budget("zram_compress_cost_benefit", elapsed, ZRAM_COST_BENEFIT_BUDGET_MS, detail)


def main() -> int:
    bench_zram_compress_axis_grid()
    bench_zram_compress_cost_benefit()
    if failures:
        print("BENCH ZRAM_COMPRESS_AXES FAILED: " + "; ".join(failures))
        return 1
    print("BENCH ZRAM_COMPRESS_AXES ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
