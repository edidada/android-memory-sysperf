#!/usr/bin/env python3
"""换出代价推广（scope=all）与代价-收益联合扫描预设微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/swap_cost.py` + `reclaim_sim.SimConfig.swap_cost` 与 `sysperf/cost_benefit.py`：
- swap_cost_all_rounds：1000 轮 × 2 组（`scope="backpressure"` vs `scope="all"`，系数 2.56 / 5.12）
  × 走查 E/F 的 2 步分配序列，断言两组各自的 `psi_peak_some_avg10`（25.0 / 26.0）、
  `swap_compress_ms`（4.0 / 6.0）、`swap_cost_some`（2.0 / 3.0）与一致的换出账本（`swapped_kb=1200`、`kills=0`）
- cost_benefit_grid：500 轮 × 走查 G 的 2×2 代价-收益网格（`some_threshold ∈ {6.0, 20.0}` ×
  `swap_cost_some_per_mb ∈ {0.0, 2.56}`，`compress_ms_per_mb=5.12`、`scope="all"`），
  含 `run_grid` 校验、4 点回放、`CostBenefitRow` 展开与 `pareto()` 前沿计算
- cost_benefit_zram_grid：200 轮 × 走查 I 的 4 轴 4 点网格（`some_threshold=(6.0,)` ×
  `swap_cost_some_per_mb=(2.5,)` × `sim.zram_limit_kb=(300, 2000)` × `sim.compress_ratio=(2.0, 4.0)`，
  `compress_ms_per_mb=5.0`、`scope="all"`），含 zram 行字段（`zram_peak_kb / zram_used_kb`）展开、
  默认帕累托前沿、加入 `zram_peak_kb` 的帕累托前沿与 `CostBenefitReport.score` 排名断言
- cost_benefit_swap_in：1000 轮 × 走查 L 的单点代价-收益扫描（走查 I p3 底配置 + `SwapInConfig(
  page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0)`），断言
  `CostBenefitRow` 的 swap-in 指标（`swap_in_kb=200 / swap_in_pages=50 / swap_in_ms=1.0 /
  swap_in_cost_some=0.0 / swap_in_steps=1`）与换入引发的账本变化（`peak_some=33.418`、
  `swapped_kb=1 400`、`compress_ms=6.836`、`backpressure_compress_ms=3.906`、`zram_peak_kb=600`）
- cost_benefit_queries：查询层吞吐（`CostBenefitReport.pareto / score` 已迁 `whatif_query.py` 公共层）——
  2000 轮 × 走查 I 4 行报告（默认 `pareto()`、`pareto(..., maximize=("zram_peak_kb",))`、
  `score(..., maximize=("zram_peak_kb",))`、`score({"total_reclaimed_kb": 1.0}, maximize=...)`）+
  500 轮 × 24 行合成权衡表（`peak_some = 20 + i` 递增、`compress_ms = 24 − i` 递减：两指标都 minimize 时
  24 行全在前沿，`maximize=("compress_ms",)` 时第 0 行支配其余只剩 1 行；`score = 2i/23` 首 0.0 / 中 0.956522 /
  末 2.0）
- cost_benefit_swap_in_axes：300 轮 × 网格 A（整机 `cost_benefit` 内置 `swap_in.*` 可选轴：
  `swap_in_fault_kb_per_step ∈ {0, 200}` × `swap_in_cost_some_per_mb ∈ {0.0, 2.56}`，底配置 = 走查 L；
  含 4 点回放、默认 `pareto()`、`pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))` 与
  `score({"swapped_kb": 1.0, "compress_ms": 1.0})`；断言换入行快照 / 换入指标与累计换出总量）
- cost_benefit_swap_in_heat_axes：300 轮 × 走查 AA 的 4 点网格（整机 `cost_benefit` 内置 `swap_in_heat.*`
  可选轴：`swap_in_heat_decay ∈ {0.5, 1.0}` × `swap_in_heat_fault_rate ∈ {0.25, 0.5}`，底配置 = 走查 Z +
  PSI / 反压阈值 100 不触发 / 换出代价系数 0；三元组 steps 带访问事件；断言行快照、`swap_in_heat_peak`、
  `swap_in_kb [215,412,262,450]`、默认 `pareto()` 去重为单行、`pareto(..., maximize=("swap_in_kb",))` 4 行、
  `score` minimize 0.0 / 0.4 / 1.676596 / 2.0 与 maximize 0.0 / 1.0×3）

用法（在 code/python 目录下）:
    python benchmarks/bench_cost_benefit.py
"""
from __future__ import annotations

