"""代价-收益联合扫描预设（`sysperf/cost_benefit.py`）测试（knowledge/12 7.10 节）。

覆盖：参数校验（缺 `psi_backpressure` / 缺 `swap_cost` / 空取值序列）、
2×2 手算走查 G（`some_threshold ∈ {6.0, 20.0}` × `swap_cost_some_per_mb ∈ {0.0, 2.56}`，`compress_ms_per_mb=5.12`、
`scope="all"`，走查 E/F 的进程与 2 步分配）：四点的 `peak_some / swapped_kb / backpressure_swapped_kb /
backpressure_compress_ms / compress_ms / kills / backpressure_steps` 全字段手算断言；
默认帕累托前沿（`peak_some` + `backpressure_compress_ms` + `kills`）为 `(6.0, 0.0)` 与 `(20.0, 0.0)`；
自定义指标（只看 `compress_ms` / 只看 `swapped_kb`）的前沿与去重；`find` / `rows_by_threshold` / `total_reclaimed_kb`；
`grid.marginal` 主效应（阈值下调 7.0 点、代价系数抬升 3.0 点）与 `grid.pivot` 交叉表；两次扫描结果一致。
"""
import pytest

from sysperf.cost_benefit import (
    DEFAULT_SOME_THRESHOLDS,
    DEFAULT_SWAP_COST_SOME_PER_MB,
    PARETO_METRICS,
    CostBenefitRow,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import CACHED
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig


def _scan_cfg(*, swap_cost_some_per_mb: float = 0.0) -> SimConfig:
    """走查 G 底配置：走查 E/F 场景 + swap_cost(scope=all, compress_ms_per_mb=5.12)。"""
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
            swap_cost_some_per_mb=swap_cost_some_per_mb,
            compress_ms_per_mb=5.12,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def _proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


STEPS = [(0, 350), (1_000, 350)]


def _run_2x2():
    return run_cost_benefit_scan(
        _scan_cfg(),
        lambda: [_proc()],
        STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def test_cost_benefit_scan_validation():
    # 缺 psi_backpressure
    base_no_bp = SimConfig(
        psi=PsiDynamicsConfig(), swap_cost=SwapCostConfig(compress_ms_per_mb=5.12)
    )
    with pytest.raises(ValueError, match="psi_backpressure"):
        run_cost_benefit_scan(base_no_bp, lambda: [_proc()], STEPS, free_kb=600)
    # 缺 swap_cost
    base_no_cost = SimConfig(
        psi=PsiDynamicsConfig(),
        psi_backpressure=PsiBackpressureConfig(some_threshold=6.0, target_margin_kb=200),
    )
    with pytest.raises(ValueError, match="swap_cost"):
        run_cost_benefit_scan(base_no_cost, lambda: [_proc()], STEPS, free_kb=600)
    # 空取值序列
    base = _scan_cfg()
    with pytest.raises(ValueError, match="some_thresholds"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, some_thresholds=(), free_kb=600
        )
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_cost_some_per_mb=(), free_kb=600
        )
    # 预设默认常量
    assert DEFAULT_SOME_THRESHOLDS == (6.0, 10.0, 20.0)
    assert DEFAULT_SWAP_COST_SOME_PER_MB == (0.0, 1.28, 2.56)
    assert PARETO_METRICS == ("peak_some", "backpressure_compress_ms", "kills")


def test_cost_benefit_walkthrough_g_four_points():
    """走查 G：2×2 网格四点全字段手算（`compress_ms_per_mb=5.12`、`scope="all"`）。"""
    report = _run_2x2()
    assert len(report) == 4
    assert report.some_thresholds == (6.0, 20.0)
    assert report.swap_cost_some_per_mb == (0.0, 2.56)

    # 网格顺序：some_threshold 外层、swap_cost_some_per_mb 内层
    a, b, c, d = report.rows
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in report.rows] == [
        (6.0, 0.0),
        (6.0, 2.56),
        (20.0, 0.0),
        (20.0, 2.56),
    ]

    # A (6.0, 0.0)：走查 E + 全部换出压缩耗时（压缩系数 5.12）
    #   每步反压换出 400：some 15.0 → 23.0；swap_compress_ms = 1200*5.12/1024 = 6.0（反压 4.0）
    assert a.peak_some == 23.0
    assert a.swapped_kb == 1_200 and a.backpressure_swapped_kb == 800
    assert a.reclaimed_file_kb == 200
    assert a.compress_ms == 6.0 and a.backpressure_compress_ms == 4.0
    assert a.kills == 0 and a.backpressure_steps == 2
    assert a.total_reclaimed_kb == 1_400

    # B (6.0, 2.56)：每步计费 500 / 700 kB → some +1.25 / +1.75：15.0 → 16.25 → 26.0
    assert b.peak_some == 26.0
    assert b.swapped_kb == 1_200 and b.backpressure_swapped_kb == 800
    assert b.reclaimed_file_kb == 200
    assert b.compress_ms == 6.0 and b.backpressure_compress_ms == 4.0
    assert b.kills == 0 and b.backpressure_steps == 2

    # C (20.0, 0.0)：第 1 步 some 15.0 < 20 不触发反压（只常规换出 100）；
    #   第 2 步 direct 常规换出 700 + 反压 400 = 1100 → free 700、some 30.0
    #   swap_compress_ms = 100*5.12/1024 + 1100*5.12/1024 = 0.5 + 5.5 = 6.0（反压仅第 2 步 2.0）
    assert c.peak_some == 30.0
    assert c.swapped_kb == 1_200 and c.backpressure_swapped_kb == 400
    assert c.reclaimed_file_kb == 200
    assert c.compress_ms == 6.0 and c.backpressure_compress_ms == 2.0
    assert c.kills == 0 and c.backpressure_steps == 1

    # D (20.0, 2.56)：第 1 步计费 100 kB → +0.25（15.0 → 15.25）；第 2 步 observe +15 → 30.25，
    #   计费 1100 kB → +2.75 → 33.0
    assert d.peak_some == 33.0
    assert d.swapped_kb == 1_200 and d.backpressure_swapped_kb == 400
    assert d.reclaimed_file_kb == 200
    assert d.compress_ms == 6.0 and d.backpressure_compress_ms == 2.0
    assert d.kills == 0 and d.backpressure_steps == 1

    # 反压阈值越低 → some 峰值越低，但反压提前换出的压缩耗时越高（4.0 vs 2.0）
    assert report.find(6.0, 0.0) is a and report.find(20.0, 2.56) is d
    assert [r.peak_some for r in report.rows_by_threshold(6.0)] == [23.0, 26.0]
    assert [r.peak_some for r in report.rows_by_threshold(20.0)] == [30.0, 33.0]
    with pytest.raises(KeyError):
        report.find(7.0, 0.0)
    with pytest.raises(KeyError):
        report.rows_by_threshold(7.0)


