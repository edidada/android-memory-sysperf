"""PSI 反压换出代价建模测试（knowledge/12 7.9 节）。

覆盖：代价系数默认值与校验、`PsiBackpressure.swap_cost_some / compress_ms` 折算、
`PsiDynamics.add_some`（封顶 / 峰值 / 不改 full 与连续 direct 计数 / 负增量报错）、
走查 E（无反压代价基线 vs 2.56 / 5.12 代价系数：some 15→16 / 23→25、压缩耗时 0→4.0 ms）、
代价把 `psi_level` 从 none 抬到 low、反压只回收文件页没有换出时不计代价、
`lmkd_whatif` 新轴 `backpressure.compress_ms_per_mb` 的网格联动。
"""
import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd_whatif import BACKPRESSURE_FIELDS, normalize_axis, run_grid
from sysperf.psi_dynamics import (
    PsiBackpressure,
    PsiBackpressureConfig,
    PsiDynamics,
    PsiDynamicsConfig,
)
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD


# ---------------------------------------------------------------------------
# 纯配置 / 纯函数
# ---------------------------------------------------------------------------


def test_backpressure_cost_defaults_and_validation():
    default = PsiBackpressureConfig()
    assert default.swap_cost_some_per_mb == 0.0
    assert default.compress_ms_per_mb == 0.0
    # 0 合法（不计代价）
    PsiBackpressure(
        PsiBackpressureConfig(swap_cost_some_per_mb=0.0, compress_ms_per_mb=0.0)
    )
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        PsiBackpressure(PsiBackpressureConfig(swap_cost_some_per_mb=-0.1))
    with pytest.raises(ValueError, match="compress_ms_per_mb"):
        PsiBackpressure(PsiBackpressureConfig(compress_ms_per_mb=-1.0))
    # NaN 也要拦住
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        PsiBackpressure(PsiBackpressureConfig(swap_cost_some_per_mb=float("nan")))


def test_swap_cost_and_compress_ms_helpers():
    bp = PsiBackpressure(
        PsiBackpressureConfig(
            some_threshold=6.0,
            full_threshold=100.0,
            target_margin_kb=200,
            swap_cost_some_per_mb=2.56,
            compress_ms_per_mb=5.12,
        )
    )
    assert bp.swap_cost_some(400) == 1.0  # 400 * 2.56 / 1024
    assert bp.swap_cost_some(1024) == 2.56
    assert bp.swap_cost_some(0) == 0.0
    assert bp.swap_cost_some(-10) == 0.0
    assert bp.compress_ms(400) == 2.0  # 400 * 5.12 / 1024
    assert bp.compress_ms(1024) == 5.12
    assert bp.compress_ms(0) == 0.0
    assert bp.compress_ms(-10) == 0.0
    # 默认系数 0.0：任何换出量都不计代价
    zero = PsiBackpressure(PsiBackpressureConfig())
    assert zero.swap_cost_some(400) == 0.0 and zero.compress_ms(400) == 0.0


def test_add_some_raises_some_caps_at_max_and_records_peak():
    dyn = PsiDynamics(PsiDynamicsConfig(some_max=20.0, some_gain_direct=15.0))
    assert dyn.add_some(0.0) == 0.0 and dyn.peak_some_avg10 == 0.0
    # observe(direct) 后 some=15.0、连续 direct 计数=1；add_some 只叠加 some，不动其它状态
    dyn.observe(DIRECT_RECLAIM)
    assert dyn.some_avg10 == 15.0 and dyn.consecutive_direct_steps == 1
    assert dyn.add_some(1.0) == 16.0
    assert dyn.peak_some_avg10 == 16.0
    assert dyn.full_avg10 == 0.0 and dyn.consecutive_direct_steps == 1
    # 超过 some_max 封顶到 20.0
    assert dyn.add_some(30.0) == 20.0 and dyn.peak_some_avg10 == 20.0
    with pytest.raises(ValueError, match="some"):
        dyn.add_some(-0.5)