from dataclasses import replace
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.cost_benefit import (  # noqa: E402
    CostBenefitReport,
    CostBenefitRow,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import CACHED  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess  # noqa: E402
from sysperf.swap_cost import SCOPE_ALL, SCOPE_BACKPRESSURE, SwapCostConfig  # noqa: E402
from sysperf.swapin import SwapInConfig  # noqa: E402
from sysperf.swapin_heat import SwapInHeatConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
SWAP_COST_ALL_BUDGET_MS = 1500.0  # 1000 轮 × 2 组 × 2 步（含 scope=all / backpressure 两组 MemorySimulator）
COST_BENEFIT_GRID_BUDGET_MS = 2000.0  # 500 轮 × 2×2 网格（4 点 × 2 步 + pareto）
COST_BENEFIT_ZRAM_GRID_BUDGET_MS = 2500.0  # 200 轮 × 4 轴 4 点网格（4 点 × 2 步 + 2 个 pareto + score）
COST_BENEFIT_SWAP_IN_BUDGET_MS = 1500.0  # 1000 轮 × 单点扫描（1 点 × 2 步 + pareto）
COST_BENEFIT_QUERIES_BUDGET_MS = 2500.0  # 2 000 轮 × 走查 I 4 行查询 + 500 轮 × 24 行合成表查询
COST_BENEFIT_SWAP_IN_AXES_BUDGET_MS = 2500.0  # 300 轮 × 网格 A 4 点（fault × cost_some，4 点 × 2 步 + 2 pareto + score）
COST_BENEFIT_SWAP_IN_HEAT_AXES_BUDGET_MS = 2500.0  # 300 轮 × 走查 AA 4 点（decay × fault_rate，4 点 × 3 步 + 3 pareto + 2 score）

E_STEPS = [(0, 350), (1_000, 350)]

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _e_cfg(scope: str, compress_ms_per_mb: float = 5.12) -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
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
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56,
            compress_ms_per_mb=compress_ms_per_mb,
            scope=scope,
        ),
        swap_total_kb=0,
    )


def _e_process() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


def _zram_cfg() -> SimConfig:
    """走查 I 底配置：走查 E/F 场景 + 系数 2.5 / 5.0（二进制可精确表示）+ mem_total 10 000。"""
    return SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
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
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.5,
            compress_ms_per_mb=5.0,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def bench_swap_cost_all_rounds() -> None:
    """1000 轮 × 2 组（scope=backpressure / all）× 2 步：验证全部换出计代价的只加费用不改账本。"""
    rounds = 1_000
    bp_peak = 0.0
    all_peak = 0.0
    bp_compress = 0.0
    all_compress = 0.0
    bp_cost_some = 0.0
    all_cost_some = 0.0
    start = time.perf_counter()
    for _ in range(rounds):
        sim_bp = MemorySimulator(
            _e_cfg(SCOPE_BACKPRESSURE), [_e_process()], free_kb=600
        )
        s_bp = sim_bp.run(E_STEPS)
        sim_all = MemorySimulator(_e_cfg(SCOPE_ALL), [_e_process()], free_kb=600)
        s_all = sim_all.run(E_STEPS)
        bp_peak += s_bp["psi_peak_some_avg10"]
        all_peak += s_all["psi_peak_some_avg10"]
        bp_compress += s_bp["swap_compress_ms"]
        all_compress += s_all["swap_compress_ms"]
        bp_cost_some += s_bp["swap_cost_some"]
        all_cost_some += s_all["swap_cost_some"]
    elapsed = (time.perf_counter() - start) * 1000.0

    # 逐轮累加的前提：每轮结果完全确定
    assert bp_peak == 25.0 * rounds, bp_peak
    assert all_peak == 26.0 * rounds, all_peak
    assert bp_compress == 4.0 * rounds, bp_compress
    assert all_compress == 6.0 * rounds, all_compress
    assert bp_cost_some == 2.0 * rounds, bp_cost_some
    assert all_cost_some == 3.0 * rounds, all_cost_some
    # 两组回收账本 / 反压账本完全一致（scope 只影响计费）
    for key in (
        "swapped_kb",
        "backpressure_swapped_kb",
        "reclaimed_file_kb",
        "zram_used_kb",
        "min_free_kb",
        "kills",
        "backpressure_steps",
        "backpressure_compress_ms",
        "steps",
    ):
        assert s_bp[key] == s_all[key], key
    assert s_all["swapped_kb"] == 1_200 and s_all["backpressure_swapped_kb"] == 800
    assert s_all["kills"] == 0 and s_all["psi_peak_some_avg10"] == 26.0
    detail = (
        f"{rounds} rounds × 2 groups × 2 steps, avg {elapsed / (rounds * 2):.4f} ms/2-step run; "
        f"bp: peak_some=25.0 compress=4.0 cost_some=2.0; "
        f"all: peak_some=26.0 compress=6.0 cost_some=3.0; swapped_kb=1200 bp_swapped=800 kills=0"
    )
    check_budget("swap_cost_all_rounds", elapsed, SWAP_COST_ALL_BUDGET_MS, detail)


