"""LMKD 策略模式测试：`SimConfig.lmkd`（LmkdStrategy）接入 `reclaim_sim.MemorySimulator`。

覆盖：PSI 未开时的 no_pressure、MEDIUM 先 reclaim_effective 再由 thrashing 放行、
CRITICAL 跳过 thrashing/swap 门槛、kill_timeout 冷却、swap 余量（swap_low）门槛、
按等级 adj 阈值（medium_adj）、每步最多杀一个、kill_heaviest_task 同分规则。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.psi_dynamics import PsiDynamicsConfig
from sysperf.reclaim_sim import KillEvent, MemorySimulator, SimConfig, SimProcess
from sysperf.watermark import DIRECT_RECLAIM


def _cfg(**overrides) -> SimConfig:
    """策略模式测试统一配置：总内存 10000 kB、low=2500、min=2000、zram 上限 0（不换出）。"""
    base = dict(
        mem_total_kb=10_000,
        low_watermark_kb=2_500,
        min_watermark_kb=2_000,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )
    base.update(overrides)
    return SimConfig(**base)


def test_swap_total_validation_and_legacy_summary_reports_strategy_off():
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(swap_total_kb=-1), [], free_kb=0)

    sim = MemorySimulator(_cfg(), [], free_kb=3_000)
    assert sim.strategy is None
    summary = sim.summary()
    assert summary["lmkd_mode"] is False
    assert summary["lmkd_kills"] == 0
    assert summary["lmkd_reason_counts"] == {}
    assert summary["lmkd_peak_level"] == "none"


def test_strategy_without_psi_reports_no_pressure_even_below_min():
    p = SimProcess("com.example.victim", 200, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    cfg = _cfg(lmkd=LmkdConfig())
    sim = MemorySimulator(cfg, [p], free_kb=1_500)
    assert sim.strategy is not None

    # free 1500 < min 2000 → direct_reclaim；没开 psi → PSI 恒为 0 → 等级 NONE → no_pressure
    r = sim.step(0, 0)
    assert r.action == DIRECT_RECLAIM
    assert r.kills == ()
    assert r.blocked_reason == "no_pressure"
    assert r.psi_level == "none" and r.psi_triggered is False
    assert sim.free_kb == 1_500 and p.killed is False
    assert p.anon_kb == 1_000

    summary = sim.summary()
    assert summary["lmkd_mode"] is True
    assert summary["lmkd_kills"] == 0
    assert summary["lmkd_reason_counts"] == {"no_pressure": 1}
    assert summary["lmkd_peak_level"] == "none"
    assert summary["blocked_steps"] == 1


def test_medium_pressure_waits_for_reclaim_then_thrashing_triggers_kill():
    victim = SimProcess("com.example.victim", 200, 900, anon_kb=3_000, file_kb=0, state=CACHED)
    cfg = _cfg(lmkd=LmkdConfig(), psi=PsiDynamicsConfig())
    sim = MemorySimulator(cfg, [victim], free_kb=1_500)

    # 第 1 步 ts=0：free=1300 < min → direct；some=15.0（stall 150ms ≥ 70）→ MEDIUM；
    # 首次 decide 没有 vmstat 增量（thrashing_pct=0）、无 swap → 先靠内核回收 reclaim_effective
    r1 = sim.step(200, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.psi_some_avg10 == 15.0 and r1.psi_full_avg10 == 0.0
    assert r1.psi_level == "medium" and r1.psi_triggered is False
    assert r1.kills == () and r1.blocked_reason == "reclaim_effective"
    assert sim.free_kb == 1_300 and victim.killed is False
    assert sim.strategy.thrashing is False

    # 第 2 步 ts=1000：free=1100 < min → direct；some=30.0 → full 连续第 2 个 direct 累积到 12.0；
    # vmstat 增量 scan=200、steal=0 → thrashing_pct=20000% > 100 → MEDIUM 也放行杀进程
    r2 = sim.step(200, 1_000)
    assert r2.action == DIRECT_RECLAIM
    assert r2.psi_some_avg10 == 12.0 and r2.psi_full_avg10 == 4.8  # 30.0*0.4 / 12.0*0.4
    assert r2.psi_level == "medium" and r2.psi_triggered is False
    assert r2.kills == (
        KillEvent(
            ts_ms=1_000,
            pid=200,
            name="com.example.victim",
            oom_score_adj=900,
            freed_kb=3_000,
            reason="lmkd_medium",
        ),
    )
    assert r2.blocked_reason is None
    assert sim.free_kb == 4_100 and victim.killed is True
    assert sim.strategy.thrashing_pct == 20_000.0
    assert sim.strategy.thrashing is True

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 1, "killed": 1}
    assert summary["lmkd_peak_level"] == "medium"
    assert summary["kills"] == 1 and summary["psi_kills"] == 0
    assert summary["psi_triggered_steps"] == 0
    assert summary["blocked_steps"] == 1


def test_critical_level_skips_thrashing_and_swap_gates_and_kills_adj_zero():
    fg = SimProcess("com.example.fg", 300, 0, anon_kb=1_000, file_kb=0, state=ACTIVE)
    psi = PsiDynamicsConfig(
        some_gain_direct=10.0, full_gain_direct=80.0, full_after_consecutive_direct=1
    )
    cfg = _cfg(lmkd=LmkdConfig(), psi=psi)
    sim = MemorySimulator(cfg, [fg], free_kb=1_500)

    # 第 1 步：full=80.0 → full stall 800ms ≥ 700 → CRITICAL；此时既无 thrashing 也无 swap_low，
    # CRITICAL 跳过这两个门槛，min_adj=critical_adj=0 → 连 adj=0 的 active 进程也可杀
    r = sim.step(0, 0)
    assert r.action == DIRECT_RECLAIM
    assert r.psi_some_avg10 == 4.0 and r.psi_full_avg10 == 32.0  # 10*0.4 / 80*0.4
    assert r.psi_level == "critical" and r.psi_triggered is True
    assert r.kills == (
        KillEvent(
            ts_ms=0,
            pid=300,
            name="com.example.fg",
            oom_score_adj=0,
            freed_kb=1_000,
            reason="lmkd_critical",
        ),
    )
    assert r.blocked_reason is None
    assert sim.free_kb == 2_500 and fg.killed is True
    assert sim.strategy.thrashing is False and sim.strategy.swap_low is False

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"killed": 1}
    assert summary["lmkd_peak_level"] == "critical"
    assert summary["psi_triggered_steps"] == 1


def test_kill_timeout_cooldown_blocks_second_critical_kill_and_recovers():
    a = SimProcess("com.example.a", 1, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    b = SimProcess("com.example.b", 2, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    c = SimProcess("com.example.c", 3, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    psi = PsiDynamicsConfig(
        some_gain_direct=10.0,
        full_gain_direct=80.0,
        full_after_consecutive_direct=1,
        relief_factor=0.9,
    )
    cfg = _cfg(lmkd=LmkdConfig(kill_timeout_ms=1_000), psi=psi)
    sim = MemorySimulator(cfg, [a, b, c], free_kb=1_500)

    # 第 1 步 ts=0：free=1400 < min → direct；some=10 / full=80 → CRITICAL；
    # 默认 kill_heaviest_task=False → 同 adj 同 rss 取 pid 最小的 a
    r1 = sim.step(100, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.psi_some_avg10 == 9.0 and r1.psi_full_avg10 == 72.0  # 10*0.9 / 80*0.9
    assert r1.psi_level == "critical" and r1.psi_triggered is True
    assert [k.name for k in r1.kills] == ["com.example.a"]
    assert r1.kills[0].reason == "lmkd_critical" and r1.kills[0].freed_kb == 1_000
    assert r1.blocked_reason is None
    assert sim.free_kb == 2_400

    # 第 2 步 ts=500：free=1900 < min → direct；full 回到 100 → CRITICAL，
    # 但距上次 kill 只过了 500ms < kill_timeout_ms=1000 → kill_timeout，压力不折扣
    r2 = sim.step(500, 500)
    assert r2.action == DIRECT_RECLAIM
    assert r2.psi_some_avg10 == 19.0 and r2.psi_full_avg10 == 100.0
    assert r2.psi_level == "critical" and r2.psi_triggered is True
    assert r2.kills == ()
    assert r2.blocked_reason == "kill_timeout"
    assert sim.free_kb == 1_900
    assert sim.strategy.thrashing_pct == 50_000.0  # 500ms 时 pgscan 增量 500 / pgsteal 增量 0

    # 第 3 步 ts=1000：冷却结束（1000 - 0 >= 1000）→ 杀 b（pid 次小的同分进程）
    r3 = sim.step(0, 1_000)
    assert r3.action == DIRECT_RECLAIM
    assert r3.psi_some_avg10 == 26.1 and r3.psi_full_avg10 == 90.0  # 29.0*0.9 / 100.0*0.9
    assert [k.name for k in r3.kills] == ["com.example.b"]
    assert r3.kills[0].reason == "lmkd_critical"
    assert r3.blocked_reason is None
    assert sim.free_kb == 2_900

    summary = sim.summary()
    assert summary["lmkd_kills"] == 2
    assert summary["lmkd_reason_counts"] == {"killed": 2, "kill_timeout": 1}
    assert summary["lmkd_peak_level"] == "critical"
    assert summary["kills"] == 2
    assert summary["killed_names"] == ["com.example.a", "com.example.b"]
    assert summary["blocked_steps"] == 1
    assert summary["alive"] == 1
    assert summary["psi_triggered_steps"] == 3
    assert summary["psi_kills"] == 0


def test_swap_low_allows_medium_kill():
    swapped = SimProcess(
        "com.example.swapped", 100, 500, anon_kb=5_000, file_kb=0, state=CACHED, swapped_kb=950
    )
    victim = SimProcess("com.example.victim", 200, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    psi = PsiDynamicsConfig(some_gain_direct=10.0)
    cfg = _cfg(lmkd=LmkdConfig(), psi=psi, swap_total_kb=1_000)
    sim = MemorySimulator(cfg, [swapped, victim], free_kb=1_500)

    # free 1500 < min → direct；some=10.0 → MEDIUM；swap 余量 = 1000-950 = 50 kB → 5% < 10%
    # → swap_low=True 放行 MEDIUM；adj 500 的 swapped 低于 medium_adj=800，杀 adj 900 的 victim
    r = sim.step(0, 0)
    assert r.action == DIRECT_RECLAIM
    assert r.psi_level == "medium" and r.psi_triggered is False
    assert sim.strategy.swap_free_pct == 5.0 and sim.strategy.swap_low is True
    assert sim.strategy.thrashing is False
    assert r.kills == (
        KillEvent(
            ts_ms=0,
            pid=200,
            name="com.example.victim",
            oom_score_adj=900,
            freed_kb=1_000,
            reason="lmkd_medium",
        ),
    )
    assert r.blocked_reason is None
    assert sim.free_kb == 2_500
    assert victim.killed is True and swapped.killed is False

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"killed": 1}


def test_medium_adj_threshold_controls_who_can_be_killed():
    def make(adj: int) -> SimProcess:
        return SimProcess(
            "com.example.bg", 400, adj, anon_kb=1_000, file_kb=0, state=CACHED, swapped_kb=950
        )

    psi = PsiDynamicsConfig(some_gain_direct=10.0)

    # 默认 medium_adj=800：swap_low 放行 MEDIUM，但 adj 700 < 800 不在候选里 → no_victim
    below = make(700)
    sim_below = MemorySimulator(
        _cfg(lmkd=LmkdConfig(), psi=psi, swap_total_kb=1_000), [below], free_kb=1_500
    )
    r = sim_below.step(0, 0)
    assert r.psi_level == "medium"
    assert r.kills == ()
    assert r.blocked_reason == "no_victim"
    assert r.free_kb == 1_500 and below.killed is False
    assert sim_below.summary()["lmkd_reason_counts"] == {"no_victim": 1}

    # 把 medium_adj 调低到 600：同一进程（adj 700 ≥ 600）在 MEDIUM 下即可被杀
    allowed = make(700)
    sim_allowed = MemorySimulator(
        _cfg(lmkd=LmkdConfig(medium_adj=600), psi=psi, swap_total_kb=1_000),
        [allowed],
        free_kb=1_500,
    )
    r2 = sim_allowed.step(0, 0)
    assert r2.psi_level == "medium"
    assert r2.kills == (
        KillEvent(
            ts_ms=0,
            pid=400,
            name="com.example.bg",
            oom_score_adj=700,
            freed_kb=1_000,
            reason="lmkd_medium",
        ),
    )
    assert r2.blocked_reason is None
    assert sim_allowed.free_kb == 2_500 and allowed.killed is True
    assert sim_allowed.summary()["lmkd_reason_counts"] == {"killed": 1}


def test_strategy_mode_caps_one_kill_per_step_even_below_min():
    procs = [
        SimProcess(f"com.example.p{i}", i, 900, anon_kb=1_000, file_kb=0, state=CACHED)
        for i in (1, 2, 3)
    ]
    psi = PsiDynamicsConfig(
        some_gain_direct=10.0,
        full_gain_direct=80.0,
        full_after_consecutive_direct=1,
        relief_factor=1.0,
    )
    cfg = _cfg(lmkd=LmkdConfig(kill_timeout_ms=0), psi=psi)
    sim = MemorySimulator(cfg, procs, free_kb=500)

    # 第 1 步：free=500 远低于 min，CRITICAL 且 kill_timeout=0，但一次 poll 只杀一个
    r1 = sim.step(0, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.psi_level == "critical" and r1.psi_triggered is True
    assert [k.name for k in r1.kills] == ["com.example.p1"]
    assert r1.blocked_reason is None
    assert sim.free_kb == 1_500
    assert sim.kill_count == 1
    assert len(sim.alive_processes()) == 2

    # 同一时刻再 poll 一次（下一步）→ 才杀第二个
    r2 = sim.step(0, 1)
    assert [k.name for k in r2.kills] == ["com.example.p2"]
    assert r2.blocked_reason is None
    assert sim.free_kb == 2_500
    assert sim.kill_count == 2
    assert [p.name for p in sim.alive_processes()] == ["com.example.p3"]

    summary = sim.summary()
    assert summary["lmkd_kills"] == 2
    assert summary["lmkd_reason_counts"] == {"killed": 2}
    assert summary["kills"] == 2
    assert summary["killed_names"] == ["com.example.p1", "com.example.p2"]


def test_kill_heaviest_task_tie_break_picks_largest_rss():
    pa = SimProcess("com.example.a", 10, 900, anon_kb=800, file_kb=0, state=CACHED)
    pb = SimProcess("com.example.b", 20, 900, anon_kb=1_200, file_kb=0, state=CACHED)
    psi = PsiDynamicsConfig(
        some_gain_direct=10.0, full_gain_direct=80.0, full_after_consecutive_direct=1
    )
    cfg = _cfg(lmkd=LmkdConfig(kill_heaviest_task=True), psi=psi)
    sim = MemorySimulator(cfg, [pa, pb], free_kb=1_500)

    # 同 adj=900 时 kill_heaviest_task=True 选中 rss 更大的 b（pid 20，rss 1200 > a 的 800）
    r = sim.step(0, 0)
    assert [k.name for k in r.kills] == ["com.example.b"]
    assert r.kills[0].freed_kb == 1_200
    assert r.kills[0].reason == "lmkd_critical"
    assert r.blocked_reason is None
    assert sim.free_kb == 2_700
