"""PSI 反压回收测试：`PsiBackpressure` / `PsiBackpressureConfig` 与 `reclaim_sim` 的 `SimConfig.psi_backpressure`。

覆盖：配置默认值与校验、阈值触发规则与目标水位换算、必须同时启用 psi、
反压提前回收走查（kswapd 步先补齐到 low 再由反压换出垫高到 low+margin，下一步回到 OK 并衰减）、
target_margin=0 不产生额外动作、有/无反压对比（同样的换出总量但 PSI 峰值更低）、
反压打断连续 direct 让 full 起不来从而避免 CRITICAL kill、full 单独触发、
没有可回收内存时只置标志、策略模式（SimConfig.lmkd）下反压照样生效。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.psi_dynamics import (
    PsiBackpressure,
    PsiBackpressureConfig,
    PsiDynamicsConfig,
)
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


def _cfg(**overrides) -> SimConfig:
    """测试用统一配置：总内存 10000 kB、low=2600、min=2000、zram 上限 10000 kB（压缩后）、压缩比 2.0。"""
    base = dict(
        mem_total_kb=10_000,
        low_watermark_kb=2_600,
        min_watermark_kb=2_000,
        zram_limit_kb=10_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )
    base.update(overrides)
    return SimConfig(**base)


def _bp(**overrides) -> PsiBackpressureConfig:
    base = dict(some_threshold=20.0, full_threshold=100.0, target_margin_kb=400)
    base.update(overrides)
    return PsiBackpressureConfig(**base)


# ---------------------------------------------------------------------------
# 配置与纯判定
# ---------------------------------------------------------------------------


def test_backpressure_config_defaults_and_validation():
    default = PsiBackpressureConfig()
    assert default == PsiBackpressureConfig(
        some_threshold=40.0, full_threshold=10.0, target_margin_kb=0
    )
    # 边界值合法
    PsiBackpressure(PsiBackpressureConfig(some_threshold=0.0, full_threshold=100.0, target_margin_kb=0))
    PsiBackpressure(PsiBackpressureConfig(some_threshold=100.0, full_threshold=0.0, target_margin_kb=10))

    with pytest.raises(ValueError, match="some_threshold"):
        PsiBackpressure(PsiBackpressureConfig(some_threshold=-0.1))
    with pytest.raises(ValueError, match="some_threshold"):
        PsiBackpressure(PsiBackpressureConfig(some_threshold=100.1))
    with pytest.raises(ValueError, match="full_threshold"):
        PsiBackpressure(PsiBackpressureConfig(full_threshold=-1.0))
    with pytest.raises(ValueError, match="full_threshold"):
        PsiBackpressure(PsiBackpressureConfig(full_threshold=100.5))
    with pytest.raises(ValueError, match="target_margin_kb"):
        PsiBackpressure(PsiBackpressureConfig(target_margin_kb=-1))


def test_backpressure_trigger_rule_and_target():
    bp = PsiBackpressure(
        PsiBackpressureConfig(some_threshold=40.0, full_threshold=10.0, target_margin_kb=400)
    )
    assert bp.triggered(39.9, 9.9) is False
    assert bp.triggered(40.0, 0.0) is True  # some 达阈值
    assert bp.triggered(0.0, 10.0) is True  # full 达阈值
    assert bp.triggered(39.9, 10.0) is True
    assert bp.triggered(40.0, 9.9) is True
    assert bp.target_free_kb(2_600) == 3_000
    assert bp.target_free_kb(300_000) == 300_400

    default = PsiBackpressure()
    assert default.triggered(40.0, 0.0) is True
    assert default.triggered(39.99, 9.99) is False
    assert default.target_free_kb(300_000) == 300_000  # 默认 margin 0


def test_backpressure_requires_psi_dynamics():
    with pytest.raises(ValueError, match="psi_backpressure"):
        MemorySimulator(_cfg(psi_backpressure=_bp()), [], free_kb=0)
    with pytest.raises(ValueError, match="some_threshold"):
        MemorySimulator(
            _cfg(psi=PsiDynamicsConfig(), psi_backpressure=_bp(some_threshold=150.0)),
            [],
            free_kb=0,
        )


# ---------------------------------------------------------------------------
# 走查：kswapd 步提前换出 → 下一步回到 OK 并衰减
# ---------------------------------------------------------------------------


def test_backpressure_proactively_swaps_on_kswapd_then_pressure_decays():
    # victim 只有 100 kB 文件页（adj 950 优先被回收）；swapper（adj 500）有 10000 kB 匿名页可供换出
    victim = SimProcess("com.example.victim", 300, 950, anon_kb=0, file_kb=100, state=CACHED)
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=10_000, file_kb=0, state=CACHED)
    cfg = _cfg(
        psi=PsiDynamicsConfig(some_gain_kswapd=20.0),
        psi_backpressure=_bp(some_threshold=20.0, full_threshold=100.0, target_margin_kb=400),
    )
    sim = MemorySimulator(cfg, [victim, swapper], free_kb=2_900)
    assert sim.backpressure is not None

    # 第 1 步：free 2900 - 400 = 2500 ∈ [min 2000, low 2600) → kswapd
    r1 = sim.step(400, 0)
    assert r1.action == KSWAPD
    assert r1.reclaimed_file_kb == 100  # 常规回收：victim 的 100 kB 文件页补到 low(2600)
    assert r1.swapped_kb == 800  # 反压：换出 800 kB 原始匿名页（成本 400），把空闲垫到 2600+400=3000
    assert r1.zram_used_kb == 400
    assert r1.free_kb == 3_000
    assert r1.kills == () and r1.blocked_reason is None
    assert r1.psi_some_avg10 == 20.0 and r1.psi_full_avg10 == 0.0
    assert r1.psi_level == "low" and r1.psi_triggered is False  # some 20 >= 10 → LOW（未到 CRITICAL）
    assert r1.backpressure is True
    assert r1.backpressure_file_kb == 0 and r1.backpressure_swapped_kb == 800
    assert victim.file_kb == 0
    assert swapper.anon_kb == 9_200 and swapper.swapped_kb == 800 and swapper.zram_kb == 400

    # 第 2 步：free 3000 >= low(2600) → OK；反压垫高的缓冲让本步不再回收，PSI 衰减一半到 10
    r2 = sim.step(0, 1_000)
    assert r2.action == OK
    assert r2.free_kb == 3_000
    assert r2.reclaimed_file_kb == 0 and r2.swapped_kb == 0
    assert r2.psi_some_avg10 == 10.0 and r2.psi_full_avg10 == 0.0
    assert r2.psi_level == "low" and r2.psi_triggered is False
    assert r2.backpressure is False
    assert r2.backpressure_file_kb == 0 and r2.backpressure_swapped_kb == 0
    assert r2.kills == () and r2.blocked_reason is None

    summary = sim.summary()
    assert summary["steps"] == 2
    assert summary["ok_steps"] == 1 and summary["kswapd_steps"] == 1
    assert summary["direct_reclaim_steps"] == 0
    assert summary["reclaimed_file_kb"] == 100 and summary["swapped_kb"] == 800
    assert summary["zram_used_kb"] == 400 and summary["zram_peak_kb"] == 400
    assert summary["kills"] == 0 and summary["min_free_kb"] == 3_000 and summary["alive"] == 2
    assert summary["psi_some_avg10"] == 10.0 and summary["psi_peak_some_avg10"] == 20.0
    assert summary["psi_peak_full_avg10"] == 0.0 and summary["psi_triggered_steps"] == 0
    assert summary["backpressure_steps"] == 1
    assert summary["backpressure_file_kb"] == 0 and summary["backpressure_swapped_kb"] == 800


def test_zero_target_margin_does_not_trigger_extra_reclaim():
    victim = SimProcess("com.example.victim", 300, 950, anon_kb=0, file_kb=100, state=CACHED)
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=10_000, file_kb=0, state=CACHED)
    cfg = _cfg(
        psi=PsiDynamicsConfig(some_gain_kswapd=20.0),
        psi_backpressure=_bp(some_threshold=20.0, full_threshold=100.0, target_margin_kb=0),
    )
    sim = MemorySimulator(cfg, [victim, swapper], free_kb=2_900)

    r = sim.step(400, 0)  # kswapd 常规回收已把空闲补到 2600 == low + 0 → 反压无额外动作
    assert r.action == KSWAPD
    assert r.reclaimed_file_kb == 100
    assert r.swapped_kb == 0
    assert r.free_kb == 2_600
    assert r.psi_some_avg10 == 20.0
    assert r.backpressure is False
    assert r.backpressure_file_kb == 0 and r.backpressure_swapped_kb == 0
    assert swapper.anon_kb == 10_000 and swapper.swapped_kb == 0 and swapper.zram_kb == 0
    assert sim.summary()["backpressure_steps"] == 0


# ---------------------------------------------------------------------------
# 对比：同样 10 步分配，有/无反压
# ---------------------------------------------------------------------------


def _run_alloc_series(cfg: SimConfig) -> tuple[MemorySimulator, dict]:
    app = SimProcess("com.example.app", 100, 500, anon_kb=30_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(cfg, [app], free_kb=3_000)
    summary = sim.run([(i * 1_000, 400) for i in range(10)])
    return sim, summary


def test_backpressure_flattens_psi_peak_compared_without():
    _, without = _run_alloc_series(_cfg(psi=PsiDynamicsConfig()))
    sim_on, with_bp = _run_alloc_series(
        _cfg(
            psi=PsiDynamicsConfig(),
            psi_backpressure=_bp(some_threshold=4.0, full_threshold=100.0, target_margin_kb=400),
        )
    )

    # 无反压：除了第 1 步 OK，之后每步都掉到 2200 → kswapd 换出 800 → 回到 2600，some 每步 +2（峰值 18）
    assert without["ok_steps"] == 1 and without["kswapd_steps"] == 9
    assert without["direct_reclaim_steps"] == 0
    assert without["swapped_kb"] == 7_200 and without["zram_used_kb"] == 3_600
    assert without["kills"] == 0 and without["min_free_kb"] == 2_600
    assert without["psi_some_avg10"] == 18.0 and without["psi_peak_some_avg10"] == 18.0
    assert without["psi_triggered_steps"] == 0
    assert without["backpressure_steps"] == 0
    assert without["backpressure_file_kb"] == 0 and without["backpressure_swapped_kb"] == 0

    # 有反压：some 到 4（第 3、5、7、9 步）就额外换出 800 垫到 3000 → 下一步回到 OK、some 衰减一半
    assert with_bp["ok_steps"] == 5 and with_bp["kswapd_steps"] == 5
    assert with_bp["direct_reclaim_steps"] == 0
    assert with_bp["swapped_kb"] == 7_200 and with_bp["zram_used_kb"] == 3_600
    assert with_bp["zram_peak_kb"] == 3_600
    assert with_bp["kills"] == 0 and with_bp["min_free_kb"] == 2_600
    assert with_bp["psi_some_avg10"] == 2.0 and with_bp["psi_peak_some_avg10"] == 4.0
    assert with_bp["psi_full_avg10"] == 0.0 and with_bp["psi_peak_full_avg10"] == 0.0
    assert with_bp["psi_triggered_steps"] == 0
    assert with_bp["backpressure_steps"] == 4
    assert with_bp["backpressure_file_kb"] == 0 and with_bp["backpressure_swapped_kb"] == 3_200

    # 总换出量相同（7200），差别在压力曲线：峰值 some 18 → 4
    assert with_bp["psi_peak_some_avg10"] < without["psi_peak_some_avg10"]
    assert with_bp["swapped_kb"] == without["swapped_kb"]

    # 逐步核对反压发生的两步：第 3 步与紧随其后的第 4 步
    step3 = sim_on.history[2]
    assert step3.action == KSWAPD
    assert step3.reclaimed_file_kb == 0
    assert step3.swapped_kb == 1_600  # 常规换出 800 + 反压换出 800
    assert step3.backpressure is True and step3.backpressure_swapped_kb == 800
    assert step3.free_kb == 3_000 and step3.psi_some_avg10 == 4.0
    step4 = sim_on.history[3]
    assert step4.action == OK
    assert step4.backpressure is False
    assert step4.free_kb == 2_600 and step4.psi_some_avg10 == 2.0
    assert step4.psi_level == "none" and step4.psi_triggered is False


# ---------------------------------------------------------------------------
# 反压打断连续 direct：full 起不来，避免 CRITICAL kill
# ---------------------------------------------------------------------------


def _run_direct_streak(with_backpressure: bool) -> dict:
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=30_000, file_kb=0, state=CACHED)
    victim = SimProcess(
        "com.example.victim", 300, 950, anon_kb=0, file_kb=0, state=CACHED, zram_kb=1_000
    )
    kwargs = dict(psi=PsiDynamicsConfig(), zram_limit_kb=20_000)
    if with_backpressure:
        kwargs["psi_backpressure"] = _bp(
            some_threshold=12.0, full_threshold=100.0, target_margin_kb=1_000
        )
    sim = MemorySimulator(_cfg(**kwargs), [swapper, victim], free_kb=2_600)
    assert sim.zram_used_kb == 1_000
    return sim.run([(i * 1_000, 1_000) for i in range(5)])


def test_backpressure_interrupts_direct_streak_and_avoids_critical_kill():
    without = _run_direct_streak(False)
    with_bp = _run_direct_streak(True)

    # 无反压：连续 5 个 direct_reclaim，full 连续累积到 48 → some 75 / full 48 → CRITICAL → psi_critical kill
    assert without["direct_reclaim_steps"] == 5 and without["ok_steps"] == 0
    assert without["kills"] == 1 and without["psi_kills"] == 1
    assert without["killed_names"] == ["com.example.victim"]
    assert without["psi_triggered_steps"] == 1
    assert without["psi_peak_some_avg10"] == 75.0 and without["psi_peak_full_avg10"] == 48.0
    assert without["psi_some_avg10"] == 30.0 and without["psi_full_avg10"] == 19.2
    assert without["swapped_kb"] == 10_000 and without["zram_used_kb"] == 5_000

    # 有反压：第 1、3、5 步 some 达 12 就额外换出 2000 垫高到 3600 → 下一步回到 OK、some 减半
    # → 连续 direct 永不超过 1，full 始终为 0，不发生 CRITICAL kill
    assert with_bp["direct_reclaim_steps"] == 3 and with_bp["ok_steps"] == 2
    assert with_bp["kswapd_steps"] == 0
    assert with_bp["kills"] == 0 and with_bp["psi_kills"] == 0
    assert with_bp["psi_triggered_steps"] == 0
    assert with_bp["psi_peak_some_avg10"] == 26.25 and with_bp["psi_peak_full_avg10"] == 0.0
    assert with_bp["psi_some_avg10"] == 26.25 and with_bp["psi_full_avg10"] == 0.0
    assert with_bp["backpressure_steps"] == 3 and with_bp["backpressure_swapped_kb"] == 6_000
    assert with_bp["backpressure_file_kb"] == 0
    assert with_bp["swapped_kb"] == 12_000 and with_bp["zram_used_kb"] == 7_000
    assert with_bp["min_free_kb"] == 2_600 and with_bp["alive"] == 2

    assert with_bp["kills"] < without["kills"]
    assert with_bp["direct_reclaim_steps"] < without["direct_reclaim_steps"]
    assert with_bp["psi_peak_full_avg10"] < without["psi_peak_full_avg10"]
    assert with_bp["swapped_kb"] > without["swapped_kb"]  # 用更多换出换更少 direct 与更低压


# ---------------------------------------------------------------------------
# full 单独触发 / 无可回收内存 / 策略模式兼容 / 默认关闭
# ---------------------------------------------------------------------------


def test_backpressure_triggered_by_full_threshold_alone():
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=20_000, file_kb=0, state=CACHED)
    cfg = _cfg(
        psi=PsiDynamicsConfig(),
        zram_limit_kb=20_000,
        psi_backpressure=_bp(some_threshold=50.0, full_threshold=10.0, target_margin_kb=400),
    )
    sim = MemorySimulator(cfg, [swapper], free_kb=2_600)

    # 第 1 个 direct：some=15（< 50）、full=0（连续 direct 未到 2）→ 不触发反压
    r1 = sim.step(1_000, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.swapped_kb == 2_000 and r1.free_kb == 2_600 and r1.zram_used_kb == 1_000
    assert r1.psi_some_avg10 == 15.0 and r1.psi_full_avg10 == 0.0
    assert r1.psi_level == "low" and r1.psi_triggered is False
    assert r1.backpressure is False
    assert swapper.anon_kb == 18_000 and swapper.zram_kb == 1_000

    # 第 2 个 direct：some=30（仍 < 50）但 full=12（>= 10）→ 仅靠 full 阈值触发反压
    r2 = sim.step(1_000, 1_000)
    assert r2.action == DIRECT_RECLAIM
    assert r2.psi_some_avg10 == 30.0 and r2.psi_full_avg10 == 12.0
    assert r2.psi_level == "low" and r2.psi_triggered is False  # some 30<40、full 12<40 → LOW
    assert r2.backpressure is True
    assert r2.backpressure_file_kb == 0 and r2.backpressure_swapped_kb == 800
    assert r2.reclaimed_file_kb == 0
    assert r2.swapped_kb == 2_800  # 常规 2000 + 反压 800（补 400 到 3000）
    assert r2.free_kb == 3_000 and r2.zram_used_kb == 2_400
    assert r2.kills == () and r2.blocked_reason is None
    assert swapper.anon_kb == 15_200 and swapper.zram_kb == 2_400

    summary = sim.summary()
    assert summary["steps"] == 2 and summary["direct_reclaim_steps"] == 2
    assert summary["swapped_kb"] == 4_800 and summary["zram_used_kb"] == 2_400
    assert summary["kills"] == 0
    assert summary["backpressure_steps"] == 1 and summary["backpressure_swapped_kb"] == 800
    assert summary["psi_peak_some_avg10"] == 30.0 and summary["psi_peak_full_avg10"] == 12.0


def test_backpressure_without_reclaimable_memory_sets_flag_but_reclaims_nothing():
    active = SimProcess("com.example.active", 1, 0, anon_kb=1_000, file_kb=0, state=ACTIVE)
    cfg = _cfg(
        psi=PsiDynamicsConfig(some_gain_kswapd=25.0),
        zram_limit_kb=0,
        psi_backpressure=_bp(some_threshold=20.0, full_threshold=100.0, target_margin_kb=400),
    )
    sim = MemorySimulator(cfg, [active], free_kb=2_700)

    # free 2700 - 300 = 2400 → kswapd；active 既不回收文件页也不换出，反压目标 3000 补不到
    r = sim.step(300, 0)
    assert r.action == KSWAPD
    assert r.psi_some_avg10 == 25.0 and r.psi_full_avg10 == 0.0
    assert r.psi_level == "low" and r.psi_triggered is False
    assert r.backpressure is True  # 条件满足且 free < 目标 → 尝试反压回收
    assert r.backpressure_file_kb == 0 and r.backpressure_swapped_kb == 0
    assert r.reclaimed_file_kb == 0 and r.swapped_kb == 0
    assert r.free_kb == 2_400
    assert r.kills == () and r.blocked_reason is None
    assert active.killed is False and active.anon_kb == 1_000

    summary = sim.summary()
    assert summary["backpressure_steps"] == 1
    assert summary["backpressure_file_kb"] == 0 and summary["backpressure_swapped_kb"] == 0
    assert summary["min_free_kb"] == 2_400


def test_backpressure_still_applies_in_lmkd_strategy_mode():
    victim = SimProcess("com.example.victim", 300, 950, anon_kb=0, file_kb=100, state=CACHED)
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=10_000, file_kb=0, state=CACHED)
    cfg = _cfg(
        psi=PsiDynamicsConfig(some_gain_kswapd=20.0),
        lmkd=LmkdConfig(),
        psi_backpressure=_bp(some_threshold=20.0, full_threshold=100.0, target_margin_kb=400),
    )
    sim = MemorySimulator(cfg, [victim, swapper], free_kb=2_900)
    assert sim.strategy is not None and sim.backpressure is not None

    r = sim.step(400, 0)
    assert r.action == KSWAPD
    assert r.reclaimed_file_kb == 100
    assert r.swapped_kb == 800 and r.zram_used_kb == 400
    assert r.free_kb == 3_000
    assert r.psi_some_avg10 == 20.0 and r.psi_full_avg10 == 0.0
    # 策略模式决策不受反压影响：some stall 200ms >= 70 → MEDIUM；无 vmstat 未回收页、无 swap → reclaim_effective
    assert r.psi_level == "medium" and r.psi_triggered is False
    assert r.kills == () and r.blocked_reason is None
    assert r.backpressure is True
    assert r.backpressure_file_kb == 0 and r.backpressure_swapped_kb == 800

    summary = sim.summary()
    assert summary["lmkd_mode"] is True
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 1}
    assert summary["lmkd_peak_level"] == "medium"
    assert summary["lmkd_kills"] == 0 and summary["kills"] == 0
    assert summary["backpressure_steps"] == 1 and summary["backpressure_swapped_kb"] == 800


def test_backpressure_disabled_by_default_keeps_summary_zero():
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=10_000, file_kb=0, state=CACHED)
    cfg = _cfg(psi=PsiDynamicsConfig(some_gain_kswapd=50.0))  # 一步 kswapd 就把 some 推到 50
    sim = MemorySimulator(cfg, [swapper], free_kb=2_900)
    assert sim.backpressure is None

    r = sim.step(400, 0)  # kswapd 常规回收 100 kB 净缺口 → 换出 200 kB 原始页（成本 100）
    assert r.action == KSWAPD
    assert r.swapped_kb == 200 and r.zram_used_kb == 100 and r.free_kb == 2_600
    assert r.psi_some_avg10 == 50.0
    assert r.psi_level == "medium" and r.psi_triggered is False  # some 50 >= 40 → MEDIUM，未到 CRITICAL
    assert r.backpressure is False
    assert r.backpressure_file_kb == 0 and r.backpressure_swapped_kb == 0
    assert swapper.anon_kb == 9_800 and swapper.swapped_kb == 200 and swapper.zram_kb == 100

    summary = sim.summary()
    assert summary["backpressure_steps"] == 0
    assert summary["backpressure_file_kb"] == 0 and summary["backpressure_swapped_kb"] == 0