def bench_cost_benefit_grid() -> None:
    """500 轮 × 走查 G 的 2×2 网格：run_grid 回放 + CostBenefitRow 展开 + pareto 前沿。"""
    base = _e_cfg(SCOPE_ALL)
    iterations = 500
    start = time.perf_counter()
    report = None
    for _ in range(iterations):
        report = run_cost_benefit_scan(
            base,
            lambda: [_e_process()],
            E_STEPS,
            some_thresholds=(6.0, 20.0),
            swap_cost_some_per_mb=(0.0, 2.56),
            free_kb=600,
        )
        front = report.pareto()
    elapsed = (time.perf_counter() - start) * 1000.0

    assert report is not None
    assert len(report.rows) == 4
    assert [r.peak_some for r in report.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_compress_ms for r in report.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in report.rows] == [6.0, 6.0, 6.0, 6.0]
    assert [r.swapped_kb for r in report.rows] == [1_200, 1_200, 1_200, 1_200]
    assert [r.kills for r in report.rows] == [0, 0, 0, 0]
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in front] == [
        (6.0, 0.0),
        (20.0, 0.0),
    ]
    detail = (
        f"{iterations} iterations × 2×2 grid (4 points × {len(E_STEPS)} steps + pareto), "
        f"avg {elapsed / (iterations * 4):.4f} ms/point; "
        f"peak_some={[r.peak_some for r in report.rows]} "
        f"bp_compress={[r.backpressure_compress_ms for r in report.rows]} "
        f"pareto={[(r.some_threshold, r.swap_cost_some_per_mb) for r in front]}"
    )
    check_budget("cost_benefit_grid", elapsed, COST_BENEFIT_GRID_BUDGET_MS, detail)


