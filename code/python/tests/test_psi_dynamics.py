"""PSI 动态模型（psi_dynamics.py）与 reclaim_sim 的 PSI 触发路径测试。"""
import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd import CRITICAL, LOW, NONE
from sysperf.psi_dynamics import PsiDynamics, PsiDynamicsConfig
from sysperf.reclaim_sim import KillEvent, MemorySimulator, SimConfig, SimProcess
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


def _psi_cfg(**overrides) -> SimConfig:
    """测试用 PSI 仿真配置：总内存 10000 kB、low=2500、min=2000、zram 上限 10000 kB。"""
    base = dict(
        mem_total_kb=10_000,
        low_watermark_kb=2_500,
        min_watermark_kb=2_000,
        zram_limit_kb=10_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(),
    )
    base.update(overrides)
    return SimConfig(**base)


# ---------------------------------------------------------------------------
# PsiDynamics 单元测试
# ---------------------------------------------------------------------------


def test_psi_config_validation_and_unknown_action():
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(some_gain_kswapd=-0.5))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(some_gain_direct=-1.0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(full_gain_direct=-1.0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(full_after_consecutive_direct=0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(decay_factor=1.0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(decay_factor=0.0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(relief_factor=0.0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(relief_factor=1.5))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(min_reported=-0.1))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(some_max=0.0))
    with pytest.raises(ValueError):
        PsiDynamics(PsiDynamicsConfig(full_max=-1.0))

    dyn = PsiDynamics()
    assert dyn.some_avg10 == 0.0 and dyn.full_avg10 == 0.0
    assert dyn.consecutive_direct_steps == 0
    with pytest.raises(ValueError):
        dyn.observe("weird")


def test_psi_gains_follow_action_and_full_needs_consecutive_direct():
    cfg = PsiDynamicsConfig(
        some_gain_kswapd=1.0,
        some_gain_direct=10.0,
        full_gain_direct=8.0,
        full_after_consecutive_direct=2,
        decay_factor=0.5,
        min_reported=0.5,
        relief_factor=0.5,
    )
    dyn = PsiDynamics(cfg)
    assert dyn.observe(DIRECT_RECLAIM) == (10.0, 0.0)  # 第 1 个 direct：full 未到阈值
    assert dyn.observe(DIRECT_RECLAIM) == (20.0, 8.0)  # 连续 2 个：full 开始累积
    assert dyn.observe(KSWAPD) == (21.0, 4.0)  # kswapd：some +1，full 衰减一半
    assert dyn.observe(DIRECT_RECLAIM) == (31.0, 4.0)  # 连续计数被 kswapd 清零，full 不增
    assert dyn.observe(DIRECT_RECLAIM) == (41.0, 12.0)
    assert dyn.observe(KSWAPD) == (42.0, 6.0)
    assert dyn.observe(OK) == (21.0, 3.0)
    assert dyn.observe(OK) == (10.5, 1.5)
    assert dyn.observe(OK) == (5.25, 0.75)
    assert dyn.observe(OK) == (2.625, 0.0)  # 0.75 * 0.5 = 0.375 < min_reported(0.5) → 0
    assert dyn.consecutive_direct_steps == 0
    assert dyn.peak_some_avg10 == 42.0
    assert dyn.peak_full_avg10 == 12.0


def test_psi_caps_at_max_and_decay_to_zero_below_min_reported():
    capped = PsiDynamics(
        PsiDynamicsConfig(
            some_gain_direct=15.0,
            full_gain_direct=12.0,
            full_after_consecutive_direct=1,
            some_max=20.0,
            full_max=10.0,
        )
    )
    assert capped.observe(DIRECT_RECLAIM) == (15.0, 10.0)
    assert capped.observe(DIRECT_RECLAIM) == (20.0, 10.0)  # 触顶后不再增长

    zeroing = PsiDynamics(
        PsiDynamicsConfig(
            some_gain_direct=3.0,
            full_gain_direct=2.0,
            full_after_consecutive_direct=1,
            decay_factor=0.5,
            min_reported=1.0,
        )
    )
    assert zeroing.observe(DIRECT_RECLAIM) == (3.0, 2.0)
    assert zeroing.observe(OK) == (1.5, 1.0)  # 1.0 不小于 min_reported(1.0)，保留
    assert zeroing.observe(OK) == (0.0, 0.0)  # 0.75 / 0.5 都低于 1.0 → 归零


def test_psi_relieve_scales_pressure_and_resets_consecutive():
    dyn = PsiDynamics()
    for _ in range(5):
        dyn.observe(DIRECT_RECLAIM)
    assert (dyn.some_avg10, dyn.full_avg10) == (75.0, 48.0)
    assert dyn.consecutive_direct_steps == 5

    assert dyn.relieve() == (30.0, 19.2)  # 75*0.4 / 48*0.4
    assert dyn.consecutive_direct_steps == 0
    assert dyn.peak_some_avg10 == 75.0 and dyn.peak_full_avg10 == 48.0  # 峰值保留
    assert dyn.observe(KSWAPD) == (32.0, 9.6)

    steep = PsiDynamics(
        PsiDynamicsConfig(
            some_gain_direct=60.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=1,
            relief_factor=0.4,
            min_reported=25.0,
        )
    )
    assert steep.observe(DIRECT_RECLAIM) == (60.0, 0.0)
    assert steep.relieve() == (0.0, 0.0)  # 60*0.4=24 < 25 → 归零


# ---------------------------------------------------------------------------
# MemorySimulator 集成：PSI 触发路径
# ---------------------------------------------------------------------------


def test_psi_disabled_by_default_keeps_watermark_only():
    cfg = SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=2_500,
        min_watermark_kb=2_000,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )
    victim = SimProcess("com.example.victim", 300, 950, anon_kb=1_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(cfg, [victim], free_kb=1_500)
    assert sim.psi is None

    r = sim.step(0, 0)  # free 1500 < min → 水位路径杀 victim
    assert r.action == DIRECT_RECLAIM
    assert r.kills == (
        KillEvent(ts_ms=0, pid=300, name="com.example.victim", oom_score_adj=950, freed_kb=1_000, reason="direct_reclaim"),
    )
    assert r.psi_some_avg10 == 0.0 and r.psi_full_avg10 == 0.0
    assert r.psi_level == "none" and r.psi_triggered is False
    assert sim.psi_some_avg10 == 0.0 and sim.psi_full_avg10 == 0.0

    summary = sim.summary()
    assert summary["kills"] == 1
    assert summary["psi_kills"] == 0
    assert summary["psi_triggered_steps"] == 0
    assert summary["psi_some_avg10"] == 0.0
    assert summary["psi_full_avg10"] == 0.0
    assert summary["psi_peak_some_avg10"] == 0.0
    assert summary["psi_peak_full_avg10"] == 0.0


def test_psi_accumulation_triggers_psi_kill_when_free_above_min():
    # swapper 只贡献 zram 换出（adj 500 < 900 不可杀）；victim 的 anon/file 为 0、只占 zram 1000 kB，
    # 因此它不会被换出，只在 PSI 达到 CRITICAL 时被杀并释放 zram。
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=20_000, file_kb=0, state=CACHED)
    victim = SimProcess(
        "com.example.victim", 300, 950, anon_kb=0, file_kb=0, state=CACHED, zram_kb=1_000
    )
    sim = MemorySimulator(_psi_cfg(), [swapper, victim], free_kb=2_600)
    assert sim.psi is not None
    assert sim.zram_used_kb == 1_000

    # 前 4 步：每次分配 1100 kB → free 1400 < min → direct_reclaim → 换出补回 low(2500)，不杀进程
    expected = [
        (15.0, 0.0, "low"),
        (30.0, 12.0, "low"),
        (45.0, 24.0, "medium"),
        (60.0, 36.0, "medium"),
    ]
    for i, (some, full, level) in enumerate(expected):
        r = sim.step(1_100, i * 1_000)
        assert r.action == DIRECT_RECLAIM
        assert r.swapped_kb == (2_000 if i == 0 else 2_200)
        assert r.kills == ()
        assert r.blocked_reason is None
        assert r.free_kb == 2_500
        assert r.psi_some_avg10 == some
        assert r.psi_full_avg10 == full
        assert r.psi_level == level
        assert r.psi_triggered is False

    # 前 4 步共换出 2000 + 2200×3 = 8600 kB 原始页，swapper 剩 11400 kB，zram 占用 1000 + 1100×3 = 4300
    assert swapper.anon_kb == 11_400
    assert swapper.zram_kb == 4_300
    assert sim.zram_used_kb == 5_300

    # 第 5 个连续 direct_reclaim：some=75(>=70)、full=48(>=40) → CRITICAL
    r = sim.step(1_100, 4_000)
    assert r.action == DIRECT_RECLAIM
    assert r.swapped_kb == 2_200
    assert r.free_kb == 3_500  # 换出后回到 low(2500)，再杀 victim 释放 zram 1000
    assert r.psi_level == "critical"
    assert r.psi_triggered is True
    assert r.blocked_reason is None
    assert r.kills == (
        KillEvent(
            ts_ms=4_000,
            pid=300,
            name="com.example.victim",
            oom_score_adj=950,
            freed_kb=1_000,
            reason="psi_critical",
        ),
    )
    assert r.psi_some_avg10 == 30.0 and r.psi_full_avg10 == 19.2  # 75*0.4 / 48*0.4
    assert r.zram_used_kb == 5_400
    assert victim.killed is True and victim.zram_kb == 0
    assert sim.kill_count == 1
    assert sim.psi_some_avg10 == 30.0 and sim.psi_full_avg10 == 19.2


def test_psi_kill_respects_kill_timeout_and_recovers_after_cooldown():
    psi = PsiDynamicsConfig(
        some_gain_direct=40.0, full_gain_direct=20.0, full_after_consecutive_direct=1
    )
    cfg = _psi_cfg(zram_limit_kb=3_000, psi=psi)
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=4_000, file_kb=0, state=CACHED)
    v1 = SimProcess("com.example.v1", 300, 950, anon_kb=0, file_kb=0, state=CACHED, zram_kb=500)
    v2 = SimProcess("com.example.v2", 301, 900, anon_kb=0, file_kb=0, state=CACHED, zram_kb=500)
    sim = MemorySimulator(cfg, [swapper, v1, v2], free_kb=3_000)
    assert sim.zram_used_kb == 1_000

    # 1) free 1900 < min → direct，换出 1200 回到 low；some=40/full=20 → MEDIUM，不杀
    r1 = sim.step(1_100, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.swapped_kb == 1_200
    assert r1.free_kb == 2_500
    assert (r1.psi_some_avg10, r1.psi_full_avg10) == (40.0, 20.0)
    assert r1.psi_level == "medium" and r1.psi_triggered is False
    assert r1.kills == () and r1.blocked_reason is None

    # 2) some=80/full=40 → CRITICAL，free 回到 low 后仍触发 PSI kill：杀 adj 最高的 v1
    r2 = sim.step(1_100, 100)
    assert r2.action == DIRECT_RECLAIM
    assert r2.swapped_kb == 2_200
    assert r2.free_kb == 3_000  # 2500 + v1 占用的 zram 500
    assert r2.psi_level == "critical" and r2.psi_triggered is True
    assert r2.kills == (
        KillEvent(
            ts_ms=100, pid=300, name="com.example.v1", oom_score_adj=950, freed_kb=500, reason="psi_critical"
        ),
    )
    assert r2.psi_some_avg10 == 32.0 and r2.psi_full_avg10 == 16.0
    assert r2.zram_used_kb == 2_200
    assert v1.killed is True and v2.killed is False

    # 3) 距上次 kill 仅 100 ms：PSI 又到 CRITICAL(72/36)，但冷却期内被判 kill_timeout，压力不折扣
    r3 = sim.step(1_100, 200)
    assert r3.action == DIRECT_RECLAIM
    assert r3.swapped_kb == 600
    assert r3.free_kb == 2_200
    assert r3.kills == ()
    assert r3.blocked_reason == "kill_timeout"
    assert r3.psi_level == "critical" and r3.psi_triggered is True
    assert r3.psi_some_avg10 == 72.0 and r3.psi_full_avg10 == 36.0

    # 4) 冷却结束（1100 - 100 >= 1000）：kswapd 步 some=74（full 衰减到 18）→ 仍 critical → 杀 v2
    r4 = sim.step(0, 1_100)
    assert r4.action == KSWAPD
    assert r4.swapped_kb == 0
    assert r4.free_kb == 2_700  # 2200 + v2 占用的 zram 500
    assert r4.blocked_reason is None
    assert r4.kills == (
        KillEvent(
            ts_ms=1_100, pid=301, name="com.example.v2", oom_score_adj=900, freed_kb=500, reason="psi_critical"
        ),
    )
    assert r4.psi_some_avg10 == 29.6 and r4.psi_full_avg10 == 7.2  # 74*0.4 / 18*0.4

    summary = sim.summary()
    assert summary["steps"] == 4
    assert summary["ok_steps"] == 0
    assert summary["kswapd_steps"] == 1
    assert summary["direct_reclaim_steps"] == 3
    assert summary["reclaimed_file_kb"] == 0
    assert summary["swapped_kb"] == 4_000
    assert summary["zram_used_kb"] == 2_000
    assert summary["zram_peak_kb"] == 2_700
    assert summary["kills"] == 2
    assert summary["killed_names"] == ["com.example.v1", "com.example.v2"]
    assert summary["min_free_kb"] == 2_200
    assert summary["blocked_steps"] == 1
    assert summary["alive"] == 1
    assert summary["psi_kills"] == 2
    assert summary["psi_triggered_steps"] == 3  # 第 2、3、4 步
    assert summary["psi_some_avg10"] == 29.6
    assert summary["psi_full_avg10"] == 7.2
    assert summary["psi_peak_some_avg10"] == 80.0
    assert summary["psi_peak_full_avg10"] == 40.0


def test_psi_level_ratio_alone_can_trigger_psi_kill():
    # 总内存 100000 kB 时 free=2000 的比例恰为 0.02 <= critical_ratio → decide_kill_level=CRITICAL
    cfg = _psi_cfg(mem_total_kb=100_000, zram_limit_kb=0)
    victim = SimProcess("com.example.victim", 300, 950, anon_kb=1_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(cfg, [victim], free_kb=2_000)

    r = sim.step(0, 0)  # free == min → KSWAPD（非水位缺失），但比例已到 critical
    assert r.action == KSWAPD
    assert r.free_kb == 3_000
    assert r.psi_level == "critical" and r.psi_triggered is True
    assert r.kills == (
        KillEvent(
            ts_ms=0, pid=300, name="com.example.victim", oom_score_adj=950, freed_kb=1_000, reason="psi_critical"
        ),
    )
    assert r.psi_some_avg10 == 0.8 and r.psi_full_avg10 == 0.0  # kswapd some=2.0 → 2.0*0.4


def test_psi_kill_level_threshold_controls_trigger():
    victim_strict = SimProcess("com.example.victim", 300, 950, anon_kb=1_000, file_kb=0, state=CACHED)
    psi = PsiDynamicsConfig(some_gain_kswapd=15.0)  # 一次 kswapd 步 some 就到 15 → LOW
    strict = MemorySimulator(
        _psi_cfg(zram_limit_kb=0, psi=psi, psi_kill_level=CRITICAL), [victim_strict], free_kb=2_300
    )
    r_strict = strict.step(0, 0)
    assert r_strict.action == KSWAPD
    assert r_strict.psi_level == "low" and r_strict.psi_triggered is False
    assert r_strict.kills == () and r_strict.free_kb == 2_300
    assert r_strict.psi_some_avg10 == 15.0
    assert victim_strict.killed is False

    victim_low = SimProcess("com.example.victim", 300, 950, anon_kb=1_000, file_kb=0, state=CACHED)
    low = MemorySimulator(
        _psi_cfg(zram_limit_kb=0, psi=psi, psi_kill_level=LOW), [victim_low], free_kb=2_300
    )
    r_low = low.step(0, 0)
    assert r_low.action == KSWAPD
    assert r_low.psi_level == "low" and r_low.psi_triggered is True
    assert r_low.free_kb == 3_300
    assert r_low.kills == (
        KillEvent(
            ts_ms=0, pid=300, name="com.example.victim", oom_score_adj=950, freed_kb=1_000, reason="psi_critical"
        ),
    )
    assert r_low.psi_some_avg10 == 6.0  # 15 * 0.4
    assert victim_low.killed is True


def test_psi_trigger_without_victim_reports_no_victim_and_keeps_pressure():
    swapper = SimProcess("com.example.swapper", 100, 500, anon_kb=1_000, file_kb=0, state=CACHED)
    cfg = _psi_cfg(zram_limit_kb=0, psi=PsiDynamicsConfig(some_gain_kswapd=15.0), psi_kill_level=LOW)
    sim = MemorySimulator(cfg, [swapper], free_kb=2_300)  # 只有 adj 500 的进程，没有可杀 victim

    r = sim.step(0, 0)
    assert r.action == KSWAPD
    assert r.psi_level == "low" and r.psi_triggered is True
    assert r.free_kb == 2_300
    assert r.kills == ()
    assert r.blocked_reason == "no_victim"
    assert r.psi_some_avg10 == 15.0  # 没杀成 → 压力不折扣
    assert swapper.killed is False

    summary = sim.summary()
    assert summary["blocked_steps"] == 1
    assert summary["psi_triggered_steps"] == 1
    assert summary["psi_kills"] == 0
    assert summary["kills"] == 0


def test_simulator_rejects_invalid_psi_config_and_level():
    with pytest.raises(ValueError):
        MemorySimulator(SimConfig(psi=PsiDynamicsConfig(decay_factor=1.0)), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(SimConfig(psi=PsiDynamicsConfig(), psi_kill_level=NONE), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(SimConfig(psi_kill_level=7), [], free_kb=0)