# ---------------------------------------------------------------------------
# 走查 E：2 步分配序列，看反压换出代价对 some 与压缩耗时的影响
# ---------------------------------------------------------------------------


def _e_cfg(swap_cost_some_per_mb: float, compress_ms_per_mb: float) -> SimConfig:
    """走查 E 配置：总内存 20000 kB、low=500、min=300、zram 上限 2000 kB（压缩后）、压缩比 2.0。"""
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
            some_threshold=6.0,
            full_threshold=100.0,
            target_margin_kb=200,
            swap_cost_some_per_mb=swap_cost_some_per_mb,
            compress_ms_per_mb=compress_ms_per_mb,
        ),
        swap_total_kb=0,
    )


def _e_process() -> SimProcess:
    # 单个 cached 进程：200 kB 文件页 + 1200 kB 匿名页，既会被回收文件页也会被换出
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


E_STEPS = [(0, 350), (1_000, 350)]


def test_walkthrough_e_zero_cost_baseline():
    """代价系数默认 0.0：行为与旧版完全一致，some 只来自 observe（15.0 → 23.0）。"""
    sim = MemorySimulator(_e_cfg(0.0, 0.0), [_e_process()], free_kb=600)

    # 第 1 步：free 600-350=250 < min 300 → direct；回收 200 文件页 → 450；换出 100（成本 50）→ 500；
    # 反压（some 15.0 ≥ 6.0，目标 500+200=700）换出 400 → 700
    r1 = sim.step(350, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.reclaimed_file_kb == 200 and r1.swapped_kb == 500
    assert r1.backpressure is True
    assert r1.backpressure_file_kb == 0 and r1.backpressure_swapped_kb == 400
    assert r1.backpressure_compress_ms == 0.0
    assert r1.zram_used_kb == 250 and r1.free_kb == 700
    assert r1.psi_some_avg10 == 15.0 and r1.psi_full_avg10 == 0.0
    assert r1.psi_level == "medium" and r1.psi_triggered is False
    assert r1.kills == ()

    # 第 2 步：free 700-350=350 ∈ [300, 500) → kswapd；再换出 300 → 500；反压再换出 400 → 700
    r2 = sim.step(350, 1_000)
    assert r2.action == KSWAPD
    assert r2.reclaimed_file_kb == 0 and r2.swapped_kb == 700  # 常规 300 + 反压 400
    assert r2.backpressure is True
    assert r2.backpressure_file_kb == 0 and r2.backpressure_swapped_kb == 400
    assert r2.backpressure_compress_ms == 0.0
    assert r2.zram_used_kb == 600 and r2.free_kb == 700
    assert r2.psi_some_avg10 == 23.0 and r2.psi_level == "medium"
    assert r2.kills == ()

    summary = sim.summary()
    assert summary["backpressure_steps"] == 2
    assert summary["backpressure_file_kb"] == 0
    assert summary["backpressure_swapped_kb"] == 800
    assert summary["backpressure_compress_ms"] == 0.0
    assert summary["psi_peak_some_avg10"] == 23.0 and summary["psi_some_avg10"] == 23.0
    assert summary["swapped_kb"] == 1_200 and summary["reclaimed_file_kb"] == 200
    assert summary["kills"] == 0 and summary["psi_kills"] == 0
    assert summary["psi_triggered_steps"] == 0
    assert summary["zram_used_kb"] == 600 and summary["zram_peak_kb"] == 600
    assert summary["min_free_kb"] == 700 and summary["blocked_steps"] == 0
    assert summary["evicted_file_kb"] == 200 and summary["alive"] == 1


def test_walkthrough_e_swap_cost_raises_some_and_adds_compress_ms():
    """代价系数 2.56 / 5.12：每次反压换出 400 kB → some +1.0、压缩耗时 +2.0 ms。"""
    sim = MemorySimulator(_e_cfg(2.56, 5.12), [_e_process()], free_kb=600)

    r1 = sim.step(350, 0)
    # observe direct → some 15.0；反压换出 400 → 15.0 + 400*2.56/1024 = 16.0
    assert r1.backpressure is True and r1.backpressure_swapped_kb == 400
    assert r1.backpressure_compress_ms == 2.0
    assert r1.psi_some_avg10 == 16.0 and r1.psi_level == "medium"
    assert r1.free_kb == 700 and r1.swapped_kb == 500 and r1.reclaimed_file_kb == 200

    r2 = sim.step(350, 1_000)
    # observe kswapd → 16.0 + 8.0 = 24.0；反压换出 400 → 24.0 + 1.0 = 25.0
    assert r2.action == KSWAPD
    assert r2.backpressure is True and r2.backpressure_swapped_kb == 400
    assert r2.backpressure_compress_ms == 2.0
    assert r2.psi_some_avg10 == 25.0 and r2.psi_level == "medium"
    assert r2.free_kb == 700 and r2.zram_used_kb == 600

    summary = sim.summary()
    assert summary["backpressure_compress_ms"] == 4.0
    assert summary["psi_peak_some_avg10"] == 25.0 and summary["psi_some_avg10"] == 25.0
    assert summary["backpressure_swapped_kb"] == 800 and summary["swapped_kb"] == 1_200
    assert summary["kills"] == 0 and summary["psi_kills"] == 0
    # 与基线相比：换出总量 / 空闲 / zram 不变，只有 some（23→25）与压缩耗时（0→4.0）变化
    base = MemorySimulator(_e_cfg(0.0, 0.0), [_e_process()], free_kb=600)
    base_summary = base.run(E_STEPS)
    for key in (
        "swapped_kb",
        "reclaimed_file_kb",
        "zram_used_kb",
        "backpressure_swapped_kb",
        "kills",
        "min_free_kb",
    ):
        assert summary[key] == base_summary[key], key
    assert summary["psi_peak_some_avg10"] == base_summary["psi_peak_some_avg10"] + 2.0


# ---------------------------------------------------------------------------
# 代价把 psi_level 抬级
# ---------------------------------------------------------------------------


def test_swap_cost_can_lift_psi_level_from_none_to_low():
    """总内存 4000 kB：空闲 700（占 17.5%）比例定级 NONE；some 8.5 低于 psi_low(10) 也是 NONE。
    换出代价 400*3.84/1024 = 1.5 → some 10.0 ≥ 10.0 → 等级 LOW。
    """

    def run(cost_some: float, cost_ms: float):
        cfg = SimConfig(
            mem_total_kb=4_000,
            low_watermark_kb=500,
            min_watermark_kb=300,
            zram_limit_kb=2_000,
            compress_ratio=2.0,
            kill_timeout_ms=1_000,
            reclaim_adj_threshold=900,
            psi=PsiDynamicsConfig(
                some_gain_kswapd=8.5, some_gain_direct=0.0, full_gain_direct=0.0
            ),
            psi_backpressure=PsiBackpressureConfig(
                some_threshold=5.0,
                full_threshold=100.0,
                target_margin_kb=200,
                swap_cost_some_per_mb=cost_some,
                compress_ms_per_mb=cost_ms,
            ),
            swap_total_kb=0,
        )
        proc = SimProcess(
            "com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED
        )
        sim = MemorySimulator(cfg, [proc], free_kb=1_500)
        r = sim.step(1_100, 0)  # free 400 ∈ [300, 500) → kswapd；常规换出 200 → 500；反压换出 400 → 700
        return r, sim.summary()

    base_r, base_summary = run(0.0, 0.0)
    assert base_r.action == KSWAPD
    assert base_r.backpressure_swapped_kb == 400
    assert base_r.psi_some_avg10 == 8.5 and base_r.psi_level == "none"
    assert base_r.backpressure_compress_ms == 0.0
    assert base_r.psi_triggered is False and base_r.kills == ()
    assert base_summary["psi_peak_some_avg10"] == 8.5
    assert base_summary["backpressure_compress_ms"] == 0.0

    cost_r, cost_summary = run(3.84, 5.12)
    assert cost_r.backpressure_swapped_kb == 400
    assert cost_r.psi_some_avg10 == 10.0 and cost_r.psi_level == "low"
    assert cost_r.backpressure_compress_ms == 2.0
    assert cost_r.psi_triggered is False and cost_r.kills == ()
    assert cost_summary["psi_peak_some_avg10"] == 10.0
    assert cost_summary["backpressure_compress_ms"] == 2.0
    assert cost_summary["kills"] == 0


# ---------------------------------------------------------------------------
# 反压只回收文件页（没有换出）时不计代价
# ---------------------------------------------------------------------------


def test_no_cost_applied_when_backpressure_only_reclaims_file_pages():
    cfg = SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=5.0, some_gain_direct=0.0, full_gain_direct=0.0
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=2.0,
            full_threshold=100.0,
            target_margin_kb=200,
            swap_cost_some_per_mb=2.56,
            compress_ms_per_mb=5.12,
        ),
        swap_total_kb=0,
    )
    proc = SimProcess(
        "com.example.file", 100, 900, anon_kb=0, file_kb=200, state=CACHED
    )
    sim = MemorySimulator(cfg, [proc], free_kb=1_000)
    r = sim.step(600, 0)  # free 400 → kswapd；常规回收 100 文件页 → 500；反压再回收 100 文件页 → 600

    assert r.action == KSWAPD
    assert r.reclaimed_file_kb == 200 and r.swapped_kb == 0
    assert r.backpressure is True
    assert r.backpressure_file_kb == 100 and r.backpressure_swapped_kb == 0
    assert r.backpressure_compress_ms == 0.0
    assert r.psi_some_avg10 == 5.0  # 没有换出 → 不叠加代价
    assert r.psi_level == "low" and r.kills == ()

    summary = sim.summary()
    assert summary["backpressure_steps"] == 1
    assert summary["backpressure_file_kb"] == 100
    assert summary["backpressure_swapped_kb"] == 0
    assert summary["backpressure_compress_ms"] == 0.0
    assert summary["psi_peak_some_avg10"] == 5.0
    assert summary["evicted_file_kb"] == 200