def bench_cost_benefit_zram_grid() -> None:
    """200 轮 × 走查 I 的 4 轴 4 点网格（zram_limit × compress_ratio）+ 两个 pareto + score。"""
    base = _zram_cfg()
    iterations = 200
    start = time.perf_counter()
    report = None
    ranked = None
    front = None
    front_zram = None
    for _ in range(iterations):
        report = run_cost_benefit_scan(
            base,
            lambda: [_e_process()],
            E_STEPS,
            some_thresholds=(6.0,),
            swap_cost_some_per_mb=(2.5,),
            zram_limit_kb=(300, 2_000),
            compress_ratio=(2.0, 4.0),
            free_kb=600,
        )
        front = report.pareto()
        front_zram = report.pareto(
            ("peak_some", "backpressure_compress_ms", "zram_peak_kb")
        )
        ranked = report.score({"peak_some": 1.0, "zram_peak_kb": 1.0})
    elapsed = (time.perf_counter() - start) * 1000.0

    assert report is not None and ranked is not None
    assert len(report.rows) == 4
    assert [(r.zram_limit_kb, r.compress_ratio) for r in report.rows] == [
        (300, 2.0),
        (300, 4.0),
        (2_000, 2.0),
        (2_000, 4.0),
    ]
    assert [r.peak_some for r in report.rows] == [24.465, 24.948, 25.93, 24.948]
    assert [r.swapped_kb for r in report.rows] == [600, 798, 1_200, 798]
    assert [r.backpressure_swapped_kb for r in report.rows] == [400, 532, 800, 532]
    assert [r.compress_ms for r in report.rows] == [2.929, 3.897, 5.859, 3.897]
    assert [r.backpressure_compress_ms for r in report.rows] == [1.953, 2.598, 3.906, 2.598]
    assert [r.zram_peak_kb for r in report.rows] == [300, 197, 600, 197]
    assert [r.zram_used_kb for r in report.rows] == [300, 197, 600, 197]
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front] == [(300, 2.0)]
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front_zram] == [
        (300, 2.0),
        (300, 4.0),
    ]
    assert [(r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked] == [
        (300, 2.0, 0.255583),
        (300, 4.0, 0.329693),
        (2_000, 4.0, 0.329693),
        (2_000, 2.0, 2.0),
    ]
    detail = (
        f"{iterations} iterations × 4-axis 4-point grid (4 points × {len(E_STEPS)} steps "
        f"+ 2 pareto + score), avg {elapsed / (iterations * 4):.4f} ms/point; "
        f"peak_some={[r.peak_some for r in report.rows]} "
        f"swapped={[r.swapped_kb for r in report.rows]} "
        f"zram_peak={[r.zram_peak_kb for r in report.rows]} "
        f"front_zram={[(r.zram_limit_kb, r.compress_ratio) for r in front_zram]} "
        f"ranked={[s for _, s in ranked]}"
    )
    check_budget("cost_benefit_zram_grid", elapsed, COST_BENEFIT_ZRAM_GRID_BUDGET_MS, detail)


def _l_cfg() -> SimConfig:
    """走查 L 底配置：走查 I p3 底配置 + 走查 J 口径的 swap_in（fault 200 / 解压 5.12 / some 代价 0）。"""
    return replace(
        _zram_cfg(),
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=200,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=0.0,
        ),
    )


