"""换出代价推广（`SimConfig.swap_cost` / `SwapCostConfig` / `SwapCostModel`）测试（knowledge/12 7.10 节）。

覆盖：SwapCostConfig 默认值 / 校验（scope、负系数、NaN、缺 psi 报错）、SwapCostModel 折算与 scope 计费口径、
走查 F（scope=all：常规 100 + 反压 400 = 500 kB 一起计代价 → some 16.25 → 26.0、swap_compress_ms 6.0，
与 7.9 节旧口径（只对反压 800 kB 计费）对比）、scope=backpressure 与旧 PsiBackpressureConfig 系数逐字段等价、
纯 kswapd / 纯 direct 常规换出计代价、只回收文件页不计代价、lmkd_whatif 的 `swap_cost.*` 轴与非法 scope 组合。
"""
import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd_whatif import (
    SWAP_COST_FIELDS,
    canonical_axis_name,
    make_config,
    normalize_axis,
    run_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.swap_cost import (
    SCOPE_ALL,
    SCOPE_BACKPRESSURE,
    SwapCostConfig,
    SwapCostModel,
    validate_swap_cost_config,
)
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD


# ---------------------------------------------------------------------------
# 配置 / 纯函数
# ---------------------------------------------------------------------------


def test_swap_cost_config_defaults_and_validation():
    default = SwapCostConfig()
    assert default.swap_cost_some_per_mb == 0.0
    assert default.compress_ms_per_mb == 0.0
    assert default.scope == SCOPE_ALL == "all"
    # 两个 scope 都合法
    SwapCostModel(SwapCostConfig(scope=SCOPE_BACKPRESSURE))
    SwapCostModel(SwapCostConfig(scope=SCOPE_ALL))
    with pytest.raises(ValueError, match="scope"):
        SwapCostModel(SwapCostConfig(scope="regular"))
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        SwapCostModel(SwapCostConfig(swap_cost_some_per_mb=-0.1))
    with pytest.raises(ValueError, match="compress_ms_per_mb"):
        SwapCostModel(SwapCostConfig(compress_ms_per_mb=-1.0))
    # NaN 同样拦住（not (x >= 0.0)）
    with pytest.raises(ValueError, match="swap_cost_some_per_mb"):
        SwapCostModel(SwapCostConfig(swap_cost_some_per_mb=float("nan")))
    with pytest.raises(ValueError, match="compress_ms_per_mb"):
        SwapCostModel(SwapCostConfig(compress_ms_per_mb=float("nan")))
    with pytest.raises(ValueError, match="scope"):
        validate_swap_cost_config(SwapCostConfig(scope=""))

    # SimConfig.swap_cost 需要同时启用 psi（some 增量经 PsiDynamics.add_some 叠加）
    with pytest.raises(ValueError, match="swap_cost"):
        MemorySimulator(
            SimConfig(swap_cost=SwapCostConfig(swap_cost_some_per_mb=2.56)),
            [_e_process()],
            free_kb=600,
        )
    # 通过 SimConfig 传入非法 scope 同样被拦（_validate_config → validate_swap_cost_config）
    with pytest.raises(ValueError, match="scope"):
        MemorySimulator(
            _e_cfg(swap_cost=SwapCostConfig(scope="bogus")), [_e_process()], free_kb=600
        )


def test_swap_cost_model_helpers_and_scope_charged_kb():
    model = SwapCostModel(
        SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        )
    )
    assert model.scope == "all" and model.charges_regular_swaps() is True
    assert model.swap_cost_some(500) == 1.25  # 500 * 2.56 / 1024
    assert model.compress_ms(500) == 2.5  # 500 * 5.12 / 1024
    assert model.swap_cost_some(1024) == 2.56 and model.compress_ms(1024) == 5.12
    assert model.swap_cost_some(0) == 0.0 and model.swap_cost_some(-10) == 0.0
    assert model.compress_ms(0) == 0.0 and model.compress_ms(-10) == 0.0
    # scope=all：常规换出 + 反压换出一起计入
    assert model.charged_kb(100, 400) == 500
    assert model.charged_kb(300, 0) == 300
    assert model.charged_kb(0, 0) == 0
    assert model.charged_kb(-5, -10) == 0

    # scope=backpressure：常规换出不进计费量，只算反压换出
    bp_only = SwapCostModel(
        SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_BACKPRESSURE
        )
    )
    assert bp_only.charges_regular_swaps() is False
    assert bp_only.charged_kb(100, 400) == 400
    assert bp_only.charged_kb(300, 0) == 0

    # 系数 0.0：任何换出量都不计代价
    zero = SwapCostModel()
    assert zero.swap_cost_some(500) == 0.0 and zero.compress_ms(500) == 0.0