def test_cost_benefit_pareto_front_and_metric_variants():
    report = _run_2x2()
    # 默认指标 (peak_some, backpressure_compress_ms, kills)：
    #   A (23.0, 4.0, 0) 支配 B (26.0, 4.0, 0)；C (30.0, 2.0, 0) 支配 D (33.0, 2.0, 0)；
    #   A 与 C 之间是真实权衡（更低 some 峰值 vs 更低反压压缩耗时）→ 前沿 = [A, C]
    front = report.pareto()
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in front] == [
        (6.0, 0.0),
        (20.0, 0.0),
    ]
    assert all(isinstance(r, CostBenefitRow) for r in front)

    # 只看 (peak_some, compress_ms)：总压缩耗时四点都是 6.0 → A 的 23.0 支配其余三点
    front2 = report.pareto(("peak_some", "compress_ms"))
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in front2] == [(6.0, 0.0)]

    # 只看 swapped_kb：四点都是 1200 → 指标向量完全相同，只保留最先出现的 A
    front3 = report.pareto(("swapped_kb",))
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in front3] == [(6.0, 0.0)]

    with pytest.raises(ValueError, match="metrics"):
        report.pareto(())
    with pytest.raises(ValueError, match="bogus"):
        report.pareto(("bogus",))


def test_cost_benefit_grid_marginal_and_pivot():
    report = _run_2x2()
    grid = report.grid
    # 阈值主效应：6.0 → (23.0+26.0)/2 = 24.5；20.0 → (30.0+33.0)/2 = 31.5（均值低 7.0）
    assert grid.marginal("backpressure.some_threshold", "psi_peak_some_avg10") == {
        6.0: 24.5,
        20.0: 31.5,
    }
    # 代价系数主效应：0.0 → (23.0+30.0)/2 = 26.5；2.56 → (26.0+33.0)/2 = 29.5
    #   抬升 3.0 = 1200 kB × 2.56/1024（总换出量固定的线性代价）
    assert grid.marginal("swap_cost.swap_cost_some_per_mb", "psi_peak_some_avg10") == {
        0.0: 26.5,
        2.56: 29.5,
    }
    assert grid.pivot(
        "backpressure.some_threshold", "swap_cost.swap_cost_some_per_mb", "psi_peak_some_avg10"
    ) == {
        (6.0, 0.0): 23.0,
        (6.0, 2.56): 26.0,
        (20.0, 0.0): 30.0,
        (20.0, 2.56): 33.0,
    }
    # 反压压缩耗时主效应：阈值 6.0 平均 (4.0+4.0)/2 = 4.0；20.0 平均 (2.0+2.0)/2 = 2.0
    assert grid.marginal("backpressure.some_threshold", "backpressure_compress_ms") == {
        6.0: 4.0,
        20.0: 2.0,
    }


def test_cost_benefit_scan_is_deterministic():
    first = _run_2x2()
    second = _run_2x2()
    assert first.rows == second.rows
    assert first.grid.points == second.grid.points