def bench_cost_benefit_swap_in() -> None:
    """1000 轮 × 走查 L 的单点代价-收益扫描：CostBenefitRow 的 swap-in 指标展开。"""
    base = _l_cfg()
    iterations = 1_000
    start = time.perf_counter()
    report = None
    front = None
    total_q = 0  # peak_some 千分位整数累加（避免浮点累加误差）
    for _ in range(iterations):
        report = run_cost_benefit_scan(
            base,
            lambda: [_e_process()],
            E_STEPS,
            some_thresholds=(6.0,),
            swap_cost_some_per_mb=(2.5,),
            free_kb=600,
        )
        front = report.pareto(("peak_some", "swap_in_ms", "kills"))
        total_q += round(report.rows[0].peak_some * 1000)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert report is not None and front is not None
    assert len(report.rows) == 1
    row = report.rows[0]
    assert (row.some_threshold, row.swap_cost_some_per_mb) == (6.0, 2.5)
    # 步 1：direct → 常规换出 100 + 反压 400（计费 500 → 2.441 / 1.953 / 1.221）some 16.221；
    # 步 2：alloc 350 后 free 350 → 换入 200（释放压缩块 100）→ free 250 < min 300 → direct；
    #   常规换出 500 + 反压 400（计费 900 → 4.395 / 1.953 / 2.197）some 31.221 + 2.197 = 33.418
    assert row.peak_some == 33.418
    assert row.swapped_kb == 1_400 and row.backpressure_swapped_kb == 800
    assert row.reclaimed_file_kb == 200
    assert row.compress_ms == 6.836 and row.backpressure_compress_ms == 3.906
    assert row.kills == 0 and row.backpressure_steps == 2
    assert row.zram_peak_kb == 600 and row.zram_used_kb == 600
    assert row.total_reclaimed_kb == 1_600
    assert row.swap_in_kb == 200 and row.swap_in_pages == 50
    assert row.swap_in_ms == 1.0 and row.swap_in_cost_some == 0.0
    assert row.swap_in_steps == 1
    assert front == [row]
    assert total_q == 33418 * iterations
    detail = (
        f"{iterations} iterations × single-point scan (1 point × {len(E_STEPS)} steps + pareto), "
        f"avg {elapsed / iterations * 1000.0:.2f} us/scan; "
        f"peak_some={row.peak_some} swapped_kb={row.swapped_kb} "
        f"compress_ms={row.compress_ms} bp_compress_ms={row.backpressure_compress_ms} "
        f"swap_in_kb={row.swap_in_kb} swap_in_pages={row.swap_in_pages} "
        f"swap_in_ms={row.swap_in_ms} swap_in_cost_some={row.swap_in_cost_some} "
        f"zram_peak_kb={row.zram_peak_kb}"
    )
    check_budget("cost_benefit_swap_in", elapsed, COST_BENEFIT_SWAP_IN_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 查询层吞吐：CostBenefitReport.pareto / score（已迁 whatif_query.py 公共层）
# ---------------------------------------------------------------------------

SYNTH_ROWS = 24  # 合成权衡表行数（peak_some = 20 + i 递增、compress_ms = 24 − i 递减）


def _synthetic_report(n: int = SYNTH_ROWS) -> CostBenefitReport:
    """24 行合成代价-收益表：逐行权衡互不支配；查询只读 `rows`，`grid` 传 None。"""
    rows = tuple(
        CostBenefitRow(
            some_threshold=6.0 + i,
            swap_cost_some_per_mb=0.0,
            peak_some=20.0 + i,
            swapped_kb=1_000,
            backpressure_swapped_kb=0,
            reclaimed_file_kb=0,
            compress_ms=24.0 - i,
            backpressure_compress_ms=0.0,
            kills=0,
            backpressure_steps=0,
        )
        for i in range(n)
    )
    return CostBenefitReport(
        grid=None,  # type: ignore[arg-type]
        some_thresholds=tuple(6.0 + i for i in range(n)),
        swap_cost_some_per_mb=(0.0,),
        rows=rows,
    )


def bench_cost_benefit_queries() -> None:
    """查询层吞吐：2 000 轮 × 走查 I 4 行报告 + 500 轮 × 24 行合成权衡表（pareto / pareto maximize / score）。"""
    report_i = run_cost_benefit_scan(
        _zram_cfg(),
        lambda: [_e_process()],
        E_STEPS,
        some_thresholds=(6.0,),
        swap_cost_some_per_mb=(2.5,),
        zram_limit_kb=(300, 2_000),
        compress_ratio=(2.0, 4.0),
        free_kb=600,
    )
    synth = _synthetic_report()
    iterations_i = 2_000
    iterations_synth = 500
    front_total = 0
    score_q_total = 0
    start = time.perf_counter()
    for _ in range(iterations_i):
        # 走查 I：默认前沿 [p1]；maximize zram_peak_kb 前沿 [p1, p3]；
        #   maximize 排名 p1 0.744417 → p3 1.0 → p2 / p4 1.329693；total_reclaimed maximize p3 0.0 → p1 1.0
        front = report_i.pareto()
        assert [(r.zram_limit_kb, r.compress_ratio) for r in front] == [(300, 2.0)]
        front_zmax = report_i.pareto(
            ("peak_some", "zram_peak_kb"), maximize=("zram_peak_kb",)
        )
        assert [(r.zram_limit_kb, r.compress_ratio) for r in front_zmax] == [
            (300, 2.0),
            (2_000, 2.0),
        ]
        ranked = report_i.score(
            {"peak_some": 1.0, "zram_peak_kb": 1.0}, maximize=("zram_peak_kb",)
        )
        assert [s for _, s in ranked] == [0.744417, 1.0, 1.329693, 1.329693]
        assert (ranked[0][0].zram_limit_kb, ranked[0][0].compress_ratio) == (300, 2.0)
        ranked_rec = report_i.score(
            {"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",)
        )
        assert [s for _, s in ranked_rec] == [0.0, 0.67, 0.67, 1.0]
        assert (
            ranked_rec[0][0].zram_limit_kb,
            ranked_rec[0][0].compress_ratio,
        ) == (2_000, 2.0)
        front_total += len(front) + len(front_zmax)
        score_q_total += round(ranked[0][1] * 1_000_000)
    for _ in range(iterations_synth):
        # 合成 24 行表：minimize 两指标 → 24 行全在前沿；maximize compress_ms → 第 0 行支配其余；
        #   score = 2i/23（首 0.0、i=11 0.956522、i=12 1.043478、末 2.0）
        front_all = synth.pareto(("peak_some", "compress_ms"))
        assert len(front_all) == SYNTH_ROWS
        front_best = synth.pareto(
            ("peak_some", "compress_ms"), maximize=("compress_ms",)
        )
        assert len(front_best) == 1 and front_best[0] is synth.rows[0]
        ranked_synth = synth.score(
            {"peak_some": 1.0, "compress_ms": 1.0}, maximize=("compress_ms",)
        )
        assert ranked_synth[0][1] == 0.0 and ranked_synth[11][1] == 0.956522
        assert ranked_synth[12][1] == 1.043478 and ranked_synth[-1][1] == 2.0
        front_total += len(front_all) + len(front_best)
        score_q_total += round(ranked_synth[-1][1] * 1_000_000)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert front_total == 3 * iterations_i + (SYNTH_ROWS + 1) * iterations_synth
    assert score_q_total == 744417 * iterations_i + 2_000_000 * iterations_synth
    detail = (
        f"{iterations_i} iterations x walkthrough I 4-row report (pareto + pareto maximize + "
        f"2 score) + {iterations_synth} iterations x {SYNTH_ROWS}-row synthetic trade-off table "
        f"(pareto {SYNTH_ROWS}-row front + pareto maximize + score), "
        f"avg {elapsed / (iterations_i + iterations_synth) * 1000.0:.2f} us/iter; "
        f"i_front=1 i_front_zmax=2 i_top_score=0.744417 i_rec_top=0.0 "
        f"synth_front={SYNTH_ROWS} synth_front_max=1 synth_mid=0.956522 synth_last=2.0"
    )
    check_budget("cost_benefit_queries", elapsed, COST_BENEFIT_QUERIES_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 整机 cost_benefit 内置 swap_in.* 可选轴（7.16）：网格 A（fault × cost_some 4 点）
# ---------------------------------------------------------------------------


def bench_cost_benefit_swap_in_axes() -> None:
    """300 轮 × 网格 A：`swap_in_fault_kb_per_step × swap_in_cost_some_per_mb` 4 点（内置换入轴）。"""
    base = _l_cfg()
    iterations = 300
    start = time.perf_counter()
    report = None
    front = None
    front_swap = None
    ranked = None
    swapped_total = 0
    for _ in range(iterations):
        report = run_cost_benefit_scan(
            base,
            lambda: [_e_process()],
            E_STEPS,
            some_thresholds=(6.0,),
            swap_cost_some_per_mb=(2.5,),
            swap_in_fault_kb_per_step=(0, 200),
            swap_in_cost_some_per_mb=(0.0, 2.56),
            free_kb=600,
        )
        front = report.pareto()
        front_swap = report.pareto(
            ("peak_some", "swapped_kb"), maximize=("swapped_kb",)
        )
        ranked = report.score({"swapped_kb": 1.0, "compress_ms": 1.0})
        swapped_total += sum(r.swapped_kb for r in report.rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert report is not None
    assert front is not None and front_swap is not None and ranked is not None
    assert len(report.rows) == 4
    assert report.swap_in_page_kb == ()
    assert report.swap_in_fault_kb_per_step == (0, 200)
    assert report.swap_in_decompress_ms_per_mb == ()
    assert report.swap_in_cost_some_per_mb == (0.0, 2.56)
    assert [
        (r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb) for r in report.rows
    ] == [(0, 0.0), (0, 2.56), (200, 0.0), (200, 2.56)]
    assert [r.peak_some for r in report.rows] == [25.93, 25.93, 33.418, 33.918]
    assert [r.swapped_kb for r in report.rows] == [1_200, 1_200, 1_400, 1_400]
    assert [r.compress_ms for r in report.rows] == [5.859, 5.859, 6.836, 6.836]
    assert [r.swap_in_kb for r in report.rows] == [0, 0, 200, 200]
    assert [r.swap_in_pages for r in report.rows] == [0, 0, 50, 50]
    assert [r.swap_in_ms for r in report.rows] == [0.0, 0.0, 1.0, 1.0]
    assert [r.swap_in_cost_some for r in report.rows] == [0.0, 0.0, 0.0, 0.5]
    assert [r.swap_in_steps for r in report.rows] == [0, 0, 1, 1]
    # 未扫的 page_kb / decompress 轴快照取 base.swap_in（4 / 5.12）
    assert all(r.swap_in_page_kb == 4 for r in report.rows)
    assert all(r.swap_in_decompress_ms_per_mb == 5.12 for r in report.rows)
    assert [r.swap_in_fault_kb_per_step for r in front] == [0]
    assert [(r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb) for r in front_swap] == [
        (0, 0.0),
        (200, 0.0),
    ]
    assert [s for _, s in ranked] == [0.0, 0.0, 2.0, 2.0]
    # 每轮换出总量 1 200 + 1 200 + 1 400 + 1 400 = 5 200
    assert swapped_total == 5_200 * iterations
    detail = (
        f"{iterations} iterations × grid A 4 points (fault × cost_some, "
        f"4 points × {len(E_STEPS)} steps + 2 pareto + score), "
        f"avg {elapsed / (iterations * 4):.4f} ms/point; "
        f"peak_some={[r.peak_some for r in report.rows]} "
        f"swapped={[r.swapped_kb for r in report.rows]} "
        f"swap_in_kb={[r.swap_in_kb for r in report.rows]} "
        f"swap_in_pages={[r.swap_in_pages for r in report.rows]} "
        f"swap_in_ms={[r.swap_in_ms for r in report.rows]} "
        f"swap_in_cost_some={[r.swap_in_cost_some for r in report.rows]} "
        f"front={[r.swap_in_fault_kb_per_step for r in front]} "
        f"front_swap={[(r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb) for r in front_swap]} "
        f"ranked={[s for _, s in ranked]}"
    )
    check_budget(
        "cost_benefit_swap_in_axes",
        elapsed,
        COST_BENEFIT_SWAP_IN_AXES_BUDGET_MS,
        detail,
    )


def _heat_cfg() -> SimConfig:
    """走查 AA 底配置：走查 Z（swap_in 解压 5.12 + 热度 0.5 / 0.5）+ PSI / 反压阈值 100 不触发 / 换出代价系数 0。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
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
            swap_cost_some_per_mb=0.0,
            compress_ms_per_mb=0.0,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=0,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=0.0,
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )


def _heat_process() -> SimProcess:
    return SimProcess(
        "com.example.cached",
        100,
        900,
        anon_kb=700,
        file_kb=0,
        state=CACHED,
        swapped_kb=600,
        zram_kb=300,
    )


HEAT_STEPS = [(0, 0, [(100, 600)]), (1_000, 0), (2_000, 0, [(100, 150)])]
HEAT_EXPECTED_IN_KB = [215, 412, 262, 450]
HEAT_EXPECTED_PAGES = [55, 103, 66, 113]
HEAT_EXPECTED_MS = [1.075, 2.06, 1.31, 2.25]
HEAT_EXPECTED_ZRAM = [193, 94, 169, 75]


def bench_cost_benefit_swap_in_heat_axes() -> None:
    """300 轮 × 走查 AA 4 点：`swap_in_heat_decay × swap_in_heat_fault_rate`（内置换入热度轴 + 访问事件 steps）。"""
    iterations = 300
    start = time.perf_counter()
    report = None
    front_default = None
    front_all = None
    front_cost = None
    ranked = None
    ranked_max = None
    in_kb_total = 0
    for _ in range(iterations):
        report = run_cost_benefit_scan(
            _heat_cfg(),
            lambda: [_heat_process()],
            HEAT_STEPS,
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            swap_in_heat_decay=(0.5, 1.0),
            swap_in_heat_fault_rate=(0.25, 0.5),
            free_kb=1_000,
        )
        front_default = report.pareto()
        front_all = report.pareto(
            ("swap_in_kb", "swap_in_ms"), maximize=("swap_in_kb",)
        )
        front_cost = report.pareto(("swap_in_kb", "swap_in_ms"))
        ranked = report.score({"swap_in_kb": 1.0, "swap_in_ms": 1.0})
        ranked_max = report.score(
            {"swap_in_kb": 1.0, "swap_in_ms": 1.0}, maximize=("swap_in_kb",)
        )
        in_kb_total += sum(r.swap_in_kb for r in report.rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert report is not None
    assert front_default is not None and front_all is not None and front_cost is not None
    assert ranked is not None and ranked_max is not None
    assert len(report.rows) == 4
    assert report.swap_in_heat_decay == (0.5, 1.0)
    assert report.swap_in_heat_fault_rate == (0.25, 0.5)
    rows = report.rows
    assert [(r.swap_in_heat_decay, r.swap_in_heat_fault_rate) for r in rows] == [
        (0.5, 0.25),
        (0.5, 0.5),
        (1.0, 0.25),
        (1.0, 0.5),
    ]
    assert [r.swap_in_kb for r in rows] == HEAT_EXPECTED_IN_KB
    assert [r.swap_in_pages for r in rows] == HEAT_EXPECTED_PAGES
    assert [r.swap_in_ms for r in rows] == HEAT_EXPECTED_MS
    assert [r.swap_in_steps for r in rows] == [2, 2, 2, 2]
    assert [r.swap_in_heat_peak for r in rows] == [1.0] * 4
    assert [r.zram_used_kb for r in rows] == HEAT_EXPECTED_ZRAM
    assert [r.peak_some for r in rows] == [0.0] * 4
    assert [r.swapped_kb for r in rows] == [0] * 4
    assert [r.kills for r in rows] == [0] * 4
    assert all(r.swap_in_page_kb == 4 for r in rows)
    assert all(r.swap_in_fault_kb_per_step == 0 for r in rows)
    assert all(r.swap_in_decompress_ms_per_mb == 5.12 for r in rows)
    assert [r for r in front_default] == [rows[0]]
    assert front_all == list(rows)
    assert front_cost == [rows[0]]
    assert [(r.swap_in_heat_decay, r.swap_in_heat_fault_rate, s) for r, s in ranked] == [
        (0.5, 0.25, 0.0),
        (1.0, 0.25, 0.4),
        (0.5, 0.5, 1.676596),
        (1.0, 0.5, 2.0),
    ]
    assert [(r.swap_in_heat_decay, r.swap_in_heat_fault_rate, s) for r, s in ranked_max] == [
        (0.5, 0.25, 1.0),
        (0.5, 0.5, 1.0),
        (1.0, 0.25, 1.0),
        (1.0, 0.5, 1.0),
    ]
    # 每轮换入合计 1 339 kB
    assert in_kb_total == 1_339 * iterations
    detail = (
        f"{iterations} iterations × walkthrough AA 4 points (decay × fault_rate, "
        f"4 points × {len(HEAT_STEPS)} access-event steps + 3 pareto + 2 score), "
        f"avg {elapsed / (iterations * 4):.4f} ms/point; "
        f"swap_in_kb={[r.swap_in_kb for r in rows]} "
        f"swap_in_pages={[r.swap_in_pages for r in rows]} "
        f"swap_in_ms={[r.swap_in_ms for r in rows]} "
        f"zram_used={[r.zram_used_kb for r in rows]} "
        f"ranked={[s for _, s in ranked]} ranked_max={[s for _, s in ranked_max]}"
    )
    check_budget(
        "cost_benefit_swap_in_heat_axes",
        elapsed,
        COST_BENEFIT_SWAP_IN_HEAT_AXES_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_swap_cost_all_rounds()
    bench_cost_benefit_grid()
    bench_cost_benefit_zram_grid()
    bench_cost_benefit_swap_in()
    bench_cost_benefit_queries()
    bench_cost_benefit_swap_in_axes()
    bench_cost_benefit_swap_in_heat_axes()
    if failures:
        print("BENCH COST_BENEFIT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH COST_BENEFIT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