# ---------------------------------------------------------------------------
# 走查 F：scope=all 把代价从「仅反压」推广到「全部换出」
# ---------------------------------------------------------------------------


def _psi_cfg() -> PsiDynamicsConfig:
    return PsiDynamicsConfig(
        some_gain_kswapd=8.0,
        some_gain_direct=15.0,
        full_gain_direct=0.0,
        full_after_consecutive_direct=2,
        decay_factor=0.5,
        relief_factor=0.4,
    )


def _e_bp(**overrides) -> PsiBackpressureConfig:
    base = dict(some_threshold=6.0, full_threshold=100.0, target_margin_kb=200)
    base.update(overrides)
    return PsiBackpressureConfig(**base)


def _e_cfg(*, psi_backpressure=None, swap_cost=None) -> SimConfig:
    """走查 E/F 配置：总内存 20000 kB、low=500、min=300、zram 上限 2000 kB（压缩后）、压缩比 2.0。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=_psi_cfg(),
        psi_backpressure=psi_backpressure,
        swap_cost=swap_cost,
        swap_total_kb=0,
    )


def _e_process() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


E_STEPS = [(0, 350), (1_000, 350)]


def test_walkthrough_f_all_scope_charges_regular_and_backpressure_swaps():
    """走查 F：scope=all + 系数 2.56 / 5.12，常规水位换出（kswapd / direct）也计代价。"""
    cfg = _e_cfg(
        psi_backpressure=_e_bp(),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        ),
    )
    sim = MemorySimulator(cfg, [_e_process()], free_kb=600)

    # 第 1 步：direct；常规换出 100 + 反压换出 400 = 500 kB 一起计费
    #   compress = 500*5.12/1024 = 2.5 ms（其中反压 400*5.12/1024 = 2.0）
    #   some = 15.0 + 500*2.56/1024 = 15.0 + 1.25 = 16.25
    r1 = sim.step(350, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.reclaimed_file_kb == 200 and r1.swapped_kb == 500
    assert r1.backpressure is True and r1.backpressure_swapped_kb == 400
    assert r1.backpressure_compress_ms == 2.0
    assert r1.swap_compress_ms == 2.5
    assert r1.swap_cost_some == 1.25
    assert r1.psi_some_avg10 == 16.25 and r1.psi_full_avg10 == 0.0
    assert r1.psi_level == "medium" and r1.kills == ()
    assert r1.zram_used_kb == 250 and r1.free_kb == 700

    # 第 2 步：kswapd；observe +8.0 → 24.25；常规换出 300 + 反压 400 = 700 kB 一起计费
    #   compress = 700*5.12/1024 = 3.5 ms（其中反压 2.0）；some = 24.25 + 700*2.56/1024 = 26.0
    r2 = sim.step(350, 1_000)
    assert r2.action == KSWAPD
    assert r2.reclaimed_file_kb == 0 and r2.swapped_kb == 700
    assert r2.backpressure is True and r2.backpressure_swapped_kb == 400
    assert r2.backpressure_compress_ms == 2.0
    assert r2.swap_compress_ms == 3.5
    assert r2.swap_cost_some == 1.75
    assert r2.psi_some_avg10 == 26.0 and r2.psi_level == "medium"
    assert r2.zram_used_kb == 600 and r2.free_kb == 700 and r2.kills == ()

    summary = sim.summary()
    assert summary["swap_compress_ms"] == 6.0  # 常规 0.5 + 1.5，反压 2.0 + 2.0
    assert summary["backpressure_compress_ms"] == 4.0
    assert summary["swap_cost_some"] == 3.0  # 1.25 + 1.75
    assert summary["psi_peak_some_avg10"] == 26.0 and summary["psi_some_avg10"] == 26.0
    assert summary["swapped_kb"] == 1_200 and summary["backpressure_swapped_kb"] == 800
    assert summary["reclaimed_file_kb"] == 200 and summary["kills"] == 0
    assert summary["zram_used_kb"] == 600 and summary["min_free_kb"] == 700
    assert summary["evicted_file_kb"] == 200 and summary["backpressure_steps"] == 2

    # 与 7.9 节走查 E 旧口径（只对 800 kB 反压换出计费）对比：回收账本一致，代价与 some 轨迹不同
    legacy = MemorySimulator(
        _e_cfg(psi_backpressure=_e_bp(swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12)),
        [_e_process()],
        free_kb=600,
    )
    legacy_summary = legacy.run(E_STEPS)
    for key in (
        "swapped_kb",
        "backpressure_swapped_kb",
        "reclaimed_file_kb",
        "zram_used_kb",
        "min_free_kb",
        "kills",
        "backpressure_steps",
        "backpressure_compress_ms",
    ):
        assert summary[key] == legacy_summary[key], key
    assert legacy_summary["psi_peak_some_avg10"] == 25.0
    assert legacy_summary["swap_compress_ms"] == 4.0
    assert legacy_summary["swap_cost_some"] == 2.0
    assert summary["psi_peak_some_avg10"] == legacy_summary["psi_peak_some_avg10"] + 1.0
    assert summary["swap_compress_ms"] == legacy_summary["swap_compress_ms"] + 2.0


def test_backpressure_scope_matches_legacy_backpressure_cost_fields():
    """scope=backpressure 的 SwapCostConfig 与旧 PsiBackpressureConfig 两系数逐字段等价。"""
    legacy_cfg = _e_cfg(
        psi_backpressure=_e_bp(swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12)
    )
    new_cfg = _e_cfg(
        psi_backpressure=_e_bp(),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_BACKPRESSURE
        ),
    )
    legacy_sim = MemorySimulator(legacy_cfg, [_e_process()], free_kb=600)
    new_sim = MemorySimulator(new_cfg, [_e_process()], free_kb=600)
    legacy_steps = [legacy_sim.step(350, 0), legacy_sim.step(350, 1_000)]
    new_steps = [new_sim.step(350, 0), new_sim.step(350, 1_000)]
    for old, new in zip(legacy_steps, new_steps):
        # StepResult 全字段一致（含 swap_compress_ms / swap_cost_some）
        assert old == new
    assert legacy_sim.summary() == new_sim.summary()
    # 旧口径下「合计压缩耗时」就是反压部分；some 代价只来自 800 kB 反压换出
    assert new_sim.summary()["swap_compress_ms"] == 4.0
    assert new_sim.summary()["backpressure_compress_ms"] == 4.0
    assert new_sim.summary()["swap_cost_some"] == 2.0
    assert new_sim.summary()["psi_peak_some_avg10"] == 25.0
    assert legacy_sim.swap_cost is not None
    assert legacy_sim.swap_cost.scope == SCOPE_BACKPRESSURE


# ---------------------------------------------------------------------------
# 无背压时常规水位换出（kswapd / direct）单独计代价
# ---------------------------------------------------------------------------


def test_regular_kswapd_swap_is_charged_when_scope_all_and_no_backpressure():
    cfg = _e_cfg(
        psi_backpressure=None,
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        ),
    )
    proc = SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED
    )
    sim = MemorySimulator(cfg, [proc], free_kb=1_000)
    # free 1000-600=400 ∈ [300, 500) → kswapd；换出 200（压缩后 100，净释放 100）→ 500
    r = sim.step(600, 0)
    assert r.action == KSWAPD
    assert r.swapped_kb == 200 and r.reclaimed_file_kb == 0
    assert r.backpressure is False and r.backpressure_swapped_kb == 0
    assert r.zram_used_kb == 100 and r.free_kb == 500
    # observe kswapd +8.0 → 8.0；常规换出 200 → 200*2.56/1024 = +0.5 → 8.5；压缩 200*5.12/1024 = 1.0
    assert r.swap_compress_ms == 1.0 and r.backpressure_compress_ms == 0.0
    assert r.swap_cost_some == 0.5
    assert r.psi_some_avg10 == 8.5 and r.psi_full_avg10 == 0.0
    assert r.psi_level == "medium" and r.kills == ()
    summary = sim.summary()
    assert summary["swap_compress_ms"] == 1.0 and summary["swap_cost_some"] == 0.5
    assert summary["backpressure_compress_ms"] == 0.0 and summary["backpressure_steps"] == 0
    assert summary["psi_peak_some_avg10"] == 8.5 and summary["swapped_kb"] == 200

    # 同场景不设 swap_cost：some 只来自 observe（8.0），不记压缩耗时与代价增量
    plain_proc = SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED
    )
    plain = MemorySimulator(_e_cfg(psi_backpressure=None), [plain_proc], free_kb=1_000)
    plain_r = plain.step(600, 0)
    assert plain_r.action == KSWAPD and plain_r.swapped_kb == 200
    assert plain_r.psi_some_avg10 == 8.0
    assert plain_r.swap_compress_ms == 0.0 and plain_r.swap_cost_some == 0.0
    assert plain.summary()["swap_compress_ms"] == 0.0
    assert plain.summary()["swap_cost_some"] == 0.0


def test_regular_direct_swap_is_charged_when_scope_all():
    cfg = _e_cfg(
        psi_backpressure=None,
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        ),
    )
    proc = SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED
    )
    sim = MemorySimulator(cfg, [proc], free_kb=600)
    # free 600-350=250 < min 300 → direct；换出 500（压缩后 250，净释放 250）→ 500
    r = sim.step(350, 0)
    assert r.action == DIRECT_RECLAIM
    assert r.swapped_kb == 500 and r.reclaimed_file_kb == 0
    assert r.backpressure is False and r.backpressure_swapped_kb == 0
    assert r.zram_used_kb == 250 and r.free_kb == 500
    # observe direct +15.0 → 15.0；常规换出 500 → 500*2.56/1024 = +1.25 → 16.25；压缩 500*5.12/1024 = 2.5
    assert r.swap_compress_ms == 2.5 and r.backpressure_compress_ms == 0.0
    assert r.swap_cost_some == 1.25 and r.psi_some_avg10 == 16.25
    assert r.psi_level == "medium" and r.kills == ()
    summary = sim.summary()
    assert summary["swap_compress_ms"] == 2.5 and summary["swap_cost_some"] == 1.25
    assert summary["psi_peak_some_avg10"] == 16.25


def test_no_cost_when_only_file_pages_reclaimed_with_swap_cost_set():
    """反压只回收文件页、常规也只回收文件页（全程没有换出）→ 不计任何换出代价。"""
    cfg = _e_cfg(
        psi_backpressure=_e_bp(some_threshold=2.0),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        ),
    )
    proc = SimProcess(
        "com.example.file", 100, 900, anon_kb=0, file_kb=200, state=CACHED
    )
    sim = MemorySimulator(cfg, [proc], free_kb=1_000)
    # free 400 → kswapd；常规回收 100 文件页 → 500；some 8.0 ≥ 2.0 → 反压再回收 100 文件页 → 600
    r = sim.step(600, 0)
    assert r.action == KSWAPD
    assert r.reclaimed_file_kb == 200 and r.swapped_kb == 0
    assert r.backpressure is True
    assert r.backpressure_file_kb == 100 and r.backpressure_swapped_kb == 0
    assert r.swap_compress_ms == 0.0 and r.backpressure_compress_ms == 0.0
    assert r.swap_cost_some == 0.0
    assert r.psi_some_avg10 == 8.0 and r.psi_level == "medium" and r.kills == ()

    summary = sim.summary()
    assert summary["backpressure_steps"] == 1
    assert summary["backpressure_file_kb"] == 100 and summary["backpressure_swapped_kb"] == 0
    assert summary["swap_compress_ms"] == 0.0 and summary["swap_cost_some"] == 0.0
    assert summary["psi_peak_some_avg10"] == 8.0 and summary["evicted_file_kb"] == 200


# ---------------------------------------------------------------------------
# 与 lmkd_whatif 联动：swap_cost.* 轴
# ---------------------------------------------------------------------------


def test_whatif_accepts_swap_cost_axes():
    assert SWAP_COST_FIELDS == frozenset(
        {"swap_cost_some_per_mb", "compress_ms_per_mb", "scope"}
    )
    assert normalize_axis("swap_cost.swap_cost_some_per_mb") == (
        "swap_cost",
        "swap_cost_some_per_mb",
    )
    assert normalize_axis("swap_cost.scope") == ("swap_cost", "scope")
    assert canonical_axis_name("swap_cost.compress_ms_per_mb") == "swap_cost.compress_ms_per_mb"
    with pytest.raises(ValueError, match="SwapCostConfig"):
        normalize_axis("swap_cost.bogus")

    base = _e_cfg(
        psi_backpressure=_e_bp(),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        ),
    )
    result = run_grid(
        base,
        lambda: [_e_process()],
        E_STEPS,
        {"swap_cost.swap_cost_some_per_mb": (0.0, 2.56)},
        free_kb=600,
    )
    assert len(result) == 2
    p0 = result.find({"swap_cost.swap_cost_some_per_mb": 0.0})
    p1 = result.find({"swap_cost.swap_cost_some_per_mb": 2.56})
    # compress_ms_per_mb=5.12 固定、换出总量 1200 kB 固定 → 两点 swap_compress_ms 都是 1200*5.12/1024 = 6.0
    assert p0.summary["swap_compress_ms"] == 6.0 and p1.summary["swap_compress_ms"] == 6.0
    assert p0.summary["swap_cost_some"] == 0.0 and p1.summary["swap_cost_some"] == 3.0
    assert p0.summary["psi_peak_some_avg10"] == 23.0
    assert p1.summary["psi_peak_some_avg10"] == 26.0
    assert result.marginal("swap_cost.swap_cost_some_per_mb", "psi_peak_some_avg10") == {
        0.0: 23.0,
        2.56: 26.0,
    }

    # scope 轴：backpressure（仅反压 800 kB 计费）vs all（1200 kB 全计费）
    scope_base = _e_cfg(
        psi_backpressure=_e_bp(),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope=SCOPE_ALL
        ),
    )
    scope_result = run_grid(
        scope_base,
        lambda: [_e_process()],
        E_STEPS,
        {"swap_cost.scope": (SCOPE_BACKPRESSURE, SCOPE_ALL)},
        free_kb=600,
    )
    bp_pt = scope_result.find({"swap_cost.scope": SCOPE_BACKPRESSURE})
    all_pt = scope_result.find({"swap_cost.scope": SCOPE_ALL})
    assert bp_pt.summary["psi_peak_some_avg10"] == 25.0
    assert bp_pt.summary["swap_compress_ms"] == 4.0 and bp_pt.summary["swap_cost_some"] == 2.0
    assert all_pt.summary["psi_peak_some_avg10"] == 26.0
    assert all_pt.summary["swap_compress_ms"] == 6.0 and all_pt.summary["swap_cost_some"] == 3.0
    # scope 只影响计费，不影响回收账本
    for key in (
        "swapped_kb",
        "backpressure_swapped_kb",
        "reclaimed_file_kb",
        "zram_used_kb",
        "min_free_kb",
        "kills",
        "backpressure_steps",
        "backpressure_compress_ms",
    ):
        assert bp_pt.summary[key] == all_pt.summary[key], key
    assert all_pt.summary["swapped_kb"] == 1_200 and all_pt.summary["backpressure_swapped_kb"] == 800

    # 非法 scope 值：被 run_grid 包装成「参数组合 ... 非法」
    with pytest.raises(ValueError, match="参数组合"):
        run_grid(
            scope_base,
            lambda: [_e_process()],
            E_STEPS,
            {"swap_cost.scope": ("bogus",)},
            free_kb=600,
        )


def test_whatif_swap_cost_axis_requires_base_swap_cost():
    base = _e_cfg(psi_backpressure=_e_bp())  # swap_cost=None
    with pytest.raises(ValueError, match="swap_cost"):
        run_grid(
            base,
            lambda: [_e_process()],
            E_STEPS,
            {"swap_cost.scope": (SCOPE_ALL,)},
            free_kb=600,
        )
    with pytest.raises(ValueError, match="swap_cost"):
        make_config(base, {"swap_cost.compress_ms_per_mb": 5.12})