# ---------------------------------------------------------------------------
# 与 lmkd_whatif 联动：新代价字段自动成为 what-if 轴
# ---------------------------------------------------------------------------


def test_whatif_axes_include_backpressure_cost_fields():
    assert "swap_cost_some_per_mb" in BACKPRESSURE_FIELDS
    assert "compress_ms_per_mb" in BACKPRESSURE_FIELDS
    assert normalize_axis("backpressure.compress_ms_per_mb") == (
        "backpressure",
        "compress_ms_per_mb",
    )
    assert normalize_axis("backpressure.swap_cost_some_per_mb") == (
        "backpressure",
        "swap_cost_some_per_mb",
    )

    base = _e_cfg(2.56, 0.0)
    result = run_grid(
        base,
        lambda: [_e_process()],
        E_STEPS,
        {"backpressure.compress_ms_per_mb": (0.0, 5.12)},
        free_kb=600,
    )
    assert len(result) == 2
    p0 = result.find({"backpressure.compress_ms_per_mb": 0.0})
    p1 = result.find({"backpressure.compress_ms_per_mb": 5.12})
    # 两点的换出与 some 轨迹相同（some 代价来自 swap_cost_some_per_mb），只有压缩耗时不同
    assert p0.summary["backpressure_compress_ms"] == 0.0
    assert p1.summary["backpressure_compress_ms"] == 4.0
    assert p0.summary["psi_peak_some_avg10"] == 25.0
    assert p1.summary["psi_peak_some_avg10"] == 25.0
    assert result.marginal("backpressure.compress_ms_per_mb", "backpressure_compress_ms") == {
        0.0: 0.0,
        5.12: 4.0,
    }
